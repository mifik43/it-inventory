from datetime import datetime, date, time, timedelta
from flask import Blueprint, render_template, request, redirect, url_for, flash, session
from sqlalchemy import or_

from templates.base.database_helper import db
from templates.base.requirements import permissions_required
from templates.roles.permissions import Permissions
from models import Shift, User, WorkPattern, EmployeeStatus

bluprint_shifts_routes = Blueprint("shifts", __name__)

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
        return shift.user.username
    if shift.employee_name:
        return shift.employee_name
    return 'Без имени'

def get_all_employees():
    """
    Возвращает список сотрудников для выпадающих списков:
    зарегистрированные + свободные имена из смен/шаблонов.
    """
    result = []
    seen = set()

    # Зарегистрированные
    for u in User.query.filter_by(is_active=True).order_by(User.username).all():
        result.append({'id': f'user:{u.id}', 'user_id': u.id,
                       'name': u.username, 'label': u.username})
        seen.add(u.username.lower())

    # Свободные имена из смен
    for row in db.session.query(Shift.employee_name).filter(
        Shift.employee_name.isnot(None)
    ).distinct().all():
        if row.employee_name and row.employee_name.lower() not in seen:
            result.append({'id': f'ext:{row.employee_name}', 'user_id': None,
                           'name': row.employee_name, 'label': row.employee_name})
            seen.add(row.employee_name.lower())

    # Свободные имена из шаблонов
    for row in db.session.query(WorkPattern.employee_name).filter(
        WorkPattern.employee_name.isnot(None)
    ).distinct().all():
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

    current_org_id = session.get('current_org_id')

    # Смены за месяц
    shifts_q = Shift.query.filter(
        Shift.shift_date >= first_day,
        Shift.shift_date <= last_day,
    )
    if current_org_id:
        shifts_q = shifts_q.filter_by(organization_id=current_org_id)
    shifts = shifts_q.all()

    # Статусы за месяц
    statuses_q = EmployeeStatus.query.filter(
        EmployeeStatus.date_from <= last_day,
        EmployeeStatus.date_to >= first_day,
    )
    if current_org_id:
        statuses_q = statuses_q.filter_by(organization_id=current_org_id)
    statuses = statuses_q.all()

    # Карта дней
    days_data = {}

    for s in shifts:
        if not (first_day <= s.shift_date <= last_day):
            continue
        d = s.shift_date.day
        days_data.setdefault(d, {'shifts': [], 'statuses': []})
        name = s.user.username if s.user else (s.employee_name or '—')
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
        name = st.user.username if st.user else (st.employee_name or '—')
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
        employees=get_all_employees(),
        MONTH_NAMES=MONTH_NAMES,   # ← добавить
    )


# ============================================================
# ДОБАВЛЕНИЕ / УДАЛЕНИЕ СТАТУСОВ
# ============================================================

@bluprint_shifts_routes.route('/shifts/statuses/add', methods=['POST'])
@permissions_required([Permissions.shifts_manage])
def add_status():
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
    elif emp_raw.startswith('ext:'):
        employee_name = emp_raw.split(':', 1)[1].strip()
        if not employee_name:
            flash('Имя не указано', 'error')
            return redirect(request.referrer or url_for('shifts.calendar'))
    else:
        flash('Неверный формат сотрудника', 'error')
        return redirect(request.referrer or url_for('shifts.calendar'))

    current_org_id = session.get('current_org_id')
    if current_org_id == 'all' or not current_org_id:
        current_org_id = None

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
    status_obj = EmployeeStatus.query.get_or_404(status_id)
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
    current_org_id = session.get('current_org_id')

    # Фильтр по дате (по умолчанию — текущая неделя)
    date_from = request.args.get('date_from')
    date_to = request.args.get('date_to')

    query = Shift.query
    if current_org_id:
        query = query.filter_by(organization_id=current_org_id)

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
                           date_to=date_to)


# ============================================================
# ДОБАВЛЕНИЕ
# ============================================================

@bluprint_shifts_routes.route('/add_shift', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def add_shift():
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

        org_id = session.get('current_org_id')
        if org_id == 'all' or not org_id:
            org_id = None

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

    users = User.query.filter_by(is_active=True).order_by(User.username).all()
    return render_template('shifts/add_shift.html', users=users)


# ============================================================
# РЕДАКТИРОВАНИЕ
# ============================================================

@bluprint_shifts_routes.route('/edit_shift/<int:shift_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def edit_shift(shift_id):
    shift = Shift.query.get_or_404(shift_id)

    if request.method == 'POST':
        user_id = request.form.get('user_id')
        employee_name = (request.form.get('employee_name') or '').strip()

        if user_id and user_id.isdigit():
            shift.user_id = int(user_id)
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

    users = User.query.filter_by(is_active=True).order_by(User.username).all()
    return render_template('shifts/edit_shift.html', shift=shift, users=users)


# ============================================================
# УДАЛЕНИЕ
# ============================================================

@bluprint_shifts_routes.route('/delete_shift/<int:shift_id>')
@permissions_required([Permissions.shifts_manage])
def delete_shift(shift_id):
    shift = Shift.query.get_or_404(shift_id)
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

    shifts = Shift.query.filter(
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
    patterns = WorkPattern.query.order_by(WorkPattern.name).all()
    return render_template('shifts/patterns.html', patterns=patterns)


@bluprint_shifts_routes.route('/shifts/patterns/add', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def add_pattern():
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

        org_id = session.get('current_org_id')
        if org_id == 'all' or not org_id:
            org_id = None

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

    users = User.query.filter_by(is_active=True).order_by(User.username).all()
    return render_template('shifts/pattern_form.html', pattern=None, users=users)


@bluprint_shifts_routes.route('/shifts/patterns/<int:pattern_id>/edit', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def edit_pattern(pattern_id):
    pattern = WorkPattern.query.get_or_404(pattern_id)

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
            pattern.user_id = int(user_id)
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

    users = User.query.filter_by(is_active=True).order_by(User.username).all()
    return render_template('shifts/pattern_form.html', pattern=pattern, users=users)


@bluprint_shifts_routes.route('/shifts/patterns/<int:pattern_id>/delete', methods=['POST'])
@permissions_required([Permissions.shifts_manage])
def delete_pattern(pattern_id):
    pattern = WorkPattern.query.get_or_404(pattern_id)
    # Смены, созданные по этому шаблону, отвязываем (не удаляем)
    Shift.query.filter_by(pattern_id=pattern_id).update({'pattern_id': None})
    db.session.delete(pattern)
    db.session.commit()
    flash('Шаблон удалён (смены остались в графике)', 'success')
    return redirect(url_for('shifts.patterns_list'))


@bluprint_shifts_routes.route('/shifts/patterns/<int:pattern_id>/generate', methods=['GET', 'POST'])
@permissions_required([Permissions.shifts_manage])
def generate_pattern(pattern_id):
    pattern = WorkPattern.query.get_or_404(pattern_id)

    if request.method == 'POST':
        date_from = parse_date_value(request.form.get('date_from'))
        date_to = parse_date_value(request.form.get('date_to'))

        if not date_from or not date_to or date_from > date_to:
            flash('Проверьте период', 'error')
            return redirect(url_for('shifts.generate_pattern', pattern_id=pattern_id))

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
                existing_q = Shift.query.filter_by(shift_date=cur)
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