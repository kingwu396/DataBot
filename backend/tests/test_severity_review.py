"""Check impact evidence, final grading and delivery timing without a live model or bot."""
import json
import re
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import HTTPException

import evidence
import feishu
import main
import model_agents as agents
import test_alerts as fixture

OUTAGE = '当日预测全部失败，所有站点均无结果输出'
MODES = (('raw', False), ('summary', False), ('auto', False), ('auto', True))


def judgment(quote, impact_type='全部无产出'):
    return {'id': 'F1', 'severity': '严重', 'impact_type': impact_type, 'impact_quote': quote}


class SeverityReviewTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = fixture.AlertTests()
        self.addCleanup(self.sandbox.doCleanups)
        self.sandbox.setUp()
        self.sandbox.configure()
        self.sequence = 0

    def inspect(self, mode, message, initial, review, *, stack='', force_summary=False, focused=False,
                level='CRITICAL'):
        self.sequence += 1
        path = self.sandbox.root / f'case-{self.sequence}.log'
        record = fixture.log(message, level, location=self.sequence) + stack
        path.write_text(record + (fixture.log('例行心跳', 'INFO') * 600 if force_summary else ''))
        requests = []
        advice = []

        def model(config, system, user, timeout):
            body = user.split('\n', 1)[1]
            if system == agents.ANALYZE_SYSTEM:
                advice.extend(json.loads(body))
                return fixture.fake_model(config, system, user, timeout)
            if system == agents.SEVERITY_REVIEW_SYSTEM:
                requests.extend(json.loads(body))
                return json.dumps({'reviews': [review]})
            if system == agents.CHECK_FAILURE_SYSTEM:
                ref = json.loads(body)[0]['ref']
            elif (match := re.match(r'\[(B\d+)\]', body)):
                if focused:
                    return '{"findings":[]}'
                ref = match[1]
            else:
                ref = json.loads(body.splitlines()[0])['ref']
            return json.dumps({'findings': [{'summary': '预测异常', 'kind': '明确错误',
                                            'severity': initial, 'refs': [ref]}]})

        job = main.new_job(path.name, incremental=True)
        with patch.object(main.time, 'time', return_value=self.sandbox.now), patch.object(agents, 'call_model', model):
            main.inspect_file(job, path, {**fixture.CONFIG, 'mode': mode})
        row = main.get_analysis(job)
        self.assertEqual(row['status'], 'completed', row['error'])
        result = row['result']
        self.assertEqual(result['automatic_selection'], mode == 'auto')
        self.assertEqual(result['agents']['recognition']['mode'],
                         'summary' if mode == 'summary' or force_summary else 'raw')
        finding, = result['agents']['recognition']['findings']
        entry, = advice
        self.assertEqual((entry['id'], entry['severity']), ('F1', finding['severity']))
        self.assertEqual(result['agents']['brief'][0]['severity'], finding['severity'])
        self.assertIn(f"明确错误 · {finding['severity']}", result['agents']['analysis'])
        self.assertEqual(result['evidence_backup']['verified_records'], 1)
        with ZipFile(main.download_evidence(job).path) as archive:
            self.assertEqual(archive.read('line-1.log'), record.encode())
        return job, finding, requests

    def test_all_sites_lost_output_sends_immediately_for_both_initial_grades(self):
        for mode in ('raw', 'summary'):
            for initial in ('严重', '一般'):
                with self.subTest(mode=mode, initial=initial):
                    self.sandbox.now += 2
                    sent = self.sandbox.network.call_count
                    job, finding, requests = self.inspect(mode, OUTAGE, initial, judgment(OUTAGE))
                    self.assertEqual(finding['severity'], '严重')
                    self.assertIn(finding['impact_quote'], OUTAGE)
                    if initial == '一般':
                        request, = requests
                        self.assertEqual(request['id'], 'F1')
                        self.assertIn(OUTAGE, request['evidence'])
                        self.assertEqual(finding['severity_review'], '已复核')
                    self.sandbox.tick()
                    self.assertEqual(self.sandbox.network.call_count, sent + 1)
                    self.assertIn('DataBot 严重告警', self.sandbox.sent_text())
                    case, = [case for case in main.get_alerts()['cases'] if case['analysis_id'] == job]
                    self.assertEqual((case['severity'], case['due_at']), ('严重', None))

    def test_fabricated_outage_stays_in_general_window(self):
        for mode in ('raw', 'summary'):
            with self.subTest(mode=mode):
                message = '单个站点数据校验失败，其余站点正常输出'
                job, finding, requests = self.inspect(mode, message, '严重', judgment(OUTAGE))
                self.assertEqual(finding['severity'], '一般')
                self.assertEqual(finding['severity_review'], '待复核')
                self.assertFalse(finding.get('impact_quote'))
                request, = requests
                self.assertIn(message, request['evidence'])
                self.assertNotIn(OUTAGE, request['evidence'])
                self.sandbox.tick()
                self.sandbox.network.assert_not_called()
                case, = [case for case in main.get_alerts()['cases'] if case['analysis_id'] == job]
                self.assertEqual((case['severity'], case['due_at']), ('一般', self.sandbox.now + 3600))

    def test_review_cannot_remove_scope_negation_or_conditions_by_quoting_a_substring(self):
        for message, quote, category in (
            ('仅单个站点预测失败，其他站点均有结果', '预测失败', '关键任务失败'),
            ('某站点预测失败，其余所有站点成功', '预测失败', '关键任务失败'),
            ('所有站点预测正常，站点A上传失败', '上传失败', '关键任务失败'),
            ('缓存异常，未导致关键任务整体失败', '关键任务整体失败', '关键任务失败'),
            ('没有关键任务整体失败', '关键任务整体失败', '关键任务失败'),
            ('错误并不意味着当日预测全部失败', '当日预测全部失败', '关键任务失败'),
            ('当日预测未失败，所有站点均有结果输出', '当日预测未失败', '关键任务失败'),
            ('服务未中断，所有任务均正常完成', '服务未中断', '关键任务失败'),
            ('如果关键任务整体失败，请联系值班人员', '关键任务整体失败', '关键任务失败'),
            ('可能引起进程终止', '进程终止', '进程中断'),
            ('关键任务整体失败率为0', '关键任务整体失败', '关键任务失败'),
            ('当日预测全部成功，所有站点均有结果输出', '当日预测全部成功', '全部无产出'),
            ('只影响辅助报表', OUTAGE, '全部无产出'),
        ):
            with self.subTest(message=message):
                _, refs, _ = evidence.number_lines(fixture.log(message, 'CRITICAL').encode(), 0, 1)
                item = evidence.resolve_finding({**judgment(quote, category), 'summary': OUTAGE,
                                                 'refs': list(refs), 'kind': '明确错误'}, refs, 1)
                group, = evidence.group_findings([item])[0]
                evidence.apply_severity_review(group, judgment(quote, category))
                self.assertEqual(group['severity'], '一般')
                self.assertFalse(group.get('impact_quote'))

    def test_confirmed_outages_alert_immediately_in_each_strategy(self):
        for mode, force_summary in MODES:
            for message, stack in (
                ('所有站点的预测结果都未生成，原因待确认', ''),
                ('所有站点本轮产出为 0', ''),
                ('所有站点均未产出预测结果，关键任务失败数为 0', ''),
                ('关键预测任务整体失败，原因可能是数据库连接异常', ''),
                ('主进程异常退出', ''),
                ('关键任务整体失败 ' + '详细字段' * 420, ''),
                ('关键任务失败数为 0', 'Traceback (most recent call last):\nRuntimeError: 全部站点未产出结果\n'),
            ):
                with self.subTest(mode=mode, force_summary=force_summary, message=message):
                    before = self.sandbox.network.call_count
                    job, finding, _ = self.inspect(mode, message, '一般', {}, stack=stack,
                                                  force_summary=force_summary, focused=bool(stack))
                    self.assertEqual(finding['severity'], '严重')
                    self.assertTrue(finding['impact_quote'])
                    preview = main.preview_feishu(job, feishu.PreviewRequest())
                    manual, = preview['messages']
                    self.sandbox.tick()
                    self.assertEqual(self.sandbox.network.call_count, before + 1)
                    self.assertIn('DataBot 严重告警', self.sandbox.sent_text())
                    self.assertIn('证据原文行号：', self.sandbox.sent_text())
                    self.assertEqual(self.sandbox.sent_text(), manual)
                    self.assertEqual([case['severity'] for case in main.get_alerts()['cases']
                                      if case['analysis_id'] == job], ['严重'])

    def test_zero_failure_counters_do_not_create_alerts_in_each_strategy(self):
        for mode, force_summary in MODES:
            for level, message in (('CRITICAL', '关键任务失败数为 0'), ('WARNING', '全站预测任务失败数: 0'),
                                   ('CRITICAL', '关键任务失败数=0，全部任务正常完成'), ('INFO', '关键任务失败 0 次')):
                with self.subTest(mode=mode, force_summary=force_summary, message=message, level=level):
                    job, finding, _ = self.inspect(mode, message, '严重', judgment(message, '关键任务失败'),
                                                  force_summary=force_summary, level=level)
                    self.assertNotEqual(finding['severity'], '严重')
                    self.assertTrue(finding['zero_failure_count'])
                    with self.assertRaises(HTTPException) as preview:
                        main.preview_feishu(job, feishu.PreviewRequest())
                    self.assertEqual(preview.exception.status_code, 400)
                    self.assertIn('没有符合告警规则', preview.exception.detail)
                    self.sandbox.tick()
                    self.assertFalse([case for case in main.get_alerts()['cases'] if case['analysis_id'] == job])
        self.sandbox.tick(3600)
        self.sandbox.network.assert_not_called()

    def test_qualifiers_cannot_be_removed_by_the_model_or_the_preview(self):
        quote = '关键任务整体失败'
        for mode, force_summary in MODES:
            for message in ('关键预测任务接近失败阈值', '如果关键任务整体失败，所有站点将无结果产出',
                            quote + ' ' * 1620 + '并未发生', '所有站点上报错误，仍有结果',
                            '导出失败，关键任务失败数为 0', '关键任务整体失败？', '全站预期产出为 0'):
                with self.subTest(mode=mode, force_summary=force_summary, message=message[:60]):
                    job, finding, _ = self.inspect(mode, message, '严重', judgment(quote, '关键任务失败'),
                                                  force_summary=force_summary)
                    self.assertEqual(finding['severity'], '一般')
                    self.assertFalse(finding.get('impact_quote'))
                    self.sandbox.tick()
                    self.sandbox.network.assert_not_called()
                    self.assertEqual([case['severity'] for case in main.get_alerts()['cases']
                                      if case['analysis_id'] == job], ['一般'])
