import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import base64
from calendar import monthrange
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass
from functools import cached_property

from .data import Archive, validate_root
from .demo import DemoArchive
from .exporting import FORMATS, export_index, export_session, clean, export_folder_name, safe_name, unused_folder
from .sqlite_export import arrange_sqlite_media, merge_sqlite_exports
from .avatars import AvatarStore, image_type, avatar_host, snapshot_avatar
from .media_codec import is_flac_message
from .resources import BatchMediaIndex
from .version import VERSION,APP_NAME,TUTORIAL_REVISION
from .paths import app_data_root, atomic_write_bytes
from .config_file import ConfigFile
from .export_options import export_preferences,is_system_message
from .themes import ACCENT_IDS,palette,accent_choices
from .archive_packaging import archive_files, public_options, update_options, export_options, package_folder, folder_sizes
from .diagnostics import ConnectionProblem, environment
from .streaming import run_export_workers
from . import incremental, storage
from .scheduled import Scheduler
from wx4 import WECHAT_TIME_ZONE
from wx4.forward import build_forward
from wx4.reader import Wx4Data

SORT_FIELDS=('frequentExport','name','memberCount','id','lastActivity','exportedCount')


@dataclass(frozen=True)
class SessionSnapshot:
    root: str
    names: dict[str, str]
    avatar_sources: tuple
    avatar_urls: dict[str, str]

    @cached_property
    def by_table(self):
        return {Wx4Data.msg_table_for(uid):uid for uid in self.names}

    def resolve(self, uid):
        # The same message table may have a known contact ID in only one snapshot.
        return uid if uid in self.names else self.by_table.get(Wx4Data.msg_table_for(uid), uid)


@dataclass(frozen=True)
class MomentPage:
    query: tuple
    owner: str
    index: tuple
    names: dict[str, str]
    result: dict


def check_request_size(action, payload):
    # Selection lists are checked against the active snapshot by the corresponding service.
    if action in ('export', 'set_sessions_hidden'):
        unbounded = ('sessions',)
    elif action == 'export_account' and payload.get('kind') in ('moments','favorites'):
        unbounded = ('ids', 'exclude_ids')
    else:
        unbounded = ()
    if unbounded:
        payload = {key:value for key,value in payload.items() if key not in unbounded}
    if len(json.dumps(payload)) > 100000:
        raise ValueError('请求过大')


def session_sort(value):
    if not isinstance(value,dict) or value.get('field') not in SORT_FIELDS or value.get('order') not in ('asc','desc'):
        raise ValueError('会话排序选项无效')
    return {'field':value['field'],'order':value['order']}


def library_path_key(library):
    if not library:
        return None
    if library.get('demo'):
        return 'demo'
    account = library.get('account_dir')
    path = account or library.get('root')
    if not isinstance(path, str) or not path:
        return None
    scope = 'account' if account else 'archive'
    normalized = os.path.normcase(os.path.abspath(path))
    return hashlib.sha256(f'{scope}\0{normalized}'.encode('utf-8')).hexdigest()


def session_scope(library):
    # A refresh creates a new folder. Prefer the account, then the local archive identity.
    return incremental.owner(library or {}) or library_path_key(library)


def export_selection_key(library):
    path = library_path_key(library)
    if not path or library.get('demo'):
        return path
    identity = incremental.owner(library) or library.get('backup_id')
    return hashlib.sha256(f'{path}\0{identity}'.encode()).hexdigest() if identity else None


def backup_id(data):
    # Unidentified local imports can be replaced in-place. Use already loaded
    # contacts and file metadata, never the bodies of messages or attachments.
    digest = hashlib.sha256()
    for uid in sorted(data.contacts):
        digest.update(uid.encode() + b'\0')
    for rel, con in sorted(data._conns.items()):
        if con in data.msg_dbs or Path(rel).name in ('session.db', 'contact.db'):
            path = Path(data.root) / rel
            for file in (path, path.with_name(path.name + '-wal')):
                if file.is_file():
                    info = file.stat()
                    digest.update(f'{file.name}\0{info.st_size}:{info.st_mtime_ns}\0'.encode())
    return digest.hexdigest()


SESSION_PREFERENCES = {'hidden_sessions':session_scope, 'last_export_selections':export_selection_key}


def task_category(task):
    category=task.get('category') or task.get('format')
    if category in ('moments','stickers','favorites'):return category
    return 'sessions' if task.get('kind') in ('export','connect') else 'other'


class Cancelled(Exception):
    pass


def atomic_json(path, data):
    atomic_write_bytes(path, json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8'))


def options_from(payload):
    result = {'query': str(payload.get('query', '')).strip(), 'kind': payload.get('kind', 'all')}
    result.update(export_preferences(payload))
    if result['kind'] not in ('all','text','image','voice','video','file','link','system'):
        raise ValueError('消息类型不受支持')
    start = payload.get('start')
    if payload.get('timeRange') == 'recent':
        today = datetime.now(WECHAT_TIME_ZONE).date()
        year, month = divmod(today.year * 12 + today.month - 1 - 3, 12)
        month += 1
        start = today.replace(year=year, month=month, day=min(today.day, monthrange(year, month)[1])).isoformat()
    for key, value, tail in [('start', start, 'T00:00:00'), ('end', payload.get('end'), 'T23:59:59')]:
        if value:
            value=str(value)
            normalized=value[:16]+(':00' if key=='start' else ':59') if 'T' in value else value[:10]+tail
            result[key] = int(datetime.fromisoformat(normalized).replace(
                tzinfo=WECHAT_TIME_ZONE).timestamp())
    # Keep the inclusive bounds used by existing archives, including fractional seconds.
    if 'end' in result:
        result['end'] = math.nextafter(result['end'] + 1, -math.inf)
    if result.get('start', 0) > result.get('end', 10**12):
        raise ValueError('开始日期不能晚于结束日期')
    return result


class Service:
    def __init__(self, assets, root=None, desktop=False):
        self.assets = Path(assets)
        self.root = Path(root) if root else app_data_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root/'config.json'
        self._config_file = ConfigFile(self.config_path, desktop)
        try:
            self._initialize(self._config_file.load())
        except BaseException:
            self._config_file.close()
            raise

    def _initialize(self, saved):
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='archive-jobs')
        self.events = {}
        self.accounts = {}
        self._moments_preview_cache={}
        self._session_snapshot = None
        self._library_epoch = 0
        self._incremental = {}
        self._storage_epoch = 0
        self._startup_reconnect_done = False
        self._startup_reconnect_result = None
        self._updating=False
        self._closed=False
        self._maintenance=False
        self._cache_readers=0
        self._storage_timer=None
        self.config = {'theme':'light', 'accent':'violet', 'export_dir': str(Path.home()/'Documents'/APP_NAME/'exports'),
                       'library': None, 'tasks': []}
        self.config.update(saved)
        if self.config.get('theme') not in ('light', 'dark'):
            self.config['theme'] = 'light'
        if not isinstance(self.config.get('export_dir'), str) or not self.config['export_dir']:
            self.config['export_dir'] = str(Path.home()/'Documents'/APP_NAME/'exports')
        tasks = self.config.get('tasks')
        self.config['tasks'] = [task for task in tasks if isinstance(task, dict)
                                and all(isinstance(task.get(key), str) for key in ('id', 'kind', 'status'))] if isinstance(tasks, list) else []
        for field in SESSION_PREFERENCES:
            selections = self.config.get(field)
            self.config[field] = {
                key: list(dict.fromkeys(uid for uid in values if isinstance(uid, str) and uid))
                for key, values in selections.items() if isinstance(values, list)
            } if isinstance(selections, dict) else {}
        library = self.config.get('library')
        if not isinstance(library, dict) or not any(isinstance(library.get(key), str) for key in ('root', 'account_dir')):
            self.config['library'] = None
        else:
            if not isinstance(library.get('root'), str):
                library['root'] = ''
            if not isinstance(library.get('name'), str):
                library['name'] = Path(library['root']).name or '本地归档'
            if not isinstance(library.get('profile'), dict):
                library['profile'] = {}
            for field in ('wxid','account_dir','assets_root','media_dir','assets_revision','media_revision','finder_account','backup_id'):
                if field in library and not isinstance(library[field], str):
                    library.pop(field)
            for field in ('wxid','name'):
                if not isinstance(library['profile'].get(field), str):
                    library['profile'].pop(field, None)
            # Upgrade a known live account only. A path-only import could now belong to someone else.
            if library.get('account_dir') and incremental.owner(library):
                previous = self.config['last_export_selections']
                old = library_path_key(library)
                if old in previous:
                    previous.setdefault(export_selection_key(library), previous.pop(old))
        if not isinstance(self.config.get('storage_dir'), str):
            self.config.pop('storage_dir', None)
        history = self.config.get('storage_history')
        self.config['storage_history'] = [path for path in history if isinstance(path, str) and path] if isinstance(history, list) else []
        self._storage_history_pending = bool(self.config['storage_history'])
        if not storage.valid_limit(self.config.get('storage_limit_gb')):
            self.config['storage_limit_gb'] = 0
        self._startup_storage_limit = self.config['storage_limit_gb']
        legacy_export=str(Path.home()/'Documents'/'WeChatExporter'/'exports')
        if os.path.normcase(os.path.normpath(self.config['export_dir']))==os.path.normcase(os.path.normpath(legacy_export)):
            self.config['export_dir']=str(Path.home()/'Documents'/APP_NAME/'exports')
        for task in self.config['tasks']:
            # Recover usable task history without letting one broken entry block startup.
            if 'files' in task:
                files = task['files']
                if not isinstance(files, list) or not all(isinstance(f, dict) and isinstance(f.get('name'), str)
                                                          and isinstance(f.get('path'), str) for f in files):
                    task.pop('files')
                    task.pop('incremental', None)
            if 'folder' in task and not isinstance(task['folder'], str):
                task.pop('folder')
            if 'session_progress' in task:
                rows = task['session_progress']
                task['session_progress'] = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
            if not isinstance(task.get('finished_at', 0), (int,float)):
                task.pop('finished_at')
            if task['status'] in ('queued','running'):
                task.update(status='interrupted', detail='上次运行已中断，请重新创建任务。')
        self.library = self.config.get('library')
        if not isinstance(self.config.get('storage_id'), str) or not self.config['storage_id']:
            self.config['storage_id'] = uuid.uuid4().hex
        self.storage_root = self.root.resolve()
        self.storage_warning = ''
        try:
            configured_root = self.config.get('storage_dir')
            if configured_root:
                self.storage_root = storage.managed_root(self, Path(configured_root).absolute())
        except (OSError, ValueError):
            self.storage_warning = '设置的缓存目录暂不可用，请连接原磁盘后再使用缓存或迁移。'
        self._demo_previous = None
        try:self.config['session_sort']=session_sort(self.config.get('session_sort'))
        except ValueError:self.config['session_sort']={'field':'lastActivity','order':'desc'}
        if not isinstance(self.config.get('accent'),str) or self.config['accent'] not in ACCENT_IDS:self.config['accent']='violet'
        self.config['image_recovery_skip_help']=self.config.get('image_recovery_skip_help') is True
        self.config['storage_limit_help_hidden']=self.config.get('storage_limit_help_hidden') is True
        self.config['moments_timeline_help_hidden']=self.config.get('moments_timeline_help_hidden') is True
        self.config['favorites_help_hidden']=self.config.get('favorites_help_hidden') is True
        seen=self.config.get('tutorials_seen')
        self.config['tutorials_seen']={kind:seen.get(kind,'') if isinstance(seen,dict) and isinstance(seen.get(kind),str) else ''
                                      for kind in ('app','moments','stickers','favorites')}
        self.config.pop('asset_tutorials',None)
        self.config.pop('app_onboarding_seen',None)
        # Capture before the frontend marks the tutorial as shown. The first
        # process must stay manual even after closing/reloading its tutorial.
        self._startup_reconnect_allowed = self.config['tutorials_seen']['app']==TUTORIAL_REVISION
        from .online import OnlineChannel
        self.online=OnlineChannel(self)
        self.scheduler=Scheduler(self)
        if self._startup_storage_limit or self._storage_history_pending:
            self._schedule_storage_check(10)

    def appearance(self):return palette(self.config['theme'],self.config['accent'])

    def export_theme(self):
        with self.lock:return {'mode':self.config['theme'],'accent':self.config['accent']}

    def save(self):
        with self.lock:
            finished = [t for t in self.config['tasks'] if t['status'] not in ('queued', 'running')]
            if len(finished) > 80:
                finished.sort(key=lambda t: t.get('finished_at', 0))
            keep = {t['id'] for t in finished[-80:]}
            tasks = [t for t in self.config['tasks'] if t['status'] in ('queued', 'running') or t['id'] in keep]
            self._config_file.save(atomic_json, {**self.config, 'tasks': tasks}, self._closed)
            self.config['tasks'] = tasks
            tracked = {t['id'] for t in self.config['tasks']}
            self.events = {key: event for key, event in self.events.items() if key in tracked}

    def archive(self, library=None, *, identity_from=None):
        with self.lock:
            lib = library or self.library
            snapshot = self._session_snapshot
            cache_root = self.storage_root
        if not lib:
            raise ValueError('请先连接微信、打开备份，或进入演示模式。')
        if not lib.get('demo') and not lib.get('root'):
            raise ValueError('聊天快照不可用，请重新连接微信。')
        if lib.get('demo'):
            return DemoArchive()
        ids = snapshot.names.keys() if snapshot and snapshot.root == lib['root'] else None
        return Archive(lib, cache_root=cache_root, identity_from=identity_from, session_ids=ids)

    @contextmanager
    def cache_access(self):
        with self.lock:
            if self._closed or self._updating:
                raise ValueError('软件正在退出或准备更新，请稍候。')
            if self._maintenance:
                raise ValueError('正在管理缓存，请稍后读取资源。')
            self._cache_readers += 1
        try:
            yield
        finally:
            with self.lock:
                self._cache_readers -= 1

    @contextmanager
    def read_archive(self, library=None):
        with self.cache_access():
            archive = self.archive(library)
            try:
                yield archive
            finally:
                archive.close()

    def avatar(self,url):
        with self.cache_access():
            if not isinstance(url,str) or len(url)>4096:return {'url':''}
            with self.lock:
                library = self.library or {}
                snapshot = self._session_snapshot
            root = library.get('root')
            cache = AvatarStore(None, self.storage_root/'avatar-cache',
                                Path(root).parent/'avatar-cache' if root and not library.get('demo') else None)
            if url.startswith('moect-avatar:'):
                from urllib.parse import unquote
                if not root or library.get('demo'):return {'url':''}
                identity=hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16]
                prefix='moect-avatar:'+identity+':'
                if not url.startswith(prefix):return {'url':''}
                username = unquote(url[len(prefix):])
                if snapshot and snapshot.root == root and username in snapshot.avatar_urls:
                    blob = snapshot_avatar(snapshot.avatar_sources, username)
                    if not blob:
                        blob = cache.url_blob(snapshot.avatar_urls[username], download=True)
                else:
                    with self.read_archive(library) as archive:
                        blob = archive.avatars.blob(username, download=True)
            else:
                if not avatar_host(url):return {'url':''}
                blob = cache.url_blob(url, download=True)
            return {'url':'data:'+image_type(blob)[1]+';base64,'+base64.b64encode(blob).decode() if blob else ''}

    def _assets_revision(self, expected=None):
        # Under self.lock. Image recovery changes previews, not which records are selected.
        revision = f"{self._library_epoch}:{(self.library or {}).get('assets_revision','')}"
        if expected is not None and expected != revision:
            raise ValueError('账号或资源快照已更换，请重新选择。')
        return revision

    def state(self):
        with self.lock:
            lib = self.library
            scope = session_scope(lib)
            hidden = self.config['hidden_sessions']
            return {'version':VERSION, 'theme':self.config['theme'],
                    'online':self.online.status(),
                    'session_sort':dict(self.config['session_sort']),
                    'session_scope':scope, 'hidden_session_count':len(hidden.get(scope, ())),
                    'hide_help_seen':scope in hidden,
                    'last_export_available':any(self._previous_sessions(scope)),
                    'accent':self.config['accent'],'accents':accent_choices(),'appearance':self.appearance(),
                    'export_dir':self.config['export_dir'],
                    'archive_options':public_options(self.config.get('archive_options')),
                    'image_recovery_skip_help':self.config['image_recovery_skip_help'],
                    'storage_dir':str(self.storage_root),'storage_warning':self.storage_warning,'storage_busy':self._maintenance,
                    'storage_limit_gb':self.config['storage_limit_gb'],
                    'storage_limit_help_hidden':self.config['storage_limit_help_hidden'],
                    'moments_timeline_help_hidden':self.config['moments_timeline_help_hidden'],
                    'favorites_help_hidden':self.config['favorites_help_hidden'],
                    'library':dict(name=lib.get('profile',{}).get('name') or lib['name'],
                                   profile=lib.get('profile',{}),demo=lib.get('demo', False),
                                   live=bool(lib.get('account_dir')),assets_revision=self._assets_revision(),
                                   data_revision=hashlib.sha256((lib.get('root','')+lib.get('assets_revision','')+lib.get('media_revision','')).encode()).hexdigest()[:16],
                                   imported_at=lib.get('imported_at','')) if lib else None,
                    'tasks': [self.public_task(t) for t in reversed(self.config['tasks'])]}

    def _previous_sessions(self, scope):
        previous = self.config['last_export_selections'].get(export_selection_key(self.library), ())
        hidden = self.config['hidden_sessions'].get(scope)
        if not previous or not hidden:
            return iter(previous)
        excluded = set(hidden)
        return (uid for uid in previous if uid not in excluded)

    def last_export_sessions(self):
        with self.lock:
            return list(self._previous_sessions(session_scope(self.library)))

    def relocate_session_preferences(self, previous):
        for field, identify in SESSION_PREFERENCES.items():
            before, after = identify(previous), identify(self.config.get('library'))
            saved = self.config[field]
            if before in saved and after and after != before:
                updated = saved.copy()
                updated[after] = updated.pop(before)
                self.config[field] = updated
            if field == 'hidden_sessions' and before and after and before != after:
                self.config['tasks'] = [dict(t, session_scope=after) if t.get('session_scope') == before else t
                                        for t in self.config['tasks']]

    def _hidden_for(self, scope, requested):
        hidden = self.config['hidden_sessions'].get(scope, ())
        if not hidden or self._session_snapshot:
            return hidden
        # A preview or export can arrive before the new list has loaded.
        tables = {Wx4Data.msg_table_for(uid) for uid in hidden}
        return [uid for uid in requested if Wx4Data.msg_table_for(uid) in tables]

    @staticmethod
    def public_task(t):
        result={k:v for k,v in t.items() if k not in ('folder','files','session_progress','session_scope','finished_at')}
        if t.get('session_progress'):
            result['has_session_progress'] = True
        result['category']=task_category(t)
        files=t.get('files') or []
        if files:
            result['title']='、'.join(f['name'] for f in files)
            result.setdefault('format',files[0].get('format',''))
            result.setdefault('start_time',files[0].get('start_time'))
            result.setdefault('end_time',files[-1].get('end_time'))
        return result

    def session_stats(self, scope):
        # Compute on demand from retained successful tasks, never from display names.
        result = {}
        with self.lock:
            if not scope or scope != session_scope(self.library):
                return result
            for task in self.config['tasks']:
                if task.get('session_scope') != scope or task['status'] != 'completed':
                    continue
                for row in task.get('session_progress') or (task,):
                    uid = row.get('session')
                    if not uid or row.get('status') != 'completed':
                        continue
                    if self._session_snapshot:
                        uid = self._session_snapshot.resolve(uid)
                    key = ('group:' if uid.endswith('@chatroom') else 'friend:') + uid
                    stats = result.setdefault(key, dict(exportedMessageCount=0, successfulExportCount=0, lastSuccessfulExportAt=0))
                    stats['exportedMessageCount'] += row.get('added', row.get('count', 0))
                    stats['successfulExportCount'] += 1
                    stats['lastSuccessfulExportAt'] = max(stats['lastSuccessfulExportAt'], task.get('finished_at', 0))
        return result

    def task_session_progress(self, payload):
        job_id = payload.get('id')
        offset = payload.get('offset', 0)
        if not isinstance(job_id, str) or type(offset) is not int or offset < 0:
            raise ValueError('批量任务分页参数无效')
        limit = 40
        with self.lock:
            task = next((t for t in self.config['tasks'] if t['id'] == job_id), {})
            saved = task.get('session_progress')
            rows = saved if isinstance(saved, list) else []
            result = []
            parent_status = task.get('status')
            for row in rows[offset:offset+limit]:
                if not isinstance(row, dict):
                    continue
                item = dict(row)
                item.pop('session',None)
                if parent_status in ('failed', 'cancelled', 'interrupted'):
                    if item.get('status') == 'completed':
                        item['status'] = 'discarded'
                    elif item.get('status') in ('queued', 'running'):
                        item['status'] = 'interrupted' if parent_status == 'failed' else parent_status
                result.append(item)
        return {'rows':result, 'total':len(rows), 'limit':limit}

    def hydrate_profile(self,archive,lib):
        if isinstance(archive,Archive):
            profile = archive.profile()
            anonymous = not profile['wxid'] and not lib.get('finder_account')
            identity = backup_id(archive.data) if anonymous else None
            with self.lock:
                lib.update(profile=profile, wxid=profile['wxid'], name=profile['name'])
                if anonymous:
                    lib['backup_id'] = identity

    def _new_job(self, kind, title, *, packaging=None, **fields):
        with self.lock:
            if self._closed:raise ValueError('软件正在退出，请稍候。')
            if self._maintenance and kind not in ('storage_migrate', 'storage_cleanup'):
                raise ValueError('正在整理缓存位置，请等待存储任务完成。')
            if self.storage_warning and kind in ('connect', 'export', 'refresh_assets', 'recover_images'):
                raise ValueError(self.storage_warning)
            if self._updating:raise ValueError('正在准备软件更新，请稍候。')
            if kind != 'export' and sum(t['kind'] != 'export' and t['status'] in ('queued','running') for t in self.config['tasks']) >= 10:
                raise ValueError('任务队列已满，请等待当前任务完成。')
            job = dict(id=uuid.uuid4().hex, kind=kind, title=title, status='queued', progress=0,
                       detail='等待处理', count=0, created_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
                       demo=bool(self.library and self.library.get('demo')))
            job.update(fields)
            self.config['tasks'].append(job)
            self.events[job['id']] = threading.Event()
            if packaging is not None:
                previous = self.config.get('archive_options')
                self.config['archive_options'] = packaging
            try:
                self.save()
            except BaseException:
                self.config['tasks'].remove(job)
                self.events.pop(job['id'], None)
                if packaging is not None:
                    self.config['archive_options'] = previous
                raise
        return job

    def _submit_jobs(self, jobs):
        with self.lock:
            try:
                if self._closed:
                    raise RuntimeError('Service is closed')
                for job, work in jobs:
                    self.pool.submit(self._run, job, work)
            except RuntimeError as error:
                for job, _ in jobs:
                    self.events[job['id']].set()
                    job.update(status='cancelled', detail='任务未能进入处理队列，请重新创建。')
                    if job['kind'] in ('storage_migrate', 'storage_cleanup'):
                        self._maintenance = False
                self.save()
                raise ValueError('软件正在退出或任务队列暂不可用，请重新打开后重试。') from error

    def _run_export_batch(self, count, export_one, check, on_wait):
        return run_export_workers(range(count), export_one, check, on_wait)

    def _update(self, job, **values):
        with self.lock:
            if 'kind' in job and values.get('status') in ('completed','failed','cancelled'):
                job['finished_at'] = time.time_ns()//1_000_000
            job.update(values)

    def _check(self, job):
        event = self.events.get(job['id'])
        if self._closed or event is None or event.is_set():
            raise Cancelled()

    def _run(self, job, fn):
        if job['status'] == 'cancelled':
            return  # Stopped and saved before this worker became available.
        storage_epoch = self._storage_epoch
        try:
            with self.lock:
                self._check(job)
                self._update(job, status='running', detail='正在准备…')
            fn()
            self._update(job, status='completed', progress=100)
        except Cancelled:
            if job['kind'] == 'storage_migrate' and storage_epoch != self._storage_epoch:
                self._update(job, status='completed', progress=100, detail='已切换到新位置，旧缓存清理已停止。')
            else:
                detail = {
                    'storage_migrate':'已取消缓存迁移，继续使用原位置。',
                    'storage_cleanup':'已停止缓存清理。',
                    'export':'任务已取消，未完成的导出已清理。',
                }.get(job['kind'], '任务已取消。')
                self._update(job, status='cancelled', detail=detail)
        except Exception as exc:
            # Do not return tracebacks, key values or chat content to the UI.
            message = str(exc)
            if len(message) > 240 or any(s in message for s in ('enc_key','Traceback')):
                message = '处理失败，请检查数据目录和微信登录状态后重试。'
            self._update(job, status='failed', detail=message or type(exc).__name__)
            if isinstance(exc, ConnectionProblem):
                self._update(job, error_code=exc.code, diagnostic={**job.get('diagnostic', {}), **exc.details})
            elif isinstance(exc, PermissionError):
                self._update(job, error_code='access_denied', detail='读取或写入被系统拒绝，请检查目录权限及安全软件拦截。诊断文件可用于进一步排查。')
            elif isinstance(exc, OSError):
                self._update(job, error_code='io_error')
        finally:
            if job['kind'] in ('storage_migrate', 'storage_cleanup'):
                with self.lock:self._maintenance=False
            try:
                self.save()
            except OSError:
                self._update(job, error_code='state_save_failed',
                             detail=job['detail'] + ' 任务记录保存失败，请检查数据目录权限与可用空间。')

    def demo(self):
        with self.lock:
            if self.library and self.library.get('demo'):return self.state()
            self._demo_previous=self.library
            self._invalidate_connections()
            self.library = dict(name='演示归档', demo=True, wxid='demo_me', root='', imported_at='虚构数据')
        return self.state()

    def return_from_demo(self):
        with self.lock:
            if self.library and self.library.get('demo'):
                self._invalidate_connections()
                self.library=self._demo_previous
                self._demo_previous=None
        return self.state()

    def _invalidate_connections(self):
        """Called under lock: a stale worker must never restore a signed-out account."""
        self._library_epoch += 1
        self._moments_preview_cache.clear()
        self._session_snapshot = None
        self._incremental = {}
        self._startup_reconnect_result = None
        cancelled = False
        for task in self.config['tasks']:
            if task['kind'] in ('connect','refresh_assets','recover_images') and task['status'] in ('queued','running'):
                cancelled |= self._cancel_task(task)
        if cancelled:
            self.save()

    def _switch_archive(self, library):
        # Under self.lock. Do not expose a different account if saving the choice fails.
        previous = self.config['library']
        self.config['library'] = library
        try:
            self.save()
        except BaseException:
            self.config['library'] = previous
            raise
        self.library = library
        self._demo_previous = None
        self._invalidate_connections()

    def logout(self):
        with self.lock:
            self._switch_archive(None)
            self.accounts.clear()
        return self.state()

    def startup_reconnect(self):
        # WebView2 can reload its document while installing the native frame.
        # Make this operation once per process, rather than once per React mount.
        with self.lock:
            if self._startup_reconnect_done:return self._startup_reconnect_result or {'skipped':True}
            self._startup_reconnect_done=True
            if not self._startup_reconnect_allowed:return {'skipped':True}
            lib=self.library
            # A first installation, an imported backup, demo mode or an explicit
            # logout has no previously connected live account to refresh.
            if not lib or lib.get('demo') or not lib.get('account_dir'):
                return {'skipped':True}
            if any(t['kind']=='connect' and t['status'] in ('queued','running') for t in self.config['tasks']):
                return {'skipped':True}
            detected=self.detect()
            if not detected['running']:
                return {'notice':'请先打开并登录电脑微信，再连接并整理。'}
            wanted=os.path.normcase(os.path.abspath(lib['account_dir']))
            account_id=next((i for i,a in self.accounts.items()
                if os.path.normcase(os.path.abspath(a['path']))==wanted),None)
            # A manually selected data directory might be outside WeChat's
            # discovery roots. Reuse that exact directory, never another account.
            if not account_id and (Path(lib['account_dir'])/'db_storage').is_dir():
                account_id=self.add_storage(lib['account_dir'])['id']
            if not account_id:
                return {'notice':'未找到上次连接的微信数据目录，请重新选择账号。'}
            self._startup_reconnect_result=self.connect(account_id)
            return self._startup_reconnect_result

    def import_archive(self, path):
        with self.cache_access():
            epoch = self._library_epoch
            root = validate_root(path)
            lib = dict(name=Path(root).name or '本地归档', root=root, wxid='', imported_at=datetime.now().strftime('%Y-%m-%d %H:%M'))
            archive = self.archive(lib)
            try:
                if not archive.sessions():
                    raise ValueError('没有找到可浏览的会话。请检查备份是否完整。')
                self.hydrate_profile(archive,lib)
            finally:
                archive.close()
            with self.lock:
                if self._closed or epoch != self._library_epoch:
                    raise ValueError('数据来源已切换，请重新选择备份。')
                self._switch_archive(lib)
            return self.state()

    def reconnect(self):
        """Explicit refresh always creates a fresh snapshot of this exact account."""
        with self.lock:
            lib=self.library
            if not lib:raise ValueError('请先连接微信。')
            if lib.get('demo') or not lib.get('account_dir'):return {'reload':True}
            if any(t['kind'] in ('connect','refresh_assets','recover_images') and t['status'] in ('queued','running') for t in self.config['tasks']):
                raise ValueError('正在连接或整理微信，请等待当前任务完成。')
            if not self.detect()['running']:raise ValueError('请先打开并登录电脑微信。')
            wanted=os.path.normcase(os.path.abspath(lib['account_dir']))
            account_id=next((i for i,a in self.accounts.items() if os.path.normcase(os.path.abspath(a['path']))==wanted),None)
            if not account_id:account_id=self.add_storage(lib['account_dir'])['id']
            return self.connect(account_id)

    def detect(self):
        from wx4 import key, paths
        found = paths.list_account_dirs()
        self.accounts = {hashlib.sha256(a['db_storage'].encode()).hexdigest()[:16]: a for a in found}
        def label(i,a):
            lib=self.library or {}
            profile=lib.get('profile',{}) if lib.get('account_dir')==a['path'] else {}
            return {'id':i,'name':profile.get('name') or '微信账号',
                    'wxid':profile.get('alias') or a['wxid'], 'avatar_url':profile.get('avatar_url',''),
                    'connected':bool(lib.get('account_dir') and os.path.normcase(os.path.abspath(lib['account_dir']))==os.path.normcase(os.path.abspath(a['path'])))}
        return {'running':bool(key.find_weixin_processes()),
                'accounts':[label(i,a) for i,a in self.accounts.items()]}

    def add_storage(self, directory):
        from wx4 import paths
        found = paths.selected_account_dirs(directory)
        accounts = []
        for account in found:
            token = hashlib.sha256(account['db_storage'].encode()).hexdigest()[:16]
            self.accounts[token] = account
            accounts.append({'id':token,'name':'微信账号','wxid':account['wxid']})
        return accounts[0] if len(accounts) == 1 else {'accounts': accounts}

    def connect(self, account_id):
        with self.lock:
            if account_id not in self.accounts:
                raise ValueError('请重新检测并选择微信账号。')
            if any(t['kind']=='connect' and t['status'] in ('queued','running') for t in self.config['tasks']):
                raise ValueError('正在连接并整理微信，请等待当前任务完成。')
            account = dict(self.accounts[account_id])
            job = self._new_job('connect', '连接微信 · ' + account['dir_name'])
            job['demo'] = False
            epoch=self._library_epoch
        def check_connection():
            self._check(job)
            with self.lock:
                if epoch!=self._library_epoch:raise Cancelled()
        def work():
            from wx4 import key, decrypt
            check_connection()
            slot = self.storage_root/'archives'/account_id
            slot.mkdir(parents=True, exist_ok=True)
            keys_file = slot/'keys.json'
            self._update(job, progress=8, stage='keys', diagnostic=environment(key.find_weixin_processes()), detail='正在获取本机微信的读取凭据…')
            def key_progress(message):
                check_connection()
            ex = key.KeyExtractor(account['db_storage'], progress=key_progress,cancel=check_connection)
            ex.extract(save_to=str(keys_file))
            check_connection()
            keys = {k:v for k,v in key.load_keys(str(keys_file)).items() if not k.startswith('_')}
            if not keys:
                if not ex.db_files:
                    raise ConnectionProblem('所选账号目录没有可读取的微信 4.x 数据库，请检查数据位置和权限。', 'no_databases')
                denied = sum(bool(item.get('error')) for item in ex.stats.get('scan', []))
                if denied:
                    raise ConnectionProblem('检测到微信，但读取微信进程被拒绝。请以与微信相同的权限运行 Moect。', 'process_access_denied', {'denied_processes': denied})
                raise ConnectionProblem('未取得与所选数据库匹配的读取凭据。请确认登录账号与目录一致；当前微信版本也可能改变了凭据的内存布局，可导出诊断信息排查。恢复图片不会解决数据库连接问题。', 'no_matching_keys', {'database_count': len(ex.db_files)})
            destination = slot/('snapshot_'+job['id'][:12])
            self._update(job, progress=45, stage='snapshot', detail='正在创建本地聊天快照…')
            n = 0
            def dec_progress(message):
                nonlocal n
                check_connection(); n += 1
                self._update(job, progress=min(90, 45+int(45*n/max(1,len(keys)))), detail='正在整理聊天数据库…')
            try:
                res = decrypt.decrypt_all(keys, account['db_storage'], str(destination), progress=dec_progress,cancel=check_connection)
                check_connection()
                required = {'会话库': bool(list(destination.rglob('session.db'))), '消息库': bool(list(destination.rglob('message_*.db')))}
                missing = [name for name, present in required.items() if not present]
                if missing:
                    raise ConnectionProblem('连接后的快照缺少' + '、'.join(missing) + '。读取凭据可能不完整，或这些数据库未能复制解密；可导出诊断文件排查。',
                                            'snapshot_missing_databases', {'missing': missing, 'resolved_databases': len(keys),
                                            'failed_databases': len(res['failed']), 'skipped_databases': len(res.get('skipped', []))})
                try:
                    validate_root(destination)
                except ValueError as error:
                    raise ConnectionProblem('聊天快照未能通过数据库校验，请重新连接或导出诊断文件。',
                                            'snapshot_invalid', {'resolved_databases': len(keys), 'failed_databases': len(res['failed'])}) from error
                self._update(job, stage='load')
                lib = dict(name=account['dir_name'], root=str(destination), wxid=account['wxid'],
                           account_dir=account['path'], storage_root=str(self.storage_root), imported_at=datetime.now().strftime('%Y-%m-%d %H:%M'))
                archive = Archive(lib)
                try:
                    sessions = archive.sessions()
                    if not sessions: raise ValueError('快照中没有可用会话，请检查账号或重新同步。')
                    self.hydrate_profile(archive,lib)
                    self._update(job,title='连接微信 · '+lib['name'])
                finally: archive.close()
                failed = len(res['failed'])
                resolved={name.replace('\\','/') for name in keys}
                missing_media=sum(Path(item['rel']).name.startswith('media_') and item['rel'].replace('\\','/') not in resolved for item in ex.db_files)
                with self.lock:
                    check_connection()
                    self._library_epoch += 1
                    self._moments_preview_cache.clear()
                    self._session_snapshot = None
                    self._demo_previous = None
                    self.library = lib; self.config['library'] = lib
                self._update(job, diagnostic={**job.get('diagnostic',{}),'media_databases_missing':missing_media},
                             detail='已连接，找到 %d 个会话%s%s' % (len(sessions), ('；%d 个数据库未能处理' % failed) if failed else '',
                                ('；%d 个语音数据库尚无可用读取凭据，部分语音可能缺失' % missing_media) if missing_media else ''))
            except BaseException:
                shutil.rmtree(destination, ignore_errors=True)
                raise
        self._submit_jobs([(job, work)])
        return {'job':job['id']}

    def sessions(self):
        with self.lock:
            lib, epoch = self.library, self._library_epoch
        with self.read_archive(lib) as archive:
            self.hydrate_profile(archive,lib)
            rows = archive.sessions()
            sources, urls = (), {}
            if isinstance(archive, Archive):
                sources = archive.avatars.snapshot_sources()
                urls = {row['username']: archive.data.avatar_of(row['username']) for row in rows
                        if row['avatar_url'].startswith('moect-avatar:')}
            # Keep the complete snapshot for archive validation and recovering hidden names.
            names = {row['username']:row.get('display') or row['username'] for row in rows}
            with self.lock:
                scope = session_scope(lib)
                if epoch != self._library_epoch or scope != session_scope(self.library):
                    return []
                snapshot = self._session_snapshot = SessionSnapshot(lib.get('root', ''), names, sources, urls)
                for field, identify in SESSION_PREFERENCES.items():
                    key = identify(lib)
                    ids = self.config[field].get(key)
                    if ids and any(uid not in names for uid in ids):
                        self.config[field][key] = list(dict.fromkeys(map(snapshot.resolve, ids)))
                hidden = set(self.config['hidden_sessions'].get(scope, ()))
            return [row for row in rows if row['username'] not in hidden] if hidden else rows

    def _check_session_scope(self, expected=None, session=None):
        # Under self.lock. The same conversation ID may exist in several accounts.
        scope = session_scope(self.library)
        if expected is not None and expected != scope:
            raise ValueError('当前账号已更换，请重新选择会话。')
        if session and self._session_snapshot:
            session = self._session_snapshot.resolve(session)
        if session and session in self._hidden_for(scope, (session,)):
            raise ValueError('会话已隐藏，请先在设置的隐藏列表中恢复。')
        return scope

    def hidden_sessions(self, expected_scope=None):
        with self.lock:
            scope = self._check_session_scope(expected_scope)
            stored = self.config['hidden_sessions'].get(scope, ())
            names = self._session_snapshot.names if self._session_snapshot else {}
            return [dict(username=uid, display=names.get(uid) or uid, missing=uid not in names) for uid in stored]

    def set_sessions_hidden(self, payload):
        ids, hide = payload.get('sessions'), payload.get('hidden')
        if (type(hide) is not bool or not isinstance(ids, list) or not ids
                or not all(isinstance(uid, str) and uid for uid in ids)):
            raise ValueError('请先选择会话。')
        with self.lock:
            scope = self._check_session_scope(payload.get('scope') or '')
            saved = self.config['hidden_sessions']
            current = saved.get(scope, ())
            selected = set(ids)
            if hide:
                if not self._session_snapshot or not selected.issubset(self._session_snapshot.names):
                    raise ValueError('会话列表已变化，请刷新后重新选择。')
                updated = list(dict.fromkeys([*current, *ids]))
            else:
                if not selected.issubset(current):
                    raise ValueError('隐藏列表已变化，请重新打开。')
                updated = [uid for uid in current if uid not in selected]
            # An empty saved list also remembers that this account has seen the introduction.
            self.config['hidden_sessions'] = {**saved, scope: updated}
            try:
                self.save()
            except BaseException:
                self.config['hidden_sessions'] = saved
                raise
            return self.state()

    @contextmanager
    def _read_session(self, session, scope):
        with self.lock:
            library, epoch = self.library, self._library_epoch
            scope = self._check_session_scope(scope, session)
        with self.read_archive(library) as archive:
            if not archive.has_session(session):
                raise ValueError('会话不存在')
            yield archive, scope
        with self.lock:
            if epoch != self._library_epoch:
                raise ValueError('聊天快照已更新，请重新预览。')
            self._check_session_scope(scope, session)

    def messages(self, payload):
        session = payload.get('session', '')
        with self._read_session(session, payload.get('scope')) as (archive, _):
            before=payload.get('before')
            if before is not None and (not isinstance(before,list) or len(before)!=3 or not all(isinstance(x,(int,float)) for x in before)):
                raise ValueError('分页参数无效')
            return archive.page(session, options_from(payload), before=before)

    def qce_preview(self,payload):
        session=(payload.get('peer') or {}).get('peerUid','')
        page=max(1,min(int(payload.get('page',1)),10000000))
        limit=max(1,min(int(payload.get('limit',50)),200))
        flt=payload.get('filter') or {}
        options={'query':str(flt.get('query','')).strip(),'kind':'all'}
        if flt.get('startTime'): options['start'] = int(flt['startTime']) / 1000
        if flt.get('endTime'): options['end'] = math.nextafter((int(flt['endTime']) + 1) / 1000, -math.inf)
        with self._read_session(session, payload.get('scope')) as (archive, scope):
            if isinstance(archive,DemoArchive):
                rows=list(archive.messages(session,options,descending=True));total=len(rows)
                rows=rows[(page-1)*limit:page*limit]
            else:rows,total=archive.numbered_page(session,options,page,limit)
            result=[]
            avatars={}
            real = isinstance(archive, Archive)
            for m in rows:
                rich=dict(m.get('extra',{}))
                if real and (m.get('kind') in ('image', 'emoji', 'voice') or is_flac_message(m)):
                    rich['media'] = {'scope': scope, 'session': session, 'shard': m['shard'], 'local_id': m['local_id'],
                                     'server_id': str(m['server_id']), 'kind': m['kind']}
                if m.get('kind')=='chatrecord' and real:
                    rich['forward']=clean(build_forward(archive.data,m,limit=1500))
                sender=m['sender_wxid']
                if real and sender not in avatars:
                    avatars[sender]=archive.avatars.ui(sender)
                result.append(dict(msgId='%s_%s_%s'%(m['shard'],m['local_id'],m['server_id']),
                                   msgSeq=m['local_id'],msgTime=m['create_time'],
                                   senderUid=sender,senderUin='',
                                   senderAvatar=avatars.get(sender,''),
                                   isSystem=is_system_message(m),
                                   richContent=rich,
                                   elements=[{'textElement':{'content':m['text']}}],
                                   peerUin=session,chatType=2 if session.endswith('@chatroom') else 1,
                                   sendType=1 if m['is_sender'] else 0,subMsgType=0,
                                   sendMemberName=m['sender'],sendNickName=m['sender']))
            return dict(messages=result,totalCount=total,currentPage=page,totalPages=max(1,(total+limit-1)//limit),hasNext=page*limit<total,fetchedAt=datetime.now().isoformat())

    def preview_media(self, payload):
        from .media_preview import preview
        with self.lock:
            if payload.get('session'):
                self._check_session_scope(payload.get('scope'), payload['session'])
            if payload.get('kind') == 'moment_image':
                self._assets_revision(payload.get('assetsRevision'))
            if self.storage_warning:
                raise ValueError(self.storage_warning)
            library = dict(self.library or {})
            epoch = self._library_epoch
            if not library or library.get('demo'):
                raise ValueError('请先连接微信归档。')
        def check():
            with self.lock:
                if epoch != self._library_epoch or self._closed:
                    raise Cancelled()
        with self.read_archive(library) as archive:
            if payload.get('kind') == 'moment_image':
                from .account_exporting import local_moment_image
                result = local_moment_image(archive, library, payload, check)
            else:
                result = preview(archive, library, payload, self.storage_root/'previews', check)
            check()
            return result

    def _finish_export_files(self, job, result, staging, output, folder_name, packaging, password, source_bytes,
                             *, batch=False):
        self._check(job)
        check = lambda: self._check(job)
        files = list(archive_files(staging, check)) if packaging.get('zip') else None
        sizes = folder_sizes(staging, check, files=files)
        sizes.update(source_db_bytes=source_bytes, source_scope='account_databases')
        packed = output/('.partial_' + job['id'] + '.zip')
        try:
            if packaging.get('zip'):
                start = job['progress']
                package_folder(staging, packed, password, check,
                               lambda message: self._update(job, detail=message),
                               progress=lambda fraction: self._update(job, progress=int(start+(99-start)*fraction)),
                               root_name=folder_name if batch else None, files=files)
                with self.lock:
                    self._check(job)
                    target = unused_folder(output, folder_name, '.zip')
                    try:
                        os.rename(packed, target)
                    except FileExistsError:
                        target = output/(folder_name + '_' + job['id'] + '.zip')
                        os.rename(packed, target)
                result['path'] = str(target)
                folder = output
                sizes['archive_bytes'] = target.stat().st_size
            else:
                with self.lock:
                    self._check(job)
                    folder = unused_folder(output, folder_name)
                    os.rename(staging, folder)
                result['path'] = str(folder/Path(result['path']).relative_to(staging))
            return folder, sizes
        finally:
            packed.unlink(missing_ok=True)

    def cancel_incremental_preview(self, request):
        with self.lock:
            if request and request == self._incremental.get('request'):
                self._incremental = {}

    def _inspect_incremental(self, library, folder, check):
        # Shared by the interactive preview and scheduled updates.
        with self.read_archive(library) as archive:
            entry = incremental.locate(folder)
            with self.lock:
                if any(t['status'] in ('queued','running') and t.get('folder') == str(entry.parent)
                       for t in self.config['tasks']):
                    raise ValueError('这份归档正在更新，请在任务记录中查看进度。')
            return incremental.inspect(entry, library, archive, check)

    def preview_incremental(self, job_id=None, *, folder=None, request=None):
        with self.lock:
            library = dict(self.library or {})
            if not incremental.owner(library):
                raise ValueError('请先连接原账号，或打开包含账号信息的聊天快照。')
            if folder is None:
                task = next((t for t in self.config['tasks'] if t['id'] == job_id), None)
                if not task or not task.get('incremental'):
                    raise ValueError('请选择可增量更新的 HTML 归档。')
                folder = self.task_file(job_id).parent
            epoch = self._library_epoch
            token = uuid.uuid4().hex
            self._incremental = {'token':token, 'request':request}

        def check():
            if self._closed or epoch != self._library_epoch or self._incremental.get('token') != token:
                raise ValueError(incremental.STALE)

        plan = self._inspect_incremental(library, folder, check)
        result = incremental.preview(plan, token)
        with self.lock:
            check()
            self._incremental = dict(plan, token=token, epoch=epoch, request=request) if result['added'] else {}
        return result

    def start_incremental(self, token, direction='both'):
        # The browser can choose the direction, never a path or a session.
        with self.lock:
            plan = self._incremental
            if (not token or token != plan.get('token') or plan.get('epoch') != self._library_epoch
                    or direction not in ('before', 'after', 'both')):
                raise ValueError(incremental.STALE)
            self._incremental = {}
            library = dict(self.library or {})
            if incremental.owner(library) != plan['account']:
                raise ValueError(incremental.STALE)
            return self._queue_incremental(plan, direction, library)

    def _queue_incremental(self, plan, direction, library, **fields):
        """Queue an update for an inspected plan. `fields` are extra task fields, e.g. `scheduled`."""
        with self.lock:
            selected = incremental.selected(plan, direction)
            if not selected:
                raise ValueError('当前快照在所选范围内没有新增消息。')
            entry, batch = plan['path'], plan['batch']
            added = sum(row[direction] for row in selected)
            title = f'批量增量更新 · {len(selected)} 个会话' if batch else '增量更新 · ' + selected[0]['manifest']['name']
            children = [dict(name=row['manifest']['name'], session=row['manifest']['session'], status='queued', scanned=0, count=0, total=row[direction])
                        for row in selected]
            details = dict(session_progress=children) if batch else dict(session=selected[0]['manifest']['session'])
            job = self._new_job('export', title, format='html', session_total=len(selected),
                                folder=str(entry.parent), session_scope=plan['account'], **details, **fields)

        def check():
            self._check(job)
            if plan['epoch'] != self._library_epoch:
                raise ValueError(incremental.STALE)

        def work():
            check()
            self._update(job, progress=3, detail='正在核对历史消息…')
            written = 0
            media = identities = None

            def update_one(index):
                check()
                row = selected[index]
                previous = row['manifest']
                incremental.checked_index(row)
                child = children[index]
                self._update(child, status='running')
                session = dict(display=previous['name'], username=previous['session'])
                tracker = incremental.HtmlUpdate(plan['account'], previous, direction, row['before'])
                options = dict(previous['export_options'], format='html', _theme=previous['theme'], kind='all', query='')
                if direction == 'before' and 'end' in previous['filters']:
                    options['end'] = previous['filters']['end']
                last = 0.0

                def progress(_, count):
                    nonlocal last, written
                    if count == child['count']:
                        return
                    now = time.monotonic()
                    if count < child['total'] and now - last < 0.2:
                        return
                    last = now
                    with self.lock:
                        written += count - child['count']
                        child.update(scanned=count, count=count)
                        self._update(job, count=written, progress=min(88, 8 + 80*written//added),
                                     detail=f'正在补充消息 {written:,} / {added:,} 条…')

                folder = Path(temp)/str(index)
                folder.mkdir()
                with closing(self.archive(library, identity_from=identities)) as archive:
                    result = export_session(archive, session, options, folder, self.assets, lambda _: check(), check,
                                            scan_progress=progress, batch=batch, batch_media=media, html_update=tracker)
                if tracker.source.checkpoint() != row['source'].checkpoint(direction) or result['count'] != row[direction]:
                    raise ValueError(incremental.STALE)
                row['manifest'] = tracker.manifest
                self._update(child, status='completed')
                return row, Path(result['path']).parent, tracker.group

            with tempfile.TemporaryDirectory(dir=entry.parent, prefix='.moect-', ignore_cleanup_errors=True) as temp:
                if len(selected) > 1:
                    with self.read_archive(library) as shared, tempfile.TemporaryDirectory(prefix='moect-batch-media-') as scratch:
                        identities, media = shared.data, BatchMediaIndex(scratch)
                        order = sorted(range(len(selected)), key=lambda i:selected[i][direction], reverse=True)
                        changes = list(self._run_export_batch(len(order), lambda i:update_one(order[i]), check,
                                       lambda:self._update(job, detail='系统负载较高，等待可用资源…')))
                else:
                    changes = [update_one(0)]
                self._update(job, progress=92, detail='正在整理归档目录…')
                views = [row['manifest'] for row in plan['rows']]
                summary = Counter()
                for view in views:
                    summary.update(view['resource_summary'])
                count = sum(view['count'] for view in views)
                first = min(v['chunks'][0]['start_time'] for v in views if v['chunks'])
                last = max(v['chunks'][-1]['end_time'] for v in views if v['chunks'])
                result = dict(path=str(entry), format='html', count=count, resource_summary=dict(summary),
                              name=title, start_time=first, end_time=last)
                sizes = folder_sizes(entry.parent, check)
                incremental.recheck(plan, check)
                sizes.update(source_db_bytes=storage.source_database_bytes(library), source_scope='account_databases')
                with self.lock:
                    check()
                    sizes['bytes'] += incremental.publish(plan, changes)
                    for task in self.config['tasks']:
                        if task.get('incremental') and task.get('files') and task['files'][0]['path'] == str(entry):
                            task.pop('incremental', None)
                    self._update(job, files=[result], incremental=True, added=added,
                                 count=count, start_time=first, end_time=last, resource_summary=dict(summary),
                                 size_info=sizes, session_exported=len(selected),
                                 detail=f'已新增 {added:,} 条消息，归档共 {count:,} 条')

        self._submit_jobs([(job, work)])
        return {'job':job['id']}

    def export(self, payload):
        with self.lock:
            library = dict(self.library or {})
            scope = self._check_session_scope(payload.get('scope'))
            requested = payload.get('sessions') or []
            if not isinstance(requested, list) or any(not isinstance(value, str) for value in requested):
                raise ValueError('会话选择无效')
            hidden = self._hidden_for(scope, requested)
            epoch, storage_epoch = self._library_epoch, self._storage_epoch
        if not library: raise ValueError('请先连接数据')
        fmt=payload.get('format','html')
        if not isinstance(fmt,str) or fmt not in FORMATS: raise ValueError('不支持此格式')
        selection_key = export_selection_key(library)
        with self.read_archive(library) as archive:
            wanted = set(requested).difference(hidden)
            sessions=[s for s in archive.sessions() if s['username'] in wanted]
        if not sessions: raise ValueError('请先选择至少一个会话')
        options=options_from(payload); options.update(format=fmt,demo=library.get('demo',False),_theme=self.export_theme())
        packaging, password = export_options(self.config.get('archive_options'), payload)
        source_bytes = storage.source_database_bytes(library)
        count = len(sessions)
        batch = count > 1
        account = incremental.owner(library) if incremental.eligible(options, packaging) else None
        title = f'批量导出 · {count:,} 个会话' if batch else sessions[0]['display']
        if batch:
            folder_name = '批量导出_' + datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
        else:
            folder_name = export_folder_name(title, sessions[0]['username'])
        if options['demo']:
            folder_name += '_演示'
        with self.lock:
            if storage_epoch != self._storage_epoch:
                raise ValueError('缓存位置已更改，请重新提交导出。')
            if epoch != self._library_epoch or scope != session_scope(self.library):
                raise ValueError('账号或聊天快照已变化，请重新选择会话。')
            if not wanted.isdisjoint(self.config['hidden_sessions'].get(scope, ())):
                raise ValueError('部分会话已隐藏，请重新选择会话。')
            output=Path(self.config['export_dir']).resolve()
            children = [dict(name=s['display'], session=s['username'], status='queued', scanned=0, count=0, total=None)
                        for s in sessions] if batch else []
            details = dict(session_progress=children) if batch else dict(session=sessions[0]['username'])
            job = self._new_job('export', title, packaging=packaging, format=fmt, demo=options['demo'],
                                start_time=options.get('start'), end_time=options.get('end'), session_total=count, session_scope=scope, **details)

        def check():
            self._check(job)

        def work():
            staging = output/('.partial_' + job['id'])
            staging.mkdir(parents=True, exist_ok=False)
            active = {}
            finished = {}
            failures = {}
            finished_messages = 0
            finished_units = 0
            # Opening and finalizing even an empty export has a small fixed cost.
            session_overhead = 20 if batch else 0
            totals = {}
            total_units = 0
            batch_media = None
            batch_identities = None

            def show_progress(detail):
                with self.lock:
                    done = len(finished) + len(failures)
                    scanned_units = finished_units + sum(value[0] for value in active.values())
                    percent = 6 + 82 * scanned_units // total_units
                    written = finished_messages + sum(value[1] for value in active.values())
                    prefix = f'会话 {done:,} / {count:,} · ' if batch else ''
                    self._update(job, progress=max(job['progress'], percent), count=written, detail=prefix + detail)

            def export_one(index):
                nonlocal total_units
                check()
                session = sessions[index]
                name = session['display']
                child = staging/f'{index+1:04d} {safe_name(name)[:36].rstrip(" .")}' if batch else staging
                child.mkdir(exist_ok=not batch)

                def update(scanned, written, detail):
                    with self.lock:
                        scanned = min(scanned, totals[index])
                        active[index] = (scanned, written)
                        if batch:
                            children[index].update(scanned=scanned, count=written)
                            if scanned == totals[index]:
                                children[index]['detail'] = detail
                            else:
                                children[index].pop('detail', None)
                        show_progress((name + ' · ' if batch else '') + detail)

                def resource_status(detail):
                    with self.lock:
                        if batch:
                            children[index]['detail'] = detail
                        show_progress((name + ' · ' if batch else '') + detail)

                try:
                    if batch:
                        self._update(children[index], status='running')
                    with closing(self.archive(library, identity_from=batch_identities)) as archive:
                        check()
                        if not batch:
                            self._update(job, progress=2, detail='正在统计待扫描的消息…')
                            totals[index] = archive.message_count(session['username'], options, check)
                            total_units = max(1, totals[index])
                        total = totals[index]
                        update(0, 0, '正在导出消息和附件…')
                        last_update = 0.0

                        def scan_progress(scanned, written):
                            nonlocal last_update
                            if scanned == total:
                                update(scanned, written, f'扫描完成，正在写入 {written:,} 条消息…')
                                return
                            now = time.monotonic()
                            if now - last_update >= 0.2:
                                last_update = now
                                update(scanned, written, f'已处理 {scanned:,} / {total:,} 条，已导出 {written:,} 条')

                        record = export_session(archive, session, options, child, self.assets, lambda _: check(), check,
                                                status=resource_status, scan_progress=scan_progress, batch=batch,
                                                batch_media=batch_media, html_update=incremental.HtmlUpdate(account) if account else None)
                    return index, record
                except (ValueError, sqlite3.Error):
                    if not batch:
                        raise
                    if child.resolve().parent == staging:
                        shutil.rmtree(child)
                    return index, None

            try:
                with ExitStack() as handles:
                    if batch:
                        self._update(job, progress=2, detail='正在统计待扫描的消息…')
                        with self.read_archive(library) as archive:
                            for index, session in enumerate(sessions):
                                check()
                                try:
                                    totals[index] = archive.message_count(session['username'], options, check)
                                except (ValueError, sqlite3.Error):
                                    failures[index] = session['display']
                                    self._update(children[index], status='failed')
                                else:
                                    self._update(children[index], total=totals[index])
                            share_media = hasattr(archive, 'data')
                            if isinstance(archive, Archive):
                                batch_identities = archive.data
                        total_units = sum(totals.values()) + session_overhead * count
                        finished_units = session_overhead * len(failures)
                        if share_media and totals:
                            temporary = handles.enter_context(tempfile.TemporaryDirectory(prefix='moect-batch-media-'))
                            batch_media = BatchMediaIndex(temporary)
                        # Start large conversations early but keep the user's folder order.
                        order = sorted(totals, key=totals.__getitem__, reverse=True)
                        reports = handles.enter_context(closing(self._run_export_batch(
                            len(order), lambda position: export_one(order[position]), check,
                            lambda: show_progress('系统负载较高，等待可用资源…')))) if order else ()
                    else:
                        reports = (export_one(0),)
                    for index, record in reports:
                        with self.lock:
                            active.pop(index, None)
                            if batch:
                                children[index].pop('detail', None)
                            finished_units += totals[index] + session_overhead
                            if record is None:
                                failures[index] = sessions[index]['display']
                                if batch:
                                    children[index]['status'] = 'failed'
                            else:
                                finished[index] = record
                                finished_messages += record['count']
                                if batch:
                                    child_status = 'no_match' if fmt == 'sqlite' and not record['count'] else 'completed'
                                    children[index].update(status=child_status, scanned=totals[index], count=record['count'])
                            show_progress('正在整理会话…')
                check()
                if not finished:
                    raise ValueError('所选会话均未能导出，请重新连接并检查聊天快照。')
                exported_indices = sorted(index for index, record in finished.items()
                                          if fmt != 'sqlite' or record['count'])
                records = [finished[index] for index in exported_indices]
                if fmt == 'sqlite':
                    if not records:
                        raise ValueError('没有符合当前筛选条件的消息。')
                    if finished_messages > 5_000_000:
                        raise ValueError('超出 Chatlog Web 可导入的消息数量，请缩小导出范围。')
                    self._update(job, progress=90, detail='正在整理 SQLite 归档…')
                    if batch:
                        entry = merge_sqlite_exports(staging, records, check)
                        for record in finished.values():
                            check()
                            shutil.rmtree(Path(record['path']).parent)
                    else:
                        entry = Path(records[0]['path'])
                    arrange_sqlite_media(staging, check)
                    if entry.stat().st_size > 2 * 1024**3:
                        raise ValueError('超出 Chatlog Web 的单库 2 GiB 上限，请缩小导出范围。')
                else:
                    export_index(staging, records, demo=job['demo'], theme=options['_theme'], directory=batch,
                                 failures=[failures[index] for index in sorted(failures)])
                    entry = staging/'index.html'
                summary = records[0]
                if batch:
                    stats = Counter()
                    for record in records:
                        stats.update(record.get('resource_summary', {}))
                    starts = [record['start_time'] for record in records if record.get('start_time') is not None]
                    ends = [record['end_time'] for record in records if record.get('end_time') is not None]
                    summary = dict(name=title, path=str(entry), format=fmt, count=finished_messages,
                                   start_time=min(starts, default=None), end_time=max(ends, default=None),
                                   resource_summary=dict(stats))
                summary.pop('sqlite_session', None)
                self._update(job, progress=90, detail='正在整理导出文件…')
                folder, sizes = self._finish_export_files(job, summary, staging, output, folder_name, packaging,
                                                          password, source_bytes, batch=batch)
                detail = f'已保存 {len(records):,} 个会话，共 {finished_messages:,} 条消息'
                if len(finished) > len(records):
                    detail += f'，{len(finished)-len(records):,} 个会话无匹配消息'
                if failures:
                    detail += f'，{len(failures):,} 个会话未导出，详见' + ('会话进度' if fmt=='sqlite' else '会话目录')
                with self.lock:
                    if selection_key:
                        self.config['last_export_selections'][selection_key] = list(dict.fromkeys(
                            sessions[index]['username'] for index in exported_indices))
                    self._update(job, folder=str(folder), files=[summary], count=finished_messages,
                                 session_failed=len(failures), session_exported=len(records), incremental=bool(account),
                                 start_time=summary.get('start_time'), end_time=summary.get('end_time'),
                                 resource_summary=summary.get('resource_summary', {}), size_info=sizes,
                                 compressed=bool(packaging.get('zip')), encrypted=bool(packaging.get('encrypt')), detail=detail)
            finally:
                if staging.exists() and staging.resolve().parent == output:
                    shutil.rmtree(staging, ignore_errors=True)

        self._submit_jobs([(job, work)])
        return {'job': job['id']}

    def _cancel_task(self, job):
        # Under self.lock. Storage jobs must release maintenance in the worker.
        event = self.events.get(job['id'])
        if event:
            event.set()
        if job['status'] == 'queued' and job['kind'] not in ('storage_migrate','storage_cleanup'):
            self._update(job, status='cancelled', detail='任务已取消。')
            return True
        return False

    def cancel(self, job_id):
        with self.lock:
            job = next((t for t in self.config['tasks'] if t['id'] == job_id), None)
            if job and self._cancel_task(job):
                self.save()
        return {'ok':True}

    def account_assets(self,payload):
        with self.cache_access():
            from .account_assets import StickerCatalog,MomentsCatalog,moment_selection
            with self.lock:
                self._assets_revision(payload.get('assetsRevision'))
                active_library=self.library
                library=dict(active_library or {})
            if not library or library.get('demo'):
                return {'available':False,'notice':'请先连接微信账号；演示模式不包含真实的表情包和朋友圈。'}
            kind=payload.get('kind')
            if kind=='stickers':return StickerCatalog(library).summary()
            if kind=='favorites':
                from .favorites import FavoriteCatalog
                dates=options_from({k:payload[k] for k in ('start','end') if k in payload})
                with self.read_archive(library) as archive:
                    return FavoriteCatalog(library,archive.data.name_of).summary({**payload,'_start':dates.get('start'),'_end':dates.get('end')})
            if kind!='moments':raise ValueError('不支持的资源类型')
            from .account_exporting import local_moments_previews
            dates=options_from({k:payload[k] for k in ('start','end') if k in payload})
            start,end=dates.get('start'),dates.get('end')
            page=payload.get('page',1)
            if type(page) is not int or page<1:raise ValueError('朋友圈页码无效。')
            defer=payload.get('deferThumbnails') is True
            scope=payload.get('scope','self')
            query=(library.get('root'),library.get('wxid'),library.get('account_dir'),scope,
                   payload.get('authorId','') if scope=='account' else '',start,end)
            cache=self._moments_preview_cache
            with self.lock:
                previous=next((entry for entry in reversed(cache.values()) if entry.query==query),None)
            with ExitStack() as stack:
                archive=None
                def get_archive():
                    nonlocal archive
                    if archive is None:
                        archive=stack.enter_context(closing(self.archive(library)))
                    return archive

                if previous:
                    owner=previous.owner
                    selection=previous.result['selection']
                    catalog=MomentsCatalog(library,owner,scope,selection['author_id'])
                    revision=catalog.revision(start,end)
                    if revision!=previous.result['revision']:previous=None
                if not previous:
                    data=get_archive().data
                    owner=data.wxid
                    selection=moment_selection(payload,owner,data.contacts,allow_empty=True)
                    catalog=MomentsCatalog(library,owner,scope,selection['author_id'])
                    revision=catalog.revision(start,end)
                expected=payload.get('momentRevision')
                if expected is not None and expected!=revision:raise ValueError(catalog.STALE)
                key=revision,page
                with self.lock:
                    cached=cache.get(key)
                    if cached and cached.query==query and (defer or not cached.result.get('pendingThumbnails')):
                        return cached.result

                result=catalog.summary(start,end,previous.names.get if previous else data.name_of,
                    page=page,index=previous.index if previous else None,
                    render_previews=None if defer else lambda posts:local_moments_previews(get_archive(),library,posts))
                if revision!=catalog.revision(start,end):raise ValueError(catalog.STALE)
                result.update(selection=selection,revision=revision)
                # The UI retains completed image requests. Keep its quick page responses
                # free of base64 data, sharing one row index and author map per filter.
                if expected is not None or not result['available']:return result
                if defer and any(post['image_count'] for post in result['posts']):
                    result['pendingThumbnails']=True
                names=previous.names if previous else {a['uid']:a['name'] for a in result['authors']}
                with self.lock:
                    if self.library is active_library:
                        cache[key]=MomentPage(query,owner,catalog.index,names,result)
                        if len(cache)>4:cache.pop(next(iter(cache)))
                return result

    def recover_images(self):
        from .image_recovery import recover_local_images
        with self.lock:
            library = dict(self.library or {})
            epoch = self._library_epoch
            if not library.get('account_dir') or library.get('demo'):
                raise ValueError('请先连接本机微信账号，再恢复图片读取。')
            if any(t['kind'] in ('connect', 'refresh_assets', 'recover_images') and t['status'] in ('queued', 'running') for t in self.config['tasks']):
                raise ValueError('正在整理微信或恢复图片，请等待当前任务完成。')
            job = self._new_job('recover_images', '恢复图片读取')
        def check():
            self._check(job)
            with self.lock:
                if epoch != self._library_epoch or not self.library or self.library.get('root') != library.get('root'):
                    raise Cancelled()
        def work():
            def status(message):
                self._update(job, detail=message, progress=min(90, job['progress'] + 10))
            with self.read_archive(library) as archive:
                result = recover_local_images(archive.data, check, status)
            with self.lock:
                check()
                self._moments_preview_cache.clear()
                self.library = {**self.library, 'media_revision': job['id']}
                self.config['library'] = self.library
                self._update(job, progress=100, count=result['samples'],
                             detail='图片解密材料已恢复，预览已刷新；已有 HTML 请重新导出。' if result['decoded_sample']
                             else '图片 AES 密钥已验证并保存，部分图片尾段或格式仍无法恢复，请重试预览。')
        self._submit_jobs([(job, work)])
        return {'job': job['id']}

    def favorite_preview(self,payload):
        from .favorites import FavoriteCatalog,FavoriteResources
        from .resources import ResourceStore
        from PIL import Image
        import io
        identity=payload.get('id')
        if not isinstance(identity,str) or not identity.isdigit():raise ValueError('收藏选择无效')
        with self.lock:
            revision=self._assets_revision(payload.get('assetsRevision'))
            library=dict(self.library or {})
        if not library or library.get('demo'):raise ValueError('请先连接微信。')
        def check():
            with self.lock:
                if self._closed:raise Cancelled()
                self._assets_revision(revision)
        with self.read_archive(library) as archive:
            with closing(FavoriteCatalog(library,archive.data.name_of).items({'ids':[identity]},check)) as matches:
                item=next(matches,None)
            if item is None:raise ValueError('这条收藏已变化，请刷新列表。')
            class PreviewBudget(Exception):pass
            deadline=time.monotonic()+5
            def preview_check():
                check()
                if time.monotonic()>deadline:raise PreviewBudget()
            with tempfile.TemporaryDirectory(prefix='moect-favorite-preview-') as tmp:
                store=ResourceStore(archive.data,'',Path(tmp),preview_check,options={'includeAvatars':False},preview=True)
                resolver=FavoriteResources(store,library,seconds=3)
                remaining=6
                def preview(block):
                    nonlocal remaining
                    if block['kind']=='image' and remaining:
                        remaining-=1;resolver.resolve(block)
                        for resource in block['resources']:
                            if resource['kind']!='image':continue
                            with Image.open(Path(tmp)/resource['path']) as image:
                                image.thumbnail((640,640));output=io.BytesIO();image.convert('RGB').save(output,format='JPEG',quality=82)
                            resource['url']='data:image/jpeg;base64,'+base64.b64encode(output.getvalue()).decode()
                            resource.pop('path',None)
                    for child in block.get('children',[]):preview(child)
                try:
                    try:
                        for block in item['blocks']:preview(block)
                    except PreviewBudget:
                        item['preview_notice']='部分图片尚未预览；导出时会继续读取完整附件。'
                    check();return clean(item)
                finally:store.close()

    def refresh_assets(self,payload=None):
        from .account_assets import open_asset_db,tables
        payload=dict(payload or {});prepare_stickers=payload.get('kind')=='stickers'
        with self.lock:
            self._assets_revision(payload.get('assetsRevision'))
            library=dict(self.library or {});epoch=self._library_epoch
            if not library.get('account_dir') or library.get('demo'):raise ValueError('请先连接本机微信账号，再刷新资源快照。')
            if any(t['kind'] in ('connect','refresh_assets','recover_images') and t['status'] in ('queued','running') for t in self.config['tasks']):
                raise ValueError('正在连接或刷新微信，请等待当前任务完成。')
            if prepare_stickers:
                job=self._new_job('refresh_assets','缓存所选表情资源',category='stickers')
            elif payload.get('kind')=='favorites':
                job=self._new_job('refresh_assets','刷新收藏资源快照',category='favorites')
            else:
                job=self._new_job('refresh_assets','刷新资源快照')
        def check():
            self._check(job)
            with self.lock:
                if epoch!=self._library_epoch or not self.library or self.library.get('root')!=library.get('root'):raise Cancelled()
        def work():
            from wx4 import key,decrypt
            slot=Path(library['root']).parent;destination=slot/('assets_'+job['id'][:12])
            try:
                check();keys_file=slot/'keys.json'
                if not keys_file.is_file():raise ValueError('未找到当前快照的读取凭据，请重新连接微信。')
                credentials=key.load_keys(str(keys_file))
                targets={'emoticon/emoticon.db','sns/sns.db','favorite/favorite.db'}
                previous_assets=Path(library.get('assets_root') or library['root'])
                if previous_assets!=Path(library['root']):
                    targets.update(p.relative_to(previous_assets).as_posix() for p in (previous_assets/'message').glob('media_*.db'))
                if payload.get('kind')=='favorites':
                    targets.update(name.replace('\\','/') for name in credentials if re.fullmatch(r'message[/\\]media_\d+\.db',name))
                selected={name:value for name,value in credentials.items() if name.replace('\\','/') in targets}
                if not selected:raise ValueError('当前归档尚无资源库读取凭据，请重新连接并整理微信。')
                if payload.get('kind')=='favorites' and not any(name.replace('\\','/')=='favorite/favorite.db' for name in selected):
                    raise ValueError('尚无收藏库读取凭据。请先在微信打开“收藏”，再重新连接并整理微信。')
                self._update(job,progress=15,detail='正在复制并整理最新资源数据库…')
                result=decrypt.decrypt_all(selected,str(Path(library['account_dir'])/'db_storage'),str(destination),cancel=check)
                check();ok={name.replace('\\','/') for name in result['ok']}
                if not ok:raise ValueError('资源快照未能更新，微信凭据可能已变化。请重新连接并整理微信。')
                if payload.get('kind')=='favorites' and 'favorite/favorite.db' not in ok:
                    raise ValueError('收藏快照未能更新。请保持微信登录并打开“收藏”，再重新连接并整理微信。')
                for relative in targets:
                    target=destination/relative
                    if relative not in ok:
                        target.unlink(missing_ok=True)
                        source=Path(library.get('assets_root') or library['root'])/relative
                        if source.is_file():target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,target)
                candidate={**library,'assets_root':str(destination)}
                for relative,table in [('emoticon/emoticon.db','kNonStoreEmoticonTable'),('sns/sns.db','SnsTimeLine'),('favorite/favorite.db','fav_db_item')]:
                    con=open_asset_db(candidate,relative)
                    if con is not None:
                        try:
                            if table not in tables(con):raise ValueError('资源数据库结构暂不受支持，请重新连接微信。')
                        finally:con.close()
                if prepare_stickers:
                    from .account_exporting import cache_stickers
                    with closing(self.archive(candidate)) as archive:
                        summary=cache_stickers(archive,candidate,payload,destination,
                            lambda n,total:self._update(job,count=n,progress=20+int(75*n/max(1,total))),check,
                            lambda msg:self._update(job,detail=msg))
                        self._update(job,resource_summary=summary)
                with self.lock:
                    check();self.library={**self.library,'assets_root':str(destination),'assets_revision':job['id']}
                    self._moments_preview_cache.clear()
                    self.config['library']=self.library
                detail='资源快照已更新。'
                if prepare_stickers:detail='所选表情资源已尝试缓存；失效链接和未开放下载地址的条目仍可能缺失。'
                self._update(job,detail=detail)
            except BaseException:
                if destination.resolve().parent==slot.resolve() and destination.name=='assets_'+job['id'][:12]:
                    shutil.rmtree(destination,ignore_errors=True)
                raise
        self._submit_jobs([(job, work)])
        return {'job':job['id']}

    def export_account(self,payload):
        from .account_exporting import export_stickers,export_moments
        from .favorites import export_favorites
        from .account_assets import MomentsCatalog,moment_selection
        kind=payload.get('kind')
        if kind not in ('stickers','moments','favorites'):raise ValueError('不支持的资源类型')
        with self.lock:
            revision=self._assets_revision(payload.get('assetsRevision'))
            library=dict(self.library or {})
            storage_epoch = self._storage_epoch
        if not library or library.get('demo'):raise ValueError('请先连接真实微信账号。')
        options={key:value for key,value in payload.items() if not key.startswith('archive')};options['_theme']=self.export_theme()
        packaging,password=export_options(self.config.get('archive_options'),payload)
        source_bytes=storage.source_database_bytes(library)
        if kind in ('moments','favorites'):
            dates=options_from({k:payload[k] for k in ('start','end') if k in payload});options.update(_start=dates.get('start'),_end=dates.get('end'))
        with self.read_archive(library) as archive:
            profile=archive.profile()
            selection=moment_selection(payload,profile['wxid'],archive.data.contacts) if kind=='moments' else None
            if selection:
                options.update(scope=selection['scope'],authorId=selection['author_id'])
                MomentsCatalog(library,profile['wxid'],selection['scope'],selection['author_id']).selection(options)
        label='表情包' if kind=='stickers' else '收藏' if kind=='favorites' else selection['label'];title=profile['name']+' · '+label
        with self.lock:
            if storage_epoch != self._storage_epoch:
                raise ValueError('缓存位置已更改，请重新提交导出。')
            output=Path(self.config['export_dir']).resolve()
            self._assets_revision(revision)
            job = self._new_job('export', title, packaging=packaging, category=kind, format=kind, demo=False)
        folder_name=export_folder_name(profile['name']+'_'+label,(selection['author_id'] if selection else '') or profile['wxid'])
        def work():
            staging=output/('.partial_'+job['id']);staging.mkdir(parents=True,exist_ok=False)
            archive=None
            try:
                archive=self.archive(library)
                def progress(count,total):
                    self._check(job)
                    percent=5+83*count//total if total else 5
                    self._update(job,count=count,progress=max(job['progress'],min(88,percent)),
                                 detail='正在导出%s · %s%s'%(label,count,('/'+str(total)) if total else ''))
                exporter={'stickers':export_stickers,'moments':export_moments,'favorites':export_favorites}[kind]
                result=exporter(archive,library,options,staging,self.assets,progress,lambda:self._check(job),lambda msg:self._update(job,detail=msg))
                self._check(job)
                self._update(job,progress=92,detail='正在整理导出文件…')
                folder,sizes=self._finish_export_files(job,result,staging,output,folder_name,packaging,password,source_bytes)
                self._update(job,folder=str(folder),files=[result],count=result['count'],resource_summary=result['resource_summary'],
                             size_info=sizes,compressed=bool(packaging.get('zip')),encrypted=bool(packaging.get('encrypt')),
                             start_time=result.get('start_time'),end_time=result.get('end_time'),
                             detail='已保存 %s %s'%(result['count'],{'stickers':'张表情记录','moments':'条朋友圈','favorites':'条收藏'}[kind]))
            finally:
                if archive:archive.close()
                if staging.exists() and staging.resolve().parent==output and staging.name=='.partial_'+job['id']:
                    shutil.rmtree(staging,ignore_errors=True)
        self._submit_jobs([(job, work)])
        return {'job':job['id']}

    def delete_task(self,job_id):
        with self.lock:
            if not any(task['id']==job_id for task in self.config['tasks']):
                raise ValueError('任务不存在')
            return self.delete_tasks({'ids':[job_id]})['state']

    def delete_tasks(self,payload):
        """Remove history only. Active jobs and every exported file stay intact."""
        category=payload.get('category','all')
        if category not in ('all','sessions','moments','stickers','favorites'):raise ValueError('任务分类无效')
        clear=payload.get('clear',False);ids=payload.get('ids')
        if not isinstance(clear,bool) or clear and ids is not None:raise ValueError('清理任务选项无效')
        if not clear and (not isinstance(ids,list) or not ids or len(ids)>80 or any(not isinstance(v,str) for v in ids)):
            raise ValueError('请先选择任务记录')
        with self.lock:
            wanted=set(ids or [])
            candidates=[t for t in self.config['tasks'] if (clear or t['id'] in wanted) and (category=='all' or task_category(t)==category)]
            if not clear and any(t['status'] in ('queued','running') for t in candidates):raise ValueError('请先停止进行中的任务，再删除记录。')
            removed={t['id'] for t in candidates if t['status'] not in ('queued','running')}
            previous_tasks, previous_events = self.config['tasks'], dict(self.events)
            self.config['tasks']=[t for t in self.config['tasks'] if t['id'] not in removed]
            for job_id in removed:self.events.pop(job_id,None)
            try:
                self.save()
            except BaseException:
                self.config['tasks'], self.events = previous_tasks, previous_events
                raise
        return {'deleted':len(removed),'state':self.state()}

    def task_file(self,job_id):
        with self.lock:
            folder=self.task_folder(job_id)
            task=next(t for t in self.config['tasks'] if t['id']==job_id)
            files=task.get('files') or []
            path=(Path(files[0]['path']) if len(files)==1 else folder/'index.html').resolve()
            if path.is_relative_to(folder) and path.is_file():return path
        raise ValueError('导出文件不存在')

    def task_folder(self, job_id):
        with self.lock:
            for t in self.config['tasks']:
                if t['id']==job_id and t.get('folder') and t['status']=='completed':
                    p=Path(t['folder']).resolve()
                    if p.is_dir(): return p
        raise ValueError('导出目录不存在或任务尚未完成')

    def settings(self, payload):
        preference=session_sort(payload['session_sort']) if 'session_sort' in payload else None
        if 'storage_limit_gb' in payload and not storage.valid_limit(payload['storage_limit_gb']):
            raise ValueError('缓存上限选项无效')
        if 'storage_limit_help_hidden' in payload and not isinstance(payload['storage_limit_help_hidden'],bool):
            raise ValueError('缓存说明显示选项无效')
        if 'image_recovery_skip_help' in payload and not isinstance(payload['image_recovery_skip_help'],bool):
            raise ValueError('图片恢复提示选项无效')
        if 'moments_timeline_help_hidden' in payload and not isinstance(payload['moments_timeline_help_hidden'],bool):
            raise ValueError('公共朋友圈说明显示选项无效')
        if 'favorites_help_hidden' in payload and not isinstance(payload['favorites_help_hidden'],bool):
            raise ValueError('收藏说明显示选项无效')
        with self.lock:
            theme=payload.get('theme');accent=payload.get('accent')
            if accent is not None and (not isinstance(accent,str) or accent not in ACCENT_IDS):raise ValueError('主题色不受支持')
            previous = dict(self.config)
            if theme in ('light','dark'):self.config['theme']=theme
            if accent is not None:self.config['accent']=accent
            if preference is not None:self.config['session_sort']=preference
            if 'image_recovery_skip_help' in payload:self.config['image_recovery_skip_help']=payload['image_recovery_skip_help']
            if 'storage_limit_gb' in payload:self.config['storage_limit_gb']=payload['storage_limit_gb']
            if 'storage_limit_help_hidden' in payload:self.config['storage_limit_help_hidden']=payload['storage_limit_help_hidden']
            if 'moments_timeline_help_hidden' in payload:self.config['moments_timeline_help_hidden']=payload['moments_timeline_help_hidden']
            if 'favorites_help_hidden' in payload:self.config['favorites_help_hidden']=payload['favorites_help_hidden']
            try:
                self.save()
            except BaseException:
                self.config = previous
                raise
        return self.state()

    def archive_preferences(self, payload):
        with self.lock:
            current = self.config.get('archive_options')
            if payload:
                updated = update_options(current, payload)
                self.config['archive_options'] = updated
                try:
                    self.save()
                except BaseException:
                    self.config['archive_options'] = current
                    raise
                current = updated
            return public_options(current)

    def _schedule_storage_check(self, delay):
        with self.lock:
            if self._closed or self._storage_timer is not None:
                return
            self._storage_timer = threading.Timer(delay, self._queue_storage_check)
            self._storage_timer.daemon = True
            self._storage_timer.start()

    def _queue_storage_check(self):
        with self.lock:
            self._storage_timer = None
            if (self._closed or self._updating or self.storage_warning
                    or not (self._storage_history_pending or self._startup_limit_is_current())):
                return
            if self._maintenance or self._cache_readers or any(t['status'] in ('running','queued') for t in self.config['tasks']):
                self._schedule_storage_check(5)
                return
            self._maintenance = True
            try:
                self.pool.submit(self._check_storage_limit)
            except RuntimeError:
                self._maintenance = False

    def _startup_limit_is_current(self):
        return self._startup_storage_limit and self._startup_storage_limit == self.config['storage_limit_gb']

    def _check_storage_limit(self):
        job = None
        def check():
            if self._closed or self._updating:
                raise Cancelled()
        try:
            check()
            if self._storage_history_pending:
                self._storage_history_pending = False
                try:
                    storage.reconcile_storage_history(self, check)
                except (OSError, ValueError):
                    pass
            if not self._startup_limit_is_current():
                return
            total = storage.storage_info(self, check)['bytes']
            limit = self._startup_storage_limit * 1024**3
            with self.lock:
                check()
                if not self._startup_limit_is_current() or total <= limit:
                    return
                job = self._new_job('storage_cleanup', '自动清理过期快照与缓存')
            self._run(job, lambda: storage.cleanup(self, job, limit_bytes=limit, total_bytes=total))
        except Cancelled:
            pass
        finally:
            if job is None:
                with self.lock:self._maintenance = False

    def get_storage_info(self):
        with self.lock:
            if (self.storage_warning and self.config.get('storage_dir') and not self._maintenance
                    and not self._cache_readers and not any(t['status'] in ('running','queued') for t in self.config['tasks'])):
                try:
                    root = storage.managed_root(self, Path(self.config['storage_dir']).absolute())
                except (OSError, ValueError):
                    pass
                else:
                    self.storage_root, self.storage_warning = root, ''
                    self._storage_epoch += 1
                    self._invalidate_connections()
                    if self._storage_history_pending or self._startup_limit_is_current():
                        self._schedule_storage_check(10)
        with self.cache_access():
            return storage.storage_info(self)

    def set_export_directory(self, directory):
        path = Path(directory).resolve()
        with self.lock:
            if self._maintenance:
                raise ValueError('请等待缓存管理任务完成后，再设置导出位置。')
            configured = self.config.get('storage_dir') or self.root
            roots = [self.storage_root, self.root.resolve(), Path(configured).absolute(),
                     *(Path(value) for value in self.config['storage_history'] if Path(value).is_absolute())]
            if any(path.is_relative_to(root/name) for root in roots for name in storage.MANAGED):
                raise ValueError('请选择缓存目录之外的文件夹来保存导出文件。')
            previous = self.config['export_dir']
            self.config['export_dir'] = str(path)
            try:
                self.save()
            except BaseException:
                self.config['export_dir'] = previous
                raise
        return self.state()

    def storage_job(self, kind, directory=None):
        with self.lock:
            if self.storage_warning:
                raise ValueError(self.storage_warning)
            if self._maintenance or self._cache_readers or any(t['status'] in ('running', 'queued') for t in self.config['tasks']):
                raise ValueError('请等待导出、连接或预览加载完成后，再管理缓存。')
            self._maintenance = True
            try:
                job = self._new_job(kind, '迁移缓存位置' if kind == 'storage_migrate' else '清理过期快照与缓存')
            except BaseException:
                self._maintenance = False
                raise
            work = (lambda: storage.migrate(self, directory, job)) if kind == 'storage_migrate' else (lambda: storage.cleanup(self, job))
            self._submit_jobs([(job, work)])
        return {'job': job['id']}

    def reset_storage(self):
        with self.lock:
            if self._maintenance or self._cache_readers or any(t['status'] in ('running', 'queued') for t in self.config['tasks']):
                raise ValueError('请先等待当前任务完成。')
            previous = dict(self.config)
            original_library, original_demo = self.library, self._demo_previous
            default_root = self.root.resolve()
            configured = self.config.get('storage_dir')
            if configured and Path(configured).is_absolute() and Path(configured) != default_root:
                self.config['storage_history'] = list(dict.fromkeys([*self.config['storage_history'], configured]))
            self.config.update(storage_dir=str(default_root), library=None)
            self.library, self._demo_previous = None, None
            try:
                self.save()
            except BaseException:
                self.config = previous
                self.library, self._demo_previous = original_library, original_demo
                raise
            self.storage_root = default_root
            self.storage_warning = ''
            self._storage_epoch += 1
            self._invalidate_connections()
            if self.config['storage_history']:
                self._storage_history_pending = True
                self._schedule_storage_check(10)
        return self.state()

    def asset_tutorial(self,payload,mark=False):
        kind=payload.get('kind')
        if kind not in ('app','moments','stickers','favorites'):raise ValueError('新手教程类型无效')
        with self.lock:
            target=self.config['tutorials_seen']
            previous=target[kind]
            if mark and previous!=TUTORIAL_REVISION:
                target[kind]=TUTORIAL_REVISION
                try:self.save()
                except OSError:
                    target[kind]=previous
                    raise ValueError('教程显示记录未能保存，请检查软件数据目录的写入权限。') from None
            return {'seen':target[kind]==TUTORIAL_REVISION}

    def call(self, action, payload):
        handlers={'state':self.state, 'demo':self.demo, 'return_from_demo':self.return_from_demo,'detect':self.detect,
                  'task_session_progress':lambda:self.task_session_progress(payload),
                  'session_stats':lambda:self.session_stats(payload.get('scope')),
                  'preview_incremental':lambda:self.preview_incremental(payload.get('id'), request=payload.get('request')),
                  'cancel_incremental_preview':lambda:self.cancel_incremental_preview(payload.get('request')),
                  'start_incremental':lambda:self.start_incremental(payload.get('token'), payload.get('direction','both')),
                  'startup_reconnect':self.startup_reconnect, 'reconnect':self.reconnect,'logout':self.logout,
                  'avatar':lambda:self.avatar(payload.get('url')),
                  'sessions':self.sessions, 'messages':lambda:self.messages(payload),
                  'hidden_sessions':lambda:self.hidden_sessions(payload.get('scope')),
                  'set_sessions_hidden':lambda:self.set_sessions_hidden(payload),
                  'qce_preview':lambda:self.qce_preview(payload),
                  'preview_media':lambda:self.preview_media(payload),
                  'archive_preferences':lambda:self.archive_preferences(payload),
                  'storage_info':self.get_storage_info,
                  'storage_cleanup':lambda:self.storage_job('storage_cleanup'),
                  'storage_reset':self.reset_storage,
                  'connect':lambda:self.connect(payload.get('accountId')),
                  'export':lambda:self.export(payload),
                  'last_export_sessions':self.last_export_sessions,
                  'account_assets':lambda:self.account_assets(payload),
                  'favorite_preview':lambda:self.favorite_preview(payload),
                  'refresh_assets':lambda:self.refresh_assets(payload),'export_account':lambda:self.export_account(payload),
                  'recover_images':self.recover_images,
                  'cancel':lambda:self.cancel(payload.get('id')),
                  'delete_task':lambda:self.delete_task(payload.get('id')),
                  'delete_tasks':lambda:self.delete_tasks(payload),
                  'tutorial_status':lambda:self.asset_tutorial(payload),
                  'tutorial_seen':lambda:self.asset_tutorial(payload,mark=True),
                  'online_status':lambda:self.online.status(True),
                  'online_check':lambda:self.online.check(payload.get('startup') is True),
                  'notice_focus':lambda:self.online.notice_focus(payload),
                  'notice_read':lambda:self.online.notice_read(payload),
                  'online_image':lambda:self.online.image(payload),
                  'update_download':self.online.download_update,
                  'scheduled_list':self.scheduler.public,
                  'scheduled_next':lambda:self.scheduler.next_preview(payload),
                  'scheduled_save':lambda:self.scheduler.save_schedule(payload),
                  'scheduled_toggle':lambda:self.scheduler.toggle(payload.get('id'), payload.get('enabled')),
                  'scheduled_delete':lambda:self.scheduler.delete(payload.get('id')),
                  'scheduled_run':lambda:self.scheduler.run_now(payload.get('id')),
                  'scheduled_task_archive':lambda:self.scheduler.pick_task(payload.get('id')),
                  'scheduled_clear_history':self.scheduler.clear_history,
                  'settings':lambda:self.settings(payload)}
        if action not in handlers: raise ValueError('不支持的操作')
        return handlers[action]()

    def start_scheduler(self, delay=None):
        """Desktop hosts only: run scheduled incremental updates while the window is open."""
        if delay is None:
            self.scheduler.start()
        else:
            self.scheduler.start(delay)

    def shutdown(self):
        with self.lock:
            if self._closed:
                return
            self._closed=True
            self.scheduler.stop()
            try:
                if self._storage_timer is not None:
                    self._storage_timer.cancel()
                    self._storage_timer = None
                self.online.close()
                for event in self.events.values(): event.set()
                self.pool.shutdown(wait=False,cancel_futures=True)
                self.save()
            finally:
                self._config_file.close()
