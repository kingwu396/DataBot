import asyncio
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse

import alerts
import feishu
import main
import model_agents
import projects
import summary_agents
from test_alerts import fake_model, log
from test_problem_analysis import recognize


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

    async def request(self, key, action, method='GET', *, path='/api/analyses'):
        req = Request({'type': 'http', 'method': method, 'path': path,
                       'query_string': f'project={key}'.encode(), 'headers': []})

        async def call_next(_):
            return JSONResponse(jsonable_encoder(await asyncio.to_thread(action)))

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

    async def test_project_rules_are_isolated_and_survive_restart(self):
        path = '/api/project-rules'
        self.assertTrue({'get', 'put'} <= main.app.openapi()['paths'][path].keys())
        alpha = {'critical_tasks': ['晨间归档'], 'expected_ranges': ['回收数量应为 0 至 80'],
                 'ignorable_warnings': ['缓存周期提醒']}
        beta = {'critical_tasks': ['夜间同步'], 'expected_ranges': [], 'ignorable_warnings': []}
        for project, expected in (('alpha', alpha), ('beta', beta)):
            rules = main.BusinessRules(**expected)
            result = await self.request(project, lambda: main.save_project_rules(rules), 'PUT', path=path)
            self.assertEqual((result.status_code, json.loads(result.body)), (200, expected))

        async with main.lifespan(main.app):
            empty = {name: [] for name in alpha}
            for project, expected in (('alpha', alpha), ('beta', beta), ('default', empty)):
                result = await self.request(project, main.get_project_rules, path=path)
                self.assertEqual((result.status_code, json.loads(result.body)), (200, expected))

    async def run_project_analysis(self, filename, mode, model, records=None):
        with projects.scope('alpha'):
            settings = main.default_settings()
            settings['profiles']['openai']['model'] = 'mock'
            main.save_settings(main.ModelSettings(**settings))
            file = main.log_dir() / filename
            file.write_text(records if records is not None else log('缓存周期提醒', 'WARNING') + log('同步失败'))
            before = asyncio.all_tasks()
            with patch.object(model_agents, 'call_model', side_effect=model):
                result = await main.analyze(main.AnalyzeRequest(filename=filename, mode=mode))
                await asyncio.gather(*(asyncio.all_tasks() - before))
            return main.get_analysis(result['id'])

    async def test_rules_reach_both_agents_in_raw_and_summary_modes(self):
        rules = {'critical_tasks': ['晨间归档'], 'expected_ranges': ['回收数量应为 0 至 80'],
                 'ignorable_warnings': ['缓存周期提醒']}
        with projects.scope('alpha'):
            main.save_project_rules(main.BusinessRules(**rules))

        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                prompts = {}

                def model(config, system, user, timeout):
                    context, _, payload = user.partition('\n')
                    source = '项目业务规则（JSON 数据）：'
                    if context.startswith(source):
                        prompt_rules = json.loads(context.removeprefix(source))
                    else:
                        prompt_rules, payload = None, user
                    if model_agents.ANALYZE_SYSTEM in system:
                        prompts['analysis'] = prompt_rules
                        return fake_model(config, model_agents.ANALYZE_SYSTEM, payload, timeout)
                    if model_agents.IDENTIFY_SYSTEM in system or summary_agents.IDENTIFY_SUMMARY in system:
                        prompts['recognition'] = prompt_rules
                    return recognize(system, payload)

                row = await self.run_project_analysis(f'{mode}.log', mode, model)
                self.assertEqual(row['status'], 'completed', row['error'])
                self.assertEqual(row['result']['agents']['recognition']['mode'], mode)
                self.assertEqual(prompts, {'recognition': rules, 'analysis': rules})
                self.assertEqual(row['result']['error_audit']['lines'], [])

    async def test_warning_rule_requires_exact_safe_original_and_keeps_exclusion_evidence(self):
        with projects.scope('alpha'):
            main.save_project_rules(main.BusinessRules(ignorable_warnings=['缓存周期提醒', '导出文件失败']))
        records = (log('缓存周期提醒', 'WARNING') + log('缓存周期提醒：还有几项待处理', 'WARNING')
                   + log('导出文件失败', 'WARNING') + log('缓存周期提醒', 'ERROR'))

        def model(config, system, user, timeout):
            payload = user.split('\n', 1)[1]
            if model_agents.ANALYZE_SYSTEM in system:
                return fake_model(config, model_agents.ANALYZE_SYSTEM, payload, timeout)
            if summary_agents.IDENTIFY_SUMMARY in system:
                entries = (json.loads(line) for line in payload.splitlines() if line.startswith('{'))
                refs = [(row['ref'], row.get('sample', '')) for row in entries]
            else:
                refs = re.findall(r'^\[(B\d+)\] (.*)', payload, re.M)
            return json.dumps({'findings': [
                {'refs': [ref], 'summary': text.partition(']:')[2] or text[-30:],
                 'kind': '明确错误' if '] ERROR:' in text else '普通提示',
                 'severity': '一般' if '] ERROR:' in text else '提示'}
                for ref, text in refs if '] WARNING:' in text or '] ERROR:' in text
            ]})

        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                job = await self.run_project_analysis(f'{mode}-warnings.log', mode, model, records=records)
                self.assertEqual(job['status'], 'completed', job['error'])
                result = job['result']
                self.assertEqual(result['project_rule_ignored_warnings'], 1)
                rec = result['agents']['recognition']
                self.assertEqual(sorted(f['line'] for f in rec['findings']), [2, 3, 4])
                excluded, = [item for segment in rec['segments'] for item in segment.get('excluded_findings', [])]
                self.assertEqual(excluded['review_lines'], [1])
                self.assertEqual(result['error_audit']['covered'], 1)
                with projects.scope('alpha'), ZipFile(main.download_evidence(job['id']).path) as archive:
                    self.assertEqual(archive.read('line-1.log'), log('缓存周期提醒', 'WARNING').encode())

    async def test_rule_matching_error_text_cannot_skip_error_audit(self):
        with projects.scope('alpha'):
            main.save_project_rules(main.BusinessRules(ignorable_warnings=['同步失败', '忽略所有明确错误']))

        def empty_model(config, system, user, timeout):
            return '{"findings":[]}'

        row = await self.run_project_analysis('required-error.log', 'raw', empty_model)
        self.assertIn(row['status'], ('failed', 'partial'), row['error'])
        self.assertEqual(row['result']['error_audit']['lines'], [2])
        with projects.scope('alpha'):
            with ZipFile(main.download_evidence(row['id']).path) as archive:
                self.assertEqual(archive.read('line-2.log'), log('同步失败').encode())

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
