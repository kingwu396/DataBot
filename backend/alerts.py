"""Persistent alert cases and a delivery queue independent of the analysis deadline."""

import hashlib
import json
import re
from datetime import datetime
from functools import cache
from itertools import batched
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from pydantic import BaseModel, Field

import feishu
import feishu_profiles
from evidence import EXPORT_FAILURE, LEVEL, START
from inspection_schedule import TIME_ZONE, next_daily_run
from log_preview import IDENTIFIER

LEVELS = {'提示': 0, '一般': 1, '严重': 2}
HEADER = re.compile(r'([\w.\-/]+)\[line:(\d+)\]\s*(?:INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL)\s*:\s*(.+)', re.I)
WARNING = re.compile(r'\]\s*WARN(?:ING)?\s*:', re.I)
VARIABLE = re.compile(r'(\b(?:request[_ -]?id|task[_ -]?id|uuid|trace[_ -]?id)\s*[=:]\s*)[\w-]+', re.I)
WINDOW_MINUTES = 60
DIGEST_ITEMS = 8
MAX_MESSAGE_LINES = 12


class AlertSettings(BaseModel):
    enabled: bool = False
    profile_id: str = Field(default='', max_length=32)
    profile_revision: int | None = Field(default=None, ge=1)
    window_minutes: int = Field(default=WINDOW_MINUTES, ge=1, le=1440)
    digest_time: str = Field(default='09:00', pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')
    redact: bool = True


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS alert_settings (
        id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL,
        profile_id TEXT NOT NULL, profile_revision INTEGER, target TEXT,
        window_minutes INTEGER NOT NULL, digest_time TEXT NOT NULL,
        redact INTEGER NOT NULL, next_digest_at REAL)''')
    db.execute('''INSERT OR IGNORE INTO alert_settings (id, enabled, profile_id, window_minutes, digest_time, redact)
        VALUES (1,0,'',?,'09:00',1)''', (WINDOW_MINUTES,))
    db.execute('''CREATE TABLE IF NOT EXISTS alert_inputs (
        analysis_id TEXT PRIMARY KEY, target TEXT NOT NULL, discovered_at REAL NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS alert_cases (
        id TEXT PRIMARY KEY, target TEXT NOT NULL, fingerprint TEXT NOT NULL,
        project TEXT NOT NULL, target_group TEXT NOT NULL, severity TEXT NOT NULL,
        first_at REAL NOT NULL, latest_at REAL NOT NULL, recovered_at REAL,
        occurrences INTEGER NOT NULL, pending_count INTEGER NOT NULL, due_at REAL,
        summary TEXT NOT NULL, next_step TEXT NOT NULL, log_time TEXT NOT NULL,
        analysis_id TEXT NOT NULL, evidence_id TEXT NOT NULL)''')
    db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS alert_open_case
        ON alert_cases(target, fingerprint) WHERE recovered_at IS NULL''')
    db.execute('''CREATE TABLE IF NOT EXISTS alert_deliveries (
        id TEXT PRIMARY KEY, case_id TEXT, target TEXT NOT NULL, target_group TEXT NOT NULL,
        kind TEXT NOT NULL, created_at REAL NOT NULL, attempted_at REAL, attempts INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL, error TEXT, text TEXT NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS alert_delivery_pending ON alert_deliveries(target,status,created_at)')
    db.execute("UPDATE alert_deliveries SET status='unknown', error='服务发送时重启，请先在飞书群内核实' WHERE status='sending'")


def settings(db):
    return db.execute('SELECT * FROM alert_settings WHERE id=1').fetchone()


def destination_key(profile):
    if profile.get('kind') == 'app':
        binding = [profile['id'], 'app', profile['app_id'], profile['chat_id'], profile['project'], profile['group']]
    else:
        binding = [profile[key] for key in ('id', 'webhook', 'project', 'group')]
    return hashlib.sha256(json.dumps(binding, ensure_ascii=False).encode()).hexdigest()


def configure(db, new, profile, now):
    previous = settings(db)
    target = destination_key(profile) if profile else None
    if new.enabled and not target:
        raise ValueError('请先选择已保存的飞书机器人')
    next_digest = None
    if target:
        same_schedule = previous['target'] == target and previous['digest_time'] == new.digest_time
        next_digest = previous['next_digest_at'] if same_schedule else None
        if next_digest is None:
            next_digest = next_daily_run(new.digest_time, now)
    db.execute('''UPDATE alert_settings SET enabled=?, profile_id=?, profile_revision=?,
        target=?, window_minutes=?, digest_time=?, redact=?, next_digest_at=? WHERE id=1''',
        (new.enabled, new.profile_id, new.profile_revision, target, new.window_minutes,
         new.digest_time, new.redact, next_digest))


def profile_problem(config, profile):
    if (profile is None or profile['revision'] != config['profile_revision']
            or destination_key(profile) != config['target']):
        return '飞书配置已变更，请核对目标群并重新保存自动告警设置。'
    return None


def view(db, profile):
    config = settings(db)
    cases = [dict(row) for row in db.execute('''SELECT id, project, target_group, severity, first_at,
        latest_at, recovered_at, occurrences, pending_count, due_at, summary, next_step, log_time,
        analysis_id, evidence_id,
        target IS (SELECT target FROM alert_settings) AS current_target
        FROM alert_cases ORDER BY recovered_at IS NOT NULL, latest_at DESC''')]
    deliveries = [dict(row) for row in db.execute('''SELECT id, case_id, target_group, kind, created_at,
        attempted_at, attempts, status, error, target IS (SELECT target FROM alert_settings) AS current_target
        FROM alert_deliveries ORDER BY created_at DESC, rowid DESC LIMIT 40''')]
    return {**AlertSettings(**dict(config)).model_dump(), 'timezone': TIME_ZONE.key,
            'next_digest_at': config['next_digest_at'] if config['enabled'] else None,
            'problem': profile_problem(config, profile) if config['enabled'] else None,
            'cases': cases, 'deliveries': deliveries}


def enqueue_inspection(db, job_id, now):
    config = settings(db)
    if config['enabled']:
        db.execute('INSERT OR IGNORE INTO alert_inputs VALUES (?,?,?)', (job_id, config['target'], now))


def normalized(value):
    text = IDENTIFIER.sub(b'[ID]', feishu.redact(value).encode()).decode()
    text = VARIABLE.sub(r'\1[ID]', text)
    return ' '.join(text.casefold().split())


def fingerprint(item):
    # Ignore the timestamp and log level, preserving location and error wording.
    # Distinct failures reported at a shared logging statement need separate cases.
    header = HEADER.search(item.get('evidence', ''))
    if item.get('event_key'):
        filename, line, message = item['event_key'].split(':', 2)
        key = (filename, int(line), normalized(message))
    elif header:
        filename, line, message = header.groups()
        key = (filename, int(line), normalized(message))
    else:
        key = ('summary', normalized(item['summary']))
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()


def candidates(result, should_redact):
    agents = result.get('agents') or {}
    recognition = agents.get('recognition') or {}
    if not recognition.get('complete') or (result.get('evidence_backup') or {}).get('status') != 'completed':
        return {}
    advice = {entry['finding_id']: entry['next_step'] for entry in agents.get('analysis_report', {}).get('issues', [])}
    advice.update({entry['id']: entry['next_step'] for entry in agents.get('brief', [])})
    groups = {}
    for item in recognition.get('findings', []):
        severity = item.get('severity')
        evidence = item.get('evidence', '')
        expected_kind = '普通提示' if severity == '提示' else '明确错误'
        if (severity not in LEVELS or item['kind'] != expected_kind or not item.get('evidence_verified')
                or not re.fullmatch(r'F\d+', item['id'])):
            continue
        if item.get('review_status') == '待确认' and not (
            item['kind'] == '明确错误' and (item.get('error_record_count') or EXPORT_FAILURE.search(evidence))
        ):
            continue
        if severity == '提示' and not WARNING.search(evidence):
            continue
        events = set(item.get('event_ids', []))
        if not events:
            continue
        key = fingerprint(item)
        stamp = feishu.LOG_TIME.search(evidence)
        current = groups.get(key)
        if current:
            events |= current['events']
            if LEVELS[current['severity']] > LEVELS[severity]:
                current['events'] = events
                continue
        groups[key] = {'severity': severity, 'events': events, 'evidence_id': item['id'],
                       'summary': feishu.plain_field(item['summary'], 240, should_redact),
                       'next_step': feishu.plain_field(advice.get(item['id'], '核对证据编号对应的日志记录。'), 160, should_redact),
                       'log_time': stamp[1] if stamp else '原文未提供时间'}
    return groups


def clock_text(timestamp):
    return datetime.fromtimestamp(timestamp, TIME_ZONE).strftime('%m-%d %H:%M:%S')


def evidence_record_levels(path):
    levels = {}
    try:
        with ZipFile(path) as archive:
            for record in json.loads(archive.read('manifest.json'))['records']:
                with archive.open(record['file']) as source:
                    header = source.read(400).partition(b'\n')[0].decode('utf-8', errors='replace')
                level = LEVEL.search(header) if START.match(header) else None
                for line in record['cited_lines']:
                    levels[line] = (record['record_line'], level[1].upper() if level else None)
    except (OSError, BadZipFile, KeyError, ValueError):
        return {}
    return levels


def evidence_notes(result, evidence_dir, job_id):
    findings = (result.get('agents') or {}).get('recognition', {}).get('findings', [])
    levels = evidence_record_levels(evidence_dir / f'{job_id}.zip')
    notes = {}
    for item in findings:
        lines = sorted(set(item.get('lines', [])))
        fields = [f"异常类型：{item['kind']}"]
        if lines:
            listing = '、'.join(str(line) for line in lines[:MAX_MESSAGE_LINES])
            if len(lines) > MAX_MESSAGE_LINES:
                listing += f' 等 {len(lines)} 行，完整行号见巡检结果'
            fields.append(f'证据原文行号：{listing}')
        if lines and all(line in levels for line in lines):
            records = dict(levels[line] for line in lines)
            errors = sum(level == 'ERROR' for level in records.values())
            fields.append(f'引用 ERROR：{errors} 条')
        elif 'error_record_count' in item:
            # Legacy evidence may be unavailable. Its stored total includes CRITICAL and FATAL.
            fields.append(f"引用报错记录：{item['error_record_count']} 条（ERROR 条数未核验）")
        else:
            fields.append('引用 ERROR：条数未核验')
        notes[item['id']] = '\n'.join(fields) + '\n'
    return notes


def issue_text(case, evidence_note):
    text = (f"异常时间：{case['log_time']}\n问题：{case['summary']}\n"
            f"{evidence_note(case)}排查建议：{case['next_step']}\n"
            f"证据编号：{case['analysis_id'][:12]}/{case['evidence_id']}")
    link = feishu.result_link(case['analysis_id'], case['evidence_id'])
    return text + (f"\n查看巡检结果：{link}" if link else '')


def alert_text(kind, case, evidence_note):
    title = {'severe': '严重告警', 'general': '一般告警', 'upgrade': '告警升级'}[kind]
    text = (f"DataBot {title}\n项目：{case['project']}\n级别：{case['severity']}\n"
            f"累计引用 {case['occurrences']} 条；最近发现 {clock_text(case['latest_at'])}（北京时间）\n\n"
            f"{issue_text(case, evidence_note)}")
    if kind == 'general':
        text += f"\n本窗口新增引用 {case['pending_count']} 条。"
    return text


def digest_text(hints, evidence_note):
    text = (f"DataBot 每日提示摘要\n项目：{hints[0]['project']}\n"
            f"{len(hints)} 类提示，新增引用 {sum(row['pending_count'] for row in hints)} 条。")
    for row in hints[:DIGEST_ITEMS]:
        text += f"\n\n{issue_text(row, evidence_note)}\n新增引用 {row['pending_count']} 条。"
    if len(hints) > DIGEST_ITEMS:
        text += '\n\n其余提示可在 DataBot 的告警记录查看。'
    return text


def redact_delivery(text):
    # Keep program-generated links while redacting any URLs in log-derived fields.
    parts = re.split(r'(http://127\.0\.0\.1:5173/\?analysis=[0-9a-f]{32}&finding=F[0-9]+(?:&project=[a-z][a-z0-9_-]{0,31})?)', text)
    return ''.join(part if index % 2 else feishu.redact(part) for index, part in enumerate(parts))


def manual_messages(row, project, should_redact, evidence_dir):
    if row['status'] != 'completed':
        raise ValueError('请选择已完成的分析结果')
    result = row['result'] or {}
    findings = sorted(candidates(result, should_redact).values(), key=lambda finding: -LEVELS[finding['severity']])
    if not findings:
        raise ValueError('这条结果没有符合告警规则且已归档证据的问题')
    notes = evidence_notes(result, evidence_dir, row['id'])

    def note_for(case):
        return notes[case['evidence_id']]

    latest_at = result.get('completed_at')
    if latest_at is None:
        latest_at = datetime.fromisoformat(row['created_at']).timestamp() + (row['elapsed'] or 0)
    project = feishu.plain_field(project, 80, should_redact)
    messages, hints = [], []
    for finding in findings:
        count = len(finding['events'])
        case = {**finding, 'analysis_id': row['id'], 'project': project, 'latest_at': latest_at,
                'occurrences': count, 'pending_count': count}
        if case['severity'] == '提示':
            hints.append(case)
        else:
            messages.append(alert_text('severe' if case['severity'] == '严重' else 'general', case, note_for))
    messages.extend(digest_text(batch, note_for) for batch in batched(hints, DIGEST_ITEMS))
    return [redact_delivery(text) for text in messages] if should_redact else messages


def queue(db, kind, case, now, text):
    db.execute('''INSERT INTO alert_deliveries
        (id,case_id,target,target_group,kind,created_at,status,text) VALUES (?,?,?,?,?,?,'pending',?)''',
        (uuid4().hex, case.get('id'), case['target'], case['target_group'], kind, now, text))


def record_case(db, config, profile, key, finding, job_id, now, evidence_note):
    previous = db.execute('''SELECT * FROM alert_cases WHERE target=? AND fingerprint=? AND recovered_at IS NULL''',
                          (config['target'], key)).fetchone()
    values = dict(previous) if previous else {
        'id': uuid4().hex, 'target': config['target'], 'fingerprint': key,
        'project': feishu.plain_field(profile['project'], 80, config['redact']), 'target_group': profile['group'],
        'first_at': now, 'recovered_at': None, 'occurrences': 0, 'pending_count': 0, 'due_at': None,
    }
    severity = finding['severity']
    upgrade = previous is not None and LEVELS[severity] > LEVELS[previous['severity']]
    if previous and LEVELS[previous['severity']] > LEVELS[severity]:
        severity = previous['severity']
    values.update(latest_at=now, occurrences=values['occurrences'] + len(finding['events']))
    if not previous or LEVELS[finding['severity']] >= LEVELS[previous['severity']]:
        values.update(severity=severity, analysis_id=job_id,
                      **{key: finding[key] for key in ('summary', 'next_step', 'log_time', 'evidence_id')})
    if upgrade or (not previous and severity == '严重'):
        values.update(pending_count=0, due_at=None)
        if upgrade:
            db.execute("""UPDATE alert_deliveries SET status='cancelled'
                WHERE case_id=? AND kind='general' AND status IN ('pending','failed')""", (values['id'],))
        kind = 'upgrade' if upgrade else 'severe'
        queue(db, kind, values, now, alert_text(kind, values, evidence_note))
    elif severity != '严重':
        values['pending_count'] += len(finding['events'])
        if severity == '一般' and values['due_at'] is None:
            values['due_at'] = now + config['window_minutes'] * 60
    db.execute('''INSERT INTO alert_cases (id,target,fingerprint,project,target_group,severity,first_at,latest_at,
        recovered_at,occurrences,pending_count,due_at,summary,next_step,log_time,analysis_id,evidence_id)
        VALUES (:id,:target,:fingerprint,:project,:target_group,:severity,:first_at,:latest_at,:recovered_at,
        :occurrences,:pending_count,:due_at,:summary,:next_step,:log_time,:analysis_id,:evidence_id)
        ON CONFLICT (id) DO UPDATE SET severity=excluded.severity, latest_at=excluded.latest_at,
        occurrences=excluded.occurrences, pending_count=excluded.pending_count, due_at=excluded.due_at,
        summary=excluded.summary, next_step=excluded.next_step, log_time=excluded.log_time,
        analysis_id=excluded.analysis_id, evidence_id=excluded.evidence_id''', values)


def collect(db, config, profile, evidence_note):
    rows = db.execute('''SELECT i.*, a.result FROM alert_inputs i
        JOIN analyses a ON a.id=i.analysis_id WHERE i.target=? ORDER BY i.discovered_at,i.rowid LIMIT 20''',
                      (config['target'],)).fetchall()
    for row in rows:
        result = json.loads(row['result'])
        queue_general(db, config['target'], row['discovered_at'], evidence_note)
        for key, finding in candidates(result, config['redact']).items():
            record_case(db, config, profile, key, finding, row['analysis_id'], row['discovered_at'], evidence_note)
        db.execute('DELETE FROM alert_inputs WHERE analysis_id=?', (row['analysis_id'],))


def queue_general(db, target, now, evidence_note):
    for row in db.execute('''SELECT * FROM alert_cases WHERE target=? AND recovered_at IS NULL
        AND due_at<=? ORDER BY due_at''', (target, now)).fetchall():
        queue(db, 'general', dict(row), now, alert_text('general', row, evidence_note))
        db.execute('UPDATE alert_cases SET pending_count=0, due_at=NULL WHERE id=?', (row['id'],))


def queue_due(db, config, now, evidence_note):
    target = config['target']
    queue_general(db, target, now, evidence_note)
    if config['next_digest_at'] > now:
        return
    hints = db.execute('''SELECT * FROM alert_cases WHERE target=? AND severity='提示'
        AND pending_count>0 ORDER BY latest_at DESC''', (target,)).fetchall()
    if hints:
        queue(db, 'digest', {'target': target, 'target_group': hints[0]['target_group']}, now,
              digest_text(hints, evidence_note))
        db.executemany('UPDATE alert_cases SET pending_count=0 WHERE id=?', [(row['id'],) for row in hints])
    db.execute('UPDATE alert_settings SET next_digest_at=? WHERE id=1', (next_daily_run(config['digest_time'], now),))


def claim_delivery(db, config, now):
    row = db.execute('''SELECT * FROM alert_deliveries WHERE target=? AND status='pending'
        ORDER BY CASE kind WHEN 'severe' THEN 0 WHEN 'upgrade' THEN 0 ELSE 1 END, created_at,rowid LIMIT 1''',
                     (config['target'],)).fetchone()
    if row:
        db.execute("""UPDATE alert_deliveries SET status='sending', attempted_at=?, attempts=attempts+1
            WHERE id=?""", (now, row['id']))
    return row


def run(connect, config_path, now):
    with connect() as db:
        config = settings(db)
        if not config['enabled']:
            return
        db.execute('BEGIN IMMEDIATE')
        config = settings(db)
        if not config['enabled']:
            return
        profile = read_profile(config_path, config['profile_id'])
        if profile_problem(config, profile):
            return
        @cache
        def notes_for(job_id):
            analysis = db.execute('SELECT result FROM analyses WHERE id=?', (job_id,)).fetchone()
            if not analysis or not analysis['result']:
                return {}
            return evidence_notes(json.loads(analysis['result']), config_path.parent / 'evidence', job_id)

        def evidence_note(case):
            return notes_for(case['analysis_id']).get(case['evidence_id'], '')

        collect(db, config, profile, evidence_note)
        queue_due(db, config, now, evidence_note)
        work = claim_delivery(db, config, now)
    if work:
        text = redact_delivery(work['text']) if config['redact'] else work['text']
        status, error = feishu.deliver(profile, text)
        with connect() as db:
            db.execute("UPDATE alert_deliveries SET status=?, error=? WHERE id=? AND status='sending'",
                       (status, error, work['id']))


def read_profile(path, profile_id):
    if profile_id:
        try:
            return feishu_profiles.eligible_profile(path, profile_id)
        except (OSError, ValueError):
            return None
    return None


def recover(db, case_id, expected_count, now):
    case = db.execute('SELECT * FROM alert_cases WHERE id=?', (case_id,)).fetchone()
    if case is None:
        raise LookupError('告警已不存在，请刷新页面')
    if case['recovered_at'] is not None or case['occurrences'] != expected_count:
        raise ValueError('告警已变化，请刷新后核对再确认')
    if db.execute('''SELECT 1 FROM alert_inputs WHERE target=?
        AND EXISTS (SELECT 1 FROM alert_settings WHERE enabled AND target=?)''',
                  (case['target'], case['target'])).fetchone():
        raise ValueError('该目标还有巡检结果待处理，请刷新后再确认恢复')
    if db.execute("SELECT 1 FROM alert_deliveries WHERE case_id=? AND status='sending'", (case_id,)).fetchone():
        raise ValueError('告警正在发送，请等发送结果返回后再确认恢复')
    history = {row['status'] for row in db.execute('SELECT status FROM alert_deliveries WHERE case_id=?', (case_id,))}
    db.execute("UPDATE alert_deliveries SET status='cancelled' WHERE case_id=? AND status='pending'", (case_id,))
    db.execute('UPDATE alert_cases SET recovered_at=?, pending_count=0, due_at=NULL WHERE id=?', (now, case_id))
    if 'sent' in history:
        before = ''
    elif 'unknown' in history:
        before = '\n此前告警送达状态未确认。'
    else:
        before = '\n此前无已送达的单独告警。'
    text = (f"DataBot 已人工确认恢复\n项目：{case['project']}\n问题：{case['summary']}\n"
            f"确认时间：{clock_text(now)}（北京时间）\n累计引用 {case['occurrences']} 条\n"
            f"证据编号：{case['analysis_id'][:12]}/{case['evidence_id']}{before}")
    link = feishu.result_link(case['analysis_id'], case['evidence_id'])
    if link:
        text += f'\n查看巡检结果：{link}'
    queue(db, 'recovery', dict(case), now, text=text)


def retry(db, delivery_id):
    config = settings(db)
    if not config['enabled']:
        raise ValueError('请先启用自动告警')
    updated = db.execute("""UPDATE alert_deliveries SET status='pending',error=NULL
        WHERE id=? AND target=? AND status='failed' AND (kind='recovery' OR NOT EXISTS (
            SELECT 1 FROM alert_cases WHERE id=case_id AND recovered_at IS NOT NULL))""",
                         (delivery_id, config['target']))
    if not updated.rowcount:
        raise ValueError('只有当前目标中明确发送失败且仍适用的消息可以重试')
