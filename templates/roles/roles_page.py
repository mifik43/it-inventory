"""Global role definitions; local managers only assign explicitly delegable roles."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import func

from models import UserRole, Role as ORMRole
from templates.auth import admin_scope as access
from templates.auth.login_sessions import revoke_user_sessions
from templates.base.database_helper import db
from templates.base.requirements import get_current_user, permissions_required_all
from templates.roles.database_roles import read_all_roles, save_role, update_role, find_role_by_id, remove_role
from templates.roles.permissions import Role, Permissions as P
from templates.roles.catalog import LEGACY, permission_groups

bluprint_roles_routes = Blueprint("roles", __name__)
GLOBAL_ROLE_RIGHTS = [P.roles_read, P.roles_manage, P.organizations_manage_all]


def _role_values(rights, role_id=None):
    name = request.form.get('name', '').strip()
    description = request.form.get('description', '').strip()
    if not name or len(name) > 100 or len(description) > 2000:
        abort(400, description='Проверьте название и описание роли.')
    if name.casefold() == 'superadmin':
        abort(403, description='Имя SuperAdmin зарезервировано.')
    existing = ORMRole.query.filter(ORMRole.name == name)
    if role_id is not None:
        existing = existing.filter(ORMRole.id != role_id)
    if existing.first():
        abort(409, description='Роль с таким названием уже существует.')
    selected = access.new_role_rights(request.form, rights)
    previous = find_role_by_id(role_id, db=db.session).permissions if role_id is not None else set()
    if selected & LEGACY:
        abort(400, description='Устаревшие ключи больше не назначаются.')
    # Preserve historical values silently; they are not editable or effective.
    return Role(id=role_id, name=name, description=description, permissions=selected | (previous & LEGACY))


@bluprint_roles_routes.get('/roles')
@permissions_required_all(GLOBAL_ROLE_RIGHTS)
def roles():
    rights = access.current_right_names()
    role_list = read_all_roles(db=db.session)
    editable_ids = {r.id for r in role_list if r.name.casefold() != 'superadmin'
                    and access.role_right_names(r.id).issubset(rights)}
    return render_template('roles/roles.html', roles=role_list, editable_ids=editable_ids,
                           counts={r.id: len(r.permissions - LEGACY) for r in role_list}, current_user=get_current_user())


@bluprint_roles_routes.route('/create_role', methods=['GET', 'POST'])
@permissions_required_all(GLOBAL_ROLE_RIGHTS)
def create_role():
    if request.method == 'POST':
        access.admin_csrf()
        rights = access.lock_admin_changes()
        access.require_global_role_control(rights)
        role = _role_values(rights)
        save_role(role, db=db.session, commit=False)
        access.admin_event('roles', role.id, 'create')
        db.session.commit()
        return redirect(url_for('roles.roles'))
    return render_template('roles/create_role.html', permission_groups=permission_groups(access.current_right_names()),
                           current_user=get_current_user())


@bluprint_roles_routes.route('/edit_role/<int:role_id>', methods=['GET', 'POST'])
@permissions_required_all(GLOBAL_ROLE_RIGHTS)
def edit_role(role_id):
    rights = access.lock_admin_changes() if request.method == 'POST' else access.current_right_names()
    access.require_global_role_control(rights)
    access.editable_role(role_id, rights)
    if request.method == 'POST':
        access.admin_csrf()
        update_role(_role_values(rights, role_id), db=db.session, commit=False)
        access.admin_event('roles', role_id, 'update')
        for (user_id,) in db.session.query(UserRole.user_id).filter_by(role_id=role_id).order_by(UserRole.user_id).all():
            revoke_user_sessions(user_id)
        db.session.commit()
        return redirect(url_for('roles.roles'))
    role = find_role_by_id(role_id, db=db.session)
    return render_template('roles/edit_role.html', role=role, permission_groups=permission_groups(rights, role.permissions),
                           current_user=get_current_user())


@bluprint_roles_routes.post('/delete_role/<int:role_id>')
@permissions_required_all(GLOBAL_ROLE_RIGHTS)
def delete_role(role_id):
    access.admin_csrf()
    rights = access.lock_admin_changes()
    access.require_global_role_control(rights)
    access.editable_role(role_id, rights)
    assigned = db.session.query(func.count(UserRole.user_id)).filter_by(role_id=role_id).scalar()
    if assigned:
        flash(f'Роль назначена пользователям ({assigned}); сначала переназначьте их.', 'error')
        return redirect(url_for('roles.roles'))
    remove_role(role_id, db=db.session, commit=False)
    access.admin_event('roles', role_id, 'delete')
    db.session.commit()
    return redirect(url_for('roles.roles'))
