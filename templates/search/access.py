from templates.base.module_registry import is_module_enabled
from templates.roles.permissions import Permissions


SEARCH_PERMISSIONS = {
    'warehouse': Permissions.warehouse_read,
    'helpdesk': Permissions.helpdesk_submit,
    'sites': Permissions.sites_read,
    'devices': Permissions.devices_read,
    'providers': Permissions.providers_read,
    'cubes': Permissions.cubes_read,
    'guest_wifi': Permissions.guest_wifi_read,
    'todo': Permissions.todo_read,
}


def searchable_modules(permissions):
    if Permissions.helpdesk_manage in permissions:
        permissions = {*permissions, Permissions.helpdesk_submit}
    return {key for key, permission in SEARCH_PERMISSIONS.items()
            if permission in permissions and is_module_enabled(key)}
