from flask import render_template, request, redirect, url_for, flash, session, Blueprint, abort
from templates.base.database_helper import db
from templates.roles.database_roles import read_all_roles, save_role, update_role, find_role_by_id, remove_role
from templates.roles.permissions import Role, Permissions
from models import UserRole
from sqlalchemy import func

from templates.base.requirements import permissions_required, permissions_required, permissions_required_all, get_current_user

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
    
    return render_template('roles/create_role.html', permissions=Permissions.get_names(), current_user=get_current_user())

@bluprint_roles_routes.route('/edit_role/<int:role_id>', methods=['GET', 'POST'])
@permissions_required_all([Permissions.roles_read, Permissions.roles_manage])
def edit_role(role_id):
    if request.method == 'POST':
        role_name = request.form['name']
        role_desc = request.form['description']

        role = Role(id=role_id, name=role_name, description=role_desc)
        role.permissions.clear()
        for p in Permissions:
            if p.name in request.form.keys():
                role.add_permission(p)

        update_role(role, db=db.session)
        
        return redirect(url_for('roles.roles'))
    
    role = find_role_by_id(role_id, db=db.session)
    if role is None:
        abort(404)
    permissions = Permissions.get_names()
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
    remove_role(role_id, db=db.session)
    flash('Роль удалена.', 'success')
    return redirect(url_for('roles.roles'))