"""DataBot 本地演示：日志规则扫描与历史记录。"""
import asyncio
import io
import json
import logging
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import wraps
from hmac import compare_digest
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event, Lock
from typing import Annotated
from uuid import uuid4
from weakref import WeakValueDictionary
from zipfile import BadZipFile, ZipFile

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from analysis_cancel import AnalysisCancelled, check_cancelled, stop_event
import alerts
import daily_backup
import feishu
import feishu_profiles
import projects
from evidence import ERROR_LEVELS, LEVEL, START as LOG_START
from evidence_backup import backup_evidence
import model_agents
from incremental import (Checkpoint, Snapshot, Window, changed, check_time, complete_end, open_source,
                         original_coordinates, snapshot, verify)
from inspection_audit import InspectionAudit
from inspection_schedule import (AnalysisMode, ScheduleSettings, configure_schedule, init_schedule,
                                 discover_log_names, matching_log_names, next_scheduled_run, read_schedule, schedule_view)
from log_preview import FAILURE, source_identity
from log_quality import BusinessObservations
from model_agents import TOTAL_SECONDS, call_model, list_models, redact_sample, run_agents, validate_base_url
from model_credentials import key_for_url, migrate_key, store_key
from summary_agents import run_summary
from task_continuity import TaskContinuity
from project_rules import BusinessRules, read_rules, write_rules

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "predict"
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "databot.sqlite3"
SECRET_PATH = DATA_DIR / "model_api_key"
MAX_UPLOAD = 300 * 1024 * 1024
TRACEBACK = re.compile(r"Traceback \(most recent call last\):")
EXCEPTION = re.compile(r"\b([A-Za-z_][\w.]*(?:Error|Exception))\b")
LOGGER = logging.getLogger(__name__)
SCHEDULE_POLL_SECONDS = 1
ACTIVE_ANALYSIS = ('pending', 'running', 'recognizing', 'analyzing', 'rewriting', 'backing_up')
RETRYABLE_UPLOAD = ('failed', 'partial')
CANCELLED_MESSAGE = '用户停止了分析'
analysis_events = {}
analysis_events_lock = Lock()


def data_dir():
    return projects.directory(DATA_DIR, projects.current.get())


def upload_path(job_id):
    return data_dir() / f'upload_{job_id}'


def remove_upload(path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        LOGGER.warning('无法清理本机上传文件，请检查数据目录权限')


def log_dir():
    folder = LOG_DIR if projects.current.get() == projects.DEFAULT else data_dir() / 'logs'
    if folder.is_symlink():
        raise HTTPException(400, '日志目录不能使用符号链接')
    return folder


def secret_path():
    return SECRET_PATH if projects.current.get() == projects.DEFAULT else data_dir() / 'model_api_key'


def connect():
    path = DB_PATH if projects.current.get() == projects.DEFAULT else data_dir() / 'databot.sqlite3'
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_workspace():
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS analyses (
            id TEXT PRIMARY KEY, filename TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, elapsed REAL, result TEXT, error TEXT,
            trigger TEXT NOT NULL DEFAULT 'manual', archived INTEGER NOT NULL DEFAULT 0, upload_mode TEXT)""")
        columns = {column['name'] for column in db.execute('PRAGMA table_info(analyses)')}
        if 'trigger' not in columns:
            db.execute("ALTER TABLE analyses ADD COLUMN trigger TEXT NOT NULL DEFAULT 'manual'")
        if 'archived' not in columns:
            db.execute('ALTER TABLE analyses ADD COLUMN archived INTEGER NOT NULL DEFAULT 0')
        if 'upload_mode' not in columns:
            db.execute('ALTER TABLE analyses ADD COLUMN upload_mode TEXT')
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS inspection_checkpoints (
            filename TEXT PRIMARY KEY, state TEXT NOT NULL, active_job TEXT)""")
        init_schedule(db)
        schedule = read_schedule(db)
        if schedule['enabled']:
            interrupted = [row['filename'] for row in db.execute(
                "SELECT filename FROM analyses WHERE trigger='scheduled' AND status IN ("
                + ','.join('?' for _ in ACTIVE_ANALYSIS) + ') ORDER BY created_at', ACTIVE_ANALYSIS)]
            if interrupted:
                try:
                    eligible = set(discover_log_names(schedule, log_dir(), time.time()))
                except (HTTPException, OSError):
                    eligible = set()
                queued = json.loads(schedule['pending_files'])
                resume = list(dict.fromkeys(
                    [name for name in interrupted if name in eligible] + queued))
                db.execute('UPDATE inspection_schedule SET pending_files=? WHERE id=1',
                           (json.dumps(resume, ensure_ascii=False),))
        daily_backup.initialize(db)
        feishu.initialize(db)
        alerts.initialize(db)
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
        for row in db.execute("SELECT id, elapsed, result FROM analyses WHERE status='stopping'").fetchall():
            complete_analysis(db, row['id'], 'cancelled', row['elapsed'], row['result'])
        db.execute('UPDATE inspection_checkpoints SET active_job=NULL WHERE active_job IS NOT NULL')
        released_uploads = db.execute("SELECT id FROM analyses WHERE upload_mode IS NOT NULL AND status IN ('completed', 'cancelled')").fetchall()
    for row in released_uploads:
        remove_upload(upload_path(row['id']))
    profile = load_settings()['profiles']['openai']
    if profile['model'] and profile['base_url']:
        try:
            migrate_key(secret_path(), validate_base_url(profile['base_url']))
        except (OSError, ValueError):
            LOGGER.warning('无法迁移已保存的 API 密钥，请核对模型地址并重新保存密钥。')
    daily_backup.cleanup(connect, data_dir())


@asynccontextmanager
async def lifespan(_app):
    with connect() as db:
        projects.initialize(db)
    for row in projects.catalogue(DB_PATH):
        with projects.scope(row['id']):
            if row['id'] == projects.DEFAULT:
                await asyncio.to_thread(initialize_workspace)
            else:
                try:
                    if (data_dir() / 'databot.sqlite3').is_file():
                        await asyncio.to_thread(initialize_workspace)
                except (HTTPException, OSError, sqlite3.Error):
                    LOGGER.exception('无法初始化项目 %s', row['id'])
    stop = asyncio.Event()
    schedulers = [asyncio.create_task(schedule_loop(stop, action))
                  for action in (run_due_inspection, run_due_backup, run_due_alerts)]
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*schedulers)


app = FastAPI(title="DataBot 本地日志分析 Demo", lifespan=lifespan)


# Only registered IDs can select storage. The catalogue itself always uses the original database.
project_locks = WeakValueDictionary()


@app.middleware('http')
async def select_project(request, call_next):
    path = request.url.path
    catalogue = path == '/api/projects' or path.startswith('/api/projects/')
    project_id = projects.DEFAULT if catalogue else request.query_params.get('project', projects.DEFAULT)
    mutation = request.method not in ('GET', 'HEAD', 'OPTIONS')

    async def dispatch():
        try:
            if project_id != projects.DEFAULT:
                project = await asyncio.to_thread(projects.lookup, DB_PATH, project_id)
                if mutation and project['archived']:
                    raise HTTPException(409, '项目已归档，请先恢复项目')
                if not (projects.directory(DATA_DIR, project_id) / 'databot.sqlite3').is_file():
                    raise HTTPException(409, '找不到项目数据库，请检查本机目录')
        except HTTPException as exc:
            return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
        with projects.scope(project_id):
            return await call_next(request)

    # Prevent a settings save or job submission from racing the archive check.
    if mutation and (project_id != projects.DEFAULT or catalogue):
        lock_id = path.split('/')[3] if path.startswith('/api/projects/') else project_id
        async with project_locks.setdefault(lock_id, asyncio.Lock()):
            return await dispatch()
    return await dispatch()


@app.get('/api/projects')
def list_projects():
    rows = projects.catalogue(DB_PATH)
    for row in rows:
        row.update(projects.paths(row['id']))
        row['archived'] = bool(row['archived'])
        with projects.scope(row['id']):
            try:
                if row['id'] != projects.DEFAULT and not (data_dir() / 'databot.sqlite3').is_file():
                    raise OSError
                with connect() as db:
                    row.update(projects.summary(db))
                row['log_count'] = sum(1 for _ in log_files())
            except (HTTPException, OSError, sqlite3.Error):
                row['unavailable'] = True
    return rows


@app.post('/api/projects', status_code=201)
def create_project(request: projects.Create):
    folder = projects.directory(DATA_DIR, request.id)
    if request.id == projects.DEFAULT or folder.exists():
        raise HTTPException(409, '项目标识或目录已经存在，请更换标识')
    try:
        with connect() as db:
            db.execute('INSERT INTO projects (id,name,owner) VALUES (?,?,?)', (request.id, request.name, request.owner))
            folder.mkdir(parents=True, mode=0o700)
            (folder / 'logs').mkdir(mode=0o700)
            (folder / 'raw').mkdir(mode=0o700)
            with projects.scope(request.id):
                initialize_workspace()
    except sqlite3.IntegrityError:
        raise HTTPException(409, '项目名称或标识已存在') from None
    except OSError:
        raise HTTPException(409, '无法创建项目目录，请检查标识和目录权限') from None
    return request.model_dump()


@app.put('/api/projects/{project_id}')
def edit_project(project_id: str, request: projects.Details):
    try:
        with connect() as db:
            if not db.execute('UPDATE projects SET name=?, owner=? WHERE id=?',
                              (request.name, request.owner, project_id)).rowcount:
                raise HTTPException(404, '找不到该项目')
    except sqlite3.IntegrityError:
        raise HTTPException(409, '项目名称已存在') from None
    return {'id': project_id, **request.model_dump()}


class ArchiveProject(BaseModel):
    archived: bool


@app.put('/api/projects/{project_id}/archive')
def archive_project(project_id: str, request: ArchiveProject):
    if project_id == projects.DEFAULT:
        raise HTTPException(409, '默认项目不能归档')
    projects.lookup(DB_PATH, project_id)
    with projects.scope(project_id):
        if not (data_dir() / 'databot.sqlite3').is_file():
            raise HTTPException(409, '项目数据库不可用')
        if request.archived:
            with connect() as db:
                projects.check_idle(db)
    with connect() as db:
        db.execute('UPDATE projects SET archived=? WHERE id=?', (request.archived, project_id))
    return {'archived': request.archived}


def update(job_id, **fields):
    with connect() as db:
        db.execute(f"""UPDATE analyses SET {', '.join(f'{key} = ?' for key in fields)}
                       WHERE id=? AND status NOT IN ('stopping', 'cancelled')""", (*fields.values(), job_id))


def complete_analysis(db, job_id, status, elapsed, result, error=None):
    row = db.execute('SELECT status FROM analyses WHERE id=?', (job_id,)).fetchone()
    if row['status'] == 'stopping' or status == 'cancelled':
        status, error = 'cancelled', CANCELLED_MESSAGE
        saved = json.loads(result) if result else {}
        saved['agent_stage'] = 'cancelled'
        for segment in (saved.get('recognition_progress') or {}).get('segments', []):
            if segment.get('status') == 'running':
                segment.update(status='interrupted', error=error)
            elif segment.get('status') == 'pending':
                segment.update(status='unprocessed', error=error)
        result = json.dumps(saved, ensure_ascii=False)
    db.execute('UPDATE analyses SET status=?, elapsed=?, result=?, error=? WHERE id=?',
               (status, elapsed, result, error, job_id))
    return status


def track_analysis(worker):
    @wraps(worker)
    def run(job_id, *args, **kwargs):
        if stop_event.get() is not None:
            return worker(job_id, *args, **kwargs)
        event = Event()
        with analysis_events_lock:
            analysis_events[job_id] = event
        token = stop_event.set(event)
        try:
            with connect() as db:
                row = db.execute('SELECT status FROM analyses WHERE id=?', (job_id,)).fetchone()
            if row['status'] == 'stopping':
                event.set()
            return worker(job_id, *args, **kwargs)
        finally:
            stop_event.reset(token)
            with analysis_events_lock:
                if analysis_events.get(job_id) is event:
                    analysis_events.pop(job_id)
    return run


def scan_log(path, deadline=None, observations=None, error_lines=None, continuity=None, *,
             ignorable_warnings=(), ignored_warning_lines=None):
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
            if error_lines is not None:
                error_lines.append(record_line)
        elif level in ("WARNING", "WARN"):
            counts["warning"] += 1
            if ignorable_warnings and not trace and not truncated and len(record) == 1:
                message = ' '.join(head[match.end():].lstrip(' ]:：').split())
                if message in ignorable_warnings and not FAILURE.search(message):
                    ignored_warning_lines.add(record_line)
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
            if line_no % 4096 == 0:
                check_cancelled()
                if deadline is not None and time.monotonic() >= deadline:
                    raise RuntimeError('达到任务时间限制，规则扫描未完成')
            if observations is not None:
                observations.read(line_no, line)
            if continuity is not None:
                continuity.read(line_no, line)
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
    task_state: dict | None = None


@track_analysis
def process(job_id, path, delete_after, config, inspection=None):
    start = inspection.started if inspection else time.monotonic()
    deadline = start + TOTAL_SECONDS
    window = inspection.snapshot.window if inspection else None
    result = {}
    committed_status = None
    error_lines = []
    continuity = (TaskContinuity(inspection.source.name, window.first_line, inspection.task_state or {}, redact_sample)
                  if window else None)
    source_range = {**window.details(inspection.snapshot.retry), 'filename': inspection.source.name} if window else None

    independent = InspectionAudit() if window else None

    def audit(recognition, *, require_final=False):
        def is_confirmed(item):
            return (item.get('kind') == '明确错误' and item.get('evidence_verified')
                    and item.get('severity') in ('严重', '一般'))

        final_lines = {item['id']: set(item['lines']) for item in recognition.get('findings', [])
                       if is_confirmed(item)}
        confirmed = []
        for segment in recognition.get('segments', []):
            for item in segment['findings']:
                if not is_confirmed(item):
                    continue
                lines = set(item['lines'])
                if require_final:
                    lines.intersection_update(final_lines.get(item.get('finding_id'), ()))
                confirmed.append((item, lines))
        covered = {line for item, lines in confirmed for line in lines.intersection(item.get('error_lines', []))}
        required = set(error_lines)
        if independent is not None:
            required.update(independent.faults)
            # The old parser may not mark the level of a supported JSON or
            # business-status record. Accept an actual model citation of its
            # original header, never a later line added as review context.
            scanned = set(error_lines)
            refs = {ref: record.line for record in independent.faults.values()
                    if record.line not in scanned
                    for ref in (f'B{record.start_byte}', f'L{record.line}')}
            for item, lines in confirmed:
                direct = {refs[ref] for ref in item['refs'] if ref in refs}
                if len(direct) == 1 and not item.get('error_lines'):
                    covered.update(direct.intersection(lines))
        missing = sorted(required - covered)
        result['error_audit'] = {'total': len(required), 'covered': len(required) - len(missing),
                                 'missing': len(missing), 'lines': missing}
        if independent is not None:
            result['independent_audit'] = independent.view(missing)
        return missing

    def archive_findings(findings, missing):
        blocked_lines = set(missing)
        if independent is not None:
            blocked_lines.update(independent.format_issues)
        records = independent.faults | independent.format_issues if independent is not None else {}
        # The backup parser also needs these boundaries for unfamiliar headers
        # and to keep the complete independently detected traceback together.
        boundaries = {offset for record in records.values() for offset in (record.start_byte, record.end_byte)}
        grouped = [*findings, {'lines': blocked_lines}] if blocked_lines else findings
        return backup_evidence(path, data_dir() / 'evidence' / f'{job_id}.zip', grouped, deadline, identity,
                               source_range=source_range, boundaries=boundaries)

    def result_json():
        if not window:
            return json.dumps(result, ensure_ascii=False)
        display = original_coordinates(result, window)
        display['inspection'] = inspection.snapshot.window.details(inspection.snapshot.retry)
        return json.dumps(display, ensure_ascii=False)

    def finish(status, error=None):
        nonlocal committed_status
        elapsed = round(time.monotonic() - start, 2)
        if inspection:
            finish_inspection(job_id, inspection.source.name, status, elapsed, result_json(), error,
                              checkpoint=asdict(window.end) if status == 'completed' else None,
                              task_state=continuity.state_by_task,
                              notify=(status == 'completed' and result['evidence_backup']['status'] == 'completed'
                                      and bool(result['agents']['recognition']['findings'])))
        else:
            with connect() as db:
                db.execute('BEGIN IMMEDIATE')
                saved_status = complete_analysis(db, job_id, status, elapsed, result_json(), error)
            committed_status = saved_status

    try:
        check_cancelled()
        update(job_id, status="running")
        identity = source_identity(path)
        if independent is not None:
            independent.scan(path, deadline - model_agents.BACKUP_RESERVE)
            if (independent.digest != window.digest or independent.bytes_read != window.end.offset - window.begin
                    or independent.physical_lines != window.end.next_line - window.first_line):
                independent.digest = None
                raise RuntimeError('独立核对读取的原文与本轮巡检快照不一致')
        observations = BusinessObservations()
        warning_rules = frozenset((config.get('business_rules') or {}).get('ignorable_warnings', ()))
        ignored_warning_lines = set()
        result = scan_log(path, deadline, observations, error_lines, continuity,
                          ignorable_warnings=warning_rules, ignored_warning_lines=ignored_warning_lines)
        if independent is not None:
            audit({})
        if ignored_warning_lines:
            config = {**config, 'ignored_warning_lines': ignored_warning_lines}
            result['project_rule_ignored_warnings'] = len(ignored_warning_lines)
        if continuity and (continuity.links or continuity.omitted_links):
            result['task_continuity'] = {'links': continuity.links, 'omitted': continuity.omitted_links}
            config = {**config, 'prior_task_records': continuity.links}
        check_cancelled()
        config = {**config, 'alert_hints': (data_dir() / 'feishu_webhook.json').is_file(),
                  'business_findings': observations.findings(redact_sample if config['redact'] else str),
                  'related_lines': observations.related_lines()}
        result['scan_elapsed'] = round(time.monotonic() - start, 2)
        result['note'] = '规则扫描仅作辅助；两个 Agent 的分析状态见下方。'
        update(job_id, result=result_json())

        def report(stage, details):
            result['agent_stage'] = stage
            result['recognition_progress'] = details
            check_cancelled()
            update(job_id, status=stage, elapsed=round(time.monotonic() - start, 2), result=result_json())

        def report_local(overview):
            result['local_summary'] = {key: value for key, value in overview.items() if key != 'source'}

        if window:
            config = {**config, 'source_first_line': window.first_line}
        mode = config.get('mode', 'auto')
        result['automatic_selection'] = mode == 'auto'
        if mode == 'auto' and result['counts']['records'] <= 5:
            # Small groups keep all records in the preview, so indexing cannot save input.
            mode = 'raw'
        if mode in ('summary', 'auto'):
            with TemporaryDirectory(dir=data_dir(), prefix='summary_') as directory:
                agents = run_summary(path, {**config, 'mode': mode}, report, start,
                                     Path(directory) / 'index', report_local, deadline=deadline)
        else:
            agents = run_agents(path, config, report, start, deadline=deadline)
        result['agents'] = agents
        if not agents['recognition']['analysis_progress']['complete']:
            raise RuntimeError('问题分析存在未确认的问题，未确认本次结果')
        missing = audit(agents['recognition'], require_final=True)
        format_issues = len(independent.format_issues) if independent is not None else 0
        if missing or format_issues:
            agents['recognition'].update(
                complete=False, note=f'有 {len(missing)} 条故障未覆盖、{format_issues} 处原文无法核对，读取位置已保留。')
        report('backing_up', agents['recognition'])
        if source_identity(path) != identity:
            raise RuntimeError('分析期间源文件发生变化，无法确认分析和证据')
        findings = [item for segment in agents['recognition']['segments'] for item in segment['findings']]
        findings.extend(item for segment in agents['recognition']['segments']
                        for item in segment.get('excluded_findings', [])
                        if item.get('review_records') or item.get('warning_rule_matched'))
        findings.extend(item for item in agents['recognition']['findings'] if item.get('business_observation'))
        backup = archive_findings(findings, missing)
        if (missing or format_issues or any(item['lines'] for item in findings)) and not (
            backup.get('status') == 'completed' and backup.get('records', 0) > 0
            and backup.get('verified_records') == backup['records']
        ):
            raise RuntimeError('异常证据未完成归档校验，本次结果未确认')
        result['evidence_backup'] = backup
        if inspection:
            verifying = time.monotonic()
            result['agent_stage'] = 'verifying'
            verify(inspection.source, window, deadline)
            result['verification_elapsed'] = round(time.monotonic() - verifying, 2)
        if time.monotonic() >= deadline:
            raise RuntimeError('达到 10 分钟时间限制，分析任务未按时完成')
        result['agent_stage'] = 'completed' if agents['recognition']['complete'] else 'partial'
        if agents['recognition']['complete']:
            result['completed_at'] = time.time()
        status = 'completed' if agents['recognition']['complete'] else 'partial'
        finish(status)
    except AnalysisCancelled:
        finish('cancelled')
    except Exception as exc:
        if isinstance(exc, RuntimeError):
            message = str(exc)
        else:
            message = f"处理失败：{type(exc).__name__}"
        result['failure_stage'] = result.get('agent_stage', 'running')
        if result['failure_stage'] == 'backing_up' and 'evidence_backup' not in result:
            result['evidence_backup'] = {'status': 'failed', 'error': message}
        if independent is not None or error_lines:
            audit(result.get('recognition_progress') or {})
        raw_faults = set(error_lines)
        if independent is not None:
            raw_faults.update(independent.faults)
        if (raw_faults or (independent is not None and independent.format_issues)) and 'evidence_backup' not in result:
            # Retain raw evidence even if recognition never returned.
            try:
                result['evidence_backup'] = archive_findings([], raw_faults)
            except AnalysisCancelled:
                finish('cancelled')
                return
            except (RuntimeError, OSError):
                result['evidence_backup'] = {'status': 'failed', 'error': '未能保存错误原文'}
                message += '。未能保存错误原文'
        result['agent_stage'] = 'failed'
        finish('failed', message)
    finally:
        if delete_after and committed_status in ('completed', 'cancelled'):
            remove_upload(path)


def insert_job(db, job_id, filename, trigger='manual', *, upload_mode=None):
    db.execute("INSERT INTO analyses(id,filename,status,created_at,trigger,upload_mode) VALUES(?,?,?,?,?,?)",
               (job_id, filename, "pending", datetime.now(timezone.utc).isoformat(), trigger, upload_mode))


def reserve_inspection(db, filename, job_id):
    db.execute("INSERT OR IGNORE INTO inspection_checkpoints VALUES (?, '{}', NULL)", (filename,))
    return db.execute('UPDATE inspection_checkpoints SET active_job=? WHERE filename=? AND active_job IS NULL',
                      (job_id, filename)).rowcount > 0


def new_job(filename, incremental=False):
    job_id = uuid4().hex
    with connect() as db:
        if incremental:
            db.execute('BEGIN IMMEDIATE')
            if not reserve_inspection(db, filename, job_id):
                raise HTTPException(409, '这份日志已有增量巡检任务在运行')
        insert_job(db, job_id, filename)
    return job_id


def confirmed_window(checkpoint, state, outcome, verified_empty):
    if verified_empty is not None:
        return (not state.get('pending') and verified_empty.begin == verified_empty.end.offset
                and asdict(verified_empty.end) == checkpoint)
    pending = Window.from_json(state['pending']) if state.get('pending') else None
    if pending is None or asdict(pending.end) != checkpoint:
        return False
    audit = outcome.get('independent_audit') or {}
    errors = outcome.get('error_audit') or {}
    backup = outcome.get('evidence_backup') or {}
    recognition = (outcome.get('agents') or {}).get('recognition') or {}
    return (recognition.get('complete') is True and (recognition.get('analysis_progress') or {}).get('complete') is True
            and audit.get('status') == 'passed' and audit.get('digest') == pending.digest
            and audit.get('bytes') == pending.end.offset - pending.begin
            and audit.get('physical_lines') == pending.end.next_line - pending.first_line
            and audit.get('format_issues') == 0 and errors.get('missing') == 0
            and (backup.get('status') == 'empty' and errors.get('total') == 0
                 or backup.get('status') == 'completed' and backup.get('records', 0) > 0
                 and backup.get('records') == backup.get('verified_records')))


def finish_inspection(job_id, filename, status, elapsed, result, error=None, *, checkpoint=None,
                      notify=False, task_state=None, verified_empty=None):
    # Completion and checkpoint advancement are committed in the same transaction.
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        slot = db.execute('SELECT state FROM inspection_checkpoints WHERE filename=? AND active_job=?',
                          (filename, job_id)).fetchone()
        if not slot:
            return
        state = json.loads(slot['state'])
        if status == 'completed':
            outcome = json.loads(result)
            if checkpoint is None or not confirmed_window(checkpoint, state, outcome, verified_empty):
                status, error = 'failed', '本轮未通过独立核对，读取位置已保留'
                outcome.update(agent_stage='failed', failure_stage='verifying')
                result = json.dumps(outcome, ensure_ascii=False)
        status = complete_analysis(db, job_id, status, elapsed, result, error)
        if checkpoint is not None and status == 'completed':
            state.pop('pending', None)
            state.update(checkpoint=checkpoint, task_state=task_state or {})
            db.execute('UPDATE inspection_checkpoints SET state=? WHERE filename=?',
                       (json.dumps(state, ensure_ascii=False), filename))
        db.execute('UPDATE inspection_checkpoints SET active_job=NULL WHERE filename=?', (filename,))
        now = time.time()
        if status == 'completed' and notify:
            alerts.enqueue_inspection(db, job_id, now)
        stage = (json.loads(result).get('failure_stage') if result and status == 'failed' else None)
        alerts.inspection_outcome(db, job_id, filename, status, now, stage=stage, error=error)


@track_analysis
def inspect_file(job_id, path, config):
    started = time.monotonic()
    deadline = started + TOTAL_SECONDS
    result = {}
    try:
        check_cancelled()
        with connect() as db:
            row = db.execute('''SELECT c.state, a.trigger FROM inspection_checkpoints c
                                JOIN analyses a ON a.id=c.active_job WHERE c.filename=? AND c.active_job=?''',
                             (path.name, job_id)).fetchone()
        if not row:
            raise RuntimeError('巡检任务已中断')
        state = json.loads(row['state'])
        if state.get('pending'):
            result['inspection'] = Window.from_json(state['pending']).details(True)
        with TemporaryDirectory(dir=data_dir(), prefix='inspection_') as directory:
            local_path = Path(directory) / 'range.log'
            selected = snapshot(path, local_path, state, deadline)
            window = selected.window
            result['inspection'] = window.details(selected.retry)
            saved = state.get('checkpoint')
            task_state = (state.get('task_state') or {}) if (
                saved and not window.reset and saved['offset'] == window.begin
                and saved['next_line'] == window.first_line) else {}
            empty = window.begin == window.end.offset
            displaced = state.pop('pending', None) if window.reset and not selected.retry else None
            if displaced:
                state.setdefault('unavailable_ranges', []).append(displaced)
            if not empty:
                state['pending'] = asdict(window)
            if displaced or not empty:
                with connect() as db:
                    saved = db.execute('UPDATE inspection_checkpoints SET state=? WHERE filename=? AND active_job=?',
                                       (json.dumps(state), path.name, job_id))
                    if not saved.rowcount:
                        raise RuntimeError('巡检任务已中断')
                    if displaced:
                        record_inspection_failure(db, uuid4().hex, path.name, time.time(),
                                                  f'{window.reset}，旧范围仍未确认', stage='source_unavailable',
                                                  pending=displaced, trigger=row['trigger'])
                    db.execute('UPDATE analyses SET result=? WHERE id=?', (json.dumps(result, ensure_ascii=False), job_id))
            if empty:
                verify(path, window, deadline)
                check_time(deadline)
                result['inspection']['no_new_data'] = True
                result['counts'] = {'records': 0, 'error': 0, 'warning': 0, 'traceback': 0}
                result['examples'] = []
                finish_inspection(job_id, path.name, 'completed', round(time.monotonic() - started, 2),
                                  json.dumps(result, ensure_ascii=False), checkpoint=asdict(window.end),
                                  task_state=task_state, verified_empty=window)
                return
            process(job_id, local_path, False, config, Inspection(path, selected, started, task_state))
    except AnalysisCancelled:
        finish_inspection(job_id, path.name, 'cancelled', round(time.monotonic() - started, 2),
                          json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else f'增量巡检失败：{type(exc).__name__}'
        finish_inspection(job_id, path.name, 'failed', round(time.monotonic() - started, 2),
                          json.dumps({**result, 'failure_stage': 'source'}, ensure_ascii=False), message)


class AnalyzeRequest(BaseModel):
    filename: str
    mode: AnalysisMode = 'auto'
    incremental: bool = True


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
    with connect() as db:
        config['business_rules'] = read_rules(db).model_dump()
    if not config.get('model'):
        raise HTTPException(400, '请先保存模型配置')
    if provider == 'openai':
        try:
            config['api_key'] = key_for_url(secret_path(), validate_base_url(config['base_url']))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
    return config


def public_settings(config):
    url = config['profiles']['openai']['base_url'].rstrip('/')
    return {**config, 'has_api_key': bool(key_for_url(secret_path(), url))}


@app.get('/api/project-rules')
def get_project_rules():
    with connect() as db:
        return read_rules(db)


@app.put('/api/project-rules')
def save_project_rules(rules: BusinessRules):
    with connect() as db:
        write_rules(db, rules)
    return rules


@app.get('/api/settings')
def get_settings():
    return public_settings(load_settings())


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
    remote_url = profiles['openai']['base_url']
    if settings.api_key and not remote_url:
        raise HTTPException(400, '请先填写远程服务地址，再保存 API 密钥')
    if settings.api_key:
        store_key(secret_path(), remote_url, settings.api_key)
    elif settings.clear_api_key:
        secret_path().unlink(missing_ok=True)
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('model',?)", (json.dumps(config),))
    return public_settings(config)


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
        if request.provider == 'openai' and not api_key:
            api_key = key_for_url(secret_path(), base_url)
        models = await asyncio.to_thread(list_models, request.provider, base_url, api_key)
        return {'models': models}
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from None


def log_files():
    for path in log_dir().glob("*.log"):
        if not path.is_symlink() and path.is_file():
            yield path


@app.get("/api/logs")
def list_logs():
    files = []
    for path in sorted(log_files(), reverse=True):
        try:
            files.append({"name": path.name, "size": path.stat().st_size})
        except FileNotFoundError:
            continue  # A rotating log may disappear between listing and stat.
    return files


def log_path(name):
    directory = log_dir()
    path = directory / name
    if Path(name).name != name or not name.endswith('.log') or path.is_symlink() or not path.is_file() or path.resolve().parent != directory.resolve():
        raise HTTPException(400, '日志文件不存在或不允许访问')
    return path


@app.get('/api/inspection-schedule')
def get_inspection_schedule():
    with connect() as db:
        return schedule_view(db, time.time())


@app.put('/api/inspection-schedule')
def save_inspection_schedule(settings: ScheduleSettings):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if settings.enabled:
            if settings.source_mode == 'fixed':
                log_path(settings.filename)
            task_settings()
        now = time.time()
        configure_schedule(db, settings, read_schedule(db), now)
        return schedule_view(db, now)


def has_unconfirmed_lines(path, state):
    if state.get('pending') or not state.get('checkpoint'):
        return True
    saved = Checkpoint(**state['checkpoint'])
    try:
        with open_source(path) as source:
            if changed(source, saved):
                return True
            length = source.seek(0, io.SEEK_END)
            return complete_end(source, saved.offset, length, time.monotonic() + 1) > saved.offset
    except (RuntimeError, OSError):
        return True  # Let the normal inspection report read or source errors.


def claim_due_inspection(now):
    with connect() as db:
        schedule = read_schedule(db)
        if not schedule['enabled'] or (schedule['next_run_at'] > now and schedule['pending_files'] == '[]'):
            return None
        db.execute('BEGIN IMMEDIATE')
        schedule = read_schedule(db)
        if not schedule['enabled']:
            return None
        queued = json.loads(schedule['pending_files'])
        active = {row['filename']: row for row in db.execute('SELECT * FROM inspection_checkpoints')}
        next_run = schedule['next_run_at']
        if not queued and next_run <= now:
            fixed = schedule['source_mode'] == 'fixed'
            if fixed and schedule['filename'] in active and active[schedule['filename']]['active_job']:
                return None  # A manual inspection of the fixed file is still running.
            try:
                directory = log_dir()
                names = discover_log_names(schedule, directory, now)
                failure = '没有找到符合巡检规则的日志' if not names else None
            except (HTTPException, OSError):
                names, failure = [], '无法读取项目日志目录'
            next_run = next_scheduled_run(schedule, now)
            found = set(names)
            unconfirmed = (name for name, row in active.items() if name not in found and not row['active_job']
                           and json.loads(row['state']).get('pending'))
            missing = matching_log_names(schedule, unconfirmed, now)
            queued = missing + [name for name in names if fixed or has_unconfirmed_lines(
                directory / name, json.loads(active[name]['state']) if name in active else {})]
            if failure and not missing:
                job_id = uuid4().hex
                label = schedule['filename'] if fixed else (schedule['pattern'] or '日期日志')
                mark_scheduled_job(db, job_id, label, now, failure, stage='source')

        work = None
        for name in queued.copy():
            if name in active and active[name]['active_job']:
                continue
            job_id = uuid4().hex
            try:
                path = log_path(name)
            except (HTTPException, OSError) as exc:
                error = exc.detail if isinstance(exc, HTTPException) else '无法读取日志或模型配置，请检查权限'
                pending = json.loads(active[name]['state']).get('pending') if name in active else None
                if pending:
                    mark_scheduled_job(db, job_id, name, now, '旧日志找不到或暂不可读，原范围仍未确认',
                                       stage='source_unavailable', pending=pending)
                else:
                    mark_scheduled_job(db, job_id, name, now, error, stage='source')
                queued.remove(name)
                continue
            config = load_scheduled_config(db, job_id, name, now)
            if config is None:
                queued.remove(name)
                continue
            if reserve_inspection(db, name, job_id):
                mark_scheduled_job(db, job_id, name, now)
                queued.remove(name)
                work = job_id, path, config
                break
        db.execute('UPDATE inspection_schedule SET next_run_at=?, pending_files=? WHERE id=1',
                   (next_run, json.dumps(queued, ensure_ascii=False),))
        return work


def record_inspection_failure(db, job_id, filename, now, error, *, stage, pending=None, trigger='scheduled'):
    insert_job(db, job_id, filename, trigger=trigger)
    result = {'failure_stage': stage}
    if pending:
        result['inspection'] = Window.from_json(pending).details(True)
    db.execute("UPDATE analyses SET status='failed', elapsed=0, error=?, result=? WHERE id=?",
               (error, json.dumps(result, ensure_ascii=False), job_id))
    alerts.inspection_outcome(db, job_id, filename, 'failed', now, stage=stage, error=error)


def mark_scheduled_job(db, job_id, filename, now, error=None, *, stage=None, pending=None):
    if error:
        record_inspection_failure(db, job_id, filename, now, error, stage=stage, pending=pending)
    else:
        insert_job(db, job_id, filename, trigger='scheduled')
    db.execute('''UPDATE inspection_schedule SET last_started_at=?, last_filename=?, last_job_id=?
                  WHERE id=1''', (now, filename, job_id))


def load_scheduled_config(db, job_id, filename, now):
    try:
        return {**task_settings(), 'mode': 'auto'}
    except (HTTPException, OSError) as exc:
        error = exc.detail if isinstance(exc, HTTPException) else '无法读取模型配置，请检查权限'
        mark_scheduled_job(db, job_id, filename, now, error, stage='config')
        return None


def catch_up_after_retry(job_id, path):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        job = db.execute('SELECT status, result FROM analyses WHERE id=?', (job_id,)).fetchone()
        if not job or job['status'] != 'completed' or not json.loads(job['result'])['inspection']['retry']:
            return
        previous = db.execute('SELECT state, active_job FROM inspection_checkpoints WHERE filename=?',
                              (path.name,)).fetchone()
        schedule = read_schedule(db)
        if not schedule['enabled'] or not previous or previous['active_job']:
            return
        now = time.time()
        try:
            selected = discover_log_names(schedule, path.parent, now)
        except OSError:
            return
        if path.name not in selected or not has_unconfirmed_lines(path, json.loads(previous['state'])):
            return
        followup = uuid4().hex
        config = load_scheduled_config(db, followup, path.name, now)
        if config is None or not reserve_inspection(db, path.name, followup):
            return
        mark_scheduled_job(db, followup, path.name, now)
    inspect_file(followup, path, config)


def run_due_inspection():
    now = time.time()
    while work := claim_due_inspection(now):
        job_id, path, config = work
        inspect_file(job_id, path, config)
        catch_up_after_retry(job_id, path)


async def schedule_loop(stop, action):
    async def run(project_id):
        with projects.scope(project_id):
            try:
                if project_id == projects.DEFAULT or (data_dir() / 'databot.sqlite3').is_file():
                    await asyncio.to_thread(action)
            except Exception:
                LOGGER.exception('项目 %s 调度失败：%s', project_id, action.__name__)

    # A slow model call in one workspace must not delay the others.
    running = {}
    while not stop.is_set():
        try:
            for project in await asyncio.to_thread(projects.catalogue, DB_PATH, active_only=True):
                key = project['id']
                if key not in running or running[key].done():
                    running[key] = asyncio.create_task(run(key))
        except sqlite3.Error:
            LOGGER.exception('读取项目列表失败')
        try:
            await asyncio.wait_for(stop.wait(), timeout=SCHEDULE_POLL_SECONDS)
        except TimeoutError:
            pass
    await asyncio.gather(*running.values())


def run_due_backup():
    with connect() as db:
        work = daily_backup.claim(db, time.time())
    if work:
        daily_backup.run(connect, data_dir(), *work)


def run_due_alerts():
    owner = projects.lookup(DB_PATH, projects.current.get())['owner']
    alerts.run(connect, data_dir() / 'feishu_webhook.json', time.time(), owner=owner)


@app.get('/api/daily-backups')
def get_daily_backups():
    with connect() as db:
        db.execute('BEGIN')
        return daily_backup.status(db)


@app.put('/api/daily-backups')
def save_daily_backups(settings: daily_backup.BackupSettings):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        daily_backup.configure(db, settings, time.time())
        return daily_backup.status(db)


@app.post('/api/daily-backups/run', status_code=202)
def start_daily_backup():
    with connect() as db:
        job_id = daily_backup.enqueue(db, time.time())
    if job_id is None:
        raise HTTPException(409, '已有备份任务正在运行，请等待完成')
    return {'id': job_id}


@app.get('/api/daily-backups/{job_id}/archive')
def download_daily_backup(job_id: str):
    with connect() as db:
        row = db.execute("SELECT month FROM daily_backups WHERE id=? AND archive_state='retained'", (job_id,)).fetchone()
    if row:
        try:
            archive = daily_backup.archive_path(data_dir(), row['month'], job_id)
        except (OSError, RuntimeError):
            raise HTTPException(404, '无法访问日常备份目录') from None
        if archive.is_file() and not archive.is_symlink():
            return FileResponse(archive, media_type='application/zip', filename=f"databot-raw-{row['month']}.zip")
    raise HTTPException(404, '此备份已更新或不可用，请刷新后重试')


@app.post("/api/analyze", status_code=202)
async def analyze(request: AnalyzeRequest):
    config = {**task_settings(), 'mode': request.mode}
    path = log_path(request.filename)
    job_id = new_job(request.filename, request.incremental)
    if request.incremental:
        asyncio.create_task(asyncio.to_thread(inspect_file, job_id, path, config))
    else:
        asyncio.create_task(asyncio.to_thread(process, job_id, path, False, config))
    return {"id": job_id}


@app.post("/api/upload", status_code=202)
async def upload(file: UploadFile = File(...), mode: Annotated[AnalysisMode, Form()] = 'auto'):
    config = {**task_settings(), 'mode': mode}
    name = Path(file.filename or "").name
    if not name.lower().endswith((".log", ".txt")):
        raise HTTPException(400, "请选择 .log 或 .txt 文件")
    job_id = uuid4().hex
    path = upload_path(job_id)
    size = 0
    temp_path = None
    try:
        with NamedTemporaryFile(dir=data_dir(), prefix="upload_", delete=False) as temp:
            temp_path = Path(temp.name)
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, "文件超过 300 MiB")
                temp.write(chunk)
        temp_path.replace(path)
        with connect() as db:
            insert_job(db, job_id, name, upload_mode=mode)
    except BaseException:
        if temp_path:
            remove_upload(temp_path)
        remove_upload(path)
        raise
    finally:
        await file.close()
    asyncio.create_task(asyncio.to_thread(process, job_id, path, True, config))
    return {'id': job_id}


def serialize(row):
    result = dict(row)
    result["result"] = json.loads(result["result"]) if result["result"] else None
    result['archived'] = bool(result['archived'])
    mode = result.pop('upload_mode')
    result['upload_retained'] = False
    if mode is not None and result['status'] in RETRYABLE_UPLOAD and not result['archived']:
        path = upload_path(result['id'])
        result['upload_retained'] = not path.is_symlink() and path.is_file()
    return result


@app.get("/api/analyses")
def history():
    with connect() as db:
        return [serialize(row) for row in db.execute(
            "SELECT * FROM analyses WHERE archived=0 ORDER BY created_at DESC LIMIT 50")]


@app.post("/api/analyses/delete")
def delete_analyses(request: DeleteAnalysesRequest):
    ids = list(dict.fromkeys(request.ids))
    placeholders = ','.join('?' for _ in ids)
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        rows = db.execute(f'SELECT id, status, upload_mode FROM analyses WHERE archived=0 AND id IN ({placeholders})',
                          ids).fetchall()
        if len(rows) != len(ids):
            raise HTTPException(404, '部分记录已移出历史或不存在，请刷新后重试')
        if any(row['status'] not in ('completed', 'partial', 'failed', 'cancelled') for row in rows):
            raise HTTPException(409, '分析进行中，无法删除该记录')
        if db.execute(f"SELECT 1 FROM feishu_deliveries WHERE analysis_id IN ({placeholders}) AND status='sending'", ids).fetchone():
            raise HTTPException(409, '飞书发送进行中，完成后可删除分析记录')
        # A merged case can now point at a later analysis. Its older deliveries
        # still carry the original link, including links in daily digests.
        archived = db.execute(f'''UPDATE analyses SET archived=1 WHERE id IN ({placeholders}) AND (
            id IN (SELECT analysis_id FROM alert_inputs)
            OR id IN (SELECT analysis_id FROM inspection_alert_inputs)
            OR id IN (SELECT analysis_id FROM alert_cases)
            OR id IN (SELECT analysis_id FROM feishu_deliveries WHERE status IN ('sent', 'partial', 'unknown'))
            OR EXISTS (SELECT 1 FROM alert_deliveries
                       WHERE status <> 'cancelled' AND instr(text, '?analysis=' || analyses.id) > 0)
            )''', ids).rowcount
        deleted = db.execute(f'DELETE FROM analyses WHERE archived=0 AND id IN ({placeholders})', ids).rowcount
    for row in rows:
        if row['upload_mode'] is not None:
            remove_upload(upload_path(row['id']))
    return {'deleted': deleted, 'archived': archived}


@app.get("/api/analyses/{job_id}")
def get_analysis(job_id: str):
    with connect() as db:
        row = db.execute("SELECT * FROM analyses WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "分析任务不存在")
    return serialize(row)


@app.post('/api/analyses/{job_id}/retry-upload', status_code=202)
async def retry_upload(job_id: str):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT id, status, upload_mode FROM analyses WHERE id=? AND archived=0', (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, '分析任务不存在')
        if row['upload_mode'] is None or row['status'] not in RETRYABLE_UPLOAD:
            raise HTTPException(409, '仅失败或部分完成的上传任务可以重新分析')
        path = upload_path(row['id'])
        if path.is_symlink() or not path.is_file():
            raise HTTPException(404, '找不到保留的原文，请重新上传日志')
        config = {**task_settings(), 'mode': row['upload_mode']}
        db.execute("UPDATE analyses SET status='pending', created_at=?, elapsed=NULL, result=NULL, error=NULL WHERE id=?",
                   (datetime.now(timezone.utc).isoformat(), job_id))
    asyncio.create_task(asyncio.to_thread(process, job_id, path, True, config))
    return {'id': job_id}


@app.post('/api/analyses/{job_id}/stop')
def stop_analysis(job_id: str):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT status FROM analyses WHERE id=?', (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, '分析任务不存在')
        status = row['status']
        if status in ACTIVE_ANALYSIS:
            status = 'stopping'
            db.execute("UPDATE analyses SET status='stopping' WHERE id=?", (job_id,))
    if status == 'stopping':
        with analysis_events_lock:
            event = analysis_events.get(job_id)
            if event is not None:
                event.set()
    return {'status': status}


@app.get('/api/analyses/{job_id}/evidence')
def download_evidence(job_id: str):
    row = get_analysis(job_id)
    backup = (row['result'] or {}).get('evidence_backup', {})
    path = data_dir() / 'evidence' / f'{row["id"]}.zip'
    if backup.get('status') != 'completed' or not path.is_file():
        raise HTTPException(404, '该记录没有已完成的证据备份')
    return FileResponse(path, media_type='application/zip', filename=f'databot-evidence-{job_id}.zip')


@app.get('/api/analyses/{job_id}/findings/{finding_id}/evidence')
def download_finding_evidence(job_id: str, finding_id: str):
    row = get_analysis(job_id)
    result = row['result'] or {}
    findings = (result.get('agents') or {}).get('recognition', {}).get('findings', [])
    finding = next((item for item in findings if item.get('id') == finding_id and item.get('evidence_verified')), None)
    path = data_dir() / 'evidence' / f'{row["id"]}.zip'
    if not finding or (result.get('evidence_backup') or {}).get('status') != 'completed' or not path.is_file():
        raise HTTPException(404, '该异常的证据不存在或已删除')
    try:
        with ZipFile(path) as source:
            manifest = json.loads(source.read('manifest.json'))
            lines = set(finding.get('lines', []))
            records = [record for record in manifest['records'] if lines.intersection(record['cited_lines'])]
            if not records or not lines.issubset({line for record in records for line in record['cited_lines']}):
                raise ValueError('missing evidence')
            output = io.BytesIO()
            with ZipFile(output, 'w') as archive:
                for record in records:
                    archive.writestr(record['file'], source.read(record['file']))
                archive.writestr('manifest.json', json.dumps({**manifest, 'records': records}, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, BadZipFile):
        raise HTTPException(404, '无法读取该异常的完整证据') from None
    return Response(output.getvalue(), media_type='application/zip',
                    headers={'Content-Disposition': f'attachment; filename="databot-{job_id}-{finding_id}.zip"'})


@app.get('/api/feishu/settings')
def get_feishu_settings():
    return feishu_settings_operation(feishu_profiles.list_profiles)


def feishu_settings_operation(action, *args):
    try:
        return action(data_dir() / 'feishu_webhook.json', *args)
    except feishu_profiles.ProfileMissing as exc:
        raise HTTPException(404, str(exc)) from None
    except feishu_profiles.ProfileConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except OSError:
        raise HTTPException(500, '无法读写飞书配置，请检查本机数据目录权限') from None


@app.post('/api/feishu/settings', status_code=201)
def create_feishu_profile(request: feishu_profiles.ProfileDraft):
    return feishu_settings_operation(feishu_profiles.add_profile, request, feishu.validate_webhook)


@app.put('/api/feishu/settings/{profile_id}')
def update_feishu_profile(profile_id: str, request: feishu_profiles.ProfileEdit):
    return feishu_settings_operation(feishu_profiles.update_profile, profile_id, request, feishu.validate_webhook)


@app.post('/api/feishu/settings/{profile_id}/restore')
def restore_feishu_profile(profile_id: str, request: feishu_profiles.Revision):
    return feishu_settings_operation(feishu_profiles.restore_profile, profile_id, request.revision)


def prepare_feishu_preview(job_id, request):
    row = get_analysis(job_id)
    if row['archived']:
        raise HTTPException(409, '该结果已归档，可从原链接查看')
    settings = feishu_settings_operation(feishu_profiles.eligible_profile, request.profile_id)
    try:
        owner = projects.lookup(DB_PATH, projects.current.get())['owner']
        messages = alerts.manual_messages(row, settings['project'], request.redact, data_dir() / 'evidence', owner=owner)
        return settings, feishu.preview(job_id, settings, request.redact, messages)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get('/api/analyses/{job_id}/feishu/history')
def feishu_history(job_id: str):
    with connect() as db:
        return [dict(row) for row in db.execute('''SELECT id, target_group, created_at, redact, status, error
            FROM feishu_deliveries WHERE analysis_id=? ORDER BY created_at DESC LIMIT 20''', (job_id,))]


@app.post('/api/analyses/{job_id}/feishu/preview')
def preview_feishu(job_id: str, request: feishu.PreviewRequest):
    return prepare_feishu_preview(job_id, request)[1]


@app.post('/api/analyses/{job_id}/feishu/send')
def send_feishu(job_id: str, request: feishu.SendRequest):
    settings, preview = prepare_feishu_preview(job_id, request)
    if not preview['configured']:
        raise HTTPException(400, '请先保存飞书机器人配置')
    if not compare_digest(preview['preview_id'], request.preview_id):
        raise HTTPException(409, '消息内容或目标群已变更，请重新预览后发送')
    with connect() as db:
        delivery_id = feishu.reserve(db, job_id, settings['group'], request.redact)
    if not delivery_id:
        raise HTTPException(409, '该记录已移除或正在发送，请刷新后重试')
    sent = 0
    total = len(preview['messages'])
    for message in preview['messages']:
        if sent:
            # Pace a burst of manual messages to the same Feishu bot.
            time.sleep(1)
        status, error = feishu.deliver(settings, message)
        if status != 'sent':
            if total > 1:
                error = f'已发送 {sent}/{total} 条。第 {sent + 1} 条：{error}。后续消息未发送。'
            if sent and status == 'failed':
                status = 'partial'
            break
        sent += 1
    with connect() as db:
        db.execute('UPDATE feishu_deliveries SET status=?, error=? WHERE id=?', (status, error, delivery_id))
    return {'id': delivery_id, 'status': status, 'error': error, 'sent': sent, 'total': total}


class RecoveryRequest(BaseModel):
    occurrences: int = Field(ge=1)


@app.get('/api/alerts')
def get_alerts():
    with connect() as db:
        config = alerts.settings(db)
        profile = alerts.read_profile(data_dir() / 'feishu_webhook.json', config['profile_id'])
        return alerts.view(db, profile)


@app.put('/api/alerts')
def save_alerts(request: alerts.AlertSettings):
    profile = None
    if request.profile_id:
        profile = feishu_settings_operation(feishu_profiles.eligible_profile, request.profile_id)
        if profile['revision'] != request.profile_revision:
            raise HTTPException(409, '飞书配置已变化，请刷新后重新确认')
    try:
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            alerts.configure(db, request, profile, time.time())
            return alerts.view(db, profile)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post('/api/alerts/{case_id}/recover')
def recover_alert(case_id: str, request: RecoveryRequest):
    try:
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            alerts.recover(db, case_id, request.occurrences, time.time())
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {'recovered': True}


@app.post('/api/alert-deliveries/{delivery_id}/retry')
def retry_alert_delivery(delivery_id: str):
    try:
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            alerts.retry(db, delivery_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {'pending': True}
