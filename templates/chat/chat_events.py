"""Authenticated chat refresh and WebRTC signaling events."""

from flask import request, session, current_app
from flask_socketio import join_room, disconnect
from threading import RLock
from hmac import compare_digest
from templates.auth.login_sessions import token_hash, session_valid
from templates.auth.session_security import credential_stamp
from templates.base.requirements import get_current_user

_socketio_ref = None
_connections = {}
_lock = RLock()


def disconnect_sessions(tokens):
    with _lock:
        targets = [sid for sid, (_, token, _, _, _) in _connections.items() if token_hash(token) in tokens]
    for sid in targets:
        _socketio_ref.server.disconnect(sid, namespace='/')


def _valid_connections(user_ids, room=None, joined=False):
    from models import User, db
    from templates.helpdesk.applicant import applicant_only
    from .chat_permissions import user_can_access_room
    with _lock:
        snapshot = list(_connections.items())
    for sid, (uid, token, stamp, app, rooms) in snapshot:
        if app is not current_app._get_current_object() or uid not in user_ids:
            continue
        user = db.session.get(User, uid, populate_existing=True)
        if not user or not user.is_active or not session_valid(uid, token) or not compare_digest(stamp, credential_stamp(user)) or applicant_only(user):
            _socketio_ref.server.disconnect(sid, namespace='/')
            continue
        if room is not None and (not user_can_access_room(user, room) or (joined and room.id not in rooms)):
            continue
        yield sid


def _emit_users(event, payload, user_ids, room=None, joined=False):
    if _socketio_ref:
        for sid in _valid_connections(set(user_ids), room, joined):
            _socketio_ref.emit(event, payload, to=sid, namespace='/')



def register_chat_handlers(socketio):
    global _socketio_ref
    _socketio_ref = socketio
    with _lock:
        _connections.clear()

    @socketio.on("connect")
    def connect(auth=None):
        user = get_current_user()
        from templates.helpdesk.applicant import applicant_only
        if not user or not user.is_active or applicant_only():
            return False
        with _lock:
            _connections[request.sid] = (user.id, session.get('login_nonce'), session.get('credential_stamp'), current_app._get_current_object(), set())

    @socketio.on('disconnect')
    def disconnected(reason=None):
        with _lock:
            _connections.pop(request.sid, None)


    @socketio.on("rtc_join")
    def rtc_join(data):
        """Join a per-user/per-room signaling channel after checking room ACL."""
        from models import db, User
        from .chat_models import ChatRoom
        from .chat_permissions import user_can_access_room

        user = get_current_user()
        if not user:
            disconnect()
            return {"ok": False}
        try:
            room_id = int((data or {}).get("room_id"))
        except (TypeError, ValueError):
            return {"ok": False}
        room = db.session.get(ChatRoom, room_id)
        if not user_can_access_room(user, room):
            return {"ok": False}
        join_room(f"rtc_{room_id}_{user.id}")
        with _lock:
            if request.sid not in _connections:
                return {"ok": False}
            _connections[request.sid][4].add(room_id)
        _emit_users("rtc_peer_joined", {"room_id": room_id, "user_id": user.id},
                    {uid for (uid,) in db.session.query(User.id).filter(User.id != user.id)}, room, joined=True)
        # Presence is ephemeral and scoped to the room. No message content is
        # broadcast through this event.
        peers = [uid for (uid,) in db.session.query(User.id).filter(User.is_active.is_(True)).all()
                 if uid != user.id and user_can_access_room(db.session.get(User, uid), room)]
        return {"ok": True, "room_id": room_id, "user_id": user.id, "peers": peers}

    @socketio.on("rtc_signal")
    def rtc_signal(data):
        """Relay bounded SDP/ICE signaling only between authorized room members."""
        from models import db, User
        from .chat_models import ChatRoom
        from .chat_permissions import user_can_access_room

        user = get_current_user()
        if not user:
            disconnect()
            return {"ok": False}
        if not user.is_active or not isinstance(data, dict):
            return {"ok": False}
        try:
            room_id, target_id = int(data.get("room_id")), int(data.get("target_id"))
        except (TypeError, ValueError):
            return {"ok": False}
        kind, payload = data.get("kind"), data.get("payload")
        if kind not in {"offer", "answer", "ice"}:
            return {"ok": False}
        if not isinstance(payload, dict) or len(str(payload)) > 16000:
            return {"ok": False}
        room = db.session.get(ChatRoom, room_id)
        target = db.session.get(User, target_id)
        if (target_id == user.id or not target or not target.is_active
                or not user_can_access_room(user, room)
                or not user_can_access_room(target, room)):
            return {"ok": False}
        # A signaling request must be initiated by a socket already joined to
        # this room. The target's personal room is joined only after rtc_join ACL.
        from flask_socketio import rooms
        if f"rtc_{room_id}_{user.id}" not in rooms():
            return {"ok": False}
        _emit_users("rtc_signal", {"room_id": room_id, "sender_id": user.id,
                                  "kind": kind, "payload": payload}, {target_id}, room, joined=True)
        return {"ok": True}

    @socketio.on("typing")
    def typing(data):
        """Relay transient typing state only to authorized room participants."""
        from models import db
        from .chat_models import ChatRoom, ChatRoomMember
        from .chat_permissions import user_can_access_room

        user = get_current_user()
        if not user:
            disconnect()
            return {"ok": False}
        if not user.is_active or not isinstance(data, dict):
            return {"ok": False}
        try:
            room_id = int(data.get("room_id"))
        except (TypeError, ValueError):
            return {"ok": False}
        room = db.session.get(ChatRoom, room_id)
        if not user_can_access_room(user, room):
            return {"ok": False}
        typing_members = {uid for (uid,) in db.session.query(ChatRoomMember.user_id)
                          .filter_by(room_id=room_id).all()}
        # Organization-wide rooms may also be visible without explicit membership.
        if not room.is_private and room.community_id is None:
            from models import User
            typing_members.update(uid for (uid,) in db.session.query(User.id)
                                  .filter_by(is_active=True, organization_id=room.organization_id).all())
        # Send only to currently connected chat sockets of room members.
        payload = {"room_id": room_id, "user_id": user.id,
                   "username": user.display_name or user.username,
                   "stopped": data.get("stopped") is True}
        _emit_users("typing", payload, typing_members - {user.id}, room)
        return {"ok": True}


def notify_users(user_ids, room_id=None, sender_id=None):
    from models import db
    from .chat_models import ChatRoom
    room = db.session.get(ChatRoom, room_id) if room_id else None
    _emit_users("chat_refresh", {"room_id": room_id, "sender_id": sender_id}, user_ids, room)


def notify_read_cursor(user_ids, room_id):
    """Refresh aggregate receipts only for authorized room participants."""
    from models import db
    from .chat_models import ChatRoom
    room = db.session.get(ChatRoom, room_id)
    if room:
        _emit_users("chat_read_cursor", {"room_id": room_id}, user_ids, room)


def notify_member_added(org_id, room_id, user_id):
    notify_users([user_id], room_id=room_id)


def notify_member_removed(org_id, room_id, user_id):
    notify_users([user_id])


def notify_message(message_id):
    """Live alerts share the per-recipient ACL/read rules of Web Push.

    The local room sound toggle is independent of the Web Push preference.

    Emit only a room/message/account identifier, never ciphertext or a key.
    Called after committing a new message or completing its attachment.
    """
    from models import User, db
    from templates.base.module_registry import is_module_enabled
    from .chat_models import ChatMessage, ChatRoom
    from .push import eligible
    if not _socketio_ref or not is_module_enabled('chat'):
        return
    message = db.session.get(ChatMessage, message_id)
    if not message:
        return
    room = db.session.get(ChatRoom, message.room_id)
    if not room:
        return
    with _lock:
        connected = {uid for uid, _, _, app, _ in _connections.values()
                     if app is current_app._get_current_object() and uid != message.sender_id}
    for uid in connected:
        if eligible(db.session.get(User, uid), message, respect_push_mute=False):
            _emit_users('chat_notice', {'message_id': message.id, 'room_id': room.id, 'account_id': uid}, {uid}, room)
