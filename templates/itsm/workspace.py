"""Read-only operational workspace. No implicit grants, external probes or task mutations."""
from datetime import date, datetime, time, timedelta

from flask import Blueprint, abort, current_app, url_for
from sqlalchemy import and_, case, func, or_

from models import Device, DeviceMonitor, KKMIncident, ProviderOutage, Ticket, Todo, db
from templates.availability.service import enabled as monitor_enabled
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.changes.models import Change
from templates.changes.service import active_device_plan, changes_storage_ready
from templates.employee_lifecycle.models import EmployeeLifecycle
from templates.employee_lifecycle.routes import scoped as lifecycle_scope
from templates.helpdesk.scope import (
    OPEN,
    PRIORITIES,
    STATUSES,
    overdue_response,
    visible_tickets,
)
from templates.helpdesk.sla import overdue_resolution
from templates.itsm.common import private_template, utcnow
from templates.recurring_tasks.models import RecurringTaskTemplate
from templates.recurring_tasks.service import active_escalations
from templates.roles.permissions import Permissions as P
from templates.sites.provider_outages import scope_ids as provider_scope
from templates.todo.todo import _visible_tasks

workspace_bp = Blueprint('itsm_workspace', __name__, url_prefix='/itsm/workspace')
LIMIT = 12
QUEUE_LIMIT = 40
PRIORITY = {'critical': 0, 'high': 2, 'normal': 4, 'low': 5}
TODO_PRIORITY = {'критичный': 0, 'высокий': 2, 'средний': 4, 'низкий': 5}
CHANGE_STATUS = {'review': 'На согласовании', 'approved': 'Согласовано', 'in_progress': 'В работе'}
CHANGE_RISK = {'low': 'Низкий', 'medium': 'Средний', 'high': 'Высокий'}


def available_sections(rights=None):
    """Shared navigation policy; each section still queries its existing scoped source."""
    if not get_current_user() or not is_module_enabled('itsm'):
        return set()
    p = set(get_current_user_permissions() if rights is None else rights)
    keys = set()
    if P.helpdesk_manage in p and is_module_enabled('helpdesk'):
        keys.add('tickets')
    if p.intersection({P.todo_read, P.todo_manage, P.todo_assigned_work}) and is_module_enabled('todo'):
        keys.add('tasks')
    if P.change_read in p and is_module_enabled('changes'):
        keys.add('changes')
    if P.cmdb_read in p and is_module_enabled('cmdb'):
        keys.add('cmdb')
    if p.intersection({P.recurring_tasks_read, P.recurring_tasks_manage}) and all(
            is_module_enabled(m) for m in ('todo', 'recurring_tasks')):
        keys.add('recurring')
    if {P.users_read, P.employee_lifecycle_read}.issubset(p) and all(
            is_module_enabled(m) for m in ('users', 'employee_lifecycle')):
        keys.add('lifecycle')
    if {P.itsm_knowledge_read, P.helpdesk_manage}.issubset(p) and is_module_enabled('helpdesk'):
        keys.add('knowledge')
    if {P.itsm_problem_read, P.helpdesk_manage}.issubset(p) and is_module_enabled('helpdesk'):
        keys.add('problems')
    if P.itsm_report_read in p:
        keys.add('report')
    if {P.devices_read, P.monitoring_read}.issubset(p) and monitor_enabled():
        keys.add('devices')
    if {P.providers_read, P.sites_read}.issubset(p) and all(is_module_enabled(m) for m in ('providers', 'sites')):
        keys.add('providers')
    # KKM journal has stronger rights than ordinary inventory monitoring.
    if {P.kkm_read, P.sites_read, P.organizations_manage_all}.issubset(p) and all(
            is_module_enabled(m) for m in ('kkm', 'sites', 'monitoring')):
        keys.add('kkm')
    if {P.roles_manage, P.organizations_manage_all}.issubset(p) and is_module_enabled('monitoring'):
        keys.add('health')
    return keys


def link(endpoint, **kwargs):
    # Unit-app fixtures may omit a blueprint; production registers all of them.
    if endpoint not in current_app.view_functions:
        return None
    return url_for(endpoint, **kwargs)


def stamp(value):
    if isinstance(value, datetime):
        return value.strftime('%d.%m.%Y %H:%M UTC')
    return value.strftime('%d.%m.%Y') if value else 'Без срока'


def order_date(value):
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, time.min) if value else datetime.max


@workspace_bp.get('/')
def index():
    sections = available_sections()
    if not is_module_enabled('itsm'):
        abort(404)
    if not sections:
        abort(403)
    orgs, selected = selected_organization_scope()
    org_names = {o.id: o.name for o in orgs}
    ids = list(org_names)
    now = utcnow()
    today = date.today()
    cards, rows = [], []

    def card(title, icon, count, attention, label, endpoint, *, note=None):
        cards.append({'title': title, 'icon': icon, 'count': count, 'attention': attention,
                      'label': label, 'href': link(endpoint), 'note': note})

    def item(source, title, oid, status, severity, due, href, *, overdue=False, time_label=''):
        rows.append({'source': source, 'title': title, 'org': org_names.get(oid, '—'),
                     'status': status, 'severity': severity, 'due': (time_label + stamp(due)) if due else ('Нет отметки времени' if time_label else 'Без срока'),
                     'sort': (severity, order_date(due), source, title), 'href': href, 'overdue': overdue})

    if 'tickets' in sections:
        query = visible_tickets().filter(Ticket.organization_id.in_(ids), Ticket.status.in_(OPEN))
        late = or_(overdue_response(now), overdue_resolution(now))
        card('Заявки HelpDesk', 'bi-headset', query.count(), query.filter(late).count(), 'Нарушения SLA', 'helpdesk.index')
        pending_response = case((Ticket.first_response_at.is_(None), Ticket.response_due_at), else_=None)
        due_sort = case(
            (Ticket.first_response_at.is_(None) & (Ticket.resolution_due_at.is_(None) |
              (Ticket.response_due_at <= Ticket.resolution_due_at)), Ticket.response_due_at),
            else_=Ticket.resolution_due_at)
        rank = case((Ticket.priority == 'critical', 0), (late, 1),
                    (Ticket.priority == 'high', 2), (Ticket.priority == 'normal', 4), else_=5)
        for t in query.with_entities(Ticket.id, Ticket.organization_id, Ticket.title, Ticket.status,
                                     Ticket.priority, due_sort.label('due'), pending_response.label('response'),
                                     Ticket.resolution_due_at).order_by(rank, due_sort.asc().nullslast(), Ticket.id).limit(LIMIT):
            overdue = bool((t.response and t.response < now) or
                           (t.resolution_due_at and t.resolution_due_at < now))
            item('HelpDesk', t.title, t.organization_id,
                 f'{STATUSES.get(t.status, t.status)} · {PRIORITIES.get(t.priority, t.priority)}',
                 min(PRIORITY.get(t.priority, 5), 1 if overdue else 9), t.due,
                 link('helpdesk.detail', ticket_id=t.id), overdue=overdue)

    if 'tasks' in sections:
        query = _visible_tasks().filter(Todo.organization_id.in_(ids), Todo.is_completed.is_not(True),
                                        Todo.status != 'выполнена')
        late = Todo.due_date < today
        card('Рабочие задачи', 'bi-check2-square', query.count(), query.filter(late).count(), 'Просрочено', 'todo.todo')
        rank = case((Todo.priority == 'критичный', 0), (late, 1), (Todo.priority == 'высокий', 2), (Todo.priority == 'средний', 4), else_=5)
        for t in query.with_entities(Todo.id, Todo.organization_id, Todo.title, Todo.status, Todo.priority,
                                     Todo.due_date).order_by(rank, Todo.due_date.asc().nullslast(), Todo.id).limit(LIMIT):
            overdue = bool(t.due_date and t.due_date < today)
            item('Задачи', t.title, t.organization_id, f'{t.status} · {t.priority}',
                 min(TODO_PRIORITY.get(t.priority, 5), 1 if overdue else 9), t.due_date,
                 link('todo.detail', todo_id=t.id), overdue=overdue)

    if 'changes' in sections and changes_storage_ready():
        query = Change.query.filter(Change.organization_id.in_(ids), Change.status.in_(CHANGE_STATUS))
        attention = or_(Change.status == 'review', and_(Change.status == 'in_progress', Change.window_end < now))
        card('Плановые изменения', 'bi-calendar2-check', query.count(), query.filter(attention).count(),
             'На согласовании или за пределами окна', 'changes.index')
        q = query.filter(or_(Change.status.in_(('review', 'in_progress')), Change.window_start <= now + timedelta(days=7)))
        rank = case((and_(Change.status == 'in_progress', Change.window_end < now), 1),
                    (Change.status == 'review', 2), (Change.risk == 'high', 2), else_=4)
        for t in q.with_entities(Change.id, Change.organization_id, Change.title, Change.status, Change.risk,
                                 Change.window_start, Change.window_end).order_by(rank, Change.window_start, Change.id).limit(LIMIT):
            overdue = t.status == 'in_progress' and t.window_end < now
            item('Изменения', t.title, t.organization_id, f'{CHANGE_STATUS[t.status]} · риск {CHANGE_RISK[t.risk].lower()}',
                 1 if overdue else 2 if t.status == 'review' or t.risk == 'high' else 4,
                 t.window_end if t.status == 'in_progress' else t.window_start,
                 link('changes.detail', change_id=t.id) if selected != 'all' else link('changes.index'),
                 overdue=overdue)

    if 'recurring' in sections:
        query = RecurringTaskTemplate.query.filter(RecurringTaskTemplate.organization_id.in_(ids),
                                                   RecurringTaskTemplate.enabled.is_(True))
        blocked = query.filter(RecurringTaskTemplate.blocked_reason.is_not(None))
        card('Повторяющиеся задачи', 'bi-arrow-repeat', query.count(), active_escalations(ids).count(),
             'Активные эскалации', 'recurring_tasks.index')
        for t in blocked.with_entities(RecurringTaskTemplate.id, RecurringTaskTemplate.organization_id,
                                        RecurringTaskTemplate.title, RecurringTaskTemplate.next_run).order_by(
                                            RecurringTaskTemplate.next_run, RecurringTaskTemplate.id).limit(LIMIT):
            item('Расписание', t.title, t.organization_id, 'Создание задач приостановлено', 2, t.next_run,
                 link('recurring_tasks.detail', record_id=t.id))

    if 'lifecycle' in sections:
        # A transfer is visible only if the existing employee workflow permits both organizations.
        query = lifecycle_scope().filter(EmployeeLifecycle.state == 'active')
        card('Кадровые процессы', 'bi-person-check', query.count(), None, '', 'employee_lifecycle.index')

    if 'devices' in sections:
        query = (db.session.query(DeviceMonitor).join(Device, and_(Device.id == DeviceMonitor.device_id,
                 Device.organization_id == DeviceMonitor.organization_id)).filter(DeviceMonitor.organization_id.in_(ids)))
        stopped = query.filter(DeviceMonitor.state == 'down')
        planned = active_device_plan(now)
        planned_rank = case((planned, 1), else_=0)
        down_count, planned_count = stopped.with_entities(
            func.count(DeviceMonitor.device_id), func.coalesce(func.sum(planned_rank), 0)).one()
        card('Наблюдаемые устройства', 'bi-activity', query.count(), down_count, 'Нет связи', 'availability.index',
             note=f'Из них в активных плановых работах: {planned_count}' if planned_count else None)
        # Keep the raw availability count and observations. Prioritize unscheduled
        # episodes before the per-source limit, not just during final queue sorting.
        for t in stopped.with_entities(DeviceMonitor.device_id, DeviceMonitor.organization_id, Device.name,
                                       DeviceMonitor.last_signal, planned.label('planned')).order_by(
                planned_rank, DeviceMonitor.last_signal.asc().nullsfirst(), DeviceMonitor.device_id).limit(LIMIT):
            status = 'Агент не на связи · активные плановые работы' if t.planned else 'Агент не на связи'
            item('Мониторинг', t.name, t.organization_id, status, 2 if t.planned else 1, t.last_signal,
                 link('availability.detail', device_id=t.device_id), time_label='Последний сигнал: ')

    if 'providers' in sections:
        accessible = provider_scope(ids)
        if accessible is not None:
            query = ProviderOutage.query.filter(ProviderOutage.organization_id.in_(accessible),
                                                ProviderOutage.ended_at.is_(None))
            card('Простои провайдеров', 'bi-wifi-off', query.count(), None, '', 'sites.provider_outages')
            for t in query.with_entities(ProviderOutage.id, ProviderOutage.organization_id, ProviderOutage.provider_name,
                                         ProviderOutage.started_at).order_by(ProviderOutage.started_at, ProviderOutage.id).limit(LIMIT):
                item('Провайдеры', t.provider_name, t.organization_id, 'Зарегистрированный простой', 1, t.started_at,
                     link('sites.provider_outages'), time_label='Начало простоя: ')

    if 'kkm' in sections:
        query = KKMIncident.query.filter(KKMIncident.organization_id.in_(ids), KKMIncident.ended_at.is_(None))
        card('Инциденты ККМ', 'bi-receipt', query.count(), None, '', 'kkm.incidents')
        for t in query.with_entities(KKMIncident.id, KKMIncident.organization_id, KKMIncident.started_at).order_by(
                KKMIncident.started_at, KKMIncident.id).limit(LIMIT):
            item('ККМ', f'Инцидент №{t.id}', t.organization_id, 'Потеря ответа API ККМ', 1, t.started_at,
                 link('kkm.incidents'), time_label='Начало наблюдения: ')

    # These links intentionally do not fetch detailed or sensitive records.
    for key, title, icon, endpoint in (
            ('cmdb', 'Карта зависимостей CMDB', 'bi-diagram-3', 'cmdb.index'),
            ('problems', 'Управление проблемами', 'bi-bug', 'itsm_problems.index'),
            ('knowledge', 'База решений HelpDesk', 'bi-journal-check', 'itsm_knowledge.index'),
            ('report', 'Отчёт руководителя', 'bi-bar-chart-line', 'itsm_report.index'),
            ('health', 'Состояние IT Inventory', 'bi-heart-pulse', 'monitoring.health')):
        if key in sections:
            card(title, icon, None, None, '', endpoint)

    rows.sort(key=lambda r: r['sort'])
    return private_template('itsm/workspace.html', cards=cards, queue=rows[:QUEUE_LIMIT],
                            scope_name='Все доступные организации' if selected == 'all' else
                            org_names.get(selected, next(iter(org_names.values()), 'Нет выбранной организации')),
                            queue_limit=QUEUE_LIMIT, source_limit=LIMIT, updated=stamp(now))
