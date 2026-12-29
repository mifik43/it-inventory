from flask import has_request_context, request
from sqlalchemy import event
from sqlalchemy.orm import Session

_REQUEST_CACHE = 'inventory.module_settings'


@event.listens_for(Session, 'before_flush')
def _invalidate_changed_module_flags(orm_session, _flush_context, _instances):
    # A rare same-request change (including administrative initialization)
    # must not leave the snapshot stale. No cache survives the HTTP request.
    if not has_request_context() or _REQUEST_CACHE not in request.environ:
        return
    from models import ModuleSettings
    if any(isinstance(item, ModuleSettings) for item in
           (*orm_session.new, *orm_session.dirty, *orm_session.deleted)):
        request.environ.pop(_REQUEST_CACHE, None)
        orm_session.info['_module_settings_touched'] = True


@event.listens_for(Session, 'after_commit')
@event.listens_for(Session, 'after_rollback')
def _clear_changed_module_flags(orm_session):
    if orm_session.info.pop('_module_settings_touched', False) and has_request_context():
        request.environ.pop(_REQUEST_CACHE, None)


# Список всех модулей системы.
# Ключ используется как идентификатор, display_name — отображаемое имя.
MODULES = [
    {'key': 'changes', 'name': 'ITSM · Плановые изменения', 'icon': 'bi-calendar2-check'},
    {'key': 'cmdb', 'name': 'ITSM · Карта зависимостей', 'icon': 'bi-diagram-3'},
    {'key': 'recurring_tasks', 'name': 'ITSM · Повторяющиеся задачи', 'icon': 'bi-arrow-repeat'},
    {'key': 'employee_lifecycle', 'name': 'ITSM · Жизненный цикл сотрудников', 'icon': 'bi-person-check'},
    {'key': 'itsm', 'name': 'ITSM · База решений и отчёты', 'icon': 'bi-journal-check'},
    {'key': 'news', 'name': 'Корпоративные новости', 'icon': 'bi-newspaper'},
    {'key': 'deadlines', 'name': 'Сроки и ТО', 'icon': 'bi-calendar-check'},
    {'key': 'ipam', 'name': 'IPAM · Подсети и адреса', 'icon': 'bi-diagram-3'},
    {'key': 'inventory', 'name': 'Инвентаризация и QR-коды', 'icon': 'bi-qr-code-scan'},
    {'key': 'warehouse', 'name': 'Склад и движение', 'icon': 'bi-box-seam'},
    {'key': 'helpdesk', 'name': 'Заявки HelpDesk', 'icon': 'bi-headset'},
    {'key': 'sites', 'name': 'Паспорта объектов', 'icon': 'bi-geo-alt'},
    {'key': 'expenses', 'name': 'Внутренние расходы', 'icon': 'bi-receipt'},
    {'key': 'devices',        'name': 'Устройства',              'icon': 'bi-pc-display'},
    {'key': 'providers',      'name': 'Провайдеры',              'icon': 'bi-wifi'},
    {'key': 'guest_wifi',     'name': 'Гостевой WiFi',           'icon': 'bi-router'},
    {'key': 'cubes',          'name': 'Программы (Кубы)',        'icon': 'bi-box'},
    {'key': 'todo',           'name': 'Задачи',                  'icon': 'bi-check-square'},
    {'key': 'shifts',         'name': 'График смен',             'icon': 'bi-calendar-week'},
    {'key': 'articles',       'name': 'Статьи',                  'icon': 'bi-journal-text'},
    {'key': 'notes',          'name': 'Заметки',                 'icon': 'bi-sticky'},
    {'key': 'organizations',  'name': 'Организации',             'icon': 'bi-building'},
    {'key': 'users',          'name': 'Пользователи',            'icon': 'bi-people'},
    {'key': 'roles',          'name': 'Роли',                    'icon': 'bi-shield-lock'},
    {'key': 'password_manager', 'name': 'Менеджер паролей',      'icon': 'bi-key'},
    {'key': 'network_scan',   'name': 'Сканирование сети',       'icon': 'bi-radar'},
    {'key': 'security_scan',  'name': 'Сканирование безопасности','icon': 'bi-shield-check'},
    {'key': 'checklist',      'name': 'Чек-лист',                'icon': 'bi-clipboard-check'},
    {'key': 'social',         'name': 'Реклама и соцсети',          'icon': 'bi-share'},
    {'key': 'wtware',         'name': 'WTware',                  'icon': 'bi-terminal'},
    {'key': 'scripts',        'name': 'Скрипты',                 'icon': 'bi-terminal'},
    {'key': 'monitoring', 'name': 'Мониторинг системы', 'icon': 'bi-activity'},
    {'key': 'kkm', 'name': 'ККМ мониторинг', 'icon': 'bi-hdd-network'},
    {'key': 'chat', 'name': 'Корпоративный чат', 'icon': 'bi-chat-dots'},
    {'key': 'documents', 'name': 'Документооборот', 'icon': 'bi-folder2-open'},
    {'key': 'time_tracking', 'name': 'Учёт рабочего времени', 'icon': 'bi-clock-history'},
    {'key': 'help', 'name': 'Справка', 'icon': 'bi-question-circle'},
    {'key': 'search', 'name': 'Глобальный поиск', 'icon': 'bi-search'},
]

BLUEPRINT_MODULES = {
    'changes': 'changes', 'cmdb': 'cmdb', 'recurring_tasks': 'recurring_tasks',
    'employee_lifecycle': 'employee_lifecycle', 'itsm_knowledge': 'itsm', 'itsm_report': 'itsm', 'itsm_workspace': 'itsm', 'itsm_problems': 'itsm',
    'news': 'news',
    'deadlines': 'deadlines',
    'ipam': 'ipam',
    'inventory': 'inventory',
    'warehouse': 'warehouse',
    'helpdesk': 'helpdesk',
    'sites': 'sites',
    'providers': 'providers',
    'devices': 'devices',
    'cubes': 'cubes',
    'guest_wifi': 'guest_wifi',
    'organizations': 'organizations',
    'notes': 'notes',
    'articles': 'articles',
    'todo': 'todo',
    'shifts': 'shifts',
    'network_scan': 'network_scan',
    'wtware': 'wtware',
    'script': 'scripts',
    'social': 'social',
    'marketing': 'social',
    'publication': 'social',
    'marketing_media': 'social',
    'marketing_analytics': 'social',
    'checklist': 'checklist',
    'password_manager': 'password_manager',
    'security_scan': 'security_scan',
    'monitoring': 'monitoring',
    'availability': 'monitoring',
    'db_monitoring': 'monitoring',
    'time_tracking': 'time_tracking',
    'documents': 'documents',
    'kkm': 'kkm',
    'chat': 'chat',
    'help': 'help',
    'expenses': 'expenses',
    'global_search': 'search',
}

# Authentication, permissions and module administration are the control plane.
# Keeping them available ensures disabled modules can always be re-enabled.
CORE_BLUEPRINTS = {'admin_modules', 'admin_settings'}

MODULE_BLUEPRINTS = set(BLUEPRINT_MODULES)
CORE_MODULE_KEYS = {'users', 'roles'}

# Legacy keys from previous releases that map to a containing module.
MODULE_ALIASES = {
    'network_graph': 'network_scan',
    'knowledge_diagrams': 'articles',
}


def is_module_enabled(module_key):
    """Проверяет, включён ли модуль."""
    module_key = MODULE_ALIASES.get(module_key, module_key)
    from models import ModuleSettings

    # Navigation and dashboard call this dozens of times. Use a single snapshot
    # only for this HTTP read request, never across requests or Socket.IO events.
    # Mutations/background workers continue to read the current database value.
    if (has_request_context() and request.method in ('GET', 'HEAD')
            and not hasattr(request, 'sid') and request.blueprint not in CORE_BLUEPRINTS):
        if _REQUEST_CACHE not in request.environ:
            request.environ[_REQUEST_CACHE] = dict(ModuleSettings.query.with_entities(
                ModuleSettings.module_key, ModuleSettings.is_enabled).all())
        return request.environ[_REQUEST_CACHE].get(module_key, True)

    setting = ModuleSettings.query.filter_by(module_key=module_key).first()
    # Access is permission-gated separately; newly registered modules are enabled.
    return setting.is_enabled if setting else True


def is_blueprint_enabled(blueprint_name):
    """Return whether the module serving a blueprint is enabled.

    Unmapped blueprints are treated as core/application infrastructure and are
    not blocked by module switches.
    """
    module_key = BLUEPRINT_MODULES.get(blueprint_name)
    return module_key is None or is_module_enabled(module_key)


def get_all_module_settings():
    """Возвращает список словарей со статусами всех модулей."""
    from models import ModuleSettings
    result = []
    for m in MODULES:
        setting = ModuleSettings.query.filter_by(module_key=m['key']).first()
        enabled = setting.is_enabled if setting else True
        result.append({
            'key': m['key'],
            'name': m['name'],
            'icon': m['icon'],
            'enabled': enabled,
        })
    return result


def ensure_module_settings():
    """Создаёт записи для всех модулей, если их ещё нет."""
    from models import ModuleSettings
    from templates.base.database_helper import db
    created = 0
    for m in MODULES:
        existing = ModuleSettings.query.filter_by(module_key=m['key']).first()
        if not existing:
            db.session.add(ModuleSettings(
                module_key=m['key'],
                display_name=m['name'],
                is_enabled=True,
            ))
            created += 1
    if created:
        db.session.commit()
    return created
