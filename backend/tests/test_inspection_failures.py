import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import main
import model_agents
from test_alerts import AlertTestSupport, CONFIG, START, fake_model, log


class InspectionFailureTests(AlertTestSupport, unittest.TestCase):
    def checkpoint(self, filename):
        with main.connect() as db:
            row = db.execute('SELECT state, active_job FROM inspection_checkpoints WHERE filename=?',
                             (filename,)).fetchone()
        self.assertIsNone(row['active_job'])
        return json.loads(row['state'])

    def run_due(self):
        with patch.object(main, 'task_settings', return_value=CONFIG), patch.object(main.time, 'time', return_value=self.now):
            main.run_due_inspection()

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

    def test_rotated_pending_file_notifies_and_does_not_block_matching_new_logs(self):
        for source, old_name, new_name in (
            ('date', '2026-12-09.log', '2026-12-10.log'),
            ('pattern', 'predict-old.log', 'predict-new.log'),
        ):
            with self.subTest(source=source):
                expected_deliveries = self.network.call_count + 1
                self.configure(enabled=False)
                self.log = self.root / old_name
                first = log('第一个范围已确认', 'INFO').encode()
                self.assertEqual(self.inspect(first.decode())['status'], 'completed')
                self.fail_model('模拟模型故障', log('这个范围还未确认', 'INFO'))
                retained = self.checkpoint(old_name)
                rotated = self.log.rename(self.log.with_suffix('.log.1'))
                new = self.root / new_name
                new.write_text(log('新文件开始', 'INFO'))
                self.configure()
                with patch.object(main, 'task_settings', return_value=CONFIG), patch.object(main.time, 'time', return_value=self.now):
                    main.save_inspection_schedule(main.ScheduleSettings(enabled=True, source_mode=source,
                        pattern='predict-*.log' if source == 'pattern' else '', frequency='interval', interval_minutes=5))
                main.initialize_workspace()
                self.now += 300
                self.run_due()

                failed, = [row for row in main.history() if row['filename'] == old_name and row['trigger'] == 'scheduled']
                self.assertEqual((failed['status'], failed['result']['failure_stage']), ('failed', 'source_unavailable'))
                scope = failed['result']['inspection']
                self.assertEqual((scope['first_line'], scope['last_line'], scope['start_byte']), (2, 2, len(first)))
                self.assertEqual(self.checkpoint(old_name), retained)
                completed, = [row for row in main.history() if row['filename'] == new_name]
                self.assertEqual(completed['status'], 'completed', completed['error'])
                self.assertEqual(self.checkpoint(new_name)['checkpoint']['offset'], new.stat().st_size)
                self.assert_notified(failed, '旧日志不可用', count=expected_deliveries)
                self.assertIn('未确认范围：原文第 2 行', self.sent_text())

                self.now += 300
                self.run_due()
                self.tick()
                self.assertEqual(self.network.call_count, expected_deliveries)
                self.assertEqual(self.checkpoint(old_name), retained)

                rotated.rename(self.log)
                self.now += 300
                self.run_due()
                retried = main.history()[0]
                self.assertEqual((retried['filename'], retried['status']), (old_name, 'completed'))
                self.assertTrue(retried['result']['inspection']['retry'])
                self.assertNotIn('pending', self.checkpoint(old_name))

                self.log.rename(rotated)
                self.now += 300
                self.run_due()
                self.tick()
                self.assertEqual(main.history()[0]['id'], retried['id'])
                self.assertEqual(self.network.call_count, expected_deliveries)

    def test_same_name_replacement_keeps_old_range_unconfirmed_and_inspects_new_file(self):
        self.assertEqual(self.inspect(log('旧文件已确认的首行', 'INFO'))['status'], 'completed')
        self.fail_model('模拟模型故障', log('旧文件待确认的下一行', 'INFO'))
        old = self.checkpoint(self.log.name)
        self.log.rename(self.log.with_suffix('.log.1'))
        new = log('同名新文件原文', 'INFO').encode()
        self.log.write_bytes(new)
        self.configure()

        self.inspect(scheduled=True)
        completed = main.get_analysis(main.get_inspection_schedule()['last_run']['job_id'])
        self.assertEqual(completed['status'], 'completed', completed['error'])
        self.assertEqual(completed['result']['inspection']['first_line'], 1)
        current = self.checkpoint(self.log.name)
        self.assertEqual(current['checkpoint']['offset'], len(new))
        self.assertEqual(current['unavailable_ranges'], [old['pending']])
        self.assertNotIn('pending', current)
        failed, = [row for row in main.history() if (row['result'] or {}).get('failure_stage') == 'source_unavailable']
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(failed['result']['inspection']['first_line'], 2)
        self.assert_notified(failed, '旧日志不可用')
        self.assertIn('未确认范围：原文第 2 行', self.sent_text())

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
