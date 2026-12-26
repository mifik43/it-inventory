"""Minimal text-only official channel APIs. No retries, redirects or raw error logging."""
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from cryptography.fernet import Fernet, InvalidToken

from .channels import TEXT_LIMITS

TOKEN = re.compile(r'[!-~]{1,1024}\Z')
TG_TOKEN = re.compile(r'[0-9]+:[A-Za-z0-9_-]+\Z')
TARGET = re.compile(r'-?[0-9]{1,19}\Z')
X_ID = re.compile(r'[1-9][0-9]{0,18}\Z')
X_TOKEN = re.compile(r'[A-Za-z0-9._~+/-]{1,1024}={0,2}\Z')
SNOWFLAKE = re.compile(r'[1-9][0-9]{0,19}\Z')
DISCORD_WEBHOOK = re.compile(r'https://discord\.com/api/(?:v10/)?webhooks/([1-9][0-9]{0,19})/([A-Za-z0-9_-]{1,200})\Z')


@dataclass(frozen=True)
class Delivery:
    status: str
    code: str = ''
    provider_id: str = ''
    url: str = ''


def cipher():
    try:
        return Fernet(os.environ.get('MARKETING_PUBLISH_KEY', '').encode('ascii'))
    except (ValueError, UnicodeError):
        raise ValueError('Не настроен MARKETING_PUBLISH_KEY.') from None


def key_ready():
    try:
        cipher()
        return True
    except ValueError:
        return False


def worker_enabled():
    return os.environ.get('MARKETING_PUBLISH_ENABLED', '').strip().lower() in {'1', 'true'}


def validate_account(channel, target, token):
    if not isinstance(target, str) or not isinstance(token, str):
        raise ValueError('Укажите адрес и данные авторизации.')
    if channel == 'discord':
        match = DISCORD_WEBHOOK.fullmatch(token)
        parts = target.split(':')
        if not match or not SNOWFLAKE.fullmatch(parts[0]) or len(parts) > 2:
            raise ValueError('Укажите ID текстового канала и официальный URL входящего вебхука Discord.')
        if len(parts) == 2 and parts[1] != match[1]:
            raise ValueError('ID вебхука изменился. Создайте новый профиль.')
        if any(int(i) >= 2**64 for i in (parts[0], match[1])):
            raise ValueError('Некорректный ID Discord.')
        return parts[0] + ':' + match[1]
    if channel == 'twitter':
        if not X_ID.fullmatch(target) or not X_TOKEN.fullmatch(token):
            raise ValueError('Укажите числовой User ID X и OAuth2 user access token (без Bearer).')
        return target
    if channel not in TEXT_LIMITS or not isinstance(target, str) or not TARGET.fullmatch(target):
        raise ValueError('Укажите числовой ID канала.')
    number = int(target)
    if not -(2**63) <= number < 2**63 or number == 0 or (channel in ('telegram', 'vk') and number >= 0):
        raise ValueError('Некорректный ID канала.')
    if not isinstance(token, str) or not TOKEN.fullmatch(token) or (channel == 'telegram' and not TG_TOKEN.fullmatch(token)):
        raise ValueError('Некорректный формат токена.')
    return str(number)


def encrypt_token(channel, target, token):
    normalized = validate_account(channel, target, token)
    return normalized, cipher().encrypt(token.encode('ascii')).decode('ascii')


def decrypt_token(account):
    try:
        token = cipher().decrypt(account.encrypted_token.encode('ascii')).decode('ascii')
        validate_account(account.channel, account.target, token)
        return token
    except (InvalidToken, ValueError, UnicodeError, AttributeError):
        raise ValueError('Токен недоступен. Проверьте настройку ключа.') from None


def text_ready(channel, body, format_, asset_url):
    return (channel in TEXT_LIMITS and format_ == 'post' and not asset_url and bool(body.strip())
            and len(body.encode('utf-16-le')) // 2 <= TEXT_LIMITS[channel])


def safe_url(value, hosts):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return ''
    try:
        p = urlsplit(value)
        if (p.scheme == 'https' and p.hostname in hosts and not p.username and not p.password and not p.port
                and not any(c.isspace() or ord(c) < 32 for c in value) and '\\' not in value):
            return value
    except ValueError:
        pass
    return ''


def request_json(http, method, url, *, checking=False, expected=200, **kwargs):
    """Only explicit 4xx responses are definite refusals. Ambiguous writes are not retried."""
    try:
        response = http.request(method, url, timeout=(5, 15), allow_redirects=False, **kwargs)
        code = response.status_code
        if code != expected:
            definite = code in (400, 401, 403, 404, 405, 413, 422, 429)
            return None, Delivery('failed' if checking or definite else 'unknown', f'http_{code}' if 100 <= code <= 599 else 'invalid_response')
        data = response.json()
        if not isinstance(data, dict):
            return None, Delivery('failed' if checking else 'unknown', 'invalid_response')
        return data, None
    except (requests.RequestException, ValueError, TypeError):
        return None, Delivery('failed' if checking else 'unknown', 'connection_or_response')


def _telegram(http, target, token, body):
    base = f'https://api.telegram.org/bot{token}'
    # Resolve and verify the configured numeric channel before sending.
    data, error = request_json(http, 'POST', base + '/getChat', checking=True, json={'chat_id': int(target)})
    if error:
        return error
    chat = data.get('result')
    if data.get('ok') is not True or not isinstance(chat, dict) or chat.get('type') != 'channel' or chat.get('id') != int(target):
        return Delivery('failed', 'not_a_channel')
    data, error = request_json(http, 'POST', base + '/sendMessage', json={'chat_id': int(target), 'text': body})
    if error:
        return error
    result = data.get('result')
    if data.get('ok') is False:
        return Delivery('failed', 'provider_rejected')
    if data.get('ok') is not True or not isinstance(result, dict):
        return Delivery('unknown', 'invalid_response')
    sent_chat = result.get('chat')
    if not isinstance(sent_chat, dict) or sent_chat.get('id') != int(target) or sent_chat.get('type') != 'channel':
        return Delivery('unknown', 'recipient_not_confirmed')
    mid = result.get('message_id')
    if not isinstance(mid, int) or isinstance(mid, bool) or mid <= 0:
        return Delivery('unknown', 'missing_message_id')
    username = chat.get('username', '')
    link = f'https://t.me/{username}/{mid}' if isinstance(username, str) and re.fullmatch(r'[A-Za-z0-9_]{5,32}', username) else ''
    return Delivery('succeeded', provider_id=str(mid), url=link)


def _max(http, target, token, body):
    base = 'https://platform-api2.max.ru'
    headers = {'Authorization': token}
    chat, error = request_json(http, 'GET', base + '/chats/' + target, checking=True, headers=headers)
    if error:
        return error
    if chat.get('type') != 'channel' or chat.get('chat_id') != int(target) or chat.get('status') != 'active':
        return Delivery('failed', 'not_a_channel')
    data, error = request_json(http, 'POST', base + '/messages', headers=headers, params={'chat_id': int(target)}, json={'text': body})
    if error:
        return error
    message = data.get('message')
    recipient = message.get('recipient') if isinstance(message, dict) else None
    if not isinstance(recipient, dict) or recipient.get('chat_id') != int(target) or recipient.get('chat_type') != 'channel':
        return Delivery('unknown', 'recipient_not_confirmed')
    info = message.get('body') if isinstance(message, dict) else None
    mid = info.get('mid') if isinstance(info, dict) else None
    if not isinstance(mid, str) or not mid or len(mid) > 250 or not TOKEN.fullmatch(mid):
        return Delivery('unknown', 'missing_message_id')
    return Delivery('succeeded', provider_id=mid, url=safe_url(message.get('url'), {'max.ru', 'www.max.ru'}))


def _discord(http, target, token, body):
    channel_id, webhook_id = target.split(':')
    match = DISCORD_WEBHOOK.fullmatch(token)
    base = f'https://discord.com/api/v10/webhooks/{webhook_id}/{match[2]}'
    hook, error = request_json(http, 'GET', base, checking=True)
    if error:
        return error
    guild = hook.get('guild_id')
    if (hook.get('type') != 1 or hook.get('id') != webhook_id or hook.get('channel_id') != channel_id
            or not isinstance(guild, str) or not SNOWFLAKE.fullmatch(guild)):
        return Delivery('failed', 'recipient_not_confirmed')
    message, error = request_json(http, 'POST', base, params={'wait': 'true'},
                                  json={'content': body, 'allowed_mentions': {'parse': []}})
    if error:
        return error
    mid = message.get('id')
    if (message.get('channel_id') != channel_id or message.get('webhook_id') != webhook_id
            or not isinstance(mid, str) or not SNOWFLAKE.fullmatch(mid)):
        return Delivery('unknown', 'recipient_not_confirmed')
    return Delivery('succeeded', provider_id=mid, url=f'https://discord.com/channels/{guild}/{channel_id}/{mid}')


def _twitter(http, target, token, body):
    base = 'https://api.x.com/2'
    headers = {'Authorization': 'Bearer ' + token}
    info, error = request_json(http, 'GET', base + '/users/me', checking=True, headers=headers)
    if error:
        return error
    user = info.get('data')
    if not isinstance(user, dict) or user.get('id') != target:
        return Delivery('failed', 'recipient_not_confirmed')
    data, error = request_json(http, 'POST', base + '/tweets', expected=201, headers=headers, json={'text': body})
    if error:
        return error
    post = data.get('data')
    mid = post.get('id') if isinstance(post, dict) else None
    if not isinstance(mid, str) or not X_ID.fullmatch(mid):
        return Delivery('unknown', 'missing_message_id')
    return Delivery('succeeded', provider_id=mid, url=f'https://x.com/i/web/status/{mid}')


def _vk(http, target, token, body):
    base = 'https://api.vk.com/method/'
    credentials = {'access_token': token, 'v': '5.199'}
    # groups.getById may also accept group or service tokens. Require the current
    # user plus explicit editorial/admin rights on the exact community.
    identity, error = request_json(http, 'POST', base + 'account.getAppPermissions', checking=True, data=credentials)
    if error:
        return error
    permissions = identity.get('response')
    if not isinstance(permissions, int) or isinstance(permissions, bool) or permissions <= 0:
        return Delivery('failed', 'invalid_user_token')
    group_id = -int(target)
    result, error = request_json(http, 'POST', base + 'groups.getById', checking=True,
                                 data={**credentials, 'group_id': str(group_id), 'fields': 'is_admin,admin_level,can_post'})
    if error:
        return error
    response = result.get('response')
    groups = response.get('groups') if isinstance(response, dict) else None
    if not isinstance(groups, list) or len(groups) != 1 or not isinstance(groups[0], dict):
        return Delivery('failed', 'invalid_community')
    group = groups[0]
    if (group.get('id') != group_id or group.get('is_admin') != 1
            or group.get('admin_level') not in (2, 3) or group.get('can_post') == 0):
        return Delivery('failed', 'community_rights')
    post, error = request_json(http, 'POST', base + 'wall.post',
                               data={**credentials, 'owner_id': target, 'from_group': '1', 'message': body})
    if error:
        return error
    provider_error = post.get('error')
    if isinstance(provider_error, dict):
        code = provider_error.get('error_code')
        rejected = code in (5, 6, 7, 9, 15, 100, 214)
        return Delivery('failed' if rejected else 'unknown', 'provider_rejected' if rejected else 'provider_error')
    response = post.get('response')
    pid = response.get('post_id') if isinstance(response, dict) else None
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return Delivery('unknown', 'missing_message_id')
    return Delivery('succeeded', provider_id=str(pid), url=f'https://vk.com/wall{target}_{pid}')


ADAPTERS = {'telegram': _telegram, 'max': _max, 'discord': _discord, 'twitter': _twitter, 'vk': _vk}


def deliver(channel, target, token, body, *, http=None):
    """Called only by an explicitly enabled worker after a verified queued request."""
    try:
        target = validate_account(channel, target, token)
        if not text_ready(channel, body, 'post', ''):
            return Delivery('failed', 'text_limit')
    except (ValueError, UnicodeError):
        return Delivery('failed', 'invalid_configuration')
    if http is not None:
        return ADAPTERS[channel](http, target, token, body)
    with requests.Session() as session:
        session.trust_env = False
        return ADAPTERS[channel](session, target, token, body)
