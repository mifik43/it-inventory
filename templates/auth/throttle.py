"""Atomic fixed-window quotas shared by all web workers (PostgreSQL/SQLite)."""
import hashlib
import hmac
import time
from flask import current_app, request
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from models import LoginWindow, db

WINDOW = 300


def reserve_attempt(username, *, purpose="password"):
    """Return Retry-After seconds or zero. Count POSTs before expensive hashing."""
    now = int(time.time())
    expires = now - now % WINDOW + WINDOW
    insert = pg_insert if db.engine.dialect.name == 'postgresql' else sqlite_insert
    key = current_app.secret_key.encode()
    # Never trust a client-supplied forwarding header.
    buckets = [('ip', request.remote_addr or 'unknown', 60), ('account', username.casefold(), 10)]
    LoginWindow.query.filter(LoginWindow.expires <= now).delete(synchronize_session=False)
    for kind, value, limit in buckets:
        bucket = f'{expires}:{kind}:{value}' if purpose == 'password' else f'{expires}:{purpose}:{kind}:{value}'
        digest = hmac.new(key, bucket.encode(), hashlib.sha256).hexdigest()
        stmt = insert(LoginWindow).values(bucket=digest, expires=expires, attempts=1)
        result = db.session.execute(stmt.on_conflict_do_update(index_elements=['bucket'],
            set_={'attempts': LoginWindow.attempts + 1}, where=LoginWindow.attempts < limit))
        if not result.rowcount:
            db.session.commit()
            from templates.activity.security_signals import record_signal
            record_signal('auth_throttled')
            return expires - now
    db.session.commit()
    return 0
