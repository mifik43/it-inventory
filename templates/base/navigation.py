from templates.roles.permissions import Permissions
from flask import session, url_for

# класс родитель-заглушка
class DrawableMenuItem():
    def __init__(self, icon, button_class = "nav-link"):
        self.icon = icon
        self.button_class = button_class
        pass
    def is_allowed(self):
        return True
    
    def is_active(self, url):
        return True
    
    def draw(self, url):
        return ""

# кнопка
class MenuItem(DrawableMenuItem):
    def __init__(self, icon:str, name:str, url:str, urls_to_be_active:list, permissions:list, button_class = "nav-link"):
        super().__init__(icon, button_class)
        self.name = name
        self.url = url
        self.urls_to_be_active = urls_to_be_active
        self.permissions = permissions

    def is_allowed(self):
        if not session.get('permissions'):
            return False
            
        if len(self.permissions) == 0:
            return True

        for p in session['permissions']:
            if p in self.permissions:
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
        except:
            url_for_result = '#'

        return f"""
            <li>
                <a
                    class="{self.button_class} {active}"
                    href="{url_for_result}">
                    <i class="bi {self.icon}"></i> {self.name}
                </a>
            </li>
        """

# меню без заголовка
class SimpleMenu(DrawableMenuItem):
    def __init__(self, icon:str):
        super().__init__(icon)
        self.items = list[DrawableMenuItem]()
    
    def add_item(self,  item:DrawableMenuItem):
        self.items.append(item)

    def draw(self, url):
        items_presentation = ""
        for i in self.items:
            items_presentation += i.draw(url)
        return items_presentation

    def is_allowed(self):
        return any(i.is_allowed() for i in self.items)

    def is_active(self, url):
        return any(i.is_active(url) for i in self.items)

# выпадающее меню
class DropDownMenu(SimpleMenu):
    def __init__(self, icon:str, name:str):
        super().__init__(icon)
        self.name = name

    def draw(self, url):
        if not self.is_allowed():
            return ""
        
        active = "active" if self.is_active(url) else ""

        return f"""
        <li class="nav-item dropdown">
            <a 
                class="nav-link dropdown-toggle {active}"
                href="#" 
                role="button" 
                data-bs-toggle="dropdown" 
                aria-expanded="false">
                <i class="bi {self.icon}"></i> {self.name}
            </a>
            <ul class="dropdown-menu">
                {super().draw(url)}
            </ul>
        </li>
        """

def create_knowlege_base_menu():
    menu = DropDownMenu(name="База знаний", icon="bi-journal-text")
    menu.add_item(MenuItem(button_class="dropdown-item", icon="bi-journal-text",name="Статьи", url="articles.articles_list", urls_to_be_active= ['articles.articles_list', 'articles.view_article', 'articles.add_article', 'articles.edit_article'], permissions=[Permissions.articles_read, Permissions.articles_manage]))
    menu.add_item(MenuItem(button_class="dropdown-item", icon="bi-sticky",name="Заметки", url="notes.notes_list", urls_to_be_active= ['notes.notes_list', 'notes.add_note', 'notes.edit_note'], permissions=[Permissions.notes_manage, Permissions.notes_read]))

    return menu

def create_simple_menu():
    menu = SimpleMenu(icon="bi-tools")
    menu.add_item(MenuItem(icon="bi-check-square",name="Задачи", url="todo.todo", urls_to_be_active= ['todo.todo', 'todo.add_todo', 'todo.edit_todo'], permissions=[Permissions.todo_manage, Permissions.todo_read]))
    menu.add_item(MenuItem(icon="bi-calendar-week",name="График смен", url="shifts.shifts_list", urls_to_be_active= ['shifts.shifts_list', 'shifts.add_shift', 'shifts.edit_shift'], permissions=[Permissions.shifts_manage, Permissions.todo_read]))
    menu.add_item(MenuItem(icon="fa-network-wired",name="Сканирование сети", url="network_scan.network_scan", urls_to_be_active= ['network_scan.network_scan'], permissions=[]))
    menu.add_item(MenuItem(icon="fa-terminal",name="Скрипты", url="script.script_list", urls_to_be_active= ['script.script_list'], permissions=[]))
    menu.add_item(MenuItem(icon="bi-calendar-week",name="Роли пользователей", url="roles.roles", urls_to_be_active= ['roles.roles', 'roles.create_role', 'roles.edir_role'], permissions=[Permissions.roles_manage, Permissions.roles_read]))
    menu.add_item(MenuItem(icon="bi-people",name="Пользователи", url="users.users", urls_to_be_active= ['users.users', 'users.create_user', 'users.edit_user'], permissions=[Permissions.users_manage, Permissions.users_read]))

    return menu

def create_organizations_menu():
    """Создает выпадающее меню для организаций"""
    from flask import session
    
    menu = DropDownMenu(name="Организации", icon="bi-building")
    
    # Всегда добавляем пункт "Мои организации" для всех пользователей с правом чтения
    menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-person-badge",
        name="Мои организации", 
        url="organizations.my_organizations", 
        urls_to_be_active=['organizations.my_organizations'], 
        permissions=[Permissions.organizations_read]
    ))
    
    # Добавляем "Все организации" только для супер-админов и менеджеров
    user_role = session.get('role') if hasattr(session, 'get') else None
    if user_role in ['admin', 'manager']:
        menu.add_item(MenuItem(
            button_class="dropdown-item", 
            icon="bi-buildings",
            name="Все организации", 
            url="organizations.organizations", 
            urls_to_be_active=[
                'organizations.organizations', 
                'organizations.add_organization', 
                'organizations.edit_organization',
                'organizations.organization_users',
                'organizations.add_user_to_organization',
                'organizations.remove_user_from_organization'
            ], 
            permissions=[Permissions.organizations_manage, Permissions.organizations_read]
        ))
    
    # Добавляем разделитель для админов/менеджеров
    if user_role in ['admin', 'manager']:
        menu.add_item(MenuItem(
            button_class="dropdown-item", 
            icon="bi-plus-circle",
            name="Добавить организацию", 
            url="organizations.add_organization", 
            urls_to_be_active=['organizations.add_organization'], 
            permissions=[Permissions.organizations_manage]
        ))
    
    return menu

def create_menu():
    """Создает главное меню 'На обслуживании'"""
    main_menu = DropDownMenu(name="На обслуживании", icon="bi-tools")
    main_menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-pc-display", 
        name="Устройства", 
        url="devices.devices", 
        urls_to_be_active= ["devices.devices", "devices.add_device", "devices.edit_device"], 
        permissions=[Permissions.devices_manage, Permissions.devices_read]
    ))
    main_menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-wifi",
        name="Провайдеры", 
        url="providers.providers", 
        urls_to_be_active= ['providers.providers', 'providers.add_provider', 'providers.edit_provider'], 
        permissions=[Permissions.providers_manage, Permissions.providers_read]
    ))
    main_menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-router",
        name="Гостевой WiFi", 
        url="guest_wifi.guest_wifi", 
        urls_to_be_active= ['guest_wifi.guest_wifi','guest_wifi.add_guest_wifi','guest_wifi.edit_guest_wifi'], 
        permissions=[Permissions.guest_wifi_manage, Permissions.guest_wifi_read]
    ))
    main_menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-terminal",
        name="WTware Конфигурации", 
        url="wtware.wtware_list", 
        urls_to_be_active= ['wtware.wtware_list', 'wtware.add_wtware', 'wtware.edit_wtware'], 
        permissions=[]
    ))
    main_menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-clock-history",
        name="История развертываний", 
        url="wtware.wtware_deployments", 
        urls_to_be_active= ['wtware.wtware_deployments'], 
        permissions=[]
    ))
    main_menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-box",
        name="Программы", 
        url="cubes.cubes", 
        urls_to_be_active= ['cubes.cubes', 'cubes.add_cube', 'cubes.edit_cube'], 
        permissions=[Permissions.cubes_manage, Permissions.cubes_read]
    ))
    
    return main_menu

def create_social_menu():
    menu = DropDownMenu(name="Соцсети", icon="bi-share")
    menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-clock-history", 
        name="История публикаций", 
        url="social.social_history", 
        urls_to_be_active=['social.social_history'], 
        permissions=[]
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-calendar-event", 
        name="Запланированные", 
        url="social.scheduled_posts", 
        urls_to_be_active=['social.scheduled_posts'], 
        permissions=[]
    ))
    menu.add_item(MenuItem(
        button_class="dropdown-item", 
        icon="bi-gear", 
        name="Настройки платформ", 
        url="social.social_platforms", 
        urls_to_be_active=['social.social_platforms'], 
        permissions=[]
    ))
    return menu

def create_main_menu():
    """Создает основное меню навигации"""
    menu = SimpleMenu(icon="bi-speedometer2")
    menu.add_item(MenuItem(
        icon="bi-speedometer2", 
        name="Дашборд", 
        url="index", 
        urls_to_be_active= ['index'], 
        permissions=[]
    ))
    menu.add_item(create_menu())  # Меню "На обслуживании"
    menu.add_item(create_organizations_menu())  # Отдельное меню организаций
    menu.add_item(create_knowlege_base_menu())  # База знаний
    menu.add_item(create_simple_menu())  # Простое меню
    menu.add_item(create_social_menu())  # Соцсети
    return menu