from datetime import timedelta

from flask import Blueprint, render_template, request
from sqlalchemy import desc, func, literal, select
from werkzeug.exceptions import Forbidden

from models import Document, DocumentNotification, Ticket, TicketEvent, TicketNotification
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions, login_required
from templates.dashboard.summary import dashboard_summary
from templates.dashboard.scope import dashboard_module_access
from templates.deadlines.service import today
from templates.documents.documents import visible_documents
from templates.helpdesk.scope import can_access, visible_tickets
from templates.roles.permissions import Permissions as P

notifications_bp = Blueprint('notifications', __name__, url_prefix='/notifications')


def document_access():
    return bool({P.documents_read, P.documents_approve, P.documents_manage}.intersection(
        get_current_user_permissions())) and is_module_enabled('documents')


def unread_documents(org_ids):
    user = get_current_user()
    documents = visible_documents(user).filter(Document.organization_id.in_(org_ids)).with_entities(Document.id)
    return DocumentNotification.query.filter(
        DocumentNotification.user_id == user.id, DocumentNotification.read_at.is_(None),
        DocumentNotification.document_id.in_(documents.statement))


@notifications_bp.app_context_processor
def badge():
    if not get_current_user():
        return {}
    count = 0
    if document_access():
        try:
            orgs, _ = selected_organization_scope()
            count = unread_documents([org.id for org in orgs]).count()
        except Forbidden:
            pass
    return dict(notification_center=True, unread_documents=count)


def inbox(org_ids):
    sources = []
    if can_access():
        # Acknowledge only events already included in this rendering.
        latest = select(func.max(TicketEvent.id)).join(TicketNotification).where(
            TicketNotification.user_id == get_current_user().id,
            TicketNotification.read_at.is_(None),
        ).group_by(TicketEvent.ticket_id)
        sources.append(visible_tickets().join(TicketEvent).filter(TicketEvent.id.in_(latest)).with_entities(
            literal('ticket').label('kind'), Ticket.id.label('target'), Ticket.title.label('message'),
            TicketEvent.id.label('version'), TicketEvent.created_at.label('sent')))
    if document_access():
        notice = DocumentNotification
        sources.append(unread_documents(org_ids).with_entities(
            literal('document').label('kind'), notice.document_id.label('target'), notice.message.label('message'),
            notice.id.label('version'), notice.created_at.label('sent')))
    if not sources:
        return None
    query = sources[0].union_all(*sources[1:]) if len(sources) > 1 else sources[0]
    return query.order_by(desc('sent'), 'kind', desc('version')).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=20, error_out=False)


@notifications_bp.get('/')
@login_required
def index():
    orgs, _ = selected_organization_scope()
    ids = [org.id for org in orgs]
    now = today()
    access = dashboard_module_access(set(get_current_user_permissions()))
    return render_template('activity/notifications.html', page=inbox(ids), today=now,
                           **dashboard_summary(access, ids, now),
                           csrf=browser_csrf_token(), offset=timedelta(hours=3))
