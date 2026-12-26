"""Opt-in Web Push. No message content, contact names, or attachment metadata
leave the encrypted chat; a service worker checks the signed-in session again.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import BoundedSemaphore
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from flask import abort, current_app, jsonify, request, send_from_directory, session
from py_vapid import Vapid
from pywebpush import WebPushException, webpush
from sqlalchemy.exc import IntegrityError

from models import User
from templates.auth.session_security import credential_stamp
from models import LoginSession
from templates.base.database_helper import db
from templates.base.requirements import get_current_user

from .chat_models import (
    ChatAttachment,
    ChatMessage,
    ChatPushSubscription,
    ChatReadCursor,
    ChatRoom,
    ChatRoomMember,
    ChatRoomPreference,
    Contact,
)
from .chat_permissions import user_can_access_room

TOKEN = 'chat_push_session'
# Never allow user-supplied arbitrary URLs, ports, credentials or redirects.
PROVIDER_PATHS = {
    'fcm.googleapis.com': ('/fcm/send/', '/wp/'),
    'updates.push.services.mozilla.com': ('/wpush/v2/', '/wpush/v1/'),
    'web.push.apple.com': ('/',),
}
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='chat-push')
_SLOTS = BoundedSemaphore(32)


def digest(value):
    return hashlib.sha256(value.encode('ascii')).hexdigest()


def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def decode_key(value, length):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+={0,2}', value) or len(value) > 100:
        raise ValueError('invalid key')
    raw = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
    if len(raw) != length:
        raise ValueError('invalid key length')
    return raw


def config():
    private = current_app.config.get('CHAT_VAPID_PRIVATE_KEY') or os.getenv('CHAT_VAPID_PRIVATE_KEY')
    subject = current_app.config.get('CHAT_VAPID_SUBJECT') or os.getenv('CHAT_VAPID_SUBJECT')
    # A raw base64url P-256 private key, never a path or a user-supplied value.
    try:
        raw = decode_key(private, 32)
        key = ec.derive_private_key(int.from_bytes(raw, 'big'), ec.SECP256R1())
        if not isinstance(subject, str) or not subject.startswith('mailto:') or '@' not in subject[7:]:
            return None
        public = b64url(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))
        return public, Vapid.from_raw(b64url(raw).encode('ascii')), subject
    except (ValueError, TypeError):
        return None


def endpoint_valid(endpoint):
    if not isinstance(endpoint, str) or not 1 <= len(endpoint) <= 2048 or not endpoint.isascii() or any(c.isspace() or ord(c) < 33 for c in endpoint):
        return False
    try:
        url = urlsplit(endpoint)
        prefixes = PROVIDER_PATHS.get(url.netloc)
        return bool(
            url.scheme == 'https' and prefixes and not url.query and not url.fragment
            and any(url.path.startswith(prefix) and len(url.path) > len(prefix) for prefix in prefixes)
            and re.fullmatch(r'/[A-Za-z0-9_./~:%+=-]+', url.path)
            and '%' not in url.path and '..' not in url.path and '//' not in url.path
        )
    except ValueError:
        return False


def session_hash():
    token = session.get('login_nonce')
    return digest(token) if isinstance(token, str) and token.isascii() else None


def subscription_for(user):
    value = session_hash()
    if not value:
        return None
    row = ChatPushSubscription.query.filter_by(session_hash=value, user_id=user.id).first()
    if row and row.expires_at > datetime.now(UTC).replace(tzinfo=None) and hmac.compare_digest(row.credential_stamp, credential_stamp(user)):
        return row
    return None


def revoke_session():
    """Called on login/logout; don't touch other devices or accounts."""
    value = session_hash()
    if value:
        ChatPushSubscription.query.filter_by(session_hash=value).delete()
        db.session.commit()
        session.pop(TOKEN, None)


def no_store(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


def eligible(user, message, *, respect_push_mute=True):
    if not user or not user.is_active or not message or user.id == message.sender_id:
        return False
    room = db.session.get(ChatRoom, message.room_id)
    if not user_can_access_room(user, room) or not ChatRoomMember.query.filter_by(
            room_id=room.id, user_id=user.id).first():
        return False
    if room.is_private and not room.is_group and Contact.query.filter(
        Contact.is_blocked.is_(True),
        ((Contact.user_id == user.id) & (Contact.contact_id == message.sender_id))
        | ((Contact.user_id == message.sender_id) & (Contact.contact_id == user.id)),
    ).first():
        return False
    pref = db.session.get(ChatRoomPreference, (user.id, room.id))
    cursor = db.session.get(ChatReadCursor, (user.id, room.id))
    if (respect_push_mute and pref and pref.push_muted) or (cursor and cursor.message_id >= message.id):
        return False
    if message.key_version not in (-1, -2):
        return False
    packet = json.loads(message.ciphertext)
    if str(user.id) not in packet.get('envelopes', {}):
        return False
    if message.key_version == -2:
        attachment = db.session.get(ChatAttachment, packet.get('attachment_id'))
        if not attachment or not attachment.complete:
            return False
    return True


def register_push(bp):
    @bp.get('/push-worker.js')
    def push_worker():
        response = send_from_directory(current_app.static_folder + '/chat', 'push-worker.js', mimetype='application/javascript')
        return no_store(response)

    @bp.get('/api/push')
    def push_status():
        settings = config()
        active = subscription_for(get_current_user())
        return no_store(jsonify(public_key=settings[0] if settings else None, enabled=bool(active)))

    @bp.post('/api/push')
    def push_subscribe():
        settings = config()
        if not settings:
            return jsonify(error='Web Push не настроен администратором.'), 503
        user = get_current_user()
        data = request.get_json()
        endpoint = data.get('endpoint')
        keys = data.get('keys')
        if not endpoint_valid(endpoint) or not isinstance(keys, dict):
            abort(400)
        try:
            p256dh = decode_key(keys.get('p256dh'), 65)
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
            auth = decode_key(keys.get('auth'), 16)
        except (ValueError, TypeError):
            abort(400)
        fingerprint = digest(endpoint)
        token = session.get('login_nonce') or secrets.token_urlsafe(32)
        value = digest(token)
        # Unique endpoints cannot be stolen/reassigned across sessions.
        # The browser must unsubscribe and create a fresh endpoint on account switch.
        now = datetime.now(UTC).replace(tzinfo=None)
        ChatPushSubscription.query.filter(ChatPushSubscription.expires_at <= now).delete()
        existing = db.session.get(ChatPushSubscription, fingerprint)
        if existing and (existing.user_id != user.id or existing.session_hash != value):
            db.session.rollback()
            return jsonify(error='Подписка принадлежит другой сессии. Создайте новую.'), 409
        ChatPushSubscription.query.filter_by(session_hash=value).delete()
        if ChatPushSubscription.query.filter_by(user_id=user.id).count() >= 10:
            db.session.rollback()
            return jsonify(error='Слишком много устройств с уведомлениями.'), 409
        db.session.add(ChatPushSubscription(
            endpoint_hash=fingerprint, session_hash=value, user_id=user.id,
            credential_stamp=credential_stamp(user), endpoint=endpoint,
            p256dh=b64url(p256dh), auth=b64url(auth), expires_at=now + timedelta(days=30),
        ))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify(error='Не удалось сохранить подписку. Повторите попытку.'), 409
        return no_store(jsonify(enabled=True))

    @bp.delete('/api/push')
    def push_unsubscribe():
        revoke_session()
        return no_store(jsonify(enabled=False))

    @bp.put('/api/rooms/<int:rid>/push-muted')
    def push_mute(rid):
        from .chat_routes import chat_state_insert
        user = get_current_user()
        room = db.session.get(ChatRoom, rid)
        if not user_can_access_room(user, room) or not ChatRoomMember.query.filter_by(
                room_id=rid, user_id=user.id).first():
            abort(403)
        data = request.get_json(silent=True) or {}
        if type(data.get('muted')) is not bool:
            abort(400)
        stmt = chat_state_insert(ChatRoomPreference).values(user_id=user.id, room_id=rid, state='normal',
                                                            push_muted=data['muted'], updated_at=db.func.now())
        db.session.execute(stmt.on_conflict_do_update(
            index_elements=['user_id', 'room_id'], set_={'push_muted': stmt.excluded.push_muted}
        ))
        db.session.commit()
        from .chat_events import notify_users
        notify_users([user.id])
        return no_store(jsonify(muted=data['muted']))

    @bp.get('/api/push/notice/<int:mid>')
    def push_notice(mid):
        user = get_current_user()
        if not config() or not subscription_for(user) or not eligible(user, db.session.get(ChatMessage, mid)):
            return no_store(jsonify(show=False))
        message = db.session.get(ChatMessage, mid)
        return no_store(jsonify(show=True, room_id=message.room_id, account_id=user.id))


class NoRedirectSession(requests.Session):
    def post(self, url, **kwargs):
        return super().post(url, allow_redirects=False, **kwargs)


def deliver(app, message_id):
    """Best effort, bounded background transport. No DB transaction spans I/O."""
    with app.app_context():
        settings = config()
        if not settings:
            return
        message = db.session.get(ChatMessage, message_id)
        if not message or message.key_version not in (-1, -2):
            return
        recipients = json.loads(message.ciphertext).get('envelopes', {})
        ids = [int(uid) for uid in recipients if uid.isdecimal() and int(uid) != message.sender_id]
        fingerprints = [row[0] for row in db.session.query(ChatPushSubscription.endpoint_hash).filter(
            ChatPushSubscription.user_id.in_(ids), ChatPushSubscription.expires_at > datetime.now(UTC).replace(tzinfo=None)
        ).all()]
        db.session.remove()
        for fingerprint in fingerprints:
            row = db.session.get(ChatPushSubscription, fingerprint)
            if not row:
                db.session.remove()
                continue
            user = db.session.get(User, row.user_id)
            message = db.session.get(ChatMessage, message_id)
            if (not user or not hmac.compare_digest(row.credential_stamp, credential_stamp(user))
                    or not LoginSession.query.filter_by(token_hash=row.session_hash, user_id=row.user_id).filter(
                        LoginSession.expires_at > datetime.now(UTC).replace(tzinfo=None)).first()
                    or row.expires_at <= datetime.now(UTC).replace(tzinfo=None) or not endpoint_valid(row.endpoint) or not eligible(user, message)):
                db.session.remove()
                continue
            sub = {'endpoint': row.endpoint, 'keys': {'p256dh': row.p256dh, 'auth': row.auth}}
            value = row.session_hash
            db.session.remove()
            try:
                with NoRedirectSession() as transport:
                    transport.trust_env = False
                    webpush(sub, data=json.dumps({'message_id': message_id}), vapid_private_key=settings[1],
                            vapid_claims={'sub': settings[2]}, ttl=120, timeout=5,
                            headers={'Urgency': 'normal'}, requests_session=transport)
            except WebPushException as error:
                if error.response is not None and error.response.status_code in (404, 410):
                    ChatPushSubscription.query.filter_by(endpoint_hash=fingerprint, session_hash=value).delete()
                    db.session.commit()
                else:
                    app.logger.warning('Web Push delivery unsuccessful')
            except Exception:  # noqa: BLE001 - best-effort transport, never log secrets
                # Endpoint, key and provider response are deliberately not logged.
                app.logger.warning('Web Push delivery unsuccessful')
            finally:
                db.session.remove()


def enqueue_push(message_id):
    """Only invoked after a committed new message (or completed attachment)."""
    app = current_app._get_current_object()
    if not config() or not _SLOTS.acquire(blocking=False):
        return

    def task():
        try:
            deliver(app, message_id)
        except Exception:  # noqa: BLE001 - background failures cannot affect message storage
            app.logger.warning('Web Push job unsuccessful')
        finally:
            _SLOTS.release()

    try:
        _POOL.submit(task)
    except RuntimeError:
        _SLOTS.release()
