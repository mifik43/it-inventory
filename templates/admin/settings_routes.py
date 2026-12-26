from flask import Blueprint, render_template, request, redirect, url_for, flash, abort
from templates.base.database_helper import db
from templates.base.requirements import permissions_required, permissions_required_all, get_current_user
from templates.roles.permissions import Permissions
from templates.base.settings_utils import (
    get_setting, set_setting, ensure_default_settings, DEFAULT_SETTINGS
)
from models import Organization, SystemSettings
from templates.auth import admin_scope as access

bluprint_admin_settings = Blueprint('admin_settings', __name__, url_prefix='/admin/settings')


@bluprint_admin_settings.route('/', methods=['GET', 'POST'])
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.system_settings_manage])
def system_settings():
    user = get_current_user()
    ensure_default_settings()

    if request.method == 'POST':
        rights = access.lock_admin_changes()
        access.require_rights(rights, Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.system_settings_manage)
        access.admin_csrf()
        # Регистрация
        registration_enabled = 'true' if request.form.get('registration_enabled') == 'on' else 'false'
        registration_requires_approval = 'true' if request.form.get('registration_requires_approval') == 'on' else 'false'
        default_org = request.form.get('default_organization_on_register', '')

        if default_org and (not default_org.isascii() or not default_org.isdigit() or len(default_org) > 10 or not db.session.get(Organization, int(default_org))):
            abort(400, description='Организация не существует.')
        for key, value in {'registration_enabled': registration_enabled, 'registration_requires_approval': registration_requires_approval,
                           'default_organization_on_register': default_org}.items():
            row = SystemSettings.query.filter_by(key=key).with_for_update().first()
            row.value, row.updated_by = value, user.id
        db.session.commit()

        flash('Настройки сохранены', 'success')
        return redirect(url_for('admin_settings.system_settings'))

    # Текущие значения
    settings = {
        'registration_enabled': get_setting('registration_enabled') == 'true',
        'registration_requires_approval': get_setting('registration_requires_approval') == 'true',
        'default_organization_on_register': get_setting('default_organization_on_register', ''),
    }
    organizations = Organization.query.order_by(Organization.name).all()
    return render_template('admin/settings.html', settings=settings, organizations=organizations)