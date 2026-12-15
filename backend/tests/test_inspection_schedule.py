import asyncio
import json
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import main
import model_agents
from inspection_schedule import ScheduleSettings, TIME_ZONE


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=TIME_ZONE).timestamp()


def log_line(marker):
    return f'2026-12-06 09:58:00 sync.py[line:10] INFO: {marker}\n'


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
        self.assertEqual(main.save_inspection_schedule(self.settings)['next_run_at'], at(6, 9))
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
        with self.log.open('a') as source:
            source.write(log_line('later'))
        self.model.side_effect = None
        self.clock.time.return_value = at(7, 9)
        async with main.lifespan(main.app):
            run = await self.wait_for_run('completed')
            recovered = main.get_analysis(run['job_id'])['result']['inspection']
            self.assertTrue(recovered['retry'])
            self.assertEqual(recovered['last_line'], 1)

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
