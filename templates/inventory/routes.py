from collections import Counter
from datetime import datetime

from flask import (Blueprint, abort, flash, redirect, render_template, request, send_file,
                   session, url_for)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import Device, InventoryCheck, InventoryLine, Site, db
from templates.availability.profiles import profile_context
from templates.availability.routes import can_read as can_read_monitoring
from templates.availability.service import utcnow
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.devices.devices import equipment_context, search_devices
from templates.inventory.checks import RESULTS, lines_for, mark, result, site_devices, snapshot
from templates.inventory.qr import label_image, origin, scanned_device, tag
from templates.inventory.report import moscow, workbook
from templates.roles.permissions import Permissions as P
from templates.sites.scope import sites_for_records

inventory_bp = Blueprint('inventory', __name__, url_prefix='/inventory')


def qr_access():
    return (P.devices_read in get_current_user_permissions() and is_module_enabled('devices')
            and is_module_enabled('inventory'))


def can_check():
    rights = get_current_user_permissions()
    return P.inventory_read in rights and P.sites_read in rights and is_module_enabled('sites')


@inventory_bp.app_context_processor
def inventory_links():
    if request.blueprint not in ('devices', 'warehouse', 'sites', 'inventory') or not qr_access():
        return {}
    return {'qr_access': True, 'check_access': can_check()}


@inventory_bp.context_processor
def labels_context():
    return dict(tag=tag, moscow=moscow, results=RESULTS, manage=P.inventory_manage in get_current_user_permissions())


@inventory_bp.before_request
def require_access():
    if request.endpoint == 'inventory.device' and not get_current_user():
        session['inventory_device'] = request.view_args['device_id']
        return redirect(url_for('users.login'))
    if not qr_access():
        abort(403)


def scope(model):
    organizations, _ = selected_organization_scope()
    return model.query.filter(model.organization_id.in_([o.id for o in organizations]))


def require_checks(write=False):
    if not can_check() or (write and P.inventory_manage not in get_current_user_permissions()):
        abort(403)


def site_from_args():
    if not request.args.get('site_id'):
        return None
    if P.sites_read not in get_current_user_permissions() or not is_module_enabled('sites'):
        abort(403)
    return scope(Site).filter_by(id=request.args.get('site_id', type=int), archived=False).first_or_404()


def get_check(check_id, write=False):
    require_checks(write)
    query = scope(InventoryCheck).filter_by(id=check_id)
    if write:
        # A scan may have loaded this object before another worker closed it.
        query = query.populate_existing().with_for_update()
    check = query.first_or_404()
    if write and check.closed_at:
        abort(409, description='Инвентаризация уже завершена.')
    return check


@inventory_bp.get('/')
def index():
    sites, page, selected = [], None, None
    if can_check():
        selected = site_from_args()
        sites = scope(Site).filter_by(archived=False).options(joinedload(Site.organization)).order_by(Site.name).all()
        checks = scope(InventoryCheck)
        if selected:
            checks = checks.filter_by(site_id=selected.id)
        page = checks.options(joinedload(InventoryCheck.organization)).order_by(
            InventoryCheck.closed_at.is_(None).desc(), InventoryCheck.id.desc(),
        ).paginate(page=max(1, request.args.get('page', 1, type=int)), per_page=20, error_out=False)
    return render_template('inventory/index.html', sites=sites, page=page, selected=selected)


@inventory_bp.post('/lookup')
def lookup():
    try:
        device = scanned_device(scope(Device))
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('inventory.index'))
    return redirect(url_for('inventory.device', device_id=device.id))


@inventory_bp.get('/d/<int:device_id>')
def device(device_id):
    row = scope(Device).filter_by(id=device_id).first_or_404()
    return render_template('inventory/device.html', device=row, sites=sites_for_records('devices', [row]).get(row.id, []),
                           **(profile_context(row, utcnow()) if can_read_monitoring() else {}),
                           **equipment_context(row, card=True))


@inventory_bp.get('/d/<int:device_id>/<any(qr,code128):kind>.png')
def png(device_id, kind):
    row = scope(Device).filter_by(id=device_id).first_or_404()
    return send_file(label_image(row.id, kind), mimetype='image/png', download_name=f'{tag(row.id)}-{kind}.png')


def print_sheet(devices):
    kind = request.values.get('format', 'qr')
    if kind not in ('qr', 'code128'):
        abort(400)
    return render_template('inventory/print.html', devices=devices, origin=origin(), kind=kind)


@inventory_bp.get('/labels')
def labels():
    site = site_from_args()
    query = site_devices(site) if site else scope(Device)
    term = request.args.get('q', '').strip()[:100]
    if request.args.get('device_id'):
        device = query.filter_by(id=request.args.get('device_id', type=int)).first_or_404()
        return print_sheet([device])
    if term:
        query = search_devices(query, term)
    page = query.options(joinedload(Device.organization)).order_by(Device.name, Device.id).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=48, error_out=False)
    return render_template('inventory/labels.html', page=page, term=term, site=site, origin=origin())


@inventory_bp.post('/labels/print')
def print_labels():
    values = request.form.getlist('device_id')
    if not values:
        flash('Выберите устройства для печати.', 'warning')
        return redirect(url_for('inventory.labels'))
    if len(values) > 48 or any(not v.isascii() or not v.isdigit() or len(v) > 10 for v in values):
        abort(400)
    ids = {int(v) for v in values}
    devices = scope(Device).filter(Device.id.in_(ids)).order_by(Device.name, Device.id).all()
    if len(devices) != len(ids):
        abort(404)
    return print_sheet(devices)


@inventory_bp.post('/start')
def start():
    require_checks(write=True)
    site = scope(Site).filter_by(id=request.form.get('site_id', type=int), archived=False).with_for_update().first_or_404()
    check = InventoryCheck(organization_id=site.organization_id, site_id=site.id, site_name=site.name,
                           started_by=get_current_user().display_name)
    db.session.add(check)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        check = scope(InventoryCheck).filter_by(site_id=site.id, closed_at=None).first()
        if not check:
            raise
        flash('На объекте уже идёт проверка. Открыта текущая инвентаризация.', 'info')
    else:
        db.session.add_all([snapshot(check, device, True) for device in site_devices(site).all()])
        db.session.commit()
    return redirect(url_for('inventory.detail', check_id=check.id))


@inventory_bp.get('/checks/<int:check_id>')
def detail(check_id):
    check = get_check(check_id)
    lines = lines_for(check)
    states = {line.device_number: result(check, line) for line in lines}
    state = request.args.get('state')
    if state and state not in RESULTS:
        abort(400)
    rows = [line for line in lines if not state or states[line.device_number] == state]
    sites = []
    if not check.closed_at and P.inventory_manage in get_current_user_permissions():
        sites = Site.query.filter(Site.organization_id == check.organization_id, Site.id != check.site_id,
                                  Site.archived.is_(False)).order_by(Site.name).all()
    return render_template('inventory/detail.html', check=check, rows=rows, states=states, state=state,
                           counts=Counter(states.values()), planned=sum(line.expected for line in lines),
                           checked=sum(line.expected and bool(line.scanned_at) for line in lines),
                           sites=sites, actual=request.args.get('actual_site_id', check.site_id, type=int))


@inventory_bp.post('/checks/<int:check_id>/scan')
def scan(check_id):
    # Decode photos before acquiring the row lock shared with close and undo.
    require_checks(write=True)
    check = get_check(check_id)
    if check.closed_at:
        abort(409, description='Инвентаризация уже завершена.')
    actual_id = request.form.get('actual_site_id', type=int) if 'actual_site_id' in request.form else check.site_id
    if actual_id is None:
        abort(400)
    try:
        device = scanned_device(Device.query.filter_by(organization_id=check.organization_id))
        check = get_check(check_id, write=True)
        site = check.site
        if actual_id != check.site_id:
            site = Site.query.filter_by(id=actual_id, organization_id=check.organization_id, archived=False).first_or_404()
        line = mark(check, device, site, request.form.get('note', '').strip())
        message = f'{tag(device.id)} · {device.name} · {RESULTS[result(check, line)]}'
        db.session.commit()
        flash(message, 'success')
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'warning')
    return redirect(url_for('inventory.detail', check_id=check_id, actual_site_id=actual_id))


@inventory_bp.post('/checks/<int:check_id>/undo/<int:number>')
def undo(check_id, number):
    check = get_check(check_id, write=True)
    line = InventoryLine.query.filter_by(check_id=check.id, device_number=number).first_or_404()
    if not line.scanned_at or request.form.get('stamp') != line.scanned_at.isoformat():
        abort(409)
    if line.expected:
        line.actual_site_id = line.actual_site = line.scanned_at = line.scanned_by = line.note = None
    else:
        db.session.delete(line)
    db.session.commit()
    flash('Отметка снята.', 'success')
    return redirect(url_for('inventory.detail', check_id=check.id))


@inventory_bp.post('/checks/<int:check_id>/close')
def close(check_id):
    check = get_check(check_id, write=True)
    if request.form.get('confirm') != '1':
        abort(400)
    check.closed_at = datetime.utcnow()
    check.closed_by = get_current_user().display_name
    db.session.commit()
    flash('Проверка завершена. Отчёт сохранён.', 'success')
    return redirect(url_for('inventory.detail', check_id=check.id))


@inventory_bp.get('/checks/<int:check_id>/report.xlsx')
def export(check_id):
    check = get_check(check_id)
    return send_file(workbook(check, lines_for(check)), as_attachment=True,
                     download_name=f'inventory-{check.id}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
