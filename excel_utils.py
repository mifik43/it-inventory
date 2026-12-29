import io
import re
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

from flask import abort, session
from templates.base.organization_utils import ALL_ORGANIZATIONS, get_user_visible_organizations
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P


# Endpoint, module permissions and model form one allowlist for GET and POST.
EXCEL_TYPES = {
    'devices.devices': (Device, P.devices_read, P.devices_manage),
    'providers.providers': (Provider, P.providers_read, P.providers_manage),
    'cubes.cubes': (SoftwareCube, P.cubes_read, P.cubes_manage),
    'organizations.organizations': (Organization, P.organizations_read, P.organizations_manage),
    'todo.todo': (Todo, P.todo_read, P.todo_manage),
    'checklist.checklist': (ChecklistTask, P.checklist_export, P.checklist_manage),
    'wtware.wtware_list': (WtwareConfig, P.wtware_read, P.wtware_manage),
}


def excel_scope(data_type, *, write=False):
    if data_type not in EXCEL_TYPES:
        abort(404)
    model, read, manage = EXCEL_TYPES[data_type]
    from templates.base.module_registry import is_module_enabled
    if not is_module_enabled(data_type.split('.', 1)[0]):
        abort(404)
    user = get_current_user()
    if not user:
        abort(401)
    perms = get_current_user_permissions()
    if (manage if write else read) not in perms:
        abort(403)
    if model in (ChecklistTask, WtwareConfig):
        from templates.base.organization_utils import selected_organization_scope
        organizations, selected = selected_organization_scope()
        return model, {org.id for org in organizations}, selected, selected == ALL_ORGANIZATIONS
    if model is Todo:
        from templates.base.organization_utils import selected_organization_scope
        organizations, selected = selected_organization_scope()
        return model, {org.id for org in organizations}, selected, selected == ALL_ORGANIZATIONS
    ids = {o.id for o in get_user_visible_organizations(user) if isinstance(o, Organization)}
    selected = session.get('current_org_id', user.organization_id)
    cube_global_admin = False
    if model is SoftwareCube:
        from templates.providers.providers import is_provider_superadmin
        cube_global_admin = is_provider_superadmin(user)
    elif model is Provider:
        from templates.providers.providers import provider_organization_ids
        ids = provider_organization_ids(user)
    if selected not in (None, ALL_ORGANIZATIONS):
        if str(selected) not in {str(i) for i in ids}:
            abort(403)
        ids = {int(selected)}
    elif selected == ALL_ORGANIZATIONS and model is SoftwareCube and not cube_global_admin:
        abort(403)
    if selected is None and model is not Organization:
        ids.clear()
    if write and model is Organization and P.organizations_manage_all not in perms:
        abort(403)  # Creating organizations changes the hierarchy, not just its contents.
    return model, ids, selected, P.organizations_manage_all in perms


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
    model = EXCEL_TYPES[data_type][0]
    table_name = model.__tablename__
    return f'{table_name}_export_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx'


def _to_bytesio(df, sheet_name):
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name=sheet_name, index=False)
        # Inventory text is data, not a spreadsheet formula.
        for row in writer.sheets[sheet_name].iter_rows(min_row=2):
            for cell in row:
                if cell.data_type == 'f':
                    cell.data_type = 's'
    output.seek(0)
    return output


# ============================================================
# УНИВЕРСАЛЬНЫЙ ЭКСПОРТ
# ============================================================

def export_to_excel(model, columns, query):
    """
    Экспорт данных модели в Excel.
    Использует yield_per для экономии памяти на больших таблицах.
    """
    data = [{col: getattr(obj, col) for col in columns} for obj in query.yield_per(1000)]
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
    model, allowed_ids, selected, _ = excel_scope(data_type, write=True)
    cube_global_admin = model is SoftwareCube and _is_provider_superadmin()
    columns_by_name = {c.name: c for c in model.__table__.columns}
    if model is SoftwareCube:
        # Import licenses through the encrypting property, never export them.
        columns_by_name["license_key"] = SoftwareCube.__table__.c.license_key_encrypted
    skip_fields = {'id', 'created_at', 'updated_at', 'lk_password_encrypted'}

    try:
        from templates.base.excel_limits import read_excel_bounded
        df = read_excel_bounded(file)

        if model is ChecklistTask and not column_mapping:
            column_mapping = {'№': 'task_number', 'Этап': 'stage', 'Категория': 'category', 'Описание': 'task_description',
                              'Комментарий': 'comment', 'Статус': 'status', 'Плановая дата': 'planned_date',
                              'Фактическая дата': 'actual_date', 'Ответственный': 'responsible'}
        if column_mapping:
            df = df.rename(columns=column_mapping)

        import_fields = set(EXPORT_COLUMNS.get(model, ()))
        if model is SoftwareCube:
            import_fields.add("license_key")
        if model is ChecklistTask:
            import_fields.update({'task_number', 'stage', 'category', 'task_description', 'comment',
                                  'status', 'planned_date', 'actual_date', 'responsible'})
        if model is WtwareConfig:
            import_fields.update({'platform', 'connection_protocol', 'custom_config'})
        import_fields.add('parent_id' if model is Organization else 'organization_id')
        valid_columns = [
            c for c in df.columns
            if c in columns_by_name and c in import_fields and c not in skip_fields
        ]
        if not valid_columns:
            return False, 'В файле нет ни одного подходящего столбца'

        # Validate the entire file before inserting even its first row.
        scope_field = 'parent_id' if model is Organization else 'organization_id'
        org_values = []
        provider_superadmin = model is Provider and _is_provider_superadmin()
        organization_allowed_ids = allowed_ids
        if cube_global_admin:
            organization_allowed_ids = {organization.id for organization in Organization.query.all()}
        elif provider_superadmin:
            organization_allowed_ids = {organization.id for organization in Organization.query.all()}
        for value in (df[scope_field] if scope_field in df.columns else [None] * len(df)):
            if pd.isna(value) or str(value).strip() == '':
                if model is Organization and selected in (None, ALL_ORGANIZATIONS):
                    org_values.append(None)
                    continue
                if model in (Provider, SoftwareCube) and selected in (None, ALL_ORGANIZATIONS):
                    if cube_global_admin and model is SoftwareCube and selected == ALL_ORGANIZATIONS:
                        org_values.append(None)
                        continue
                    if cube_global_admin and model is SoftwareCube and selected is None:
                        return False, 'Импорт отменён: выберите организацию или режим «Все организации».'
                    if provider_superadmin and model is Provider:
                        return False, 'Импорт отменён: провайдер без организации доступен только супер-администратору.'
                    return False, 'Импорт отменён: выберите организацию для импортируемых записей.'
                value = selected
            try:
                number = Decimal(str(value))
                if not number.is_finite() or number not in organization_allowed_ids:
                    raise ValueError
            except (InvalidOperation, ValueError):
                return False, 'Импорт отменён: укажите доступную организацию для каждой строки.'
            org_values.append(int(number))
        if model in (Provider, SoftwareCube):
            if provider_superadmin or cube_global_admin:
                allowed_ids = organization_allowed_ids
            for value in org_values:
                if value is not None and value not in allowed_ids:
                    return False, 'Импорт отменён: укажите доступную организацию для каждой строки.'
        df = df[valid_columns].copy()
        df[scope_field] = org_values
        valid_columns = list(df.columns)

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

                if model is SoftwareCube and col_name == 'license_key':
                    cleaned = None if _is_na(raw) or raw == '' else str(raw)
                else:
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
                        f'не удалось привести значение к типу {column.type}'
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
                    if model is ChecklistTask and row_data.get('status') not in (None, 'Не начато', 'В работе', 'Выполнено'):
                        raise ValueError('Недопустимый статус задачи')
                    if model is WtwareConfig:
                        if row_data.get('server_port') is not None and not 1 <= row_data['server_port'] <= 65535:
                            raise ValueError('Недопустимый порт')
                    obj = model(**row_data)
                    db.session.add(obj)
                    if model is WtwareConfig:
                        from templates.wtware.profile_service import save_revision
                        db.session.flush()
                        save_revision(obj, get_current_user().id)
                created += 1
            except Exception as e:
                errors.append(f'Стр. {row_num}: запись не сохранена')
                skipped += 1

        # Финальный коммит — сохраняет всё, что прошло без ошибок
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return False, 'Ошибка сохранения файла в базе.'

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
        return False, 'Не удалось прочитать файл или сохранить записи.'


# ============================================================
# КОНКРЕТНЫЕ ЭКСПОРТЁРЫ
# ============================================================

EXPORT_COLUMNS = {
    Device: [
        'name', 'model', 'type', 'serial_number', 'mac_address',
        'ip_address', 'location', 'status', 'assigned_to', 'specifications',
    ],
    Provider: [
        'name', 'service_type', 'contract_number', 'contract_date',
        'ip_range', 'speed', 'price', 'contact_person', 'phone',
        'email', 'object_location', 'city', 'status', 'notes',
        'site', 'address', 'tm', 'legal_entity_site',
        'legal_entity_internet', 'payment_date', 'commercial_start',
        'lk_login', 'lk_email',
    ],
    SoftwareCube: [
        'name', 'software_type', 'license_type',
        'contract_number', 'contract_date', 'price', 'users_count',
        'support_contact', 'phone', 'email', 'object_location',
        'city', 'status', 'renewal_date', 'notes',
    ],
    Organization: [
        'name', 'type', 'inn', 'contact_person', 'phone',
        'email', 'address', 'notes',
    ],
    Todo: [
        'title', 'description', 'status', 'priority',
        'organization_id', 'start_date', 'due_date', 'is_completed',
    ],
    WtwareConfig: [
        'name', 'version', 'server_ip', 'server_port', 'screen_width',
        'screen_height', 'auto_start', 'network_drive', 'printer_config',
        'startup_script', 'shutdown_script', 'status', 'notes',
    ],
}


def scoped_export_query(data_type):
    model, ids, selected, global_access = excel_scope(data_type)
    if model is Provider:
        # Provider data includes account credentials: never export unassigned or
        # out-of-scope rows through the generic Excel endpoint.
        from templates.providers.providers import is_provider_superadmin, provider_organization_ids
        user = get_current_user()
        if is_provider_superadmin(user):
            ids = {org.id for org in Organization.query.all()}
            selected = ALL_ORGANIZATIONS
            global_access = True
        else:
            ids = provider_organization_ids(user)
            selected = session.get('current_org_id', user.organization_id if user else None)
            if selected not in (None, ALL_ORGANIZATIONS):
                try:
                    selected_id = int(selected)
                except (TypeError, ValueError):
                    abort(403)
                if selected_id not in ids:
                    abort(403)
                ids = {selected_id}
            if selected == ALL_ORGANIZATIONS:
                ids = provider_organization_ids(user)
            global_access = False
    elif model is SoftwareCube:
        from templates.providers.providers import is_provider_superadmin
        user = get_current_user()
        if is_provider_superadmin(user):
            selected = session.get('current_org_id', user.organization_id if user else None)
            if selected == ALL_ORGANIZATIONS:
                ids = {org.id for org in Organization.query.all()}
                global_access = True
            elif selected in (None, ''):
                ids = set()
                global_access = True
            else:
                try:
                    selected_id = int(selected)
                except (TypeError, ValueError):
                    abort(403)
                if selected_id not in ids:
                    abort(403)
                ids = {selected_id}
                global_access = False
        elif selected == ALL_ORGANIZATIONS:
            abort(403)
    field = model.id if model is Organization else model.organization_id
    predicate = field.in_(ids)
    if model is not Organization and global_access and selected in (None, ALL_ORGANIZATIONS):
        predicate |= field.is_(None)
    return model, model.query.filter(predicate)


def _is_provider_superadmin():
    from templates.providers.providers import is_provider_superadmin
    return is_provider_superadmin(get_current_user())


def export_any_type_to_exel(data_type):
    model, query = scoped_export_query(data_type)
    if model is ChecklistTask:
        return export_checklist_to_excel(query)
    columns = list(EXPORT_COLUMNS[model])
    if model is not Organization and 'organization_id' not in columns:
        columns.append('organization_id')
    return generate_export_filename(data_type), export_to_excel(model, columns, query)


# ============================================================
# ЭКСПОРТ ЧЕК-ЛИСТА (через ORM)
# ============================================================

def export_checklist_to_excel(query):
    """Экспорт чек-листа в Excel через ORM."""
    tasks = query.order_by(
        ChecklistTask.stage, ChecklistTask.task_number
    ).all()

    wb = Workbook()
    ws = wb.active
    ws.title = "Чек-лист открытия площадки"

    headers = [
        '№', 'Этап', 'Категория', 'Описание', 'Комментарий', 'Статус',
        'Плановая дата', 'Фактическая дата', 'Ответственный', 'Создано', 'organization_id',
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

        ws.cell(row=row_num, column=11, value=task.organization_id)

    for column in ws.columns:
        max_length = 0
        column_letter = column[0].column_letter
        for cell in column:
            if cell.data_type == 'f':
                cell.data_type = 's'
            if cell.value:
                max_length = max(max_length, len(str(cell.value)))
        ws.column_dimensions[column_letter].width = min(max_length + 2, 50)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    filename = (
        f"checklist_scandy_park_"
        f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    )
    return filename, output
