"""Private folder metadata, scoped to the current account and current ACL."""
import unicodedata

from flask import abort, jsonify, request
from sqlalchemy.exc import IntegrityError

from models import User
from templates.base.database_helper import db
from templates.base.requirements import get_current_user

from .chat_events import notify_users
from .chat_models import (
    ChatCommunityMember,
    ChatFolder,
    ChatFolderRoom,
    ChatRoom,
    ChatRoomMember,
)

MAX_FOLDERS = 20
MAX_ROOMS = 200


def accessible_joined_rooms(user_id):
    """Folders do not join a room or grant permissions to participants."""
    members = db.select(ChatRoomMember.room_id).where(ChatRoomMember.user_id == user_id)
    communities = db.select(ChatCommunityMember.community_id).where(ChatCommunityMember.user_id == user_id)
    return db.select(ChatRoom.id).where(
        ((ChatRoom.community_id.is_(None)) & ChatRoom.id.in_(members))
        | ChatRoom.community_id.in_(communities),
        (ChatRoom.saved_owner_id.is_(None)) | (ChatRoom.saved_owner_id == user_id),
    )


def parse_folder():
    data = request.get_json(silent=True) or {}
    name, ids = data.get('name'), data.get('room_ids')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
        abort(400, description='Название папки: от 1 до 40 символов.')
    name = unicodedata.normalize('NFC', name.strip())
    key = unicodedata.normalize('NFKC', name).casefold()
    if (len(name) > 40 or len(key) > 120 or not key.strip()
            or any(unicodedata.category(char).startswith('C') for char in name)):
        abort(400, description='Некорректное название папки.')
    if (not isinstance(ids, list) or len(ids) > MAX_ROOMS
            or any(type(value) is not int or not 0 < value <= 2147483647 for value in ids)
            or len(set(ids)) != len(ids)):
        abort(400, description='Некорректный список чатов.')
    return name, key, sorted(ids), data


def verify_rooms(user_id, ids):
    if ids and set(db.session.scalars(accessible_joined_rooms(user_id).where(ChatRoom.id.in_(ids), ChatRoom.saved_owner_id.is_(None)))) != set(ids):
        abort(403, description='Один из чатов недоступен или вы не вступили в него.')


def serialize_folder(folder, room_ids):
    return {'id': folder.id, 'name': folder.name, 'revision': folder.revision, 'room_ids': sorted(room_ids)}


def folder_response(folder, ids, status=200):
    response = jsonify(serialize_folder(folder, ids))
    response.status_code = status
    return response


def replace_rooms(folder_id, ids):
    ChatFolderRoom.query.filter_by(folder_id=folder_id).delete(synchronize_session=False)
    db.session.add_all(ChatFolderRoom(folder_id=folder_id, room_id=room_id) for room_id in ids)


def register_folders(bp):
    @bp.get('/api/folders')
    def chat_folders():
        uid = get_current_user().id
        folders = ChatFolder.query.filter_by(user_id=uid).order_by(ChatFolder.id).all()
        allowed = accessible_joined_rooms(uid).where(ChatRoom.saved_owner_id.is_(None))
        entries = db.session.query(ChatFolderRoom.folder_id, ChatFolderRoom.room_id).join(
            ChatFolder, ChatFolder.id == ChatFolderRoom.folder_id
        ).filter(ChatFolder.user_id == uid, ChatFolderRoom.room_id.in_(allowed)).all()
        by_folder = {}
        for folder_id, room_id in entries:
            by_folder.setdefault(folder_id, []).append(room_id)
        return jsonify([serialize_folder(folder, by_folder.get(folder.id, [])) for folder in folders])

    @bp.post('/api/folders')
    def chat_folder_create():
        uid = get_current_user().id
        name, key, ids, _ = parse_folder()
        verify_rooms(uid, ids)
        # Serialize account-level folder creation in PostgreSQL.
        User.query.filter_by(id=uid).with_for_update().one()
        if ChatFolder.query.filter_by(user_id=uid).count() >= MAX_FOLDERS:
            return jsonify(error='Можно создать не более 20 папок.'), 409
        folder = ChatFolder(user_id=uid, name=name, name_key=key)
        db.session.add(folder)
        try:
            db.session.flush()
            replace_rooms(folder.id, ids)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify(error='Папка с таким названием уже существует или чат недоступен.'), 409
        notify_users([uid])
        return folder_response(folder, ids, 201)

    @bp.put('/api/folders/<int:folder_id>')
    def chat_folder_update(folder_id):
        uid = get_current_user().id
        folder = ChatFolder.query.filter_by(id=folder_id, user_id=uid).with_for_update().first()
        if not folder:
            abort(404)
        name, key, ids, data = parse_folder()
        revision = data.get('revision')
        if type(revision) is not int or revision != folder.revision:
            return jsonify(error='Папка изменилась на другом устройстве. Откройте её заново.'), 409
        verify_rooms(uid, ids)
        folder.name, folder.name_key, folder.revision = name, key, revision + 1
        replace_rooms(folder.id, ids)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify(error='Папка с таким названием уже существует или чат недоступен.'), 409
        notify_users([uid])
        return folder_response(folder, ids)

    @bp.delete('/api/folders/<int:folder_id>')
    def chat_folder_delete(folder_id):
        uid = get_current_user().id
        folder = ChatFolder.query.filter_by(id=folder_id, user_id=uid).with_for_update().first()
        if not folder:
            abort(404)
        revision = request.args.get('revision', type=int)
        if revision != folder.revision:
            return jsonify(error='Папка изменилась на другом устройстве. Откройте её заново.'), 409
        # Deleting a folder removes only labels, never chats or messages.
        ChatFolderRoom.query.filter_by(folder_id=folder.id).delete(synchronize_session=False)
        db.session.delete(folder)
        db.session.commit()
        notify_users([uid])
        return jsonify(ok=True)
