"""DataBot 本地演示：日志规则扫描与历史记录。"""
import asyncio
import json
import os
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from evidence import ERROR_LEVELS, LEVEL
from evidence_backup import backup_evidence
from incremental import Snapshot, original_coordinates, snapshot, verify
from log_preview import source_identity
from model_agents import TOTAL_SECONDS, call_model, list_models, run_agents, validate_base_url
from summary_agents import run_summary

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "predict"
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "databot.sqlite3"
SECRET_PATH = DATA_DIR / "model_api_key"
MAX_UPLOAD = 300 * 1024 * 1024
LOG_START = re.compile(r"^\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}")
TRACEBACK = re.compile(r"Traceback \(most recent call last\):")
EXCEPTION = re.compile(r"\b([A-Za-z_][\w.]*(?:Error|Exception))\b")

def connect():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


@asynccontextmanager
async def lifespan(_app):
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS analyses (
            id TEXT PRIMARY KEY, filename TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, elapsed REAL, result TEXT, error TEXT)""")
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS inspection_checkpoints (
            filename TEXT PRIMARY KEY, state TEXT NOT NULL, active_job TEXT)""")
        for row in db.execute("SELECT id, result FROM analyses WHERE status IN ('pending', 'running', 'recognizing', 'analyzing', 'rewriting', 'backing_up') AND result IS NOT NULL").fetchall():
            try:
                result = json.loads(row['result'])
                progress = result.get('recognition_progress') or {}
                for segment in progress.get('segments', []):
                    if segment.get('status') == 'running':
                        segment.update(status='interrupted', error='服务重启，片段结果未返回')
                db.execute('UPDATE analyses SET result=? WHERE id=?', (json.dumps(result, ensure_ascii=False), row['id']))
            except (TypeError, ValueError, AttributeError):
                pass
        db.execute("UPDATE analyses SET status='failed', error='服务重启，任务未完成' WHERE status IN ('pending', 'running', 'recognizing', 'analyzing', 'rewriting', 'backing_up')")
        db.execute('UPDATE inspection_checkpoints SET active_job=NULL WHERE active_job IS NOT NULL')
    yield


app = FastAPI(title="DataBot 本地日志分析 Demo", lifespan=lifespan)


def update(job_id, **fields):
    with connect() as db:
        db.execute(f"UPDATE analyses SET {', '.join(f'{key} = ?' for key in fields)} WHERE id = ?", (*fields.values(), job_id))


def scan_log(path, deadline=None):
    """Stream records; only counts and short, locally displayed examples are retained."""
    counts = {"records": 0, "error": 0, "warning": 0, "traceback": 0}
    examples = []
    record = []
    record_size = 0
    truncated = False

    def flush():
        nonlocal record, record_size, truncated
        if not record:
            return
        head = record[0]
        match = LEVEL.search(head[:400])
        level = match.group(1).upper() if match else ""
        text = "".join(record)
        trace = bool(TRACEBACK.search(text))
        if level in ERROR_LEVELS:
            counts["error"] += 1
        elif level in ("WARNING", "WARN"):
            counts["warning"] += 1
        if trace:
            counts["traceback"] += 1
        if (level in ERROR_LEVELS or level in ("WARNING", "WARN") or trace) and len(examples) < 10:
            kind = "错误" if level in ERROR_LEVELS or trace else "警告"
            exc = EXCEPTION.search(text)
            examples.append({"line": record_line, "type": kind, "exception": exc.group(1) if exc else None,
                             "excerpt": text[:1200], "truncated": len(text) > 1200 or truncated})
        counts["records"] += 1
        record, record_size, truncated = [], 0, False

    record_line = 1
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for line_no, line in enumerate(source, 1):
            if deadline is not None and line_no % 4096 == 0 and time.monotonic() >= deadline:
                raise RuntimeError('达到任务时间限制，规则扫描未完成')
            if LOG_START.match(line) and record:
                flush()
                record_line = line_no
            if record_size < 16384:
                remaining = 16384 - record_size
                record.append(line[:remaining])
                record_size += min(len(line), remaining)
                if len(line) > remaining:
                    truncated = True
            else:
                truncated = True
        flush()
    return {"counts": counts, "examples": examples, "example_limit": 10,
            "note": "规则扫描结果，尚未接入模型分析；错误、警告和堆栈数量可能重叠。"}


@dataclass(frozen=True)
class Inspection:
    source: Path
    snapshot: Snapshot
    started: float


def process(job_id, path, delete_after, config, inspection=None):
    start = inspection.started if inspection else time.monotonic()
    deadline = start + TOTAL_SECONDS
    window = inspection.snapshot.window if inspection else None
    result = {}

    def result_json():
        if not window:
            return json.dumps(result, ensure_ascii=False)
        display = original_coordinates(result, window)
        display['inspection'] = inspection.snapshot.window.details(inspection.snapshot.retry)
        return json.dumps(display, ensure_ascii=False)

    def finish(status, error=None):
        elapsed = round(time.monotonic() - start, 2)
        if inspection:
            finish_inspection(job_id, inspection.source.name, status, elapsed, result_json(), error,
                              checkpoint=asdict(window.end) if status == 'completed' else None)
        else:
            update(job_id, status=status, elapsed=elapsed, result=result_json(), error=error)

    try:
        update(job_id, status="running")
        identity = source_identity(path)
        result = scan_log(path, deadline)
        result['scan_elapsed'] = round(time.monotonic() - start, 2)
        result['note'] = '规则扫描仅作辅助；两个 Agent 的分析状态见下方。'
        update(job_id, result=result_json())

        def report(stage, details):
            result['agent_stage'] = stage
            result['recognition_progress'] = details
            update(job_id, status=stage, elapsed=round(time.monotonic() - start, 2), result=result_json())

        def report_local(overview):
            result['local_summary'] = {key: value for key, value in overview.items() if key != 'source'}

        if window:
            config = {**config, 'source_first_line': window.first_line}
        if config.get('mode') == 'summary':
            with TemporaryDirectory(dir=DATA_DIR, prefix='summary_') as directory:
                agents = run_summary(path, config, report, start, Path(directory) / 'index', report_local)
        else:
            agents = run_agents(path, config, report, start)
        result['agents'] = agents
        report('backing_up', agents['recognition'])
        if source_identity(path) != identity:
            raise RuntimeError('分析期间源文件发生变化，无法确认分析和证据')
        findings = [item for segment in agents['recognition']['segments'] for item in segment['findings']]
        source_range = {**window.details(inspection.snapshot.retry), 'filename': inspection.source.name} if window else None
        result['evidence_backup'] = backup_evidence(path, DATA_DIR / 'evidence' / f'{job_id}.zip', findings, deadline, identity,
                                                   source_range=source_range)
        if inspection:
            verify(inspection.source, window, deadline)
        if time.monotonic() >= deadline:
            raise RuntimeError('达到 10 分钟时间限制，分析任务未按时完成')
        result['agent_stage'] = 'completed' if agents['recognition']['complete'] else 'partial'
        status = 'completed' if agents['recognition']['complete'] else 'partial'
        finish(status)
    except Exception as exc:
        if isinstance(exc, RuntimeError):
            message = str(exc)
        else:
            message = f"处理失败：{type(exc).__name__}"
        result['failure_stage'] = result.get('agent_stage', 'running')
        if result['failure_stage'] == 'backing_up' and 'evidence_backup' not in result:
            result['evidence_backup'] = {'status': 'failed', 'error': message}
        result['agent_stage'] = 'failed'
        finish('failed', message)
    finally:
        if delete_after:
            path.unlink(missing_ok=True)


def insert_job(db, job_id, filename):
    db.execute("INSERT INTO analyses(id,filename,status,created_at) VALUES(?,?,?,?)",
               (job_id, filename, "pending", datetime.now(timezone.utc).isoformat()))


def new_job(filename, incremental=False):
    job_id = uuid4().hex
    with connect() as db:
        if incremental:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT OR IGNORE INTO inspection_checkpoints VALUES (?, '{}', NULL)", (filename,))
            reserved = db.execute('UPDATE inspection_checkpoints SET active_job=? WHERE filename=? AND active_job IS NULL',
                                  (job_id, filename))
            if not reserved.rowcount:
                raise HTTPException(409, '这份日志已有增量巡检任务在运行')
        insert_job(db, job_id, filename)
    return job_id


def finish_inspection(job_id, filename, status, elapsed, result, error=None, *, checkpoint=None):
    # Completion and checkpoint advancement are committed in the same transaction.
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if checkpoint is None:
            reserved = db.execute('UPDATE inspection_checkpoints SET active_job=NULL WHERE filename=? AND active_job=?',
                                  (filename, job_id))
        else:
            reserved = db.execute('UPDATE inspection_checkpoints SET state=?, active_job=NULL WHERE filename=? AND active_job=?',
                                  (json.dumps({'checkpoint': checkpoint}), filename, job_id))
        if not reserved.rowcount:
            return
        db.execute('UPDATE analyses SET status=?, elapsed=?, result=?, error=? WHERE id=?',
                   (status, elapsed, result, error, job_id))


def inspect_file(job_id, path, config):
    started = time.monotonic()
    deadline = started + TOTAL_SECONDS
    result = {}
    try:
        with connect() as db:
            row = db.execute('SELECT state FROM inspection_checkpoints WHERE filename=? AND active_job=?',
                             (path.name, job_id)).fetchone()
        if not row:
            raise RuntimeError('巡检任务已中断')
        state = json.loads(row['state'])
        with TemporaryDirectory(dir=DATA_DIR, prefix='inspection_') as directory:
            local_path = Path(directory) / 'range.log'
            selected = snapshot(path, local_path, state, deadline)
            window = selected.window
            result['inspection'] = window.details(selected.retry)
            if window.begin == window.end.offset:
                verify(path, window, deadline)
                result['inspection']['no_new_data'] = True
                result['counts'] = {'records': 0, 'error': 0, 'warning': 0, 'traceback': 0}
                result['examples'] = []
                finish_inspection(job_id, path.name, 'completed', round(time.monotonic() - started, 2),
                                  json.dumps(result, ensure_ascii=False), checkpoint=asdict(window.end))
                return
            state['pending'] = asdict(window)
            with connect() as db:
                saved = db.execute('UPDATE inspection_checkpoints SET state=? WHERE filename=? AND active_job=?',
                                   (json.dumps(state), path.name, job_id))
                if not saved.rowcount:
                    raise RuntimeError('巡检任务已中断')
                db.execute('UPDATE analyses SET result=? WHERE id=?', (json.dumps(result, ensure_ascii=False), job_id))
            process(job_id, local_path, False, config, Inspection(path, selected, started))
    except Exception as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else f'增量巡检失败：{type(exc).__name__}'
        finish_inspection(job_id, path.name, 'failed', round(time.monotonic() - started, 2),
                          json.dumps(result, ensure_ascii=False), message)


AnalysisMode = Literal['raw', 'summary']


class AnalyzeRequest(BaseModel):
    filename: str
    mode: AnalysisMode = 'raw'
    incremental: bool = False


class DeleteAnalysesRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=50)


class ModelProfile(BaseModel):
    base_url: str
    model: str


class ModelSettings(BaseModel):
    provider: str
    profiles: dict[str, ModelProfile]
    redact: bool = True
    rewrite: bool = False
    api_key: str | None = None
    clear_api_key: bool = False


class ModelsRequest(BaseModel):
    provider: str
    base_url: str
    api_key: str | None = None


def default_settings():
    return {'provider': 'openai', 'redact': True, 'rewrite': False, 'profiles': {
        'ollama': {'base_url': 'http://127.0.0.1:11434', 'model': ''},
        'openai': {'base_url': 'https://api.openai.com/v1', 'model': ''},
    }}


def load_settings():
    with connect() as db:
        row = db.execute("SELECT value FROM settings WHERE key='model'").fetchone()
    defaults = default_settings()
    if not row:
        return defaults
    saved = json.loads(row['value'])
    # Preserve settings saved by the earlier single-profile version.
    if 'profiles' not in saved:
        provider = saved.get('provider', 'ollama')
        if provider in defaults['profiles']:
            defaults['provider'] = provider
            defaults['profiles'][provider] = {'base_url': saved.get('base_url', ''), 'model': saved.get('model', '')}
        defaults['redact'] = saved.get('redact', True)
        return defaults
    for provider in defaults['profiles']:
        if provider in saved['profiles']:
            defaults['profiles'][provider].update(saved['profiles'][provider])
    defaults['provider'] = saved.get('provider', defaults['provider'])
    defaults['redact'] = saved.get('redact', True)
    defaults['rewrite'] = saved.get('rewrite', False)
    return defaults


def task_settings():
    saved = load_settings()
    provider = saved['provider']
    config = {'provider': provider, 'redact': saved['redact'], 'rewrite': saved.get('rewrite', False), **saved['profiles'][provider]}
    if not config.get('model'):
        raise HTTPException(400, '请先保存模型配置')
    if config['provider'] == 'openai' and SECRET_PATH.exists():
        config['api_key'] = SECRET_PATH.read_text(encoding='utf-8')
    return config


@app.get('/api/settings')
def get_settings():
    return {**load_settings(), 'has_api_key': SECRET_PATH.exists()}


@app.put('/api/settings')
def save_settings(settings: ModelSettings):
    if settings.provider not in ('ollama', 'openai'):
        raise HTTPException(400, '模型类型无效')
    if set(settings.profiles) != {'ollama', 'openai'}:
        raise HTTPException(400, '请保留本地和远程两套模型配置')
    profiles = {}
    for provider, profile in settings.profiles.items():
        try:
            base_url = validate_base_url(profile.base_url.strip()) if profile.base_url.strip() else ''
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        profiles[provider] = {'base_url': base_url, 'model': profile.model.strip()}
    if not profiles[settings.provider]['base_url'] or not profiles[settings.provider]['model']:
        raise HTTPException(400, '请填写当前模型的服务地址和模型名称')
    config = {'provider': settings.provider, 'profiles': profiles, 'redact': settings.redact, 'rewrite': settings.rewrite}
    if settings.clear_api_key:
        SECRET_PATH.unlink(missing_ok=True)
    if settings.api_key:
        fd = os.open(SECRET_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as secret_file:
            secret_file.write(settings.api_key)
        os.chmod(SECRET_PATH, 0o600)
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('model',?)", (json.dumps(config),))
    return {**config, 'has_api_key': SECRET_PATH.exists()}


@app.post('/api/settings/test')
async def test_model_connection():
    config = task_settings()
    try:
        await asyncio.to_thread(call_model, config, '请简短回应。', '连接测试：请回复连接成功。', 30)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from None
    return {'ok': True}


@app.post('/api/settings/models')
async def get_available_models(request: ModelsRequest):
    if request.provider not in ('ollama', 'openai'):
        raise HTTPException(400, '模型类型无效')
    try:
        base_url = validate_base_url(request.base_url.strip())
        api_key = request.api_key or ''
        if request.provider == 'openai' and not api_key and SECRET_PATH.exists():
            saved_url = load_settings()['profiles']['openai']['base_url']
            if not saved_url or base_url != validate_base_url(saved_url):
                raise ValueError('服务地址已更改，请重新输入该服务的 API 密钥')
            api_key = SECRET_PATH.read_text(encoding='utf-8')
        models = await asyncio.to_thread(list_models, request.provider, base_url, api_key)
        return {'models': models}
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/api/logs")
def list_logs():
    return [{"name": p.name, "size": p.stat().st_size} for p in sorted(LOG_DIR.glob("*.log"), reverse=True)
            if p.is_file() and not p.is_symlink()]


@app.post("/api/analyze", status_code=202)
async def analyze(request: AnalyzeRequest):
    config = {**task_settings(), 'mode': request.mode}
    name = request.filename
    path = LOG_DIR / name
    if Path(name).name != name or not name.endswith(".log") or path.is_symlink() or not path.is_file() or path.resolve().parent != LOG_DIR.resolve():
        raise HTTPException(400, "日志文件不存在或不允许访问")
    job_id = new_job(name, request.incremental)
    if request.incremental:
        asyncio.create_task(asyncio.to_thread(inspect_file, job_id, path, config))
    else:
        asyncio.create_task(asyncio.to_thread(process, job_id, path, False, config))
    return {"id": job_id}


@app.post("/api/upload", status_code=202)
async def upload(file: UploadFile = File(...), mode: Annotated[AnalysisMode, Form()] = 'raw'):
    config = {**task_settings(), 'mode': mode}
    name = Path(file.filename or "").name
    if not name.lower().endswith((".log", ".txt")):
        raise HTTPException(400, "请选择 .log 或 .txt 文件")
    size = 0
    temp_path = None
    try:
        with NamedTemporaryFile(dir=DATA_DIR, prefix="upload_", delete=False) as temp:
            temp_path = Path(temp.name)
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, "文件超过 300 MiB")
                temp.write(chunk)
        job_id = new_job(name)
        asyncio.create_task(asyncio.to_thread(process, job_id, temp_path, True, config))
        return {"id": job_id}
    except BaseException:
        if temp_path:
            temp_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()


def serialize(row):
    result = dict(row)
    result["result"] = json.loads(result["result"]) if result["result"] else None
    return result


@app.get("/api/analyses")
def history():
    with connect() as db:
        return [serialize(row) for row in db.execute("SELECT * FROM analyses ORDER BY created_at DESC LIMIT 50")]


@app.post("/api/analyses/delete")
def delete_analyses(request: DeleteAnalysesRequest):
    ids = list(dict.fromkeys(request.ids))
    placeholders = ','.join('?' for _ in ids)
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        rows = db.execute(f'SELECT id, status FROM analyses WHERE id IN ({placeholders})', ids).fetchall()
        if len(rows) != len(ids):
            raise HTTPException(404, '部分记录不存在，请刷新后重试')
        if any(row['status'] not in ('completed', 'partial', 'failed') for row in rows):
            raise HTTPException(409, '分析进行中，无法删除该记录')
        db.execute(f'DELETE FROM analyses WHERE id IN ({placeholders})', ids)
    return {'deleted': len(ids)}


@app.get("/api/analyses/{job_id}")
def get_analysis(job_id: str):
    with connect() as db:
        row = db.execute("SELECT * FROM analyses WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "分析任务不存在")
    return serialize(row)


@app.get('/api/analyses/{job_id}/evidence')
def download_evidence(job_id: str):
    row = get_analysis(job_id)
    backup = (row['result'] or {}).get('evidence_backup', {})
    path = DATA_DIR / 'evidence' / f'{row["id"]}.zip'
    if backup.get('status') != 'completed' or not path.is_file():
        raise HTTPException(404, '该记录没有已完成的证据备份')
    return FileResponse(path, media_type='application/zip', filename=f'databot-evidence-{job_id}.zip')
