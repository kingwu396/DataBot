import io
import json
import unittest
from unittest.mock import patch

import alerts
import feishu
import main
import model_agents
import projects
from main import run_due_alerts
from test_alerts import AlertTestSupport, fake_model, log


class AlertNotificationTests(AlertTestSupport, unittest.TestCase):
    def test_severe_repeat_waits_for_configured_interval_and_survives_restart(self):
        self.assertEqual(main.get_alerts()['severe_repeat_minutes'], 60)
        self.configure(severe_repeat_minutes=30)
        entry = log('关键任务整体失败', 'CRITICAL')
        first = self.inspect(entry)
        self.tick()
        self.assertIn(feishu.result_link(first['id'], 'F1'), self.sent_text())
        self.assertTrue(self.sent_text().startswith('DataBot 严重告警\n'))

        self.tick(120)
        new = self.inspect(entry)
        self.tick()
        self.network.assert_called_once()
        self.restart()
        self.tick(30 * 60 - 121)
        self.network.assert_called_once()
        self.tick(1)
        self.assertEqual(self.network.call_count, 2)
        self.assertIn('DataBot 严重告警续报', self.sent_text())
        self.assertIn('累计引用 2 条', self.sent_text())
        self.assertIn('本间隔新增引用 1 条', self.sent_text())
        self.assertIn(feishu.result_link(new['id'], 'F1'), self.sent_text())
        self.assertEqual(main.get_alerts()['deliveries'][0]['kind'], 'severe_repeat')

        self.tick(30 * 60)
        self.assertEqual(self.network.call_count, 2)

    def test_recovery_cancels_queued_severe_repeat_and_reopen_sends_immediately(self):
        self.configure(severe_repeat_minutes=30)
        entry = log('关键任务整体失败', 'CRITICAL')
        self.inspect(entry)
        self.tick()
        self.tick(60)
        self.inspect(entry)
        self.tick()
        with patch.object(alerts, 'claim_delivery', return_value=None):
            self.tick(30 * 60 - 60)
        self.network.assert_called_once()
        view = main.get_alerts()
        case, = view['cases']
        repeat = view['deliveries'][0]
        self.assertEqual((repeat['kind'], repeat['status']), ('severe_repeat', 'pending'))

        self.recover(case)
        self.tick()
        self.assertEqual(self.network.call_count, 2)
        self.assertIn('已人工确认恢复', self.sent_text())
        cancelled = next(row for row in main.get_alerts()['deliveries'] if row['id'] == repeat['id'])
        self.assertEqual(cancelled['status'], 'cancelled')

        reopened = self.inspect(entry)
        self.tick()
        self.assertEqual(self.network.call_count, 3)
        self.assertTrue(self.sent_text().startswith('DataBot 严重告警\n'))
        self.assertIn(feishu.result_link(reopened['id'], 'F1'), self.sent_text())
        self.assertNotEqual(main.get_alerts()['cases'][0]['id'], case['id'])

    def test_automatic_hint_digest_sends_every_batch_and_retains_archived_links(self):
        self.configure()
        row = self.inspect(*(log(f'缓存提醒 {n}', 'WARNING', location=20 + n) for n in range(9)))
        self.assertEqual(row['status'], 'completed', row['error'])
        self.tick(3599)
        self.network.assert_not_called()
        self.tick(1)
        self.network.assert_called_once()
        first = self.sent_text()
        self.assertIn('8 类提示', first)
        self.assertEqual(main.delete_analyses(main.DeleteAnalysesRequest(ids=[row['id']])),
                         {'deleted': 0, 'archived': 1})

        self.restart()
        self.tick()
        self.assertEqual(self.network.call_count, 2)
        second = self.sent_text()
        self.assertIn('1 类提示', second)
        for n in range(9):
            self.assertEqual(sum(f'缓存提醒 {n}' in text for text in (first, second)), 1)
        cases = main.get_alerts()['cases']
        self.assertEqual(len(cases), 9)
        self.assertTrue(main.get_analysis(row['id'])['archived'])
        for case in cases:
            self.assertEqual(case['analysis_id'], row['id'])
            link = feishu.result_link(row['id'], case['evidence_id'])
            self.assertEqual(sum(link in text for text in (first, second)), 1)
            self.assertTrue(main.download_finding_evidence(row['id'], case['evidence_id']).body)
        self.tick(86400)
        self.assertEqual(self.network.call_count, 2)

    def send_manually_and_automatically(self, row):
        preview = main.preview_feishu(row['id'], feishu.PreviewRequest())
        message, = preview['messages']
        receipt = main.send_feishu(row['id'], feishu.SendRequest(preview_id=preview['preview_id']))
        self.assertEqual((receipt['status'], receipt['sent']), ('sent', 1))
        self.assertEqual(self.sent_text(), message)

        self.now += 3600
        self.network.return_value = io.BytesIO(b'{"code":0}')
        with patch.object(main.time, 'time', return_value=self.now):
            run_due_alerts()
        self.assertEqual(self.network.call_count, 2)
        self.assertEqual(self.sent_text(), message)
        return message

    def test_manual_and_auto_share_project_owner_and_verified_impact(self):
        self.configure()
        main.edit_project(projects.DEFAULT, projects.Details(name='同步 Demo', owner='小李'))

        def model(config, system, user, timeout):
            result = fake_model(config, system, user, timeout)
            if system == model_agents.ANALYZE_SYSTEM:
                report = json.loads(result)
                for issue in report['issues']:
                    issue.update(stage='数据同步', impact_quote='仅影响华东门店')
                return json.dumps(report)
            return result

        with patch.object(model_agents, 'call_model', side_effect=model):
            row = self.inspect(log('同步失败，仅影响华东门店'))
        message = self.send_manually_and_automatically(row)
        fields = ('负责人：小李', '疑似环节：数据同步', '影响依据：同步失败，仅影响华东门店',
                  '证据原文行号：1', '引用 ERROR：1 条', f'证据编号：{row["id"][:12]}/F1',
                  feishu.result_link(row['id'], 'F1'))
        for field in fields:
            self.assertIn(field, message)

    def test_manual_and_auto_use_pending_when_owner_stage_and_impact_are_missing(self):
        self.configure()
        row = self.inspect(log('同步失败'))
        message = self.send_manually_and_automatically(row)
        for field in ('负责人', '疑似环节', '影响依据'):
            self.assertIn(f'{field}：待确认', message)
        self.assertIn('证据原文行号：1', message)
        self.assertIn(feishu.result_link(row['id'], 'F1'), message)
