"""Actual pages with locked local libraries, synthetic names and notes."""
import json
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    from config import config
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1' or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from models import Article, KnowledgeDiagram, Note, Role, User, UserRole, db
    from templates.auth.policy import hash_password
    from templates.base.database_helper import init_db
    from templates.kkm import kkm_config
    from templates.roles.database_roles import create_roles_tables

    marker = '<img src=x onerror=window.__auditMarker=1>'
    with tempfile.TemporaryDirectory(prefix='security-rendering-') as tmp:
        app.instance_path = tmp
        kkm_config.OBJECTS_FILE = Path(tmp) / 'no-real-registry.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
            admin = User.query.filter_by(username='admin').one()
            reader = User(username='fixture-reader', is_active=True,
                          password_hash=hash_password('fixture-reader-password'))
            db.session.add(reader)
            db.session.flush()
            db.session.add(UserRole(user_id=reader.id, role_id=Role.query.filter_by(name='Reader').one().id))
            db.session.add(Note(title='Synthetic note', content='First line\n' + marker,
                                author_id=admin.id, color='#ffffff'))
            article = Article(title='Synthetic article', content='<p>Example</p>', author_id=admin.id)
            db.session.add(article)
            db.session.flush()
            diagram = KnowledgeDiagram(title='Synthetic diagram', created_by=admin.id,
                                       data=json.dumps({'nodes': [{'id': 'example', 'label': 'Test node', 'type': 'server'}], 'edges': []}),
                                       article_id=article.id)
            db.session.add(diagram)
            db.session.commit()
            article_id, diagram_id = article.id, diagram.id
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        origin = f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN'] = origin
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)
                extraneous = []

                def route_local(route):
                    if route.request.url.startswith(origin + '/'):
                        route.continue_()
                    else:
                        extraneous.append(route.request.url)
                        route.abort()

                def login(context, username, password):
                    context.route('**/*', route_local)
                    page = context.new_page()
                    page.goto(origin + '/users/login')
                    page.locator('[name=username]').fill(username)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()
                    return page

                reader_context = browser.new_context(service_workers='block')
                reader_page = login(reader_context, 'fixture-reader', 'fixture-reader-password')
                result = reader_page.evaluate("""async marker => {
                    const response = await fetch('/users/profile/full-name', {
                        method:'POST', headers:{'Content-Type':'application/json'},
                        body:JSON.stringify({last_name:marker, first_name:'Fixture'})
                    });
                    return response.status;
                }""", marker)
                assert result == 200 and reader_page.request.get(origin + '/monitoring/api/sessions').status == 403
                admin_context = browser.new_context(service_workers='block')
                page = login(admin_context, 'admin', os.environ['INITIAL_ADMIN_PASSWORD'])
                page.goto(origin + '/')
                page.wait_for_function("typeof Chart === 'function' && typeof bootstrap !== 'undefined'")
                assert page.evaluate("document.querySelector('link[href*=\x22vendor/bootstrap\x22]').sheet !== null")

                response = page.goto(origin + '/monitoring/')
                assert response and "script-src 'self'" in response.headers['content-security-policy']
                assert "'unsafe-eval'" not in response.headers['content-security-policy']
                expect(page.locator('#sessBody')).to_contain_text(marker)
                expect(page.locator('#sessBody img')).to_have_count(0)
                assert page.evaluate('window.__auditMarker === undefined')
                page.goto(origin + '/notes')
                expect(page.locator('.card-text').filter(has_text=marker)).to_be_visible()
                expect(page.locator('.card-text img')).to_have_count(0)
                assert page.evaluate('window.__auditMarker === undefined')

                page.goto(origin + f'/diagrams/{diagram_id}')
                expect(page.locator('#network canvas')).to_be_visible()
                assert page.evaluate("typeof vis.Network === 'function' && typeof vis.DataSet === 'function'")
                page.goto(origin + f'/diagrams/{diagram_id}/edit')
                assert page.evaluate("typeof vis.Network === 'function'")
                with app.test_request_context():
                    from flask import url_for
                    path = url_for('articles.view_article', article_id=article_id)
                page.goto(origin + path)
                page.wait_for_function("typeof mermaid !== 'undefined'")
                assert page.evaluate("""async () => {
                    const result = await mermaid.render('fixture-diagram', 'graph TD; A-->B;');
                    return result.svg.includes('<svg');
                }""")
                # Verify chat crypto still starts under the new CSP.
                page.goto(origin + '/chat/')
                page.wait_for_function("typeof sodium !== 'undefined' && typeof io === 'function'")
                assert page.evaluate("async () => {await sodium.ready; return typeof sodium.crypto_box_keypair === 'function'}")
                assert not extraneous, extraneous
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print('Local assets, session/name escaping, notes, diagrams and chat crypto browser passed')


if __name__ == '__main__':
    main()
