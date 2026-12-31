"""Authenticated, bounded one-way feedback to a server-configured developer."""
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.message import EmailMessage
import hashlib
import hmac
import re
import smtplib
import ssl
import time

from flask import Blueprint, abort, current_app, flash, make_response, redirect, render_template, request, session, url_for
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from models import LoginWindow, db
from templates.base.requirements import get_current_user, login_required

developer_feedback_bp = Blueprint('developer_feedback', __name__, url_prefix='/developer-feedback')
MAX_SUBJECT = 120
MAX_MESSAGE = 3000
_MAILBOX = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\Z", re.ASCII)


@dataclass(frozen=True)
class MailSettings:
    recipient: str
    sender: str
    host: str
    port: int
    mode: str
    username: str
    password: str = field(repr=False)


def mailbox(raw):
    text = str(raw or '').strip()
    if len(text) > 254 or not _MAILBOX.fullmatch(text):
        raise ValueError('Invalid mailbox')
    parsed = Address(addr_spec=text)
    if parsed.addr_spec != text or not parsed.username or not parsed.domain:
        raise ValueError('Invalid mailbox')
    return parsed.addr_spec


def mail_settings():
    """Incomplete/invalid settings fail closed without contacting the network."""
    config = current_app.config
    try:
        recipient = mailbox(config.get('DEVELOPER_FEEDBACK_TO'))
        sender = mailbox(config.get('DEVELOPER_FEEDBACK_FROM'))
        host = str(config.get('DEVELOPER_FEEDBACK_SMTP_HOST') or '').strip()
        mode = str(config.get('DEVELOPER_FEEDBACK_SMTP_MODE') or 'ssl').strip().lower()
        port = int(config.get('DEVELOPER_FEEDBACK_SMTP_PORT') or (465 if mode == 'ssl' else 587))
        username = str(config.get('DEVELOPER_FEEDBACK_SMTP_USER') or '')
        password = str(config.get('DEVELOPER_FEEDBACK_SMTP_PASSWORD') or '')
        if (not host or len(host) > 253 or not re.fullmatch(r'[A-Za-z0-9._:-]+', host)
                or mode not in ('ssl', 'starttls') or not 1 <= port <= 65535
                or bool(username) != bool(password)):
            return None
        return MailSettings(recipient, sender, host, port, mode, username, password)
    except (TypeError, ValueError):
        return None


def reserve_feedback_attempt(user_id):
    """Atomic across web workers; reuse the expiring quota table without retaining message data."""
    now = int(time.time())
    quotas = (
        ('account-minute', user_id, 60, 1),
        ('account-hour', user_id, 3600, 5),
        ('installation-hour', 'all', 3600, 30),
    )
    dialect = db.engine.dialect.name
    if dialect not in ('postgresql', 'sqlite'):
        raise RuntimeError('Unsupported feedback throttle database')
    insert = pg_insert if dialect == 'postgresql' else sqlite_insert
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode()
    LoginWindow.query.filter(LoginWindow.expires <= now).delete(synchronize_session=False)
    for kind, value, window, limit in quotas:
        expires = now - now % window + window
        bucket = hmac.new(key, f'developer-feedback:{kind}:{value}:{expires}'.encode(), hashlib.sha256).hexdigest()
        stmt = insert(LoginWindow).values(bucket=bucket, expires=expires, attempts=1)
        result = db.session.execute(stmt.on_conflict_do_update(
            index_elements=['bucket'], set_={'attempts': LoginWindow.attempts + 1},
            where=LoginWindow.attempts < limit))
        if not result.rowcount:
            db.session.rollback()
            return max(1, expires - now)
    db.session.commit()
    return 0


def send_feedback(settings, subject, text):
    """Return only after the configured SMTP server accepts the single recipient."""
    mail = EmailMessage()
    mail['From'] = settings.sender
    mail['To'] = settings.recipient
    mail['Subject'] = '[IT Inventory] ' + subject
    mail.set_content(text)
    context = ssl.create_default_context()
    client = None
    try:
        if settings.mode == 'ssl':
            client = smtplib.SMTP_SSL(settings.host, settings.port, timeout=8, context=context)
        else:
            client = smtplib.SMTP(settings.host, settings.port, timeout=8)
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        if settings.username:
            client.login(settings.username, settings.password)
        refused = client.send_message(mail, from_addr=settings.sender, to_addrs=[settings.recipient])
        if refused:
            raise smtplib.SMTPException('Recipient not accepted')
    finally:
        if client is not None:
            # DATA acceptance, not subsequent QUIT acknowledgement, is the result.
            try:
                client.quit()
            except (OSError, smtplib.SMTPException):
                try:
                    client.close()
                except OSError:
                    pass


@developer_feedback_bp.after_request
def no_store(response):
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def form_response(settings, *, subject='', message='', error=None, status=200, retry=None):
    response = make_response(render_template(
        'developer_feedback/index.html', configured=settings is not None, subject=subject, message=message,
        max_subject=MAX_SUBJECT, max_message=MAX_MESSAGE, error=error), status)
    if retry is not None:
        response.headers['Retry-After'] = str(retry)
    return response


def valid_text(value, *, multiline=False):
    return not any((ord(char) < 32 or 127 <= ord(char) <= 159) and
                   not (multiline and char in '\n\t') for char in value)


@developer_feedback_bp.route('/', methods=['GET', 'POST'])
@login_required
def index():
    settings = mail_settings()
    if request.method == 'GET':
        return form_response(settings)
    if request.mimetype != 'application/x-www-form-urlencoded':
        abort(415)
    expected = session.get('browser_csrf_token', '')
    supplied = request.form.get('csrf_token', '')
    if not expected or not supplied or not supplied.isascii() or not hmac.compare_digest(expected, supplied):
        abort(403)
    fields = {'csrf_token', 'subject', 'message'}
    if set(request.form) != fields or any(len(request.form.getlist(key)) != 1 for key in fields):
        abort(400)
    subject = request.form['subject'].strip()
    message = request.form['message'].replace('\r\n', '\n').replace('\r', '\n').strip()
    if (not subject or len(subject) > MAX_SUBJECT or not valid_text(subject)
            or not message or len(message) > MAX_MESSAGE or not valid_text(message, multiline=True)):
        return form_response(settings, subject=subject, message=message, status=400,
                             error=f'Введите тему (до {MAX_SUBJECT} знаков) и сообщение (до {MAX_MESSAGE} знаков) без управляющих символов.')
    if settings is None:
        return form_response(settings, subject=subject, message=message, status=503,
                             error='Почтовый канал пока не настроен. Сообщение не отправлено.')
    try:
        retry = reserve_feedback_attempt(get_current_user().id)
    except (SQLAlchemyError, RuntimeError):
        db.session.rollback()
        return form_response(settings, subject=subject, message=message, status=503,
                             error='Пока не удалось подготовить отправку. Сообщение не отправлено.')
    if retry:
        return form_response(settings, subject=subject, message=message, status=429, retry=retry,
                             error='Лимит отправки достигнут. Повторите позднее (не ранее чем через ' + str(max(1, (retry + 59) // 60)) + ' мин.).')
    try:
        send_feedback(settings, subject, message)
    except (OSError, smtplib.SMTPException, UnicodeError):
        current_app.logger.warning('Developer feedback SMTP acceptance not confirmed')
        return form_response(settings, subject=subject, message=message, status=502,
                             error='Не удалось подтвердить приём сообщения почтовым сервером. Повторите позднее; автоматической повторной отправки нет.')
    flash('Почтовый сервер принял сообщение разработчику. Доставка в почтовый ящик зависит от почтовой службы.', 'success')
    return redirect(url_for('developer_feedback.index'), code=303)
