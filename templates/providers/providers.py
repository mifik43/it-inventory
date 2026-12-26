from datetime import datetime

from flask import render_template, request, redirect, url_for, flash, Blueprint, abort
from sqlalchemy import or_

from templates.base.database_helper import db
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


def _provider_organization_id(form):
    """Только супер-админ может назначить провайдера без организации/чужой орг."""
    user = get_current_user()
    if not is_provider_superadmin(user):
        allowed = provider_organization_ids(user)
        if not allowed:
            raise ValueError('Назначьте пользователю организацию для работы с провайдерами')
        requested = (form.get('organization_id') or '').strip()
        organization_id = _parse_organization_id(requested) if requested else user.organization_id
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

@bluprint_provider_routes.route('/providers')
@permissions_required([Permissions.providers_read])
def providers():
    providers_list = _visible_providers_query().order_by(Provider.created_at.desc()).all()
    logger.info(f'Открыт список провайдеров, найдено {len(providers_list)}')
    return render_template('providers/providers.html', providers=providers_list,
                           can_manage_providers=Permissions.providers_manage in get_current_user_permissions(),
                           can_reconcile_providers=can_reconcile())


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
        logger.debug(f"Данные формы: {data}")

        # Валидация
        if not data['name'] or not data['service_type'] \
                or not data['object_location'] or not data['city']:
            flash('Заполните обязательные поля', 'error')
            return render_template('providers/add_provider.html',
                                   form_data=request.form, **_provider_form_context())

        # Цена
        try:
            price_raw = request.form.get('price', '').strip()
            price = float(price_raw) if price_raw else None
        except ValueError:
            price = None

        # Пароль ЛК
        lk_password_plain = request.form.get('lk_password', '').strip()
        lk_password_encrypted = ''
        if lk_password_plain:
            try:
                lk_password_encrypted = encrypt_password(lk_password_plain)
            except Exception as e:
                logger.error(f'Ошибка шифрования пароля ЛК: {e}')

        # Организация
        try:
            organization_id = _provider_organization_id(request.form)
        except ValueError as e:
            flash(str(e), 'error')
            return render_template('providers/add_provider.html',
                                   form_data=request.form, **_provider_form_context())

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

        except Exception as e:
            db.session.rollback()
            logger.error(f'Ошибка при добавлении провайдера: {e}', exc_info=True)
            flash(f'Ошибка при добавлении провайдера: {str(e)}', 'error')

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
    provider = _get_visible_provider_or_404(provider_id)

    if request.method == 'POST':
        data = _read_provider_form(request.form)

        # Валидация
        if not data['name'] or not data['service_type'] \
                or not data['object_location'] or not data['city']:
            flash('Заполните обязательные поля', 'error')
            return render_template('providers/edit_provider.html',
                                   provider=provider,
                                   lk_password_decrypted='', **_provider_form_context())

        # Цена
        try:
            price_raw = request.form.get('price', '').strip()
            price = float(price_raw) if price_raw else None
        except ValueError:
            price = None

        # Пароль ЛК: если пусто — оставляем старый
        lk_password_plain = request.form.get('lk_password', '').strip()
        if lk_password_plain:
            try:
                provider.lk_password_encrypted = encrypt_password(lk_password_plain)
            except Exception as e:
                logger.error(f'Ошибка шифрования пароля ЛК: {e}')

        # Организация
        try:
            organization_id = _provider_organization_id(request.form)
        except ValueError as e:
            flash(str(e), 'error')
            return render_template('providers/edit_provider.html', provider=provider,
                                   lk_password_decrypted='', **_provider_form_context())
        provider.organization_id = organization_id

        try:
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

        except Exception as e:
            db.session.rollback()
            logger.error(f'Ошибка при обновлении провайдера: {e}', exc_info=True)
            flash(f'Ошибка при обновлении: {str(e)}', 'error')

    # GET: показываем форму с текущими данными
    # Расшифрованный пароль для отображения
    try:
        lk_password_decrypted = decrypt_password(provider.lk_password_encrypted) \
            if provider.lk_password_encrypted else ''
    except Exception:
        lk_password_decrypted = ''

    return render_template('providers/edit_provider.html',
                           provider=provider,
                           **_provider_form_context(),
                           lk_password_decrypted=lk_password_decrypted)


# ============================================================
# УДАЛЕНИЕ И ПОИСК
# ============================================================

@bluprint_provider_routes.post('/delete_provider/<int:provider_id>')
@permissions_required([Permissions.providers_manage])
def delete_provider(provider_id):
    provider = _get_visible_provider_or_404(provider_id)
    try:
        db.session.delete(provider)
        db.session.commit()
        flash('Провайдер успешно удалён!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка при удалении: {str(e)}', 'error')
    return redirect(url_for('providers.providers'))


@bluprint_provider_routes.route('/provider_search')
@permissions_required([Permissions.providers_read])
def provider_search():
    query = request.args.get('q', '')
    search_value = f'%{query}%'
    providers_list = _visible_providers_query().filter(
        or_(
            Provider.name.ilike(search_value),
            Provider.service_type.ilike(search_value),
            Provider.contract_number.ilike(search_value),
            Provider.object_location.ilike(search_value),
            Provider.city.ilike(search_value),
            Provider.contact_person.ilike(search_value),
            Provider.site.ilike(search_value),
            Provider.address.ilike(search_value),
            Provider.lk_login.ilike(search_value),
        )
    ).order_by(Provider.created_at.desc()).all()
    return render_template('providers/providers.html',
                           providers=providers_list,
                           search_query=query,
                           can_manage_providers=Permissions.providers_manage in get_current_user_permissions(),
                           can_reconcile_providers=can_reconcile())

@bluprint_provider_routes.get('/providers/organization-sync')
def organization_sync_preview():
    return reconcile_preview()


@bluprint_provider_routes.post('/providers/organization-sync')
def organization_sync_apply():
    return reconcile_apply()
