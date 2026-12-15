"""Keep Feishu destinations and their last saved versions in one private file."""
import json
import re
from threading import Lock
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from model_credentials import read_secret, write_private_text

_write_lock = Lock()


class ProfileMissing(ValueError):
    pass


class ProfileConflict(ValueError):
    pass


class ProfileDraft(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    project: str = Field(min_length=1, max_length=80)
    group: str = Field(min_length=1, max_length=80)
    webhook: str = ''
    signing_secret: str = ''
    clear_signing_secret: bool = False
    kind: Literal['webhook', 'app'] = 'webhook'
    app_id: str = ''
    app_secret: str = ''
    chat_id: str = ''


class Revision(BaseModel):
    revision: int = Field(ge=1)


class ProfileEdit(ProfileDraft, Revision):
    pass


def read_profiles(path):
    raw = read_secret(path)
    if not raw:
        return []
    saved = json.loads(raw)
    if saved.get('version') == 2:
        return saved['profiles']
    # Read the original single destination without changing its credentials or file.
    return [{'id':'legacy', 'revision':1, 'current':{'name':saved['group'], **saved}, 'previous':None}]


def list_profiles(path):
    return {'profiles': [public_profile(profile) for profile in read_profiles(path)]}


def public_profile(profile):
    current = profile['current']
    previous = profile['previous']
    result = {'id':profile['id'], 'revision':profile['revision'], 'name':current['name'],
            'project':current['project'], 'group':current['group'],
            'has_signing_secret':bool(current.get('signing_secret')),
            'previous':{key: previous[key] for key in ('name', 'project', 'group')} if previous else None}
    if current.get('kind') == 'app':
        result.update(kind='app', app_id=current['app_id'], chat_id=current['chat_id'],
                      has_app_secret=bool(current['app_secret']))
    return result


def get_profile(profiles, profile_id):
    for profile in profiles:
        if profile['id'] == profile_id:
            return profile
    raise ProfileMissing('找不到这份飞书配置，请刷新后重试')


def check_revision(profile, revision):
    if profile['revision'] != revision:
        raise ProfileConflict('配置已在其他页面修改，请刷新后重新编辑')


def unique_name(profiles, name, profile_id=None):
    if any(p['id'] != profile_id and p['current']['name'].casefold() == name.casefold() for p in profiles):
        raise ProfileConflict('已有同名配置，请使用不同的配置名称')


def write_profiles(path, profiles):
    write_private_text(path, json.dumps({'version':2, 'profiles':profiles}, ensure_ascii=False))


def eligible_profile(path, profile_id):
    profiles = read_profiles(path)
    if profile_id:
        profile = get_profile(profiles, profile_id)
    elif len(profiles) == 1:
        profile = profiles[0]
    elif profiles:
        raise ValueError('请先选择飞书发送目标')
    else:
        return {'id':None, 'revision':0, 'name':'', 'project':'DataBot', 'group':'', 'webhook':'', 'signing_secret':''}
    return {**profile['current'], 'id':profile['id'], 'revision':profile['revision']}


def draft_values(request, validate_webhook, previous=None):
    previous = previous or {}
    name, project, group = (value.strip() for value in (request.name, request.project, request.group))
    if not all((name, project, group)):
        raise ValueError('请填写配置名称、项目名称和飞书群名称')
    if previous and request.kind != previous.get('kind', 'webhook'):
        raise ValueError('接入方式不能直接更换，请新增一份配置')
    if request.kind == 'app':
        app_id = request.app_id.strip()
        chat_id = request.chat_id.strip()
        if not re.fullmatch(r'cli_[A-Za-z0-9_-]{1,100}', app_id):
            raise ValueError('请填写有效的飞书应用 App ID')
        if not re.fullmatch(r'oc_[A-Za-z0-9_-]{1,100}', chat_id):
            raise ValueError('请填写有效的飞书群 ID（oc_ 开头）')
        secret = request.app_secret.strip()
        if not secret and app_id == previous.get('app_id'):
            secret = previous.get('app_secret', '')
        if not secret or len(secret) > 256 or any(c.isspace() for c in secret):
            raise ValueError('请填写有效的 App Secret，更换 App ID 时须重新填写')
        return {'kind':'app', 'name':name, 'project':project, 'group':group,
                'app_id':app_id, 'app_secret':secret, 'chat_id':chat_id}
    proposed = request.webhook.strip()
    if not proposed and previous.get('webhook') and previous['group'] != group:
        raise ValueError('更换目标群时，请填写该群机器人的 Webhook')
    webhook = validate_webhook(proposed or previous.get('webhook', ''))
    signing_secret = request.signing_secret.strip()
    if len(signing_secret) > 256:
        raise ValueError('签名密钥过长，请检查飞书配置')
    if not signing_secret and not request.clear_signing_secret and webhook == previous.get('webhook'):
        signing_secret = previous.get('signing_secret', '')
    return {'name':name, 'project':project, 'group':group, 'webhook':webhook, 'signing_secret':signing_secret}


def add_profile(path, request, validate_webhook):
    current = draft_values(request, validate_webhook)
    with _write_lock:
        profiles = read_profiles(path)
        unique_name(profiles, current['name'])
        profile = {'id':uuid4().hex, 'revision':1, 'current':current, 'previous':None}
        profiles.append(profile)
        write_profiles(path, profiles)
        return public_profile(profile)


def update_profile(path, profile_id, request, validate_webhook):
    with _write_lock:
        profiles = read_profiles(path)
        profile = get_profile(profiles, profile_id)
        check_revision(profile, request.revision)
        current = draft_values(request, validate_webhook, profile['current'])
        unique_name(profiles, current['name'], profile_id)
        if current != profile['current']:
            profile.update(current=current, previous=profile['current'], revision=profile['revision'] + 1)
            write_profiles(path, profiles)
        return public_profile(profile)


def restore_profile(path, profile_id, revision):
    with _write_lock:
        profiles = read_profiles(path)
        profile = get_profile(profiles, profile_id)
        check_revision(profile, revision)
        previous = profile['previous']
        if previous is None:
            raise ProfileConflict('这份配置没有可恢复的上一版')
        unique_name(profiles, previous['name'], profile_id)
        profile.update(current=previous, previous=profile['current'], revision=revision + 1)
        write_profiles(path, profiles)
        return public_profile(profile)
