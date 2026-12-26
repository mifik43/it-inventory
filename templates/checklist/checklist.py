import re
from datetime import datetime, date

from flask import (Blueprint, render_template, request, redirect,
                   url_for, flash, jsonify, send_file, session)

from templates.base.database_helper import db
from templates.base.requirements import (login_required as req_login_required, permissions_required,
                                         get_current_user_permissions)
from templates.roles.permissions import Permissions
from templates.base.legacy_scope import organization_predicate, scoped_query, scoped_row, creation_organization
from templates.base.organization_utils import selected_organization_scope, ALL_ORGANIZATIONS
from .estimate import estimate_rows
from models import ChecklistEstimate, ChecklistTask, ChecklistHistory, User, Shift, WorkPattern
from sqlalchemy import func, desc


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ (ДО маршрутов!)
# ============================================================

def parse_date_value(value):
    """'YYYY-MM-DD' → date, пустая строка/None → None."""
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return None


def get_all_employees():
    """
    Сотрудники для выпадающих списков:
    - зарегистрированные пользователи
    - свободные имена из смен (employee_name)
    - свободные имена из шаблонов графиков
    """
    result = []
    seen = set()

    for u in scoped_query(User).filter_by(is_active=True).order_by(User.username).all():
        label = u.username
        if u.full_name:
            label = f"{u.username} ({u.full_name})"
        result.append({'value': u.username, 'label': label})
        seen.add(u.username.lower())

    for row in db.session.query(Shift.employee_name).filter(
        organization_predicate(Shift), Shift.employee_name.isnot(None)
    ).distinct().all():
        name = (row.employee_name or '').strip()
        if name and name.lower() not in seen:
            result.append({'value': name, 'label': f'{name} (без учётки)'})
            seen.add(name.lower())

    for row in db.session.query(WorkPattern.employee_name).filter(
        organization_predicate(WorkPattern), WorkPattern.employee_name.isnot(None)
    ).distinct().all():
        name = (row.employee_name or '').strip()
        if name and name.lower() not in seen:
            result.append({'value': name, 'label': f'{name} (без учётки)'})
            seen.add(name.lower())

    result.sort(key=lambda x: x['label'].lower())
    return result


def get_all_categories():
    """
    Уникальные категории из существующих задач + стандартные.
    Используется в выпадающих списках при создании/редактировании.
    """
    default_categories = [
        'Интернет',
        'Закупка',
        'Подрядчик',
        'Сервисы',
        'Честный знак',
        'Карусель',
        'Сеть',
        'Видеонаблюдение',
        'Звуковое сопровождение',
        'Кассовая зона',
        'Кассовая зона кафе/бара',
    ]

    rows = db.session.query(ChecklistTask.category).filter(
        organization_predicate(ChecklistTask), ChecklistTask.category.isnot(None),
        ChecklistTask.category != '',
    ).distinct().all()

    existing = {r.category for r in rows if r.category}

    return sorted(set(default_categories) | existing)


def _read_form_field(form, field_name, custom_field_name=None):
    """
    Читает поле из формы с поддержкой «__custom__»:
    если выбрано __custom__ — берётся значение из custom_field_name.
    """
    value = (form.get(field_name) or '').strip()
    if value == '__custom__' and custom_field_name:
        value = (form.get(custom_field_name) or '').strip()
    return value or None


# ============================================================
# BLUEPRINT
# ============================================================

bluprint_checklist_routes = Blueprint(
    'checklist', __name__, template_folder='templates'
)


# ============================================================
# Инициализация таблиц и начальных данных
# ============================================================

def init_checklist_db():
    """Создаёт таблицы, если их нет (вызывается из app.py)."""
    db.create_all()


def import_initial_checklist_data():
    """Импортирует начальные данные, если таблица пуста."""
    if ChecklistTask.query.first() is not None:
        return

    checklist_data = [
        {"stage": "Договора/подрядчик/закупки", "task": "Интернет", "task_number": "1", "description": "Сбор данных о провайдерах в ТЦ", "comment": "Можно узнать напрямую в ТЦ список провайдеров, которые к ним заходят", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Интернет", "task_number": "1.1", "description": "Запрос КП от провайдеров - формирование сравнительной таблицы", "comment": "Сравнительная таблица на случай обоснования выбора (скорость, сумма)", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Интернет", "task_number": "1.2", "description": "Подпись договора на подключение к сети", "comment": "", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Интернет", "task_number": "1.3", "description": "Получение данных о подключении (адресация)", "comment": "Данные заносим в Passwork", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Интернет", "task_number": "1.4", "description": "Внесение данных в общую таблицу по провайдерам на объектах", "comment": "", "status": "В работе"},
        {"stage": "Договора/подрядчик/закупки", "task": "Интернет", "task_number": "1.5", "description": "Контроль подключения на объекте", "comment": "Вывод кабеля в планируемой зоне коммутационного шкафа", "status": "Выполнено"},

        {"stage": "Договора/подрядчик/закупки", "task": "Закупка", "task_number": "2", "description": "Запрос плана расстановки видеонаблюдения и звука", "comment": "Запрашиваем у архитекторов (проектировщиков)", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Закупка", "task_number": "2.1", "description": "Формирование первой закупки", "comment": "Коммутационный шкаф, роутер, камеры, видеорегистратор, усилитель, колонки, МФУ", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Закупка", "task_number": "2.2", "description": "Формирование второй закупки", "comment": "Оборудование после определения с подрядчиком", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Закупка", "task_number": "2.3", "description": "Формирование третьей закупки", "comment": "Закупка оборудования для кафе", "status": "Выполнено"},

        {"stage": "Договора/подрядчик/закупки", "task": "Подрядчик", "task_number": "3", "description": "Запрос плана по камерам и звуку на новом объекте у проектировщиков", "comment": "", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Подрядчик", "task_number": "3.1", "description": "Запрос в отдел кадров размещения вакансии на hh.ru", "comment": "", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Подрядчик", "task_number": "3.2", "description": "Размещение заданий на яндекс услуги и других тематических сайтов", "comment": "", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Подрядчик", "task_number": "3.3", "description": "Обзвон первых 3-4 крупных компаний по монтажу видеонаблюдения", "comment": "", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Подрядчик", "task_number": "3.4", "description": "Организация посещения подрядчиком объекта для более точной оценки", "comment": "", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Подрядчик", "task_number": "3.5", "description": "Отправка суммы (сметы) на согласование по почте ДА", "comment": "", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Подрядчик", "task_number": "3.6", "description": "Отправка договора на проверку юр. службе", "comment": "", "status": "Выполнено"},
        {"stage": "Договора/подрядчик/закупки", "task": "Подрядчик", "task_number": "3.7", "description": "Подпись договора - обсуждение сроков выхода на монтаж", "comment": "", "status": "Выполнено"},

        {"stage": "Сервисы", "task": "Сервисы", "task_number": "4", "description": "Подпись договора Кубик Мьюзик Кафе (если есть)", "comment": "Заявляем площадь 100 кв.м", "status": "Выполнено"},
        {"stage": "Сервисы", "task": "Сервисы", "task_number": "4.1", "description": "Подпись договора Кубик Мьюзик РЦ", "comment": "Заявляем площадь 100-150 кв.м", "status": "Выполнено"},
        {"stage": "Сервисы", "task": "Сервисы", "task_number": "4.2", "description": "Запрос и оплата счета лицензии на УРВ", "comment": "При отсутствии резервов ключей в Passwork", "status": "Выполнено"},
        {"stage": "Сервисы", "task": "Сервисы", "task_number": "4.3", "description": "Запрос лицензий RKeeper", "comment": "", "status": "В работе"},

        {"stage": "Честный знак", "task": "Честный знак", "task_number": "5", "description": "Добавление тарифов (картинка) в Карусели", "comment": "", "status": "Не начато"},
        {"stage": "Честный знак", "task": "Честный знак", "task_number": "5.1", "description": "Добавление файла меню (при наличии кафе) в Карусели", "comment": "", "status": "Не начато"},
        {"stage": "Честный знак", "task": "Честный знак", "task_number": "5.2", "description": "Установка и настройка модуля на кассовых ПК", "comment": "", "status": "Не начато"},
        {"stage": "Честный знак", "task": "Честный знак", "task_number": "5.3", "description": "Настройки площадки в Карусели", "comment": "", "status": "Не начато"},

        {"stage": "Карусель", "task": "Карусель", "task_number": "6", "description": "Создание площадки", "comment": "", "status": "Выполнено"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.1", "description": "Настройка площадки", "comment": "", "status": "Выполнено"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.2", "description": "Наполнение площадки тарифами", "comment": "", "status": "В работе"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.3", "description": "Наполнение площадки товарами/услугами", "comment": "", "status": "Не начато"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.4", "description": "Покупка ккм сервера для площадки", "comment": "", "status": "Не начато"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.5", "description": "Внесение кассовых настроек", "comment": "", "status": "Не начато"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.6", "description": "Внесение настроек интернет эквайринга", "comment": "", "status": "Не начато"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.7", "description": "Заполнение расписки, если необходимо", "comment": "", "status": "Не начато"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.8", "description": "Выдать доступ к площадке сотрудникам", "comment": "", "status": "Не начато"},
        {"stage": "Карусель", "task": "Карусель", "task_number": "6.9", "description": "Добавить ссылки для сбора отзывов", "comment": "", "status": "Не начато"},

        {"stage": "Монтаж", "task": "Сеть", "task_number": "7", "description": "Монтаж коммутационного шкафа", "comment": "", "status": "В работе"},
        {"stage": "Монтаж", "task": "Сеть", "task_number": "7.1", "description": "Настройка роутера Mikrotik на объекте", "comment": "", "status": "Выполнено"},
        {"stage": "Монтаж", "task": "Сеть", "task_number": "7.2", "description": "Монтаж коммутаторов под локальную сеть и POE", "comment": "", "status": "В работе"},
        {"stage": "Монтаж", "task": "Сеть", "task_number": "7.3", "description": "Монтаж патч панелей", "comment": "", "status": "Не начато"},

        {"stage": "Монтаж", "task": "Видеонаблюдение", "task_number": "8", "description": "Монтаж камер видеонаблюдения согласно плана", "comment": "", "status": "В работе"},
        {"stage": "Монтаж", "task": "Видеонаблюдение", "task_number": "8.1", "description": "Монтаж и настройка видеорегистратора", "comment": "", "status": "Выполнено"},
        {"stage": "Монтаж", "task": "Видеонаблюдение", "task_number": "8.2", "description": "Проброс во внешний доступ видеорегистратора", "comment": "", "status": "Не начато"},
        {"stage": "Монтаж", "task": "Видеонаблюдение", "task_number": "8.3", "description": "Настройка доступа к видеонаблюдению", "comment": "", "status": "Не начато"},

        {"stage": "Монтаж", "task": "Звуковое сопровождение", "task_number": "9", "description": "Монтаж звуковых колонок согласно плана", "comment": "", "status": "В работе"},
        {"stage": "Монтаж", "task": "Звуковое сопровождение", "task_number": "9.1", "description": "Монтаж и установка усилителя", "comment": "", "status": "Не начато"},
        {"stage": "Монтаж", "task": "Звуковое сопровождение", "task_number": "9.2", "description": "Подключение Мини-ПК для Cubic Music", "comment": "", "status": "В работе"},
        {"stage": "Монтаж", "task": "Звуковое сопровождение", "task_number": "9.3", "description": "Настройка Мини-ПК, установка CubicMusic", "comment": "", "status": "Не начато"},

        {"stage": "Монтаж", "task": "Кассовая зона", "task_number": "10", "description": "Контроль монтажа кассовой зоны РЦ", "comment": "", "status": "Не начато"},
        {"stage": "Монтаж", "task": "Кассовая зона", "task_number": "10.1", "description": "Контроль установки рабочих мест", "comment": "", "status": "Не начато"},
        {"stage": "Монтаж", "task": "Кассовая зона", "task_number": "10.2", "description": "Настройка кассового сервера", "comment": "", "status": "Не начато"},

        {"stage": "Монтаж", "task": "Кассовая зона кафе/бара", "task_number": "11", "description": "Контроль монтажа бара (кассовой зоны ресторана)", "comment": "", "status": "Не начато"},
        {"stage": "Монтаж", "task": "Кассовая зона кафе/бара", "task_number": "11.1", "description": "Контроль установки рабочих мест", "comment": "", "status": "Не начато"},
    ]

    for item in checklist_data:
        task = ChecklistTask(
            task_number=item.get('task_number'),
            stage=item['stage'],
            task_description=item['description'],
            category=item.get('task'),
            comment=item.get('comment', ''),
            status=item.get('status', 'Не начато'),
        )
        db.session.add(task)
    db.session.commit()


# ============================================================
# МАРШРУТЫ
# ============================================================

DEFAULT_STAGES = ('Договора/подрядчик/закупки', 'Сервисы', 'Честный знак', 'Карусель', 'Монтаж')


@bluprint_checklist_routes.context_processor
def checklist_stages():
    existing = {row.stage for row in db.session.query(ChecklistTask.stage).filter(organization_predicate(ChecklistTask)).distinct()}
    if selected_organization_scope()[1] == ALL_ORGANIZATIONS:
        existing.update(row.stage for row in db.session.query(ChecklistEstimate.stage))
    return {'stages': [*DEFAULT_STAGES, *sorted(existing.difference(DEFAULT_STAGES))],
            'can_manage_checklist': Permissions.checklist_manage in get_current_user_permissions()}


def task_order(task):
    # Номер 13.10 идёт после 13.9, вложенные материалы — сразу после родителя.
    number = task.task_number or ''
    parts = tuple(map(int, number.split('.'))) if re.fullmatch(r'\d+(?:\.\d+)*', number) else ()
    stage = DEFAULT_STAGES.index(task.stage) if task.stage in DEFAULT_STAGES else len(DEFAULT_STAGES)
    return stage, task.stage, parts, number, task.id


@bluprint_checklist_routes.route('/checklist')
@permissions_required([Permissions.checklist_read, Permissions.checklist_manage])
def checklist():
    selected = request.args.get('stage', '').strip()
    query = scoped_query(ChecklistTask)
    rows = []
    if selected:
        query = query.filter_by(stage=selected)
        permissions = get_current_user_permissions()
        # Общий этап не привязан к организации. Исходник содержит финансовые данные.
        if (selected_organization_scope()[1] == ALL_ORGANIZATIONS and Permissions.organizations_manage_all in permissions and
                {Permissions.expenses_view, Permissions.expenses_manage}.intersection(permissions)):
            estimate = db.session.get(ChecklistEstimate, selected)
            if estimate:
                rows = estimate_rows(estimate.source)
    return render_template(
        'checklist/checklist.html', tasks=sorted(query.all(), key=task_order),
        selected_stage=selected, estimate_rows=rows,
    )


@bluprint_checklist_routes.route('/checklist/add', methods=['GET', 'POST'])
@permissions_required(Permissions.checklist_manage)
def add_checklist_task():
    organization_id = creation_organization()
    # ✅ employees и categories — ДО if POST
    employees = get_all_employees()
    categories = get_all_categories()

    if request.method == 'POST':
        task_description = (request.form.get('task_description') or '').strip()
        if not task_description:
            flash('Описание задачи обязательно', 'error')
            return render_template(
                'checklist/add_task.html',
                employees=employees,
                categories=categories,
            )

        try:
            task = ChecklistTask(
                organization_id=organization_id,
                task_number=(request.form.get('task_number') or '').strip() or None,
                stage=request.form.get('stage'),
                task_description=task_description,
                category=_read_form_field(request.form, 'category', 'category_custom'),
                comment=request.form.get('comment', ''),
                status=request.form.get('status', 'Не начато'),
                planned_date=parse_date_value(request.form.get('planned_date')),
                responsible=_read_form_field(request.form, 'responsible', 'responsible_custom'),
            )
            db.session.add(task)
            db.session.commit()
            flash('Задача успешно добавлена', 'success')
            return redirect(url_for('checklist.checklist', stage=request.args.get('stage')))

        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка при добавлении: {e}', 'error')
            return render_template(
                'checklist/add_task.html',
                employees=employees,
                categories=categories,
            )

    return render_template(
        'checklist/add_task.html',
        employees=employees,
        categories=categories,
    )


@bluprint_checklist_routes.route('/checklist/<int:task_id>/edit', methods=['GET', 'POST'])
@permissions_required(Permissions.checklist_manage)
def edit_checklist_task(task_id):
    """Редактирование задачи — все поля обновляются."""
    task = scoped_row(ChecklistTask, task_id)
    employees = get_all_employees()
    categories = get_all_categories()

    if request.method == 'POST':
        old_status = task.status

        # Обновляем все поля из формы
        task.task_number = (request.form.get('task_number') or '').strip() or None
        task.stage = request.form.get('stage')
        task.task_description = (request.form.get('task_description') or '').strip()
        task.category = _read_form_field(request.form, 'category', 'category_custom')
        task.comment = request.form.get('comment', '')
        task.status = request.form.get('status', 'Не начато')
        task.planned_date = parse_date_value(request.form.get('planned_date'))
        task.responsible = _read_form_field(request.form, 'responsible', 'responsible_custom')
        task.updated_at = datetime.utcnow()

        if not task.task_description:
            flash('Описание задачи обязательно', 'error')
            return render_template(
                'checklist/edit_task.html',
                task=task, employees=employees, categories=categories,
            )

        # Запись в историю при смене статуса
        if old_status != task.status:
            history = ChecklistHistory(
                task_id=task.id,
                changed_field='status',
                old_value=old_status,
                new_value=task.status,
                changed_by=str(session.get('user_id', '')),
            )
            db.session.add(history)

        try:
            db.session.commit()
            flash('Задача обновлена', 'success')
            return redirect(url_for('checklist.checklist', stage=request.args.get('stage')))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка при обновлении: {e}', 'error')
            return render_template(
                'checklist/edit_task.html',
                task=task, employees=employees, categories=categories,
            )

    return render_template(
        'checklist/edit_task.html',
        task=task, employees=employees, categories=categories,
    )


@bluprint_checklist_routes.route('/checklist/<int:task_id>/update_status', methods=['POST'])
@permissions_required(Permissions.checklist_manage)
def update_task_status(task_id):
    """Обновление статуса задачи (AJAX)."""
    data = request.get_json() or {}
    new_status = data.get('status')
    if new_status not in ('Не начато', 'В работе', 'Выполнено'):
        return jsonify({'success': False, 'error': 'Статус не указан'}), 400

    task = scoped_row(ChecklistTask, task_id)
    old_status = task.status
    task.status = new_status
    task.updated_at = datetime.utcnow()

    history = ChecklistHistory(
        task_id=task.id,
        changed_field='status',
        old_value=old_status,
        new_value=new_status,
        changed_by=str(session.get('user_id', '')),
    )
    db.session.add(history)
    db.session.commit()

    return jsonify({'success': True, 'new_status': new_status})


@bluprint_checklist_routes.route('/checklist/<int:task_id>/delete', methods=['POST'])
@permissions_required(Permissions.checklist_manage)
def delete_checklist_task(task_id):
    """Удаление задачи с предварительной очисткой истории."""
    task = scoped_row(ChecklistTask, task_id)
    try:
        # Удаляем историю (иначе FK не даст удалить)
        ChecklistHistory.query.filter_by(task_id=task_id).delete()
        db.session.delete(task)
        db.session.commit()
        flash('Задача успешно удалена', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка при удалении: {e}', 'error')
    return redirect(url_for('checklist.checklist', stage=request.args.get('stage')))


@bluprint_checklist_routes.route('/checklist/stats')
@permissions_required([Permissions.checklist_read, Permissions.checklist_manage])
def checklist_stats():
    """Статистика по чек-листу."""
    total_tasks = scoped_query(ChecklistTask).count()
    completed_tasks = scoped_query(ChecklistTask).filter_by(status='Выполнено').count()
    in_progress_tasks = scoped_query(ChecklistTask).filter_by(status='В работе').count()
    not_started_tasks = scoped_query(ChecklistTask).filter_by(status='Не начато').count()
    completion_rate = (completed_tasks / total_tasks * 100) if total_tasks > 0 else 0

    stage_stats = db.session.query(
        ChecklistTask.stage,
        func.count().label('total'),
        func.sum(db.case((ChecklistTask.status == 'Выполнено', 1), else_=0)).label('completed'),
        func.sum(db.case((ChecklistTask.status == 'В работе', 1), else_=0)).label('in_progress'),
        func.sum(db.case((ChecklistTask.status == 'Не начато', 1), else_=0)).label('not_started'),
        (func.sum(db.case((ChecklistTask.status == 'Выполнено', 1), else_=0)) * 100.0
         / func.count()).label('completion_rate'),
    ).filter(organization_predicate(ChecklistTask)).group_by(ChecklistTask.stage).order_by(desc('completion_rate')).all()

    today = datetime.now().date()
    overdue_tasks = scoped_query(ChecklistTask).filter(
        ChecklistTask.planned_date < today,
        ChecklistTask.status != 'Выполнено',
    ).order_by(ChecklistTask.planned_date.asc()).all()

    return render_template(
        'checklist/stats.html',
        total_tasks=total_tasks,
        completed_tasks=completed_tasks,
        in_progress_tasks=in_progress_tasks,
        not_started_tasks=not_started_tasks,
        completion_rate=completion_rate,
        stage_stats=stage_stats,
        overdue_tasks=overdue_tasks,
    )


@bluprint_checklist_routes.route('/checklist/export')
@req_login_required
@permissions_required(Permissions.checklist_export)
def export_checklist():
    return redirect(url_for('export_data', data_type='checklist.checklist'))


@bluprint_checklist_routes.route('/checklist/import', methods=['GET', 'POST'])
@req_login_required
@permissions_required(Permissions.checklist_manage)
def import_checklist():
    return redirect(url_for('import_data', data_type='checklist.checklist'), code=307)
