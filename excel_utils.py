import io
import re
import tempfile
from datetime import datetime, date, time
from decimal import Decimal, InvalidOperation

import pandas as pd
from sqlalchemy import inspect, text
from sqlalchemy.types import (
    Boolean, Date, DateTime, Integer, Numeric, String, Text, Time, Float,
)
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill

from templates.base.database_helper import db
from models import (
    Device, Provider, SoftwareCube, Organization, Todo,
    WtwareConfig, ChecklistTask,
)


# ============================================================
# КАРТА ТИПОВ ЭКСПОРТА
# ============================================================

def get_supported_exel_types_mapping():
    """
    Карта: data_type → { model, exporter }
    exporter — функция без аргументов, возвращает BytesIO с xlsx.
    """
    return {
        'devices.devices': {
            'model': Device,
            'exporter': export_devices,
        },
        'providers.providers': {
            'model': Provider,
            'exporter': export_providers,
        },
        'cubes.cubes': {
            'model': SoftwareCube,
            'exporter': export_cubes,
        },
        'organizations.organizations': {
            'model': Organization,
            'exporter': export_organizations,
        },
        'todos.todos': {
            'model': Todo,
            'exporter': export_todos,
        },
    }


# ============================================================
# ПРИВЕДЕНИЕ ТИПОВ (объявлены ДО использования)
# ============================================================

def _is_na(value):
    """Безопасная проверка на NaN — не падает на списках/словарях."""
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _to_int(value):
    """'5', '5.0', 5, 5.7 → int. Иначе None."""
    if _is_na(value):
        return None
    try:
        if isinstance(value, str):
            value = value.strip().replace(' ', '').replace('\xa0', '')
            if not value:
                return None
            value = re.sub(r'[^\d\.\-]', '', value)
            if not value or value == '-':
                return None
        return int(float(value))
    except (ValueError, TypeError, InvalidOperation):
        return None


def _to_numeric(value):
    """'10000+10000', '5000?', '2 428,80' → Decimal. Иначе None."""
    if _is_na(value):
        return None
    try:
        if isinstance(value, (int, float, Decimal)):
            return Decimal(str(value))

        if isinstance(value, str):
            s = value.strip()
            if not s:
                return None

            # Убираем все виды пробелов ДО поиска числа
            s = s.replace(' ', '').replace('\xa0', '').replace('\u202f', '')

            match = re.search(r'-?\d+(?:[.,]\d+)?', s)
            if not match:
                return None

            num = match.group(0).replace(',', '.')
            return Decimal(num)
        return None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _to_date(value):
    """datetime / date / '2021-03-26' / '26.03.2021' / Timestamp → date."""
    if _is_na(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, pd.Timestamp):
        return value.date()

    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d/%m/%Y', '%Y/%m/%d'):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
    return None


def _to_datetime(value):
    if _is_na(value):
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())

    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        for fmt in (
            '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M',
            '%d.%m.%Y %H:%M:%S', '%d.%m.%Y %H:%M',
            '%Y-%m-%d', '%d.%m.%Y',
        ):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
    return None


def _to_time(value):
    """datetime / time / '09:30' / '09:30:00' → time."""
    if _is_na(value):
        return None
    if isinstance(value, datetime):
        return value.time()
    if isinstance(value, time):
        return value
    if isinstance(value, pd.Timestamp):
        return value.time()

    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        for fmt in ('%H:%M:%S', '%H:%M'):
            try:
                return datetime.strptime(s, fmt).time()
            except ValueError:
                continue
    return None


def _to_bool(value):
    if _is_na(value):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ('true', '1', 'yes', 'да', 'on', 'y', 'истина'):
            return True
        if s in ('false', '0', 'no', 'нет', 'off', 'n', 'ложь', ''):
            return False
    return None


def _to_string(value, max_len=None):
    if _is_na(value):
        return None
    s = str(value).strip()
    if not s:
        return None
    if max_len and len(s) > max_len:
        s = s[:max_len]
    return s


def _clean_value(value, column):
    """
    Приводит значение к типу колонки SQLAlchemy.
    column — объект Column из модели.
    """
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass

    col_type = column.type

    if isinstance(col_type, Boolean):
        return _to_bool(value)

    if isinstance(col_type, Integer):
        return _to_int(value)

    if isinstance(col_type, Numeric):  # DECIMAL, Float
        return _to_numeric(value)

    if isinstance(col_type, DateTime):
        return _to_datetime(value)

    if isinstance(col_type, Date):
        return _to_date(value)

    if isinstance(col_type, Time):
        return _to_time(value)

    if isinstance(col_type, String):
        return _to_string(value, col_type.length)

    if isinstance(col_type, Text):
        return _to_string(value)

    return _to_string(value)


# ============================================================
# УТИЛИТЫ
# ============================================================

def get_model_columns(model, exclude=('id', 'created_at', 'updated_at')):
    """Список колонок модели, кроме служебных."""
    return [c.name for c in model.__table__.columns if c.name not in exclude]


def rows_to_dataframe(rows, columns):
    """Список ORM-объектов → DataFrame."""
    data = []
    for obj in rows:
        row = {col: getattr(obj, col, None) for col in columns}
        data.append(row)
    return pd.DataFrame(data, columns=columns)


def generate_export_filename(data_type):
    mapping = get_supported_exel_types_mapping()
    if data_type not in mapping:
        raise Exception('Неподдерживаемый тип данных для экспорта')
    model = mapping[data_type]['model']
    table_name = model.__tablename__
    return f'{table_name}_export_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx'


def _to_bytesio(df, sheet_name):
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name=sheet_name, index=False)
    output.seek(0)
    return output


# ============================================================
# УНИВЕРСАЛЬНЫЙ ЭКСПОРТ
# ============================================================

def export_to_excel(model, columns=None):
    """
    Экспорт данных модели в Excel.
    Использует yield_per для экономии памяти на больших таблицах.
    """
    if columns is None:
        columns = get_model_columns(model)

    data = []
    try:
        # yield_per(1000) подгружает объекты порциями
        for obj in model.query.yield_per(1000):
            data.append({col: getattr(obj, col, None) for col in columns})
    except Exception:
        # fallback: обычный all() для небольших таблиц
        for obj in model.query.all():
            data.append({col: getattr(obj, col, None) for col in columns})

    df = pd.DataFrame(data, columns=columns)
    return _to_bytesio(df, model.__tablename__)


# ============================================================
# УНИВЕРСАЛЬНЫЙ ИМПОРТ
# ============================================================

def import_from_excel(file, data_type, column_mapping=None):
    """
    Импорт из Excel в модель через ORM с приведением типов.
    Каждая строка — отдельный savepoint (begin_nested),
    поэтому одна плохая строка не рушит весь импорт.
    Возвращает (success: bool, message: str).
    """
    mapping = get_supported_exel_types_mapping()
    if data_type not in mapping:
        raise Exception('Неподдерживаемый тип данных для импорта')

    model = mapping[data_type]['model']
    columns_by_name = {c.name: c for c in model.__table__.columns}
    skip_fields = {'id', 'created_at', 'updated_at'}

    try:
        df = pd.read_excel(file)

        if column_mapping:
            df = df.rename(columns=column_mapping)

        valid_columns = [
            c for c in df.columns
            if c in columns_by_name and c not in skip_fields
        ]
        if not valid_columns:
            return False, 'В файле нет ни одного подходящего столбца'

        df = df[valid_columns]

        created = 0
        skipped = 0
        errors = []
        warnings = []

        for idx, row in df.iterrows():
            row_data = {}
            row_num = idx + 2  # строка в Excel (учитывая заголовок)

            for col_name in valid_columns:
                raw = row[col_name]
                column = columns_by_name[col_name]

                cleaned = _clean_value(raw, column)

                try:
                    was_present = (
                        raw is not None
                        and not pd.isna(raw)
                        and str(raw).strip() != ''
                    )
                except Exception:
                    was_present = False

                if was_present and cleaned is None:
                    warnings.append(
                        f'Стр. {row_num}, поле «{col_name}»: '
                        f'не удалось привести «{raw}» к типу {column.type}'
                    )

                row_data[col_name] = cleaned

            # Полностью пустая строка — пропускаем
            if all(v is None for v in row_data.values()):
                skipped += 1
                continue

            # Проверка обязательных полей
            missing_required = []
            for col_name, col in columns_by_name.items():
                if col_name not in valid_columns:
                    continue
                if not col.nullable and col.default is None \
                        and col.server_default is None \
                        and not col.primary_key \
                        and row_data.get(col_name) is None:
                    missing_required.append(col_name)

            if missing_required:
                errors.append(
                    f'Стр. {row_num}: пропущено — пустые обязательные '
                    f'поля {missing_required}'
                )
                skipped += 1
                continue

            # ✅ Вставка в savepoint — при ошибке откатывается только эта строка
            try:
                with db.session.begin_nested():
                    obj = model(**row_data)
                    db.session.add(obj)
                created += 1
            except Exception as e:
                errors.append(f'Стр. {row_num}: {e}')
                skipped += 1

        # Финальный коммит — сохраняет всё, что прошло без ошибок
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return False, f'Ошибка сохранения: {e}'

        msg = f'Импортировано: {created}, пропущено: {skipped}'
        if errors:
            msg += f'. Ошибок: {len(errors)}'
        if warnings:
            msg += f'. Предупреждений: {len(warnings)}'

        # Логируем первые несколько
        for w in warnings[:10]:
            print(f'[EXCEL IMPORT WARN] {w}')
        for e in errors[:10]:
            print(f'[EXCEL IMPORT ERR] {e}')

        return True, msg

    except Exception as e:
        db.session.rollback()
        return False, f'Ошибка импорта: {str(e)}'


# ============================================================
# КОНКРЕТНЫЕ ЭКСПОРТЁРЫ
# ============================================================

def export_devices():
    return export_to_excel(Device, [
        'name', 'model', 'type', 'serial_number', 'mac_address',
        'ip_address', 'location', 'status', 'assigned_to', 'specifications',
    ])


def export_providers():
    return export_to_excel(Provider, [
        'name', 'service_type', 'contract_number', 'contract_date',
        'ip_range', 'speed', 'price', 'contact_person', 'phone',
        'email', 'object_location', 'city', 'status', 'notes',
        'site', 'address', 'tm', 'legal_entity_site',
        'legal_entity_internet', 'payment_date', 'commercial_start',
        'lk_login', 'lk_email',
    ])


def export_cubes():
    return export_to_excel(SoftwareCube, [
        'name', 'software_type', 'license_type', 'license_key',
        'contract_number', 'contract_date', 'price', 'users_count',
        'support_contact', 'phone', 'email', 'object_location',
        'city', 'status', 'renewal_date', 'notes',
    ])


def export_organizations():
    return export_to_excel(Organization, [
        'name', 'type', 'inn', 'contact_person', 'phone',
        'email', 'address', 'notes',
    ])


def export_todos():
    return export_to_excel(Todo, [
        'title', 'description', 'status', 'priority',
        'organization_id', 'due_date', 'is_completed',
    ])


def export_wtware():
    return export_to_excel(WtwareConfig, [
        'name', 'version', 'server_ip', 'server_port', 'screen_width',
        'screen_height', 'auto_start', 'network_drive', 'printer_config',
        'startup_script', 'shutdown_script', 'status', 'notes',
    ])


# ============================================================
# ОБЩИЙ ЭКСПОРТ (для app.py)
# ============================================================

def export_any_type_to_exel(data_type):
    filename = generate_export_filename(data_type)
    mapping = get_supported_exel_types_mapping()
    exporter = mapping[data_type]['exporter']
    file = exporter()
    return filename, file


# ============================================================
# ЭКСПОРТ ЧЕК-ЛИСТА (через ORM)
# ============================================================

def export_checklist_to_excel():
    """Экспорт чек-листа в Excel через ORM."""
    tasks = ChecklistTask.query.order_by(
        ChecklistTask.stage, ChecklistTask.task_number
    ).all()

    wb = Workbook()
    ws = wb.active
    ws.title = "Чек-лист открытия площадки"

    headers = [
        '№', 'Этап', 'Категория', 'Описание', 'Комментарий', 'Статус',
        'Плановая дата', 'Фактическая дата', 'Ответственный', 'Создано',
    ]

    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center')
        cell.fill = PatternFill(
            start_color="CCCCCC", end_color="CCCCCC", fill_type="solid"
        )

    for row_num, task in enumerate(tasks, 2):
        ws.cell(row=row_num, column=1, value=task.task_number)
        ws.cell(row=row_num, column=2, value=task.stage)
        ws.cell(row=row_num, column=3, value=task.category or '')
        ws.cell(row=row_num, column=4, value=task.task_description)
        ws.cell(row=row_num, column=5, value=task.comment or '')
        ws.cell(row=row_num, column=6, value=task.status)
        ws.cell(row=row_num, column=7,
                value=task.planned_date.strftime('%d.%m.%Y')
                if task.planned_date else '')
        ws.cell(row=row_num, column=8,
                value=task.actual_date.strftime('%d.%m.%Y')
                if task.actual_date else '')
        ws.cell(row=row_num, column=9, value=task.responsible or '')
        ws.cell(row=row_num, column=10,
                value=task.created_at.strftime('%d.%m.%Y %H:%M')
                if task.created_at else '')

    for column in ws.columns:
        max_length = 0
        column_letter = column[0].column_letter
        for cell in column:
            if cell.value:
                max_length = max(max_length, len(str(cell.value)))
        ws.column_dimensions[column_letter].width = min(max_length + 2, 50)

    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.xlsx')
    wb.save(temp_file.name)

    filename = (
        f"checklist_scandy_park_"
        f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    )
    return filename, temp_file.name