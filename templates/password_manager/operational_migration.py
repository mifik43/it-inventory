"""Transactional migration of old operational secret columns.

Run with the existing vault key and a verified backup before starting workers.
All legacy values are treated literally, including strings beginning with v2:.
"""
from sqlalchemy import inspect, text

from templates.base.database_helper import db
from .crypto import decrypt_password, encrypt_password

FIELDS = {
    'guest_wifi': ('password',),
    'software_cubes': ('license_key',),
    'social_platforms': ('api_key', 'api_secret', 'access_token', 'token_secret'),
    'bruteforce_results': ('password',),
    'tt_employees': ('pin_code',),
}


class MigrationConflict(RuntimeError):
    """A rollback wrote a different plaintext secret over an encrypted record."""


def migrate_operational_secrets():
    """Atomic on PostgreSQL; idempotent on a migrated or freshly-created schema."""
    try:
        with db.engine.begin() as conn:
            if conn.dialect.name == 'postgresql':
                # Across workers, concurrent startup migrations are serialized.
                conn.execute(text('SELECT pg_advisory_xact_lock(17840581)'))
            for table, fields in FIELDS.items():
                names = {column['name'] for column in inspect(conn).get_columns(table)}
                for field in fields:
                    target = field + '_encrypted'
                    if target not in names:
                        conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {target} TEXT'))
                    if field not in names:
                        # Keep a nullable compatibility column for an image-only
                        # rollback, even if a prior installation omitted it.
                        conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {field} TEXT'))
                        continue
                    # Bounded batches avoid loading the complete legacy registry.
                    last = -9223372036854775808
                    while True:
                        rows = conn.execute(text(f'SELECT id, {field}, {target} FROM {table} WHERE id > :last AND {field} IS NOT NULL ORDER BY id LIMIT 250'), {'last': last}).all()
                        if not rows:
                            break
                        for row_id, raw, token in rows:
                            if raw not in (None, ''):
                                if token not in (None, ''):
                                    if decrypt_password(token) != raw:
                                        raise MigrationConflict(f'Конфликт секретов: {table}, запись {row_id}. Требуется ручное согласование; данные сохранены.')
                                else:
                                    conn.execute(text(f'UPDATE {table} SET {target}=:token WHERE id=:id'), {'id':row_id, 'token':encrypt_password(raw)})
                            last = row_id
                    # Keep rollback schema compatible; plaintext is never
                    # copied back. Clear only after every row was converted or
                    # an equal existing encrypted value was verified.
                    conn.execute(text(f'UPDATE {table} SET {field}=NULL WHERE {field} IS NOT NULL'))
    except MigrationConflict:
        raise
    except Exception:
        # Never chain a driver error: SQLAlchemy exceptions may contain values.
        raise RuntimeError('Миграция секретов не завершена. Проверьте прежний ключ хранилища и резервную копию.') from None
