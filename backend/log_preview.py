"""Offline experiment for grouping log records and estimating model input size."""

import argparse
import json
import math
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

from evidence import ERROR_LEVELS, LEVEL
from log_quality import PricingContext, balance_fact, count_fact, task_key

TIMESTAMP = re.compile(rb'^\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d+)?')
NUMERIC = re.compile(rb'(?<![A-Za-z0-9_])[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?![A-Za-z0-9_])')
IDENTIFIER = re.compile(
    rb'(?<![A-Za-z0-9])(?:[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}(?:[\da-f]{8})?'
    rb'|bDoA[A-Za-z0-9+/]{12}(?:={1,2})?|[A-Za-z0-9/+-]{16,}={1,2})(?![A-Za-z0-9])',
    re.I,
)
FAILURE = re.compile(r'失败|未完成|未执行|不匹配|异常|超时|中断|丢失|拒绝|回滚|fail(?:ed|ure)?\b|exception\b|timeout\b|abort(?:ed)?\b|rollback\b', re.I)
MAX_NUMERIC_FIELDS = 8
MESSAGE_HEADER = re.compile(rb'^.*?\]\s*(?:INFO|DEBUG)\s*:\s*', re.I)


@dataclass
class Group:
    identifier: int
    window: str
    level: str
    template: str
    first_line: int
    sample: str
    count: int = 0
    last_line: int = 0
    ranges: list = field(default_factory=list)
    task: str | None = None
    task_line: int | None = None
    task_start: int | None = None
    task_finish: int | None = None
    details: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    mismatch_count: int = 0
    mismatch_sample: tuple | None = None
    last_sample: str | None = None

    def add(self, line, values):
        self.count += 1
        self.last_line = line
        for index, value in enumerate(values):
            if index == len(self.ranges):
                self.ranges.append([value, value, line, line])
                continue
            bounds = self.ranges[index]
            if value < bounds[0]:
                bounds[0], bounds[2] = value, line
            if value > bounds[1]:
                bounds[1], bounds[3] = value, line

    def model_row(self):
        row = {'id': self.identifier, 'window': self.window, 'level': self.level,
               'count': self.count, 'lines': [self.first_line, self.last_line], 'sample': self.sample}
        if self.ranges and self.count > 1:
            row['numeric_ranges'] = [
                {'slot': index, 'min': lo, 'max': hi, 'min_line': lo_line, 'max_line': hi_line}
                for index, (lo, hi, lo_line, hi_line) in enumerate(self.ranges, 1) if lo != hi
            ]
            if row['numeric_ranges']:
                row['template'] = self.template
        if self.task:
            row.update(task=self.task, task_line=self.task_line)
        if self.task_finish is not None:
            row.update(task_start=self.task_start, task_finish=self.task_finish)
        complete_counts = {name: values for name, values in self.counts.items()
                           if values['zero'] + values['positive'] == self.count}
        if complete_counts:
            row['count_stats'] = complete_counts
        if self.mismatch_count:
            row['balance_mismatches'] = self.mismatch_count
        return row

    def detail_rows(self):
        samples = {line: sample for line, sample in self.details}
        if self.mismatch_sample:
            line, sample = self.mismatch_sample
            samples[line] = sample
        if self.last_sample is not None and self.last_sample != self.sample:
            samples[self.last_line] = self.last_sample
        for line, sample in sorted(samples.items()):
            if line != self.first_line:
                yield {'id': self.identifier, 'detail_line': line, 'sample': sample}


def records(source):
    """Yield original records with their starting line and half-open byte range."""
    start_line = 1
    start_byte = end_byte = 0
    stamp = None
    buffer = bytearray()
    for line_number, line in enumerate(source, 1):
        next_stamp = TIMESTAMP.match(line)
        if next_stamp:
            if buffer:
                yield start_line, start_byte, end_byte, stamp, buffer
            start_line, start_byte, stamp = line_number, end_byte, next_stamp.group()
            buffer = bytearray()
        buffer.extend(line)
        end_byte += len(line)
    if buffer:
        yield start_line, start_byte, end_byte, stamp, buffer


def as_text(value):
    return value.decode('utf-8', errors='replace')


def prepare_record(stamp, raw, window_minutes):
    body = bytes(raw[len(stamp):]).strip(b' \t\r\n') if stamp else bytes(raw).rstrip(b'\r\n')
    level = LEVEL.search(as_text(body[:400])) if stamp else None
    level = level[1].upper() if level else 'UNKNOWN'
    if stamp:
        minute = int(stamp[14:16])
        window = f'{as_text(stamp[:14])}{minute // window_minutes * window_minutes:02d}'
    else:
        window = '未解析时间'
    text = as_text(body)
    # Keep the exact wording and stack for status failures, explicit errors,
    # warnings and multiline records. Regular numeric messages retain extrema.
    if level not in {'INFO', 'DEBUG'} or b'\n' in body or FAILURE.search(text):
        return (window, level, text), text, []
    values = []

    def mark_number(match):
        if len(values) >= MAX_NUMERIC_FIELDS:
            return match.group()
        value = float(match.group())
        if not math.isfinite(value):
            return match.group()
        values.append(value)
        return f'<n{len(values)}>'.encode('ascii')

    # Keep the exact emitting file and source line in the grouping key.
    header = MESSAGE_HEADER.match(body)
    if not header:
        return (window, level, text), text, []
    message = IDENTIFIER.sub(b'<id>', body[header.end():])

    def preserve_category(match):
        if (message[match.end():].startswith('级品'.encode())
                or message[:match.start()].rstrip().endswith('进程'.encode())):
            return match.group()
        return mark_number(match)

    template = NUMERIC.sub(preserve_category, message)
    return (window, level, as_text(header.group() + template)), text, values


def encode_row(row):
    return (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')


def split_sample(row, batch_bytes):
    """Keep all of an oversized sample in ordered pieces with the same group ID."""
    metadata = {key: value for key, value in row.items() if key != 'sample'}
    yield encode_row({**metadata, 'sample_split': True})
    sample = row['sample']
    offset = 0
    while offset < len(sample):
        part = {'id': row['id'], 'sample_offset': offset}
        if 'detail_line' in row:
            part['detail_line'] = row['detail_line']
        lo, hi = 1, min(len(sample) - offset, batch_bytes)
        best = None
        while lo <= hi:
            length = (lo + hi) // 2
            encoded = encode_row({**part, 'sample': sample[offset:offset + length]})
            if len(encoded) <= batch_bytes:
                best = length, encoded
                lo = length + 1
            else:
                hi = length - 1
        if best is None:
            raise ValueError('分片字节数太小，无法保留长记录的原文')
        length, encoded = best
        yield encoded
        offset += length


def write_payload(path, groups, levels_by_window, batch_bytes, transform, deadline, numeric_source_safe):
    total_bytes = batches = split_rows = batch_used = 0
    rows = ({'window': window, 'level_counts': levels} for window, levels in levels_by_window.items())
    group_rows = chain.from_iterable(chain((group.model_row(),), group.detail_rows()) for group in groups.values())
    with path.open('wb') as destination:
        for row in chain(rows, group_rows):
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError('达到任务时间限制，摘要生成未完成')
            if row.get('numeric_ranges') and numeric_source_safe is not None:
                row['numeric_ranges'] = [bounds for bounds in row['numeric_ranges']
                                         if numeric_source_safe(bounds['min_line'])
                                         and numeric_source_safe(bounds['max_line'])]
                if not row['numeric_ranges']:
                    del row['numeric_ranges'], row['template']
            for field in ('sample', 'template'):
                if field in row:
                    row[field] = transform(row[field]) if transform else row[field]
            encoded = encode_row(row)
            parts = (encoded,)
            if len(encoded) > batch_bytes:
                if 'sample' not in row:
                    raise ValueError('分片字节数太小，无法保留窗口统计')
                split_rows += 1
                parts = split_sample(row, batch_bytes)
            for part in parts:
                if len(part) > batch_bytes:
                    raise ValueError('分片字节数太小，无法保留记录元数据')
                destination.write(part)
                total_bytes += len(part)
                if batch_used + len(part) > batch_bytes:
                    batches += 1
                    batch_used = 0
                batch_used += len(part)
    return total_bytes, batches + bool(batch_used), split_rows


def source_identity(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def build_preview(path, output_dir, *, window_minutes=10, batch_bytes=48_000, transform=None, deadline=None, retain_details=False):
    if window_minutes < 1 or window_minutes > 60 or 60 % window_minutes or batch_bytes < 1:
        raise ValueError('窗口分钟数须为 60 的正除数，分片字节数须为正数')
    started = time.monotonic()
    before = source_identity(path)
    output_dir.mkdir()
    groups = {}
    levels_by_window = {}
    positions = []
    tasks = []
    task_aliases = {}
    pricing = PricingContext()
    scanned_bytes = record_count = 0
    with sqlite3.connect(output_dir / 'original_positions.sqlite3') as db, path.open('rb') as source:
        db.execute('CREATE TABLE positions (line INTEGER PRIMARY KEY, group_id INTEGER, start_byte INTEGER, end_byte INTEGER)')
        if retain_details:
            db.execute('CREATE TABLE task_positions (task TEXT, line INTEGER PRIMARY KEY)')
        for line, begin, end, stamp, raw in records(source):
            key, sample, values = prepare_record(stamp, raw, window_minutes)
            task, task_line, task_start = pricing.read(sample, line) if retain_details else (None, None, None)
            task_id = task_key(sample) if retain_details else None
            if task_start is not None:
                task_id = f'pricing:{task_start}'
            if task_id and task is None:
                task = task_aliases.setdefault(task_id, f'任务{len(task_aliases) + 1}')
            if task is not None:
                key = (*key, task, task_line)
            group = groups.get(key)
            if group is None:
                group = Group(len(groups) + 1, *key[:3], line, sample, task=task, task_line=task_line, task_start=task_start)
                groups[key] = group
            group.add(line, values)
            if retain_details:
                if group.count <= 5:
                    group.details.append((line, sample))
                elif group.count == 6:
                    group.details.clear()
                count = count_fact(sample) if '计算完成' in sample or '最终匹配到' in sample else None
                if count:
                    name, amount = count
                    stats = group.counts.setdefault(name, {'zero': 0, 'positive': 0})
                    key_name = 'positive' if amount else 'zero'
                    stats[key_name] += 1
                    stats.setdefault(f'{key_name}_line', line)
                balance = balance_fact(sample)
                if balance:
                    incoming, written, skipped = balance
                    if incoming != written + skipped:
                        group.mismatch_count += 1
                        if group.mismatch_sample is None:
                            group.mismatch_sample = (line, sample)
                # Retain a recent tuple for counting and balance templates as well.
                if count or balance:
                    group.last_sample = sample
                if task_id:
                    tasks.append((task_id, line))
            levels_by_window.setdefault(group.window, Counter())[group.level] += 1
            positions.append((line, group.identifier, begin, end))
            if len(positions) == 4096:
                if deadline is not None and time.monotonic() >= deadline:
                    raise RuntimeError('达到任务时间限制，日志整理未完成')
                db.executemany('INSERT INTO positions VALUES (?, ?, ?, ?)', positions)
                positions.clear()
                if tasks:
                    db.executemany('INSERT INTO task_positions VALUES (?, ?)', tasks)
                    tasks.clear()
            scanned_bytes = end
            record_count += 1
        db.executemany('INSERT INTO positions VALUES (?, ?, ?, ?)', positions)
        if retain_details:
            db.executemany('INSERT INTO task_positions VALUES (?, ?)', tasks)
            db.execute('CREATE INDEX task_positions_key ON task_positions(task, line)')
    if source_identity(path) != before or scanned_bytes != before[2]:
        raise RuntimeError('扫描期间源文件发生变化，结果不可用于验收')
    for group in groups.values():
        group.task_finish = pricing.completed.get(group.task_start)
    checked_lines = {}
    with sqlite3.connect(output_dir / 'original_positions.sqlite3') as db, path.open('rb') as source:
        def numeric_source_safe(line):
            # Aggregated numbers can reveal redacted values independently of sample text.
            if line not in checked_lines:
                start, end = db.execute('SELECT start_byte, end_byte FROM positions WHERE line=?', (line,)).fetchone()
                source.seek(start)
                original = as_text(source.read(end - start))
                checked_lines[line] = transform(original) == original
            return checked_lines[line]

        payload_bytes, batches, split_rows = write_payload(
            output_dir / 'model_preview.jsonl', groups, levels_by_window, batch_bytes,
            transform, deadline, numeric_source_safe if transform else None)
    if source_identity(path) != before:
        raise RuntimeError('生成摘要期间源文件发生变化，结果不可用于验收')
    status = {'source': str(path.resolve()), 'scanned_bytes': scanned_bytes, 'records': record_count,
              'windows': len(levels_by_window), 'groups': len(groups),
              'error_records': sum(sum(levels[level] for level in ERROR_LEVELS) for levels in levels_by_window.values()),
              'preview_bytes': payload_bytes, 'estimated_batches': batches, 'batch_bytes': batch_bytes,
              'split_long_records': split_rows, 'model_calls': 0, 'local_seconds': round(time.monotonic() - started, 2)}
    (output_dir / 'summary.json').write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding='utf-8')
    return status


def main():
    parser = argparse.ArgumentParser(description='本地整理日志，估算模型输入并保存原文定位索引')
    parser.add_argument('source', type=Path)
    parser.add_argument('output_dir', type=Path, help='新建的输出目录')
    parser.add_argument('--window-minutes', type=int, default=10)
    parser.add_argument('--batch-bytes', type=int, default=48_000)
    args = parser.parse_args()
    status = build_preview(args.source, args.output_dir, window_minutes=args.window_minutes, batch_bytes=args.batch_bytes)
    print(json.dumps(status, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
