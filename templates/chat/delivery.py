"""Authenticated, atomic storage of client-encrypted messages in the existing schema."""

import base64
import hashlib
import json

from flask import abort, jsonify, request
from sqlalchemy.exc import IntegrityError
from models import User
from templates.base.database_helper import db
from templates.base.requirements import get_current_user
from .chat_models import (
    ChatIdentity,
    ChatMessage,
    ChatRoom,
    ChatRoomMember,
    FavoriteMessage,
    GroupSenderKey,
    GroupSenderKeyEnvelope,
)
from .chat_permissions import user_can_access_room
from .chat_events import notify_users


def roster(room):
    members = dict(
        db.session.query(ChatRoomMember.user_id, ChatRoomMember.role)
        .filter_by(room_id=room.id)
        .all()
    )
    users = (
        db.session.query(User, ChatIdentity.public_key)
        .outerjoin(ChatIdentity, ChatIdentity.user_id == User.id)
        .filter(
            User.is_active.is_(True),
            (User.organization_id == room.organization_id)
            | User.id.in_(members),
        )
    )
    if room.is_private:
        users = users.filter(User.id.in_(members))
    return [
        dict(
            user_id=u.id,
            username=u.username,
            role=members.get(u.id, "virtual"),
            public_key=k,
        )
        for u, k in users.order_by(User.id)
    ]


def serialize(msg, uid):
    result = dict(
        id=msg.id,
        room_id=msg.room_id,
        sender_id=msg.sender_id,
        sender_username=msg.sender.username,
        created_at=msg.created_at.isoformat(),
        counter=msg.counter,
        key_version=msg.key_version,
        message_type=msg.message_type,
    )
    if msg.key_version == -1:
        packet = json.loads(msg.ciphertext)
        result.update(
            ciphertext=packet["ciphertext"],
            sender_key=packet["sender_key"],
            envelope=packet["envelopes"].get(str(uid)),
        )
    else:
        result["ciphertext"] = msg.ciphertext
    return result


def valid64(value, minimum, maximum):
    if not isinstance(value, str) or len(value) > 4 * ((maximum + 2) // 3):
        return False
    try:
        return minimum <= len(base64.b64decode(value, validate=True)) <= maximum
    except ValueError:
        return False


def register_delivery(bp):
    @bp.route("/api/me/key", methods=["GET", "POST"])
    def identity():
        uid = get_current_user().id
        identity = ChatIdentity.query.filter_by(user_id=uid).first()
        if request.method == "POST":
            key = (request.get_json() or {}).get("public_key")
            if not valid64(key, 32, 32):
                abort(400)
            if not identity:
                db.session.add(
                    ChatIdentity(
                        user_id=uid,
                        public_key=key,
                        fingerprint=hashlib.sha256(key.encode()).hexdigest(),
                    )
                )
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                identity = ChatIdentity.query.filter_by(user_id=uid).one()
            if identity.public_key != key:
                return (
                    jsonify(
                        error="У аккаунта уже есть ключ. Подключите устройство через импорт."
                    ),
                    409,
                )
        return jsonify(public_key=identity.public_key if identity else None)

    @bp.get("/api/rooms/<int:rid>/legacy-keys")
    def legacy_keys(rid):
        user = get_current_user()
        if not user_can_access_room(user, db.session.get(ChatRoom, rid)):
            abort(403)
        rows = (
            db.session.query(
                GroupSenderKey.sender_id,
                GroupSenderKeyEnvelope.wrapped_payload,
                ChatIdentity.public_key,
            )
            .join(
                GroupSenderKeyEnvelope,
                GroupSenderKeyEnvelope.sender_key_id == GroupSenderKey.id,
            )
            .join(ChatIdentity, ChatIdentity.user_id == GroupSenderKey.sender_id)
            .filter(
                GroupSenderKey.room_id == rid,
                GroupSenderKeyEnvelope.recipient_id == user.id,
            )
            .all()
        )
        return jsonify(
            [dict(sender_id=i, envelope=e, sender_key=k) for i, e, k in rows]
        )

    @bp.post("/api/rooms/<int:rid>/messages")
    def send(rid):
        user = get_current_user()
        room = ChatRoom.query.filter_by(id=rid).with_for_update().first()
        if not user_can_access_room(user, room):
            abort(403)
        request.max_content_length = 2_000_000
        packet = request.get_json()
        if "broadcast" in packet:
            from .broadcast import verify_target

            verify_target(user, room, packet["broadcast"])
        people = roster(room)
        keys = {str(p["user_id"]): p["public_key"] for p in people if p["public_key"]}
        if str(user.id) not in keys or (room.is_private and len(keys) != len(people)):
            return (
                jsonify(
                    error="Для приватного чата каждый участник должен один раз открыть чат и создать ключ."
                ),
                409,
            )
        if not isinstance(packet, dict) or packet.get("keys") != keys:
            return (
                jsonify(error="Состав участников изменился. Повторите отправку."),
                409,
            )
        env = packet.get("envelopes")
        if (
            not isinstance(env, dict)
            or env.keys() != keys.keys()
            or not all(valid64(v, 72, 72) for v in env.values())
        ):
            abort(400)
        ct = packet.get("ciphertext")
        if not valid64(ct, 41, 1_500_000) or packet.get("message_type") not in (
            "text",
            "file",
        ):
            abort(400)
        last = (
            db.session.query(db.func.max(ChatMessage.counter))
            .filter_by(room_id=rid, sender_id=user.id)
            .scalar()
        )
        msg = ChatMessage(
            room_id=rid,
            sender_id=user.id,
            counter=0 if last is None else last + 1,
            key_version=-1,
            message_type=packet["message_type"],
            ciphertext=json.dumps(
                dict(sender_key=keys[str(user.id)], ciphertext=ct, envelopes=env),
                separators=(",", ":"),
            ),
        )
        db.session.add(msg)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify(error="Конфликт отправки. Повторите попытку."), 409
        notify_users(int(i) for i in keys)
        return jsonify(id=msg.id), 201

    @bp.delete("/api/messages/<int:mid>")
    def delete_message(mid):
        user = get_current_user()
        msg = db.session.get(ChatMessage, mid)
        if (
            not msg
            or msg.sender_id != user.id
            or not user_can_access_room(user, db.session.get(ChatRoom, msg.room_id))
        ):
            abort(403)
        ids = [p["user_id"] for p in roster(db.session.get(ChatRoom, msg.room_id))]
        FavoriteMessage.query.filter_by(message_id=mid).delete()
        db.session.delete(msg)
        db.session.commit()
        notify_users(ids)
        return jsonify(ok=True)
