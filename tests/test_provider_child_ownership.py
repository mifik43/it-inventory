"""Editing a child organization's provider must not move its scoped links."""
from datetime import datetime

import pytest
from sqlalchemy.exc import SQLAlchemyError
from test_providers_scope import provider_client, provider_scope_app  # noqa: F401

from models import Organization, Provider, ProviderOutage, ProviderOutageAutomation, db
from templates.cmdb.models import CmdbItem


@pytest.fixture
def child_provider(provider_scope_app):  # noqa: F811
    with provider_scope_app.app_context():
        db.session.get(Organization, 2).parent_id = 1
        db.session.add_all([
            CmdbItem(organization_id=2, kind='provider', provider_id=2),
            ProviderOutage(provider_id=2, organization_id=2, provider_name='Fixture outage',
                           started_at=datetime(2026, 1, 1), opened_by=2, request_key='child-provider-test'),
            ProviderOutageAutomation(provider_id=2, organization_id=2, actor_id=2),
        ])
        db.session.commit()
    return provider_scope_app


def edit_data(**extra):
    return {'name': 'Провайдер Бирюковой', 'service_type': 'Интернет', 'object_location': 'Офис Б',
            'city': 'Москва', 'ip_range': '192.0.2.15', **extra}


def request_as(client, method, path, **kwargs):
    # The shared SQLite fixture yields inside an app context. Keep request-local
    # cached actor and permissions separate when testing several identities.
    with client.application.app_context():
        return getattr(client, method)(path, **kwargs)


def assert_child_owner(app, ip):
    with app.app_context():
        assert db.session.get(Provider, 2).organization_id == 2
        assert db.session.get(Provider, 2).ip_range == ip
        assert CmdbItem.query.filter_by(organization_id=2, provider_id=2).count() == 1
        assert ProviderOutage.query.filter_by(organization_id=2, provider_id=2).count() == 1
        assert db.session.get(ProviderOutageAutomation, 2).organization_id == 2


@pytest.mark.parametrize('organization_field', [{}, {'organization_id': ''}])
def test_ordinary_child_edit_preserves_owner_and_link_visibility(child_provider, organization_field):
    parent = provider_client(child_provider, 1)
    child = provider_client(child_provider, 2)
    page = request_as(parent, "get", '/edit_provider/2')
    assert page.status_code == 200
    assert request_as(parent, "post", '/edit_provider/2', data=edit_data(**organization_field)).status_code == 302
    # The original bug removes the provider from the child owner's list and
    # makes all existing organization-bound links stale.
    assert_child_owner(child_provider, '192.0.2.15')
    assert 'value="ИП Бирюкова" readonly' in page.text
    assert 'name="organization_id"' not in page.text
    assert request_as(child, "get", '/edit_provider/2').status_code == 200
    assert 'Провайдер Бирюковой' in request_as(child, "get", '/providers').text
    assert 'Провайдер Ахмаровой' not in request_as(child, "get", '/providers').text


def test_child_edit_failed_validation_or_storage_preserves_owner(child_provider, monkeypatch):
    parent = provider_client(child_provider, 1)
    rejected = request_as(parent, "post", '/edit_provider/2', data=edit_data(name='', organization_id=''))
    assert rejected.status_code == 200
    assert 'value="ИП Бирюкова" readonly' in rejected.text
    with monkeypatch.context() as patch:
        def fail():
            raise SQLAlchemyError('synthetic failure')
        patch.setattr(db.session, 'commit', fail)
        failed = request_as(parent, "post", '/edit_provider/2', data=edit_data())
    assert failed.status_code == 503
    assert 'value="ИП Бирюкова" readonly' in failed.text
    assert 'value="192.0.2.15"' in failed.text
    assert_child_owner(child_provider, None)
    assert request_as(parent, "post", '/edit_provider/2', data=edit_data()).status_code == 302
    assert_child_owner(child_provider, '192.0.2.15')


def test_child_edit_scope_and_existing_explicit_assignment(child_provider):
    parent = provider_client(child_provider, 1)
    child = provider_client(child_provider, 2)
    outsider = provider_client(child_provider, 3)
    assert request_as(child, "post", '/edit_provider/1', data=edit_data()).status_code == 404
    assert request_as(outsider, "post", '/edit_provider/2', data=edit_data()).status_code == 403
    assert request_as(parent, "post", '/edit_provider/2', data=edit_data(organization_id='10')).status_code == 200
    assert_child_owner(child_provider, None)
    assert request_as(parent, "post", '/edit_provider/2', data=edit_data(organization_id='2')).status_code == 302
    assert_child_owner(child_provider, '192.0.2.15')
    # Global admin may explicitly assign or remove ownership as before.
    admin = provider_client(child_provider, 4)
    assert request_as(admin, "post", '/edit_provider/3', data=edit_data(name='Assigned', organization_id='2')).status_code == 302
    with child_provider.app_context():
        assert db.session.get(Provider, 3).organization_id == 2
    assert request_as(admin, "post", '/edit_provider/3', data=edit_data(name='Unassigned', organization_id='')).status_code == 302
    with child_provider.app_context():
        assert db.session.get(Provider, 3).organization_id is None
