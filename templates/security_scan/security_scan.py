from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app
from templates.base.requirements import login_required, get_current_user, get_current_user_permissions, permissions_required
from templates.roles.permissions import Permissions
from templates.base.database_helper import db
from models import ScanTask, PortResult, Vulnerability, BruteForceResult, WhitelistNetwork
from datetime import datetime
import subprocess
import threading
import xml.etree.ElementTree as ET
from templates.network_scan.scope import allowed_target, organizations, scoped, selected_org, vault_choices, resolve_target
import ipaddress
from sqlalchemy import desc

bluprint_security_scan = Blueprint('security_scan', __name__, url_prefix='/security_scan')

# ========== УТИЛИТЫ ==========

def run_scan_task(app, task_id):
    """Фоновая задача сканирования с контекстом приложения"""
    with app.app_context():
        task = db.session.get(ScanTask, task_id)
        if not task:
            return
        try:
            task.status = 'running'
            db.session.commit()

            target = allowed_target(task.target, task.organization_id)
            if not target or task.scan_type != 'port' or task.profile not in PROFILES:
                raise ValueError('Недопустимая цель или профиль')
            task.raw_output = run_nmap(target, task.profile, task.id)
            parse_nmap_output(task.id, task.raw_output)
            task.raw_output = None
            task.status = 'completed'
            task.completed_at = datetime.utcnow()
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            task = db.session.get(ScanTask, task_id)
            if task:
                task.completed_at = datetime.utcnow()
                task.status = 'failed'
                task.error_message = str(e)
                db.session.commit()
        finally:
            db.session.remove()


def cancel_scan_task(task_id):
    """Terminate the nmap subprocess for a running task, if this process owns it."""
    process = active_port_scans.get(task_id)
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        return True
    return False


active_port_scans = {}

PROFILES = {'quick': '21,22,23,80,443,3389,8080', 'default': '1-1024,3389,8080'}


def run_nmap(target, profile, task_id=None):
    process = subprocess.Popen(['nmap', '-n', '-sT', '-p', PROFILES[profile], '-oX', '-', target],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if task_id is not None:
        active_port_scans[task_id] = process
    try:
        stdout, stderr = process.communicate(timeout=600)
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args, stdout, stderr)
        return stdout
    finally:
        if task_id is not None:
            active_port_scans.pop(task_id, None)


def parse_nmap_output(task_id, output):
    for host in ET.fromstring(output).findall('host'):
        address = host.find("address[@addrtype='ipv4']")
        if address is None:
            continue
        for port in host.findall('ports/port'):
            if port.find("state[@state='open']") is None:
                continue
            service = port.find('service')
            db.session.add(PortResult(task_id=task_id, ip=address.get('addr'),
                                      port=int(port.get('portid')), protocol=port.get('protocol'),
                                      service=service.get('name') if service is not None else None))

# ========== МАРШРУТЫ ==========

@bluprint_security_scan.route('/')
@login_required
@permissions_required([Permissions.security_scan_read, Permissions.security_scan_manage])
def index():
    return redirect(url_for('network_scan.network_scan', **request.args))


@bluprint_security_scan.route('/legacy')
@login_required
@permissions_required([Permissions.security_scan_read, Permissions.security_scan_manage])
def legacy_index():
    tasks = scoped(ScanTask).order_by(desc(ScanTask.started_at)).limit(20).all()
    orgs = organizations()
    organization_id = request.args.get('organization_id', type=int)
    if organization_id not in {org.id for org in orgs}:
        preferred = get_current_user().organization_id if get_current_user() else None
        organization_id = preferred if preferred in {org.id for org in orgs} else (orgs[0].id if orgs else None)
    networks = WhitelistNetwork.query.filter_by(organization_id=organization_id).order_by(WhitelistNetwork.network).all() if organization_id else []
    can_link = Permissions.security_scan_manage in get_current_user_permissions()
    return render_template('security_scan/index.html', tasks=tasks, orgs=orgs,
                           networks=networks, selected_organization_id=organization_id,
                           can_manage=can_link,
                           whitelist_networks=scoped(WhitelistNetwork).all())

@bluprint_security_scan.route('/start', methods=['POST'])
@login_required
@permissions_required([Permissions.security_scan_manage])
def start_scan():
    user = get_current_user()
    scan_type = request.form.get('scan_type')
    target = request.form.get('target')
    name = request.form.get('name', f'{scan_type} scan - {datetime.now()}')
    profile = request.form.get('profile', 'default')
    org_id = selected_org()
    if scan_type != 'port' or profile not in PROFILES:
        abort(400, 'Неизвестный профиль инвентаризации')
    if not target:
        flash('Укажите сеть для проверки портов', 'error')
        return redirect(url_for('security_scan.index', organization_id=org_id))
    target, network_added = resolve_target(
        target, org_id, user.username, allow_register=request.form.get('add_network') == 'yes',
        description=request.form.get('network_description', ''),
    )
    if not target:
        flash('Выберите сохранённую сеть либо подтвердите добавление частной IPv4-сети до 256 адресов.', 'error')
        return redirect(url_for('security_scan.index', organization_id=org_id))
    if network_added:
        db.session.flush()

    new_network_record = next((row for row in db.session.new if isinstance(row, WhitelistNetwork)
                               and row.organization_id == org_id and row.network == target), None)
    was_reactivated = any(isinstance(row, WhitelistNetwork) and row.organization_id == org_id
                          and row.network == target for row in db.session.dirty)
    task = ScanTask(
        name=(name or '').strip(),
        scan_type=scan_type,
        target=target,
        profile=profile,
        status='pending',
        user_id=user.id,
        organization_id=org_id
    )
    if not task.name or len(task.name) > 200:
        abort(400, 'Название задачи должно быть от 1 до 200 символов')
    db.session.add(task)
    db.session.commit()

    # Передаём app в фоновый поток только после фиксации задания и сети.
    app = current_app._get_current_object()
    thread = threading.Thread(target=run_scan_task, args=(app, task.id))
    thread.daemon = True
    thread.start()

    flash(('Сеть добавлена. ' if new_network_record else
           'Сеть повторно разрешена. ' if was_reactivated else '')
          + 'Проверка портов поставлена в очередь.', 'success')
    return redirect(url_for('security_scan.index', organization_id=org_id))

@bluprint_security_scan.route('/task/<int:task_id>')
@login_required
@permissions_required([Permissions.security_scan_read, Permissions.security_scan_manage])
def task_detail(task_id):
    task = scoped(ScanTask).filter_by(id=task_id).first_or_404()
    perms = get_current_user_permissions()
    return render_template('security_scan/task_detail.html', task=task, choices=vault_choices(task.organization_id),
                           can_link=Permissions.security_scan_manage in perms and Permissions.password_manager_read in perms)


@bluprint_security_scan.route('/task/<int:task_id>/credential', methods=['POST'])
@login_required
@permissions_required(Permissions.security_scan_manage)
@permissions_required(Permissions.password_manager_read)
def link_credential(task_id):
    task = scoped(ScanTask).filter_by(id=task_id).first_or_404()
    raw = request.form.get('password_entry_id')
    value = request.form.get('password_entry_id', type=int)
    if raw != '' and value not in vault_choices(task.organization_id):
        abort(404)
    task.password_entry_id = value
    db.session.commit()
    return redirect(url_for('security_scan.task_detail', task_id=task.id))

@bluprint_security_scan.route('/task/<int:task_id>/delete', methods=['POST'])
@login_required
@permissions_required([Permissions.security_scan_manage])
def delete_task(task_id):
    task = scoped(ScanTask).filter_by(id=task_id).first_or_404()

    if task.status in ('running', 'pending'):
        abort(409, 'Дождитесь завершения задачи')
    for model in (PortResult, Vulnerability, BruteForceResult):
        model.query.filter_by(task_id=task.id).delete()
    db.session.delete(task)
    db.session.commit()
    flash('Задача удалена', 'success')
    return redirect(url_for('security_scan.index'))

@bluprint_security_scan.route('/whitelist', methods=['GET', 'POST'])
@login_required
@permissions_required([Permissions.security_scan_whitelist])
def whitelist():
    if request.method == 'POST':
        network = request.form.get('network')
        description = request.form.get('description')
        if network:
            try:
                network = str(ipaddress.IPv4Network(network, strict=False))
                if not ipaddress.IPv4Network(network).is_private or ipaddress.IPv4Network(network).num_addresses > 256:
                    raise ValueError('Сеть должна быть частной IPv4-подсетью не больше /24')
                org_id = selected_org()
                existing = WhitelistNetwork.query.filter_by(organization_id=org_id, network=network).first()
                if existing and existing.is_active:
                    flash('Эта сеть уже добавлена для организации', 'info')
                    return redirect(url_for('security_scan.whitelist'))
                if existing:
                    existing.is_active = True
                    existing.description = description
                    db.session.commit()
                    flash('Сеть снова разрешена', 'success')
                    return redirect(url_for('security_scan.whitelist'))
                wl = WhitelistNetwork(organization_id=org_id, network=network, description=description)
                db.session.add(wl)
                db.session.commit()
                flash('Сеть добавлена в whitelist', 'success')
            except ValueError:
                flash('Неверный формат сети', 'error')
    whitelist = scoped(WhitelistNetwork).all()
    return render_template('security_scan/whitelist.html', whitelist=whitelist, orgs=organizations())

@bluprint_security_scan.route('/whitelist/<int:wl_id>/delete', methods=['POST'])
@login_required
@permissions_required([Permissions.security_scan_whitelist])
def delete_whitelist(wl_id):
    wl = scoped(WhitelistNetwork).filter_by(id=wl_id).first_or_404()
    db.session.delete(wl)
    db.session.commit()
    flash('Запись удалена', 'success')
    return redirect(url_for('security_scan.whitelist'))