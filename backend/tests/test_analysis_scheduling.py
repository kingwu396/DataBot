"""Compare serial and concurrent analysis and test incomplete jobs through inspection."""

import json
import threading
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import evidence_backup
import main
import model_agents as agents
import summary_agents
import test_alerts as fixture
from test_problem_analysis import recognize


def batch_input(user):
    return json.JSONDecoder().raw_decode(user.split('\n', 1)[1])[0]


class AnalysisSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = fixture.AlertTests()
        self.addCleanup(self.sandbox.doCleanups)
        self.sandbox.setUp()
        self.sandbox.configure()
        self.sequence = 0

    def inspect(self, lines, mode, model):
        self.sequence += 1
        path = self.sandbox.root / f'case-{self.sequence}.log'
        path.write_text(''.join(lines))
        job = main.new_job(path.name, incremental=True)
        with patch.object(agents, 'call_model', model):
            main.inspect_file(job, path, {**fixture.CONFIG, 'mode': mode})
        return main.get_analysis(job)

    def recognize(self, system, user):
        if system.startswith(summary_agents.IDENTIFY_SUMMARY.splitlines()[0]):
            system = summary_agents.IDENTIFY_SUMMARY
        return recognize(system, user)

    def assert_unconfirmed(self, row):
        with main.connect() as db:
            state = json.loads(db.execute('SELECT state FROM inspection_checkpoints WHERE filename=?',
                                          (row['filename'],)).fetchone()[0])
            self.assertIn('pending', state)
            self.assertNotIn('checkpoint', state)
            self.assertIsNone(db.execute('SELECT * FROM alert_inputs WHERE analysis_id=?', (row['id'],)).fetchone())

    def test_parallel_requests_keep_serial_order_relationships_and_archive(self):
        lines = [fixture.log('批次 demo 数据同步失败，返回 504', location=41),
                 fixture.log('批次 demo 预测失败，读不到输入', location=42),
                 fixture.log('另一个任务的导出失败', location=43)]

        def run(mode, workers):
            first_finished = threading.Event()
            second_finished = threading.Event()

            def model(config, system, user, timeout):
                if system != agents.ANALYZE_SYSTEM:
                    return self.recognize(system, user)
                entry, = batch_input(user)
                if entry['id'] == 'F1':
                    if workers == 2:
                        self.assertTrue(second_finished.wait(2), '第二批没有在第一批结束前执行')
                    first_finished.set()
                elif entry['id'] == 'F2':
                    self.assertEqual(first_finished.is_set(), workers == 1)
                    second_finished.set()
                return json.dumps({'issues': [{
                    'finding_id': entry['id'], 'possible_cause': '需查输入流转',
                    'next_step': '核对批次写出条数', 'basis_lines': [entry['evidence_line']],
                    'related_issues': [{'finding_id': item['id'], 'reason': '本批两处失败'}
                                       for item in entry.get('related_candidates', [])],
                }]})

            with patch.multiple(agents, REMOTE_MODEL_CONCURRENCY=workers, ANALYSIS_BATCH_SIZE=1):
                row = self.inspect(lines, mode, model)
            self.assertEqual(row['status'], 'completed', row['error'])
            output = row['result']['agents']
            self.assertTrue(output['recognition']['analysis_progress']['complete'])
            self.assertEqual(row['result']['evidence_backup']['verified_records'], 3)
            with ZipFile(main.download_evidence(row['id']).path) as archive:
                original = [archive.read(f'line-{n}.log') for n in range(1, 4)]
            self.assertEqual(original, [text.encode() for text in lines])
            return [output[key] for key in ('analysis_report', 'analysis', 'raw_analysis', 'analysis_finding_ids', 'brief')]

        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                serial = run(mode, 1)
                self.assertTrue(serial[0]['issues'][1]['related_issues'])
                self.assertEqual(serial, run(mode, 2))

    def test_cutoff_keeps_completed_child_of_split_batch(self):
        lines = [fixture.log('同步失败', location=41), fixture.log('导出失败', location=42)]
        release = threading.Event()
        stalled = threading.Event()

        def model(config, system, user, timeout):
            if system != agents.ANALYZE_SYSTEM:
                return self.recognize(system, user)
            entries = batch_input(user)
            if len(entries) > 1:
                raise agents.ModelLengthError('模拟需要拆分')
            if entries[0]['id'] == 'F2':
                stalled.set()
                release.wait(3)
            return fixture.fake_model(config, system, user, timeout)

        try:
            with patch.object(main, 'TOTAL_SECONDS', 0.85), \
                    patch.multiple(agents, BACKUP_RESERVE=0.12, ANALYSIS_RESERVE=0.35):
                row = self.inspect(lines, 'raw', model)
            self.assertTrue(stalled.is_set())
            self.assertEqual(row['status'], 'failed')
            self.assertLess(row['elapsed'], 0.85)
            self.assertIn('剩余 1 个', row['error'])
            progress = row['result']['recognition_progress']['analysis_progress']
            self.assertFalse(progress['complete'])
            self.assertEqual([issue['finding_id'] for issue in progress['completed_issues']], ['F1'])
            self.assert_unconfirmed(row)
        finally:
            release.set()

    def test_slow_requests_keep_the_shared_transport_slots_until_they_return(self):
        release = threading.Event()
        lock = threading.Lock()
        calls = []
        lines = [fixture.log('测试超时', location=41 + i) for i in range(6)]

        def model(_config, _system, user, _timeout):
            with lock:
                calls.append(user)
            release.wait(3)
            return '{"findings":[]}'

        try:
            with patch.object(main, 'TOTAL_SECONDS', 0.85), patch.multiple(
                agents, CHUNK_BYTES=72, MODEL_TIMEOUT=0.08, BACKUP_RESERVE=0.1, ANALYSIS_RESERVE=0.1,
            ), patch.object(agents.time, 'sleep'):
                row = self.inspect(lines, 'raw', model)
            self.assertEqual(len(calls), 2)
            self.assertEqual(row['status'], 'failed')
            self.assert_unconfirmed(row)
        finally:
            release.set()

    def test_corrupt_zip_is_rejected_before_checkpoint_or_alert(self):
        write = evidence_backup.ZipFile.writestr

        def corrupt(archive, name, data):
            # ZIP CRC remains valid for the altered bytes.
            return write(archive, name, b'X' + data[1:] if name.endswith('.log') else data)

        with patch.object(evidence_backup.ZipFile, 'writestr', corrupt):
            row = self.inspect([fixture.log('数据同步失败')], 'raw', fixture.fake_model)
        self.assertEqual(row['status'], 'failed')
        self.assertIn('与原文字节不一致', row['error'])
        self.assertEqual(row['result']['evidence_backup']['status'], 'failed')
        self.assertEqual(list((self.sandbox.root / 'evidence').iterdir()), [])
        self.assert_unconfirmed(row)

    def test_export_failures_are_confirmed_individually_and_only_missing_items_repeat(self):
        lines = [fixture.log(f'导出{label}详情失败: 缺少输入', 'WARNING', location=30 + n)
                 for n, label in enumerate(('甲', '乙', '丙'))]
        requests = []

        def model(config, system, user, timeout):
            if system == agents.CHECK_FAILURE_SYSTEM:
                items = batch_input(user)
                requests.append(items)
                returned = items[:2] if len(requests) == 1 else items
                return json.dumps({'findings': [{'summary': '详情导出失败', 'refs': [item['ref']],
                                                'kind': '明确错误', 'severity': '一般'} for item in returned]})
            return fixture.fake_model(config, system, user, timeout)

        row = self.inspect(lines, 'summary', model)
        self.assertEqual(row['status'], 'completed', row['error'])
        self.assertEqual([len(items) for items in requests], [3, 1])
        self.assertEqual(requests[1][0], requests[0][2])
        rec = row['result']['agents']['recognition']
        self.assertEqual([f['lines'] for f in rec['findings']], [[1], [2], [3]])
        self.assertEqual(len(main.alerts.candidates(row['result'], True)), 3)
        self.assertEqual(row['result']['evidence_backup']['verified_records'], 3)

    def test_same_faults_produce_matching_report_alerts_and_evidence(self):
        lines = [fixture.log('同步失败', location=10),
                 fixture.log('导出日报详情失败: 缺少输入', 'WARNING', location=30)]

        def model(config, system, user, timeout):
            if system == agents.CHECK_FAILURE_SYSTEM:
                ref = batch_input(user)[0]['ref']
                return json.dumps({'findings': [{'summary': '日报导出失败', 'refs': [ref],
                                                'kind': '明确错误', 'severity': '一般'}]})
            if system.startswith(summary_agents.IDENTIFY_SUMMARY.splitlines()[0]):
                ref = json.loads(user.splitlines()[1])['ref']
                return json.dumps({'findings': [{'summary': '同步失败', 'refs': [ref],
                                                'kind': '明确错误', 'severity': '一般'}]})
            # The raw model initially mistakes the failed export for a harmless warning.
            return fixture.fake_model(config, system, user, timeout)

        def outputs(mode):
            row = self.inspect(lines, mode, model)
            self.assertEqual(row['status'], 'completed', row['error'])
            result = row['result']
            choices = main.alerts.candidates(result, True)
            self.assertEqual(len(choices), 2)
            with ZipFile(main.download_evidence(row['id']).path) as archive:
                evidence = [archive.read(f'line-{n}.log') for n in (1, 2)]
            return choices, evidence, {k: result['agents'][k] for k in (
                'analysis', 'analysis_report', 'brief', 'analysis_finding_ids')}

        self.assertEqual(outputs('raw'), outputs('summary'))

    def test_unconfirmed_export_cannot_complete_or_send(self):
        def incomplete(_config, system, _user, _timeout):
            self.assertEqual(system, agents.CHECK_FAILURE_SYSTEM)
            return '{"findings":[]}'

        with patch.object(agents, 'MAX_RETRIES', 0):
            row = self.inspect([fixture.log('导出日报详情失败: 缺少输入', 'WARNING')], 'summary', incomplete)
        self.assertEqual(row['status'], 'failed')
        self.assertIn('明确失败原文缺少模型核对结果', row['error'])
        self.assert_unconfirmed(row)
