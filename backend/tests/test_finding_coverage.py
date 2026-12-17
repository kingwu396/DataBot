"""Regression tests for the handoff between recognition, analysis and alerts."""
import io
import json
import re
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import evidence
import main
import model_agents as agents
import test_alerts as fixture


class FindingCoverageTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = fixture.AlertTests()
        self.addCleanup(self.sandbox.doCleanups)
        self.sandbox.setUp()
        self.sandbox.configure()

    def inspect(self, text, mode='raw'):
        self.sandbox.log.write_text(text)
        job = main.new_job(self.sandbox.log.name, incremental=True)
        main.inspect_file(job, self.sandbox.log, {**fixture.CONFIG, 'mode': mode})
        return main.get_analysis(job)

    def assert_unconfirmed(self, row):
        self.assertEqual(row['status'], 'failed')
        with main.connect() as db:
            state = json.loads(db.execute('SELECT state FROM inspection_checkpoints').fetchone()[0])
            self.assertIn('pending', state)
            self.assertNotIn('checkpoint', state)
            self.assertFalse(db.execute('SELECT * FROM alert_inputs').fetchall())

    def test_missing_group_does_not_advance_checkpoint(self):
        def lose_one(items):
            groups, omitted = evidence.group_findings(items)
            return groups[:-1], omitted

        with patch.object(agents, 'group_findings', lose_one):
            row = self.inspect(fixture.log('局部错误') + fixture.log('关键任务整体失败', 'CRITICAL'))
        self.assert_unconfirmed(row)
        self.assertIn('1 条发现未归组', row['error'])
        self.assertFalse(row['result']['recognition_progress']['complete'])

    def test_failed_later_batch_preserves_earlier_analysis(self):
        def model(config, system, user, timeout):
            if system == agents.ANALYZE_SYSTEM and 'F2' in user:
                return '{"issues":[]}'
            return fixture.fake_model(config, system, user, timeout)

        with patch.object(agents, 'call_model', model), patch.object(agents, 'ANALYSIS_BATCH_SIZE', 1):
            row = self.inspect(fixture.log('局部错误') + fixture.log('另一个错误') +
                               fixture.log('关键任务整体失败', 'CRITICAL'))
        self.assert_unconfirmed(row)
        self.assertIn('剩余 1 个', row['error'])
        progress = row['result']['recognition_progress']['analysis_progress']
        self.assertEqual([issue['finding_id'] for issue in progress['completed_issues']], ['F3', 'F1'])

    def test_length_split_keeps_original_ids_and_severe_first(self):
        calls = []

        def model(config, system, user, timeout):
            if system == agents.ANALYZE_SYSTEM:
                batch = json.loads(user.split('\n', 1)[1])
                calls.append([item['id'] for item in batch])
                if len(batch) > 2:
                    raise agents.ModelLengthError('模拟输出过长')
            return fixture.fake_model(config, system, user, timeout)

        with patch.object(agents, 'call_model', model):
            row = self.inspect(fixture.log('磁盘空间低', 'WARNING') + fixture.log('待核对事件', 'WARNING') +
                               fixture.log('一般错误') + fixture.log('关键任务整体失败', 'CRITICAL'))
        self.assertEqual(row['status'], 'completed', row['error'])
        self.assertEqual(calls, [['F4', 'F3', 'F2', 'F1'], ['F4', 'F3'], ['F2', 'F1']])
        result = row['result']['agents']
        self.assertEqual(result['analysis_finding_ids'], calls[0])
        self.assertEqual([item['id'] for item in result['brief']], calls[0][:3])
        self.assertEqual(result['recognition']['analysis_progress']['analyzed'], 4)

    def test_retry_keeps_the_valid_part_of_the_previous_response(self):
        for mode in ('raw', 'summary'):
            attempts = []

            def model(config, system, user, timeout):
                if system == agents.ANALYZE_SYSTEM:
                    return fixture.fake_model(config, system, user, timeout)
                attempts.append(1)
                if len(attempts) > 1:
                    return '{"findings":[]}'
                ref = 'B0' if mode == 'raw' else 'R1'
                return json.dumps({'findings': [
                    {'summary': '同步失败', 'refs': [ref], 'kind': '明确错误', 'severity': '一般'},
                    {'summary': '无效引用', 'refs': ['X99']}]})

            with self.subTest(mode=mode), patch.object(agents, 'call_model', model), patch.object(agents.time, 'sleep'):
                row = self.inspect(fixture.log('同步失败', location=42 if mode == 'raw' else 43), mode)
                self.assertEqual(row['status'], 'completed', row['error'])
                self.assertEqual(len(attempts), 2)
                self.assertEqual(row['result']['agents']['analysis_finding_ids'], ['F1'])
                self.assertEqual(row['result']['evidence_backup']['records'], 1)

    def test_local_observation_only_absorbs_matching_suspicion(self):
        def model(config, system, user, timeout):
            if system == agents.ANALYZE_SYSTEM:
                return fixture.fake_model(config, system, user, timeout)
            ref = re.search(r'\[(B\d+)\]', user)[1]
            return json.dumps({'findings': [
                {'refs': [ref], 'summary': '可能缺失字段', 'kind': '待确认线索', 'severity': '待确认'},
                {'refs': [ref], 'summary': '缺失字段导致失败', 'kind': '明确错误', 'severity': '一般'}]})

        with patch.object(agents, 'call_model', model):
            row = self.inspect(fixture.log('缺失字段: 2 个', 'INFO'))
        self.assertEqual(row['status'], 'completed', row['error'])
        rec = row['result']['agents']['recognition']
        fault, local = rec['findings']
        self.assertEqual(fault['source_ids'], ['S1-2'])
        self.assertEqual(local['source_ids'], ['S1-1', 'local-missing_fields'])
        self.assertEqual([item['finding_id'] for item in rec['segments'][0]['findings']], ['F2', 'F1'])

    def test_late_impact_is_visible_and_both_records_are_downloadable(self):
        def model(config, system, user, timeout):
            if system == agents.ANALYZE_SYSTEM:
                return fixture.fake_model(config, system, user, timeout)
            refs = re.findall(r'\[(B\d+)\]', user)
            return json.dumps({'findings': [
                {'refs': refs[:1], 'summary': '同步失败', 'kind': '明确错误', 'severity': '一般'},
                {'refs': refs[1:], 'summary': '关键任务整体失败', 'kind': '明确错误', 'severity': '严重'}]})

        text = (fixture.log('同步失败') * 2 + 'Traceback (most recent call last):\n'
                + '    step()\n' * 300 + 'RuntimeError: 关键任务整体失败\n')
        with patch.object(agents, 'call_model', model):
            row = self.inspect(text)
        self.assertEqual(row['status'], 'completed', row['error'])
        group, = row['result']['agents']['recognition']['findings']
        self.assertEqual(group['source_ids'], ['S1-1', 'S1-2'])
        self.assertEqual(group['line'], 2)
        self.assertIn('关键任务整体失败', group['evidence'])
        self.assertEqual(group['severity'], '严重')
        with ZipFile(io.BytesIO(main.download_finding_evidence(row['id'], 'F1').body)) as archive:
            self.assertEqual(archive.read('line-1.log') + archive.read('line-2.log'), text.encode())

    def test_negated_impact_is_not_an_upgrade(self):
        for detail in ('并未导致关键任务整体失败', '如果关键任务整体失败', '可能引起进程终止'):
            with self.subTest(detail=detail):
                self.assertFalse(evidence.severe_impact(detail))

    def test_local_batch_budget_counts_utf8_bytes_and_prompt(self):
        inputs = [{'id': f'F{i}', 'summary': '错' * 1550} for i in range(1, 6)]
        batches = list(agents.analysis_batches(inputs, {'provider': 'ollama'}))
        self.assertGreater(len(batches), 1)
        self.assertEqual([item for a, b in batches for item in inputs[a:b]], inputs)
        for start, end in batches:
            body = json.dumps(inputs[start:end], ensure_ascii=False)
            prompt = agents.ANALYZE_SYSTEM + agents.ANALYSIS_PREFIX + body + agents.CORRECTION
            self.assertLessEqual(len(prompt.encode()), agents.OLLAMA_REQUEST_BYTES)

    def test_unbatchable_issue_cannot_report_success(self):
        with patch.object(agents, 'ANALYSIS_REQUEST_BYTES', 100):
            row = self.inspect(fixture.log('同步失败'))
        self.assert_unconfirmed(row)
        self.assertIn('F1', row['error'])
        self.assertIn('剩余 1 个', row['error'])
