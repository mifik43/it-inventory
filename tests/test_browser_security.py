import re
from io import BytesIO
from pathlib import Path

import pytest
from flask import Blueprint, Flask
from werkzeug.datastructures import FileStorage

from templates.auth.session_security import enforce_browser_security
from templates.documents.documents import document_path, save_file


def test_browser_origin():
    app = Flask('origin-test')
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN='https://inventory.example')
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/form', 'form', lambda: 'ok', methods=['POST'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    client = app.test_client()
    assert client.post('/form').status_code == 403
    assert client.post('/form', headers={'Origin': 'https://other.example'}).status_code == 403
    assert client.post('/form', headers={'Origin': app.config['PUBLIC_ORIGIN']}).status_code == 200
    assert client.post('/form', headers={'Referer': 'https://inventory.example/page'}).status_code == 200


@pytest.mark.parametrize('configured', [
    'inventory.example',
    'https://inventory.example/path',
    'https://inventory.example:invalid',
    'https://[invalid',
])
def test_browser_origin_rejects_invalid_public_origin(configured):
    app = Flask('invalid-origin-test')
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN=configured)
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/form', 'form', lambda: 'ok', methods=['POST'])
    bp.add_url_rule('/login', 'login', lambda: 'login', methods=['GET'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    client = app.test_client()
    with client.session_transaction() as browser_session:
        browser_session['browser_csrf_token'] = 'test-csrf-token'

    assert client.get('/login').status_code == 200
    assert client.post('/form').status_code == 403
    assert client.post('/form', headers={'Origin': 'null'}).status_code == 403
    assert client.post('/form', headers={'Origin': 'not-an-origin'}).status_code == 403
    assert client.post('/form', data={'csrf_token': 'test-csrf-token'}).status_code == 403


def test_browser_origin_accepts_equivalent_standard_port_and_trailing_slash():
    app = Flask('origin-normalization-test')
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN='https://192.168.23.153:8000/')
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/form', 'form', lambda: 'ok', methods=['POST'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    client = app.test_client()

    assert client.post('/form', base_url='https://192.168.23.153:8000',
                       headers={'Origin': 'https://192.168.23.153:8000'}).status_code == 200
    assert client.post('/form', headers={'Origin': 'https://192.168.23.153'}).status_code == 403
    assert client.post('/form', headers={'Origin': 'http://192.168.23.153:8000'}).status_code == 403


def test_browser_origin_null_uses_same_origin_referer():
    app = Flask('origin-null-test')
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN='https://192.168.23.153:8000')
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/form', 'form', lambda: 'ok', methods=['POST'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    client = app.test_client()

    assert client.post('/form', headers={
        'Origin': 'null', 'Referer': 'https://192.168.23.153:8000/passwords/folders',
    }).status_code == 200
    assert client.post('/form', headers={
        'Origin': 'null', 'Referer': 'https://attacker.example/passwords/folders',
    }).status_code == 403
    assert client.post('/form', headers={'Origin': 'null'}).status_code == 403


def test_missing_origin_and_referer_requires_session_csrf_token():
    app = Flask('origin-missing-csrf-test')
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN='https://inventory.example')
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/form', 'form', lambda: 'ok', methods=['POST'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    client = app.test_client()
    with client.session_transaction() as browser_session:
        browser_session['browser_csrf_token'] = 'test-csrf-token'

    assert client.post('/form', data={'csrf_token': 'test-csrf-token'}).status_code == 200
    assert client.post('/form', data={'csrf_token': 'wrong'}).status_code == 403
    assert client.post('/form', data={'csrf_token': 'ошибка'}).status_code == 403
    assert client.post('/form').status_code == 403


def test_local_login_alias_before_password():
    app = Flask('login-origin')
    canonical = 'http://127.0.0.1:8000'
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN=canonical)
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/users/login', 'login', lambda: 'login', methods=['GET', 'POST'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    client = app.test_client()
    path = '/users/login'
    alias = 'http://localhost:8000'
    response = client.get(path, base_url=alias)
    assert response.status_code == 302 and response.location == canonical + path
    assert client.get(path, base_url=canonical).status_code == 200
    assert client.get(path, base_url='http://inventory.lan:8000').status_code != 302
    assert client.post(path, base_url=alias, headers={'Origin': alias}).status_code == 403
    assert client.post(path, base_url=canonical, headers={'Origin': canonical}).status_code == 200


def test_direct_lan_form_origin():
    from unittest.mock import Mock
    app = Flask('direct-lan')
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN='http://127.0.0.1:8000', DIRECT_SERVER_NAME='inventory')
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/login', 'login', lambda: 'ok', methods=['POST'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    sock = Mock()
    sock.getsockname.return_value = ('192.168.1.10', 8000)
    def post(host, origin):
        return app.test_client().post('/login', base_url=host, headers={'Origin': origin},
                                      environ_overrides={'werkzeug.socket': sock}).status_code
    lan = 'http://192.168.1.10:8000'
    name = 'http://inventory:8000'
    assert post(lan, lan) == post(name, name) == 200
    assert post(lan, name) == post('http://other:8000', 'http://other:8000') == 403
    app.config['DIRECT_SERVER_NAME'] = None
    assert post(lan, lan) == 403


def test_private_documents(tmp_path):
    app = Flask('doc-test', instance_path=str(tmp_path / 'instance'), static_folder=str(tmp_path / 'static'))
    with app.app_context():
        item = save_file(FileStorage(BytesIO(b'example'), filename='test.txt'), 1)
        assert document_path(item['filepath']).read_bytes() == b'example'
        assert document_path(item['filepath']).is_relative_to(app.instance_path)
        assert app.test_client().get('/static/' + item['filepath']).status_code == 404
        assert document_path('uploads/documents/old.txt') == tmp_path / 'static/uploads/documents/old.txt'
        with pytest.raises(ValueError):
            document_path('documents/../private')


def test_template_styles():
    root = Path(__file__).resolve().parents[1]
    utilities = (root / 'static/css/utilities.css').read_text()
    for page in (root / 'templates').rglob('*.html'):
        text = page.read_text()
        assert not re.search(r'''<style\b|\sstyle\s*=\s*["']''', text, re.I), page
        for path in re.findall(r"filename='(css/[^']+)'", text):
            assert (root / 'static' / path).is_file(), path
        for name in re.findall(r'data-ui="([^"{]+)"', text):
            assert f'[data-ui="{name}"]' in utilities, name


def test_account_body_limit_applied_before_form_parsing():
    app = Flask('account-request-cap')
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN='https://inventory.example', MAX_CONTENT_LENGTH=64 * 1024 * 1024)
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/login', 'login', lambda: 'ok', methods=['POST'])
    bp.add_url_rule('/profile/avatar', 'upload_profile_avatar', lambda: 'avatar', methods=['POST'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    client = app.test_client()
    origin = {'Origin': 'https://inventory.example'}
    assert client.post('/login', data={'password': 'x' * 32768}, headers=origin).status_code == 413
    assert client.post('/login', data={'password': 'synthetic'}, headers=origin).status_code == 200
    assert client.post('/profile/avatar', data={'avatar': (BytesIO(b'x' * 1024 * 1024), 'fixture.jpg')},
                       headers=origin).status_code == 200
    assert client.post('/profile/avatar', data={'avatar': (BytesIO(b'x' * 6 * 1024 * 1024), 'fixture.jpg')},
                       headers=origin).status_code == 413


def test_explicit_foreign_origin_is_rejected_without_parsing_form():
    class UnreadableBody(BytesIO):
        def read(self, *args, **kwargs):
            raise AssertionError('foreign request body must not be read')

        def readinto(self, *args, **kwargs):
            raise AssertionError('foreign request body must not be read')

    app = Flask('origin-early-denial')
    app.config.update(SECRET_KEY='test', PUBLIC_ORIGIN='https://inventory.example', TESTING=True)
    bp = Blueprint('users', __name__)
    bp.add_url_rule('/form', 'form', lambda: 'ok', methods=['POST'])
    app.register_blueprint(bp)
    app.before_request(enforce_browser_security)
    body = b'csrf_token=not-a-valid-token'
    response = app.test_client().post('/form', headers={'Origin': 'https://other.example'},
        content_type='application/x-www-form-urlencoded',
        environ_overrides={'wsgi.input': UnreadableBody(body), 'CONTENT_LENGTH': str(len(body))})
    assert response.status_code == 403
