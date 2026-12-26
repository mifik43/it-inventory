"""One-time upgrade and real authorization for chat and system settings."""
from pathlib import Path

from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from auth_fixture import fixture_login
from models import ModuleSettings, Organization, Permission, Role, SystemSettings, User, UserRole, db
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.roles.database_roles import create_roles_tables, CHAT_ACCESS_SEED
from templates.admin.settings_routes import bluprint_admin_settings
from templates.admin.module_routes import bluprint_admin_modules


def app_fixture():
    app = Flask('operational-role-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test-only', SQLALCHEMY_DATABASE_URI='sqlite://')
    db.init_app(app)
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.register_blueprint(bluprint_admin_settings)
    app.register_blueprint(bluprint_admin_modules)
    app.add_url_rule('/', 'index', lambda: 'fixture')
    app.before_request(enforce_browser_security)
    return app


def test_upgrade_preserves_staff_but_not_applicants_or_future_roleless_accounts():
    from templates.chat.chat_permissions import has_chat_access
    app = app_fixture()
    with app.app_context():
        db.create_all()
        keys = ('users_read', 'helpdesk_submit', 'chat', 'roles_manage', 'organizations_manage_all', 'settings_manage')
        permissions = {key: Permission(name=key) for key in keys}
        db.session.add_all(permissions.values())
        staff = Role(name='Old staff', permissions=[permissions['users_read']])
        applicant = Role(name='Заявитель HelpDesk', permissions=[permissions['helpdesk_submit'], permissions['chat']])
        global_admin = Role(name='Old administrator', permissions=[permissions['roles_manage'], permissions['organizations_manage_all']])
        empty = Role(name='Former empty role')
        # An empty role combined with applicant must not be used to expand access.
        db.session.add_all([staff, applicant, global_admin, empty, Organization(id=1, name='Synthetic')])
        db.session.flush()
        for uid in range(1, 7):
            db.session.add(User(id=uid, username=f'old-{uid}', password_hash='test', is_active=True, organization_id=1))
        db.session.flush()
        for uid, role in [(1, staff), (2, applicant), (3, global_admin), (4, empty), (5, applicant), (5, empty)]:
            db.session.add(UserRole(user_id=uid, role_id=role.id))
        db.session.commit()
        create_roles_tables(db.session)
        db.session.commit()
        assert {uid for uid in range(1, 7) if has_chat_access(db.session.get(User, uid))} == {1, 3, 4, 6}
        assert 'system_settings_manage' in {p.name for p in global_admin.permissions}
        assert not any(p.name == 'system_settings_manage' for p in staff.permissions)
        assert not empty.permissions
        assert SystemSettings.query.filter_by(key=CHAT_ACCESS_SEED).one()
        # Explicit revocation and newly created roleless accounts survive restarts.
        staff.permissions.remove(Permission.query.filter_by(name='chat_access').one())
        global_admin.permissions.remove(Permission.query.filter_by(name='system_settings_manage').one())
        UserRole.query.filter_by(user_id=6).delete()
        db.session.add(User(id=7, username='new-staff', password_hash='test', is_active=True, organization_id=1))
        db.session.commit()
        create_roles_tables(db.session)
        db.session.commit()
        assert not has_chat_access(db.session.get(User, 1))
        assert not has_chat_access(db.session.get(User, 6))
        assert not has_chat_access(db.session.get(User, 7))
        assert not has_chat_access(db.session.get(User, 2))
        assert 'system_settings_manage' not in {p.name for p in global_admin.permissions}


def test_system_settings_permission_is_additional_not_a_bypass():
    app = app_fixture()
    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        db.session.add(Organization(id=1, name='Synthetic'))
        role_sets = {
            1: {'roles_manage', 'organizations_manage_all'},
            2: {'roles_manage', 'organizations_manage_all', 'system_settings_manage'},
            3: {'system_settings_manage'},
        }
        for uid, keys in role_sets.items():
            role = Role(name=f'Fixture{uid}', permissions=Permission.query.filter(Permission.name.in_(keys)).all())
            db.session.add(role)
            db.session.flush()
            db.session.add(User(id=uid, username=f'fixture-{uid}', password_hash='test', is_active=True, organization_id=1))
            db.session.flush()
            db.session.add(UserRole(user_id=uid, role_id=role.id))
        db.session.add(ModuleSettings(module_key='chat', display_name='Chat', is_enabled=True))
        db.session.commit()
    clients = []
    for uid in role_sets:
        client = app.test_client()
        client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        with app.app_context(), client.session_transaction() as state:
            state.update(user_id=uid, credential_stamp=credential_stamp(db.session.get(User, uid)), browser_csrf_token='fixture')
            fixture_login(client, state)
        clients.append(client)
    for client in (clients[0], clients[2]):
        assert client.get('/admin/settings/').status_code == 403
        assert client.get('/admin/modules/').status_code == 403
        assert client.post('/admin/modules/toggle/chat', data={'csrf_token': 'fixture'}).status_code == 403
    assert clients[1].get('/admin/settings/').status_code == 200
    assert clients[1].get('/admin/modules/').status_code == 200
    assert clients[1].post('/admin/modules/toggle/chat', data={'csrf_token': 'fixture'}).status_code == 302
    with app.app_context():
        assert not ModuleSettings.query.filter_by(module_key='chat').one().is_enabled
