"""Exercise targeted review through analysis, saved reports and the evidence ZIP."""

import io
import json
import re
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import main
import model_agents as agents
import summary_agents
import summary_review
import test_alerts as fixture


def log(second, message, level='INFO', module='sync'):
    return f'2026-12-15 10:00:{second:02d} {module}.py[line:42] {level}: {message}\n'


class SourceReviewTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = fixture.AlertTests()
        self.addCleanup(self.sandbox.doCleanups)
        self.sandbox.setUp()
        self.review_requests = []
        self.advice_requests = []

    def test_recovered_error_is_checked_when_initial_recognition_skips_or_downgrades_it(self):
        records = [
            log(0, '批次 spring 开始同步'),
            log(1, '批次 spring 同步失败，接收端返回 504', 'ERROR'),
            log(2, '批次 spring 重试成功，写出 100 条记录'),
        ]

        def model(config, system, user, timeout):
            body = user.split('\n', 1)[1]
            if system == agents.CHECK_FAILURE_SYSTEM:
                entry, = json.loads(body)
                self.assertIn('同步失败', entry['sample'])
                return json.dumps({'findings': [{'summary': '已记录的同步报错', 'refs': [entry['ref']],
                                                'severity': '一般', 'kind': '明确错误'}]})
            if system == summary_review.REVIEW_SYSTEM:
                queries = json.loads(body)
                return json.dumps({'reviews': [{'id': query['id'], 'decision': '保留', 'refs': [
                    item['ref'] for item in query['records'] if item['same_task_completed']]} for query in queries]})
            if system == agents.ANALYZE_SYSTEM:
                return fixture.fake_model(config, system, user, timeout)
            if system.startswith(summary_agents.IDENTIFY_SUMMARY.splitlines()[0]):
                row = next(row for row in map(json.loads, body.splitlines()) if '同步失败' in row.get('sample', ''))
                return json.dumps({'findings': [{'summary': '仅为重试提示', 'refs': [row['ref']],
                                                'severity': '提示', 'kind': '普通提示'}]})
            return '{"findings":[]}'

        self.sandbox.log.write_text(''.join(records))
        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode), patch.object(agents, 'call_model', model):
                job = main.new_job(self.sandbox.log.name)
                main.process(job, self.sandbox.log, False, {**fixture.CONFIG, 'mode': mode})
                row = main.get_analysis(job)
                self.assertEqual(row['status'], 'completed', row['error'])
                issue, = row['result']['agents']['recognition']['findings']
                self.assertEqual((issue['kind'], issue['severity'], issue['review_status']),
                                 ('明确错误', '一般', '重试成功'))
                self.assertEqual(issue['lines'], [2, 3])
                self.assertEqual(row['result']['evidence_backup']['verified_records'], 2)

    def run_analysis(self, records, mode, *, judgment='保留', pick=None, recognition=None,
                     redact=False, incremental=False, append=False):
        with self.sandbox.log.open('a' if append else 'w', encoding='utf-8') as source:
            source.writelines(records)

        def model(config, system, user, timeout):
            body = user.split('\n', 1)[1]
            if system == summary_review.REVIEW_SYSTEM:
                queries = json.loads(body)
                self.review_requests.extend(queries)
                return json.dumps({'reviews': [
                    {'id': query['id'], 'decision': judgment,
                     'refs': pick(query) if pick else [record['ref'] for record in query['records']
                                                       if record.get('same_task_completed') or record.get('same_task_final_failed')]}
                    for query in queries
                ]})
            if system == agents.ANALYZE_SYSTEM:
                self.advice_requests.extend(json.loads(body))
                return fixture.fake_model(config, system, user, timeout)
            if system.startswith(summary_agents.IDENTIFY_SUMMARY.splitlines()[0]):
                rows = [(row['ref'], row['sample']) for row in map(json.loads, body.splitlines()) if 'sample' in row]
            else:
                rows = re.findall(r'^\[(B\d+)\] (.*)', body, re.M)
            if recognition:
                return json.dumps({'findings': recognition(rows)})
            return json.dumps({'findings': [
                {'refs': [ref], 'summary': '最终失败' if '最终失败' in text else '同步报错',
                 'kind': '明确错误', 'severity': '一般'}
                for ref, text in rows if '首次同步失败' in text or '最终失败' in text
            ]})

        job = main.new_job(self.sandbox.log.name, incremental=incremental)
        config = {**fixture.CONFIG, 'mode': mode, 'redact': redact}
        with patch.object(agents, 'call_model', model):
            if incremental:
                main.inspect_file(job, self.sandbox.log, config)
            else:
                main.process(job, self.sandbox.log, False, config)
        row = main.get_analysis(job)
        self.assertEqual(row['status'], 'completed', row['error'])
        return row

    def test_retry_success_keeps_the_initial_failure_and_archives_the_later_record(self):
        records = [log(0, '批次 east 开始同步'), log(1, '批次 east 首次同步失败', 'ERROR'),
                   log(2, '批次 west 同步成功'), log(3, '批次 east 重试成功，已完成同步')]
        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                row = self.run_analysis(records, mode)
                result = row['result']['agents']
                issue, = result['recognition']['findings']
                self.assertEqual(issue.get('review_status'), '重试成功')
                self.assertEqual(issue['lines'], [2, 4])
                self.assertEqual(issue['error_record_count'], 1)
                self.assertIn('重试成功', result['analysis'])
                self.assertEqual(self.advice_requests[-1]['review_records'][0]['line'], 4)
                evidence = main.download_finding_evidence(row['id'], issue['id'])
                with ZipFile(io.BytesIO(evidence.body)) as archive:
                    self.assertEqual(archive.read('line-2.log'), records[1].encode())
                    self.assertEqual(archive.read('line-4.log'), records[3].encode())
                    self.assertNotIn('line-3.log', archive.namelist())

    def test_a_later_final_failure_overrides_an_earlier_retry_success(self):
        records = [log(0, '批次 east 开始同步'), log(1, '批次 east 首次同步失败', 'ERROR'),
                   log(2, '批次 east 重试成功，已完成同步'),
                   log(3, '批次 east 重试次数已用尽，最终失败', 'ERROR')]
        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                output = self.run_analysis(records, mode)['result']['agents']
                issue, final = output['recognition']['findings']
                self.assertEqual(final['lines'], [4])
                self.assertEqual(final['kind'], '明确错误')
                self.assertEqual(final['review_status'], '最终失败')
                self.assertEqual(issue['review_status'], '最终失败')
                self.assertEqual(issue['review_lines'], [4])
                self.assertEqual(output['recognition']['review']['final_failed'], 2)

    def test_other_batch_or_stage_and_the_next_execution_cannot_prove_recovery(self):
        records = [log(0, '批次 east 开始同步'), log(1, '批次 east 首次同步失败', 'ERROR'),
                   log(2, '批次 west 同步成功'), log(3, '批次 east 预测成功'),
                   log(4, '批次 east 写出12条，等待下一页'), log(5, '批次 east 重新开始同步'),
                   log(6, '批次 east 重试成功，已完成同步')]

        def recognize(rows):
            return [{'refs': [ref], 'summary': '同步失败后缺少完成记录', 'kind': '明确错误',
                     'severity': '一般', 'needs_review': True} for ref, text in rows if '首次同步失败' in text]

        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                output = self.run_analysis(records, mode, recognition=recognize,
                                           judgment='排除', pick=lambda _: ['V3'])['result']['agents']
                issue, = output['recognition']['findings']
                self.assertEqual(issue['review_status'], '待确认')
                self.assertFalse(issue.get('review_records'))
                self.assertEqual(issue['lines'], [2])
                self.assertTrue(all(not entry['same_task_completed'] for entry in self.review_requests[-1]['records']))

    def test_progress_count_after_a_failure_is_not_a_completion_record(self):
        records = [log(0, '批次 east 首次同步失败', 'ERROR'), log(1, '批次 east 已完成同步 2 条，等待下一页')]
        output = self.run_analysis(records, 'summary')['result']['agents']
        self.assertFalse(self.review_requests)
        self.assertEqual(output['recognition']['findings'][0]['review_status'], '待确认')

    def test_out_of_order_success_is_not_proof_of_recovery(self):
        records = [log(10, '批次 east 首次同步失败', 'ERROR'), log(1, '批次 east 重试成功，已完成同步')]
        output = self.run_analysis(records, 'summary')['result']['agents']
        self.assertFalse(self.review_requests)
        self.assertEqual(output['recognition']['findings'][0]['review_status'], '待确认')

    def test_missing_completion_exclusion_keeps_both_records_without_queuing_an_alert(self):
        self.sandbox.configure()
        records = [log(0, '批次 east 开始同步'), log(1, '批次 east 已完成同步')]

        def recognize(rows):
            return [{'refs': [ref], 'summary': '未见完成记录', 'kind': '待确认线索'}
                    for ref, text in rows if '开始同步' in text]

        row = self.run_analysis(records, 'summary', judgment='排除', recognition=recognize, incremental=True)
        recognition = row['result']['agents']['recognition']
        self.assertFalse(recognition['findings'])
        cleared, = recognition['segments'][0]['excluded_findings']
        self.assertEqual(cleared['review_lines'], [2])
        self.assertFalse(self.advice_requests)
        with ZipFile(main.download_evidence(row['id']).path) as archive:
            self.assertEqual(archive.read('line-1.log'), records[0].encode())
            self.assertEqual(archive.read('line-2.log'), records[1].encode())
        with main.connect() as db:
            self.assertFalse(db.execute('SELECT * FROM alert_inputs').fetchall())
        self.sandbox.network.assert_not_called()

    def test_incremental_review_respects_range_and_redaction_and_restores_original_line(self):
        self.run_analysis([log(0, '批次 east 已完成同步，token=previous-window'), log(1, '心跳正常')],
                          'raw', incremental=True, redact=True)
        records = [log(2, '批次 east 开始同步'), log(3, '批次 east 首次同步失败', 'ERROR'),
                   log(4, '批次 east 重试成功，token=synthetic-review-secret')]
        row = self.run_analysis(records, 'raw', incremental=True, append=True, redact=True)
        issue, = row['result']['agents']['recognition']['findings']
        self.assertEqual(issue['review_status'], '重试成功')
        self.assertEqual(issue['review_lines'], [5])
        self.assertEqual(issue['review_records'][0]['line'], 5)
        self.assertEqual(self.advice_requests[-1]['review_records'][0]['line'], 5)
        payload = json.dumps([self.review_requests, self.advice_requests])
        self.assertNotIn('previous-window', payload)
        self.assertNotIn('synthetic-review-secret', payload)
        with ZipFile(main.download_evidence(row['id']).path) as archive:
            self.assertEqual(archive.read('line-5.log'), records[2].encode())
            self.assertNotIn('line-1.log', archive.namelist())

    def test_fabricated_reference_and_exhausted_budget_stay_unconfirmed(self):
        records = [log(0, '批次 east 首次同步失败', 'ERROR'), log(1, '批次 east 重试成功')]
        output = self.run_analysis(records, 'summary', pick=lambda _: ['V999'])['result']['agents']
        issue, = output['recognition']['findings']
        self.assertEqual(issue['review_status'], '待确认')
        self.assertEqual(issue['lines'], [1])
        self.assertIn('可核对', issue['review_reason'])
        self.review_requests.clear()
        with patch.object(summary_review, 'REVIEW_SECONDS', 0):
            output = self.run_analysis(records, 'raw')['result']['agents']
        self.assertFalse(self.review_requests)
        self.assertEqual(output['recognition']['review']['pending'], 1)
        self.assertEqual(output['recognition']['findings'][0]['review_status'], '待确认')
