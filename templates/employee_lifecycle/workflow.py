"""Finite checklist templates and read-only verification against protected subsystems."""

from flask import abort
from sqlalchemy import func, or_, select

from models import Device, LoginSession, StockMovement, UserRole
from templates.base.module_registry import is_module_enabled
from templates.employee_lifecycle.models import utcnow
from templates.roles.permissions import Permissions as P

KINDS = {'admission': 'Приём', 'transfer': 'Перевод', 'offboarding': 'Увольнение'}
STATES = {'active': 'В работе', 'completed': 'Завершён', 'cancelled': 'Отменён'}
# (label, verification). Manual confirmations record a numeric act/ticket reference, not credentials.
STEPS = {
    'source_assets': ('Вернуть / сверить оборудование исходной организации', 'assets_clear'),
    'external_revoke': ('Отозвать внешние доступы, ключи и VPN', 'manual'),
    'roles_clear': ('Снять прежние роли в IT Inventory', 'roles_clear'),
    'moved_org': ('Проверить организацию назначения в учётной записи', 'destination'),
    'assets_issued': ('Оформить выдачу оборудования или подтвердить, что новая выдача не требуется', 'issuance'),
    'access_review': ('Проверить утверждённые доступы и роли', 'manual'),
    'active_account': ('Проверить активность учётной записи', 'active'),
    'disabled_account': ('Проверить деактивацию учётной записи и отзыв сеансов', 'disabled'),
}
TEMPLATES = {
    'admission': ('assets_issued', 'access_review', 'active_account'),
    'transfer': ('source_assets', 'external_revoke', 'roles_clear', 'moved_org', 'assets_issued', 'access_review', 'active_account'),
    'offboarding': ('source_assets', 'external_revoke', 'roles_clear', 'disabled_account'),
}


def warehouse_permissions(rights):
    if not {P.warehouse_read.value, P.devices_read.value}.issubset(rights) or not (
            is_module_enabled('warehouse') and is_module_enabled('devices')):
        abort(403, description='Для проверки оборудования нужны просмотр склада и устройств.')

def source_assets(case, employee, rights):
    """The same source-organization evidence for verification and navigation."""
    warehouse_permissions(rights)
    # The latest warehouse event identifies the holder; legacy assigned_to
    # is also checked, including the employee's name on the original case.
    latest = select(func.max(StockMovement.id)).where(
        StockMovement.organization_id == case.organization_id, StockMovement.device_id.is_not(None),
    ).group_by(StockMovement.device_id)
    issued = select(StockMovement.device_id).where(
        StockMovement.id.in_(latest), StockMovement.employee_id == employee.id)
    return Device.query.filter(
        Device.organization_id == case.organization_id,
        or_(Device.id.in_(issued), Device.assigned_to.in_([case.employee_name, employee.display_name, employee.username])),
    )


def asset_clear(case, employee, rights):
    if source_assets(case, employee, rights).with_entities(Device.id).limit(1).first():
        abort(409, description='Осталось оборудование, закреплённое за сотрудником. Оформите возврат или исправьте учёт через склад.')


def verify(case, employee, code, rights, evidence_no, evidence_kind=None):
    verification = STEPS[code][1]
    if verification == 'issuance':
        if not evidence_no or evidence_kind not in ('act', 'warehouse'):
            abort(400, description='Выберите номер операции выдачи или номер акта об отсутствии новой выдачи.')
        if evidence_kind == 'warehouse':
            warehouse_permissions(rights)
            if evidence_no > 2147483647:
                abort(400, description='Некорректный номер складской операции.')
            expected = case.destination_org_id or case.organization_id
            movement = StockMovement.query.filter_by(id=evidence_no, employee_id=employee.id,
                organization_id=expected, action='issue').first()
            if not movement:
                abort(409, description='Операция выдачи не подтверждена для этого сотрудника и организации.')
            if movement.device_id is not None:
                latest = StockMovement.query.filter_by(device_id=movement.device_id).order_by(StockMovement.id.desc()).first()
                if not latest or latest.employee_id != employee.id or latest.organization_id != expected:
                    abort(409, description='Оборудование не числится за сотрудником.')
    elif verification == 'manual':
        if not evidence_no or evidence_kind != 'act':
            abort(400, description='Укажите номер акта или заявки, подтверждающей действие.')
    elif verification == 'assets_clear':
        asset_clear(case, employee, rights)
        if not evidence_no or evidence_kind != 'act':
            abort(400, description='Укажите номер акта сверки или возврата.')
    elif verification == 'roles_clear':
        if UserRole.query.filter_by(user_id=employee.id).first():
            abort(409, description='У сотрудника ещё назначены роли. Снимите их через защищённое редактирование пользователя.')
    elif verification == 'destination':
        if employee.organization_id != case.destination_org_id:
            abort(409, description='Организация в учётной записи ещё не изменена.')
    elif verification == 'active':
        expected = case.destination_org_id or case.organization_id
        if not employee.is_active or employee.organization_id != expected:
            abort(409, description='Учётная запись неактивна или находится в другой организации.')
    elif verification == 'disabled' and (employee.is_active or LoginSession.query.filter(
            LoginSession.user_id == employee.id, LoginSession.expires_at > utcnow()).first()):
        abort(409, description='Учётная запись ещё активна или имеются действующие сеансы.')


def verify_closure(case, employee, rights):
    # Re-check machine facts at closing, not only at earlier confirmation.
    if case.kind == 'offboarding':
        for code in ('source_assets', 'roles_clear', 'disabled_account'):
            step = next(s for s in case.steps if s.code == code)
            verify(case, employee, code, rights, step.evidence_no, step.evidence_kind)
    else:
        if case.kind == 'transfer':
            asset_clear(case, employee, rights)
        step = next(s for s in case.steps if s.code == 'assets_issued')
        verify(case, employee, step.code, rights, step.evidence_no, step.evidence_kind)
        verify(case, employee, 'active_account', rights, None)
