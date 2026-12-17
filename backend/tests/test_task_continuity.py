import unittest
from unittest.mock import patch

import model_agents
from test_alerts import AlertTestSupport


def log(minute, message, level='INFO', *, day=10, emitter='sync.py'):
    return f'2026-12-{day:02d} 07:{minute:02d}:00 {emitter}[line:42] {level}: {message}\n'


class TaskContinuityTests(AlertTestSupport, unittest.TestCase):
    def assert_no_links(self, row):
        self.assertEqual(row['status'], 'completed', row['error'])
        self.assertEqual(row['result'].get('task_continuity', {}).get('links', []), [])

    def test_continuity_between_confirmed_adjacent_windows_includes_original_coordinates(self):
        started = ('批次 east 开始同步', 'INFO', 'start')
        failed = ('批次 east 同步失败', 'ERROR', 'failed')
        completed = ('批次 east 已完成同步', 'INFO', 'complete')
        retried = ('批次 east 同步重试成功', 'INFO', 'retry_success')
        scenarios = [(started, completed, '开始后完成'), (started, failed, '开始后失败'),
                     (failed, retried, '失败后有完成记录'), (failed, failed, '失败后再次报错')]
        for index, (first, second, expected_relation) in enumerate(scenarios):
            with self.subTest(relation=expected_relation):
                self.log = self.root / f'window-{index}.log'
                self.assert_no_links(self.inspect(log(0, '心跳正常'), log(1, first[0], first[1])))
                self.restart()
                row = self.inspect(log(2, second[0], second[1]))
                self.assertEqual(row['status'], 'completed', row['error'])
                self.assertEqual(row['result']['inspection']['first_line'], 3)
                link, = row['result']['task_continuity']['links']
                self.assertEqual((link['operation'], link['relation']), ('同步', expected_relation))
                for side, original_line, minute, event in (('previous', 2, 1, first), ('current', 3, 2, second)):
                    record = link[side]
                    self.assertEqual((record['filename'], record['original_line'], record['state']),
                                     (self.log.name, original_line, event[2]))
                    self.assertEqual(record['time'], f'2026-12-10 07:{minute:02d}:00')
                    self.assertIn(event[0], record['text'])

    def test_continuity_rejects_different_batch_stage_emitter_and_out_of_order_time(self):
        unrelated = [log(3, '批次 west 同步失败', 'ERROR'),
                     log(3, '批次 east 预测失败', 'ERROR'),
                     log(3, '批次 east 同步失败', 'ERROR', emitter='another.py'),
                     log(1, '批次 east 同步失败', 'ERROR'),
                     log(2, '批次 east 同步失败', 'ERROR'),
                     log(3, '批次 east 同步失败', 'ERROR', day=13)]
        for index, current in enumerate(unrelated):
            with self.subTest(current=current):
                self.log = self.root / f'unrelated-{index}.log'
                self.assert_no_links(self.inspect(log(2, '批次 east 开始同步')))
                self.assert_no_links(self.inspect(current))

    def test_file_replacement_cannot_reuse_prior_window(self):
        self.assert_no_links(self.inspect(log(1, '批次 east 开始同步')))
        replacement = self.root / 'replacement.log'
        replacement.write_text(log(3, '批次 east 同步失败', 'ERROR'))
        replacement.replace(self.log)

        row = self.inspect()
        self.assert_no_links(row)
        self.assertEqual(row['result']['inspection']['first_line'], 1)
        self.assertIn('替换', row['result']['inspection']['reset_reason'])

    def test_new_start_prevents_matching_a_finished_event_to_previous_failure(self):
        self.assert_no_links(self.inspect(log(1, '批次 east 同步失败', 'ERROR')))
        self.assert_no_links(self.inspect(log(2, '批次 east 开始同步'), log(3, '批次 east 已完成同步')))
        self.assert_no_links(self.inspect(log(4, '批次 east 已完成同步')))

    def test_failed_window_leaves_prior_state_available_for_successful_retry(self):
        self.assert_no_links(self.inspect(log(1, '批次 east 开始同步')))
        with patch.object(model_agents, 'call_model', side_effect=model_agents.ModelError('模拟模型故障', False)):
            failed = self.inspect(log(2, '批次 east 同步失败', 'ERROR'))
        self.assertEqual(failed['status'], 'failed', failed['error'])

        self.restart()
        recovered = self.inspect()
        self.assertEqual(recovered['status'], 'completed', recovered['error'])
        self.assertTrue(recovered['result']['inspection']['retry'])
        link, = recovered['result']['task_continuity']['links']
        self.assertEqual(link['relation'], '开始后失败')
        self.assertEqual((link['previous']['original_line'], link['current']['original_line']), (1, 2))

        closed = self.inspect(log(3, '批次 east 已完成同步'))
        link, = closed['result']['task_continuity']['links']
        self.assertEqual(link['relation'], '失败后有完成记录')
        self.assertEqual((link['previous']['original_line'], link['current']['original_line']), (2, 3))
        self.assert_no_links(self.inspect(log(4, '批次 east 同步失败', 'ERROR')))

    def test_delayed_records_do_not_replace_the_latest_task_state(self):
        for index, delayed in enumerate(('批次 east 已完成同步', '批次 east 同步失败', '批次 east 开始同步')):
            with self.subTest(delayed=delayed):
                self.log = self.root / f'all-delayed-{index}.log'
                self.assert_no_links(self.inspect(log(3, '批次 east 开始同步')))
                self.assert_no_links(self.inspect(log(2, delayed, 'ERROR' if '失败' in delayed else 'INFO')))
                closed = self.inspect(log(4, '批次 east 已完成同步'))
                link, = closed['result']['task_continuity']['links']
                self.assertEqual((link['relation'], link['previous']['original_line']), ('开始后完成', 1))
                self.assert_no_links(self.inspect(log(3, '批次 east 同步失败', 'ERROR')))
                self.assert_no_links(self.inspect(log(5, '批次 east 已完成同步')))
