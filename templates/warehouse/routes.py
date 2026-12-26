from datetime import timedelta

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import PrinterEvent, Device, Site, StockItem, StockMovement, User, db
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions, permissions_required
from templates.devices.devices import search_devices
from templates.expenses.receipts import for_source, links_for_movements
from templates.roles.permissions import Permissions as P
from templates.warehouse.operations import (
    ACTIONS, CATEGORIES, ISSUED, REPAIR, RETIRED, STORED, create_stock_item, device_actions,
    device_sites, move_device, move_item, receive_device, adjust_balance, field, quantity,
)
from templates.warehouse.scope import (
    LOW, allowed, can_issue, can_move_devices, can_view_devices, employees, org_ids, stock_items, tracked_devices,
    tracked_ids, tracked_in_state,
)

warehouse_bp = Blueprint('warehouse', __name__, url_prefix='/warehouse')
DEVICE_STATES = (STORED, ISSUED, REPAIR, RETIRED)


@warehouse_bp.before_request
def require_access():
    if P.warehouse_read not in get_current_user_permissions():
        abort(403)


@warehouse_bp.app_context_processor
def warehouse_links():
    if not allowed('warehouse', P.warehouse_read):
        return {}
    return {'warehouse_access': True}


@warehouse_bp.context_processor
def labels():
    return dict(printer_actions=PRINTER_ACTIONS, is_printer=is_printer, actions=ACTIONS, categories=CATEGORIES, show_devices=can_view_devices(),
                show_sites=allowed('sites', P.sites_read), manage_devices=can_move_devices(),
                manage=P.warehouse_manage in get_current_user_permissions(),
                moscow=lambda t: (t + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M'))


def paginate(query):
    number = request.args.get('page', 1, type=int)
    return query.paginate(page=max(1, min(number, 1000000)), per_page=25, error_out=False)


def devices():
    if not can_view_devices():
        abort(403)
    return Device.query.filter(Device.organization_id.in_(org_ids()))


@warehouse_bp.get('/')
def index():
    tab = request.args.get('tab', 'devices' if can_view_devices() else 'items')
    term = request.args.get('q', '').strip()[:100]
    status = request.args.get('status', '')
    tracked = set()
    holder = None
    if tab == 'devices':
        query = devices()
        if request.args.get('employee_id'):
            if not can_issue():
                abort(403)
            holder = User.query.filter(User.organization_id.in_(org_ids()),
                                       User.id == request.args.get('employee_id', type=int)).first_or_404()
            latest = select(func.max(StockMovement.id)).where(
                StockMovement.device_id.is_not(None), StockMovement.organization_id == holder.organization_id,
            ).group_by(StockMovement.device_id)
            assigned = select(StockMovement.device_id).where(
                StockMovement.id.in_(latest), StockMovement.employee_id == holder.id,
            )
            query = query.filter(Device.id.in_(assigned))
        if term:
            query = search_devices(query, term)
        if status == 'untracked':
            query = query.filter(Device.id.not_in(tracked_devices()))
        elif status in DEVICE_STATES:
            query = query.filter(tracked_in_state(status))
        page = paginate(query.options(joinedload(Device.organization)).order_by(Device.name, Device.id))
        tracked = tracked_ids(page.items)
    elif tab in ('items', 'low'):
        query = stock_items()
        if tab == 'low':
            query = query.filter(LOW)
        if term:
            query = query.filter(StockItem.name.ilike(f'%{term}%'))
        if status in CATEGORIES:
            query = query.filter_by(category=status)
        page = paginate(query.options(joinedload(StockItem.organization)).order_by(LOW.desc(), StockItem.name, StockItem.id))
    else:
        abort(400)
    return render_template('warehouse/index.html', tab=tab, page=page, statuses=DEVICE_STATES,
                           low_stock_count=stock_items().filter(LOW).count(),
                           term=term, status=status, tracked=tracked, holder=holder)


def create_record(kind, factory, endpoint, key):
    orgs, _ = selected_organization_scope()
    if request.method == 'POST':
        org_id = request.form.get('organization_id')
        if org_id not in {str(org.id) for org in orgs}:
            abort(403)
        try:
            record = factory(int(org_id))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('Проверьте уникальность серийного номера или названия расходника.', 'error')
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'error')
        else:
            flash('Позиция добавлена на склад.', 'success')
            return redirect(url_for(endpoint, **{key: record.id}))
    return render_template('warehouse/create.html', kind=kind, orgs=orgs)


@warehouse_bp.route('/receive', methods=['GET', 'POST'])
def receive():
    if not can_move_devices():
        abort(403)
    return create_record('device', receive_device, 'warehouse.device', 'device_id')


@warehouse_bp.route('/items/new', methods=['GET', 'POST'])
@permissions_required(P.warehouse_manage)
def create_item():
    return create_record('item', create_stock_item, 'warehouse.item', 'item_id')


def entries():
    query = StockMovement.query.filter(StockMovement.organization_id.in_(org_ids()))
    if not can_view_devices():
        query = query.filter(StockMovement.device_id.is_(None))
    return query.options(joinedload(StockMovement.printer_event)).order_by(StockMovement.id.desc())


@warehouse_bp.get('/history')
def history():
    query = entries()
    term = request.args.get('q', '').strip()[:100]
    action = request.args.get('action', '')
    if action in ACTIONS:
        query = query.filter_by(action=action)
    if term:
        pattern = f'%{term}%'
        query = query.filter(or_(StockMovement.item.has(StockItem.name.ilike(pattern)),
                                 StockMovement.device.has(or_(Device.name.ilike(pattern), Device.serial_number.ilike(pattern))),
                                 StockMovement.employee_name.ilike(pattern), StockMovement.actor_name.ilike(pattern)))
    page = paginate(query.options(joinedload(StockMovement.item), joinedload(StockMovement.device),
                                  joinedload(StockMovement.organization)))
    return render_template('warehouse/history.html', page=page, term=term, action=action,
                           receipt_links=links_for_movements(page.items))


def card(query, kind, history_query):
    post = request.method == 'POST'
    is_device = kind == 'device'
    manageable = can_move_devices() if is_device else P.warehouse_manage in get_current_user_permissions()
    if post and not manageable:
        abort(403)
    # Lock the source before reading its last movement. A stale form must not apply twice.
    source = (query.with_for_update() if post else query).first_or_404()
    latest = history_query.first()
    version = str(latest.id if latest else 0)
    status_code = 200
    if post:
        if request.form.get('version') != version:
            abort(409, description='Запись уже изменилась. Обновите карточку и проверьте историю.')
        try:
            if is_device:
                move_device(source, latest)
            else:
                move_item(source)
            db.session.commit()
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'error')
            status_code = 400
        else:
            flash('Операция записана в журнал.', 'success')
            return redirect(request.path)
    sites, choices, people, destinations = [], [], [], []
    if is_device and allowed('sites', P.sites_read):
        sites = device_sites(source)
    if manageable:
        if is_device:
            choices = device_actions(source, latest is not None)
        else:
            choices = ['receive', 'consume', 'retire', 'minimum']
            if can_issue():
                choices.insert(1, 'issue')
    action = (request.form if post else request.args).get('action')
    if action not in choices:
        action = choices[0] if choices else None
    if action == 'issue':
        people = employees(source.organization_id).all()
    if action == 'transfer':
        destinations = Site.query.filter_by(organization_id=source.organization_id, archived=False).order_by(Site.name).all()
    holder_id = None
    if is_device and latest and latest.employee_id and can_issue():
        holder_id = db.session.scalar(select(User.id).filter_by(
            id=latest.employee_id, organization_id=source.organization_id))
    page = paginate(history_query)
    return render_template('warehouse/card.html', kind=kind, source=source, version=version, holder_id=holder_id,
                           sites=sites, choices=choices, action=action, people=people, destinations=destinations,
                           page=page, purchase_origins=for_source(source), receipt_links=links_for_movements(page.items)), status_code


@warehouse_bp.route('/devices/<int:device_id>', methods=['GET', 'POST'])
def device(device_id):
    return card(devices().filter_by(id=device_id), 'device', entries().filter_by(device_id=device_id))


@warehouse_bp.route('/items/<int:item_id>', methods=['GET', 'POST'])
def item(item_id):
    return card(stock_items().filter_by(id=item_id), 'item', entries().filter_by(item_id=item_id))


PRINTER_ACTIONS = {'install': 'Установка картриджа', 'refill': 'Заправка', 'supply': 'Расход материалов'}
PRINTER_TYPES = ('принтер', 'мфу', 'printer', 'mfp')


def is_printer(device):
    return device.type.strip().lower().startswith(PRINTER_TYPES)


@warehouse_bp.get('/printers')
def printers():
    term = request.args.get('q', '').strip()[:100]
    # SQLite lower() only handles ASCII. Include the spellings used by the device form.
    kinds = (*PRINTER_TYPES, 'Принтер', 'ПРИНТЕР', 'МФУ')
    query = devices().filter(or_(*(func.trim(Device.type).ilike(kind + '%') for kind in kinds)))
    if term:
        query = search_devices(query, term)
    page = paginate(query.options(joinedload(Device.organization)).order_by(Device.name, Device.id))
    ids = [row.id for row in page.items]
    latest = select(func.max(PrinterEvent.id)).where(
        PrinterEvent.device_id.in_(ids)).group_by(PrinterEvent.device_id)
    events = {e.device_id: e for e in PrinterEvent.query.filter(PrinterEvent.id.in_(latest))}
    return render_template('warehouse/printers.html', page=page, events=events, term=term)


def service_printer(device, last_meter):
    action = field('action')
    if action not in PRINTER_ACTIONS:
        abort(400)
    meter = quantity('meter', True) if field('meter') else None
    if meter is not None and last_meter is not None and meter < last_meter:
        raise ValueError('Показание счётчика меньше предыдущего.')
    cartridge = field('cartridge', required=action == 'refill')
    movement = None
    if action != 'refill' or field('item_id'):
        item = StockItem.query.filter_by(
            id=quantity('item_id'), organization_id=device.organization_id,
            category='cartridge' if action == 'install' else 'supply').with_for_update().first_or_404()
        amount = 1 if action == 'install' else quantity('quantity')
        movement = adjust_balance(item, 'consume', -amount)
    db.session.add(PrinterEvent(device_id=device.id, movement=movement, action=action,
                                cartridge=cartridge, meter=meter, note=field('note', 2000),
                                actor_name=get_current_user().display_name))


@warehouse_bp.route('/printers/<int:device_id>', methods=['GET', 'POST'])
def printer(device_id):
    post = request.method == 'POST'
    if post and not can_move_devices():
        abort(403)
    query = devices().filter_by(id=device_id)
    device = (query.with_for_update() if post else query).first_or_404()
    if not is_printer(device):
        abort(404)
    history_query = PrinterEvent.query.filter_by(device_id=device.id).order_by(PrinterEvent.id.desc())
    latest = history_query.first()
    version = latest.id if latest else 0
    reading = history_query.filter(PrinterEvent.meter.isnot(None)).first()
    last_meter = reading.meter if reading else None
    if post:
        if device.status == RETIRED or request.form.get('version') != str(version):
            abort(409, description='Обновите карточку и проверьте состояние принтера.')
        try:
            service_printer(device, last_meter)
            db.session.commit()
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'error')
        else:
            flash('Обслуживание записано.', 'success')
            return redirect(request.path)
    items = []
    if can_move_devices() and device.status != RETIRED:
        items = StockItem.query.filter_by(organization_id=device.organization_id).order_by(StockItem.name).all()
    page = paginate(history_query.options(joinedload(PrinterEvent.movement).joinedload(StockMovement.item)))
    return render_template('warehouse/printer.html', device=device, version=version, page=page,
                           items=items, retired=device.status == RETIRED, last_meter=last_meter), 400 if post else 200
