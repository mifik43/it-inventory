"""A read-only security review over actual audit records and anonymous counters."""
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_

from models import AuditEvent, SecuritySignal
from templates.base.organization_utils import (
    ALL_ORGANIZATIONS,
    selected_organization_scope,
)
from templates.base.requirements import get_current_user_permissions
from templates.roles.permissions import Permissions as P

from .security_signals import KINDS, RETENTION, current_window

# Sensitive operations deserve review, but are not necessarily malicious.
ACCOUNT_WARNING = ('mfa_failed', 'mfa_disabled')
AUDIT_GROUPS = (
    ('accounts', ACCOUNT_WARNING + ('mfa_recovery_replaced', 'mfa_enabled')),
    ('roles', ('create', 'update', 'delete')),
    ('user_permissions', ('create', 'update', 'delete')),
    ('remote_networks', ('create', 'update', 'delete')),
    ('vault', ('reveal',)),
    ('connections', ('connect',)),
)


def scope():
    orgs, selected = selected_organization_scope()
    names = {org.id: org.name for org in orgs}
    global_access = (selected == ALL_ORGANIZATIONS
                     and P.organizations_manage_all in get_current_user_permissions())
    return names, global_access


def audit_query(names, global_access):
    query = AuditEvent.query.filter(or_(*(
        and_(AuditEvent.resource == resource, AuditEvent.action.in_(actions))
        for resource, actions in AUDIT_GROUPS
    )))
    if not global_access:
        query = query.filter(AuditEvent.organization_id.in_(names))
    return query


def signals_query(since, until):
    return SecuritySignal.query.filter(SecuritySignal.window_start >= since,
                                       SecuritySignal.window_start <= until)


def signal_warning(row):
    return row.kind in KINDS and row.count >= KINDS[row.kind][1]


def warning_exists(names, global_access, at=None):
    at = datetime.now(UTC).replace(tzinfo=None) if at is None else at
    # Bound query work to recent indexed windows; no per-user notification rows.
    query = AuditEvent.query.filter(
        AuditEvent.created_at >= at - timedelta(hours=24), AuditEvent.created_at <= at,
        AuditEvent.resource == 'accounts', AuditEvent.action.in_(ACCOUNT_WARNING),
    )
    if not global_access:
        query = query.filter(AuditEvent.organization_id.in_(names))
    if query.with_entities(AuditEvent.id).first():
        return True
    if global_access:
        end = current_window(at)
        return signals_query(end - timedelta(hours=24), end).filter(or_(*(
            and_(SecuritySignal.kind == kind, SecuritySignal.count >= threshold)
            for kind, (_, threshold) in KINDS.items()
        ))).with_entities(SecuritySignal.kind).first() is not None
    return False


def recent_events(names, global_access, at=None):
    at = datetime.now(UTC).replace(tzinfo=None) if at is None else at
    events = audit_query(names, global_access).filter(
        AuditEvent.created_at >= at - RETENTION, AuditEvent.created_at <= at,
    ).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(100).all()
    end = current_window(at)
    signals = (signals_query(end - RETENTION, end).order_by(SecuritySignal.window_start.desc(),
               SecuritySignal.kind).limit(100).all() if global_access else [])
    return events, signals
