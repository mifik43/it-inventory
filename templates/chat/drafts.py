"""Client-encrypted text/reply drafts; never store the plaintext at the server."""
import base64
import binascii

from flask import abort, jsonify, request

from templates.base.database_helper import db
from templates.base.requirements import get_current_user

from .chat_events import notify_users
from .chat_models import ChatDraft, ChatRoom
from .chat_permissions import user_can_access_room
from .folders import accessible_joined_rooms

MAX_RAW_BYTES = 50_000
MAX_REVISION = 9_007_199_254_740_991


def _wire(room_id, row=None):
    return {'room_id': room_id, 'revision': row.revision if row else 0,
            'ciphertext': row.ciphertext if row else None}


def _joined_room(user, room_id):
    room = db.session.get(ChatRoom, room_id)
    if not user_can_access_room(user, room) or db.session.scalar(
        accessible_joined_rooms(user.id).where(ChatRoom.id == room_id)
    ) is None:
        abort(403)


def _parse_draft():
    if request.content_length and request.content_length > 70_000:
        abort(413)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {'revision', 'ciphertext'}:
        abort(400)
    revision, ciphertext = data['revision'], data['ciphertext']
    if type(revision) is not int or not 0 <= revision < MAX_REVISION:
        abort(400)
    if ciphertext is not None:
        if not isinstance(ciphertext, str) or not 56 <= len(ciphertext) <= 66_668:
            abort(400)
        try:
            raw = base64.b64decode(ciphertext, validate=True)
        except (ValueError, binascii.Error):
            abort(400)
        if not 41 <= len(raw) <= MAX_RAW_BYTES or base64.b64encode(raw).decode() != ciphertext:
            abort(400)
    return revision, ciphertext


def register_drafts(bp):
    @bp.get('/api/drafts')
    def chat_drafts():
        user = get_current_user()
        # Filter tombstones and encrypted drafts alike by the current account and
        # current membership. They never convey a room membership or permission.
        rows = db.session.execute(db.select(ChatDraft, ChatRoom).join(
            ChatRoom, ChatDraft.room_id == ChatRoom.id
        ).where(ChatDraft.user_id == user.id,
                ChatDraft.room_id.in_(accessible_joined_rooms(user.id)))).all()
        return jsonify([_wire(row.room_id, row) for row, room in rows
                        if user_can_access_room(user, room)])

    @bp.get('/api/rooms/<int:room_id>/draft')
    def chat_draft_get(room_id):
        user = get_current_user()
        _joined_room(user, room_id)
        return jsonify(_wire(room_id, db.session.get(ChatDraft, (user.id, room_id))))

    @bp.put('/api/rooms/<int:room_id>/draft')
    def chat_draft_put(room_id):
        from .chat_routes import chat_state_insert

        user = get_current_user()
        _joined_room(user, room_id)
        revision, ciphertext = _parse_draft()
        # A compare-and-swap is a single conditional INSERT or UPDATE, not a
        # read followed by a write. NULL is a versioned tombstone: a stale
        # device cannot resurrect an already-sent/cleared draft.
        if revision == 0:
            statement = chat_state_insert(ChatDraft).values(
                user_id=user.id, room_id=room_id, revision=1, ciphertext=ciphertext,
                updated_at=db.func.now(),
            ).on_conflict_do_nothing(index_elements=['user_id', 'room_id'])
        else:
            statement = db.update(ChatDraft).where(
                ChatDraft.user_id == user.id,
                ChatDraft.room_id == room_id,
                ChatDraft.revision == revision,
            ).values(revision=revision + 1, ciphertext=ciphertext, updated_at=db.func.now())
        changed = db.session.execute(statement).rowcount
        if changed != 1:
            db.session.rollback()
            return jsonify(error='Черновик изменился на другом устройстве.'), 409
        db.session.commit()
        # Generic private refresh only; no draft content or room identifier is
        # broadcast to participants of the conversation.
        notify_users([user.id])
        return jsonify(room_id=room_id, revision=revision + 1, ciphertext=ciphertext)
