"""Socket.IO only carries refresh hints. Reading or writing content always rechecks the HTTP session."""

from flask_socketio import join_room
from templates.base.requirements import get_current_user

_socketio_ref = None


def register_chat_handlers(socketio):
    global _socketio_ref
    _socketio_ref = socketio

    @socketio.on("connect")
    def connect(auth=None):
        user = get_current_user()
        if not user or not user.is_active:
            return False
        join_room(f"user_{user.id}")


def notify_users(user_ids):
    if _socketio_ref:
        for uid in set(user_ids):
            _socketio_ref.emit("chat_refresh", room=f"user_{uid}")


def notify_member_added(org_id, room_id, user_id):
    notify_users([user_id])


notify_member_removed = notify_member_added
