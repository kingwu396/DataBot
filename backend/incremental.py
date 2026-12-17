"""Read-only incremental snapshots and their positions in the original log."""

import hashlib
import os
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from analysis_cancel import check_cancelled

BLOCK_BYTES = 1024 * 1024
ANCHOR_BYTES = 4096


class SourceChanged(RuntimeError):
    pass


@dataclass(frozen=True)
class Checkpoint:
    device: int
    inode: int
    birth: float
    offset: int
    next_line: int
    observed_size: int
    head: str
    tail: str


@dataclass(frozen=True)
class Window:
    begin: int
    first_line: int
    end: Checkpoint
    digest: str
    reset: str | None = None

    def details(self, retry):
        return {'start_byte': self.begin, 'end_byte': self.end.offset,
                'first_line': self.first_line, 'last_line': self.end.next_line - 1,
                'retry': retry, 'reset_reason': self.reset}

    @classmethod
    def from_json(cls, value):
        return cls(**{**value, 'end': Checkpoint(**value['end'])})


def check_time(deadline):
    check_cancelled()
    if time.monotonic() >= deadline:
        raise RuntimeError('已达到时间限制，本次增量巡检未完成')


def file_key(info):
    return info.st_dev, info.st_ino, getattr(info, 'st_birthtime', 0.0)


@contextmanager
def open_source(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise SourceChanged('原始日志暂不可读，巡检位置保留') from None
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise SourceChanged('原始日志须为普通文件')
        yield source


def check_path(source, path):
    try:
        current = path.stat(follow_symlinks=False)
    except OSError:
        raise SourceChanged('巡检期间原始日志已移除') from None
    if file_key(os.fstat(source.fileno())) != file_key(current):
        raise SourceChanged('巡检期间原始日志已被替换')


def read_range(source, start, length):
    source.seek(start)
    value = source.read(length)
    if len(value) != length:
        raise SourceChanged('巡检期间原始日志已截短')
    return value


def anchors(source, end):
    length = min(end, ANCHOR_BYTES)
    head = read_range(source, 0, length)
    tail = head if end == length else read_range(source, end - length, length)
    return hashlib.sha256(head).hexdigest(), hashlib.sha256(tail).hexdigest()


def changed(source, saved):
    info = os.fstat(source.fileno())
    if file_key(info) != (saved.device, saved.inode, saved.birth):
        return '原始日志已被替换'
    if info.st_size < saved.observed_size:
        return '原始日志已截断或清空'
    if anchors(source, saved.offset) != (saved.head, saved.tail):
        return '原始日志已改写'
    return None


def complete_end(source, begin, end, deadline):
    while end > begin:
        check_time(deadline)
        start = max(begin, end - 65536)
        last = read_range(source, start, end - start).rfind(b'\n')
        if last != -1:
            return start + last + 1
        end = start
    return begin


def digest_range(source, begin, end, deadline, destination=None):
    digest = hashlib.sha256()
    lines = 0
    source.seek(begin)
    remaining = end - begin
    while remaining:
        check_time(deadline)
        block = source.read(min(BLOCK_BYTES, remaining))
        if not block:
            raise SourceChanged('巡检期间原始日志已截短')
        if destination is not None:
            destination.write(block)
        remaining -= len(block)
        lines += block.count(b'\n')
        digest.update(block)
    return digest.hexdigest(), lines


def snapshot(path: Path, destination: Path, state, deadline):
    """Freeze one readable range. An existing pending range takes precedence."""
    pending = Window.from_json(state['pending']) if state.get('pending') else None
    committed = Checkpoint(**state['checkpoint']) if state.get('checkpoint') else None
    with open_source(path) as source:
        info = os.fstat(source.fileno())
        reset = changed(source, pending.end) if pending else None
        if not reset and committed and not (pending and pending.reset):
            reset = changed(source, committed)
        if reset:
            committed = pending = None
        begin = pending.begin if pending else committed.offset if committed else 0
        first_line = pending.first_line if pending else committed.next_line if committed else 1
        end = pending.end.offset if pending else complete_end(source, begin, info.st_size, deadline)
        head, tail = anchors(source, end)
        with destination.open('wb') as output:
            digest, lines = digest_range(source, begin, end, deadline, output)
        if pending and pending.digest != digest:
            # The same inode can be truncated and then grow past the last known size.
            clean = snapshot(path, destination, {}, deadline)
            return Snapshot(replace(clean.window, reset='未确认的日志范围已改写'), False)
        current = Checkpoint(*file_key(info), end, first_line + lines, info.st_size, head, tail)
        check_path(source, path)
        if changed(source, current):
            raise SourceChanged('复制待巡检日志时源文件发生变化')
        if pending:
            return Snapshot(pending, True)
        return Snapshot(Window(begin, first_line, current, digest, reset), False)


@dataclass(frozen=True)
class Snapshot:
    window: Window
    retry: bool


def verify(path, window, deadline):
    with open_source(path) as source:
        if changed(source, window.end):
            raise SourceChanged('巡检期间原始日志发生变化，结果已保留，读取位置未推进')
        digest, _ = digest_range(source, window.begin, window.end.offset, deadline)
        check_path(source, path)
        if digest != window.digest or changed(source, window.end):
            raise SourceChanged('巡检期间原始日志发生变化，结果已保留，读取位置未推进')


def original_coordinates(value, window):
    """Translate structured snapshot references for display, leaving coverage counts intact."""
    if isinstance(value, list):
        return [original_coordinates(item, window) for item in value]
    if not isinstance(value, dict):
        return value
    lines = {'line', 'start_line', 'first_ref_line', 'last_ref_line',
             'source_line', 'zero_line', 'positive_line', 'record_line'}
    line_lists = {'lines', 'error_lines', 'review_lines', 'cited_lines', 'basis_lines'}
    offsets = {'start_byte', 'end_byte', 'unprocessed_from'}
    translated = {}
    for key, item in value.items():
        if key in lines and isinstance(item, int):
            translated[key] = item + window.first_line - 1
        elif key in line_lists and isinstance(item, list):
            translated[key] = [line + window.first_line - 1 for line in item]
        elif key in offsets and isinstance(item, int):
            translated[key] = item + window.begin
        elif key == 'refs' and isinstance(item, list):
            translated[key] = [f'{ref[0]}{int(ref[1:]) + (window.begin if ref[0] == "B" else window.first_line - 1)}'
                               if ref and ref[0] in 'BL' and ref[1:].isascii() and ref[1:].isdigit() else ref for ref in item]
        else:
            translated[key] = original_coordinates(item, window)
    if 'segments' in value and 'total_bytes' in value:
        translated['source_end_byte'] = window.end.offset
    return translated
