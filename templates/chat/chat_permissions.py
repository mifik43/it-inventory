from flask import request, session
from templates.base.organization_utils import get_user_visible_organizations
from templates.chat.chat_models import ChatRoomMember, ChatCommunityMember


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
        else (request.cookies.get("current_org_id") or session.get("current_org_id"))
    )
    if selected in (None, "all"):
        return next(
            (
                i
                for i in [user.organization_id, *ids]
                if isinstance(i, int) and i in ids
            ),
            None,
        )
    try:
        selected = int(selected)
    except (TypeError, ValueError):
        return None
    return selected if selected in ids else None


def user_can_access_room(user, room):
    if not room or not user or not user.is_active:
        return False
    from templates.helpdesk.applicant import applicant_only
    if applicant_only(user):
        return False
    if room.saved_owner_id is not None:
        return room.saved_owner_id == user.id
    if room.community_id:
        return ChatCommunityMember.query.filter_by(
            community_id=room.community_id, user_id=user.id
        ).first() is not None
    return (
        # Cross-organization conversations require explicit membership.
        (not room.is_private and room.organization_id == user.organization_id)
        or ChatRoomMember.query.filter_by(room_id=room.id, user_id=user.id).first()
        is not None
    )


def user_can_manage_room_members(user, room):
    from .broadcast import can_broadcast
    return user_can_access_room(user, room) and room.saved_owner_id is None and (room.creator_id == user.id or (room.is_group and can_broadcast()))


def user_can_delete_room(user, room):
    return user_can_access_room(user, room) and room.saved_owner_id is None and room.creator_id == user.id


def user_can_manage_community(user, community):
    return bool(community and user and user.is_active and community.creator_id == user.id)


def user_can_access_community(user, community):
    if not community or not user or not user.is_active:
        return False
    return (not community.is_private and community.organization_id == user.organization_id) or ChatCommunityMember.query.filter_by(
        community_id=community.id, user_id=user.id
    ).first() is not None
