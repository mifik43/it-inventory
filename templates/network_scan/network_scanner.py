import subprocess
import ipaddress
import platform
import socket
import threading
import time
import re
from datetime import datetime, timedelta
import json
from flask import abort
from templates.network_scan.scope import organizations, scoped, selected_org, allowed_target, resolve_target
from templates.network_scan.scope import vault_choices
from flask import (Blueprint, flash, redirect, render_template, request,
                   url_for, jsonify, current_app, session)

from templates.base.database_helper import db
from templates.base.requirements import permissions_required, get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions

from models import (NetworkScan, NetworkDevice, Organization, NetworkGraph,
                    NetworkGraphDevice, WhitelistNetwork, ScanTask)

from sqlalchemy import desc

bluprint_network_scan_routes = Blueprint("network_scan", __name__)

DEVICE_PASSWORD_FOLDER_NAME = 'Сетевое оборудование'

DEVICE_ROLES = ('router', 'switch', 'server', 'cloud',
                'computer', 'printer', 'firewall', 'other')


# ========== УТИЛИТЫ ПАРОЛЕЙ ==========

def graph_entries(graph):
    return graph.devices.join(NetworkDevice).join(NetworkScan).filter(NetworkScan.organization_id == graph.organization_id)


def graph_by_id(graph_id):
    return scoped(NetworkGraph).filter_by(id=graph_id).first_or_404()


def devices_query():
    return NetworkDevice.query.join(NetworkScan).filter(NetworkScan.organization_id.in_([o.id for o in organizations()]))


# ========== АВТООПРЕДЕЛЕНИЕ РОЛИ И РОУТЕРА ==========

def _detect_device_role(device):
    ip = device.ip_address or ''
    hostname = (device.hostname or '').lower()
    vendor = (device.vendor or '').lower()
    os_info = (device.os_info or '').lower()
    ports = []
    try:
        ports = json.loads(device.ports) if device.ports else []
    except Exception:
        ports = []

    # Явные признаки роутера
    if ip.endswith('.1') or ip.endswith('.254'):
        return 'router'
    if any(w in hostname for w in ('router', 'gateway', 'gw-', '-gw', 'mikrotik',
                                    'route', 'pfsense', 'edgeos')):
        return 'router'
    if any(w in vendor for w in ('mikrotik', 'ubiquiti', 'cisco', 'juniper',
                                  'fortinet', 'tp-link', 'd-link', 'asus')):
        if any(w in hostname for w in ('sw-', '-sw', 'switch')):
            return 'switch'
        if any(w in hostname for w in ('ap-', '-ap', 'wifi')):
            return 'router'

    # Firewall
    if any(w in hostname for w in ('fw', 'firewall')):
        return 'firewall'

    # Коммутатор
    if any(w in hostname for w in ('switch', 'sw-', '-sw')):
        return 'switch'

    # Сервер
    if any(w in hostname for w in ('server', 'srv', 'dc-', '-dc', 'nas',
                                    'db-', 'backup')):
        return 'server'

    # Принтер
    if any(w in hostname for w in ('print', 'printer', 'hp-', 'epson', 'canon',
                                    'kyocera', 'xerox')):
        return 'printer'

    # Рабочая станция
    if 'windows' in os_info or 'linux' in os_info or 'mac' in os_info:
        return 'computer'

    return 'other'


def _pick_router(devices):
    """Возвращает device, который больше всего похож на роутер."""
    # 1) по .1 / .254
    for d in devices:
        if d.ip_address and (d.ip_address.endswith('.1') or d.ip_address.endswith('.254')):
            return d
    # 2) по hostname/vendor
    for d in devices:
        if _detect_device_role(d) == 'router':
            return d
    # 3) самый первый
    return devices[0] if devices else None


# ========== СКАНЕР ==========

def validate_network_range(network_range):
    try:
        network = ipaddress.IPv4Network(network_range, strict=False)
        return network.num_addresses <= 256
    except Exception:
        return False


def get_port_service(port):
    port_services = {
        21: 'FTP', 22: 'SSH', 23: 'Telnet', 25: 'SMTP', 53: 'DNS',
        80: 'HTTP', 110: 'POP3', 143: 'IMAP', 443: 'HTTPS', 993: 'IMAPS',
        995: 'POP3S', 1433: 'MSSQL', 1521: 'Oracle', 3306: 'MySQL',
        3389: 'RDP', 5432: 'PostgreSQL', 5900: 'VNC', 8080: 'HTTP-Alt'
    }
    return port_services.get(port, 'Unknown')


class NetworkScanner:
    def __init__(self):
        self.is_scanning = False
        self.scan_progress = 0
        self.cancelled = False

    def ping_sweep(self, network_range, timeout=2):
        try:
            if '-' in network_range:
                return self._ping_range_format(network_range, timeout)
            if '/' in network_range:
                return self._ping_cidr_format(network_range, timeout)
            return self._ping_single_ip(network_range, timeout)
        except Exception as e:
            print(f"Error scanning {network_range}: {e}")
            return []

    def _ping_cidr_format(self, cidr_range, timeout=2):
        results = []
        network = ipaddress.ip_network(cidr_range, strict=False)
        hosts = list(network.hosts()) if network.prefixlen <= 30 else list(network)
        total = len(hosts) or 1
        scanned = [0]
        threads = []
        progress_lock = threading.Lock()

        def check_host(host):
            if not self.is_scanning:
                return
            ip = str(host)
            if self._ping_host(ip, timeout) and self.is_scanning:
                results.append(self._get_device_info(ip))
            with progress_lock:
                scanned[0] += 1
                self.scan_progress = min(100, scanned[0] / total * 100)

        for host in hosts:
            if not self.is_scanning:
                break
            thread = threading.Thread(target=check_host, args=(host,))
            threads.append(thread)
            thread.start()
            if len(threads) >= 50:
                for thread in threads:
                    thread.join()
                threads = []

        for thread in threads:
            thread.join()
        return results

    def _ping_single_ip(self, ip, timeout=2):
        if self._ping_host(ip, timeout):
            return [self._get_device_info(ip)]
        return []

    def _ping_host(self, ip, timeout=2):
        try:
            if platform.system().lower() == "windows":
                param = f"-n 2 -w {timeout * 1000}"
            else:
                param = f"-c 2 -W {timeout}"
            command = ["ping", *param.split(), str(ipaddress.IPv4Address(ip))]
            result = subprocess.run(command, capture_output=True, text=True,
                                     timeout=timeout + 1)
            return result.returncode == 0
        except Exception:
            return False

    def _get_device_info(self, ip):
        info = {
            'ip_address': ip, 'hostname': 'Unknown',
            'mac_address': 'Unknown', 'vendor': 'Unknown',
            'os_info': 'Unknown', 'response_time': 0, 'ports': []
        }
        if not self.is_scanning:
            return info
        try:
            info['hostname'] = socket.gethostbyaddr(ip)[0]
        except Exception:
            pass

        mac = self._get_mac_from_arp(ip)
        if mac:
            info['mac_address'] = mac
            info['vendor'] = self._get_vendor_from_mac(mac)

        try:
            if platform.system().lower() == "windows":
                result = subprocess.run(["ping", "-n", "1", "-w", "1000", ip],
                                         capture_output=True, text=True, timeout=2)
            else:
                result = subprocess.run(["ping", "-c", "1", "-W", "1", ip],
                                         capture_output=True, text=True, timeout=2)
            if result.returncode == 0:
                m = re.search(r'ttl=(\d+)', result.stdout, re.IGNORECASE)
                if m:
                    ttl = int(m.group(1))
                    info['os_info'] = ('Linux/Unix' if ttl <= 64
                                        else 'Windows' if ttl <= 128
                                        else 'Unknown')
        except Exception:
            pass

        start = time.time()
        if self._ping_host(ip, 1):
            info['response_time'] = round((time.time() - start) * 1000, 2)
        if self.is_scanning:
            info['ports'] = self._port_scan(ip, "21,22,23,80,443,3389,8080")
        return info

    def _get_mac_from_arp(self, ip):
        try:
            if platform.system().lower() == "windows":
                r = subprocess.run(["arp", "-a", ip], capture_output=True,
                                    text=True, timeout=5)
                for line in r.stdout.split('\n'):
                    if ip in line and ('dynamic' in line.lower() or 'static' in line.lower()):
                        parts = line.split()
                        if len(parts) >= 2:
                            return parts[1]
            else:
                r = subprocess.run(["ip", "neighbor", "show", ip],
                                    capture_output=True, text=True, timeout=5)
                for line in r.stdout.split('\n'):
                    if ip in line and 'REACHABLE' in line:
                        parts = line.split()
                        if len(parts) >= 5:
                            return parts[4]
        except Exception:
            pass
        return None

    def _get_vendor_from_mac(self, mac):
        vendors = {
            '00:50:56': 'VMware', '00:0C:29': 'VMware', '00:1C:42': 'Parallels',
            '00:16:3E': 'Xen', '00:15:5D': 'Microsoft Hyper-V', '00:1B:21': 'Cisco',
            '00:1E:68': 'Cisco', '00:24:81': 'Cisco', '00:26:0B': 'Cisco',
            '00:50:BA': 'D-Link', '00:1C:F0': 'Netgear', '00:26:F2': 'Netgear',
            '00:1E:2A': 'TP-Link', '00:1D:0F': 'TP-Link', '00:23:CD': 'TP-Link',
            '00:08:22': 'Samsung', '00:12:FB': 'Samsung', '00:1C:43': 'Samsung',
            '00:26:5C': 'Samsung', '00:E0:4C': 'Realtek', '00:13:D4': 'Realtek',
            '00:14:D1': 'Realtek', '00:17:31': 'ASUS', '00:1D:60': 'ASUS',
            '00:26:18': 'ASUS'
        }
        return vendors.get(mac.replace('-', ':').upper()[:8], 'Unknown')

    def _port_scan(self, ip, ports_str):
        open_ports = []
        for port in (int(p.strip()) for p in ports_str.split(',')):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.settimeout(0.5)
                    if sock.connect_ex((ip, port)) == 0:
                        open_ports.append(port)
            except Exception:
                pass
        return open_ports

    def arp_scan(self):
        devices = []
        try:
            if platform.system().lower() == "windows":
                r = subprocess.run(["arp", "-a"], capture_output=True, text=True,
                                    encoding='cp866', timeout=10)
                if r.returncode == 0:
                    for line in r.stdout.split('\n'):
                        if 'dynamic' in line.lower() or 'static' in line.lower():
                            parts = line.split()
                            if len(parts) >= 2 and self._is_valid_ip(parts[0]) \
                                    and self._is_valid_mac(parts[1]):
                                info = self._get_device_info(parts[0])
                                info['mac_address'] = parts[1]
                                info['vendor'] = self._get_vendor_from_mac(parts[1])
                                devices.append(info)
            else:
                try:
                    r = subprocess.run(["arp-scan", "--localnet", "--retry=3",
                                         "--timeout=1000"],
                                        capture_output=True, text=True, timeout=30)
                    if r.returncode == 0:
                        for line in r.stdout.split('\n'):
                            parts = line.split()
                            if len(parts) >= 2 and self._is_valid_ip(parts[0]):
                                info = self._get_device_info(parts[0])
                                info['mac_address'] = parts[1]
                                info['vendor'] = (' '.join(parts[2:])
                                                  if len(parts) > 2
                                                  else self._get_vendor_from_mac(parts[1]))
                                devices.append(info)
                except FileNotFoundError:
                    r = subprocess.run(["ip", "neighbor", "show"],
                                        capture_output=True, text=True, timeout=10)
                    if r.returncode == 0:
                        for line in r.stdout.split('\n'):
                            if 'REACHABLE' in line:
                                parts = line.split()
                                if len(parts) >= 5:
                                    info = self._get_device_info(parts[0])
                                    info['mac_address'] = parts[4]
                                    info['vendor'] = self._get_vendor_from_mac(parts[4])
                                    devices.append(info)
        except Exception as e:
            print(f"ARP scan error: {e}")
        return devices

    def _is_valid_ip(self, ip):
        try:
            ipaddress.ip_address(ip)
            return True
        except Exception:
            return False

    def _is_valid_mac(self, mac):
        import re
        return bool(re.match(r'^([0-9A-Fa-f]{2}[:-]){5}([0-9A-Fa-f]{2})$', mac))

    def get_local_network(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
            p = ip.split('.')
            return f"{p[0]}.{p[1]}.{p[2]}.0/24"
        except Exception:
            return "192.168.1.0/24"

    def start_scan(self, scan_type, target):
        self.is_scanning = True
        self.scan_progress = 0
        self.cancelled = False
        devices = []
        try:
            if scan_type == 'ping':
                devices = self.ping_sweep(target)
            elif scan_type == 'arp':
                devices = self.arp_scan()
            self.scan_progress = 100
        except Exception as e:
            print(f"Scan error: {e}")
        finally:
            self.cancelled = self.cancelled or not self.is_scanning
            self.is_scanning = False
        return devices


active_scans = {}
active_lock = threading.Lock()


def run_network_scan_background(app, scan_id, scan_type, target_range):
    with app.app_context():
        try:
            scan = db.session.get(NetworkScan, scan_id)
            if not scan or not allowed_target(target_range, scan.organization_id) or scan_type != 'ping':
                raise ValueError('Цель не разрешена')
            scanner = NetworkScanner()
            with active_lock:
                active_scans[scan_id] = scanner
            scan.status = 'running'
            db.session.commit()
            devices = scanner.start_scan(scan_type, target_range)
            if scan_id not in active_scans:
                return
            for device in devices:
                db.session.add(NetworkDevice(
                    scan_id=scan_id,
                    ip_address=device['ip_address'],
                    mac_address=device.get('mac_address', 'Unknown'),
                    hostname=device.get('hostname', 'Unknown'),
                    vendor=device.get('vendor', 'Unknown'),
                    os_info=device.get('os_info', 'Unknown'),
                    ports=json.dumps(device.get('ports', [])),
                    response_time=device.get('response_time', 0),
                    last_seen=datetime.utcnow(),
                ))
            scan = db.session.get(NetworkScan, scan_id)
            if scan and scanner.cancelled:
                scan.status = 'cancelled'
                scan.completed_at = datetime.utcnow()
                db.session.commit()
                return
            scan = db.session.get(NetworkScan, scan_id)
            scan.status = 'completed'
            scan.devices_found = len(devices)
            scan.completed_at = datetime.utcnow()
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            scan = db.session.get(NetworkScan, scan_id)
            if not scan:
                return
            scan.status = 'failed'
            scan.notes = str(e)
            db.session.commit()
        finally:
            with active_lock:
                active_scans.pop(scan_id, None)
            db.session.remove()


# ========== МАРШРУТЫ: СКАНИРОВАНИЕ ==========

@bluprint_network_scan_routes.route('/network_scan')
@permissions_required([Permissions.network_scan_manage, Permissions.network_scan_read,
                       Permissions.security_scan_manage, Permissions.security_scan_read])
def network_scan():
    scans = scoped(NetworkScan).order_by(desc(NetworkScan.created_at)).limit(50).all()
    orgs = organizations()
    organization_id = request.args.get('organization_id', type=int)
    if organization_id not in {org.id for org in orgs}:
        preferred_id = get_current_user().organization_id if get_current_user() else None
        organization_id = preferred_id if preferred_id in {org.id for org in orgs} else (orgs[0].id if orgs else None)
    networks = (WhitelistNetwork.query.filter_by(organization_id=organization_id)
                .order_by(WhitelistNetwork.network).all()) if organization_id else []
    scan_summary = {
        'devices': sum(scan.devices_found or 0 for scan in scans),
        'running': sum(scan.status == 'running' for scan in scans),
        'failed': sum(scan.status == 'failed' for scan in scans),
    }
    security_tasks = scoped(ScanTask).filter_by(organization_id=organization_id).order_by(desc(ScanTask.started_at)).limit(30).all() if organization_id else []
    permissions = get_current_user_permissions()
    return render_template('network_scan/network_scan.html', scans=scans,
                           organizations=orgs, selected_organization_id=organization_id,
                           networks=networks, scan_summary=scan_summary,
                           security_tasks=security_tasks,
                           can_manage=(Permissions.network_scan_manage in permissions
                                       or Permissions.security_scan_manage in permissions),
                           can_manage_network=Permissions.network_scan_manage in permissions,
                           can_manage_ports=Permissions.security_scan_manage in permissions)


@bluprint_network_scan_routes.route('/network_scan/start', methods=['POST'])
@permissions_required([Permissions.network_scan_manage, Permissions.security_scan_manage])
def start_network_scan():
    scan_type = request.form.get('scan_type')
    target_range = request.form.get('target_range')
    scan_name = request.form.get('scan_name',
                                  f'Scan {datetime.now().strftime("%Y-%m-%d %H:%M")}')
    scan_mode = request.form.get('scan_mode', 'devices')
    profile = request.form.get('profile', 'quick')
    organization_id = selected_org()
    if scan_mode not in ('devices', 'ports', 'both') or profile not in ('quick', 'default'):
        abort(400, 'Неизвестный режим сканирования')
    permissions = get_current_user_permissions()
    if scan_mode in ('devices', 'both') and Permissions.network_scan_manage not in permissions:
        if scan_mode == 'both' or Permissions.security_scan_manage not in permissions:
            abort(403)
        scan_mode = 'ports'
    if scan_mode in ('ports', 'both') and Permissions.security_scan_manage not in permissions:
        abort(403)
    if not target_range:
        flash('Укажите сеть для сканирования', 'error')
        return redirect(url_for('network_scan.network_scan', organization_id=organization_id))
    if scan_type not in (None, '', 'ping'):
        abort(400, 'Неизвестный тип сканирования')
    target_range, network_added = resolve_target(
        target_range, organization_id, get_current_user().username,
        allow_register=request.form.get('add_network') == 'yes',
        description=request.form.get('network_description', ''),
    )
    if not target_range:
        flash('Выберите зарегистрированную сеть либо подтвердите добавление внутренней IPv4-сети до 256 адресов.', 'error')
        return redirect(url_for('network_scan.network_scan', organization_id=organization_id))

    try:
        if network_added:
            db.session.flush()
        if not scan_name or len(scan_name) > 200:
            abort(400, 'Название сканирования должно быть от 1 до 200 символов')
        network_record = WhitelistNetwork.query.filter_by(
            organization_id=organization_id, network=target_range
        ).first()
        network_description = request.form.get('network_description', '').strip()[:200]
        if network_added and network_record and network_description:
            network_record.description = network_description
        scan = None
        task = None
        if scan_mode in ('devices', 'both'):
            scan = NetworkScan(name=scan_name, scan_type='ping', target_range=target_range,
                               status='pending', organization_id=organization_id)
            db.session.add(scan)
        if scan_mode in ('ports', 'both'):
            task = ScanTask(name=scan_name, scan_type='port', target=target_range,
                            profile=profile, status='pending', user_id=get_current_user().id,
                            organization_id=organization_id)
            db.session.add(task)
        db.session.commit()

        app = current_app._get_current_object()
        if scan:
            threading.Thread(target=run_network_scan_background,
                             args=(app, scan.id, 'ping', target_range), daemon=True).start()
        if task:
            from templates.security_scan.security_scan import run_scan_task
            threading.Thread(target=run_scan_task, args=(app, task.id), daemon=True).start()
        mode_label = {'devices': 'обнаружение устройств', 'ports': 'проверка портов',
                      'both': 'обнаружение устройств и проверка портов'}[scan_mode]
        flash(('Сеть добавлена. ' if network_added else '') + f'Запущено: {mode_label}.', 'success')
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('Network scan creation failed')
        flash('Не удалось создать сканирование. Проверьте журнал приложения.', 'error')

    return redirect(url_for('network_scan.network_scan', organization_id=organization_id))


@bluprint_network_scan_routes.route('/network_scan/delete_old', methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def delete_old_scans():
    days = request.form.get('days', 30, type=int)
    if not 1 <= days <= 36500:
        abort(400, 'Некорректный срок хранения')
    cutoff = datetime.utcnow() - timedelta(days=days)
    old_scans = scoped(NetworkScan).filter(
        NetworkScan.status.notin_(('running', 'pending')),
        NetworkScan.created_at < cutoff,
    ).all()
    if not old_scans:
        flash(f'Нет сканирований старше {days} дней', 'info')
        return redirect(url_for('network_scan.network_scan'))
    for scan in old_scans:
        device_ids = [device.id for device in NetworkDevice.query.filter_by(scan_id=scan.id).all()]
        if device_ids:
            NetworkGraphDevice.query.filter(NetworkGraphDevice.device_id.in_(device_ids)).delete(synchronize_session=False)
        NetworkDevice.query.filter_by(scan_id=scan.id).delete(synchronize_session=False)
        db.session.delete(scan)
    db.session.commit()
    flash(f'Удалено {len(old_scans)} сканирований', 'success')
    return redirect(url_for('network_scan.network_scan'))


@bluprint_network_scan_routes.route('/network_scan/<int:scan_id>')
@permissions_required([Permissions.network_scan_manage, Permissions.network_scan_read])
def network_scan_results(scan_id):
    scan = scoped(NetworkScan).filter_by(id=scan_id).first_or_404()
    devices = NetworkDevice.query.filter_by(scan_id=scan_id)\
        .order_by(NetworkDevice.ip_address).all()
    processed = []
    for d in devices:
        row = {c.name: getattr(d, c.name) for c in NetworkDevice.__table__.columns}
        if row.get('ports'):
            try: row['ports'] = json.loads(row['ports'])
            except Exception: row['ports'] = []
        processed.append(row)
    return render_template('network_scan/scan_results.html',
                            scan=scan, devices=processed)


@bluprint_network_scan_routes.route('/network_scan/progress')
@permissions_required([Permissions.network_scan_manage, Permissions.network_scan_read])
def network_scan_progress():
    network_ids = [s.id for s in scoped(NetworkScan).filter(NetworkScan.status.in_(('running', 'pending')))]
    port_ids = [t.id for t in scoped(ScanTask).filter(ScanTask.status.in_(('running', 'pending')))]
    if not network_ids and not port_ids:
        return jsonify(is_scanning=False, scan_id=None, progress=0)
    with active_lock:
        running = next(((i, active_scans[i]) for i in network_ids if i in active_scans), None)
        from templates.security_scan.security_scan import active_port_scans
        running_port = next((i for i in port_ids if i in active_port_scans), None)
        pending = next((i for i in network_ids if i not in active_scans), None)
        pending_port = next((i for i in port_ids if i not in active_port_scans), None)
        scan_id = running[0] if running else (running_port or pending or pending_port)
        return jsonify(is_scanning=bool(scan_id), scan_id=scan_id,
                       progress=running[1].scan_progress if running else (100 if running_port else 0))


@bluprint_network_scan_routes.route('/network_scan/stop', methods=['POST'])
@permissions_required([Permissions.network_scan_manage, Permissions.security_scan_manage])
def stop_network_scan():
    scan_id = request.form.get('scan_id', type=int)
    scan = scoped(NetworkScan).filter_by(id=scan_id).first()
    task = scoped(ScanTask).filter_by(id=scan_id).first()
    if not scan and not task:
        abort(404)
    with active_lock:
        if scan:
            if Permissions.network_scan_manage not in get_current_user_permissions():
                abort(403)
            if scan.id in active_scans:
                scanner = active_scans[scan.id]
                scanner.cancelled = True
                scanner.is_scanning = False
            elif scan.status == 'pending':
                scan.status = 'cancelled'
                scan.completed_at = datetime.utcnow()
                db.session.commit()
                flash('Ожидающее обнаружение устройств отменено', 'info')
                return redirect(url_for('network_scan.network_scan'))
            else:
                abort(409, 'Сканирование уже не выполняется')
        else:
            if Permissions.security_scan_manage not in get_current_user_permissions():
                abort(403)
            if task.status not in ('running', 'pending'):
                abort(409, 'Проверка портов уже завершена')
            from templates.security_scan.security_scan import cancel_scan_task
            running = cancel_scan_task(task.id)
            if not running:
                task.status = 'cancelled'
                task.completed_at = datetime.utcnow()
                db.session.commit()
            flash('Проверка портов остановлена', 'info')
            return redirect(url_for('network_scan.network_scan'))
    flash('Сканирование остановлено; завершение текущих проверок может занять несколько секунд', 'info')
    return redirect(url_for('network_scan.network_scan'))


@bluprint_network_scan_routes.route('/network_devices')
@permissions_required([Permissions.network_scan_manage, Permissions.network_scan_read])
def network_devices():
    rows = db.session.query(NetworkDevice, NetworkScan.name.label('scan_name'), Organization.name)\
        .join(NetworkScan, NetworkDevice.scan_id == NetworkScan.id).filter(NetworkScan.organization_id.in_([o.id for o in organizations()]))\
        .join(Organization, NetworkScan.organization_id == Organization.id).order_by(desc(NetworkDevice.last_seen)).all()
    processed, vendors = [], set()
    for dev, scan_name, org_name in rows:
        row = {c.name: getattr(dev, c.name) for c in NetworkDevice.__table__.columns}
        if row.get('ports'):
            try: row['ports'] = json.loads(row['ports'])
            except Exception: row['ports'] = []
        row['organization_name'] = org_name
        row['scan_name'] = scan_name
        processed.append(row)
        if dev.vendor != 'Unknown':
            vendors.add(dev.vendor)
    last = scoped(NetworkScan).order_by(desc(NetworkScan.created_at)).first()
    return render_template('network_scan/devices_list.html',
                            devices=processed,
                            vendors_count=len(vendors),
                            scans_count=scoped(NetworkScan).count(),
                            last_scan_date=(last.created_at.strftime('%Y-%m-%d')
                                             if last else 'Нет данных'))


@bluprint_network_scan_routes.route('/network_scan/delete/<int:scan_id>', methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def delete_network_scan(scan_id):
    scan = scoped(NetworkScan).filter_by(id=scan_id).first_or_404()
    if scan.status == 'running':
        abort(409, 'Дождитесь завершения сканирования')
    device_ids = [device.id for device in NetworkDevice.query.filter_by(scan_id=scan_id).all()]
    if device_ids:
        NetworkGraphDevice.query.filter(NetworkGraphDevice.device_id.in_(device_ids)).delete(synchronize_session=False)
    NetworkDevice.query.filter_by(scan_id=scan_id).delete()
    db.session.delete(scan)
    db.session.commit()
    flash('Сканирование удалено (пароли в менеджере сохранены)', 'success')
    return redirect(url_for('network_scan.network_scan'))


@bluprint_network_scan_routes.route('/network_scan/ping/<ip>')
@permissions_required(Permissions.network_scan_manage)
def ping_device(ip):
    try:
        ip = str(ipaddress.IPv4Address(ip))
    except ipaddress.AddressValueError:
        abort(404)
    if not any(allowed_target(ip, o.id) == ip for o in organizations()):
        abort(404)
    try:
        param = "-n 1 -w 2000" if platform.system().lower() == "windows" else "-c 1 -W 2"
        start = time.time()
        r = subprocess.run(["ping", *param.split(), ip], capture_output=True,
                            text=True, timeout=5)
        elapsed = round((time.time() - start) * 1000, 2)
        return jsonify({'success': r.returncode == 0, 'ip': ip,
                         'response_time': elapsed if r.returncode == 0 else 0,
                         'output': r.stdout,
                         'error': r.stderr if r.returncode != 0 else ''})
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'error': 'Timeout', 'ip': ip})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e), 'ip': ip})


@bluprint_network_scan_routes.route('/network_scan/device_info/<int:device_id>')
@permissions_required([Permissions.network_scan_manage, Permissions.network_scan_read])
def device_info(device_id):
    d = devices_query().filter(NetworkDevice.id == device_id).first_or_404()
    row = {c.name: getattr(d, c.name) for c in NetworkDevice.__table__.columns}
    if row.get('ports'):
        try: row['ports'] = json.loads(row['ports'])
        except Exception: row['ports'] = []
    row.update(scan_name=d.scan.name, organization_name=d.scan.organization.name)
    return jsonify({'success': True, 'device': row})


@bluprint_network_scan_routes.route('/network_scan/delete_device/<int:device_id>',
                                     methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def delete_device(device_id):
    d = devices_query().filter(NetworkDevice.id == device_id).first_or_404()
    db.session.delete(d)
    db.session.commit()
    return jsonify({'success': True})


# ========== МАРШРУТЫ: ГРАФЫ ==========

@bluprint_network_scan_routes.route('/network_graph')
@permissions_required([Permissions.network_scan_manage, Permissions.network_scan_read])
def graph_list():
    graphs = scoped(NetworkGraph).all()
    orgs = organizations()
    stats = {}
    for g in graphs:
        entries = graph_entries(g).all()
        choices = vault_choices(g.organization_id)
        stats[g.id] = {
            'total': len(entries),
            'with_credentials': sum(1 for e in entries if e.password_entry_id in choices),
            'hierarchy': sum(1 for e in entries if e.parent_device_id),
        }
    return render_template('network_scan/graph_list.html',
                            graphs=graphs, organizations=orgs,
                            graph_stats=stats)


@bluprint_network_scan_routes.route('/network_graph/create',
                                     methods=['GET', 'POST'])
@permissions_required(Permissions.network_scan_manage)
def create_graph():
    if request.method == 'POST':
        name = request.form.get('name')
        if not name:
            flash('Название обязательно', 'error')
            return redirect(url_for('network_scan.create_graph'))
        graph = NetworkGraph(
            name=name,
            organization_id=selected_org(),
            description=request.form.get('description'),
        )
        db.session.add(graph)
        db.session.commit()
        flash('Граф создан', 'success')
        return redirect(url_for('network_scan.graph_list'))
    return render_template('network_scan/create_graph.html',
                            organizations=organizations())


@bluprint_network_scan_routes.route('/network_graph/<int:graph_id>')
@permissions_required([Permissions.network_scan_manage, Permissions.network_scan_read])
def view_graph(graph_id):
    graph = graph_by_id(graph_id)
    entries = graph_entries(graph).all()
    choices = vault_choices(graph.organization_id)
    devices = [e.device for e in entries]
    scans = scoped(NetworkScan).filter_by(organization_id=graph.organization_id).order_by(desc(NetworkScan.created_at)).all()

    # словарь: entry.id -> device.id (для иерархии на фронте)
    entry_to_device = {e.id: e.device_id for e in entries}

    devices_json = []
    for entry in entries:
        device = entry.device
        parent_device_id = entry_to_device.get(entry.parent_device_id) if entry.parent_device_id else None
        devices_json.append({
            'id': device.id,
            'ip_address': device.ip_address,
            'hostname': device.hostname or 'Unknown',
            'vendor': device.vendor or 'Unknown',
            'os_info': device.os_info or 'Unknown',
            'mac_address': device.mac_address or 'Unknown',
            'response_time': device.response_time or 0,
            'ports': json.loads(device.ports) if device.ports else [],
            'comment': entry.comment or '',
            'login': '',
            'has_password': entry.password_entry_id in choices,
            'password_entry_id': entry.password_entry_id if entry.password_entry_id in choices else None,
            'parent_device_id': parent_device_id,
            'device_role': entry.device_role or 'other',
        })

    return render_template('network_scan/view_graph.html',
                            graph=graph, devices=devices, entries=entries, choices=choices,
                            devices_json=devices_json, scans=scans,
                            device_roles=DEVICE_ROLES)


@bluprint_network_scan_routes.route('/network_graph/<int:graph_id>/add_scan',
                                     methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def add_scan_to_graph(graph_id):
    scan_id = request.form.get('scan_id')
    if not scan_id:
        flash('Не выбрано сканирование', 'error')
        return redirect(url_for('network_scan.view_graph', graph_id=graph_id))
    scan = scoped(NetworkScan).filter_by(id=request.form.get("scan_id", type=int), organization_id=graph_by_id(graph_id).organization_id).first()
    if not scan:
        flash('Сканирование не найдено', 'error')
        return redirect(url_for('network_scan.view_graph', graph_id=graph_id))

    graph = graph_by_id(graph_id)
    devices = NetworkDevice.query.filter_by(scan_id=scan_id).all()
    if not devices:
        flash('В сканировании нет устройств', 'info')
        return redirect(url_for('network_scan.view_graph', graph_id=graph_id))

    # Проход 1: создаём/находим записи
    entries_by_device = {}
    for device in devices:
        entry = NetworkGraphDevice.query.filter_by(
            graph_id=graph_id, device_id=device.id
        ).first()
        if not entry:
            entry = NetworkGraphDevice(
                graph_id=graph_id,
                device_id=device.id,
                device_role=_detect_device_role(device),
            )
            db.session.add(entry)
            db.session.flush()
        entries_by_device[device.id] = entry

    # Проход 2: назначаем корень-роутер и подвешиваем к нему остальных
    router_device = _pick_router(devices)
    if router_device and router_device.id in entries_by_device:
        router_entry = entries_by_device[router_device.id]
        router_entry.device_role = 'router'
        router_entry.parent_device_id = None  # корень
        for device in devices:
            if device.id == router_device.id:
                continue
            e = entries_by_device.get(device.id)
            if e and not e.parent_device_id:
                e.parent_device_id = router_entry.id

    db.session.commit()
    flash(f'Добавлено устройств: {len(devices)}. '
          f'Роутер в графе: {router_device.ip_address if router_device else "—"}',
          'success')
    return redirect(url_for('network_scan.view_graph', graph_id=graph_id))


@bluprint_network_scan_routes.route(
    '/network_graph/<int:graph_id>/remove_device/<int:device_id>',
    methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def remove_device_from_graph(graph_id, device_id):
    entry = graph_entries(graph_by_id(graph_id)).filter(NetworkGraphDevice.device_id == device_id).first()
    if not entry:
        flash('Устройство не найдено в графе', 'error')
        return redirect(url_for('network_scan.view_graph', graph_id=graph_id))

    # перевешиваем детей на родителя удаляемого (чтобы не терять иерархию)
    for child in NetworkGraphDevice.query.filter_by(
            graph_id=graph_id, parent_device_id=entry.id).all():
        child.parent_device_id = entry.parent_device_id

    db.session.delete(entry)
    db.session.commit()
    flash('Устройство удалено из графа (пароль в менеджере сохранён)', 'success')
    return redirect(url_for('network_scan.view_graph', graph_id=graph_id))


@bluprint_network_scan_routes.route('/network_graph/<int:graph_id>/delete',
                                     methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def delete_graph(graph_id):
    graph = graph_by_id(graph_id)
    db.session.delete(graph)
    db.session.commit()
    flash('Граф удалён (пароли в менеджере сохранены)', 'success')
    return redirect(url_for('network_scan.graph_list'))


@bluprint_network_scan_routes.route('/network_graph/<int:graph_id>/data')
@permissions_required([Permissions.network_scan_manage, Permissions.network_scan_read])
def graph_data(graph_id):
    graph = graph_by_id(graph_id)
    choices = vault_choices(graph.organization_id)
    entries = graph_entries(graph).all()
    entry_to_device = {e.id: e.device_id for e in entries}

    nodes, edges = [], []

    role_styles = {
        'router':   {'color': '#0d6efd', 'shape': 'hexagon'},
        'switch':   {'color': '#198754', 'shape': 'box'},
        'server':   {'color': '#dc3545', 'shape': 'database'},
        'cloud':    {'color': '#6c757d', 'shape': 'cloud'},
        'computer': {'color': '#6f42c1', 'shape': 'dot'},
        'printer':  {'color': '#fd7e14', 'shape': 'triangle'},
        'firewall': {'color': '#d63384', 'shape': 'diamond'},
        'other':    {'color': '#20c997', 'shape': 'dot'},
    }

    for entry in entries:
        device = entry.device
        role = entry.device_role or 'other'
        style = role_styles.get(role, role_styles['other'])
        label = device.hostname if device.hostname != 'Unknown' else device.ip_address

        title_parts = [
            f"IP: {device.ip_address}",
            f"Роль: {role}",
            f"Vendor: {device.vendor or 'Unknown'}",
            f"OS: {device.os_info or 'Unknown'}",
        ]

        parent_device_id = (entry_to_device.get(entry.parent_device_id)
                            if entry.parent_device_id else None)

        nodes.append({
            'id': device.id,
            'label': label,
            'title': '<br>'.join(title_parts),
            'shape': style['shape'],
            'color': style['color'],
            'size': 22 if role == 'router' else 14,
            'role': role,
            'parent_device_id': parent_device_id,
            'login': '',
            'has_password': entry.password_entry_id in choices,
            'password_entry_id': entry.password_entry_id if entry.password_entry_id in choices else None,
            'comment': entry.comment or '',
        })

        if parent_device_id:
            edges.append({
                'from': parent_device_id,
                'to': device.id,
                'title': 'Иерархия',
                'arrows': 'to',
                'color': {'color': '#333'},
                'width': 2,
                'smooth': {'type': 'cubicBezier'},
            })

    return jsonify({'nodes': nodes, 'edges': edges})


@bluprint_network_scan_routes.route(
    '/network_graph/<int:graph_id>/device/<int:device_id>/comment',
    methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def update_device_comment(graph_id, device_id):
    entry = graph_entries(graph_by_id(graph_id)).filter(NetworkGraphDevice.device_id == device_id).first()
    if not entry:
        return jsonify({'error': 'Устройство не найдено'}), 404
    entry.comment = (request.get_json() or {}).get('comment', '')
    db.session.commit()
    return jsonify({'success': True, 'comment': entry.comment})


@bluprint_network_scan_routes.route(
    '/network_graph/<int:graph_id>/device/<int:device_id>/credentials',
    methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def update_device_credentials(graph_id, device_id):
    graph = graph_by_id(graph_id)
    entry = graph_entries(graph).filter(NetworkGraphDevice.device_id == device_id).first_or_404()
    if Permissions.password_manager_read not in get_current_user_permissions():
        abort(403)
    data = request.get_json()
    if not isinstance(data, dict) or set(data) != {'password_entry_id'}:
        abort(400)
    value = data['password_entry_id']
    if value is not None and (type(value) is not int or value not in vault_choices(graph.organization_id)):
        abort(404)
    entry.password_entry_id = value
    entry.password_encrypted = None
    entry.login = ''
    db.session.commit()
    return jsonify(success=True)


@bluprint_network_scan_routes.route(
    '/network_graph/<int:graph_id>/device/<int:device_id>/hierarchy',
    methods=['POST'])
@permissions_required(Permissions.network_scan_manage)
def update_device_hierarchy(graph_id, device_id):
    entry = graph_entries(graph_by_id(graph_id)).filter(NetworkGraphDevice.device_id == device_id).first()
    if not entry:
        return jsonify({'error': 'Устройство не найдено'}), 404

    data = request.get_json() or {}
    parent_device_id = data.get('parent_device_id')
    role = data.get('device_role')

    if role is not None:
        if role not in DEVICE_ROLES:
            return jsonify({'error': 'Неизвестная роль'}), 400
        entry.device_role = role

    if parent_device_id is None:
        entry.parent_device_id = None
    else:
        try:
            parent_device_id = int(parent_device_id)
        except (TypeError, ValueError):
            return jsonify({'error': 'Некорректный parent_device_id'}), 400

        parent_entry = NetworkGraphDevice.query.filter_by(
            graph_id=graph_id, device_id=parent_device_id).first()
        if not parent_entry:
            return jsonify({'error': 'Родитель не найден в графе'}), 400

        # защита от циклов
        current = parent_entry
        seen = set()
        while current:
            if current.id == entry.id:
                return jsonify({'error': 'Цикл иерархии'}), 400
            if current.id in seen:
                break
            seen.add(current.id)
            current = current.parent if current.parent_device_id else None

        entry.parent_device_id = parent_entry.id

    db.session.commit()
    return jsonify({
        'success': True,
        'device_role': entry.device_role,
        'parent_device_id': (NetworkGraphDevice.query.get(entry.parent_device_id).device_id
                              if entry.parent_device_id else None),
    })


# ========== КОНТЕКСТНЫЙ ПРОЦЕССОР ==========

@bluprint_network_scan_routes.context_processor
def utility_processor():
    return dict(get_port_service=get_port_service)