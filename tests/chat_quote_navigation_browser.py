"""Encrypted reply navigation in real Chromium with isolated synthetic chat data."""
import base64
import json
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from nacl.public import Box, PrivateKey
from nacl.secret import SecretBox
from nacl.utils import random
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def b64(value):
    return base64.b64encode(bytes(value)).decode()


def main():
    with tempfile.TemporaryDirectory(prefix='chat-quote-browser-') as tmp:
        os.environ['CHAT_TEST_DATABASE_URI'] = 'sqlite:///' + str(Path(tmp) / 'chat.sqlite')
        os.environ.pop('CHAT_TEST_PG_SOCKET', None)
        from test_chat import chat_app, signed_in
        app, _ = chat_app()
        clients = {uid: signed_in(app, uid) for uid in (1, 2, 3)}
        keys = {uid: PrivateKey.generate() for uid in clients}
        pubs = {str(uid): b64(key.public_key) for uid, key in keys.items()}
        for uid, client in clients.items():
            assert client.post('/chat/api/me/key', json={
                'public_key': pubs[str(uid)], 'private_key': b64(keys[uid]),
            }).status_code == 200
        rooms = [clients[1].post('/chat/api/rooms', json={
            'name': name, 'is_group': True, 'is_private': True, 'member_ids': [2],
        }).json['id'] for name in ('Quote long history', 'Quote mobile')]
        private = clients[3].post('/chat/api/rooms', json={
            'name': 'Outsider fixture', 'is_group': True, 'is_private': True,
        }).json['id']

        def send(room, author, text, reply=None):
            key = random(32)
            recipient_ids = (3,) if room == private else (1, 2)
            payload = {'type':'text','room_id':room,'sender_id':author,'text':text}
            if reply:
                payload['reply']={'id': reply, 'author':'Fixture', 'quote':'Synthetic quote'}
            response = clients[author].post(f'/chat/api/rooms/{room}/messages', json={
                'keys': {str(uid):pubs[str(uid)] for uid in recipient_ids},
                'envelopes': {str(uid):b64(Box(keys[author],keys[uid].public_key).encrypt(key)) for uid in recipient_ids},
                'ciphertext':b64(SecretBox(key).encrypt(json.dumps(payload).encode())),
                'message_type':'text',
            })
            assert response.status_code == 201, response.status_code
            return response.json['id']

        long_room, mobile = rooms
        foreign_id = send(private, 3, 'Foreign private text never visible')
        source = send(long_room, 1, 'Old quoted source')
        for i in range(45):
            send(long_room, 1, f'History {i}\n' + 'Long synthetic filler\n' * 4)
        reply = send(long_room, 1, 'Reply about old history', source)
        inaccessible = send(long_room, 1, 'Unavailable quote', foreign_id)
        mobile_src = send(mobile, 1, 'Mobile original')
        for i in range(10):
            send(mobile, 1, f'Mobile filler {i}\n' + 'Synthetic filler\n' * 5)
        mobile_reply = send(mobile, 2, 'Filtered mobile reply', mobile_src)
        assert clients[2].get(f'/chat/api/rooms/{private}/messages').status_code == 403
        assert clients[3].get(f'/chat/api/rooms/{long_room}/messages').status_code == 403
        assert clients[2].put(f'/chat/api/rooms/{long_room}/read-cursor', json={'message_id':inaccessible}).status_code == 200
        assert clients[2].put(f'/chat/api/rooms/{mobile}/read-cursor', json={'message_id':mobile_reply}).status_code == 200
        session = clients[2].get_cookie('session').value
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        origin = f'http://127.0.0.1:{server.server_port}'
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox','--disable-dev-shm-usage']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path']=os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser=pw.chromium.launch(**args)
                context=browser.new_context(viewport={'width':1280,'height':820},service_workers='block')
                context.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
                context.add_cookies([{'name':'session','value':session,'url':origin}])
                page=context.new_page()
                page.goto(origin+'/chat/')
                expect(page.locator('#sync-label')).to_contain_text('Ключ готов',timeout=15000)

                def row(mid):
                    return page.locator('#message-'+str(mid))

                def open_room(room,name):
                    page.locator(f'#room-open-{room}').click()
                    expect(page.locator('#chat-title')).to_have_text(name)
                    expect(page.locator('#messages .msg').first).to_be_visible(timeout=15000)

                def jump(mid,target):
                    row(mid).locator('.reply-quote').click()
                    expect(row(target)).to_have_class(__import__('re').compile('quote-jump-highlight'),timeout=15000)
                    assert row(target).evaluate('''el=>{const r=el.getBoundingClientRect(),b=document.getElementById('messages').getBoundingClientRect();return r.top<b.bottom&&r.bottom>b.top}''')
                    expect(page.locator('#quote-return')).to_be_visible()

                open_room(long_room,'Quote long history')
                assert page.locator('#messages .msg').count()==40
                expect(row(source)).to_have_count(0)
                expect(page.locator('#quote-return')).to_be_hidden()
                page.locator('#msg-input').fill('Desktop unsent fixture draft')
                jump(reply,source)
                expect(row(reply)).to_have_count(0)
                expect(page.locator('#msg-input')).to_have_value('Desktop unsent fixture draft')
                new_id=send(long_room,1,'New incoming while looking at the old quote')
                page.evaluate('loadRooms()')
                expect(page.locator('#latest-unread-count')).to_have_text('1')
                expect(row(new_id)).to_have_count(0)
                assert clients[2].get(f'/chat/api/rooms/{long_room}/read-cursor').json['message_id']==inaccessible
                page.locator('#quote-return').click()
                expect(row(reply)).to_have_class(__import__('re').compile('quote-jump-highlight'),timeout=15000)
                expect(row(new_id)).to_be_attached()
                expect(page.locator('#quote-return')).to_be_hidden()
                expect(page.locator('#msg-input')).to_have_value('Desktop unsent fixture draft')

                # A foreign-ID reference is searched only in the open room;
                # no foreign body or return bookmark may appear.
                row(inaccessible).locator('.reply-quote').click()
                expect(page.locator('#chat-action-toast')).to_have_text('Сообщение больше недоступно')
                expect(row(foreign_id)).to_have_count(0)
                expect(page.locator('#messages')).not_to_contain_text('Foreign private text never visible')
                expect(page.locator('#quote-return')).to_be_hidden()
                expect(page.locator('#chat-title')).to_have_text('Quote long history')

                # Delay a quote lookup to prove that leaving and reopening a
                # conversation cannot apply its stale asynchronous response.
                page.evaluate('''rid=>{const original=window.fetch;window.__heldQuote=false;
                    window.fetch=function(...args){
                      if(!window.__heldQuote&&String(args[0]).includes('/rooms/'+rid+'/messages?')&&String(args[0]).includes('before_id=')){
                        return new Promise(resolve=>{window.__heldQuote=true;window.__releaseQuote=()=>{window.fetch=original;resolve(original.apply(window,args));};});
                      }
                      return original.apply(window,args);
                    };}''',long_room)
                row(reply).locator('.reply-quote').click()
                page.wait_for_function('window.__heldQuote===true')
                page.set_viewport_size({'width':390,'height':844})
                page.locator('#back').click()
                open_room(mobile,'Quote mobile')
                page.evaluate('window.__releaseQuote()')
                page.wait_for_timeout(500)
                expect(page.locator('#chat-title')).to_have_text('Quote mobile')
                expect(row(source)).to_have_count(0)
                expect(page.locator('#quote-return')).to_be_hidden()
                expect(page.locator('#msg-input')).to_have_value('')
                page.locator('#msg-input').fill('Mobile unsent fixture draft')
                # A local search may hide the original, even on the loaded page.
                page.locator('#chat-tools').evaluate('(el)=>el.open=true')
                page.locator('#message-search').fill('Filtered mobile reply')
                expect(row(mobile_src)).to_have_count(0)
                jump(mobile_reply,mobile_src)
                expect(page.locator('#message-search')).to_have_value('')
                assert page.locator('#quote-return').evaluate('''el=>{const r=el.getBoundingClientRect();
                    const buttons=['latest','unread-jump'].map(id=>document.getElementById(id)).filter(b=>!b.hidden);
                    return r.left>=0 && r.right<=innerWidth && buttons.every(b=>r.right<=b.getBoundingClientRect().left);}''')
                page.locator('#quote-return').click()
                expect(row(mobile_reply)).to_have_class(__import__('re').compile('quote-jump-highlight'))
                expect(page.locator('#msg-input')).to_have_value('Mobile unsent fixture draft')
                expect(page.locator('#quote-return')).to_be_hidden()
                # Starting a fresh navigation clears the previous bookmark.
                jump(mobile_reply,mobile_src)
                page.locator('#back').click()
                open_room(long_room,'Quote long history')
                expect(page.locator('#quote-return')).to_be_hidden()
                expect(page.locator('#msg-input')).to_have_value('Desktop unsent fixture draft')
                context.close()
                browser.close()
        finally:
            server.shutdown()
    print('Chat quote navigation OK: 1280/390, old and loaded/filtered sources, return, draft, unread and foreign/stale boundary')


if __name__ == '__main__':
    main()
