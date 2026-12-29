import hmac
from ipaddress import ip_network

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import IpReservation, IpSubnet, Organization, db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user_permissions
from templates.ipam.addresses import LABELS, address_map, address_page, parse_ip, special
from templates.roles.permissions import Permissions as P

ipam_bp = Blueprint('ipam', __name__, url_prefix='/ipam')


def manage():
    return {P.devices_manage, P.ipam_manage}.issubset(get_current_user_permissions())


def agents():
    return P.monitoring_read in get_current_user_permissions() and is_module_enabled('monitoring')


@ipam_bp.app_context_processor
def ipam_links():
    if request.endpoint in ('inventory.device', 'availability.detail', 'devices.devices'):
        return {'ipam_access': {P.devices_read, P.ipam_read}.issubset(get_current_user_permissions()) and is_module_enabled('ipam')}
    return {}


@ipam_bp.before_request
def authorize():
    if not is_module_enabled('devices') or not is_module_enabled('ipam'):
        abort(404)
    if not {P.devices_read, P.ipam_read}.issubset(get_current_user_permissions()):
        abort(403)
    if request.method == 'POST':
        if not manage():
            abort(403)
        token = request.form.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(400)


def scoped():
    orgs, _ = selected_organization_scope()
    return orgs, IpSubnet.query.filter(IpSubnet.organization_id.in_([o.id for o in orgs]))


def field(key, limit):
    value = request.form.get(key, '').strip()
    if not value or len(value) > limit or not value.isprintable():
        raise ValueError('Проверьте длину и формат полей.')
    return value


def configure(subnet, net):
    subnet.name = field('name', 120)
    vlan = request.form.get('vlan', '').strip()
    if vlan and (not vlan.isascii() or not vlan.isdigit() or len(vlan) > 4 or not 1 <= int(vlan) <= 4094):
        raise ValueError('Номер VLAN должен быть от 1 до 4094.')
    subnet.vlan = int(vlan) if vlan else None
    raw = request.form.get('gateway', '').strip()
    gateway = parse_ip(raw) if raw else None
    if gateway is not None and (gateway not in net or gateway in special(net)):
        raise ValueError('Шлюз должен быть доступным адресом этой подсети.')
    if gateway is not None and subnet.id and IpReservation.query.filter_by(
            subnet_id=subnet.id, address=str(gateway)).first():
        raise ValueError('Сначала снимите резерв с адреса шлюза.')
    subnet.gateway = str(gateway) if gateway is not None else None


@ipam_bp.route('/', methods=['GET', 'POST'])
def index():
    orgs, query = scoped()
    if request.method == 'POST':
        oid = request.form.get('organization_id', type=int)
        if oid not in {o.id for o in orgs}:
            abort(403)
        try:
            cidr = field('cidr', 50)
            try:
                if '/' not in cidr or '%' in cidr:
                    raise ValueError
                net = ip_network(cidr, strict=True)
            except ValueError:
                raise ValueError('Укажите адрес сети с префиксом, например 192.168.10.0/24.') from None
            # Serialize overlap checks for simultaneous additions in this organization.
            Organization.query.filter_by(id=oid).with_for_update().first_or_404()
            if any(net.overlaps(ip_network(row.cidr)) for row in query.filter_by(organization_id=oid)):
                raise ValueError('Подсеть пересекается с существующей сетью этой организации.')
            subnet = IpSubnet(organization_id=oid, cidr=str(net))
            configure(subnet, net)
            db.session.add(subnet)
            db.session.commit()
            return redirect(url_for('ipam.detail', subnet_id=subnet.id))
        except (ValueError, IntegrityError) as exc:
            db.session.rollback()
            flash(str(exc) if isinstance(exc, ValueError) else 'Подсеть уже существует.', 'error')
    term = request.args.get('q', '').strip()[:100]
    address = None
    rows = query.options(joinedload(IpSubnet.organization)).order_by(IpSubnet.name, IpSubnet.id).all()
    if term:
        try:
            address = parse_ip(term)
        except ValueError:
            address = None
        rows = [s for s in rows if (address is not None and address in ip_network(s.cidr)) or
                (address is None and term.casefold() in f'{s.name} {s.cidr} {s.vlan or ""} {s.organization.name}'.casefold())]
    return render_template('ipam/index.html', rows=rows, orgs=orgs, term=term, address=address, manage=manage(),
                           csrf=browser_csrf_token()), 400 if request.method == 'POST' else 200


@ipam_bp.get('/<int:subnet_id>')
def detail(subnet_id):
    subnet = scoped()[1].filter_by(id=subnet_id).first_or_404()
    view = request.args.get('view', 'all')
    if view not in LABELS:
        abort(400)
    use_agents = agents()
    net, rows = address_map(subnet, use_agents)
    raw = request.args.get('ip', '').strip()
    try:
        target = parse_ip(raw) if raw else None
        if target is not None and target not in net:
            raise ValueError
    except ValueError:
        flash('Укажите IP из выбранной подсети.', 'error')
        return redirect(url_for('ipam.detail', subnet_id=subnet_id))
    return render_template('ipam/detail.html', subnet=subnet, labels=LABELS, view=view, raw=raw,
                           manage=manage(), agents=use_agents, csrf=browser_csrf_token(),
                           **address_page(net, rows, view, request.args.get('page', 1, type=int), target))


@ipam_bp.post('/<int:subnet_id>')
def change(subnet_id):
    subnet = scoped()[1].filter_by(id=subnet_id).with_for_update().first_or_404()
    action = request.form.get('action')
    try:
        if action == 'edit':
            configure(subnet, ip_network(subnet.cidr))
        elif action == 'reserve':
            ip = parse_ip(request.form.get('address', ''))
            net, rows = address_map(subnet, agents())
            if ip not in net or ip in rows:
                abort(409, description='Адрес недоступен. Обновите список.')
            db.session.add(IpReservation(subnet_id=subnet.id, address=str(ip), purpose=field('purpose', 200)))
        elif action == 'release':
            reservation = IpReservation.query.filter_by(subnet_id=subnet.id,
                id=request.form.get('reservation_id', type=int)).first_or_404()
            db.session.delete(reservation)
        elif action == 'delete':
            from templates.cmdb.protection import source_in_use
            if source_in_use('network', [subnet.id]):
                abort(409, description='Подсеть связана с CMDB. Сначала удалите связи и элемент карты.')
            if IpReservation.query.filter_by(subnet_id=subnet.id).first():
                abort(409, description='Сначала снимите резервы.')
            if request.form.get('confirm') != subnet.cidr:
                raise ValueError('Для удаления введите точный префикс сети.')
            db.session.delete(subnet)
            db.session.commit()
            return redirect(url_for('ipam.index'))
        else:
            abort(400)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'error')
    except IntegrityError:
        db.session.rollback()
        abort(409)
    else:
        flash('Изменения сохранены.', 'success')
    return redirect(url_for('ipam.detail', subnet_id=subnet_id,
                            ip=request.form.get('address') if action == 'reserve' else None))
