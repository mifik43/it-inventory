from flask import Blueprint, render_template, request, redirect, url_for, flash
from templates.base.database_helper import db
from templates.base.requirements import permissions_required, permissions_required_all
from templates.roles.permissions import Permissions
from templates.base.module_registry import (
    MODULES, get_all_module_settings, ensure_module_settings,
    BLUEPRINT_MODULES, CORE_BLUEPRINTS, CORE_MODULE_KEYS, MODULE_ALIASES,
)
from models import ModuleSettings
from templates.auth import admin_scope as access

bluprint_admin_modules = Blueprint('admin_modules', __name__, url_prefix='/admin/modules')


@bluprint_admin_modules.route('/')
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.system_settings_manage])   # только админы
def modules_list():
    ensure_module_settings()
    modules = get_all_module_settings()
    module_blueprints = {}
    for blueprint, module_key in BLUEPRINT_MODULES.items():
        module_blueprints.setdefault(module_key, []).append(blueprint)
    for module in modules:
        module['blueprints'] = module_blueprints.get(module['key'], [])
    core_modules = sorted(CORE_MODULE_KEYS)
    return render_template('admin/modules.html', modules=modules, core_modules=core_modules,
                           module_aliases=MODULE_ALIASES)


@bluprint_admin_modules.route('/toggle/<module_key>', methods=['POST'])
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.system_settings_manage])
def toggle_module(module_key):
    rights = access.lock_admin_changes()
    access.require_rights(rights, Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.system_settings_manage)
    access.admin_csrf()
    if module_key in CORE_BLUEPRINTS or module_key in CORE_MODULE_KEYS:
        flash('Этот системный модуль нельзя отключить', 'warning')
        return redirect(url_for('admin_modules.modules_list'))
    setting = ModuleSettings.query.filter_by(module_key=module_key).with_for_update().first()
    if not setting:
        flash(f'Модуль «{module_key}» не найден', 'error')
        return redirect(url_for('admin_modules.modules_list'))

    setting.is_enabled = not setting.is_enabled
    db.session.commit()

    status = 'включён' if setting.is_enabled else 'отключён'
    flash(f'Модуль «{setting.display_name}» {status}', 'success')
    return redirect(url_for('admin_modules.modules_list'))