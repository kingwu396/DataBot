import asyncio
import io
import json
import re
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from zipfile import ZipFile

from fastapi import HTTPException

import alerts
import feishu
import feishu_profiles
import main
import model_agents
from inspection_schedule import TIME_ZONE

HOOK = 'https://open.feishu.cn/open-apis/bot/v2/hook/synthetic-alerts-12345'
START = datetime(2026, 12, 10, 8, 0, tzinfo=TIME_ZONE).timestamp()
CONFIG = {'provider': 'openai', 'model': 'mock', 'mode': 'raw', 'redact': False}


def log(message, level='ERROR', location=42):
    return f'2026-12-10 07:55:00 sync.py[line:{location}] {level}: {message}\n'


def fake_model(_config, system, user, _timeout):
    if system.startswith(model_agents.IDENTIFY_SYSTEM):
        findings = []
        for ref, tag, message in re.findall(r'\[(B\d+)\].*?\]\s*(ERROR|WARNING|CRITICAL): ([^\n]+)', user):
            severity, kind = {'CRITICAL': ('严重', '明确错误'), 'ERROR': ('一般', '明确错误'),
                              'WARNING': ('提示', '普通提示')}[tag]
            if '待核对' in message:
                severity, kind = '待确认', '待确认线索'
            findings.append({'refs': [ref], 'summary': message, 'severity': severity, 'kind': kind})
        return json.dumps({'findings': findings})
    return json.dumps({'issues': [
        {'finding_id': item['id'], 'possible_cause': '待核对', 'next_step': '检查 192.0.2.3 的同步配置'}
        for item in json.loads(user.split('\n', 1)[1])
    ]})


class AlertTestSupport:
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.root = Path(resources.enter_context(tempfile.TemporaryDirectory()))
        self.log = self.root / 'demo.log'
        self.now = START
        resources.enter_context(patch.multiple(
            main, DB_PATH=self.root/'alerts.sqlite3', DATA_DIR=self.root, LOG_DIR=self.root, run_due_alerts=lambda: None))
        resources.enter_context(patch.object(model_agents, 'call_model', side_effect=fake_model))
        self.network = resources.enter_context(patch.object(feishu, 'build_opener')).return_value.open
        self.network.return_value = io.BytesIO(b'{"code":0}')
        self.restart()
        self.profile = main.create_feishu_profile(feishu_profiles.ProfileDraft(
            name='测试机器人', project='同步 Demo', group='模拟接收端', webhook=HOOK, signing_secret='synthetic-secret'))

    @staticmethod
    def restart():
        async def serve():
            async with main.lifespan(main.app):
                pass
        asyncio.run(serve())

    def configure(self, enabled=True, **overrides):
        fields = {'enabled': enabled, 'profile_id': self.profile['id'], 'profile_revision': self.profile['revision']}
        with patch.object(main.time, 'time', return_value=self.now):
            return main.save_alerts(alerts.AlertSettings(**{**fields, **overrides}))

    def inspect(self, *lines, scheduled=False):
        with self.log.open('a') as output:
            output.writelines(lines)
        if scheduled:
            with patch.object(main, 'task_settings', return_value=CONFIG), patch.object(main.time, 'time', return_value=self.now):
                main.save_inspection_schedule(main.ScheduleSettings(enabled=True, filename=self.log.name, mode='raw',
                                                                    run_time='08:30'))
                with main.connect() as db:
                    db.execute('UPDATE inspection_schedule SET next_run_at=?', (self.now,))
                main.run_due_inspection()
            return main.history()[0]
        job = main.new_job(self.log.name, incremental=True)
        with patch.object(main.time, 'time', return_value=self.now):
            main.inspect_file(job, self.log, CONFIG)
        return main.get_analysis(job)

    def tick(self, seconds=0):
        self.now += seconds
        if self.network.side_effect is None:
            self.network.return_value = io.BytesIO(b'{"code":0}')
        with patch.object(feishu.time, 'time', return_value=self.now):
            alerts.run(main.connect, self.root/'feishu_webhook.json', self.now)

    def sent_text(self):
        payload = json.loads(self.network.call_args.args[0].data)
        self.assertTrue(payload['sign'])
        return payload['content']['text']

    def recover(self, case):
        with patch.object(main.time, 'time', return_value=self.now):
            return main.recover_alert(case['id'], main.RecoveryRequest(occurrences=case['occurrences']))


class AlertTests(AlertTestSupport, unittest.TestCase):
    def test_merge_repeated_records_across_manual_and_scheduled_windows(self):
        self.assertFalse(main.get_alerts()['enabled'])
        self.configure()
        first = self.inspect(log('同步失败 request_id=first'), log('同步失败 request_id=first'))
        self.assertEqual(first['status'], 'completed', first['error'])
        self.tick(599)
        second = self.inspect(log('同步失败 request_id=second'), scheduled=True)
        self.assertEqual(second['trigger'], 'scheduled')
        self.assertEqual(second['status'], 'completed', second['error'])
        self.tick(3000)
        self.network.assert_not_called()
        case, = main.get_alerts()['cases']
        self.assertEqual((case['occurrences'], case['due_at']), (3, START+3600))
        self.restart()
        self.tick(1)
        self.assertIn('本窗口新增引用 3 条', self.sent_text())
        self.assertIn('证据原文行号：3\n引用 ERROR：1 条', self.sent_text())
        self.tick()
        self.assertEqual(self.network.call_count, 1)
        self.inspect(log('同步失败 request_id=third'))
        self.tick(3599)
        self.assertEqual(self.network.call_count, 1)
        self.tick(1)
        self.assertIn('本窗口新增引用 1 条', self.sent_text())
        self.assertEqual(self.network.call_count, 2)
        self.assertEqual(main.get_alerts()['cases'][0]['occurrences'], 4)

    def test_manual_preview_matches_auto_template_and_includes_all_alerts(self):
        self.configure()
        row = self.inspect(
            log('关键同步任务整体失败', 'CRITICAL'),
            *(log(f'同步失败 {n}', location=100+n) for n in range(4)),
            log('同一条同步失败记录', location=201),
            log('同一条同步失败记录', location=201),
            log('缓存即将到期', 'WARNING'),
            log('待核对输入条数', 'WARNING'),
        )
        self.assertEqual(row['status'], 'completed', row['error'])
        preview = main.preview_feishu(row['id'], feishu.PreviewRequest())
        messages = preview['messages']
        self.network.assert_not_called()
        self.assertEqual(len(messages), 7)
        self.assertTrue(messages[0].startswith('DataBot 严重告警'))
        self.assertIn('异常类型：明确错误\n证据原文行号：1\n引用 ERROR：0 条', messages[0])
        self.assertTrue(messages[-1].startswith('DataBot 每日提示摘要'))
        repeat, = [text for text in messages if '本窗口新增引用 2 条' in text]
        self.assertIn('异常类型：明确错误\n证据原文行号：6、7\n引用 ERROR：2 条', repeat)
        self.assertEqual(sum('本窗口新增引用 2 条' in text for text in messages), 1)
        self.assertFalse(any('待核对输入条数' in text for text in messages))
        with patch.object(feishu, 'deliver', return_value=('sent', None)) as network, patch.object(main.time, 'sleep'):
            receipt = main.send_feishu(row['id'], feishu.SendRequest(preview_id=preview['preview_id']))
        self.assertEqual(receipt['sent'], 7)
        self.assertEqual([call.args[1] for call in network.call_args_list], messages)
        self.assertEqual(main.get_alerts()['cases'], [])
        self.tick()
        self.assertEqual(self.sent_text(), messages[0])
        self.tick(3600)
        for _ in range(5):
            self.tick()
        delivered = [json.loads(call.args[0].data)['content']['text'] for call in self.network.call_args_list]
        self.assertCountEqual(delivered, messages)

    def test_error_count_deduplicates_stack_lines(self):
        self.configure()

        def model(config, system, user, timeout):
            if system.startswith(model_agents.IDENTIFY_SYSTEM):
                refs = re.findall(r'\[(B\d+)\]', user)
                return json.dumps({'findings': [{'refs': refs, 'summary': '任务失败',
                                                'severity': '一般', 'kind': '明确错误'}]})
            return fake_model(config, system, user, timeout)

        with patch.object(model_agents, 'call_model', side_effect=model):
            row = self.inspect(log('任务失败') + 'Traceback (most recent call last):\nValueError: 无效输入\n')
        message, = main.preview_feishu(row['id'], feishu.PreviewRequest())['messages']
        self.assertIn('证据原文行号：1、2、3\n引用 ERROR：1 条', message)
        self.tick(3600)
        self.assertEqual(self.sent_text(), message)

    def test_manual_preview_keeps_all_hints_when_auto_alerts_are_disabled(self):
        self.log.write_text(''.join(log(f'缓存偏低 {n}', 'WARNING', location=20+n) for n in range(9)))
        job = main.new_job(self.log.name)
        main.process(job, self.log, False, CONFIG)
        self.assertFalse(main.get_alerts()['enabled'])
        first, second = main.preview_feishu(job, feishu.PreviewRequest())['messages']
        self.assertIn('8 类提示', first)
        self.assertIn('1 类提示', second)
        for n in range(9):
            self.assertIn(f'缓存偏低 {n}', first + second)
        self.network.assert_not_called()

    def test_upgrade_recover_and_reopen(self):
        self.configure()
        message = '同步失败'

        def severe_failure():
            def model(config, system, user, timeout):
                if system.startswith(model_agents.IDENTIFY_SYSTEM):
                    refs = re.findall(r'\[(B\d+)\]', user)
                    return json.dumps({'findings': [{'refs': refs, 'summary': '关键同步任务整体失败',
                                                    'kind': '明确错误', 'severity': '严重'}]})
                return fake_model(config, system, user, timeout)

            with patch.object(model_agents, 'call_model', model):
                self.inspect(log(message, 'CRITICAL') + 'Traceback (most recent call last):\n'
                             'RuntimeError: 关键同步任务整体失败\n')

        self.inspect(log(message))
        self.tick()
        self.network.assert_not_called()
        case, = main.get_alerts()['cases']
        self.assertEqual(case['severity'], '一般')
        severe_failure()
        self.tick(2)
        updated, = main.get_alerts()['cases']
        self.assertEqual((updated['id'], updated['severity'], updated['occurrences']), (case['id'], '严重', 2))
        self.assertIn('告警升级', self.sent_text())
        with self.assertRaises(HTTPException):
            self.recover(case)
        self.recover(updated)
        self.tick(1)
        self.assertIn('已人工确认恢复', self.sent_text())
        with self.assertRaises(HTTPException):
            self.recover(updated)
        severe_failure()
        self.tick(1)
        self.assertIn('严重告警', self.sent_text())
        cases = main.get_alerts()['cases']
        self.assertEqual(len(cases), 2)
        self.assertNotEqual(cases[0]['id'], updated['id'])
        self.assertEqual(cases[1]['id'], updated['id'])

    def test_recovery_before_general_send_cancels_window(self):
        self.configure()
        self.inspect(log('导入失败'))
        self.tick()
        case, = main.get_alerts()['cases']
        self.recover(case)
        self.tick(3600)
        self.assertIn('此前无已送达的单独告警', self.sent_text())
        self.assertEqual(self.network.call_count, 1)
        self.assertEqual(main.get_alerts()['deliveries'][0]['kind'], 'recovery')

    def test_confirmed_export_failure_remains_eligible_when_impact_is_pending(self):
        self.configure()
        def model(config, system, user, timeout):
            if system == model_agents.IDENTIFY_SYSTEM + model_agents.ALERT_HINTS:
                refs = re.findall(r'\[(B\d+)\]', user)
                return json.dumps({'findings': [
                    {'refs': refs[:2], 'summary': '详情导出失败', 'kind': '明确错误', 'severity': '一般'},
                    {'refs': refs[2:], 'summary': '疑似缺失', 'kind': '待确认线索', 'severity': '一般'},
                ]})
            return fake_model(config, system, user, timeout)

        with patch.object(model_agents, 'call_model', side_effect=model):
            row = self.inspect(log("导出约束详情失败: No module named 'config.config'", 'WARNING'),
                               log('约束添加成功', 'INFO'),
                               log('可能没有完成', 'INFO'))
        with main.connect() as db:
            for finding in row['result']['agents']['recognition']['findings']:
                finding['review_status'] = '待确认'
            db.execute('UPDATE analyses SET result=? WHERE id=?', (json.dumps(row['result']), row['id']))
        self.tick()
        cases = main.get_alerts()['cases']
        self.assertEqual([case['evidence_id'] for case in cases], ['F1'])
        self.tick(3600)
        self.assertIn('详情导出失败', self.sent_text())
        self.assertIn('异常类型：明确错误\n证据原文行号：1、2\n引用 ERROR：0 条', self.sent_text())

    def test_digest_uses_beijing_time_and_only_new_supported_hints(self):
        self.configure()
        self.inspect(log('磁盘空间低于提醒阈值', 'WARNING'), log('待核对数据', 'WARNING'))
        self.tick(3599)
        self.network.assert_not_called()
        self.tick(1)
        self.assertIn('每日提示摘要', self.sent_text())
        self.assertIn('磁盘空间低于提醒阈值', self.sent_text())
        self.assertNotIn('待核对数据', self.sent_text())
        self.restart()
        self.tick(86400)
        self.assertEqual(self.network.call_count, 1)

    def test_definite_failure_retry_and_unknown_do_not_retry(self):
        self.configure()
        self.inspect(log('关键任务整体失败 token=synthetic-token <at user_id="all">测试</at>', 'CRITICAL'))
        self.network.side_effect = [io.BytesIO(b'{"code":19024}'), URLError('ambiguous')]
        self.tick()
        rejected, = main.get_alerts()['deliveries']
        self.assertEqual(rejected['status'], 'failed')
        self.assertIn('关键词', rejected['error'])
        self.assertNotIn('synthetic-token', self.sent_text())
        self.assertNotIn('192.0.2.3', self.sent_text())
        self.assertNotIn('<at ', self.sent_text())
        main.retry_alert_delivery(rejected['id'])
        self.tick(1)
        unknown, = main.get_alerts()['deliveries']
        self.assertEqual((unknown['status'], unknown['attempts']), ('unknown', 2))
        with self.assertRaises(HTTPException):
            main.retry_alert_delivery(unknown['id'])
        self.restart()
        self.tick(60)
        self.assertEqual(self.network.call_count, 2)
        self.assertNotIn(HOOK, json.dumps(main.get_alerts()))

    def test_truncated_feishu_response_is_unknown_without_restart(self):
        class TruncatedResponse(io.BytesIO):
            def read(self, *args):
                raise IncompleteRead(b'{"code":', 2)

        self.configure()
        self.inspect(log('关键任务整体失败', 'CRITICAL'))
        self.network.side_effect = [TruncatedResponse()]
        self.tick()
        delivery, = main.get_alerts()['deliveries']
        self.assertEqual((delivery['status'], delivery['attempts']), ('unknown', 1))
        self.assertIn('检查群消息', delivery['error'])
        with self.assertRaises(HTTPException) as retry:
            main.retry_alert_delivery(delivery['id'])
        self.assertEqual(retry.exception.status_code, 409)
        self.restart()
        self.tick(60)
        self.network.assert_called_once()

    def test_restart_during_feishu_send_marks_unknown_without_resending(self):
        self.configure()
        self.inspect(log('关键任务整体失败', 'CRITICAL'))
        self.network.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertEqual(main.get_alerts()['deliveries'][0]['status'], 'sending')
        self.restart()
        self.tick(60)
        delivery, = main.get_alerts()['deliveries']
        self.assertEqual((delivery['status'], delivery['attempts']), ('unknown', 1))
        self.assertIn('服务发送时重启', delivery['error'])
        self.network.assert_called_once()

    def test_profile_changes_do_not_retarget_pending_messages(self):
        self.configure()
        self.inspect(log('待合并的导入失败'))
        self.tick(1)
        original = self.profile
        edit = {key: original[key] for key in ('name', 'project', 'group', 'revision')}
        self.profile = main.update_feishu_profile(original['id'], feishu_profiles.ProfileEdit(
            **{**edit, 'group': '已另选群', 'webhook': HOOK + '-changed'}))
        self.tick(3600)
        self.assertTrue(main.get_alerts()['problem'])
        self.configure()
        self.tick(1)
        self.network.assert_not_called()
        self.profile = main.restore_feishu_profile(original['id'], feishu_profiles.Revision(revision=self.profile['revision']))
        self.configure()
        self.tick(1)
        self.assertIn('待合并的导入失败', self.sent_text())
        self.assertEqual(self.network.call_args.args[0].full_url, HOOK)

    def test_failed_partial_and_ordinary_analysis_leave_no_alert_input(self):
        self.inspect(log('已在开启前完成', 'CRITICAL'))
        self.configure()
        self.log.write_text(log('普通分析里的关键任务整体失败', 'CRITICAL'))
        job = main.new_job('ordinary.log')
        main.process(job, self.log, False, CONFIG)
        self.assertEqual(main.get_analysis(job)['status'], 'completed')
        for status in ('partial', 'failed'):
            job = main.new_job(self.log.name, incremental=True)
            main.finish_inspection(job, self.log.name, status, 1, '{}')
        with main.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM alert_inputs').fetchone()[0], 0)
        self.tick()
        self.assertEqual(main.get_alerts()['cases'], [])

    def test_same_location_can_hold_two_different_errors(self):
        self.configure()
        self.inspect(log('同步连接被拒绝'), log('同步配置缺少必要字段'))
        self.tick()
        self.assertEqual(len(main.get_alerts()['cases']), 2)

    def test_alert_link_selects_only_the_finding_evidence(self):
        self.configure()
        result = self.inspect(log('关键任务整体失败', 'CRITICAL'), log('另一项失败', location=43))
        self.tick()
        link = feishu.result_link(result['id'], 'F1')
        self.assertIn(link, self.sent_text())
        response = main.download_finding_evidence(result['id'], 'F1')
        with ZipFile(io.BytesIO(response.body)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(len(manifest['records']), 1)
            raw = archive.read(manifest['records'][0]['file']).decode()
            self.assertIn('关键任务整体失败', raw)
            self.assertNotIn('另一项失败', raw)
        with self.assertRaises(HTTPException):
            main.download_finding_evidence(result['id'], 'F999')

    def test_removing_queued_analysis_from_history_keeps_delivery_and_evidence(self):
        self.configure()
        row = self.inspect(log('导入文件失败'), log('仍待核对的数据', 'WARNING', location=43))
        job_id = row['id']
        ordinary = main.new_job('ordinary.log')
        main.update(ordinary, status='failed')
        result = main.delete_analyses(main.DeleteAnalysesRequest(ids=[job_id, ordinary]))
        self.assertEqual(result, {'deleted': 1, 'archived': 1})
        self.assertNotIn(job_id, {entry['id'] for entry in main.history()})
        with self.assertRaises(HTTPException) as deleted:
            main.get_analysis(ordinary)
        self.assertEqual(deleted.exception.status_code, 404)

        self.restart()
        self.tick(3599)
        self.network.assert_not_called()
        self.tick(1)
        self.tick()
        self.assertEqual(self.network.call_count, 1)
        self.assertIn(feishu.result_link(job_id, 'F1'), self.sent_text())
        self.assertTrue(main.get_analysis(job_id)['archived'])
        response = main.download_finding_evidence(job_id, 'F1')
        with ZipFile(io.BytesIO(response.body)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(len(manifest['records']), 1)
            self.assertIn('导入文件失败', archive.read(manifest['records'][0]['file']).decode())

    def test_old_sent_link_survives_when_case_has_moved_to_new_analysis(self):
        self.configure()
        old = self.inspect(log('关键导入整体失败', 'CRITICAL'))
        self.tick()
        self.assertIn(feishu.result_link(old['id'], 'F1'), self.sent_text())
        new = self.inspect(log('关键导入整体失败', 'CRITICAL'))
        self.tick(1)
        current, = main.get_alerts()['cases']
        self.assertEqual(current['analysis_id'], new['id'])
        self.assertEqual(self.network.call_count, 1)
        self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[old['id']])),
                         {'deleted': 0, 'archived': 1})
        self.assertTrue(main.get_analysis(old['id'])['archived'])
        self.assertGreater(len(main.download_finding_evidence(old['id'], 'F1').body), 0)

        self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[new['id']])),
                         {'deleted': 0, 'archived': 1})
        self.recover(current)
        self.tick()
        self.assertEqual(self.network.call_count, 2)
        self.assertIn(feishu.result_link(new['id'], 'F1'), self.sent_text())
        self.assertGreater(len(main.download_finding_evidence(new['id'], 'F1').body), 0)
