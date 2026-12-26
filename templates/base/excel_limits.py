"""Bound workbook input before constructing a pandas DataFrame."""
import io
import re
import zipfile
from pathlib import PurePosixPath
from xml.etree import ElementTree

import pandas as pd

MAX_UPLOAD = 8 * 1024 * 1024
MAX_EXPANDED = 40 * 1024 * 1024
MAX_MEMBERS = 512
MAX_ROWS = 10000
MAX_COLS = 128
MAX_CELLS = 300000
_CELL = re.compile(r'^([A-Z]+)([1-9][0-9]*)$')


def _check_cell(ref):
    match = _CELL.fullmatch(ref or '')
    if not match or len(match[1]) > 3 or len(match[2]) > 6:
        raise ValueError('Недопустимый диапазон Excel.')
    col = 0
    for ch in match[1]:
        col = col * 26 + ord(ch) - 64
    if col > MAX_COLS or int(match[2]) > MAX_ROWS + 1:
        raise ValueError('Таблица Excel превышает допустимый размер.')


def _check_xml(content, *, sheet):
    if b'<!DOCTYPE' in content.upper() or b'<!ENTITY' in content.upper():
        raise ValueError('Недопустимый XML Excel.')
    if not sheet:
        return
    cells = rows = 0
    for _, node in ElementTree.iterparse(io.BytesIO(content), events=('end',)):
        name = node.tag.rsplit('}', 1)[-1]
        if name == 'c':
            cells += 1
            _check_cell(node.get('r'))
        elif name == 'row':
            rows += 1
            number = node.get('r')
            if number is not None and (not number.isdigit() or len(number) > 6 or int(number) > MAX_ROWS + 1):
                raise ValueError('Таблица Excel превышает допустимый размер.')
        elif name == 'dimension' and node.get('ref'):
            for ref in node.get('ref').split(':'):
                _check_cell(ref)
        if cells > MAX_CELLS or rows > MAX_ROWS + 1:
            raise ValueError('Таблица Excel превышает допустимый размер.')
        node.clear()


def _check_zip(data):
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > MAX_MEMBERS or sum(item.file_size for item in members) > MAX_EXPANDED:
            raise ValueError('Архив Excel слишком велик.')
        seen = set()
        for item in members:
            name = PurePosixPath(item.filename)
            if item.filename in seen or name.is_absolute() or '..' in name.parts or item.flag_bits & 1:
                raise ValueError('Недопустимый архив Excel.')
            seen.add(item.filename)
            if item.file_size >= 1024 * 1024 and item.file_size > max(1, item.compress_size) * 200:
                raise ValueError('Недопустимая степень сжатия Excel.')
            if item.is_dir():
                continue
            with archive.open(item) as source:
                content = source.read(MAX_EXPANDED - total + 1)
            total += len(content)
            if total > MAX_EXPANDED or len(content) != item.file_size:
                raise ValueError('Архив Excel слишком велик.')
            if item.filename.endswith(('.xml', '.rels')):
                _check_xml(content, sheet=item.filename.startswith('xl/worksheets/') and '/_rels/' not in item.filename)
        if '[Content_Types].xml' not in seen or 'xl/workbook.xml' not in seen:
            raise ValueError('Неверный формат Excel.')


def read_excel_bounded(file):
    file.seek(0)
    data = file.read(MAX_UPLOAD + 1)
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError('Файл Excel пуст или превышает 8 МБ.')
    if zipfile.is_zipfile(io.BytesIO(data)):
        _check_zip(data)
    elif not data.startswith(bytes.fromhex('d0cf11e0a1b11ae1')):
        raise ValueError('Неверный формат Excel.')
    # Existing .xls support (when xlrd is installed) is retained. The bounded
    # binary size and nrows prevent unbounded workbook import.
    frame = pd.read_excel(io.BytesIO(data), nrows=MAX_ROWS + 1, dtype=object, keep_default_na=False)
    if len(frame) > MAX_ROWS or len(frame.columns) > MAX_COLS or frame.size > MAX_CELLS:
        raise ValueError('Таблица Excel превышает допустимый размер.')
    return frame
