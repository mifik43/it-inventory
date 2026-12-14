from datetime import datetime, date, time, timedelta
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, send_file, abort
from sqlalchemy import or_

from templates.base.database_helper import db
from templates.base.requirements import permissions_required, get_current_user
from templates.organizations.organization_utils import get_user_visible_organizations, ALL_ORGANIZATIONS
from templates.roles.permissions import Permissions
from models import Shift, User, WorkPattern, EmployeeStatus, TimeTrackingEmployee, Organization
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

bluprint_shifts_routes = Blueprint("shifts", __name__)


def visible_shift_organizations():
    user = get_current_user()
    visible = get_user_visible_organizations(user) if user else []
    all_access = any(isinstance(org, dict) and org.get('id') == ALL_ORGANIZATIONS for org in visible)
    organizations = [org for org in visible if isinstance(org, Organization)]
    # Должно совпадать с приоритетом организации в контексте базового шаблона.
    active = request.cookies.get('current_org_id') or session.get('current_org_id')
    requested = request.args.get('organization_id', type=int)
    if active not in (None, '', ALL_ORGANIZATIONS):
        try:
            active_id = int(active)
        except (TypeError, ValueError):
            abort(403)
        if active_id not in {o.id for o in organizations}:
            abort(403)
        if requested and requested != active_id:
            abort(403)
        return [o for o in organizations if o.id == active_id], active_id
    if active == ALL_ORGANIZATIONS and not all_access:
        abort(403)
    if requested:
        selected = next((o for o in organizations if o.id == requested), None)
        if not selected:
            abort(404)
        return [selected], requested
    return organizations, None


def shifts_in_scope(organizations):
    org_ids = [org.id for org in organizations]
    if not org_ids:
        return Shift.query.filter(Shift.id == -1)
    # В существующих исторических записях organization_id не заполнен,
    # поэтому не исключаем их из графика для пользователя с доступом к сменам.
    return Shift.query.filter(or_(
        Shift.organization_id.in_(org_ids),
        Shift.organization_id.is_(None),
    ))


def calendar_shifts_in_scope(organizations):
    org_ids = [org.id for org in organizations]
    if not org_ids:
        return Shift.query.filter(Shift.id == -1)
    # Старые смены хранят только employee_name: user_id и organization_id пусты.
    # Включаем такие записи, иначе исторические графики остаются пустыми.
    legacy_user_ids = db.session.query(User.id).filter(User.organization_id.in_(org_ids))
    legacy_profile_user_ids = db.session.query(TimeTrackingEmployee.user_id).filter(
        TimeTrackingEmployee.organization_id.in_(org_ids),
        TimeTrackingEmployee.user_id.isnot(None),
    )
    legacy_employee_names = db.session.query(TimeTrackingEmployee.full_name).filter(
        TimeTrackingEmployee.organization_id.in_(org_ids),
        TimeTrackingEmployee.full_name.isnot(None),
    )
    legacy_user_names = db.session.query(User.full_name).filter(
        User.organization_id.in_(org_ids), User.full_name.isnot(None),
    )
    legacy_usernames = db.session.query(User.username).filter(
        User.organization_id.in_(org_ids), User.username.isnot(None),
    )
    return Shift.query.filter(or_(
        Shift.organization_id.in_(org_ids),
        (Shift.organization_id.is_(None) & Shift.employee_name.isnot(None)),
        (Shift.organization_id.is_(None) & Shift.user_id.in_(legacy_user_ids)),
        (Shift.organization_id.is_(None) & Shift.user_id.in_(legacy_profile_user_ids)),
        (Shift.organization_id.is_(None) & Shift.employee_name.in_(legacy_employee_names)),
        (Shift.organization_id.is_(None) & Shift.employee_name.in_(legacy_user_names)),
        (Shift.organization_id.is_(None) & Shift.employee_name.in_(legacy_usernames)),
    ))


def all_organizations_mode():
    return (
        (request.cookies.get('current_org_id') or session.get('current_org_id')) == ALL_ORGANIZATIONS
        and any(isinstance(item, dict) and item.get('id') == ALL_ORGANIZATIONS
                for item in get_user_visible_organizations(get_current_user()))
    )


def shift_scope_for_current_user():
    organizations, selected_org_id = visible_shift_organizations()
    active_org_id = request.cookies.get('current_org_id') or session.get('current_org_id')
    all_mode = active_org_id == ALL_ORGANIZATIONS and selected_org_id is None
    if all_mode:
        organizations = Organization.query.order_by(Organization.name).all()
    elif selected_org_id is None and not all_mode and active_org_id in (None, ''):
        organizations = []
    return organizations, selected_org_id


def scoped_shift_query_for_id(shift_id):
    organizations, _ = shift_scope_for_current_user()
    return shifts_in_scope(organizations).filter_by(id=shift_id).first_or_404()


def scoped_employee_choices(organizations):
    org_ids = [org.id for org in organizations]
    if not org_ids:
        return [], [], []
    profile_user_ids = db.session.query(TimeTrackingEmployee.user_id).filter(
        TimeTrackingEmployee.organization_id.in_(org_ids), TimeTrackingEmployee.user_id.isnot(None)
    )
    users = User.query.filter(
        User.is_active.is_(True),
        or_(User.organization_id.in_(org_ids), User.id.in_(profile_user_ids)),
    ).order_by(User.username).all()
    shifts = db.session.query(Shift.employee_name).filter(
        Shift.organization_id.in_(org_ids), Shift.employee_name.isnot(None)
    ).distinct().all()
    patterns = db.session.query(WorkPattern.employee_name).filter(
        WorkPattern.organization_id.in_(org_ids), WorkPattern.employee_name.isnot(None)
    ).distinct().all()
    return users, shifts, patterns

# ============================================================
# СТАТУСЫ СОТРУДНИКОВ
# ============================================================

STATUS_TYPES = [
    {'key': 'vacation',      'label': 'Отпуск',       'color': 'info',      'icon': 'bi-sun-fill'},
    {'key': 'business_trip', 'label': 'Командировка', 'color': 'primary',   'icon': 'bi-airplane-fill'},
    {'key': 'internship',    'label': 'Стажировка',   'color': 'warning',   'icon': 'bi-mortarboard-fill'},
    {'key': 'office',        'label': 'Офис',         'color': 'success',   'icon': 'bi-building-fill'},
    {'key': 'field',         'label': 'Выезд',        'color': 'secondary', 'icon': 'bi-geo-alt-fill'},
]

STATUS_MAP = {s['key']: s for s in STATUS_TYPES}

MONTH_NAMES = [
    '', 'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
    'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь',
]

# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ
# ============================================================

def parse_time(value):
    """'HH:MM' → time. None если пусто."""
    if not value:
        return None
    try:
        return datetime.strptime(value, '%H:%M').time()
    except (ValueError, TypeError):
        return None


def parse_date_value(value):
    """'YYYY-MM-DD' → date."""
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return None


def calc_hours(start_time, end_time):
    """Считает часы между двумя time. Учитывает переход через полночь."""
    if not start_time or not end_time:
        return None
    start_min = start_time.hour * 60 + start_time.minute
    end_min = end_time.hour * 60 + end_time.minute
    if end_min < start_min:
        # Ночная смена: 22:00 → 06:00
        end_min += 24 * 60
    return round((end_min - start_min) / 60, 2)


def get_shift_employee_name(shift):
    """Возвращает отображаемое имя сотрудника для смены."""
    if shift.user_id and shift.user:
        employee = TimeTrackingEmployee.query.filter_by(
            user_id=shift.user_id, organization_id=shift.organization_id
        ).first()
        return employee.full_name if employee else (shift.user.full_name or shift.user.username)
    if shift.employee_name:
        return shift.employee_name
    return 'Без имени'


def get_status_employee_name(status):
    if status.user:
        employee = TimeTrackingEmployee.query.filter_by(
            user_id=status.user_id, organization_id=status.organization_id
        ).first()
        return employee.full_name if employee else (status.user.full_name or status.user.username)
    return status.employee_name or '—'

def get_all_employees(organizations=None):
    """
    Возвращает список сотрудников для выпадающих списков:
    зарегистрированные + свободные имена из смен/шаблонов.
    """
    result = []
    seen = set()

    if organizations is None:
        organizations, _ = shift_scope_for_current_user()
    users, shift_names, pattern_names = scoped_employee_choices(organizations)

    # Зарегистрированные
    for u in users:
        result.append({'id': f'user:{u.id}', 'user_id': u.id,
                       'name': u.username, 'label': u.username})
        seen.add(u.username.lower())

    # Свободные имена из смен
    for row in shift_names:
        if row.employee_name and row.employee_name.lower() not in seen:
            result.append({'id': f'ext:{row.employee_name}', 'user_id': None,
                           'name': row.employee_name, 'label': row.employee_name})
            seen.add(row.employee_name.lower())

    # Свободные имена из шаблонов
    for row in pattern_names:
        if row.employee_name and row.employee_name.lower() not in seen:
            result.append({'id': f'ext:{row.employee_name}', 'user_id': None,
                           'name': row.employee_name, 'label': row.employee_name})
            seen.add(row.employee_name.lower())

    return result

# ============================================================
# КАЛЕНДАРЬ
# ============================================================

@bluprint_shifts_routes.route('/shifts/calendar')
@permissions_required([Permissions.shifts_read, Permissions.shifts_manage])
def calendar():
    today = date.today()
    year = request.args.get('year', type=int) or today.year
    month = request.args.get('month', type=int) or today.month

    # Проверка
    if month < 1: month, year = 12, year - 1
    if month > 12: month, year = 1, year + 1

    first_day = date(year, month, 1)
    if month == 12:
        next_month_first = date(year + 1, 1, 1)
    else:
        next_month_first = date(year, month + 1, 1)
    last_day = next_month_first - timedelta(days=1)

    organizations, _ = shift_scope_for_current_user()
    scoped_ids = [org.id for org in organizations]
    shifts_q = calendar_shifts_in_scope(organizations).filter(
        Shift.shift_date >= first_day,
        Shift.shift_date <= last_day,
    )
    shifts = shifts_q.all()

    # Статусы за месяц
    statuses_q = EmployeeStatus.query.filter(
        EmployeeStatus.date_from <= last_day,
        EmployeeStatus.date_to >= first_day,
    )
    statuses_q = statuses_q.filter(EmployeeStatus.organization_id.in_(scoped_ids)) if scoped_ids else statuses_q.filter(EmployeeStatus.id == -1)
    statuses = statuses_q.all()
    user_choices, _, _ = scoped_employee_choices(organizations)
    employees = [{'id': f'user:{u.id}', 'user_id': u.id, 'name': u.username, 'label': u.username}
                 for u in user_choices]
    known_names = {u.username.lower() for u in user_choices}
    for row in db.session.query(Shift.employee_name).filter(
            Shift.organization_id.in_(scoped_ids), Shift.employee_name.isnot(None)).distinct():
        if row.employee_name and row.employee_name.lower() not in known_names:
            employees.append({'id': f'ext:{row.employee_name}', 'user_id': None,
                              'name': row.employee_name, 'label': row.employee_name})
            known_names.add(row.employee_name.lower())

    # Карта дней
    days_data = {}

    for s in shifts:
        if not (first_day <= s.shift_date <= last_day):
            continue
        d = s.shift_date.day
        days_data.setdefault(d, {'shifts': [], 'statuses': []})
        name = get_shift_employee_name(s)
        days_data[d]['shifts'].append({
            'id': s.id,
            'name': name,
            'type': s.shift_type,
            'hours': s.hours,
            'start': s.start_time.strftime('%H:%M') if s.start_time else '',
            'end': s.end_time.strftime('%H:%M') if s.end_time else '',
        })

    for st in statuses:
        cur = max(st.date_from, first_day)
        end = min(st.date_to, last_day)
        name = get_status_employee_name(st)
        cfg = STATUS_MAP.get(st.status, {'label': st.status, 'color': 'secondary', 'icon': 'bi-circle'})
        while cur <= end:
            d = cur.day
            days_data.setdefault(d, {'shifts': [], 'statuses': []})
            days_data[d]['statuses'].append({
                'id': st.id,
                'name': name,
                'status': st.status,
                'label': cfg['label'],
                'color': cfg['color'],
                'icon': cfg['icon'],
                'date_from': st.date_from.strftime('%d.%m'),
                'date_to': st.date_to.strftime('%d.%m'),
                'comment': st.comment or '',
            })
            cur += timedelta(days=1)

    # Сетка по неделям (Monday = 0)
    weeks = []
    week = [None] * first_day.weekday()

    for d in range(1, last_day.day + 1):
        current = date(year, month, d)
        cell = {
            'day': d,
            'date': current,
            'is_today': current == today,
            'is_weekend': current.weekday() >= 5,
            'data': days_data.get(d, {'shifts': [], 'statuses': []}),
        }
        week.append(cell)
        if len(week) == 7:
            weeks.append(week)
            week = []
    if week:
        while len(week) < 7:
            week.append(None)
        weeks.append(week)

    # Соседние месяцы
    prev_month, prev_year = (12, year - 1) if month == 1 else (month - 1, year)
    next_month, next_year = (1, year + 1) if month == 12 else (month + 1, year)

    return render_template(
        'shifts/calendar.html',
        year=year, month=month,
        month_name=MONTH_NAMES[month],
        weeks=weeks,
        prev_year=prev_year, prev_month=prev_month,
        next_year=next_year, next_month=next_month,
        statuses=STATUS_TYPES,
        employees=employees,
        MONTH_NAMES=MONTH_NAMES,   # ← добавить
    )


# ============================================================
# ДОБАВЛЕНИЕ / УДАЛЕНИЕ СТАТУСОВ
# ============================================================

@bluprint_shifts_routes.route('/shifts/statuses/add', methods=['POST'])
@permissions_required([Permissions.shifts_manage])
def add_status():
    organizations, selected_org_id = shift_scope_for_current_user()
    emp_raw = request.form.get('employee', '')
    status_key = request.form.get('status', '')
    date_from = parse_date_value(request.form.get('date_from'))
    date_to = parse_date_value(request.form.get('date_to'))

    if not emp_raw:
        flash('Выберите сотрудника', 'error')
        return redirect(request.referrer or url_for('shifts.calendar'))

    if status_key not in STATUS_MAP:
        flash('Неверный тип статуса', 'error')
        return redirect(request.referrer or url_for('shifts.calendar'))

    if not date_from or not date_to or date_from > date_to:
        flash('Проверьте даты (с ≤ по)', 'error')
        return redirect(request.referrer or url_for('shifts.calendar'))

    # Парсим "user:5" или "ext:Иванов И.И."
    user_id = None
    employee_name = None
    if emp_raw.startswith('user:'):
        try:
            user_id = int(emp_raw.split(':', 1)[1])
        except (ValueError, IndexError):
            flash('Неверный формат сотрудника', 'error')
            return redirect(request.referrer or url_for('shifts.calendar'))
        scoped_ids = {org.id for org in organizations}
        user = User.query.filter(User.id == user_id, User.is_active.is_(True),
                                 User.organization_id.in_(scoped_ids)).first() if scoped_ids else None
        if not user:
            abort(404)
    elif emp_raw.startswith('ext:'):
        employee_name = emp_raw.split(':', 1)[1].strip()
        if not employee_name:
            flash('Имя не указано', 'error')
            return redirect(request.referrer or url_for('shifts.calendar'))
    else:
        flash('Неверный формат сотрудника', 'error')
        return redirect(request.referrer or url_for('shifts.calendar'))

    current_org_id = selected_org_id or (organizations[0].id if len(organizations) == 1 else None)
    if not current_org_id:
        flash('Выберите организацию перед добавлением статуса', 'error')
        return redirect(request.referrer or url_for('shifts.calendar'))

    try:
        status_obj = EmployeeStatus(
            user_id=user_id,
            employee_name=employee_name,
            status=status_key,
            date_from=date_from,
            date_to=date_to,
            comment=request.form.get('comment', '').strip(),
            organization_id=current_org_id,
        )
        db.session.add(status_obj)
        db.session.commit()
        flash(f'Статус «{STATUS_MAP[status_key]["label"]}» добавлен '
              f'({date_from.strftime("%d.%m")} – {date_to.strftime("%d.%m")})',
              'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка: {e}', 'error')

    # Возвращаемся в тот же месяц календаря
    return redirect(url_for('shifts.calendar',
                            year=date_from.year, month=date_from.month))


@bluprint_shifts_routes.route('/shifts/statuses/<int:status_id>/delete', methods=['POST'])
@permissions_required([Permissions.shifts_manage])
def delete_status(status_id):
    organizations, _ = shift_scope_for_current_user()
    org_ids = [org.id for org in organizations]
    status_obj = EmployeeStatus.query.filter(EmployeeStatus.organization_id.in_(org_ids)).filter_by(id=status_id).first_or_404() if org_ids else abort(404)
    try:
        db.session.delete(status_obj)
        db.session.commit()
        flash('Статус удалён', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка: {e}', 'error')
    return redirect(request.referrer or url_for('shifts.calendar'))

# ============================================================
# СПИСОК СМЕН
# ============================================================

@bluprint_shifts_routes.route('/shifts')
@permissions_required([Permissions.shifts_read, Permissions.shifts_manage])
def shifts_list():
    organizations, selected_org_id = shift_scope_for_current_user()

    # Фильтр по дате (по умолчанию — текущая неделя)
    date_from = request.args.get('date_from')
    date_to = request.args.get('date_to')

    query = shifts_in_scope(organizations)

    if date_from:
        d = parse_date_value(date_from)
        if d:
            query = query.filter(Shift.shift_date >= d)
    if date_to:
        d = parse_date_value(date_to)
        if d:
            query = query.filter(Shift.shift_date <= d)

    shifts = query.order_by(Shift.shift_date.desc(), Shift.start_time).all()

    return render_template('shifts/shifts.html',
                           shifts=shifts,
                           date_from=date_from,
                           date_to=date_to,
                           organizations=organizations,
                           selected_org_id=selected_org_id)


@bluprint_shifts_routes.route('/shifts/export.xlsx')
@permissions_required([Permissions.shifts_read, Permissions.shifts_manage])
def export_shifts_excel():
    """Export shifts within the requested date range and visible organization."""
    date_from_raw, date_to_raw = request.args.get('date_from'), request.args.get('date_to')
    date_from = parse_date_value(date_from_raw) if date_from_raw else None
    date_to = parse_date_value(date_to_raw) if date_to_raw else None
    if (date_from_raw and not date_from) or (date_to_raw and not date_to) or (date_from and date_to and date_from > date_to):
        abort(400, 'Некорректный период экспорта')
    organizations, _ = shift_scope_for_current_user()
    query = shifts_in_scope(organizations)
    if date_from:
        query = query.filter(Shift.shift_date >= date_from)
    if date_to:
        query = query.filter(Shift.shift_date <= date_to)
    shifts = query.order_by(Shift.shift_date, Shift.start_time, Shift.id).all()

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'График смен'
    sheet.append(['Дата', 'ФИО сотрудника', 'Должность', 'Организация', 'Тип смены',
                  'Начало', 'Окончание', 'Часы', 'Примечания'])
    for cell in sheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='244062')
        cell.alignment = Alignment(horizontal='center', vertical='center')
    for shift in shifts:
        employee = TimeTrackingEmployee.query.filter_by(
            user_id=shift.user_id, organization_id=shift.organization_id
        ).first() if shift.user_id else None
        org = shift.organization
        sheet.append([
            shift.shift_date,
            get_shift_employee_name(shift),
            employee.position if employee else '',
            org.name if org else '',
            shift.shift_type,
            shift.start_time.strftime('%H:%M') if shift.start_time else '',
            shift.end_time.strftime('%H:%M') if shift.end_time else '',
            shift.hours,
            shift.notes or '',
        ])
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in enumerate((14, 28, 24, 24, 18, 12, 12, 10, 42), start=1):
        from openpyxl.utils import get_column_letter
        sheet.column_dimensions[get_column_letter(column)].width = width
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name='grafik_smen.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ============================================================
# ДОБАВЛЕНИЕ
# ============================================================

@bluprint_shifts_routes.route('/add_shift', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def add_shift():
    organizations, selected_org_id = shift_scope_for_current_user()
    if selected_org_id is None and session.get('current_org_id') not in (None, '', ALL_ORGANIZATIONS):
        selected_org_id = int(session['current_org_id'])
    if selected_org_id is None:
        selected_org_id = organizations[0].id if len(organizations) == 1 else None
    if request.method == 'POST':
        # Кто работает: user_id или employee_name
        user_id = request.form.get('user_id')
        employee_name = (request.form.get('employee_name') or '').strip()

        # Если указан user_id — берём из списка, иначе — свободное имя
        if user_id and user_id.isdigit():
            user_id = int(user_id)
            employee_name = None
        else:
            user_id = None
            if not employee_name:
                flash('Укажите сотрудника или введите его имя', 'error')
                return redirect(url_for('shifts.add_shift'))

        shift_date = parse_date_value(request.form.get('shift_date'))
        if not shift_date:
            flash('Дата смены обязательна', 'error')
            return redirect(url_for('shifts.add_shift'))

        shift_type = request.form.get('shift_type', 'День')
        start_time = parse_time(request.form.get('start_time'))
        end_time = parse_time(request.form.get('end_time'))

        # Часы: либо из формы, либо авторасчёт
        hours_raw = request.form.get('hours')
        if hours_raw:
            try:
                hours = float(hours_raw)
            except ValueError:
                hours = calc_hours(start_time, end_time)
        else:
            hours = calc_hours(start_time, end_time)

        org_id = selected_org_id
        if not org_id and all_organizations_mode():
            org_id = request.form.get('organization_id', type=int)
            if org_id not in {org.id for org in organizations}:
                abort(403)
        if not org_id:
            flash('Выберите организацию перед созданием смены', 'error')
            return redirect(url_for('shifts.add_shift'))
        if user_id:
            profile = TimeTrackingEmployee.query.filter_by(user_id=user_id).first()
            user = User.query.filter(User.id == user_id, User.is_active.is_(True),
                                     User.organization_id == org_id).first()
            if not user and not (profile and profile.organization_id == org_id):
                abort(404)
        try:
            shift = Shift(
                user_id=user_id,
                employee_name=employee_name,
                shift_date=shift_date,
                shift_type=shift_type,
                start_time=start_time,
                end_time=end_time,
                hours=hours,
                notes=request.form.get('notes', '').strip(),
                organization_id=org_id,
            )
            db.session.add(shift)
            db.session.commit()
            flash('Смена добавлена', 'success')
            return redirect(url_for('shifts.shifts_list'))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка при добавлении: {e}', 'error')

    users, _, _ = scoped_employee_choices(organizations)
    return render_template('shifts/add_shift.html', users=users, organizations=organizations,
                           selected_org_id=selected_org_id)


# ============================================================
# РЕДАКТИРОВАНИЕ
# ============================================================

@bluprint_shifts_routes.route('/edit_shift/<int:shift_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def edit_shift(shift_id):
    organizations, _ = shift_scope_for_current_user()
    shift = shifts_in_scope(organizations).filter_by(id=shift_id).first_or_404()

    if request.method == 'POST':
        user_id = request.form.get('user_id')
        employee_name = (request.form.get('employee_name') or '').strip()

        if user_id and user_id.isdigit():
            linked_id = int(user_id)
            profile = TimeTrackingEmployee.query.filter_by(
                user_id=linked_id, organization_id=shift.organization_id
            ).first()
            user = User.query.filter(User.id == linked_id, User.is_active.is_(True),
                                     User.organization_id == shift.organization_id).first()
            if not user and not profile:
                abort(404)
            shift.user_id = linked_id
            shift.employee_name = None
        else:
            shift.user_id = None
            if not employee_name:
                flash('Укажите сотрудника или его имя', 'error')
                return redirect(url_for('shifts.edit_shift', shift_id=shift_id))
            shift.employee_name = employee_name

        new_date = parse_date_value(request.form.get('shift_date'))
        if new_date:
            shift.shift_date = new_date

        shift.shift_type = request.form.get('shift_type', shift.shift_type)
        shift.start_time = parse_time(request.form.get('start_time'))
        shift.end_time = parse_time(request.form.get('end_time'))

        hours_raw = request.form.get('hours')
        if hours_raw:
            try:
                shift.hours = float(hours_raw)
            except ValueError:
                shift.hours = calc_hours(shift.start_time, shift.end_time)
        else:
            shift.hours = calc_hours(shift.start_time, shift.end_time)

        shift.notes = request.form.get('notes', '').strip()

        try:
            db.session.commit()
            flash('Смена обновлена', 'success')
            return redirect(url_for('shifts.shifts_list'))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка: {e}', 'error')

    users, _, _ = scoped_employee_choices(organizations)
    return render_template('shifts/edit_shift.html', shift=shift, users=users)


# ============================================================
# УДАЛЕНИЕ
# ============================================================

@bluprint_shifts_routes.route('/delete_shift/<int:shift_id>')
@permissions_required([Permissions.shifts_manage])
def delete_shift(shift_id):
    shift = scoped_shift_query_for_id(shift_id)
    try:
        db.session.delete(shift)
        db.session.commit()
        flash('Смена удалена', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка: {e}', 'error')
    return redirect(url_for('shifts.shifts_list'))


# ============================================================
# СТАТИСТИКА (часы за период по сотруднику)
# ============================================================

@bluprint_shifts_routes.route('/shifts/stats')
@permissions_required([Permissions.shifts_read, Permissions.shifts_manage])
def shifts_stats():
    date_from = parse_date_value(request.args.get('date_from')) or date.today().replace(day=1)
    date_to = parse_date_value(request.args.get('date_to')) or date.today()

    organizations, _ = shift_scope_for_current_user()
    shifts = shifts_in_scope(organizations).filter(
        Shift.shift_date >= date_from,
        Shift.shift_date <= date_to,
    ).all()

    # Группировка по сотруднику (учётка + свободное имя)
    stats = {}
    for s in shifts:
        key = s.user_id if s.user_id else f'ext:{s.employee_name}'
        name = get_shift_employee_name(s)
        if key not in stats:
            stats[key] = {'name': name, 'days': 0, 'hours': 0.0, 'shifts': 0}
        stats[key]['shifts'] += 1
        stats[key]['days'] += 1
        stats[key]['hours'] += s.hours or 0

    stats_list = sorted(stats.values(), key=lambda x: -x['hours'])

    return render_template('shifts/stats.html',
                           stats=stats_list,
                           date_from=date_from,
                           date_to=date_to,
                           total_hours=sum(s['hours'] for s in stats_list),
                           total_shifts=len(shifts))

# ============================================================
# ШАБЛОНЫ ГРАФИКОВ РАБОТЫ
# ============================================================

@bluprint_shifts_routes.route('/shifts/patterns')
@permissions_required([Permissions.shifts_read, Permissions.shifts_manage])
def patterns_list():
    organizations, _ = shift_scope_for_current_user()
    org_ids = [org.id for org in organizations]
    if all_organizations_mode() and not request.args.get('organization_id', type=int):
        patterns = WorkPattern.query.order_by(WorkPattern.name).all()
    else:
        patterns = WorkPattern.query.filter(WorkPattern.organization_id.in_(org_ids)).order_by(WorkPattern.name).all() if org_ids else []
    return render_template('shifts/patterns.html', patterns=patterns)


@bluprint_shifts_routes.route('/shifts/patterns/add', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def add_pattern():
    organizations, selected_org_id = shift_scope_for_current_user()
    if selected_org_id is None and session.get('current_org_id') not in (None, '', ALL_ORGANIZATIONS):
        selected_org_id = int(session['current_org_id'])
    if selected_org_id is None:
        selected_org_id = organizations[0].id if len(organizations) == 1 else None
    if request.method == 'POST':
        try:
            work_days = int(request.form.get('work_days', 2))
            rest_days = int(request.form.get('rest_days', 2))
        except ValueError:
            flash('Количество дней — только число', 'error')
            return redirect(url_for('shifts.add_pattern'))

        if work_days < 1 or rest_days < 0:
            flash('Рабочих дней ≥ 1, выходных ≥ 0', 'error')
            return redirect(url_for('shifts.add_pattern'))

        name = (request.form.get('name') or '').strip()
        if not name:
            flash('Название обязательно', 'error')
            return redirect(url_for('shifts.add_pattern'))

        start_date = parse_date_value(request.form.get('start_date'))
        if not start_date:
            flash('Дата начала цикла обязательна', 'error')
            return redirect(url_for('shifts.add_pattern'))

        # Кому
        user_id = request.form.get('user_id')
        employee_name = (request.form.get('employee_name') or '').strip()
        if user_id and user_id.isdigit():
            user_id_val = int(user_id)
            employee_name_val = None
        else:
            user_id_val = None
            if not employee_name:
                flash('Укажите сотрудника или его имя', 'error')
                return redirect(url_for('shifts.add_pattern'))
            employee_name_val = employee_name

        org_id = selected_org_id or (organizations[0].id if len(organizations) == 1 else None)
        if not org_id and all_organizations_mode():
            org_id = request.form.get('organization_id', type=int)
            if org_id not in {org.id for org in organizations}:
                abort(403)
        if not org_id:
            flash('Выберите организацию перед созданием шаблона', 'error')
            return redirect(url_for('shifts.add_pattern'))
        requested_org_id = request.form.get('organization_id', type=int)
        if requested_org_id:
            if requested_org_id not in {org.id for org in organizations}:
                abort(403)
            if selected_org_id and requested_org_id != selected_org_id:
                abort(403)
            org_id = requested_org_id
        if user_id_val:
            profile = TimeTrackingEmployee.query.filter_by(
                user_id=user_id_val, organization_id=org_id
            ).first()
            user = User.query.filter(User.id == user_id_val, User.is_active.is_(True),
                                     User.organization_id == org_id).first()
            if not user and not profile:
                abort(404)

        pattern = WorkPattern(
            name=name,
            description=request.form.get('description', '').strip(),
            work_days=work_days,
            rest_days=rest_days,
            start_date=start_date,
            shift_type=request.form.get('shift_type', 'День'),
            start_time=parse_time(request.form.get('start_time')),
            end_time=parse_time(request.form.get('end_time')),
            user_id=user_id_val,
            employee_name=employee_name_val,
            organization_id=org_id,
            is_active=True,
        )
        db.session.add(pattern)
        db.session.commit()
        flash(f'Шаблон «{pattern.name}» создан', 'success')
        return redirect(url_for('shifts.patterns_list'))

    users, _, _ = scoped_employee_choices(organizations)
    return render_template('shifts/pattern_form.html', pattern=None, users=users,
                           organizations=organizations, selected_org_id=selected_org_id)


@bluprint_shifts_routes.route('/shifts/patterns/<int:pattern_id>/edit', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def edit_pattern(pattern_id):
    organizations, _ = shift_scope_for_current_user()
    org_ids = [org.id for org in organizations]
    pattern_query = WorkPattern.query.filter(WorkPattern.organization_id.in_(org_ids)) if org_ids else WorkPattern.query.filter(WorkPattern.id == -1)
    pattern = pattern_query.filter_by(id=pattern_id).first_or_404()

    if request.method == 'POST':
        pattern.name = (request.form.get('name') or pattern.name).strip()
        pattern.description = request.form.get('description', '').strip()
        try:
            pattern.work_days = int(request.form.get('work_days', pattern.work_days))
            pattern.rest_days = int(request.form.get('rest_days', pattern.rest_days))
        except ValueError:
            pass
        new_start = parse_date_value(request.form.get('start_date'))
        if new_start:
            pattern.start_date = new_start
        pattern.shift_type = request.form.get('shift_type', pattern.shift_type)
        pattern.start_time = parse_time(request.form.get('start_time'))
        pattern.end_time = parse_time(request.form.get('end_time'))

        user_id = request.form.get('user_id')
        employee_name = (request.form.get('employee_name') or '').strip()
        if user_id and user_id.isdigit():
            linked_id = int(user_id)
            profile = TimeTrackingEmployee.query.filter_by(user_id=linked_id).first()
            user = User.query.filter(User.id == linked_id, User.is_active.is_(True)).first()
            if not user or (profile and profile.organization_id != pattern.organization_id) or (
                    not profile and user.organization_id != pattern.organization_id):
                abort(404)
            pattern.user_id = linked_id
            pattern.employee_name = None
        elif employee_name:
            pattern.user_id = None
            pattern.employee_name = employee_name

        pattern.is_active = request.form.get('is_active') == 'on'

        try:
            db.session.commit()
            flash('Шаблон обновлён', 'success')
            return redirect(url_for('shifts.patterns_list'))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка: {e}', 'error')

    users, _, _ = scoped_employee_choices(organizations)
    return render_template('shifts/pattern_form.html', pattern=pattern, users=users,
                           organizations=organizations, selected_org_id=pattern.organization_id)


@bluprint_shifts_routes.route('/shifts/patterns/<int:pattern_id>/delete', methods=['POST'])
@permissions_required([Permissions.shifts_manage])
def delete_pattern(pattern_id):
    organizations, _ = shift_scope_for_current_user()
    org_ids = [org.id for org in organizations]
    pattern_query = WorkPattern.query.filter(WorkPattern.organization_id.in_(org_ids)) if org_ids else WorkPattern.query.filter(WorkPattern.id == -1)
    pattern = pattern_query.filter_by(id=pattern_id).first_or_404()
    # Смены, созданные по этому шаблону, отвязываем (не удаляем)
    Shift.query.filter_by(pattern_id=pattern_id).update({'pattern_id': None})
    db.session.delete(pattern)
    db.session.commit()
    flash('Шаблон удалён (смены остались в графике)', 'success')
    return redirect(url_for('shifts.patterns_list'))


@bluprint_shifts_routes.route('/shifts/patterns/<int:pattern_id>/generate', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def generate_pattern(pattern_id):
    organizations, _ = shift_scope_for_current_user()
    org_ids = [org.id for org in organizations]
    pattern = WorkPattern.query.filter(WorkPattern.organization_id.in_(org_ids)).filter_by(id=pattern_id).first_or_404() if org_ids else abort(404)

    if request.method == 'POST':
        date_from = parse_date_value(request.form.get('date_from'))
        date_to = parse_date_value(request.form.get('date_to'))

        if not date_from or not date_to or date_from > date_to:
            flash('Проверьте период', 'error')
            return redirect(url_for('shifts.generate_pattern', pattern_id=pattern_id))

        if pattern.user_id:
            profile = TimeTrackingEmployee.query.filter_by(user_id=pattern.user_id).first()
            user = User.query.filter(User.id == pattern.user_id, User.is_active.is_(True)).first()
            if not user or (profile and profile.organization_id != pattern.organization_id) or (
                    not profile and user.organization_id != pattern.organization_id):
                abort(404)

        overwrite = request.form.get('overwrite') == '1'
        period = pattern.work_days + pattern.rest_days
        if period <= 0:
            flash('Некорректный шаблон (цикл ≤ 0)', 'error')
            return redirect(url_for('shifts.patterns_list'))

        created = 0
        skipped = 0
        overwritten = 0

        cur = date_from
        while cur <= date_to:
            days_since_start = (cur - pattern.start_date).days
            if days_since_start < 0:
                cur += timedelta(days=1)
                continue

            pos = days_since_start % period
            is_work_day = pos < pattern.work_days

            if is_work_day:
                # Проверяем, есть ли уже смена у этого человека в этот день
                existing_q = Shift.query.filter_by(shift_date=cur, organization_id=pattern.organization_id)
                if pattern.user_id:
                    existing_q = existing_q.filter_by(user_id=pattern.user_id)
                elif pattern.employee_name:
                    existing_q = existing_q.filter_by(employee_name=pattern.employee_name)

                existing = existing_q.first()

                if existing:
                    if overwrite:
                        # Обновляем существующую
                        existing.shift_type = pattern.shift_type
                        existing.start_time = pattern.start_time
                        existing.end_time = pattern.end_time
                        existing.hours = calc_hours(pattern.start_time, pattern.end_time)
                        existing.pattern_id = pattern.id
                        overwritten += 1
                    else:
                        skipped += 1
                else:
                    shift = Shift(
                        user_id=pattern.user_id,
                        employee_name=pattern.employee_name,
                        shift_date=cur,
                        shift_type=pattern.shift_type,
                        start_time=pattern.start_time,
                        end_time=pattern.end_time,
                        hours=calc_hours(pattern.start_time, pattern.end_time),
                        notes=f'Автогенерация: {pattern.name}',
                        organization_id=pattern.organization_id,
                        pattern_id=pattern.id,
                    )
                    db.session.add(shift)
                    created += 1

            cur += timedelta(days=1)

        try:
            db.session.commit()
            msg = f'Создано смен: {created}, пропущено: {skipped}'
            if overwrite:
                msg += f', обновлено: {overwritten}'
            flash(msg, 'success')
            return redirect(url_for('shifts.shifts_list'))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка генерации: {e}', 'error')

    return render_template('shifts/generate_form.html', pattern=pattern)


@bluprint_shifts_routes.route('/shifts/patterns/<int:pattern_id>/clear', methods=['POST'])
@permissions_required([Permissions.shifts_manage])
def clear_pattern_shifts(pattern_id):
    """Удалить все смены, созданные по этому шаблону."""
    pattern = WorkPattern.query.get_or_404(pattern_id)
    deleted = Shift.query.filter_by(pattern_id=pattern_id).delete()
    db.session.commit()
    flash(f'Удалено смен, созданных по шаблону: {deleted}', 'success')
    return redirect(url_for('shifts.patterns_list'))