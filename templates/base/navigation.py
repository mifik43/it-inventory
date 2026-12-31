from .requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions
from flask import current_app, url_for
from .module_registry import is_module_enabled
from templates.search.access import SEARCH_LINK_PERMISSIONS, searchable_modules

# ========== БАЗОВЫЕ КЛАССЫ ==========

class DrawableMenuItem:
    def __init__(self, icon, button_class="nav-link"):
        self.icon = icon
        self.button_class = button_class

    def is_allowed(self):
        return True

    def is_active(self, url):
        return True

    def draw(self, url):
        return ""


class MenuItem(DrawableMenuItem):
    def __init__(self, icon: str, name: str, url: str,
                 urls_to_be_active: list, permissions: list,
                 button_class="nav-link", module_key=None, required_all=None):
        super().__init__(icon, button_class)
        self.name = name
        self.url = url
        self.urls_to_be_active = urls_to_be_active
        self.permissions = permissions
        self.module_key = module_key
        self.required_all = set(required_all or ())

    def is_allowed(self):
        if self.module_key and not is_module_enabled(self.module_key):
            return False
        user = get_current_user()
        if not user:
            return False
        user_permissions = get_current_user_permissions()
        if not self.required_all.issubset(user_permissions):
            return False
        if len(self.permissions) == 0:
            return True
        for p in self.permissions:
            if p in user_permissions:
                return True
        return False

    def is_active(self, url):
        return url in self.urls_to_be_active

    def draw(self, url):
        active = "active" if self.is_active(url) else ""
        if not self.is_allowed():
            return ""
        try:
            url_for_result = url_for(self.url) if self.url and self.url != 'index' else '/'
        except Exception:
            url_for_result = '#'
        current = 'aria-current="page"' if active else ''
        return f"""
            <li>
                <a class="{self.button_class} {active}" href="{url_for_result}" {current}>
                    <i class="bi {self.icon}"></i> {self.name}
                </a>
            </li>
        """


class SimpleMenu(DrawableMenuItem):
    def __init__(self, icon: str = "", module_key=None):
        super().__init__(icon)
        self.items = []
        self.module_key = module_key

    def add_item(self, item: DrawableMenuItem):
        self.items.append(item)

    def draw(self, url):
        return "".join(i.draw(url) for i in self.items)

    def is_allowed(self):
        if self.module_key and not is_module_enabled(self.module_key):
            return False
        return any(i.is_allowed() for i in self.items)

    def is_active(self, url):
        return (not self.module_key or is_module_enabled(self.module_key)) and any(
            i.is_active(url) and i.is_allowed() for i in self.items
        )


class DropDownMenu(SimpleMenu):
    def __init__(self, icon: str, name: str, module_key=None):
        super().__init__(icon, module_key=module_key)
        self.name = name

    def draw(self, url):
        if self.module_key and not is_module_enabled(self.module_key):
            return ""
        links = super().draw(url)
        if not links:
            return ""
        opened = ' open' if self.is_active(url) else ''
        active = ' menu-current' if opened else ''
        return f'<li><details class="menu-group{active}"{opened}><summary class="nav-link"><i class="bi {self.icon}" aria-hidden="true"></i> <span>{self.name}</span></summary><ul>{links}</ul></details></li>'

# ========== БАЗА ЗНАНИЙ ==========

def create_knowledge_base_menu():
    """База знаний: статьи, заметки, схемы, граф связей."""
    menu = DropDownMenu(name="База знаний", icon="bi-journal-text")

    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-journal-text", name="Статьи",
        url="articles.articles_list",
        urls_to_be_active=[
            'articles.articles_list', 'articles.view_article',
            'articles.add_article', 'articles.edit_article',
        ],
        permissions=[Permissions.articles_read, Permissions.articles_manage],
        module_key="articles",
    ))

    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-sticky", name="Заметки",
        url="notes.notes_list",
        urls_to_be_active=['notes.notes_list', 'notes.add_note', 'notes.edit_note'],
        permissions=[Permissions.notes_manage, Permissions.notes_read],
        module_key="notes",
    ))

    # ✅ СХЕМЫ (диаграммы) — здесь, внутри базы знаний
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-diagram-3", name="Схемы",
        url="articles.diagrams_list",
        urls_to_be_active=[
            'articles.diagrams_list',
            'articles.diagram_view',
            'articles.diagram_edit',
            'articles.diagram_create',
        ],
        permissions=[Permissions.articles_read, Permissions.articles_manage],
        module_key="articles",
    ))

    return menu


# ========== НА ОБСЛУЖИВАНИИ ==========

def create_operations_menu():
    """Рабочие инструменты для всех сотрудников."""
    menu = DropDownMenu(name="На обслуживании", icon="bi-tools")

    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-pc-display", name="Устройства",
        url="devices.devices",
        urls_to_be_active=["devices.devices", "devices.card", "devices.add_device", "devices.edit_device", "devices.equipment"],
        permissions=[Permissions.devices_manage, Permissions.devices_read],
        module_key="devices",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-wifi", name="Провайдеры",
        url="providers.providers",
        urls_to_be_active=['providers.providers', 'providers.add_provider', 'providers.edit_provider'],
        permissions=[Permissions.providers_manage, Permissions.providers_read],
        module_key="providers",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-router", name="Гостевой WiFi",
        url="guest_wifi.guest_wifi",
        urls_to_be_active=['guest_wifi.guest_wifi', 'guest_wifi.add_guest_wifi', 'guest_wifi.edit_guest_wifi'],
        permissions=[Permissions.guest_wifi_manage, Permissions.guest_wifi_read],
        module_key="guest_wifi",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-box", name="Программы (Кубы)",
        url="cubes.cubes",
        urls_to_be_active=['cubes.cubes', 'cubes.add_cube', 'cubes.edit_cube'],
        permissions=[Permissions.cubes_manage, Permissions.cubes_read],
        module_key="cubes",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-terminal", name="WTware Конфигурации",
        url="wtware.wtware_list",
        urls_to_be_active=['wtware.wtware_list', 'wtware.add_wtware', 'wtware.edit_wtware', 'wtware.wtware_revisions', 'wtware.import_wtware'],
        permissions=[Permissions.wtware_manage, Permissions.wtware_read],
        module_key="wtware",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-clock-history", name="История развертываний",
        url="wtware.wtware_deployments",
        urls_to_be_active=['wtware.wtware_deployments'],
        permissions=[Permissions.wtware_manage, Permissions.wtware_read],
        module_key="wtware",
    ))

    return menu


# ========== ОРГАНИЗАЦИИ ==========

def create_organizations_menu():
    menu = DropDownMenu(name="Организации", icon="bi-building", module_key="organizations")
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-building", name="Список организаций",
        url="organizations.organizations",
        urls_to_be_active=[
            'organizations.organizations',
            'organizations.add_organization',
            'organizations.edit_organization',
        ],
        permissions=[Permissions.organizations_manage, Permissions.organizations_read],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-eye", name="Обзор организаций (только чтение)",
        url="organizations.observe_index",
        urls_to_be_active=['organizations.observe_index', 'organizations.observe_detail',
                           'organizations.observe_record', 'organizations.observe_document'],
        permissions=[Permissions.organizations_observe_all, Permissions.organizations_observe_children],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-diagram-2", name="Иерархия организаций",
        url="organizations.hierarchy",
        urls_to_be_active=['organizations.hierarchy'],
        permissions=[Permissions.organizations_manage],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-people", name="Пользователи по организациям",
        url="organizations.users_by_organization",
        urls_to_be_active=['organizations.users_by_organization'],
        permissions=[Permissions.organizations_manage],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-bar-chart", name="Отчёт по активности",
        url="organizations.activity_report",
        urls_to_be_active=['organizations.activity_report'],
        permissions=[Permissions.organizations_manage],
    ))
    return menu


# ========== ПРОСТОЕ МЕНЮ (задачи, смены, скрипты) ==========

def create_tasks_link():
    return MenuItem(
        icon="bi-check-square", name="Задачи",
        url="todo.todo",
        urls_to_be_active=['todo.todo', 'todo.add_todo', 'todo.edit_todo', 'todo.detail'],
        permissions=[Permissions.todo_manage, Permissions.todo_read, Permissions.todo_submit, Permissions.todo_assigned_work],
        module_key="todo",
    )


def create_scripts_link():
    return MenuItem(
        icon="bi-terminal", name="Скрипты",
        url="script.script_list",
        urls_to_be_active=['script.script_list'],
        permissions=[Permissions.scripts_read, Permissions.scripts_manage],
        module_key="scripts",
    )


# ========== СКАНИРОВАНИЕ ==========

def create_scanning_menu():
    """Сканирование сети."""
    menu = DropDownMenu(name="Сканирование", icon="bi-radar")
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-diagram-3", name="Сканирование сети",
        url="network_scan.network_scan",
        urls_to_be_active=[
            'network_scan.network_scan',
            'network_scan.network_scan_results',
            'network_scan.network_devices', 'network_scan.network_scan_progress',
        ],
        module_key="network_scan", permissions=[Permissions.network_scan_manage, Permissions.network_scan_read,
                                                Permissions.security_scan_manage, Permissions.security_scan_read],
    ))
    # Граф связей перенесён в «База знаний», но при желании можно оставить и здесь
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-diagram-3", name="Карта сети",
        url="network_scan.graph_list",
        urls_to_be_active=[
            'network_scan.graph_list',
            'network_scan.create_graph',
            'network_scan.view_graph',
        ],
        module_key="network_scan", permissions=[Permissions.network_scan_manage, Permissions.network_scan_read,
                                                Permissions.network_graph_manage, Permissions.network_graph_read],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-list-check", name="Разрешённые сети",
        url="security_scan.whitelist",
        urls_to_be_active=['security_scan.whitelist'],
        module_key="security_scan", permissions=[Permissions.security_scan_whitelist],
    ))
    return menu


# ========== АДМИНИСТРИРОВАНИЕ ==========

def create_administration_menu():
    menu = DropDownMenu(name="Администрирование", icon="bi-shield-lock")
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-people", name="Пользователи",
        url="users.users",
        urls_to_be_active=['users.users', 'users.create_user', 'users.edit_user'],
        permissions=[Permissions.users_manage, Permissions.users_read],
        module_key="users",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-calendar-week", name="Роли",
        url="roles.roles",
        urls_to_be_active=['roles.roles', 'roles.create_role', 'roles.edit_role'],
        permissions=[], required_all=[Permissions.roles_manage, Permissions.roles_read, Permissions.organizations_manage_all],
        module_key="roles",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-key", name="Пароли",
        url="password_manager.folders",
        urls_to_be_active=[
            'password_manager.folders',
            'password_manager.folder_entries',
            'password_manager.view_entry',
            'password_manager.history', 'password_manager.add_entry', 'password_manager.edit_entry',
            'password_manager.search',
        ],
        permissions=[Permissions.password_manager_read, Permissions.password_manager_manage],
        module_key="password_manager",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-toggles", name="Модули",
        url="admin_modules.modules_list",
        urls_to_be_active=['admin_modules.modules_list'],
        permissions=[], required_all=[Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.system_settings_manage],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-heart-pulse", name="Состояние сервисов",
        url="monitoring.health",
        urls_to_be_active=['monitoring.health'], module_key='monitoring',
        permissions=[], required_all=[Permissions.roles_manage, Permissions.organizations_manage_all],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-activity", name="Мониторинг",
        url="monitoring.index",
        urls_to_be_active=['monitoring.index'], module_key='monitoring',
        permissions=[], required_all=[Permissions.roles_manage, Permissions.organizations_manage_all],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-database", name="Мониторинг БД",
        url="db_monitoring.index",
        urls_to_be_active=['db_monitoring.index'],
        permissions=[], required_all=[Permissions.roles_manage, Permissions.organizations_manage_all],
        module_key="monitoring",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-sliders", name="Настройки системы",
        url="admin_settings.system_settings",
        urls_to_be_active=['admin_settings.system_settings'],
        permissions=[], required_all=[Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.system_settings_manage],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-people", name="Сотрудники (учёт времени)",
        url="time_tracking.employees_list",
        urls_to_be_active=['time_tracking.employees_list'], module_key='time_tracking',
        permissions=[Permissions.time_tracking_manage],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-calendar-x", name="Отсутствия",
        url="time_tracking.absences_list",
        urls_to_be_active=['time_tracking.absences_list', 'time_tracking.employee_absences'], module_key='time_tracking',
        permissions=[Permissions.roles_manage],
    ))
    return menu


# ========== КАДРОВОЕ ==========

def create_hr_menu():
    menu = DropDownMenu(name="Кадровое", icon="bi-people", module_key="shifts")
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-calendar-week", name="График смен",
        url="shifts.shifts_list",
        urls_to_be_active=['shifts.shifts_list', 'shifts.add_shift', 'shifts.edit_shift', 'shifts.stats'],
        permissions=[Permissions.shifts_manage, Permissions.shifts_read],
        module_key="shifts",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-calendar3", name="Календарь",
        url="shifts.calendar",
        urls_to_be_active=['shifts.calendar', 'shifts.add_status'],
        permissions=[Permissions.shifts_manage, Permissions.shifts_read],
        module_key="shifts",
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-calendar-range", name="Графики работы",
        url="shifts.patterns_list",
        urls_to_be_active=[
            'shifts.patterns_list', 'shifts.add_pattern',
            'shifts.edit_pattern', 'shifts.generate_pattern',
        ],
        permissions=[Permissions.shifts_manage, Permissions.shifts_read],
        module_key="shifts",
    ))
    return menu


# ========== БЕЗОПАСНОСТЬ ==========

def create_chat_link():
    return MenuItem(
        icon="bi-chat-dots", name="Чат",
        url="chat.chat_page",
        urls_to_be_active=['chat.chat_page'],
        permissions=[Permissions.chat_access],
        module_key="chat",
    )


def create_global_search_link():
    return MenuItem(
        icon="bi-search", name="Поиск по сайту",
        url="global_search.index",
        urls_to_be_active=['global_search.index'],
        permissions=list(SEARCH_LINK_PERMISSIONS),
        module_key="search",
    )


def create_social_menu():
    menu = DropDownMenu(name="Реклама и соцсети", icon="bi-megaphone", module_key="social")
    rights = [Permissions.social_read, Permissions.social_manage, Permissions.social_approve, Permissions.social_publish, Permissions.social_accounts_manage]
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-kanban", name="Контент-план",
        url="marketing.index", module_key="social",
        urls_to_be_active=['marketing.index', 'marketing.content_create', 'marketing.content_detail', 'marketing.content_edit'],
        permissions=rights,
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-megaphone", name="Кампании",
        url="marketing.campaigns", module_key="social",
        urls_to_be_active=['marketing.campaigns', 'marketing.campaign_create', 'marketing.campaign_edit'],
        permissions=rights,
    ))

    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-send", name="Центр публикаций",
        url="publication.index", module_key="social",
        urls_to_be_active=['publication.index', 'publication.accounts', 'publication.account_create', 'publication.account_edit', 'publication.queue', 'publication.platform_catalog'],
        permissions=rights,
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-images", name="Медиатека",
        url="marketing_media.index", module_key="social",
        urls_to_be_active=['marketing_media.index', 'marketing_media.detail', 'marketing_media.create', 'marketing_media.pick', 'marketing_media.edit'],
        permissions=rights,
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-graph-up", name="Аналитика рекламы",
        url="marketing_analytics.index", module_key="social",
        urls_to_be_active=['marketing_analytics.index', 'marketing_analytics.record'],
        permissions=[Permissions.social_analytics, Permissions.social_analytics_manage],
    ))
    legacy = DropDownMenu("bi-archive", "Старые инструменты соцсетей", module_key="social")
    menu.add_item(legacy)
    legacy.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-clock-history", name="Старый журнал",
        url="social.social_history",
        module_key="social",
        urls_to_be_active=['social.social_history'],
        permissions=[Permissions.social_read, Permissions.social_manage],
    ))
    legacy.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-calendar-event", name="Запланированные",
        url="social.scheduled_posts",
        module_key="social",
        urls_to_be_active=['social.scheduled_posts'],
        permissions=[Permissions.social_read, Permissions.social_manage],
    ))
    legacy.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-gear", name="Старые настройки платформ",
        url="social.social_platforms",
        module_key="social",
        urls_to_be_active=['social.social_platforms'],
        permissions=[Permissions.social_manage],
    ))

    return menu    


# ========== ЧЕК-ЛИСТ ==========

def create_checklist_menu():
    menu = DropDownMenu(name="Чек-лист", icon="bi-clipboard-check", module_key="checklist")
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-clipboard-check", name="Чек-лист",
        url="checklist.checklist",
        urls_to_be_active=[
            'checklist.checklist',
            'checklist.add_checklist_task',
            'checklist.edit_checklist_task', 'checklist.import_checklist',
        ],
        permissions=[Permissions.checklist_read, Permissions.checklist_manage],
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", icon="bi-graph-up", name="Статистика",
        url="checklist.checklist_stats",
        urls_to_be_active=['checklist.checklist_stats'],
        permissions=[Permissions.checklist_read, Permissions.checklist_manage],
    ))
    return menu


# ========== ГЛАВНОЕ МЕНЮ ==========

def create_main_menu():
    """Compact top-level workspaces; existing route and module checks stay on leaves."""
    menu = SimpleMenu(icon="bi-speedometer2")

    def link(icon, name, endpoint, active, permissions, module=None):
        return MenuItem(icon, name, endpoint, active, permissions, module_key=module)

    def transfer(source, destination, endpoints):
        """Move selected existing links without duplicating their permission rules."""
        for endpoint in endpoints:
            item = next(i for i in source.items if isinstance(i, MenuItem) and i.url == endpoint)
            source.items.remove(item)
            destination.add_item(item)

    # Common actions are one click away; additional workspaces expand on demand.
    menu.add_item(link("bi-speedometer2", "Главная", "index", ["index"], []))
    menu.add_item(link("bi-headset", "Заявки", "helpdesk.index",
                      ["helpdesk.index", "helpdesk.detail", "helpdesk.create",
                       "helpdesk.board", "helpdesk.chats", "helpdesk.statistics", "helpdesk.portal", "helpdesk.service_catalog", "helpdesk.service_manage"],
                      [Permissions.helpdesk_submit, Permissions.helpdesk_manage], "helpdesk"))
    menu.add_item(create_chat_link())
    menu.add_item(link("bi-newspaper", "Новости", "news.index",
                      ["news.index", "news.detail", "news.create", "news.edit"], [], "news"))

    equipment = DropDownMenu("bi-pc-display", "Оборудование и склад")
    network = DropDownMenu("bi-diagram-3", "Сеть и доступ")
    operations = create_operations_menu()
    management = create_administration_menu()
    monitoring = DropDownMenu("bi-activity", "Мониторинг")
    work = DropDownMenu("bi-check-square", "Задачи и документы")
    staff = DropDownMenu("bi-people", "Сотрудники и графики")
    finance = DropDownMenu("bi-receipt", "Финансы и закупки")
    for group in (equipment, network, monitoring, work, staff, finance, create_social_menu(), management):
        menu.add_item(group)

    equipment.add_item(link("bi-geo-alt", "Объекты", "sites.index",
                            ["sites.index", "sites.detail", "sites.create", "sites.edit", "sites.new_task", "sites.choose", "sites.matching"],
                            [Permissions.sites_read], "sites"))
    transfer(operations, equipment, ("devices.devices", "cubes.cubes"))
    equipment.add_item(link("bi-box-seam", "Склад", "warehouse.index",
                            ["warehouse.index", "warehouse.device", "warehouse.receive", "warehouse.create_item",
                             "warehouse.item", "warehouse.history"], [Permissions.warehouse_read], "warehouse"))
    if is_module_enabled("devices"):
        if Permissions.warehouse_read in get_current_user_permissions():
            equipment.add_item(link("bi-printer", "Принтеры и картриджи", "warehouse.printers",
                                    ["warehouse.printers", "warehouse.printer"], [Permissions.devices_read], "warehouse"))
        equipment.add_item(link("bi-qr-code-scan", "Инвентаризация", "inventory.index",
                                ["inventory.index", "inventory.detail", "inventory.device", "inventory.labels"],
                                [Permissions.devices_read], "inventory"))
        if Permissions.deadlines_read in get_current_user_permissions():
            equipment.add_item(link("bi-calendar-check", "Сроки и ТО", "deadlines.index",
                                    ["deadlines.index", "deadlines.assets", "deadlines.detail", "deadlines.create", "deadlines.edit"],
                                    [Permissions.devices_read], "deadlines"))
        network.add_item(link("bi-display", "Подключения · RDP, SSH, VNC", "devices.connections",
                              ["devices.connections", "devices.connection_history", "devices.edit_equipment"],
                              [Permissions.devices_read], "devices"))
        if Permissions.ipam_read in get_current_user_permissions():
            network.add_item(link("bi-diagram-3", "IPAM · Подсети", "ipam.index",
                                  ["ipam.index", "ipam.detail"], [Permissions.devices_read], "ipam"))
        if Permissions.monitoring_read in get_current_user_permissions():
            monitoring.add_item(link("bi-activity", "Доступность устройств", "availability.index",
                                     ["availability.index", "availability.incidents", "availability.detail", "availability.configure"],
                                     [Permissions.devices_read], "monitoring"))

    transfer(management, network, ("password_manager.folders",))
    transfer(operations, network, ("providers.providers", "guest_wifi.guest_wifi"))
    network.add_item(create_scanning_menu())
    wtware = DropDownMenu("bi-terminal", "WTware", module_key="wtware")
    transfer(operations, wtware, ("wtware.wtware_list", "wtware.wtware_deployments"))
    network.add_item(wtware)
    network.add_item(create_scripts_link())

    if Permissions.organizations_manage_all in get_current_user_permissions():
        monitoring.add_item(link("bi-hdd-network", "ККМ Мониторинг", "kkm.index",
                                 ["kkm.index", "kkm.cards", "kkm.kkt_firmware", "kkm.auto_repair_log"],
                                 [Permissions.kkm_read, Permissions.kkm_manage], "kkm"))
    transfer(management, monitoring, ("monitoring.health", "monitoring.index", "db_monitoring.index"))

    work.add_item(create_tasks_link())
    itsm = DropDownMenu("bi-wrench-adjustable-circle", "ITSM · Сервисы")
    from templates.itsm.workspace import available_sections
    if available_sections():
        itsm.add_item(link("bi-grid-1x2", "Рабочее пространство IT", "itsm_workspace.index",
                           ["itsm_workspace.index"], [], "itsm"))
    itsm.add_item(link("bi-calendar2-check", "Управление изменениями", "changes.index",
                       ["changes.index", "changes.detail", "changes.create", "changes.edit"], [Permissions.change_read], "changes"))
    itsm.add_item(link("bi-diagram-3", "CMDB · Карта зависимостей", "cmdb.index",
                       ["cmdb.index", "cmdb.detail", "cmdb.create", "cmdb.edit"], [Permissions.cmdb_read], "cmdb"))
    if is_module_enabled("todo"):
        itsm.add_item(link("bi-arrow-repeat", "Повторяющиеся задачи", "recurring_tasks.index",
                           ["recurring_tasks.index", "recurring_tasks.detail", "recurring_tasks.create", "recurring_tasks.edit"],
                           [Permissions.recurring_tasks_read, Permissions.recurring_tasks_manage], "recurring_tasks"))
    if Permissions.users_read in get_current_user_permissions():
        itsm.add_item(link("bi-person-check", "Жизненный цикл сотрудников", "employee_lifecycle.index",
                           ["employee_lifecycle.index", "employee_lifecycle.detail", "employee_lifecycle.create"], [Permissions.employee_lifecycle_read], "employee_lifecycle"))
    if is_module_enabled("helpdesk") and Permissions.helpdesk_manage in get_current_user_permissions():
        itsm.add_item(link("bi-bug", "Управление проблемами", "itsm_problems.index",
                           ["itsm_problems.index", "itsm_problems.detail", "itsm_problems.create", "itsm_problems.edit"],
                           [Permissions.itsm_problem_read], "itsm"))
        itsm.add_item(link("bi-journal-check", "База решений HelpDesk", "itsm_knowledge.index",
                           ["itsm_knowledge.index", "itsm_knowledge.detail", "itsm_knowledge.create", "itsm_knowledge.edit"],
                           [Permissions.itsm_knowledge_read], "itsm"))
    itsm.add_item(link("bi-bar-chart-line", "Отчёт руководителя IT", "itsm_report.index",
                       ["itsm_report.index"], [Permissions.itsm_report_read], "itsm"))
    work.add_item(itsm)

    work.add_item(create_checklist_menu())
    work.add_item(link("bi-folder2-open", "Документооборот", "documents.index",
                       ["documents.index", "documents.create", "documents.view", "documents.my_approvals",
                        "documents.notifications", "documents.route_templates"],
                       [Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve], "documents"))
    work.add_item(create_knowledge_base_menu())
    work.add_item(link("bi-bell", "Центр уведомлений", "notifications.index", ["notifications.index"], []))

    staff.add_item(create_hr_menu())
    staff.add_item(link("bi-clock-history", "Учёт времени", "time_tracking.index",
                        ["time_tracking.index", "time_tracking.records", "time_tracking.site_view"], [Permissions.time_tracking_read, Permissions.time_tracking_manage], "time_tracking"))
    transfer(management, staff, ("time_tracking.employees_list", "time_tracking.absences_list"))

    finance.add_item(link("bi-receipt", "Внутренние расходы", "expenses.report",
                          ["expenses.report", "expenses.budget_history", "expenses.purchases",
                           "expenses.purchase_detail", "expenses.purchase_receipt"],
                          [Permissions.expenses_view, Permissions.expenses_manage], "expenses"))
    finance.add_item(link("bi-bar-chart-line", "Отчёт руководителя", "sites.manager_report",
                          ["sites.manager_report"], [Permissions.sites_read], "sites"))
    management.add_item(create_organizations_menu())
    management.add_item(link("bi-journal-text", "Журнал действий", "audit.index",
                             ["audit.index"], [Permissions.audit_view]))
    management.add_item(link("bi-shield-exclamation", "События безопасности", "audit.security",
                             ["audit.security"], [Permissions.audit_view]))

    if searchable_modules(get_current_user_permissions()):
        menu.add_item(create_global_search_link())
    menu.add_item(link("bi-question-circle", "Справка", "help.index",
                       ["help.index", "help.section"], [], "help"))
    if "developer_feedback" in current_app.blueprints:
        menu.add_item(link("bi-envelope", "Написать разработчику", "developer_feedback.index",
                           ["developer_feedback.index"], []))
    return menu
