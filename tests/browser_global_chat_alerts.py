"""Synthetic Chromium smoke: authenticated site layout + actual chat, no live data."""
import base64
import os
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

from flask import render_template_string
from nacl.public import Box, PrivateKey
from nacl.secret import SecretBox
from nacl.utils import random
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_chat import chat_app, signed_in
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user


def main():
    with tempfile.TemporaryDirectory(prefix='chat-alert-browser-') as tmp:
        os.environ['CHAT_TEST_DATABASE_URI'] = 'sqlite:///' + str(Path(tmp) / 'test.db')
        os.environ.pop('CHAT_TEST_PG_SOCKET', None)
        app, _ = chat_app()
        app.jinja_env.globals['is_module_enabled'] = is_module_enabled
        for endpoint, path in [('global_search.index','/search/'),('help.api_for_endpoint','/help/api/'),('help.index','/help/'),('help.section','/help/<key>')]:
            app.add_url_rule(path, endpoint, lambda **kwargs: '')

        @app.get('/workspace-test/')
        def workspace():
            return render_template_string("{% extends 'base/base.html' %}{% block content %}<h1>Тестовая рабочая страница</h1>{% endblock %}",
                current_user=get_current_user(), menu=SimpleNamespace(draw=lambda endpoint: ''), applicant_only=False, has_chat_access=True)

        sender, recipient = signed_in(app,1), signed_in(app,2)
        keys = [PrivateKey.generate(), PrivateKey.generate()]
        b64 = lambda value: base64.b64encode(bytes(value)).decode()
        pubs = {str(i):b64(key.public_key) for i,key in enumerate(keys,1)}
        for i,c in enumerate((sender,recipient),1):
            assert c.post('/chat/api/me/key',json={'public_key':pubs[str(i)],'private_key':b64(keys[i-1])}).status_code==200
        rid = sender.post('/chat/api/dm/2').json['id']
        def send(client, index):
            key=random(32)
            packet=dict(keys=pubs,envelopes={str(i):b64(Box(keys[index],k.public_key).encrypt(key)) for i,k in enumerate(keys,1)}, ciphertext=b64(SecretBox(key).encrypt(b'{"type":"text","text":"synthetic"}')), message_type='text')
            result=client.post(f'/chat/api/rooms/{rid}/messages',json=packet)
            assert result.status_code==201,result.text
            return result.json['id']
        server=make_server('127.0.0.1',0,app,threaded=True)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        origin=f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE') or None,headless=True,args=['--no-sandbox','--disable-dev-shm-usage','--autoplay-policy=no-user-gesture-required'])
                ctx=browser.new_context()
                ctx.route('**/*',lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
                ctx.add_cookies([{'name':'session','value':recipient.get_cookie('session').value,'url':origin}])
                ctx.add_init_script('''window.liveAudioCount=0; const play=HTMLMediaElement.prototype.play; HTMLMediaElement.prototype.play=function(){const audible=!this.muted && this.src.includes('message-notification.wav');return play.call(this).then(()=>{if(audible)window.liveAudioCount++;});};''')
                page=ctx.new_page(); page.goto(origin+'/workspace-test/');page.wait_for_function('window.chatAlertSocket?.connected');page.locator('#main-content').click()
                chat=ctx.new_page();chat.goto(origin+'/chat/');chat.wait_for_function('window.chatAlertSocket?.connected');chat.locator('#room-search').click()
                page.bring_to_front();page.locator('#main-content').click()
                assert page.locator('#global-chat-alerts').is_hidden()
                mid=send(sender,0)
                page.wait_for_function('(mid)=>!!JSON.parse(localStorage.getItem("chat.alert.played.2")||"{}")[mid]',arg=mid)
                page.wait_for_timeout(900)
                assert sum(p.evaluate('window.liveAudioCount') for p in (page,chat))==1
                assert page.locator('#global-chat-alert-link').get_attribute('href')==f'/chat/?room={rid}&account=2'
                # Local room mute shared by both tabs, independent of OS push.
                page.evaluate('(rid)=>localStorage.setItem("chat.sound.2",JSON.stringify({[rid]:false}))',rid)
                page.locator('#global-chat-alert-close').click();chat.locator('#global-chat-alert-close').click()
                send(sender,0);page.wait_for_timeout(900)
                assert sum(p.evaluate('window.liveAudioCount') for p in (page,chat))==1
                assert page.locator('#global-chat-alerts').is_hidden()
                page.evaluate('localStorage.removeItem("chat.sound.2")')
                send(recipient,1);page.wait_for_timeout(900)
                assert sum(p.evaluate('window.liveAudioCount') for p in (page,chat))==1
                send(sender,0);page.locator('#global-chat-alert-link').wait_for(state='visible')
                page.locator('#global-chat-alert-link').click()
                page.wait_for_url('**/chat/')
                page.wait_for_function('(id)=>Number(sessionStorage.getItem("chat.room.2"))===id',arg=rid)
                assert page.locator(f'#room-open-{rid}').count()==1
                browser.close()
            print('PASS: global live alert, same-account two-tab dedup, local mute, no self alert, correct chat navigation')
        finally:
            server.shutdown()


if __name__=='__main__':
    main()
