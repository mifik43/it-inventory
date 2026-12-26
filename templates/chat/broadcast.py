"""Audience selection and per-recipient authorization for encrypted DM broadcasts."""

from flask import abort, jsonify, request
from sqlalchemy import select
from models import User, Organization
from templates.base.database_helper import db
from templates.base.requirements import get_current_user_permissions
from templates.roles.permissions import Permissions
from .chat_models import ChatIdentity, Contact, ChatRoomMember
from .chat_permissions import permitted_chat_user_ids


def can_broadcast():
    return Permissions.organizations_manage_all in get_current_user_permissions()


def can_add_cross_org_chat_members():
    return Permissions.chat_cross_org_members in get_current_user_permissions()


def audience(user, scope, org):
    if not can_broadcast():
        abort(403)
    if scope not in ("contacts", "employees"):
        abort(400)
    query = (
        db.session.query(
            User.id,
            User.username,
            User.organization_id,
            Organization.name.label("organization"),
            ChatIdentity.public_key,
        )
        .outerjoin(Organization, Organization.id == User.organization_id)
        .outerjoin(ChatIdentity, ChatIdentity.user_id == User.id)
        .filter(User.is_active.is_(True), User.id != user.id, User.id.in_(permitted_chat_user_ids()))
    )
    if scope == "contacts":
        query = query.filter(
            User.id.in_(select(Contact.contact_id).where(Contact.user_id == user.id))
        )
    if org == 'none':
        query = query.filter(User.organization_id.is_(None))
    elif org is not None:
        try:
            org = int(org)
        except (ValueError, TypeError):
            abort(400)
        query = query.filter(User.organization_id == org)
    return query


def verify_target(user, room, target):
    if not isinstance(target, dict) or type(target.get("peer_id")) is not int:
        abort(400)
    peer = (
        audience(user, target.get("scope"), target.get("organization_id"))
        .filter(User.id == target["peer_id"])
        .first()
    )
    members = set(
        db.session.scalars(
            select(ChatRoomMember.user_id).where(ChatRoomMember.room_id == room.id)
        )
    )
    if (
        not peer
        or not peer.public_key
        or not room.is_private
        or room.is_group
        or members != {user.id, peer.id}
    ):
        abort(409, description="Получатель или состав диалога изменился")


def register_broadcast(bp):
    from templates.base.requirements import get_current_user

    @bp.get('/api/broadcast/organizations')
    def broadcast_organizations():
        if not can_broadcast():
            abort(403)
        return jsonify([dict(id=i, name=n) for i, n in db.session.query(Organization.id, Organization.name).order_by(Organization.name, Organization.id)])

    @bp.get("/api/broadcast/audience")
    def preview():
        rows = (
            audience(
                get_current_user(),
                request.args.get("scope", "contacts"),
                request.args.get("organization_id"),
            )
            .order_by(Organization.name, User.username)
            .all()
        )
        return jsonify(
            [
                dict(
                    id=r.id,
                    username=r.username,
                    organization_id=r.organization_id,
                    organization=r.organization,
                    ready=bool(r.public_key),
                )
                for r in rows
            ]
        )
