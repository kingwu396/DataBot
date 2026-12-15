"""Offline checks on the real model payload, evidence index and alert eligibility."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import alerts
import main
import model_agents as agents
import summary_agents as summary
import test_alerts as fixture
from log_quality import BusinessObservations, balance_fact


def info(message):
    return fixture.log(message, 'INFO')


def preview(records, redact=False, related=None):
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / 'example.log'
        source.write_text(''.join(records))
        directory = source.parent / 'index'
        summary.build_preview(source, directory, retain_details=True, related_lines=related,
                              transform=summary.redact_sample if redact else None)
        _, batches, _ = summary.read_batches(directory / 'model_preview.jsonl')
        return [(table[row['ref']].line, row) for body, table, _ in batches
                for row in map(json.loads, body.splitlines()) if 'sample' in row]


class LayerTests(unittest.TestCase):
    def test_priority_retains_source_references_and_all_three_layers(self):
        samples = preview([info('例行心跳'), info('批次 east 开始处理'), fixture.log('容量偏低', 'WARNING'),
                           info('同步失败'), fixture.log('进程中断', 'FATAL'), info('处理结束') + 'ValueError: bad\n'])
        self.assertEqual([line for line, row in samples], [4, 5, 6, 2, 3, 1])
        self.assertEqual([row['tier'] for _, row in samples], ['故障候选'] * 3 + ['业务线索'] * 2 + ['常规'])
        self.assertIn('ValueError', samples[2][1]['sample'])

    def test_non_extreme_status_and_changed_id_are_locatable_after_redaction(self):
        common = '12345678-abcd-1234-abcd-123456789000'
        rare = '12345678-abcd-1234-abcd-123456789999'
        records = [info(f'对象 {rare if i == 777 else common} 状态码 {429 if i == 500 else 200 if i % 2 else 500}')
                   for i in range(1, 1001)]
        rows = dict(preview(records, redact=True))
        self.assertEqual({line for line, row in rows.items() if row.get('rare')}, {500, 777})
        self.assertIn('429', rows[500]['sample'])
        self.assertNotIn(rare, json.dumps(rows))
        self.assertNotIn(common, json.dumps(rows))
        self.assertIn(rare, dict(preview(records))[777]['sample'])
        self.assertEqual(len({row['group'] for row in rows.values()}), 1)

    def test_high_cardinality_keeps_first_and_largest_gaps_in_both_directions(self):
        changes = {57: 2, 501: 40, 702: -30, 801: 3}
        rows = dict(preview([info(f'读取{i}条，实际写入{i - changes.get(i, 0)}条')
                             for i in range(1, 1001)]))
        self.assertEqual(set(rows), {1, 57, 501, 702, 1000})
        self.assertEqual(rows[1]['balance_checked'], 1000)
        self.assertEqual(rows[1]['balance_mismatches'], 4)

    def test_normal_filter_and_missing_explanation_are_distinct(self):
        for explanation, expected in (('，正常过滤4000条', 0), ('，业务跳过4000条', 0), ('', 1), ('，跳过0条', 1)):
            with self.subTest(explanation=explanation):
                row = preview([info('预计10000条，实际完成6000条' + explanation)])[0][1]
                self.assertEqual(row['balance_mismatches'], expected)
        self.assertIsNone(balance_fact('读取1个对象，写入1条'))
        self.assertIsNone(balance_fact('读取3条，写入1条，过滤2个对象'))
        self.assertIsNone(balance_fact('读取10条\n写入6条'))
        self.assertEqual(balance_fact('读取10条，写入6条'), (10, 6, None))

    def test_paired_business_records_survive_large_group_normalization(self):
        records = []
        business = BusinessObservations()
        for i in range(100):
            records.extend([info('77天毛利标准: 0 元/只'), info(f'毛利匹配差: {30 if i == 50 else 0} 元/只')])
        for line, record in enumerate(records, 1):
            business.read(line, record)
        rows = dict(preview(records, related=business.related_lines()))
        self.assertEqual(rows[101]['related'], rows[102]['related'])
        self.assertNotIn('related', rows[1])
        self.assertEqual(rows[1]['count'], 100)

    def test_masked_rare_field_does_not_leak_via_ranges(self):
        records = [info(f'token={12345 if i == 10 else 23456}，记录已接收') for i in range(100)]
        rows = dict(preview(records, redact=True))
        self.assertIn(11, rows)
        self.assertNotIn('12345', json.dumps(rows))
        self.assertNotIn('23456', json.dumps(rows))


class RecognitionFlowTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = fixture.AlertTests()
        self.addCleanup(self.sandbox.doCleanups)
        self.sandbox.setUp()
        self.sandbox.configure()

    def analyze(self, records, model, mode='summary'):
        self.sandbox.log.write_text(''.join(records))
        job = main.new_job(self.sandbox.log.name)
        with patch.object(agents, 'call_model', model):
            main.process(job, self.sandbox.log, False, {**fixture.CONFIG, 'mode': mode})
        row = main.get_analysis(job)
        self.assertEqual(row['status'], 'completed', row['error'])
        return job, row['result']

    @staticmethod
    def overconfident(config, system, user, timeout):
        if system == agents.ANALYZE_SYSTEM:
            return fixture.fake_model(config, system, user, timeout)
        if system.startswith(agents.IDENTIFY_SYSTEM):
            refs = re.findall(r'^\[(B\d+)\] .*写出6000条', user, re.M)
        else:
            refs = [r['ref'] for r in map(json.loads, user.splitlines()[1:]) if '写出6000条' in r['sample']]
        return json.dumps({'findings': [{'summary': '数据已丢失', 'severity': '严重',
                                        'kind': '明确错误', 'refs': [ref]} for ref in refs]})

    def test_rare_gap_reaches_both_agents_and_exact_zip_without_false_alarm(self):
        records = [info(f'读取{i*20}条，写出{6000 if i == 500 else i*20}条') for i in range(1, 1001)]
        records[299] = info('读取5999条，写出5999条')
        for mode in ('summary', 'raw'):
            with self.subTest(mode=mode):
                job, result = self.analyze(records, self.overconfident, mode)
                recognition = result['agents']['recognition']
                finding, = recognition['findings']
                self.assertEqual(finding['lines'], [500])
                self.assertEqual(finding['severity'], '待确认')
                self.assertIn('4000', finding['summary'])
                self.assertEqual(finding['source_time'], '2026-12-10 07:55:00')
                self.assertIsNone(finding['source_task'])
                self.assertEqual(recognition['cited_records'], 1)
                self.assertEqual(result['agents']['analysis_finding_ids'], ['F1'])
                self.assertFalse(alerts.candidates(result, False))
                with ZipFile(main.download_evidence(job).path) as archive:
                    self.assertEqual(archive.read('line-500.log'), records[499].encode())

    def test_fully_explained_output_does_not_trigger_an_alarm_even_if_model_overstates(self):
        for mode in ('summary', 'raw'):
            _, result = self.analyze([info('读取10000条，写出6000条，正常过滤4000条')], self.overconfident, mode)
            recognition = result['agents']['recognition']
            self.assertFalse(recognition['findings'])
            removed, = recognition['segments'][0]['excluded_findings']
            self.assertEqual(removed['review_lines'], [1])
            self.assertEqual(removed['source_id'], 'S1-1')
            self.assertIn('4000', removed['exclusion_reason'])
            self.assertEqual(recognition['source_count'], 1)
            self.assertFalse(alerts.candidates(result, False))

    def test_real_failure_alongside_counts_is_not_downgraded(self):
        _, result = self.analyze([info('批次 east 读取10000条，写出6000条，关键任务整体失败')], self.overconfident)
        finding, = result['agents']['recognition']['findings']
        self.assertEqual(finding['source_task'], 'east')
        self.assertEqual(finding['severity'], '严重')
        self.assertEqual(len(alerts.candidates(result, False)), 1)

    def test_explained_sample_cannot_clear_a_group_with_an_unexplained_difference(self):
        _, result = self.analyze([info('读取10000条，写出6000条，正常过滤4000条'),
                                  info('读取10000条，写出5999条，正常过滤0条')], self.overconfident)
        finding, = result['agents']['recognition']['findings']
        self.assertEqual(finding['severity'], '待确认')
        self.assertEqual(finding['represented_records'], 2)
        self.assertFalse(alerts.candidates(result, False))

    def test_normal_controls_are_visible_without_rule_generated_findings(self):
        seen = []

        def normal(config, system, user, timeout):
            self.assertTrue(system.startswith(summary.IDENTIFY_SUMMARY.splitlines()[0]))
            seen.extend(row['sample'] for row in map(json.loads, user.splitlines()[1:]))
            return '{"findings":[]}'

        records = [info('预计10000条，完成6000条，正常过滤4000条'), info('任务成功，预期零条结果'),
                   fixture.log('临时重试，已恢复', 'WARNING'), info('心跳正常')]
        _, result = self.analyze(records, normal)
        self.assertCountEqual(seen, [line[20:].strip() for line in records])
        self.assertFalse(result['agents']['recognition']['findings'])
        self.assertFalse(alerts.candidates(result, False))
