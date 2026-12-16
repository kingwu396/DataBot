import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse

import alerts
import feishu
import main
import projects


class ProjectTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name).resolve()
        overrides = patch.multiple(main, DATA_DIR=self.root, DB_PATH=self.root / 'legacy.db',
                                   LOG_DIR=self.root, SECRET_PATH=self.root / 'key',
                                   SCHEDULE_POLL_SECONDS=.02)
        overrides.start()
        self.addCleanup(overrides.stop)
        async with main.lifespan(main.app):
            pass
        main.create_project(projects.Create(id='alpha', name='项目 A', owner='小李'))
        main.create_project(projects.Create(id='beta', name='项目 B'))

    async def request(self, key, action, method='GET'):
        req = Request({'type': 'http', 'method': method, 'path': '/api/analyses',
                       'query_string': f'project={key}'.encode(), 'headers': []})

        async def call_next(_):
            return JSONResponse(await asyncio.to_thread(action))

        return await main.select_project(req, call_next)

    async def test_names_paths_and_archive(self):
        for key in ('../data', 'a/b', '..', 'A', 'a?b'):
            with self.assertRaises(ValidationError):
                projects.Create(id=key, name='不允许')
        with self.assertRaises(HTTPException):
            main.create_project(projects.Create(id='third', name='项目 A'))
        self.assertFalse((self.root / 'projects' / 'third').exists())
        with self.assertRaises(HTTPException):
            main.archive_project('default', main.ArchiveProject(archived=True))
        self.assertEqual((await self.request('missing', main.history)).status_code, 404)
        main.edit_project('alpha', projects.Details(name='新的名称', owner='小张'))
        with projects.scope('alpha'):
            log = main.log_dir() / 'keep.log'
            log.write_text('unchanged')
            job = main.new_job('keep.log')
        with self.assertRaises(HTTPException):
            main.archive_project('alpha', main.ArchiveProject(archived=True))
        with projects.scope('alpha'):
            main.update(job, status='completed')
        main.archive_project('alpha', main.ArchiveProject(archived=True))
        self.assertEqual((await self.request('alpha', main.history, 'POST')).status_code, 409)
        archived = await self.request('alpha', main.history)
        self.assertEqual(json.loads(archived.body)[0]['id'], job)
        main.archive_project('alpha', main.ArchiveProject(archived=False))
        async with main.lifespan(main.app):
            row = next(p for p in main.list_projects() if p['id'] == 'alpha')
            self.assertEqual((row['owner'], row['name'], row['log_count']), ('小张', '新的名称', 1))
            self.assertEqual(log.read_text(), 'unchanged')

    async def test_same_filename_separate_models_queues_and_backups(self):
        def setup():
            key = projects.current.get()
            (main.log_dir() / 'same.log').write_text(key)
            (main.data_dir() / 'raw' / 'input.csv').write_text(key)
            config = main.default_settings()
            config['profiles']['openai']['model'] = key
            main.save_settings(main.ModelSettings(**config, api_key='test-' + key))
            main.start_daily_backup()
            main.run_due_backup()
            return main.new_job('same.log', incremental=True)

        jobs = await asyncio.gather(*(self.request(p, setup, 'POST') for p in ('alpha', 'beta')))
        ids = [json.loads(r.body) for r in jobs]
        self.assertEqual(main.history(), [])
        self.assertFalse(main.get_settings()['has_api_key'])
        self.assertEqual(main.get_daily_backups()['versions'], [])
        for i, key in enumerate(('alpha', 'beta')):
            with projects.scope(key):
                self.assertEqual(main.task_settings()['api_key'], 'test-' + key)
                self.assertEqual(main.get_settings()['profiles']['openai']['model'], key)
                self.assertEqual([row['id'] for row in main.history()], [ids[i]])
                self.assertEqual(main.log_path('same.log').read_text(), key)
                with self.assertRaises(HTTPException):
                    main.get_analysis(ids[1-i])
                version, = main.get_daily_backups()['versions']
                with ZipFile(main.download_daily_backup(version['id']).path) as archive:
                    self.assertEqual(archive.read('input.csv').decode(), key)
                with main.connect() as db:
                    active = db.execute('SELECT active_job FROM inspection_checkpoints').fetchone()[0]
                self.assertEqual(active, ids[i])

    async def test_independent_background_schedules(self):
        for key in ('alpha', 'beta'):
            with projects.scope(key):
                (main.log_dir() / 'same.log').write_text('2026-12-15 10:00:00 INFO ok\n')
                config = main.default_settings()
                config['profiles']['openai']['model'] = key
                main.save_settings(main.ModelSettings(**config))
                main.save_inspection_schedule(main.ScheduleSettings(enabled=True, filename='same.log'))
                with main.connect() as db:
                    db.execute('UPDATE inspection_schedule SET next_run_at=?', (time.time()-60,))
        with patch('model_agents.call_model', return_value='{"findings":[]}') as model:
            async with main.lifespan(main.app):
                async with asyncio.timeout(5):
                    while not all(p['last'] and p['last']['status'] == 'completed'
                                  for p in main.list_projects() if p['id'] != 'default'):
                        await asyncio.sleep(.03)
                self.assertIsNone(main.get_inspection_schedule()['last_run'])
            self.assertEqual(sorted(c.args[0]['model'] for c in model.call_args_list), ['alpha', 'beta'])

    async def test_feishu_links_after_redaction_and_default_compatibility(self):
        job = 'a' * 32
        link = feishu.result_link(job, 'F2')
        self.assertTrue(link.endswith('?analysis=' + job + '&finding=F2'))
        with projects.scope('alpha'):
            self.assertEqual(alerts.redact_delivery(feishu.result_link(job, 'F2')), link + '&project=alpha')
        self.assertEqual(feishu.result_link(job, 'F2'), link)

    async def test_symlink_sources_are_not_followed(self):
        with projects.scope('beta'):
            logs = main.log_dir()
            logs.rmdir()
            logs.symlink_to(self.root, target_is_directory=True)
            with self.assertRaises(HTTPException):
                main.list_logs()
        self.assertTrue(next(p for p in main.list_projects() if p['id']=='beta')['unavailable'])
