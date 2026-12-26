"""Explicit audited disclosure, after the caller has checked its resource ACL."""
from flask import abort, jsonify, request
from models import AuditEvent, db
from templates.base.requirements import get_current_user


def reveal_operational_secret(resource, field, kind):
    if request.headers.get('X-Vault-Action') != 'reveal':
        abort(403)
    user = get_current_user()
    try:
        value = getattr(resource, field)
    except ValueError:
        abort(503, description='Не удалось открыть секрет. Проверьте ключ хранилища.')
    if value is None:
        abort(404)
    db.session.add(AuditEvent(organization_id=resource.organization_id, actor_id=user.id,
                             actor=user.username, resource=kind, record_id=resource.id, action='reveal'))
    db.session.commit()
    response = jsonify(secret=value)
    response.headers['Cache-Control'] = 'no-store'
    return response
