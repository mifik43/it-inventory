from flask import Blueprint, abort, render_template, request, url_for
from sqlalchemy import or_

from templates.helpdesk.scope import STATUSES, search_tickets, visible_tickets
from templates.warehouse.scope import stock_items
from models import StockItem, Ticket, Device, GuestWifi, Provider, Site, SoftwareCube, Todo
from templates.sites.scope import search_sites, visible_sites
from templates.base.requirements import get_current_user_permissions
from templates.cubes.cubes import selected_cubes
from templates.devices.devices import search_devices, selected_devices
from templates.guest_wifi.guest_wify import _visible_wifi_query
from templates.providers.providers import _visible_providers_query
from templates.search.access import searchable_modules
from templates.todo.scope import search_tasks, selected_tasks

search_bp = Blueprint('global_search', __name__, url_prefix='/search')
RESULT_LIMIT = 30


@search_bp.route('/')
def index():
    modules = searchable_modules(get_current_user_permissions())
    if not modules:
        abort(403)

    term = request.args.get('q', '').strip()[:100]
    pattern = f'%{term}%'
    results = []
    truncated = False

    def add_results(query, kind, endpoint, title, details, **params):
        nonlocal truncated
        rows = query.limit(RESULT_LIMIT + 1).all()
        truncated |= len(rows) > RESULT_LIMIT
        for row in rows[:RESULT_LIMIT]:
            results.append({
                'kind': kind,
                'title': title(row),
                'detail': ' · '.join(str(value) for value in details(row) if value),
                'url': endpoint(row) if callable(endpoint) else url_for(endpoint, q=term, **params),
            })

    if term and 'warehouse' in modules:
        rows = stock_items().filter(StockItem.name.ilike(pattern))
        add_results(
            rows.order_by(StockItem.name), 'Склад', lambda item: url_for('warehouse.item', item_id=item.id),
            lambda item: item.name, lambda item: (item.organization.name, f'{item.quantity} {item.unit}'),
        )

    if term and 'helpdesk' in modules:
        rows = search_tickets(visible_tickets(), term)
        add_results(
            rows.order_by(Ticket.updated_at.desc()), 'Заявка', lambda t: url_for('helpdesk.detail', ticket_id=t.id),
            lambda t: f'№{t.id} · {t.title}', lambda t: (t.organization.name, STATUSES[t.status]),
        )

    if term and 'sites' in modules:
        rows = search_sites(visible_sites().filter(Site.archived.is_(False)), term)
        add_results(
            rows.order_by(Site.name, Site.id), 'Объект', lambda s: url_for('sites.detail', site_id=s.id),
            lambda s: s.name, lambda s: (s.organization.name, s.city, s.address),
        )

    if term and 'devices' in modules:
        add_results(
            search_devices(selected_devices(), term).order_by(Device.name, Device.id),
            'Устройство', 'devices.devices', lambda d: d.name,
            lambda d: (d.model, d.serial_number, d.ip_address, d.mac_address, d.location),
        )

    if term and 'providers' in modules:
        rows = _visible_providers_query().filter(or_(
            Provider.name.ilike(pattern), Provider.service_type.ilike(pattern),
            Provider.contract_number.ilike(pattern), Provider.object_location.ilike(pattern),
            Provider.city.ilike(pattern), Provider.contact_person.ilike(pattern),
            Provider.site.ilike(pattern), Provider.address.ilike(pattern),
        ))
        add_results(
            rows.order_by(Provider.name, Provider.id), 'Провайдер', 'providers.provider_search',
            lambda p: p.name, lambda p: (p.service_type, p.object_location, p.city),
        )

    if term and 'cubes' in modules:
        rows = selected_cubes().filter(or_(
            SoftwareCube.name.ilike(pattern), SoftwareCube.contract_number.ilike(pattern),
            SoftwareCube.object_location.ilike(pattern), SoftwareCube.support_contact.ilike(pattern),
        ))
        add_results(
            rows.order_by(SoftwareCube.name, SoftwareCube.id), 'Программа', 'cubes.cube_search',
            lambda c: c.name, lambda c: (c.software_type, c.object_location, c.status),
        )

    if term and 'guest_wifi' in modules:
        rows = _visible_wifi_query().filter(or_(
            GuestWifi.ssid.ilike(pattern), GuestWifi.organization.ilike(pattern),
            GuestWifi.city.ilike(pattern), GuestWifi.contact_person.ilike(pattern),
        ))
        add_results(
            rows.order_by(GuestWifi.ssid, GuestWifi.id), 'Гостевой Wi-Fi', 'guest_wifi.guest_wifi_search',
            lambda w: w.ssid or 'Без SSID', lambda w: (w.organization, w.city, w.status),
        )

    if term and 'todo' in modules:
        add_results(
            search_tasks(selected_tasks(), term).order_by(Todo.title, Todo.id),
            'Задача', 'todo.todo', lambda t: t.title, lambda t: (t.status, t.due_date),
            show_completed='true',
        )

    return render_template('search/results.html', query=term, results=results, truncated=truncated)
