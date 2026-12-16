from pathlib import Path
import os

os.environ.setdefault('KKM_POLLER_ENABLED', 'false')

import pytest
import pandas as pd
from flask import Flask, g
from jinja2 import ChoiceLoader, DictLoader

from models import Organization, Provider, User, UserRole, db
from templates.auth.session_security import credential_stamp
from templates.base.database_helper import db as database
from templates.dashboard.scope import organization_dashboard_query
from templates.kkm.kkm_routes import bluprint_kkm
from templates.kkm.kkm_routes import require_global_kkm_access
from templates.providers.providers import bluprint_provider_routes
from templates.organizations.organizations import bluprint_organizations_routes
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P, Role


@pytest.fixture
def provider_scope_app():
    app = Flask('provider-scope-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='provider-test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(bluprint_provider_routes)
    app.register_blueprint(bluprint_organizations_routes)
    app.register_blueprint(bluprint_kkm)
    app.add_url_rule('/', endpoint='index', view_func=lambda: '')
    app.add_url_rule('/export/<data_type>', endpoint='export_data', view_func=lambda data_type: '')
    app.add_url_rule('/import/<data_type>', endpoint='import_data', view_func=lambda data_type: '')
    database.init_app(app)
    with app.app_context():
        database.create_all()
        organization_a = Organization(id=1, name='ИП Ахмарова')
        organization_b = Organization(id=2, name='ИП Бирюкова')
        root_org = Organization(id=10, name='Головная организация')
        database.session.add_all([root_org, organization_a, organization_b])
        role = Role(None, 'Provider managers', permissions={P.providers_read, P.providers_manage})
        organization_role = Role(None, 'Organization managers', permissions={
            P.organizations_read, P.organizations_manage, P.organizations_manage_children,
        })
        super_role = Role(None, 'SuperAdmin', permissions={P.providers_read, P.providers_manage,
                                                            P.organizations_manage_all})
        save_role(role, db=database.session, commit=False)
        save_role(organization_role, db=database.session, commit=False)
        save_role(super_role, db=database.session, commit=False)
        users = [
            User(id=1, username='akhmarova', password_hash='unused', organization_id=1),
            User(id=2, username='biryukova', password_hash='unused', organization_id=2),
            User(id=3, username='unassigned', password_hash='unused', organization_id=None),
            User(id=4, username='superadmin', password_hash='unused', organization_id=None),
        ]
        database.session.add_all(users)
        database.session.flush()
        database.session.add_all([
            UserRole(user_id=1, role_id=role.id),
            UserRole(user_id=1, role_id=organization_role.id),
            UserRole(user_id=2, role_id=role.id),
            UserRole(user_id=3, role_id=role.id),
            UserRole(user_id=4, role_id=super_role.id),
        ])
        database.session.get(Organization, 1).parent_id = 10
        database.session.get(Organization, 2).parent_id = 10
        database.session.add_all([
            Provider(id=1, name='Провайдер Ахмаровой', service_type='Интернет',
                     object_location='Офис А', city='Москва', organization_id=1),
            Provider(id=2, name='Провайдер Бирюковой', service_type='Интернет',
                     object_location='Офис Б', city='Москва', organization_id=2),
            Provider(id=3, name='Без организации', service_type='Интернет',
                     object_location='Склад', city='Москва', organization_id=None),
        ])
        database.session.commit()
        yield app
        database.session.remove()
        database.drop_all()


def provider_client(app, user_id):
    client = app.test_client()
    with app.app_context():
        user = database.session.get(User, user_id)
        stamp = credential_stamp(user)
    with client.session_transaction() as session:
        session['user_id'] = user_id
        session['credential_stamp'] = stamp
        session['current_org_id'] = {1: 1, 2: 2, 3: None}.get(user_id, 'all')
    return client


@pytest.mark.parametrize(('user_id', 'visible', 'hidden'), [
    (1, 'Провайдер Ахмаровой', 'Провайдер Бирюковой'),
    (2, 'Провайдер Бирюковой', 'Провайдер Ахмаровой'),
])
def test_provider_list_and_search_are_organization_scoped(provider_scope_app, user_id, visible, hidden):
    client = provider_client(provider_scope_app, user_id)
    for path in ('/providers', '/provider_search?q=Провайдер'):
        response = client.get(path)
        assert response.status_code == 200
        assert visible in response.text
        assert hidden not in response.text
        assert 'Без организации' not in response.text


def test_organization_list_is_scoped_to_user_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    response = client.get('/organizations')
    assert response.status_code == 200
    assert 'ИП Ахмарова' in response.text
    assert 'ИП Бирюкова' not in response.text
    assert client.get('/edit_organization/2').status_code == 404
    assert client.get('/delete_organization/2').status_code == 404
    assert client.get('/hierarchy').status_code == 200
    assert client.get('/users').status_code == 200
    assert client.get('/reports/activity').status_code == 200


def test_organization_management_honors_child_scope(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    with provider_scope_app.app_context():
        database.session.get(Organization, 2).parent_id = 1
        role = Role(None, 'Organization child manager', permissions={
            P.organizations_read, P.organizations_manage, P.organizations_manage_children,
        })
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=1, role_id=role.id))
        database.session.commit()
    assert client.get('/edit_organization/2').status_code == 200
    assert client.get('/delete_organization/2').status_code == 302
    with provider_scope_app.app_context():
        assert database.session.get(Organization, 2) is None
    users_response = client.get('/users')
    report_response = client.get('/reports/activity')
    assert users_response.status_code == 200 and 'ИП Бирюкова' not in users_response.text
    assert report_response.status_code == 200 and 'ИП Бирюкова' not in report_response.text


def test_organization_dashboard_query_excludes_foreign_and_unassigned_records(provider_scope_app):
    with provider_scope_app.app_context():
        assert {provider.id for provider in organization_dashboard_query(Provider, 1).all()} == {1}
        assert organization_dashboard_query(Provider, 999).count() == 0
        assert organization_dashboard_query(Provider, None).count() == 0


def test_kkm_permission_alone_does_not_grant_cross_organization_access(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    with provider_scope_app.app_context():
        role = Role(None, 'KKM only', permissions={P.kkm_read})
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=1, role_id=role.id))
        database.session.commit()
    with client.session_transaction() as session:
        session['user_id'] = 1
        with provider_scope_app.app_context():
            user = database.session.get(User, 1)
            session['credential_stamp'] = credential_stamp(user)
    with provider_scope_app.test_request_context('/kkm/'):
        from flask import g
        from werkzeug.exceptions import Forbidden
        user = database.session.get(User, 1)
        g._cached_user = user
        g._cached_permissions = [P.providers_read, P.providers_manage, P.kkm_read]
        with pytest.raises(Forbidden):
            require_global_kkm_access()


def test_unassigned_user_sees_no_providers_and_superadmin_sees_all(provider_scope_app):
    from templates.providers.providers import _visible_providers_query
    unassigned = provider_client(provider_scope_app, 3).get('/providers')
    assert unassigned.status_code == 200
    assert 'Провайдер Ахмаровой' not in unassigned.text
    assert 'Провайдер Бирюковой' not in unassigned.text
    assert 'Без организации' not in unassigned.text

    with provider_scope_app.app_context():
        from templates.providers.providers import is_provider_superadmin, _visible_providers_query
        admin = database.session.get(User, 4)
        assert is_provider_superadmin(admin)
        with provider_scope_app.test_request_context('/providers'):
            from flask import g
            g._cached_user = admin
            g._cached_permissions = [P.providers_read]
            query = _visible_providers_query()
            predicate = str(query.statement.compile(compile_kwargs={'literal_binds': True}))
            assert 'WHERE' not in predicate
            assert {item.id for item in query.all()} == {1, 2, 3}
    # Query-level assertion verifies all organizations and unassigned rows.


def test_manage_all_permission_without_admin_role_does_not_expose_all_providers(provider_scope_app):
    with provider_scope_app.app_context():
        role = Role(None, 'Org-wide provider manager', permissions={
            P.providers_read, P.providers_manage, P.organizations_manage_all,
        })
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=1, role_id=role.id))
        database.session.commit()
    response = provider_client(provider_scope_app, 1).get('/providers')
    assert 'Провайдер Ахмаровой' in response.text
    assert 'Провайдер Бирюковой' not in response.text
    assert 'Без организации' not in response.text


def test_child_organizations_are_visible_only_with_children_permission(provider_scope_app):
    from templates.providers.providers import _visible_providers_query
    with provider_scope_app.app_context():
        database.session.get(User, 1).organization_id = 1
        database.session.get(Organization, 1).parent_id = 10
        database.session.get(Organization, 2).parent_id = 1
        database.session.query(UserRole).filter_by(user_id=1, role_id=1).delete()
        database.session.commit()
    client = provider_client(provider_scope_app, 1)
    assert 'Провайдер Бирюковой' not in client.get('/providers').text
    with provider_scope_app.app_context():
        manager = Role(None, 'Child org manager', permissions={
            P.organizations_manage_children,
        })
        save_role(manager, db=database.session)
        database.session.add(UserRole(user_id=1, role_id=manager.id))
        database.session.commit()
        user = database.session.get(User, 1)
        with provider_scope_app.test_request_context('/providers'):
            from flask import g
            g._cached_user = user
            g._cached_permissions = [P.providers_read, P.providers_manage]
            assert {item.id for item in _visible_providers_query().all()} == {1, 2}



def test_other_organization_and_unassigned_provider_ids_are_hidden(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    for provider_id in (2, 3):
        assert client.get(f'/edit_provider/{provider_id}').status_code == 404
        assert client.get(f'/delete_provider/{provider_id}').status_code == 404


def test_provider_create_and_edit_cannot_change_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    form = {
        'name': 'Новый провайдер', 'service_type': 'Интернет',
        'object_location': 'Офис', 'city': 'Москва', 'organization_id': '2',
    }
    response = client.post('/add_provider', data=form)
    assert response.status_code == 200
    with provider_scope_app.app_context():
        assert Provider.query.filter_by(name='Новый провайдер').count() == 0

    response = client.post('/add_provider', data={**form, 'organization_id': '1'})
    assert response.status_code == 302
    with provider_scope_app.app_context():
        created = Provider.query.filter_by(name='Новый провайдер').one()
        assert created.organization_id == 1

    response = client.post('/edit_provider/1', data={
        **form, 'name': 'Изменённый провайдер', 'organization_id': '1',
    })
    assert response.status_code == 302
    with provider_scope_app.app_context():
        changed = database.session.get(Provider, 1)
        assert changed.organization_id == 1


def test_provider_without_organization_cannot_be_assigned_by_non_superadmin(provider_scope_app):
    # Unassigned users cannot manage provider records at all.
    assert provider_client(provider_scope_app, 3).get('/add_provider').status_code == 403


def test_non_superadmin_create_without_org_field_uses_own_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    response = client.post('/add_provider', data={
        'name': 'Без привязки', 'service_type': 'Интернет',
        'object_location': 'Офис', 'city': 'Москва', 'organization_id': '',
    })
    assert response.status_code == 302
    with provider_scope_app.app_context():
        provider = Provider.query.filter_by(name='Без привязки').one()
        assert provider.organization_id == 1


def test_non_superadmin_cannot_remove_provider_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    with provider_scope_app.app_context():
        provider = database.session.get(Provider, 1)
        form = {
            'name': provider.name, 'service_type': provider.service_type,
            'object_location': provider.object_location, 'city': provider.city,
            'organization_id': '',
        }
    response = client.post('/edit_provider/1', data=form)
    assert response.status_code == 302
    with provider_scope_app.app_context():
        assert database.session.get(Provider, 1).organization_id == 1


def test_provider_excel_export_is_scoped_and_superadmin_can_export_unassigned(provider_scope_app):
    from excel_utils import scoped_export_query
    from flask import g, session
    with provider_scope_app.app_context():
        admin = database.session.get(User, 4)
        with provider_scope_app.test_request_context('/export/providers.providers'):
            user = database.session.get(User, 1)
            session['user_id'] = user.id
            session['credential_stamp'] = credential_stamp(user)
            session['current_org_id'] = 1
            g._cached_user = user
            g._cached_permissions = [P.providers_read]
            _, query = scoped_export_query('providers.providers')
            assert {item.id for item in query.all()} == {1}

            session['user_id'] = admin.id
            session['credential_stamp'] = credential_stamp(admin)
            session['current_org_id'] = 'all'
            g._cached_user = admin
            g._cached_permissions = [P.providers_read, P.providers_manage, P.organizations_manage_all]
            _, query = scoped_export_query('providers.providers')
            assert {item.id for item in query.all()} == {1, 2, 3}


def test_provider_excel_import_rejects_foreign_and_unassigned_rows(provider_scope_app):
    from io import BytesIO
    from excel_utils import import_from_excel

    with provider_scope_app.app_context(), provider_scope_app.test_request_context('/import/providers.providers'):
        user = database.session.get(User, 1)
        from flask import g, session
        g._cached_user = user
        g._cached_permissions = [P.providers_manage]
        session['user_id'] = user.id
        session['credential_stamp'] = credential_stamp(user)
        session['current_org_id'] = 1
        foreign = BytesIO()
        pd.DataFrame([{
            'name': 'विदेशный', 'service_type': 'Интернет',
            'object_location': 'Офис', 'city': 'Москва', 'organization_id': 2,
        }]).to_excel(foreign, index=False)
        foreign.seek(0)
        success, _ = import_from_excel(foreign, 'providers.providers')
        assert not success

        session['current_org_id'] = None
        unassigned = BytesIO()
        pd.DataFrame([{
            'name': 'Без организации импорт', 'service_type': 'Интернет',
            'object_location': 'Офис', 'city': 'Москва', 'organization_id': None,
        }]).to_excel(unassigned, index=False)
        unassigned.seek(0)
        success, message = import_from_excel(unassigned, 'providers.providers')
        assert not success
        assert 'супер-администратору' in message
        assert Provider.query.filter_by(name='विदेशный').count() == 0
        assert Provider.query.filter_by(name='Без организации импорт').count() == 0


def test_provider_excel_import_assigns_blank_org_to_current_org(provider_scope_app):
    from io import BytesIO
    from excel_utils import import_from_excel
    from flask import g, session

    with provider_scope_app.app_context(), provider_scope_app.test_request_context('/import/providers.providers'):
        user = database.session.get(User, 1)
        g._cached_user = user
        g._cached_permissions = [P.providers_manage]
        session['user_id'] = user.id
        session['credential_stamp'] = credential_stamp(user)
        session['current_org_id'] = 1
        file = BytesIO()
        pd.DataFrame([{
            'name': 'Провайдер из Excel', 'service_type': 'Интернет',
            'object_location': 'Офис', 'city': 'Москва', 'organization_id': None,
        }]).to_excel(file, index=False)
        file.seek(0)
        success, _ = import_from_excel(file, 'providers.providers')
        assert success
        assert Provider.query.filter_by(name='Провайдер из Excel').one().organization_id == 1