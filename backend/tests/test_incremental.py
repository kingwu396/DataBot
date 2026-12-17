import asyncio
import json
import re
import tempfile
import unittest
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import HTTPException

import main
import model_agents as agents
import summary_agents


def line(marker, level='ERROR'):
    return f'2026-12-02 09:58:00 sync.py[line:10] {level}: {marker}\n'.encode()


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.root = Path(resources.enter_context(tempfile.TemporaryDirectory()))
        resources.enter_context(patch.multiple(main, DB_PATH=self.root / 'test.sqlite3', DATA_DIR=self.root))
        self.path = self.root / 'demo.log'
        self.restart()
        self.config = {'provider': 'openai', 'model': 'mock', 'redact': False, 'mode': 'raw'}
        self.recognized = []
        resources.enter_context(patch.object(agents, 'call_model', side_effect=self.model))

    def restart(self):
        async def start():
            async with main.lifespan(main.app):
                pass
        asyncio.run(start())

    def append(self, content):
        with self.path.open('ab') as source:
            source.write(content)

    def model(self, config, system, user, timeout):
        if system != agents.IDENTIFY_SYSTEM:
            items = json.loads(user.split('\n', 1)[1])
            return json.dumps({'issues': [{'finding_id': item['id'], 'possible_cause': '待确认',
                                          'next_step': '检查日志'} for item in items]})
        refs = re.findall(r'\[(B\d+)\] ([^\n]*)', user)
        self.recognized.extend(text for _, text in refs)
        return json.dumps({'findings': [{'summary': text, 'refs': [ref], 'kind': '明确错误', 'severity': '一般'}
                                        for ref, text in refs]})

    def run_inspection(self):
        job = main.new_job(self.path.name, incremental=True)
        main.inspect_file(job, self.path, self.config)
        return main.get_analysis(job)

    def checkpoint(self):
        with main.connect() as db:
            row = db.execute('SELECT state FROM inspection_checkpoints WHERE filename=?', (self.path.name,)).fetchone()
        return json.loads(row['state'])

    def test_analyze_defaults_to_incremental_when_the_request_omits_the_option(self):
        async def submit():
            response = await main.analyze(main.AnalyzeRequest(filename=self.path.name))
            running = asyncio.all_tasks() - {asyncio.current_task()}
            await asyncio.gather(*running)
            return main.get_analysis(response['id'])

        self.path.write_bytes(line('initial-record'))
        with patch.object(main, 'LOG_DIR', self.root), patch.object(main, 'task_settings', return_value=self.config):
            first = asyncio.run(submit())
            self.assertEqual(first['status'], 'completed', first['error'])
            self.assertEqual(first['result']['inspection']['first_line'], 1)
            self.recognized.clear()
            unchanged = asyncio.run(submit())
            self.assertTrue(unchanged['result']['inspection']['no_new_data'])
            self.assertEqual(self.recognized, [])
            self.append(line('appended-record'))
            second = asyncio.run(submit())
            self.assertEqual(second['status'], 'completed', second['error'])
            self.assertEqual(second['result']['inspection']['first_line'], 2)
            self.assertTrue(any('appended-record' in item for item in self.recognized))
            self.assertFalse(any('initial-record' in item for item in self.recognized))

    def test_auto_selects_once_per_window_and_does_not_resend_the_whole_log(self):
        self.config.pop('mode')
        self.path.write_bytes(line('repeated', 'INFO') * 500)
        with patch.object(agents, 'call_model', return_value='{"findings":[]}') as model:
            first = self.run_inspection()
            self.assertEqual(first['status'], 'completed', first['error'])
            result = first['result']
            self.assertEqual(result['agents']['recognition']['mode'], 'summary')
            self.assertLess(result['local_summary']['summary_input_bytes'], result['local_summary']['raw_input_bytes'])
            model.assert_called_once()
            self.assertEqual(model.call_args.args[1], summary_agents.IDENTIFY_SUMMARY)
            self.append(line('only-new', 'INFO'))
            second = self.run_inspection()
            self.assertEqual(second['status'], 'completed', second['error'])
            self.assertEqual(second['result']['agents']['recognition']['mode'], 'raw')
            self.assertEqual(model.call_count, 2)
            self.assertEqual(model.call_args.args[1], agents.IDENTIFY_SYSTEM)
            self.assertIn('only-new', model.call_args.args[2])
            self.assertNotIn('repeated', model.call_args.args[2])

    def test_auto_keeps_raw_when_summary_costs_more(self):
        self.config['mode'] = 'auto'
        self.path.write_bytes(b''.join(line(word) for word in 'abcdefghijaa'))
        row = self.run_inspection()
        self.assertEqual(row['status'], 'completed', row['error'])
        cost = row['result']['local_summary']
        self.assertGreater(cost['summary_input_bytes'], cost['raw_input_bytes'])
        self.assertEqual(row['result']['agents']['recognition']['mode'], 'raw')
        self.assertEqual(len(self.recognized), 12)

    def test_stop_releases_incremental_slot_without_advancing_the_checkpoint(self):
        self.path.write_bytes(line('confirmed'))
        self.assertEqual(self.run_inspection()['status'], 'completed')
        confirmed = self.checkpoint()['checkpoint']
        self.append(line('unconfirmed'))
        job = main.new_job(self.path.name, incremental=True)
        started, release = Event(), Event()

        def paused_model(*args):
            started.set()
            release.wait(timeout=5)
            return self.model(*args)

        with ThreadPoolExecutor(max_workers=1) as worker, patch.object(agents, 'call_model', side_effect=paused_model) as model:
            try:
                running = worker.submit(main.inspect_file, job, self.path, self.config)
                self.assertTrue(started.wait(timeout=2))
                self.assertEqual(main.stop_analysis(job)['status'], 'stopping')
                running.result(timeout=2)
                model.assert_called_once()
                row = main.get_analysis(job)
                self.assertEqual(row['status'], 'cancelled')
                self.assertEqual(row['result']['recognition_progress']['segments'][0]['status'], 'interrupted')
                self.assertEqual(self.checkpoint()['checkpoint'], confirmed)
                self.assertEqual(main.stop_analysis(job)['status'], 'cancelled')
                self.assertFalse(release.is_set())
            finally:
                release.set()

        self.append(line('new data'))
        retried = self.run_inspection()
        self.assertEqual(retried['status'], 'completed')
        self.assertEqual(retried['result']['inspection']['first_line'], 2)
        self.assertEqual(retried['result']['inspection']['last_line'], 2)
        self.assertEqual(main.get_analysis(job)['status'], 'cancelled')
        self.assertEqual(self.run_inspection()['result']['inspection']['first_line'], 3)

    def test_stop_a_pending_upload_cleans_up_without_model_calls(self):
        self.path.write_bytes(line('uploaded'))
        job = main.new_job(self.path.name)
        with patch.object(agents, 'call_model') as model:
            self.assertEqual(main.stop_analysis(job)['status'], 'stopping')
            main.process(job, self.path, True, self.config)
            model.assert_not_called()
        self.assertEqual(main.get_analysis(job)['status'], 'cancelled')
        self.assertFalse(self.path.exists())
        self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[job])), {'deleted': 1, 'archived': 0})

    def test_appends_keep_original_positions_and_empty_run_uses_no_model(self):
        first, second = line('first'), line('second')
        self.path.write_bytes(first)
        self.assertEqual(self.run_inspection()['status'], 'completed')
        self.recognized.clear()
        self.append(second)
        row = self.run_inspection()
        self.assertEqual(row['status'], 'completed', row['error'])
        self.assertEqual(len(self.recognized), 1)
        self.assertIn('second', self.recognized[0])
        result = row['result']
        self.assertEqual(result['inspection']['first_line'], 2)
        recognition = result['agents']['recognition']
        self.assertEqual(recognition['segments'][0]['start_byte'], len(first))
        self.assertEqual(recognition['findings'][0]['lines'], [2])
        self.assertIn('第 2 行', result['agents']['analysis'])
        self.assertEqual(self.checkpoint()['checkpoint']['offset'], len(first + second))
        with ZipFile(main.download_evidence(row['id']).path) as backup:
            self.assertEqual(backup.read('line-2.log'), second)
            manifest = json.loads(backup.read('manifest.json'))
            self.assertEqual(manifest['records'][0]['start_byte'], len(first))
            self.assertEqual(manifest['source_range']['filename'], self.path.name)
        self.recognized.clear()
        self.assertTrue(self.run_inspection()['result']['inspection']['no_new_data'])
        self.assertEqual(self.recognized, [])
        self.assertEqual(self.path.read_bytes(), first + second)

    def test_partial_coverage_retries_fixed_range_before_new_appends(self):
        first = line('start')
        self.path.write_bytes(first)
        self.run_inspection()
        self.append(line('right') + line('wrong'))

        def flaky(config, system, user, timeout):
            if system == agents.IDENTIFY_SYSTEM and 'wrong' in user:
                raise agents.ModelError('模拟临时故障', True)
            return self.model(config, system, user, timeout)

        with patch.multiple(agents, call_model=flaky, CHUNK_BYTES=len(line('right')), MAX_RETRIES=0):
            partial = self.run_inspection()
        self.assertEqual(partial['status'], 'partial', partial['error'])
        self.assertEqual(self.checkpoint()['checkpoint']['offset'], len(first))
        self.assertEqual(partial['result']['agents']['recognition']['findings'][0]['lines'], [2])
        self.append(line('later'))
        self.recognized.clear()
        retry = self.run_inspection()
        self.assertTrue(retry['result']['inspection']['retry'])
        self.assertEqual(retry['result']['inspection']['first_line'], 2)
        self.assertEqual(retry['result']['inspection']['last_line'], 3)
        self.assertEqual([text.rsplit(' ', 1)[-1] for text in self.recognized], ['right', 'wrong'])
        self.assertEqual(self.run_inspection()['result']['inspection']['first_line'], 4)

    def test_restart_keeps_pending_range_and_releases_running_slot(self):
        self.path.write_bytes(line('start'))
        self.run_inspection()
        self.append(line('retry'))
        job = main.new_job(self.path.name, incremental=True)
        with patch.object(main, 'process', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                main.inspect_file(job, self.path, self.config)
        self.restart()
        self.assertEqual(main.get_analysis(job)['status'], 'failed')
        self.append(line('later'))
        retry = self.run_inspection()
        self.assertTrue(retry['result']['inspection']['retry'])
        self.assertEqual(retry['result']['inspection']['last_line'], 2)
        self.assertEqual(self.run_inspection()['result']['inspection']['first_line'], 3)

    def test_replacement_and_truncation_restart_from_head(self):
        self.path.write_bytes(line('original') * 2)
        self.run_inspection()
        replacement = self.root / 'replacement.log'
        replacement.write_bytes(line('replacement'))
        replacement.replace(self.path)
        replaced = self.run_inspection()['result']['inspection']
        self.assertEqual(replaced['first_line'], 1)
        self.assertIn('替换', replaced['reset_reason'])
        self.path.write_bytes(b'')
        cleared = self.run_inspection()['result']['inspection']
        self.assertTrue(cleared['no_new_data'])
        self.assertIn('截断', cleared['reset_reason'])
        self.append(line('again'))
        self.assertEqual(self.run_inspection()['result']['inspection']['first_line'], 1)

    def test_append_while_model_runs_and_partial_line_wait_for_next_scan(self):
        initial = line('initial')
        appended = line('added')
        self.path.write_bytes(initial)
        extended = False

        def growing(config, system, user, timeout):
            nonlocal extended
            if not extended and system == agents.IDENTIFY_SYSTEM:
                self.append(appended[:-1])
                extended = True
            return self.model(config, system, user, timeout)

        with patch.object(agents, 'call_model', side_effect=growing):
            self.assertEqual(self.run_inspection()['status'], 'completed')
        self.assertEqual(self.checkpoint()['checkpoint']['offset'], len(initial))
        self.assertTrue(self.run_inspection()['result']['inspection']['no_new_data'])
        self.append(b'\n')
        self.assertEqual(self.run_inspection()['result']['inspection']['first_line'], 2)

    def test_rotation_during_analysis_does_not_commit_previous_file(self):
        self.path.write_bytes(line('old'))
        replacement = self.root / 'replacement.log'
        replacement.write_bytes(line('new'))

        def rotate(config, system, user, timeout):
            if system == agents.IDENTIFY_SYSTEM and replacement.exists():
                replacement.replace(self.path)
            return self.model(config, system, user, timeout)

        with patch.object(agents, 'call_model', side_effect=rotate):
            failed = self.run_inspection()
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(failed['result']['failure_stage'], 'verifying')
        self.assertEqual(failed['result']['evidence_backup']['status'], 'completed')
        self.assertIn('原始日志发生变化', failed['error'])
        with ZipFile(main.download_evidence(failed['id']).path) as archive:
            self.assertEqual(archive.read('line-1.log'), line('old'))
        self.assertNotIn('checkpoint', self.checkpoint())
        retry = self.run_inspection()
        self.assertEqual(retry['status'], 'completed', retry['error'])
        self.assertEqual(retry['result']['inspection']['first_line'], 1)
        self.assertIn('替换', retry['result']['inspection']['reset_reason'])

    def test_only_one_incremental_job_can_reserve_the_same_file(self):
        self.path.write_bytes(line('start'))
        first = main.new_job(self.path.name, incremental=True)
        with self.assertRaises(HTTPException) as error:
            main.new_job(self.path.name, incremental=True)
        self.assertEqual(error.exception.status_code, 409)
        main.inspect_file(first, self.path, self.config)
        self.assertTrue(self.run_inspection()['result']['inspection']['no_new_data'])

    def test_summary_mode_keeps_evidence_in_original_coordinates(self):
        initial, added = line('initial'), line('second')
        self.path.write_bytes(initial)
        self.run_inspection()
        self.append(added)
        self.config['mode'] = 'summary'

        def summarized(config, system, user, timeout):
            if system == summary_agents.IDENTIFY_SUMMARY:
                samples = [json.loads(text) for text in user.splitlines()[1:]]
                self.assertEqual(len(samples), 1)
                self.assertIn('second', samples[0]['sample'])
                return json.dumps({'findings': [{'summary': '补充报错', 'refs': [samples[0]['ref']],
                                                 'kind': '明确错误', 'severity': '一般'}]})
            return self.model(config, system, user, timeout)

        with patch.object(agents, 'call_model', side_effect=summarized):
            row = self.run_inspection()
        self.assertEqual(row['status'], 'completed', row['error'])
        result = row['result']['agents']
        self.assertEqual(result['recognition']['segments'][0]['first_ref_line'], 2)
        self.assertEqual(result['recognition']['findings'][0]['refs'], ['L2'])
        self.assertIn('第 2 行', result['analysis'])
        with ZipFile(main.download_evidence(row['id']).path) as backup:
            self.assertEqual(backup.read('line-2.log'), added)

    def test_failed_model_keeps_unconfirmed_initial_range(self):
        self.path.write_bytes(line('initial'))
        with patch.object(agents, 'call_model', side_effect=agents.ModelError('模拟配置故障', False)):
            self.assertEqual(self.run_inspection()['status'], 'failed')
        self.assertNotIn('checkpoint', self.checkpoint())
        self.append(line('added'))
        retry = self.run_inspection()['result']['inspection']
        self.assertEqual((retry['first_line'], retry['last_line'], retry['retry']), (1, 1, True))
        self.assertEqual(self.run_inspection()['result']['inspection']['first_line'], 2)

    def test_failed_evidence_write_preserves_checkpoint_and_retries_exact_range(self):
        first = line('initial')
        error_record = line('second') + b'Traceback (most recent call last):\nValueError: bad input\n'
        self.path.write_bytes(first)
        initial = self.run_inspection()
        self.assertEqual(initial['status'], 'completed', initial['error'])
        confirmed = self.checkpoint()['checkpoint']
        self.append(error_record)

        with patch('evidence_backup.os.replace', side_effect=PermissionError):
            failed = self.run_inspection()
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('证据备份写入失败', failed['error'])
        self.assertEqual(failed['result']['failure_stage'], 'backing_up')
        self.assertEqual(failed['result']['evidence_backup']['status'], 'failed')
        self.assertTrue(failed['result']['agents']['analysis'])
        self.assertEqual(self.checkpoint()['checkpoint'], confirmed)
        with self.assertRaises(HTTPException) as response:
            main.download_evidence(failed['id'])
        self.assertEqual(response.exception.status_code, 404)

        self.restart()
        self.append(line('later'))
        retry = self.run_inspection()
        self.assertEqual(retry['status'], 'completed', retry['error'])
        inspection = retry['result']['inspection']
        self.assertEqual((inspection['first_line'], inspection['last_line'], inspection['retry']), (2, 4, True))
        with ZipFile(main.download_evidence(retry['id']).path) as archive:
            self.assertEqual(set(archive.namelist()), {'line-2.log', 'manifest.json'})
            self.assertEqual(archive.read('line-2.log'), error_record)
            record, = json.loads(archive.read('manifest.json'))['records']
            self.assertEqual(record['record_line'], 2)
            self.assertEqual((record['start_byte'], record['end_byte']), (len(first), len(first + error_record)))
        self.assertEqual(self.run_inspection()['result']['inspection']['first_line'], 5)


if __name__ == '__main__':
    unittest.main()
