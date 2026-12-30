from datetime import datetime

from flask import render_template, request, redirect, url_for, flash, Blueprint, abort
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, load_only

from templates.base.database_helper import db
from templates.base.list_pagination import list_page
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import (
    permissions_required,
    get_current_user,
    get_current_user_permissions,
)
from templates.roles.permissions import Permissions, Role
from templates.roles.database_roles import read_roles_for_user
from templates.organizations.organization_utils import get_all_children
from logger import logger
from models import Provider, Organization
from templates.password_manager.crypto import encrypt_password, decrypt_password
from templates.providers.organization_sync import can_reconcile, preview as reconcile_preview, apply as reconcile_apply

bluprint_provider_routes = Blueprint("providers", __name__)


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ
# ============================================================

def parse_date(date_string):
    if not date_string:
        return None
    try:
        return datetime.strptime(date_string, '%Y-%m-%d').date()
    except ValueError:
        logger.warning(f'Неверный формат даты: {date_string}')
        return None


def _trim(value, max_len=None):
    """Обрезает строку, чтобы не было StringDataRightTruncation."""
    if value is None:
        return None
    if max_len:
        return str(value)[:max_len]
    return str(value).strip()


def _read_provider_form(form):
    """Читает все поля формы и возвращает словарь."""
    return {
        'name': _trim(form.get('name'), 200),
        'service_type': _trim(form.get('service_type'), 100),
        'contract_number': _trim(form.get('contract_number', ''), 200),
        'contract_date': parse_date(form.get('contract_date', '')),
        'ip_range': _trim(form.get('ip_range', ''), 200),
        'speed': _trim(form.get('speed', ''), 100),
        'contact_person': _trim(form.get('contact_person', ''), 300),
        'phone': _trim(form.get('phone', ''), 100),
        'email': _trim(form.get('email', ''), 200),
        'object_location': _trim(form.get('object_location'), 300),
        'city': _trim(form.get('city'), 200),
        'status': _trim(form.get('status', 'Активен'), 50),
        'notes': form.get('notes', ''),

        # ---- НОВЫЕ ПОЛЯ ----
        'site': _trim(form.get('site', ''), 300),
        'address': _trim(form.get('address', ''), 500),
        'tm': _trim(form.get('tm', ''), 200),
        'legal_entity_site': _trim(form.get('legal_entity_site', ''), 300),
        'legal_entity_internet': _trim(form.get('legal_entity_internet', ''), 300),
        'payment_date': parse_date(form.get('payment_date', '')),
        'commercial_start': parse_date(form.get('commercial_start', '')),
        'lk_login': _trim(form.get('lk_login', ''), 200),
        'lk_email': _trim(form.get('lk_email', ''), 200),
    }


def _provider_organization_id(form, *, existing_organization_id=None):
    """Только супер-админ может назначить провайдера без организации/чужой орг."""
    user = get_current_user()
    if not is_provider_superadmin(user):
        allowed = provider_organization_ids(user)
        if not allowed:
            raise ValueError('Назначьте пользователю организацию для работы с провайдерами')
        requested = (form.get('organization_id') or '').strip()
        # The non-global edit form has no organization field. An ordinary
        # edit of a visible child record must preserve its actual owner;
        # only creation defaults to the current user's own organization.
        default_org = existing_organization_id if existing_organization_id is not None else user.organization_id
        organization_id = _parse_organization_id(requested) if requested else default_org
        if organization_id not in allowed:
            raise ValueError('Выбрана организация, недоступная пользователю')
        return organization_id
    raw_id = (form.get('organization_id') or '').strip()
    if not raw_id:
        return None
    return _parse_organization_id(raw_id)


def _parse_organization_id(raw_id):
    if not raw_id.isdigit():
        raise ValueError('Выбрана некорректная организация')
    organization_id = int(raw_id)
    if not db.session.get(Organization, organization_id):
        raise ValueError('Выбранная организация не найдена')
    return organization_id


def is_provider_superadmin(user=None):
    user = user or get_current_user()
    if not user:
        return False
    return any(role.name.strip().casefold() in {'admin', 'superadmin'}
               for role in read_roles_for_user(user.id, db=db.session))


def provider_organization_ids(user=None):
    user = user or get_current_user()
    if not user or not user.organization_id:
        return set()
    organization = db.session.get(Organization, user.organization_id)
    if not organization:
        return set()
    organizations = {organization}
    effective_permissions = Role.get_effective_permissions(
        read_roles_for_user(user.id, db=db.session)
    )
    if Permissions.organizations_manage_children in effective_permissions:
        organizations.update(get_all_children(organization))
    return {organization.id for organization in organizations}


def _visible_providers_query():
    """Обычный пользователь работает со своей организацией и разрешёнными детьми.

    Провайдеры без организации не выдаются никому, кроме глобальных администраторов.
    """
    query = Provider.query
    if is_provider_superadmin():
        return query
    user = get_current_user()
    organization_ids = provider_organization_ids(user)
    if not organization_ids:
        return query.filter(Provider.id.is_(None))
    return query.filter(Provider.organization_id.in_(organization_ids))


def _get_visible_provider_or_404(provider_id):
    return _visible_providers_query().filter(Provider.id == provider_id).first_or_404()


def _provider_organizations():
    if is_provider_superadmin():
        return Organization.query.order_by(Organization.name).all()
    user = get_current_user()
    organization_ids = provider_organization_ids(user)
    if not organization_ids:
        return []
    return Organization.query.filter(Organization.id.in_(organization_ids)).order_by(Organization.name).all()


def _provider_form_context():
    user = get_current_user()
    is_global = is_provider_superadmin(user)
    return {
        'organizations': _provider_organizations(),
        'is_global_provider_admin': is_global,
        'current_organization': db.session.get(Organization, user.organization_id)
        if user and user.organization_id else None,
    }


def _require_provider_organization():
    user = get_current_user()
    if (not is_provider_superadmin(user) and not provider_organization_ids(user)):
        abort(403, description='Для работы с провайдерами пользователю должна быть назначена организация')


# ============================================================
# СПИСОК
# ============================================================

def _providers_page():
    visible = _visible_providers_query()
    term = request.args.get('q', '').strip()[:100]
    city = request.args.get('city', '').strip()[:100]
    status = request.args.get('status', '').strip()[:50]
    org = request.args.get('org', '').strip()[:12]
    query = visible
    if term:
        fields = (Provider.name, Provider.service_type, Provider.contract_number,
                  Provider.object_location, Provider.city, Provider.contact_person,
                  Provider.site, Provider.address)
        query = query.filter(or_(*(field.icontains(term, autoescape=True) for field in fields)))
    if city:
        query = query.filter(Provider.city == city)
    if status:
        query = query.filter(Provider.status == status)
    if org == 'none':
        query = query.filter(Provider.organization_id.is_(None))
    elif org:
        if org.isascii() and org.isdecimal() and len(org) <= 10 and int(org) <= 2147483647:
            query = query.filter(Provider.organization_id == int(org))
        else:
            query = query.filter(Provider.id == -1)
    page = list_page(query.options(
        load_only(Provider.id, Provider.name, Provider.notes, Provider.service_type, Provider.contract_number,
                  Provider.contract_date, Provider.speed, Provider.price, Provider.object_location,
                  Provider.city, Provider.status, Provider.contact_person, Provider.phone, Provider.email,
                  Provider.organization_id), joinedload(Provider.organization).load_only(Organization.id, Organization.name)
    ).order_by(Provider.created_at.desc(), Provider.id.desc()))
    stats = query.with_entities(func.count(Provider.id),
        func.count(Provider.id).filter(Provider.status == 'Активен'),
        func.count(func.distinct(Provider.city)), func.coalesce(func.sum(Provider.price), 0)).one()
    city_rows = query.with_entities(Provider.city, func.count(Provider.id)).group_by(Provider.city).order_by(
        func.count(Provider.id).desc(), Provider.city).limit(101).all()
    cities = [row[0] for row in visible.with_entities(Provider.city).distinct().order_by(Provider.city).all() if row[0]]
    statuses = [row[0] for row in visible.with_entities(Provider.status).distinct().order_by(Provider.status).all() if row[0]]
    organizations = Organization.query.with_entities(Organization.id, Organization.name).filter(
        Organization.id.in_(visible.with_entities(Provider.organization_id).statement)).order_by(Organization.name, Organization.id).all()
    return render_template('providers/providers.html', providers=page.items, pagination=page,
                           stats=stats, city_rows=city_rows[:100], city_rows_more=len(city_rows)>100,
                           cities=cities, statuses=statuses, provider_organizations=organizations,
                           has_unassigned=visible.with_entities(Provider.id).filter(Provider.organization_id.is_(None)).first() is not None,
                           search_query=term, city_filter=city, status_filter=status, org_filter=org,
                           can_manage_providers=Permissions.providers_manage in get_current_user_permissions(),
                           can_reconcile_providers=can_reconcile(),
                           can_read_provider_outages=Permissions.sites_read in get_current_user_permissions() and is_module_enabled('sites'))


@bluprint_provider_routes.route('/providers')
@permissions_required([Permissions.providers_read])
def providers():
    return _providers_page()



def _submitted_provider_form(data):
    # Only ordinary fields are passed to Jinja. Never reflect a submitted password.
    raw_org = request.form.get('organization_id', '')
    return {**data, 'price': request.form.get('price', '').strip(),
            'organization_id': int(raw_org) if raw_org.isdecimal() and len(raw_org) < 19 else None}


def _provider_form_error(data, *, provider_id=None, message, status=200):
    db.session.rollback()
    existing = _get_visible_provider_or_404(provider_id) if provider_id is not None else None
    flash(message, 'error')
    submitted = _submitted_provider_form(data)
    if provider_id is None:
        return render_template('providers/add_provider.html', form_data=submitted,
                               **_provider_form_context()), status
    return render_template('providers/edit_provider.html', provider=submitted,
                           provider_organization=existing.organization,
                           lk_password_decrypted='', **_provider_form_context()), status


def _provider_save_error(data, *, provider_id=None):
    # Driver/encryption exceptions can include submitted parameters and secrets.
    logger.error('Не удалось сохранить данные провайдера')
    return _provider_form_error(
        data, provider_id=provider_id, status=503,
        message='Не удалось сохранить провайдера. Изменения не сохранены. '
                'Проверьте настройки хранилища и повторно введите пароль ЛК, если меняли его.')

# ============================================================
# ДОБАВЛЕНИЕ
# ============================================================

@bluprint_provider_routes.route('/add_provider', methods=['GET', 'POST'])
@permissions_required([Permissions.providers_manage])
def add_provider():
    _require_provider_organization()
    logger.info('Открыта страница добавления провайдера')

    if request.method == 'POST':
        data = _read_provider_form(request.form)

        # Валидация
        if not data['name'] or not data['service_type'] \
                or not data['object_location'] or not data['city']:
            return _provider_form_error(data, message='Заполните обязательные поля')

        # Цена
        try:
            price_raw = request.form.get('price', '').strip()
            price = float(price_raw) if price_raw else None
        except ValueError:
            price = None

        # Validate organization before encryption and persist both atomically.
        try:
            organization_id = _provider_organization_id(request.form)
        except ValueError as e:
            return _provider_form_error(data, message=str(e))

        try:
            lk_password_plain = request.form.get('lk_password', '').strip()
            lk_password_encrypted = encrypt_password(lk_password_plain) if lk_password_plain else ''
        except Exception:
            return _provider_save_error(data)

        try:
            provider = Provider(
                name=data['name'],
                service_type=data['service_type'],
                contract_number=data['contract_number'],
                contract_date=data['contract_date'],
                ip_range=data['ip_range'],
                speed=data['speed'],
                price=price,
                contact_person=data['contact_person'],
                phone=data['phone'],
                email=data['email'],
                object_location=data['object_location'],
                city=data['city'],
                status=data['status'],
                notes=data['notes'],

                site=data['site'],
                address=data['address'],
                tm=data['tm'],
                legal_entity_site=data['legal_entity_site'],
                legal_entity_internet=data['legal_entity_internet'],
                payment_date=data['payment_date'],
                commercial_start=data['commercial_start'],
                lk_login=data['lk_login'],
                lk_password_encrypted=lk_password_encrypted,
                lk_email=data['lk_email'],

                organization_id=organization_id,
            )
            db.session.add(provider)
            db.session.commit()
            logger.info(f'Провайдер добавлен: id={provider.id} name={provider.name}')
            flash('Провайдер успешно добавлен!', 'success')
            return redirect(url_for('providers.providers'))

        except Exception:
            return _provider_save_error(data)

    # GET: пустая форма
    return render_template('providers/add_provider.html',
                           **_provider_form_context(),
                           form_data={})


# ============================================================
# РЕДАКТИРОВАНИЕ
# ============================================================

@bluprint_provider_routes.route('/edit_provider/<int:provider_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.providers_manage])
def edit_provider(provider_id):
    _require_provider_organization()
    logger.info(f'Редактирование провайдера: id={provider_id}')
    if request.method == 'POST':
        # Resolve the current scoped owner under the row lock before applying
        # the form, including concurrent intentional organization changes.
        provider = (_visible_providers_query().filter(Provider.id == provider_id)
                    .populate_existing().with_for_update().first_or_404())
    else:
        provider = _get_visible_provider_or_404(provider_id)

    if request.method == 'POST':
        data = _read_provider_form(request.form)

        # Валидация
        if not data['name'] or not data['service_type'] \
                or not data['object_location'] or not data['city']:
            return _provider_form_error(data, provider_id=provider_id,
                                        message='Заполните обязательные поля')

        # Цена
        try:
            price_raw = request.form.get('price', '').strip()
            price = float(price_raw) if price_raw else None
        except ValueError:
            price = None

        # Validate organization before mutating any record. A missing new password
        # preserves the encrypted password already stored with the provider.
        try:
            organization_id = _provider_organization_id(request.form, existing_organization_id=provider.organization_id)
        except ValueError as e:
            return _provider_form_error(data, provider_id=provider_id, message=str(e))
        try:
            lk_password_plain = request.form.get('lk_password', '').strip()
            if lk_password_plain:
                provider.lk_password_encrypted = encrypt_password(lk_password_plain)
            provider.organization_id = organization_id
            # Применяем все поля
            provider.name = data['name']
            provider.service_type = data['service_type']
            provider.contract_number = data['contract_number']
            provider.contract_date = data['contract_date']
            provider.ip_range = data['ip_range']
            provider.speed = data['speed']
            provider.price = price
            provider.contact_person = data['contact_person']
            provider.phone = data['phone']
            provider.email = data['email']
            provider.object_location = data['object_location']
            provider.city = data['city']
            provider.status = data['status']
            provider.notes = data['notes']

            provider.site = data['site']
            provider.address = data['address']
            provider.tm = data['tm']
            provider.legal_entity_site = data['legal_entity_site']
            provider.legal_entity_internet = data['legal_entity_internet']
            provider.payment_date = data['payment_date']
            provider.commercial_start = data['commercial_start']
            provider.lk_login = data['lk_login']
            provider.lk_email = data['lk_email']

            db.session.commit()
            logger.info(f'Провайдер обновлён: id={provider.id}')
            flash('Данные провайдера обновлены!', 'success')
            return redirect(url_for('providers.providers'))

        except Exception:
            return _provider_save_error(data, provider_id=provider_id)

    # GET: показываем форму с текущими данными
    # Расшифрованный пароль для отображения
    try:
        lk_password_decrypted = decrypt_password(provider.lk_password_encrypted) \
            if provider.lk_password_encrypted else ''
    except Exception:
        lk_password_decrypted = ''

    return render_template('providers/edit_provider.html',
                           provider=provider,
                           provider_organization=provider.organization,
                           **_provider_form_context(),
                           lk_password_decrypted=lk_password_decrypted)


# ============================================================
# УДАЛЕНИЕ И ПОИСК
# ============================================================

@bluprint_provider_routes.post('/delete_provider/<int:provider_id>')
@permissions_required([Permissions.providers_manage])
def delete_provider(provider_id):
    provider = _get_visible_provider_or_404(provider_id)
    from templates.cmdb.protection import source_in_use
    if source_in_use('provider', [provider.id]):
        abort(409, description='Провайдер связан с CMDB. Сначала удалите связи и элемент карты.')
    try:
        db.session.delete(provider)
        db.session.commit()
        flash('Провайдер успешно удалён!', 'success')
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Провайдер связан с другими записями.')
    except Exception:
        db.session.rollback()
        flash('Не удалось удалить провайдера.', 'error')
    return redirect(url_for('providers.providers'))


@bluprint_provider_routes.route('/provider_search')
@permissions_required([Permissions.providers_read])
def provider_search():
    return _providers_page()

@bluprint_provider_routes.get('/providers/organization-sync')
def organization_sync_preview():
    return reconcile_preview()


@bluprint_provider_routes.post('/providers/organization-sync')
def organization_sync_apply():
    return reconcile_apply()
