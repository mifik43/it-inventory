#!/usr/bin/env python3
import ipaddress
import json
import platform
import re
import subprocess
import sys
import os
import getpass
import socket
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

# ---------- НАСТРОЙКИ ----------
SKIP_PING = True
SSH_USER = os.environ.get("SSH_USER", "")
SSH_PASSWORD = os.environ.get("SSH_PASSWORD", "")
WMI_USER = os.environ.get("WMI_USER", "")
WMI_PASSWORD = os.environ.get("WMI_PASSWORD", "")
SSH_TIMEOUT = 5
PORT_SCAN_TIMEOUT = 0.4           # таймаут для быстрого сканирования портов
FULL_PORT_SCAN = os.environ.get("FULL_PORT_SCAN", "0") == "1"
PORT_RANGE = os.environ.get("PORT_RANGE", "")  # например "1-1000" или "22,80,443"
MAX_THREADS = 100                 # для быстрого сканирования хостов
MAX_PORT_CONCURRENCY = 500        # максимум одновременных проверок портов при полном сканировании
#FULL_PORT_SCAN=1
#PORT_RANGE=1-1000
#PORTS_TO_SCAN = [22, 135, 445, 62078]   # основные порты для определения типа
# ------------------------------

def get_local_subnet():
    """Автоматически определяет подсеть."""
    system = platform.system().lower()
    if system == "windows":
        try:
            out = subprocess.check_output("ipconfig", shell=True, text=True, encoding="cp866")
            ip = None
            mask = None
            for line in out.splitlines():
                line = line.strip()
                if "IPv4" in line or "IPv4 Address" in line:
                    ip = line.split(":")[-1].strip()
                if "Subnet Mask" in line or "Маска подсети" in line:
                    mask = line.split(":")[-1].strip()
                if ip and mask:
                    break
            if ip and mask:
                prefix = sum(bin(int(octet)).count("1") for octet in mask.split("."))
                return f"{ip}/{prefix}"
        except Exception as e:
            print(f"Ошибка определения подсети через ipconfig: {e}")
        return None

    elif system == "linux":
        try:
            out = subprocess.check_output("ip -4 route show default", shell=True, text=True)
            dev_match = re.search(r'dev\s+(\S+)', out)
            if dev_match:
                dev = dev_match.group(1)
                addr_out = subprocess.check_output(f"ip -4 addr show {dev}", shell=True, text=True)
                m = re.search(r'inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)', addr_out)
                if m:
                    return f"{m.group(1)}/{m.group(2)}"
        except Exception:
            pass
        try:
            out = subprocess.check_output("ip -4 addr show", shell=True, text=True)
            for m in re.finditer(r'inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)', out):
                ip = m.group(1)
                if not ip.startswith("127."):
                    return f"{ip}/{m.group(2)}"
        except Exception as e:
            print(f"Ошибка определения подсети через ip addr: {e}")
        return None
    return None

def ping_host(ip):
    if SKIP_PING:
        return True
    param = "-n" if platform.system().lower() == "windows" else "-c"
    cmd = ["ping", param, "1", "-w", "1000", str(ip)]
    try:
        subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=2)
        return True
    except:
        return False

def scan_ports(ip, ports):
    """Быстрое сканирование списка портов (обычно основные)."""
    open_ports = []
    for port in ports:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(PORT_SCAN_TIMEOUT)
        result = sock.connect_ex((str(ip), port))
        if result == 0:
            open_ports.append(port)
        sock.close()
    return open_ports

async def check_port_async(ip, port, semaphore):
    """Асинхронная проверка одного порта."""
    async with semaphore:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(str(ip), port),
                timeout=0.2
            )
            writer.close()
            await writer.wait_closed()
            return port
        except:
            return None

async def scan_all_ports_async(ip):
    """Асинхронное сканирование всех портов (1-65535) или заданного диапазона."""
    if PORT_RANGE:
        # парсим диапазон
        if '-' in PORT_RANGE:
            start, end = map(int, PORT_RANGE.split('-'))
            ports = range(start, end+1)
        else:
            ports = [int(p) for p in PORT_RANGE.split(',')]
    else:
        ports = range(1, 65536)

    semaphore = asyncio.Semaphore(MAX_PORT_CONCURRENCY)
    tasks = [check_port_async(ip, port, semaphore) for port in ports]
    results = await asyncio.gather(*tasks)
    open_ports = [port for port in results if port is not None]
    return sorted(open_ports)

def collect_via_system_ssh(ip, user, password):
    """Использует системный ssh с поддержкой старых алгоритмов."""
    ssh_cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=5",
        "-o", "BatchMode=yes",
        "-o", "KexAlgorithms=+diffie-hellman-group1-sha1,diffie-hellman-group14-sha1,diffie-hellman-group-exchange-sha1",
        "-o", "HostKeyAlgorithms=+ssh-rsa",
        "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa"
    ]
    target = f"{user}@{ip}" if user else ip
    ssh_cmd.append(target)

    commands = {
        "hostname": "hostname",
        "os": "cat /etc/os-release | grep PRETTY_NAME | cut -d'\"' -f2",
        "kernel": "uname -r",
        "machine": "uname -m",
        "cpu_model": "lscpu | grep 'Model name' | cut -d':' -f2 | xargs",
        "cpu_cores_physical": "lscpu | grep 'Core(s) per socket' | awk '{print $4}'",
        "cpu_cores_logical": "nproc",
        "cpu_max_freq": "lscpu | grep 'CPU max MHz' | awk '{print $4}'",
        "memory_total_kb": "grep MemTotal /proc/meminfo | awk '{print $2}'",
        "memory_available_kb": "grep MemAvailable /proc/meminfo | awk '{print $2}'",
        "disks": "lsblk -d -o NAME,MODEL,SIZE,TYPE | grep disk",
        "disk_usage": "df -h --total | grep total",
        "gpu": "lspci | grep -i vga",
        "net_ifaces": "ip -4 addr show | grep -E '^[0-9]+:|inet '",
        "mac_addresses": "cat /sys/class/net/*/address"
    }

    info = {}
    for key, cmd in commands.items():
        full_cmd = ssh_cmd + [cmd]
        try:
            out = subprocess.check_output(full_cmd, stderr=subprocess.DEVNULL, timeout=SSH_TIMEOUT)
            info[key] = out.decode().strip()
        except Exception as e:
            info[key] = f"ERROR: {e}"
    return info

def collect_linux_ssh(ip, user, password):
    """Пытается собрать данные через paramiko, затем через системный ssh."""
    if not password:
        # Без пароля – используем ключи
        return collect_via_system_ssh(ip, user, password)

    # Если пароль задан, пробуем paramiko с расширенными алгоритмами
    try:
        import paramiko
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(SSH_TIMEOUT)
        sock.connect((ip, 22))
        transport = paramiko.Transport(sock)
        transport.disabled_algorithms = {
            'kex': [],
            'ciphers': [],
            'MACs': [],
            'keys': [],
        }
        transport.connect(username=user, password=password)

        client = paramiko.SSHClient()
        client._transport = transport
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        commands = {
            "hostname": "hostname",
            "os": "cat /etc/os-release | grep PRETTY_NAME | cut -d'\"' -f2",
            "kernel": "uname -r",
            "machine": "uname -m",
            "cpu_model": "lscpu | grep 'Model name' | cut -d':' -f2 | xargs",
            "cpu_cores_physical": "lscpu | grep 'Core(s) per socket' | awk '{print $4}'",
            "cpu_cores_logical": "nproc",
            "cpu_max_freq": "lscpu | grep 'CPU max MHz' | awk '{print $4}'",
            "memory_total_kb": "grep MemTotal /proc/meminfo | awk '{print $2}'",
            "memory_available_kb": "grep MemAvailable /proc/meminfo | awk '{print $2}'",
            "disks": "lsblk -d -o NAME,MODEL,SIZE,TYPE | grep disk",
            "disk_usage": "df -h --total | grep total",
            "gpu": "lspci | grep -i vga",
            "net_ifaces": "ip -4 addr show | grep -E '^[0-9]+:|inet '",
            "mac_addresses": "cat /sys/class/net/*/address"
        }
        info = {}
        for key, cmd in commands.items():
            stdin, stdout, stderr = client.exec_command(cmd)
            info[key] = stdout.read().decode().strip()
        client.close()
        return info
    except Exception as e:
        # Пробуем через sshpass
        try:
            if subprocess.call(['which', 'sshpass'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
                sshpass_cmd = ['sshpass', '-p', password, 'ssh', '-o', 'StrictHostKeyChecking=no',
                               '-o', 'ConnectTimeout=5',
                               '-o', 'KexAlgorithms=+diffie-hellman-group1-sha1,diffie-hellman-group14-sha1,diffie-hellman-group-exchange-sha1',
                               '-o', 'HostKeyAlgorithms=+ssh-rsa',
                               '-o', 'PubkeyAcceptedAlgorithms=+ssh-rsa']
                target = f"{user}@{ip}" if user else ip
                sshpass_cmd.append(target)
                commands = {
                    "hostname": "hostname",
                    "os": "cat /etc/os-release | grep PRETTY_NAME | cut -d'\"' -f2",
                    "kernel": "uname -r",
                    "machine": "uname -m",
                    "cpu_model": "lscpu | grep 'Model name' | cut -d':' -f2 | xargs",
                    "cpu_cores_physical": "lscpu | grep 'Core(s) per socket' | awk '{print $4}'",
                    "cpu_cores_logical": "nproc",
                    "cpu_max_freq": "lscpu | grep 'CPU max MHz' | awk '{print $4}'",
                    "memory_total_kb": "grep MemTotal /proc/meminfo | awk '{print $2}'",
                    "memory_available_kb": "grep MemAvailable /proc/meminfo | awk '{print $2}'",
                    "disks": "lsblk -d -o NAME,MODEL,SIZE,TYPE | grep disk",
                    "disk_usage": "df -h --total | grep total",
                    "gpu": "lspci | grep -i vga",
                    "net_ifaces": "ip -4 addr show | grep -E '^[0-9]+:|inet '",
                    "mac_addresses": "cat /sys/class/net/*/address"
                }
                info = {}
                for key, cmd in commands.items():
                    full_cmd = sshpass_cmd + [cmd]
                    out = subprocess.check_output(full_cmd, stderr=subprocess.DEVNULL, timeout=SSH_TIMEOUT)
                    info[key] = out.decode().strip()
                return info
            else:
                return {"error": f"sshpass not installed and paramiko failed: {e}"}
        except Exception as e2:
            return {"error": f"All SSH methods failed: {e2}"}

def collect_windows_wmi(ip, user, password):
    """Расширенный сбор информации о Windows-машине через WMI."""
    if platform.system().lower() != "windows":
        return {"error": "WMI collection requires Windows collector"}
    if not user:
        return {"error": "WMI credentials not provided"}
    try:
        import wmi
        connection = wmi.WMI(computer=ip, user=user, password=password)
        info = {}

        for os in connection.Win32_OperatingSystem():
            info["os"] = os.Caption
            info["version"] = os.Version
            info["build"] = os.BuildNumber
            info["memory_total_mb"] = int(os.TotalVisibleMemorySize) // 1024
            info["memory_free_mb"] = int(os.FreePhysicalMemory) // 1024

        for cs in connection.Win32_ComputerSystem():
            info["manufacturer"] = cs.Manufacturer
            info["model"] = cs.Model
            info["total_physical_memory_gb"] = round(int(cs.TotalPhysicalMemory) / (1024**3), 2)

        cpus = []
        for cpu in connection.Win32_Processor():
            cpus.append({
                "name": cpu.Name.strip(),
                "cores": cpu.NumberOfCores,
                "logical_processors": cpu.NumberOfLogicalProcessors,
                "max_clock_mhz": cpu.MaxClockSpeed
            })
        info["cpus"] = cpus

        for board in connection.Win32_BaseBoard():
            info["motherboard"] = {
                "manufacturer": board.Manufacturer,
                "product": board.Product
            }

        disks = []
        for disk in connection.Win32_DiskDrive():
            disks.append({
                "model": disk.Model,
                "size_gb": round(int(disk.Size) / (1024**3), 2),
                "interface": disk.InterfaceType
            })
        info["physical_disks"] = disks

        logical = []
        for vol in connection.Win32_LogicalDisk(DriveType=3):
            logical.append({
                "drive": vol.DeviceID,
                "file_system": vol.FileSystem,
                "size_gb": round(int(vol.Size) / (1024**3), 2),
                "free_gb": round(int(vol.FreeSpace) / (1024**3), 2),
                "percent_free": round(int(vol.FreeSpace) / int(vol.Size) * 100, 1) if int(vol.Size) > 0 else 0
            })
        info["logical_disks"] = logical

        gpus = []
        for gpu in connection.Win32_VideoController():
            gpus.append({
                "name": gpu.Name,
                "driver_version": gpu.DriverVersion,
                "video_memory_mb": gpu.AdapterRAM // (1024*1024) if gpu.AdapterRAM else None
            })
        info["gpus"] = gpus

        nets = []
        for nic in connection.Win32_NetworkAdapterConfiguration(IPEnabled=True):
            nets.append({
                "description": nic.Description,
                "mac": nic.MACAddress,
                "ip": nic.IPAddress,
                "subnet": nic.IPSubnet,
                "gateway": nic.DefaultIPGateway,
                "dhcp": nic.DHCPEnabled
            })
        info["network_adapters"] = nets

        return info
    except Exception as e:
        return {"error": str(e)}

def process_ip(ip):
    ip_str = str(ip)
    if not ping_host(ip_str):
        return None

    # Быстрое сканирование основных портов для определения типа
    open_ports = scan_ports(ip_str, PORTS_TO_SCAN)

    if FULL_PORT_SCAN:
        print(f"    Полное сканирование портов для {ip_str}...")
        # Дополнительно сканируем все порты асинхронно
        full_open_ports = asyncio.run(scan_all_ports_async(ip_str))
        # Объединяем и убираем дубликаты
        all_open = sorted(set(open_ports + full_open_ports))
    else:
        all_open = open_ports

    if not all_open:
        return None

    result = {
        "ip": ip_str,
        "open_ports": all_open,
        "timestamp": datetime.now().isoformat()
    }

    # Определяем тип и собираем данные (основываемся на наличии характерных портов)
    if 22 in all_open:
        result["type"] = "linux_or_ssh"
        result["data"] = collect_linux_ssh(ip_str, SSH_USER, SSH_PASSWORD)
    elif 135 in all_open or 445 in all_open:
        result["type"] = "windows"
        result["data"] = collect_windows_wmi(ip_str, WMI_USER, WMI_PASSWORD)
    elif 62078 in all_open:
        result["type"] = "iphone"
        result["data"] = "Apple device detected (no details without MDM)"
    else:
        result["type"] = "unknown"
        result["data"] = "Unknown device type"

    return result

def main():
    subnet = get_local_subnet()
    if not subnet:
        print("Не удалось автоматически определить подсеть.")
        subnet = input("Введите подсеть вручную (например, 192.168.1.0/24): ").strip()
    print(f"Сканируем подсеть {subnet} (SKIP_PING={SKIP_PING})")
    if FULL_PORT_SCAN:
        print("ВНИМАНИЕ: Полное сканирование всех портов может занять очень много времени!")
        if PORT_RANGE:
            print(f"Диапазон портов: {PORT_RANGE}")
        else:
            print("Диапазон портов: 1-65535")

    try:
        network = ipaddress.ip_network(subnet, strict=False)
    except ValueError:
        print("Неверный формат подсети.")
        sys.exit(1)

    hosts = list(network.hosts())
    results = []
    print(f"Всего хостов для проверки: {len(hosts)}")

    with ThreadPoolExecutor(max_workers=MAX_THREADS) as executor:
        futures = {executor.submit(process_ip, ip): ip for ip in hosts}
        for i, future in enumerate(futures):
            ip = futures[future]
            try:
                res = future.result()
                if res:
                    results.append(res)
                    print(f"[+] {ip} - {res.get('type', 'unknown')} (открыто портов: {len(res['open_ports'])})")
            except Exception as e:
                print(f"[-] {ip} - ошибка: {e}")

    if not results:
        print("Не найдено ни одного устройства с открытыми портами. Проверьте права и сетевые настройки.")
    else:
        filename = f"inventory_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=4, ensure_ascii=False)
        print(f"\nРезультаты сохранены в {filename}")

if __name__ == "__main__":
    main()