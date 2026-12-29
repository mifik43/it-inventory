"""Catalog and standardized request lifecycle via existing HelpDesk routes."""
import re
from uuid import uuid4

import pytest

from models import ModuleSettings, Permission, Role, Ticket, TicketEvent, UserRole, db
from templates.helpdesk.applicant import enforce_applicant_scope
from templates.helpdesk.service_models import ServiceCatalogSetting, ServiceRequest
from tests.test_helpdesk import app as helpdesk_app  # noqa: F401
from tests.test_helpdesk import login

CAT = '/helpdesk/services'
MANAGE = CAT + '/manage'


@pytest.fixture
def app(helpdesk_app):  # noqa: F811
    app = helpdesk_app
    app.before_request(enforce_applicant_scope)
    with app.app_context():
        entry = UserRole.query.filter_by(user_id=1).one()
        entry.role_id = Role.query.filter_by(name='Заявитель HelpDesk').one().id
        role = Role(name='catalog-manager', permissions=Permission.query.filter_by(name='service_catalog_manage').all())
        db.session.add(role)
        db.session.flush()
        db.session.add(UserRole(user_id=2, role_id=role.id))
        db.session.commit()
    return app


def csrf(client):
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def service_payload(client, code, **fields):
    return {'organization_id':1, 'service_code':code, 'service_revision':'0', 'service_schema':'1',
            'service_confirm':'yes', 'priority':'normal', 'csrf_token':csrf(client),
            'request_key':str(uuid4()), **fields}


def test_catalog_publication_tenant_scope_and_revocation(app):
    manager, applicant, foreign_staff, regular = login(app,2), login(app,1), login(app,4,2), login(app,3)
    assert applicant.get(CAT).status_code == 200 and 'Доступ к системе' in applicant.get(CAT).text
    assert 'Настроить каталог' not in applicant.get(CAT).text
    assert applicant.get(MANAGE).status_code == 403
    assert regular.get(MANAGE).status_code == 403
    assert foreign_staff.get(MANAGE).status_code == 403
    assert manager.get(MANAGE+'?organization_id=2').status_code == 403
    assert applicant.get(CAT+'?organization_id=2').status_code == 403
    assert manager.get(MANAGE).status_code == 200
    assert applicant.get('/helpdesk/new?organization_id=1&service_code=access').status_code==200
    original_request=service_payload(applicant,'access',service_system='CRM',service_role='Read',service_reason='Work')
    payload = {'organization_id':1,'code':'access','enabled':'no','revision':0,'csrf_token':csrf(manager)}
    assert manager.post(MANAGE,data={**payload,'csrf_token':'bad'}).status_code == 403
    assert manager.post(MANAGE,data={**payload,'organization_id':2}).status_code == 403
    assert manager.post(MANAGE,data=payload).status_code == 303
    assert 'Доступ к системе' not in applicant.get(CAT).text
    assert 'Доступ к системе' in foreign_staff.get(CAT).text
    assert applicant.get('/helpdesk/new?organization_id=1&service_code=access').status_code == 409
    assert applicant.post('/helpdesk/new',data=original_request).status_code == 409
    assert manager.post(MANAGE,data={**payload,'enabled':'yes'}).status_code == 409
    assert manager.post(MANAGE,data={**payload,'enabled':'yes','revision':1}).status_code == 303
    assert 'Доступ к системе' in applicant.get(CAT).text
    assert applicant.post('/helpdesk/new',data=original_request).status_code == 409
    with app.app_context():
        row=ServiceCatalogSetting.query.one()
        assert row.organization_id==1 and row.enabled and row.revision==2
        Role.query.filter_by(name='catalog-manager').one().permissions=[]
        db.session.commit()
    assert 'Настроить каталог' not in manager.get(CAT).text
    assert manager.get(MANAGE).status_code == 403
    assert manager.post(MANAGE,data={**payload,'revision':2}).status_code == 403
    with app.app_context():
        db.session.add(ModuleSettings(module_key='helpdesk', display_name='HelpDesk', is_enabled=False))
        db.session.commit()
    assert applicant.get(CAT).status_code in (403,404)


@pytest.mark.parametrize('code,fields,title', [
    ('access', {'service_system':'CRM','service_role':'Operator','service_reason':'Customer service'}, 'Доступ к системе'),
    ('equipment', {'service_equipment':'Monitor','service_location':'Office','service_reason':'New equipment'}, 'Оборудование'),
    ('software', {'service_software':'Office tools','service_device':'PC-A','service_purpose':'Documents'}, 'Программное обеспечение'),
    ('onboarding', {'service_employee':'Synthetic colleague','service_department':'Sales','service_location':'Office','service_needs':'PC and email'}, 'Подключение сотрудника'),
])
def test_each_standard_form_creates_normal_scoped_ticket(app,code,fields,title):
    applicant = login(app,1)
    staff = login(app,2)
    foreign = login(app,4,2)
    own = applicant.get('/helpdesk/new?organization_id=1&service_code='+code)
    assert own.status_code == 200 and title in own.text
    for name in fields:
        assert f'name="{name}"' in own.text
    assert 'name="requester_id"' not in own.text
    assert 'name="title"' not in own.text
    data=service_payload(applicant,code,**fields)
    assert applicant.post('/helpdesk/new',data={**data,'csrf_token':'bad'}).status_code==403
    assert applicant.post('/helpdesk/new',data={**data,'organization_id':2}).status_code==403
    assert applicant.post('/helpdesk/new',data={**data,'requester_id':3}).status_code==403
    assert applicant.post('/helpdesk/new',data={**data,'service_revision':7}).status_code==409
    assert applicant.post('/helpdesk/new',data={**data,'service_schema':99}).status_code==409
    assert applicant.post('/helpdesk/new',data={**data,'service_confirm':'no'}).status_code==400
    missing=next(iter(fields))
    assert applicant.post('/helpdesk/new',data={**data,missing:''}).status_code==400
    assert applicant.post('/helpdesk/new',data={**data,missing:'token: fake-secret'}).status_code==400
    with app.app_context():
        before=UserRole.query.count()
    result=applicant.post('/helpdesk/new',data={**data,'description':'TAMPERED','title':'TAMPERED'})
    assert result.status_code==302 and '/helpdesk/chats/' in result.location
    assert applicant.post('/helpdesk/new',data=data).location==result.location
    assert applicant.post('/helpdesk/new',data={**data,missing:'Changed value'}).status_code==409
    assert title in applicant.get(result.location).text
    assert foreign.get(result.location).status_code==404
    with app.app_context():
        ticket=Ticket.query.one()
        snap=ServiceRequest.query.one()
        assert ticket.requester_id==1 and ticket.organization_id==1 and ticket.status=='new'
        assert (ticket.title,snap.title,snap.code,snap.catalog_revision,snap.schema_version)==(title,title,code,0,1)
        assert all(v in ticket.description for v in fields.values()) and 'TAMPERED' not in ticket.description
        assert ticket.resolution_due_at and TicketEvent.query.count()==1 and UserRole.query.count()==before
        ticket_id=ticket.id
    assert staff.get(f'/helpdesk/{ticket_id}').status_code==200
    assert login(app,3).get(f'/helpdesk/{ticket_id}').status_code==404
    assert 'Запрос, не согласование' in staff.get(f'/helpdesk/{ticket_id}').text


def test_staff_submission_and_disable_preserves_existing_request(app):
    staff=login(app,2)
    form=staff.get('/helpdesk/new?organization_id=1&service_code=access')
    assert form.status_code==200 and 'name="requester_id"' in form.text
    data=service_payload(staff,'access',service_system='CRM',service_role='Operator',service_reason='Work',requester_id=1)
    assert staff.post('/helpdesk/new',data={**data,'requester_id':4}).status_code==403
    result=staff.post('/helpdesk/new',data=data)
    assert result.status_code==302
    applicant=login(app,1)
    assert 'Доступ к системе' in applicant.get(result.location).text
    staff.get(MANAGE)
    assert staff.post(MANAGE,data={'organization_id':1,'code':'access','enabled':'no','revision':0,'csrf_token':csrf(staff)}).status_code==303
    assert 'Доступ к системе' in applicant.get(result.location).text
    with app.app_context():
        t=Ticket.query.one()
        assert t.status=='new' and t.requester_id==1 and ServiceRequest.query.one().catalog_revision==0
    assert re.search(r'№\d+',applicant.get(result.location).text)


def test_catalog_browser_workflow(app):
    import os
    from threading import Thread

    from playwright.sync_api import expect, sync_playwright
    from werkzeug.serving import make_server

    executable = os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE')
    if not executable:
        pytest.skip('Browser executable explicitly provided for isolated UI test')
    applicant = login(app,1)
    server = make_server('127.0.0.1', 0, app, threaded=True)
    origin = f'http://127.0.0.1:{server.server_port}'
    app.config['PUBLIC_ORIGIN'] = origin
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=executable, headless=True, args=['--no-sandbox','--disable-dev-shm-usage'])
            context=browser.new_context(viewport={'width':390,'height':844})
            context.add_cookies([{'name':'session','value':applicant.get_cookie('session').value,'url':origin}])
            page=context.new_page()
            page.goto(origin+'/helpdesk/portal')
            page.get_by_role('link',name='Каталог IT-услуг').click()
            expect(page.get_by_role('heading',name='Каталог IT-услуг')).to_be_visible()
            page.get_by_role('heading',name='Доступ к системе').locator('..').get_by_role('link',name='Подать запрос').click()
            page.get_by_label('Система или ресурс').fill('Browser CRM')
            page.get_by_label('Необходимая роль или действие').fill('Read only')
            page.get_by_label('Обоснование рабочих задач').fill('Synthetic browser test')
            page.get_by_label('Запрос и вложения не содержат секретов.').check()
            page.get_by_role('button',name='Создать и открыть чат').click()
            expect(page.get_by_role('heading',name='№1 · Доступ к системе')).to_be_visible()
            expect(page.get_by_text('Запрос, не согласование', exact=False)).to_be_visible()
            browser.close()
    finally:
        server.shutdown()
        worker.join(timeout=5)
