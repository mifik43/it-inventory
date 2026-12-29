from .broadcast import can_broadcast, can_add_cross_org_chat_members, register_broadcast
from flask import Blueprint, render_template, request, jsonify, abort, Response, current_app
import json
import secrets
import base64
import json
import re
from datetime import datetime
from io import BytesIO
from PIL import Image, UnidentifiedImageError
from templates.base.requirements import login_required, get_current_user
from templates.base.database_helper import db
from templates.chat.chat_models import (
    ChatRoom,
    ChatRoomMember,
    ChatMessage,
    ChatIdentity,
    GroupSenderKey,
    GroupSenderKeyEnvelope,
    FavoriteMessage,
    Contact,
    ChatAttachment,
    ChatAttachmentChunk,
    PinnedMessage,
    ChatCommunity,
    ChatCommunityMember,
    ChatReadCursor,
    ChatRoomPreference,
    ChatReaction,
    ChatPollVote,
)
from templates.chat.chat_permissions import (
    has_chat_access, permitted_chat_user_ids,
    get_user_org_ids,
    user_can_access_room,
    user_can_delete_room,
    user_can_manage_room_members,
    get_default_creation_org_id,
    user_can_access_community,
    user_can_manage_community,
)

# Имя с опечаткой оставлено как основной экспорт (совместимость с app.py),
# и добавлен корректный алиас.
bluprint_chat_routes = Blueprint("chat", __name__, url_prefix="/chat")
blueprint_chat_routes = bluprint_chat_routes  # алиас без опечатки


@bluprint_chat_routes.route("/")
@login_required
def chat_page():
    user = get_current_user()
    return render_template(
        "chat/index.html", current_user=user, can_broadcast=can_broadcast()
    )


@bluprint_chat_routes.before_request
def protect_chat():
    user = get_current_user()
    if not user or not user.is_active:
        abort(401)
    if not has_chat_access(user):
        abort(403)
    browser_user = request.headers.get("X-Chat-User")
    if browser_user is not None and browser_user != str(user.id):
        return jsonify(error="Аккаунт изменился. Обновите страницу чата."), 403
    if request.method == "PUT" and request.content_length and request.content_length > 350_000:
        abort(413)
    if request.method == "POST" and not (request.endpoint or "").endswith(
        ("api_open_dm", "api_leave_room")
    ):
        limit = 2_000_000
        if request.content_length and request.content_length > limit:
            abort(413)
        if not isinstance(request.get_json(silent=True), dict):
            abort(400)
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(
        "X-Chat-User"
    ) != str(user.id):
        abort(403)


@bluprint_chat_routes.post("/api/rooms/<int:room_id>/attachments")
@login_required
def create_chat_attachment(room_id):
    user = get_current_user()
    room = db.session.get(ChatRoom, room_id)
    from .chat_permissions import can_send_to_room
    if not can_send_to_room(user, room):
        abort(403)
    packet = request.get_json(silent=True) or {}
    keys, file_envs = packet.get("keys"), packet.get("file_envelopes")
    from templates.chat.delivery import roster, valid64
    people = roster(room)
    expected = {str(p["user_id"]): p["public_key"] for p in people if p["public_key"]}
    if not expected or str(user.id) not in expected or keys != expected:
        return jsonify(error="Состав участников изменился или ключи не готовы."), 409
    if not isinstance(file_envs, dict) or file_envs.keys() != expected.keys():
        abort(400)
    if not all(valid64(v, 72, 72) for v in file_envs.values()):
        abort(400)
    if not valid64(packet.get("ciphertext"), 41, 4096):
        abort(400)
    msg_envs = packet.get("envelopes")
    if not isinstance(msg_envs, dict) or msg_envs.keys() != expected.keys() or not all(valid64(v, 72, 72) for v in msg_envs.values()):
        abort(400)
    count, size_bytes = packet.get("chunk_count"), packet.get("size")
    if not isinstance(count, int) or not isinstance(size_bytes, int) or not 1 <= size_bytes <= 200 * 1024 * 1024 or count != (size_bytes + 256 * 1024 - 1) // (256 * 1024):
        abort(400)
    attachment_id = secrets.token_hex(16)
    row = ChatAttachment(id=attachment_id, room_id=room_id, sender_id=user.id, chunk_count=count, size_bytes=size_bytes)
    db.session.add(row)
    db.session.flush()
    message = ChatMessage(
        room_id=room_id, sender_id=user.id,
        counter=(db.session.query(db.func.coalesce(db.func.max(ChatMessage.counter), -1)).filter_by(room_id=room_id, sender_id=user.id).scalar() + 1),
        key_version=-2, message_type="file",
        ciphertext=json.dumps({"attachment_id":attachment_id,"sender_key":expected[str(user.id)],"ciphertext":packet["ciphertext"],"envelopes":msg_envs,"file_envelopes":file_envs},separators=(",",":")),
    )
    db.session.add(message)
    db.session.flush()
    row.message_id = message.id
    db.session.commit()
    from templates.chat.chat_events import notify_users
    notify_users((int(i) for i in expected), room_id=room_id, sender_id=user.id)
    return jsonify(id=attachment_id), 201


@bluprint_chat_routes.put("/api/attachments/<attachment_id>/chunks/<int:chunk_index>")
@login_required
def upload_chat_attachment_chunk(attachment_id, chunk_index):
    user = get_current_user()
    from .chat_permissions import can_send_to_room
    row = ChatAttachment.query.filter_by(id=attachment_id).with_for_update().first()
    if not row or row.sender_id != user.id or row.complete or not can_send_to_room(user, db.session.get(ChatRoom, row.room_id)):
        abort(404)
    body = request.get_data(cache=False)
    expected_size = min(256 * 1024, row.size_bytes - chunk_index * 256 * 1024)
    if chunk_index < 0 or chunk_index >= row.chunk_count or request.content_length != expected_size + 40 or len(body) != expected_size + 40:
        abort(400)
    if db.session.get(ChatAttachmentChunk, (attachment_id, chunk_index)):
        return jsonify(error="Часть уже загружена."), 409
    db.session.add(ChatAttachmentChunk(attachment_id=attachment_id, chunk_index=chunk_index, ciphertext=body))
    row.uploaded_chunks += 1
    db.session.commit()
    return "", 204


@bluprint_chat_routes.post("/api/attachments/<attachment_id>/complete")
@login_required
def complete_chat_attachment(attachment_id):
    user = get_current_user()
    from .chat_permissions import can_send_to_room
    row = ChatAttachment.query.filter_by(id=attachment_id).with_for_update().first()
    if not row or row.sender_id != user.id or not can_send_to_room(user, db.session.get(ChatRoom, row.room_id)) or row.uploaded_chunks != row.chunk_count:
        abort(404)
    already_complete = row.complete
    row.complete = True
    db.session.commit()
    if not already_complete:
        from .chat_events import notify_message
        from .push import enqueue_push
        notify_message(row.message_id)
        enqueue_push(row.message_id)
    return jsonify(ok=True)


@bluprint_chat_routes.get("/api/attachments/<attachment_id>/chunks/<int:chunk_index>")
@login_required
def download_chat_attachment_chunk(attachment_id, chunk_index):
    user = get_current_user()
    row = db.session.get(ChatAttachment, attachment_id)
    if not row or not row.complete or chunk_index < 0 or chunk_index >= row.chunk_count or not user_can_access_room(user, db.session.get(ChatRoom, row.room_id)):
        abort(404)
    chunk = db.session.get(ChatAttachmentChunk, (attachment_id, chunk_index))
    if not chunk:
        abort(404)
    return Response(chunk.ciphertext, mimetype="application/octet-stream")


@bluprint_chat_routes.after_request
def private_response(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bluprint_chat_routes.get("/api/rooms")
@login_required
def api_rooms():
    user = get_current_user()
    member_rooms = db.session.query(ChatRoomMember.room_id).filter_by(user_id=user.id)
    visible = (
        ChatRoom.query.filter(
            (((~ChatRoom.is_private) & ChatRoom.community_id.is_(None)) | ChatRoom.id.in_(member_rooms) | (ChatRoom.saved_owner_id == user.id)),
            (ChatRoom.saved_owner_id.is_(None)) | (ChatRoom.saved_owner_id == user.id),
        )
        .all()
    )
    community_room_ids = db.session.query(ChatRoom.id).join(
        ChatCommunityMember, ChatCommunityMember.community_id == ChatRoom.community_id
    ).filter(ChatCommunityMember.user_id == user.id)
    community_rooms = ChatRoom.query.filter(ChatRoom.id.in_(community_room_ids)).all()
    visible = list({room.id: room for room in [*visible, *community_rooms]}.values())
    from models import User

    dm_ids = [r.id for r in visible if r.is_private and not r.is_group and r.saved_owner_id is None]
    names = {}
    avatars = {}
    avatar_ids = {}
    if dm_ids:
        name_rows = (
            db.session.query(ChatRoomMember.room_id, User.username, User.full_name,
                             User.id, User.avatar.is_not(None))
            .join(User, User.id == ChatRoomMember.user_id)
            .filter(ChatRoomMember.room_id.in_(dm_ids), User.id != user.id)
            .all()
        )
        names = {
            room_id: (full_name or '').strip() or username
            for room_id, username, full_name, _, _ in name_rows
        }
        avatars = {room_id: f"/users/avatar/{uid}" if has_avatar else None
                   for room_id, _, _, uid, has_avatar in name_rows}
        avatar_ids = {room_id: uid for room_id, _, _, uid, _ in name_rows}
    last_message_ids = {
        room_id: message_id
        for room_id, message_id in db.session.query(
            ChatMessage.room_id, db.func.max(ChatMessage.id)
        ).filter(ChatMessage.room_id.in_([r.id for r in visible] or [-1]))
         .group_by(ChatMessage.room_id).all()
    }
    last_message_edits = dict(db.session.query(ChatMessage.id, ChatMessage.edited_at)
                              .filter(ChatMessage.id.in_(list(last_message_ids.values()) or [-1])).all())
    visible_ids = [room.id for room in visible]
    preferences = {pref.room_id: pref for pref in ChatRoomPreference.query.join(
        ChatRoomMember, (ChatRoomMember.room_id == ChatRoomPreference.room_id)
        & (ChatRoomMember.user_id == ChatRoomPreference.user_id)
    ).filter(ChatRoomPreference.user_id == user.id,
             ChatRoomPreference.room_id.in_(visible_ids or [-1])).all()}
    read_cursors = dict(db.session.query(ChatReadCursor.room_id, ChatReadCursor.message_id).filter(
        ChatReadCursor.user_id == user.id, ChatReadCursor.room_id.in_(visible_ids or [-1])
    ).all())
    unread_counts = {room.id: 0 for room in visible}
    if unread_counts:
        unread_rows = (
            db.session.query(ChatMessage.room_id, db.func.count(ChatMessage.id))
            .outerjoin(
                ChatReadCursor,
                (ChatReadCursor.room_id == ChatMessage.room_id)
                & (ChatReadCursor.user_id == user.id),
            )
            .filter(
                ChatMessage.room_id.in_(unread_counts),
                ChatMessage.sender_id != user.id,
                ChatMessage.id > db.func.coalesce(ChatReadCursor.message_id, 0),
            )
            .group_by(ChatMessage.room_id)
            .all()
        )
        unread_counts.update(dict(unread_rows))
    visible.sort(key=lambda room: (
        bool(preferences.get(room.id) and preferences[room.id].state == 'pinned'),
        preferences[room.id].updated_at.isoformat()
        if preferences.get(room.id) and preferences[room.id].state == 'pinned' else '',
        bool(room.is_broadcast),
        last_message_ids.get(room.id, 0),
        room.id,
    ), reverse=True)
    result = [
            {
                "id": r.id,
                "name": "Избранное" if r.saved_owner_id is not None else names.get(r.id, r.name),
                "is_saved": r.saved_owner_id == user.id,
                "is_group": r.is_group,
                "is_private": r.is_private,
                "is_broadcast": r.is_broadcast,
                "member_count": 1 if r.saved_owner_id is not None else ChatRoomMember.query.filter_by(room_id=r.id).count(),
                "cover_url": f"/chat/api/rooms/{r.id}/cover?v={r.id}" if r.cover_image else None,
                "avatar_url": avatars.get(r.id),
                "avatar_id": avatar_ids.get(r.id, r.id),
                "can_manage_room": r.saved_owner_id is None and r.creator_id == user.id,
                "community_id": r.community_id,
                "community_name": r.community.name if r.community_id and r.community else None,
                "pinned_count": PinnedMessage.query.filter_by(room_id=r.id).count(),
                "joined": r.saved_owner_id == user.id or ChatRoomMember.query.filter_by(room_id=r.id,user_id=user.id).first() is not None,
                "organization_id": r.organization_id,
                "creator_id": r.creator_id,
                "last_message_at": (db.session.query(db.func.max(ChatMessage.created_at)).filter_by(room_id=r.id).scalar() or r.created_at).isoformat(),
                "last_message_id": last_message_ids.get(r.id, 0),
                "last_message_edited_at": (last_message_edits[last_message_ids[r.id]].isoformat()
                    if r.id in last_message_ids and last_message_edits.get(last_message_ids[r.id]) else None),
                "unread_count": unread_counts.get(r.id, 0),
                "read_cursor_id": read_cursors.get(r.id, 0),
                "preference_state": preferences[r.id].state if r.id in preferences else "normal",
                "push_muted": bool(preferences.get(r.id) and preferences[r.id].push_muted),
                "preference_updated_at": preferences[r.id].updated_at.isoformat() if r.id in preferences else None,
                "can_manage_members": r.saved_owner_id is None and (r.is_group or not r.is_private) and r.creator_id == user.id,
            }
            for r in visible
        ]
    return jsonify(result)


def chat_state_insert(model):
    # The application uses PostgreSQL; SQLite is supported by isolated tests.
    if db.engine.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif db.engine.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise RuntimeError("Unsupported chat database")
    return insert(model)


@bluprint_chat_routes.put("/api/rooms/<int:room_id>/preference")
@login_required
def api_room_preference(room_id):
    user = get_current_user()
    room = db.session.get(ChatRoom, room_id)
    if not room:
        return jsonify(error="Чат не найден"), 404
    if not user_can_access_room(user, room) or room.saved_owner_id is not None or not ChatRoomMember.query.filter_by(
            room_id=room_id, user_id=user.id).first():
        return jsonify(error="Нет доступа к комнате"), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"state"} or data["state"] not in (
            "normal", "pinned", "archived"):
        return jsonify(error="Некорректное состояние чата"), 400
    stmt = chat_state_insert(ChatRoomPreference).values(
        user_id=user.id, room_id=room_id, state=data["state"], updated_at=db.func.now()
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["user_id", "room_id"],
        set_={"state": stmt.excluded.state, "updated_at": db.func.now()},
        where=ChatRoomPreference.state != stmt.excluded.state
    )
    db.session.execute(stmt)
    db.session.commit()
    preference = db.session.get(ChatRoomPreference, (user.id, room_id))
    # No other participants receive personal preference changes.
    from templates.chat.chat_events import notify_users
    notify_users([user.id])
    return jsonify(state=preference.state, updated_at=preference.updated_at.isoformat())


def active_room_member_ids(room):
    if room.saved_owner_id is not None:
        return {room.saved_owner_id}
    from models import User
    members = db.session.query(ChatRoomMember.user_id).join(
        User, User.id == ChatRoomMember.user_id
    ).filter(ChatRoomMember.room_id == room.id, User.is_active.is_(True), User.id.in_(permitted_chat_user_ids()))
    if room.community_id:
        members = members.join(ChatCommunityMember, (
            ChatCommunityMember.user_id == ChatRoomMember.user_id
        ) & (ChatCommunityMember.community_id == room.community_id))
    return {uid for (uid,) in members.all()}


def attach_read_receipts(result, messages, room, sender_id):
    """Only the author receives counts; current recipients must have an envelope."""
    recipient_ids = active_room_member_ids(room) - {sender_id}
    if not recipient_ids:
        return
    cursors = dict(db.session.query(ChatReadCursor.user_id, ChatReadCursor.message_id).filter(
        ChatReadCursor.room_id == room.id, ChatReadCursor.user_id.in_(recipient_ids)
    ).all())
    for item, message in zip(result, messages):
        if message.sender_id != sender_id or message.key_version not in (-1, -2):
            continue
        try:
            envelopes = json.loads(message.ciphertext).get("envelopes") or {}
        except (ValueError, AttributeError):
            continue
        if not isinstance(envelopes, dict):
            continue
        recipients = {uid for uid in recipient_ids if envelopes.get(str(uid))}
        if recipients:
            item["read_receipts"] = {
                "read_count": sum(cursors.get(uid, 0) >= message.id for uid in recipients),
                "recipient_count": len(recipients),
            }


@bluprint_chat_routes.get("/api/rooms/previews")
@login_required
def api_room_previews():
    """Return the latest bounded ciphertext only for joined, readable rooms.

    The browser decrypts previews with its existing key. This endpoint neither
    marks messages read nor returns another recipient's envelope or file key.
    """
    raw_ids = request.args.get("ids", "").split(",")
    if len(raw_ids) > 30 or any(not item.isascii() or not item.isdigit() for item in raw_ids):
        return jsonify(error="Укажите не более 30 идентификаторов чатов"), 400
    try:
        room_ids = {int(item) for item in raw_ids}
    except ValueError:
        return jsonify(error="Некорректный идентификатор чата"), 400
    if not room_ids or any(not 0 < item <= 2**31 - 1 for item in room_ids):
        return jsonify(error="Некорректный идентификатор чата"), 400

    user = get_current_user()
    rooms = ChatRoom.query.join(ChatRoomMember, ChatRoomMember.room_id == ChatRoom.id).filter(
        ChatRoom.id.in_(room_ids), ChatRoomMember.user_id == user.id
    ).all()
    allowed = [room.id for room in rooms if user_can_access_room(user, room)]
    latest_ids = [message_id for (message_id,) in db.session.query(db.func.max(ChatMessage.id))
                  .filter(ChatMessage.room_id.in_(allowed or [-1]))
                  .group_by(ChatMessage.room_id).all()]

    # Large inline files and legacy messages get a generic label, not a huge
    # ciphertext or historical-key lookup when the sidebar refreshes.
    from templates.chat.delivery import serialize
    metadata = db.session.query(
        ChatMessage.id, ChatMessage.room_id, ChatMessage.sender_id,
        ChatMessage.message_type, ChatMessage.edited_at, ChatMessage.key_version,
        db.func.length(ChatMessage.ciphertext)
    ).filter(ChatMessage.id.in_(latest_ids or [-1])).all()
    small_ids = [row[0] for row in metadata if row[5] in (-1, -2) and row[6] <= 64 * 1024]
    small = {message.id: message for message in ChatMessage.query.filter(
        ChatMessage.id.in_(small_ids or [-1])
    ).all()}
    result = []
    for mid, rid, sender, kind, edited_at, _, _ in metadata:
        item = {"id": mid, "room_id": rid, "sender_id": sender, "message_type": kind,
                "edited_at": edited_at.isoformat() if edited_at else None}
        if mid in small:
            try:
                encrypted = serialize(small[mid], user.id)
                item.update({key: value for key, value in encrypted.items()
                             if key not in ("file_envelope", "attachment_id")})
            except (ValueError, KeyError, TypeError):
                # Old malformed records should not make all previews disappear.
                pass
        result.append(item)
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    return response


@bluprint_chat_routes.route("/api/rooms/<int:room_id>/read-cursor", methods=["GET", "PUT"])
@login_required
def api_room_read_cursor(room_id):
    user = get_current_user()
    if room_id == 0:
        return jsonify(error="Избранное не имеет счётчика прочтения"), 400
    room = db.session.get(ChatRoom, room_id)
    if not room:
        return jsonify(error="Чат не найден"), 404
    if not user_can_access_room(user, room):
        return jsonify(error="Нет доступа к комнате"), 403
    if request.method == "GET":
        cursor = ChatReadCursor.query.filter_by(user_id=user.id, room_id=room_id).first()
        return jsonify(message_id=cursor.message_id if cursor else 0)
    data = request.get_json(silent=True) or {}
    try:
        message_id = int(data.get("message_id"))
        if message_id < 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify(error="Некорректный ID сообщения"), 400
    if message_id:
        message = ChatMessage.query.filter_by(id=message_id, room_id=room_id).first()
        if not message:
            return jsonify(error="Сообщение не найдено в комнате"), 400
    # An atomic, monotonic update prevents an older device from undoing a
    # read cursor written concurrently by another device.
    stmt = chat_state_insert(ChatReadCursor).values(
        user_id=user.id, room_id=room_id, message_id=message_id, updated_at=db.func.now()
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["user_id", "room_id"],
        set_={"message_id": stmt.excluded.message_id, "updated_at": db.func.now()},
        where=ChatReadCursor.message_id < stmt.excluded.message_id
    )
    changed = db.session.execute(stmt).rowcount
    db.session.commit()
    cursor = db.session.get(ChatReadCursor, (user.id, room_id))
    if changed and message_id:
        from templates.chat.chat_events import notify_read_cursor
        notify_read_cursor(active_room_member_ids(room) | {user.id}, room_id)
    return jsonify(message_id=cursor.message_id)


@bluprint_chat_routes.post('/api/rooms/<int:room_id>/join')
@login_required
def api_join_public_room(room_id):
    user=get_current_user(); room=db.session.get(ChatRoom,room_id)
    if not room or room.is_private or room.community_id:
        return jsonify(error='Публичная комната не найдена или нет доступа'),404
    if not ChatRoomMember.query.filter_by(room_id=room_id,user_id=user.id).first():
        db.session.add(ChatRoomMember(room_id=room_id,user_id=user.id,role='member'))
        db.session.commit()
    return jsonify(ok=True)


@bluprint_chat_routes.route("/api/rooms", methods=["POST"])
@login_required
def api_create_room():
    from models import User

    user = get_current_user()
    data = request.get_json() or {}
    name = data.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if not name or len(name) > 120:
        return jsonify({"error": "Название обязательно"}), 400

    org_id = get_default_creation_org_id(user, data.get("organization_id"))
    # ИСПРАВЛЕНО: убран обход проверки через user.organization_id.
    # Пользователь без видимых организаций создавать чаты не может.
    if org_id is None:
        return jsonify({"error": "Нет доступных организаций для создания чата"}), 403
    community_id = data.get('community_id')
    community = None
    if community_id is not None:
        try: community_id = int(community_id)
        except (TypeError, ValueError): return jsonify(error='Неверный ID сообщества'), 400
        community = db.session.get(ChatCommunity, community_id)
        if not user_can_access_community(user, community) or not user_can_manage_community(user, community):
            return jsonify(error='Нет прав создавать чат в этом сообществе'), 403
        if community.organization_id != org_id:
            return jsonify(error='Организация сообщества не совпадает'), 400

    # Список участников, выбранных при создании
    member_ids = data.get("member_ids") or []
    if not isinstance(member_ids, list):
        return jsonify({"error": "member_ids должен быть списком"}), 400
    try:
        member_ids = [int(x) for x in member_ids]
    except (TypeError, ValueError):
        return jsonify({"error": "member_ids должен содержать числа"}), 400

    # Убираем дубликаты и себя (себя добавим отдельно как owner)
    member_ids = list({mid for mid in member_ids if mid != user.id})

    # Проверяем, что приглашённые существуют и доступны пользователю
    if member_ids:
        allowed = User.query.filter(
            User.id.in_(member_ids),
            User.is_active.is_(True),
            User.id.in_(permitted_chat_user_ids()),
        )
        if not can_add_cross_org_chat_members():
            allowed = allowed.filter(User.organization_id == org_id)
        allowed_users = allowed.all()
        allowed_ids = {u.id for u in allowed_users}
        blocked = set(member_ids) - allowed_ids
        if blocked:
            return (
                jsonify(
                    {
                        "error": f"Пользователи недоступны для приглашения: {sorted(blocked)}"
                    }
                ),
                403,
            )

    try:
        room = ChatRoom(
            name=name,
            organization_id=org_id,
            is_group=bool(data.get("is_group", False)),
            is_private=bool(data.get("is_private", False)),
            creator_id=user.id,
            community_id=community.id if community else None,
        )
        db.session.add(room)
        db.session.flush()

        db.session.add(
            ChatRoomMember(
                room_id=room.id,
                user_id=user.id,
                role="owner",
            )
        )
        if community:
            for community_member in ChatCommunityMember.query.filter_by(community_id=community.id).all():
                if community_member.user_id != user.id and community_member.user_id not in member_ids:
                    member_ids.append(community_member.user_id)
        for mid in member_ids:
            if ChatRoomMember.query.filter_by(room_id=room.id, user_id=mid).first():
                continue
            db.session.add(
                ChatRoomMember(
                    room_id=room.id,
                    user_id=mid,
                    role="member",
                )
            )
        # Snapshot response before commit expires ORM objects. The successful DB
        # transaction is independent of best-effort live notification delivery.
        room_id, room_name, room_org_id = room.id, room.name, room.organization_id
        db.session.commit()
    except Exception:
        db.session.rollback()
        # Driver exceptions may include the private room name and membership.
        current_app.logger.error("Не удалось сохранить новый чат")
        return jsonify({"error": "Не удалось создать чат, попробуйте позже"}), 500

    from templates.chat.chat_events import notify_member_added

    for mid in member_ids:
        try:
            notify_member_added(room_org_id, room_id, mid)
        except Exception:
            # A failed notification cannot turn a committed room into a failed
            # creation response and entice the sender to create a duplicate.
            db.session.rollback()
            current_app.logger.warning("Чат создан, оперативное уведомление не доставлено")

    return jsonify(id=room_id, name=room_name, member_ids=member_ids), 201


@bluprint_chat_routes.route("/api/rooms/<int:room_id>/members", methods=["GET"])
@login_required
def api_room_members(room_id):
    user = get_current_user()
    room = db.session.get(ChatRoom, room_id)
    if not room:
        return jsonify({"error": "Чат не найден"}), 404
    if not user_can_access_room(user, room):
        return jsonify({"error": "Нет доступа к комнате"}), 403

    from templates.chat.delivery import roster

    return jsonify(roster(room))


@bluprint_chat_routes.route("/api/rooms/<int:room_id>/messages", methods=["GET"])
@login_required
def api_room_messages(room_id):
    user = get_current_user()
    if room_id == 0:
        from templates.chat.delivery import serialize
        try:
            limit = max(1, min(int(request.args.get("limit", 200)), 500))
        except (TypeError, ValueError):
            limit = 200
        before_id = request.args.get("before_id", type=int)
        query = (db.session.query(ChatMessage, ChatRoom.name)
                .join(FavoriteMessage, FavoriteMessage.message_id == ChatMessage.id)
                .join(ChatRoom, ChatRoom.id == ChatMessage.room_id)
                .filter(FavoriteMessage.user_id == user.id))
        if before_id:
            query = query.filter(ChatMessage.id < before_id)
        rows = query.order_by(ChatMessage.id.desc()).limit(limit).all()[::-1]
        result = []
        for message, source_name in rows:
            source_room = db.session.get(ChatRoom, message.room_id)
            if not source_room or not user_can_access_room(user, source_room):
                continue
            item = serialize(message, user.id)
            item['source_room_name'] = source_name
            item['source_room_id'] = message.room_id
            item['pinned'] = False
            item['reactions'] = []
            result.append(item)
        return jsonify(result)
    room = db.session.get(ChatRoom, room_id)
    if not room:
        return jsonify({"error": "Чат не найден"}), 404
    if not user_can_access_room(user, room):
        return jsonify({"error": "Нет доступа к комнате"}), 403

    # ИСПРАВЛЕНО: раньше брали ПЕРВЫЕ 200 сообщений — после 201-го
    # новые через этот эндпоинт не приходили. Теперь берём последние
    # limit и разворачиваем. Плюс пагинация через before_id.
    try:
        limit = max(1, min(int(request.args.get("limit", 200)), 500))
    except (TypeError, ValueError):
        limit = 200
    before_id = request.args.get("before_id", type=int)

    query = ChatMessage.query.filter_by(room_id=room.id)
    if before_id:
        query = query.filter(ChatMessage.id < before_id)
    messages = (query.order_by(ChatMessage.id.desc()).limit(limit).all())[::-1]

    from templates.chat.delivery import serialize
    pinned_ids = {row[0] for row in db.session.query(PinnedMessage.message_id).filter_by(room_id=room.id).all()}
    result = [serialize(message, user.id) for message in messages]
    attach_read_receipts(result, messages, room, user.id)
    for item in result: item['pinned'] = item['id'] in pinned_ids
    reaction_rows = (
        db.session.query(ChatReaction.message_id, ChatReaction.emoji, db.func.count(ChatReaction.id),
                         db.func.max(db.case((ChatReaction.user_id == user.id, 1), else_=0)))
        .join(ChatMessage, ChatMessage.id == ChatReaction.message_id)
        .filter(ChatMessage.room_id == room.id, ChatMessage.id.in_([item['id'] for item in result] or [-1]))
        .group_by(ChatReaction.message_id, ChatReaction.emoji)
        .all()
    )
    reactions_by_message = {}
    for message_id, emoji, count, mine in reaction_rows:
        reactions_by_message.setdefault(message_id, []).append({"emoji": emoji, "count": count, "mine": bool(mine)})
    for item in result: item['reactions'] = reactions_by_message.get(item['id'], [])
    poll_ids = [item['id'] for item in result if item['message_type'] == 'poll']
    vote_rows = (db.session.query(ChatPollVote.message_id, ChatPollVote.option_id,
                                  db.func.count(ChatPollVote.id),
                                  db.func.max(db.case((ChatPollVote.user_id == user.id, 1), else_=0)))
                 .filter(ChatPollVote.message_id.in_(poll_ids or [-1]))
                 .group_by(ChatPollVote.message_id, ChatPollVote.option_id).all())
    votes_by_message = {}
    for mid, option_id, count, mine in vote_rows:
        votes_by_message.setdefault(mid, {'counts': {}, 'mine': []})
        votes_by_message[mid]['counts'][option_id] = count
        if mine:
            votes_by_message[mid]['mine'].append(option_id)
    for item in result:
        if item['message_type'] == 'poll':
            item['poll_votes'] = votes_by_message.get(item['id'], {'counts': {}, 'mine': []})
    return jsonify(result)


@bluprint_chat_routes.route("/api/rooms/<int:room_id>", methods=["DELETE"])
@login_required
def api_delete_room(room_id):
    user = get_current_user()
    room = ChatRoom.query.filter_by(id=room_id).with_for_update().first()
    if not room:
        return jsonify({"error": "Чат не найден"}), 404
    if not user_can_delete_room(user, room):
        return jsonify({"error": "Нет прав на удаление этой комнаты"}), 403

    rid = room.id

    GroupSenderKeyEnvelope.query.filter(
        GroupSenderKeyEnvelope.sender_key_id.in_(
            db.session.query(GroupSenderKey.id).filter_by(room_id=rid)
        )
    ).delete(synchronize_session=False)
    FavoriteMessage.query.filter(
        FavoriteMessage.message_id.in_(
            db.session.query(ChatMessage.id).filter_by(room_id=rid)
        )
    ).delete(synchronize_session=False)
    ChatMessage.query.filter_by(room_id=rid).delete(synchronize_session=False)
    PinnedMessage.query.filter_by(room_id=rid).delete(synchronize_session=False)
    ChatRoomMember.query.filter_by(room_id=rid).delete(synchronize_session=False)
    GroupSenderKey.query.filter_by(room_id=rid).delete(synchronize_session=False)
    db.session.delete(room)
    db.session.commit()

    return jsonify({"ok": True, "room_id": rid})


@bluprint_chat_routes.post('/api/rooms/<int:room_id>/transfer')
@login_required
def api_transfer_room(room_id):
    user = get_current_user()
    room = ChatRoom.query.filter_by(id=room_id).with_for_update().first()
    if not room or room.saved_owner_id is not None or room.creator_id != user.id:
        abort(403)
    if room.community_id:
        return jsonify(error='Владение чатом сообщества управляется владельцем сообщества.'), 409
    try:
        recipient_id = int((request.get_json() or {}).get('user_id'))
    except (TypeError, ValueError):
        return jsonify(error='Укажите участника чата'), 400
    member = ChatRoomMember.query.filter_by(room_id=room_id, user_id=recipient_id).first()
    if not member or recipient_id == user.id:
        return jsonify(error='Передать владение можно только участнику чата'), 400
    room.creator_id = recipient_id
    member.role = 'owner'
    old_member = ChatRoomMember.query.filter_by(room_id=room_id, user_id=user.id).first()
    if old_member:
        old_member.role = 'member'
    db.session.commit()
    return jsonify(ok=True, creator_id=recipient_id)


@bluprint_chat_routes.get('/api/rooms/<int:room_id>/cover')
@login_required
def api_room_cover(room_id):
    user = get_current_user()
    room = db.session.get(ChatRoom, room_id)
    if not user_can_access_room(user, room) or not room.cover_image:
        abort(404)
    response = Response(room.cover_image, mimetype=room.cover_mime or 'image/jpeg')
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@bluprint_chat_routes.put('/api/rooms/<int:room_id>/cover')
@login_required
def api_set_room_cover(room_id):
    user = get_current_user()
    room = db.session.get(ChatRoom, room_id)
    if not room or room.saved_owner_id is not None or room.creator_id != user.id:
        abort(403)
    packet = request.get_json() or {}
    data = packet.get('data')
    if data is None:
        room.cover_image = room.cover_mime = None
        db.session.commit()
        return jsonify(ok=True, cover_url=None)
    if not isinstance(data, str) or len(data) > 2_000_000 or not data.startswith('data:image/'):
        return jsonify(error='Обложка должна быть изображением до 1,5 МБ'), 400
    try:
        header, encoded = data.split(',', 1)
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > 1_500_000:
            raise ValueError
        image = Image.open(BytesIO(raw))
        image.load()
        if image.format not in ('JPEG', 'PNG', 'WEBP') or image.width > 4096 or image.height > 4096:
            raise ValueError
        output = BytesIO()
        image.convert('RGB').save(output, format='JPEG', quality=85, optimize=True)
    except (ValueError, UnidentifiedImageError, OSError):
        return jsonify(error='Некорректное изображение. Поддерживаются JPEG, PNG и WebP.'), 400
    room.cover_image, room.cover_mime = output.getvalue(), 'image/jpeg'
    db.session.commit()
    return jsonify(ok=True, cover_url=f'/chat/api/rooms/{room.id}/cover?v={room.id}-{len(room.cover_image)}')


@bluprint_chat_routes.route("/api/users", methods=["GET"])
@login_required
def api_list_users():
    from models import User, Organization

    user = get_current_user()
    query = User.query.filter_by(is_active=True).filter(User.id.in_(permitted_chat_user_ids()))

    org_ids = get_user_org_ids(user)
    cross_org_manager = can_add_cross_org_chat_members()
    if not cross_org_manager:
        query = query.filter(User.organization_id.in_(org_ids))

    room_id = request.args.get("room_id", type=int)
    exclude_ids = set()
    if room_id:
        room = db.session.get(ChatRoom, room_id)
        if not user_can_manage_room_members(user, room):
            return jsonify({"error": "Нет доступа"}), 403
        if not cross_org_manager:
            query = query.filter_by(organization_id=room.organization_id)
        exclude_ids = {
            m.user_id for m in ChatRoomMember.query.filter_by(room_id=room_id).all()
        }

    users = query.order_by(User.id).all()
    identity_ids = {row[0] for row in db.session.query(ChatIdentity.user_id).all()}

    org_ids_to_fetch = {getattr(u, "organization_id", None) for u in users}
    org_ids_to_fetch.discard(None)
    org_names = {}
    if org_ids_to_fetch:
        for o in Organization.query.filter(Organization.id.in_(org_ids_to_fetch)).all():
            org_names[o.id] = getattr(o, "name", f"org#{o.id}")

    return jsonify(
        [
            {
                "id": u.id,
                "username": getattr(u, "username", None) or f"user#{u.id}",
                "display_name": u.display_name,
                "avatar": f"/users/avatar/{u.id}" if u.avatar else None,
                "organization_id": getattr(u, "organization_id", None),
                "organization_name": org_names.get(getattr(u, "organization_id", None)),
                "has_identity": u.id in identity_ids,
            }
            for u in users
            if u.id not in exclude_ids
        ]
    )


@bluprint_chat_routes.get('/api/communities')
@login_required
def api_communities():
    user = get_current_user()
    member_ids = db.session.query(ChatCommunityMember.community_id).filter_by(user_id=user.id)
    communities = ChatCommunity.query.filter(
        ChatCommunity.id.in_(member_ids) | (ChatCommunity.is_private.is_(False))
    ).order_by(ChatCommunity.name).all()
    return jsonify([{
        'id': community.id, 'name': community.name, 'is_private': community.is_private,
        'creator_id': community.creator_id,
        'joined': ChatCommunityMember.query.filter_by(community_id=community.id, user_id=user.id).first() is not None,
        'rooms': [{'id': room.id, 'name': room.name} for room in ChatRoom.query.filter_by(community_id=community.id).order_by(ChatRoom.name)],
    } for community in communities])


@bluprint_chat_routes.post('/api/communities/<int:community_id>/members')
@login_required
def api_add_community_member(community_id):
    user = get_current_user(); community = db.session.get(ChatCommunity, community_id)
    if not user_can_manage_community(user, community): abort(403)
    try: member_id = int((request.get_json() or {}).get('user_id'))
    except (TypeError, ValueError): return jsonify(error='user_id обязателен'), 400
    from models import User
    person = db.session.get(User, member_id)
    if not has_chat_access(person) or (not can_broadcast() and person.organization_id != community.organization_id):
        abort(403)
    existing = ChatCommunityMember.query.filter_by(community_id=community.id, user_id=member_id).first()
    if not existing:
        db.session.add(ChatCommunityMember(community_id=community.id, user_id=member_id))
        room_ids = []
        for room in ChatRoom.query.filter_by(community_id=community.id).all():
            room_ids.append(room.id)
            if not ChatRoomMember.query.filter_by(room_id=room.id, user_id=member_id).first():
                db.session.add(ChatRoomMember(room_id=room.id, user_id=member_id))
        db.session.commit()
        from templates.chat.chat_events import notify_member_added
        for room_id in room_ids: notify_member_added(community.organization_id, room_id, member_id)
    return jsonify(ok=True, user_id=member_id)


@bluprint_chat_routes.post('/api/communities/<int:community_id>/join')
@login_required
def api_join_community(community_id):
    user=get_current_user(); community=db.session.get(ChatCommunity, community_id)
    if not community or community.is_private: abort(404)
    if not ChatCommunityMember.query.filter_by(community_id=community_id, user_id=user.id).first():
        db.session.add(ChatCommunityMember(community_id=community_id, user_id=user.id))
        for room in ChatRoom.query.filter_by(community_id=community_id).all():
            db.session.add(ChatRoomMember(room_id=room.id, user_id=user.id, role='member'))
        db.session.commit()
    return jsonify(ok=True)


@bluprint_chat_routes.post('/api/communities/<int:community_id>/leave')
@login_required
def api_leave_community(community_id):
    user=get_current_user(); community=db.session.get(ChatCommunity, community_id)
    if not community: abort(404)
    if community.creator_id == user.id: return jsonify(error='Владелец не может выйти из сообщества'), 400
    member=ChatCommunityMember.query.filter_by(community_id=community_id, user_id=user.id).first()
    if not member: abort(404)
    room_ids=[room.id for room in ChatRoom.query.filter_by(community_id=community_id).all()]
    db.session.delete(member)
    if room_ids:
        ChatRoomMember.query.filter(ChatRoomMember.room_id.in_(room_ids), ChatRoomMember.user_id==user.id).delete(synchronize_session=False)
    db.session.commit()
    return jsonify(ok=True)


@bluprint_chat_routes.delete('/api/communities/<int:community_id>/members/<int:member_id>')
@login_required
def api_remove_community_member(community_id, member_id):
    user = get_current_user(); community = db.session.get(ChatCommunity, community_id)
    if not user_can_manage_community(user, community): abort(403)
    if member_id == community.creator_id: return jsonify(error='Нельзя удалить владельца сообщества'), 400
    room_ids = [r.id for r in ChatRoom.query.filter_by(community_id=community_id).all()]
    ChatCommunityMember.query.filter_by(community_id=community_id, user_id=member_id).delete()
    if room_ids:
        ChatRoomMember.query.filter(ChatRoomMember.room_id.in_(room_ids), ChatRoomMember.user_id == member_id).delete(synchronize_session=False)
    db.session.commit()
    return jsonify(ok=True)


@bluprint_chat_routes.get('/api/rooms/<int:room_id>/pinned')
@login_required
def api_list_pinned(room_id):
    user=get_current_user(); room=db.session.get(ChatRoom, room_id)
    if not user_can_access_room(user, room): abort(403)
    rows=PinnedMessage.query.filter_by(room_id=room_id).order_by(PinnedMessage.created_at.desc()).all()
    from templates.chat.delivery import serialize
    return jsonify([{'pinned_by': row.pinned_by, 'created_at': row.created_at.isoformat(),
                     'message': {'id': row.message_id}} for row in rows])


@bluprint_chat_routes.post('/api/rooms/<int:room_id>/pinned/<int:message_id>')
@login_required
def api_pin_message(room_id, message_id):
    user=get_current_user(); room=db.session.get(ChatRoom, room_id)
    message=db.session.get(ChatMessage, message_id)
    if not user_can_access_room(user, room): abort(403)
    if not message or message.room_id != room_id: abort(404)
    if room.community_id and not user_can_manage_community(user, room.community):
        return jsonify(error='Закреплять сообщения может владелец сообщества'), 403
    if not (room.creator_id == user.id or ChatRoomMember.query.filter_by(room_id=room_id, user_id=user.id, role='owner').first()):
        abort(403)
    if not PinnedMessage.query.filter_by(room_id=room_id, message_id=message_id).first():
        db.session.add(PinnedMessage(room_id=room_id, message_id=message_id, pinned_by=user.id))
        db.session.commit()
    return jsonify(ok=True)


@bluprint_chat_routes.delete('/api/rooms/<int:room_id>/pinned/<int:message_id>')
@login_required
def api_unpin_message(room_id, message_id):
    user=get_current_user(); room=db.session.get(ChatRoom, room_id)
    if not user_can_access_room(user, room): abort(403)
    if not (room and (room.creator_id == user.id or ChatRoomMember.query.filter_by(room_id=room_id, user_id=user.id, role='owner').first())):
        abort(403)
    if room.community_id and not user_can_manage_community(user, room.community): abort(403)
    PinnedMessage.query.filter_by(room_id=room_id, message_id=message_id).delete()
    db.session.commit()
    return jsonify(ok=True)


@bluprint_chat_routes.route('/api/messages/<int:message_id>/reactions', methods=['POST', 'DELETE'])
@login_required
def api_message_reaction(message_id):
    user = get_current_user()
    message = db.session.get(ChatMessage, message_id)
    if not message:
        return jsonify(error='Сообщение не найдено'), 404
    room = db.session.get(ChatRoom, message.room_id)
    if not user_can_access_room(user, room):
        return jsonify(error='Нет доступа к комнате'), 403
    data = request.get_json(silent=True) or {}
    emoji = data.get('emoji')
    allowed = {'👍', '❤️', '😂', '😮', '😢', '🎉'}
    if not isinstance(emoji, str) or emoji not in allowed:
        return jsonify(error='Недопустимая реакция'), 400
    reaction = ChatReaction.query.filter_by(message_id=message_id, user_id=user.id, emoji=emoji).first()
    if request.method == 'DELETE':
        if reaction:
            db.session.delete(reaction)
    elif not reaction:
        db.session.add(ChatReaction(message_id=message_id, user_id=user.id, emoji=emoji))
    db.session.commit()
    return jsonify(ok=True, message_id=message_id, emoji=emoji, active=request.method == 'POST' and reaction is None)


@bluprint_chat_routes.route('/api/messages/<int:message_id>/poll-vote', methods=['POST', 'DELETE'])
@login_required
def api_poll_vote(message_id):
    user = get_current_user()
    message = db.session.get(ChatMessage, message_id)
    if not message or message.message_type != 'poll':
        return jsonify(error='Опрос не найден'), 404
    if message.poll_closed_at:
        return jsonify(error='Опрос закрыт'), 409
    room = db.session.get(ChatRoom, message.room_id)
    if not user_can_access_room(user, room):
        abort(403)
    data = request.get_json(silent=True) or {}
    option_id = data.get('option_id')
    if not isinstance(option_id, str) or not re.fullmatch(r'[a-f0-9]{32}', option_id):
        return jsonify(error='Некорректный вариант ответа'), 400
    try:
        packet = json.loads(message.ciphertext)
        allowed_options = packet.get('poll_option_ids', [])
    except (TypeError, ValueError):
        allowed_options = []
    if option_id not in allowed_options:
        return jsonify(error='Такого варианта ответа нет'), 400
    if request.method == 'DELETE':
        ChatPollVote.query.filter_by(message_id=message_id, user_id=user.id).delete()
        db.session.commit()
        return jsonify(ok=True)
    current_votes = ChatPollVote.query.filter_by(message_id=message_id, user_id=user.id).all()
    if packet.get('poll_multiple_choice', False):
        current = next((vote for vote in current_votes if vote.option_id == option_id), None)
        if current:
            db.session.delete(current)
        else:
            db.session.add(ChatPollVote(message_id=message_id, user_id=user.id, option_id=option_id))
    else:
        if current_votes and current_votes[0].option_id == option_id:
            db.session.delete(current_votes[0])
        elif current_votes:
            current_votes[0].option_id = option_id
        else:
            db.session.add(ChatPollVote(message_id=message_id, user_id=user.id, option_id=option_id))
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify(error='Не удалось сохранить голос'), 409
    from templates.chat.chat_events import notify_users
    notify_users((m.user_id for m in ChatRoomMember.query.filter_by(room_id=room.id).all()), room_id=room.id, sender_id=user.id)
    return jsonify(ok=True)


@bluprint_chat_routes.post('/api/messages/<int:message_id>/poll-close')
@login_required
def api_close_poll(message_id):
    user = get_current_user()
    message = db.session.get(ChatMessage, message_id)
    if not message or message.message_type != 'poll':
        return jsonify(error='Опрос не найден'), 404
    if message.sender_id != user.id:
        abort(403)
    room = db.session.get(ChatRoom, message.room_id)
    if not user_can_access_room(user, room):
        abort(403)
    message.poll_closed_at = datetime.utcnow()
    db.session.commit()
    from templates.chat.chat_events import notify_users
    notify_users((m.user_id for m in ChatRoomMember.query.filter_by(room_id=room.id).all()), room_id=room.id, sender_id=user.id)
    return jsonify(ok=True, closed_at=message.poll_closed_at.isoformat())


@bluprint_chat_routes.delete('/api/messages/<int:message_id>/poll-close')
@login_required
def api_reopen_poll(message_id):
    user = get_current_user()
    message = db.session.get(ChatMessage, message_id)
    if not message or message.message_type != 'poll':
        return jsonify(error='Опрос не найден'), 404
    if message.sender_id != user.id:
        abort(403)
    room = db.session.get(ChatRoom, message.room_id)
    if not user_can_access_room(user, room):
        abort(403)
    message.poll_closed_at = None
    db.session.commit()
    from templates.chat.chat_events import notify_users
    notify_users((m.user_id for m in ChatRoomMember.query.filter_by(room_id=room.id).all()), room_id=room.id, sender_id=user.id)
    return jsonify(ok=True)


@bluprint_chat_routes.delete('/api/communities/<int:community_id>')
@login_required
def api_delete_community(community_id):
    user=get_current_user(); community=db.session.get(ChatCommunity, community_id)
    if not community: abort(404)
    if not user_can_manage_community(user, community): abort(403)
    for room in ChatRoom.query.filter_by(community_id=community_id).all():
        message_ids = db.session.query(ChatMessage.id).filter_by(room_id=room.id)
        FavoriteMessage.query.filter(FavoriteMessage.message_id.in_(message_ids)).delete(synchronize_session=False)
        PinnedMessage.query.filter_by(room_id=room.id).delete(synchronize_session=False)
        GroupSenderKeyEnvelope.query.filter(
            GroupSenderKeyEnvelope.sender_key_id.in_(
                db.session.query(GroupSenderKey.id).filter_by(room_id=room.id)
            )
        ).delete(synchronize_session=False)
        GroupSenderKey.query.filter_by(room_id=room.id).delete(synchronize_session=False)
        ChatMessage.query.filter_by(room_id=room.id).delete(synchronize_session=False)
        ChatRoomMember.query.filter_by(room_id=room.id).delete(synchronize_session=False)
        db.session.delete(room)
    ChatCommunityMember.query.filter_by(community_id=community_id).delete(synchronize_session=False)
    db.session.delete(community); db.session.commit()
    return jsonify(ok=True)


@bluprint_chat_routes.post('/api/communities')
@login_required
def api_create_community():
    user = get_current_user(); data = request.get_json() or {}
    name = data.get('name')
    name = name.strip() if isinstance(name, str) else ''
    if not name or len(name) > 120:
        return jsonify(error='Название сообщества обязательно (до 120 символов)'), 400
    organization_id = get_default_creation_org_id(user, data.get('organization_id'))
    if organization_id is None:
        return jsonify(error='Нет доступной организации'), 403
    member_ids = data.get('member_ids') or []
    if not isinstance(member_ids, list):
        return jsonify(error='member_ids должен быть списком'), 400
    try: member_ids = {int(member_id) for member_id in member_ids if int(member_id) != user.id}
    except (TypeError, ValueError): return jsonify(error='Неверный ID участника'), 400
    if member_ids:
        from models import User
        allowed = User.query.filter(User.id.in_(member_ids), User.is_active.is_(True), User.id.in_(permitted_chat_user_ids()))
        if not can_broadcast(): allowed = allowed.filter_by(organization_id=organization_id)
        if {person.id for person in allowed.all()} != member_ids:
            return jsonify(error='Есть недоступные участники'), 403
    community = ChatCommunity(name=name, organization_id=organization_id, creator_id=user.id,
                              is_private=bool(data.get('is_private', True)))
    db.session.add(community); db.session.flush()
    db.session.add(ChatCommunityMember(community_id=community.id, user_id=user.id, role='owner'))
    db.session.add_all(ChatCommunityMember(community_id=community.id, user_id=member_id) for member_id in member_ids)
    db.session.commit()
    return jsonify(id=community.id, name=community.name), 201


@bluprint_chat_routes.post('/api/communities/<int:community_id>/rooms')
@login_required
def api_create_community_room(community_id):
    user = get_current_user(); community = db.session.get(ChatCommunity, community_id)
    if not user_can_access_community(user, community): abort(404)
    if not user_can_manage_community(user, community): abort(403)
    data = request.get_json() or {}; name = data.get('name')
    name = name.strip() if isinstance(name, str) else ''
    if not name or len(name) > 120:
        return jsonify(error='Название чата обязательно (до 120 символов)'), 400
    room = ChatRoom(name=name, organization_id=community.organization_id, is_group=True,
                    is_private=community.is_private, creator_id=user.id, community_id=community.id)
    db.session.add(room); db.session.flush()
    db.session.add(ChatRoomMember(room_id=room.id, user_id=user.id, role='owner'))
    community_members = ChatCommunityMember.query.filter_by(community_id=community.id).all()
    db.session.add_all(ChatRoomMember(room_id=room.id, user_id=member.user_id, role='member')
                       for member in community_members if member.user_id != user.id)
    db.session.commit()
    from templates.chat.chat_events import notify_member_added
    for member in community_members:
        if member.user_id != user.id: notify_member_added(room.organization_id, room.id, member.user_id)
    return jsonify(id=room.id, name=room.name, community_id=community.id), 201


@bluprint_chat_routes.route("/api/rooms/<int:room_id>/members", methods=["POST"])
@login_required
def api_add_member(room_id):
    from models import User

    user = get_current_user()
    room = ChatRoom.query.filter_by(id=room_id).with_for_update().first()
    if not room:
        return jsonify({"error": "Чат не найден"}), 404
    if not user_can_manage_room_members(user, room):
        return jsonify({"error": "Нет прав добавлять участников"}), 403

    if room.is_private and not room.is_group:
        return (
            jsonify(
                error="Для новых участников создайте группу, личный диалог предназначен для двоих"
            ),
            409,
        )

    data = request.get_json() or {}
    new_user_id = data.get("user_id")
    if not new_user_id:
        return jsonify({"error": "user_id обязателен"}), 400
    try:
        new_user_id = int(new_user_id)
    except (TypeError, ValueError):
        return jsonify({"error": "user_id должен быть числом"}), 400

    new_user = db.session.get(User, new_user_id)
    if not new_user:
        return jsonify({"error": "Пользователь не найден"}), 404

    if not has_chat_access(new_user) or (not can_add_cross_org_chat_members() and new_user.organization_id != room.organization_id):
        return jsonify({"error": "Пользователь не в вашей организации"}), 403

    existing = ChatRoomMember.query.filter_by(
        room_id=room.id,
        user_id=new_user_id,
    ).first()
    if existing:
        return jsonify({"ok": False, "message": "Пользователь уже в чате"}), 200

    member = ChatRoomMember(room_id=room.id, user_id=new_user_id, role="member")
    db.session.add(member)
    db.session.commit()

    from templates.chat.chat_events import notify_member_added

    notify_member_added(room.organization_id, room.id, new_user_id)
    return jsonify({"ok": True, "user_id": new_user_id})


@bluprint_chat_routes.route(
    "/api/rooms/<int:room_id>/members/<int:user_id>", methods=["DELETE"]
)
@login_required
def api_remove_member(room_id, user_id):
    user = get_current_user()
    room = ChatRoom.query.filter_by(id=room_id).with_for_update().first()
    if not room:
        return jsonify({"error": "Чат не найден"}), 404
    if not user_can_manage_room_members(user, room):
        return jsonify({"error": "Нет прав удалять участников"}), 403

    if user_id == room.creator_id:
        return jsonify({"error": "Нельзя удалить создателя чата"}), 400

    member = ChatRoomMember.query.filter_by(
        room_id=room.id,
        user_id=user_id,
    ).first()
    if not member:
        return jsonify({"error": "Участник не найден"}), 404

    db.session.delete(member)
    db.session.commit()

    from templates.chat.chat_events import notify_member_removed

    notify_member_removed(room.organization_id, room.id, user_id)
    return jsonify({"ok": True, "user_id": user_id})


@bluprint_chat_routes.post("/api/rooms/<int:room_id>/owner")
@login_required
def api_transfer_room_owner(room_id):
    user = get_current_user()
    room = ChatRoom.query.filter_by(id=room_id).with_for_update().first()
    if not room:
        return jsonify(error="Чат не найден"), 404
    if room.saved_owner_id is not None or room.creator_id != user.id:
        return jsonify(error="Передать права может только владелец комнаты"), 403
    try:
        new_owner_id = int((request.get_json() or {}).get("user_id"))
    except (TypeError, ValueError):
        return jsonify(error="Выберите участника"), 400
    member = ChatRoomMember.query.filter_by(room_id=room_id, user_id=new_owner_id).first()
    if not member or new_owner_id == user.id:
        return jsonify(error="Новый владелец должен быть другим участником комнаты"), 400
    old_member = ChatRoomMember.query.filter_by(room_id=room_id, user_id=user.id).first()
    if old_member:
        old_member.role = "member"
    member.role = "owner"
    room.creator_id = new_owner_id
    db.session.commit()
    return jsonify(ok=True, owner_id=new_owner_id)


# ---------- Избранное ----------


@bluprint_chat_routes.route("/api/favorites", methods=["GET"])
@login_required
def api_favorites_list():
    user = get_current_user()
    favs = FavoriteMessage.query.filter_by(user_id=user.id).all()
    return jsonify([f.message_id for f in favs])


@bluprint_chat_routes.route("/api/favorites", methods=["POST"])
@login_required
def api_favorites_add():
    user = get_current_user()
    data = request.get_json() or {}
    # ИСПРАВЛЕНО: message_id приводится к int (раньше строка/объект роняли ручку)
    try:
        message_id = int(data.get("message_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "message_id должен быть числом"}), 400
    msg = db.session.get(ChatMessage, message_id)
    if not msg:
        return jsonify({"error": "Сообщение не найдено"}), 404
    room = db.session.get(ChatRoom, msg.room_id)
    if not room or not user_can_access_room(user, room):
        return jsonify({"error": "Нет доступа"}), 403
    existing = FavoriteMessage.query.filter_by(
        user_id=user.id,
        message_id=message_id,
    ).first()
    if not existing:
        db.session.add(FavoriteMessage(user_id=user.id, message_id=message_id))
        db.session.commit()
    return jsonify({"ok": True, "message_id": message_id})


@bluprint_chat_routes.route("/api/favorites/<int:message_id>", methods=["DELETE"])
@login_required
def api_favorites_remove(message_id):
    user = get_current_user()
    FavoriteMessage.query.filter_by(
        user_id=user.id,
        message_id=message_id,
    ).delete()
    db.session.commit()
    return jsonify({"ok": True})


# ---------- Контакты ----------


@bluprint_chat_routes.route("/api/contacts", methods=["GET"])
@login_required
def api_contacts_list():
    from models import User

    user = get_current_user()
    last_name = request.args.get('last_name', '').strip()
    if last_name:
        query = User.query.filter(
            User.is_active.is_(True),
            User.id.in_(permitted_chat_user_ids()),
            db.func.lower(User.last_name) == last_name.lower(),
        )
        query = query.filter(User.organization_id.in_(get_user_org_ids(user)))
        return jsonify([
            {'user_id': candidate.id, 'display_name': candidate.display_name,
             'organization_name': candidate.organization.name if candidate.organization else 'Без организации'}
            for candidate in query.order_by(User.last_name, User.first_name, User.id).all()
            if candidate.id != user.id
        ])
    contacts = Contact.query.filter_by(user_id=user.id).all()
    contact_ids = [c.contact_id for c in contacts]

    # ИСПРАВЛЕНО: один запрос пользователей + один на идентичности,
    # вместо N+1 и полной выборки ChatIdentity
    users_map = {}
    if contact_ids:
        users_map = {
            u.id: u
            for u in User.query.filter(
                User.id.in_(contact_ids),
                True if can_add_cross_org_chat_members() else User.organization_id.in_(get_user_org_ids(user)),
                User.is_active.is_(True),
                User.id.in_(permitted_chat_user_ids()),
            ).all()
        }
    identity_ids = {row[0] for row in db.session.query(ChatIdentity.user_id).all()}

    result = []
    for c in contacts:
        u = users_map.get(c.contact_id)
        if not u:
            continue
        result.append(
            {
                "user_id": c.contact_id,
                "username": (
                    (getattr(u, "username", None) or f"user#{c.contact_id}")
                    if u
                    else f"user#{c.contact_id}"
                ),
                "display_name": u.display_name if u else f"user#{c.contact_id}",
                "avatar": f"/users/avatar/{c.contact_id}" if u.avatar else None,
                "has_identity": c.contact_id in identity_ids,
                "nickname": c.nickname,
                "is_blocked": c.is_blocked,
            }
        )
    return jsonify(result)


@bluprint_chat_routes.route("/api/contacts", methods=["POST"])
@login_required
def api_contacts_add():
    from models import User

    user = get_current_user()
    data = request.get_json() or {}
    try:
        contact_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "user_id обязателен и должен быть числом"}), 400
    if contact_id == user.id:
        return jsonify({"error": "Нельзя добавить себя"}), 400

    contact_user = db.session.get(User, contact_id)
    if not contact_user:
        return jsonify({"error": "Пользователь не найден"}), 404

    # ИСПРАВЛЕНО: контакт можно добавить только из своей организации —
    # раньше любой залогиненный мог добавить любого
    if not has_chat_access(contact_user) or (not can_add_cross_org_chat_members() and contact_user.organization_id not in get_user_org_ids(user)):
        return jsonify({"error": "Пользователь не в вашей организации"}), 403

    existing = Contact.query.filter_by(
        user_id=user.id,
        contact_id=contact_id,
    ).first()
    if not existing:
        db.session.add(Contact(user_id=user.id, contact_id=contact_id))
        db.session.commit()
    return jsonify({"ok": True, "contact_id": contact_id})


@bluprint_chat_routes.route("/api/contacts/<int:contact_id>", methods=["DELETE"])
@login_required
def api_contacts_remove(contact_id):
    user = get_current_user()
    Contact.query.filter_by(
        user_id=user.id,
        contact_id=contact_id,
    ).delete()
    db.session.commit()
    return jsonify({"ok": True})


@bluprint_chat_routes.patch('/api/contacts/<int:contact_id>')
@login_required
def api_contacts_edit(contact_id):
    user = get_current_user()
    contact = Contact.query.filter_by(user_id=user.id, contact_id=contact_id).first()
    if not contact:
        return jsonify(error='Контакт не найден'), 404
    data = request.get_json() or {}
    if 'nickname' in data:
        nickname = data['nickname']
        if nickname is not None and (not isinstance(nickname, str) or len(nickname.strip()) > 120):
            return jsonify(error='Имя контакта должно быть не длиннее 120 символов'), 400
        contact.nickname = nickname.strip() or None if isinstance(nickname, str) else None
    if 'is_blocked' in data:
        contact.is_blocked = data['is_blocked'] is True
    db.session.commit()
    return jsonify(ok=True, nickname=contact.nickname, is_blocked=contact.is_blocked)


# ---------- Выход из чата ----------


@bluprint_chat_routes.route("/api/rooms/<int:room_id>/leave", methods=["POST"])
@login_required
def api_leave_room(room_id):
    user = get_current_user()
    room = ChatRoom.query.filter_by(id=room_id).with_for_update().first()
    if not room:
        return jsonify({"error": "Чат не найден"}), 404

    if room.saved_owner_id is not None:
        abort(403)
    if room.creator_id == user.id:
        return jsonify({"error": "Создатель не может выйти: сначала удалите чат"}), 400

    member = ChatRoomMember.query.filter_by(
        room_id=room.id,
        user_id=user.id,
    ).first()
    if not member:
        return jsonify({"error": "Вы не участник этого чата"}), 404

    db.session.delete(member)
    db.session.commit()

    from templates.chat.chat_events import notify_member_removed

    notify_member_removed(room.organization_id, room.id, user.id)
    return jsonify({"ok": True, "room_id": room.id})


# ---------- Личный чат с контактом: найти или создать ----------


@bluprint_chat_routes.route("/api/dm/<int:peer_id>", methods=["POST"])
@login_required
def api_open_dm(peer_id):
    from models import User

    user = get_current_user()

    peer = db.session.get(User, peer_id)
    if not has_chat_access(peer):
        return jsonify({"error": "Пользователь не найден"}), 404
    if peer_id == user.id:
        return jsonify({"error": "Нельзя открыть чат с собой"}), 400
    if Contact.query.filter_by(user_id=user.id, contact_id=peer_id, is_blocked=True).first():
        return jsonify(error='Сначала разблокируйте контакт, чтобы открыть личный чат.'), 403

    # ИСПРАВЛЕНО: раньше личный чат можно было открыть с ЛЮБЫМ
    # пользователем (и подсмотреть его username). Теперь — только
    # из своей организации.

    # Lock in stable order so simultaneous opens of the same pair reuse one room.
    User.query.filter(User.id.in_([user.id, peer.id])).order_by(
        User.id
    ).with_for_update().all()
    memberships = (
        db.session.query(ChatRoomMember.room_id)
        .join(ChatRoom)
        .filter(
            ChatRoom.is_private.is_(True),
            ChatRoom.is_group.is_(False),
            ChatRoom.saved_owner_id.is_(None),
            ChatRoomMember.user_id.in_([user.id, peer_id]),
        )
        .group_by(ChatRoomMember.room_id)
        .having(db.func.count() == 2)
    )
    pairs = (
        db.session.query(ChatRoomMember.room_id)
        .filter(ChatRoomMember.room_id.in_(memberships))
        .group_by(ChatRoomMember.room_id)
        .having(db.func.count() == 2)
    )
    room = ChatRoom.query.filter(ChatRoom.id.in_(pairs)).order_by(ChatRoom.id).first()
    if room:
        blocked_peer = next((member.user_id for member in ChatRoomMember.query.filter_by(room_id=room.id).all()
                             if member.user_id != user.id and Contact.query.filter_by(
                                 user_id=user.id, contact_id=member.user_id, is_blocked=True
                             ).first()), None)
        if blocked_peer:
            return jsonify(error='Личный чат с этим контактом заблокирован.'), 403
        return jsonify(id=room.id, name=peer.display_name, is_dm=True)

    if not can_add_cross_org_chat_members() and peer.organization_id not in get_user_org_ids(user):
        return jsonify({"error": "Пользователь не в вашей организации"}), 403

    # Создаём новый приватный чат на двоих
    org_id = get_default_creation_org_id(user, peer.organization_id)
    if org_id is None:
        return jsonify({"error": "Не удалось определить организацию"}), 403

    room = ChatRoom(
        name=peer.display_name,
        organization_id=org_id,
        is_group=False,
        is_private=True,
        creator_id=user.id,
    )
    db.session.add(room)
    db.session.flush()
    db.session.add(ChatRoomMember(room_id=room.id, user_id=user.id, role="owner"))
    db.session.add(ChatRoomMember(room_id=room.id, user_id=peer_id, role="member"))
    db.session.commit()

    from templates.chat.chat_events import notify_member_added

    notify_member_added(room.organization_id, room.id, peer_id)
    return (
        jsonify(
            {
                "id": room.id,
                "name": peer.display_name,
                "is_dm": True,
            }
        ),
        201,
    )


from templates.chat.delivery import register_delivery

register_delivery(bluprint_chat_routes)

from .pairing import register_pairing

register_pairing(bluprint_chat_routes)

register_broadcast(bluprint_chat_routes)

from .push import register_push

register_push(bluprint_chat_routes)

from .folders import register_folders

register_folders(bluprint_chat_routes)

from .saved import register_saved

register_saved(bluprint_chat_routes)

from .drafts import register_drafts

register_drafts(bluprint_chat_routes)
