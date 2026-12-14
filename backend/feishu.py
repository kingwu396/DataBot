"""Local configuration, preview and delivery for Feishu group bots."""
import base64
import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timezone
from http.client import HTTPException as HTTPProtocolError
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener
from uuid import uuid4

from pydantic import BaseModel, Field

from model_agents import RejectRedirect, redact

WEBHOOK = re.compile(r'https://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9_-]{12,128}')
LOG_TIME = re.compile(r'^\s*(\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d{1,6})?)', re.M)
ERRORS = {
    19001: 'Webhook 无效，请检查机器人地址',
    19021: '签名校验失败，请检查签名密钥和本机时间',
    19022: '本机出口 IP 未获机器人授权',
    19024: '消息缺少机器人要求的关键词',
}


def result_link(job_id, finding_id):
    if re.fullmatch(r'[0-9a-f]{32}', str(job_id)) and re.fullmatch(r'F[0-9]+', str(finding_id)):
        return f'http://127.0.0.1:5173/?analysis={job_id}&finding={finding_id}'
    return ''


class PreviewRequest(BaseModel):
    redact: bool = True
    profile_id: str | None = Field(default=None, max_length=32)


class SendRequest(PreviewRequest):
    preview_id: str = Field(pattern=r'^[0-9a-f]{64}$')


def validate_webhook(webhook):
    if not WEBHOOK.fullmatch(webhook):
        raise ValueError('请填写飞书自定义机器人的 HTTPS Webhook 地址')
    return webhook


def plain_field(value, limit, should_redact):
    value = ' '.join(str(value).split())
    if should_redact:
        value = redact(value)
    # Bot text recognizes <at> tags. Keep values as plain text.
    return value.replace('<', '＜').replace('>', '＞')[:limit]


def message_text(row, project, should_redact):
    if row['status'] != 'completed':
        raise ValueError('请选择已完成的分析结果')

    agents = (row['result'] or {}).get('agents') or {}
    by_id = {item.get('id'): item for item in agents.get('recognition', {}).get('findings', [])}
    lines = ['DataBot 日志巡检', f'项目：{plain_field(project, 80, should_redact)}']
    for item in agents.get('brief', [])[:3]:
        reference = item.get('id', '')
        finding = by_id.get(reference)
        if not re.fullmatch(r'F[0-9]+', reference) or not finding or not finding.get('evidence_verified'):
            continue
        matched = LOG_TIME.search(finding.get('evidence', ''))
        timestamp = matched[1] if matched else '原文未提供可核对时间'
        cited = dict.fromkeys([finding.get('line'), *finding.get('lines', [])[:5]])
        locations = '、'.join([str(number) for number in cited if type(number) is int][:5])
        urgent = '【严重】' if finding.get('severity') == '严重' and finding.get('kind') == '明确错误' else ''
        evidence = f"{row['id'][:12]}/{reference}" + (f'（原文第 {locations} 行）' if locations else '')
        lines += ['', f'异常时间：{timestamp}', f"问题：{urgent}{plain_field(item.get('summary', ''), 240, should_redact)}",
                  f"排查建议：{plain_field(item.get('next_step', ''), 160, should_redact)}", f'证据编号：{evidence}']
        link = result_link(row['id'], reference)
        if link:
            lines.append(f'查看巡检结果：{link}')
    if len(lines) == 2:
        raise ValueError('这条结果没有带证据的排查建议可发送')
    return '\n'.join(lines)


def preview(row, settings, should_redact):
    text = message_text(row, settings['project'], should_redact)
    # Tie the preview to both the exact text and the private destination snapshot.
    fingerprint = json.dumps([row['id'], settings, should_redact, text], sort_keys=True).encode()
    return {'text': text, 'group': settings['group'], 'configured': bool(settings['webhook']), 'profile_id': settings['id'],
            'preview_id': hashlib.sha256(fingerprint).hexdigest()}


def deliver(settings, text):
    if not WEBHOOK.fullmatch(settings['webhook']):
        return 'failed', 'Webhook 无效，请重新保存飞书配置'
    payload = {'msg_type': 'text', 'content': {'text': text}}
    if settings['signing_secret']:
        timestamp = str(int(time.time()))
        key = f"{timestamp}\n{settings['signing_secret']}".encode()
        payload.update(timestamp=timestamp, sign=base64.b64encode(hmac.digest(key, b'', 'sha256')).decode('ascii'))
    request = Request(settings['webhook'], data=json.dumps(payload, ensure_ascii=False).encode(),
                      headers={'Content-Type': 'application/json; charset=utf-8'}, method='POST')
    unknown = ('unknown', '飞书送达状态未确认，请先检查群消息再决定是否重试')
    try:
        with build_opener(RejectRedirect).open(request, timeout=12) as response:
            result = json.loads(response.read(65536))
    except HTTPError as exc:
        if exc.code >= 500:
            return unknown
        return 'failed', f'飞书拒绝请求（HTTP {exc.code}），请检查机器人配置'
    except (URLError, OSError, HTTPProtocolError, ValueError):
        return unknown
    code = result.get('code') if isinstance(result, dict) else None
    if type(code) is not int:
        return unknown
    if code == 0:
        return 'sent', None
    return 'failed', f"飞书返回 {code}：{ERRORS.get(code, '请检查机器人配置或消息限制')}"


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS feishu_deliveries (
        id TEXT PRIMARY KEY, analysis_id TEXT NOT NULL, target_group TEXT NOT NULL,
        created_at TEXT NOT NULL, redact INTEGER NOT NULL, status TEXT NOT NULL, error TEXT)''')
    db.execute('CREATE INDEX IF NOT EXISTS feishu_delivery_history ON feishu_deliveries(analysis_id, created_at)')
    db.execute("UPDATE feishu_deliveries SET status='unknown', error='服务发送时重启，请先在群内核实' WHERE status='sending'")


def reserve(db, job_id, target_group, should_redact):
    db.execute('BEGIN IMMEDIATE')
    if not db.execute('SELECT 1 FROM analyses WHERE id=? AND archived=0', (job_id,)).fetchone():
        return None
    if db.execute("SELECT 1 FROM feishu_deliveries WHERE analysis_id=? AND status='sending'", (job_id,)).fetchone():
        return None
    delivery_id = uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat()
    db.execute("INSERT INTO feishu_deliveries VALUES (?,?,?,?,?,'sending',NULL)",
               (delivery_id, job_id, target_group, created_at, should_redact))
    return delivery_id
