"""Scheduled incremental HTML updates.

On each due time: refresh the snapshot of the connected WeChat account, then
extend the chosen HTML archives through the regular incremental job queue.
Times use the computer's local clock. Runs only while the desktop app is open;
a run missed while it was closed is made up once, shortly after the next start.
"""

import calendar
import hashlib
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from . import incremental

SCHEDULE_TYPES = ('daily', 'weekly', 'monthly', 'custom')
DIRECTIONS = ('after', 'both')
TRIGGERS = ('schedule', 'catch_up', 'manual')
MAX_SCHEDULES = 20
MAX_ARCHIVES = 50
HISTORY_LIMIT = 200
STARTUP_DELAY = 90       # Let the window load and the startup reconnect begin first.
TICK = 30
CATCH_UP_AFTER = 300     # A due time older than this is reported as a make-up run.
FRESH_SNAPSHOT = 600     # Reuse a snapshot connected this recently instead of refreshing again.
CONNECT_TIMEOUT = 3600
TIME = re.compile(r'([01][0-9]|2[0-3]):([0-5][0-9])')
FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
BUSY = '已有定时更新正在运行，请等待完成。'


def now():
    return datetime.now().replace(microsecond=0)


def stamp(value):
    return value.replace(microsecond=0).isoformat(timespec='seconds') if value else None


def parse_stamp(value):
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _cron_field(text, low, high):
    values = set()
    for part in text.split(','):
        part, _, step = part.partition('/')
        if step:
            if not step.isdigit() or int(step) < 1:
                raise ValueError
            step = int(step)
        else:
            step = 1
        if part == '*':
            start, end = low, high
        elif '-' in part:
            start, _, end = part.partition('-')
            if not start.isdigit() or not end.isdigit():
                raise ValueError
            start, end = int(start), int(end)
        elif part.isdigit():
            start = end = int(part)
            if step > 1:
                end = high
        else:
            raise ValueError
        if start < low or end > high or start > end:
            raise ValueError
        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse_cron(expression):
    """Five fields: minute hour day-of-month month day-of-week (0 or 7 = Sunday)."""
    if not isinstance(expression, str) or len(expression) > 120:
        raise ValueError('Cron 表达式无效')
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError('Cron 表达式需要 5 段：分 时 日 月 周')
    try:
        fields = [_cron_field(part, low, high) for part, (low, high) in zip(parts, FIELDS)]
    except ValueError:
        raise ValueError('Cron 表达式无效，请检查每一段的取值范围') from None
    minutes, hours, days, months, weekdays = fields
    weekdays = frozenset(0 if d == 7 else d for d in weekdays)
    return dict(minutes=minutes, hours=hours, days=days, months=months, weekdays=weekdays,
                any_day=parts[2] == '*', any_weekday=parts[4] == '*')


def _cron_day(cron, day):
    weekday = (day.weekday() + 1) % 7  # Python Monday=0, cron Sunday=0
    in_month, in_week = day.day in cron['days'], weekday in cron['weekdays']
    if cron['any_day'] and cron['any_weekday']:
        return True
    if cron['any_day']:
        return in_week
    if cron['any_weekday']:
        return in_month
    return in_month or in_week  # Standard cron: either restriction may match.


def cron_next(expression, after):
    cron = parse_cron(expression)
    current = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = after + timedelta(days=366 * 5)
    while current <= limit:
        if current.month not in cron['months']:
            year, month = divmod(current.year * 12 + current.month, 12)
            current = datetime(year, month + 1, 1)
            continue
        if not _cron_day(cron, current):
            current = (current + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if current.hour not in cron['hours']:
            current = (current + timedelta(hours=1)).replace(minute=0)
            continue
        if current.minute not in cron['minutes']:
            current += timedelta(minutes=1)
            continue
        return current
    raise ValueError('Cron 表达式在未来五年内不会触发')


def next_run(schedule, after):
    """Return the first due time strictly later than `after` (local, naive)."""
    kind = schedule['scheduleType']
    if kind == 'custom':
        return cron_next(schedule['cronExpression'], after)
    hour, minute = map(int, schedule['executeTime'].split(':'))
    if kind == 'daily':
        candidate = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return candidate if candidate > after else candidate + timedelta(days=1)
    if kind == 'weekly':
        wanted = schedule['dayOfWeek']  # 0 = Sunday, as in cron
        for offset in range(8):
            day = after + timedelta(days=offset)
            candidate = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if (day.weekday() + 1) % 7 == wanted and candidate > after:
                return candidate
    if kind == 'monthly':
        year, month = after.year, after.month
        for _ in range(3):
            day = min(schedule['dayOfMonth'], calendar.monthrange(year, month)[1])
            candidate = datetime(year, month, day, hour, minute)
            if candidate > after:
                return candidate
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    raise ValueError('定时设置无效')


def describe(schedule):
    kind, at = schedule['scheduleType'], schedule.get('executeTime', '')
    if kind == 'daily':
        return f'每天 {at}'
    if kind == 'weekly':
        return f"每周{'日一二三四五六'[schedule['dayOfWeek']]} {at}"
    if kind == 'monthly':
        return f"每月 {schedule['dayOfMonth']} 日 {at}"
    return 'Cron ' + schedule.get('cronExpression', '')


def timing(payload, base=None):
    """Validate only the timing part of a schedule form."""
    base = base or {}
    kind = payload.get('scheduleType', base.get('scheduleType', 'daily'))
    if kind not in SCHEDULE_TYPES:
        raise ValueError('不支持的定时类型')
    result = dict(scheduleType=kind)
    at = payload.get('executeTime', base.get('executeTime', '03:00'))
    if kind != 'custom' or at:
        if not isinstance(at, str) or not TIME.fullmatch(at):
            raise ValueError('请填写有效的执行时间，例如 03:00')
        result['executeTime'] = at
    if kind == 'weekly':
        day = payload.get('dayOfWeek', base.get('dayOfWeek', 1))
        if type(day) is not int or not 0 <= day <= 6:
            raise ValueError('请选择每周的执行日')
        result['dayOfWeek'] = day
    if kind == 'monthly':
        day = payload.get('dayOfMonth', base.get('dayOfMonth', 1))
        if type(day) is not int or not 1 <= day <= 31:
            raise ValueError('每月执行日需在 1 到 31 之间')
        result['dayOfMonth'] = day
    if kind == 'custom':
        expression = payload.get('cronExpression', base.get('cronExpression', ''))
        expression = ' '.join(str(expression or '').split())
        parse_cron(expression)
        result['cronExpression'] = expression
    next_run(result, now())  # Rejects a schedule that never fires.
    return result


def _clean_schedule(item):
    """Keep a usable stored schedule; drop one that fails validation."""
    try:
        archives = [dict(id=a['id'], path=a['path'], name=a['name'], batch=bool(a.get('batch')))
                    for a in item['archives'] if all(isinstance(a.get(k), str) and a[k] for k in ('id', 'path', 'name'))]
        if not isinstance(item['id'], str) or not archives or not isinstance(item.get('account'), str):
            return None
        result = dict(id=item['id'], name=str(item.get('name') or '定时增量更新')[:60], format='html',
                      archives=archives[:MAX_ARCHIVES], account=item['account'],
                      accountName=str(item.get('accountName') or '')[:80],
                      direction=item.get('direction') if item.get('direction') in DIRECTIONS else 'after',
                      refreshSnapshot=item.get('refreshSnapshot') is not False,
                      enabled=item.get('enabled') is True,
                      createdAt=str(item.get('createdAt') or ''), updatedAt=str(item.get('updatedAt') or ''))
        result.update(timing(item))
        for key in ('lastRun', 'nextRun'):
            if parse_stamp(item.get(key)):
                result[key] = item[key]
        if item.get('lastStatus') in ('success', 'failed', 'partial', 'skipped'):
            result['lastStatus'] = item['lastStatus']
        return result
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


class Scheduler:
    def __init__(self, service):
        self.service = service
        self._stop = threading.Event()
        self._thread = None
        self._run_lock = threading.Lock()
        self._running = None
        self._picks = {}
        config = service.config
        items = config.get('scheduled_exports')
        schedules = [s for s in (_clean_schedule(i) for i in items if isinstance(i, dict))
                     if s] if isinstance(items, list) else []
        config['scheduled_exports'] = schedules[:MAX_SCHEDULES]
        history = config.get('scheduled_export_history')
        config['scheduled_export_history'] = [h for h in history if isinstance(h, dict) and isinstance(h.get('id'), str)
                                              and isinstance(h.get('scheduledExportId'), str)
                                              ][-HISTORY_LIMIT:] if isinstance(history, list) else []
        current = now()
        for schedule in config['scheduled_exports']:
            # Keep a past nextRun: it is the missed run made up after startup.
            if schedule['enabled'] and not schedule.get('nextRun'):
                schedule['nextRun'] = stamp(next_run(schedule, current))
            elif not schedule['enabled']:
                schedule.pop('nextRun', None)

    # ---- state ----------------------------------------------------------------
    @property
    def schedules(self):
        return self.service.config['scheduled_exports']

    def _find(self, schedule_id):
        schedule = next((s for s in self.schedules if s['id'] == schedule_id), None)
        if not schedule:
            raise ValueError('定时任务不存在或已删除')
        return schedule

    def public(self):
        svc = self.service
        with svc.lock:
            account = incremental.owner(svc.library or {})
            items = []
            for s in self.schedules:
                item = {k: v for k, v in s.items() if k != 'account'}
                item['archives'] = [dict(a) for a in s['archives']]
                item['accountMatches'] = s['account'] == account
                item['description'] = describe(s)
                items.append(item)
            running = dict(self._running) if self._running else None
            history = [dict(h) for h in reversed(svc.config['scheduled_export_history'][-50:])]
            return {'scheduledExports': items, 'history': history, 'running': running,
                    'canCreate': bool(account), 'now': stamp(now())}

    def _save(self):
        self.service.save()

    # ---- editing ----------------------------------------------------------------
    def next_preview(self, payload):
        schedule = timing(payload)
        first = next_run(schedule, now())
        return {'nextRun': stamp(first), 'following': stamp(next_run(schedule, first)), 'description': describe(schedule)}

    def pick_folder(self, folder):
        """Validate an archive chosen with the native folder dialog; return a short-lived token."""
        svc = self.service
        with svc.lock:
            library = dict(svc.library or {})
            account = incremental.owner(library)
            if not account:
                raise ValueError('请先连接原账号，或打开包含账号信息的聊天快照。')
            epoch = svc._library_epoch

        def check():
            if svc._closed or epoch != svc._library_epoch:
                raise ValueError(incremental.STALE)

        plan = svc._inspect_incremental(library, folder, check)
        views = [row['manifest'] for row in plan['rows']]
        name = ('批量归档 · ' + Path(plan['path']).parent.name) if plan['batch'] else views[0]['name']
        path = str(Path(plan['path']).parent)
        token = uuid.uuid4().hex
        with svc.lock:
            if len(self._picks) >= 40:
                self._picks.pop(next(iter(self._picks)))
            self._picks[token] = dict(path=path, name=name[:80], batch=plan['batch'], account=account,
                                      accountName=(library.get('profile') or {}).get('name') or library.get('name') or '')
        return {'token': token, 'name': name[:80], 'path': path, 'batch': plan['batch'],
                'sessions': len(views), 'count': sum(v['count'] for v in views)}

    def pick_task(self, task_id):
        """Use the folder of a completed incremental-capable HTML export from the task list."""
        svc = self.service
        with svc.lock:
            task = next((t for t in svc.config['tasks'] if t['id'] == task_id), None)
            if not task or task.get('status') != 'completed' or not task.get('incremental'):
                raise ValueError('请选择可增量更新的 HTML 归档。')
            folder = svc.task_file(task_id).parent
        return self.pick_folder(folder)

    def save_schedule(self, payload):
        svc = self.service
        with svc.lock:
            existing = self._find(payload['id']) if payload.get('id') else None
            if not existing and len(self.schedules) >= MAX_SCHEDULES:
                raise ValueError(f'最多保存 {MAX_SCHEDULES} 个定时任务')
            values = timing(payload, existing)
            direction = payload.get('direction', (existing or {}).get('direction', 'after'))
            if direction not in DIRECTIONS:
                raise ValueError('补充范围无效')
            requested = payload.get('archives')
            if requested is None and existing:
                archives, account, account_name = existing['archives'], existing['account'], existing['accountName']
            else:
                if not isinstance(requested, list) or not requested:
                    raise ValueError('请至少选择一份 HTML 归档')
                if len(requested) > MAX_ARCHIVES:
                    raise ValueError(f'每个定时任务最多 {MAX_ARCHIVES} 份归档')
                archives, accounts = [], set()
                account, account_name = (existing or {}).get('account'), (existing or {}).get('accountName', '')
                kept = {a['id']: a for a in (existing or {}).get('archives', ())}
                for item in requested:
                    if not isinstance(item, dict):
                        raise ValueError('归档选择无效')
                    if item.get('token'):
                        pick = self._picks.get(item['token'])
                        if not pick:
                            raise ValueError('归档选择已过期，请重新选择文件夹')
                        accounts.add(pick['account'])
                        account_name = pick['accountName'] or account_name
                        archive = dict(id=hashlib.sha256(pick['path'].encode()).hexdigest()[:16],
                                       path=pick['path'], name=pick['name'], batch=pick['batch'])
                    elif item.get('id') in kept:
                        archive = dict(kept[item['id']])
                        accounts.add(existing['account'])
                    else:
                        raise ValueError('归档选择无效，请重新选择文件夹')
                    if all(a['id'] != archive['id'] for a in archives):
                        archives.append(archive)
                if len(accounts) != 1:
                    raise ValueError('同一个定时任务中的归档需要属于同一个微信账号')
                account = accounts.pop()
                for item in requested:
                    self._picks.pop(item.get('token'), None)
            name = str(payload.get('name', (existing or {}).get('name', '')) or '').strip()[:60] or archives[0]['name'][:60]
            enabled = payload.get('enabled', (existing or {}).get('enabled', True)) is not False
            refresh = payload.get('refreshSnapshot', (existing or {}).get('refreshSnapshot', True)) is not False
            current = now()
            schedule = dict(existing or dict(id=uuid.uuid4().hex, createdAt=stamp(current), format='html'))
            for key in ('executeTime', 'dayOfWeek', 'dayOfMonth', 'cronExpression'):
                schedule.pop(key, None)
            schedule.update(values, name=name, archives=archives, account=account, accountName=account_name,
                            direction=direction, refreshSnapshot=refresh, enabled=enabled, updatedAt=stamp(current))
            if enabled:
                schedule['nextRun'] = stamp(next_run(schedule, current))
            else:
                schedule.pop('nextRun', None)
            previous = list(self.schedules)
            if existing:
                self.schedules[self.schedules.index(existing)] = schedule
            else:
                self.schedules.append(schedule)
            try:
                self._save()
            except BaseException:
                self.service.config['scheduled_exports'] = previous
                raise
        return self.public()

    def toggle(self, schedule_id, enabled):
        if not isinstance(enabled, bool):
            raise ValueError('请求无效')
        with self.service.lock:
            schedule = self._find(schedule_id)
            schedule['enabled'] = enabled
            schedule['updatedAt'] = stamp(now())
            # Turning on starts from now: time spent disabled is not made up.
            if enabled:
                schedule['nextRun'] = stamp(next_run(schedule, now()))
            else:
                schedule.pop('nextRun', None)
            self._save()
        return self.public()

    def delete(self, schedule_id):
        with self.service.lock:
            if self._running and self._running.get('id') == schedule_id:
                raise ValueError('这个定时任务正在运行，请等待完成后再删除')
            schedule = self._find(schedule_id)
            self.schedules.remove(schedule)
            config = self.service.config
            config['scheduled_export_history'] = [h for h in config['scheduled_export_history']
                                                  if h.get('scheduledExportId') != schedule_id]
            self._save()
        return self.public()

    def clear_history(self):
        with self.service.lock:
            self.service.config['scheduled_export_history'] = []
            self._save()
        return self.public()

    # ---- running ----------------------------------------------------------------
    def start(self, delay=STARTUP_DELAY):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, args=(delay,), name='scheduled-exports', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self, delay):
        if self._stop.wait(delay):
            return
        while not self._stop.is_set() and not self.service._closed:
            try:
                self.tick()
            except Exception:
                pass  # A broken schedule must not stop the others; each run records its own error.
            if self._stop.wait(TICK):
                return

    def tick(self, current=None):
        """Run every enabled schedule whose time has come. Several missed times run once."""
        current = current or now()
        with self.service.lock:
            due = sorted(((parse_stamp(s.get('nextRun')), s['id']) for s in self.schedules
                          if s['enabled'] and parse_stamp(s.get('nextRun')) and parse_stamp(s['nextRun']) <= current))
        ran = []
        for when, schedule_id in due:
            if self._stop.is_set() or self.service._closed:
                break
            trigger = 'catch_up' if (current - when).total_seconds() > CATCH_UP_AFTER else 'schedule'
            self.run(schedule_id, trigger)
            ran.append(schedule_id)
        return ran

    def run_now(self, schedule_id):
        with self.service.lock:
            self._find(schedule_id)
            if self._run_lock.locked():
                raise ValueError(BUSY)
        threading.Thread(target=self.run, args=(schedule_id, 'manual'), name='scheduled-export-now', daemon=True).start()
        return {'started': True}

    def run(self, schedule_id, trigger='schedule'):
        svc = self.service
        if not self._run_lock.acquire(blocking=False):
            return self._record(schedule_id, trigger, 'skipped', error=BUSY, advance=trigger != 'manual')
        started, executed = time.monotonic(), now()
        archives, error, refreshed = [], None, False
        try:
            with svc.lock:
                schedule = self._find(schedule_id)
                schedule = dict(schedule, archives=[dict(a) for a in schedule['archives']])
                self._running = dict(id=schedule_id, name=schedule['name'], stage='准备中', startedAt=stamp(executed),
                                     trigger=trigger)
                # Advance first: a failure or exit during the run must not repeat it at once.
                self._advance(schedule_id, executed)
                library = dict(svc.library or {})
                if not library or library.get('demo'):
                    raise ValueError('尚未连接微信账号，已跳过本次定时更新')
                if incremental.owner(library) != schedule['account']:
                    raise ValueError('当前连接的微信账号与定时任务不一致，已跳过本次更新')
            if schedule['refreshSnapshot']:
                refreshed = self._refresh(schedule)
            for archive in schedule['archives']:
                self._stage(f"正在更新 {archive['name']}")
                archives.append(self._update(schedule, archive))
        except Exception as exc:
            error = str(exc)[:240] or '定时更新失败'
        finally:
            failed = sum(a['status'] == 'failed' for a in archives)
            if error:
                status = 'partial' if archives and failed < len(archives) else 'failed'
            else:
                status = 'failed' if failed and failed == len(archives) else 'partial' if failed else 'success'
            try:
                record = self._record(schedule_id, trigger, status, error=error, archives=archives,
                                      executed=executed, duration=int((time.monotonic() - started) * 1000),
                                      refreshed=refreshed)
            finally:
                with svc.lock:
                    self._running = None
                self._run_lock.release()
        return record

    def _stage(self, text):
        with self.service.lock:
            if self._running:
                self._running['stage'] = text

    def _advance(self, schedule_id, executed):
        schedule = next((s for s in self.schedules if s['id'] == schedule_id), None)
        if not schedule:
            return
        schedule['lastRun'] = stamp(executed)
        if schedule['enabled']:
            schedule['nextRun'] = stamp(next_run(schedule, max(executed, now())))
        self._save()

    def _record(self, schedule_id, trigger, status, *, error=None, archives=(), executed=None,
                duration=0, refreshed=False, advance=False):
        svc = self.service
        executed = executed or now()
        with svc.lock:
            schedule = next((s for s in self.schedules if s['id'] == schedule_id), None)
            if advance and schedule:
                self._advance(schedule_id, executed)
            record = dict(id=uuid.uuid4().hex, scheduledExportId=schedule_id,
                          scheduleName=schedule['name'] if schedule else '', executedAt=stamp(executed),
                          status=status, trigger=trigger, duration=duration, snapshotRefreshed=refreshed,
                          messageCount=sum(a.get('added', 0) for a in archives), archives=list(archives))
            if error:
                record['error'] = error
            if schedule:
                schedule['lastStatus'] = status
            history = svc.config['scheduled_export_history']
            history.append(record)
            del history[:-HISTORY_LIMIT]
            try:
                self._save()
            except OSError:
                pass
        return record

    def _wait(self, job_id, timeout=None):
        svc, deadline = self.service, (time.monotonic() + timeout) if timeout else None
        while True:
            with svc.lock:
                task = next((t for t in svc.config['tasks'] if t['id'] == job_id), None)
                if task is None:
                    raise ValueError('任务记录已被删除')
                if task['status'] not in ('queued', 'running'):
                    return dict(task)
            if svc._closed or self._stop.is_set():
                raise ValueError('软件正在退出，本次定时更新未完成')
            if deadline and time.monotonic() > deadline:
                raise ValueError('等待任务超时')
            time.sleep(0.5)

    def _refresh(self, schedule):
        """Refresh the WeChat snapshot. Returns True when a new snapshot was made."""
        svc = self.service
        self._stage('正在刷新微信快照')
        with svc.lock:
            running = [t['id'] for t in svc.config['tasks'] if t['kind'] in ('connect', 'refresh_assets', 'recover_images')
                       and t['status'] in ('queued', 'running')]
        for job_id in running:  # e.g. the automatic reconnect at startup
            self._wait(job_id, CONNECT_TIMEOUT)
        with svc.lock:
            connects = [t for t in svc.config['tasks'] if t['kind'] == 'connect']
            last = connects[-1] if connects else None
            # A snapshot made moments ago (startup reconnect, manual refresh) is reused.
            if (last and last['status'] == 'completed' and (svc.library or {}).get('account_dir')
                    and time.time() * 1000 - last.get('finished_at', 0) < FRESH_SNAPSHOT * 1000):
                return False
            if not (svc.library or {}).get('account_dir'):
                raise ValueError('当前数据来自已打开的备份，无法自动刷新快照。请连接电脑微信，或在定时任务中关闭“先刷新快照”。')
        result = svc.reconnect()
        if not result.get('job'):
            return False
        task = self._wait(result['job'], CONNECT_TIMEOUT)
        if task['status'] != 'completed':
            raise ValueError('刷新快照未完成：' + (task.get('detail') or task['status']))
        with svc.lock:
            if incremental.owner(svc.library or {}) != schedule['account']:
                raise ValueError('刷新后连接的微信账号与定时任务不一致')
        return True

    def _update(self, schedule, archive):
        svc = self.service
        result = dict(id=archive['id'], name=archive['name'], added=0)
        try:
            with svc.lock:
                library = dict(svc.library or {})
                epoch = svc._library_epoch

            def check():
                if svc._closed or epoch != svc._library_epoch:
                    raise ValueError(incremental.STALE)

            plan = svc._inspect_incremental(library, archive['path'], check)
            direction = schedule['direction']
            added = sum(row[direction] for row in plan['rows'])
            if not added:
                return dict(result, status='success', detail='没有新增消息')
            with svc.lock:
                check()
                if incremental.owner(svc.library or {}) != plan['account']:
                    raise ValueError(incremental.STALE)
                queued = svc._queue_incremental(dict(plan, epoch=epoch), direction, dict(svc.library),
                                                scheduled=schedule['name'])
            task = self._wait(queued['job'])
            if task['status'] != 'completed':
                return dict(result, status='failed', jobId=queued['job'], detail=task.get('detail') or '更新未完成')
            return dict(result, status='success', jobId=queued['job'], added=task.get('added', added),
                        count=task.get('count', 0), detail=task.get('detail', ''))
        except Exception as exc:
            return dict(result, status='failed', detail=str(exc)[:240] or '更新失败')
