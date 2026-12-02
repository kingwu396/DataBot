import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
import model_agents as agents



def advice(user):
    findings = json.loads(user.split('\n', 1)[1])
    return json.dumps({'issues': [{'finding_id': item['id'], 'possible_cause': '原因待确认', 'next_step': '先核对相关日志'} for item in findings]})


def mock_finding(user):
    ref, text = re.findall(r'\[(B\d+)\] ([^\n]*)', user)[0]
    return json.dumps({'findings': [{'summary': text, 'refs': [ref], 'kind': '明确错误', 'severity': '一般'}]})

class RestartSegmentTests(unittest.TestCase):
    def test_process_saves_successful_segments_around_failure(self):
        with tempfile.TemporaryDirectory() as directory, patch.multiple(main, DATA_DIR=Path(directory), DB_PATH=Path(directory) / 'data.sqlite3'):
            path = Path(directory) / 'test.log'
            path.write_text('one000000\ntwo000000\ntri000000\n')
            with main.connect() as db:
                db.execute('CREATE TABLE analyses (id TEXT PRIMARY KEY, filename TEXT, status TEXT, created_at TEXT, elapsed REAL, result TEXT, error TEXT)')
                db.execute('INSERT INTO analyses (id, filename, status, created_at) VALUES (?, ?, ?, ?)', ('task', 'test.log', 'pending', 'now'))

            def model(config, system, user, timeout):
                if system != agents.IDENTIFY_SYSTEM:
                    return advice(user)
                if 'two000000' in user:
                    raise RuntimeError('模拟故障')
                return mock_finding(user)

            with patch.object(agents, 'CHUNK_BYTES', 10), patch.object(agents, 'call_model', side_effect=model):
                main.process('task', path, False, {'provider': 'openai', 'model': 'mock', 'redact': False})
            with main.connect() as db:
                row = db.execute('SELECT * FROM analyses WHERE id=?', ('task',)).fetchone()
            recognition = json.loads(row['result'])['agents']['recognition']
            self.assertEqual(row['status'], 'partial')
            self.assertEqual([s['status'] for s in recognition['segments']], ['completed', 'failed', 'completed'])
            self.assertEqual(recognition['processed_bytes'], 20)
            self.assertEqual([f['summary'] for f in recognition['findings']], ['one000000', 'tri000000'])

    def test_restart_preserves_completed_and_marks_inflight_interrupted(self):
        with tempfile.TemporaryDirectory() as directory, patch.multiple(main, DATA_DIR=Path(directory), DB_PATH=Path(directory) / 'data.sqlite3'):
            with main.connect() as db:
                db.execute('CREATE TABLE analyses (id TEXT PRIMARY KEY, filename TEXT, status TEXT, created_at TEXT, elapsed REAL, result TEXT, error TEXT)')
                progress = {'segments': [
                    {'number': 1, 'status': 'completed', 'findings': [{'summary': '已保留'}]},
                    {'number': 2, 'status': 'running', 'findings': []},
                ], 'processed_bytes': 10, 'total_bytes': 30, 'unprocessed_from': 20}
                db.execute('INSERT INTO analyses VALUES (?,?,?,?,?,?,?)', ('task', 'test.log', 'recognizing', 'now', 1, json.dumps({'recognition_progress': progress}), None))
            async def restart():
                async with main.lifespan(main.app):
                    pass
            asyncio.run(restart())
            with main.connect() as db:
                row = db.execute('SELECT * FROM analyses WHERE id=?', ('task',)).fetchone()
            progress = json.loads(row['result'])['recognition_progress']
            self.assertEqual(row['status'], 'failed')
            self.assertEqual(progress['segments'][0]['findings'][0]['summary'], '已保留')
            self.assertEqual(progress['segments'][1]['status'], 'interrupted')
            self.assertEqual(progress['unprocessed_from'], 20)


if __name__ == '__main__':
    unittest.main()
