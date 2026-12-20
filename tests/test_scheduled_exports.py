"""Scheduled incremental HTML updates with synthetic snapshots and a fake clock."""
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from core import scheduled
from core.scheduled import cron_next, next_run, parse_cron, timing
from core.service import Service
from tests.test_core import SESSION
from tests import test_incremental_batch as batch_tests
from tests.test_incremental import manifest
from tests.test_resources import ASSETS, media_fixture
from wx4.reader import Wx4Data


class ScheduleTimingTests(unittest.TestCase):
    def test_daily_weekly_and_monthly_due_times(self):
        after = datetime(2026, 12, 20, 15, 55)  # a Sunday
        self.assertEqual(next_run({'scheduleType':'daily', 'executeTime':'16:00'}, after), datetime(2026, 12, 20, 16, 0))
        self.assertEqual(next_run({'scheduleType':'daily', 'executeTime':'15:55'}, after), datetime(2026, 12, 21, 15, 55))
        self.assertEqual(next_run({'scheduleType':'weekly', 'executeTime':'09:30', 'dayOfWeek':1}, after),
                         datetime(2026, 12, 21, 9, 30))
        self.assertEqual(next_run({'scheduleType':'weekly', 'executeTime':'20:00', 'dayOfWeek':0}, after),
                         datetime(2026, 12, 20, 20, 0))
        self.assertEqual(next_run({'scheduleType':'weekly', 'executeTime':'15:00', 'dayOfWeek':0}, after),
                         datetime(2026, 12, 27, 15, 0))
        # Day 31 falls back to the last day of shorter months.
        monthly = {'scheduleType':'monthly', 'executeTime':'03:00', 'dayOfMonth':31}
        self.assertEqual(next_run(monthly, datetime(2027, 2, 1)), datetime(2027, 2, 28, 3, 0))
        self.assertEqual(next_run(monthly, datetime(2027, 2, 28, 3, 0)), datetime(2027, 3, 31, 3, 0))

    def test_cron_expressions(self):
        after = datetime(2026, 12, 20, 15, 55)
        self.assertEqual(cron_next('*/15 * * * *', after), datetime(2026, 12, 20, 16, 0))
        self.assertEqual(cron_next('0 9 * * 1-5', after), datetime(2026, 12, 21, 9, 0))
        self.assertEqual(cron_next('30 2 1 * *', after), datetime(2027, 1, 1, 2, 30))
        self.assertEqual(cron_next('0 8 * * 7', after), datetime(2026, 12, 27, 8, 0))
        self.assertEqual(cron_next('0 0 29 2 *', after), datetime(2028, 2, 29, 0, 0))
        # Day-of-month and day-of-week restrictions match either one, as in cron.
        self.assertEqual(cron_next('0 12 25 * 2', after), datetime(2026, 12, 22, 12, 0))
        for bad in ('', '* * * *', '60 * * * *', '* 24 * * *', '* * 0 * *', 'a * * * *', '*/0 * * * *', '5-1 * * * *'):
            with self.subTest(expression=bad), self.assertRaises(ValueError):
                parse_cron(bad)
        with self.assertRaises(ValueError):
            cron_next('0 0 31 2 *', after)

    def test_form_validation(self):
        self.assertEqual(timing({'scheduleType':'custom', 'cronExpression':'  0   3 * * * '})['cronExpression'], '0 3 * * *')
        for form in ({'scheduleType':'hourly'}, {'executeTime':'24:00'}, {'executeTime':'3:00'},
                     {'scheduleType':'weekly', 'dayOfWeek':7}, {'scheduleType':'weekly', 'dayOfWeek':True},
                     {'scheduleType':'monthly', 'dayOfMonth':0}, {'scheduleType':'custom', 'cronExpression':'bad'}):
            with self.subTest(form=form), self.assertRaises(ValueError):
                timing(form)


class ScheduledExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.library = media_fixture(self.root/'fixture')
        self.service = self.make_service()
        self.table = Wx4Data.msg_table_for(SESSION)
        self.source = Path(self.library['root'])/'message'/'message_0.db'
        self.enterContext(patch('core.media_codec.app_data_root', return_value=self.root/'cache'))
        self.enterContext(patch('core.resources.ResourceStore._download', side_effect=AssertionError('offline only')))

    def make_service(self):
        service = Service(ASSETS, self.root/'state')
        self.addCleanup(service.shutdown)
        service.library = self.library
        service.config['export_dir'] = str(self.root/'exports')
        return service

    def add(self, number, stamp=1800000016):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute(f'INSERT INTO "{self.table}" VALUES (?,?,?,?,?,?,?,NULL,NULL)',
                       (number, str(number), 1, number, 2, stamp, '定时新消息'))

    def export(self):
        with patch.object(self.service.pool, 'submit') as submit:
            result = self.service.call('export', {'sessions':[SESSION], 'format':'html', 'archiveZip':False})
        run, task, work = submit.call_args.args
        self.assertEqual(task['id'], result['job'])
        run(task, work)
        self.assertEqual(task['status'], 'completed', task['detail'])
        self.assertTrue(task['incremental'])
        return task

    def schedule(self, task, **form):
        pick = self.service.call('scheduled_task_archive', {'id':task['id']})
        self.assertEqual(pick['sessions'], 1)
        data = self.service.call('scheduled_save', {'archives':[{'token':pick['token']}], 'scheduleType':'daily',
                                                    'executeTime':'03:00', 'refreshSnapshot':False, **form})
        return data['scheduledExports'][-1]

    def test_run_appends_new_messages_and_records_history(self):
        task = self.export()
        index = self.service.task_file(task['id'])
        before = manifest(index)['count']
        item = self.schedule(task)
        self.assertTrue(item['enabled'] and item['accountMatches'] and item['nextRun'])
        self.assertEqual(item['description'], '每天 03:00')
        self.assertNotIn('account', item)
        self.add(16)
        self.add(17)
        record = self.service.scheduler.run(item['id'], 'manual')
        self.assertEqual((record['status'], record['messageCount'], record['trigger']), ('success', 2, 'manual'), record)
        self.assertEqual(manifest(index)['count'], before + 2)
        update = next(t for t in self.service.config['tasks'] if t['id'] == record['archives'][0]['jobId'])
        self.assertEqual(update['scheduled'], item['name'])
        self.assertEqual(self.service.public_task(update)['scheduled'], item['name'])
        # Nothing new: still a success, no job queued.
        again = self.service.scheduler.run(item['id'], 'manual')
        self.assertEqual((again['status'], again['messageCount']), ('success', 0))
        self.assertNotIn('jobId', again['archives'][0])
        listed = self.service.call('scheduled_list', {})
        self.assertEqual([h['id'] for h in listed['history']], [again['id'], record['id']])
        self.assertEqual(listed['scheduledExports'][0]['lastStatus'], 'success')
        self.assertIsNone(listed['running'])

    def test_schedules_and_missed_runs_survive_restart(self):
        task = self.export()
        item = self.schedule(task, scheduleType='weekly', dayOfWeek=3, executeTime='21:15', name='每周备份')
        missed = (datetime.now() - timedelta(days=2)).replace(microsecond=0)
        self.service.config['scheduled_exports'][0]['nextRun'] = missed.isoformat()
        self.service.config['scheduled_exports'].append({'id':'broken', 'archives':'x'})
        self.service.save()
        self.service.shutdown()
        restarted = self.make_service()
        saved = restarted.config['scheduled_exports']
        self.assertEqual([s['id'] for s in saved], [item['id']])
        self.assertEqual((saved[0]['name'], saved[0]['dayOfWeek'], saved[0]['nextRun']), ('每周备份', 3, missed.isoformat()))
        self.add(16)
        ran = restarted.scheduler.tick()
        self.assertEqual(ran, [item['id']])
        history = restarted.config['scheduled_export_history']
        self.assertEqual((history[-1]['trigger'], history[-1]['status'], history[-1]['messageCount']), ('catch_up', 'success', 1))
        upcoming = datetime.fromisoformat(saved[0]['nextRun'])
        self.assertGreater(upcoming, datetime.now())
        self.assertEqual(((upcoming.weekday() + 1) % 7, upcoming.strftime('%H:%M')), (3, '21:15'))
        # Several missed times are made up once, not repeatedly.
        self.assertEqual(restarted.scheduler.tick(), [])

    def test_refresh_snapshot_before_update(self):
        task = self.export()
        item = self.schedule(task, refreshSnapshot=True)
        self.library['account_dir'] = str(self.root/'account')

        def reconnect():
            job = self.service._new_job('connect', '连接微信 · 测试')
            self.add(16)
            self.service._update(job, status='completed', progress=100)
            return {'job':job['id']}

        with patch.object(self.service, 'reconnect', side_effect=reconnect) as refreshed:
            record = self.service.scheduler.run(item['id'])
        refreshed.assert_called_once()
        self.assertEqual((record['status'], record['snapshotRefreshed'], record['messageCount']), ('success', True, 1), record)

        # A snapshot connected moments ago (e.g. at startup) is reused.
        with patch.object(self.service, 'reconnect') as again:
            record = self.service.scheduler.run(item['id'])
        again.assert_not_called()
        self.assertEqual(record['status'], 'success')

        for task in self.service.config['tasks']:
            task['finished_at'] = 0
        with patch.object(self.service, 'reconnect', side_effect=ValueError('请先打开并登录电脑微信。')):
            record = self.service.scheduler.run(item['id'])
        self.assertEqual((record['status'], record['error'], record['archives']), ('failed', '请先打开并登录电脑微信。', []))

    def test_failed_refresh_job_and_other_account_skip_update(self):
        task = self.export()
        item = self.schedule(task, refreshSnapshot=True)
        self.library['account_dir'] = str(self.root/'account')

        def reconnect():
            job = self.service._new_job('connect', '连接微信 · 测试')
            self.service._update(job, status='failed', detail='未取得读取凭据')
            return {'job':job['id']}

        with patch.object(self.service, 'reconnect', side_effect=reconnect):
            record = self.service.scheduler.run(item['id'])
        self.assertEqual(record['status'], 'failed')
        self.assertIn('未取得读取凭据', record['error'])
        self.service.library = dict(self.library, wxid='someone_else')
        record = self.service.scheduler.run(item['id'])
        self.assertEqual(record['status'], 'failed')
        self.assertIn('与定时任务不一致', record['error'])
        self.assertFalse(self.service.call('scheduled_list', {})['scheduledExports'][0]['accountMatches'])

    def test_overlapping_runs_are_skipped(self):
        task = self.export()
        item = self.schedule(task)
        scheduler = self.service.scheduler
        with scheduler._run_lock:
            record = scheduler.run(item['id'])
            with self.assertRaisesRegex(ValueError, '正在运行'):
                self.service.call('scheduled_run', {'id':item['id']})
        self.assertEqual((record['status'], record['error']), ('skipped', scheduled.BUSY))
        self.service.call('scheduled_run', {'id':item['id']})
        for _ in range(100):
            history = self.service.config['scheduled_export_history']
            if history[-1]['trigger'] == 'manual':
                break
            time.sleep(0.1)
        self.assertEqual(history[-1]['status'], 'success')

    def test_edit_toggle_delete_and_preview(self):
        task = self.export()
        item = self.schedule(task)
        data = self.service.call('scheduled_save', {'id':item['id'], 'scheduleType':'custom', 'cronExpression':'0 */6 * * *',
                                                    'archives':[{'id':item['archives'][0]['id']}], 'direction':'both'})
        edited = data['scheduledExports'][0]
        self.assertEqual((edited['scheduleType'], edited['cronExpression'], edited['direction'], edited['archives']),
                         ('custom', '0 */6 * * *', 'both', item['archives']))
        self.assertEqual(datetime.fromisoformat(edited['nextRun']).hour % 6, 0)
        with self.assertRaises(ValueError):
            self.service.call('scheduled_save', {'archives':[{'token':'expired'}]})
        with self.assertRaises(ValueError):
            self.service.call('scheduled_save', {'archives':[{'id':'not-from-this-schedule'}]})
        off = self.service.call('scheduled_toggle', {'id':item['id'], 'enabled':False})['scheduledExports'][0]
        self.assertFalse(off['enabled'])
        self.assertNotIn('nextRun', off)
        self.assertEqual(self.service.scheduler.tick(datetime.now() + timedelta(days=30)), [])
        self.assertTrue(self.service.call('scheduled_toggle', {'id':item['id'], 'enabled':True})['scheduledExports'][0]['nextRun'])
        preview = self.service.call('scheduled_next', {'scheduleType':'monthly', 'dayOfMonth':31, 'executeTime':'01:00'})
        self.assertEqual(preview['description'], '每月 31 日 01:00')
        self.assertLess(datetime.fromisoformat(preview['nextRun']), datetime.fromisoformat(preview['following']))
        self.service.scheduler.run(item['id'], 'manual')
        remaining = self.service.call('scheduled_delete', {'id':item['id']})
        self.assertEqual((remaining['scheduledExports'], remaining['history']), ([], []))
        with self.assertRaises(ValueError):
            self.service.call('scheduled_run', {'id':item['id']})

    def test_background_thread_ticks_until_shutdown(self):
        ticked = threading.Event()
        with patch.object(self.service.scheduler, 'tick', side_effect=lambda: ticked.set()):
            self.service.start_scheduler(0)
            self.assertTrue(ticked.wait(5))
            thread = self.service.scheduler._thread
            self.service.start_scheduler(0)
            self.assertIs(self.service.scheduler._thread, thread)
            self.service.shutdown()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_requires_connected_account_to_pick_archives(self):
        task = self.export()
        self.service.library = None
        self.assertFalse(self.service.call('scheduled_list', {})['canCreate'])
        with self.assertRaisesRegex(ValueError, '请先连接原账号'):
            self.service.call('scheduled_task_archive', {'id':task['id']})


class ScheduledBatchTests(batch_tests.IncrementalBatchTests):
    def test_batch_archive_is_chosen_by_its_parent_folder(self):
        task = self.export(sessions=list(batch_tests.ROWS), start=batch_tests.MINUTE, end=batch_tests.MINUTE)
        folder = self.service.task_file(task['id']).parent
        pick = self.service.scheduler.pick_folder(folder)
        self.assertTrue(pick['batch'])
        self.assertEqual((pick['sessions'], pick['count'], pick['path']), (3, 5, str(folder)))
        with self.assertRaisesRegex(ValueError, '上一级批量归档'):
            self.service.scheduler.pick_folder(next(p for p in folder.iterdir() if p.is_dir()))
        data = self.service.call('scheduled_save', {'archives':[{'token':pick['token']}], 'direction':'both',
                                                    'refreshSnapshot':False})
        item = data['scheduledExports'][0]
        record = self.service.scheduler.run(item['id'], 'manual')
        self.assertEqual((record['status'], record['messageCount']), ('success', 5), record)
        children = [manifest(p/'index.html')['count'] for p in folder.iterdir() if (p/'index.html').is_file()]
        self.assertEqual(sum(children), 10)
        again = self.service.scheduler.run(item['id'], 'manual')
        self.assertEqual((again['status'], again['messageCount']), ('success', 0))

    # The inherited cases already run in their own module.
    for _name in [n for n in dir(batch_tests.IncrementalBatchTests) if n.startswith('test_')]:
        locals()[_name] = None
    del _name


if __name__ == '__main__':
    unittest.main()
