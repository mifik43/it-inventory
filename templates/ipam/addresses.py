"""Sparse address accounting. Never enumerate an entire prefix or contact its hosts."""
from collections import Counter
from ipaddress import ip_address, ip_network

from models import Device, DeviceProfile, IpReservation
from templates.availability.profiles import MAX_AGE, PROFILE_JOIN
from templates.availability.service import utcnow

LABELS = {'all': 'Все', 'free': 'Свободны', 'used': 'Заняты', 'reserved': 'Резерв',
          'conflict': 'Конфликты', 'service': 'Служебные'}
PAGE_SIZE = 50


def parse_ip(value):
    if not value or '%' in value:
        raise ValueError('Укажите IP-адрес без номера интерфейса.')
    try:
        return ip_address(value.strip())
    except ValueError:
        raise ValueError('Укажите корректный IP-адрес.') from None


def special(net):
    if net.num_addresses <= 2:
        return {}
    rows = {net.network_address: 'Адрес сети' if net.version == 4 else 'Subnet-Router Anycast'}
    if net.version == 4:
        rows[net.broadcast_address] = 'Широковещательный адрес'
    return rows


def device_addresses(org_id, agents):
    records = Device.query.filter_by(organization_id=org_id)
    columns = [Device.id, Device.name, Device.ip_address]
    if agents:
        records = records.outerjoin(DeviceProfile, PROFILE_JOIN)
        columns.extend([DeviceProfile.received_at, DeviceProfile.data['network']])
    cutoff = utcnow() - MAX_AGE
    for did, name, manual, *profile in records.with_entities(*columns).yield_per(200):
        if manual:
            try:
                yield parse_ip(manual), did, name, 'Карточка'
            except ValueError:
                pass
        if profile and profile[0]:
            source = 'Агент' if profile[0] >= cutoff else 'Агент · старше 48 ч'
            for interface in profile[1]:
                for address in interface['ips']:
                    yield ip_address(address), did, name, source


def address_map(subnet, agents):
    net = ip_network(subnet.cidr)
    rows = {}

    def row(ip):
        return rows.setdefault(ip, dict(ip=str(ip), devices={}, note='', reservation=None))

    for ip, label in special(net).items():
        row(ip)['note'] = label
    if subnet.gateway:
        row(ip_address(subnet.gateway))['note'] = 'Шлюз'
    for reservation in IpReservation.query.filter_by(subnet_id=subnet.id):
        row(ip_address(reservation.address))['reservation'] = reservation
    for ip, did, name, source in device_addresses(subnet.organization_id, agents):
        if ip in net:
            device = row(ip)['devices'].setdefault(did, dict(name=name, sources=[]))
            if source not in device['sources']:
                device['sources'].append(source)

    for item in rows.values():
        count = len(item['devices'])
        if count > 1 or (count and (item['reservation'] or item['note'] not in ('', 'Шлюз'))):
            item['state'] = 'conflict'
        elif item['note']:
            item['state'] = 'service'
        elif item['reservation']:
            item['state'] = 'reserved'
        else:
            item['state'] = 'used'
    return net, rows


def address_page(net, rows, view, page, target=None):
    counts = Counter(item['state'] for item in rows.values())
    counts.update(all=net.num_addresses, free=net.num_addresses - len(rows))
    total = 1 if target is not None else counts[view]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    offset = (page - 1) * PAGE_SIZE

    def lookup(ip):
        return rows.get(ip) or dict(ip=str(ip), state='free', devices={}, note='', reservation=None)

    if target is not None:
        items = [lookup(target)]
    elif view == 'all':
        items = [lookup(net[i]) for i in range(offset, min(offset + PAGE_SIZE, total))]
    elif view == 'free':
        items = []
        start = 0
        # Skip whole gaps, even on an IPv6 /64.
        for end in [int(ip) - int(net.network_address) for ip in sorted(rows)] + [net.num_addresses]:
            length = end - start
            if offset < length:
                stop = min(end, start + offset + PAGE_SIZE - len(items))
                items.extend(lookup(net[i]) for i in range(start + offset, stop))
                if len(items) == PAGE_SIZE:
                    break
            offset = max(0, offset - length)
            start = end + 1
    else:
        matches = [rows[ip] for ip in sorted(rows) if rows[ip]['state'] == view]
        items = matches[offset:offset + PAGE_SIZE]
    return dict(counts=counts, items=items, page=page, pages=pages)
