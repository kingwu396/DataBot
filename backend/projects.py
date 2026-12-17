"""Local project catalogue. Each workspace owns a separate copy of the existing database schema."""
import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field


DEFAULT = 'default'
current = ContextVar('project', default=DEFAULT)


class Details(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    name: str = Field(min_length=1, max_length=48, pattern=r'^[^\x00-\x1f]+$')
    owner: str = Field(default='', max_length=48, pattern=r'^[^\x00-\x1f]*$')


class Create(Details):
    id: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,31}$')


@contextmanager
def scope(project_id):
    # asyncio tasks and asyncio.to_thread inherit this value, even after the HTTP response.
    token = current.set(project_id)
    try:
        yield
    finally:
        current.reset(token)


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE NOT NULL,
        owner TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0)''')
    db.execute("INSERT OR IGNORE INTO projects(id, name, owner) VALUES (?, 'DataBot', '')", (DEFAULT,))


def catalogue(path, *, active_only=False):
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        condition = 'WHERE archived=0' if active_only else ''
        return [dict(row) for row in db.execute(f'SELECT * FROM projects {condition} ORDER BY rowid')]


def lookup(path, project_id):
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
    if not row:
        raise HTTPException(404, '找不到该项目，请返回项目总览')
    return dict(row)


def directory(root: Path, project_id: str):
    if project_id == DEFAULT:
        return root
    base = root.resolve() / 'projects'
    path = base / project_id
    if (path.parent != base or path.resolve() != path or path.name != project_id
            or (path / 'databot.sqlite3').is_symlink()):
        raise HTTPException(400, '项目目录无效，请检查是否存在符号链接')
    return path


def paths(project_id):
    if project_id == DEFAULT:
        return {'logs': 'predict', 'raw': 'data/raw'}
    prefix = 'data/projects/' + project_id
    return {'logs': prefix + '/logs', 'raw': prefix + '/raw'}


def summary(db):
    schedule = db.execute('SELECT * FROM inspection_schedule').fetchone()
    timing = schedule['run_time']
    if schedule['frequency'] == 'interval':
        timing = f"每 {schedule['interval_minutes']} 分钟"
    elif schedule['frequency'] == 'times':
        timing = '、'.join(json.loads(schedule['run_times']))
    filename = {'fixed': schedule['filename'], 'date': '按日期查找', 'pattern': schedule['pattern']}[schedule['source_mode']]
    last = db.execute('''SELECT id, filename, created_at, status FROM analyses
                         WHERE archived=0 ORDER BY created_at DESC LIMIT 1''').fetchone()
    return {
        'schedule': timing if schedule['enabled'] else None,
        'filename': filename,
        'last': dict(last) if last else None,
        'pending': db.execute('SELECT count(*) FROM alert_cases WHERE recovered_at IS NULL').fetchone()[0],
        'backup': bool(db.execute('SELECT enabled FROM daily_backup_plan').fetchone()[0]),
        'notify': bool(db.execute('SELECT enabled FROM alert_settings').fetchone()[0]),
    }


def check_idle(db):
    busy = db.execute("""SELECT
        EXISTS(SELECT 1 FROM inspection_schedule WHERE enabled)
        OR EXISTS(SELECT 1 FROM daily_backup_plan WHERE enabled)
        OR EXISTS(SELECT 1 FROM alert_settings WHERE enabled)
        OR EXISTS(SELECT 1 FROM daily_backups WHERE status IN ('pending','running'))
        OR EXISTS(SELECT 1 FROM analyses WHERE status NOT IN ('completed','failed','partial','cancelled'))
        OR EXISTS(SELECT 1 FROM feishu_deliveries WHERE status='sending')
        OR EXISTS(SELECT 1 FROM alert_deliveries WHERE status='sending')""").fetchone()[0]
    if busy:
        raise HTTPException(409, '请先暂停巡检、备份和自动告警，并等待运行中的任务结束')
