"""Read-only organization portal.

Observation is deliberately NOT part of selected_organization_scope or
get_user_visible_organizations: those existing helpers authorize writes in many
modules. Every observer URL authorizes the target again and projects only reviewed
fields; it cannot switch the working session, call a module's mutation handler,
or make requests to equipment.
"""
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType

from flask import abort, make_response, render_template, request, send_file
from sqlalchemy import select

from models import (
    Article,
    Device,
    DeviceMonitor,
    Document,
    DocumentVersion,
    GuestWifi,
    InternalExpense,
    InventoryCheck,
    IpSubnet,
    ITPurchase,
    MarketingCampaign,
    MarketingContent,
    NewsPost,
    Organization,
    Provider,
    ServiceDeadline,
    Site,
    SoftwareCube,
    StockItem,
    Ticket,
    Todo,
    db,
)
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import get_all_children
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P


@dataclass(frozen=True)
class Section:
    title: str
    module: str
    rights: tuple
    model: type
    fields: tuple  # SQLAlchemy columns, human-readable headings, never entire ORM objects
    other_modules: tuple = ()
    published_field: object = None
    detail_fields: tuple = ()


# Explicit reviewed fields only. Do not add password vault entries, tokens, private
# notes/chats, KKM (global/unscoped), or raw JSON supplied by integrations.
SECTIONS = MappingProxyType({
    'devices': Section('Устройства', 'devices', (P.devices_read,), Device, (
        (Device.name, 'Название'), (Device.type, 'Тип'), (Device.model, 'Модель'),
        (Device.ip_address, 'IP'), (Device.location, 'Местоположение'), (Device.status, 'Статус'),
    )),
    'sites': Section('Объекты', 'sites', (P.sites_read,), Site, (
        (Site.name, 'Название'), (Site.city, 'Город'), (Site.address, 'Адрес'), (Site.archived, 'В архиве'),
    )),
    'providers': Section('Провайдеры', 'providers', (P.providers_read,), Provider, (
        (Provider.name, 'Название'), (Provider.service_type, 'Услуга'), (Provider.object_location, 'Объект'),
        (Provider.speed, 'Скорость'), (Provider.status, 'Статус'),
    )),
    'wifi': Section('Гостевой Wi-Fi', 'guest_wifi', (P.guest_wifi_read,), GuestWifi, (
        (GuestWifi.ssid, 'SSID'), (GuestWifi.city, 'Город'), (GuestWifi.ip_range, 'Диапазон'),
        (GuestWifi.speed, 'Скорость'), (GuestWifi.status, 'Статус'),
    )),
    'software': Section('Программы', 'cubes', (P.cubes_read,), SoftwareCube, (
        (SoftwareCube.name, 'Название'), (SoftwareCube.software_type, 'Тип'), (SoftwareCube.license_type, 'Лицензия'),
        (SoftwareCube.renewal_date, 'Продление'), (SoftwareCube.status, 'Статус'),
    )),
    'stock': Section('Остатки склада', 'warehouse', (P.warehouse_read,), StockItem, (
        (StockItem.name, 'Название'), (StockItem.category, 'Категория'), (StockItem.quantity, 'Остаток'),
        (StockItem.unit, 'Ед.'), (StockItem.minimum, 'Минимум'),
    )),
    'inventory': Section('Инвентаризации', 'inventory',
        (P.inventory_read, P.devices_read, P.sites_read), InventoryCheck, (
            (InventoryCheck.site_name, 'Объект'), (InventoryCheck.started_at, 'Начата'),
            (InventoryCheck.closed_at, 'Завершена'),
        ), other_modules=('devices', 'sites')),
    'ipam': Section('Подсети IPAM', 'ipam', (P.ipam_read, P.devices_read), IpSubnet, (
        (IpSubnet.name, 'Название'), (IpSubnet.cidr, 'Подсеть'), (IpSubnet.vlan, 'VLAN'), (IpSubnet.gateway, 'Шлюз'),
    ), other_modules=('devices',)),
    'deadlines': Section('Сроки и ТО', 'deadlines', (P.deadlines_read, P.devices_read), ServiceDeadline, (
        (ServiceDeadline.title, 'Задача'), (ServiceDeadline.kind, 'Тип'), (ServiceDeadline.due_on, 'Срок'),
        (ServiceDeadline.archived, 'В архиве'),
    ), other_modules=('devices',)),
    'monitoring': Section('Доступность устройств', 'monitoring', (P.monitoring_read, P.devices_read), DeviceMonitor, (
        (DeviceMonitor.device_id, 'ID устройства'), (DeviceMonitor.state, 'Состояние'),
        (DeviceMonitor.last_signal, 'Последний сигнал'), (DeviceMonitor.deadline, 'Следующий срок'),
    ), other_modules=('devices',)),
    'documents': Section('Документы', 'documents', (P.documents_read,), Document, (
        (Document.title, 'Название'), (Document.document_number, 'Номер'), (Document.status, 'Статус'),
        (Document.document_date, 'Дата'), (Document.valid_until, 'Действует до'),
    )),
    'tickets': Section('Заявки HelpDesk', 'helpdesk', (P.helpdesk_observe,), Ticket, (
        (Ticket.title, 'Название'), (Ticket.priority, 'Приоритет'), (Ticket.status, 'Статус'),
        (Ticket.created_at, 'Создана'), (Ticket.updated_at, 'Обновлена'),
    )),
    'tasks': Section('Задачи', 'todo', (P.todo_read,), Todo, (
        (Todo.title, 'Задача'), (Todo.priority, 'Приоритет'), (Todo.status, 'Статус'), (Todo.start_date, 'Начало'), (Todo.due_date, 'Срок'),
    )),
    'news': Section('Опубликованные новости', 'news', (), NewsPost, (
        (NewsPost.title, 'Заголовок'), (NewsPost.published_at, 'Опубликована'),
    ), published_field=NewsPost.published_at, detail_fields=((NewsPost.body, 'Текст новости'),)),
    'articles': Section('Опубликованные статьи', 'articles', (P.articles_read,), Article, (
        (Article.title, 'Заголовок'), (Article.category, 'Категория'), (Article.updated_at, 'Обновлена'),
    ), published_field=Article.is_published),
    'expenses': Section('Расходы', 'expenses', (P.expenses_view,), InternalExpense, (
        (InternalExpense.description, 'Основание'), (InternalExpense.month, 'Период'),
        (InternalExpense.category, 'Категория'), (InternalExpense.amount_kopecks, 'Сумма, ₽'),
    )),
    'purchases': Section('Закупки', 'expenses', (P.expenses_view,), ITPurchase, (
        (ITPurchase.title, 'Название'), (ITPurchase.month, 'Период'), (ITPurchase.status, 'Статус'),
        (ITPurchase.planned_kopecks, 'План, ₽'),
    )),
    'campaigns': Section('Рекламные кампании', 'social', (P.social_read,), MarketingCampaign, (
        (MarketingCampaign.name, 'Название'), (MarketingCampaign.starts_on, 'Начало'),
        (MarketingCampaign.ends_on, 'Окончание'), (MarketingCampaign.archived, 'В архиве'),
    )),
    'marketing': Section('Контент-план', 'social', (P.social_read,), MarketingContent, (
        (MarketingContent.title, 'Название'), (MarketingContent.channel, 'Канал'), (MarketingContent.status, 'Статус'),
        (MarketingContent.planned_at, 'Запланирован'), (MarketingContent.due_on, 'Срок'),
    )),
})


def observer_organizations():
    user = get_current_user()
    if not user:
        abort(401)
    if not is_module_enabled('organizations'):
        abort(404)
    rights = set(get_current_user_permissions())
    if P.organizations_observe_all in rights:
        return Organization.query.order_by(Organization.name, Organization.id).all()
    if P.organizations_observe_children not in rights:
        abort(403)
    root = db.session.get(Organization, user.organization_id) if user.organization_id is not None else None
    return sorted([root, *get_all_children(root)], key=lambda org: (org.name, org.id)) if root else []


def observer_organization(org_id):
    organization = next((org for org in observer_organizations() if org.id == org_id), None)
    if organization is None:
        abort(404)
    return organization


def permitted_sections():
    rights = set(get_current_user_permissions())
    return {
        key: section for key, section in SECTIONS.items()
        if set(section.rights).issubset(rights)
        and all(is_module_enabled(module) for module in (section.module, *section.other_modules))
    }


def section_for(key):
    section = permitted_sections().get(key)
    if not section:
        abort(404)
    return section


def organization_query(section, org_id, *columns):
    model = section.model
    identifier = model.device_id if model is DeviceMonitor else model.id
    query = select(identifier, *columns).where(model.organization_id == org_id)
    if model is DeviceMonitor:
        # A stale/malformed monitor from another organization must not be shown.
        query = query.where(model.device_id.in_(select(Device.id).where(Device.organization_id == org_id)))
    if section.published_field is NewsPost.published_at:
        query = query.where(NewsPost.published_at.is_not(None))
    elif section.published_field is Article.is_published:
        query = query.where(Article.is_published.is_(True))
    return query, identifier


def display(field, value):
    if value is None or value == '':
        return '—'
    if isinstance(value, bool):
        return 'Да' if value else 'Нет'
    if field is InternalExpense.amount_kopecks or field is ITPurchase.planned_kopecks:
        return f'{Decimal(value) / 100:.2f}'
    return str(value)


def private(response):
    response = make_response(response)
    response.cache_control.no_store = True
    response.cache_control.private = True
    return response


def observe_index():
    return private(render_template('organizations/observe_index.html',
                                   organizations=observer_organizations()))


def observe_detail(org_id):
    organization = observer_organization(org_id)
    sections = permitted_sections()
    key = request.args.get('section') or next(iter(sections), '')
    section = sections.get(key)
    if key and section is None:
        abort(404)
    rows, heading, next_page = [], [], False
    page = max(1, min(100000, request.args.get('page', 1, type=int)))
    if section:
        fields = [field for field, _ in section.fields]
        query, identifier = organization_query(section, organization.id, *fields)
        raw = db.session.execute(query.order_by(identifier.desc()).offset((page - 1) * 50).limit(51)).all()
        next_page = len(raw) > 50
        rows = [(row[0], [display(field, value) for field, value in zip(fields, row[1:])]) for row in raw[:50]]
        heading = [label for _, label in section.fields]
    return private(render_template('organizations/observe_detail.html', organization=organization,
        sections=sections, key=key, section=section, headings=heading, rows=rows,
        page=page, next_page=next_page))


def observe_record(org_id, key, record_id):
    organization = observer_organization(org_id)
    section = section_for(key)
    if key != 'documents' and not section.detail_fields:
        abort(404)
    fields = (*section.fields, *section.detail_fields)
    if key == 'documents':
        fields += ((Document.description, 'Описание'),)
    query, identifier = organization_query(section, organization.id, *(field for field, _ in fields))
    record = db.session.execute(query.where(identifier == record_id)).one_or_none()
    if record is None:
        abort(404)
    values = [(label, display(field, value)) for (field, label), value in zip(fields, record[1:])]
    versions = []
    if key == 'documents':
        versions = db.session.execute(
            select(DocumentVersion.id, DocumentVersion.filename, DocumentVersion.version_number)
            .where(DocumentVersion.document_id == record_id)
            .order_by(DocumentVersion.version_number.desc(), DocumentVersion.id.desc()).limit(100)
        ).all()
    return private(render_template('organizations/observe_record.html', organization=organization,
                                   key=key, section=section, record_id=record_id, values=values, versions=versions))


def observe_document_download(org_id, doc_id, version_id):
    organization = observer_organization(org_id)
    section_for('documents')
    # Match the version, document AND independently checked observed organization.
    row = db.session.execute(select(DocumentVersion.filename, DocumentVersion.filepath)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(Document.organization_id == organization.id, Document.id == doc_id,
               DocumentVersion.id == version_id)).one_or_none()
    if row is None:
        abort(404)
    from templates.documents.documents import document_path
    try:
        path = document_path(row.filepath)
    except ValueError:
        abort(404)
    if not path.is_file():
        abort(404)
    return private(send_file(path, as_attachment=True, download_name=row.filename))


def register_observer_routes(blueprint):
    # All endpoints are GET/HEAD only. No session or scope mutation.
    blueprint.add_url_rule('/organizations/observe', 'observe_index', observe_index, methods=['GET'])
    blueprint.add_url_rule('/organizations/observe/<int:org_id>', 'observe_detail', observe_detail, methods=['GET'])
    blueprint.add_url_rule('/organizations/observe/<int:org_id>/<key>/<int:record_id>',
                           'observe_record', observe_record, methods=['GET'])
    blueprint.add_url_rule('/organizations/observe/<int:org_id>/documents/<int:doc_id>/download/<int:version_id>',
                           'observe_document', observe_document_download, methods=['GET'])
