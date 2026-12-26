from flask import render_template, request, redirect, url_for, flash, session, Blueprint, abort
from datetime import datetime, timedelta
from hmac import compare_digest
from urllib.parse import urlsplit, unquote
from sqlalchemy import select, func, distinct, or_
from sqlalchemy.orm import joinedload
from logger import logger
from templates.base.database_helper import db
from templates.base.list_pagination import list_page
from templates.base.requirements import permissions_required, login_required, get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions
from models import Organization, User, AuditEvent
from templates.base.organization_utils import get_user_visible_organizations, get_all_children, ALL_ORGANIZATIONS
from templates.organizations.observer import register_observer_routes


bluprint_organizations_routes = Blueprint("organizations", __name__)


def _global_manage():
    return Permissions.organizations_manage_all in get_current_user_permissions()


def _visible_organization_query(*, manage=False):
    permissions = get_current_user_permissions()
    user = get_current_user()
    if _global_manage():
        return Organization.query
    if manage and Permissions.organizations_manage_children not in permissions:
        abort(403)
    root = db.session.get(Organization, user.organization_id) if user and user.organization_id else None
    if root is None:
        return Organization.query.filter(Organization.id == -1)
    ids = {root.id}
    if Permissions.organizations_manage_children in permissions:
        ids.update(child.id for child in get_all_children(root))
    return Organization.query.filter(Organization.id.in_(ids))


def _lock_hierarchy():
    # Serialize edits/reparenting/deletion on PostgreSQL, including simultaneous
    # moves that could otherwise both pass a stale cycle check.
    db.session.execute(select(Organization.id).order_by(Organization.id).with_for_update()).all()


def _validate_parent(raw, org=None):
    # A scoped manager may edit their scope root but never move it, detach its
    # descendants or create unrelated roots. Missing edit field preserves parent.
    if raw is None and org is not None:
        return org.parent_id
    if raw in (None, ''):
        parent_id = None
    elif raw.isascii() and raw.isdecimal() and len(raw) <= 10 and 0 < int(raw) <= 2147483647:
        parent_id = int(raw)
    else:
        abort(400, 'Некорректная родительская организация')
    # An unchanged existing parent remains valid for field-only edits.
    if org is not None and parent_id == org.parent_id:
        return parent_id
    if not _global_manage():
        if parent_id is None or (org is not None and org.id == get_current_user().organization_id):
            abort(403, 'Перемещение за пределы доступной иерархии запрещено')
    if parent_id is None:
        return None
    parent = _visible_organization_query(manage=True).filter_by(id=parent_id).first()
    if parent is None:
        abort(404)
    # Check the whole prospective ancestor chain; legacy cycles cannot be
    # extended and self/descendant parents are rejected.
    seen = set()
    while parent is not None:
        if parent.id in seen or (org is not None and parent.id == org.id):
            abort(400, 'Циклическая иерархия организаций недопустима')
        seen.add(parent.id)
        parent = parent.parent
    return parent_id


def _parent_choices(org=None):
    query = _visible_organization_query(manage=True)
    if org is not None:
        excluded = {org.id, *(child.id for child in get_all_children(org))}
        query = query.filter(~Organization.id.in_(excluded))
    return query.order_by(Organization.name).all()


def _organization_is_referenced(org_id):
    # ORM backrefs can null out foreign keys on deletion; protect the data,
    # including modules not listed here, instead of silently orphaning records.
    for table in db.metadata.tables.values():
        for fk in table.foreign_keys:
            if fk.target_fullname == 'organizations.id':
                if db.session.execute(select(fk.parent).where(fk.parent == org_id).limit(1)).first():
                    return True
    return False

# ========== ОСНОВНЫЕ МАРШРУТЫ ==========

@bluprint_organizations_routes.route('/organizations')
@permissions_required([Permissions.organizations_read])
def organizations():
    visible = _visible_organization_query()
    visible_ids = {row[0] for row in visible.with_entities(Organization.id).all()}
    term = request.args.get('q', '').strip()[:100]
    type_filter = request.args.get('type', '').strip()[:50]
    query = visible
    if term:
        query = query.filter(or_(*(column.icontains(term, autoescape=True) for column in
                                    (Organization.name, Organization.full_name, Organization.inn, Organization.address))))
    if type_filter:
        query = query.filter(Organization.type == type_filter)
    types = [row[0] for row in visible.with_entities(Organization.type).distinct().order_by(Organization.type).all() if row[0]]
    counts = dict(query.with_entities(Organization.type, func.count(Organization.id)).group_by(Organization.type).all())
    pagination = list_page(query.options(joinedload(Organization.parent)).order_by(
        db.case((Organization.type == 'ООО', 1), (Organization.type == 'ИП', 2),
                (Organization.type == 'Самозанятый', 3), else_=4),
        Organization.name, Organization.id))
    rights = set(get_current_user_permissions())
    can_manage = Permissions.organizations_manage in rights and bool(rights & {
        Permissions.organizations_manage_all, Permissions.organizations_manage_children})
    return render_template('organizations/organizations.html', organizations=pagination.items,
                           pagination=pagination, visible_ids=visible_ids, counts=counts,
                           search_query=term, type_filter=type_filter, types=types, can_manage=can_manage)


@bluprint_organizations_routes.route('/add_organization', methods=['GET', 'POST'])
@permissions_required([Permissions.organizations_manage])
def add_organization():
    _visible_organization_query(manage=True)
    if request.method == 'POST':
        _lock_hierarchy()
        parent_id = _validate_parent(request.form.get('parent_id'))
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
            all_orgs = _parent_choices()
            return render_template('organizations/add_organization.html',
                                   organizations=all_orgs, can_create_root=_global_manage())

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

        except Exception:
            db.session.rollback()
            logger.exception('Ошибка добавления организации')
            flash('Не удалось добавить организацию.', 'error')

    all_orgs = _parent_choices()
    return render_template('organizations/add_organization.html',
                           organizations=all_orgs, can_create_root=_global_manage())

@bluprint_organizations_routes.route('/edit_organization/<int:org_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.organizations_manage])
def edit_organization(org_id):
    if request.method == 'POST':
        _lock_hierarchy()
    org = _visible_organization_query(manage=True).filter_by(id=org_id).first_or_404()

    if request.method == 'POST':
        parent_id = _validate_parent(request.form.get('parent_id'), org)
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

        org.parent_id = parent_id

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
            except Exception:
                db.session.rollback()
                logger.exception('Ошибка обновления организации')
                flash('Не удалось обновить организацию.', 'error')
        db.session.rollback()

    all_orgs = _parent_choices(org)
    can_reparent = _global_manage() or org.id != get_current_user().organization_id
    return render_template('organizations/edit_organization.html', org=org, organizations=all_orgs,
                           can_reparent=can_reparent, can_create_root=_global_manage())

@bluprint_organizations_routes.post('/delete_organization/<int:org_id>')
@permissions_required([Permissions.organizations_manage])
def delete_organization(org_id):
    _lock_hierarchy()
    org = _visible_organization_query(manage=True).filter_by(id=org_id).first_or_404()
    if not _global_manage() and org_id == get_current_user().organization_id:
        abort(403)
    if _organization_is_referenced(org_id):
        flash('Невозможно удалить организацию: есть связанные записи. Сначала перенесите или удалите их.', 'error')
        return redirect(url_for('organizations.organizations'))

    try:
        db.session.delete(org)
        db.session.commit()
        flash('Организация успешно удалена!', 'success')
    except Exception:
        db.session.rollback()
        logger.exception('Ошибка удаления организации')
        flash('Не удалось удалить организацию.', 'error')

    return redirect(url_for('organizations.organizations'))

# ========== НОВЫЕ МАРШРУТЫ ==========

@bluprint_organizations_routes.route('/hierarchy')
@permissions_required([Permissions.organizations_manage])
def hierarchy():
    """Древовидная структура организаций"""
    visible = _visible_organization_query().order_by(Organization.name).all()
    visible_ids = {org.id for org in visible}
    children = {}
    for org in visible:
        children.setdefault(org.parent_id, []).append(org)
    visited = set()

    def build_tree(orgs, level=0):
        result = []
        for org in orgs:
            if org.id in visited:
                continue
            visited.add(org.id)
            result.append({
                'id': org.id,
                'name': org.name,
                'type': org.type,
                'level': level,
                'children': build_tree(children.get(org.id, ()), level + 1)
            })
        return result

    # Start at the boundary of the visible branch, not the global roots.
    tree = build_tree([org for org in visible if org.parent_id not in visible_ids])
    # A corrupt cycle has no root; do not loop or omit the visible records.
    tree.extend(build_tree(visible))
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

    orgs = _visible_organization_query().order_by(Organization.name).all()
    visible_ids = {org.id for org in orgs}
    if org_id is not None and org_id not in visible_ids:
        abort(404)

    # Legacy Log only stores usernames: joining against a user's *current*
    # organization discloses historic actions from previous organizations.
    # Use immutable, organization-at-event audit records instead.
    filters = [AuditEvent.organization_id.in_(visible_ids)]
    if org_id is not None:
        filters.append(AuditEvent.organization_id == org_id)
    try:
        if date_from:
            filters.append(AuditEvent.created_at >= datetime.strptime(date_from, '%Y-%m-%d'))
        if date_to:
            filters.append(AuditEvent.created_at < datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1))
    except (ValueError, OverflowError):
        abort(400)
    logs = db.session.query(
        AuditEvent.created_at.label('timestamp'), AuditEvent.actor.label('user'),
        AuditEvent.action, Organization.name.label('org_name')
    ).join(Organization, Organization.id == AuditEvent.organization_id).filter(*filters)\
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(100).all()
    stats = db.session.query(
        Organization.id, Organization.name, func.count(AuditEvent.id).label('log_count'),
        func.count(distinct(AuditEvent.actor_id)).label('active_users')
    ).join(AuditEvent, AuditEvent.organization_id == Organization.id).filter(*filters)\
        .group_by(Organization.id).order_by(func.count(AuditEvent.id).desc()).all()

    return render_template('organizations/activity_report.html',
                           logs=logs,
                           stats=stats,
                           orgs=orgs,
                           selected_org_id=org_id,
                           date_from=date_from,
                           date_to=date_to)

@bluprint_organizations_routes.post('/switch/<org_id>')
@login_required
def switch_organization(org_id):
    token = session.get('browser_csrf_token', '')
    supplied = request.form.get('csrf_token', '')
    if not token or not supplied or not supplied.isascii() or not compare_digest(token, supplied):
        abort(403)
    # Require a same-site local path, including after percent decoding.
    next_url = request.form.get('next', '')
    decoded = unquote(next_url)
    try:
        parts = urlsplit(decoded)
        safe = (decoded.startswith('/') and not decoded.startswith('//')
                and not parts.netloc and not parts.scheme and '\\' not in decoded
                and all(ord(ch) >= 32 and ord(ch) != 127 for ch in decoded))
    except ValueError:
        safe = False
    if not safe:
        next_url = url_for('index')
    visible = get_user_visible_organizations(get_current_user())
    ids = {str(v['id'] if isinstance(v, dict) else v.id) for v in visible}
    if org_id not in ids:
        abort(403)
    session['current_org_id'] = org_id if org_id == ALL_ORGANIZATIONS else int(org_id)
    return redirect(next_url)


# Independent observer URLs never update the session's working organization.
register_observer_routes(bluprint_organizations_routes)
