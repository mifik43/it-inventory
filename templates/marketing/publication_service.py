"""Transactional publication queue. Never repeats an ambiguous network write."""
from datetime import UTC, datetime, timedelta

from models import MarketingContent as Content
from models import MarketingContentEvent as Event
from models import MarketingPublication as Job
from models import MarketingPublisher as Account
from models import Organization, User, db
from templates.base.module_registry import is_module_enabled
from templates.roles.database_roles import read_roles_for_user
from templates.roles.permissions import Permissions as P
from templates.roles.permissions import Role

from .media_storage import has_assets
from .publish_adapters import (
    Delivery,
    decrypt_token,
    deliver,
    key_ready,
    safe_url,
    text_ready,
    worker_enabled,
)

BLOCKING = ('queued', 'processing', 'unknown', 'succeeded')
IN_FLIGHT = ('queued', 'processing', 'unknown')
WINDOW = timedelta(minutes=15)
STALE = timedelta(minutes=10)
STATUSES = {
    'queued': 'В очереди', 'processing': 'Отправляется', 'succeeded': 'Опубликовано',
    'failed': 'Не отправлено', 'unknown': 'Нужна проверка', 'cancelled': 'Отменено',
}


def utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


def active_job(content_id):
    return Job.query.filter(Job.content_id == content_id, Job.status.in_(BLOCKING)).first()


def content_locked(content_id):
    return Job.query.filter(Job.content_id == content_id, Job.status.in_(IN_FLIGHT)).first() is not None


def account_locked(account_id):
    return Job.query.filter(Job.publisher_id == account_id, Job.status.in_(('processing', 'unknown'))).first() is not None


def authorized_sender(job):
    user = db.session.get(User, job.requested_by) if job.requested_by else None
    if not user or not user.is_active:
        return False
    rights = Role.get_effective_permissions(read_roles_for_user(user.id, db=db.session))
    if P.social_publish not in rights:
        return False
    if P.organizations_manage_all in rights or user.organization_id == job.organization_id:
        return True
    if P.organizations_manage_children in rights and user.organization_id:
        current = db.session.get(Organization, job.organization_id)
        seen = set()
        while current and current.id not in seen:
            if current.id == user.organization_id:
                return True
            seen.add(current.id)
            current = current.parent
    return False


def log(row, job, action, note):
    db.session.add(Event(content_id=row.id, actor_id=job.requested_by,
                         actor_name=job.requested_name, action=action, note=note, created_at=utcnow()))


def mark_job(job, status, code=''):
    job.status = status
    job.error_code = code
    job.version += 1
    job.finished_at = utcnow()


def lock_pair(content_id, job_id):
    # This ordering is shared by HTTP actions and workers.
    row = Content.query.filter_by(id=content_id).populate_existing().with_for_update().first()
    job = Job.query.filter_by(id=job_id, content_id=content_id).populate_existing().with_for_update().first()
    return row, job


def fail_before_send(row, job, code):
    mark_job(job, 'failed', code)
    if row:
        log(row, job, 'auto_failed', f'Отправка не началась ({code}).')
    db.session.commit()


def recover_stuck():
    """Never requeue a process that may already have sent its external message."""
    threshold = utcnow() - STALE
    candidates = db.session.query(Job.content_id, Job.id).filter(
        Job.status == 'processing', Job.started_at < threshold).limit(20).all()
    for cid, jid in candidates:
        row, job = lock_pair(cid, jid)
        if job and job.status == 'processing' and job.started_at and job.started_at < threshold:
            mark_job(job, 'unknown', 'worker_interrupted')
            if row:
                log(row, job, 'auto_unknown', 'Процесс прерван. Проверьте канал вручную, не отправляйте повторно.')
        db.session.commit()
    return len(candidates)


def claim():
    now = utcnow()
    pair = db.session.query(Job.content_id, Job.id).filter(
        Job.status == 'queued', Job.scheduled_at <= now).order_by(Job.scheduled_at, Job.id).first()
    if not pair:
        db.session.rollback()
        return None
    row, job = lock_pair(*pair)
    if not job or job.status != 'queued' or job.scheduled_at > now:
        db.session.rollback()
        return None
    account = Account.query.filter_by(id=job.publisher_id, organization_id=job.organization_id).with_for_update().first()
    if not account or account.mode != 'auto' or not account.active or account.version != job.publisher_version:
        fail_before_send(row, job, 'account_changed')
        return False
    if now - job.scheduled_at > WINDOW:
        fail_before_send(row, job, 'missed_window')
        return False
    if not authorized_sender(job):
        fail_before_send(row, job, 'permission_revoked')
        return False
    if (not row or row.organization_id != job.organization_id or row.status != 'planned'
            or row.version != job.content_version or row.channel != job.channel or row.body != job.body
            or account.channel != job.channel or account.target != job.target
            or has_assets(row.id) or not text_ready(row.channel, row.body, row.format, row.asset_url)):
        fail_before_send(row, job, 'content_changed')
        return False
    try:
        token = decrypt_token(account)
    except ValueError:
        fail_before_send(row, job, 'invalid_token_key')
        return False
    # The row locks protect the source/version checks on PostgreSQL. An explicit
    # compare-and-set also prevents a second claim on databases without row locks.
    version = job.version + 1
    claimed = Job.query.filter_by(id=job.id, status='queued', version=job.version).update(
        {'status': 'processing', 'started_at': now, 'version': version}, synchronize_session=False)
    if claimed != 1:
        db.session.rollback()
        return None
    # Copy only what will be needed by the transport; don't hold DB locks over network calls.
    payload = (row.id, job.id, version, job.channel, job.target, token, job.body)
    db.session.commit()
    return payload


def finish(cid, jid, claimed_version, result):
    row, job = lock_pair(cid, jid)
    if not job or job.status != 'processing' or job.version != claimed_version:
        db.session.rollback()
        return
    if not isinstance(result, Delivery) or result.status not in ('succeeded', 'failed', 'unknown'):
        result = Delivery('unknown', 'unexpected_result')
    if result.status == 'succeeded' and (not row or row.status != 'planned' or row.version != job.content_version):
        result = Delivery('unknown', 'content_changed_after_dispatch', result.provider_id)
    if result.status == 'succeeded':
        job.provider_id = result.provider_id[:250]
        mark_job(job, 'succeeded')
        row.status = 'published'
        row.published_at = utcnow()
        row.publication_url = safe_url(result.url, {'max.ru', 'www.max.ru', 't.me', 'discord.com', 'x.com', 'vk.com'})
        row.updated_at = utcnow()
        row.version += 1
        log(row, job, 'auto_published', f'Подтверждена отправка в канал {job.publisher_name}. ID: {job.provider_id}')
    else:
        job.provider_id = result.provider_id[:250]
        mark_job(job, result.status, result.code[:100])
        if row:
            note = f'{result.code}. ' + ('Проверьте фактическое размещение.' if result.status == 'unknown' else 'Сообщение не отправлено.')
            log(row, job, 'auto_unknown' if result.status == 'unknown' else 'auto_failed', note)
    db.session.commit()


def run_one(send=deliver):
    """Return whether a queued item was handled; enabled explicitly, not on web startup."""
    if (send is deliver and db.engine.dialect.name != 'postgresql') or not worker_enabled() or not key_ready() or not is_module_enabled('social'):
        db.session.rollback()
        return False
    recover_stuck()
    payload = claim()
    if payload is None:
        return False
    if payload is False:
        return True
    cid, jid, version, channel, target, token, body = payload
    db.session.remove()
    try:
        result = send(channel, target, token, body)
    except Exception:  # noqa: BLE001 - token-bearing transport errors must be contained
        # Never log an exception from requests: a URL may contain a bot token.
        result = Delivery('unknown', 'transport_exception')
    finish(cid, jid, version, result)
    return True
