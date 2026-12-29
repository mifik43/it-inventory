from flask import render_template, request, redirect, url_for, flash, session, Blueprint, current_app, abort
from sqlalchemy import func, distinct
from logger import logger
from templates.base.database_helper import db
from templates.base.requirements import permissions_required, login_required, get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions
from models import Organization, User, Log, Todo, Site
from templates.base.organization_utils import get_user_visible_organizations, get_all_children, ALL_ORGANIZATIONS
from templates.organizations.history_utils import (log_organization_create, log_organization_delete, log_organization_changes, get_organization_snapshot,)

bluprint_organizations_routes = Blueprint("organizations", __name__)


def _visible_organization_query(*, manage=False):
    permissions = get_current_user_permissions()
    if manage:
        if Permissions.organizations_manage_all in permissions:
            return Organization.query
        if Permissions.organizations_manage_children not in permissions:
            abort(403)
    if manage:
        user = get_current_user()
        root = Organization.query.filter_by(id=user.organization_id).first() if user and user.organization_id else None
        ids = ({root.id} | {child.id for child in get_all_children(root)}) if root else set()
        return Organization.query.filter(Organization.id.in_(ids))
    visible = get_user_visible_organizations(get_current_user())
    if Permissions.organizations_manage_all in permissions:
        return Organization.query
    ids = [org.id for org in visible if isinstance(org, Organization)]
    return Organization.query.filter(Organization.id.in_(ids))

# ========== ОСНОВНЫЕ МАРШРУТЫ ==========

@bluprint_organizations_routes.route('/organizations')
@permissions_required([Permissions.organizations_read])
def organizations():
    organizations_list = _visible_organization_query().order_by(
        db.case(
            (Organization.type == 'ООО', 1),
            (Organization.type == 'ИП', 2),
            (Organization.type == 'Самозанятый', 3),
            else_=4
        ),
        Organization.name
    ).all()
    return render_template('organizations/organizations.html', organizations=organizations_list)

@bluprint_organizations_routes.route('/add_organization', methods=['GET', 'POST'])
@permissions_required([Permissions.organizations_manage])
def add_organization():
    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        full_name = (request.form.get('full_name') or '').strip()

        org_type = request.form.get('type', 'ООО')
        inn = (request.form.get('inn') or '').strip()
        ogrn = (request.form.get('ogrn') or '').strip()
        kpp = (request.form.get('kpp') or '').strip()
        okpo = (request.form.get('okpo') or '').strip()
        okved = (request.form.get('okved') or '').strip()
        contact_person = (request.form.get('contact_person') or '').strip()
        phone = (request.form.get('phone') or '').strip()
        email = (request.form.get('email') or '').strip()
        website = (request.form.get('website') or '').strip()
        address = (request.form.get('address') or '').strip()
        actual_address = (request.form.get('actual_address') or '').strip()
        bank_name = (request.form.get('bank_name') or '').strip()
        bank_bik = (request.form.get('bank_bik') or '').strip()
        bank_account = (request.form.get('bank_account') or '').strip()
        bank_corr_account = (request.form.get('bank_corr_account') or '').strip()
        notes = (request.form.get('notes') or '').strip()

        parent_id = request.form.get('parent_id')
        parent_id = int(parent_id) if parent_id and parent_id.isdigit() else None

        if parent_id is None:
            if Permissions.organizations_manage_all not in get_current_user_permissions():
                abort(403)
        elif not _visible_organization_query(manage=True).filter_by(id=parent_id).first():
            abort(403)
        # Валидация
        errors = []
        if not name:
            errors.append('Краткое название обязательно')
        if not inn or not (inn.isdigit() and len(inn) in (10, 12)):
            errors.append('ИНН должен содержать 10 или 12 цифр')
        if not email or '@' not in email:
            errors.append('Корректный email обязателен')
        if ogrn and not ogrn.isdigit():
            errors.append('ОГРН должен содержать только цифры')
        if kpp and (not kpp.isdigit() or len(kpp) != 9):
            errors.append('КПП должен содержать 9 цифр')
        if bank_bik and (not bank_bik.isdigit() or len(bank_bik) != 9):
            errors.append('БИК должен содержать 9 цифр')

        if errors:
            for e in errors:
                flash(e, 'error')
            all_orgs = _visible_organization_query(manage=True).order_by(Organization.name).all()
            return render_template('organizations/add_organization.html',
                                   organizations=all_orgs)

        try:
            org = Organization(
                name=name,
                full_name=full_name or None,
                type=org_type,
                inn=inn,
                ogrn=ogrn or None,
                kpp=kpp or None,
                okpo=okpo or None,
                okved=okved or None,
                contact_person=contact_person or None,
                phone=phone or None,
                email=email,
                website=website or None,
                address=address or None,
                actual_address=actual_address or None,
                bank_name=bank_name or None,
                bank_bik=bank_bik or None,
                bank_account=bank_account or None,
                bank_corr_account=bank_corr_account or None,
                notes=notes or None,
                parent_id=parent_id,
            )
            db.session.add(org)
            db.session.commit()
            flash('Организация успешно добавлена!', 'success')
            return redirect(url_for('organizations.organizations'))

        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка при добавлении: {e}', 'error')

    all_orgs = _visible_organization_query(manage=True).order_by(Organization.name).all()
    return render_template('organizations/add_organization.html',
                           organizations=all_orgs)

@bluprint_organizations_routes.route('/edit_organization/<int:org_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.organizations_manage])
def edit_organization(org_id):
    org = _visible_organization_query(manage=True).filter_by(id=org_id).first_or_404()

    if request.method == 'POST':
        old_snapshot = get_organization_snapshot(org)
        org.name = request.form.get('name', '').strip()
        org.full_name = request.form.get('full_name', '').strip()
        org.type = request.form.get('type', 'ООО')
        org.inn = request.form.get('inn', '').strip()
        org.ogrn = request.form.get('ogrn', '').strip()
        org.kpp = request.form.get('kpp', '').strip()
        org.okpo = request.form.get('okpo', '').strip()
        org.okved = request.form.get('okved', '').strip()
        org.contact_person = request.form.get('contact_person', '').strip()
        org.phone = request.form.get('phone', '').strip()
        org.email = request.form.get('email', '').strip()
        org.website = request.form.get('website', '').strip()
        org.address = request.form.get('address', '').strip()
        org.actual_address = request.form.get('actual_address', '').strip()
        org.bank_name = request.form.get('bank_name', '').strip()
        org.bank_bik = request.form.get('bank_bik', '').strip()
        org.bank_account = request.form.get('bank_account', '').strip()
        org.bank_corr_account = request.form.get('bank_corr_account', '').strip()
        org.notes = request.form.get('notes', '').strip()

        parent_id = request.form.get('parent_id')
        if parent_id and parent_id.isdigit():
            pid = int(parent_id)
            if not _visible_organization_query(manage=True).filter_by(id=pid).first():
                abort(400, 'Недоступная родительская организация')
            if pid == org.id or pid in {child.id for child in get_all_children(org)}:
                abort(400)
            org.parent_id = pid
        else:
            if org.parent_id and Permissions.organizations_manage_all not in get_current_user_permissions():
                abort(403)
            org.parent_id = None

        if not org.name:
            flash('Краткое название обязательно', 'error')
        elif not org.inn or not (org.inn.isdigit() and len(org.inn) in (10, 12)):
            flash('ИНН должен содержать 10 или 12 цифр', 'error')
        elif not org.email or '@' not in org.email:
            flash('Корректный email обязателен', 'error')
        else:
            try:
                db.session.commit()
                flash('Данные организации обновлены!', 'success')
                return redirect(url_for('organizations.organizations'))
            except Exception as e:
                db.session.rollback()
                flash(f'Ошибка при обновлении: {str(e)}', 'error')

    all_orgs = _visible_organization_query(manage=True).filter(Organization.id != org_id).order_by(Organization.name).all()
    return render_template('organizations/edit_organization.html', org=org, organizations=all_orgs)

@bluprint_organizations_routes.post('/delete_organization/<int:org_id>')
@permissions_required([Permissions.organizations_manage])
def delete_organization(org_id):
    org = _visible_organization_query(manage=True).filter_by(id=org_id).first_or_404()

    if Site.query.filter_by(organization_id=org_id).first():
        flash('Организация используется в паспортах объектов, включая архив.', 'error')
        return redirect(url_for('organizations.organizations'))

    # Проверяем, используется ли организация в задачах
    tasks_count = Todo.query.filter_by(organization_id=org_id).count()
    if tasks_count > 0:
        flash('Невозможно удалить организацию, так как она используется в задачах', 'error')
        return redirect(url_for('organizations.organizations'))

    # Проверяем, есть ли дочерние организации
    children = Organization.query.filter_by(parent_id=org_id).count()
    if children > 0:
        flash('Невозможно удалить организацию, так как у неё есть дочерние организации', 'error')
        return redirect(url_for('organizations.organizations'))

    try:
        db.session.delete(org)
        db.session.commit()
        flash('Организация успешно удалена!', 'success')
    except Exception as e:
        flash(f'Ошибка при удалении организации: {str(e)}', 'error')

    return redirect(url_for('organizations.organizations'))

# ========== НОВЫЕ МАРШРУТЫ ==========

@bluprint_organizations_routes.route('/hierarchy')
@permissions_required([Permissions.organizations_manage])
def hierarchy():
    """Древовидная структура организаций"""
    visible_ids = {org.id for org in _visible_organization_query().all()}
    roots = Organization.query.filter(Organization.parent_id.is_(None)).order_by(Organization.name).all()
    root_orgs = [org for org in roots if org.id in visible_ids]

    def build_tree(orgs, level=0):
        result = []
        for org in orgs:
            result.append({
                'id': org.id,
                'name': org.name,
                'type': org.type,
                'level': level,
                'children': build_tree([child for child in org.children if child.id in visible_ids], level+1)
            })
        return result

    tree = build_tree(root_orgs)
    return render_template('organizations/hierarchy.html', tree=tree)

@bluprint_organizations_routes.route('/users')
@permissions_required([Permissions.organizations_manage])
def users_by_organization():
    """Просмотр пользователей по организациям"""
    visible_orgs = _visible_organization_query()
    orgs = db.session.query(
        Organization.id,
        Organization.name,
        func.count(User.id).label('user_count')
    ).select_from(Organization).outerjoin(User, User.organization_id == Organization.id)\
     .filter(Organization.id.in_(visible_orgs.with_entities(Organization.id)))\
     .group_by(Organization.id).order_by(Organization.name).all()

    org_id = request.args.get('org_id', type=int)
    users = []
    selected_org = None
    if org_id:
        selected_org = visible_orgs.filter_by(id=org_id).first()
        if not selected_org:
            abort(404)
        users = User.query.filter_by(organization_id=org_id).order_by(User.username).all()

    return render_template('organizations/users_by_org.html',
                           orgs=orgs,
                           users=users,
                           selected_org=selected_org)

@bluprint_organizations_routes.route('/reports/activity')
@permissions_required([Permissions.organizations_manage])
def activity_report():
    """Отчёт по активности внутри организаций"""
    org_id = request.args.get('org_id', type=int)
    date_from = request.args.get('date_from')
    date_to = request.args.get('date_to')

    visible_ids = [org.id for org in _visible_organization_query().all()]
    query = db.session.query(
        Log.timestamp,
        Log.user,
        Log.action,
        Organization.name.label('org_name')
    ).join(User, User.username == Log.user).join(Organization, User.organization_id == Organization.id)

    query = query.filter(Organization.id.in_(visible_ids))
    if org_id:
        if org_id not in visible_ids:
            abort(404)
        query = query.filter(Organization.id == org_id)
    if date_from:
        query = query.filter(Log.timestamp >= date_from)
    if date_to:
        query = query.filter(Log.timestamp <= date_to)

    logs = query.order_by(Log.timestamp.desc()).limit(100).all()

    stats = db.session.query(
        Organization.id,
        Organization.name,
        func.count(Log.id).label('log_count'),
        func.count(distinct(User.id)).label('active_users')
    ).filter(Organization.id.in_(visible_ids)).join(User, User.organization_id == Organization.id).join(Log, Log.user == User.username).group_by(Organization.id).order_by(func.count(Log.id).desc()).all()

    orgs = _visible_organization_query().order_by(Organization.name).all()

    return render_template('organizations/activity_report.html',
                           logs=logs,
                           stats=stats,
                           orgs=orgs,
                           selected_org_id=org_id,
                           date_from=date_from,
                           date_to=date_to)

@bluprint_organizations_routes.route('/switch/<org_id>')
@login_required
def switch_organization(org_id):
    # Keep the user on the page where the organization switch was initiated.
    # Accept only local paths to prevent an open-redirect vulnerability.
    next_url = request.args.get('next', '')
    if not next_url.startswith('/') or next_url.startswith('//') or '\\' in next_url:
        next_url = url_for('index')
    user = get_current_user()
    user_permissions = get_current_user_permissions()
    logger.info(f"Переключение организации: пользователь {user.username}, роль {user}, целевая организация {org_id}")
    if Permissions.organizations_manage_all in user_permissions:
    # Для суперадмина — доступ ко всему
        if org_id == ALL_ORGANIZATIONS:
            session['current_org_id'] = org_id
            session.modified = True
            return redirect(next_url)
        org = Organization.query.get(org_id)
        if org:
            session['current_org_id'] = org_id
            session.modified = True
            return redirect(next_url)
        else:
            flash('Организация не найдена', 'error')
            return redirect(next_url)

    # Для остальных — проверка доступа
    visible = get_user_visible_organizations(user)
    visible_ids = []
    for v in visible:
        if isinstance(v, dict):
            visible_ids.append(str(v.get('id')))
        else:
            visible_ids.append(str(v.id))

    if str(org_id) not in visible_ids:
        flash('Нет доступа к этой организации', 'error')
        return redirect(next_url)

    

    session['current_org_id'] = org_id
    session.modified = True
    return redirect(next_url)