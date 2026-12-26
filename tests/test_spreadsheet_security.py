from io import BytesIO

from openpyxl import Workbook, load_workbook
from templates.base.spreadsheet import force_text_formulas


def test_data_exports_are_not_spreadsheet_formulas():
    book = Workbook()
    book.active.append(['=1+1', 'normal', 12])
    other = book.create_sheet('second')
    other.append(['=2+2'])
    force_text_formulas(book)
    data = BytesIO()
    book.save(data)
    saved = load_workbook(data)
    assert saved.active['A1'].data_type == 's'
    assert saved.active['A1'].value == '=1+1'
    assert saved.active['C1'].value == 12
    assert saved['second']['A1'].data_type == 's'
