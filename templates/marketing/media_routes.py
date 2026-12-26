"""Organization-scoped creative library with immutable file versions."""
import hmac
from datetime import UTC
from uuid import uuid4

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import MarketingAsset as Asset
from models import MarketingAssetVersion as Version
from models import MarketingContent as Content
from models import MarketingContentAsset as Link
from models import Organization, db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P

from .media_storage import (
    CATEGORIES,
    ORG_QUOTA,
    cleanup,
    folder,
    used_bytes,
    valid_key,
    write_upload,
)
from .routes import (
    MOSCOW,
    can_manage,
    event,
    form_org,
    id_value,
    now,
    request_key,
    require_manager,
    require_version,
    save,
    scoped,
    text_field,
)

media_bp = Blueprint('marketing_media', __name__, url_prefix='/social/media')
PLAN_RIGHTS = {P.social_read, P.social_manage, P.social_approve, P.social_publish, P.social_accounts_manage}


@media_bp.before_request
def authorize():
    if not get_current_user():
        abort(401)
    if not is_module_enabled('social'):
        abort(404)
    if not PLAN_RIGHTS.intersection(get_current_user_permissions()):
        abort(403)
    if request.method == 'POST':
        token = request.form.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(403)
        if any(len(request.form.getlist(k)) != 1 for k in request.form) or any(
                len(request.files.getlist(k)) != 1 for k in request.files):
            abort(400)


@media_bp.context_processor
def common():
    rights = get_current_user_permissions()
    return {'csrf': browser_csrf_token(), 'manager': can_manage(), 'categories': CATEGORIES,
            'publisher': P.social_publish in rights, 'account_admin': P.social_accounts_manage in rights,
            'analytics_access': bool({P.social_analytics, P.social_analytics_manage}.intersection(rights)),
            'show_integrations': bool({P.social_read, P.social_manage}.intersection(rights)),
            'moscow': lambda x: x.replace(tzinfo=UTC).astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M')}


def rows(query):
    return query.join(Version, and_(Version.asset_id == Asset.id, Version.organization_id == Asset.organization_id,
                                    Version.number == Asset.latest_number)).with_entities(Asset, Version).options(
        joinedload(Asset.organization))


def filters(query):
    q = request.args.get('q', '').strip()[:100]
    category = request.args.get('category', '')
    if category and category not in CATEGORIES:
        abort(400)
    if category:
        query = query.filter_by(category=category)
    if q:
        query = query.filter(or_(Asset.title.icontains(q, autoescape=True), Asset.tags.icontains(q, autoescape=True),
                                 Asset.description.icontains(q, autoescape=True)))
    return query, q, category


def page_for(query):
    return rows(query).order_by(Asset.updated_at.desc(), Asset.id.desc()).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=20, error_out=False)


@media_bp.get('/')
def index():
    archived = request.args.get('archived') == '1'
    query, q, category = filters(scoped(Asset).filter_by(archived=archived))
    return render_template('marketing/media_index.html', page=page_for(query), q=q, category=category, archived=archived, content=None)


def editable_content(content_id, locked=False):
    require_manager()
    query = scoped(Content).filter_by(id=content_id)
    row = (query.populate_existing().with_for_update() if locked else query).first_or_404()
    if row.status not in ('draft', 'revision'):
        abort(409, description='Для изменения макетов верните материал на доработку.')
    return row


@media_bp.get('/pick/<int:content_id>')
def pick(content_id):
    content = editable_content(content_id)
    query, q, category = filters(scoped(Asset).filter_by(organization_id=content.organization_id, archived=False))
    return render_template('marketing/media_index.html', page=page_for(query), q=q, category=category, archived=False, content=content)


def metadata():
    category = request.form.get('category', '')
    if category not in CATEGORIES:
        abort(400)
    return {'title': text_field('title', 200, True), 'category': category, 'tags': text_field('tags', 300),
            'description': text_field('description', 10000)}


def lock_organization(org_id):
    return Organization.query.filter_by(id=org_id).with_for_update().first_or_404()


def version_upload(asset, number):
    paths = []
    try:
        actor = get_current_user()
        key = request_key()
        if Version.query.filter_by(request_key=key).first():
            abort(409, description='Эта загрузка уже была обработана.')
        upload = request.files.get('file')
        note = text_field('note', 2000)
        data = write_upload(upload, ORG_QUOTA - used_bytes(asset.organization_id), paths)
        row = Version(asset_id=asset.id, organization_id=asset.organization_id, number=number,
                      request_key=key, uploaded_by=actor.id, uploader_name=actor.display_name[:200],
                      created_at=now(), note=note, **data)
        db.session.add(row)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        cleanup(paths)
        abort(400, description=str(exc))
    except IntegrityError:
        db.session.rollback()
        cleanup(paths)
        abort(409, description='Версия уже была загружена или изменена.')
    except Exception:
        db.session.rollback()
        cleanup(paths)
        raise


@media_bp.route('/new', methods=['GET', 'POST'])
def create():
    require_manager()
    org, choices = form_org()
    if request.method == 'POST':
        lock_organization(org.id)
        asset = Asset(organization_id=org.id, created_by=get_current_user().id,
                      created_at=now(), updated_at=now(), **metadata())
        db.session.add(asset)
        db.session.flush()
        version_upload(asset, 1)
        return redirect(url_for('marketing_media.detail', asset_id=asset.id))
    return render_template('marketing/media_form.html', org=org, organizations=choices, asset=None, request_key=str(uuid4()))


@media_bp.get('/<int:asset_id>')
def detail(asset_id):
    asset = scoped(Asset).filter_by(id=asset_id).first_or_404()
    content = None
    if request.args.get('content_id'):
        content = editable_content(id_value(request.args['content_id']))
        if asset.organization_id != content.organization_id or asset.archived:
            abort(404)
    page = Version.query.filter_by(asset_id=asset.id, organization_id=asset.organization_id).order_by(
        Version.number.desc()).paginate(page=max(1, min(1000000, request.args.get('page', 1, type=int))),
                                       per_page=20, error_out=False)
    return render_template('marketing/media_detail.html', asset=asset, page=page, content=content,
                           request_key=str(uuid4()), usage=used_bytes(asset.organization_id), quota=ORG_QUOTA)


@media_bp.post('/<int:asset_id>/version')
def add_version(asset_id):
    require_manager()
    candidate = scoped(Asset).filter_by(id=asset_id).first_or_404()
    lock_organization(candidate.organization_id)
    asset = scoped(Asset).filter_by(id=asset_id).populate_existing().with_for_update().first_or_404()
    require_version(asset)
    if asset.archived:
        abort(409)
    asset.latest_number += 1
    asset.version += 1
    asset.updated_at = now()
    version_upload(asset, asset.latest_number)
    return redirect(url_for('marketing_media.detail', asset_id=asset.id))


@media_bp.route('/<int:asset_id>/edit', methods=['GET', 'POST'])
def edit(asset_id):
    require_manager()
    query = scoped(Asset).filter_by(id=asset_id)
    asset = (query.with_for_update() if request.method == 'POST' else query).first_or_404()
    if asset.archived:
        abort(409)
    if request.method == 'POST':
        require_version(asset)
        for key, value in metadata().items():
            setattr(asset, key, value)
        asset.version += 1
        asset.updated_at = now()
        save()
        return redirect(url_for('marketing_media.detail', asset_id=asset.id))
    return render_template('marketing/media_form.html', org=asset.organization, asset=asset)


@media_bp.post('/<int:asset_id>/archive')
def archive(asset_id):
    require_manager()
    asset = scoped(Asset).filter_by(id=asset_id).with_for_update().first_or_404()
    require_version(asset)
    target = request.form.get('archived')
    if target not in ('1', '0'):
        abort(400)
    asset.archived = target == '1'
    asset.version += 1
    asset.updated_at = now()
    save()
    return redirect(url_for('marketing_media.detail', asset_id=asset.id))


def file_response(version_id, preview=False):
    version = scoped(Version).filter_by(id=version_id).first_or_404()
    if not valid_key(version.storage_key) or (preview and version.kind != 'image'):
        abort(404)
    response = send_from_directory(folder(), version.storage_key + ('.preview.jpg' if preview else ''),
                                   mimetype='image/jpeg' if preview else 'application/octet-stream',
                                   as_attachment=not preview, download_name=None if preview else version.filename)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@media_bp.get('/version/<int:version_id>/download')
def download(version_id):
    return file_response(version_id)


@media_bp.get('/version/<int:version_id>/preview')
def preview(version_id):
    return file_response(version_id, True)


@media_bp.post('/content/<int:content_id>/attach')
def attach(content_id):
    row = editable_content(content_id, locked=True)
    require_version(row)
    file = scoped(Version).filter_by(id=id_value(request.form.get('version_id', '')), organization_id=row.organization_id).first_or_404()
    asset = scoped(Asset).filter_by(id=file.asset_id, organization_id=row.organization_id, archived=False).with_for_update().first_or_404()
    link = Link.query.filter_by(content_id=row.id, asset_id=asset.id).first()
    if link and link.version_id == file.id:
        return redirect(url_for('marketing.content_detail', content_id=row.id))
    if link:
        link.version_id = file.id
        link.attached_at = now()
    else:
        if Link.query.filter_by(content_id=row.id).count() >= 20:
            abort(400, description='К одному материалу можно прикрепить до 20 макетов.')
        db.session.add(Link(content_id=row.id, asset_id=asset.id, organization_id=row.organization_id,
                            version_id=file.id, attached_at=now()))
    row.version += 1
    row.updated_at = now()
    event(row, 'asset_attached', f'{asset.title} · версия {file.number}')
    save()
    flash('Версия макета закреплена в материале.', 'success')
    return redirect(url_for('marketing.content_detail', content_id=row.id))


@media_bp.post('/content/<int:content_id>/detach/<int:asset_id>')
def detach(content_id, asset_id):
    row = editable_content(content_id, locked=True)
    require_version(row)
    link = Link.query.filter_by(content_id=row.id, asset_id=asset_id, organization_id=row.organization_id).first_or_404()
    title = link.version_file.asset.title
    db.session.delete(link)
    row.version += 1
    row.updated_at = now()
    event(row, 'asset_detached', title)
    save()
    return redirect(url_for('marketing.content_detail', content_id=row.id))
