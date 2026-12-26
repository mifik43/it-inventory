"""Authenticated local and company-wide news, with explicit publisher scopes."""
import hmac
from datetime import UTC, datetime, timedelta

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import false, or_
from sqlalchemy.orm import joinedload
from werkzeug.exceptions import Forbidden

from models import NewsPost, db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P

news_bp = Blueprint('news', __name__, url_prefix='/news')


def publisher_rights():
    permissions = get_current_user_permissions()
    return P.news_manage in permissions, P.news_publish_global in permissions


def organization_ids():
    return [org.id for org in selected_organization_scope()[0]]


def editable_scope():
    local, global_ = publisher_rights()
    conditions = []
    if local:
        conditions.append(NewsPost.organization_id.in_(organization_ids()))
    if global_:
        conditions.append(NewsPost.organization_id.is_(None))
    return or_(false(), *conditions)


def visible_scope():
    return or_(NewsPost.organization_id.is_(None), NewsPost.organization_id.in_(organization_ids()))


def visible_query():
    return NewsPost.query.filter(
        visible_scope(),
        or_(NewsPost.published_at.is_not(None), editable_scope()),
    )


def can_edit(post):
    local, global_ = publisher_rights()
    if post.organization_id is None:
        return global_
    return local and post.organization_id in organization_ids()


@news_bp.before_request
def authorize():
    if not get_current_user():
        abort(401)
    if not is_module_enabled('news'):
        abort(404)
    if request.method == 'POST':
        token = request.form.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(400, description='Обновите страницу перед повторной отправкой.')
        if not any(publisher_rights()):
            abort(403)


@news_bp.context_processor
def common():
    return {
        'csrf': browser_csrf_token(),
        'can_edit': can_edit,
        'moscow': lambda t: (t + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M'),
    }


@news_bp.app_context_processor
def dashboard_news():
    if request.endpoint != 'index' or not get_current_user() or not is_module_enabled('news'):
        return {}
    try:
        # Only the published rows that the same user can read in the portal.
        scope = visible_scope()
    except Forbidden:
        return {}
    rows = (NewsPost.query.filter(scope, NewsPost.published_at.is_not(None))
            .options(joinedload(NewsPost.organization))
            .order_by(NewsPost.pinned.desc(), NewsPost.published_at.desc(), NewsPost.id.desc())
            .limit(5).all())
    return {'latest_news': rows}


def available_audiences():
    """Global scope is never inferred from an empty organization field."""
    local, global_ = publisher_rights()
    orgs = selected_organization_scope()[0]
    choices = [(str(org.id), org.name) for org in orgs] if local else []
    if global_:
        choices.append(('global', 'Все организации (общие новости)'))
    return choices


@news_bp.get('/')
def index():
    feed = request.args.get('feed', 'all')
    term = request.args.get('q', '').strip()[:100]
    audiences = available_audiences()
    feeds = {'all': 'Все новости', 'local': 'Новости организации', 'global': 'Общие новости'}
    if audiences:
        feeds['drafts'] = 'Черновики'
    if feed not in feeds:
        abort(403 if feed == 'drafts' else 400)
    query = visible_query()
    if feed == 'drafts':
        query = query.filter(NewsPost.published_at.is_(None))
    else:
        query = query.filter(NewsPost.published_at.is_not(None))
    if feed == 'local':
        query = query.filter(NewsPost.organization_id.is_not(None))
    elif feed == 'global':
        query = query.filter(NewsPost.organization_id.is_(None))
    if term:
        query = query.filter(or_(NewsPost.title.icontains(term, autoescape=True),
                                 NewsPost.body.icontains(term, autoescape=True)))
    page = query.options(joinedload(NewsPost.organization)).order_by(
        NewsPost.pinned.desc(), NewsPost.published_at.desc(), NewsPost.updated_at.desc(),
        NewsPost.id.desc()).paginate(page=max(1, min(1000000, request.args.get('page', 1, type=int))),
                                    per_page=20, error_out=False)
    return render_template('news/index.html', page=page, feeds=feeds, feed=feed, term=term,
                           can_create=bool(audiences))


@news_bp.get('/<int:post_id>')
def detail(post_id):
    post = visible_query().filter_by(id=post_id).first_or_404()
    return render_template('news/detail.html', post=post)


def values():
    title = request.form.get('title', '').strip()
    body = request.form.get('body', '').strip()
    if not (1 <= len(title) <= 200 and 1 <= len(body) <= 20000):
        abort(400, description='Укажите заголовок (до 200 символов) и текст (до 20 000 символов).')
    if '\x00' in title or '\x00' in body:
        abort(400, description='Недопустимый символ.')
    action = request.form.get('action')
    if action not in ('draft', 'publish'):
        abort(400)
    # Withdrawing a pinned publication also clears the pin.
    pinned = action == 'publish' and request.form.get('pinned') == '1'
    return title, body, action, pinned


def save(post, title, body, action, pinned):
    now = datetime.now(UTC).replace(tzinfo=None)
    post.title = title
    post.body = body
    post.updated_at = now
    if action == 'publish':
        post.published_at = post.published_at or now
    else:
        post.published_at = None
    post.pinned = pinned
    db.session.add(post)
    db.session.commit()
    flash('Новость опубликована.' if action == 'publish' else 'Черновик сохранён.', 'success')
    return redirect(url_for('news.detail', post_id=post.id))


@news_bp.route('/new', methods=['GET', 'POST'])
def create():
    audiences = available_audiences()
    if not audiences:
        abort(403)
    if request.method == 'GET':
        return render_template('news/form.html', post=None, audiences=audiences)
    target = request.form.get('audience')
    if target not in {key for key, _ in audiences}:
        abort(403)
    title, body, action, pinned = values()
    author = get_current_user()
    post = NewsPost(organization_id=None if target == 'global' else int(target),
                    author_id=author.id, author_name=author.display_name)
    return save(post, title, body, action, pinned)


@news_bp.route('/<int:post_id>/edit', methods=['GET', 'POST'])
def edit(post_id):
    query = NewsPost.query.filter(editable_scope(), NewsPost.id == post_id)
    if request.method == 'GET':
        post = query.first_or_404()
        return render_template('news/form.html', post=post, audiences=[])
    # Lock then check form version to avoid overwriting concurrent edits.
    post = query.with_for_update().first_or_404()
    if request.form.get('version') != str(post.version):
        abort(409, description='Новость уже изменилась. Обновите страницу.')
    # An audience is immutable; neither changing the current organization nor
    # tampering with a form can convert private news into a global broadcast.
    if 'audience' in request.form:
        abort(400, description='Аудитория опубликованной записи не меняется.')
    title, body, action, pinned = values()
    post.version += 1
    return save(post, title, body, action, pinned)
