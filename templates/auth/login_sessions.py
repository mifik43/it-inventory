"""Server-side revocation for signed browser cookies and Socket.IO connections."""
import hashlib
import secrets
from datetime import datetime, UTC

from flask import current_app, session
from sqlalchemy import event
from sqlalchemy.orm import Session

from models import LoginSession, MfaChallenge, User, db


def now():
    return datetime.now(UTC).replace(tzinfo=None)


def token_hash(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest() if isinstance(token, str) and len(token) == 43 and token.isascii() else None


def issue_session(user_id, target=None):
    if target is None:
        target = session
    token = secrets.token_urlsafe(32)
    LoginSession.query.filter(LoginSession.expires_at <= now()).delete(synchronize_session=False)
    db.session.add(LoginSession(token_hash=token_hash(token), user_id=user_id,
                                expires_at=now() + current_app.permanent_session_lifetime))
    target['login_nonce'] = token


def session_valid(user_id, token):
    digest = token_hash(token)
    if not digest:
        return False
    return db.session.query(LoginSession.token_hash).filter_by(token_hash=digest, user_id=user_id).filter(
        LoginSession.expires_at > now()).first() is not None


def revoke_session(target=None):
    if target is None:
        target = session
    digest = token_hash(target.get('login_nonce'))
    if digest:
        LoginSession.query.filter_by(token_hash=digest).delete(synchronize_session=False)
        from templates.chat.chat_models import ChatPushSubscription
        ChatPushSubscription.query.filter_by(session_hash=digest).delete(synchronize_session=False)
        db.session.info.setdefault('revoked_login_tokens', set()).add(digest)


def revoke_user_sessions(user_id):
    """In caller's transaction; disconnect after commit, never on rollback."""
    # Serialize registry changes with login issuance and credential rotation.
    db.session.query(User.id).filter_by(id=user_id).with_for_update().first()
    tokens = {x[0] for x in db.session.query(LoginSession.token_hash).filter_by(user_id=user_id)}
    LoginSession.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    MfaChallenge.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    db.session.info.setdefault('revoked_login_tokens', set()).update(tokens)
    from templates.chat.chat_models import ChatPushSubscription
    ChatPushSubscription.query.filter_by(user_id=user_id).delete(synchronize_session=False)


@event.listens_for(Session, 'after_commit')
def _disconnect_revoked(orm_session):
    tokens = orm_session.info.pop('revoked_login_tokens', set())
    if tokens:
        from templates.chat.chat_events import disconnect_sessions
        disconnect_sessions(tokens)


@event.listens_for(Session, 'after_rollback')
def _forget_revocation(orm_session):
    orm_session.info.pop('revoked_login_tokens', None)
