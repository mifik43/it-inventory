"""Synthetic PostgreSQL/browser regression for atomic chat creation and repeated taps."""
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
os.environ['RECURRING_TASKS_BACKGROUND'] = 'false'

from config import config
from models import Organization, Permission, Role, User, UserRole, db
from templates.auth.policy import hash_password
from templates.chat.chat_models import ChatRoom, ChatRoomMember


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1'
            or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from templates.base.database_helper import init_db

    with tempfile.TemporaryDirectory(prefix='chat-create-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            local, foreign = Organization(name='Chat browser office'), Organization(name='Foreign chat office')
            db.session.add_all([local, foreign])
            db.session.flush()
            role = Role(name='Browser chat role', permissions=Permission.query.filter(
                Permission.name == 'chat_access').all())
            users = [User(username=name, organization_id=org.id,
                          password_hash=hash_password('synthetic-chat-pass'), is_active=True)
                     for name, org in [('chat_browser_owner', local), ('chat_browser_recipient', local),
                                       ('chat_browser_foreign', foreign)]]
            db.session.add_all([role, *users])
            db.session.flush()
            db.session.add_all([UserRole(user_id=user.id, role_id=role.id) for user in users])
            db.session.commit()
            owner_id, recipient_id, foreign_id = [user.id for user in users]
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
                context = browser.new_context(viewport={'width': 1280, 'height': 800}, service_workers='block')
                context.route('**/*', lambda route: route.continue_()
                              if route.request.url.startswith(origin + '/') else route.abort())
                page = context.new_page()
                page.goto(origin + '/users/login')
                page.locator('[name=username]').fill('chat_browser_owner')
                page.locator('[name=password]').fill('synthetic-chat-pass')
                page.get_by_role('button', name='Войти', exact=True).click()
                page.goto(origin + '/chat/')
                page.wait_for_function("typeof window.openCreateRoomDialog === 'function'")
                state = {'name': '', 'alerts': [], 'posts': 0, 'fail': False}
                def handle_dialog(dialog):
                    if dialog.type == 'prompt':
                        dialog.accept(state['name'])
                    elif dialog.type == 'confirm':
                        dialog.accept()
                    else:
                        state['alerts'].append(dialog.message)
                        dialog.dismiss()
                page.on('dialog', handle_dialog)
                def handle_create(route):
                    if route.request.method != 'POST':
                        route.continue_()
                        return
                    state['posts'] += 1
                    if state['fail']:
                        route.fulfill(status=500, json={'error':'Не удалось создать чат, попробуйте позже'})
                    else:
                        route.continue_()
                page.route('**/chat/api/rooms', handle_create)
                for name, viewport in [('Desktop private room', {'width':1280,'height':800}),
                                       ('Mobile private room', {'width':390,'height':844})]:
                    page.set_viewport_size(viewport)
                    if viewport['width'] < 500:
                        # Mobile switches to the active chat after creation.
                        page.locator('#back').click()
                        expect(page.get_by_role('button', name='Новый чат')).to_be_visible()
                        expect(page.locator('body')).not_to_have_class('in-room')
                    state['name'] = name
                    page.get_by_role('button', name='Новый чат').click()
                    overlay = page.get_by_role('dialog', name='Участники нового чата')
                    expect(overlay).to_be_visible()
                    member = overlay.locator(f'input[value="{recipient_id}"]')
                    member.check()
                    expect(overlay.locator(f'input[value="{foreign_id}"]')).to_have_count(0)
                    submit = overlay.get_by_role('button', name='Создать', exact=True)
                    if viewport['width'] == 1280:
                        state['fail'] = True
                        submit.click()
                        expect(overlay.get_by_role('status')).to_contain_text('Не удалось создать чат')
                        expect(member).to_be_checked()
                        expect(submit).to_be_enabled()
                        state['fail'] = False
                    count_before = state['posts']
                    # Rapid repeat taps hit the actual rendered button before any
                    # network response. Disabled buttons must ignore the second tap.
                    submit.evaluate('button => { button.click(); button.click(); }')
                    expect(overlay).to_be_hidden()
                    page.wait_for_function('(name)=>document.querySelector("#chat-title").textContent===name', arg=name)
                    assert state['posts'] == count_before + 1, 'duplicate create POST'
                    assert not state['alerts']
                    with app.app_context():
                        room = ChatRoom.query.filter_by(name=name).one()
                        assert room.is_private and room.creator_id == owner_id
                        assert {m.user_id for m in ChatRoomMember.query.filter_by(room_id=room.id)} == {owner_id, recipient_id}
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('Chat room create desktop/mobile browser workflow passed')


if __name__ == '__main__':
    main()
