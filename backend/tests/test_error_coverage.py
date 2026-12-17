"""Check explicit error coverage through analysis, the archive and the alert queue."""
import json
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import main
import model_agents as agents
import summary_review
import test_alerts as fixture
from test_problem_analysis import recognize
from test_source_review import log


class ErrorCoverageTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = fixture.AlertTests()
        self.addCleanup(self.sandbox.doCleanups)
        self.sandbox.setUp()
        self.sandbox.configure()

    def inspect(self, path, mode, model):
        job = main.new_job(path.name, incremental=True)
        with patch.object(agents, 'call_model', model):
            main.inspect_file(job, path, {**fixture.CONFIG, 'mode': mode, 'redact': True})
        return main.get_analysis(job)

    def state(self, path):
        with main.connect() as db:
            return json.loads(db.execute('SELECT state FROM inspection_checkpoints WHERE filename=?',
                                         (path.name,)).fetchone()[0])

    def assert_blocked(self, row, missing):
        self.assertIn(row['status'], ('failed', 'partial'), row['error'])
        result = row['result']
        self.assertFalse(result['recognition_progress']['complete'])
        audit = result['error_audit']
        self.assertEqual(audit['lines'], missing)
        self.assertEqual(audit['missing'], len(missing))
        self.assertEqual(audit['total'], result['counts']['error'])
        self.assertEqual(audit['covered'], audit['total'] - len(missing))
        with main.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM alert_inputs WHERE analysis_id=?', (row['id'],)).fetchone())
        self.sandbox.network.assert_not_called()

    def assert_archive(self, row, records):
        self.assertEqual(row['result']['evidence_backup']['verified_records'], len(records))
        with ZipFile(main.download_evidence(row['id']).path) as archive:
            for line, text in records.items():
                self.assertEqual(archive.read(f'line-{line}.log'), text.encode())

    def test_empty_recognition_and_review_retain_each_error_level_without_business_alerts(self):
        for mode in ('raw', 'summary'):
            for level in ('ERROR', 'CRITICAL', 'FATAL'):
                with self.subTest(mode=mode, level=level):
                    path = self.sandbox.root / f'{mode}-{level}.log'
                    record = fixture.log('写入失败', level) + 'Traceback (most recent call last):\nValueError: invalid\n'
                    path.write_text(record)
                    prompts = []

                    def empty(config, system, user, timeout):
                        prompts.append(system)
                        return '{"findings":[]}'

                    row = self.inspect(path, mode, empty)
                    self.assert_blocked(row, [1])
                    self.assertIn(agents.CHECK_FAILURE_SYSTEM, prompts)
                    self.assertNotIn(agents.ANALYZE_SYSTEM, prompts)
                    self.assertFalse(row['result']['recognition_progress']['findings'])
                    self.assertIn('pending', self.state(path))
                    self.assertNotIn('checkpoint', self.state(path))
                    self.assert_archive(row, {1: record})
        self.sandbox.tick(3600)
        alerts = main.get_alerts()
        self.assertEqual(alerts['cases'], [])
        self.assertEqual([row['kind'] for row in alerts['deliveries']], ['inspection_failure'] * 6)
        self.sandbox.network.assert_called_once()

    def test_failed_upload_keeps_original_and_errors_beyond_the_example_limit(self):
        records = {n: fixture.log('同步失败', location=n) for n in range(1, 13)}
        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode), patch.object(agents, 'call_model', return_value='{"findings":[]}'):
                path = self.sandbox.root / f'{mode}.log'
                original = ''.join(records.values()).encode()
                path.write_bytes(original)
                job = main.new_job(path.name)
                main.process(job, path, True, {**fixture.CONFIG, 'mode': mode})
                row = main.get_analysis(job)
                self.assertEqual(path.read_bytes(), original)
                self.assert_blocked(row, list(records))
                self.assert_archive(row, records)

    def test_retry_only_reviews_missing_error_and_commits_after_verified_backup(self):
        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                path = self.sandbox.root / f'{mode}.log'
                initial = fixture.log('心跳正常', 'INFO')
                path.write_text(initial)
                checks = []

                def model(config, system, user, timeout):
                    if system == agents.ANALYZE_SYSTEM:
                        return fixture.fake_model(config, system, user, timeout)
                    if system == agents.CHECK_FAILURE_SYSTEM:
                        entries = json.loads(user.split('\n', 1)[1])
                        checks.append(entries)
                        if not confirm:
                            return '{"findings":[]}'
                        return json.dumps({'findings': [{'summary': '关键任务整体失败', 'refs': [entry['ref']],
                                                        'kind': '明确错误', 'severity': '严重'} for entry in entries]})
                    return recognize(system, user)

                confirm = False
                first = self.inspect(path, mode, model)
                self.assertEqual(first['status'], 'completed', first['error'])
                checkpoint = self.state(path)['checkpoint']
                known = fixture.log('同步失败')
                missed = fixture.log('关键任务整体失败 token=private-1234', 'CRITICAL')
                with path.open('a') as source:
                    source.write(known + missed)
                blocked = self.inspect(path, mode, model)
                self.assert_blocked(blocked, [3])
                self.assertEqual(self.state(path)['checkpoint'], checkpoint)
                self.assertIn('pending', self.state(path))
                self.assert_archive(blocked, {2: known, 3: missed})
                self.assertTrue(checks)
                confirm = True
                retry = self.inspect(path, mode, model)
                self.assertEqual(retry['status'], 'completed', retry['error'])
                self.assertTrue(retry['result']['inspection']['retry'])
                for entries in checks:
                    entry, = entries
                    self.assertIn('关键任务整体失败', entry['sample'])
                    self.assertNotIn('private-1234', entry['sample'])
                findings = retry['result']['agents']['recognition']['findings']
                self.assertEqual([(f['lines'], f['severity']) for f in findings], [([2], '一般'), ([3], '严重')])
                self.assertEqual(retry['result']['error_audit']['covered'], 2)
                self.assert_archive(retry, {2: known, 3: missed})
                self.assertNotIn('pending', self.state(path))
                self.assertEqual(self.state(path)['checkpoint']['offset'], path.stat().st_size)
                with main.connect() as db:
                    self.assertIsNotNone(db.execute('SELECT 1 FROM alert_inputs WHERE analysis_id=?',
                                                    (retry['id'],)).fetchone())

    def test_one_repeated_error_keeps_every_original_record(self):
        record = fixture.log('读取失败')
        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                path = self.sandbox.root / f'{mode}.log'
                path.write_text(record * 12)

                def model(config, system, user, timeout):
                    if system == agents.ANALYZE_SYSTEM:
                        return fixture.fake_model(config, system, user, timeout)
                    if system == agents.CHECK_FAILURE_SYSTEM:
                        refs = [item['ref'] for item in json.loads(user.split('\n', 1)[1])]
                    else:
                        refs = ['B0' if mode == 'raw' else json.loads(user.splitlines()[1])['ref']]
                    return json.dumps({'findings': [{'summary': '读取失败', 'refs': [ref],
                                                    'kind': '明确错误', 'severity': '一般'} for ref in refs]})

                row = self.inspect(path, mode, model)
                self.assertEqual(row['status'], 'completed', row['error'])
                result = row['result']
                issue, = result['agents']['recognition']['findings']
                self.assertEqual(issue['lines'], list(range(1, 13)))
                self.assertEqual(issue['error_record_count'], 12)
                self.assertEqual(result['error_audit']['covered'], 12)
                self.assertEqual(result['agents']['analysis_finding_ids'], ['F1'])
                self.assert_archive(row, {line: record for line in range(1, 13)})

    def test_review_context_is_not_an_independent_judgment_of_a_second_error(self):
        first = log(1, '批次 east 首次同步失败', 'ERROR')
        final = log(2, '批次 east 重试次数已用尽，最终失败', 'ERROR')

        def model(config, system, user, timeout):
            if system == agents.CHECK_FAILURE_SYSTEM:
                return '{"findings":[]}'
            if system == summary_review.REVIEW_SYSTEM:
                query, = json.loads(user.split('\n', 1)[1])
                ref = next(item['ref'] for item in query['records'] if item['same_task_final_failed'])
                return json.dumps({'reviews': [{'id': query['id'], 'decision': '保留', 'refs': [ref]}]})
            if system == agents.ANALYZE_SYSTEM:
                return fixture.fake_model(config, system, user, timeout)
            items = json.loads(recognize(system, user))['findings']
            return json.dumps({'findings': items[:1]})

        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                path = self.sandbox.root / f'{mode}.log'
                path.write_text(first + final)
                row = self.inspect(path, mode, model)
                self.assert_blocked(row, [2])
                issue, = row['result']['recognition_progress']['findings']
                self.assertEqual(issue['review_lines'], [2])
                self.assertEqual(issue['error_lines'], [1])
                self.assertNotIn('checkpoint', self.state(path))
                self.assert_archive(row, {1: first, 2: final})

    def test_combined_reply_cannot_hide_distinct_errors_after_redaction(self):
        first = fixture.log('写入失败 token=private-first')
        second = fixture.log('写入失败 token=private-second')
        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                path = self.sandbox.root / f'{mode}.log'
                path.write_text(first + second)
                checked = set()

                def model(config, system, user, timeout):
                    self.assertNotIn('private-', user)
                    if system == agents.CHECK_FAILURE_SYSTEM:
                        checked.update(item['ref'] for item in json.loads(user.split('\n', 1)[1]))
                        return '{"findings":[]}'
                    entries = json.loads(recognize(system, user))['findings']
                    return json.dumps({'findings': [{
                        'summary': '写入失败', 'refs': [item['refs'][0] for item in entries],
                        'kind': '明确错误', 'severity': '一般'}]})

                row = self.inspect(path, mode, model)
                self.assert_blocked(row, [1, 2])
                self.assertEqual(len(checked), 2)
                self.assertNotIn('checkpoint', self.state(path))
                self.assert_archive(row, {1: first, 2: second})
