"""Problem lifecycle, permission and privacy checks through actual Flask endpoints."""
from datetime import timedelta

import pytest

from models import ModuleSettings, Permission, Role, Ticket, User, UserRole, db
from templates.itsm.common import utcnow
from templates.itsm.problem_models import Problem, ProblemIncident
from templates.itsm.problems import problems_bp
from tests.test_helpdesk import app as helpdesk_app  # noqa: F401
from tests.test_helpdesk import login

BASE = '/itsm/problems/'


@pytest.fixture
def app(helpdesk_app):  # noqa: F811
    app = helpdesk_app
    app.register_blueprint(problems_bp)
    with app.app_context():
        for uid, rights in ((2, ['itsm_problem_read','itsm_problem_manage','itsm_problem_verify']),
                            (4, ['itsm_problem_read','itsm_problem_manage']),
                            (5, ['itsm_problem_read']),
                            (10, ['helpdesk_manage','itsm_problem_read','itsm_problem_verify'])):
            if uid == 10:
                db.session.add(User(id=10, organization_id=1, username='verifier', password_hash='unused', is_active=True))
            role = Role(name=f'problem_test_{uid}', permissions=Permission.query.filter(Permission.name.in_(rights)).all())
            db.session.add(role)
            db.session.flush()
            db.session.add(UserRole(user_id=uid, role_id=role.id))
        now = utcnow()
        for i, org in ((1,1),(2,1),(3,2)):
            db.session.add(Ticket(id=i, organization_id=org, requester_id=1, title='PRIVATE-TITLE', description='PRIVATE-DESC',
                contact='PRIVATE-CONTACT', resolution='PRIVATE-RESOLUTION', priority='high', status='closed',
                created_at=now-timedelta(hours=2), updated_at=now, response_due_at=now,
                resolved_at=now-timedelta(hours=1), closed_at=now-timedelta(minutes=1)))
        db.session.commit()
    return app


def csrf(client):
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def test_problem_lifecycle(app):
    manager, reviewer = login(app, 2), login(app, 10)
    assert manager.get(BASE + 'new').status_code == 200
    form = {'csrf_token': csrf(manager), 'ticket_id': 1, 'title': 'Repeated printer jams',
            'cause': 'Worn feed rollers', 'workaround': 'Switch printers', 'prevention': 'Replace and test rollers',
            'safe_confirmation': 'yes'}
    assert manager.post(BASE+'new', data={**form,'cause':'token: bad-secret'}).status_code == 400
    assert manager.post(BASE+'new', data={**form,'ticket_id':3}).status_code == 404
    result = manager.post(BASE+'new', data=form)
    assert result.status_code == 303
    card = result.location
    assert 'PRIVATE-' not in manager.get(card).text
    assert login(app,4,2).get(card).status_code == 404
    assert login(app,3).get(card).status_code == 403
    assert login(app,5).get(card).status_code == 403
    assert manager.post(BASE+'new', data=form).status_code == 409
    def post(client, route, version, **data):
        return client.post(card+'/'+route, data={'csrf_token': csrf(client),'version':version, **data})
    assert manager.post(card+'/link', data={'ticket_id':2, 'version':1}).status_code == 403
    assert post(manager,'link',1,ticket_id=3).status_code == 404
    assert post(manager,'link',1,ticket_id=2).status_code == 303
    assert post(manager,'link',1,ticket_id=2).status_code == 409
    assert post(manager,'transition',2,action='known_error').status_code == 303
    assert post(manager,'transition',3,action='resolve',confirmed='yes').status_code == 403
    assert reviewer.get(card).status_code == 200
    assert post(reviewer,'transition',3,action='resolve',confirmed='yes').status_code == 303
    assert 'Устранено' in reviewer.get(card).text
    assert 'Устранено' in reviewer.get(BASE).text
    with app.app_context():
        t=db.session.get(Ticket,2)
        t.status='in_progress'
        t.closed_at=t.resolved_at=None
        db.session.commit()
        assert ProblemIncident.query.count()==2 and Problem.query.count()==1
    assert 'Нужна повторная проверка' in reviewer.get(card).text
    assert 'Нужна повторная проверка' in reviewer.get(BASE).text
    assert post(manager,'transition',4,action='reopen').status_code == 303
    assert post(manager,'transition',5,action='known_error').status_code == 303
    assert post(reviewer,'transition',6,action='resolve',confirmed='yes').status_code == 409
    with app.app_context():
        db.session.add(ModuleSettings(module_key='itsm', display_name='ITSM', is_enabled=False))
        db.session.commit()
    assert manager.get(card).status_code == 404


def test_problem_browser_forms(app):
    import os
    from threading import Thread

    from playwright.sync_api import expect, sync_playwright
    from werkzeug.serving import make_server

    executable = os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE')
    if not executable:
        pytest.skip('Browser executable explicitly provided for isolated UI test')
    manager = login(app, 2)
    manager.get(BASE + 'new')
    server = make_server('127.0.0.1', 0, app, threaded=True)
    origin = f'http://127.0.0.1:{server.server_port}'
    app.config['PUBLIC_ORIGIN'] = origin
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=executable, headless=True, args=['--no-sandbox'])
            context = browser.new_context(viewport={'width': 390, 'height': 844})
            context.add_cookies([{'name':'session', 'value':manager.get_cookie('session').value, 'url':origin}])
            page = context.new_page()
            page.goto(origin+BASE)
            page.get_by_role('link', name='Новая проблема').click()
            page.locator('[name=ticket_id]').fill('1')
            page.locator('[name=title]').fill('Browser test problem')
            page.locator('[name=cause]').fill('Fault confirmed')
            page.locator('[name=workaround]').fill('Alternate route')
            page.locator('[name=prevention]').fill('Repair and verify')
            page.locator('[name=safe_confirmation]').check()
            page.get_by_role('button', name='Сохранить').click()
            expect(page.get_by_role('heading', name='№1 · Browser test problem')).to_be_visible()
            page.locator('input[placeholder="Номер заявки"]').fill('2')
            page.get_by_role('button', name='Связать', exact=True).click()
            expect(page.get_by_role('link', name='Заявка №2')).to_be_visible()
            page.get_by_role('button', name='Зафиксировать известную ошибку').click()
            expect(page.get_by_text('Известная ошибка', exact=True)).to_be_visible()
            assert 'PRIVATE-' not in page.content()
            browser.close()
    finally:
        server.shutdown()
        worker.join(timeout=5)


def test_problem_moved_ticket_deletion_and_revoked_rights(app):
    manager, reviewer = login(app, 2), login(app, 10)
    manager.get(BASE + 'new')
    fields = {'csrf_token': csrf(manager), 'ticket_id': 1, 'title':'Verified problem', 'cause':'Cause confirmed',
              'workaround':'Temporary bypass', 'prevention':'Permanent fix', 'safe_confirmation':'yes'}
    card = manager.post(BASE+'new', data=fields).location
    def mutate(client, path, version, **data):
        return client.post(card+'/'+path, data={'csrf_token':csrf(client), 'version':version, **data})
    assert mutate(manager,'link',1,ticket_id=2).status_code == 303
    assert mutate(manager,'transition',2,action='known_error').status_code == 303
    reviewer.get(card)
    assert mutate(reviewer,'transition',3,action='resolve',confirmed='yes').status_code == 303
    with app.app_context():
        db.session.get(Ticket,2).organization_id = 2
        db.session.commit()
    body = manager.get(card).text
    assert 'Нужна повторная проверка' in body and 'Недоступных связей: 1' in body
    assert 'Заявка №2' not in body and 'PRIVATE-' not in body
    assert 'Нужна повторная проверка' in manager.get(BASE).text
    assert 'Verified problem' not in login(app,4,2).get(BASE).text
    assert mutate(manager,'remove-unavailable',4,confirmed='yes').status_code == 409
    assert mutate(manager,'transition',4,action='reopen').status_code == 303
    assert mutate(manager,'remove-unavailable',5,confirmed='yes').status_code == 303
    with app.app_context():
        assert db.session.get(Ticket,2) is not None
        assert ProblemIncident.query.count() == 1
    assert mutate(manager,'transition',6,action='known_error').status_code == 303
    assert mutate(reviewer,'transition',7,action='resolve',confirmed='yes').status_code == 303
    with app.app_context():
        # Explicit removal as in FK cascade; SQLite fixture may not enforce FKs.
        db.session.delete(ProblemIncident.query.one())
        db.session.delete(db.session.get(Ticket,1))
        role = Role.query.filter_by(name='problem_test_2').one()
        role.permissions = [p for p in role.permissions if p.name == 'itsm_problem_read']
        db.session.commit()
    body = manager.get(card).text
    assert 'Нужна повторная проверка' in body and 'Заявка №1' not in body
    assert 'Нужна повторная проверка' in manager.get(BASE).text
    assert 'Вернуть в расследование' not in body and 'Редактировать' not in body
    assert mutate(manager,'transition',8,action='reopen').status_code == 403
    with app.app_context():
        role = Role.query.filter_by(name='problem_test_2').one()
        role.permissions = []
        db.session.commit()
    assert manager.get(card).status_code == 403
