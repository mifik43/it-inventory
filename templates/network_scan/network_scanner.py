import subprocess
import ipaddress
import platform
import socket
import threading
import time
from datetime import datetime, timedelta
import json
import base64
import hashlib

from flask import (Blueprint, flash, redirect, render_template, request,
                   url_for, jsonify, current_app, session)

from templates.base.database_helper import db
from templates.base.requirements import permissions_required, get_current_user
from templates.roles.permissions import Permissions

from models import (NetworkScan, NetworkDevice, Organization, NetworkGraph,
                    NetworkGraphDevice, PasswordFolder, PasswordEntry,
                    PasswordHistory)

from sqlalchemy import desc

# --- Шифрование (для fallback, если PasswordEntry недоступен по какой-то причине)
try:
    from templates.password_manager.crypto import (
        encrypt_password as _encrypt_password_pm,
        decrypt_password as _decrypt_password_pm,
    )
    HAS_PM_CRYPTO = True
except Exception:
    HAS_PM_CRYPTO = False

try:
    from cryptography.fernet import Fernet
    HAS_FERNET = True
except ImportError:
    HAS_FERNET = False


bluprint_network_scan_routes = Blueprint("network_scan", __name__)

DEVICE_PASSWORD_FOLDER_NAME = 'Сетевое оборудование'

DEVICE_ROLES = ('router', 'switch', 'server', 'cloud',
                'computer', 'printer', 'firewall', 'other')


# ========== УТИЛИТЫ ПАРОЛЕЙ ==========

def _current_user_id(default=1):
    try:
        u = get_current_user()
        return getattr(u, 'id', default)
    except Exception:
        return default


def _fernet():
    if not HAS_FERNET:
        raise RuntimeError("Установите cryptography: pip install cryptography")
    key = hashlib.sha256(current_app.config['SECRET_KEY'].encode('utf-8')).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _fallback_encrypt(pw: str) -> str:
    return _fernet().encrypt(pw.encode('utf-8')).decode('utf-8')


def _fallback_decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode('utf-8')).decode('utf-8')


def _get_or_create_device_folder(organization_id=None):
    """Папка паролей для устройств. Одна на организацию (или общая)."""
    q = PasswordFolder.query.filter_by(name=DEVICE_PASSWORD_FOLDER_NAME)
    if organization_id:
        q = q.filter_by(organization_id=organization_id)
    else:
        q = q.filter(PasswordFolder.organization_id.is_(None))

    folder = q.first()
    if folder:
        return folder

    folder = PasswordFolder(
        name=DEVICE_PASSWORD_FOLDER_NAME,
        organization_id=organization_id,
    )
    db.session.add(folder)
    db.session.flush()
    return folder


def _entry_name_for_device(device):
    if device.hostname and device.hostname != 'Unknown':
        return f"{device.hostname} ({device.ip_address})"
    return device.ip_address


def _save_device_credentials(entry, graph, login, password, user_id=None):
    """
    Сохраняет логин/пароль узла графа в менеджер паролей.
    Пустой пароль = «не менять существующий».
    """
    entry.login = (login or '').strip()

    # если нет ни пароля, ни готовой записи — нечего создавать
    if not password and not entry.password_entry_id:
        return

    folder = _get_or_create_device_folder(graph.organization_id)
    device = entry.device
    entry_name = _entry_name_for_device(device)

    # --- обновление существующей записи ---
    if entry.password_entry_id:
        pentry = PasswordEntry.query.get(entry.password_entry_id)
        if pentry:
            if login:
                pentry.username = login
            pentry.name = entry_name
            pentry.url = f"http://{device.ip_address}"

            if password:
                old = pentry.password_encrypted
                new = _encrypt_password_pm(password) if HAS_PM_CRYPTO else _fallback_encrypt(password)
                if old != new:
                    db.session.add(PasswordHistory(
                        entry_id=pentry.id,
                        old_password_encrypted=old,
                        changed_by=user_id or 1,
                    ))
                    pentry.password_encrypted = new
            db.session.flush()
            return

    # --- создание новой записи ---
    if not password:
        return

    encrypted = _encrypt_password_pm(password) if HAS_PM_CRYPTO else _fallback_encrypt(password)

    # уже есть запись с тем же именем в папке?
    existing = PasswordEntry.query.filter_by(
        folder_id=folder.id, name=entry_name
    ).first()

    if existing:
        entry.password_entry_id = existing.id
        existing.username = login or existing.username
        old = existing.password_encrypted
        if old != encrypted:
            db.session.add(PasswordHistory(
                entry_id=existing.id,
                old_password_encrypted=old,
                changed_by=user_id or 1,
            ))
            existing.password_encrypted = encrypted
    else:
        pentry = PasswordEntry(
            folder_id=folder.id,
            name=entry_name,
            username=login,
            url=f"http://{device.ip_address}",
            password_encrypted=encrypted,
            tags=f'network,scanner,{device.vendor or ""}'.strip(','),
            importance='medium',
            comment=(f'Сетевое устройство\n'
                     f'IP: {device.ip_address}\n'
                     f'MAC: {device.mac_address}\n'
                     f'Vendor: {device.vendor}\n'
                     f'OS: {device.os_info}'),
            created_by=user_id or 1,
        )
        db.session.add(pentry)
        db.session.flush()
        entry.password_entry_id = pentry.id


def _load_device_password(entry):
    if not entry.password_entry_id:
        return None
    pentry = PasswordEntry.query.get(entry.password_entry_id)
    if not pentry:
        return None
    try:
        if HAS_PM_CRYPTO:
            return _decrypt_password_pm(pentry.password_encrypted)
        if HAS_FERNET and entry.password_encrypted:
            return _fallback_decrypt(entry.password_encrypted)
    except Exception:
        return None
    return None


def _delete_device_credentials(entry, delete_from_pm=False):
    """Обнуляет связь. По умолчанию запись в менеджере паролей НЕ трогаем."""
    if delete_from_pm and entry.password_entry_id:
        pentry = PasswordEntry.query.get(entry.password_entry_id)
        if pentry:
            db.session.delete(pentry)
    entry.password_entry_id = None
    entry.password_encrypted = None
    entry.login = ''


def _has_credentials(entry):
    return bool(entry.password_entry_id or entry.password_encrypted)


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
        if '/' in network_range:
            ipaddress.ip_network(network_range, strict=False)
            return True
        if '-' in network_range:
            base_ip, end = network_range.split('-')
            ipaddress.ip_address(base_ip)
            return 1 <= int(end) <= 255
        ipaddress.ip_address(network_range)
        return True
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
        hosts = list(network.hosts())
        total = len(hosts) or 1
        scanned = 0
        threads = []

        def check_host(host):
            nonlocal scanned
            ip = str(host)
            if self._ping_host(ip, timeout):
                results.append(self._get_device_info(ip))
            scanned += 1
            self.scan_progress = (scanned / total) * 100

        for host in hosts:
            if not self.is_scanning:
                break
            t = threading.Thread(target=check_host, args=(host,))
            threads.append(t)
            t.start()
            if len(threads) >= 50:
                for t in threads: t.join()
                threads = []

        for t in threads: t.join()
        return results

    def _ping_range_format(self, range_str, timeout=2):
        results = []
        base_ip, range_part = range_str.split('-')
        ip_parts = base_ip.split('.')
        if len(ip_parts) != 4:
            raise ValueError("Invalid IP format")
        start_ip = int(ip_parts[3])
        end_ip = int(range_part)
        if start_ip > end_ip:
            start_ip, end_ip = end_ip, start_ip
        total = end_ip - start_ip + 1
        scanned = 0
        threads = []

        def check_ip(i):
            nonlocal scanned
            ip = f"{ip_parts[0]}.{ip_parts[1]}.{ip_parts[2]}.{i}"
            if self._ping_host(ip, timeout):
                results.append(self._get_device_info(ip))
            scanned += 1
            self.scan_progress = (scanned / total) * 100 if total else 0

        for i in range(start_ip, end_ip + 1):
            if not self.is_scanning:
                break
            t = threading.Thread(target=check_ip, args=(i,))
            threads.append(t)
            t.start()
            if len(threads) >= 50:
                for t in threads: t.join()
                threads = []

        for t in threads: t.join()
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
            command = f"ping {param} {ip}"
            result = subprocess.run(command, capture_output=True, text=True,
                                     shell=True, timeout=timeout + 1)
            return result.returncode == 0
        except Exception:
            return False

    def _get_device_info(self, ip):
        info = {
            'ip_address': ip, 'hostname': 'Unknown',
            'mac_address': 'Unknown', 'vendor': 'Unknown',
            'os_info': 'Unknown', 'response_time': 0, 'ports': []
        }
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
                import re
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
            self.is_scanning = False
        return devices


network_scanner = NetworkScanner()


def run_network_scan_background(app, scan_id, scan_type, target_range):
    with app.app_context():
        try:
            devices = network_scanner.start_scan(scan_type, target_range)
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
            scan = NetworkScan.query.get(scan_id)
            scan.status = 'completed'
            scan.devices_found = len(devices)
            scan.completed_at = datetime.utcnow()
            db.session.commit()
        except Exception as e:
            scan = NetworkScan.query.get(scan_id)
            scan.status = 'failed'
            scan.notes = str(e)
            db.session.commit()


# ========== МАРШРУТЫ: СКАНИРОВАНИЕ ==========

@bluprint_network_scan_routes.route('/network_scan')
@permissions_required(Permissions.guest_wifi_manage)
def network_scan():
    scans = NetworkScan.query.order_by(desc(NetworkScan.created_at)).limit(10).all()
    organizations = Organization.query.order_by(Organization.name).all()
    return render_template('network_scan/network_scan.html',
                            scans=scans, organizations=organizations)


@bluprint_network_scan_routes.route('/network_scan/start', methods=['POST'])
@permissions_required(Permissions.guest_wifi_manage)
def start_network_scan():
    scan_type = request.form.get('scan_type')
    target_range = request.form.get('target_range')
    scan_name = request.form.get('scan_name',
                                  f'Scan {datetime.now().strftime("%Y-%m-%d %H:%M")}')
    org_id = request.form.get('organization_id')
    organization_id = int(org_id) if org_id and org_id.isdigit() else None

    if scan_type == 'ping':
        if not target_range:
            flash('Укажите сетевой диапазон', 'error')
            return redirect(url_for('network_scan.network_scan'))
        if not validate_network_range(target_range):
            flash('Неверный формат. Пример: 192.168.1.0/24, 192.168.1.1-100', 'error')
            return redirect(url_for('network_scan.network_scan'))
    elif scan_type == 'arp' and not target_range:
        target_range = 'auto'

    try:
        scan = NetworkScan(
            name=scan_name, scan_type=scan_type,
            target_range=target_range, status='running',
            organization_id=organization_id,
        )
        db.session.add(scan)
        db.session.commit()

        app = current_app._get_current_object()
        t = threading.Thread(target=run_network_scan_background,
                              args=(app, scan.id, scan_type, target_range))
        t.daemon = True
        t.start()
        flash('Сканирование сети запущено!', 'success')
    except Exception as e:
        flash(f'Ошибка: {e}', 'error')

    return redirect(url_for('network_scan.network_scan'))


@bluprint_network_scan_routes.route('/network_scan/delete_old', methods=['POST'])
@permissions_required(Permissions.guest_wifi_manage)
def delete_old_scans():
    days = request.form.get('days', 30, type=int)
    cutoff = datetime.utcnow() - timedelta(days=days)
    old_scans = NetworkScan.query.filter(NetworkScan.created_at < cutoff).all()
    if not old_scans:
        flash(f'Нет сканирований старше {days} дней', 'info')
        return redirect(url_for('network_scan.network_scan'))
    for scan in old_scans:
        NetworkDevice.query.filter_by(scan_id=scan.id).delete()
        db.session.delete(scan)
    db.session.commit()
    flash(f'Удалено {len(old_scans)} сканирований', 'success')
    return redirect(url_for('network_scan.network_scan'))


@bluprint_network_scan_routes.route('/network_scan/<int:scan_id>')
@permissions_required(Permissions.guest_wifi_manage)
def network_scan_results(scan_id):
    scan = NetworkScan.query.get_or_404(scan_id)
    devices = NetworkDevice.query.filter_by(scan_id=scan_id)\
        .order_by(NetworkDevice.ip_address).all()
    processed = []
    for d in devices:
        row = d.__dict__
        if row.get('ports'):
            try: row['ports'] = json.loads(row['ports'])
            except Exception: row['ports'] = []
        processed.append(row)
    return render_template('network_scan/scan_results.html',
                            scan=scan, devices=processed)


@bluprint_network_scan_routes.route('/network_scan/progress')
@permissions_required(Permissions.guest_wifi_manage)
def network_scan_progress():
    return jsonify({'is_scanning': network_scanner.is_scanning,
                     'progress': network_scanner.scan_progress})


@bluprint_network_scan_routes.route('/network_scan/stop', methods=['POST'])
@permissions_required(Permissions.guest_wifi_manage)
def stop_network_scan():
    network_scanner.is_scanning = False
    flash('Сканирование остановлено', 'info')
    return redirect(url_for('network_scan.network_scan'))


@bluprint_network_scan_routes.route('/network_devices')
@permissions_required(Permissions.guest_wifi_manage)
def network_devices():
    rows = db.session.query(NetworkDevice, NetworkScan.name.label('scan_name'))\
        .join(NetworkScan, NetworkDevice.scan_id == NetworkScan.id)\
        .order_by(desc(NetworkDevice.last_seen)).all()
    processed, vendors = [], set()
    for dev, scan_name in rows:
        row = dev.__dict__
        if row.get('ports'):
            try: row['ports'] = json.loads(row['ports'])
            except Exception: row['ports'] = []
        row['scan_name'] = scan_name
        processed.append(row)
        if dev.vendor != 'Unknown':
            vendors.add(dev.vendor)
    last = NetworkScan.query.order_by(desc(NetworkScan.created_at)).first()
    return render_template('network_scan/devices_list.html',
                            devices=processed,
                            vendors_count=len(vendors),
                            scans_count=NetworkScan.query.count(),
                            last_scan_date=(last.created_at.strftime('%Y-%m-%d')
                                             if last else 'Нет данных'))


@bluprint_network_scan_routes.route('/network_scan/delete/<int:scan_id>')
@permissions_required(Permissions.guest_wifi_manage)
def delete_network_scan(scan_id):
    scan = NetworkScan.query.get_or_404(scan_id)
    for device in NetworkDevice.query.filter_by(scan_id=scan_id).all():
        for entry in NetworkGraphDevice.query.filter_by(device_id=device.id).all():
            _delete_device_credentials(entry, delete_from_pm=False)
            db.session.delete(entry)
    NetworkDevice.query.filter_by(scan_id=scan_id).delete()
    db.session.delete(scan)
    db.session.commit()
    flash('Сканирование удалено (пароли в менеджере сохранены)', 'success')
    return redirect(url_for('network_scan.network_scan'))


@bluprint_network_scan_routes.route('/network_scan/ping/<ip>')
@permissions_required(Permissions.guest_wifi_manage)
def ping_device(ip):
    try:
        param = "-n 1 -w 2000" if platform.system().lower() == "windows" else "-c 1 -W 2"
        start = time.time()
        r = subprocess.run(f"ping {param} {ip}", capture_output=True,
                            text=True, shell=True, timeout=5)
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
@permissions_required(Permissions.guest_wifi_manage)
def device_info(device_id):
    d = NetworkDevice.query.get_or_404(device_id)
    row = d.__dict__
    if row.get('ports'):
        try: row['ports'] = json.loads(row['ports'])
        except Exception: row['ports'] = []
    return jsonify({'success': True, 'device': row})


@bluprint_network_scan_routes.route('/network_scan/delete_device/<int:device_id>',
                                     methods=['POST'])
@permissions_required(Permissions.guest_wifi_manage)
def delete_device(device_id):
    for entry in NetworkGraphDevice.query.filter_by(device_id=device_id).all():
        _delete_device_credentials(entry, delete_from_pm=False)
        db.session.delete(entry)
    d = NetworkDevice.query.get_or_404(device_id)
    db.session.delete(d)
    db.session.commit()
    return jsonify({'success': True})


# ========== МАРШРУТЫ: ГРАФЫ ==========

@bluprint_network_scan_routes.route('/network_graph')
@permissions_required(Permissions.guest_wifi_manage)
def graph_list():
    graphs = NetworkGraph.query.all()
    organizations = Organization.query.all()
    stats = {}
    for g in graphs:
        entries = g.devices.all()
        stats[g.id] = {
            'total': len(entries),
            'with_credentials': sum(1 for e in entries if _has_credentials(e)),
            'hierarchy': sum(1 for e in entries if e.parent_device_id),
        }
    return render_template('network_scan/graph_list.html',
                            graphs=graphs, organizations=organizations,
                            graph_stats=stats)


@bluprint_network_scan_routes.route('/network_graph/create',
                                     methods=['GET', 'POST'])
@permissions_required(Permissions.guest_wifi_manage)
def create_graph():
    if request.method == 'POST':
        name = request.form.get('name')
        if not name:
            flash('Название обязательно', 'error')
            return redirect(url_for('network_scan.create_graph'))
        org_id = request.form.get('organization_id')
        graph = NetworkGraph(
            name=name,
            organization_id=int(org_id) if org_id and org_id.isdigit() else None,
            description=request.form.get('description'),
        )
        db.session.add(graph)
        db.session.commit()
        flash('Граф создан', 'success')
        return redirect(url_for('network_scan.graph_list'))
    return render_template('network_scan/create_graph.html',
                            organizations=Organization.query.all())


@bluprint_network_scan_routes.route('/network_graph/<int:graph_id>')
@permissions_required(Permissions.guest_wifi_manage)
def view_graph(graph_id):
    graph = NetworkGraph.query.get_or_404(graph_id)
    entries = graph.devices.all()
    devices = [e.device for e in entries]
    scans = NetworkScan.query.order_by(desc(NetworkScan.created_at)).all()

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
            'login': entry.login or '',
            'has_password': _has_credentials(entry),
            'password_entry_id': entry.password_entry_id,
            'parent_device_id': parent_device_id,
            'device_role': entry.device_role or 'other',
        })

    return render_template('network_scan/view_graph.html',
                            graph=graph, devices=devices,
                            devices_json=devices_json, scans=scans,
                            device_roles=DEVICE_ROLES)


@bluprint_network_scan_routes.route('/network_graph/<int:graph_id>/add_scan',
                                     methods=['POST'])
@permissions_required(Permissions.guest_wifi_manage)
def add_scan_to_graph(graph_id):
    scan_id = request.form.get('scan_id')
    if not scan_id:
        flash('Не выбрано сканирование', 'error')
        return redirect(url_for('network_scan.view_graph', graph_id=graph_id))
    scan = NetworkScan.query.get(scan_id)
    if not scan:
        flash('Сканирование не найдено', 'error')
        return redirect(url_for('network_scan.view_graph', graph_id=graph_id))

    graph = NetworkGraph.query.get_or_404(graph_id)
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
@permissions_required(Permissions.guest_wifi_manage)
def remove_device_from_graph(graph_id, device_id):
    entry = NetworkGraphDevice.query.filter_by(
        graph_id=graph_id, device_id=device_id).first()
    if not entry:
        flash('Устройство не найдено в графе', 'error')
        return redirect(url_for('network_scan.view_graph', graph_id=graph_id))

    # перевешиваем детей на родителя удаляемого (чтобы не терять иерархию)
    for child in NetworkGraphDevice.query.filter_by(
            graph_id=graph_id, parent_device_id=entry.id).all():
        child.parent_device_id = entry.parent_device_id

    _delete_device_credentials(entry, delete_from_pm=False)
    db.session.delete(entry)
    db.session.commit()
    flash('Устройство удалено из графа (пароль в менеджере сохранён)', 'success')
    return redirect(url_for('network_scan.view_graph', graph_id=graph_id))


@bluprint_network_scan_routes.route('/network_graph/<int:graph_id>/delete',
                                     methods=['POST'])
@permissions_required(Permissions.guest_wifi_manage)
def delete_graph(graph_id):
    graph = NetworkGraph.query.get_or_404(graph_id)
    for entry in graph.devices.all():
        _delete_device_credentials(entry, delete_from_pm=False)
    db.session.delete(graph)
    db.session.commit()
    flash('Граф удалён (пароли в менеджере сохранены)', 'success')
    return redirect(url_for('network_scan.graph_list'))


@bluprint_network_scan_routes.route('/network_graph/<int:graph_id>/data')
@permissions_required(Permissions.guest_wifi_manage)
def graph_data(graph_id):
    graph = NetworkGraph.query.get_or_404(graph_id)
    entries = graph.devices.all()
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
        if entry.login:
            title_parts.append(f"Login: {entry.login}")
        if _has_credentials(entry):
            title_parts.append("🔑 Пароль сохранён в менеджере")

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
            'login': entry.login or '',
            'has_password': _has_credentials(entry),
            'password_entry_id': entry.password_entry_id,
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
@permissions_required(Permissions.guest_wifi_manage)
def update_device_comment(graph_id, device_id):
    entry = NetworkGraphDevice.query.filter_by(
        graph_id=graph_id, device_id=device_id).first()
    if not entry:
        return jsonify({'error': 'Устройство не найдено'}), 404
    entry.comment = (request.get_json() or {}).get('comment', '')
    db.session.commit()
    return jsonify({'success': True, 'comment': entry.comment})


@bluprint_network_scan_routes.route(
    '/network_graph/<int:graph_id>/device/<int:device_id>/credentials',
    methods=['POST'])
@permissions_required(Permissions.guest_wifi_manage)
def update_device_credentials(graph_id, device_id):
    entry = NetworkGraphDevice.query.filter_by(
        graph_id=graph_id, device_id=device_id).first()
    if not entry:
        return jsonify({'error': 'Устройство не найдено'}), 404
    graph = NetworkGraph.query.get_or_404(graph_id)

    data = request.get_json() or {}
    login = (data.get('login') or '').strip()
    password = data.get('password') or ''

    try:
        _save_device_credentials(entry, graph, login, password,
                                  user_id=_current_user_id())
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Ошибка сохранения: {e}'}), 500

    return jsonify({
        'success': True,
        'login': entry.login or '',
        'has_password': _has_credentials(entry),
        'password_entry_id': entry.password_entry_id,
    })


@bluprint_network_scan_routes.route(
    '/network_graph/<int:graph_id>/device/<int:device_id>/password',
    methods=['GET'])
@permissions_required(Permissions.guest_wifi_manage)
def get_device_password(graph_id, device_id):
    entry = NetworkGraphDevice.query.filter_by(
        graph_id=graph_id, device_id=device_id).first()
    if not entry:
        return jsonify({'error': 'Устройство не найдено'}), 404
    if not _has_credentials(entry):
        return jsonify({'error': 'Пароль не задан'}), 404
    pw = _load_device_password(entry)
    if pw is None:
        return jsonify({'error': 'Не удалось расшифровать пароль'}), 500
    return jsonify({'success': True, 'login': entry.login or '', 'password': pw})


@bluprint_network_scan_routes.route(
    '/network_graph/<int:graph_id>/device/<int:device_id>/hierarchy',
    methods=['POST'])
@permissions_required(Permissions.guest_wifi_manage)
def update_device_hierarchy(graph_id, device_id):
    entry = NetworkGraphDevice.query.filter_by(
        graph_id=graph_id, device_id=device_id).first()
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