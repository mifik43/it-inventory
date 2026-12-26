"""Export only the filtered devices. Agent-provided strings must stay text cells."""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from templates.availability.service import STATES
from templates.inventory.qr import tag
from templates.inventory.report import moscow, write_row


def workbook(rows):
    book = Workbook(write_only=True)
    devices = book.create_sheet('Устройства')
    disks = book.create_sheet('Разделы')
    interfaces = book.create_sheet('Сетевые адаптеры')
    for sheet, titles in (
        (devices, ['Номер IT', 'Организация', 'Устройство', 'Доступность', 'Отчёт, МСК', 'Имя компьютера',
                   'ОС', 'Архитектура', 'Процессор', 'Ядра', 'Потоки', 'ОЗУ, ГиБ']),
        (disks, ['Номер IT', 'Раздел', 'Файловая система', 'Всего, ГиБ', 'Свободно, ГиБ', 'Свободно, %']),
        (interfaces, ['Номер IT', 'Адаптер', 'MAC', 'IP-адреса']),
    ):
        sheet.freeze_panes = 'A2'
        for i, title in enumerate(titles, 1):
            sheet.column_dimensions[get_column_letter(i)].width = 38 if title in ('ОС', 'Процессор', 'IP-адреса') else 22
        write_row(sheet, titles, header=True)
    for device, state, data, received_at in rows:
        number = tag(device.id)
        data = data or {}
        write_row(devices, [number, device.organization.name, device.name, STATES.get(state, 'Без контроля'),
                            moscow(received_at), data.get('hostname'), data.get('os'), data.get('arch'),
                            data.get('cpu'), data.get('cores'), data.get('threads'),
                            round(data['ram'] / 2**30, 2) if data else None])
        for disk in data.get('disks', []):
            write_row(disks, [number, disk['name'], disk['fs'], round(disk['total'] / 2**30, 2),
                              round(disk['free'] / 2**30, 2), round(disk['free'] * 100 / disk['total'], 2)])
        for adapter in data.get('network', []):
            write_row(interfaces, [number, adapter['name'], adapter['mac'], ', '.join(adapter['ips'])])
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return output
