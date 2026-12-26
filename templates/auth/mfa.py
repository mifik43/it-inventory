"""RFC 6238 TOTP and hashed, one-time recovery codes.

No secret, OTP, recovery value or password leaves the private response/DB
transaction. The signed browser cookie holds only a random challenge token.
"""
import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
from datetime import timedelta

from flask import abort, session

from models import AuditEvent, MfaChallenge, MfaCredential, MfaRecoveryCode, User, db
from templates.auth.login_sessions import now, session_valid, token_hash
from templates.auth.session_security import credential_stamp
from templates.password_manager.crypto import decrypt_password, encrypt_password

CHALLENGE_TTL = timedelta(minutes=5)
ENROLL_TTL = timedelta(minutes=10)
MAX_CHALLENGE_ATTEMPTS = 5
RECOVERY_COUNT = 10
SECRET_RE = re.compile(r'[A-Z2-7]{32}')


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode('ascii')


def encrypt_secret(user_id, secret):
    # Bind ciphertext to the account and purpose to detect swapped database rows.
    return encrypt_password(f'totp:{user_id}:{secret}')


def decrypt_secret(user_id, ciphertext):
    plain = decrypt_password(ciphertext or '')
    prefix = f'totp:{user_id}:'
    if not plain.startswith(prefix) or not SECRET_RE.fullmatch(plain[len(prefix):]):
        raise ValueError('Некорректная запись MFA.')
    return plain[len(prefix):]


def code_for(secret, counter):
    key = base64.b32decode(secret, casefold=False)
    digest = hmac.new(key, struct.pack('>Q', counter), hashlib.sha1).digest()
    offset = digest[-1] & 15
    value = struct.unpack('>I', digest[offset:offset+4])[0] & 0x7fffffff
    return f'{value % 1000000:06d}'


def matching_counter(secret, supplied, last=-1, at=None):
    if not isinstance(supplied, str) or not re.fullmatch(r'[0-9]{6}', supplied):
        return None
    counter = int(time.time() if at is None else at) // 30
    # ±1 period for clock drift, with a persistent anti-replay counter.
    return next((candidate for candidate in (counter, counter-1, counter+1)
                 if candidate > last and candidate >= 0
                 and hmac.compare_digest(code_for(secret, candidate), supplied)), None)


def digest_recovery(user_id, value):
    if not isinstance(value, str) or len(value) > 48:
        return None
    normalized = value.replace('-', '').upper()
    if not re.fullmatch(r'[0-9A-F]{32}', normalized):
        return None
    # Codes contain 128 bits of CSPRNG entropy; a SHA-256 digest is sufficient.
    return hashlib.sha256(f'mfa-recovery-v1:{user_id}:{normalized}'.encode('ascii')).hexdigest()


def replace_recovery_codes(user_id):
    MfaRecoveryCode.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    values = []
    for _ in range(RECOVERY_COUNT):
        raw = secrets.token_hex(16).upper()
        value = '-'.join(raw[i:i+8] for i in range(0, 32, 8))
        values.append(value)
        db.session.add(MfaRecoveryCode(user_id=user_id, digest=digest_recovery(user_id, value)))
    return values


def credential_for(user_id):
    return db.session.get(MfaCredential, user_id, populate_existing=True)


def consume_factor(user_id, supplied):
    """Call under the account lock; updates/deletes are also atomic on SQLite."""
    credential = credential_for(user_id)
    if not credential:
        return False
    supplied = supplied.strip() if isinstance(supplied, str) else ''
    digest = digest_recovery(user_id, supplied)
    if digest:
        return MfaRecoveryCode.query.filter_by(user_id=user_id, digest=digest).delete(
            synchronize_session=False) == 1
    try:
        secret = decrypt_secret(user_id, credential.secret_encrypted)
    except ValueError:
        # Never fall back to password-only if the encryption key is unavailable.
        return False
    counter = matching_counter(secret, supplied, credential.last_counter)
    if counter is None:
        return False
    return MfaCredential.query.filter(MfaCredential.user_id == user_id,
                                  MfaCredential.last_counter < counter).update(
        {MfaCredential.last_counter: counter}, synchronize_session=False) == 1


def lock_user(user_id):
    # A user row lock serializes issuance, enrollment, recovery and revocation.
    # SQLite obtains a write lock via a no-op update.
    if db.engine.dialect.name == 'sqlite':
        User.query.filter_by(id=user_id).update({User.id: User.id}, synchronize_session=False)
    return User.query.filter_by(id=user_id).populate_existing().with_for_update().first()


def lock_current(user):
    locked = lock_user(user.id)
    if (not locked or not locked.is_active
            or not hmac.compare_digest(session.get('credential_stamp', ''), credential_stamp(locked))
            or not session_valid(locked.id, session.get('login_nonce'))):
        abort(401)
    return locked


def create_challenge(user, purpose, encrypted=None):
    MfaChallenge.query.filter(MfaChallenge.expires_at <= now()).delete(synchronize_session=False)
    raw = secrets.token_urlsafe(32)
    row = MfaChallenge(token_hash=token_hash(raw), user_id=user.id, purpose=purpose,
                       credential_stamp=credential_stamp(user),
                       expires_at=now() + (ENROLL_TTL if purpose == 'enroll' else CHALLENGE_TTL),
                       attempts=0, secret_encrypted=encrypted)
    db.session.add(row)
    return raw


def challenge_for(raw, purpose, user_id=None, *, locked=False):
    digest = token_hash(raw)
    if not digest:
        return None
    query = MfaChallenge.query.filter_by(token_hash=digest, purpose=purpose).filter(
        MfaChallenge.expires_at > now(), MfaChallenge.attempts < MAX_CHALLENGE_ATTEMPTS)
    if user_id is not None:
        query = query.filter_by(user_id=user_id)
    if locked:
        query = query.populate_existing().with_for_update()
    return query.first()


def valid_challenge(row, user):
    return bool(row and user and user.is_active
                and hmac.compare_digest(row.credential_stamp, credential_stamp(user)))


def fail_challenge(row):
    row.attempts += 1
    if row.attempts >= MAX_CHALLENGE_ATTEMPTS:
        db.session.delete(row)
    db.session.commit()


def discard_browser_challenges():
    for key in ('mfa_login', 'mfa_enroll'):
        digest = token_hash(session.get(key))
        if digest:
            MfaChallenge.query.filter_by(token_hash=digest).delete(synchronize_session=False)


def clear_challenges(user_id):
    MfaChallenge.query.filter_by(user_id=user_id).delete(synchronize_session=False)


def event(user, action):
    db.session.add(AuditEvent(organization_id=user.organization_id, actor_id=user.id,
                             actor=user.username, resource='accounts', record_id=user.id, action=action))
