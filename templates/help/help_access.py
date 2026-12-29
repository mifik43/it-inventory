"""One visibility policy for the help catalogue, article and contextual API.

Help text is global documentation, not operational data. Reading documentation
does not grant access to any organization, record, or operation described in it.
"""
from flask import current_app, url_for
from werkzeug.routing import BuildError

from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P
from templates.search.access import searchable_modules

PLAN = {P.social_read, P.social_manage, P.social_approve, P.social_publish, P.social_accounts_manage}
ANALYTICS = {P.social_analytics, P.social_analytics_manage}
STAFF = {P.helpdesk_manage}
TICKETS = STAFF | {P.helpdesk_submit}
NETWORK = {P.network_scan_read, P.network_scan_manage}
GRAPH = NETWORK | {P.network_graph_read, P.network_graph_manage}
SECURITY = {P.security_scan_read, P.security_scan_manage, P.security_scan_whitelist}
DEVICES = {P.devices_read}
FINANCE = {P.expenses_view, P.expenses_manage}

# group, required enabled modules, one or more permission sets (AND between sets,
# OR within each set). Empty tuples are intentionally available to any regular user.
TOPICS = {
    'dashboard': ('Начало работы', (), ()),
    'help': ('Начало работы', (), ()),
    'account': ('Начало работы', (), ()),
    'search': ('Начало работы', ('search',), ()),
    'notifications': ('Начало работы', (), ()),
    'news': ('Начало работы', ('news',), ()),
    'chat': ('Начало работы', ('chat',), ({P.chat_access},)),
    'helpdesk': ('Поддержка', ('helpdesk',), (TICKETS,)),
    'helpdesk_statistics': ('Поддержка', ('helpdesk',), (STAFF,)),
    'sites': ('Оборудование и склад', ('sites',), ({P.sites_read},)),
    'devices': ('Оборудование и склад', ('devices',), (DEVICES,)),
    'inventory': ('Оборудование и склад', ('devices', 'inventory'), (DEVICES,)),
    'warehouse': ('Оборудование и склад', ('warehouse',), ({P.warehouse_read},)),
    'deadlines': ('Оборудование и склад', ('devices', 'deadlines'), (DEVICES, {P.deadlines_read})),
    'cubes': ('Оборудование и склад', ('cubes',), ({P.cubes_read, P.cubes_manage},)),
    'remote_access': ('Сеть и доступ', ('devices',), (DEVICES,)),
    'ipam': ('Сеть и доступ', ('devices', 'ipam'), (DEVICES, {P.ipam_read})),
    'network_scan': ('Сеть и доступ', ('network_scan',), (NETWORK,)),
    'network_graph': ('Сеть и доступ', ('network_scan',), (GRAPH,)),
    'security_scan': ('Сеть и доступ', ('security_scan',), (SECURITY,)),
    'providers': ('Сеть и доступ', ('providers',), ({P.providers_read, P.providers_manage},)),
    'guest_wifi': ('Сеть и доступ', ('guest_wifi',), ({P.guest_wifi_read, P.guest_wifi_manage},)),
    'password_manager': ('Сеть и доступ', ('password_manager',), ({P.password_manager_read},)),
    'wtware': ('Сеть и доступ', ('wtware',), ({P.wtware_read, P.wtware_manage},)),
    'scripts': ('Сеть и доступ', ('scripts',), ({P.scripts_read, P.scripts_manage},)),
    'monitoring': ('Мониторинг', ('devices', 'monitoring'), (DEVICES, {P.monitoring_read})),
    'backup': ('Мониторинг', ('monitoring',), ({P.roles_manage}, {P.organizations_manage_all})),
    'kkm': ('Мониторинг', ('kkm',), ({P.organizations_manage_all}, {P.kkm_read, P.kkm_manage})),
    'changes': ('ITSM', ('changes',), ({P.change_read},)),
    'cmdb': ('ITSM', ('cmdb',), ({P.cmdb_read},)),
    'recurring_tasks': ('ITSM', ('todo', 'recurring_tasks'), ({P.recurring_tasks_read, P.recurring_tasks_manage},)),
    'employee_lifecycle': ('ITSM', ('employee_lifecycle',), ({P.employee_lifecycle_read}, {P.users_read})),
    'itsm_workspace': ('ITSM', ('itsm',), ()),
    'itsm': ('ITSM', ('itsm',), ({P.itsm_knowledge_read, P.itsm_report_read},)),
    'itsm_problems': ('ITSM', ('itsm', 'helpdesk'), ({P.itsm_problem_read}, {P.helpdesk_manage})),
    'itsm_knowledge': ('ITSM', ('itsm', 'helpdesk'), ({P.itsm_knowledge_read}, {P.helpdesk_manage})),
    'itsm_report': ('ITSM', ('itsm',), ({P.itsm_report_read},)),
    'todo': ('Задачи и документы', ('todo',), ({P.todo_read, P.todo_manage, P.todo_submit, P.todo_assigned_work},)),
    'checklist': ('Задачи и документы', ('checklist',), ({P.checklist_read, P.checklist_manage, P.checklist_export},)),
    'articles': ('Задачи и документы', ('articles',), ({P.articles_read, P.articles_manage},)),
    'notes': ('Задачи и документы', ('notes',), ({P.notes_read, P.notes_manage},)),
    'documents': ('Задачи и документы', ('documents',), ({P.documents_read, P.documents_manage, P.documents_approve},)),
    'shifts': ('Сотрудники и графики', ('shifts',), ({P.shifts_read, P.shifts_manage},)),
    'time_tracking': ('Сотрудники и графики', ('time_tracking',), ({P.time_tracking_read, P.time_tracking_manage},)),
    'expenses': ('Финансы и закупки', ('expenses',), (FINANCE,)),
    'social': ('Реклама и соцсети', ('social',), (PLAN,)),
    'publication': ('Реклама и соцсети', ('social',), (PLAN,)),
    'marketing_media': ('Реклама и соцсети', ('social',), (PLAN,)),
    'marketing_analytics': ('Реклама и соцсети', ('social',), (ANALYTICS,)),
    'organizations': ('Администрирование', ('organizations',), ({P.organizations_read, P.organizations_manage,
                       P.organizations_manage_all, P.organizations_manage_children, P.organizations_observe_all,
                       P.organizations_observe_children},)),
    'users': ('Администрирование', ('users',), ({P.users_read, P.users_manage},)),
    'roles': ('Администрирование', ('roles',), ({P.roles_read}, {P.roles_manage}, {P.organizations_manage_all})),
    'audit': ('Администрирование', (), ({P.audit_view},)),
    'admin_modules': ('Администрирование', (), ({P.roles_manage}, {P.organizations_manage_all}, {P.system_settings_manage})),
    'admin_settings': ('Администрирование', (), ({P.roles_manage}, {P.organizations_manage_all}, {P.system_settings_manage})),
}
GROUP_ORDER = tuple(dict.fromkeys(group for group, _, _ in TOPICS.values())) + ('Дополнительные инструкции',)

# Only read-only internal links; endpoints, labels and any extra permission sets
# come from source code, never editor-entered URLs. A missing route is not linked.
LINKS = {
    'dashboard': [('Открыть главную', 'index', ())],
    'account': [('Профиль', 'users.profile', ()), ('Сменить пароль', 'users.change_password', ())],
    'search': [('Поиск по сайту', 'global_search.index', ())],
    'notifications': [('Центр уведомлений', 'notifications.index', ())],
    'news': [('Лента новостей', 'news.index', ()), ('Создать новость', 'news.create', ({P.news_manage, P.news_publish_global},))],
    'chat': [('Открыть чат', 'chat.chat_page', ())],
    'helpdesk': [('Очередь заявок', 'helpdesk.index', ()), ('Новая заявка', 'helpdesk.create', ()), ('Каталог IT-услуг', 'helpdesk.service_catalog', ()),
                 ('Канбан-доска', 'helpdesk.board', ()), ('Чаты поддержки', 'helpdesk.chats', ())],
    'helpdesk_statistics': [('Статистика поддержки', 'helpdesk.statistics', ())],
    'itsm_problems': [('Открыть управление проблемами', 'itsm_problems.index', ())],
    'itsm_workspace': [('Открыть рабочее пространство IT', 'itsm_workspace.index', ())],
    'devices': [('Реестр устройств', 'devices.devices', ())],
    'sites': [('Паспорта объектов', 'sites.index', ())],
    'inventory': [('Инвентаризация', 'inventory.index', ())],
    'warehouse': [('Склад', 'warehouse.index', ())],
    'deadlines': [('Сроки и ТО', 'deadlines.index', ()), ('План по технике', 'deadlines.assets', ())],
    'remote_access': [('Подключения', 'devices.connections', ()), ('Журнал подключений', 'devices.connection_history', ({P.password_manager_read},)), ('Разрешённые подсети', 'devices.remote_networks', ({P.devices_manage}, {P.roles_manage}, {P.organizations_manage_all}, {P.remote_networks_manage}))],
    'ipam': [('Подсети', 'ipam.index', ())],
    'network_scan': [('Сканирование сети', 'network_scan.network_scan', ())],
    'network_graph': [('Карта сети', 'network_scan.graph_list', ())],
    'security_scan': [('Разрешённые сети', 'security_scan.whitelist', ({P.security_scan_whitelist},))],
    'password_manager': [('Менеджер паролей', 'password_manager.folders', ())],
    'monitoring': [('Доступность устройств', 'availability.index', ()), ('Центр аварий', 'availability.incidents', ())],
    'backup': [('Состояние сервисов', 'monitoring.health', ()), ('Мониторинг БД', 'db_monitoring.index', ()), ('Мониторинг системы', 'monitoring.index', ())],
    'expenses': [('Внутренние расходы', 'expenses.report', ())],
    'social': [('Контент-план', 'marketing.index', ()), ('Кампании', 'marketing.campaigns', ()),
               ('Новый материал — выбор площадки', 'marketing.content_create', ({P.social_manage},))],
    'publication': [('Центр публикаций', 'publication.index', ()),
                    ('Каталог площадок и профилей', 'publication.platform_catalog', ()),
                    ('Каналы и токены', 'publication.accounts', ({P.social_accounts_manage},)),
                    ('Новый материал — выбор площадки', 'marketing.content_create', ({P.social_manage},))],
    'marketing_media': [('Медиатека', 'marketing_media.index', ())],
    'marketing_analytics': [('Аналитика рекламы', 'marketing_analytics.index', ())],
    'audit': [('Журнал действий', 'audit.index', ()), ('Центр событий безопасности', 'audit.security', ())],
    'admin_modules': [('Настройки модулей', 'admin_modules.modules_list', ())],
    'admin_settings': [('Настройки системы', 'admin_settings.system_settings', ())],
}


def rights_match(rights, requirements):
    return all(rights.intersection(allowed) for allowed in requirements)


def can_view(key, rights=None):
    if not get_current_user() or not is_module_enabled('help'):
        return False
    rights = set(get_current_user_permissions()) if rights is None else rights
    if key == 'itsm_workspace':
        from templates.itsm.workspace import available_sections
        return bool(available_sections(rights))
    if key == 'search':
        return is_module_enabled('search') and bool(searchable_modules(rights))
    _, modules, requirements = TOPICS.get(key, ('Дополнительные инструкции', (), ()))
    return all(is_module_enabled(module) for module in modules) and rights_match(rights, requirements)


def quick_links(key, rights):
    links = []
    if not can_view(key, rights):
        return links
    for label, endpoint, requirements in LINKS.get(key, ()):
        if endpoint == 'devices.connection_history' and not is_module_enabled('password_manager'):
            continue
        if not rights_match(rights, requirements):
            continue
        if not any('GET' in rule.methods for rule in current_app.url_map.iter_rules() if rule.endpoint == endpoint):
            continue
        try:
            href = url_for(endpoint)
        except BuildError:
            continue
        links.append({'label': label, 'url': href})
    return links
