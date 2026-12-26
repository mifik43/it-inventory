"""Authenticated, atomic storage of client-encrypted messages in the existing schema."""

import base64
import hashlib
import json
import os
from cryptography.fernet import Fernet, InvalidToken

from flask import abort, current_app, jsonify, request
from sqlalchemy.exc import IntegrityError
from nacl.public import PrivateKey
from models import User
from templates.base.database_helper import db
from templates.base.requirements import get_current_user
from .chat_models import (
    ChatIdentity,
    ChatAttachment,
    ChatAttachmentChunk,
    ChatMessage,
    Contact,
    ChatRoom,
    ChatRoomMember,
    FavoriteMessage,
    ChatReaction,
    ChatPollVote,
    PinnedMessage,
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
    users = (db.session.query(User, ChatIdentity.public_key)
             .outerjoin(ChatIdentity, ChatIdentity.user_id == User.id)
             .filter(User.is_active.is_(True)))
    if room.saved_owner_id is not None:
        # Even a stray membership row cannot expand the self-chat roster.
        users = users.filter(User.id == room.saved_owner_id)
    else:
        users = users.filter((User.organization_id == room.organization_id) | User.id.in_(members))
        if room.is_private:
            users = users.filter(User.id.in_(members))
    return [
        dict(
            user_id=u.id,
            username=u.username,
            display_name=u.display_name,
            avatar=f"/users/avatar/{u.id}" if u.avatar else None,
            role="owner" if room.saved_owner_id == u.id else members.get(u.id, "virtual"),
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
        sender_display_name=msg.sender.display_name,
        sender_avatar=f"/users/avatar/{msg.sender_id}" if msg.sender.avatar else None,
        created_at=msg.created_at.isoformat(),
        counter=msg.counter,
        key_version=msg.key_version,
        edited_at=msg.edited_at.isoformat() if msg.edited_at else None,
        message_type=msg.message_type,
        poll_closed_at=msg.poll_closed_at.isoformat() if msg.poll_closed_at else None,
    )
    if msg.key_version == -2:
        packet = json.loads(msg.ciphertext)
        result.update(
            attachment_id=packet["attachment_id"],
            sender_key=packet["sender_key"],
            ciphertext=packet["ciphertext"],
            envelope=packet["envelopes"].get(str(uid)),
            file_envelope=packet["file_envelopes"].get(str(uid)),
        )
    elif msg.key_version == -1:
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


def key_vault():
    """Use a dedicated persistent secret; never derive it from Flask SECRET_KEY."""
    secret = current_app.config.get("CHAT_KEY_ENCRYPTION_KEY") or os.environ.get("CHAT_KEY_ENCRYPTION_KEY")
    if not isinstance(secret, str):
        raise RuntimeError("CHAT_KEY_ENCRYPTION_KEY must be configured")
    try:
        return Fernet(secret.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise RuntimeError("CHAT_KEY_ENCRYPTION_KEY must be a Fernet key") from exc


def selected_message_ids():
    data = request.get_json(silent=True) or {}
    ids = data.get("message_ids")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 50
            or any(type(mid) is not int or not 0 < mid <= 2147483647 for mid in ids)
            or len(set(ids)) != len(ids)):
        abort(400)
    return data, ids


def delete_message_rows(ids):
    # Explicit cleanup also covers isolated databases without FK cascades.
    attachment_ids = db.select(ChatAttachment.id).where(ChatAttachment.message_id.in_(ids))
    ChatAttachmentChunk.query.filter(ChatAttachmentChunk.attachment_id.in_(attachment_ids)).delete(synchronize_session=False)
    ChatAttachment.query.filter(ChatAttachment.message_id.in_(ids)).delete(synchronize_session=False)
    for model in (FavoriteMessage, PinnedMessage, ChatReaction, ChatPollVote):
        model.query.filter(model.message_id.in_(ids)).delete(synchronize_session=False)
    ChatMessage.query.filter(ChatMessage.id.in_(ids)).delete(synchronize_session=False)


def register_delivery(bp):
    @bp.route("/api/me/key", methods=["GET", "POST"])
    def identity():
        uid = get_current_user().id
        identity = ChatIdentity.query.filter_by(user_id=uid).first()
        if request.method == "GET" and identity:
            if identity.private_key_encrypted:
                try:
                    private_key = key_vault().decrypt(identity.private_key_encrypted.encode()).decode("ascii")
                except RuntimeError as exc:
                    current_app.logger.error("Chat key vault is not configured")
                    return jsonify(error="Автоматическое подключение не настроено администратором."), 503
                except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
                    current_app.logger.exception("Unable to decrypt chat key for user %s", uid)
                    return jsonify(error="Не удалось восстановить ключ чата. Обратитесь к администратору."), 503
                response = jsonify(public_key=identity.public_key, private_key=private_key)
                response.headers["Cache-Control"] = "no-store"
                response.headers["Pragma"] = "no-cache"
                return response
            # Existing accounts opt in through an already trusted browser.
            return jsonify(public_key=identity.public_key, private_key=None, recovery_required=True)
        if request.method == "POST":
            data = request.get_json() or {}
            key = data.get("public_key")
            private_key = data.get("private_key")
            if not valid64(key, 32, 32):
                abort(400)
            if not valid64(private_key, 32, 32):
                abort(400)
            try:
                private_raw = base64.b64decode(private_key, validate=True)
                derived_public = base64.b64encode(bytes(PrivateKey(private_raw).public_key)).decode("ascii")
            except Exception:
                abort(400)
            if derived_public != key:
                abort(400)
            encrypted_private = key_vault().encrypt(private_key.encode("ascii")).decode("ascii")
            replace_existing = data.get("replace_existing") is True
            if not identity:
                db.session.add(
                    ChatIdentity(
                        user_id=uid,
                        public_key=key,
                        private_key_encrypted=encrypted_private,
                        fingerprint=hashlib.sha256(key.encode()).hexdigest(),
                    )
                )
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                identity = ChatIdentity.query.filter_by(user_id=uid).one()
            if identity.public_key != key:
                if not replace_existing:
                    return jsonify(error="Ключ аккаунта не совпадает с зарегистрированным"), 409
                identity.public_key = key
                identity.private_key_encrypted = encrypted_private
                identity.fingerprint = hashlib.sha256(key.encode()).hexdigest()
                db.session.commit()
                return jsonify(public_key=identity.public_key, replaced=True)
            if not identity.private_key_encrypted:
                identity.private_key_encrypted = encrypted_private
                db.session.commit()
            else:
                stored = key_vault().decrypt(identity.private_key_encrypted.encode()).decode("ascii")
                if stored != private_key:
                    return jsonify(error="Закрытый ключ не совпадает с зарегистрированным"), 409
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
        if room.is_private and not room.is_group and room.saved_owner_id is None:
            peer_ids = [uid for (uid,) in db.session.query(ChatRoomMember.user_id)
                        .filter_by(room_id=rid).all() if uid != user.id]
            blocked = any(
                Contact.query.filter_by(user_id=blocker, contact_id=blocked_id, is_blocked=True).first()
                for blocker, blocked_id in [(user.id, peer_id) for peer_id in peer_ids]
                + [(peer_id, user.id) for peer_id in peer_ids]
            )
            if blocked:
                return jsonify(error='Отправка в этот личный чат невозможна: один из участников заблокировал другого.'), 403
        packet = request.get_json()
        if "broadcast" in packet:
            if room.saved_owner_id is not None:
                abort(403)
            from .broadcast import verify_target

            verify_target(user, room, packet["broadcast"])
            room.is_broadcast = True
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
            "contact",
            "poll",
        ):
            abort(400)
        poll_option_ids = packet.get("poll_option_ids")
        if packet["message_type"] == "poll":
            if (not isinstance(poll_option_ids, list) or not 2 <= len(poll_option_ids) <= 10
                    or len(set(poll_option_ids)) != len(poll_option_ids)
                    or not all(isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value) for value in poll_option_ids)
                    or not isinstance(packet.get("poll_multiple_choice", False), bool)):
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
                dict(sender_key=keys[str(user.id)], ciphertext=ct, envelopes=env,
                     **({"poll_option_ids": poll_option_ids, "poll_multiple_choice": packet.get("poll_multiple_choice", False)} if packet["message_type"] == "poll" else {})),
                separators=(",", ":"),
            ),
        )
        db.session.add(msg)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify(error="Конфликт отправки. Повторите попытку."), 409
        notify_users((int(i) for i in keys), room_id=rid, sender_id=user.id)
        from .push import enqueue_push
        enqueue_push(msg.id)
        return jsonify(id=msg.id), 201

    @bp.delete("/api/messages/<int:mid>")
    def delete_message(mid):
        user = get_current_user()
        msg = ChatMessage.query.filter_by(id=mid).with_for_update().first()
        if (not msg or msg.sender_id != user.id
                or not user_can_access_room(user, db.session.get(ChatRoom, msg.room_id))):
            abort(403)
        room_id, sender_id = msg.room_id, user.id
        recipients = [p["user_id"] for p in roster(db.session.get(ChatRoom, room_id))]
        delete_message_rows([mid])
        db.session.commit()
        notify_users(recipients, room_id=room_id, sender_id=sender_id)
        return jsonify(ok=True)

    @bp.post("/api/rooms/<int:rid>/messages/bulk-delete")
    def delete_selected(rid):
        user = get_current_user()
        room = db.session.get(ChatRoom, rid)
        if not user_can_access_room(user, room):
            abort(403)
        _, ids = selected_message_ids()
        messages = ChatMessage.query.filter(ChatMessage.id.in_(ids), ChatMessage.room_id == rid).order_by(
            ChatMessage.id).with_for_update().all()
        # Validate the entire selection before any deletion.
        if len(messages) != len(ids) or any(msg.sender_id != user.id for msg in messages):
            abort(403)
        recipients = [p["user_id"] for p in roster(room)]
        sender_id = user.id
        delete_message_rows(ids)
        db.session.commit()
        notify_users(recipients, room_id=rid, sender_id=sender_id)
        return jsonify(deleted=ids)

    @bp.post("/api/rooms/<int:rid>/favorites/bulk")
    def favorite_selected(rid):
        from .chat_routes import chat_state_insert
        user = get_current_user()
        if not user_can_access_room(user, db.session.get(ChatRoom, rid)):
            abort(403)
        data, ids = selected_message_ids()
        if type(data.get("favorite")) is not bool:
            abort(400)
        messages = ChatMessage.query.filter(ChatMessage.id.in_(ids), ChatMessage.room_id == rid).order_by(
            ChatMessage.id).with_for_update().all()
        if len(messages) != len(ids):
            abort(403)
        if data["favorite"]:
            stmt = chat_state_insert(FavoriteMessage).values([
                {"user_id": user.id, "message_id": mid} for mid in ids
            ])
            db.session.execute(stmt.on_conflict_do_nothing(index_elements=["user_id", "message_id"]))
        else:
            FavoriteMessage.query.filter(FavoriteMessage.user_id == user.id, FavoriteMessage.message_id.in_(ids)).delete(
                synchronize_session=False)
        db.session.commit()
        return jsonify(message_ids=ids, favorite=data["favorite"])

    @bp.route("/api/messages/<int:mid>", methods=["PATCH"])
    def edit_message(mid):
        user = get_current_user()
        msg = db.session.get(ChatMessage, mid)
        if not msg or msg.sender_id != user.id:
            abort(404)
        room = db.session.get(ChatRoom, msg.room_id)
        if not user_can_access_room(user, room):
            abort(403)
        if msg.key_version != -1:
            return jsonify(error="Редактирование этого формата сообщения не поддерживается"), 409
        packet = request.get_json(silent=True) or {}
        ciphertext = packet.get("ciphertext")
        if not valid64(ciphertext, 41, 1_500_000):
            abort(400)
        stored = json.loads(msg.ciphertext)
        people = roster(room)
        keys = {str(person["user_id"]): person["public_key"] for person in people if person["public_key"]}
        if str(user.id) not in keys or (room.is_private and len(keys) != len(people)):
            return jsonify(error="Сначала все участники должны иметь ключ чата"), 409
        envelopes = packet.get("envelopes")
        if (packet.get("keys") != keys or not isinstance(envelopes, dict)
                or set(envelopes) != set(stored.get("envelopes", {})) or set(envelopes) != set(keys)):
            return jsonify(error="Нельзя изменить состав получателей редактируемого сообщения"), 409
        if not all(valid64(value, 72, 72) for value in envelopes.values()):
            abort(400)
        stored.update(sender_key=keys[str(user.id)], ciphertext=ciphertext, envelopes=envelopes)
        msg.ciphertext = json.dumps(stored, separators=(",", ":"))
        msg.edited_at = db.func.now()
        db.session.commit()
        notify_users((int(recipient) for recipient in keys), room_id=room.id, sender_id=user.id)
        return jsonify(ok=True, id=mid, edited_at=msg.edited_at.isoformat())
