"""Real browser: editing a child provider keeps monitoring and CMDB ownership."""
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'
os.environ['RECURRING_TASKS_BACKGROUND'] = 'false'

from config import config
from models import (
    Organization,
    Permission,
    Provider,
    ProviderOutage,
    ProviderOutageAutomation,
    Role,
    User,
    UserRole,
    db,
)
from templates.auth.policy import hash_password
from templates.cmdb.models import CmdbItem


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1' or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from templates.base.database_helper import init_db

    password = 'synthetic-child-provider-pass'
    with tempfile.TemporaryDirectory(prefix='provider-child-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            parent = Organization(name='Synthetic parent office')
            foreign = Organization(name='Synthetic foreign office')
            db.session.add_all([parent, foreign])
            db.session.flush()
            child = Organization(name='Synthetic child office', parent_id=parent.id)
            db.session.add(child)
            db.session.flush()
            rights = {'providers_read', 'providers_manage', 'cmdb_read', 'monitoring_read', 'sites_read'}
            users = []
            for key, org, extra in [('parent', parent, {'organizations_manage_children'}),
                                    ('child', child, set()), ('foreign', foreign, set())]:
                role = Role(name='Synthetic provider ' + key, permissions=Permission.query.filter(
                    Permission.name.in_(rights | extra)).all())
                user = User(username='fixture_provider_'+key, organization_id=org.id,
                            password_hash=hash_password(password), is_active=True)
                db.session.add_all([role, user])
                db.session.flush()
                db.session.add(UserRole(user_id=user.id, role_id=role.id))
                users.append(user)
            provider = Provider(name='Synthetic child internet', service_type='Интернет', object_location='Child office',
                                city='Fixture city', ip_range='192.0.2.10', organization_id=child.id)
            unrelated = Provider(name='Synthetic foreign internet', service_type='Интернет', object_location='Foreign office',
                                 city='Fixture city', organization_id=foreign.id)
            db.session.add_all([provider, unrelated])
            db.session.flush()
            node = CmdbItem(organization_id=child.id, kind='provider', provider_id=provider.id)
            db.session.add_all([node, ProviderOutage(provider_id=provider.id, organization_id=child.id,
                                provider_name=provider.name, started_at=datetime(2026, 1, 1), opened_by=users[1].id,
                                request_key='synthetic-child-outage'),
                                ProviderOutageAutomation(provider_id=provider.id, organization_id=child.id, actor_id=users[1].id)])
            db.session.flush()
            ids = provider.id, unrelated.id, child.id, node.id
            db.session.commit()
            provider_id, foreign_id, child_id, node_id = ids
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        origin = f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN'] = origin
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox', '--disable-dev-shm-usage']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)

                def login(key, width):
                    ctx = browser.new_context(viewport={'width': width, 'height': 844}, service_workers='block')
                    ctx.route('**/*', lambda route: route.continue_()
                              if route.request.url.startswith(origin + '/') else route.abort())
                    page = ctx.new_page()
                    page.goto(origin+'/users/login')
                    page.locator('[name=username]').fill('fixture_provider_'+key)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()
                    return page

                child_page = login('child', 1280)
                path = f'/edit_provider/{provider_id}'
                cmdb_path = f'/cmdb/organizations/{child_id}/items/{node_id}'
                assert child_page.goto(origin+cmdb_path).status == 200
                expect(child_page.get_by_text('Открытый простой канала', exact=False).first).to_be_visible()
                for width, ip in [(1280, '192.0.2.11'), (390, '192.0.2.12')]:
                    manager = login('parent', width)
                    manager.goto(origin+'/providers')
                    expect(manager.get_by_text('Synthetic child internet', exact=True).first).to_be_visible()
                    assert 'Synthetic foreign internet' not in manager.content()
                    assert manager.goto(origin+path).status == 200
                    form = manager.locator('form').filter(has=manager.locator('input[name=ip_range]'))
                    organization_label = form.locator('input[readonly]').first.input_value()
                    form.locator('input[name=ip_range]').fill(ip)
                    form.get_by_role('button', name='Сохранить изменения', exact=True).click()
                    expect(manager).to_have_url(origin+'/providers')
                    # Confirm the existing child owner can still open the saved provider
                    # and the linked CMDB node still has its active outage observation.
                    result = child_page.goto(origin+path)
                    assert result.status == 200, f'child edit {width}px lost owner, HTTP {result.status}'
                    assert organization_label == 'Synthetic child office'
                    expect(child_page.locator('input[name=ip_range]')).to_have_value(ip)
                    assert child_page.goto(origin+cmdb_path).status == 200
                    expect(child_page.get_by_text('Открытый простой канала', exact=False).first).to_be_visible()
                    assert manager.goto(origin+f'/edit_provider/{foreign_id}').status == 404
                    manager.context.close()
                outsider = login('foreign', 390)
                assert outsider.goto(origin+path).status == 404
                assert outsider.goto(origin+cmdb_path).status == 404
                with app.app_context():
                    assert db.session.get(Provider, provider_id).organization_id == child_id
                    assert db.session.get(Provider, provider_id).ip_range == '192.0.2.12'
                    assert CmdbItem.query.filter_by(organization_id=child_id, provider_id=provider_id).count() == 1
                    assert ProviderOutage.query.filter_by(organization_id=child_id, provider_id=provider_id).count() == 1
                    assert db.session.get(ProviderOutageAutomation, provider_id).organization_id == child_id
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('Provider child owner desktop/mobile browser workflow passed')


if __name__ == '__main__':
    main()
