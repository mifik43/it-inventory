"""Read-only deadlines for the organizations visible on the current dashboard."""
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import and_, or_

from models import Device, GuestWifi, Provider, ServiceDeadline, SoftwareCube, Todo
from templates.base.module_registry import is_module_enabled
from templates.deadlines.service import ASSET_KINDS, KINDS, RETIRED_STATUS
from templates.guest_wifi.guest_wify import _visible_wifi_query
from templates.providers.providers import _visible_providers_query
from templates.todo.scope import selected_tasks


def _wifi_date(value):
    # Older Excel imports store this field as text.
    for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


def dashboard_reminders(access, organization_ids, today, view=''):
    deadlines = access.get('devices') and access.get('deadlines') and is_module_enabled('deadlines')
    if not organization_ids or not (deadlines or any(access[key] for key in ('providers', 'cubes', 'guest_wifi', 'todo'))):
        return None

    end = today + timedelta(days=30)
    items = []

    def add(due, kind, title, endpoint, record_id=None):
        items.append({'due': due, 'kind': kind, 'title': title, 'endpoint': endpoint, 'record_id': record_id})

    if deadlines:
        rows = ServiceDeadline.query.filter(
            ServiceDeadline.organization_id.in_(organization_ids),
            ServiceDeadline.archived.is_(False), ServiceDeadline.due_on <= end,
            or_(ServiceDeadline.kind.not_in(ASSET_KINDS), ServiceDeadline.device.has(and_(
                Device.organization_id == ServiceDeadline.organization_id, Device.status != RETIRED_STATUS))),
        )
        for row in rows:
            add(row.due_on, KINDS[row.kind], row.title, 'deadlines.detail', row.id)

    if access['todo']:
        tasks = selected_tasks().filter(
            Todo.organization_id.in_(organization_ids), Todo.is_completed.is_not(True), Todo.due_date <= end,
        )
        for title, due in tasks.with_entities(Todo.title, Todo.due_date):
            add(due, 'Задача', title, 'todo.todo')

    if access['providers']:
        providers = _visible_providers_query().filter(
            Provider.organization_id.in_(organization_ids),
            Provider.status == 'Активен', Provider.payment_date.between(today, end),
        )
        for name, due in providers.with_entities(Provider.name, Provider.payment_date):
            add(due, 'Оплата провайдера', name, 'providers.provider_search')

    if access['cubes']:
        programs = SoftwareCube.query.filter(
            SoftwareCube.organization_id.in_(organization_ids),
            SoftwareCube.status == 'Активен', SoftwareCube.renewal_date <= end,
        )
        for name, due in programs.with_entities(SoftwareCube.name, SoftwareCube.renewal_date):
            add(due, 'Продление ПО', name, 'cubes.cube_search')

    if access['guest_wifi']:
        networks = _visible_wifi_query().filter(
            GuestWifi.organization_id.in_(organization_ids),
            GuestWifi.status == 'Активен', GuestWifi.renewal_date.isnot(None),
            GuestWifi.renewal_date != '',
        )
        for ssid, city, raw in networks.with_entities(GuestWifi.ssid, GuestWifi.city, GuestWifi.renewal_date):
            due = _wifi_date(raw)
            if due and due <= end:
                add(due, 'Продление Wi-Fi', ssid or city, 'guest_wifi.guest_wifi_search')

    items.sort(key=lambda item: (item['due'], item['kind'], item['title']))
    # Derive the counters and the linked lists from the same authorized rows.
    groups = {
        'past': [item for item in items if item['due'] < today],
        'today': [item for item in items if item['due'] == today],
        'upcoming': [item for item in items if item['due'] > today],
    }
    if access['providers']:
        groups['payments'] = [item for item in items if item['endpoint'] == 'providers.provider_search']
    if access['cubes']:
        groups['licenses'] = [item for item in items if item['endpoint'] == 'cubes.cube_search' and item['due'] >= today]
    return dict(items=groups.get(view, items), view=view if view in groups else '', prevention_available=bool(deadlines and 'deadlines.assets' in current_app.view_functions),
                total=len(items), **{key: len(rows) for key, rows in groups.items()})
