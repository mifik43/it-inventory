from flask import render_template, request, redirect, url_for, flash, Blueprint, session, abort
from sqlalchemy import or_

from templates.base.database_helper import db
from templates.base.requirements import permissions_required, get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions
from templates.base.organization_utils import ALL_ORGANIZATIONS, get_user_visible_organizations, filter_by_organization
from templates.password_manager.access import visible_entries
from models import Device, DeviceEquipment, Organization, PasswordEntry, PasswordFolder
from logger import logger

bluprint_devices_routes = Blueprint("devices", __name__)

def organizations_for_user():
    return sorted((o for o in get_user_visible_organizations(get_current_user()) if isinstance(o, Organization)), key=lambda o: o.name)


def scoped_devices():
    predicate = Device.organization_id.in_([o.id for o in organizations_for_user()])
    if Permissions.organizations_manage_all in get_current_user_permissions():
        predicate = predicate | Device.organization_id.is_(None)
    return Device.query.filter(predicate)


def selected_devices():
    org = session.get('current_org_id', get_current_user().organization_id)
    query = scoped_devices()
    return query if org == ALL_ORGANIZATIONS else filter_by_organization(query, Device, org)


def require_org(value, organizations):
    if str(value) not in {str(o.id) for o in organizations}:
        abort(400, description='Выберите доступную организацию')
    return int(value)


@bluprint_devices_routes.route('/devices')
@permissions_required([Permissions.devices_read])
def devices():
    search_query = request.args.get('q', '').strip()[:100]
    status_filter = request.args.get('status', '').strip()[:50]
    type_filter = request.args.get('type', '').strip()[:50]
    query = selected_devices()
    if search_query:
        pattern = f'%{search_query}%'
        query = query.filter(or_(
            Device.name.ilike(pattern), Device.model.ilike(pattern),
            Device.serial_number.ilike(pattern), Device.assigned_to.ilike(pattern),
            Device.ip_address.ilike(pattern), Device.location.ilike(pattern),
            Device.type.ilike(pattern),
        ))
    if status_filter:
        query = query.filter(Device.status == status_filter)
    if type_filter:
        query = query.filter(Device.type == type_filter)

    page_number = request.args.get('page', 1, type=int)
    pagination = query.order_by(Device.name, Device.id).paginate(
        page=max(page_number or 1, 1), per_page=25, error_out=False,
    )
    perms = get_current_user_permissions()
    return render_template(
        'devices/devices.html', devices=pagination.items, pagination=pagination,
        search_query=search_query, status_filter=status_filter, type_filter=type_filter,
        statuses=[row[0] for row in selected_devices().with_entities(Device.status).distinct().order_by(Device.status).all() if row[0]],
        device_types=[row[0] for row in selected_devices().with_entities(Device.type).distinct().order_by(Device.type).all() if row[0]],
        can_manage=Permissions.devices_manage in perms,
    )

@bluprint_devices_routes.route('/add_device', methods=['GET', 'POST'])
@permissions_required([Permissions.devices_manage])
def add_device():
    user = get_current_user()
    current_org_id = session.get('current_org_id', user.organization_id)
    organizations = organizations_for_user()

    if request.method == 'POST':
        name = request.form['name']
        model = request.form.get('model', '')
        device_type = request.form['type']
        serial_number = request.form.get('serial_number', '').strip() or None
        mac_address = request.form.get('mac_address', '')
        ip_address = request.form.get('ip_address', '')
        location = request.form['location']
        status = request.form['status']
        assigned_to = request.form.get('assigned_to', '')
        specifications = request.form.get('specifications', '')

        # Определяем организацию
        org_id = require_org(request.form.get('organization_id', current_org_id), organizations)

        try:
            device = Device(
                name=name,
                model=model,
                type=device_type,
                serial_number=serial_number,
                mac_address=mac_address,
                ip_address=ip_address,
                location=location,
                status=status,
                assigned_to=assigned_to,
                specifications=specifications,
                organization_id=org_id
            )
            db.session.add(device)
            db.session.commit()
            flash('Устройство успешно добавлено!', 'success')
            logger.info(f"Устройство добавлено: {device.name}, организация_id={org_id}")
            return redirect(url_for('devices.devices'))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка при добавлении устройства: {str(e)}', 'error')
            logger.error(f"Ошибка добавления устройства: {str(e)}")

    return render_template('devices/add_device.html', organizations=organizations, current_org_id=current_org_id)

@bluprint_devices_routes.route('/edit_device/<int:device_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.devices_manage])
def edit_device(device_id):
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    organizations = organizations_for_user()

    if request.method == 'POST':
        org_id = require_org(request.form.get('organization_id', device.organization_id), organizations)
        if org_id != device.organization_id and device.equipment:
            abort(409, description='Перед переносом устройства удалите привязанное оборудование.')
        device.name = request.form['name']
        device.model = request.form.get('model', '')
        device.type = request.form['type']
        device.serial_number = request.form.get('serial_number', '').strip() or None
        device.mac_address = request.form.get('mac_address', '')
        device.ip_address = request.form.get('ip_address', '')
        device.location = request.form['location']
        device.status = request.form['status']
        device.assigned_to = request.form.get('assigned_to', '')
        device.specifications = request.form.get('specifications', '')

        
        device.organization_id = org_id

        try:
            db.session.commit()
            flash('Устройство успешно обновлено!', 'success')
            logger.info(f"Устройство обновлено: id={device.id}, name={device.name}")
            return redirect(url_for('devices.devices'))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка при обновлении устройства: {str(e)}', 'error')
            logger.error(f"Ошибка обновления устройства id={device.id}: {str(e)}")

    return render_template('devices/edit_device.html', device=device, organizations=organizations)

@bluprint_devices_routes.post('/delete_device/<int:device_id>')
@permissions_required([Permissions.devices_manage])
def delete_device(device_id):
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    try:
        db.session.delete(device)
        db.session.commit()
        flash('Устройство успешно удалено!', 'success')
        logger.info(f"Устройство удалено: id={device.id}, name={device.name}")
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка при удалении устройства: {str(e)}', 'error')
        logger.error(f"Ошибка удаления устройства id={device.id}: {str(e)}")
    return redirect(url_for('devices.devices'))

@bluprint_devices_routes.route('/search')
@permissions_required([Permissions.devices_read])
def search():
    return redirect(url_for('devices.devices', **request.args), code=302)

def equipment_entries(device):
    return visible_entries(get_current_user()).filter(PasswordFolder.organization_id == device.organization_id)


@bluprint_devices_routes.get('/devices/<int:device_id>/equipment')
@permissions_required([Permissions.devices_read, Permissions.devices_manage])
def equipment(device_id):
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    perms = get_current_user_permissions()
    entries = []
    if device.organization_id and Permissions.password_manager_read in perms:
        entries = equipment_entries(device).with_entities(PasswordEntry.id, PasswordEntry.name, PasswordEntry.username).order_by(PasswordEntry.name).all()
    return render_template('devices/equipment.html', device=device, entries=entries,
                           by_id={e.id: e for e in entries}, manage=Permissions.devices_manage in perms)


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment')
@permissions_required([Permissions.devices_manage])
def add_equipment(device_id):
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    kind, name, address = (request.form.get(k, '').strip() for k in ('kind', 'name', 'address'))
    if not device.organization_id or not 0 < len(kind) <= 80 or not 0 < len(name) <= 200 or len(address) > 255:
        abort(400)
    entry_id = request.form.get('entry_id')
    if entry_id:
        if Permissions.password_manager_read not in get_current_user_permissions():
            abort(403)
        if not entry_id.isascii() or not entry_id.isdigit() or len(entry_id) > 10:
            abort(400)
        entry_id = equipment_entries(device).filter(PasswordEntry.id == int(entry_id)).first_or_404().id
    db.session.add(DeviceEquipment(device=device, kind=kind, name=name, address=address, entry_id=entry_id or None))
    db.session.commit()
    return redirect(url_for('devices.equipment', device_id=device.id))


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment/<int:item_id>/delete')
@permissions_required([Permissions.devices_manage])
def remove_equipment(device_id, item_id):
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    item = DeviceEquipment.query.filter_by(device_id=device.id, id=item_id).first_or_404()
    db.session.delete(item)
    db.session.commit()
    return redirect(url_for('devices.equipment', device_id=device.id))
