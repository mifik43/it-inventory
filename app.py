from templates.base.settings_utils import is_registration_enabled
from flask import Flask, render_template, request, redirect, url_for, flash, send_file, session, json
from config import config
from logger import setup_logger
from templates.base.database_helper import db, init_db

import socket
import time
from datetime import timedelta
import os
from sqlalchemy import func, text
from sqlalchemy.exc import SQLAlchemyError
from contextlib import suppress

from flask_socketio import SocketIO

from templates.chat.chat_routes import bluprint_chat_routes
from templates.chat.chat_events import register_chat_handlers

from templates.auth.users import bluprint_user_routes
from templates.roles.roles_page import bluprint_roles_routes
from templates.providers.providers import bluprint_provider_routes
from templates.devices.devices import bluprint_devices_routes
from templates.sites.routes import sites_bp
from templates.helpdesk.routes import helpdesk_bp
from templates.warehouse.routes import warehouse_bp
from templates.inventory.routes import inventory_bp
from templates.cubes.cubes import bluprint_cubes_routes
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
from templates.marketing.routes import marketing_bp
from templates.marketing.publication_routes import publication_bp
from templates.marketing.media_routes import media_bp
from templates.marketing.analytics_routes import analytics_bp
from templates.base.requirements import login_required, get_current_user
from templates.checklist.checklist import bluprint_checklist_routes
from templates.password_manager.routes import password_bp
from templates.security_scan.security_scan import bluprint_security_scan
from templates.base.organization_utils import get_user_visible_organizations, selected_organization_key
from templates.admin.module_routes import bluprint_admin_modules
from templates.monitoring.monitoring import bluprint_monitoring_routes
from templates.monitoring.db_monitoring import bluprint_db_monitoring
from templates.availability.routes import availability_bp
from templates.dashboard.summary import dashboard_summary
from templates.dashboard.preferences import available_widgets, apply_preferences, hidden_widgets, save_preferences
from templates.deadlines.service import today as moscow_today
from templates.ipam.routes import ipam_bp
from templates.deadlines.routes import deadlines_bp
from templates.availability.service import start_watchdog
from templates.admin.settings_routes import bluprint_admin_settings
from templates.time_tracking.time_tracking import bluprint_time_tracking
from templates.documents.documents import bluprint_documents
from templates.kkm.kkm_routes import bluprint_kkm

from excel_utils import (
    excel_scope, export_any_type_to_exel, import_from_excel
)

from templates.base.navigation import create_main_menu
from templates.developer_feedback.routes import developer_feedback_bp


from templates.help.help_routes import bluprint_help_routes
from templates.help.help_data import get_help_for_endpoint, HELP_CONTENT

# Импортируем модели
from models import (
    User, Device, Provider, SoftwareCube, Organization, 
    Shift, Article, Note, GuestWifi
)


app = Flask(__name__)
app.config.from_object(config)
from templates.auth.session_security import browser_csrf_token, enforce_browser_security
app.before_request(enforce_browser_security)
from templates.helpdesk.applicant import applicant_only, enforce_applicant_scope
app.before_request(enforce_applicant_scope)
app.jinja_env.globals["browser_action_csrf"] = browser_csrf_token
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
app.register_blueprint(developer_feedback_bp)
app.register_blueprint(bluprint_roles_routes)
app.register_blueprint(bluprint_provider_routes)
app.register_blueprint(bluprint_devices_routes)
app.register_blueprint(sites_bp)
app.register_blueprint(helpdesk_bp)
app.register_blueprint(warehouse_bp)
app.register_blueprint(inventory_bp)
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
app.register_blueprint(marketing_bp)
app.register_blueprint(publication_bp)
app.register_blueprint(media_bp)
app.register_blueprint(analytics_bp)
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
        if asset.is_relative_to(root / 'uploads' / 'time_tracking'):
            from models import TimeRecord
            from templates.base.legacy_scope import scoped_query
            from templates.base.requirements import get_current_user_permissions
            from templates.base.private_images import private_image_response
            from templates.roles.permissions import Permissions
            path = asset.relative_to(root).as_posix()
            permissions = get_current_user_permissions()
            if not {Permissions.time_tracking_read, Permissions.time_tracking_manage}.intersection(permissions):
                abort(404)
            record = scoped_query(TimeRecord).filter(
                (TimeRecord.check_in_photo == path) | (TimeRecord.check_out_photo == path)
            ).first_or_404()
            from templates.time_tracking.time_tracking import scoped_employee_or_404
            scoped_employee_or_404(record.employee_id)
            return private_image_response(asset)
        if asset.is_relative_to(root / 'uploads' / 'screenshots'):
            from models import ArticleScreenshot, Article
            from templates.base.legacy_scope import scoped_row
            from templates.base.requirements import get_current_user_permissions
            from templates.base.private_images import private_image_response
            from templates.roles.permissions import Permissions
            permissions = get_current_user_permissions()
            if not {Permissions.articles_read, Permissions.articles_manage}.intersection(permissions):
                abort(404)
            screenshot = ArticleScreenshot.query.filter_by(filename=asset.name).first_or_404()
            article = scoped_row(Article, screenshot.article_id)
            if not article.is_published and article.author_id != get_current_user().id and Permissions.articles_manage not in permissions:
                abort(404)
            return private_image_response(asset)
        # Old deployment directories may contain arbitrary credential exports,
        # archived media or HTML. Only explicit resource-authorized paths above
        # may be served; a logged-in user is not sufficient authorization.
        if asset.is_relative_to(root / 'uploads'):
            abort(404)


@app.after_request
def protect_browser_responses(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    # The KKM Alpine expression parser still needs eval; the rest of the app
    # does not. Inline handlers remain for legacy screens: this is deliberately
    # a limited policy until those handlers are moved into external scripts.
    scripts = "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'"
    if request.endpoint in ('kkm.index', 'kkm.cards'):
        scripts += " 'unsafe-eval'"
    response.headers.setdefault('Content-Security-Policy', "object-src 'none'; base-uri 'self'; frame-ancestors 'self'; " + scripts)
    response.headers.setdefault('Permissions-Policy', 'camera=(self), microphone=(self), geolocation=(self), payment=()')
    if request.endpoint != 'static' or request.path.startswith('/static/uploads/'):
        response.headers['Cache-Control'] = 'no-store'
    return response

app.register_blueprint(bluprint_security_scan)
app.register_blueprint(bluprint_help_routes)
app.register_blueprint(bluprint_admin_modules)
app.register_blueprint(bluprint_monitoring_routes)
app.register_blueprint(bluprint_db_monitoring)
app.register_blueprint(availability_bp)
app.register_blueprint(ipam_bp)
app.register_blueprint(deadlines_bp)
app.register_blueprint(bluprint_admin_settings)
app.register_blueprint(bluprint_time_tracking)
app.register_blueprint(bluprint_documents)
from templates.expenses.routes import expenses_bp
app.register_blueprint(expenses_bp)
app.register_blueprint(bluprint_kkm)
app.register_blueprint(bluprint_chat_routes)   
from templates.search.access import searchable_modules
from templates.activity.audit import audit_bp
from templates.activity.notifications import notifications_bp
app.register_blueprint(audit_bp)
app.register_blueprint(notifications_bp)
from templates.news.routes import news_bp
app.register_blueprint(news_bp)
from templates.search.routes import search_bp
app.register_blueprint(search_bp)
from templates.changes.routes import changes_bp
from templates.cmdb.routes import cmdb_bp
from templates.recurring_tasks.routes import recurring_tasks_bp
from templates.employee_lifecycle.routes import employee_lifecycle_bp
from templates.itsm.problems import problems_bp
from templates.itsm.knowledge import itsm_knowledge_bp
from templates.itsm.report import itsm_report_bp
from templates.itsm.workspace import workspace_bp
for blueprint in (changes_bp, cmdb_bp, recurring_tasks_bp, employee_lifecycle_bp, itsm_knowledge_bp, itsm_report_bp, workspace_bp, problems_bp):
    app.register_blueprint(blueprint)



@app.before_request
def enforce_enabled_module():
    """Block direct access to modules disabled by the administrator."""
    from templates.base.module_registry import (
        is_blueprint_enabled,
    )

    if request.blueprint and not is_blueprint_enabled(request.blueprint):
        from flask import abort
        abort(404)

# ========== Инициализация БД при запуске ==========
with app.app_context():
    db.init_app(app)
    from migrate_database import apply_sql_migrations
    apply_sql_migrations(app)
    db.create_all()
    from templates.password_manager.operational_migration import migrate_operational_secrets
    migrate_operational_secrets()
    from templates.password_manager.attachment_crypto import migrate_attachments
    migrate_attachments()
    init_db(app)
    from templates.checklist.checklist import init_checklist_db, import_initial_checklist_data
    init_checklist_db()
    import_initial_checklist_data()

    from templates.base.settings_utils import ensure_default_settings
    ensure_default_settings()

    from templates.help.help_data import init_help_db
    init_help_db()

    from templates.kkm.kkm_config import migrate_legacy_objects, RegistryError
    try:
        migrate_legacy_objects()
    except RegistryError:
        # Keep unrelated modules online and fail closed only in the KKM module.
        app.logger.warning("KKM registry migration pending; check legacy file and vault key")

# ========== Регистрация Socket.IO обработчиков чата ==========
# ВАЖНО: передаём экземпляр socketio, а не класс SocketIO.
register_chat_handlers(socketio)

from templates.kkm.kkm_service import start_background_poller
start_background_poller(app)
start_watchdog(app)
from templates.recurring_tasks.worker import start_background_scheduler
start_background_scheduler(app)

# ========== ОСНОВНЫЕ МАРШРУТЫ ==========

@app.context_processor
def utility_processor():
    def generate_wtware_config(wtware_config):
        from templates.wtware.profile_service import render_profile
        return render_profile(wtware_config)
    return dict(generate_wtware_config=generate_wtware_config)

@app.context_processor
def inject_common_variables():
    from templates.base.requirements import get_current_user_permissions
    from templates.base.module_registry import is_module_enabled
    from templates.roles.permissions import Permissions
    return {
        'menu': create_main_menu(),
        'developer_feedback_available': True,
        'applicant_only': applicant_only(),
        'applicant_has_helpdesk': Permissions.helpdesk_submit in get_current_user_permissions(),
        'has_chat_access': Permissions.chat_access in get_current_user_permissions(),
        'is_module_enabled': is_module_enabled,
        'has_global_search_access': bool(searchable_modules(get_current_user_permissions())),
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
    all_orgs = get_user_visible_organizations(user)
    org_id = selected_organization_key(user)
    current_org = next((org for org in all_orgs
                        if str(org['id'] if isinstance(org, dict) else org.id) == str(org_id)), None)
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
    from templates.kkm.kkm_service import STATUS_CACHE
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
    except Exception:
        logger.warning("[KKM] Реестр ККМ недоступен")
        return stats

    stats['total_objects'] = len(kkm_objects)
    if not kkm_objects:
        return stats

    now_ts = time.time()

    for kkm_obj in kkm_objects:
        obj_id = kkm_obj.get('id')
        if not obj_id:
            continue

        # Открытие сводки не должно запускать опрос оборудования.
        cached = STATUS_CACHE.get(obj_id)
        if not cached or now_ts - cached['timestamp'] >= 600:
            continue
        data = cached['data']
        if (not data or data.get('host') != kkm_obj.get('host')
                or data.get('port') != kkm_obj.get('port') or data.get('online') is None):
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

@app.get('/healthz')
def healthz():
    # Minimal readiness for Compose, with no credentials or diagnostics exposed.
    try:
        db.session.execute(text('SELECT 1'))
    except SQLAlchemyError:
        with suppress(SQLAlchemyError):
            db.session.rollback()
        return {'status': 'unavailable'}, 503
    return {'status': 'ok'}


@app.post('/dashboard/preferences')
@login_required
def dashboard_preferences():
    from flask import abort
    from templates.dashboard.scope import dashboard_module_access, dashboard_quick_actions
    from templates.base.requirements import get_current_user_permissions
    from templates.providers.providers import is_provider_superadmin

    if applicant_only():
        abort(403)
    rights = set(get_current_user_permissions())
    available = available_widgets(dashboard_module_access(rights), dashboard_quick_actions(rights),
                                  is_provider_superadmin(get_current_user()))
    save_preferences(get_current_user().id, available)
    return redirect(url_for('index'), code=303)


@app.route('/')
def index():
    user = get_current_user()
    if user is None:
        logger.info("Перенаправляем на страницу входа")
        return render_template('auth/login.html', registration_enabled=is_registration_enabled())

    from templates.base.requirements import get_current_user_permissions
    if applicant_only():
        from templates.base.module_registry import is_module_enabled
        from templates.roles.permissions import Permissions
        if (Permissions.helpdesk_submit not in get_current_user_permissions()
                or not is_module_enabled('helpdesk')):
            return render_template('helpdesk/portal_unavailable.html'), 503
        return redirect(url_for('helpdesk.portal'))
    from templates.dashboard.scope import (
        dashboard_module_access, dashboard_organization_ids, dashboard_quick_actions,
        organization_dashboard_query, personal_upcoming_shifts,
    )
    from templates.providers.providers import is_provider_superadmin, provider_organization_ids

    user_permissions = set(get_current_user_permissions())
    quick_actions = dashboard_quick_actions(user_permissions)
    authorized_access = dashboard_module_access(user_permissions)
    today = moscow_today()
    tomorrow = today + timedelta(days=1)
    global_admin = is_provider_superadmin(user)
    dashboard_widgets = available_widgets(authorized_access, quick_actions, global_admin)
    dashboard_hidden = hidden_widgets(user.id)
    dashboard_access = apply_preferences(authorized_access, dashboard_hidden)
    # A broad organization permission alone does not grant global provider access.
    visible_ids = ({org.id for org in get_user_visible_organizations(user) if isinstance(org, Organization)}
                   if global_admin else provider_organization_ids(user))
    dashboard_org_ids = dashboard_organization_ids(
        user, selected_organization_key(user), global_admin=global_admin, visible_ids=visible_ids,
    )

    def dashboard_query(model, module):
        return organization_dashboard_query(model, dashboard_org_ids if dashboard_access[module] else ())

    devices_query = dashboard_query(Device, 'devices')
    providers_query = dashboard_query(Provider, 'providers')
    wifi_query = dashboard_query(GuestWifi, 'guest_wifi')
    cubes_query = dashboard_query(SoftwareCube, 'cubes')

    if not global_admin:
        devices_count = devices_query.count()
        recent_devices = devices_query.order_by(Device.created_at.desc()).limit(5).all()
        active_providers = providers_query.filter_by(status='Активен')
        total_wifi_count = wifi_query.count()
        active_wifi_count = wifi_query.filter_by(status='Активен').count()
        recent_wifi = wifi_query.order_by(GuestWifi.created_at.desc()).limit(5).all()
        upcoming_shifts = personal_upcoming_shifts(user, today, tomorrow).all() if dashboard_access['shifts'] else []

        return render_template(
            'dashboard/ip_index.html',
            **dashboard_summary(authorized_access, dashboard_org_ids, today),
            organization=db.session.get(Organization, dashboard_org_ids[0]) if len(dashboard_org_ids) == 1 else None,
            devices_count=devices_count,
            recent_devices=recent_devices,
            active_providers_count=active_providers.count(),
            active_providers=active_providers.order_by(Provider.created_at.desc()).limit(5).all(),
            total_wifi_count=total_wifi_count,
            active_wifi_count=active_wifi_count,
            recent_wifi=recent_wifi,
            cubes_count=cubes_query.count(),
            upcoming_shifts=upcoming_shifts,
            today=today,
            tomorrow=tomorrow,
            quick_actions=quick_actions,
            dashboard_access=dashboard_access,
            dashboard_widgets=dashboard_widgets, dashboard_hidden=dashboard_hidden,
        )

    devices_count = devices_query.count()
    dashboard_providers = providers_query
    active_providers_count = dashboard_providers.filter_by(status="Активен").count()

    users_count = User.query.filter(User.organization_id.in_(dashboard_org_ids)).count() if dashboard_access['users'] else 0

    articles_count = organization_dashboard_query(Article, dashboard_org_ids).filter_by(is_published=True).count() if dashboard_access['articles'] else 0
    notes_count = organization_dashboard_query(Note, dashboard_org_ids).count() if dashboard_access['notes'] else 0

    # Ближайшие смены (на сегодня и завтра)

    # ⬇⬇⬇ ФИЛЬТР ПО ОРГАНИЗАЦИИ ⬇⬇⬇
    if dashboard_access['shifts']:
        upcoming_shifts = organization_dashboard_query(Shift, dashboard_org_ids).filter(
            Shift.shift_date.between(today, tomorrow)
        ).order_by(Shift.shift_date, Shift.start_time).limit(10).all()
    else:
        upcoming_shifts = []
    # ⬆⬆⬆ КОНЕЦ БЛОКА ⬆⬆⬆

    # ⚠️ Дубль запроса upcoming_shifts — удалён, оставлен только один
    # (см. выше). Второй запрос затирал бы результат фильтра по организации.

    devices_by_type = devices_query.with_entities(
        Device.type, func.count(Device.id).label('count')
    ).group_by(Device.type).order_by(func.count(Device.id).desc(), Device.type).limit(20).all() if dashboard_access['devices'] else []

    devices_by_status = devices_query.with_entities(
        Device.status, func.count(Device.id).label('count')
    ).group_by(Device.status).order_by(func.count(Device.id).desc(), Device.status).limit(20).all() if dashboard_access['devices'] else []

    recent_devices = devices_query.order_by(Device.created_at.desc()).limit(5).all()
    active_providers = dashboard_providers.filter_by(status="Активен").order_by(Provider.created_at.desc()).limit(5).all() if dashboard_access['providers'] else []

    providers_by_city = providers_query.with_entities(
        Provider.city, func.count(Provider.id).label('count')
    ).group_by(Provider.city).order_by(func.count(Provider.id).desc(), Provider.city).limit(20).all() if dashboard_access['providers'] else []

    cost_by_service = providers_query.with_entities(
        Provider.service_type,
        func.coalesce(func.sum(Provider.price), 0).label('total_cost')
    ).filter(Provider.status == "Активен").group_by(Provider.service_type)\
    .order_by(func.coalesce(func.sum(Provider.price), 0).desc(), Provider.service_type).limit(20).all() if dashboard_access['providers'] else []
    total_monthly_cost = (providers_query.filter(Provider.status == "Активен")
                          .with_entities(func.coalesce(func.sum(Provider.price), 0)).scalar()
                          if dashboard_access['providers'] else 0)
    cubes_list = cubes_query.order_by(SoftwareCube.created_at.desc(), SoftwareCube.id.desc()).limit(20).all() if dashboard_access['cubes'] else []
    total_cubes_price = (cubes_query.with_entities(func.coalesce(func.sum(SoftwareCube.price), 0)).scalar()
                         if dashboard_access['cubes'] else 0)
    cubes_count = cubes_query.count() if dashboard_access['cubes'] else 0

    total_wifi_count = wifi_query.count() if dashboard_access['guest_wifi'] else 0
    logger.debug("wifi")
    active_wifi_count = wifi_query.filter_by(status='Активен').count() if dashboard_access['guest_wifi'] else 0
    logger.debug("wifi gu")
    wifi_cities_count = wifi_query.with_entities(GuestWifi.city).distinct().count() if dashboard_access['guest_wifi'] else 0
    logger.debug("wifi cities")
    recent_wifi = wifi_query.order_by(GuestWifi.created_at.desc()).limit(5).all() if dashboard_access['guest_wifi'] else []
    logger.debug("resent wifi")
    wifi_by_city = wifi_query.with_entities(
        GuestWifi.city,
        func.count(GuestWifi.id).label('count'),
        func.sum(GuestWifi.price).label('total_price')
    ).group_by(GuestWifi.city).order_by(func.count(GuestWifi.id).desc(), GuestWifi.city).limit(20).all() if dashboard_access['guest_wifi'] else []
    logger.debug("city by wif")

    # ========== ККМ СТАТИСТИКА (заглушка) ==========
    kkm_stats = {
        "kkt_error": 0, "sessions_open": 0, "sessions_overdue": 0,
        "kkt_ok": 0, "printer_ok": 0, "printer_error": 0,
        "terminal_ok": 0, "terminal_error": 0,
        "online_objects": 0, "offline_objects": 0,
        "has_data": 0, "problems": [],
    } if not dashboard_access['kkm'] else _collect_kkm_stats()
    logger.debug("kkm")
    current_user = get_current_user()
    logger.debug("Index doindexen")
    return render_template(
        'dashboard/index.html',
        **dashboard_summary(authorized_access, dashboard_org_ids, today),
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
        cubes_list=cubes_list, cubes_count=cubes_count,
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
        quick_actions=quick_actions,
        dashboard_access=dashboard_access,
        dashboard_widgets=dashboard_widgets, dashboard_hidden=dashboard_hidden,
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
    cube_import_context = {}
    if data_type == 'cubes.cubes':
        from templates.cubes.cubes import cube_organizations, is_global_cube_admin
        cube_import_context = {
            'organizations': cube_organizations(),
            'current_org_id': session.get('current_org_id', get_current_user().organization_id),
            'is_global_cube_admin': is_global_cube_admin(),
        }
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
                         page_title=f"Импорт {page_titles[data_type]}",
                         **cube_import_context)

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
