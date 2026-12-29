"""Append events in the same transaction as the authenticated ORM change."""
from datetime import datetime, timedelta

from flask import Blueprint, abort, g, has_request_context, render_template, request
from sqlalchemy import event, select
from werkzeug.exceptions import Forbidden

import models as m
from templates.base.organization_utils import (
    ALL_ORGANIZATIONS,
    selected_organization_scope,
)
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    permissions_required,
)
from templates.roles.permissions import Permissions as P

audit_bp = Blueprint('audit', __name__, url_prefix='/audit')
from templates.recurring_tasks.models import RecurringTaskTemplate
DIRECT = {
    RecurringTaskTemplate: 'Повторяющиеся задачи',
    m.Device: 'Устройства', m.Site: 'Объекты', m.Ticket: 'Заявки', m.Todo: 'Задачи',
    m.Provider: 'Провайдеры', m.GuestWifi: 'Гостевой Wi-Fi', m.SoftwareCube: 'Программы',
    m.StockItem: 'Расходники', m.StockMovement: 'Движение на складе',
    m.InventoryCheck: 'Инвентаризация', m.ServiceDeadline: 'Сроки и ТО', m.IpSubnet: 'Подсети',
    m.User: 'Пользователи', m.Document: 'Документы', m.InternalExpense: 'Расходы',
    m.Article: 'Статьи', m.Shift: 'Смены', m.TimeRecord: 'Учёт времени',
    m.NewsPost: 'Корпоративные новости',
}
RELATED = {
    m.DeviceEquipment: ('Оборудование и доступ', m.Device, 'device_id'),
    m.PrinterEvent: ('Обслуживание принтеров', m.Device, 'device_id'),
    m.IpReservation: ('Резервирование адресов', m.IpSubnet, 'subnet_id'),
    m.PasswordEntry: ('Менеджер паролей', m.PasswordFolder, 'folder_id'),
    m.TicketEvent: ('События заявок', m.Ticket, 'ticket_id'),
    m.DocumentLog: ('События документов', m.Document, 'document_id'),
}
RESOURCES = {model.__tablename__: label for model, label in DIRECT.items()}
RESOURCES.update({model.__tablename__: data[0] for model, data in RELATED.items()})
RESOURCES.update(change='Плановые изменения', cmdb_items='CMDB: активы', cmdb_dependencies='CMDB: зависимости', employee_lifecycle='Жизненный цикл сотрудников', itsm_solution='База решений ITSM', recurring_task_templates='Повторяющиеся задачи')
RESOURCES.update(accounts='Вход и выход', connections='Удалённые подключения', vault='Выдача пароля',
                 organizations='Организации', roles='Роли', user_permissions='Права и учётные записи',
                 remote_networks='Разрешённые подсети удалённого доступа', provider_outage='Простои интернет-каналов')
ACTIONS = {'edit':'Редактирование', 'submit':'Подача на согласование', 'approve':'Согласование', 'reject':'Возврат на доработку', 'return':'Возврат на доработку',
           'withdraw':'Отзыв', 'start':'Начало работ', 'complete':'Завершение', 'rollback':'Откат',
           'cancel':'Отмена', 'check':'Пункт чек-листа', 'confirm':'Подтверждение шага',
           'reassign':'Переназначение', 'draft_created':'Черновик решения', 'draft_updated':'Изменение решения', 'draft_edited':'Изменение решения', 'published':'Опубликовано',
           'approved':'Одобрено', 'retired':'Отозвано', 'reused':'Решение применено повторно',
           'create': 'Создание', 'update': 'Изменение', 'delete': 'Удаление',
           'login': 'Вход', 'logout': 'Выход', 'mfa_enabled': 'MFA включена', 'mfa_disabled': 'MFA отключена',
           'mfa_verified': 'Второй фактор подтверждён', 'mfa_failed': 'Неудачная проверка MFA',
           'mfa_recovery_replaced': 'Заменены резервные коды', 'open': 'Открытие события', 'close': 'Закрытие события', 'connect': 'Выдана ссылка Guacamole', 'reveal': 'Выдан пароль'}


def account_event(user, action):
    m.db.session.add(m.AuditEvent(organization_id=user.organization_id, actor_id=user.id,
                                 actor=user.username, resource='accounts', record_id=user.id, action=action))
    m.db.session.commit()


def describe(connection, row, action):
    model = type(row)
    if model is m.VaultReadEvent:
        if request.endpoint == 'devices.connect_equipment':
            device_id = request.view_args['device_id']
            org = connection.scalar(select(m.Device.organization_id).where(m.Device.id == device_id))
            return org, 'connections', 'connect', device_id
        org = connection.scalar(select(m.PasswordFolder.organization_id).join(
            m.PasswordEntry, m.PasswordEntry.folder_id == m.PasswordFolder.id
        ).where(m.PasswordEntry.id == row.entry_id))
        return org, 'vault', 'reveal', row.entry_id
    if model is m.Organization:
        org = row.id
    elif model in DIRECT:
        org = row.organization_id
    elif model in RELATED:
        _, parent, key = RELATED[model]
        org = connection.scalar(select(parent.organization_id).where(parent.id == getattr(row, key)))
    else:
        return None
    return org, model.__tablename__, action, row.id


@audit_bp.before_app_request
def track_changes():
    if request.endpoint in ('static', 'users.login') or request.method in ('HEAD', 'OPTIONS'):
        return
    user = get_current_user()
    if not user:
        return
    g.audit_actor = (user.id, user.username)


@event.listens_for(m.db.session.session_factory, 'after_flush')
def append_events(session, context):
    if not has_request_context() or not getattr(g, 'audit_actor', None) or session is not m.db.session():
        return
    actor_id, username = g.audit_actor
    connection = session.connection()
    events = []
    for action, rows in (('create', session.new), ('update', session.dirty), ('delete', session.deleted)):
        for row in rows:
            if action == 'update' and not session.is_modified(row, include_collections=False):
                continue
            data = describe(connection, row, action)
            if data:
                org, resource, operation, record_id = data
                events.append(dict(actor_id=actor_id, actor=username, resource=resource,
                                   organization_id=org, action=operation, record_id=record_id))
    if events:
        connection.execute(m.AuditEvent.__table__.insert(), events)


@audit_bp.get('/')
@permissions_required(P.audit_view)
def index():
    orgs, selected = selected_organization_scope()
    names = {org.id: org.name for org in orgs}
    log = m.AuditEvent
    query = log.query
    if selected != ALL_ORGANIZATIONS:
        query = query.filter(log.organization_id.in_(names))
    resource = request.args.get('resource', '')
    action = request.args.get('action', '')
    actor = request.args.get('actor', '').strip()[:100]
    number = request.args.get('record', '').strip()
    if resource and resource not in RESOURCES or action and action not in ACTIONS:
        abort(400)
    if resource:
        query = query.filter_by(resource=resource)
    if action:
        query = query.filter_by(action=action)
    if actor:
        query = query.filter(log.actor.icontains(actor, autoescape=True))
    if number:
        if not number.isascii() or not number.isdigit() or len(number) > 10:
            abort(400)
        query = query.filter_by(record_id=int(number))
    start, end = request.args.get('start', ''), request.args.get('end', '')
    try:
        if start:
            query = query.filter(log.created_at >= datetime.strptime(start, '%Y-%m-%d') - timedelta(hours=3))
        if end:
            query = query.filter(log.created_at < datetime.strptime(end, '%Y-%m-%d') + timedelta(hours=21))
    except (ValueError, OverflowError):
        abort(400)
    if start and end and start > end:
        abort(400, description='Начало периода позже окончания.')
    page = query.order_by(log.created_at.desc(), log.id.desc()).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=50, error_out=False)
    filters = dict(actor=actor, resource=resource, action=action, record=number, start=start, end=end)
    return render_template('activity/audit.html', page=page, filters=filters, resources=RESOURCES,
                           actions=ACTIONS, names=names, offset=timedelta(hours=3))


@audit_bp.app_context_processor
def security_badge():
    # Audit is a control-plane privilege, not a feature granted by generic read rights.
    if P.audit_view not in get_current_user_permissions():
        return {}
    from .security_view import scope, warning_exists
    try:
        names, global_access = scope()
    except Forbidden:
        # A stale organization choice cannot authorize the warning or the route.
        return {}
    return {'security_center_visible': True, 'security_warning': warning_exists(names, global_access)}


@audit_bp.get('/security')
@permissions_required(P.audit_view)
def security():
    from .security_signals import KINDS, MAX_COUNT
    from .security_view import ACCOUNT_WARNING, recent_events, scope, signal_warning
    names, global_access = scope()
    events, signals = recent_events(names, global_access)
    return render_template('activity/security.html', names=names, global_access=global_access,
                           events=events, signals=signals, kinds=KINDS, max_count=MAX_COUNT,
                           signal_warning=signal_warning, account_warnings=ACCOUNT_WARNING,
                           actions=ACTIONS, resources=RESOURCES, offset=timedelta(hours=3))
