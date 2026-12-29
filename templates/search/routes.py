"""Bounded global search using the same scope predicates as destination pages."""
from flask import Blueprint, abort, render_template, request, url_for
from sqlalchemy import or_
from sqlalchemy.orm import joinedload

from models import (
    DOC_STATUSES,
    Device,
    Document,
    GuestWifi,
    Organization,
    Provider,
    Site,
    SoftwareCube,
    StockItem,
    Ticket,
    Todo,
)
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.cubes.cubes import selected_cubes
from templates.devices.devices import search_devices, selected_devices
from templates.documents.documents import visible_documents
from templates.guest_wifi.guest_wify import _visible_wifi_query
from templates.helpdesk.scope import STATUSES, search_tickets, visible_tickets
from templates.organizations.organizations import _visible_organization_query
from templates.providers.providers import _visible_providers_query
from templates.search.access import searchable_modules
from templates.sites.scope import search_sites, visible_sites
from templates.todo.scope import search_tasks, selected_tasks
from templates.warehouse.scope import stock_items

search_bp = Blueprint('global_search', __name__, url_prefix='/search')
RESULT_LIMIT = 30
MAX_PAGE = 50
SECTION_LABELS = {
    'devices': 'Устройства', 'helpdesk': 'Заявки HelpDesk', 'documents': 'Документы',
    'organizations': 'Организации', 'sites': 'Объекты', 'providers': 'Провайдеры',
    'warehouse': 'Склад', 'cubes': 'Программы', 'guest_wifi': 'Гостевой Wi-Fi', 'todo': 'Задачи',
}


def contains_any(term, *columns):
    return or_(*(column.icontains(term, autoescape=True) for column in columns))


@search_bp.route('/')
def index():
    if not is_module_enabled('search'):
        abort(404)
    modules = searchable_modules(get_current_user_permissions())
    if not modules:
        abort(403)
    sections = {key: label for key, label in SECTION_LABELS.items() if key in modules}
    term = request.args.get('q', '').strip()[:100]
    section = request.args.get('section', '')
    if section and section not in modules:
        abort(403)
    raw_page = request.args.get('page', '1')
    if (not raw_page.isascii() or not raw_page.isdecimal() or len(raw_page) > 2
            or not 1 <= int(raw_page) <= MAX_PAGE or (not section and int(raw_page) > 1)):
        abort(400)
    page = int(raw_page)
    groups = []

    def enabled(key):
        return bool(term and key in modules and (not section or key == section))

    def add_results(key, query, kind, endpoint, title, details, *, list_endpoint=None, **params):
        rows = query.offset((page - 1) * RESULT_LIMIT).limit(RESULT_LIMIT + 1).all()
        more = len(rows) > RESULT_LIMIT
        results = []
        for row in rows[:RESULT_LIMIT]:
            results.append({
                'kind': kind,
                'title': title(row),
                'detail': ' · '.join(str(value) for value in details(row) if value),
                'url': endpoint(row) if callable(endpoint) else url_for(endpoint, q=term, **params),
            })
        groups.append({'key': key, 'label': sections[key], 'results': results, 'more': more,
                       'list_url': url_for(list_endpoint, q=term, **params) if list_endpoint else None})

    if enabled('devices'):
        selected_organization_scope()
        add_results(
            'devices', search_devices(selected_devices(), term, include_sites=True).order_by(Device.name, Device.id),
            'Устройство', lambda d: url_for('devices.card', device_id=d.id), lambda d: d.name,
            lambda d: (d.model, d.serial_number, d.ip_address, d.mac_address, d.location),
            list_endpoint='devices.devices',
        )

    if enabled('helpdesk'):
        rows = search_tickets(visible_tickets(), term).options(joinedload(Ticket.organization))
        add_results(
            'helpdesk', rows.order_by(Ticket.updated_at.desc(), Ticket.id.desc()), 'Заявка',
            lambda t: url_for('helpdesk.detail', ticket_id=t.id), lambda t: f'№{t.id} · {t.title}',
            lambda t: (t.organization.name if t.organization else '', STATUSES.get(t.status, t.status)),
        )

    if enabled('documents'):
        rows = visible_documents(get_current_user()).filter(contains_any(
            term, Document.title, Document.document_number, Document.description, Document.tags,
        )).options(joinedload(Document.organization))
        add_results(
            'documents', rows.order_by(Document.updated_at.desc(), Document.id.desc()), 'Документ',
            lambda d: url_for('documents.view', doc_id=d.id), lambda d: d.title,
            lambda d: (d.document_number, d.organization.name if d.organization else '',
                       DOC_STATUSES.get(d.status, {}).get('label', d.status)),
        )

    if enabled('organizations'):
        # The organization directory is deliberately hierarchy-scoped, not narrowed
        # to one selected organization. Observer-only rights do not grant directory access.
        rows = _visible_organization_query().filter(contains_any(
            term, Organization.name, Organization.full_name, Organization.inn, Organization.address,
        ))
        add_results(
            'organizations', rows.order_by(Organization.name, Organization.id), 'Организация',
            lambda org: url_for('organizations.organizations', q=org.name[:100]), lambda org: org.name,
            lambda org: (org.full_name, org.type, org.inn, org.address),
        )

    if enabled('sites'):
        rows = search_sites(visible_sites().filter(Site.archived.is_(False)), term).options(joinedload(Site.organization))
        add_results(
            'sites', rows.order_by(Site.name, Site.id), 'Объект', lambda s: url_for('sites.detail', site_id=s.id),
            lambda s: s.name, lambda s: (s.organization.name if s.organization else '', s.city, s.address),
        )

    if enabled('providers'):
        rows = _visible_providers_query().filter(contains_any(
            term, Provider.name, Provider.service_type, Provider.contract_number, Provider.object_location,
            Provider.city, Provider.contact_person, Provider.site, Provider.address,
        ))
        add_results(
            'providers', rows.order_by(Provider.name, Provider.id), 'Провайдер', 'providers.provider_search',
            lambda p: p.name, lambda p: (p.service_type, p.object_location, p.city),
        )

    if enabled('warehouse'):
        rows = stock_items().filter(contains_any(term, StockItem.name)).options(joinedload(StockItem.organization))
        add_results(
            'warehouse', rows.order_by(StockItem.name, StockItem.id), 'Склад',
            lambda item: url_for('warehouse.item', item_id=item.id), lambda item: item.name,
            lambda item: (item.organization.name if item.organization else '', f'{item.quantity} {item.unit}'),
        )

    if enabled('cubes'):
        rows = selected_cubes().filter(contains_any(
            term, SoftwareCube.name, SoftwareCube.contract_number, SoftwareCube.object_location, SoftwareCube.support_contact,
        ))
        add_results(
            'cubes', rows.order_by(SoftwareCube.name, SoftwareCube.id), 'Программа', 'cubes.cube_search',
            lambda c: c.name, lambda c: (c.software_type, c.object_location, c.status),
        )

    if enabled('guest_wifi'):
        rows = _visible_wifi_query().filter(contains_any(
            term, GuestWifi.ssid, GuestWifi.organization, GuestWifi.city, GuestWifi.contact_person,
        ))
        add_results(
            'guest_wifi', rows.order_by(GuestWifi.ssid, GuestWifi.id), 'Гостевой Wi-Fi', 'guest_wifi.guest_wifi_search',
            lambda w: w.ssid or 'Без SSID', lambda w: (w.organization, w.city, w.status),
        )

    if enabled('todo'):
        add_results(
            'todo', search_tasks(selected_tasks(), term).order_by(Todo.title, Todo.id),
            'Задача', 'todo.todo', lambda t: t.title, lambda t: (t.status, t.due_date),
            show_completed='true',
        )

    return render_template('search/results.html', query=term, sections=sections, section=section, groups=groups,
                           result_count=sum(len(group['results']) for group in groups), page=page, max_page=MAX_PAGE)
