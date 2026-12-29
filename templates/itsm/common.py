from datetime import UTC, datetime

from flask import abort, make_response, render_template

from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions


def has_right(name):
    """Keep policy explicit, with permission names defined in the central catalogue."""
    return name in {getattr(permission, 'value', permission) for permission in get_current_user_permissions()}


def require(name):
    if not get_current_user() or not has_right(name):
        abort(403)
    if not is_module_enabled('itsm'):
        abort(404)


def scope_ids():
    return {org.id for org in selected_organization_scope()[0]}


def utcnow():
    # The existing application stores naive UTC datetimes.
    return datetime.now(UTC).replace(tzinfo=None)


def private_template(name, **values):
    response = make_response(render_template(name, **values))
    response.cache_control.no_store = True
    return response
