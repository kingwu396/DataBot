"""Persistent configuration and daily timing for local inspections."""
from datetime import datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

AnalysisMode = Literal['auto', 'raw', 'summary']
TIME_ZONE = ZoneInfo('Asia/Shanghai')


class ScheduleSettings(BaseModel):
    enabled: bool = False
    filename: str = ''
    mode: AnalysisMode = 'auto'
    run_time: str = Field(default='09:00', pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')


def next_daily_run(run_time, now):
    local = datetime.fromtimestamp(now, TIME_ZONE)
    target = datetime.combine(local.date(), time.fromisoformat(run_time), TIME_ZONE)
    if target <= local:
        target += timedelta(days=1)
    return target.timestamp()


def init_schedule(db):
    db.execute('''CREATE TABLE IF NOT EXISTS inspection_schedule (
        id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL, filename TEXT NOT NULL,
        mode TEXT NOT NULL, run_time TEXT NOT NULL, next_run_at REAL,
        last_started_at REAL, last_filename TEXT, last_job_id TEXT)''')
    values = ScheduleSettings()
    db.execute('''INSERT OR IGNORE INTO inspection_schedule (id,enabled,filename,mode,run_time)
                  VALUES (1,?,?,?,?)''', (values.enabled, values.filename, values.mode, values.run_time))


def read_schedule(db):
    return db.execute('SELECT * FROM inspection_schedule WHERE id=1').fetchone()


def schedule_view(db, now):
    row = db.execute('''SELECT s.*, a.status, a.error,
                               json_extract(a.result, '$.inspection.no_new_data') AS no_new_data,
                               c.active_job
                        FROM inspection_schedule s
                        LEFT JOIN analyses a ON a.id=s.last_job_id
                        LEFT JOIN inspection_checkpoints c ON c.filename=s.filename
                        WHERE s.id=1''').fetchone()
    last_run = None
    if row['last_started_at'] is not None:
        last_run = {'started_at': row['last_started_at'], 'filename': row['last_filename'],
                    'job_id': row['last_job_id'] if row['status'] else None,
                    'status': row['status'] or 'deleted',
                    'no_new_data': bool(row['no_new_data']), 'error': row['error']}
    return {**ScheduleSettings(**dict(row)).model_dump(), 'mode': 'auto', 'timezone': TIME_ZONE.key,
            'next_run_at': row['next_run_at'], 'last_run': last_run,
            'waiting_for_log': bool(row['enabled'] and row['next_run_at'] <= now and row['active_job'])}


def configure_schedule(db, new, previous, now):
    next_run = None
    if new.enabled:
        keep_next = previous['enabled'] and previous['run_time'] == new.run_time
        next_run = previous['next_run_at'] if keep_next else next_daily_run(new.run_time, now)
    db.execute('''UPDATE inspection_schedule SET enabled=?, filename=?, mode=?, run_time=?, next_run_at=?
                  WHERE id=1''', (new.enabled, new.filename, 'auto', new.run_time, next_run))
