from datetime import timedelta
from html import unescape
import re

import pytest

from models import (Device, DeviceMonitor, GuestWifi, ModuleSettings, Organization, Permission, Provider, Role,
                    SITE_LINKS, Site, SoftwareCube, StockItem, StockMovement, Ticket, User, UserRole, db)
from templates.activity.notifications import notifications_bp
from templates.availability.routes import availability_bp
from templates.availability.service import utcnow
from templates.deadlines.service import today
from templates.warehouse.operations import REPAIR
from templates.warehouse.routes import warehouse_bp
from tests.test_sites import app, login


@pytest.fixture
def admin(app):
    for bp in (notifications_bp, availability_bp, warehouse_bp):
        app.register_blueprint(bp)
    return login(app)


def metric_link(html, label, count):
    link = re.search(r'href="([^"]+)">\s*<i [^>]+></i>\s*<span [^>]+>' + re.escape(label)
                     + r'</span>\s*<strong [^>]+>(\d+)</strong>', html)
    assert link and int(link[2]) == count
    return unescape(link[1])


def test_site_monitoring_priority_scope_and_filters(app, admin):
    with app.app_context():
        db.session.add_all([
            Site(id=3, name='Pending', organization_id=1),
            Site(id=4, name='Online', organization_id=1),
            Site(id=5, name='Unknown', organization_id=1),
            Site(id=6, name='Archived', organization_id=1, archived=True),
        ])
        for did, state in [(1, 'down'), (2, 'down'), (3, 'waiting'), (4, 'up')]:
            org = 2 if did == 2 else 1
            if did > 2:
                db.session.add(Device(id=did, organization_id=org, name=f'Device{did}', type='PC', location='Office'))
            db.session.add(DeviceMonitor(device_id=did, organization_id=org, state=state,
                                         token_hash=str(did), timeout_minutes=5))
        db.session.flush()
        db.session.execute(SITE_LINKS['devices'].insert(), [
            dict(site_id=sid, resource_id=did) for sid, did in
            [(1, 1), (1, 3), (1, 4), (2, 2), (3, 3), (3, 4), (4, 4), (5, 2), (6, 1)]
        ])
        db.session.commit()

    html = admin.get('/notifications/').text
    assert 'Объекты · 4' in html
    assert 'Router1' in admin.get(metric_link(html, 'Устройства без связи', 1)).text
    for state, name in [('up', 'Online'), ('down', 'Office1'), ('waiting', 'Pending'), ('off', 'Unknown')]:
        path = f'/sites/?state={state}'
        assert path in html
        result = admin.get(path).text
        assert 'Найдено объектов · 1' in result and name in result
        assert 'Archived' not in result and 'Office2' not in result
    assert 'Найдено объектов · 0' in admin.get('/sites/?state=up&q=Pending').text
    assert admin.get('/sites/?state=invalid').status_code == 400
    assert admin.get('/sites/?state=up&archived=1').status_code == 400
    with app.app_context():
        db.session.add_all(Site(name=f'Branch{i:02}', organization_id=1) for i in range(25))
        db.session.commit()
    result = admin.get('/sites/?q=Branch&state=off').text
    assert 'Найдено объектов · 25' in result and 'state=off&amp;page=2' in result
    assert 'Branch24' in admin.get('/sites/?q=Branch&state=off&page=2').text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='monitoring', display_name='Monitoring', is_enabled=False))
        db.session.commit()
    assert 'Доступность объектов' not in admin.get('/notifications/').text
    assert 'Без мониторинга' not in admin.get('/sites/').text
    assert admin.get('/sites/?state=down').status_code == 403


def test_ticket_and_repair_links_match_visible_lists(app, admin):
    now = utcnow()
    with app.app_context():
        db.session.add(Role(name='Applicant', permissions=[Permission.query.filter_by(name='helpdesk_submit').one()]))
        db.session.flush()
        db.session.add(UserRole(user_id=3, role_id=Role.query.filter_by(name='Applicant').one().id))
        for oid, uid, status, answered in [(1, 1, 'new', False), (1, 3, 'waiting', False), (2, 2, 'new', False),
                                            (1, 3, 'new', True), (1, 3, 'resolved', False)]:
            db.session.add(Ticket(title='Ticket', description='Details', organization_id=oid, requester_id=uid,
                                  status=status, priority='high', created_at=now, updated_at=now,
                                  response_due_at=now - timedelta(minutes=5), first_response_at=now if answered else None,
                                  resolution_due_at=now - timedelta(minutes=5)))
        for did in (1, 2):
            db.session.get(Device, did).status = REPAIR
            db.session.add(StockItem(name=f'Ink{did}', category='supply', quantity=1, minimum=1,
                                     unit='шт', organization_id=did))
            db.session.add(StockMovement(device_id=did, organization_id=did, action='repair',
                                         actor_name='Admin', after=REPAIR))
        db.session.add(Device(organization_id=1, type='PC', name='Untracked', location='Office', status=REPAIR))
        db.session.commit()

    for client, count in [(admin, 2), (login(app, 3), 1), (login(app, org='all'), 3)]:
        html = client.get('/notifications/').text
        path = metric_link(html, 'Просрочен первый ответ', count)
        assert f'Найдено заявок · {count}' in client.get(path).text
        resolution_count = {2: 3, 1: 2, 3: 4}[count]
        resolution_path = metric_link(html, 'Просрочено решение', resolution_count)
        assert f'Найдено заявок · {resolution_count}' in client.get(resolution_path).text
    path = metric_link(admin.get('/notifications/').text, 'Техника в ремонте', 1)
    result = admin.get(path).text
    assert 'Router1' in result and 'Router2' not in result and 'Untracked' not in result
    path = metric_link(admin.get('/notifications/').text, 'Пополнить запасы', 1)
    result = admin.get(path).text
    assert 'Ink1' in result and 'Ink2' not in result
    with app.app_context():
        for key in ('helpdesk', 'warehouse'):
            db.session.add(ModuleSettings(module_key=key, display_name=key, is_enabled=False))
        db.session.commit()
    result = admin.get('/notifications/').text
    assert 'Просрочен первый ответ' not in result and 'Техника в ремонте' not in result


def test_reminder_links_use_inclusive_window(app, admin):
    day = today()
    with app.app_context():
        for oid in (1, 2):
            db.session.get(Provider, oid).payment_date = day
            db.session.get(SoftwareCube, oid).renewal_date = day + timedelta(days=30)
        for offset in (-1, 31):
            db.session.add(SoftwareCube(name=f'Other{offset}', software_type='Office', object_location='Office',
                                        license_type='Team', organization_id=1, renewal_date=day + timedelta(days=offset)))
        db.session.commit()
    html = admin.get('/notifications/').text
    for label, expected, excluded in [('Продление ПО в ближайшие 30 дней', 'App1', 'ISP1'),
                                      ('Оплаты провайдерам в ближайшие 30 дней', 'ISP1', 'App1')]:
        path = metric_link(html, label, 1)
        result = admin.get('/notifications/' + path).text
        assert expected in result and 'Сбросить фильтр' in result
        assert all(name not in result for name in (excluded, 'Other', 'App2', 'ISP2'))
    for view, expected in [('past', 'Other-1'), ('today', 'ISP1'), ('upcoming', 'App1')]:
        result = admin.get('/notifications/?reminder=' + view).text
        assert expected in result and result.count('<time ') == 1


def test_notification_reminders_respect_module_scope_for_custom_roles(app, admin):
    with app.app_context():
        role = Role(name='OrgManager', permissions=[Permission.query.filter_by(name='organizations_manage_all').one()])
        db.session.add(role)
        db.session.flush()
        db.session.add(UserRole(user_id=3, role_id=role.id))
        for oid in (1, 2):
            db.session.get(Provider, oid).payment_date = today()
            db.session.get(GuestWifi, oid).renewal_date = today().isoformat()
            db.session.get(SoftwareCube, oid).renewal_date = today()
        db.session.commit()
    # Provider and Wi-Fi routes limit custom roles to their own hierarchy.
    result = login(app, 3, org='all').get('/notifications/')
    assert result.status_code == 200 and 'ISP1' in result.text and 'WiFi1' in result.text
    assert 'ISP2' not in result.text and 'WiFi2' not in result.text
    assert 'Продление ПО' not in result.text
    assert 'App1' in login(app, 3).get('/notifications/').text


def test_both_dashboards_with_populated_postgres(logged_in_admin):
    client = logged_in_admin
    app = client.application
    with app.app_context():
        db.session.add_all([Organization(id=1, name='LocalTeam'), Organization(id=2, name='OtherTeam')])
        db.session.flush()
        db.session.add(Site(name='TestOffice', organization_id=1))
        reader = User(username='dashboard-reader', organization_id=1, password_hash='unused')
        db.session.add(reader)
        db.session.flush()
        uid = reader.id
        db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name='Reader').one().id))
        for num in range(7):
            db.session.add(SoftwareCube(name=f'App{num}', software_type='Office', license_type='Team',
                                        organization_id=1, object_location='Office', price=10 if num else None,
                                        renewal_date=today()))
            db.session.add(Provider(name=f'ISP{num}', service_type='WAN', object_location='Office',
                                    organization_id=1 if num < 6 else 2, price=15, payment_date=today()))
        db.session.commit()
    html = client.get('/').text
    assert 'Оперативная сводка' in html and 'Объекты · 1' in html and 'ISP6' in html
    assert 'App0' in client.get('/cube_search?q=App0').text
    assert 'TestOffice' in client.get('/sites/?state=off').text
    with client.session_transaction() as state:
        state['current_org_id'] = '1'
    client.set_cookie('current_org_id', '2')
    assert 'ISP6' not in client.get('/').text
    # The PostgreSQL fixture holds the admin's Flask context across requests.
    with app.app_context():
        html = login(app, uid).get('/').text
    assert 'Обзор организации' in html and 'Просрочен первый ответ' not in html
    assert 'ISP6' not in html and 'Резервная копия PostgreSQL' not in html
    for label, count in [('Активные провайдеры', 6), ('Лицензии программ', 7)]:
        assert re.search(label + r'</div>\s*<div class="h3 mb-0">' + str(count) + '</div>', html)
