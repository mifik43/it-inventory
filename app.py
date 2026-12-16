from templates.base.settings_utils import is_registration_enabled
from flask import Flask, render_template, request, redirect, url_for, flash, send_file, session, json
from config import config
from logger import setup_logger
from templates.base.database_helper import db, init_db

import socket
import time
from datetime import datetime, timedelta
import os
from sqlalchemy import func

from flask_socketio import SocketIO

from templates.chat.chat_routes import bluprint_chat_routes
from templates.chat.chat_events import register_chat_handlers

from templates.auth.users import bluprint_user_routes
from templates.roles.roles_page import bluprint_roles_routes
from templates.providers.providers import bluprint_provider_routes
from templates.devices.devices import bluprint_devices_routes
from templates.cubes.cubes import bluprint_cubes_routes, get_cubes
from templates.guest_wifi.guest_wify import bluprint_guest_wifi_routes
from templates.organizations.organizations import bluprint_organizations_routes
from templates.knowledge.notes.notes import bluprint_notes_routes
from templates.knowledge.articles.articles import bluprint_articles_routes
from templates.todo.todo import bluprint_todo_routes
from templates.shifts.shifts import bluprint_shifts_routes
from templates.network_scan.network_scanner import bluprint_network_scan_routes
from templates.wtware.wtware import bluprint_wtware_routes
from templates.scripts.script import bluprint_script_routes
from templates.social.social_routes import bluprint_social_routes
from templates.base.requirements import login_required, get_current_user
from templates.checklist.checklist import bluprint_checklist_routes
from templates.password_manager.routes import password_bp
from templates.security_scan.security_scan import bluprint_security_scan
from templates.base.organization_utils import get_user_visible_organizations, ALL_ORGANIZATIONS
from templates.admin.module_routes import bluprint_admin_modules
from templates.monitoring.monitoring import bluprint_monitoring_routes
from templates.monitoring.db_monitoring import bluprint_db_monitoring
from templates.admin.settings_routes import bluprint_admin_settings
from templates.time_tracking.time_tracking import bluprint_time_tracking
from templates.documents.documents import bluprint_documents
from templates.kkm.kkm_routes import bluprint_kkm

from excel_utils import (
    excel_scope, export_any_type_to_exel, import_from_excel
)

from templates.base.navigation import create_main_menu

from templates.social.scheduler import SocialScheduler

from templates.help.help_routes import bluprint_help_routes
from templates.help.help_data import get_help_for_endpoint, HELP_CONTENT

# Импортируем модели
from models import (
    User, Device, Provider, SoftwareCube, Organization, 
    Shift, Article, Note, GuestWifi
)


app = Flask(__name__)
app.config.from_object(config)
from templates.auth.session_security import enforce_browser_security
app.before_request(enforce_browser_security)
if not app.secret_key:
    raise RuntimeError('Задайте постоянный случайный SECRET_KEY перед запуском приложения.')

# Инициализация логирования
logger = setup_logger(app)

# ========== Socket.IO — создаём сразу после app ==========
# async_mode="threading" — стабильно на Python 3.14 (eventlet не поддерживает 3.14).
# message_queue не задаём для одного процесса. Для production с несколькими
# воркерами добавьте: message_queue="redis://localhost:6379/0",
socketio = SocketIO(
    app,
    async_mode="threading",
    #async_mode=None,
    logger=False,
    engineio_logger=False,
)


# ========== Регистрация blueprint'ов ==========
app.register_blueprint(bluprint_user_routes)
app.register_blueprint(bluprint_roles_routes)
app.register_blueprint(bluprint_provider_routes)
app.register_blueprint(bluprint_devices_routes)
app.register_blueprint(bluprint_cubes_routes)
app.register_blueprint(bluprint_guest_wifi_routes)
app.register_blueprint(bluprint_organizations_routes)
app.register_blueprint(bluprint_notes_routes)
app.register_blueprint(bluprint_articles_routes)
app.register_blueprint(bluprint_todo_routes)
app.register_blueprint(bluprint_shifts_routes)
app.register_blueprint(bluprint_network_scan_routes)
app.register_blueprint(bluprint_wtware_routes)
app.register_blueprint(bluprint_script_routes)
app.register_blueprint(bluprint_social_routes)
app.register_blueprint(bluprint_checklist_routes)
app.register_blueprint(password_bp)

@app.before_request
def protect_legacy_vault_files():
    if request.endpoint == 'static':
        from pathlib import Path
        from flask import abort
        root = Path(app.static_folder).resolve()
        asset = (root / request.view_args['filename']).resolve()
        if not asset.is_relative_to(root) or any(asset.is_relative_to(root / 'uploads' / name)
                                                  for name in ('password_files', 'documents')):
            abort(404)
        if asset.is_relative_to(root / 'uploads'):
            from templates.base.requirements import get_current_user
            if not get_current_user():
                abort(404)


@app.after_request
def protect_browser_responses(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    response.headers.setdefault('Content-Security-Policy', "object-src 'none'; base-uri 'self'; frame-ancestors 'self'")
    if request.endpoint != 'static' or request.path.startswith('/static/uploads/'):
        response.headers['Cache-Control'] = 'no-store'
    return response

app.register_blueprint(bluprint_security_scan)
app.register_blueprint(bluprint_help_routes)
app.register_blueprint(bluprint_admin_modules)
app.register_blueprint(bluprint_monitoring_routes)
app.register_blueprint(bluprint_db_monitoring)
app.register_blueprint(bluprint_admin_settings)
app.register_blueprint(bluprint_time_tracking)
app.register_blueprint(bluprint_documents)
from templates.expenses.routes import expenses_bp
app.register_blueprint(expenses_bp)
app.register_blueprint(bluprint_kkm)
app.register_blueprint(bluprint_chat_routes)   

# ========== Инициализация БД при запуске ==========
with app.app_context():
    db.init_app(app)
    from migrate_database import apply_sql_migrations
    apply_sql_migrations(app)
    db.create_all()
    init_db(app)
    from templates.checklist.checklist import init_checklist_db, import_initial_checklist_data
    init_checklist_db()
    import_initial_checklist_data()

    from templates.base.settings_utils import ensure_default_settings
    ensure_default_settings()

    from templates.help.help_data import init_help_db
    init_help_db()

# ========== Регистрация Socket.IO обработчиков чата ==========
# ВАЖНО: передаём экземпляр socketio, а не класс SocketIO.
register_chat_handlers(socketio)

# ========== ОСНОВНЫЕ МАРШРУТЫ ==========

@app.context_processor
def utility_processor():
    def generate_wtware_config(wtware_config):
        from templates.wtware.profile_service import render_profile
        return render_profile(wtware_config)
    return dict(generate_wtware_config=generate_wtware_config)

@app.context_processor
def inject_common_variables():
    return {
        'menu': create_main_menu()
    }

@app.context_processor
def inject_user():
    user = get_current_user()
    return {'current_user': user}

@app.context_processor
def inject_organization_context():
    user = get_current_user()
    if not user:
        return {}
    # Приоритет: сначала кука, потом сессия
    org_id = request.cookies.get('current_org_id') or session.get('current_org_id')
    if org_id and org_id != ALL_ORGANIZATIONS:
        current_org = Organization.query.get(org_id)
    else:
        current_org = None
    all_orgs = get_user_visible_organizations(user)
    return {
        'visible_organizations': all_orgs,
        'current_organization': current_org
    }

@app.context_processor
def inject_help_context():
    from flask import request
    endpoint = request.endpoint or ''
    help_key = get_help_for_endpoint(endpoint)
    help_section = HELP_CONTENT.get(help_key) if help_key else None
    return {
        'current_help_key': help_key,
        'current_help_title': help_section['title'] if help_section else None,
    }

@app.template_filter('from_json')
def from_json_filter(value):
    return json.loads(value) if value else []

def _collect_kkm_stats():
    """
    Собирает статистику по ККМ-оборудованию:
    кассы, принтеры чеков, эквайринговые терминалы.
    Использует кэш опроса, чтобы не тормозить страницу.
    """
    from templates.kkm.kkm_service import STATUS_CACHE, get_cached_or_fetch_status
    from templates.kkm.kkm_config import load_objects

    stats = {
        'total_objects': 0,
        'online_objects': 0,
        'offline_objects': 0,
        'kkt_total': 0, 'kkt_ok': 0, 'kkt_error': 0,
        'printer_total': 0, 'printer_ok': 0, 'printer_error': 0,
        'terminal_total': 0, 'terminal_ok': 0, 'terminal_error': 0,
        'sessions_open': 0, 'sessions_overdue': 0,
        'problems': [],
        'has_data': False,
    }

    try:
        kkm_objects = load_objects()
    except Exception as e:
        logger.warning(f"[KKM] Не удалось загрузить objects.json: {e}")
        return stats

    stats['total_objects'] = len(kkm_objects)
    if not kkm_objects:
        return stats

    now_ts = time.time()

    for kkm_obj in kkm_objects:
        obj_id = kkm_obj.get('id')
        if not obj_id:
            continue

        # Берём из кэша или опрашиваем (если кэш устарел)
        data = None
        cached = STATUS_CACHE.get(obj_id)
        if cached and (now_ts - cached['timestamp']) < 600:
            data = cached['data']
        else:
            try:
                data = get_cached_or_fetch_status(kkm_obj, force=False, is_background_poll=False)
            except Exception as e:
                logger.debug(f"[KKM] Ошибка опроса {obj_id}: {e}")
                data = {
                    'online': False,
                    'devices': [],
                    'city': kkm_obj.get('city', '—'),
                    'name': kkm_obj.get('name', '—'),
                    'host': kkm_obj.get('host', '—'),
                }

        if not data:
            continue

        stats['has_data'] = True
        is_online = data.get('online', False)

        if is_online:
            stats['online_objects'] += 1
        else:
            stats['offline_objects'] += 1
            stats['problems'].append({
                'city': data.get('city', '—'),
                'name': data.get('name', '—'),
                'type': 'KKM Server',
                'type_class': 'offline',
                'error': 'Сервер выключен / нет связи',
                'host': data.get('host', ''),
            })
            continue

        for dev in data.get('devices', []):
            dtype = dev.get('TypeDevice', '')
            status = dev.get('Status', 0)
            err = (dev.get('Error') or '').strip()
            session_state = str(dev.get('SessionState', ''))
            has_err = (status == 2) or bool(err)

            if dtype == 'Фискальный регистратор':
                stats['kkt_total'] += 1
                if has_err:
                    stats['kkt_error'] += 1
                    stats['problems'].append({
                        'city': data.get('city', '—'),
                        'name': data.get('name', '—'),
                        'type': 'Касса',
                        'type_class': 'kkt',
                        'error': err or 'Ошибка ККТ',
                        'host': data.get('host', ''),
                    })
                else:
                    stats['kkt_ok'] += 1
                    if session_state == '2':
                        stats['sessions_open'] += 1
                    elif session_state == '3':
                        stats['sessions_overdue'] += 1
                        stats['problems'].append({
                            'city': data.get('city', '—'),
                            'name': data.get('name', '—'),
                            'type': 'Касса',
                            'type_class': 'kkt',
                            'error': 'Смена открыта более 24 часов',
                            'host': data.get('host', ''),
                        })

            elif dtype == 'Принтер чеков':
                stats['printer_total'] += 1
                if has_err:
                    stats['printer_error'] += 1
                    stats['problems'].append({
                        'city': data.get('city', '—'),
                        'name': data.get('name', '—'),
                        'type': 'Принтер',
                        'type_class': 'printer',
                        'error': err or 'Ошибка принтера',
                        'host': data.get('host', ''),
                    })
                else:
                    stats['printer_ok'] += 1

            elif dtype == 'Эквайринговый терминал':
                stats['terminal_total'] += 1
                if has_err:
                    stats['terminal_error'] += 1
                    stats['problems'].append({
                        'city': data.get('city', '—'),
                        'name': data.get('name', '—'),
                        'type': 'Терминал',
                        'type_class': 'terminal',
                        'error': err or 'Ошибка терминала',
                        'host': data.get('host', ''),
                    })
                else:
                    stats['terminal_ok'] += 1

    return stats

@app.route('/')
def index():
    user = get_current_user()
    if user is None:
        logger.info("Перенаправляем на страницу входа")
        return render_template('auth/login.html', registration_enabled=is_registration_enabled())

    from templates.roles.permissions import Permissions
    from templates.base.requirements import get_current_user_permissions
    user_permissions = set(get_current_user_permissions())
    quick_actions = [
        {'label': 'Открыть чат', 'endpoint': 'chat.chat_page', 'icon': 'bi-chat-dots'},
    ]
    for permission, label, endpoint, icon in (
        (Permissions.todo_read, 'Мои задачи', 'todo.todo', 'bi-check-square'),
        (Permissions.devices_read, 'Устройства', 'devices.devices', 'bi-pc-display'),
        (Permissions.shifts_read, 'График смен', 'shifts.shifts_list', 'bi-calendar-week'),
    ):
        if permission in user_permissions:
            quick_actions.append({'label': label, 'endpoint': endpoint, 'icon': icon})
    if Permissions.organizations_manage_all not in get_current_user_permissions():
        # Organization users get a deliberately small dashboard. Every query is
        # scoped to the user's assigned organization, never the UI/session selector.
        from templates.dashboard.scope import organization_dashboard_query

        organization_id = user.organization_id
        devices_query = organization_dashboard_query(Device, organization_id)
        providers_query = organization_dashboard_query(Provider, organization_id)
        wifi_query = organization_dashboard_query(GuestWifi, organization_id)
        cubes_query = organization_dashboard_query(SoftwareCube, organization_id)
        shifts_query = organization_dashboard_query(Shift, organization_id)

        today = datetime.now().date()
        tomorrow = today + timedelta(days=1)
        devices_count = devices_query.count()
        recent_devices = devices_query.order_by(Device.created_at.desc()).limit(5).all()
        active_providers = providers_query.filter_by(status='Активен').order_by(
            Provider.created_at.desc()
        ).limit(5).all()
        total_wifi_count = wifi_query.count()
        active_wifi_count = wifi_query.filter_by(status='Активен').count()
        recent_wifi = wifi_query.order_by(GuestWifi.created_at.desc()).limit(5).all()
        cubes_list = cubes_query.order_by(SoftwareCube.created_at.desc()).limit(5).all()
        upcoming_shifts = shifts_query.filter(
            Shift.shift_date.between(today, tomorrow)
        ).order_by(Shift.shift_date, Shift.start_time).limit(10).all()

        return render_template(
            'dashboard/ip_index.html',
            organization=user.organization,
            devices_count=devices_count,
            recent_devices=recent_devices,
            active_providers=active_providers,
            total_wifi_count=total_wifi_count,
            active_wifi_count=active_wifi_count,
            recent_wifi=recent_wifi,
            cubes_list=cubes_list,
            upcoming_shifts=upcoming_shifts,
            today=today,
            tomorrow=tomorrow,
            quick_actions=quick_actions,
        )

    # ========== Основные метрики (как было) ==========
    devices_count = Device.query.count()
    from templates.providers.providers import _visible_providers_query
    dashboard_providers = _visible_providers_query()
    active_providers_count = dashboard_providers.filter_by(status="Активен").count()

    # Сумма с защитой от NULL
    total_monthly_cost = db.session.query(
        func.coalesce(func.sum(Provider.price), 0)
    ).filter(Provider.status == "Активен",
             Provider.id.in_(dashboard_providers.with_entities(Provider.id))).scalar() or 0
    total_monthly_cost = float(total_monthly_cost)

    # Сумма кубов — тоже без NULL
    total_cubes_price = db.session.query(
        func.coalesce(func.sum(SoftwareCube.price), 0)
    ).scalar() or 0
    total_cubes_price = float(total_cubes_price)

    # Общая сумма сразу в Python
    total_all_cost = total_monthly_cost + total_cubes_price
    users_count = User.query.count()

    articles_count = Article.query.filter_by(is_published=True).count()
    notes_count = Note.query.count()

    # Ближайшие смены (на сегодня и завтра)
    today = datetime.now().date()
    tomorrow = today + timedelta(days=1)

    # ⬇⬇⬇ ФИЛЬТР ПО ОРГАНИЗАЦИИ ⬇⬇⬇
    current_org_id = session.get('current_org_id')
    q = db.session.query(Shift).outerjoin(User, Shift.user_id == User.id)
    if current_org_id and current_org_id != 'all':
        q = q.filter(Shift.organization_id == current_org_id)
    upcoming_shifts = q.filter(
        Shift.shift_date.between(today, tomorrow)
    ).order_by(Shift.shift_date, Shift.start_time).limit(10).all()
    # ⬆⬆⬆ КОНЕЦ БЛОКА ⬆⬆⬆

    # ⚠️ Дубль запроса upcoming_shifts — удалён, оставлен только один
    # (см. выше). Второй запрос затирал бы результат фильтра по организации.

    devices_by_type = db.session.query(
        Device.type, func.count(Device.id).label('count')
    ).group_by(Device.type).order_by(func.count(Device.id).desc()).all()

    devices_by_status = db.session.query(
        Device.status, func.count(Device.id).label('count')
    ).group_by(Device.status).order_by(func.count(Device.id).desc()).all()

    recent_devices = Device.query.order_by(Device.created_at.desc()).limit(5).all()
    active_providers = dashboard_providers.filter_by(status="Активен").order_by(Provider.created_at.desc()).limit(5).all()

    providers_by_city = db.session.query(
        Provider.city, func.count(Provider.id).label('count')
    ).filter(Provider.id.in_(dashboard_providers.with_entities(Provider.id)))\
    .group_by(Provider.city).order_by(func.count(Provider.id).desc()).all()

    cost_by_service = db.session.query(
        Provider.service_type,
        func.coalesce(func.sum(Provider.price), 0).label('total_cost')
    ).filter(Provider.status == "Активен", Provider.id.in_(dashboard_providers.with_entities(Provider.id)))\
    .group_by(Provider.service_type)\
    .order_by(func.coalesce(func.sum(Provider.price), 0).desc()).all()
    cost_by_service = [
        {
            'service_type': row.service_type,
            'total_cost': float(row.total_cost or 0),
        }
        for row in cost_by_service
    ]

    cubes_list = get_cubes()
    logger.debug("get cub")

    total_cubes_price = 0
    for c in cubes_list:
        logger.debug("process cube")
        total_cubes_price += (c.price if c.price is not None else 0)
        logger.debug("process cube done")
    logger.debug("all cubes processed")

    logger.debug("list cub")
    total_wifi_count = GuestWifi.query.count()
    logger.debug("wifi")
    active_wifi_count = GuestWifi.query.filter_by(status='Активен').count()
    logger.debug("wifi gu")
    wifi_cities_count = db.session.query(GuestWifi.city).distinct().count()
    logger.debug("wifi cities")
    recent_wifi = GuestWifi.query.order_by(GuestWifi.created_at.desc()).limit(5).all()
    logger.debug("resent wifi")
    wifi_by_city = db.session.query(
        GuestWifi.city,
        func.count(GuestWifi.id).label('count'),
        func.sum(GuestWifi.price).label('total_price')
    ).group_by(GuestWifi.city).order_by(func.count(GuestWifi.id).desc()).all()
    logger.debug("city by wif")

    # ========== ККМ СТАТИСТИКА (заглушка) ==========
    kkm_stats = {
        "kkt_error": 0, "sessions_open": 0, "sessions_overdue": 0,
        "kkt_ok": 0, "printer_ok": 0, "printer_error": 0,
        "terminal_ok": 0, "terminal_error": 0,
        "online_objects": 0, "offline_objects": 0,
        "has_data": 0, "problems": [],
    }  # _collect_kkm_stats()
    logger.debug("kkm")
    current_user = get_current_user()
    logger.debug("Index doindexen")
    return render_template(
        'dashboard/index.html',
        devices_count=devices_count,
        active_providers_count=active_providers_count,
        total_monthly_cost=total_monthly_cost,
        users_count=users_count,
        articles_count=articles_count,
        notes_count=notes_count,
        upcoming_shifts=upcoming_shifts,
        devices_by_type=devices_by_type,
        devices_by_status=devices_by_status,
        recent_devices=recent_devices,
        active_providers=active_providers,
        providers_by_city=providers_by_city,
        cost_by_service=cost_by_service,
        cubes_list=cubes_list,
        total_cubes_price=total_cubes_price,
        today=today,
        tomorrow=tomorrow,
        current_user=current_user,
        total_wifi_count=total_wifi_count,
        active_wifi_count=active_wifi_count,
        wifi_cities_count=wifi_cities_count,
        recent_wifi=recent_wifi,
        wifi_by_city=wifi_by_city,
        kkm_stats=kkm_stats,
        total_all_cost=total_all_cost,
        quick_actions=quick_actions,
    )

# ========== МАРШРУТЫ ДЛЯ ЭКСПОРТА/ИМПОРТА EXCEL ==========

@app.route('/export/<data_type>')
@login_required
def export_data(data_type):
    """Экспорт данных в Excel"""
    excel_scope(data_type)
    try:
        filename, excel_file = export_any_type_to_exel(data_type)

        return send_file(
            excel_file,
            download_name=filename,
            as_attachment=True,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

    except Exception as e:
        flash(f'Ошибка при экспорте данных: {str(e)}', 'error')
        return redirect(url_for('index'))

@app.route('/import/<data_type>', methods=['GET', 'POST'])
@login_required
def import_data(data_type):
    """Импорт данных из Excel"""
    excel_scope(data_type, write=True)
    if request.method == 'POST':
        if 'excel_file' not in request.files:
            flash('Файл не выбран', 'error')
            return redirect(request.url)

        file = request.files['excel_file']
        if file.filename == '':
            flash('Файл не выбран', 'error')
            return redirect(request.url)

        if not file.filename.endswith(('.xlsx', '.xls')):
            flash('Поддерживаются только файлы Excel (.xlsx, .xls)', 'error')
            return redirect(request.url)

        try:
            success, message = import_from_excel(file, data_type)

            if success:
                flash(message, 'success')
            else:
                flash(message, 'error')

            return redirect(url_for(data_type))

        except Exception as e:
            flash(f'Ошибка при импорте данных: {str(e)}', 'error')
            return redirect(request.url)

    # GET запрос - показываем форму импорта
    page_titles = {
        'devices.devices': 'устройств',
        'providers.providers': 'провайдеров',
        'cubes.cubes': 'программных кубов',
        'organizations.organizations': 'организаций',
        'todo.todo': 'задач',
        'checklist.checklist': 'чек-листа',
        'wtware.wtware_list': 'WTware'
    }

    if data_type not in page_titles:
        flash('Неподдерживаемый тип данных', 'error')
        return redirect(url_for('index'))

    simple_data_type = data_type.split('.')[0] if '.' in data_type else data_type

    return render_template('excel/import.html',
                         data_type=data_type,
                         simple_data_type=simple_data_type,
                         page_title=f"Импорт {page_titles[data_type]}")

@app.teardown_appcontext
def shutdown_session(exception=None):
    db.session.remove()

def get_local_ip():
    """Получает локальный IP-адрес для доступа по сети"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
        return ip
    except:
        return "не удалось определить"

if __name__ == '__main__':
    # Local development only. Deployment uses Gunicorn, not the Werkzeug server.
    app.config['DIRECT_SERVER_NAME'] = socket.gethostname().lower()
    tls_cert = os.environ.get('TLS_CERT_FILE')
    tls_key = os.environ.get('TLS_KEY_FILE')
    if bool(tls_cert) != bool(tls_key):
        raise RuntimeError('Для HTTPS задайте оба параметра TLS_CERT_FILE и TLS_KEY_FILE.')
    tls_context = (tls_cert, tls_key) if tls_cert else None
    if tls_context:
        logger.info('Локальный сервер запускается с HTTPS (сертификат: %s)', tls_cert)
    socketio.run(app, host='0.0.0.0', port=int(os.environ.get('PORT', '8000')),
                 ssl_context=tls_context, debug=False,
                 use_reloader=False, allow_unsafe_werkzeug=True)