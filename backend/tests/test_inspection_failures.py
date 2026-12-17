import unittest
from unittest.mock import patch

from fastapi import HTTPException

import main
import model_agents
from test_alerts import AlertTestSupport, CONFIG, START, fake_model, log


class InspectionFailureTests(AlertTestSupport, unittest.TestCase):
    def assert_notified(self, row, reason, count=1):
        self.tick()
        self.assertEqual(self.network.call_count, count)
        message = self.sent_text()
        for value in ('DataBot 巡检失败', row['filename'], reason, f'analysis={row["id"]}'):
            self.assertIn(value, message)
        alerts = main.get_alerts()
        self.assertEqual(alerts['cases'], [])
        self.assertEqual(len(alerts['deliveries']), count)
        self.assertTrue(all(row['kind'] == 'inspection_failure' for row in alerts['deliveries']))

    def fail_model(self, message, *lines):
        with patch.object(model_agents, 'call_model', side_effect=model_agents.ModelError(message, False)):
            result = self.inspect(*lines)
        self.assertEqual(result['status'], 'failed', result['error'])
        return result

    def test_model_failure_repeats_at_four_hours_and_success_releases_the_window(self):
        self.configure()
        first = self.fail_model('模拟访问失败', log('正常记录', 'INFO'))
        self.assertEqual(first['trigger'], 'manual')
        self.assert_notified(first, '模型调用')

        self.now = START + 3600
        self.fail_model('模型失败的返回文字变化')
        self.tick()
        self.network.assert_called_once()
        self.restart()

        self.now = START + 4 * 3600 - 1
        self.fail_model('仍未恢复')
        self.tick()
        self.network.assert_called_once()
        self.now += 1
        repeated = self.fail_model('仍未恢复')
        self.assert_notified(repeated, '模型调用', count=2)

        self.now += 1
        self.assertEqual(self.inspect()['status'], 'completed')
        self.now += 1
        after_recovery = self.fail_model('再次失败', log('新增记录', 'INFO'))
        self.assert_notified(after_recovery, '模型调用', count=3)

    def test_each_file_has_its_own_failure_window(self):
        self.configure()
        first = self.fail_model('模拟模型失败', log('首份日志', 'INFO'))
        self.assert_notified(first, '模型调用')

        self.log = self.log.with_name('other.log')
        new_file = self.fail_model('模拟模型失败', log('第二份日志', 'INFO'))
        self.assert_notified(new_file, '模型调用', count=2)

    def test_scheduled_configuration_and_read_failures_have_separate_notifications(self):
        self.configure()
        self.log.write_text(log('等候巡检', 'INFO'))
        settings = main.ScheduleSettings(enabled=True, filename=self.log.name,
                                         frequency='interval', interval_minutes=5)
        with (
            patch.object(main, 'task_settings', return_value=CONFIG),
            patch.object(main.time, 'time', return_value=self.now),
        ):
            main.save_inspection_schedule(settings)

        self.now += 300
        with (
            patch.object(main, 'task_settings', side_effect=HTTPException(400, '请配置模型')),
            patch.object(main.time, 'time', return_value=self.now),
        ):
            main.run_due_inspection()
        configuration, = main.history()
        self.assertEqual((configuration['trigger'], configuration['status']), ('scheduled', 'failed'))
        self.assert_notified(configuration, '巡检配置')

        self.log.unlink()
        self.now += 300
        with (
            patch.object(main, 'task_settings', return_value=CONFIG),
            patch.object(main.time, 'time', return_value=self.now),
        ):
            main.run_due_inspection()
        missing_file = main.history()[0]
        self.assertEqual((missing_file['trigger'], missing_file['status']), ('scheduled', 'failed'))
        self.assert_notified(missing_file, '日志读取', count=2)

    def test_snapshot_deadline_reports_timeout(self):
        self.configure()
        with patch.object(main, 'TOTAL_SECONDS', 0):
            row = self.inspect(log('等候巡检', 'INFO'))
        self.assertEqual(row['status'], 'failed', row['error'])
        self.assert_notified(row, '达到时限')

    def test_evidence_write_failure_reports_archive_error(self):
        self.configure()
        with patch('evidence_backup.os.replace', side_effect=PermissionError):
            row = self.inspect(log('同步失败'))
        self.assertEqual(row['status'], 'failed', row['error'])
        self.assert_notified(row, '证据归档')

    def test_partial_result_reports_failure_without_creating_business_alerts(self):
        self.configure()

        def recognize(config, system, user, timeout):
            if '失败片段' in user:
                raise model_agents.ModelError('模拟片段暂时无法识别', True)
            return fake_model(config, system, user, timeout)

        with patch.multiple(model_agents, call_model=recognize, CHUNK_BYTES=1, MAX_RETRIES=0):
            row = self.inspect(log('识别成功的片段', 'INFO'), log('失败片段', 'INFO'))
        self.assertEqual(row['status'], 'partial', row['error'])
        self.assert_notified(row, '部分完成')

    def test_disabled_alerts_cancellation_and_ordinary_analysis_do_not_notify(self):
        self.fail_model('发送未开启', log('一次巡检', 'INFO'))
        self.tick()
        self.network.assert_not_called()

        self.configure()
        job = main.new_job(self.log.name, incremental=True)
        self.assertEqual(main.stop_analysis(job)['status'], 'stopping')
        main.inspect_file(job, self.log, CONFIG)
        self.assertEqual(main.get_analysis(job)['status'], 'cancelled')

        job = main.new_job(self.log.name)
        with patch.object(model_agents, 'call_model', side_effect=model_agents.ModelError('普通分析失败', False)):
            main.process(job, self.log, False, CONFIG)
        self.assertEqual(main.get_analysis(job)['status'], 'failed')
        self.tick()
        self.assertEqual(main.get_alerts()['deliveries'], [])
        self.network.assert_not_called()
