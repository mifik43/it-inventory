"""Provider password encryption is part of the same atomic form save."""
import importlib

import pytest
from sqlalchemy.exc import SQLAlchemyError

from models import Provider, db
from test_providers_scope import provider_client, provider_scope_app  # noqa: F401
from templates.password_manager.crypto import decrypt_password, encrypt_password

routes = importlib.import_module('templates.providers.providers')
FORM = {'name': '<draft provider>', 'service_type': 'Телефония', 'object_location': 'Draft office',
        'city': 'Казань', 'organization_id': '1', 'status': 'Приостановлен', 'price': '0',
        'contract_date': '2026-03-01', 'notes': 'Draft <notes>', 'lk_login': 'synthetic-login',
        'lk_password': 'SYNTHETIC-NEW-PASSWORD'}


@pytest.mark.parametrize('path', ['/add_provider', '/edit_provider/1'])
@pytest.mark.parametrize('failure', ['encryption', 'database'])
def test_provider_form_save_failure_is_atomic_and_private(provider_scope_app, monkeypatch, caplog, path, failure):  # noqa: F811
    monkeypatch.setenv('PASSWORD_VAULT_KEY', 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=')
    with provider_scope_app.app_context():
        original = db.session.get(Provider, 1)
        original.lk_password_encrypted = encrypt_password('SYNTHETIC-OLD-PASSWORD')
        db.session.commit()
    client = provider_client(provider_scope_app, 1)
    def fail(*args, **kwargs):
        raise SQLAlchemyError('SYNTHETIC-ERROR-DETAILS')
    with monkeypatch.context() as patch:
        if failure == 'encryption':
            patch.setattr(routes, 'encrypt_password', fail)
        else:
            patch.setattr(routes.db.session, 'commit', fail)
        response = client.post(path, data=FORM)
    assert response.status_code == 503
    assert 'SYNTHETIC-ERROR-DETAILS' not in response.text + caplog.text
    assert 'SYNTHETIC-NEW-PASSWORD' not in response.text + caplog.text
    assert 'SYNTHETIC-OLD-PASSWORD' not in response.text
    assert '&lt;draft provider&gt;' in response.text
    assert 'Draft &lt;notes&gt;' in response.text
    assert 'value="0"' in response.text
    with provider_scope_app.app_context():
        assert Provider.query.count() == 3
        assert db.session.get(Provider, 1).name == 'Провайдер Ахмаровой'
        assert decrypt_password(db.session.get(Provider, 1).lk_password_encrypted) == 'SYNTHETIC-OLD-PASSWORD'
        assert db.session.get(Provider, 2).name == 'Провайдер Бирюковой'
    assert client.post(path, data=FORM).status_code == 302
    with provider_scope_app.app_context():
        saved = Provider.query.filter_by(name=FORM['name']).one()
        assert saved.organization_id == 1 and saved.price == 0
        assert decrypt_password(saved.lk_password_encrypted) == FORM['lk_password']
