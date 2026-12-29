import enum


# ============================================================
# СПИСОК ВСЕХ РАЗРЕШЕНИЙ
# ============================================================

class Permissions(enum.Enum):
    # Дашборд / общее
    VIEW_DASHBOARD = "view_dashboard"
    EDIT_USERS = "edit_users"
    audit_view = 'audit_view'
    expenses_view = 'expenses_view'  # Financial data is not granted to Reader by default.
    expenses_manage = 'expenses_manage'

    # Пользователи
    users_read = 'users_read'
    users_manage = 'users_manage'

    # Роли
    roles_read = 'roles_read'
    roles_manage = 'roles_manage'

    inventory_read = 'inventory_read'
    inventory_manage = 'inventory_manage'
    warehouse_read = 'warehouse_read'
    warehouse_manage = 'warehouse_manage'
    helpdesk_submit = 'helpdesk_submit'
    helpdesk_manage = 'helpdesk_manage'
    sites_read = 'sites_read'
    sites_manage = 'sites_manage'

    # Устройства
    devices_read = 'devices_read'
    devices_manage = 'devices_manage'
    ipam_read = 'ipam_read'
    ipam_manage = 'ipam_manage'
    deadlines_read = 'deadlines_read'
    deadlines_manage = 'deadlines_manage'
    remote_connect = 'remote_connect'
    remote_diagnose = 'remote_diagnose'
    remote_networks_manage = 'remote_networks_manage'

    # Провайдеры
    providers_read = 'providers_read'
    providers_manage = 'providers_manage'

    # Гостевой WiFi
    guest_wifi_read = 'guest_wifi_read'
    guest_wifi_manage = 'guest_wifi_manage'

    # Кубы (программы)
    cubes_read = 'cubes_read'
    cubes_manage = 'cubes_manage'

    # Организации
    organizations_read = 'organizations_read'
    organizations_manage = 'organizations_manage'
    organizations_read_all = 'organizations_read_all'
    organizations_manage_all = 'organizations_manage_all'
    organizations_read_children = 'organizations_read_children'
    organizations_manage_children = 'organizations_manage_children'
    organizations_observe_all = 'organizations_observe_all'
    organizations_observe_children = 'organizations_observe_children'
    helpdesk_observe = 'helpdesk_observe'

    # Корпоративные новости (просмотр опубликованной ленты доступен всем сотрудникам).
    news_manage = 'news_manage'
    news_publish_global = 'news_publish_global'

    # Статьи
    articles_read = 'articles_read'
    articles_manage = 'articles_manage'

    # Заметки
    notes_read = 'notes_read'
    notes_manage = 'notes_manage'

    # Задачи
    todo_read = 'todo_read'
    todo_manage = 'todo_manage'
    todo_submit = 'todo_submit'
    todo_assigned_work = 'todo_assigned_work'

    # ITSM: отдельные права, без автоматического наследования обычными ролями.
    change_read = 'change_read'
    change_manage = 'change_manage'
    change_approve = 'change_approve'
    cmdb_read = 'cmdb_read'
    cmdb_manage = 'cmdb_manage'
    recurring_tasks_read = 'recurring_tasks_read'
    recurring_tasks_manage = 'recurring_tasks_manage'
    employee_lifecycle_read = 'employee_lifecycle_read'
    employee_lifecycle_manage = 'employee_lifecycle_manage'
    employee_lifecycle_approve = 'employee_lifecycle_approve'
    itsm_knowledge_read = 'itsm_knowledge_read'
    itsm_knowledge_manage = 'itsm_knowledge_manage'
    itsm_knowledge_approve = 'itsm_knowledge_approve'
    itsm_report_read = 'itsm_report_read'
    itsm_problem_read = 'itsm_problem_read'
    itsm_problem_manage = 'itsm_problem_manage'
    itsm_problem_verify = 'itsm_problem_verify'
    service_catalog_manage = 'service_catalog_manage'


    # Смены
    shifts_manage = 'shifts_manage'
    shifts_read = 'shifts_read'

    # Социальные сети
    social_read = 'social_read'
    social_manage = 'social_manage'
    social_approve = 'social_approve'
    social_publish = 'social_publish'
    social_accounts_manage = 'social_accounts_manage'
    social_analytics = 'social_analytics'
    social_analytics_manage = 'social_analytics_manage'

    # Чек-лист
    checklist_read = 'checklist_read'
    checklist_manage = 'checklist_manage'
    checklist_export = 'checklist_export'

    # Сканирование безопасности
    security_scan_read = "security_scan_read"
    security_scan_manage = "security_scan_manage"
    security_scan_whitelist = "security_scan_whitelist"

    # Пароли
    password_manager_read = "password_manager_read"
    password_manager_manage = "password_manager_manage"

    # ========================================
    # НОВЫЕ МОДУЛИ
    # ========================================

    # Документооборот
    documents_read = 'documents_read'
    documents_manage = 'documents_manage'
    documents_approve = 'documents_approve'

    # Учёт рабочего времени
    time_tracking_read = 'time_tracking_read'
    time_tracking_manage = 'time_tracking_manage'

    # ККМ мониторинг
    kkm_read = 'kkm_read'
    kkm_manage = 'kkm_manage'
    kkm_operate = 'kkm_operate'
    kkm_networks_manage = 'kkm_networks_manage'

    # Сканирование сети
    network_scan_read = 'network_scan_read'
    network_scan_manage = 'network_scan_manage'

    # Граф сети
    network_graph_read = 'network_graph_read'
    network_graph_manage = 'network_graph_manage'

    # Скрипты
    scripts_read = 'scripts_read'
    scripts_manage = 'scripts_manage'

    # WTware
    wtware_read = 'wtware_read'
    wtware_manage = 'wtware_manage'

    # Мониторинг системы
    monitoring_read = 'monitoring_read'
    monitoring_manage = 'monitoring_manage'

    # Системные настройки и модули
    settings_manage = 'settings_manage'  # historical compatibility only
    system_settings_manage = 'system_settings_manage'

    # Справка (редактирование)
    help_manage = 'help_manage'

    #ЧАТ    
    chat = 'chat'  # historical compatibility only
    chat_access = 'chat_access'
    chat_cross_org_members = 'chat_cross_org_members'



    # ============================================================
    # ЧЕЛОВЕКОЧИТАЕМЫЕ НАЗВАНИЯ
    # ============================================================

    @staticmethod
    def to_name(p):
        names = {
            Permissions.audit_view: 'Просмотр журнала действий пользователей',
            Permissions.expenses_view: 'Просмотр внутренних расходов',
            Permissions.expenses_manage: 'Учёт расходов, лимитов и закупок',
            Permissions.VIEW_DASHBOARD: "Просмотр дашборда",
            Permissions.EDIT_USERS: "Редактирование пользователей",

            Permissions.users_read: "Чтение списка пользователей",
            Permissions.users_manage: "Управление списком пользователей",
            Permissions.roles_read: "Чтение списка ролей и разрешений",
            Permissions.roles_manage: "Управление списком ролей и разрешений",

            Permissions.inventory_read: "Просмотр инвентаризаций и выгрузка отчётов",
            Permissions.inventory_manage: "Проведение и завершение инвентаризаций",
            Permissions.warehouse_read: "Просмотр склада, остатков и истории движения",
            Permissions.warehouse_manage: "Оформление складских операций и настройка минимальных остатков",
            Permissions.helpdesk_submit: "Создание и обсуждение своих заявок HelpDesk",
            Permissions.helpdesk_manage: "Обработка всех заявок HelpDesk в доступных организациях",
            Permissions.sites_read: "Просмотр паспортов объектов",
            Permissions.sites_manage: "Управление паспортами объектов и привязками",
            Permissions.devices_read: "Чтение списка устройств",
            Permissions.devices_manage: "Управление списком устройств",
            Permissions.ipam_read: "Просмотр подсетей и адресов IPAM",
            Permissions.ipam_manage: "Управление подсетями, VLAN и резервированием адресов",
            Permissions.deadlines_read: "Просмотр сроков, гарантии и технического обслуживания",
            Permissions.deadlines_manage: "Создание, изменение и завершение сроков и ТО",
            Permissions.remote_connect: "Запуск сеансов SSH, RDP и VNC",
            Permissions.remote_diagnose: "Проверка TCP-порта удалённого подключения",
            Permissions.remote_networks_manage: "Управление разрешёнными подсетями удалённого доступа",
            Permissions.providers_read: "Чтение списка провайдеров",
            Permissions.providers_manage: "Управление списком провайдеров",
            Permissions.guest_wifi_read: "Чтение списка гостевых WiFi",
            Permissions.guest_wifi_manage: "Управление списком гостевых WiFi",
            Permissions.cubes_read: "Чтение списка кубов",
            Permissions.cubes_manage: "Управление списком кубов",

            Permissions.organizations_read: "Чтение списка организаций",
            Permissions.organizations_manage: "Управление списком организаций",
            Permissions.organizations_read_all: "Чтение всех организаций",
            Permissions.organizations_manage_all: "Управление всеми организациями",
            Permissions.organizations_read_children: "Чтение дочерних организаций",
            Permissions.organizations_manage_children: "Управление дочерними организациями",
            Permissions.organizations_observe_all: "Обзор всех организаций (только чтение)",
            Permissions.organizations_observe_children: "Обзор своей и дочерних организаций (только чтение)",
            Permissions.helpdesk_observe: "Просмотр списка заявок в обзоре организаций",

            Permissions.news_manage: "Управление новостями доступных организаций",
            Permissions.news_publish_global: "Управление общими новостями для всех организаций",
            Permissions.articles_read: "Чтение списка статей",
            Permissions.articles_manage: "Управление списком статей",
            Permissions.notes_read: "Чтение списка заметок",
            Permissions.notes_manage: "Управление списком заметок",

            Permissions.todo_read: "Чтение списка задач",
            Permissions.todo_manage: "Управление списком задач",
            Permissions.todo_submit: "Создание своих задач и комментарии к ним",
            Permissions.todo_assigned_work: "Работа только с назначенными задачами",
            Permissions.change_read: "Просмотр плановых изменений",
            Permissions.change_manage: "Управление плановыми изменениями",
            Permissions.change_approve: "Независимое согласование изменений",
            Permissions.cmdb_read: "Просмотр карты зависимостей IT",
            Permissions.cmdb_manage: "Управление картой зависимостей IT",
            Permissions.recurring_tasks_read: "Просмотр повторяющихся задач",
            Permissions.recurring_tasks_manage: "Управление повторяющимися задачами",
            Permissions.employee_lifecycle_read: "Просмотр жизненного цикла сотрудников",
            Permissions.employee_lifecycle_manage: "Управление жизненным циклом сотрудников",
            Permissions.employee_lifecycle_approve: "Подтверждение шагов жизненного цикла",
            Permissions.itsm_knowledge_read: "Чтение базы решений",
            Permissions.itsm_knowledge_manage: "Подготовка решений",
            Permissions.itsm_knowledge_approve: "Одобрение решений",
            Permissions.itsm_report_read: "Отчёт руководителя IT",
            Permissions.itsm_problem_read: "Чтение проблем ITSM",
            Permissions.itsm_problem_manage: "Расследование проблем ITSM",
            Permissions.itsm_problem_verify: "Подтверждение устранения проблем ITSM",
            Permissions.service_catalog_manage: "Настройка каталога IT-услуг",

            Permissions.shifts_read: "Чтение графика смен",
            Permissions.shifts_manage: "Управление графиком смен",

            Permissions.social_read: "Просмотр рекламы и соцсетей",
            Permissions.social_manage: "Управление рекламным контентом и соцсетями",
            Permissions.social_approve: "Согласование рекламного контента",
            Permissions.social_publish: "Отправка согласованных материалов в каналы",
            Permissions.social_accounts_manage: "Управление каналами и токенами публикаций",
            Permissions.social_analytics: "Просмотр аналитики рекламы и затрат",
            Permissions.social_analytics_manage: "Внесение фактических показателей рекламы",

            Permissions.checklist_read: "Чтение чек-листа",
            Permissions.checklist_manage: "Управление чек-листом",
            Permissions.checklist_export: "Выгрузка чек-листа",

            Permissions.security_scan_read: "Просмотр результатов сканирования безопасности",
            Permissions.security_scan_manage: "Запуск и управление сканированиями безопасности",
            Permissions.security_scan_whitelist: "Управление whitelist для сканирования",

            Permissions.password_manager_read: "Просмотр паролей",
            Permissions.password_manager_manage: "Управление паролями",

            Permissions.documents_read: "Просмотр документов",
            Permissions.documents_manage: "Управление документами",
            Permissions.documents_approve: "Согласование документов",

            Permissions.time_tracking_read: "Просмотр учёта рабочего времени",
            Permissions.time_tracking_manage: "Управление учётом рабочего времени",

            Permissions.kkm_read: "Просмотр ККМ мониторинга",
            Permissions.kkm_manage: "Управление ККМ мониторингом",
            Permissions.kkm_operate: "Перезапуск и авторемонт ККМ",
            Permissions.kkm_networks_manage: "Разрешённые адреса ККМ",

            Permissions.network_scan_read: "Просмотр сканирования сети",
            Permissions.network_scan_manage: "Управление сканированием сети",

            Permissions.network_graph_read: "Просмотр графа сети",
            Permissions.network_graph_manage: "Управление графом сети",

            Permissions.scripts_read: "Просмотр скриптов",
            Permissions.scripts_manage: "Управление скриптами",

            Permissions.wtware_read: "Просмотр WTware конфигураций",
            Permissions.wtware_manage: "Управление WTware конфигурациями",

            Permissions.monitoring_read: "Просмотр мониторинга системы",
            Permissions.monitoring_manage: "Управление мониторингом системы",

            Permissions.settings_manage: "Управление системными настройками и модулями",
            Permissions.system_settings_manage: "Управление системными настройками и модулями",
            Permissions.help_manage: "Редактирование справки",
            Permissions.chat: "ЧАТ",
            Permissions.chat_access: "Доступ к корпоративному чату",
            Permissions.chat_cross_org_members: "Добавление в чаты сотрудников других организаций"
        }
        return names.get(p, str(p))

    @staticmethod
    def get_names():
        names = dict()
        for p in Permissions:
            nested = dict()
            nested['name'] = Permissions.to_name(p)
            nested['checked'] = ''
            names[p] = nested
        return names


# ============================================================
# КЛАСС РОЛИ
# ============================================================

class Role:
    def __init__(self, id, name, permissions=None, description=str()):
        self.id = id
        self.name = name
        self.permissions = set(permissions or ())
        self.description = description
        self.checked = ""

    def __str__(self):
        perms = ""
        for p in self.permissions:
            perms += str(p) + " "
        return f"Role: id = {str(self.id)} name = {self.name}, perm = [{perms}]"

    def add_permission(self, p: Permissions):
        self.permissions.add(p)
        print(f"В роль \"{self.name}\" было добавлено разрешение \"{p.name}\"")

    def remove_permission(self, p: Permissions):
        if self.is_permission_granted(p):
            self.permissions.remove(p)
            print(f"Из роли \"{self.name}\" было удалено разрешение \"{p.name}\"")

    def is_permission_granted(self, p: Permissions):
        return p in self.permissions

    @staticmethod
    def get_effective_permissions(roles):
        permissions = set()
        for role in roles:
            for p in role.permissions:
                permissions.add(p)
        return permissions


# ============================================================
# РОЛИ ПО УМОЛЧАНИЮ
# ============================================================

ITSM_RIGHT_NAMES = frozenset({'todo_assigned_work','change_read','change_manage','change_approve','cmdb_read','cmdb_manage','recurring_tasks_read','recurring_tasks_manage','employee_lifecycle_read','employee_lifecycle_manage','employee_lifecycle_approve','itsm_knowledge_read','itsm_knowledge_manage','itsm_knowledge_approve','itsm_report_read','itsm_problem_read','itsm_problem_manage','itsm_problem_verify','service_catalog_manage'})

def create_full_access_role():
    role = Role(id=None, name="SuperAdmin",
                description="Роль админа по умолчанию", permissions=set())
    from templates.roles.catalog import LEGACY
    for p in Permissions:
        if p not in LEGACY:
            role.add_permission(p)
    return role


def create_read_only_role():
    role = Role(id=None, name="Reader",
                description="Роль с правами только на чтение", permissions=set())
    for p in Permissions:
        if (p.value.endswith('read') and p.value not in ITSM_RIGHT_NAMES) or p is Permissions.chat_access:
            role.add_permission(p)
    return role