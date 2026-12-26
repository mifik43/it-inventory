from pathlib import Path

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import WtwareConfig, WtwareConfigRevision, Organization
from templates.base.database_helper import db
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P, Role
from templates.auth.users import User
from models import UserRole
from templates.auth.session_security import credential_stamp
from templates.wtware.wtware import bluprint_wtware_routes
from templates.base.requirements import get_current_user_permissions
from templates.wtware.profile_service import render_profile, save_revision


@pytest.fixture
def profile_app():
    app = Flask('wtware-profile-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(bluprint_wtware_routes)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        db.session.add(Organization(id=1, name='Synthetic office'))
        db.session.flush()
        role = Role(None, 'WTwareManager', permissions={P.wtware_read, P.wtware_manage})
        save_role(role, db=db.session)
        user = User(id=1, username='manager', password_hash='unused', is_active=True, organization_id=1)
        db.session.add(user)
        db.session.flush()
        db.session.add(UserRole(user_id=user.id, role_id=role.id))
        db.session.commit()
        yield app
        db.session.remove()
        db.drop_all()


def profile_client(app, user_id=1):
    client = app.test_client()
    with app.app_context():
        user = db.session.get(User, user_id)
        stamp = credential_stamp(user)
    with client.session_transaction() as session:
        session['user_id'] = user_id
        session['credential_stamp'] = stamp
        from auth_fixture import fixture_login
        fixture_login(client, session)
    return client


@pytest.fixture(autouse=True)
def wtware_test_permissions(monkeypatch):
    from flask import session
    def permissions():
        user_id = session.get('user_id')
        if user_id == 1:
            return [P.wtware_read, P.wtware_manage]
        if user_id == 2:
            return [P.wtware_read]
        return []
    monkeypatch.setattr('templates.base.requirements.get_current_user_permissions', permissions)


def config(**kwargs):
    values = dict(name='Terminal 1', platform='linux', connection_protocol='rdp',
                  server_ip='rdp.example.test', server_port=3389,
                  screen_width=1920, screen_height=1080, organization_id=1)
    values.update(kwargs)
    return WtwareConfig(**values)


def test_linux_profile_protocol_and_default_ports():
    assert 'protocol=rdp' in render_profile(config())
    assert 'port=3389' in render_profile(config(server_port=None))
    assert 'port=5900' in render_profile(config(connection_protocol='vnc', server_port=None))
    assert 'port=22' in render_profile(config(connection_protocol='ssh', server_port=None))
    assert 'password=' not in render_profile(config())


def test_wtware_profile_emits_connection_block():
    text = render_profile(config(platform='wtware', connection_protocol='rdp'))
    assert 'connection\r\n' in text
    assert 'server=rdp.example.test:3389' in text
    assert 'displayname=Terminal 1' in text
    assert 'protocol=' not in text


def test_validation_rejects_injection_and_invalid_platform_protocol():
    with pytest.raises(ValueError):
        render_profile(config(server_ip='host\nmalicious=value'))
    with pytest.raises(ValueError):
        render_profile(config(platform='wtware', connection_protocol='ssh'))
    with pytest.raises(ValueError):
        render_profile(config(connection_protocol='telnet'))
    with pytest.raises(ValueError):
        render_profile(config(platform='linux', connection_protocol='ssh', server_ip='bad host'))


def test_revisions_are_immutable_and_downloaded(profile_app):
    with profile_app.app_context():
        item = config()
        db.session.add(item)
        db.session.flush()
        first = save_revision(item, actor_id=None)
        item.server_ip = 'new.example.test'
        second = save_revision(item, actor_id=None)
        db.session.commit()
        assert first.revision == 1 and second.revision == 2
        assert first.content != second.content
        assert len(first.sha256) == 64
        assert WtwareConfigRevision.query.filter_by(config_id=item.id).count() == 2


def test_routes_create_revision_download_and_protect_access(profile_app):
    with profile_app.app_context():
        user = User(id=2, username='reader', password_hash='unused', is_active=True, organization_id=1)
        role = Role(None, 'WTwareReader', permissions={P.wtware_read})
        save_role(role, db=db.session)
        db.session.add(user)
        db.session.flush()
        db.session.add(UserRole(user_id=user.id, role_id=role.id))
        db.session.commit()

    manager = profile_client(profile_app)
    created = manager.post('/add_wtware', data={
        'name': 'Pi Terminal', 'platform': 'linux', 'connection_protocol': 'rdp',
        'server_ip': 'rdp.example.test', 'server_port': '3389',
    })
    assert created.status_code == 302
    with profile_app.app_context():
        item = WtwareConfig.query.filter_by(name='Pi Terminal').one()
        profile_id = item.id
        assert WtwareConfigRevision.query.filter_by(config_id=profile_id).count() == 1

    reader = profile_client(profile_app, 2)
    page = reader.get(f'/wtware_revisions/{profile_id}')
    assert page.status_code == 200 and 'SHA-256' in page.text
    downloaded = reader.get(f'/download_wtware_config/{profile_id}?revision=1')
    assert downloaded.status_code == 200 and b'protocol=rdp' in downloaded.data
    assert manager.get('/add_wtware').status_code == 200
    assert manager.get('/wtware').status_code == 200

    anonymous = profile_app.test_client()
    assert anonymous.get('/wtware').status_code == 403