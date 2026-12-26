from flask import abort, request

from models import SITE_LINKS, Device, Site, StockItem, StockMovement, db
from templates.base.requirements import get_current_user
from templates.warehouse.scope import can_issue, can_transfer, employees

STORED = 'На складе'
ISSUED = 'В использовании'
REPAIR = 'В ремонте'
RETIRED = 'Списано'
CATEGORIES = {'cartridge': 'Картридж', 'supply': 'Расходник'}
ACTIONS = {
    'receive': 'Приход на склад', 'register': 'Постановка на учёт', 'issue': 'Выдача сотруднику',
    'return': 'Возврат на склад', 'transfer': 'Перемещение', 'repair': 'Передача в ремонт',
    'restored': 'Возврат из ремонта', 'retire': 'Списание', 'minimum': 'Изменение минимума',
    'consume': 'Расход', 'create': 'Начальный остаток',
}
MAX_QUANTITY = 999999999
SITE_DEVICES = SITE_LINKS['devices']


def field(key, limit=200, required=False):
    value = request.form.get(key, '').strip()
    if required and not value:
        raise ValueError('Заполните обязательные поля.')
    if len(value) > limit or '\x00' in value:
        raise ValueError('Проверьте длину и формат введённого текста.')
    return value


def quantity(key, allow_zero=False):
    value = field(key, 9)
    if not value.isascii() or not value.isdigit() or (not allow_zero and int(value) == 0):
        raise ValueError('Укажите целое количество от 0.' if allow_zero else 'Количество должно быть целым и больше нуля.')
    return int(value)


def selected_employee(org_id):
    if not can_issue():
        abort(403)
    uid = request.form.get('employee_id', '')
    if not uid.isascii() or not uid.isdigit() or len(uid) > 10:
        raise ValueError('Выберите сотрудника.')
    return employees(org_id).filter_by(id=int(uid)).with_for_update().first_or_404()


def record(source, action, before, after, *, employee=None, old_site=None, new_site=None):
    user = get_current_user()
    note = field('note', 2000)
    if action in ('retire', 'repair') and not note:
        raise ValueError('Укажите причину ремонта или списания.')
    if action == 'retire' and request.form.get('confirm') != '1':
        raise ValueError('Подтвердите списание.')
    movement = StockMovement(
        organization_id=source.organization_id, action=action, actor_id=user.id, actor_name=user.display_name,
        before=before, after=after, note=note, old_site=old_site, new_site=new_site,
    )
    if isinstance(source, Device):
        movement.device = source
    else:
        movement.item = source
    if employee:
        movement.employee_id, movement.employee_name = employee.id, employee.display_name
    db.session.add(movement)
    return movement


def device_state(device):
    return ' · '.join(filter(None, (device.status, device.location, device.assigned_to)))


def receive_device(org_id, *, with_movement=False):
    device = Device(organization_id=org_id, name=field('name', required=True), type=field('type', 50, True),
                    serial_number=field('serial_number', 100) or None, model=field('model', 100),
                    location=field('location', required=True), status=STORED)
    db.session.add(device)
    movement = record(device, 'receive', None, device_state(device))
    return (device, movement) if with_movement else device


def device_sites(device):
    return Site.query.join(SITE_DEVICES).filter(
        SITE_DEVICES.c.resource_id == device.id, Site.organization_id == device.organization_id,
    ).order_by(Site.name).all()


def device_actions(device, tracked):
    if device.status == RETIRED:
        return []
    if not tracked:
        # Keep the existing assignment when bringing an in-use device under warehouse control.
        if device.status in (ISSUED, REPAIR) or device.assigned_to:
            return ['register']
        return ['receive']
    if device.status == REPAIR:
        return ['restored', 'retire']
    actions = ['return'] if device.status != STORED or device.assigned_to else []
    if not actions and can_issue():
        actions.append('issue')
    if can_transfer():
        actions.append('transfer')
    return actions + ['repair', 'retire']


def transfer(device, old_site):
    value = request.form.get('site_id', '')
    if not value.isascii() or not value.isdigit() or len(value) > 10:
        raise ValueError('Выберите объект назначения.')
    site = Site.query.filter_by(id=int(value), organization_id=device.organization_id,
                                archived=False).with_for_update().first_or_404()
    location = field('location') or site.name
    if site == old_site and device.location == location:
        raise ValueError('Выберите другой объект или укажите новое помещение.')
    if site != old_site:
        if old_site:
            db.session.execute(SITE_DEVICES.delete().where(
                SITE_DEVICES.c.site_id == old_site.id, SITE_DEVICES.c.resource_id == device.id))
        db.session.execute(SITE_DEVICES.insert().values(site_id=site.id, resource_id=device.id))
    device.location = location
    return site


def move_device(device, latest):
    action = field('action')
    if action not in device_actions(device, latest is not None):
        abort(409, description='Эта операция недоступна для текущего состояния устройства.')
    sites = device_sites(device)
    if len(sites) > 1:
        raise ValueError('Устройство связано с несколькими объектами. Оставьте одну привязку в паспортах.')
    old_site = new_site = sites[0] if sites else None
    before = device_state(device)
    employee = None
    if action == 'issue':
        employee = selected_employee(device.organization_id)
        device.assigned_to = employee.display_name
        device.status = ISSUED
    elif action == 'transfer':
        new_site = transfer(device, old_site)
    elif action != 'register':
        device.status = {'repair': REPAIR, 'retire': RETIRED}.get(action, STORED)
        device.assigned_to = None
    if action in ('receive', 'return', 'restored', 'issue', 'repair'):
        device.location = field('location') or device.location
    movement = record(device, action, before, device_state(device), employee=employee,
                      old_site=old_site.name if old_site else None, new_site=new_site.name if new_site else None)
    if action == 'transfer':
        # The latest movement identifies the current holder, even after a change of office.
        movement.employee_id, movement.employee_name = latest.employee_id, latest.employee_name


def create_stock_item(org_id, *, with_movement=False):
    category = field('category')
    if category not in CATEGORIES:
        abort(400)
    item = StockItem(organization_id=org_id, name=field('name', required=True), category=category,
                     unit=field('unit', 20, True), quantity=quantity('quantity', True), minimum=quantity('minimum', True))
    db.session.add(item)
    movement = record(item, 'create', None, f'{item.quantity} {item.unit} · минимум {item.minimum}')
    return (item, movement) if with_movement else item


def move_item(item):
    action = field('action')
    if action == 'minimum':
        old = item.minimum
        item.minimum = quantity('minimum', True)
        if old == item.minimum:
            raise ValueError('Минимальный остаток не изменился.')
        record(item, action, f'{old} {item.unit}', f'{item.minimum} {item.unit}')
        return
    if action not in ('receive', 'consume', 'issue', 'retire'):
        abort(400)
    employee = selected_employee(item.organization_id) if action == 'issue' else None
    return adjust_balance(item, action, quantity('quantity') * (1 if action == 'receive' else -1), employee)


def adjust_balance(item, action, delta, employee=None):
    if item.quantity + delta < 0:
        raise ValueError(f'На складе только {item.quantity} {item.unit}')
    if item.quantity + delta > MAX_QUANTITY:
        raise ValueError('Превышен допустимый остаток.')
    before = f'{item.quantity} {item.unit}'
    item.quantity += delta
    return record(item, action, before, f'{item.quantity} {item.unit} ({delta:+d})', employee=employee)
