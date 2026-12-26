import os
import base64
import uuid
from datetime import datetime, date, timedelta
from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, jsonify, current_app, session, send_file, abort)
from sqlalchemy import desc, func, or_
from sqlalchemy.orm import joinedload, load_only
from templates.base.database_helper import db
from templates.base.list_pagination import list_page
from templates.base.requirements import login_required, permissions_required, permissions_required_all, get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions
from templates.base.legacy_scope import organization_predicate
from templates.base.private_images import jpeg_bytes, MAX_BYTES
from templates.organizations.organization_utils import get_user_visible_organizations, ALL_ORGANIZATIONS
from models import TimeTrackingEmployee, TimeTrackingDepartment, TimeRecord, Organization, User
from io import BytesIO
from calendar import monthrange
from openpyxl import Workbook
from templates.base.spreadsheet import force_text_formulas
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from openpyxl.utils import get_column_letter
from models import TimeAbsence, ABSENCE_CODES, ABSENCE_LABELS

bluprint_time_tracking = Blueprint('time_tracking', __name__, url_prefix='/time-tracking')


def visible_time_tracking_organizations():
    from templates.base.organization_utils import selected_organization_scope
    organizations, selected = selected_organization_scope()
    if selected == ALL_ORGANIZATIONS:
        return organizations, True, None
    return organizations, False, organizations[0].id if organizations else None


def employee_scope_query(organizations, all_access):
    query = TimeTrackingEmployee.query
    if all_access:
        return query
    org_ids = [org.id for org in organizations]
    if org_ids:
        return query.filter(TimeTrackingEmployee.organization_id.in_(org_ids))
    return query.filter(TimeTrackingEmployee.id == -1)


def visible_time_tracking_user_ids(organizations, all_access):
    if all_access:
        return None
    org_ids = [org.id for org in organizations]
    if not org_ids:
        return []
    profile_user_ids = db.session.query(TimeTrackingEmployee.user_id).filter(
        TimeTrackingEmployee.organization_id.in_(org_ids),
        TimeTrackingEmployee.user_id.isnot(None),
    )
    return [row[0] for row in db.session.query(User.id).filter(
        User.is_active.is_(True),
        or_(User.organization_id.in_(org_ids), User.id.in_(profile_user_ids)),
    ).all()]


def employee_form_values(current=None):
    """Проверяет поля карточки до начала изменений в ORM-объекте."""
    values = {
        'full_name': (request.form.get('full_name') or '').strip(),
        'position': (request.form.get('position') or '').strip(),
        'phone': (request.form.get('phone') or '').strip(),
        'site_name': (request.form.get('site_name') or '').strip(),
        'pin_code': (
            request.form.get('pin_code', '') or ''
        ).strip() or None,
    }
    limits = {
        'full_name': 200,
        'position': 100,
        'phone': 20,
        'site_name': 200,
        'pin_code': 10,
    }
    errors = []
    if not values['full_name']:
        errors.append('ФИО обязательно')
    for field, limit in limits.items():
        if values[field] and len(values[field]) > limit:
            errors.append(f'Поле «{field}» не должно превышать {limit} символов')
    if values['pin_code'] and not (values['pin_code'].isascii() and values['pin_code'].isdigit()):
        errors.append('PIN-код должен содержать только цифры')
    if errors:
        return None, errors
    return values, []

UPLOAD_FOLDER = 'static/uploads/time_tracking'
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


# ========== ВСПОМОГАТЕЛЬНЫЕ ==========

def save_base64_photo(data_url, prefix='photo'):
    """Сохраняет фото из base64 data URL. Возвращает путь или None."""
    if not data_url or ',' not in data_url or len(data_url) > MAX_BYTES * 2:
        return None
    try:
        header, b64 = data_url.split(',', 1)
        if header not in ('data:image/jpeg;base64', 'data:image/png;base64'):
            return None
        binary = base64.b64decode(b64, validate=True)
        if len(binary) > MAX_BYTES:
            return None
        image = jpeg_bytes(BytesIO(binary))
        filename = f"{prefix}_{uuid.uuid4().hex}.jpg"
        filepath = os.path.join(UPLOAD_FOLDER, filename)
        with open(filepath, 'xb') as f:
            f.write(image.getbuffer())
        return f"uploads/time_tracking/{filename}"
    except (ValueError, OSError):
        return None


def get_or_create_today_record(employee_id):
    """Возвращает запись за сегодня или None."""
    today = date.today()
    return TimeRecord.query.filter(organization_predicate(TimeRecord)).filter_by(employee_id=employee_id, work_date=today).first()


def scoped_employee_or_404(employee_id):
    organizations, all_access, _ = visible_time_tracking_organizations()
    return employee_scope_query(organizations, all_access).filter_by(id=employee_id).first_or_404()


def may_mark_employee(emp):
    actor = get_current_user()
    return emp.is_active and (emp.user_id == actor.id or
                              Permissions.time_tracking_manage in get_current_user_permissions())


def marking_employee_or_404(employee_id, lock=False):
    organizations, all_access, _ = visible_time_tracking_organizations()
    query = employee_scope_query(organizations, all_access).filter_by(id=employee_id)
    if lock:
        query = query.with_for_update()
    emp = query.first_or_404()
    if not may_mark_employee(emp):
        abort(403)
    return emp


def get_employee_site(emp):
    """Возвращает название площадки для сотрудника."""
    if emp.site_name:
        return emp.site_name
    if emp.organization:
        return emp.organization.name
    return 'Не указана'


# ========== КИОСК (отметка) ==========

@bluprint_time_tracking.route('/kiosk')
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def kiosk():
    """Экран киоска — сотрудники выбирают себя."""
    organizations, all_access, _ = visible_time_tracking_organizations()
    query = employee_scope_query(organizations, all_access)
    if all_access and request.args.get('organization_id', type=int):
        query = query.filter(TimeTrackingEmployee.organization_id == request.args.get('organization_id', type=int))
    user_ids = visible_time_tracking_user_ids(organizations, all_access)
    if user_ids is not None:
        query = query.filter(or_(TimeTrackingEmployee.is_active.is_(True),
                                 TimeTrackingEmployee.user_id.in_(user_ids)))
    else:
        query = query.filter_by(is_active=True)
    query = query.filter(TimeTrackingEmployee.is_active.is_(True))
    if Permissions.time_tracking_manage not in get_current_user_permissions():
        query = query.filter(TimeTrackingEmployee.user_id == get_current_user().id)
    employees = query.order_by(TimeTrackingEmployee.full_name).all()

    # Группируем по площадкам
    grouped = {}
    for e in employees:
        site = get_employee_site(e)
        grouped.setdefault(site, []).append(e)

    return render_template('time_tracking/kiosk.html', grouped=grouped, employees=employees)


@bluprint_time_tracking.route('/employee/<int:emp_id>')
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def employee_action(emp_id):
    """Страница отметки для сотрудника — приход или уход."""
    emp = marking_employee_or_404(emp_id)
    today_record = get_or_create_today_record(emp.id)

    # Определяем, что доступно: приход или уход
    action = 'check_in'
    if today_record:
        if today_record.check_in_at and not today_record.check_out_at:
            action = 'check_out'
        elif today_record.check_in_at and today_record.check_out_at:
            action = 'completed'

    return render_template('time_tracking/employee_action.html',
                           emp=emp,
                           record=today_record,
                           action=action,
                           site=get_employee_site(emp))


@bluprint_time_tracking.route('/employee/<int:emp_id>/check-in', methods=['POST'])
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def do_check_in(emp_id):
    """Приход на работу."""
    emp = marking_employee_or_404(emp_id, lock=True)
    photo_data = request.form.get('photo')
    comment = request.form.get('comment', '').strip()

    if not photo_data:
        return jsonify({'success': False, 'error': 'Фото обязательно'}), 400

    today = date.today()
    existing = TimeRecord.query.filter(organization_predicate(TimeRecord)).filter_by(employee_id=emp.id, work_date=today).first()
    if existing and existing.check_in_at:
        return jsonify({'success': False, 'error': 'Вы уже отметились сегодня'}), 400

    photo_path = save_base64_photo(photo_data, prefix=f'in_{emp.id}')
    if not photo_path:
        return jsonify({'success': False, 'error': 'Некорректное фото'}), 400

    record = existing or TimeRecord(employee_id=emp.id, work_date=today)
    record.site_name = get_employee_site(emp)
    record.organization_id = emp.organization_id
    record.check_in_at = datetime.now()
    record.check_in_photo = photo_path
    record.status = 'at_work'
    if comment:
        record.comment = comment

    if not existing:
        db.session.add(record)
    db.session.commit()

    return jsonify({
        'success': True,
        'message': f'{emp.full_name}, доброе утро! Отметка о приходе сохранена.',
        'time': record.check_in_at.strftime('%H:%M:%S')
    })


@bluprint_time_tracking.route('/employee/<int:emp_id>/check-out', methods=['POST'])
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def do_check_out(emp_id):
    """Уход с работы."""
    emp = marking_employee_or_404(emp_id, lock=True)
    photo_data = request.form.get('photo')
    comment = request.form.get('comment', '').strip()

    if not photo_data:
        return jsonify({'success': False, 'error': 'Фото обязательно'}), 400

    today = date.today()
    record = TimeRecord.query.filter(organization_predicate(TimeRecord)).filter_by(employee_id=emp.id, work_date=today).first()
    if not record or not record.check_in_at:
        return jsonify({'success': False, 'error': 'Сначала отметьте приход'}), 400
    if record.check_out_at:
        return jsonify({'success': False, 'error': 'Вы уже отметили уход'}), 400

    photo_path = save_base64_photo(photo_data, prefix=f'out_{emp.id}')
    if not photo_path:
        return jsonify({'success': False, 'error': 'Некорректное фото'}), 400
    record.check_out_at = datetime.now()
    record.check_out_photo = photo_path
    record.status = 'gone'
    if comment:
        record.comment = (record.comment or '') + f'\n[Уход] {comment}'

    db.session.commit()

    return jsonify({
        'success': True,
        'message': f'{emp.full_name}, до завтра! Отметка об уходе сохранена.',
        'time': record.check_out_at.strftime('%H:%M:%S')
    })


# ========== СПИСОК ЗАПИСЕЙ ==========

@bluprint_time_tracking.route('/')
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def index():
    """Главная: записи за сегодня, сгруппированные по площадкам."""
    today_str = request.args.get('date', date.today().strftime('%Y-%m-%d'))
    try:
        target_date = datetime.strptime(today_str, '%Y-%m-%d').date()
    except ValueError:
        target_date = date.today()

    organizations, all_access, _ = visible_time_tracking_organizations()
    scoped_employee_ids = employee_scope_query(organizations, all_access).with_entities(TimeTrackingEmployee.id)
    records = TimeRecord.query.filter(organization_predicate(TimeRecord),
        TimeRecord.work_date == target_date,
        TimeRecord.employee_id.in_(scoped_employee_ids),
    )\
        .join(TimeTrackingEmployee)\
        .order_by(TimeRecord.check_in_at.desc()).all()

    # Группируем по площадкам
    grouped = {}
    for r in records:
        site = r.site_name or 'Не указана'
        grouped.setdefault(site, []).append(r)

    # Статистика
    total = len(records)
    at_work = sum(1 for r in records if r.check_in_at and not r.check_out_at)
    gone = sum(1 for r in records if r.check_out_at)
    total_employees = employee_scope_query(organizations, all_access).filter_by(is_active=True).count()
    absent = max(0, total_employees - total)

    return render_template('time_tracking/index.html',
                           can_view_absences={Permissions.roles_manage, Permissions.time_tracking_manage}.issubset(get_current_user_permissions()),
                           grouped=grouped,
                           records=records,
                           target_date=target_date,
                           today=date.today(),
                           total=total, at_work=at_work, gone=gone, absent=absent)


@bluprint_time_tracking.route('/records')
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def records():
    """Все записи с фильтрами."""
    date_from = request.args.get('date_from')
    date_to = request.args.get('date_to')
    site_filter = request.args.get('site', '')
    emp_filter = request.args.get('employee_id', type=int)

    organizations, all_access, _ = visible_time_tracking_organizations()
    scoped_employee_ids = employee_scope_query(organizations, all_access).with_entities(TimeTrackingEmployee.id)
    query = TimeRecord.query.filter(organization_predicate(TimeRecord), TimeRecord.employee_id.in_(scoped_employee_ids))

    if date_from:
        try:
            d = datetime.strptime(date_from, '%Y-%m-%d').date()
            query = query.filter(TimeRecord.work_date >= d)
        except ValueError:
            pass
    if date_to:
        try:
            d = datetime.strptime(date_to, '%Y-%m-%d').date()
            query = query.filter(TimeRecord.work_date <= d)
        except ValueError:
            pass
    if site_filter:
        query = query.filter(TimeRecord.site_name == site_filter)
    if emp_filter:
        query = query.filter(TimeRecord.employee_id == emp_filter)

    pagination = list_page(query.options(joinedload(TimeRecord.employee).load_only(TimeTrackingEmployee.id, TimeTrackingEmployee.full_name)).order_by(
        desc(TimeRecord.work_date), desc(TimeRecord.check_in_at), desc(TimeRecord.id)), default_size=50)

    # Список площадок и сотрудников для фильтров
    sites = [row[0] for row in db.session.query(TimeRecord.site_name).filter(organization_predicate(TimeRecord),
        TimeRecord.employee_id.in_(scoped_employee_ids)
    ).distinct().all() if row[0]]
    employees = employee_scope_query(organizations, all_access).filter_by(is_active=True)\
        .options(load_only(TimeTrackingEmployee.id, TimeTrackingEmployee.full_name))\
        .order_by(TimeTrackingEmployee.full_name, TimeTrackingEmployee.id).all()

    return render_template('time_tracking/records.html',
                           records=pagination.items, pagination=pagination,
                           sites=sites,
                           employees=employees,
                           date_from=date_from, date_to=date_to,
                           site_filter=site_filter, emp_filter=emp_filter)


@bluprint_time_tracking.route('/site/<path:site_name>')
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def site_view(site_name):
    """Просмотр записей по конкретной площадке."""
    date_str = request.args.get('date', date.today().strftime('%Y-%m-%d'))
    try:
        target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        target_date = date.today()

    organizations, all_access, _ = visible_time_tracking_organizations()
    org_ids = [org.id for org in organizations]
    scoped_employee_ids = employee_scope_query(organizations, all_access).with_entities(TimeTrackingEmployee.id)
    records_list = TimeRecord.query.filter(organization_predicate(TimeRecord),
        TimeRecord.site_name == site_name, TimeRecord.work_date == target_date,
        TimeRecord.employee_id.in_(scoped_employee_ids),
    ).order_by(TimeRecord.check_in_at).all()

    employees = employee_scope_query(organizations, all_access).filter_by(is_active=True)\
        .filter((TimeTrackingEmployee.site_name == site_name) |
                (TimeTrackingEmployee.organization.has(Organization.name == site_name)))\
        .order_by(TimeTrackingEmployee.full_name).all()
    visible_site_names = {employee.site_name for employee in employees if employee.site_name}
    visible_site_names.update(employee.organization.name for employee in employees if employee.organization)
    if site_name not in visible_site_names:
        abort(404)

    return render_template('time_tracking/site_view.html',
                           site_name=site_name,
                           records=records_list,
                           employees=employees,
                           target_date=target_date)


# ========== СОТРУДНИКИ (CRUD) ==========

@bluprint_time_tracking.route('/employees')
@permissions_required([Permissions.time_tracking_manage])
def employees_list():
    organizations, all_access, selected_org_id = visible_time_tracking_organizations()
    if all_access:
        organizations = Organization.query.order_by(Organization.name).all()
    organization_ids = [org.id for org in organizations]
    can_manage_unassigned = (
        all_access
        and session.get('current_org_id') == ALL_ORGANIZATIONS
        and not request.args.get('organization_id', type=int)
    )
    departments = TimeTrackingDepartment.query.filter(
        TimeTrackingDepartment.organization_id.in_(organization_ids)
    ).order_by(TimeTrackingDepartment.name).all() if organization_ids else []
    organization_id = request.args.get('organization_id', type=int)
    department_id = request.args.get('department_id', type=int)
    search = request.args.get('q', '').strip()[:100]

    query = employee_scope_query(organizations, all_access)
    if organization_id and can_manage_unassigned:
        if organization_id not in {org.id for org in organizations}:
            abort(404)
        if organization_id not in {org.id for org in organizations}:
            abort(404)
        query = query.filter(or_(TimeTrackingEmployee.organization_id == organization_id,
                                 TimeTrackingEmployee.organization_id.is_(None)))
        departments = [d for d in departments if d.organization_id == organization_id]
    elif organization_id:
        if organization_id not in {org.id for org in organizations}:
            abort(404)
        query = query.filter(TimeTrackingEmployee.organization_id == organization_id)
        departments = [d for d in departments if d.organization_id == organization_id]
    elif selected_org_id:
        organization_id = selected_org_id
        query = query.filter(TimeTrackingEmployee.organization_id == selected_org_id)
        departments = [d for d in departments if d.organization_id == selected_org_id]
    if department_id:
        selected_department = next((d for d in departments if d.id == department_id), None)
        if not selected_department:
            abort(404)
        query = query.filter(TimeTrackingEmployee.department_id == department_id)
    if can_manage_unassigned:
        query = query.filter(or_(TimeTrackingEmployee.organization_id.in_(organization_ids),
                                 TimeTrackingEmployee.organization_id.is_(None))) if organization_ids else query.filter(TimeTrackingEmployee.organization_id.is_(None))
    else:
        query = query.filter(TimeTrackingEmployee.organization_id.in_(organization_ids)) if organization_ids else query.filter(TimeTrackingEmployee.id == -1)
    if search:
        pattern = f'%{search}%'
        query = query.filter(or_(TimeTrackingEmployee.full_name.ilike(pattern),
                                 TimeTrackingEmployee.position.ilike(pattern),
                                 TimeTrackingEmployee.phone.ilike(pattern)))
    employees = query.order_by(TimeTrackingEmployee.full_name).all()
    if all_access:
        if can_manage_unassigned:
            users_query = User.query.filter_by(is_active=True)
        else:
            profile_user_ids = db.session.query(TimeTrackingEmployee.user_id).filter(
                TimeTrackingEmployee.organization_id.in_(organization_ids),
                TimeTrackingEmployee.user_id.isnot(None),
            )
            users_query = User.query.filter(
                User.is_active.is_(True),
                or_(User.organization_id.in_(organization_ids), User.id.in_(profile_user_ids)),
            )
    elif organization_ids:
        profile_user_ids = db.session.query(TimeTrackingEmployee.user_id).filter(
            TimeTrackingEmployee.organization_id.in_(organization_ids),
            TimeTrackingEmployee.user_id.isnot(None),
        )
        users_query = User.query.filter(
            User.is_active.is_(True),
            or_(User.organization_id.in_(organization_ids), User.id.in_(profile_user_ids)),
        )
    else:
        users_query = User.query.filter(User.is_active.is_(True), User.id == -1)
    users = users_query.order_by(User.full_name, User.username).all()
    return render_template('time_tracking/employees.html',
                           can_view_absences={Permissions.roles_manage, Permissions.time_tracking_manage}.issubset(get_current_user_permissions()),
                           employees=employees, organizations=organizations, users=users,
                           departments=departments, selected_organization_id=organization_id,
                           selected_department_id=department_id, search=search)


@bluprint_time_tracking.route('/departments/add', methods=['POST'])
@permissions_required([Permissions.time_tracking_manage])
def add_department():
    organizations, _, selected_org_id = visible_time_tracking_organizations()
    name = request.form.get('name', '').strip()
    org_id = request.form.get('organization_id', type=int)
    if selected_org_id and org_id != selected_org_id:
        abort(403)
    organization = next((org for org in organizations if org.id == org_id), None)
    if not name or not organization or len(name) > 200:
        flash('Укажите название подразделения и организацию', 'error')
    elif TimeTrackingDepartment.query.filter_by(organization_id=org_id, name=name).first():
        flash('Такое подразделение уже существует в организации', 'error')
    else:
        db.session.add(TimeTrackingDepartment(name=name, organization_id=org_id))
        db.session.commit()
        flash('Подразделение добавлено', 'success')
    return redirect(url_for('time_tracking.employees_list'))


@bluprint_time_tracking.route('/departments/<int:department_id>/edit', methods=['POST'])
@permissions_required([Permissions.time_tracking_manage])
def edit_department(department_id):
    department = TimeTrackingDepartment.query.get_or_404(department_id)
    organizations, _, selected_org_id = visible_time_tracking_organizations()
    if department.organization_id not in {org.id for org in organizations} or (selected_org_id and department.organization_id != selected_org_id):
        abort(404)
    name = request.form.get('name', '').strip()
    duplicate = TimeTrackingDepartment.query.filter(
        TimeTrackingDepartment.organization_id == department.organization_id,
        TimeTrackingDepartment.name == name,
        TimeTrackingDepartment.id != department.id,
    ).first() if name else None
    if not name or len(name) > 200:
        flash('Название подразделения обязательно (не более 200 символов)', 'error')
    elif duplicate:
        flash('Такое подразделение уже существует в организации', 'error')
    else:
        department.name = name
        db.session.commit()
        flash('Подразделение переименовано', 'success')
    return redirect(url_for('time_tracking.employees_list'))


@bluprint_time_tracking.route('/departments/<int:department_id>/delete', methods=['POST'])
@permissions_required([Permissions.time_tracking_manage])
def delete_department(department_id):
    department = TimeTrackingDepartment.query.get_or_404(department_id)
    organizations, _, selected_org_id = visible_time_tracking_organizations()
    if department.organization_id not in {org.id for org in organizations} or (selected_org_id and department.organization_id != selected_org_id):
        abort(404)
    TimeTrackingEmployee.query.filter_by(department_id=department.id).update(
        {TimeTrackingEmployee.department_id: None}, synchronize_session=False
    )
    db.session.delete(department)
    db.session.commit()
    flash('Подразделение удалено; карточки сотрудников сохранены без подразделения', 'success')
    return redirect(url_for('time_tracking.employees_list'))


@bluprint_time_tracking.route('/employees/add', methods=['POST'])
@permissions_required([Permissions.time_tracking_manage])
def add_employee():
    organizations, all_access, selected_org_id = visible_time_tracking_organizations()
    values, errors = employee_form_values()
    if errors:
        for error in errors:
            flash(error, 'error')
        return redirect(url_for('time_tracking.employees_list'))
    full_name = values['full_name']

    org_id = request.form.get('organization_id')
    linked_user_id = request.form.get('user_id', type=int)
    if linked_user_id and TimeTrackingEmployee.query.filter_by(user_id=linked_user_id).first():
        flash('У этой учётной записи уже есть карточка сотрудника', 'error')
        return redirect(url_for('time_tracking.employees_list'))
    emp = TimeTrackingEmployee(
        full_name=full_name,
        position=values['position'],
        phone=values['phone'],
        organization_id=int(org_id) if org_id and org_id.isdigit() else None,
        user_id=linked_user_id,
        site_name=values['site_name'],
        pin_code=values['pin_code'],
        is_active=True,
    )
    if selected_org_id and emp.organization_id != selected_org_id:
        abort(403)
    if (emp.organization_id is None and not all_access) or (emp.organization_id is not None and emp.organization_id not in {org.id for org in organizations}):
        abort(404)
    if linked_user_id:
        visible_user_ids = visible_time_tracking_user_ids(organizations, all_access)
        if visible_user_ids is not None and linked_user_id not in visible_user_ids:
            abort(404)
        linked_user = User.query.filter_by(id=linked_user_id, is_active=True).first_or_404()
        linked_profile = TimeTrackingEmployee.query.filter_by(user_id=linked_user_id).first()
        linked_org_id = linked_user.organization_id or (linked_profile.organization_id if linked_profile else None)
        if ((not all_access and linked_org_id not in {org.id for org in organizations}) or
                (emp.organization_id and linked_org_id != emp.organization_id)):
            abort(404)
    department_id = request.form.get('department_id', type=int)
    department = db.session.get(TimeTrackingDepartment, department_id) if department_id else None
    if department_id and (not department or department.organization_id != emp.organization_id):
        flash('Подразделение должно относиться к выбранной организации', 'error')
        return redirect(url_for('time_tracking.employees_list'))
    emp.department_id = department.id if department else None
    db.session.add(emp)
    db.session.commit()
    flash(f'Сотрудник «{full_name}» добавлен', 'success')
    return redirect(url_for('time_tracking.employees_list'))


@bluprint_time_tracking.route('/employees/<int:emp_id>/edit', methods=['POST'])
@permissions_required([Permissions.time_tracking_manage])
def edit_employee(emp_id):
    organizations, all_access, selected_org_id = visible_time_tracking_organizations()
    employee = employee_scope_query(organizations, all_access).filter_by(id=emp_id).first_or_404()
    if selected_org_id and employee.organization_id != selected_org_id:
        abort(404)
    values, errors = employee_form_values(employee)
    if errors:
        for error in errors:
            flash(error, 'error')
        return redirect(url_for('time_tracking.employees_list'))
    emp = employee
    emp.full_name = values['full_name']
    emp.position = values['position']
    emp.phone = values['phone']
    org_id = request.form.get('organization_id')
    linked_user_id = request.form.get('user_id', type=int)
    duplicate = TimeTrackingEmployee.query.filter(TimeTrackingEmployee.user_id == linked_user_id,
        TimeTrackingEmployee.id != emp.id).first() if linked_user_id else None
    if duplicate:
        flash('У этой учётной записи уже есть карточка сотрудника', 'error')
        return redirect(url_for('time_tracking.employees_list'))
    emp.user_id = linked_user_id
    emp.organization_id = int(org_id) if org_id and org_id.isdigit() else None
    if (emp.organization_id is None and not all_access) or (emp.organization_id is not None and emp.organization_id not in {org.id for org in organizations}):
        abort(404)
    if selected_org_id and emp.organization_id != selected_org_id:
        abort(403)
    if linked_user_id:
        visible_user_ids = visible_time_tracking_user_ids(organizations, all_access)
        if visible_user_ids is not None and linked_user_id not in visible_user_ids:
            abort(404)
        linked_user = User.query.filter_by(id=linked_user_id, is_active=True).first_or_404()
        linked_profile = TimeTrackingEmployee.query.filter_by(user_id=linked_user_id).first()
        linked_org_id = linked_user.organization_id or (linked_profile.organization_id if linked_profile else None)
        if ((not all_access and linked_org_id not in {org.id for org in organizations}) or
                (emp.organization_id and linked_org_id != emp.organization_id)):
            abort(404)
    department_id = request.form.get('department_id', type=int)
    department = db.session.get(TimeTrackingDepartment, department_id) if department_id else None
    if department_id and (not department or department.organization_id != emp.organization_id):
        flash('Подразделение должно относиться к выбранной организации', 'error')
        return redirect(url_for('time_tracking.employees_list'))
    emp.department_id = department.id if department else None
    emp.site_name = values['site_name']
    if 'pin_code' in request.form:
        emp.pin_code = values['pin_code']
    emp.is_active = request.form.get('is_active') == 'on'
    db.session.commit()
    flash('Сотрудник обновлён', 'success')
    return redirect(url_for('time_tracking.employees_list'))


@bluprint_time_tracking.route('/employees/<int:emp_id>/delete', methods=['POST'])
@permissions_required([Permissions.time_tracking_manage])
def delete_employee(emp_id):
    organizations, all_access, selected_org_id = visible_time_tracking_organizations()
    emp = employee_scope_query(organizations, all_access).filter_by(id=emp_id).first_or_404()
    if selected_org_id and emp.organization_id != selected_org_id:
        abort(404)
    db.session.delete(emp)
    db.session.commit()
    flash('Сотрудник удалён', 'success')
    return redirect(url_for('time_tracking.employees_list'))

@bluprint_time_tracking.route('/export/monthly')
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def export_monthly():
    """Экспорт табеля за месяц в Excel со всеми улучшениями."""
    year = request.args.get('year', type=int) or date.today().year
    month = request.args.get('month', type=int) or date.today().month
    organizations, all_access, _ = visible_time_tracking_organizations()
    org_ids = [org.id for org in organizations]
    site_filter = request.args.get('site', '').strip()
    cell_format = request.args.get('format', 'hours')  # 'hours' или 'time'

    first_day = date(year, month, 1)
    days_in_month = monthrange(year, month)[1]
    last_day = date(year, month, days_in_month)

    # Сотрудники
    emp_query = employee_scope_query(organizations, all_access).filter_by(is_active=True)
    if site_filter:
        emp_query = emp_query.filter(
            (TimeTrackingEmployee.site_name == site_filter) |
            (TimeTrackingEmployee.organization.has(Organization.name == site_filter))
        )
    employees = emp_query.order_by(TimeTrackingEmployee.full_name).all()
    emp_ids = [e.id for e in employees]

    # Записи
    rec_query = TimeRecord.query.filter(organization_predicate(TimeRecord),
        TimeRecord.work_date >= first_day,
        TimeRecord.work_date <= last_day,
        TimeRecord.employee_id.in_(emp_ids),
    )
    records = rec_query.all()

    records_map = {}  # (emp_id, day) -> record
    for r in records:
        records_map[(r.employee_id, r.work_date.day)] = r

    # Отсутствия
    absences_map = get_absences_map(emp_ids, first_day, last_day)

    # Excel
    wb = Workbook()

    # ===== Стили =====
    bold = Font(bold=True)
    title_font = Font(bold=True, size=14)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    header_fill = PatternFill(start_color='D9E1F2', end_color='D9E1F2', fill_type='solid')
    weekend_fill = PatternFill(start_color='F2F2F2', end_color='F2F2F2', fill_type='solid')
    absence_fill = PatternFill(start_color='FFF2CC', end_color='FFF2CC', fill_type='solid')
    low_hours_fill = PatternFill(start_color='F8CBAD', end_color='F8CBAD', fill_type='solid')
    total_fill = PatternFill(start_color='E2EFDA', end_color='E2EFDA', fill_type='solid')
    thin = Side(border_style='thin', color='999999')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ==================================================
    # ЛИСТ 1: Табель
    # ==================================================
    ws = wb.active
    ws.title = f"Табель {month:02d}.{year}"

    total_cols = 4 + days_in_month + 1

    # Заголовок
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    tcell = ws.cell(row=1, column=1, value=f"Табель учёта рабочего времени за {month:02d}.{year}")
    tcell.font = title_font
    tcell.alignment = center

    if site_filter:
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
        tcell.value = f"Табель учёта рабочего времени — {site_filter} — {month:02d}.{year}"

    # Легенда
    legend_row = 2
    ws.cell(row=legend_row, column=1, value="Обозначения:")
    ws.cell(row=legend_row, column=1).font = bold
    ws.cell(row=legend_row, column=2, value="О — отпуск, Б — больничный, Н — неявка, К — командировка, В — доп. выходной")
    ws.merge_cells(start_row=legend_row, start_column=2, end_row=legend_row, end_column=total_cols)

    # Шапка
    header_row = 3
    headers = ['№', 'ФИО', 'Должность', 'Площадка'] + [str(d) for d in range(1, days_in_month + 1)] + ['Итого']
    for col, h in enumerate(headers, start=1):
        c = ws.cell(row=header_row, column=col, value=h)
        c.font = bold
        c.alignment = center
        c.fill = header_fill
        c.border = border

    # Данные
    row_idx = header_row + 1
    employee_totals = {}  # для сводного листа
    employee_sites = {}

    for i, emp in enumerate(employees, start=1):
        site = emp.site_name or (emp.organization.name if emp.organization else '')
        employee_sites[emp.id] = site

        ws.cell(row=row_idx, column=1, value=i).border = border
        ws.cell(row=row_idx, column=2, value=emp.full_name).border = border
        ws.cell(row=row_idx, column=3, value=emp.position or '').border = border
        ws.cell(row=row_idx, column=4, value=site).border = border

        total = 0
        work_days = 0
        for d in range(1, days_in_month + 1):
            cell = ws.cell(row=row_idx, column=4 + d)
            dt = date(year, month, d)
            is_weekend = dt.weekday() >= 5

            # Отсутствие?
            absence = absences_map.get((emp.id, dt))

            # Запись?
            rec = records_map.get((emp.id, d))

            if absence:
                cell.value = absence
                cell.alignment = center
                cell.border = border
                cell.fill = absence_fill
            elif rec and rec.check_in_at and rec.check_out_at:
                delta = rec.check_out_at - rec.check_in_at
                hours = round(delta.total_seconds() / 3600, 2)

                if cell_format == 'time':
                    cell.value = f"{rec.check_in_at.strftime('%H:%M')}–{rec.check_out_at.strftime('%H:%M')}"
                else:
                    cell.value = hours
                cell.alignment = center
                cell.border = border

                total += hours
                if hours > 0:
                    work_days += 1

                # Условное форматирование: < 6 часов
                if hours < 6:
                    cell.fill = low_hours_fill
                elif is_weekend:
                    cell.fill = weekend_fill
            elif rec and rec.check_in_at:
                cell.value = '?'
                cell.alignment = center
                cell.border = border
                cell.fill = absence_fill
            else:
                cell.value = ''
                cell.alignment = center
                cell.border = border
                if is_weekend:
                    cell.fill = weekend_fill

        tot_cell = ws.cell(row=row_idx, column=4 + days_in_month + 1, value=round(total, 2))
        tot_cell.font = bold
        tot_cell.alignment = center
        tot_cell.border = border
        tot_cell.fill = total_fill

        employee_totals[emp.id] = {'total': round(total, 2), 'days': work_days}
        row_idx += 1

    # Ширины
    ws.column_dimensions['A'].width = 5
    ws.column_dimensions['B'].width = 30
    ws.column_dimensions['C'].width = 20
    ws.column_dimensions['D'].width = 25
    for d in range(1, days_in_month + 1):
        ws.column_dimensions[get_column_letter(4 + d)].width = 8 if cell_format == 'time' else 5
    ws.column_dimensions[get_column_letter(4 + days_in_month + 1)].width = 10

    ws.freeze_panes = f'E{header_row + 1}'
    ws.auto_filter.ref = f"A{header_row}:{get_column_letter(total_cols)}{row_idx - 1}"

    # ==================================================
    # ЛИСТ 2: Сводка по площадкам
    # ==================================================
    ws2 = wb.create_sheet("Сводка по площадкам")

    ws2.merge_cells('A1:E1')
    c = ws2.cell(row=1, column=1, value=f"Сводка по площадкам за {month:02d}.{year}")
    c.font = title_font
    c.alignment = center

    headers2 = ['Площадка', 'Сотрудников', 'Рабочих дней', 'Всего часов', 'Среднее часов/сотрудник']
    for col, h in enumerate(headers2, start=1):
        c = ws2.cell(row=2, column=col, value=h)
        c.font = bold
        c.alignment = center
        c.fill = header_fill
        c.border = border

    # Группировка по площадкам
    sites_stats = {}
    for emp in employees:
        site = employee_sites.get(emp.id) or 'Не указана'
        if site not in sites_stats:
            sites_stats[site] = {'employees': 0, 'days': 0, 'hours': 0}
        sites_stats[site]['employees'] += 1
        t = employee_totals.get(emp.id, {'total': 0, 'days': 0})
        sites_stats[site]['days'] += t['days']
        sites_stats[site]['hours'] += t['total']

    r2 = 3
    for site, stat in sorted(sites_stats.items()):
        ws2.cell(row=r2, column=1, value=site).border = border
        ws2.cell(row=r2, column=2, value=stat['employees']).border = border
        ws2.cell(row=r2, column=3, value=stat['days']).border = border
        ws2.cell(row=r2, column=4, value=round(stat['hours'], 2)).border = border
        avg = round(stat['hours'] / stat['employees'], 2) if stat['employees'] else 0
        ws2.cell(row=r2, column=5, value=avg).border = border
        r2 += 1

    # Итого
    ws2.cell(row=r2, column=1, value="ИТОГО").font = bold
    ws2.cell(row=r2, column=2, value=sum(s['employees'] for s in sites_stats.values())).font = bold
    ws2.cell(row=r2, column=3, value=sum(s['days'] for s in sites_stats.values())).font = bold
    ws2.cell(row=r2, column=4, value=round(sum(s['hours'] for s in sites_stats.values()), 2)).font = bold
    for col in range(1, 6):
        ws2.cell(row=r2, column=col).fill = total_fill
        ws2.cell(row=r2, column=col).border = border

    ws2.column_dimensions['A'].width = 30
    ws2.column_dimensions['B'].width = 15
    ws2.column_dimensions['C'].width = 15
    ws2.column_dimensions['D'].width = 15
    ws2.column_dimensions['E'].width = 25

    # ==================================================
    # ЛИСТ 3: Детализация по дням (опционально)
    # ==================================================
    ws3 = wb.create_sheet("Сводка по сотрудникам")

    ws3.merge_cells('A1:F1')
    c = ws3.cell(row=1, column=1, value=f"Сводка по сотрудникам за {month:02d}.{year}")
    c.font = title_font
    c.alignment = center

    headers3 = ['ФИО', 'Площадка', 'Должность', 'Рабочих дней', 'Всего часов', 'Среднее часов/день']
    for col, h in enumerate(headers3, start=1):
        c = ws3.cell(row=2, column=col, value=h)
        c.font = bold
        c.alignment = center
        c.fill = header_fill
        c.border = border

    r3 = 3
    for emp in employees:
        site = employee_sites.get(emp.id) or ''
        t = employee_totals.get(emp.id, {'total': 0, 'days': 0})
        ws3.cell(row=r3, column=1, value=emp.full_name).border = border
        ws3.cell(row=r3, column=2, value=site).border = border
        ws3.cell(row=r3, column=3, value=emp.position or '').border = border
        ws3.cell(row=r3, column=4, value=t['days']).border = border
        ws3.cell(row=r3, column=5, value=t['total']).border = border
        avg = round(t['total'] / t['days'], 2) if t['days'] else 0
        ws3.cell(row=r3, column=6, value=avg).border = border
        r3 += 1

    ws3.column_dimensions['A'].width = 30
    ws3.column_dimensions['B'].width = 25
    ws3.column_dimensions['C'].width = 20
    ws3.column_dimensions['D'].width = 15
    ws3.column_dimensions['E'].width = 15
    ws3.column_dimensions['F'].width = 20

    # Отправка
    output = BytesIO()
    force_text_formulas(wb)
    wb.save(output)
    output.seek(0)

    filename = f"timesheet_{year}_{month:02d}"
    if site_filter:
        safe = ''.join(ch for ch in site_filter if ch.isalnum() or ch in ' _-')[:30].strip().replace(' ', '_')
        filename += f"_{safe}"
    filename += ".xlsx"

    return send_file(
        output,
        download_name=filename,
        as_attachment=True,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

def get_absences_map(employee_ids, first_day, last_day):
    """
    Возвращает словарь {(employee_id, day_date): code}, где code — буквенный код отсутствия.
    Если на один день несколько записей, берётся первая.
    """
    if not employee_ids:
        return {}
    absences = TimeAbsence.query.filter(
        TimeAbsence.employee_id.in_(employee_ids),
        TimeAbsence.date_from <= last_day,
        TimeAbsence.date_to >= first_day
    ).all()

    result = {}
    for a in absences:
        cur = max(a.date_from, first_day)
        end = min(a.date_to, last_day)
        code = ABSENCE_CODES.get(a.absence_type, '?')
        while cur <= end:
            key = (a.employee_id, cur)
            if key not in result:
                result[key] = code
            cur += timedelta(days=1)
    return result


@bluprint_time_tracking.route('/absences')
@permissions_required_all([Permissions.roles_manage, Permissions.time_tracking_manage])
def absences_list():
    """Отсутствия за месяц в выбранных организациях."""
    today = date.today()
    year = request.args.get('year', type=int) or today.year
    month = request.args.get('month', type=int) or today.month
    if not 1 <= month <= 12 or not 1 <= year <= 9999:
        abort(400)
    first_day = date(year, month, 1)
    last_day = date(year, month, monthrange(year, month)[1])

    organizations, all_access, _ = visible_time_tracking_organizations()
    scoped = employee_scope_query(organizations, all_access)
    absences = TimeAbsence.query.filter(
        TimeAbsence.employee_id.in_(scoped.with_entities(TimeTrackingEmployee.id)),
        TimeAbsence.date_from <= last_day,
        TimeAbsence.date_to >= first_day
    ).order_by(TimeAbsence.date_from.desc()).all()

    employees = scoped.filter_by(is_active=True)\
        .order_by(TimeTrackingEmployee.full_name).all()

    return render_template('time_tracking/absences.html',
                           absences=absences,
                           employees=employees,
                           absence_labels=ABSENCE_LABELS,
                           year=year, month=month,
                           first_day=first_day, last_day=last_day)


@bluprint_time_tracking.route('/absences/add', methods=['POST'])
@permissions_required_all([Permissions.roles_manage, Permissions.time_tracking_manage])
def add_absence():
    emp_id = request.form.get('employee_id', type=int)
    date_from_str = request.form.get('date_from')
    date_to_str = request.form.get('date_to')
    absence_type = request.form.get('absence_type')
    reason = request.form.get('reason', '').strip()

    if not emp_id or not date_from_str or not date_to_str or not absence_type:
        flash('Заполните обязательные поля', 'error')
        return redirect(url_for('time_tracking.absences_list'))

    employee = scoped_employee_or_404(emp_id)
    if not employee.is_active or absence_type not in ABSENCE_LABELS:
        abort(400)
    try:
        date_from = datetime.strptime(date_from_str, '%Y-%m-%d').date()
        date_to = datetime.strptime(date_to_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Неверный формат даты', 'error')
        return redirect(url_for('time_tracking.absences_list'))

    if date_to < date_from:
        flash('Дата окончания не может быть раньше даты начала', 'error')
        return redirect(url_for('time_tracking.absences_list'))

    user = get_current_user()
    abs_obj = TimeAbsence(
        employee_id=employee.id,
        date_from=date_from,
        date_to=date_to,
        absence_type=absence_type,
        reason=reason,
        created_by=user.id if user else None,
    )
    db.session.add(abs_obj)
    db.session.commit()
    flash('Отсутствие добавлено', 'success')
    return redirect(url_for('time_tracking.absences_list', year=date_from.year, month=date_from.month))


@bluprint_time_tracking.route('/absences/<int:absence_id>/delete', methods=['POST'])
@permissions_required_all([Permissions.roles_manage, Permissions.time_tracking_manage])
def delete_absence(absence_id):
    a = TimeAbsence.query.get_or_404(absence_id)
    scoped_employee_or_404(a.employee_id)
    db.session.delete(a)
    db.session.commit()
    flash('Отсутствие удалено', 'success')
    return redirect(url_for('time_tracking.absences_list'))


@bluprint_time_tracking.route('/employees/<int:emp_id>/absences')
@permissions_required_all([Permissions.roles_manage, Permissions.time_tracking_manage])
def employee_absences(emp_id):
    emp = scoped_employee_or_404(emp_id)
    absences = TimeAbsence.query.filter_by(employee_id=emp_id)\
        .order_by(TimeAbsence.date_from.desc()).all()
    return render_template('time_tracking/absences.html',
                           emp=emp, absences=absences,
                           absence_labels=ABSENCE_LABELS)


@bluprint_time_tracking.route('/export/monthly/pdf')
@permissions_required([Permissions.time_tracking_read, Permissions.time_tracking_manage])
def export_monthly_pdf():
    """Экспорт табеля за месяц в PDF."""
    year = request.args.get('year', type=int) or date.today().year
    month = request.args.get('month', type=int) or date.today().month
    site_filter = request.args.get('site', '').strip()
    cell_format = request.args.get('format', 'hours')

    first_day = date(year, month, 1)
    days_in_month = monthrange(year, month)[1]
    last_day = date(year, month, days_in_month)

    # Сотрудники
    organizations, all_access, _ = visible_time_tracking_organizations()
    emp_query = employee_scope_query(organizations, all_access).filter_by(is_active=True)
    if site_filter:
        emp_query = emp_query.filter(
            (TimeTrackingEmployee.site_name == site_filter) |
            (TimeTrackingEmployee.organization.has(Organization.name == site_filter))
        )
    employees = emp_query.order_by(TimeTrackingEmployee.full_name).all()
    emp_ids = [e.id for e in employees]

    # Записи
    rec_query = TimeRecord.query.filter(organization_predicate(TimeRecord),
        TimeRecord.work_date >= first_day,
        TimeRecord.work_date <= last_day,
        TimeRecord.employee_id.in_(emp_ids)
    )
    if site_filter:
        rec_query = rec_query.filter(TimeRecord.site_name == site_filter)
    records = rec_query.all()

    records_map = {(r.employee_id, r.work_date.day): r for r in records}
    absences_map = get_absences_map(emp_ids, first_day, last_day)

    # Готовим данные для шаблона
    table_data = []
    for emp in employees:
        row = {
            'name': emp.full_name,
            'position': emp.position or '',
            'site': emp.site_name or (emp.organization.name if emp.organization else ''),
            'days': [],
            'total': 0,
        }
        for d in range(1, days_in_month + 1):
            dt = date(year, month, d)
            is_weekend = dt.weekday() >= 5
            absence = absences_map.get((emp.id, dt))
            rec = records_map.get((emp.id, d))

            cell = {'day': d, 'weekend': is_weekend, 'value': '', 'class': ''}
            if absence:
                cell['value'] = absence
                cell['class'] = 'absence'
            elif rec and rec.check_in_at and rec.check_out_at:
                delta = rec.check_out_at - rec.check_in_at
                hours = round(delta.total_seconds() / 3600, 2)
                if cell_format == 'time':
                    cell['value'] = f"{rec.check_in_at.strftime('%H:%M')}–{rec.check_out_at.strftime('%H:%M')}"
                else:
                    cell['value'] = hours
                row['total'] += hours
                if hours < 6:
                    cell['class'] = 'low-hours'
            elif rec and rec.check_in_at:
                cell['value'] = '?'
                cell['class'] = 'absence'
            row['days'].append(cell)
        table_data.append(row)

    # Сводка по площадкам
    sites_stats = {}
    for row in table_data:
        site = row['site'] or 'Не указана'
        if site not in sites_stats:
            sites_stats[site] = {'employees': 0, 'hours': 0}
        sites_stats[site]['employees'] += 1
        sites_stats[site]['hours'] += row['total']

    month_names = ['', 'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
                   'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь']

    html = render_template('time_tracking/pdf_timesheet.html',
                           year=year, month=month,
                           month_name=month_names[month],
                           days_in_month=days_in_month,
                           employees=table_data,
                           sites_stats=sites_stats,
                           site_filter=site_filter,
                           cell_format=cell_format)

    from weasyprint import HTML, CSS

    styles = [CSS(filename=os.path.join(current_app.static_folder, 'css', name))
              for name in ('time_tracking/pdf_timesheet.css', 'utilities.css')]
    pdf = HTML(string=html).write_pdf(stylesheets=styles)

    filename = f"timesheet_{year}_{month:02d}"
    if site_filter:
        safe = ''.join(ch for ch in site_filter if ch.isalnum() or ch in ' _-')[:30].strip().replace(' ', '_')
        filename += f"_{safe}"
    filename += ".pdf"

    return send_file(
        BytesIO(pdf),
        download_name=filename,
        as_attachment=True,
        mimetype='application/pdf'
    )
