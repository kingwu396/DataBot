"""Persistent configuration, timing and log discovery for local inspections."""
import json
from datetime import date, datetime, time, timedelta
from fnmatch import fnmatchcase
from os import scandir
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator

AnalysisMode = Literal['auto', 'raw', 'summary']
SourceMode = Literal['fixed', 'date', 'pattern']
Frequency = Literal['daily', 'interval', 'times']
ClockTime = Annotated[str, Field(pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')]
TIME_ZONE = ZoneInfo('Asia/Shanghai')


class ScheduleSettings(BaseModel):
    enabled: bool = False
    source_mode: SourceMode = 'fixed'
    filename: str = ''
    pattern: str = ''
    mode: AnalysisMode = 'auto'
    frequency: Frequency = 'daily'
    run_time: ClockTime = '09:00'
    interval_minutes: int = Field(default=60, ge=5, le=1440)
    run_times: list[ClockTime] = Field(default_factory=list, max_length=24)

    @field_validator('run_times')
    @classmethod
    def normalize_run_times(cls, values):
        return sorted(set(values))

    @model_validator(mode='after')
    def validate_configuration(self):
        if self.source_mode == 'pattern' and (self.enabled or self.pattern):
            if not self.pattern.endswith('.log') or any(char in self.pattern for char in ('/', '\\', '\0')):
                raise ValueError('请输入项目目录内的 .log 文件名匹配规则，例如 predict-*.log')
        if self.enabled and self.frequency == 'times' and not self.run_times:
            raise ValueError('请至少设置一个巡检时点')
        return self


def date_log_matches(filename, latest_date):
    stem = filename.removesuffix('.log')
    try:
        day = date.fromisoformat(stem)
    except ValueError:
        return False
    return day.isoformat() == stem and day <= latest_date


def matching_log_names(schedule, names, now):
    if schedule['source_mode'] == 'fixed':
        return [name for name in names if name == schedule['filename']]
    if schedule['source_mode'] == 'date':
        latest_date = datetime.fromtimestamp(now, TIME_ZONE).date()
        return sorted(name for name in names if name.endswith('.log') and date_log_matches(name, latest_date))
    return sorted(name for name in names if fnmatchcase(name, schedule['pattern']))


def discover_log_names(schedule, directory: Path, now: float) -> list[str]:
    if schedule['source_mode'] == 'fixed':
        return [schedule['filename']]
    if directory.is_symlink():
        raise OSError('日志目录不能使用符号链接')
    try:
        with scandir(directory) as entries:
            names = [entry.name for entry in entries
                     if entry.name.endswith('.log') and entry.is_file(follow_symlinks=False)]
    except FileNotFoundError:
        return []
    return matching_log_names(schedule, names, now)


def next_daily_run(run_time, now):
    local = datetime.fromtimestamp(now, TIME_ZONE)
    target = datetime.combine(local.date(), time.fromisoformat(run_time), TIME_ZONE)
    if target <= local:
        target += timedelta(days=1)
    return target.timestamp()


def stored_settings(row):
    return ScheduleSettings(**{**dict(row), 'run_times': json.loads(row['run_times'])})


def next_scheduled_run(schedule, now: float) -> float:
    plan = schedule if isinstance(schedule, ScheduleSettings) else stored_settings(schedule)
    if plan.frequency == 'interval':
        return now + plan.interval_minutes * 60
    if plan.frequency == 'times':
        return min(next_daily_run(run_time, now) for run_time in plan.run_times)
    return next_daily_run(plan.run_time, now)


def init_schedule(db):
    db.execute('''CREATE TABLE IF NOT EXISTS inspection_schedule (
        id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL, filename TEXT NOT NULL,
        mode TEXT NOT NULL, run_time TEXT NOT NULL, next_run_at REAL,
        last_started_at REAL, last_filename TEXT, last_job_id TEXT)''')
    columns = {column[1] for column in db.execute('PRAGMA table_info(inspection_schedule)')}
    for name, definition in (('source_mode', "TEXT NOT NULL DEFAULT 'fixed'"),
                             ('pattern', "TEXT NOT NULL DEFAULT ''"),
                             ('pending_files', "TEXT NOT NULL DEFAULT '[]'"),
                             ('frequency', "TEXT NOT NULL DEFAULT 'daily'"),
                             ('interval_minutes', 'INTEGER NOT NULL DEFAULT 60'),
                             ('run_times', "TEXT NOT NULL DEFAULT '[]'")):
        if name not in columns:
            db.execute(f'ALTER TABLE inspection_schedule ADD COLUMN {name} {definition}')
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
                        LEFT JOIN inspection_checkpoints c ON c.filename=COALESCE(
                            json_extract(s.pending_files, '$[0]'),
                            CASE WHEN s.source_mode='fixed' AND s.next_run_at <= ? THEN s.filename END)
                        WHERE s.id=1''', (now,)).fetchone()
    last_run = None
    if row['last_started_at'] is not None:
        last_run = {'started_at': row['last_started_at'], 'filename': row['last_filename'],
                    'job_id': row['last_job_id'] if row['status'] else None,
                    'status': row['status'] or 'deleted',
                    'no_new_data': bool(row['no_new_data']), 'error': row['error']}
    return {**stored_settings(row).model_dump(), 'mode': 'auto', 'timezone': TIME_ZONE.key,
            'next_run_at': row['next_run_at'], 'last_run': last_run,
            'waiting_for_log': bool(row['enabled'] and row['active_job'])}


def configure_schedule(db, new, previous, now):
    next_run = None
    if new.enabled:
        old = stored_settings(previous)
        timing_field = {'daily': 'run_time', 'interval': 'interval_minutes', 'times': 'run_times'}[new.frequency]
        keep_next = (old.enabled and old.frequency == new.frequency
                     and getattr(old, timing_field) == getattr(new, timing_field))
        next_run = previous['next_run_at'] if keep_next else next_scheduled_run(new, now)
    filename = new.filename if new.source_mode == 'fixed' else ''
    pattern = new.pattern if new.source_mode == 'pattern' else ''
    same_source = (new.source_mode, filename, pattern) == (
        previous['source_mode'], previous['filename'], previous['pattern'])
    pending = previous['pending_files'] if new.enabled and same_source else '[]'
    db.execute('''UPDATE inspection_schedule SET enabled=?, source_mode=?, filename=?, pattern=?,
                  mode=?, frequency=?, run_time=?, interval_minutes=?, run_times=?, next_run_at=?,
                  pending_files=? WHERE id=1''',
               (new.enabled, new.source_mode, filename, pattern, 'auto', new.frequency, new.run_time,
                new.interval_minutes, json.dumps(new.run_times), next_run, pending))
