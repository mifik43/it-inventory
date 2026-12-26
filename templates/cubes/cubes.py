from flask import render_template, request, redirect, url_for, flash, Blueprint, session, abort
from datetime import datetime
from werkzeug.exceptions import HTTPException
from sqlalchemy import func, or_

from templates.base.database_helper import db
from templates.base.list_pagination import list_page
from templates.base.requirements import permissions_required, get_current_user, get_current_user_permissions
from templates.base.organization_utils import ALL_ORGANIZATIONS, get_user_visible_organizations, selected_organization_key
from templates.roles.permissions import Permissions
from models import SoftwareCube, Organization
from logger import logger

bluprint_cubes_routes = Blueprint("cubes", __name__)


def cube_organizations():
    user = get_current_user()
    return [org for org in get_user_visible_organizations(user)
            if isinstance(org, Organization)]


def is_global_cube_admin(user=None):
    user = user or get_current_user()
    if not user:
        return False
    from templates.roles.database_roles import read_roles_for_user
    from templates.base.database_helper import db as database
    return any(role.name.strip().casefold() in {'admin', 'superadmin'}
               for role in read_roles_for_user(user.id, db=database.session))


def selected_cubes():
    user = get_current_user()
    org_ids = {org.id for org in cube_organizations()}
    selected = selected_organization_key(user)
    if selected == ALL_ORGANIZATIONS:
        if not is_global_cube_admin(user):
            abort(403)
        return SoftwareCube.query
    if selected in (None, ''):
        query = SoftwareCube.query.filter(SoftwareCube.organization_id.is_(None))
    else:
        try:
            selected_id = int(selected)
        except (TypeError, ValueError):
            abort(403)
        if selected_id not in org_ids:
            abort(403)
        query = SoftwareCube.query.filter(SoftwareCube.organization_id == selected_id)
    if is_global_cube_admin(user):
        return query
    return query.filter(SoftwareCube.organization_id.is_not(None))


def require_cube_org(raw_value=None):
    user = get_current_user()
    organizations = cube_organizations()
    selected = session.get('current_org_id', user.organization_id)
    value = raw_value if raw_value is not None else selected
    if value in (None, '') and is_global_cube_admin(user):
        return None
    try:
        org_id = int(value)
    except (TypeError, ValueError):
        abort(400, description='Выберите доступную организацию')
    if org_id not in {org.id for org in organizations}:
        abort(400, description='Выберите доступную организацию')
    return org_id

def _cubes_page():
    visible = selected_cubes()
    query = visible
    term = request.args.get('q', '').strip()[:100]
    status = request.args.get('status', '').strip()[:50]
    city = request.args.get('city', '').strip()[:100]
    if term:
        query = query.filter(or_(*(column.icontains(term, autoescape=True) for column in
                                   (SoftwareCube.name, SoftwareCube.software_type, SoftwareCube.license_type,
                                    SoftwareCube.contract_number, SoftwareCube.object_location, SoftwareCube.support_contact))))
    if status:
        query = query.filter(SoftwareCube.status == status)
    if city:
        query = query.filter(SoftwareCube.city == city)
    stats = query.with_entities(func.count(SoftwareCube.id),
        func.count(SoftwareCube.id).filter(SoftwareCube.status == 'Активен'),
        func.coalesce(func.sum(SoftwareCube.price), 0)).one()
    pagination = list_page(query.order_by(SoftwareCube.created_at.desc(), SoftwareCube.id.desc()))
    return render_template('cubes/cubes.html', cubes=pagination.items, pagination=pagination, stats=stats,
                           search_query=term, city_filter=city, status_filter=status,
                           cities=[r[0] for r in visible.with_entities(SoftwareCube.city).distinct().order_by(SoftwareCube.city).all() if r[0]],
                           statuses=[r[0] for r in visible.with_entities(SoftwareCube.status).distinct().order_by(SoftwareCube.status).all() if r[0]],
                           can_manage=Permissions.cubes_manage in get_current_user_permissions())


@bluprint_cubes_routes.route('/cubes')
@permissions_required([Permissions.cubes_read])
def cubes():
    return _cubes_page()

@bluprint_cubes_routes.route('/add_cube', methods=['GET', 'POST'])
@permissions_required([Permissions.cubes_manage])
def add_cube():
    if request.method == 'POST':
        name = request.form['name']
        software_type = request.form['software_type']
        license_type = request.form['license_type']
        license_key = request.form.get('license_key', '')
        contract_number = request.form.get('contract_number', '')
        contract_date = request.form.get('contract_date') or None
        price = request.form.get('price', 0)
        users_count = request.form.get('users_count', 1)
        support_contact = request.form.get('support_contact', '')
        phone = request.form.get('phone', '')
        email = request.form.get('email', '')
        object_location = request.form['object_location']
        city = request.form['city']
        status = request.form['status']
        renewal_date = request.form.get('renewal_date') or None
        notes = request.form.get('notes', '')
        
        # Преобразуем цены и количество в числа
        try:
            org_id = require_cube_org(request.form.get('organization_id'))
            contract_date = datetime.strptime(contract_date, '%Y-%m-%d').date() if contract_date else None
            renewal_date = datetime.strptime(renewal_date, '%Y-%m-%d').date() if renewal_date else None
            price = float(price) if price else 0
            users_count = int(users_count) if users_count else 1
        except ValueError:
            price = 0
            users_count = 1
        
        try:
            logger.info(f'Добавление нового кубика name: {name}, software_type: {software_type}')
            cube = SoftwareCube(
                name=name,
                software_type=software_type,
                license_type=license_type,
                license_key=license_key,
                contract_number=contract_number,
                contract_date=contract_date,
                price=price,
                users_count=users_count,
                support_contact=support_contact,
                phone=phone,
                email=email,
                object_location=object_location,
                city=city,
                status=status,
                renewal_date=renewal_date,
                notes=notes,
                organization_id=org_id,
            )
            db.session.add(cube)
            db.session.commit()
            flash('Кубик успешно добавлен!', 'success')
            logger.info(f'Кубик добавлен: id={cube.id} name={cube.name}')
            return redirect(url_for('cubes.cubes'))
        except Exception as e:
            db.session.rollback()
            if isinstance(e, HTTPException):
                raise
            logger.warning('Ошибка при добавлении кубика')
            flash('Не удалось сохранить запись. Проверьте поля и ключ хранилища.', 'error')
    
    return render_template('cubes/add_cube.html', organizations=cube_organizations(),
                           current_org_id=session.get('current_org_id', get_current_user().organization_id),
                           is_global_cube_admin=is_global_cube_admin())

@bluprint_cubes_routes.route('/edit_cube/<int:cube_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.cubes_manage])
def edit_cube(cube_id):
    cube = selected_cubes().filter_by(id=cube_id).first_or_404()
    if request.method == 'POST':
        name = request.form['name']
        software_type = request.form['software_type']
        license_type = request.form['license_type']
        license_key = request.form.get('license_key', '')
        contract_number = request.form.get('contract_number', '')
        contract_date = request.form.get('contract_date') or None
        price = request.form.get('price', 0)
        users_count = request.form.get('users_count', 1)
        support_contact = request.form.get('support_contact', '')
        phone = request.form.get('phone', '')
        email = request.form.get('email', '')
        object_location = request.form['object_location']
        city = request.form['city']
        status = request.form['status']
        renewal_date = request.form.get('renewal_date') or None
        notes = request.form.get('notes', '')
        
        # Преобразуем цены и количество в числа
        try:
            price = float(price) if price else 0
            users_count = int(users_count) if users_count else 1
        except ValueError:
            price = 0
            users_count = 1
        
        try:
            cube.organization_id = require_cube_org(request.form.get('organization_id', cube.organization_id))
            contract_date = datetime.strptime(contract_date, '%Y-%m-%d').date() if contract_date else None
            renewal_date = datetime.strptime(renewal_date, '%Y-%m-%d').date() if renewal_date else None
            logger.info(f'Обновление кубика id={cube_id} name: {cube.name}')
            cube.name = name
            cube.software_type = software_type
            cube.license_type = license_type
            if request.form.get("clear_license_key") == "1":
                cube.license_key = None
            elif license_key:
                cube.license_key = license_key
            cube.contract_number = contract_number
            cube.contract_date = contract_date
            cube.price = price
            cube.users_count = users_count
            cube.support_contact = support_contact
            cube.phone = phone
            cube.email = email
            cube.object_location = object_location
            cube.city = city
            cube.status = status
            cube.renewal_date = renewal_date
            cube.notes = notes
            db.session.commit()
            flash('Данные кубика успешно обновлены!', 'success')
            logger.info(f'Кубик обновлен: id={cube.id} name={cube.name}')
            return redirect(url_for('cubes.cubes'))
        except Exception as e:
            db.session.rollback()
            if isinstance(e, HTTPException):
                raise
            logger.warning('Ошибка при обновлении кубика id=%s', cube_id)
            flash('Не удалось сохранить запись. Проверьте поля и ключ хранилища.', 'error')
    
    cube = selected_cubes().filter_by(id=cube_id).first_or_404()
    return render_template('cubes/edit_cube.html', cube=cube, organizations=cube_organizations(),
                           is_global_cube_admin=is_global_cube_admin())

@bluprint_cubes_routes.post('/delete_cube/<int:cube_id>')
@permissions_required([Permissions.cubes_manage])
def delete_cube(cube_id):
    try:
        logger.info(f'Удаление кубика id={cube_id}')
        cube = selected_cubes().filter_by(id=cube_id).first_or_404()
        db.session.delete(cube)
        db.session.commit()
        flash('Кубик успешно удален!', 'success')
        logger.info(f'Кубик удалён: id={cube_id} name={cube.name}')
    except Exception as e:
        db.session.rollback()
        if isinstance(e, HTTPException):
            raise
        logger.error(f'Ошибка при удалении кубика id={cube_id}: {e}', exc_info=True)
        flash(f'Ошибка при удалении кубика: {str(e)}', 'error')
    
    return redirect(url_for('cubes.cubes'))

@bluprint_cubes_routes.route('/cube_search')
@permissions_required([Permissions.cubes_read])
def cube_search():
    return _cubes_page()


@bluprint_cubes_routes.post('/cube/<int:cube_id>/reveal-license')
@permissions_required(Permissions.cubes_read)
def reveal_license(cube_id):
    from templates.password_manager.operational_disclosure import reveal_operational_secret
    cube = selected_cubes().filter_by(id=cube_id).first_or_404()
    return reveal_operational_secret(cube, 'license_key', 'software_cubes')
