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
    11232: '飞书机器人限流，请核对已收到的消息，稍后再发送',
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


def preview(job_id, settings, should_redact, messages):
    # Tie the preview to every message and the private destination snapshot.
    fingerprint = json.dumps([job_id, settings, should_redact, messages], sort_keys=True).encode()
    return {'messages': messages, 'group': settings['group'], 'configured': bool(settings['webhook']), 'profile_id': settings['id'],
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
