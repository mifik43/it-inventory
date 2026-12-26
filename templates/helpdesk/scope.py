from sqlalchemy import and_, or_, select

from models import (
    Permission,
    RolePermission,
    Ticket,
    TicketEvent,
    TicketNotification,
    User,
    UserRole,
)
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P

STATUSES = {'new': 'Новая', 'in_progress': 'В работе', 'waiting': 'Ожидает ответа',
            'resolved': 'Решена', 'closed': 'Закрыта'}
OPEN = ('new', 'in_progress', 'waiting')
PRIORITIES = {'critical': 'Критический', 'high': 'Высокий', 'normal': 'Обычный', 'low': 'Низкий'}
RESPONSE_MINUTES = {'critical': 15, 'high': 60, 'normal': 240, 'low': 1440}


def is_staff():
    return P.helpdesk_manage in get_current_user_permissions()


def can_access():
    return (is_staff() or P.helpdesk_submit in get_current_user_permissions()) and is_module_enabled('helpdesk')


def overdue_response(now):
    return and_(Ticket.status.in_(OPEN), Ticket.first_response_at.is_(None), Ticket.response_due_at < now)


def visible_tickets():
    if not can_access():
        return Ticket.query.filter(False)
    orgs, _ = selected_organization_scope()
    query = Ticket.query.filter(Ticket.organization_id.in_([org.id for org in orgs]))
    if not is_staff():
        query = query.filter(Ticket.requester_id == get_current_user().id)
    return query


def search_tickets(query, term):
    number = term.lstrip('#№').strip()
    if number.isascii() and number.isdigit() and len(number) <= 10:
        return query.filter(Ticket.id == int(number))
    pattern = f'%{term}%'
    return query.filter(or_(Ticket.title.ilike(pattern), Ticket.description.ilike(pattern),
                            Ticket.resolution.ilike(pattern)))


def unread_ids():
    return select(TicketEvent.ticket_id).join(TicketNotification).where(
        TicketNotification.user_id == get_current_user().id, TicketNotification.read_at.is_(None),
    )


def staff_for(org):
    """Match the same organization, parent and global rights as the active scope."""
    def members(permission):
        return select(UserRole.user_id).join(
            RolePermission, RolePermission.role_id == UserRole.role_id
        ).join(Permission).where(Permission.name == permission.value)

    parents = set()
    parent = org.parent
    while parent and parent.id not in parents:
        parents.add(parent.id)
        parent = parent.parent
    return User.query.filter(
        User.is_active.is_(True), User.id.in_(members(P.helpdesk_manage)),
        or_(User.organization_id == org.id,
            User.id.in_(members(P.organizations_manage_all)),
            and_(User.organization_id.in_(parents), User.id.in_(members(P.organizations_manage_children)))),
    ).order_by(User.username)


def requesters_for(org):
    """Only active members of this organization who can use HelpDesk independently."""
    users = select(UserRole.user_id).join(RolePermission, RolePermission.role_id == UserRole.role_id).join(
        Permission).where(Permission.name.in_((P.helpdesk_submit.value, P.helpdesk_manage.value)))
    return User.query.filter(User.organization_id == org.id, User.is_active.is_(True), User.id.in_(users)).order_by(User.username)
