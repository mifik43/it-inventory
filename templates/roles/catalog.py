"""Complete role editor catalogue; authorization remains in each module."""
from templates.roles.permissions import Permissions as P

GROUPS = (
    ('Пользователи, роли и организации', (
        P.users_read, P.users_manage, P.roles_read, P.roles_manage,
        P.organizations_read, P.organizations_manage, P.organizations_manage_children,
        P.organizations_manage_all, P.organizations_observe_all, P.organizations_observe_children,
        P.audit_view, P.system_settings_manage,
    )),
    ('Поддержка и корпоративная связь', (
        P.helpdesk_submit, P.helpdesk_manage, P.helpdesk_observe, P.news_manage, P.news_publish_global,
        P.chat_access, P.chat_cross_org_members, P.help_manage,
    )),
    ('Оборудование, склад и сроки', (
        P.devices_read, P.devices_manage, P.sites_read, P.sites_manage,
        P.inventory_read, P.inventory_manage, P.warehouse_read, P.warehouse_manage,
        P.deadlines_read, P.deadlines_manage, P.cubes_read, P.cubes_manage,
    )),
    ('Сеть, удалённый доступ и пароли', (
        P.ipam_read, P.ipam_manage, P.remote_connect, P.remote_diagnose, P.remote_networks_manage,
        P.network_scan_read, P.network_scan_manage, P.network_graph_read, P.network_graph_manage,
        P.security_scan_read, P.security_scan_manage, P.security_scan_whitelist,
        P.password_manager_read, P.password_manager_manage, P.providers_read, P.providers_manage,
        P.guest_wifi_read, P.guest_wifi_manage, P.scripts_read, P.scripts_manage,
        P.wtware_read, P.wtware_manage,
    )),
    ('Мониторинг, финансы и закупки', (
        P.monitoring_read, P.monitoring_manage, P.kkm_read, P.kkm_manage, P.kkm_operate, P.kkm_networks_manage,
        P.expenses_view, P.expenses_manage,
    )),
    ('Задачи, знания и документы', (
        P.todo_read, P.todo_manage, P.todo_submit, P.todo_assigned_work, P.articles_read, P.articles_manage, P.notes_read, P.notes_manage,
        P.checklist_read, P.checklist_manage, P.checklist_export, P.documents_read,
        P.documents_manage, P.documents_approve,
    )),
    ('ITSM · Управление сервисами', (
        P.change_read, P.change_manage, P.change_approve, P.cmdb_read, P.cmdb_manage,
        P.recurring_tasks_read, P.recurring_tasks_manage,
        P.employee_lifecycle_read, P.employee_lifecycle_manage, P.employee_lifecycle_approve,
        P.itsm_knowledge_read, P.itsm_knowledge_manage, P.itsm_knowledge_approve, P.itsm_report_read,
        P.itsm_problem_read, P.itsm_problem_manage, P.itsm_problem_verify, P.service_catalog_manage,
    )),
    ('Сотрудники и графики', (P.shifts_read, P.shifts_manage, P.time_tracking_read, P.time_tracking_manage)),
    ('Маркетинг и публикации', (
        P.social_read, P.social_manage, P.social_approve, P.social_publish, P.social_accounts_manage,
        P.social_analytics, P.social_analytics_manage,
    )),
)

# Retain known names for old records and grant comparisons, not as UI controls.
LEGACY = frozenset({
    P.VIEW_DASHBOARD, P.EDIT_USERS, P.organizations_read_all, P.organizations_read_children,
    P.settings_manage, P.chat,
})
LEGACY_NAMES = frozenset(p.value for p in LEGACY)
DETAILS = {
    P.todo_assigned_work: 'Только назначенные через расписание задачи: просмотр, комментарии, завершение или возвращение в работу. Не даёт права менять, переносить или удалять задачу.',
    P.change_read: 'Планы и журнал работ только в конкретной выбранной организации.',
    P.change_manage: 'Требуется чтение изменений; подготовка работ, фактический старт и завершение. Не разрешает согласовать свой план или запускать команды.',
    P.change_approve: 'Требуется чтение изменений; независимое согласование. Автор и редакторы собственного плана не могут его согласовать.',
    P.cmdb_read: 'Только доступные организации и источники, для которых есть отдельные права чтения; без сетевого сканирования.',
    P.cmdb_manage: 'Требуется просмотр CMDB; управление связями без изменения первичных карточек активов.',
    P.recurring_tasks_read: 'Расписания и просрочки в выбранной организации при включённых задачах.',
    P.recurring_tasks_manage: 'Создание расписаний, ответственное лицо с действующим доступом; автоматическое создание задач проверяет права повторно.',
    P.employee_lifecycle_read: 'Требуется также просмотр пользователей. Только разрешённые организации, данные сотрудников без паролей.',
    P.employee_lifecycle_manage: 'Управление чек-листами с проверкой делегирования; не меняет учетные записи автоматически.',
    P.employee_lifecycle_approve: 'Подтверждение проверенных шагов с отдельным доступом к сотруднику; не подменяет управление пользователями.',
    P.itsm_knowledge_read: 'Требуется управление HelpDesk; только внутренняя база решений доступных организаций.',
    P.itsm_knowledge_manage: 'Подготовка проверяемых решений по закрытым заявкам. Чаты и файлы не копируются.',
    P.itsm_knowledge_approve: 'Независимое одобрение решения; автор и редакторы не могут одобрить свой текст. Без доступа заявителей.',
    P.itsm_problem_read: 'Чтение проблем только совместно с управлением HelpDesk в выбранной организации.',
    P.itsm_problem_manage: 'Связи инцидентов, первопричины, временные и профилактические меры.',
    P.service_catalog_manage: 'Включение стандартных форм заявок в выбранной организации только вместе с управлением HelpDesk. Не выдаёт доступы.',
    P.itsm_problem_verify: 'Независимая проверка устранения первопричины и закрытия заявок.',
    P.itsm_report_read: 'Агрегированный отчёт только по рабочей области; каждый источник проверяет отдельное право чтения.',

    P.todo_submit: 'Создание задач и переписка только по своим задачам в доступной организации; не даёт прав менять статус других задач.',
    P.todo_read: 'Просмотр списка и карточек задач; комментарии открываются только автору с правом подачи или администратору задач.',
    P.todo_manage: 'Управление задачами, датами и статусами, комментарии в пределах рабочей организации.',
    P.users_manage: 'Создание, редактирование и деактивация в пределах выбранной организации и собственных разрешений.',
    P.roles_read: 'Глобальный каталог ролей доступен только вместе с управлением ролями и доступом ко всем организациям.',
    P.roles_manage: 'Глобальное управление ролями требует также просмотра ролей и доступа ко всем организациям. Право нельзя использовать для выдачи недоступных разрешений.',
    P.organizations_manage: 'Редактирование требует также разрешённой области управления организациями.',
    P.organizations_manage_children: 'Расширяет область доступа на дочерние организации; не даёт прав на модули без соответствующих разрешений.',
    P.organizations_manage_all: 'Глобальная область доступа. Не заменяет права на отдельные модули. Вместе с управлением ролями открывает системный мониторинг/резервное копирование. Для настроек и модулей нужно отдельное разрешение. Массовая рассылка требует доступа к чату.',
    P.organizations_observe_all: 'Отдельный обзор всех организаций без изменения рабочей организации и без разрешений на запись. В обзоре видны только разделы с отдельными правами чтения; секретные хранилища и глобальные ККМ не открываются.',
    P.organizations_observe_children: 'Тот же обзор только своей и дочерних организаций. Не расширяет рабочую область управления и не заменяет права чтения модулей.',
    P.helpdesk_observe: 'Список и статусы заявок в отдельном обзоре разрешённых организаций. Не разрешает видеть переписку и вложения чужих заявок, принимать их в работу или менять статус.',
    P.news_publish_global: 'Публикации для всех организаций; отдельное право от новостей своей организации.',
    P.inventory_read: 'Для проверок инвентаризации также нужны просмотр устройств и паспортов объектов. QR-карточки доступны отдельно по праву просмотра устройств.',
    P.inventory_manage: 'Требует просмотра инвентаризации, устройств и паспортов объектов.',
    P.deadlines_read: 'Требует просмотра устройств; включает сроки на дашборде и в связанных карточках.',
    P.deadlines_manage: 'Требует просмотра сроков и устройств, а также управления устройствами.',
    P.ipam_read: 'Требует просмотра устройств; включает переходы из карточек устройств.',
    P.ipam_manage: 'Требует просмотра IPAM и устройств, а также управления устройствами.',
    P.remote_connect: 'Требует просмотра устройств, доступа к менеджеру паролей и разрешённой учётной записи в организации. Не заменяет проверку разрешённых подсетей.',
    P.remote_diagnose: 'Требует просмотра и управления устройствами и доступа к привязанной записи в менеджере паролей. Не даёт права запускать сеанс.',
    P.remote_networks_manage: 'Требует управления устройствами и ролями, а также глобальной области организаций. Не даёт права запускать сеанс.',
    P.devices_manage: 'Управление карточками устройств и профилями подключения; IPAM, сроки и запуск удалённых сеансов имеют дополнительные права.',
    P.security_scan_whitelist: 'Отдельное право разрешать или повторно активировать сети. Запуск сканирования требует соответствующего права.',
    P.password_manager_read: 'Просмотр доступных записей и использование защищённых операций с паролями в пределах их ACL. Само по себе не даёт права на запуск SSH/RDP/VNC.',
    P.monitoring_read: 'Мониторинг доступности требует также просмотра устройств.',
    P.monitoring_manage: 'Настройка мониторинга доступности требует также просмотра мониторинга и устройств.',
    P.kkm_read: 'Глобальный мониторинг ККМ требует также доступа ко всем организациям.',
    P.kkm_manage: 'Глобальная настройка ККМ требует также доступа ко всем организациям.',
    P.kkm_operate: 'Ручные команды и включение авторемонта требуют также управления ККМ и глобального доступа; применяется список разрешённых адресов.',
    P.kkm_networks_manage: 'Настройка разрешённых адресов, портов, HTTP и авторемонта требует также управления ККМ, ролями и глобального доступа.',
    P.helpdesk_submit: 'Отдельная роль «Заявитель HelpDesk» без других ролей ограничивает интерфейс личными заявками.',
    P.chat_access: 'Разрешает вход в корпоративный чат, переписку и уведомления. Не даёт доступа к чужим личным перепискам. Чат поддержки HelpDesk управляется отдельно.',
    P.system_settings_manage: 'Разрешает редактирование системных настроек и включение модулей вместе с управлением ролями и доступом ко всем организациям.',
    P.chat_cross_org_members: 'Разрешает добавление сотрудников из других организаций; не расширяет доступ к чужим личным перепискам.',
    P.VIEW_DASHBOARD: 'Устаревший ключ: главная страница доступна после входа, виджеты проверяют отдельные права.',
    P.EDIT_USERS: 'Устаревший ключ: редактирование пользователей проверяет users_manage и область доступа.',
    P.organizations_read_all: 'Устаревший ключ: не расширяет действующую область доступа.',
    P.organizations_read_children: 'Устаревший ключ: не расширяет действующую область доступа.',
    P.settings_manage: 'Устаревший отдельный ключ: настройки и модули защищены комбинацией roles_manage и organizations_manage_all.',
    P.chat: 'Устаревший ключ: чат доступен активным сотрудникам с учётом отключения модуля; ключ не снимает ограничений роли заявителя HelpDesk.',
}


def permission_groups(rights, checked=()):
    checked = set(checked)
    return [
        (title, [
            {'key': p.name, 'value': p.value, 'name': P.to_name(p),
             'description': DETAILS.get(p, ''), 'checked': p in checked,
             'allowed': p.value in rights}
            for p in members
        ])
        for title, members in GROUPS
    ]
