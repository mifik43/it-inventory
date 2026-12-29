from flask import render_template, request, redirect, url_for, flash, session, Blueprint, abort
from templates.base.database_helper import db
from templates.roles.database_roles import read_all_roles, save_role, update_role, find_role_by_id, remove_role
from templates.roles.permissions import Role, Permissions
from models import User, UserRole
from sqlalchemy import func

from templates.base.requirements import get_current_user_permissions, permissions_required_all, get_current_user

import templates.auth.users as users

bluprint_roles_routes = Blueprint("roles", __name__)


@bluprint_roles_routes.route('/roles')
@permissions_required_all([Permissions.roles_read, Permissions.roles_manage])
def roles():

    roles = read_all_roles(db=db.session)

    return render_template('roles/roles.html', roles=roles, current_user=get_current_user())

@bluprint_roles_routes.route('/create_role', methods=['GET', 'POST'])
@permissions_required_all([Permissions.roles_read, Permissions.roles_manage])
def create_role():
    if request.method == 'POST':
        check_role_change()
        try:
            role_name = request.form['name']
            role_desc = request.form['description']

            role = Role(id=None, name=role_name, description=role_desc)

            for p in Permissions:
                if p.name in request.form.keys():
                    role.add_permission(p)

            save_role(role, db=db.session)
        except Exception as e:
            db.session.rollback()
            flash(f"{e}", 'error')
        
        return redirect(url_for('roles.roles'))
    
    return render_template('roles/create_role.html', permissions=available_permissions(), current_user=get_current_user())

@bluprint_roles_routes.route('/edit_role/<int:role_id>', methods=['GET', 'POST'])
@permissions_required_all([Permissions.roles_read, Permissions.roles_manage])
def edit_role(role_id):
    if request.method == 'POST':
        check_role_change(role_id)
        role_name = request.form['name']
        role_desc = request.form['description']

        role = Role(id=role_id, name=role_name, description=role_desc)
        role.permissions.clear()
        for p in Permissions:
            if p.name in request.form.keys():
                role.add_permission(p)

        from templates.chat.chat_events import disconnect_user
        ids = [row.user_id for row in UserRole.query.filter_by(role_id=role_id)]
        update_role(role, db=db.session, commit=False)
        User.query.filter(User.id.in_(ids)).update({User.session_version: User.session_version + 1})
        db.session.commit()
        for uid in ids:
            disconnect_user(uid)
        
        return redirect(url_for('roles.roles'))
    
    role = find_role_by_id(role_id, db=db.session)
    if role is None:
        abort(404)
    permissions = available_permissions()
    if not role.permissions.issubset(permissions):
        abort(403)
    for p in role.permissions:
        permissions[p]['checked'] = "checked"

    return render_template('roles/edit_role.html', role=role, permissions=permissions, current_user=get_current_user())
        

@bluprint_roles_routes.post('/delete_role/<int:role_id>')
@permissions_required_all([Permissions.roles_read, Permissions.roles_manage])
def delete_role(role_id):
    assignment_count = db.session.query(func.count(UserRole.user_id)).filter_by(role_id=role_id).scalar()
    if assignment_count:
        flash(f'Роль назначена пользователям ({assignment_count}); сначала переназначьте их.', 'error')
        return redirect(url_for('roles.roles'))
    if find_role_by_id(role_id, db=db.session) is None:
        abort(404)
    check_role_change(role_id, deleting=True)
    remove_role(role_id, db=db.session)
    flash('Роль удалена.', 'success')
    return redirect(url_for('roles.roles'))


def check_role_change(role_id=None, *, deleting=False):
    allowed = set(get_current_user_permissions())
    requested = {p for p in Permissions if p.name in request.form}
    if not requested <= allowed:
        abort(403)
    old = find_role_by_id(role_id, db=db.session) if role_id else None
    if role_id and not old:
        abort(404)
    if old and not old.permissions <= allowed:
        abort(403)
    if old and not deleting and Permissions.organizations_manage_all not in allowed:
        # A shared definition can change permissions outside the editor's scope.
        if UserRole.query.filter_by(role_id=role_id).first():
            abort(403)
    protected = {'admin', 'superadmin', 'reader', 'заявитель helpdesk'}
    if old and old.name.strip().casefold() in protected:
        if deleting or request.form.get('name') != old.name or allowed != set(Permissions):
            abort(403)
    elif request.form.get('name', '').strip().casefold() in protected:
        abort(403)


def available_permissions():
    allowed = set(get_current_user_permissions())
    return {p: meta for p, meta in Permissions.get_names().items() if p in allowed}
