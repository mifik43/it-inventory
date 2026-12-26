from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app
from templates.base.requirements import login_required, get_current_user, get_current_user_permissions, permissions_required
from templates.roles.permissions import Permissions
from templates.base.database_helper import db
from models import ScanTask, PortResult, Vulnerability, BruteForceResult, WhitelistNetwork
from datetime import datetime
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from templates.network_scan.scope import (allowed_target, organizations, scoped, selected_org, vault_choices,
                                          resolve_target, authorize_target, private_scan_network,
                                          usable_networks, can_register_network)
from sqlalchemy import desc

bluprint_security_scan = Blueprint('security_scan', __name__, url_prefix='/security_scan')

# ========== УТИЛИТЫ ==========

class ScanCancelled(Exception):
    pass


active_port_scans = {}
port_scan_lock = threading.Lock()
PROFILES = {'quick': '21,22,23,80,443,3389,8080', 'default': '1-1024,3389,8080'}


def _change_task_status(task_id, from_status, **values):
    return ScanTask.query.filter(
        ScanTask.id == task_id, ScanTask.status.in_(from_status)
    ).update(values, synchronize_session=False)


def _task_cancelled(task_id):
    # Scalar query sees the committed status even when a different web worker
    # handled cancellation. Release the read-only transaction before waiting.
    status = db.session.query(ScanTask.status).filter_by(id=task_id).scalar()
    db.session.rollback()
    return status != 'running'


def run_scan_task(app, task_id):
    """Claim the queued task once, and never overwrite a committed cancellation."""
    with app.app_context():
        try:
            if not _change_task_status(task_id, ('pending',), status='running'):
                db.session.rollback()
                return
            db.session.commit()
            task = db.session.get(ScanTask, task_id)
            target = allowed_target(task.target, task.organization_id)
            if not target or task.scan_type != 'port' or task.profile not in PROFILES:
                raise ValueError('Недопустимая цель или профиль')
            profile = task.profile
            db.session.rollback()
            output = run_nmap(target, profile, task_id, cancelled=lambda: _task_cancelled(task_id))
            if not _change_task_status(task_id, ('running',), status='completed',
                                       completed_at=datetime.utcnow(), raw_output=None):
                db.session.rollback()
                return
            parse_nmap_output(task_id, output)
            db.session.commit()
        except ScanCancelled:
            db.session.rollback()
            _change_task_status(task_id, ('running',), status='cancelled', completed_at=datetime.utcnow())
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            # Error details from process exceptions can contain output; do not
            # retain it. Cancelled or already completed tasks stay terminal.
            message = 'Превышено время проверки портов' if isinstance(e, subprocess.TimeoutExpired) else 'Не удалось выполнить проверку портов'
            _change_task_status(task_id, ('running',), status='failed',
                                completed_at=datetime.utcnow(), error_message=message)
            db.session.commit()
        finally:
            db.session.remove()


def cancel_scan_task(task_id):
    """Record cancellation atomically; the worker owns draining/reaping nmap."""
    with port_scan_lock:
        if not _change_task_status(task_id, ('running', 'pending'), status='cancelled',
                                   completed_at=datetime.utcnow()):
            db.session.rollback()
            return False
        db.session.commit()
        process = active_port_scans.get(task_id)
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
    return True


def _stop_and_reap(process):
    """Always reap the child, escalating to kill after a bounded grace period."""
    try:
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait()
    finally:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def run_nmap(target, profile, task_id=None, *, cancelled=None):
    if cancelled and cancelled():
        raise ScanCancelled()
    with port_scan_lock:
        process = subprocess.Popen(['nmap', '-n', '-sT', '-p', PROFILES[profile], '-oX', '-', target],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if task_id is not None:
            active_port_scans[task_id] = process
    deadline = time.monotonic() + 600
    try:
        while True:
            if cancelled and cancelled():
                raise ScanCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, 600)
            try:
                stdout, stderr = process.communicate(timeout=min(remaining, 1) if cancelled else remaining)
                break
            except subprocess.TimeoutExpired:
                if cancelled is None:
                    raise
                # communicate may be retried after TimeoutExpired. Recheck
                # cancellation and the total deadline, not a fresh 600s limit.
        if cancelled and cancelled():
            raise ScanCancelled()
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args, stdout, stderr)
        return stdout
    finally:
        try:
            _stop_and_reap(process)
        finally:
            if task_id is not None:
                with port_scan_lock:
                    if active_port_scans.get(task_id) is process:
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
    networks = usable_networks(organization_id) if organization_id else []
    can_link = Permissions.security_scan_manage in get_current_user_permissions()
    return render_template('security_scan/index.html', tasks=tasks, orgs=orgs,
                           networks=networks, selected_organization_id=organization_id,
                           can_manage=can_link, can_register=can_register_network(),
                           valid_network_ids={row.id for row in scoped(WhitelistNetwork) if private_scan_network(row.network)},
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
        flash('Укажите разрешённую частную IPv4-сеть (до 256 адресов). Для добавления сети нужны отдельные права.', 'error')
        return redirect(url_for('security_scan.index', organization_id=org_id))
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

    flash(('Сеть разрешена. ' if network_added else '') + 'Проверка портов поставлена в очередь.', 'success')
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
        org_id = selected_org()
        network = request.form.get('network', '')
        if not private_scan_network(network):
            flash('Укажите частный IPv4-адрес или адрес сети RFC1918 с маской /24–/32 без битов узла.', 'error')
            return redirect(url_for('security_scan.whitelist'))
        authorize_target(network, org_id, get_current_user().username, request.form.get('description', ''))
        db.session.commit()
        flash('Сеть разрешена', 'success')
        return redirect(url_for('security_scan.whitelist'))
    whitelist = scoped(WhitelistNetwork).all()
    return render_template('security_scan/whitelist.html', whitelist=whitelist, orgs=organizations(),
                           valid_network_ids={row.id for row in whitelist if private_scan_network(row.network)})

@bluprint_security_scan.route('/whitelist/<int:wl_id>/delete', methods=['POST'])
@login_required
@permissions_required([Permissions.security_scan_whitelist])
def delete_whitelist(wl_id):
    wl = scoped(WhitelistNetwork).filter_by(id=wl_id).first_or_404()
    db.session.delete(wl)
    db.session.commit()
    flash('Запись удалена', 'success')
    return redirect(url_for('security_scan.whitelist'))