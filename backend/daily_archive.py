"""Build and verify a snapshot of the demo backup folder."""
import os
import shutil
import stat
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def inventory(source):
    entries = {}
    folders = [source]
    while folders:
        folder = folders.pop()
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError('data/raw 必须是普通目录')
        entries[folder] = info
        for entry in sorted(folder.iterdir()):
            if '\\' in entry.name or ':' in entry.name:
                raise RuntimeError('演示目录包含不适用于 ZIP 的文件名，请检查 data/raw')
            info = entry.lstat()
            if stat.S_ISDIR(info.st_mode):
                folders.append(entry)
            elif stat.S_ISREG(info.st_mode):
                entries[entry] = info
            else:
                raise RuntimeError('演示目录含符号链接或特殊文件，请检查 data/raw')
    return entries


def identity(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def write_archive(source: Path, temporary: Path):
    """Write only to a fresh temporary ZIP. The caller publishes on success."""
    if not source.exists():
        raise RuntimeError('演示数据目录不存在，请先准备 data/raw')
    entries = inventory(source)
    files = sum(stat.S_ISREG(info.st_mode) for info in entries.values())
    if not files:
        raise RuntimeError('演示目录没有文件，请先在 data/raw 放入演示数据')

    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        with ZipFile(stream, 'w', compression=ZIP_DEFLATED, compresslevel=3) as archive:
            for path, info in entries.items():
                if path == source:
                    continue
                name = path.relative_to(source).as_posix()
                if stat.S_ISDIR(info.st_mode):
                    archive.mkdir(name)
                    continue
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as original:
                    if identity(os.fstat(original.fileno())) != identity(info):
                        raise RuntimeError('演示数据在备份中发生变化，请稍后重试')
                    with archive.open(name, 'w', force_zip64=True) as target:
                        shutil.copyfileobj(original, target, 1024 * 1024)
                    if identity(os.fstat(original.fileno())) != identity(info):
                        raise RuntimeError('演示数据在备份中发生变化，请稍后重试')
        stream.flush()
        os.fsync(stream.fileno())

    if {path: identity(info) for path, info in inventory(source).items()} != {
        path: identity(info) for path, info in entries.items()
    }:
        raise RuntimeError('演示数据在备份中发生变化，请稍后重试')
    with ZipFile(temporary) as archive:
        if archive.testzip() is not None:
            raise RuntimeError('ZIP 完整性检查失败，请重试备份')
    return files, temporary.stat().st_size
