"""Persist original records cited by the model in a local, atomic archive."""

import json
import os
import time
from tempfile import NamedTemporaryFile
from zipfile import ZIP_STORED, ZipFile

from log_preview import records, source_identity


def backup_evidence(path, destination, findings, deadline, identity, *, source_range=None):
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
                for line, begin, end, _, raw in records(source):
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
                archive.writestr('manifest.json', json.dumps(metadata, ensure_ascii=False, indent=2))
            output.flush()
            os.fsync(output.fileno())
        if time.monotonic() >= deadline:
            raise RuntimeError('达到任务时间限制，证据备份未完成')
        os.replace(temporary, destination)
        return {'status': 'completed', 'records': len(manifest), 'bytes': record_bytes,
                'elapsed': round(time.monotonic() - started, 2)}
    except OSError:
        raise RuntimeError('证据备份写入失败，请检查本机磁盘空间和目录权限') from None
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
