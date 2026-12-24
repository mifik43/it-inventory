from datetime import timedelta
from io import BytesIO

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from templates.inventory.checks import RESULTS, result
from templates.inventory.qr import tag


def moscow(value):
    return (value + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M') if value else ''


def write_row(sheet, values, *, header=False):
    cells = []
    for value in values:
        if isinstance(value, str):
            cell = WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub('', value))
            cell.data_type = 's'
        else:
            cell = WriteOnlyCell(sheet, value=value)
        cell.alignment = Alignment(vertical='top', wrap_text=True)
        if header:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='174976')
        cells.append(cell)
    sheet.append(cells)


def workbook(check, lines):
    book = Workbook(write_only=True)
    summary = book.create_sheet('Сводка')
    details = book.create_sheet('Устройства')
    summary.column_dimensions['A'].width = 28
    summary.column_dimensions['B'].width = 42
    details.freeze_panes = 'B2'
    details.auto_filter.ref = f'A1:L{len(lines) + 1}'
    for i, width in enumerate((16, 32, 24, 21, 24, 12, 24, 24, 20, 23, 24, 40), 1):
        details.column_dimensions[get_column_letter(i)].width = width
    write_row(details, ['Номер', 'Устройство', 'Серийный номер', 'Статус', 'Место в реестре',
                        'В плане', 'Объект по учёту', 'Где найдено', 'Результат', 'Время (МСК)',
                        'Проверил', 'Комментарий'], header=True)
    counts = dict.fromkeys(RESULTS, 0)
    for line in lines:
        state = result(check, line)
        counts[state] += 1
        write_row(details, [tag(line.device_number), line.name, line.serial_number, line.status, line.location,
                            'Да' if line.expected else 'Нет', line.expected_site, line.actual_site,
                            RESULTS[state], moscow(line.scanned_at), line.scanned_by, line.note])
    write_row(summary, ['Инвентаризация', f'№{check.id}'], header=True)
    for values in [('Организация', check.organization.name),
                   ('Объект', check.site_name), ('Начало (МСК)', moscow(check.started_at)),
                   ('Начал', check.started_by), ('Завершение (МСК)', moscow(check.closed_at) or 'В работе'),
                   ('Завершил', check.closed_by), ('В плане', sum(row.expected for row in lines))]:
        write_row(summary, values)
    for key, label in RESULTS.items():
        write_row(summary, [label, counts[key]])
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return output
