import asyncio
import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

import main
import model_agents as agents
import summary_agents
import summary_review


INPUT = (
    '2026-12-02 09:58:00 sync.py[line:34] INFO: 同步失败 token=example-private，待人工核查\n'
    'Traceback (most recent call last):\nValueError: bad result\n'
    '2026-12-02 09:58:01 sync.py[line:42] INFO: 下一批同步成功\n'
)


class SummaryJobTests(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.data = Path(self.resources.enter_context(tempfile.TemporaryDirectory()))
        self.resources.enter_context(patch.multiple(main, DATA_DIR=self.data, DB_PATH=self.data / 'test.sqlite3'))
        async def initialize():
            async with main.lifespan(main.app):
                pass

        asyncio.run(initialize())
        self.source = self.data / 'sample.log'
        self.source.write_text(INPUT, encoding='utf-8')
        self.config = {'mode': 'summary', 'provider': 'openai', 'redact': True, 'model': 'mock'}
        self.job = main.new_job(self.source.name)

    def completed_model(self, config, system, user, timeout):
        self.assertNotIn('example-private', user)
        if system == summary_agents.IDENTIFY_SUMMARY:
            rows = [json.loads(line) for line in user.splitlines()[1:] if line.startswith('{')]
            evidence = next(row for row in rows if '同步失败' in row.get('sample', ''))
            return json.dumps({'findings': [
                {'refs': [evidence['ref']], 'summary': '同步失败', 'kind': '明确错误', 'severity': '一般'}
            ]})
        inputs = json.loads(user.split('\n', 1)[1])
        return json.dumps({'issues': [
            {'finding_id': item['id'], 'possible_cause': '待确认', 'next_step': '检查同步输入'}
            for item in inputs
        ]})

    def test_summary_retries_rate_limit_then_archives_original_multiline_evidence(self):
        attempts = 0

        def model(config, system, user, timeout):
            nonlocal attempts
            if system == summary_agents.IDENTIFY_SUMMARY:
                attempts += 1
                if attempts == 1:
                    raise agents.ModelError('HTTP 429', True)
            return self.completed_model(config, system, user, timeout)

        with patch.object(agents, 'call_model', side_effect=model), patch.object(summary_agents.time, 'sleep'):
            main.process(self.job, self.source, False, self.config)
        row = main.get_analysis(self.job)
        result = row['result']
        recognition = result['agents']['recognition']
        self.assertEqual(row['status'], 'completed')
        self.assertEqual(recognition['processed_batches'], 1)
        self.assertEqual(recognition['summarized_records'], 2)
        self.assertEqual(recognition['segments'][0]['attempts'], 2)
        self.assertEqual(recognition['findings'][0]['lines'], [1])
        self.assertEqual(result['agents']['analysis_report']['issues'][0]['finding_id'], 'F1')
        response = main.download_evidence(self.job)
        self.assertEqual(response.media_type, 'application/zip')
        with ZipFile(response.path) as archive:
            self.assertEqual(archive.read('line-1.log'), INPUT.split('2026-12-02 09:58:01')[0].encode())
        self.assertEqual(self.source.read_text(), INPUT)

    def test_archive_disk_error_retains_agent_output_and_reports_failed_stage(self):
        with patch.object(agents, 'call_model', side_effect=self.completed_model), \
                patch('evidence_backup.os.replace', side_effect=PermissionError):
            main.process(self.job, self.source, False, self.config)
        row = main.get_analysis(self.job)
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['result']['failure_stage'], 'backing_up')
        self.assertEqual(row['result']['evidence_backup']['status'], 'failed')
        self.assertIn('同步失败', row['result']['agents']['analysis'])
        self.assertEqual(list((self.data / 'evidence').iterdir()), [])

    def test_bad_model_reference_is_retried_and_never_backed_up(self):
        modes = []

        def model(config, system, user, timeout):
            if system == summary_agents.IDENTIFY_SUMMARY:
                modes.append(config['deepseek_quick'])
                if len(modes) == 1:
                    return '{"findings":[{"summary":"找不到来源","refs":["R999"]}]}'
            return self.completed_model(config, system, user, timeout)

        with patch.object(agents, 'call_model', side_effect=model), patch.object(summary_agents.time, 'sleep'):
            main.process(self.job, self.source, False, self.config)
        result = main.get_analysis(self.job)['result']
        self.assertEqual(modes, [True, False])
        self.assertEqual(result['agents']['recognition']['findings'][0]['lines'], [1])
        self.assertEqual(result['evidence_backup']['records'], 1)

    def test_problem_analysis_retries_malformed_json_within_its_budget(self):
        attempts = 0

        def model(config, system, user, timeout):
            nonlocal attempts
            if system == agents.ANALYZE_SYSTEM:
                attempts += 1
                if attempts == 1:
                    return '以下是分析结果：'
                self.assertIn('上一轮未通过校验', user)
                return '{"issues":[{"finding_id":"F1","possible_cause":"待确认","next_step":"检查同步输入"}]}'
            return self.completed_model(config, system, user, timeout)

        with patch.object(agents, 'call_model', side_effect=model):
            main.process(self.job, self.source, False, self.config)
        row = main.get_analysis(self.job)
        self.assertEqual(row['status'], 'completed', row['error'])
        self.assertEqual(row['result']['agents']['analysis_attempts'], 2)

    def test_numeric_summary_keeps_redacted_values_out_of_extrema(self):
        self.source.write_text(
            '2026-12-02 09:58:00 sync.py[line:1] INFO: token=12345\n'
            '2026-12-02 09:58:01 sync.py[line:1] INFO: token=98765\n'
            '2026-12-02 09:58:02 sync.py[line:2] INFO: 写入 2 条\n'
            '2026-12-02 09:58:03 sync.py[line:2] INFO: 写入 10 条\n'
            '2026-12-02 09:58:04 sync.py[line:3] INFO: 读取 3 条\n'
            '2026-12-02 09:58:05 sync.py[line:3] INFO: 读取 3 条\n', encoding='utf-8')

        def model(config, system, user, timeout):
            self.assertNotIn('12345', user)
            self.assertNotIn('98765', user)
            rows = [json.loads(line) for line in user.splitlines()[1:]]
            self.assertEqual(sum(bool(row.get('numeric_ranges')) for row in rows), 1)
            return '{"findings":[]}'

        with patch.object(agents, 'call_model', side_effect=model):
            main.process(self.job, self.source, False, self.config)
        self.assertEqual(main.get_analysis(self.job)['status'], 'completed')

    def test_split_stack_reference_recovers_the_whole_source_record(self):
        raw = ('2026-12-02 09:58:00 sync.py[line:7] ERROR: 同步失败\n'
               'Traceback (most recent call last):\n' + '  frame of the failing operation\n' * 70
               + 'ValueError: bad result\n').encode()
        self.source.write_bytes(raw)

        def model(config, system, user, timeout):
            if system != summary_agents.IDENTIFY_SUMMARY:
                return '{"issues":[{"finding_id":"F1","possible_cause":"待确认","next_step":"检查同步输入"}]}'
            rows = [json.loads(line) for line in user.splitlines()[1:]]
            found = next((row for row in rows if row.get('sample_offset', 0) > 0), None)
            findings = [{'summary': '堆栈显示同步失败', 'refs': [found['ref']],
                         'kind': '明确错误', 'severity': '一般'}] if found else []
            return json.dumps({'findings': findings})

        with patch.object(summary_agents, 'BATCH_BYTES', 600), patch.object(agents, 'call_model', side_effect=model):
            main.process(self.job, self.source, False, self.config)
        row = main.get_analysis(self.job)
        self.assertEqual(row['status'], 'completed', row['error'])
        recognition = row['result']['agents']['recognition']
        self.assertGreater(recognition['processed_batches'], 1)
        self.assertEqual(recognition['representative_records'], 1)
        self.assertEqual(recognition['findings'][0]['lines'], [1])
        with ZipFile(main.download_evidence(self.job).path) as archive:
            self.assertEqual(archive.read('line-1.log'), raw)

    def test_false_group_count_is_replaced_with_verified_distribution(self):
        self.source.write_text(''.join(
            f'2026-12-02 09:58:0{i} calc.py[line:7] INFO: 补贴计算完成，共{count}条结果\n'
            for i, count in enumerate((0, 0, 1, 0, 2, 0), 1)), encoding='utf-8')

        def model(config, system, user, timeout):
            if system == agents.IDENTIFY_SYSTEM:
                if '[B0]' not in user:
                    return '{"findings":[]}'
                return '{"findings":[{"summary":"全部 6 条计算结果均为 0","refs":["B0"]}]}'
            if system == summary_agents.IDENTIFY_SUMMARY:
                row = json.loads(user.splitlines()[1])
                return json.dumps({'findings': [{'summary': '全部 6 条计算结果均为 0', 'refs': [row['ref']],
                                  'claims': [{'ref': row['ref'], 'metric': 'result_rows', 'zero': 6, 'positive': 0}]}]})
            if system == summary_review.REVIEW_SYSTEM:
                return '{"reviews":[{"id":"Q1","decision":"待确认","refs":["V1"]}]}'
            return '{"issues":[{"finding_id":"F1","possible_cause":"待确认","next_step":"核对输入"}]}'

        with patch.object(agents, 'call_model', side_effect=model):
            main.process(self.job, self.source, False, self.config)
        row = main.get_analysis(self.job)
        self.assertEqual(row['status'], 'completed', row['error'])
        recognition = row['result']['agents']['recognition']
        self.assertEqual(recognition['checked_counts'][0]['positive'], 2)
        self.assertEqual(recognition['findings'][0]['quantity_validation'], 'corrected')
        self.assertEqual(recognition['findings'][0]['verified_counts'][0]['zero'], 4)
        self.assertNotIn('全部 6 条', row['result']['agents']['analysis'])
        with ZipFile(main.download_evidence(self.job).path) as archive:
            self.assertIn('line-3.log', archive.namelist())
        raw = main.new_job(self.source.name)
        with patch.object(agents, 'call_model', side_effect=model), patch.object(agents, 'CHUNK_BYTES', 210):
            main.process(raw, self.source, False, {**self.config, 'mode': 'raw'})
        second = main.get_analysis(raw)
        self.assertEqual(second['status'], 'completed', second['error'])
        actual = second['result']['agents']
        self.assertGreater(actual['recognition']['chunks'], 1)
        self.assertEqual(actual['recognition']['checked_counts'], recognition['checked_counts'])
        self.assertEqual(actual['analysis'], row['result']['agents']['analysis'])
        with ZipFile(main.download_evidence(raw).path) as archive:
            self.assertIn('line-3.log', archive.namelist())

    def test_large_group_keeps_a_sample_from_the_unbalanced_middle(self):
        self.source.write_text(''.join(
            f'2026-12-02 09:58:0{i} sync.py[line:7] INFO: 读取{count}条，实际写入{17 if i == 3 else count}条，'
            '跳过0条，任务标记完成\n' for i, count in enumerate((10, 20, 30, 40, 50, 60, 70), 1)),
            encoding='utf-8')
        directory = self.data / 'preview'
        summary_agents.build_preview(self.source, directory, retain_details=True)
        _, batches, _ = summary_agents.read_batches(directory / 'model_preview.jsonl')
        body, refs, _ = batches[0]
        rows = [json.loads(line) for line in body.splitlines()]
        self.assertEqual(rows[0]['count'], 7)
        self.assertEqual(rows[0]['balance_mismatches'], 1)
        exception = next(row for row in rows if '写入17条' in row['sample'])
        self.assertEqual(refs[exception['ref']].line, 3)

    def test_batches_limit_number_of_reference_ids(self):
        self.source.write_text(''.join(
            f'2026-12-02 09:58:0{i} sync.py[line:{i}] INFO: 完成\n' for i in range(1, 6)), encoding='utf-8')
        directory = self.data / 'preview'
        summary_agents.build_preview(self.source, directory, retain_details=True)
        with patch.object(summary_agents, 'MAX_BATCH_REFS', 2):
            _, batches, _ = summary_agents.read_batches(directory / 'model_preview.jsonl')
        self.assertEqual([list(refs) for _, refs, _ in batches], [['R1', 'R2'], ['R1', 'R2'], ['R1']])

    def test_review_uses_same_task_completion_from_another_window(self):
        self.source.write_text(
            '2026-12-02 09:58:00 sync.py[line:1] INFO: 批次 east 开始同步\n'
            '2026-12-02 10:01:00 sync.py[line:3] INFO: 批次 west 已完成同步\n'
            '2026-12-02 10:41:00 sync.py[line:3] INFO: 批次 east 已完成同步\n', encoding='utf-8')

        def model(config, system, user, timeout):
            if system == summary_agents.IDENTIFY_SUMMARY:
                rows = [json.loads(line) for line in user.splitlines()[1:]]
                ref = next(row['ref'] for row in rows if '开始同步' in row.get('sample', ''))
                return json.dumps({'findings': [{'summary': '只看到开始，未见完成记录', 'refs': [ref], 'needs_review': True}]})
            if system == summary_review.REVIEW_SYSTEM:
                allowed = next(item['records'] for item in json.loads(user.split('\n', 1)[1]))
                self.assertEqual([item['ref'] for item in allowed if item['same_task_completed']], ['V3'])
                return '{"reviews":[{"id":"Q1","decision":"排除","refs":["V3"]}]}'
            self.fail('已经排除这条疑点')

        with patch.object(agents, 'call_model', side_effect=model):
            main.process(self.job, self.source, False, self.config)
        row = main.get_analysis(self.job)
        self.assertEqual(row['status'], 'completed', row['error'])
        recognition = row['result']['agents']['recognition']
        self.assertEqual(recognition['review']['excluded'], 1)
        self.assertFalse(recognition['findings'])

    def test_logged_business_observations_reach_analysis_and_archive(self):
        self.source.write_text(
            '2026-12-02 09:58:00 data_handler.py[line:1709] INFO: 缺失字段: 2 个\n'
            '2026-12-02 09:58:01 data_handler.py[line:1442] INFO: 鸡群粒度结果处理完成，共生成 744 行数据\n'
            '2026-12-02 09:58:02 data_handler.py[line:1849] INFO: 77天毛利标准: 0.0000 元/只\n'
            '2026-12-02 09:58:02 data_handler.py[line:1850] INFO: 毛利匹配差: 3.7530 元/只\n'
            '2026-12-02 09:58:03 data_handler.py[line:1849] INFO: 77天毛利标准: 0.0000 元/只\n'
            '2026-12-02 09:58:03 data_handler.py[line:1850] INFO: 毛利匹配差: 0.0000 元/只\n', encoding='utf-8')

        def model(config, system, user, timeout):
            if system != agents.ANALYZE_SYSTEM:
                return '{"findings":[]}'
            inputs = json.loads(user.split('\n', 1)[1])
            self.assertEqual([item['lines'] for item in inputs], [[1, 2], [3, 4]])
            return json.dumps({'issues': [
                {'finding_id': item['id'], 'possible_cause': '待确认', 'next_step': '查对应的输入'}
                for item in inputs
            ]})

        for mode in ('summary', 'raw'):
            with self.subTest(mode=mode), patch.object(agents, 'call_model', side_effect=model):
                job = main.new_job(self.source.name)
                main.process(job, self.source, False, {**self.config, 'mode': mode})
                row = main.get_analysis(job)
                self.assertEqual(row['status'], 'completed', row['error'])
                findings = row['result']['agents']['recognition']['findings']
                self.assertEqual([f['kind'] for f in findings], ['待确认线索', '待确认线索'])
                with ZipFile(main.download_evidence(job).path) as archive:
                    self.assertEqual(set(archive.namelist()), {f'line-{i}.log' for i in range(1, 5)} | {'manifest.json'})

    def test_pricing_review_uses_only_completion_of_the_same_run(self):
        self.source.write_text(
            '2026-12-02 09:58:00 prebreed_pricing_constraints.py[line:305] INFO: 开始构建recovery_price养前定价约束\n'
            '2026-12-02 09:58:01 prebreed_pricing_constraints.py[line:189] INFO: recovery_price变量匹配统计:\n'
            '2026-12-02 09:58:02 prebreed_pricing_constraints.py[line:190] INFO: 总变量数: 10\n'
            '2026-12-02 10:01:00 prebreed_pricing_constraints.py[line:440] INFO: recovery_price养前定价约束构建完成\n'
            '2026-12-02 10:41:00 prebreed_pricing_constraints.py[line:305] INFO: 开始构建recovery_price养前定价约束\n'
            '2026-12-02 10:42:00 prebreed_pricing_constraints.py[line:440] INFO: recovery_price养前定价约束构建完成\n',
            encoding='utf-8')
        directory = self.data / 'pricing'
        summary_agents.build_preview(self.source, directory, retain_details=True)
        _, batches, _ = summary_agents.read_batches(directory / 'model_preview.jsonl')
        pairs = {(refs[row['task_start_ref']].line, refs[row['task_finish_ref']].line)
                 for body, refs, _ in batches for row in map(json.loads, body.splitlines()) if 'task_finish_ref' in row}
        self.assertEqual(pairs, {(1, 4), (5, 6)})
        with sqlite3.connect(directory / 'original_positions.sqlite3') as db, self.source.open('rb') as source:
            context = summary_review.review_records(db, source, [1, 3], str)
        self.assertEqual(context.terminal_line, 4)
        self.assertNotIn(6, context.records)

    def test_recognition_deadline_releases_job_before_stalled_model(self):
        release = threading.Event()
        called = threading.Event()

        def model(*args):
            called.set()
            release.wait(2)
            return '{"findings":[]}'

        started = time.monotonic()
        try:
            with patch.object(agents, 'call_model', side_effect=model), \
                    patch.multiple(agents, BACKUP_RESERVE=0.05, ANALYSIS_RESERVE=0.05), \
                    patch.object(main, 'TOTAL_SECONDS', 0.35):
                main.process(self.job, self.source, False, self.config)
            self.assertTrue(called.is_set())
            self.assertLess(time.monotonic() - started, 1)
        finally:
            release.set()
        row = main.get_analysis(self.job)
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['result']['recognition_progress']['processed_batches'], 0)
        self.assertRegex(row['result']['recognition_progress']['segments'][0]['error'], '截止时间|时间限制')

    def test_model_transport_timeout_retries_and_request_rejection_does_not(self):
        scenarios = ((TimeoutError('模拟读超时'), 3, '超时'), (HTTPError(
            'https://model.example/v1/chat/completions', 401, 'Unauthorized', {}, None), 1, 'HTTP 401'))
        for mode in ('raw', 'summary'):
            for error, attempts, message in scenarios:
                with (
                    self.subTest(mode=mode, message=message),
                    patch.object(agents, 'build_opener') as opener,
                    patch.object(agents.time, 'sleep'),
                ):
                    transport = opener.return_value.open
                    transport.side_effect = error
                    job = main.new_job(self.source.name)
                    main.process(job, self.source, False, {**self.config, 'mode': mode,
                                                          'base_url': 'https://model.example/v1'})
                    row = main.get_analysis(job)
                    self.assertEqual(row['status'], 'failed')
                    self.assertIn(message, row['error'])
                    segment, = row['result']['recognition_progress']['segments']
                    self.assertEqual(segment['attempts'], attempts)
                    self.assertEqual(transport.call_count, attempts)

    def test_summary_keeps_other_batches_when_model_response_is_incomplete(self):
        self.source.write_text(''.join(
            f'2026-12-02 09:58:00 sync.py[line:{i}] ERROR: 事件{marker}\n'
            for i, marker in enumerate(('甲', '乙', '丙'), 1)), encoding='utf-8')

        class TruncatedResponse(io.BytesIO):
            def read(self, *args):
                raise IncompleteRead(b'{"choices":', 2)

        def open_model(request, timeout):
            system, user = [message['content'] for message in json.loads(request.data)['messages']]
            if system == summary_agents.IDENTIFY_SUMMARY:
                row = json.loads(user.splitlines()[1])
                if '事件乙' in row['sample']:
                    return TruncatedResponse()
                output = {'findings': [{'summary': row['sample'], 'refs': [row['ref']],
                                        'kind': '明确错误', 'severity': '一般'}]}
            else:
                output = {'issues': [{'finding_id': item['id'], 'possible_cause': '待确认',
                                      'next_step': '核对输入'} for item in json.loads(user.split('\n', 1)[1])]}
            return io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps(output)}}]}).encode())

        with (
            patch.object(summary_agents, 'MAX_BATCH_REFS', 1),
            patch.object(agents, 'build_opener') as opener,
            patch.object(agents.time, 'sleep'),
        ):
            opener.return_value.open.side_effect = open_model
            main.process(self.job, self.source, False, {**self.config, 'base_url': 'https://model.example/v1'})
        row = main.get_analysis(self.job)
        self.assertEqual(row['status'], 'partial', row['error'])
        progress = row['result']['recognition_progress']
        self.assertEqual([segment['status'] for segment in progress['segments']], ['completed', 'failed', 'completed'])
        self.assertEqual(progress['segments'][1]['attempts'], 3)
        self.assertIn('IncompleteRead', progress['segments'][1]['error'])
        self.assertEqual([item['line'] for item in progress['findings']], [1, 3])
        self.assertEqual(row['result']['error_audit']['lines'], [2])
        with ZipFile(main.download_evidence(self.job).path) as archive:
            self.assertEqual(set(archive.namelist()), {'line-1.log', 'line-2.log', 'line-3.log', 'manifest.json'})
            self.assertEqual(archive.read('line-2.log'), self.source.read_bytes().splitlines(keepends=True)[1])

    def test_ollama_length_reply_with_valid_json_splits_before_completing(self):
        self.source.write_text(
            '2026-12-02 09:58:00 a.py[line:1] INFO: 事件甲\n'
            '2026-12-02 09:58:01 b.py[line:2] INFO: 事件乙\n', encoding='utf-8')
        inputs = []

        def open_model(request, timeout):
            payload = json.loads(request.data)
            user = payload['messages'][1]['content']
            rows = [json.loads(text) for text in user.splitlines()[1:]]
            inputs.append((payload, rows))
            reason = 'length' if len(rows) == 2 else 'stop'
            return io.BytesIO(json.dumps({'done': True, 'done_reason': reason,
                                         'message': {'content': '{"findings":[]}'}}).encode())

        with patch.object(agents, 'build_opener') as opener:
            opener.return_value.open.side_effect = open_model
            main.process(self.job, self.source, False, {**self.config, 'provider': 'ollama',
                                                      'base_url': 'http://localhost:11434'})
        row = main.get_analysis(self.job)
        progress = row['result']['recognition_progress']
        self.assertEqual(row['status'], 'completed', row['error'])
        self.assertEqual([len(rows) for _, rows in inputs], [2, 1, 1])
        self.assertTrue(all(p['truncate'] is False and p['shift'] is False for p, _ in inputs))
        self.assertEqual(progress['processed_groups'], 2)

    def test_unrecoverable_deepseek_truncation_preserves_incremental_range(self):
        self.source.write_text('2026-12-02 09:58:00 a.py[line:1] ERROR: 事件甲\n', encoding='utf-8')
        response = {'choices': [{'finish_reason': 'length', 'message': {'content': '{"findings":[]}'}}]}
        job = main.new_job(self.source.name, incremental=True)
        with patch.object(agents, 'build_opener') as opener:
            send = opener.return_value.open
            send.return_value = io.BytesIO(json.dumps(response).encode())
            main.inspect_file(job, self.source, {**self.config, 'base_url':'https://api.deepseek.com'})
            send.assert_called_once()
        row = main.get_analysis(job)
        self.assertEqual(row['status'], 'failed')
        self.assertIn('截断', row['error'])
        progress = row['result']['recognition_progress']
        self.assertFalse(progress['complete'])
        self.assertEqual(progress['processed_batches'], 0)
        with main.connect() as db:
            state = json.loads(db.execute('SELECT state FROM inspection_checkpoints').fetchone()[0])
            self.assertIn('pending', state)
            self.assertNotIn('checkpoint', state)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM alert_inputs').fetchone()[0], 0)

    def test_ollama_context_rejection_is_a_length_error(self):
        config = {**self.config, 'provider': 'ollama', 'base_url': 'http://localhost:11434'}
        response = io.BytesIO(b'{"error":"request exceeds the available context size (2048 tokens)"}')
        with patch.object(agents, 'build_opener') as opener:
            opener.return_value.open.side_effect = HTTPError(
                config['base_url'] + '/api/chat', 400, 'Bad Request', {}, response)
            with self.assertRaises(agents.ModelLengthError):
                agents.call_model(config, 'Test system.', 'Test input.', 1)
