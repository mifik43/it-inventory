"""Standard request forms; catalog visibility does not grant infrastructure access."""
from datetime import date

from flask import abort, request

from models import Organization, db
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user_permissions
from templates.helpdesk.scope import is_staff
from templates.helpdesk.service_models import ServiceCatalogSetting, ServiceRequest
from templates.itsm.knowledge import SENSITIVE
from templates.roles.permissions import Permissions as P

SCHEMA_VERSION = 1
SERVICES = {
    'access': {'title': 'Доступ к системе', 'icon': 'bi-key', 'description': 'Запросить или изменить разрешения в приложении.',
        'fields': [('system','Система или ресурс',200,True), ('role','Необходимая роль или действие',200,True),
                   ('reason','Обоснование рабочих задач',1000,True), ('approver','Кто согласовывает (не подтверждение согласования)',200,False)]},
    'equipment': {'title': 'Оборудование', 'icon': 'bi-pc-display', 'description': 'Выдача, замена или ремонт оборудования.',
        'fields': [('equipment','Тип оборудования',200,True), ('location','Рабочее место или подразделение',200,True),
                   ('reason','Что требуется и почему',1000,True)]},
    'software': {'title': 'Программное обеспечение', 'icon': 'bi-box-seam', 'description': 'Установка, обновление или лицензирование ПО.',
        'fields': [('software','Название и версия ПО (если известна)',200,True), ('device','Рабочее устройство',200,True),
                   ('purpose','Рабочая задача и нужная функциональность',1000,True)]},
    'onboarding': {'title': 'Подключение сотрудника', 'icon': 'bi-person-plus', 'description': 'Подготовить рабочее место для нового сотрудника.',
        'fields': [('employee','Имя сотрудника или служебный идентификатор',160,True), ('department','Подразделение и должность',200,True),
                   ('location','Рабочее место',200,True), ('needs','Какое оборудование и доступы нужны',1000,True)]},
}


def can_manage():
    return is_staff() and P.service_catalog_manage in get_current_user_permissions() and is_module_enabled('helpdesk')


def lock_organization(org):
    return db.session.query(Organization.id).filter_by(id=org.id).with_for_update().first_or_404()


def settings(org):
    return {row.code: row for row in ServiceCatalogSetting.query.filter_by(organization_id=org.id).all()}


def entries(org):
    configured = settings(org)
    return [{'code': code, **spec, 'enabled': configured[code].enabled if code in configured else True,
             'revision': configured[code].revision if code in configured else 0} for code, spec in SERVICES.items()]


def select_service(org, code):
    if code not in SERVICES:
        abort(404)
    row = ServiceCatalogSetting.query.filter_by(organization_id=org.id, code=code).first()
    if row and not row.enabled:
        abort(409, description='Услуга отключена для этой организации. Выберите другую услугу или обычную заявку.')
    return {'code': code, 'revision': row.revision if row else 0, **SERVICES[code]}


def value(name, limit, required=False):
    if len(request.form.getlist(name)) > 1:
        abort(400)
    text = request.form.get(name, '').strip()
    if len(text) > limit or (required and not text) or any(ord(c) < 32 and c not in '\n\r\t' for c in text):
        abort(400, description='Заполните обязательные поля и проверьте длину.')
    if SENSITIVE.search(text):
        abort(400, description='Не указывайте пароли, токены или другие секреты.')
    return text


def compile_request(service):
    if request.form.get('service_revision') != str(service['revision']):
        abort(409, description='Каталог изменился. Откройте актуальную форму.')
    if request.form.get('service_schema') != str(SCHEMA_VERSION):
        abort(409, description='Форма обновлена. Откройте её заново.')
    if request.form.get('service_confirm') != 'yes':
        abort(400, description='Подтвердите, что запрос не содержит секретных данных.')
    lines = []
    for key, label, limit, required in service['fields']:
        text = value('service_' + key, limit, required)
        if text:
            lines.append(f'{label}: {text}')
    needed = value('service_date', 10)
    if needed:
        try:
            day = date.fromisoformat(needed)
        except ValueError:
            abort(400, description='Укажите дату в календаре.')
        if needed != day.isoformat() or day < date.today():
            abort(400, description='Желаемая дата не может быть в прошлом.')
        lines.append('Желаемая дата: ' + day.strftime('%d.%m.%Y'))
    note = value('service_note', 1000)
    if note:
        lines.append('Дополнительно: ' + note)
    description = '\n\n'.join(lines)
    if len(description) > 10000:
        abort(400)
    return service['title'], description


def attach_snapshot(ticket, service):
    db.session.flush()
    db.session.add(ServiceRequest(ticket_id=ticket.id, code=service['code'], catalog_revision=service['revision'],
                                  schema_version=SCHEMA_VERSION, title=service['title']))
