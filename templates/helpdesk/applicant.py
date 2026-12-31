"""Least-privilege HelpDesk entry point for accounts with only helpdesk_submit."""
from flask import abort, has_request_context, request, session

from templates.base.database_helper import db
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.database_roles import APPLICANT_ROLE_NAME, read_roles_for_user
from templates.roles.catalog import LEGACY
from templates.roles.permissions import Permissions as P
from templates.roles.permissions import Role

APPLICANT_RIGHTS = {P.helpdesk_submit}
ACCOUNT_ENDPOINTS = {
    'index', 'users.login', 'users.logout', 'users.change_password',
    'notifications.index', 'users.mfa_manage', 'users.mfa_start', 'users.mfa_confirm',
    'users.mfa_disable', 'users.mfa_regenerate',
    'developer_feedback.index',
}
TICKET_ENDPOINTS = {
    'helpdesk.portal', 'helpdesk.index', 'helpdesk.create', 'helpdesk.detail',
    'helpdesk.read', 'helpdesk.download', 'helpdesk.chats', 'helpdesk.chats_feed',
    'helpdesk.chat_action', 'helpdesk.service_catalog',
}
# The applicant layout has no public file browser; only its own code assets.
ASSETS = {
    'css/theme.css', 'css/base/base.css', 'css/utilities.css', 'css/helpdesk.css', 'css/workspace.css',
    'js/initial-theme.js', 'js/theme-toggle.js', 'js/helpdesk.js', 'js/support-chat.js',
    'css/auth/mfa.css',
    'vendor/bootstrap/bootstrap.min.css', 'vendor/bootstrap/bootstrap.bundle.min.js',
    'vendor/bootstrap-icons/bootstrap-icons.css', 'vendor/bootstrap-icons/fonts/bootstrap-icons.woff',
    'vendor/bootstrap-icons/fonts/bootstrap-icons.woff2', 'vendor/fontawesome/css/all.min.css',
    'vendor/fontawesome/webfonts/fa-brands-400.ttf', 'vendor/fontawesome/webfonts/fa-brands-400.woff2',
    'vendor/fontawesome/webfonts/fa-regular-400.ttf', 'vendor/fontawesome/webfonts/fa-regular-400.woff2',
    'vendor/fontawesome/webfonts/fa-solid-900.ttf', 'vendor/fontawesome/webfonts/fa-solid-900.woff2',
    'vendor/fontawesome/webfonts/fa-v4compatibility.ttf', 'vendor/fontawesome/webfonts/fa-v4compatibility.woff2',
}


def applicant_only(user=None):
    current = get_current_user() if has_request_context() else None
    user = user or current
    if not user:
        return False
    if current and current.id == user.id:
        rights = set(get_current_user_permissions()) - LEGACY
        if rights:
            return rights == APPLICANT_RIGHTS
    roles = read_roles_for_user(user.id, db=db.session)
    rights = Role.get_effective_permissions(roles) - LEGACY
    # Revoking the sole ticket permission must not expose legacy login-only URLs.
    return rights == APPLICANT_RIGHTS or (
        not rights and any(role.name == APPLICANT_ROLE_NAME for role in roles)
    )


def enforce_applicant_scope():
    """Deny even legacy routes with only login_required; keep own tickets scoped."""
    if not session.get('user_id') or not applicant_only():
        return
    endpoint = request.endpoint
    if endpoint == 'static':
        if request.view_args.get('filename') not in ASSETS:
            abort(404)
        return
    if endpoint not in ACCOUNT_ENDPOINTS | TICKET_ENDPOINTS:
        abort(403)
    # A previous broader role may have left an obsolete organization selection.
    user = get_current_user()
    if session.get('current_org_id') != user.organization_id:
        if user.organization_id is None:
            session.pop('current_org_id', None)
        else:
            session['current_org_id'] = user.organization_id
