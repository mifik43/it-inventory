"""Preserve CMDB graph on primary-module deletes without exposing hidden edges."""
from sqlalchemy import inspect, select

from models import db

from .models import SOURCE_COLUMNS, CmdbItem


def source_in_use(kind, identifiers, connection=None):
    if kind not in SOURCE_COLUMNS:
        raise ValueError('Unknown CMDB source kind')
    ids = list(identifiers)
    if not ids:
        return False
    conn = connection if connection is not None else db.session.connection()
    if not inspect(conn).has_table(CmdbItem.__tablename__):
        return False
    table = CmdbItem.__table__
    return conn.execute(select(table.c.id).where(table.c[SOURCE_COLUMNS[kind]].in_(ids)).limit(1)).first() is not None
