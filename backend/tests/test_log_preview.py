import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from log_preview import build_preview


class LogPreviewTests(unittest.TestCase):
    def test_repetitions_preserve_positions_and_business_failures_stay_visible(self):
        records = [
            '2026-12-02 10:01:00 app.py[line:17] INFO: 已处理 3 条\n',
            '2026-12-02 10:01:01 app.py[line:17] INFO: 已处理 7 条\n',
            '2026-12-02 10:01:02 app.py[line:18] INFO: 已处理 3 条\n',
            '2026-12-02 10:01:03 app.py[line:19] INFO: 同步失败 2 条\n',
            '2026-12-02 10:01:04 app.py[line:20] INFO: 同步成功 2 条\n',
            '2026-12-02 10:01:05 app.py[line:21] ERROR: 处理异常\n  Traceback continuation\n',
            '2026-12-02 10:11:00 app.py[line:17] INFO: 已处理 3 条\n',
        ]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'input.log'
            raw = ''.join(records).encode()
            source.write_bytes(raw)
            output = root / 'preview'
            summary = build_preview(source, output)
            self.assertEqual(summary['scanned_bytes'], len(raw))
            self.assertEqual(summary['records'], 7)
            self.assertEqual(summary['windows'], 2)
            self.assertEqual(summary['error_records'], 1)
            self.assertEqual(summary['groups'], 6)
            rows = [json.loads(line) for line in (output / 'model_preview.jsonl').read_text().splitlines()]
            group = next(row for row in rows if row.get('count') == 2)
            self.assertEqual(group['numeric_ranges'][0]['min'], 3)
            self.assertEqual(group['numeric_ranges'][0]['max'], 7)
            self.assertEqual(group['numeric_ranges'][0]['max_line'], 2)
            self.assertTrue(any('同步失败' in row.get('sample', '') for row in rows))
            self.assertTrue(any('同步成功' in row.get('sample', '') for row in rows))
            self.assertTrue(any('Traceback continuation' in row.get('sample', '') for row in rows))
            with sqlite3.connect(output / 'original_positions.sqlite3') as db:
                positions = db.execute('SELECT start_byte, end_byte FROM positions ORDER BY line').fetchall()
            self.assertEqual([raw[start:end].decode() for start, end in positions], records)

    def test_long_multibyte_record_can_be_reassembled_from_preview(self):
        content = 'app.py[line:7] ERROR: ' + '长记录"\\' * 80 + '\nTraceback follows'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'input.log'
            source.write_text('2026-12-02 10:01:00 ' + content, encoding='utf-8')
            output = root / 'preview'
            summary = build_preview(source, output, batch_bytes=256)
            lines = (output / 'model_preview.jsonl').read_bytes().splitlines(keepends=True)
            self.assertTrue(all(len(line) <= 256 for line in lines))
            pieces = [row for row in map(json.loads, lines) if 'sample_offset' in row]
            self.assertEqual(summary['split_long_records'], 1)
            self.assertEqual(''.join(piece['sample'] for piece in pieces), content)
            self.assertEqual({piece['id'] for piece in pieces}, {1})
