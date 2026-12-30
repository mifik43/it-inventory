"""Synthetic CMDB portal tests, never connect to a real endpoint."""
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from models import (
    SITE_LINKS,
    AuditEvent,
    Device,
    DeviceMonitor,
    IpSubnet,
    KKMRegistryObject,
    KKMRegistryState,
    ModuleSettings,
    Organization,
    Permission,
    Provider,
    ProviderOutage,
    Role,
    Site,
    db,
)
from templates.availability.service import utcnow
from templates.cmdb.graph import distances, would_cycle
from templates.cmdb.models import CmdbDependency, CmdbItem
from templates.cmdb.routes import cmdb_bp
from templates.kkm.kkm_config import _encrypted
from tests.test_migrations import migration_database as pg_migration_fixture
from tests.test_sites import app as site_app_fixture
from tests.test_sites import login

app = site_app_fixture
migration_database = pg_migration_fixture

BASE = '/cmdb/organizations/1'


@pytest.fixture
def portal(app):
    app.register_blueprint(cmdb_bp)
    with app.app_context():
        db.session.get(Device, 1).ip_address = '192.0.2.143'
        provider = db.session.get(Provider, 1)
        provider.ip_range = '203.0.113.1/32'
        provider.lk_login = 'provider-account-secret'
        db.session.add_all([
            IpSubnet(id=1, organization_id=1, name='OfficeLAN', cidr='192.0.2.0/24', gateway='192.0.2.1'),
            IpSubnet(id=2, organization_id=2, name='ForeignLAN', cidr='198.51.100.0/24'),
            DeviceMonitor(device_id=1, organization_id=1, token_hash='monitor-token-secret', timeout_minutes=5,
                          state='down', last_signal=utcnow()-timedelta(days=1)),
            ProviderOutage(provider_id=1, organization_id=1, provider_name='ISP1', started_at=utcnow(),
                           opened_by=1, request_key='00000000-0000-0000-0000-000000000001'),
            KKMRegistryState(id=1, initialized=True),
            KKMRegistryObject(object_id='register1', position=1, encrypted_data=_encrypted({'id':'register1','name':'RegisterOne','city':'City','host':'192.0.2.144','user':'kkm-login-secret','password':'kkm-password-secret'})),
            KKMRegistryObject(object_id='register2', position=2, encrypted_data=_encrypted({'id':'register2','name':'RegisterForeign','city':'City','host':'192.0.2.145','password':'foreign-secret'})),
        ])
        db.session.flush()
        db.session.execute(SITE_LINKS['kkm'].insert(), [{'site_id':1,'resource_id':'register1'}, {'site_id':2,'resource_id':'register2'}])
        db.session.commit()
    client = login(app)
    assert client.get(BASE).status_code == 200
    return client


def post(client, path, **fields):
    with client.session_transaction() as state:
        token = state.get('browser_csrf_token', '')
    return client.post(path, data=dict(csrf_token=token, **fields))


def add(client, kind, value, base=BASE):
    fields = {'name':value} if kind == 'service' else {'source_id':value}
    response = post(client, base + '/new/' + kind, **fields)
    assert response.status_code == 302, response.text
    return int(response.location.rsplit('/',1)[1])


def item(nid, base=BASE):
    return f'{base}/items/{nid}'


def edge(client, upstream, dependent, base=BASE):
    return post(client, item(upstream, base)+'/dependencies', other_id=dependent, direction='supplies')


def set_rights(app, role, *keys):
    with app.app_context():
        record = Role.query.filter_by(name=role).one()
        record.permissions = Permission.query.filter(Permission.name.in_(keys)).all()
        db.session.commit()


def test_workflow_and_impact(app, portal):
    provider = add(portal,'provider',1)
    router = add(portal,'device',1)
    network = add(portal,'network',1)
    service = add(portal,'service','Кассовый сервис')
    site = add(portal,'site',1)
    kkm = add(portal,'kkm','register1')
    for a,b in [(provider,router),(router,network),(network,service),(provider,service),(service,site),(service,kkm)]:
        assert edge(portal,a,b).status_code == 302
    # Multiple paths count once; shortest distances, correct direction.
    html = portal.get(item(provider)).text
    assert 'При отказе потенциально затронуто: 5' in html
    assert 'Уровень 1' in html and 'Уровень 2' in html
    assert 'Кассовый сервис' in html and 'RegisterOne' in html and 'Office1' in html
    assert 'Открытый простой канала' in html
    assert 'Агент: нет связи' in html
    assert 'При отказе потенциально затронуто: 0' in portal.get(item(site)).text
    assert edge(portal,site,provider).status_code == 409
    assert edge(portal,provider,provider).status_code == 409
    assert edge(portal,provider,router).status_code == 409
    assert post(portal,BASE+'/new/provider',source_id=1).status_code == 409
    assert post(portal,item(provider)+'/delete').status_code == 409
    assert post(portal,item(service)+'/rename', name='Линия оплаты').status_code == 302
    assert 'Линия оплаты' in portal.get(item(provider)).text
    with app.app_context():
        assert CmdbItem.query.count() == 6 and CmdbDependency.query.count() == 6
        eid = CmdbDependency.query.filter_by(upstream_id=service,dependent_id=site).one().id
        assert AuditEvent.query.filter_by(resource='cmdb_dependencies',action='create').count() == 6
    assert post(portal,item(provider)+f'/dependencies/{eid}/delete').status_code == 404
    assert post(portal,item(service)+f'/dependencies/{eid}/delete').status_code == 302
    assert post(portal,item(site)+'/delete').status_code == 302
    with app.app_context():
        assert db.session.get(Site,1) is not None
        assert CmdbItem.query.count() == 5
    assert portal.get(BASE+'?q=Линия').status_code == 200


def test_direct_relationships_show_current_scoped_observations(app, portal):
    provider = add(portal, 'provider', 1)
    router = add(portal, 'device', 1)
    service = add(portal, 'service', 'Checkout service')
    assert edge(portal, provider, router).status_code == 302
    assert edge(portal, router, service).status_code == 302

    def diagram(client, nid):
        html = client.get(item(nid)).text
        return html.split('aria-label="Граф прямых зависимостей"', 1)[1].split('</section>', 1)[0]

    # The provider outage is already recorded and displayed on its own card.
    # It must also appear on the router's direct supplier row, not only after
    # a second navigation. The same applies to the monitored router.
    assert 'Открытый простой канала' in portal.get(item(provider)).text
    assert 'Открытый простой канала' in diagram(portal, router)
    assert 'Агент: нет связи' in diagram(portal, service)
    assert 'Агент: нет связи' in diagram(portal, provider)

    # Scope: an otherwise authorized CMDB reader without monitoring rights
    # can see the same direct relation but not its monitored status.
    set_rights(app, 'Reader', 'cmdb_read', 'devices_read', 'providers_read', 'sites_read')
    reader = login(app, 3)
    assert 'Router1' in diagram(reader, service)
    assert 'Агент:' not in diagram(reader, service)
    assert 'Открытый простой канала' not in diagram(reader, router)
    # A provider without independent source authorization is not visible.
    set_rights(app, 'Reader', 'cmdb_read', 'devices_read', 'monitoring_read')
    reader = login(app, 3)
    assert 'Агент: нет связи' in diagram(reader, service)
    assert 'ISP1' not in diagram(reader, router)
    assert 'Открытый простой канала' not in diagram(reader, router)
    assert reader.get(item(provider)).status_code == 404

    # Stored recovery changes the direct facts on refresh, without altering
    # the graph. A resource transferred to another org becomes invisible.
    with app.app_context():
        monitor = db.session.get(DeviceMonitor, 1)
        monitor.state = 'up'
        monitor.deadline = utcnow() + timedelta(minutes=5)
        ProviderOutage.query.filter_by(provider_id=1).one().ended_at = utcnow()
        db.session.commit()
    assert 'Агент: на связи' in diagram(portal, service)
    assert 'Открытый простой канала' not in diagram(portal, router)
    with app.app_context():
        db.session.get(Device, 1).organization_id = 2
        db.session.commit()
    direct = diagram(portal, service)
    assert 'Router1' not in direct and 'Агент:' not in direct
    assert 'monitor-token-secret' not in portal.get(item(service)).text


def test_cross_org_and_live_permissions(app, portal):
    assert app.test_client().get(BASE).status_code == 403
    assert portal.post(BASE+'/new/service',data={'name':'NoToken'}).status_code == 400
    assert portal.get('/cmdb/organizations/2').status_code == 404
    for kind in ('device','provider','network','site'):
        assert post(portal,BASE+'/new/'+kind,source_id=2).status_code == 404
    assert post(portal,BASE+'/new/kkm',source_id='register2').status_code == 404
    provider = add(portal,'provider',1)
    router = add(portal,'device',1)
    svc = add(portal,'service','Billing')
    assert edge(portal,provider,router).status_code == 302
    assert edge(portal,router,svc).status_code == 302
    # All-org selection still never permits a cross-org edge.
    global_admin=login(app,org='all')
    assert global_admin.get(BASE).status_code == 200
    tid = add(global_admin,'service','ForeignService','/cmdb/organizations/2')
    assert edge(global_admin,provider,tid).status_code == 404
    assert global_admin.get(item(tid)).status_code == 404
    # Read-only user has CMDB rights, but not permission to read source types.
    set_rights(app,'Reader','cmdb_read','devices_read','monitoring_read')
    reader=login(app,3)
    html=reader.get(BASE).text
    assert 'Router1' in html and 'Billing' in html and 'ISP1' not in html and 'ForeignService' not in html
    assert reader.get(item(provider)).status_code == 404
    assert reader.get(BASE+'/new/service').status_code == 403
    assert post(reader,item(router)+'/delete').status_code == 403
    assert 'Добавить элемент' not in html
    # Manager without provider read cannot unlink the hidden edge or traverse it.
    set_rights(app,'Reader','cmdb_read','cmdb_manage','devices_read')
    assert reader.get(item(router)).status_code == 200
    with app.app_context():
        eid=CmdbDependency.query.filter_by(upstream_id=provider).one().id
    assert post(reader,item(router)+f'/dependencies/{eid}/delete').status_code == 404
    assert post(reader,BASE+'/new/provider',source_id=1).status_code == 403
    assert 'Агент:' not in reader.get(item(router)).text
    with app.app_context():
        db.session.get(Device,1).organization_id=2
        db.session.commit()
    assert reader.get(item(router)).status_code == 404
    assert 'Router1' not in portal.get(BASE).text
    assert 'При отказе потенциально затронуто: 0' in portal.get(item(provider)).text
    # Module disabled blocks all routes; no mutation.
    with app.app_context():
        db.session.add(ModuleSettings(module_key='cmdb',display_name='CMDB',is_enabled=False))
        db.session.commit()
    assert portal.get(BASE).status_code == 404


def test_dependency_picker_offers_only_visible_valid_directions(app, portal):
    from html.parser import HTMLParser

    def choices(client, nid):
        class OptionParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.choices = {}
                self.in_picker = False

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'select' and attrs.get('name') == 'other_id':
                    self.in_picker = True
                elif self.in_picker and tag == 'option' and attrs.get('value'):
                    self.choices[int(attrs['value'])] = set(attrs.get('data-directions', '').split())

            def handle_endtag(self, tag):
                if tag == 'select':
                    self.in_picker = False

        parser = OptionParser()
        response = client.get(item(nid))
        assert response.status_code == 200
        parser.feed(response.text)
        return parser.choices

    ancestor = add(portal, 'service', 'Ancestor')
    provider = add(portal, 'provider', 1)
    router = add(portal, 'device', 1)
    billing = add(portal, 'service', 'Billing')
    leaf = add(portal, 'site', 1)
    free = add(portal, 'service', 'Free')
    for a, b in [(ancestor, provider), (provider, router), (router, billing), (billing, leaf)]:
        assert edge(portal, a, b).status_code == 302

    # Direct neighbours cannot be linked again or in reverse; a redundant
    # transitive shortcut is still valid, and an isolated element can go either way.
    assert choices(portal, router) == {
        ancestor: {'supplied_by'}, leaf: {'supplies'}, free: {'supplied_by', 'supplies'},
    }
    assert edge(portal, router, provider).status_code == 409
    assert edge(portal, provider, router).status_code == 409

    # Visible nodes connected via a hidden provider must not disclose that path
    # through filtered options. The POST still validates all edges under lock.
    set_rights(app, 'Reader', 'cmdb_read', 'cmdb_manage', 'devices_read', 'sites_read')
    reader = login(app, 3)
    visible = choices(reader, router)
    assert provider not in visible
    assert visible[ancestor] == {'supplied_by', 'supplies'}
    assert visible[leaf] == {'supplies'}
    assert 'ISP1' not in reader.get(item(router)).text
    assert edge(reader, router, ancestor).status_code == 409
    assert edge(portal, router, leaf).status_code == 302
    assert leaf not in choices(portal, router)
    with app.app_context():
        assert CmdbDependency.query.count() == 5


def test_dependency_picker_without_available_directions(app, portal):
    a = add(portal, 'service', 'First node')
    b = add(portal, 'service', 'Second node')
    assert edge(portal, a, b).status_code == 302
    for nid in (a, b):
        html = portal.get(item(nid)).text
        assert 'Нет доступных направлений для видимых элементов карты.' in html
        assert 'name="other_id"' not in html


def test_source_projection_and_kkm_policy(app, portal):
    for kind,value in [('device',1),('provider',1),('site',1),('network',1),('kkm','register1')]:
        picker=portal.get(BASE+'/new/'+kind).text
        assert all(secret not in picker for secret in ('provider-secret','provider-account-secret','192.0.2.143','203.0.113.1','kkm-password-secret','192.0.2.144','foreign-secret','RegisterForeign','monitor-token-secret'))
        nid=add(portal,kind,value)
        detail=portal.get(item(nid)).text
        assert all(secret not in detail for secret in ('provider-secret','provider-account-secret','192.0.2.143','203.0.113.1','kkm-password-secret','192.0.2.144','foreign-secret','RegisterForeign','monitor-token-secret'))
    assert 'RegisterOne' in portal.get(BASE).text
    with app.app_context():
        kkm=CmdbItem.query.filter_by(kind='kkm').one().id
        db.session.execute(SITE_LINKS['kkm'].insert().values(site_id=2,resource_id='register1'))
        db.session.commit()
    assert portal.get(item(kkm)).status_code == 404
    assert 'RegisterOne' not in portal.get(BASE).text
    with app.app_context():
        db.session.execute(SITE_LINKS['kkm'].delete().where(SITE_LINKS['kkm'].c.site_id==2,SITE_LINKS['kkm'].c.resource_id=='register1'))
        db.session.commit()
    assert portal.get(item(kkm)).status_code == 200
    # KKM read without global authorization is insufficient.
    set_rights(app,'Reader','cmdb_read','cmdb_manage','kkm_read','sites_read')
    reader=login(app,3)
    assert reader.get(BASE+'/new/kkm').status_code == 403
    assert reader.get(item(kkm)).status_code == 404
    with app.app_context():
        db.session.add(ModuleSettings(module_key='providers',display_name='ISP',is_enabled=False))
        db.session.commit()
    assert 'ISP1' not in portal.get(BASE).text


def test_bounds_and_csrf(app, portal):
    assert post(portal,BASE+'/new/service',name='x'*161).status_code == 400
    assert post(portal,BASE+'/new/service',name='bad\nname').status_code == 400
    assert post(portal,BASE+'/new/device',source_id='999999999999999999999').status_code == 400
    assert post(portal,BASE+'/new/service',name='x'*17000).status_code == 413
    with app.app_context():
        db.session.add_all([CmdbItem(organization_id=1,kind='service',name=f'Item {i:03d}') for i in range(500)])
        db.session.commit()
    assert post(portal,BASE+'/new/service',name='Extra').status_code == 409
    html=portal.get(BASE).text
    assert 'Найдено видимых элементов: 500' in html and 'Item 000' in html and 'Item 025' not in html
    assert 'Item 025' in portal.get(BASE+'?page=2').text
    assert 'Item 499' in portal.get(BASE+'?page=9999999999999999').text
    assert 'Item 499' in portal.get(BASE+'?q=499').text
    assert portal.get(BASE+'?q=%25').status_code == 200
    assert distances(1,[(1,2),(2,3),(3,1),(1,3)]) == {2:1,3:1}
    assert would_cycle(3,1,[(1,2),(2,3)])


def test_postgres_migration_and_concurrent_cycle(migration_database):
    """Opt-in disposable PG test using the migration-test fixture, not user data."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from jinja2 import ChoiceLoader, DictLoader
    from sqlalchemy import text

    import templates.chat.chat_models  # noqa: F401 - register chat metadata used by existing migrations
    from migrate_database import apply_sql_migrations
    from models import User, UserRole
    from templates.auth.session_security import enforce_browser_security
    from templates.roles.database_roles import create_roles_tables
    app = migration_database
    app.config['SECRET_KEY'] = 'cmdb-disposable-test-key'
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.register_blueprint(cmdb_bp)
    app.before_request(enforce_browser_security)
    with app.app_context():
        apply_sql_migrations(app)
        org = Organization(name='CMDB migration organization')
        foreign = Organization(name='CMDB other organization')
        db.session.add_all([org,foreign])
        db.session.flush()
        oid, foreign_id = org.id, foreign.id
        user = User(username='cmdb-pg-user', password_hash='unused', organization_id=oid)
        provider=Provider(name='Existing provider',service_type='WAN',object_location='test',organization_id=oid)
        db.session.add_all([user,provider])
        db.session.flush()
        uid,pid=user.id,provider.id
        db.session.execute(text('DROP TABLE cmdb_dependencies, cmdb_items'))
        db.session.commit()
        apply_sql_migrations(app)
        assert db.session.get(Provider,pid).name == 'Existing provider'
        create_roles_tables(db.session)
        db.session.add(UserRole(user_id=uid,role_id=Role.query.filter_by(name='SuperAdmin').one().id))
        db.session.commit()
    base=f'/cmdb/organizations/{oid}'
    client=login(app,uid,oid)
    assert client.get(base).status_code == 200
    first=add(client,'service','First',base)
    second=add(client,'service','Second',base)
    third=add(client,'provider',pid,base)
    assert edge(client,third,first,base).status_code == 302
    # Concurrent requests both trying to complete a two-node cycle; row lock
    # serializes validation under PostgreSQL READ COMMITTED.
    competitor=login(app,uid,oid)
    assert competitor.get(base).status_code == 200
    # The migration fixture keeps an outer Flask app context. Close this
    # read transaction before worker requests and subsequent DDL.
    db.session.remove()
    barrier=Barrier(2)
    def race(test_client, a,b):
        barrier.wait(timeout=10)
        return edge(test_client,a,b,base).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1=pool.submit(race,client,first,second)
        f2=pool.submit(race,competitor,second,first)
        assert sorted([f1.result(timeout=20),f2.result(timeout=20)]) == [302,409]
    with app.app_context():
        assert CmdbDependency.query.count() == 2
        # SQL migration's composite FK prevents cross-org dependencies even if
        # another future route were to accidentally omit application checks.
        foreign_item=CmdbItem(organization_id=foreign_id,kind='service',name='Other')
        db.session.add(foreign_item)
        db.session.commit()
        db.session.add(CmdbDependency(organization_id=oid,upstream_id=first,dependent_id=foreign_item.id))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()
        # Repeated migration is idempotent and preserves the graph.
        apply_sql_migrations(app)
        assert CmdbItem.query.count() == 4
        assert CmdbDependency.query.count() == 2
        # A primary-module delete must never erase the hidden dependency graph.
        db.session.delete(db.session.get(Provider,pid))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()
        assert db.session.get(CmdbItem,third) is not None
        assert CmdbDependency.query.count() == 2

def test_primary_device_and_provider_delete_cannot_remove_cmdb_graph(app, portal):
    router = add(portal,'device',1)
    provider = add(portal,'provider',1)
    assert edge(portal,provider,router).status_code == 302
    # Ordinary primary-module manager with no CMDB permission.
    set_rights(app,'SuperAdmin','devices_manage','providers_manage','devices_read','providers_read','organizations_manage_all')
    client = login(app)
    assert client.post('/delete_device/1').status_code == 409
    assert client.post('/delete_provider/1').status_code == 409
    with app.app_context():
        assert db.session.get(Device,1) and db.session.get(Provider,1)
        assert CmdbDependency.query.count() == 1


def test_stale_cleanup_keeps_moved_source_and_valid_hidden_links(app, portal):
    moved = add(portal, 'device', 1)
    provider = add(portal, 'provider', 1)
    service = add(portal, 'service', 'Checkout')
    assert edge(portal, moved, service).status_code == 302
    assert edge(portal, provider, service).status_code == 302
    with app.app_context():
        device = db.session.get(Device, 1)
        device.organization_id = 2
        device.name = 'Secret foreign name'
        db.session.commit()
    assert portal.get(item(moved)).status_code == 404
    assert portal.get(BASE+'/stale').status_code == 200
    html = portal.get(BASE+'/stale').text
    assert f'узел карты №{moved}' in html
    assert 'Secret foreign name' not in html and f'узел карты №{provider}' not in html
    set_rights(app, 'Reader', 'cmdb_read')
    reader = login(app, 3)
    assert reader.get(BASE+'/stale').status_code == 403
    assert post(reader, BASE+f'/stale/{moved}/cleanup', confirmed='yes').status_code == 403
    set_rights(app, 'Reader', 'cmdb_read', 'cmdb_manage', 'devices_read')
    assert reader.get(BASE+'/stale').status_code == 200
    assert post(reader, BASE+f'/stale/{provider}/cleanup', confirmed='yes').status_code == 404
    assert post(reader, BASE+f'/stale/{moved}/cleanup').status_code == 400
    assert post(reader, BASE+f'/stale/{moved}/cleanup', confirmed='yes').status_code == 302
    with app.app_context():
        assert db.session.get(Device, 1).name == 'Secret foreign name'
        assert db.session.get(CmdbItem, moved) is None
        assert db.session.get(CmdbItem, provider) is not None
        assert CmdbDependency.query.count() == 1
        assert AuditEvent.query.filter_by(resource='cmdb_items', record_id=moved, action='delete').count() == 1


def test_device_picker_search_and_identity_remain_scoped(app, portal):
    with app.app_context():
        first = db.session.get(Device, 1)
        first.name = 'Same router'
        first.model = 'Model-A'
        first.type = 'router'
        first.serial_number = 'SYNTH-ONE'
        first.mac_address = '02:00:5e:10:00:01'
        foreign = db.session.get(Device, 2)
        foreign.name = 'Same router'
        foreign.model = 'Foreign-model'
        foreign.ip_address = '198.51.100.2'
        foreign.serial_number = 'SYNTH-FOREIGN'
        foreign.mac_address = '02:00:5e:10:00:02'
        db.session.add(Device(id=3, name='Same router', model='Model-C', type='router',
                              organization_id=1, location='Desk', serial_number='SYNTH-THREE',
                              ip_address='192.0.2.146', mac_address='02:00:5e:10:00:03'))
        db.session.commit()
    path = BASE + '/new/device'
    result = portal.get(path)
    assert 'Model-A' in result.text and 'Model-C' in result.text
    assert '192.0.2.143' not in result.text and 'SYNTH-ONE' not in result.text
    assert '02:00:5e:10:00:01' not in result.text and 'Foreign-model' not in result.text
    for term in ('192.0.2.143', 'SYNTH-ONE', '02-00-5e-10-00-01', 'IT-1', 'Model-A'):
        response = portal.get(path, query_string={'q': term})
        assert response.status_code == 200 and 'name="source_id" value="1"' in response.text
        assert 'name="source_id" value="3"' not in response.text
        assert 'name="source_id" value="2"' not in response.text
    for term in ('SYNTH-FOREIGN', '198.51.100.2', '02-00-5e-10-00-02', '%', '_'):
        response = portal.get(path, query_string={'q': term})
        assert response.status_code == 200 and 'Нет доступных записей' in response.text
        assert 'name="source_id"' not in response.text
    assert portal.post(path, data={'source_id': '1'}).status_code == 400
    assert post(portal, path, source_id=2).status_code == 404
    add(portal, 'device', 1)
    assert 'Нет доступных записей' in portal.get(path, query_string={'q': '192.0.2.143'}).text
    set_rights(app, 'Reader', 'cmdb_read', 'cmdb_manage')
    restricted = login(app, 3)
    assert restricted.get(BASE).status_code == 200  # establish a valid CSRF token
    for term in ('Same router', '192.0.2.143', 'SYNTH-ONE', '02-00-5e-10-00-01'):
        assert restricted.get(path, query_string={'q': term}).status_code == 403
    assert post(restricted, path, source_id=3).status_code == 403


def test_device_picker_search_preserves_bounded_pages(app, portal):
    with app.app_context():
        db.session.add_all(Device(id=100+i, name=f'Duplicate {i:02d}', model='Inventory-Match',
                                  type='router', organization_id=1, location='Office')
                           for i in range(26))
        db.session.commit()
    path = BASE + '/new/device'
    first = portal.get(path, query_string={'q': 'Inventory-Match'}).text
    assert first.count('name="source_id"') == 25
    assert 'q=Inventory-Match' in first and 'page=2' in first
    second = portal.get(path, query_string={'q': 'Inventory-Match', 'page': 2}).text
    assert second.count('name="source_id"') == 1
    assert 'Duplicate 25' in second and 'Duplicate 00' not in second
