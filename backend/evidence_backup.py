"""Persist original records cited by the model in a local, atomic archive."""

import json
import os
import time
from tempfile import NamedTemporaryFile
from zipfile import ZIP_STORED, BadZipFile, ZipFile

from analysis_cancel import check_cancelled
from log_preview import records, source_identity


def verify_archive(path, temporary, manifest, metadata, byte_offset, deadline):
    """Read the staged ZIP before publishing it and compare the stored bytes."""
    try:
        with path.open('rb') as source, ZipFile(temporary) as archive:
            if (archive.namelist() != [item['file'] for item in manifest] + ['manifest.json']
                    or archive.read('manifest.json') != metadata):
                raise RuntimeError('证据归档清单与已定位的原文不一致')
            for item in manifest:
                source.seek(item['start_byte'] - byte_offset)
                remaining = item['end_byte'] - item['start_byte']
                with archive.open(item['file']) as copied:
                    while remaining:
                        check_cancelled()
                        if time.monotonic() >= deadline:
                            raise RuntimeError('达到任务时间限制，证据归档校验未完成')
                        count = min(remaining, 1024 * 1024)
                        original = source.read(count)
                        if len(original) != count or copied.read(count) != original:
                            raise RuntimeError('归档内容与原文字节不一致，证据备份未完成')
                        remaining -= count
                    if copied.read(1):
                        raise RuntimeError('归档长度与原文不一致，证据备份未完成')
    except BadZipFile:
        raise RuntimeError('证据 ZIP 校验失败，证据备份未完成') from None


def backup_evidence(path, destination, findings, deadline, identity, *, source_range=None, boundaries=()):
    lines = {line for item in findings for line in item['lines']}
    if not lines:
        return {'status': 'empty', 'records': 0, 'bytes': 0, 'elapsed': 0}
    started = time.monotonic()
    line_offset = source_range['first_line'] - 1 if source_range else 0
    byte_offset = source_range['start_byte'] if source_range else 0
    temporary = None
    try:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=destination.parent, prefix='.evidence-', delete=False) as output:
            temporary = output.name
            manifest = []
            record_bytes = 0
            targets = iter(sorted(lines))
            target = next(targets, None)
            with path.open('rb') as source, ZipFile(output, 'w', compression=ZIP_STORED) as archive:
                for line, begin, end, _, raw in records(source, boundaries=boundaries):
                    check_cancelled()
                    if time.monotonic() >= deadline:
                        raise RuntimeError('达到任务时间限制，证据备份未完成')
                    line_count = raw.count(b'\n') + (not raw.endswith(b'\n'))
                    if target < line:
                        raise RuntimeError('无法定位模型引用的原文，证据备份未完成')
                    if target >= line + line_count:
                        continue
                    refs = []
                    while target is not None and target < line + line_count:
                        refs.append(target)
                        target = next(targets, None)
                    name = f'line-{line + line_offset}.log'
                    archive.writestr(name, raw)
                    manifest.append({'record_line': line + line_offset, 'cited_lines': [ref + line_offset for ref in refs],
                                     'start_byte': begin + byte_offset, 'end_byte': end + byte_offset, 'file': name})
                    record_bytes += end - begin
                    if target is None:
                        break
                if target is not None or source_identity(path) != identity:
                    raise RuntimeError('证据原文不存在或源文件已变化，备份未完成')
                metadata = {'records': manifest}
                if source_range:
                    metadata['source_range'] = source_range
                metadata = json.dumps(metadata, ensure_ascii=False, indent=2).encode()
                archive.writestr('manifest.json', metadata)
            output.flush()
            os.fsync(output.fileno())
        verify_archive(path, temporary, manifest, metadata, byte_offset, deadline)
        check_cancelled()
        if source_identity(path) != identity:
            raise RuntimeError('证据校验期间源文件发生变化，备份未完成')
        if time.monotonic() >= deadline:
            raise RuntimeError('达到任务时间限制，证据备份未完成')
        os.replace(temporary, destination)
        return {'status': 'completed', 'records': len(manifest), 'bytes': record_bytes,
                'verified_records': len(manifest),
                'elapsed': round(time.monotonic() - started, 2)}
    except OSError:
        raise RuntimeError('证据备份写入失败，请检查本机磁盘空间和目录权限') from None
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
