"""Organization scoping shared by organization-specific dashboards."""

from sqlalchemy import or_
from templates.roles.permissions import Permissions
from templates.search.access import searchable_modules
from templates.base.module_registry import is_module_enabled


def dashboard_quick_actions(user_permissions):
    """Build dashboard links only when their module and target route are usable."""
    permissions = set(user_permissions)
    actions = []
    candidates = (
        (is_module_enabled('inventory') and is_module_enabled('devices'), Permissions.devices_read,
         'Инвентаризация', 'inventory.index', 'bi-qr-code-scan'),
        (is_module_enabled('warehouse'), Permissions.warehouse_read, 'Склад', 'warehouse.index', 'bi-box-seam'),
        (is_module_enabled('helpdesk'), (Permissions.helpdesk_submit, Permissions.helpdesk_manage),
         'Заявки', 'helpdesk.index', 'bi-headset'),
        (is_module_enabled('sites'), Permissions.sites_read, 'Объекты', 'sites.index', 'bi-geo-alt'),
        (is_module_enabled('chat'), Permissions.chat_access, 'Открыть чат', 'chat.chat_page', 'bi-chat-dots'),
        (is_module_enabled('todo'), Permissions.todo_read, 'Мои задачи', 'todo.todo', 'bi-check-square'),
        (is_module_enabled('devices'), Permissions.devices_read, 'Устройства', 'devices.devices', 'bi-pc-display'),
        (is_module_enabled('shifts'), (Permissions.shifts_read, Permissions.shifts_manage),
         'График смен', 'shifts.shifts_list', 'bi-calendar-week'),
    )
    for enabled, required, label, endpoint, icon in candidates:
        if enabled and (required is None or
                        (required in permissions if isinstance(required, Permissions)
                         else any(permission in permissions for permission in required))):
            actions.append({'label': label, 'endpoint': endpoint, 'icon': icon})

    if is_module_enabled('search') and searchable_modules(permissions):
        actions.append({'label': 'Поиск по сайту', 'endpoint': 'global_search.index', 'icon': 'bi-search'})
    return actions


def dashboard_module_access(user_permissions):
    """Whether dashboard data may be queried and displayed for each module."""
    permissions = set(user_permissions)
    requirements = {
        'devices': (Permissions.devices_read, 'devices'),
        'todo': (Permissions.todo_read, 'todo'),
        'providers': (Permissions.providers_read, 'providers'),
        'guest_wifi': (Permissions.guest_wifi_read, 'guest_wifi'),
        'cubes': (Permissions.cubes_read, 'cubes'),
        'users': (Permissions.users_read, 'users'),
        'articles': (Permissions.articles_read, 'articles'),
        'notes': (Permissions.notes_read, 'notes'),
        'shifts': ((Permissions.shifts_read, Permissions.shifts_manage), 'shifts'),
        'kkm': (Permissions.kkm_read, 'kkm'),
        'expenses': ((Permissions.expenses_view, Permissions.expenses_manage), 'expenses'),
    }
    access = {
        key: (permission in permissions if isinstance(permission, Permissions)
              else bool(permissions.intersection(permission))) and is_module_enabled(module_key)
        for key, (permission, module_key) in requirements.items()
    }
    access['kkm'] = access['kkm'] and Permissions.organizations_manage_all in permissions
    access['deadlines'] = access['devices'] and Permissions.deadlines_read in permissions and is_module_enabled('deadlines')
    return access


def organization_dashboard_query(model, organization_ids):
    """Return records belonging only to the supplied visible organizations.

    Unassigned records are intentionally never included in an organization
    dashboard, and a missing organization produces an empty query.
    """
    query = model.query
    if organization_ids is None:
        return query.filter(model.id.is_(None))
    if isinstance(organization_ids, int):
        organization_ids = [organization_ids]
    organization_ids = tuple(organization_ids)
    if not organization_ids:
        return query.filter(model.id.is_(None))
    return query.filter(model.organization_id.in_(organization_ids))


def dashboard_organization_ids(user, selected_org_id, *, global_admin, visible_ids):
    """Resolve dashboard scope from the active organization and user visibility."""
    if global_admin:
        if selected_org_id == 'all':
            return tuple(visible_ids)
        if selected_org_id in (None, ''):
            return ()
        try:
            selected_id = int(selected_org_id)
        except (TypeError, ValueError):
            return ()
        return (selected_id,) if selected_id in visible_ids else ()

    if selected_org_id == 'all' or selected_org_id in (None, ''):
        return tuple(visible_ids)
    try:
        selected_id = int(selected_org_id)
    except (TypeError, ValueError):
        return ()
    return (selected_id,) if selected_id in visible_ids else ()


def personal_upcoming_shifts(user, start_date, end_date):
    """Return this user's upcoming shifts, including attributable legacy rows."""
    from models import Shift

    if user.organization_id is None:
        return Shift.query.filter(Shift.id.is_(None))

    names = {name.strip() for name in (user.full_name, user.username) if name and name.strip()}
    legacy_match = Shift.employee_name.in_(names) if names else Shift.id.is_(None)
    return Shift.query.filter(
        Shift.shift_date.between(start_date, end_date),
        or_(
            (Shift.organization_id == user.organization_id) & (Shift.user_id == user.id),
            Shift.organization_id.is_(None) & (Shift.user_id == user.id),
            Shift.organization_id.is_(None) & legacy_match,
        ),
    ).order_by(Shift.shift_date, Shift.start_time).limit(10)
