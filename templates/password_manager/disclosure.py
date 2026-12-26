from flask import abort, jsonify, request
from models import db, PasswordEntry, VaultReadEvent
from templates.base.requirements import get_current_user
from .access import visible_entries
from .crypto import decrypt_password


def issue_secret(entry_id, *, with_login=False):
    if request.headers.get('X-Vault-Action') != 'reveal':
        abort(403)
    user = get_current_user()
    entry = visible_entries(user).filter(PasswordEntry.id == entry_id).first_or_404()
    try:
        payload = {'password': decrypt_password(entry.password_encrypted)}
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    if with_login:
        payload.update(success=True, login=entry.username or '')
    db.session.add(VaultReadEvent(user_id=user.id, entry_id=entry.id))
    db.session.commit()  # Do not release a secret if recording the event failed.
    response = jsonify(payload)
    response.cache_control.no_store = True
    return response
