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
from analysis_output import ANALYSIS_STAGES, impact_record
from evidence import EXPORT_FAILURE, LEVEL, START
from inspection_schedule import TIME_ZONE, next_daily_run
from log_preview import IDENTIFIER

LEVELS = {'提示': 0, '一般': 1, '严重': 2}
HEADER = re.compile(r'([\w.\-/]+)\[line:(\d+)\]\s*(?:INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL)\s*:\s*(.+)', re.I)
WARNING = re.compile(r'\]\s*WARN(?:ING)?\s*:', re.I)
VARIABLE = re.compile(r'(\b(?:request[_ -]?id|task[_ -]?id|uuid|trace[_ -]?id)\s*[=:]\s*)[\w-]+', re.I)
WINDOW_MINUTES = 60
SEVERE_REPEAT_MINUTES = 60
DIGEST_ITEMS = 8
MAX_MESSAGE_LINES = 12
INSPECTION_REMINDER_SECONDS = 4 * 3600
SEVERE_KINDS = ('severe', 'severe_repeat', 'upgrade')


class AlertSettings(BaseModel):
    enabled: bool = False
    profile_id: str = Field(default='', max_length=32)
    profile_revision: int | None = Field(default=None, ge=1)
    window_minutes: int = Field(default=WINDOW_MINUTES, ge=1, le=1440)
    severe_repeat_minutes: int = Field(default=SEVERE_REPEAT_MINUTES, ge=1, le=1440)
    digest_time: str = Field(default='09:00', pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')
    redact: bool = True


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS alert_settings (
        id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL,
        profile_id TEXT NOT NULL, profile_revision INTEGER, target TEXT,
        window_minutes INTEGER NOT NULL, digest_time TEXT NOT NULL,
        redact INTEGER NOT NULL, next_digest_at REAL,
        severe_repeat_minutes INTEGER NOT NULL DEFAULT 60)''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(alert_settings)')}
    if 'severe_repeat_minutes' not in columns:
        db.execute('ALTER TABLE alert_settings ADD COLUMN severe_repeat_minutes INTEGER NOT NULL DEFAULT 60')
    db.execute('''INSERT OR IGNORE INTO alert_settings (id, enabled, profile_id, window_minutes, digest_time, redact)
        VALUES (1,0,'',?,'09:00',1)''', (WINDOW_MINUTES,))
    db.execute('''CREATE TABLE IF NOT EXISTS alert_inputs (
        analysis_id TEXT PRIMARY KEY, target TEXT NOT NULL, discovered_at REAL NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS inspection_alert_throttle (
        target TEXT NOT NULL, filename TEXT NOT NULL, reason TEXT NOT NULL, notified_at REAL NOT NULL,
        PRIMARY KEY (target, filename, reason))''')
    db.execute('''CREATE TABLE IF NOT EXISTS inspection_alert_inputs (
        analysis_id TEXT PRIMARY KEY, target TEXT NOT NULL, filename TEXT NOT NULL,
        reason TEXT NOT NULL, discovered_at REAL NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS alert_cases (
        id TEXT PRIMARY KEY, target TEXT NOT NULL, fingerprint TEXT NOT NULL,
        project TEXT NOT NULL, target_group TEXT NOT NULL, severity TEXT NOT NULL,
        first_at REAL NOT NULL, latest_at REAL NOT NULL, recovered_at REAL,
        occurrences INTEGER NOT NULL, pending_count INTEGER NOT NULL, due_at REAL,
        summary TEXT NOT NULL, next_step TEXT NOT NULL, log_time TEXT NOT NULL,
        analysis_id TEXT NOT NULL, evidence_id TEXT NOT NULL, last_severe_at REAL,
        owner TEXT NOT NULL DEFAULT '待确认', stage TEXT NOT NULL DEFAULT '待确认',
        impact TEXT NOT NULL DEFAULT '待确认')''')
    db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS alert_open_case
        ON alert_cases(target, fingerprint) WHERE recovered_at IS NULL''')
    db.execute('''CREATE TABLE IF NOT EXISTS alert_deliveries (
        id TEXT PRIMARY KEY, case_id TEXT, target TEXT NOT NULL, target_group TEXT NOT NULL,
        kind TEXT NOT NULL, created_at REAL NOT NULL, attempted_at REAL, attempts INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL, error TEXT, text TEXT NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS alert_delivery_pending ON alert_deliveries(target,status,created_at)')
    db.execute('CREATE INDEX IF NOT EXISTS alert_delivery_case_status ON alert_deliveries(case_id,status)')
    columns = {row[1] for row in db.execute('PRAGMA table_info(alert_cases)')}
    if 'last_severe_at' not in columns:
        db.execute('ALTER TABLE alert_cases ADD COLUMN last_severe_at REAL')
        db.execute('''UPDATE alert_cases SET last_severe_at=COALESCE((
            SELECT MAX(COALESCE(attempted_at, created_at)) FROM alert_deliveries
            WHERE case_id=alert_cases.id AND kind IN ('severe','severe_repeat','upgrade')), first_at)
            WHERE severity='严重' ''')
    for name in ('owner', 'stage', 'impact'):
        if name not in columns:
            db.execute(f"ALTER TABLE alert_cases ADD COLUMN {name} TEXT NOT NULL DEFAULT '待确认'")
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
        target=?, window_minutes=?, severe_repeat_minutes=?, digest_time=?, redact=?, next_digest_at=? WHERE id=1''',
        (new.enabled, new.profile_id, new.profile_revision, target, new.window_minutes,
         new.severe_repeat_minutes, new.digest_time, new.redact, next_digest))
    if target and (target != previous['target'] or new.severe_repeat_minutes != previous['severe_repeat_minutes']):
        db.execute('''UPDATE alert_cases SET due_at=MAX(latest_at, last_severe_at + ?)
            WHERE target=? AND severity='严重' AND recovered_at IS NULL AND pending_count>0''',
            (new.severe_repeat_minutes * 60, target))


def profile_problem(config, profile):
    if (profile is None or profile['revision'] != config['profile_revision']
            or destination_key(profile) != config['target']):
        return '飞书配置已变更，请核对目标群并重新保存自动告警设置。'
    return None


def view(db, profile):
    config = settings(db)
    cases = [dict(row) for row in db.execute('''SELECT id, project, target_group, severity, first_at,
        latest_at, recovered_at, occurrences, pending_count, due_at, summary, next_step, log_time,
        analysis_id, evidence_id, owner, stage, impact,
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


def inspection_outcome(db, job_id, filename, status, now, *, stage=None, error=''):
    config = settings(db)
    if status == 'completed':
        db.execute('DELETE FROM inspection_alert_throttle WHERE filename=?', (filename,))
        return
    if not config['enabled'] or status not in ('failed', 'partial'):
        return
    if status == 'partial':
        reason = '部分完成'
    elif any(word in (error or '') for word in ('时间限制', '截止时间', '超时', '超出时间', '达到截止')):
        reason = '达到时限'
    else:
        reason = {'backing_up': '证据归档', 'config': '巡检配置', 'source': '日志读取',
                  'source_unavailable': '旧日志不可用',
                  'verifying': '日志读取', 'running': '日志读取', None: '日志读取'}.get(stage, '模型调用')
    target = config['target']
    updated = db.execute('''INSERT INTO inspection_alert_throttle VALUES (?,?,?,?)
        ON CONFLICT(target,filename,reason) DO UPDATE SET notified_at=excluded.notified_at
        WHERE notified_at <= ?''', (target, filename, reason, now, now - INSPECTION_REMINDER_SECONDS))
    if updated.rowcount:
        db.execute('INSERT OR IGNORE INTO inspection_alert_inputs VALUES (?,?,?,?,?)',
                   (job_id, target, filename, reason, now))


def collect_inspection_failures(db, config, profile):
    reminders = db.execute('''SELECT i.*, CASE WHEN i.reason='旧日志不可用'
                                THEN json_extract(a.result, '$.inspection') END AS missing_range
        FROM inspection_alert_inputs i LEFT JOIN analyses a ON a.id=i.analysis_id
        WHERE i.target=? ORDER BY i.discovered_at,i.rowid LIMIT 20''', (config['target'],)).fetchall()
    for row in reminders:
        project = feishu.plain_field(profile['project'], 80, config['redact'])
        filename = feishu.plain_field(row['filename'], 160, config['redact'])
        text = (f"DataBot 巡检失败\n项目：{project}\n日志：{filename}\n类别：{row['reason']}\n"
                f"发现时间：{clock_text(row['discovered_at'])}（北京时间）\n"
                "这轮日志未确认，请打开巡检结果查看原因和待重试范围。")
        if row['missing_range']:
            scope = json.loads(row['missing_range'])
            first, last = scope['first_line'], scope['last_line']
            line_range = str(first) if first == last else f'{first}～{last}'
            text += f'\n未确认范围：原文第 {line_range} 行'
        if link := feishu.result_link(row['analysis_id']):
            text += f'\n查看巡检结果：{link}'
        queue(db, 'inspection_failure', {'target': config['target'], 'target_group': profile['group']},
              row['discovered_at'], text)
        db.execute('DELETE FROM inspection_alert_inputs WHERE analysis_id=?', (row['analysis_id'],))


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


def impact_basis(issue, item, evidence):
    if item.get('severity') == '严重' and item.get('impact_quote'):
        return item['impact_quote']
    for quote in (issue.get('impact_quote'), item.get('impact_quote')):
        if basis := impact_record(quote, evidence):
            return basis
        # A stored, validated statement can be longer than the model's input quote.
        if isinstance(quote, str) and 120 < len(quote) <= 240 and quote in evidence:
            return quote
    return '待确认'


def candidates(result, should_redact):
    agents = result.get('agents') or {}
    recognition = agents.get('recognition') or {}
    if not recognition.get('complete') or (result.get('evidence_backup') or {}).get('status') != 'completed':
        return {}
    issues = {entry['finding_id']: entry for entry in agents.get('analysis_report', {}).get('issues', [])}
    advice = {identifier: entry['next_step'] for identifier, entry in issues.items() if entry.get('next_step')}
    advice.update({entry['id']: entry['next_step'] for entry in agents.get('brief', [])})
    groups = {}
    for item in recognition.get('findings', []):
        severity = item.get('severity')
        evidence = item.get('evidence', '')
        expected_kind = '普通提示' if severity == '提示' else '明确错误'
        if (severity not in LEVELS or item['kind'] != expected_kind or not item.get('evidence_verified')
                or item.get('zero_failure_count')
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
        issue = issues.get(item['id'], {})
        stage = issue.get('stage')
        groups[key] = {'severity': severity, 'events': events, 'evidence_id': item['id'],
                       'summary': feishu.plain_field(item['summary'], 240, should_redact),
                       'next_step': feishu.plain_field(advice.get(item['id'], '核对证据编号对应的日志记录。'), 160, should_redact),
                       'log_time': stamp[1] if stamp else '原文未提供时间',
                       'stage': stage if stage in ANALYSIS_STAGES else '待确认',
                       'impact': feishu.plain_field(impact_basis(issue, item, evidence), 240, should_redact)}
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
            f"负责人：{case['owner']}\n疑似环节：{case['stage']}\n影响依据：{case['impact']}\n"
            f"{evidence_note(case)}排查建议：{case['next_step']}\n"
            f"证据编号：{case['analysis_id'][:12]}/{case['evidence_id']}")
    link = feishu.result_link(case['analysis_id'], case['evidence_id'])
    return text + (f"\n查看巡检结果：{link}" if link else '')


def alert_text(kind, case, evidence_note):
    title = {'severe': '严重告警', 'severe_repeat': '严重告警续报',
             'general': '一般告警', 'upgrade': '告警升级'}[kind]
    text = (f"DataBot {title}\n项目：{case['project']}\n级别：{case['severity']}\n"
            f"累计引用 {case['occurrences']} 条；最近发现 {clock_text(case['latest_at'])}（北京时间）\n\n"
            f"{issue_text(case, evidence_note)}")
    if kind == 'general':
        text += f"\n本窗口新增引用 {case['pending_count']} 条。"
    elif kind == 'severe_repeat':
        text += f"\n本间隔新增引用 {case['pending_count']} 条。"
    return text


def digest_text(hints, evidence_note):
    text = (f"DataBot 每日提示摘要\n项目：{hints[0]['project']}\n"
            f"{len(hints)} 类提示，新增引用 {sum(row['pending_count'] for row in hints)} 条。")
    for row in hints:
        text += f"\n\n{issue_text(row, evidence_note)}\n新增引用 {row['pending_count']} 条。"
    return text


def redact_delivery(text):
    # Keep program-generated links while redacting any URLs in log-derived fields.
    parts = re.split(r'(http://127\.0\.0\.1:5173/\?analysis=[0-9a-f]{32}(?:&finding=F[0-9]+)?(?:&project=[a-z][a-z0-9_-]{0,31})?)', text)
    return ''.join(part if index % 2 else feishu.redact(part) for index, part in enumerate(parts))


def manual_messages(row, project, should_redact, evidence_dir, *, owner=''):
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
    owner = feishu.plain_field(owner, 48, should_redact) or '待确认'
    messages, hints = [], []
    for finding in findings:
        count = len(finding['events'])
        case = {**finding, 'analysis_id': row['id'], 'project': project, 'owner': owner, 'latest_at': latest_at,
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


def record_case(db, config, profile, key, finding, job_id, now, evidence_note, *, owner=''):
    previous = db.execute('''SELECT * FROM alert_cases WHERE target=? AND fingerprint=? AND recovered_at IS NULL''',
                          (config['target'], key)).fetchone()
    values = dict(previous) if previous else {
        'id': uuid4().hex, 'target': config['target'], 'fingerprint': key,
        'project': feishu.plain_field(profile['project'], 80, config['redact']), 'target_group': profile['group'],
        'first_at': now, 'recovered_at': None, 'occurrences': 0, 'pending_count': 0, 'due_at': None,
        'last_severe_at': None,
    }
    severity = finding['severity']
    upgrade = previous is not None and LEVELS[severity] > LEVELS[previous['severity']]
    if previous and LEVELS[previous['severity']] > LEVELS[severity]:
        severity = previous['severity']
    count = len(finding['events'])
    values.update(latest_at=now, occurrences=values['occurrences'] + count,
                  owner=feishu.plain_field(owner, 48, config['redact']) or '待确认')
    if not previous or LEVELS[finding['severity']] >= LEVELS[previous['severity']]:
        values.update(severity=severity, analysis_id=job_id,
                      **{key: finding[key] for key in ('summary', 'next_step', 'log_time', 'evidence_id', 'stage', 'impact')})
    if upgrade or (not previous and severity == '严重'):
        values.update(pending_count=0, due_at=None)
        if severity == '严重':
            values['last_severe_at'] = now
        if upgrade:
            db.execute("""UPDATE alert_deliveries SET status='cancelled'
                WHERE case_id=? AND kind IN ('general','upgrade') AND status IN ('pending','failed')""",
                       (values['id'],))
        kind = 'upgrade' if upgrade else 'severe'
        queue(db, kind, values, now, alert_text(kind, values, evidence_note))
    elif finding['severity'] == '严重':
        values['pending_count'] += count
        values['due_at'] = max(now, values['last_severe_at'] + config['severe_repeat_minutes'] * 60)
    elif severity != '严重':
        values['pending_count'] += count
        if severity == '一般' and values['due_at'] is None:
            values['due_at'] = now + config['window_minutes'] * 60
    db.execute('''INSERT INTO alert_cases (id,target,fingerprint,project,target_group,severity,first_at,latest_at,
        recovered_at,occurrences,pending_count,due_at,summary,next_step,log_time,analysis_id,evidence_id,
        last_severe_at,owner,stage,impact)
        VALUES (:id,:target,:fingerprint,:project,:target_group,:severity,:first_at,:latest_at,:recovered_at,
        :occurrences,:pending_count,:due_at,:summary,:next_step,:log_time,:analysis_id,:evidence_id,
        :last_severe_at,:owner,:stage,:impact)
        ON CONFLICT (id) DO UPDATE SET severity=excluded.severity, latest_at=excluded.latest_at,
        occurrences=excluded.occurrences, pending_count=excluded.pending_count, due_at=excluded.due_at,
        summary=excluded.summary, next_step=excluded.next_step, log_time=excluded.log_time,
        analysis_id=excluded.analysis_id, evidence_id=excluded.evidence_id, last_severe_at=excluded.last_severe_at,
        owner=excluded.owner, stage=excluded.stage, impact=excluded.impact''', values)


def collect(db, config, profile, evidence_note, *, owner=''):
    rows = db.execute('''SELECT i.*, a.result FROM alert_inputs i
        JOIN analyses a ON a.id=i.analysis_id WHERE i.target=? ORDER BY i.discovered_at,i.rowid LIMIT 20''',
                      (config['target'],)).fetchall()
    for row in rows:
        result = json.loads(row['result'])
        queue_general(db, config['target'], row['discovered_at'], evidence_note)
        for key, finding in candidates(result, config['redact']).items():
            record_case(db, config, profile, key, finding, row['analysis_id'], row['discovered_at'], evidence_note,
                        owner=owner)
        db.execute('DELETE FROM alert_inputs WHERE analysis_id=?', (row['analysis_id'],))


def queue_general(db, target, now, evidence_note):
    for row in db.execute('''SELECT * FROM alert_cases WHERE target=? AND recovered_at IS NULL
        AND severity='一般' AND due_at<=? ORDER BY due_at''', (target, now)).fetchall():
        queue(db, 'general', dict(row), now, alert_text('general', row, evidence_note))
        db.execute('UPDATE alert_cases SET pending_count=0, due_at=NULL WHERE id=?', (row['id'],))


def queue_due(db, config, now, evidence_note):
    target = config['target']
    repeats = db.execute('''SELECT * FROM alert_cases WHERE target=? AND severity='严重'
        AND recovered_at IS NULL AND due_at<=? AND pending_count>0 AND NOT EXISTS (
            SELECT 1 FROM alert_deliveries WHERE case_id=alert_cases.id AND status IN ('pending','sending')
            AND kind IN ('severe','severe_repeat','upgrade')) ORDER BY due_at,rowid''', (target, now)).fetchall()
    for row in repeats:
        queue(db, 'severe_repeat', dict(row), now, alert_text('severe_repeat', row, evidence_note))
        db.execute('UPDATE alert_cases SET pending_count=0, due_at=NULL, last_severe_at=? WHERE id=?', (now, row['id']))
    queue_general(db, target, now, evidence_note)
    if config['next_digest_at'] > now:
        return
    hints = db.execute('''SELECT * FROM alert_cases WHERE target=? AND severity='提示'
        AND pending_count>0 ORDER BY latest_at DESC,rowid''', (target,)).fetchall()
    for batch in batched(hints, DIGEST_ITEMS):
        queue(db, 'digest', {'target': target, 'target_group': batch[0]['target_group']}, now,
              digest_text(batch, evidence_note))
        db.executemany('UPDATE alert_cases SET pending_count=0 WHERE id=?', [(row['id'],) for row in batch])
    db.execute('UPDATE alert_settings SET next_digest_at=? WHERE id=1', (next_daily_run(config['digest_time'], now),))


def claim_delivery(db, config, now):
    row = db.execute('''SELECT * FROM alert_deliveries WHERE target=? AND status='pending'
        ORDER BY CASE WHEN kind IN ('severe','severe_repeat','upgrade') THEN 0 ELSE 1 END,
        created_at,rowid LIMIT 1''',
                     (config['target'],)).fetchone()
    if row:
        db.execute("""UPDATE alert_deliveries SET status='sending', attempted_at=?, attempts=attempts+1
            WHERE id=?""", (now, row['id']))
        if row['kind'] in SEVERE_KINDS:
            db.execute('''UPDATE alert_cases SET last_severe_at=?, due_at=CASE WHEN pending_count>0
                THEN MAX(latest_at, ?) ELSE NULL END WHERE id=? AND severity='严重' AND recovered_at IS NULL''',
                (now, now + config['severe_repeat_minutes'] * 60, row['case_id']))
    return row


def run(connect, config_path, now, *, owner=''):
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

        collect_inspection_failures(db, config, profile)
        collect(db, config, profile, evidence_note, owner=owner)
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
