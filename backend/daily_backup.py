"""Local daily backups, independently scheduled from log inspection."""
import logging
import os
import time
from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, Field

from daily_archive import write_archive
from inspection_schedule import TIME_ZONE, next_daily_run

LOGGER = logging.getLogger(__name__)


class BackupSettings(BaseModel):
    enabled: bool = False
    run_time: str = Field(default='02:00', pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS daily_backup_plan (
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, run_time TEXT NOT NULL, next_run_at REAL)''')
    db.execute('INSERT OR IGNORE INTO daily_backup_plan VALUES (1,0,?,NULL)', (BackupSettings().run_time,))
    db.execute('''CREATE TABLE IF NOT EXISTS daily_backups (
        id TEXT PRIMARY KEY, month TEXT NOT NULL, started_at REAL NOT NULL, trigger TEXT NOT NULL,
        status TEXT NOT NULL, archive_state TEXT NOT NULL DEFAULT 'unpublished',
        elapsed REAL, files INTEGER, bytes INTEGER, error TEXT)''')
    db.execute("UPDATE daily_backups SET status='failed', error='服务重启，备份中断' WHERE status='running'")


def read_plan(db):
    return db.execute('SELECT * FROM daily_backup_plan WHERE id=1').fetchone()


def status(db):
    plan = read_plan(db)
    runs = db.execute('''SELECT id, month, started_at, trigger, status, elapsed, files, bytes, error FROM daily_backups
                         ORDER BY started_at DESC, rowid DESC LIMIT 10''').fetchall()
    versions = db.execute("SELECT id, month, started_at, files, bytes FROM daily_backups WHERE archive_state='retained' ORDER BY month DESC").fetchall()
    cleanup_pending = db.execute("SELECT COUNT(*) FROM daily_backups WHERE archive_state='obsolete'").fetchone()[0]
    return {'enabled': bool(plan['enabled']), 'run_time': plan['run_time'], 'next_run_at': plan['next_run_at'],
            'timezone': TIME_ZONE.key, 'runs': [dict(run) for run in runs],
            'versions': [dict(version) for version in versions], 'cleanup_pending': cleanup_pending}


def configure(db, settings, now):
    plan = read_plan(db)
    next_at = None
    if settings.enabled:
        next_at = (plan['next_run_at'] if plan['enabled'] and plan['run_time'] == settings.run_time
                   else next_daily_run(settings.run_time, now))
    db.execute('UPDATE daily_backup_plan SET enabled=?, run_time=?, next_run_at=? WHERE id=1',
               (settings.enabled, settings.run_time, next_at))


def local_month(now):
    return datetime.fromtimestamp(now, TIME_ZONE).strftime('%Y-%m')


def insert_run(db, now, trigger, status):
    job_id = uuid4().hex
    db.execute('INSERT INTO daily_backups (id,month,started_at,trigger,status) VALUES (?,?,?,?,?)',
               (job_id, local_month(now), now, trigger, status))
    return job_id


def enqueue(db, now):
    db.execute('BEGIN IMMEDIATE')
    if db.execute("SELECT 1 FROM daily_backups WHERE status IN ('pending','running') LIMIT 1").fetchone():
        return None
    return insert_run(db, now, 'manual', 'pending')


def due(plan, now):
    return plan['enabled'] and plan['next_run_at'] <= now


def claim(db, now):
    if not due(read_plan(db), now) and not db.execute("SELECT 1 FROM daily_backups WHERE status='pending'").fetchone():
        return None
    db.execute('BEGIN IMMEDIATE')
    if db.execute("SELECT 1 FROM daily_backups WHERE status='running'").fetchone():
        return None
    pending = db.execute("SELECT id FROM daily_backups WHERE status='pending' ORDER BY started_at LIMIT 1").fetchone()
    plan = read_plan(db)
    scheduled = due(plan, now)
    if pending:
        job_id = pending['id']
        db.execute("UPDATE daily_backups SET status='running', started_at=?, month=? WHERE id=?",
                   (now, local_month(now), job_id))
    elif scheduled:
        job_id = insert_run(db, now, 'scheduled', 'running')
    else:
        return None
    if scheduled:
        db.execute('UPDATE daily_backup_plan SET next_run_at=? WHERE id=1', (next_daily_run(plan['run_time'], now),))
    return job_id, local_month(now)


def archive_dir(data_dir):
    output = data_dir.resolve() / 'backups' / 'daily'
    if output.resolve() != output:
        raise RuntimeError('日常备份目录必须是本机普通目录')
    return output


def archive_path(data_dir, month, job_id):
    return archive_dir(data_dir) / f'raw-{month}-{job_id}.zip'


def finish(db, job_id, month, elapsed, files, size):
    year, number = map(int, month.split('-'))
    cutoff_year, cutoff_index = divmod(year * 12 + number - 3, 12)
    cutoff = f'{cutoff_year:04d}-{cutoff_index + 1:02d}'
    db.execute("UPDATE daily_backups SET archive_state='obsolete' WHERE archive_state='retained' AND (month=? OR month<?)",
               (month, cutoff))
    db.execute("""UPDATE daily_backups SET status='completed', archive_state='retained', elapsed=?, files=?, bytes=?
                  WHERE id=?""", (elapsed, files, size, job_id))


def cleanup(connect, data_dir):
    with connect() as db:
        rows = db.execute("""SELECT id, month FROM daily_backups WHERE archive_state='obsolete'
                             OR (archive_state='unpublished' AND status='failed')""").fetchall()
    for row in rows:
        try:
            archive = archive_path(data_dir, row['month'], row['id'])
            archive.unlink(missing_ok=True)
            archive.with_suffix('.part').unlink(missing_ok=True)
        except (OSError, RuntimeError):
            LOGGER.warning('无法清理旧日常备份，将在下次备份或启动时重试')
            continue
        with connect() as db:
            db.execute("UPDATE daily_backups SET archive_state='removed' WHERE id=?", (row['id'],))


def run(connect, data_dir, job_id, month):
    start = time.monotonic()
    try:
        archive = archive_path(data_dir, month, job_id)
        archive.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        temporary = archive.with_suffix('.part')
        files, size = write_archive(data_dir / 'raw', temporary)
        os.replace(temporary, archive)
        directory = os.open(archive.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        with connect() as db:
            finish(db, job_id, month, round(time.monotonic() - start, 2), files, size)
    except Exception as exc:
        if isinstance(exc, RuntimeError):
            message = str(exc)
        elif isinstance(exc, OSError):
            message = '无法读写备份，请检查 data/raw、磁盘空间和目录权限'
        else:
            LOGGER.exception('日常备份未完成')
            message = '日常备份未完成，请稍后重试'
        with connect() as db:
            db.execute("UPDATE daily_backups SET status='failed', elapsed=?, error=? WHERE id=?",
                       (round(time.monotonic() - start, 2), message, job_id))
    cleanup(connect, data_dir)
