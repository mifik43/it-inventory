"""Per-user dashboard preference flow, including production PostgreSQL entrypoints."""
from models import (
    DashboardPreference,
    Device,
    ModuleSettings,
    Organization,
    Permission,
    Role,
    SoftwareCube,
    User,
    UserRole,
    db,
)
from tests.test_sites import login


def test_dashboard_preference_http_flow(logged_in_admin):
    client = logged_in_admin
    app = client.application
    with app.app_context():
        db.session.add(Organization(id=1, name='Preference office'))
        db.session.flush()
        reader = User(username='custom-dashboard', organization_id=1, password_hash='unused')
        applicant = User(username='only-requests', organization_id=1, password_hash='unused')
        role = Role(name='Device preference role', permissions=[Permission.query.filter_by(name='devices_read').one()])
        applicant_role = Role(name='Request preference role', permissions=[Permission.query.filter_by(name='helpdesk_submit').one()])
        db.session.add_all([reader, applicant, role, applicant_role])
        db.session.flush()
        rid, aid = reader.id, applicant.id
        db.session.add_all([UserRole(user_id=rid, role_id=role.id), UserRole(user_id=aid, role_id=applicant_role.id),
                            Device(name='Preference device', organization_id=1, type='PC', location='Desk')])
        db.session.commit()
    local = login(app, rid)
    with app.app_context():
        initial = local.get('/').text
    assert 'Настроить дашборд' in initial and 'Preference device' in initial
    assert 'id="widget-devices"' in initial and 'id="widget-providers"' not in initial
    with local.session_transaction() as state:
        token = state['browser_csrf_token']
    with app.app_context():
        assert local.post('/dashboard/preferences', data={'action': 'save'}).status_code == 400
    with app.app_context():
        assert local.post('/dashboard/preferences', data={'action': 'save', 'csrf_token': token,
                                                           'widgets': 'providers'}).status_code == 400
    with app.app_context():
        assert local.post('/dashboard/preferences', data={'action': 'save', 'csrf_token': token,
                                                           'widgets': ['favorites', 'quick_actions', 'news']}).status_code == 303
    with app.app_context():
        result = local.get('/').text
        assert 'Preference device' not in result and 'Настроить дашборд' in result
        assert 'devices' in db.session.get(DashboardPreference, rid).hidden_widgets
    fresh_browser = login(app, rid)
    with app.app_context():
        assert 'Preference device' not in fresh_browser.get('/').text
    with app.app_context():
        assert 'Preference device' in client.get('/').text
    with app.app_context():
        assert local.get('/devices').status_code == 200  # Presentation never removes permission.
    with app.app_context():
        assert local.post('/dashboard/preferences', data={'action': 'reset', 'csrf_token': token}).status_code == 303
    with app.app_context():
        assert 'Preference device' in local.get('/').text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='devices', display_name='Devices', is_enabled=False))
        db.session.commit()
    with app.app_context():
        result = local.get('/').text
    assert 'id="widget-devices"' not in result and 'Preference device' not in result
    applicant_client = login(app, aid)
    with app.app_context():
        assert applicant_client.get('/').status_code == 302
    with app.app_context():
        assert applicant_client.post('/dashboard/preferences', data={'action': 'reset'}).status_code == 403


def test_dashboard_software_sample_does_not_change_total(logged_in_admin):
    client = logged_in_admin
    app = client.application
    with app.app_context():
        org = Organization(id=1, name='Cost office')
        db.session.add(org)
        db.session.flush()
        for number in range(50):
            db.session.add(SoftwareCube(name=f'Fixture license {number:02}', organization_id=1, software_type='Office',
                                        object_location='Office', license_type='Team', price=100))
        db.session.commit()
    with app.app_context():
        html = client.get('/').text
    assert 'Показано последних 20 из 50' in html
    assert 'Fixture license 00' not in html and 'Fixture license 49' in html
    assert 'Стоимость по кубику ₽5,000' in html
