import asyncio
import json
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from pydantic import ValidationError

import main
import model_agents
import projects
from inspection_schedule import ScheduleSettings, TIME_ZONE


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=TIME_ZONE).timestamp()


def log_line(marker):
    return f'2026-12-06 09:58:00 sync.py[line:10] INFO: {marker}\n'


def append_log(path, marker):
    with path.open('a') as source:
        source.write(log_line(marker))


def scheduled_runs():
    return [row for row in reversed(main.history()) if row['trigger'] == 'scheduled']


class InspectionScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        root = Path(resources.enter_context(tempfile.TemporaryDirectory()))
        self.log = root / 'demo.log'
        self.log.write_text(log_line('initial'))
        self.clock = Mock(wraps=time)
        self.clock.time.return_value = at(6, 8, 59)
        resources.enter_context(patch.multiple(main, DB_PATH=root / 'test.sqlite3', LOG_DIR=root,
                                               DATA_DIR=root, SECRET_PATH=root / 'secret',
                                               time=self.clock, SCHEDULE_POLL_SECONDS=0.02))
        self.model = resources.enter_context(patch.object(model_agents, 'call_model', return_value='{"findings":[]}'))
        self.settings = ScheduleSettings(enabled=True, filename=self.log.name, mode='raw', run_time='09:00')
        async with main.lifespan(main.app):
            settings = main.default_settings()
            settings['profiles']['openai']['model'] = 'mock'
            main.save_settings(main.ModelSettings(**settings))

    async def wait_for_run(self, status):
        async with asyncio.timeout(3):
            while True:
                run = main.get_inspection_schedule()['last_run']
                if run and run['status'] == status:
                    return run
                await asyncio.sleep(0.01)

    async def test_daily_trigger_uses_checkpoint_and_pause_survives_restart(self):
        saved = main.save_inspection_schedule(self.settings)
        self.assertEqual((saved['frequency'], saved['next_run_at']), ('daily', at(6, 9)))
        async with main.lifespan(main.app):
            manual = main.new_job(self.log.name, incremental=True)
            self.clock.time.return_value = at(6, 9)
            await asyncio.sleep(0.07)
            schedule = main.get_inspection_schedule()
            self.assertTrue(schedule['waiting_for_log'])
            self.assertIsNone(schedule['last_run'])
            main.inspect_file(manual, self.log, {**main.task_settings(), 'mode': 'raw'})
            run = await self.wait_for_run('completed')
            self.assertTrue(run['no_new_data'])
            self.assertEqual(self.model.call_count, 1)
            self.assertEqual(main.get_analysis(run['job_id'])['trigger'], 'scheduled')
            self.assertEqual(main.get_inspection_schedule()['next_run_at'], at(7, 9))
            main.save_inspection_schedule(self.settings.model_copy(update={'enabled': False}))
        self.clock.time.return_value = at(9, 13)
        async with main.lifespan(main.app):
            await asyncio.sleep(0.07)
            self.assertFalse(main.get_inspection_schedule()['enabled'])
            self.assertIsNone(main.get_inspection_schedule()['next_run_at'])
            self.assertEqual(main.get_inspection_schedule()['last_run'], run)

    async def test_interval_survives_restart_and_coalesces_missed_runs(self):
        settings = ScheduleSettings(enabled=True, filename=self.log.name, frequency='interval', interval_minutes=5)
        self.assertEqual(main.save_inspection_schedule(settings)['next_run_at'], at(6, 9, 4))
        self.clock.time.return_value = at(6, 9, 3)
        self.assertEqual(main.save_inspection_schedule(settings)['next_run_at'], at(6, 9, 4))
        main.run_due_inspection()
        self.assertEqual(scheduled_runs(), [])

        self.clock.time.return_value = at(6, 9, 13)
        async with main.lifespan(main.app):
            await self.wait_for_run('completed')
        main.run_due_inspection()
        self.assertEqual(len(scheduled_runs()), 1)
        self.assertEqual(main.get_inspection_schedule()['next_run_at'], at(6, 9, 18))

        append_log(self.log, 'next-interval')
        self.clock.time.return_value = at(6, 9, 18)
        main.run_due_inspection()
        _, second_run = scheduled_runs()
        self.assertEqual(second_run['result']['inspection']['first_line'], 2)
        self.assertEqual(main.get_inspection_schedule()['next_run_at'], at(6, 9, 23))

    async def test_multiple_daily_times_are_sorted_and_roll_over_at_midnight(self):
        settings = ScheduleSettings(enabled=True, filename=self.log.name, frequency='times',
                                    run_times=['21:00', '00:05', '09:00', '09:00'])
        saved = main.save_inspection_schedule(settings)
        self.assertEqual(saved['run_times'], ['00:05', '09:00', '21:00'])
        self.assertEqual(saved['next_run_at'], at(6, 9))

        for due, following in ((at(6, 9), at(6, 21)), (at(6, 21), at(7, 0, 5)), (at(7, 0, 6), at(7, 9))):
            self.clock.time.return_value = due
            main.run_due_inspection()
            self.assertEqual(main.get_inspection_schedule()['next_run_at'], following)
        self.assertEqual([row['status'] for row in scheduled_runs()], ['completed'] * 3)
        self.model.assert_called_once()

    async def test_frequency_rejects_invalid_intervals_and_daily_times(self):
        for fields in ({'frequency': 'interval', 'interval_minutes': 4},
                       {'frequency': 'interval', 'interval_minutes': 1441},
                       {'frequency': 'times', 'run_times': []},
                       {'frequency': 'times', 'run_times': ['24:00']}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                ScheduleSettings(enabled=True, filename=self.log.name, **fields)

    async def test_legacy_raw_schedule_uses_auto_after_restart(self):
        self.log.write_text(log_line('repeat') * 300)
        main.save_inspection_schedule(self.settings)
        with main.connect() as db:
            db.execute("UPDATE inspection_schedule SET mode='raw'")
        self.clock.time.return_value = at(6, 9)
        async with main.lifespan(main.app):
            run = await self.wait_for_run('completed')
            self.assertEqual(main.get_inspection_schedule()['mode'], 'auto')
            row = main.get_analysis(run['job_id'])
            self.assertEqual(row['result']['agents']['recognition']['mode'], 'summary')
            self.model.assert_called_once()

    async def test_restart_catches_up_only_once_and_reads_new_lines(self):
        manual = main.new_job(self.log.name, incremental=True)
        main.inspect_file(manual, self.log, {**main.task_settings(), 'mode': 'raw'})
        with self.log.open('a') as source:
            source.write(log_line('after downtime'))
        main.save_inspection_schedule(self.settings)
        self.clock.time.return_value = at(9, 13)
        async with main.lifespan(main.app):
            run = await self.wait_for_run('completed')
            record = main.get_analysis(run['job_id'])
            self.assertEqual(record['result']['inspection']['first_line'], 2)
            self.assertEqual(main.get_inspection_schedule()['next_run_at'], at(10, 9))
        async with main.lifespan(main.app):
            await asyncio.sleep(0.07)
            self.assertEqual([row['id'] for row in main.history() if row['trigger'] == 'scheduled'], [run['job_id']])

    async def test_parallel_claim_failure_and_retry_keep_log_range(self):
        main.save_inspection_schedule(self.settings)
        self.clock.time.return_value = at(6, 9)
        first = await asyncio.gather(*(asyncio.to_thread(main.claim_due_inspection, at(6, 9)) for _ in range(2)))
        work, = [item for item in first if item]
        self.model.side_effect = model_agents.ModelError('模拟模型故障', False)
        main.inspect_file(*work)
        self.assertEqual(main.get_inspection_schedule()['last_run']['status'], 'failed')
        append_log(self.log, 'added-before-retry')

        def recover(config, system, user, timeout):
            if 'added-before-retry' in user:
                append_log(self.log, 'added-during-follow-up')
            return '{"findings":[]}'

        self.model.side_effect = recover
        self.clock.time.return_value = at(7, 9)
        main.run_due_inspection()
        main.run_due_inspection()
        failed, retried, follow_up = scheduled_runs()
        self.assertEqual([row['status'] for row in (failed, retried, follow_up)],
                         ['failed', 'completed', 'completed'])
        old_range = retried['result']['inspection']
        new_range = follow_up['result']['inspection']
        self.assertEqual((old_range['first_line'], old_range['last_line'], old_range['retry']), (1, 1, True))
        self.assertEqual((new_range['first_line'], new_range['last_line'], new_range['retry']), (2, 2, False))
        self.assertEqual(self.model.call_count, 3)

        self.clock.time.return_value = at(8, 9)
        main.run_due_inspection()
        next_range = scheduled_runs()[-1]['result']['inspection']
        self.assertEqual((next_range['first_line'], next_range['last_line']), (3, 3))

    async def test_catch_up_reloads_saved_model_and_redaction_after_retry(self):
        settings = main.default_settings()
        settings.update(redact=False, api_key='fake-old-key')
        settings['profiles']['openai'] = {'base_url': 'https://old-model.example/v1', 'model': 'old-model'}
        main.save_settings(main.ModelSettings(**settings))
        main.save_inspection_schedule(self.settings)
        self.clock.time.return_value = at(6, 9)
        self.model.side_effect = model_agents.ModelError('模拟模型故障', False)
        main.run_due_inspection()

        def recover(config, system, user, timeout):
            if 'initial' in user:
                settings.update(redact=True, api_key='fake-current-key')
                settings['profiles']['openai'] = {'base_url': 'https://current-model.example/v1', 'model': 'current-model'}
                main.save_settings(main.ModelSettings(**settings))
                append_log(self.log, 'appended-during-retry token=fake-sensitive-value')
            return '{"findings":[]}'

        self.model.reset_mock(side_effect=True)
        self.model.side_effect = recover
        self.clock.time.return_value = at(7, 9)
        main.run_due_inspection()

        failed, retried, followup = scheduled_runs()
        self.assertEqual([row['status'] for row in (failed, retried, followup)], ['failed', 'completed', 'completed'])
        for job, expected in ((retried, (1, 1, True)), (followup, (2, 2, False))):
            window = job['result']['inspection']
            self.assertEqual((window['first_line'], window['last_line'], window['retry']), expected)
        old_call, new_call = self.model.call_args_list
        old, _, old_prompt, _ = old_call.args
        new, _, new_prompt, _ = new_call.args
        self.assertEqual((old['model'], old['base_url'], old['redact']), ('old-model', 'https://old-model.example/v1', False))
        self.assertEqual((new['model'], new['base_url'], new['redact']),
                         ('current-model', 'https://current-model.example/v1', True))
        self.assertEqual(new['api_key'], 'fake-current-key')
        self.assertIn('initial', old_prompt)
        self.assertNotIn('appended-during-retry', old_prompt)
        self.assertIn('appended-during-retry token=[已脱敏]', new_prompt)
        self.assertNotIn('fake-sensitive-value', new_prompt)
        with main.connect() as db:
            state, active = db.execute('SELECT state, active_job FROM inspection_checkpoints WHERE filename=?',
                                       (self.log.name,)).fetchone()
        self.assertNotIn('pending', json.loads(state))
        self.assertEqual(json.loads(state)['checkpoint']['offset'], self.log.stat().st_size)
        self.assertIsNone(active)

    async def test_catch_up_with_missing_current_model_keeps_appended_bytes_unread(self):
        main.save_inspection_schedule(self.settings)
        self.clock.time.return_value = at(6, 9)
        self.model.side_effect = model_agents.ModelError('模拟模型故障', False)
        main.run_due_inspection()
        old_end = self.log.stat().st_size
        saved_settings = main.load_settings()

        def recover(config, system, user, timeout):
            if 'initial' in user:
                with main.connect() as db:
                    db.execute("DELETE FROM settings WHERE key='model'")
                append_log(self.log, 'appended-without-model')
            return '{"findings":[]}'

        self.model.reset_mock(side_effect=True)
        self.model.side_effect = recover
        self.clock.time.return_value = at(7, 9)
        main.run_due_inspection()
        _, retried, followup = scheduled_runs()
        self.assertEqual(retried['status'], 'completed')
        self.assertEqual((followup['status'], followup['result'].get('failure_stage')), ('failed', 'config'))
        self.model.assert_called_once()
        with main.connect() as db:
            state, active = db.execute('SELECT state, active_job FROM inspection_checkpoints WHERE filename=?',
                                       (self.log.name,)).fetchone()
        self.assertEqual(json.loads(state)['checkpoint']['offset'], old_end)
        self.assertIsNone(active)

        main.save_settings(main.ModelSettings(**saved_settings))
        self.clock.time.return_value = at(8, 9)
        main.run_due_inspection()
        last = scheduled_runs()[-1]
        self.assertEqual(last['status'], 'completed')
        self.assertEqual(last['result']['inspection']['first_line'], 2)
        self.assertIn('appended-without-model', self.model.call_args.args[2])

    async def test_failed_retry_preserves_progress_and_does_not_block_other_files(self):
        first = self.log.with_name('run-a.log')
        first.write_text(log_line('confirmed'))
        second = self.log.with_name('run-b.log')
        main.save_inspection_schedule(self.settings.model_copy(update={'source_mode': 'pattern', 'pattern': 'run-*.log'}))

        def fail_one_range(config, system, user, timeout):
            if 'still-failing' in user:
                raise model_agents.ModelError('模拟模型故障', False)
            return '{"findings":[]}'

        self.model.side_effect = fail_one_range
        self.clock.time.return_value = at(6, 9)
        main.run_due_inspection()
        append_log(first, 'still-failing')
        self.clock.time.return_value = at(7, 9)
        main.run_due_inspection()
        with main.connect() as db:
            state = db.execute('SELECT state FROM inspection_checkpoints WHERE filename=?', (first.name,)).fetchone()[0]
        checkpoint = json.loads(state)
        self.assertEqual(checkpoint['checkpoint']['next_line'], 2)
        self.assertEqual(checkpoint['pending']['end']['next_line'], 3)

        append_log(first, 'waiting-for-retry')
        second.write_text(log_line('other-file'))
        self.clock.time.return_value = at(8, 9)
        main.run_due_inspection()
        confirmed, failed, failed_retry, other = scheduled_runs()
        self.assertEqual([(row['filename'], row['status']) for row in (confirmed, failed, failed_retry, other)],
                         [(first.name, 'completed'), (first.name, 'failed'), (first.name, 'failed'),
                          (second.name, 'completed')])
        retry_range = failed_retry['result']['inspection']
        self.assertEqual((retry_range['first_line'], retry_range['last_line'], retry_range['retry']), (2, 2, True))
        with main.connect() as db:
            state, active = db.execute('SELECT state, active_job FROM inspection_checkpoints WHERE filename=?',
                                       (first.name,)).fetchone()
        state = json.loads(state)
        self.assertEqual(state['checkpoint'], checkpoint['checkpoint'])
        self.assertEqual(state['pending']['digest'], checkpoint['pending']['digest'])
        self.assertEqual(state['pending']['end']['offset'], checkpoint['pending']['end']['offset'])
        self.assertIsNone(active)

    async def test_date_source_adds_today_and_ignores_invalid_or_future_files(self):
        previous = self.log.with_name('2026-12-06.log')
        previous.write_text(log_line('previous-day'))
        today = self.log.with_name('2026-12-07.log')
        today.write_text(log_line('new-day'))
        self.log.with_name('2026-02-30.log').write_text(log_line('invalid-calendar-date'))
        self.log.with_name('2026-12-05.log').symlink_to(self.log)
        self.log.with_name('2026-12-04.log').mkdir()
        main.save_inspection_schedule(self.settings.model_copy(update={'source_mode': 'date'}))

        self.clock.time.return_value = at(6, 9)
        main.run_due_inspection()
        self.assertEqual([row['filename'] for row in scheduled_runs()], [previous.name])
        append_log(previous, 'late-previous-day')
        self.clock.time.return_value = at(7, 9)
        main.run_due_inspection()
        self.assertEqual([(row['filename'], row['result']['inspection']['first_line']) for row in scheduled_runs()],
                         [(previous.name, 1), (previous.name, 2), (today.name, 1)])

        self.clock.time.return_value = at(8, 9)
        main.run_due_inspection()
        self.assertEqual(len(scheduled_runs()), 3)
        self.assertEqual(self.model.call_count, 3)
        self.assertEqual(main.get_inspection_schedule()['next_run_at'], at(9, 9))

    async def test_restart_discovers_multiple_matching_files_in_its_project(self):
        pattern = self.settings.model_copy(update={'source_mode': 'pattern', 'pattern': 'report-*.log'})
        first = self.log.with_name('report-06.log')
        first.write_text(log_line('first-day'))
        main.save_inspection_schedule(pattern)
        self.clock.time.return_value = at(6, 9)
        main.run_due_inspection()
        append_log(first, 'added-during-downtime')
        self.log.with_name('report-08.log').write_text(log_line('third-day'))
        self.log.with_name('report-07.log').write_text(log_line('second-day'))
        self.log.with_name('report-linked.log').symlink_to(self.log)
        self.log.with_name('report-misnamed.log.bak').write_text(log_line('not-a-log'))
        nested = self.log.with_name('nested')
        nested.mkdir()
        (nested / 'report-nested.log').write_text(log_line('nested-log'))
        main.create_project(projects.Create(id='other', name='其他项目'))
        with projects.scope('other'):
            (main.log_dir() / 'report-other.log').write_text(log_line('other-project'))

        self.clock.time.return_value = at(9, 13)
        async with main.lifespan(main.app):
            async with asyncio.timeout(3):
                while len(scheduled_runs()) < 4:
                    await asyncio.sleep(0.01)
        runs = scheduled_runs()
        self.assertEqual([(row['filename'], row['status'], row['result']['inspection']['first_line']) for row in runs],
                         [(first.name, 'completed', 1), (first.name, 'completed', 2),
                          ('report-07.log', 'completed', 1), ('report-08.log', 'completed', 1)])
        self.assertEqual(main.get_inspection_schedule()['next_run_at'], at(10, 9))
        with projects.scope('other'):
            self.assertEqual(scheduled_runs(), [])
            self.assertIsNone(main.get_inspection_schedule()['last_run'])

    async def test_pattern_without_match_reports_failed_run_and_discovers_later_file(self):
        main.save_inspection_schedule(self.settings.model_copy(update={'source_mode': 'pattern', 'pattern': 'new-*.log'}))
        self.clock.time.return_value = at(6, 9)
        main.run_due_inspection()
        failed, = scheduled_runs()
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('没有找到符合巡检规则的日志', failed['error'])
        self.assertEqual(main.get_inspection_schedule()['next_run_at'], at(7, 9))
        self.model.assert_not_called()

        matching = self.log.with_name('new-log.log')
        matching.write_text(log_line('found-next-day'))
        self.clock.time.return_value = at(7, 9)
        main.run_due_inspection()
        _, completed = scheduled_runs()
        self.assertEqual((completed['filename'], completed['status']), (matching.name, 'completed'))

    async def test_pattern_must_use_a_log_basename(self):
        for pattern in ('', '../*.log', 'nested/*.log', 'nested\\*.log', '*.log.bak'):
            with self.subTest(pattern=pattern), self.assertRaises(ValidationError):
                ScheduleSettings(enabled=True, source_mode='pattern', pattern=pattern)

    async def test_missing_file_reports_start_failure_with_next_run(self):
        main.save_inspection_schedule(self.settings)
        self.log.unlink()
        self.clock.time.return_value = at(6, 9)
        async with main.lifespan(main.app):
            run = await self.wait_for_run('failed')
            self.assertIn('日志文件不存在', run['error'])
            self.assertEqual(main.get_analysis(run['job_id'])['error'], run['error'])
            self.assertEqual(main.get_inspection_schedule()['next_run_at'], at(7, 9))
            self.model.assert_not_called()
