"""Exercise the analysis report and evidence downloads with a simulated model."""

import io
import json
import re
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from analysis_output import validate_report
import main
import model_agents as agents
import summary_agents
import test_alerts as fixture


def recognize(system, user):
    if system.startswith(summary_agents.IDENTIFY_SUMMARY.splitlines()[0]):
        records = ((row['ref'], row['sample']) for row in map(json.loads, user.splitlines()[1:]))
    else:
        records = re.findall(r'^\[(B\d+)\] (.*)', user, re.M)
    return json.dumps({'findings': [
        {'refs': [ref], 'summary': '日志报告任务失败', 'kind': '明确错误', 'severity': '一般'}
        for ref, text in records if 'ERROR:' in text
    ]})


class ProblemAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = fixture.AlertTests()
        self.addCleanup(self.sandbox.doCleanups)
        self.sandbox.setUp()

    def test_citations_to_own_evidence_keep_action_when_unrelated_link_is_dropped(self):
        inputs = [{'id': 'F1', 'evidence_line': 101, 'lines': [101, 102],
                   'evidence': '构造回收序列时发现回收数量或重量为负数'}]
        issue = {'finding_id': 'F1', 'basis_lines': [101, 102], 'possible_cause': '数量或重量读到了负值',
                 'next_step': '核对该批的回收数量和回收重量是否为负',
                 'related_issues': [{'finding_id': 'F2', 'reason': '报错名称相同'}]}
        result, = validate_report({'issues': [issue]}, inputs, line_offset=100)['issues']
        self.assertEqual(result['basis_lines'], [1, 2])
        self.assertEqual(result['related_issues'], [])
        self.assertEqual(result['possible_cause'], issue['possible_cause'])
        self.assertEqual(result['next_step'], '先看日志第 101 行，' + issue['next_step'])

        issue['possible_cause'] = 'F2已经证明发生了跨批次影响'
        result, = validate_report({'issues': [issue]}, inputs, line_offset=100)['issues']
        self.assertEqual(result['possible_cause'], '原因待确认')

    def run_analysis(self, records, answer, mode='summary', *, redact=False, incremental=False, append=False):
        with self.sandbox.log.open('a' if append else 'w', encoding='utf-8') as source:
            source.writelines(records)

        def model(config, system, user, timeout):
            if system == agents.ANALYZE_SYSTEM:
                inputs = json.loads(user.split('\n', 1)[1])
                return json.dumps({'issues': [answer(entry) for entry in inputs]}, ensure_ascii=False)
            return recognize(system, user)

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

    def test_same_batch_findings_remain_related_in_separate_model_requests(self):
        records = [
            fixture.log('批次 east 数据同步失败，接收端返回 504', location=41),
            fixture.log('批次 east 预测失败，影响本批 12 个对象', location=42),
        ]

        def answer(entry):
            prediction = entry['id'] == 'F2'
            return {
                'finding_id': entry['id'],
                'stage': '预测' if prediction else '数据同步',
                'possible_cause': '这次预测可能读到未同步完整的输入' if prediction else '接收端可能超时',
                'basis_lines': [entry['lines'][0]],
                'impact_quote': '影响本批 12 个对象' if prediction else '',
                'related_issues': [
                    {'finding_id': related['id'], 'reason': '同批次有同步和预测两处报错，需核对输入流转'}
                    for related in entry.get('related_candidates', []) if prediction
                ],
                'next_step': '核对本批预测输入里的记录数' if prediction else '核对接收端返回的状态码',
                'check_result': '输入记录数为零时，查同批次同步是否写出数据' if prediction else '',
            }

        with patch.object(agents, 'ANALYSIS_BATCH_SIZE', 1):
            for mode in ('raw', 'summary'):
                with self.subTest(mode=mode):
                    row = self.run_analysis(records, answer, mode)
                    output = row['result']['agents']
                    issue = output['analysis_report']['issues'][1]
                    self.assertEqual(issue['stage'], '预测')
                    self.assertIn('影响本批 12 个对象', issue['impact_quote'])
                    self.assertEqual(issue['basis_lines'], [2])
                    self.assertEqual([related['finding_id'] for related in issue['related_issues']], ['F1'])
                    self.assertIn('第 2 行', issue['next_step'])
                    self.assertIn('输入记录数为零', output['analysis'])
                    self.assertIn('F1（第 1 行）', output['analysis'])
                    for number in (1, 2):
                        response = main.download_finding_evidence(row['id'], f'F{number}')
                        with ZipFile(io.BytesIO(response.body)) as archive:
                            self.assertEqual(archive.read(f'line-{number}.log'), records[number - 1].encode())

    def test_distinct_masked_batches_are_kept_apart_and_fabricated_evidence_is_ignored(self):
        records = [
            fixture.log('批次 13800138000 同步失败'),
            fixture.log('批次 13900139000 同步失败'),
            fixture.log('预测失败，任务编号未知'),
        ]

        def answer(entry):
            self.assertFalse(entry.get('related_candidates'))
            self.assertNotIn('13800138000', entry['evidence'])
            self.assertNotIn('13900139000', entry['evidence'])
            return {'finding_id': entry['id'], 'stage': '数据同步', 'impact_quote': '三个批次全部停产',
                    'possible_cause': '前一批报错引起全流程中断', 'basis_lines': [99],
                    'related_issues': [{'finding_id': 'F1', 'reason': '日志紧挨着'}],
                    'next_step': '使用上一批的数据重新执行', 'check_result': '继续重试'}

        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                output = self.run_analysis(records, answer, mode, redact=True)['result']['agents']
                issues = output['analysis_report']['issues']
                self.assertEqual(len(issues), 3)
                self.assertEqual([issue['basis_lines'] for issue in issues], [[1], [2], [3]])
                self.assertTrue(all(issue['possible_cause'] == '原因待确认' for issue in issues))
                self.assertTrue(all(not issue['impact_quote'] and not issue['related_issues'] for issue in issues))
                self.assertNotIn('第 99 行', output['analysis'])
                self.assertNotIn('重新执行', output['analysis'])

    def test_impact_quote_keeps_the_original_negation(self):
        def answer(entry):
            return {'finding_id': entry['id'], 'stage': '结果导出', 'possible_cause': '原因待确认',
                    'impact_quote': '主要结果无法产出', 'next_step': '核对导出任务的重试记录'}

        row = self.run_analysis([fixture.log('详情导出失败，未导致主要结果无法产出')], answer)
        output = row['result']['agents']
        self.assertEqual(output['analysis_report']['issues'][0]['impact_quote'], '详情导出失败，未导致主要结果无法产出')
        self.assertIn('未导致主要结果无法产出', output['analysis'])

    def test_optional_relationship_context_fits_in_the_model_request(self):
        records = [fixture.log('批次 east 数据同步失败，' + '甲' * 650, location=41),
                   fixture.log('批次 east 预测失败，' + '乙' * 120, location=42)]

        def answer(entry):
            return {'finding_id': entry['id'], 'stage': '待确认', 'possible_cause': '原因待确认',
                    'related_issues': [{'finding_id': other['id'], 'reason': '同批次存在两个阶段的报错'}
                                       for other in entry.get('related_candidates', [])],
                    'next_step': '核对这条报错所在环节的输入记录'}

        fixed_prompt = len((agents.ANALYZE_SYSTEM + agents.ANALYSIS_PREFIX + agents.CORRECTION).encode())
        with patch.object(agents, 'ANALYSIS_REQUEST_BYTES', fixed_prompt + 2350):
            output = self.run_analysis(records, answer)['result']['agents']
        first, second = output['analysis_report']['issues']
        self.assertFalse(first['related_issues'])
        self.assertEqual([relation['finding_id'] for relation in second['related_issues']], ['F1'])

    def test_incremental_report_and_download_keep_original_line_numbers(self):
        def answer(entry):
            return {'finding_id': entry['id'], 'stage': '数据同步', 'possible_cause': '原因待确认',
                    'basis_lines': [entry['lines'][0], *(item['line'] for item in entry['related_candidates'])],
                    'related_issues': [{'finding_id': item['id'], 'reason': '同一任务记录了两次同步错误'}
                                       for item in entry['related_candidates']],
                    'next_step': '核对两条日志中的接口状态码'}

        self.run_analysis([fixture.log('心跳正常', 'INFO')] * 3, answer, incremental=True)
        records = [fixture.log('任务 ID=job-23 同步失败，状态码 504', location=41),
                   fixture.log('任务 ID=job-23 校验失败，输入文件不存在', location=42)]
        row = self.run_analysis(records, answer, incremental=True, append=True)
        output = row['result']['agents']
        first = output['analysis_report']['issues'][0]
        self.assertEqual(first['basis_lines'], [4, 5])
        self.assertEqual(first['related_issues'][0]['line'], 5)
        self.assertIn('第 4 行', first['next_step'])
        self.assertIn('F2（第 5 行）', output['analysis'])
        with ZipFile(io.BytesIO(main.download_finding_evidence(row['id'], 'F2').body)) as archive:
            self.assertEqual(archive.read('line-5.log'), records[1].encode())
