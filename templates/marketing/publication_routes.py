"""Explicitly authorized publishing workflow, no network calls from web requests."""
import hmac
from datetime import UTC, timedelta
from uuid import uuid4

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
from sqlalchemy.orm import joinedload

from models import MarketingContent as Content
from models import MarketingPublication as Job
from models import MarketingPublisher as Account
from models import db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P

from .channels import AUTO_CHANNELS, CHANNELS, TEXT_LIMITS
from .media_storage import has_assets
from .publication_service import (
    STALE,
    STATUSES,
    account_locked,
    active_job,
    lock_pair,
    mark_job,
    utcnow,
)
from .publish_adapters import encrypt_token, key_ready, text_ready, worker_enabled
from .routes import (
    MOSCOW,
    event,
    form_org,
    id_value,
    plan_field,
    request_key,
    require_version,
    save,
    scoped,
    text_field,
    web_link,
)

publication_bp = Blueprint('publication', __name__, url_prefix='/social/publications')


def can_publish():
    return P.social_publish in get_current_user_permissions()


def can_manage_accounts():
    return P.social_accounts_manage in get_current_user_permissions()


@publication_bp.before_request
def authorize():
    if not get_current_user():
        abort(401)
    if not is_module_enabled('social'):
        abort(404)
    if not {P.social_read, P.social_manage, P.social_approve, P.social_publish, P.social_accounts_manage}.intersection(get_current_user_permissions()):
        abort(403)
    if request.method == 'POST':
        token = request.form.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(403)
        if any(len(request.form.getlist(k)) != 1 for k in request.form):
            abort(400)


@publication_bp.context_processor
def common():
    rights = get_current_user_permissions()
    return {'csrf': browser_csrf_token(), 'manager': P.social_manage in rights, 'approver': P.social_approve in rights,
            'publisher': can_publish(), 'account_admin': can_manage_accounts(), 'channels': CHANNELS,
            'analytics_access': bool({P.social_analytics, P.social_analytics_manage}.intersection(rights)),
            'auto_channels': AUTO_CHANNELS, 'job_states': STATUSES, 'limits': TEXT_LIMITS,
            'publishing_ready': worker_enabled() and key_ready(), 'key_ready': key_ready(),
            'show_integrations': bool({P.social_read, P.social_manage}.intersection(rights)),
            'moscow': lambda x: (x + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M'),
            'stale_before': utcnow() - STALE}


@publication_bp.get('/')
def index():
    status = request.args.get('status', '')
    channel = request.args.get('channel', '')
    query = scoped(Job)
    if status:
        if status not in STATUSES:
            abort(400)
        query = query.filter_by(status=status)
    if channel:
        if channel not in AUTO_CHANNELS:
            abort(400)
        query = query.filter_by(channel=channel)
    page = query.options(joinedload(Job.content), joinedload(Job.organization)).order_by(
        Job.requested_at.desc(), Job.id.desc()).paginate(page=max(1, min(1000000, request.args.get('page', 1, type=int))),
                                                       per_page=30, error_out=False)
    return render_template('marketing/publications.html', page=page, status=status, channel=channel)


@publication_bp.get('/accounts')
def accounts():
    if not can_manage_accounts():
        abort(403)
    page = scoped(Account).options(joinedload(Account.organization)).order_by(Account.active.desc(), Account.name).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=30, error_out=False)
    return render_template('marketing/publish_accounts.html', page=page)


@publication_bp.route('/accounts/new', methods=['GET', 'POST'])
def account_create():
    if not can_manage_accounts():
        abort(403)
    org, choices = form_org()
    if request.method == 'POST':
        channel = request.form.get('channel', '')
        try:
            target, encrypted = encrypt_token(channel, text_field('target', 100, True), text_field('token', 1024, True))
        except ValueError as exc:
            abort(400, description=str(exc))
        account = Account(organization_id=org.id, name=text_field('name', 200, True), channel=channel, target=target,
                          encrypted_token=encrypted, created_by=get_current_user().id,
                          created_at=utcnow(), updated_at=utcnow())
        db.session.add(account)
        save()
        return redirect(url_for('publication.accounts'))
    return render_template('marketing/publish_account_form.html', org=org, organizations=choices, account=None)


@publication_bp.route('/accounts/<int:account_id>/edit', methods=['GET', 'POST'])
def account_edit(account_id):
    if not can_manage_accounts():
        abort(403)
    query = scoped(Account).filter_by(id=account_id)
    account = (query.with_for_update() if request.method == 'POST' else query).first_or_404()
    if request.method == 'POST':
        require_version(account)
        if account_locked(account.id):
            abort(409, description='Сначала завершите проверку публикации, которая уже отправляется.')
        token = text_field('token', 1024)
        if token:
            try:
                _, encrypted = encrypt_token(account.channel, account.target, token)
            except ValueError as exc:
                abort(400, description=str(exc))
            account.encrypted_token = encrypted
        account.name = text_field('name', 200, True)
        account.active = request.form.get('active') == '1'
        account.version += 1
        account.updated_at = utcnow()
        save()
        return redirect(url_for('publication.accounts'))
    return render_template('marketing/publish_account_form.html', org=account.organization, account=account)


@publication_bp.route('/content/<int:content_id>/queue', methods=['GET', 'POST'])
def queue(content_id):
    if not can_publish():
        abort(403)
    query = scoped(Content).filter_by(id=content_id)
    row = (query.with_for_update() if request.method == 'POST' else query).first_or_404()
    if row.status not in ('approved', 'planned') or active_job(row.id):
        abort(409, description='Материал должен быть согласован и не иметь активной отправки.')
    if has_assets(row.id) or not text_ready(row.channel, row.body, row.format, row.asset_url):
        abort(400, description='Автопубликация пока поддерживает только текст поста Telegram или MAX без макета/вложений.')
    if request.method == 'POST':
        require_version(row)
        if not key_ready() or not worker_enabled():
            abort(409, description='Автопубликация не включена администратором.')
        if request.form.get('confirmed') != '1':
            abort(400, description='Подтвердите отправку в указанный канал.')
        account = scoped(Account).filter_by(id=id_value(request.form.get('account_id', '')), organization_id=row.organization_id,
                                       channel=row.channel, active=True).with_for_update().first_or_404()
        mode = request.form.get('mode', '')
        now = utcnow()
        if mode == 'now':
            schedule = now
        elif mode == 'schedule':
            planned = plan_field()
            if not planned:
                abort(400)
            schedule = planned.replace(tzinfo=MOSCOW).astimezone(UTC).replace(tzinfo=None)
            if schedule < now or schedule > now + timedelta(days=366):
                abort(400, description='Дата отправки должна быть в будущем, не дальше года.')
        else:
            abort(400)
        row.planned_at = schedule.replace(tzinfo=UTC).astimezone(MOSCOW).replace(tzinfo=None)
        row.status = 'planned'
        row.version += 1
        row.updated_at = now
        actor = get_current_user()
        job = Job(organization_id=row.organization_id, content_id=row.id, publisher_id=account.id,
                  content_version=row.version, publisher_version=account.version, body=row.body,
                  channel=account.channel, target=account.target, publisher_name=account.name,
                  request_key=request_key(), requested_by=actor.id, requested_name=actor.display_name[:200],
                  requested_at=now, scheduled_at=schedule)
        db.session.add(job)
        event(row, 'auto_queued', f'{account.name} · {row.planned_at:%d.%m.%Y %H:%M} МСК')
        save()
        flash('Добавлено в очередь. Фактический результат появится после работы планировщика.', 'success')
        return redirect(url_for('publication.index'))
    choices = scoped(Account).filter_by(organization_id=row.organization_id, channel=row.channel, active=True).order_by(Account.name).all()
    return render_template('marketing/publish_queue.html', row=row, choices=choices, request_key=str(uuid4()))


@publication_bp.post('/<int:job_id>/action')
def job_action(job_id):
    if not can_publish():
        abort(403)
    candidate = scoped(Job).filter_by(id=job_id).first_or_404()
    row, job = lock_pair(candidate.content_id, candidate.id)
    if not row or not job:
        abort(404)
    require_version(job)
    action = request.form.get('action')
    if action == 'cancel':
        if job.status != 'queued':
            abort(409)
        mark_job(job, 'cancelled')
        row.version += 1
        row.updated_at = utcnow()
        event(row, 'auto_cancelled', 'Задание отменено до отправки.')
    elif action in ('confirm_sent', 'confirm_absent'):
        stale = job.status == 'processing' and job.started_at and job.started_at < utcnow() - STALE
        if not stale and job.status != 'unknown':
            abort(409)
        if request.form.get('verified') != '1':
            abort(400, description='Подтвердите, что проверили фактическое размещение в канале.')
        note = text_field('note', 2000, True)
        job.resolution = note
        if action == 'confirm_sent':
            if row.status != 'planned' or row.version != job.content_version:
                abort(409)
            mark_job(job, 'succeeded', 'manual_verification')
            row.status = 'published'
            row.published_at = utcnow()
            row.publication_url = web_link('publication_url')
            event(row, 'auto_verified', note)
        else:
            mark_job(job, 'failed', 'verified_absent')
            event(row, 'auto_verified_absent', note)
        row.updated_at = utcnow()
        row.version += 1
    else:
        abort(400)
    save()
    return redirect(url_for('publication.index'))
