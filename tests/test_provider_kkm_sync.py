"""Organization reconciliation uses synthetic registry only, with no network calls."""
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from flask import g
from werkzeug.datastructures import MultiDict

from models import (
    SITE_LINKS,
    AuditEvent,
    ModuleSettings,
    Organization,
    Permission,
    Provider,
    Role,
    Site,
    db,
)
from templates.activity.audit import audit_bp
from templates.kkm.kkm_config import edit_objects, registry_location_metadata
from templates.providers.organization_match import Matcher
from tests.test_providers_scope import provider_client, provider_scope_app  # noqa: F401

URL = '/providers/organization-sync'


def kkm(oid, city, name, entity, address=''):
    return {'id': oid, 'city': city, 'name': name, 'legal_entity': entity,
            'address': address, 'host': '192.0.2.1', 'port': 50578,
            'user': 'synthetic-user', 'password': 'synthetic-kkm-password'}


def add_registry():
    with edit_objects() as objects:
        objects.extend([
            kkm('one', 'Москва', 'Офис А', 'ИП «Ахмарова»', 'улица 1'),
            kkm('two', 'г. Москва', 'Офис Б', 'ИП Бирюкова', 'улица 2'),
            kkm('three', 'Москва', 'Склад', 'ИП Бирюкова', 'улица 3'),
            kkm('four', 'Казань', 'Торговый центр', 'ИП Бирюкова', 'улица 4'),
            kkm('five', 'Тула', 'Магазин', 'Неизвестное лицо'),
        ])


class Choices(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.tokens = {}
        self.checked = set()
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'input' and values.get('name') == 'selection':
            number = int(values['aria-label'].rsplit(' ', 1)[-1])
            self.tokens[number] = values['value']
            if 'checked' in values:
                self.checked.add(number)


@pytest.fixture
def sync_app(provider_scope_app, monkeypatch):  # noqa: F811 - imported pytest fixture
    app = provider_scope_app
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    @app.before_request
    def clear_fixture_cache():
        g.pop('_cached_user', None)
        g.pop('_cached_permissions', None)
        g.pop('audit_actor', None)
    app.register_blueprint(audit_bp)
    with app.app_context():
        role = Role.query.filter_by(name='SuperAdmin').one()
        permission = Permission.query.filter_by(name='kkm_read').first()
        if permission is None:
            permission = Permission(name='kkm_read')
            db.session.add(permission)
        role.permissions.append(permission)
        db.session.add_all([
            Provider(id=4, name='Провайдер Казани', service_type='Интернет', city='г.Казань',
                     object_location='Неизвестная площадка', organization_id=1, contract_number='keep-me'),
            Provider(id=5, name='Неоднозначный', service_type='Интернет', city='Москва',
                     object_location='Неизвестная площадка', organization_id=1),
            Provider(id=6, name='Неверный адрес', service_type='Интернет', city='Москва',
                     object_location='Офис А', address='улица 2', organization_id=1),
            Provider(id=7, name='Нет организации ККМ', service_type='Интернет', city='Тула',
                     object_location='Магазин', organization_id=1),
        ])
        db.session.commit()
        add_registry()
    return app


def test_preview_and_selected_apply(sync_app):
    for user in (1, 2, 3):
        client = provider_client(sync_app, user)
        assert client.get(URL).status_code == 403
        assert client.post(URL, data={'confirmed': 'yes'}).status_code == 403
    client = provider_client(sync_app, 4)
    assert 'Сверить организации по ККМ' in client.get('/providers').text
    result = client.get(URL)
    assert result.status_code == 200 and result.cache_control.no_store
    assert 'synthetic-kkm-password' not in result.text and '192.0.2.1' not in result.text
    assert 'несколько организаций' in result.text
    assert 'указывают на разные записи' in result.text
    choices = Choices(result.text)
    assert set(choices.tokens) == {3, 4}
    assert choices.checked == {3}
    with sync_app.app_context():
        assert db.session.get(Provider, 3).organization_id is None
        assert db.session.get(Provider, 4).organization_id == 1
    assert client.post(URL, data={'selection': choices.tokens[3]}).status_code == 400
    result = client.post(URL, data=MultiDict([('confirmed', 'yes'), ('selection', choices.tokens[3]),
                                            ('selection', choices.tokens[4])]))
    assert result.status_code == 302
    with sync_app.app_context():
        assert db.session.get(Provider, 3).organization_id == 2
        updated = db.session.get(Provider, 4)
        assert updated.organization_id == 2 and updated.contract_number == 'keep-me'
        assert db.session.get(Provider, 5).organization_id == 1
        assert AuditEvent.query.filter_by(resource='providers', action='update', organization_id=2).count() == 2
        metadata = registry_location_metadata(db.session)
        assert all(set(r) <= {'id', 'city', 'name', 'address', 'legal_entity'} for r in metadata)
    assert client.post(URL, data={'confirmed': 'yes', 'selection': choices.tokens[3]}).status_code == 409


def test_reject_stale_tampered_and_disabled(sync_app):
    client = provider_client(sync_app, 4)
    choices = Choices(client.get(URL).text)
    assert client.post(URL, data={'confirmed': 'yes', 'selection': choices.tokens[3] + 'x'}).status_code == 409
    with sync_app.app_context(), edit_objects() as objects:
        objects[2]['legal_entity'] = 'ИП Ахмарова'
    result = client.post(URL, data=MultiDict([('confirmed', 'yes'), ('selection', choices.tokens[3]),
                                            ('selection', choices.tokens[4])]))
    assert result.status_code == 409
    with sync_app.app_context():
        assert db.session.get(Provider, 3).organization_id is None
        assert db.session.get(Provider, 4).organization_id == 1
        db.session.add(ModuleSettings(module_key='kkm', display_name='ККМ', is_enabled=False))
        db.session.commit()
    assert client.get(URL).status_code == 403
    assert client.post(URL, data={'confirmed': 'yes', 'selection': choices.tokens[4]}).status_code == 403


def test_site_link_conflict_is_never_reassigned(sync_app):
    client = provider_client(sync_app, 4)
    choices = Choices(client.get(URL).text)
    with sync_app.app_context():
        site = Site(name='Связанный объект', organization_id=1)
        db.session.add(site)
        db.session.flush()
        db.session.execute(SITE_LINKS['providers'].insert().values(site_id=site.id, resource_id=3))
        db.session.commit()
    page = client.get(URL)
    assert 'связан с площадкой другой организации' in page.text
    assert 3 not in Choices(page.text).tokens
    assert client.post(URL, data={'confirmed': 'yes', 'selection': choices.tokens[3]}).status_code == 409
    with sync_app.app_context():
        assert db.session.get(Provider, 3).organization_id is None


def test_no_registry_and_no_kkm_permission(provider_scope_app, monkeypatch):  # noqa: F811 - imported pytest fixture
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    client = provider_client(provider_scope_app, 4)
    assert client.get(URL).status_code == 403
    assert 'Сверить организации по ККМ' not in client.get('/providers').text
    with provider_scope_app.app_context():
        role = Role.query.filter_by(name='SuperAdmin').one()
        role.permissions.append(Permission(name='kkm_read'))
        db.session.commit()
    g.pop('_cached_permissions', None)
    page = client.get(URL)
    assert page.status_code == 200 and 'Сначала восстановите' in page.text
    assert not Choices(page.text).tokens


def test_match_legal_names_and_city_are_conservative():
    orgs = [SimpleNamespace(id=1, name='Ромашка', full_name='ООО «Ромашка»', type='ООО'),
            SimpleNamespace(id=2, name='ИП Ромашка', full_name=None, type='ИП')]
    provider = SimpleNamespace(id=1, organization_id=None, city='город Тула', site='Объект',
                               object_location='Объект', address='', legal_entity_site='')
    assert Matcher([kkm('x','г.Тула','Объект','Общество с ограниченной ответственностью Ромашка')], orgs).suggest(provider).org_id == 1
    assert Matcher([kkm('x','г.Тула','Объект','Ромашка')], orgs).suggest(provider).org_id is None
    assert Matcher([kkm('x','г.Тула','Объект','ИП Ромашка')], orgs).suggest(provider).org_id == 2
    provider.city = 'Тамбов'
    assert Matcher([kkm('x','Тула','Объект','ИП Ромашка')], orgs).suggest(provider).org_id is None


def test_postgresql_full_app(logged_in_admin, monkeypatch):
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    from app import app
    with app.app_context():
        org = Organization(name='ООО Тестовая касса', type='ООО')
        db.session.add(org)
        db.session.flush()
        provider = Provider(name='Тестовый провайдер', service_type='Интернет', city='Тула', object_location='Тестовый объект')
        db.session.add(provider)
        db.session.commit()
        oid, pid = org.id, provider.id
        with edit_objects() as objects:
            objects.append(kkm('test', 'Тула', 'Тестовый объект', 'ООО Тестовая касса'))
    page = logged_in_admin.get(URL)
    assert page.status_code == 200
    token = Choices(page.text).tokens[pid]
    assert logged_in_admin.post(URL, data={'confirmed': 'yes', 'selection': token},
                                headers={'Origin': 'https://untrusted.invalid'}).status_code == 403
    assert logged_in_admin.post(URL, data={'confirmed': 'yes', 'selection': token}).status_code == 302
    with app.app_context():
        assert db.session.get(Provider, pid).organization_id == oid
