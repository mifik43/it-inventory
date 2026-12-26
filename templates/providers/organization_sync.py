"""Preview and apply provider organization corrections with server-side revalidation."""
from flask import (
    abort,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import load_only

from models import SITE_LINKS, Organization, Provider, Site, db
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.kkm.kkm_config import RegistryError, registry_location_metadata
from templates.providers.organization_match import Matcher, Suggestion
from templates.roles.permissions import Permissions as P

PAGE_SIZE = 200
TOKEN_AGE_SECONDS = 900
RIGHTS = {P.providers_read, P.providers_manage, P.organizations_manage_all}


def can_reconcile():
    from templates.providers.providers import is_provider_superadmin
    permissions = set(get_current_user_permissions())
    return (RIGHTS.issubset(permissions) and bool(permissions & {P.kkm_read, P.kkm_manage})
            and is_provider_superadmin() and is_module_enabled('providers') and is_module_enabled('kkm'))


def _signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='provider-kkm-organization-preview-v1')


def _providers():
    return select(Provider).options(load_only(Provider.id, Provider.name, Provider.city, Provider.site,
                                             Provider.address, Provider.object_location, Provider.legal_entity_site,
                                             Provider.organization_id))


def _source(lock=False):
    org_query = select(Organization).options(load_only(Organization.id, Organization.name, Organization.full_name,
                                                        Organization.type)).order_by(Organization.id)
    if lock:
        # Same lock order for every application: KKM singleton, organizations,
        # then chosen provider rows. All are held until commit or rollback.
        metadata = registry_location_metadata(db.session, lock=True)
        org_query = org_query.with_for_update()
    else:
        metadata = registry_location_metadata(db.session)
    organizations = db.session.scalars(org_query).all()
    return metadata, organizations



def _linked_sites(ids, *, lock=False):
    links = SITE_LINKS['providers']
    query = select(links.c.resource_id, Site.organization_id, Site.name).join(
        Site, Site.id == links.c.site_id).where(links.c.resource_id.in_(ids)).order_by(Site.id)
    if lock:
        query = query.with_for_update(of=Site)
    result = {}
    for provider_id, org_id, name in db.session.execute(query):
        result.setdefault(provider_id, []).append((org_id, name))
    return result


def _suggest(matcher, provider, linked):
    suggestion = matcher.suggest(provider)
    if (suggestion.org_id is not None and suggestion.org_id != provider.organization_id
            and any(org_id != suggestion.org_id for org_id, _ in linked.get(provider.id, ()))):
        return Suggestion(None, 'Провайдер связан с площадкой другой организации; сначала проверьте связь в паспорте объекта.',
                          evidence=suggestion.evidence)
    return suggestion


def _token(provider, suggestion):
    return _signer().dumps({'actor': get_current_user().id, 'id': provider.id,
                           'old': provider.organization_id, 'new': suggestion.org_id,
                           'fingerprint': suggestion.fingerprint})


def preview():
    if not can_reconcile():
        abort(403)
    page = max(1, min(100000, request.args.get('page', 1, type=int)))
    try:
        objects, organizations = _source()
    except RegistryError:
        db.session.rollback()
        objects, organizations = None, []
        source_error = 'Не удалось прочитать реестр ККМ. Проверьте ключ и состояние хранилища.'
    else:
        source_error = None if objects else 'Сначала восстановите непустой реестр ККМ в PostgreSQL.'
    records, more = [], False
    if not source_error:
        matcher = Matcher(objects, organizations)
        org_names = {o.id: o.name for o in organizations}
        providers = db.session.scalars(_providers().order_by(Provider.id)
                                      .offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE+1)).all()
        more = len(providers) > PAGE_SIZE
        linked = _linked_sites([p.id for p in providers[:PAGE_SIZE]])
        for provider in providers[:PAGE_SIZE]:
            suggestion = _suggest(matcher, provider, linked)
            change = suggestion.org_id is not None and suggestion.org_id != provider.organization_id
            records.append({'provider': provider, 'suggestion': suggestion,
                            'current': org_names.get(provider.organization_id, 'Без организации'),
                            'target': org_names.get(suggestion.org_id),
                            'token': _token(provider, suggestion) if change else None,
                            'checked': change and suggestion.strong and provider.organization_id is None})
    response = make_response(render_template('providers/organization_sync.html', records=records,
                                             source_error=source_error, source_count=len(objects or []),
                                             page=page, more=more))
    response.cache_control.no_store = True
    response.cache_control.private = True
    return response


def apply():
    if not can_reconcile():
        abort(403)
    tokens = request.form.getlist('selection')
    if request.form.get('confirmed') != 'yes' or not tokens or len(tokens) > PAGE_SIZE:
        abort(400, description='Выберите строки и подтвердите перенос.')
    rows = {}
    try:
        signer = _signer()
        for token in tokens:
            row = signer.loads(token, max_age=TOKEN_AGE_SECONDS)
            if (not isinstance(row, dict) or row.get('actor') != get_current_user().id
                    or type(row.get('id')) is not int or row['id'] in rows
                    or type(row.get('new')) is not int or row['new'] == row.get('old')):
                raise ValueError
            rows[row['id']] = row
    except (BadData, ValueError, TypeError, KeyError):
        abort(409, description='Предпросмотр устарел или изменён. Выполните сверку заново.')
    try:
        metadata, organizations = _source(lock=True)
        if not metadata:
            abort(409, description='Реестр ККМ отсутствует или пуст. Изменения не сохранены.')
        matcher = Matcher(metadata, organizations)
        providers = db.session.scalars(_providers().where(Provider.id.in_(rows)).order_by(Provider.id)
                                      .with_for_update()).all()
        if len(providers) != len(rows):
            abort(409, description='Список провайдеров изменился. Выполните сверку заново.')
        linked = _linked_sites(list(rows), lock=True)
        for provider in providers:
            row = rows[provider.id]
            suggestion = _suggest(matcher, provider, linked)
            if (provider.organization_id != row.get('old') or suggestion.org_id != row['new']
                    or suggestion.fingerprint != row.get('fingerprint')):
                abort(409, description='Данные изменились после предпросмотра. Ни одна запись не изменена.')
        for provider in providers:
            # Update only organization_id. The standard ORM audit listener
            # records every reassignment within this same transaction.
            provider.organization_id = rows[provider.id]['new']
        db.session.commit()
    except RegistryError:
        db.session.rollback()
        abort(503, description='Не удалось прочитать реестр ККМ. Изменения не сохранены.')
    except Exception:
        db.session.rollback()
        raise
    flash(f'Организации изменены у {len(providers)} провайдеров. Остальные поля не изменены.', 'success')
    return redirect(url_for('providers.organization_sync_preview'))
