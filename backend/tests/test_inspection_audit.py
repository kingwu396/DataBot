"""Offline acceptance of the independent check and the committed SQLite cursor."""
import hashlib
import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from zipfile import ZipFile

import main
import model_agents
import summary_agents
from incremental import snapshot
from test_alerts import AlertTestSupport, CONFIG, log

MODES = ('raw', 'summary', 'auto')
STAMP = '2026-12-17T09:30:00Z'
FAULTS = (
    b'2026-12-17 09:30:00 worker - ERROR - production failed\n',
    f'{STAMP} [ERROR] production failed\n'.encode(),
    b'{"level":"ERROR","message":"production failed"}\n',
    b'{"level":"INFO","status":"failed","message":"production ended"}\n',
    f'{STAMP} INFO: job finished exit_code=7\n'.encode(),
    log('批次 east 结果上传失败，接收端拒绝', 'WARNING').encode(),
    (log('运行任务', 'INFO') + 'Traceback (most recent call last):\n'
     '  File "demo.py", line 1, in run\n    run()\nRuntimeError: task failed\n').encode(),
    (b'Traceback (most recent call last):\n  inner()\nValueError: failure\n\n'
     b'During handling of the above exception, another exception occurred:\n\n'
     b'Traceback (most recent call last):\n  outer()\nException: still failed\n'),
)


class InspectionAuditTests(AlertTestSupport, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.scanner = main.scan_log

    def inspect_path(self, path, mode, *, hide_errors=True, model=None):
        def blind_scan(path, deadline, observations, error_lines, continuity, **kwargs):
            result = self.scanner(path, deadline, observations, None, continuity, **kwargs)
            result['counts']['error'] = 0
            result['examples'] = []
            return result

        with ExitStack() as mocked:
            if hide_errors:
                scan = mocked.enter_context(patch.object(main, 'scan_log', side_effect=blind_scan))
            mocked_model = mocked.enter_context(patch.object(model_agents, 'call_model',
                side_effect=model, return_value='{"findings":[]}'))
            transport = mocked.enter_context(patch.object(model_agents, 'build_opener',
                                                         side_effect=AssertionError('禁止真实模型调用')))
            job_id = main.new_job(path.name, incremental=True)
            main.inspect_file(job_id, path, {**CONFIG, 'mode': mode})
            if hide_errors:
                scan.assert_called_once()
            transport.assert_not_called()
        return main.get_analysis(job_id), mocked_model.call_count

    def cursor(self, path):
        with main.connect() as db:
            row = db.execute('SELECT state, active_job FROM inspection_checkpoints WHERE filename=?',
                             (path.name,)).fetchone()
        self.assertIsNone(row['active_job'])
        return json.loads(row['state'])

    @staticmethod
    def append(path, raw):
        with path.open('ab') as out:
            out.write(raw)

    def assert_preserved(self, job, expected, line, offset):
        with ZipFile(main.download_evidence(job['id']).path) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            record, = manifest['records']
            self.assertEqual(record['record_line'], line)
            self.assertEqual((record['start_byte'], record['end_byte']), (offset, offset + len(expected)))
            self.assertEqual(archive.read(record['file']), expected)
        self.assertEqual(job['result']['evidence_backup']['verified_records'], 1)

    def test_scan_and_model_both_miss_but_database_keeps_position_and_zip(self):
        self.configure()
        prior = log('此段已确认', 'INFO').encode()
        for mode in MODES:
            for index, fault in enumerate(FAULTS):
                with self.subTest(mode=mode, fixture=index):
                    path = self.root / f'{mode}-{index}.log'
                    path.write_bytes(prior)
                    first, _ = self.inspect_path(path, mode)
                    self.assertEqual(first['status'], 'completed', first['error'])
                    checkpoint = self.cursor(path)['checkpoint']
                    self.assertEqual((checkpoint['offset'], checkpoint['next_line']), (len(prior), 2))

                    # Exercise the automatic summary path as well as the small raw path.
                    ordinary = log('正常心跳', 'INFO').encode()
                    suffix = ordinary * 500 if mode == 'auto' and index == 0 else b''
                    self.append(path, fault + suffix)
                    before = path.read_bytes()
                    job, calls = self.inspect_path(path, mode)
                    result = job['result']
                    self.assertGreater(calls, 0)
                    self.assertEqual(result['counts']['error'], 0)
                    self.assertFalse(result['agents']['recognition']['findings'])
                    expected = 'summary' if mode == 'summary' or suffix else 'raw'
                    self.assertEqual(result['agents']['recognition']['mode'], expected)
                    self.assertEqual(job['status'], 'partial', job['error'])
                    self.assertEqual(result['error_audit']['lines'], [2])
                    self.assertEqual(result['independent_audit']['required_errors'], 1)
                    state = self.cursor(path)
                    self.assertEqual(state['checkpoint'], checkpoint)
                    self.assertEqual(state['pending']['begin'], len(prior))
                    self.assertEqual(state['pending']['digest'], hashlib.sha256(fault + suffix).hexdigest())
                    self.assert_preserved(job, fault, 2, len(prior))
                    self.assertEqual(path.read_bytes(), before)
                    with main.connect() as db:
                        self.assertIsNone(db.execute('SELECT 1 FROM alert_inputs WHERE analysis_id=?',
                                                     (job['id'],)).fetchone())

                    self.append(path, ordinary)
                    retry, _ = self.inspect_path(path, mode)
                    scope = retry['result']['inspection']
                    self.assertTrue(scope['retry'])
                    self.assertFalse(scope.get('no_new_data', False))
                    self.assertEqual(scope['end_byte'], len(before))
                    self.assertEqual(self.cursor(path), state)
                    self.assert_preserved(retry, fault, 2, len(prior))

    def test_unknown_format_and_incomplete_trace_preserve_source_in_all_modes(self):
        prior = log('已确认的正常数据', 'INFO').encode()
        blobs = (b'opaque orphan record\n', b'{broken JSON\n',
                 log('运行任务', 'INFO').encode() + b'Traceback (most recent call last):\n',
                 b'not-utf8-\xff\n')
        for mode in MODES:
            for index, raw in enumerate(blobs):
                with self.subTest(mode=mode, fixture=index):
                    path = self.root / f'format-{mode}-{index}.log'
                    path.write_bytes(prior)
                    first, _ = self.inspect_path(path, mode)
                    self.assertEqual(first['status'], 'completed', first['error'])
                    checkpoint = self.cursor(path)['checkpoint']
                    self.append(path, raw + log('后来的一条正常记录', 'INFO').encode())
                    row, _ = self.inspect_path(path, mode)
                    self.assertEqual(row['status'], 'partial', row['error'])
                    report = row['result']['independent_audit']
                    self.assertEqual(report['format_issues'], 1)
                    example, = report['examples']
                    self.assertEqual((example['line'], example['start_byte']), (2, len(prior)))
                    self.assertEqual(self.cursor(path)['checkpoint'], checkpoint)
                    self.assert_preserved(row, raw, 2, len(prior))

    def test_normal_records_advance_with_committed_offsets_in_all_modes(self):
        batch = (log('例行心跳，消息提到 ERROR', 'INFO').encode()
                 + f'{STAMP} INFO: status=success exit_code=0\n'.encode()
                 + b'{"level":"WARNING","message":"cache rotated","exit_code":0}\n'
                 + f'{STAMP} WARNING: 关键任务失败数为 0\n'.encode()
                 + log('已跳过重复数据', 'WARNING').encode())
        for mode in MODES:
            with self.subTest(mode=mode):
                path = self.root / f'normal-{mode}.log'
                path.write_bytes(batch)
                for copies in (1, 2):
                    if copies == 2:
                        self.append(path, batch)
                    row, calls = self.inspect_path(path, mode)
                    self.assertGreater(calls, 0)
                    self.assertEqual(row['status'], 'completed', row['error'])
                    self.assertEqual(row['result']['independent_audit']['status'], 'passed')
                    state = self.cursor(path)
                    self.assertNotIn('pending', state)
                    self.assertEqual(state['checkpoint']['offset'], len(batch) * copies)
                    self.assertEqual(state['checkpoint']['next_line'], batch.count(b'\n') * copies + 1)

    def test_retry_advances_only_after_model_cites_the_independent_fault(self):
        baseline = log('先确认这条心跳', 'INFO').encode()
        fault = b'{"level":"ERROR","message":"independent fixture failed"}\n'

        def recognizes_json(config, system, user, timeout):
            if system == model_agents.ANALYZE_SYSTEM:
                inputs = json.loads(user.split('\n', 1)[1])
                return json.dumps({'issues': [{'finding_id': item['id'], 'possible_cause': '待确认',
                                               'next_step': '检查失败原因'} for item in inputs]})
            raw = user.split('\n', 1)[1]
            if system.startswith(summary_agents.IDENTIFY_SUMMARY.splitlines()[0]):
                ref = next(json.loads(line)['ref'] for line in raw.splitlines()
                           if line.startswith('{') and 'independent fixture failed' in line)
            else:
                ref = 'B0'
            return json.dumps({'findings': [{'refs': [ref], 'summary': '任务失败',
                                            'kind': '明确错误', 'severity': '一般'}]})

        for mode in MODES:
            with self.subTest(mode=mode):
                path = self.root / f'resolved-{mode}.log'
                path.write_bytes(baseline)
                self.assertEqual(self.inspect_path(path, mode)[0]['status'], 'completed')
                self.append(path, fault)
                self.assertEqual(self.inspect_path(path, mode)[0]['status'], 'partial')
                self.assertEqual(self.cursor(path)['checkpoint']['offset'], len(baseline))
                repaired, _ = self.inspect_path(path, mode, model=recognizes_json)
                self.assertEqual(repaired['status'], 'completed', repaired['error'])
                self.assertTrue(repaired['result']['inspection']['retry'])
                self.assertEqual(repaired['result']['error_audit']['covered'], 1)
                self.assert_preserved(repaired, fault, 2, len(baseline))
                state = self.cursor(path)
                self.assertEqual(state['checkpoint']['offset'], len(baseline + fault))
                self.assertNotIn('pending', state)

    def test_transaction_rejects_completion_without_proof_for_pending_bytes(self):
        path = self.root / 'transaction.log'
        path.write_text(log('实际新内容', 'INFO'))
        selected = snapshot(path, self.root / 'private-copy', {}, float('inf'))
        for partial_proof in ({}, {'independent_audit': {'status': 'passed', 'digest': 'incorrect'}}):
            with self.subTest(proof=partial_proof):
                job = main.new_job(path.name, incremental=True)
                state = {'pending': main.asdict(selected.window)}
                with main.connect() as db:
                    db.execute('UPDATE inspection_checkpoints SET state=? WHERE filename=?',
                               (json.dumps(state), path.name))
                main.finish_inspection(job, path.name, 'completed', 1, json.dumps(partial_proof),
                                       checkpoint=main.asdict(selected.window.end), notify=True)
                self.assertEqual(main.get_analysis(job)['status'], 'failed')
                self.assertEqual(self.cursor(path), state)
