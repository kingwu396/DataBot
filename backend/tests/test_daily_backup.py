import asyncio
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

from fastapi import HTTPException

import main
from daily_backup import BackupSettings, archive_dir
from inspection_schedule import TIME_ZONE


def at(month, day, hour=2, year=2026):
    return datetime(year, month, day, hour, tzinfo=TIME_ZONE).timestamp()


class DailyBackupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'raw'
        self.source.mkdir()
        self.orders = self.source / 'orders.csv'
        self.orders.write_text('id,quantity\n1,3\n')
        self.clock = Mock(wraps=time)
        self.clock.time.return_value = at(9, 1)
        overrides = patch.multiple(main, DATA_DIR=self.root, DB_PATH=self.root / 'test.sqlite3',
                                   SECRET_PATH=self.root / 'secret', time=self.clock, SCHEDULE_POLL_SECONDS=.02)
        overrides.start()
        self.addCleanup(overrides.stop)
        async with main.lifespan(main.app):
            pass

    def run_manual(self, timestamp):
        self.clock.time.return_value = timestamp
        job_id = main.start_daily_backup()['id']
        main.run_due_backup()
        return next(run for run in main.get_daily_backups()['runs'] if run['id'] == job_id)

    async def test_monthly_retention_replaces_only_managed_files_and_restores(self):
        (self.source / 'empty').mkdir()
        nested = self.source / 'stock'
        nested.mkdir()
        (nested / 'inventory.txt').write_bytes(b'3\r\n')
        september = self.run_manual(at(9, 2))
        october = self.run_manual(at(10, 2))
        old_paths = [Path(main.download_daily_backup(run['id']).path) for run in (september, october)]
        unmanaged = archive_dir(self.root) / 'raw-2026-09-unmanaged.zip'
        unmanaged.write_bytes(b'keep this')
        self.orders.write_text('id,quantity\n1,4\n')
        replacement = self.run_manual(at(10, 3))
        self.run_manual(at(11, 1))
        self.run_manual(at(12, 1))
        self.assertEqual([row['month'] for row in main.get_daily_backups()['versions']], ['2026-12', '2026-11', '2026-10'])
        self.assertTrue(all(not path.exists() for path in old_paths))
        self.assertEqual(unmanaged.read_bytes(), b'keep this')
        self.assertEqual(replacement['files'], 2)
        restore = self.root / 'restore'
        with ZipFile(main.download_daily_backup(replacement['id']).path) as archive:
            self.assertIsNone(archive.testzip())
            archive.extractall(restore)
        self.assertEqual((restore / 'orders.csv').read_bytes(), self.orders.read_bytes())
        self.assertEqual((restore / 'stock' / 'inventory.txt').read_bytes(), b'3\r\n')
        self.assertTrue((restore / 'empty').is_dir())
        self.run_manual(at(1, 1, year=2027))
        self.assertEqual([row['month'] for row in main.get_daily_backups()['versions']], ['2027-01', '2026-12', '2026-11'])

    async def test_failed_replacement_preserves_previous_archive_and_excludes_symlinks(self):
        original = self.run_manual(at(12, 1))
        archived = Path(main.download_daily_backup(original['id']).path)
        original_bytes = archived.read_bytes()
        self.orders.write_text('changed')
        with patch('daily_backup.os.replace', side_effect=PermissionError):
            failed = self.run_manual(at(12, 2))
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('无法读写备份', failed['error'])
        forbidden = self.root / 'private.txt'
        forbidden.write_text('test data outside raw')
        (self.source / 'escape.txt').symlink_to(forbidden)
        failed = self.run_manual(at(12, 3))
        self.assertIn('符号链接', failed['error'])
        self.assertEqual(archived.read_bytes(), original_bytes)
        self.assertEqual(list(archived.parent.iterdir()), [archived])
        self.assertEqual(main.get_daily_backups()['versions'][0]['id'], original['id'])

    async def test_restart_catches_up_once_and_can_pause(self):
        self.clock.time.return_value = at(12, 1, 1)
        plan = main.save_daily_backups(BackupSettings(enabled=True))
        self.assertEqual(plan['next_run_at'], at(12, 1))
        self.orders.write_text('latest')
        self.clock.time.return_value = at(12, 5, 3)
        async with main.lifespan(main.app):
            async with asyncio.timeout(3):
                while not main.get_daily_backups()['versions']:
                    await asyncio.sleep(.01)
            status = main.get_daily_backups()
            self.assertEqual(status['next_run_at'], at(12, 6))
            run, = status['runs']
            self.assertEqual(run['trigger'], 'scheduled')
            with ZipFile(main.download_daily_backup(run['id']).path) as archive:
                self.assertEqual(archive.read('orders.csv'), b'latest')
        async with main.lifespan(main.app):
            await asyncio.sleep(.06)
            self.assertEqual(main.get_daily_backups()['runs'], [run])
            self.assertIsNone(main.save_daily_backups(BackupSettings())['next_run_at'])
            self.clock.time.return_value = at(12, 7, 3)
            await asyncio.sleep(.06)
            self.assertEqual(main.get_daily_backups()['runs'], [run])

    async def test_concurrent_manual_requests_share_one_slot(self):
        main.start_daily_backup()
        with self.assertRaises(HTTPException) as duplicate:
            main.start_daily_backup()
        self.assertEqual(duplicate.exception.status_code, 409)
