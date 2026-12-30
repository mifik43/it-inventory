"""Exercise the existing HelpDesk attachment retry in real Chromium, disposable PostgreSQL only."""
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

from config import config
from models import (
    Organization,
    Permission,
    Role,
    Ticket,
    TicketAttachment,
    TicketEvent,
    User,
    UserRole,
    db,
)
from templates.auth.policy import hash_password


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
    from templates.helpdesk.files import directory

    password = 'synthetic-helpdesk-retry-pass'
    with tempfile.TemporaryDirectory(prefix='helpdesk-attachment-retry-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org = Organization(name='HelpDesk fixture office')
            db.session.add(org)
            db.session.flush()
            role = Role(name='Fixture support applicant',
                        permissions=Permission.query.filter(Permission.name=='helpdesk_submit').all())
            user = User(username='attachment_owner', organization_id=org.id, is_active=True,
                        password_hash=hash_password(password))
            peer = User(username='attachment_peer', organization_id=org.id, is_active=True,
                        password_hash=hash_password(password))
            db.session.add_all([role, user, peer])
            db.session.flush()
            db.session.add_all([UserRole(user_id=user.id, role_id=role.id), UserRole(user_id=peer.id, role_id=role.id)])
            uid = user.id
            db.session.commit()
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

                def login(key, width=1280):
                    context = browser.new_context(viewport={'width': width, 'height': 844}, service_workers='block')
                    context.route('**/*', lambda route: route.continue_()
                                  if route.request.url.startswith(origin + '/') else route.abort())
                    page = context.new_page()
                    page.goto(origin+'/users/login')
                    page.locator('[name=username]').fill('attachment_'+key)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()
                    return page

                peer_page = login('peer', 390)
                failures = []
                for width in (1280, 390):
                    page = login('owner', width)
                    page.goto(origin+'/helpdesk/new?chat=1')
                    page.locator('#title').fill(f'Fixture attachment incident {width}')
                    page.locator('#description').fill('Synthetic incident')
                    creation = page.locator('.desk-form form[method=post]')
                    create_key = creation.locator('[name=request_key]').input_value()
                    creation_file = creation.locator('[name=attachments]')
                    creation_file.set_input_files({'name':'initial.txt','mimeType':'text/plain','buffer':b'alpha'})
                    # A lost navigation response at ticket creation leaves the
                    # original form and request key in the browser as well.
                    codes = creation.evaluate('''async form => {
                        const results = [];
                        for (let i=0; i<2; i++) {
                            const response = await fetch(form.getAttribute('action') || location.href, {method:'POST',
                                body:new FormData(form), credentials:'same-origin'});
                            results.push(response.status);
                        }
                        return results;
                    }''')
                    assert codes == [200, 200], codes
                    expect(creation.locator('[name=request_key]')).to_have_value(create_key)
                    with app.app_context():
                        ticket = Ticket.query.filter_by(title=f'Fixture attachment incident {width}').one()
                        initial_event = TicketEvent.query.filter_by(chat_request_key=create_key).one()
                        assert (directory()/initial_event.attachments[0].storage_key).read_bytes() == b'alpha'
                        initial_tid = ticket.id
                    creation_file.set_input_files({'name':'initial.txt','mimeType':'text/plain','buffer':b'bravo'})
                    with page.expect_response(lambda response: response.request.method == 'POST'
                                              and '/helpdesk/new' in response.url) as creation_conflict:
                        creation.get_by_role('button', name='Создать и открыть чат').click()
                    if creation_conflict.value.status != 409:
                        failures.append((width, 'creation', creation_conflict.value.status))
                    else:
                        expect(page.get_by_text('Вложения отличаются от ранее созданной заявки', exact=False)).to_be_visible()
                    page.goto(origin+f'/helpdesk/chats/{initial_tid}')
                    expect(page.get_by_role('heading', name=f'Fixture attachment incident {width}', exact=False)).to_be_visible()
                    composer = page.locator('form[data-control=send]')
                    old_key = composer.locator('[name=key]').input_value()
                    page.locator('#support-comment').fill('Fixture report')
                    file = composer.locator('[name=attachments]')
                    file.set_input_files({'name':'evidence.txt','mimeType':'text/plain','buffer':b'alpha'})
                    # Submit the real browser form but do not consume its
                    # navigation result: the server commits while the user
                    # retains the original form/request key after an ambiguous response.
                    codes = composer.evaluate('''async form => {
                        const results = [];
                        for (let i=0; i<2; i++) {
                            const response = await fetch(form.getAttribute('action'), {method:'POST', body:new FormData(form),
                                credentials:'same-origin', headers:{Accept:'application/json'}});
                            results.push(response.status);
                        }
                        return results;
                    }''')
                    assert codes == [200, 200], codes
                    expect(composer.locator('[name=key]')).to_have_value(old_key)
                    with app.app_context():
                        ticket = Ticket.query.filter_by(title=f'Fixture attachment incident {width}').one()
                        assert ticket.requester_id == uid
                        event = TicketEvent.query.filter_by(chat_request_key=old_key).one()
                        first_file = event.attachments[0]
                        first_id = first_file.id
                        ticket_id = ticket.id
                        assert (directory()/first_file.storage_key).read_bytes() == b'alpha'
                    # Same key, comment, filename and byte count; only the bytes
                    # have changed. A success redirect would silently lose bravo.
                    file.set_input_files({'name':'evidence.txt','mimeType':'text/plain','buffer':b'bravo'})
                    with page.expect_response(lambda response: response.request.method == 'POST'
                                              and '/helpdesk/chats/' in response.url) as conflict:
                        composer.get_by_role('button', name='Отправить').click()
                    if conflict.value.status != 409:
                        failures.append((width, 'send', conflict.value.status))
                        page.context.close()
                        continue
                    expect(page.get_by_text('Вложения', exact=False).filter(has_text='заново')).to_be_visible()
                    expect(page.locator('#support-comment')).to_have_value('Fixture report')
                    assert composer.locator('[name=key]').input_value() != old_key
                    # Explicitly send the changed file as a new message.
                    composer.locator('[name=attachments]').set_input_files({'name':'evidence.txt','mimeType':'text/plain','buffer':b'bravo'})
                    composer.get_by_role('button', name='Отправить').click()
                    expect(page.locator('#support-messages').get_by_text('evidence.txt', exact=False)).to_have_count(2)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
                    with app.app_context():
                        attachments = TicketAttachment.query.join(TicketEvent).filter(TicketEvent.ticket_id==ticket_id).order_by(TicketAttachment.id).all()
                        assert len(attachments)==3
                        assert [(directory()/item.storage_key).read_bytes() for item in attachments] == [b'alpha', b'alpha', b'bravo']
                        assert TicketEvent.query.filter_by(chat_request_key=old_key).count()==1
                    assert peer_page.goto(origin+f'/helpdesk/{ticket_id}/files/{first_id}').status == 404
                    page.context.close()
                peer_page.context.close()
                browser.close()
                assert not failures, f'Changed attachment replay reported success: {failures}'
        finally:
            server.shutdown()
            thread.join(timeout=5)
        print('HelpDesk attachment retry browser OK: desktop/mobile retained key, same name/size changed bytes conflict, explicit resend, scoped download')


if __name__ == '__main__':
    main()
