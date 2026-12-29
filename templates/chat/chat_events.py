"""Authenticated chat refresh and WebRTC signaling events."""

from flask import session
from flask_socketio import join_room, emit
from templates.base.requirements import get_current_user

_socketio_ref = None


def disconnect_user(user_id, token=None):
    """Stop delivery to sockets authenticated before a credential or ACL change."""
    if _socketio_ref is None:
        return
    server = _socketio_ref.server
    room = f'browser_{token}' if token else f'user_{user_id}'
    for sid, _ in list(server.manager.get_participants('/', room)):
        server.disconnect(sid, namespace='/')


def register_chat_handlers(socketio):
    global _socketio_ref
    _socketio_ref = socketio

    @socketio.on("connect")
    def connect(auth=None):
        user = get_current_user()
        from templates.helpdesk.applicant import applicant_only
        if not user or not user.is_active or applicant_only():
            return False
        join_room(f"user_{user.id}")
        if session.get("browser_token"):
            join_room(f"browser_{session['browser_token']}")

    @socketio.on("rtc_join")
    def rtc_join(data):
        """Join a per-user/per-room signaling channel after checking room ACL."""
        from models import db, User
        from .chat_models import ChatRoom
        from .chat_permissions import user_can_access_room

        user = get_current_user()
        if not isinstance(data, dict):
            return {"ok": False}
        try:
            room_id = int((data or {}).get("room_id"))
        except (TypeError, ValueError):
            return {"ok": False}
        room = db.session.get(ChatRoom, room_id)
        if not user_can_access_room(user, room):
            return {"ok": False}
        join_room(f"rtc_{room_id}_{user.id}")
        join_room(f"rtc_room_{room_id}")
        emit("rtc_peer_joined", {"room_id": room_id, "user_id": user.id},
             room=f"rtc_room_{room_id}", include_self=False)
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
        if not user or not user.is_active or not isinstance(data, dict):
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
        emit("rtc_signal", {"room_id": room_id, "sender_id": user.id,
                            "kind": kind, "payload": payload},
             room=f"rtc_{room_id}_{target_id}")
        return {"ok": True}

    @socketio.on("typing")
    def typing(data):
        """Relay transient typing state only to authorized room participants."""
        from models import db
        from .chat_models import ChatRoom, ChatRoomMember
        from .chat_permissions import user_can_access_room

        user = get_current_user()
        if not user or not user.is_active or not isinstance(data, dict):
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
        for member_id in typing_members:
            if member_id != user.id:
                emit("typing", payload, room=f"user_{member_id}")
        return {"ok": True}


def notify_users(user_ids, room_id=None, sender_id=None):
    if _socketio_ref:
        payload = {"room_id": room_id, "sender_id": sender_id}
        for uid in set(user_ids):
            _socketio_ref.emit("chat_refresh", payload, room=f"user_{uid}")


def notify_read_cursor(user_ids, room_id):
    """Refresh aggregate receipts only for authorized room participants."""
    if _socketio_ref:
        for uid in set(user_ids):
            _socketio_ref.emit("chat_read_cursor", {"room_id": room_id}, room=f"user_{uid}")


def notify_member_added(org_id, room_id, user_id):
    notify_users([user_id], room_id=room_id)


notify_member_removed = notify_member_added
