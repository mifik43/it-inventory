"""One private self-chat per active account, using existing encrypted delivery."""
from flask import jsonify
from sqlalchemy.exc import IntegrityError

from models import User
from templates.base.database_helper import db
from templates.base.requirements import get_current_user

from .chat_events import notify_users
from .chat_models import ChatRoom, ChatRoomMember
from .chat_permissions import get_user_org_ids


def register_saved(bp):
    @bp.post('/api/me/saved-room')
    def open_saved_room():
        user = get_current_user()
        uid = user.id
        # The account lock serializes creation across devices; the unique index
        # provides a second guarantee even if another writer races.
        User.query.filter_by(id=uid).with_for_update().one()
        room = ChatRoom.query.filter_by(saved_owner_id=uid).first()
        if room:
            return jsonify(id=room.id, name='Избранное', is_saved=True)
        visible = get_user_org_ids(user)
        org_id = user.organization_id if user.organization_id in visible else next(iter(visible), None)
        if org_id is None:
            return jsonify(error='Для создания личного хранилища нужна доступная организация.'), 403
        room = ChatRoom(name='Избранное', organization_id=org_id, creator_id=uid,
                        saved_owner_id=uid, is_private=True, is_group=False, is_broadcast=False)
        db.session.add(room)
        try:
            db.session.flush()
            db.session.add(ChatRoomMember(room_id=room.id, user_id=uid, role='owner'))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            room = ChatRoom.query.filter_by(saved_owner_id=uid).first()
            if not room:
                return jsonify(error='Не удалось создать Избранное. Повторите попытку.'), 409
            return jsonify(id=room.id, name='Избранное', is_saved=True)
        notify_users([uid])
        return jsonify(id=room.id, name='Избранное', is_saved=True), 201
