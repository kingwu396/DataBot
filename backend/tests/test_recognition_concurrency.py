import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import model_agents as agents



def advice(user):
    findings = json.loads(user.split('\n', 1)[1])
    return json.dumps({'issues': [{'finding_id': item['id'], 'possible_cause': '原因待确认', 'next_step': '先核对相关日志'} for item in findings]})


def mock_finding(user):
    ref, text = re.findall(r'\[(B\d+)\] ([^\n]*)', user)[0]
    return json.dumps({'findings': [{'summary': text, 'refs': [ref], 'kind': '明确错误', 'severity': '一般'}]})

class RecognitionConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'example.log'
        self.path.write_text('one000000\ntwo000000\ntri000000\nfou000000\n')
        self.config = {'provider': 'openai', 'model': 'example', 'redact': False}
        self.progress = []

    def run_with(self, model):
        with patch.object(agents, 'CHUNK_BYTES', 10), patch.object(agents, 'call_model', side_effect=model):
            return agents.run_agents(self.path, self.config, lambda stage, data: self.progress.append((stage, data.copy())), time.monotonic())

    def test_parallel_results_keep_file_order_and_line_numbers(self):
        second_started = threading.Event()
        def model(config, system, user, timeout):
            if system != agents.IDENTIFY_SYSTEM:
                return advice(user)
            if 'one000000' in user:
                self.assertTrue(second_started.wait(2), '第二个请求没有并发启动')
            if 'two000000' in user:
                second_started.set()
            return mock_finding(user)
        result = self.run_with(model)['recognition']
        self.assertTrue(result['complete'])
        self.assertEqual(result['processed_bytes'], self.path.stat().st_size)
        self.assertEqual([item['line'] for item in result['findings']], [1, 2, 3, 4])
        self.assertEqual([item['summary'] for item in result['findings']], ['one000000', 'two000000', 'tri000000', 'fou000000'])

    def test_failed_middle_chunk_keeps_later_results_and_retries_twice(self):
        attempts = []
        def model(config, system, user, timeout):
            if system != agents.IDENTIFY_SYSTEM:
                return advice(user)
            if 'two000000' in user:
                attempts.append(1)
                raise RuntimeError('模拟失败')
            return mock_finding(user)
        result = self.run_with(model)['recognition']
        self.assertFalse(result['complete'])
        self.assertEqual(len(attempts), 3)
        self.assertEqual(result['processed_bytes'], 30)
        self.assertEqual([item['summary'] for item in result['findings']], ['one000000', 'tri000000', 'fou000000'])
        self.assertEqual(result['segments'][1]['status'], 'failed')
        self.assertEqual(result['segments'][1]['attempts'], 3)
        self.assertIn('模拟失败', result['segments'][1]['error'])

    def test_local_model_stays_sequential(self):
        self.config['provider'] = 'ollama'
        lock = threading.Lock()
        active = 0
        max_active = 0
        def model(config, system, user, timeout):
            nonlocal active, max_active
            if system != agents.IDENTIFY_SYSTEM:
                return advice(user)
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(.01)
            with lock:
                active -= 1
            return '{"findings": []}'
        self.assertTrue(self.run_with(model)['recognition']['complete'])
        self.assertEqual(max_active, 1)

    def test_first_chunk_failure_does_not_claim_success(self):
        def model(config, system, user, timeout):
            if system == agents.IDENTIFY_SYSTEM and 'one000000' in user:
                raise RuntimeError('首段失败')
            return '{"findings": []}' if system == agents.IDENTIFY_SYSTEM else advice(user)
        result = self.run_with(model)['recognition']
        self.assertFalse(result['complete'])
        self.assertEqual(result['processed_bytes'], 30)
        self.assertEqual(result['segments'][0]['status'], 'failed')
        self.assertEqual(result['segments'][0]['attempts'], 3)

    def test_second_retry_can_recover(self):
        attempts = []
        def model(config, system, user, timeout):
            if system != agents.IDENTIFY_SYSTEM:
                return advice(user)
            if 'one000000' in user:
                attempts.append(1)
                if len(attempts) < 3:
                    raise RuntimeError('暂时不可用')
            return '{"findings": []}'
        result = self.run_with(model)['recognition']
        self.assertTrue(result['complete'])
        self.assertEqual(result['segments'][0]['attempts'], 3)

    def test_remote_concurrent_requests_use_redaction(self):
        self.path.write_text('token=123456\ntoken=789012\n')
        self.config['redact'] = True
        requests = []
        def model(config, system, user, timeout):
            if system == agents.IDENTIFY_SYSTEM:
                requests.append(user)
                return '{"findings": []}'
            return advice(user)
        with patch.object(agents, 'CHUNK_BYTES', 13), patch.object(agents, 'call_model', side_effect=model):
            result = agents.run_agents(self.path, self.config, lambda *_: None, time.monotonic())
        self.assertTrue(result['recognition']['complete'])
        self.assertEqual(len(requests), 2)
        self.assertTrue(all('[已脱敏]' in request for request in requests))
        self.assertFalse(any('123456' in request or '789012' in request for request in requests))


if __name__ == '__main__':
    unittest.main()
