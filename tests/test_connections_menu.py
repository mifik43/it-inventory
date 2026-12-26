from models import DeviceEquipment, ModuleSettings, db
from templates.base.navigation import create_main_menu
from tests.test_sites import app, login


def test_connections(app):
    app.config.update(GUACAMOLE_PUBLIC_URL='https://gateway.test/', GUACAMOLE_JSON_SECRET_KEY='12' * 16, REMOTE_DIAGNOSTIC_NETWORKS='192.0.2.0/24')
    with app.app_context():
        db.session.add_all([
            DeviceEquipment(device_id=1, name='Desktop', address='desk.test', kind='RDP', entry_id=1),
            DeviceEquipment(device_id=1, name='Shell', address='host.test', kind='ssh', entry_id=2),
            DeviceEquipment(device_id=2, name='Foreign', address='other.test', kind='vnc', entry_id=2),
        ])
        db.session.commit()
    client = login(app)
    path = '/devices/connections'
    page = client.get(path).text
    assert 'Desktop' in page and 'Shell' in page and 'Foreign' not in page
    assert page.count('/connect"') == 1 and '3389' in page
    assert 'login-secret' not in page and 'password-secret' not in page
    assert 'Shell' not in client.get(path + '?protocol=rdp').text
    assert 'Desktop' not in client.get(path + '?q=host.test').text
    assert client.get(path + '?protocol=bad').status_code == 400
    app.config['GUACAMOLE_JSON_SECRET_KEY'] = ''
    assert '/connect"' not in client.get(path).text


def test_independent_menu_groups(app):
    @app.get('/menu-test')
    def test_menu():
        return create_main_menu().draw('devices.connections')

    client = login(app)
    page = client.get('/menu-test').text
    assert '/devices/connections' in page and 'Учёт времени' in page
    with app.app_context():
        for key in ('devices', 'articles', 'documents'):
            db.session.add(ModuleSettings(module_key=key, display_name=key, is_enabled=False))
        db.session.commit()
    page = client.get('/menu-test').text
    assert 'Подключения' not in page and 'Принтеры и картриджи' not in page
    assert 'Провайдеры' in page and 'Заметки' in page


def test_full_navigation(logged_in_admin):
    for path in ('/devices/connections', '/warehouse/printers'):
        response = logged_in_admin.get(path)
        assert response.status_code == 200
        menu = response.text.split('class="inventory-nav">')[1].split('</nav>')[0]
        assert 'href="#"' not in menu
        assert 'href="/devices/connections"' in menu
        assert 'href="/warehouse/printers"' in menu
        assert 'Учёт времени' in menu
