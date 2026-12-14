import json
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import model_agents as m
from evidence import number_lines, resolve_finding, group_findings
from analysis_output import build_brief, validate_report


class EvidenceOutputTests(unittest.TestCase):
    def test_reference_extracts_source_and_rejects_invented_number(self):
        data=b'2026-12-01 10:00:00 app.py[line:7] ERROR: failure\nTraceback\nValueError: example\n'
        text, refs, event=number_lines(data,0,100)
        selected=list(refs)
        finding=resolve_finding({'summary':'error','refs':selected},refs,1)
        self.assertEqual(finding['lines'],[100,101,102])
        self.assertEqual(finding['evidence'],data.decode())
        self.assertEqual(len(finding['event_ids']),1)
        with self.assertRaises(RuntimeError):
            resolve_finding({'summary':'error','refs':['B9999']},refs,1)

    def test_repeated_event_is_not_counted_twice_and_real_recurrence_is(self):
        findings=[]
        for index,stamp in enumerate(['10:00:00','10:01:00']):
            data=f'2026-12-01 {stamp} app.py[line:7] ERROR: failure\n'.encode()
            _,refs,_=number_lines(data,index*100,index+1)
            findings.append(resolve_finding({'summary':f'model wording {index}','refs':list(refs),'kind':'明确错误'},refs,index+1))
        grouped,omitted=group_findings([findings[0],findings[0],findings[1]],80)
        self.assertEqual(len(grouped),1)
        self.assertEqual(grouped[0]['occurrences'],2)
        self.assertEqual(grouped[0]['error_record_count'],2)
        self.assertEqual(grouped[0]['source_findings'],3)

    def test_success_context_is_kept_without_increasing_error_count(self):
        data = (
            b'2026-12-01 10:00:00 app.py[line:7] ERROR: negative quantity\n'
            b'2026-12-01 10:00:00 app.py[line:8] ERROR: validation failed\n'
            b'2026-12-01 10:00:01 app.py[line:9] INFO: processed successfully\n'
        )
        _, refs, _ = number_lines(data, 0, 157)
        finding = resolve_finding({'summary': 'negative quantity', 'refs': list(refs)}, refs, 1)
        grouped, _ = group_findings([finding, finding], 80)
        self.assertEqual(grouped[0]['error_record_count'], 2)
        self.assertEqual(grouped[0]['occurrences'], 3)
        self.assertIn('processed successfully', grouped[0]['evidence'])

    def test_analysis_rejects_unknown_ids(self):
        with self.assertRaises(RuntimeError):
            validate_report({'issues':[{'finding_id':'F99','possible_cause':'x','next_step':'y'}]},[{'id':'F1'}])

    def test_brief_groups_missing_module_without_discarding_evidence_ids(self):
        findings = []
        for index, message in enumerate((
            "导出养前定价约束详情失败: No module named 'config.config'",
            "导出毛利约束详情失败: No module named 'config.config'",
            '其他数据导出失败: 输入为空',
        ), 1):
            line = f'2026-12-13 15:00:00 planning.py[line:{index}] WARNING: {message}\n'
            _, refs, _ = number_lines(line.encode(), 100 * index, index)
            finding = resolve_finding({'summary': message, 'refs': list(refs), 'kind': '明确错误'}, refs, 1)
            findings.append({**finding, 'id': f'F{index}'})
        report = {'issues': [{'finding_id': f['id'], 'next_step': '核查配置'} for f in findings]}
        brief = build_brief(report, findings, line_offset=100)
        self.assertEqual([item['id'] for item in brief], ['F1', 'F3'])
        self.assertEqual(brief[0]['related_ids'], ['F2'])
        self.assertIn('第 101 行', brief[0]['next_step'])

    def test_config_failure_has_one_call_and_no_analysis(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'x.log';path.write_text('example\n')
            calls=[]
            def fail(*args):
                calls.append(args[1])
                raise m.ModelError('HTTP 400',False)
            progress=[]
            with patch.object(m,'call_model',side_effect=fail):
                with self.assertRaisesRegex(RuntimeError, '所有已尝试.*HTTP 400'):
                    m.run_agents(path,{'provider':'openai','model':'x','redact':False},lambda stage,data:progress.append(data),time.monotonic())
            self.assertEqual(calls,[m.IDENTIFY_SYSTEM])
            self.assertEqual(progress[-1]['segments'][0]['attempts'],1)

    def test_rewrite_error_keeps_original(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'x.log';path.write_text('example\n')
            def model(config,system,user,timeout):
                if system==m.IDENTIFY_SYSTEM:return '{"findings":[]}'
                raise m.ModelError('整理服务不可用',True)
            with patch.object(m,'call_model',side_effect=model):
                result=m.run_agents(path,{'provider':'openai','model':'x','redact':False,'rewrite':True},lambda *_:None,time.monotonic())
            self.assertTrue(result['analysis'])
            self.assertEqual(result['presentation_status'],'failed')
            self.assertIn('不可用',result['presentation_error'])

    def test_expired_budget_does_not_send_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'x.log';path.write_text('example\n')
            progress=[]
            with patch.object(m,'TOTAL_SECONDS',0), patch.object(m,'call_model') as call:
                with self.assertRaises(RuntimeError):
                    m.run_agents(path,{'provider':'openai','model':'x','redact':False},lambda stage,data:progress.append(data),time.monotonic())
            call.assert_not_called()
            self.assertEqual(progress[-1]['processed_bytes'],0)
            self.assertEqual(progress[-1]['unprocessed_from'],0)

    def test_split_stack_keeps_original_event_identity(self):
        _, first, event = number_lines(b'2026-12-01 10:00:00 app.py[line:7] ERROR: failure\n',0,1)
        _, second, next_event = number_lines(b'Traceback\nValueError: example\n',100,2,event)
        self.assertEqual(event,next_event)
        one=resolve_finding({'summary':'same problem','refs':list(first)},first,1)
        two=resolve_finding({'summary':'same problem','refs':list(second)},second,2)
        one['event_key']=None
        grouped,_=group_findings([one,two],80)
        self.assertEqual(len(grouped),1)
        self.assertEqual(grouped[0]['occurrences'],1)
        self.assertEqual(two['error_record_count'], 1)
        self.assertEqual(grouped[0]['error_record_count'], 1)
