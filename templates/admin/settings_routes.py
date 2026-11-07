from flask import Blueprint, render_template, request, redirect, url_for, flash
from templates.base.database_helper import db
from templates.base.requirements import permissions_required, get_current_user
from templates.roles.permissions import Permissions
from templates.base.settings_utils import (
    get_setting, set_setting, ensure_default_settings, DEFAULT_SETTINGS
)
from models import Organization

bluprint_admin_settings = Blueprint('admin_settings', __name__, url_prefix='/admin/settings')


@bluprint_admin_settings.route('/', methods=['GET', 'POST'])
@permissions_required([Permissions.roles_manage])
def system_settings():
    user = get_current_user()
    ensure_default_settings()

    if request.method == 'POST':
        # Регистрация
        registration_enabled = 'true' if request.form.get('registration_enabled') == 'on' else 'false'
        registration_requires_approval = 'true' if request.form.get('registration_requires_approval') == 'on' else 'false'
        default_role = request.form.get('default_role_on_register', 'user')
        default_org = request.form.get('default_organization_on_register', '')

        set_setting('registration_enabled', registration_enabled, user.id)
        set_setting('registration_requires_approval', registration_requires_approval, user.id)
        set_setting('default_role_on_register', default_role, user.id)
        set_setting('default_organization_on_register', default_org, user.id)

        flash('Настройки сохранены', 'success')
        return redirect(url_for('admin_settings.system_settings'))

    # Текущие значения
    settings = {
        'registration_enabled': get_setting('registration_enabled') == 'true',
        'registration_requires_approval': get_setting('registration_requires_approval') == 'true',
        'default_role_on_register': get_setting('default_role_on_register', 'user'),
        'default_organization_on_register': get_setting('default_organization_on_register', ''),
    }
    organizations = Organization.query.order_by(Organization.name).all()
    return render_template('admin/settings.html', settings=settings, organizations=organizations)