from templates.base.organization_utils import get_user_visible_organizations, selected_organization_key
from templates.chat.chat_models import ChatRoomMember, ChatCommunityMember
from sqlalchemy import select
from models import Permission, RolePermission, UserRole, db
from templates.roles.permissions import Permissions
from templates.base.module_registry import is_module_enabled


def permitted_chat_user_ids():
    return (select(UserRole.user_id)
            .join(RolePermission, RolePermission.role_id == UserRole.role_id)
            .join(Permission, Permission.id == RolePermission.permission_id)
            .where(Permission.name == Permissions.chat_access.value))


def has_chat_access(user):
    """Check current persisted grants, never a cached or client-asserted permission."""
    if not user or not user.is_active or not is_module_enabled('chat'):
        return False
    return db.session.scalar(permitted_chat_user_ids().where(UserRole.user_id == user.id).limit(1)) is not None



def get_user_org_ids(user):
    """Только ID организаций: пункт интерфейса «Все организации» не является ID."""
    if not user or not user.is_active:
        return []
    return [org.id for org in get_user_visible_organizations(user) if not isinstance(org, dict)]


def get_default_creation_org_id(user, requested_org_id=None):
    ids = get_user_org_ids(user)
    selected = (
        requested_org_id
        if requested_org_id is not None
        else selected_organization_key(user)
    )
    if selected == "all":
        return user.organization_id if user.organization_id in ids else None
    if selected is None:
        return None
    try:
        selected = int(selected)
    except (TypeError, ValueError):
        return None
    return selected if selected in ids else None


def user_can_access_room(user, room):
    if not room or not has_chat_access(user):
        return False
    if room.saved_owner_id is not None:
        return room.saved_owner_id == user.id
    if room.community_id:
        return ChatCommunityMember.query.filter_by(
            community_id=room.community_id, user_id=user.id
        ).first() is not None
    return (
        # Public rooms are discoverable to every authenticated active user;
        # private rooms remain restricted to explicit memberships.
        (not room.is_private)
        or ChatRoomMember.query.filter_by(room_id=room.id, user_id=user.id).first()
        is not None
    )


def user_can_manage_room_members(user, room):
    from .broadcast import can_broadcast
    return user_can_access_room(user, room) and room.saved_owner_id is None and (room.creator_id == user.id or (room.is_group and can_broadcast()))


def user_can_delete_room(user, room):
    return user_can_access_room(user, room) and room.saved_owner_id is None and room.creator_id == user.id


def user_can_manage_community(user, community):
    return bool(community and has_chat_access(user) and community.creator_id == user.id)


def user_can_access_community(user, community):
    if not community or not has_chat_access(user):
        return False
    return not community.is_private or ChatCommunityMember.query.filter_by(
        community_id=community.id, user_id=user.id
    ).first() is not None


def can_send_to_room(user, room):
    if not user_can_access_room(user, room):
        return False
    if room.is_private and not room.is_group and room.saved_owner_id is None:
        from models import User
        from .chat_models import Contact
        peers = [row.user_id for row in ChatRoomMember.query.filter_by(room_id=room.id) if row.user_id != user.id]
        for peer_id in peers:
            if not has_chat_access(db.session.get(User, peer_id)):
                return False
            if (Contact.query.filter_by(user_id=user.id, contact_id=peer_id, is_blocked=True).first()
                    or Contact.query.filter_by(user_id=peer_id, contact_id=user.id, is_blocked=True).first()):
                return False
    return True
