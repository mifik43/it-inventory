"""Clipboard images use the existing private per-room attachment queue; explicit send only."""
import base64
import json
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from nacl.public import Box, PrivateKey
from nacl.secret import SecretBox
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]

class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='chat-paste-test-') as tmp:
        os.environ['CHAT_TEST_DATABASE_URI']='sqlite:///'+str(Path(tmp)/'chat.sqlite')
        os.environ.pop('CHAT_TEST_PG_SOCKET',None)
        from test_chat import chat_app, signed_in
        app,_=chat_app()
        users={uid:signed_in(app,uid) for uid in (1,2)}
        keys={uid:PrivateKey.generate() for uid in users}
        for uid,client in users.items():
            key=keys[uid]
            assert client.post('/chat/api/me/key',json={'public_key':base64.b64encode(bytes(key.public_key)).decode(),'private_key':base64.b64encode(bytes(key)).decode()}).status_code==200
        rooms=[users[1].post('/chat/api/rooms',json={'name':name,'is_group':True,'is_private':True,'member_ids':[2]}).json['id'] for name in ('Clipboard A','Clipboard B')]
        session=users[2].get_cookie('session').value
        server=make_server('127.0.0.1',0,app,threaded=True,request_handler=QuietHandler)
        origin=f'http://127.0.0.1:{server.server_port}'
        Thread(target=server.serve_forever,daemon=True).start()
        try:
            with sync_playwright() as pw:
                args={'headless':True,'args':['--no-sandbox','--disable-dev-shm-usage']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):args['executable_path']=os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser=pw.chromium.launch(**args)
                for width,height in [(1280,800),(390,844)]:
                    ctx=browser.new_context(viewport={'width':width,'height':height})
                    ctx.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
                    ctx.add_cookies([{'name':'session','value':session,'url':origin}]);page=ctx.new_page()
                    page.goto(origin+'/chat/');expect(page.locator('#sync-label')).to_contain_text('Ключ готов',timeout=15000)
                    input=page.locator('#msg-input');queue=page.locator('#attachment-queue');send=page.locator('#send-attachments')
                    def open_room(index):
                        if width<600 and page.locator('#back').is_visible():page.locator('#back').click()
                        page.locator(f'#room-open-{rooms[index]}').click();expect(page.locator('#chat-title')).to_have_text('Clipboard '+('A' if index==0 else 'B'))
                    def paste(mime='image/png',text='',name='fixture.png'):
                        return input.evaluate('''(el,opt)=>{const dt=new DataTransfer();if(opt.text)dt.setData('text/plain',opt.text);if(opt.mime){const bytes=Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0uUAAAAASUVORK5CYII='),c=>c.charCodeAt(0));dt.items.add(new File([bytes],opt.name,{type:opt.mime,lastModified:100}));}const event=new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true});el.dispatchEvent(event);return event.defaultPrevented;}''',{'mime':mime,'text':text,'name':name})
                    posts=[];page.on('request',lambda r:posts.append(r.url) if r.method=='POST' and '/messages' in r.url else None)
                    def drop(name):
                        return page.locator('#main').evaluate('''(el,name)=>{const dt=new DataTransfer();dt.items.add(new File(['sample'],name,{type:'text/plain',lastModified:100}));const event=new DragEvent('drop',{dataTransfer:dt,bubbles:true,cancelable:true});el.dispatchEvent(event);return event.defaultPrevented;}''',name)
                    assert drop('no-room.txt');expect(queue).to_be_hidden();assert not posts
                    open_room(0);input.fill('unsent note');expect(queue).to_be_hidden()
                    assert drop('drag-and-drop.txt');expect(queue.locator('.attachment-queue-name')).to_have_text('drag-and-drop.txt')
                    queue.locator('.attachment-remove').click();expect(queue).to_be_hidden();assert not posts
                    assert not paste('', 'ordinary text');assert not paste('image/png','mixed text');assert not paste('image/svg+xml');expect(queue).to_be_hidden()
                    assert paste(name=f'fixture-{width}.png'),'image-only clipboard should be handled'
                    expect(queue).to_be_visible();expect(send).to_have_text('Отправить файлы (1)');expect(input).to_have_value('unsent note');assert not posts
                    thumb=queue.get_by_role('button',name=f'Предпросмотр fixture-{width}.png')
                    expect(thumb).to_be_visible();box=thumb.bounding_box();assert box['width']>=44 and box['height']>=44
                    first_url=thumb.locator('img').get_attribute('src');assert first_url.startswith('blob:')
                    thumb.click();preview=page.locator('#attachment-preview');expect(preview).to_be_visible()
                    expect(page.locator('#attachment-preview-title')).to_have_text(f'fixture-{width}.png')
                    expect(page.locator('#attachment-preview-image')).to_be_visible()
                    page.wait_for_function("document.querySelector('#attachment-preview-image').naturalWidth > 0")
                    expect(page.locator('#attachment-preview-image')).to_have_attribute('src',first_url)
                    assert not posts
                    page.keyboard.press('Escape');expect(preview).to_be_hidden()
                    expect(page.locator('#attachment-preview-image')).not_to_have_attribute('src',first_url)
                    assert paste(name=f'fixture-{width}.png');expect(send).to_have_text('Отправить файлы (1)')
                    # Changing rooms revokes the first room's local object URL
                    # and leaves both attachment and text drafts isolated.
                    open_room(1);expect(queue).to_be_hidden()
                    assert not page.evaluate('async url=>{try{await fetch(url);return true;}catch{return false;}}',first_url)
                    input.fill('separate draft');assert paste(name=f'other-{width}.png');expect(queue).to_be_visible()
                    other_url=queue.locator('img').get_attribute('src')
                    queue.locator('.attachment-remove').click();expect(queue).to_be_hidden()
                    assert not page.evaluate('async url=>{try{await fetch(url);return true;}catch{return false;}}',other_url)
                    # Documents / SVG remain ordinary files and are never put into a raster preview.
                    page.locator('#file-input').set_input_files({'name':'test.svg','mimeType':'image/svg+xml','buffer':b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'})
                    expect(queue.locator('.attachment-file-icon')).to_be_visible();expect(queue.locator('img')).to_have_count(0)
                    queue.locator('.attachment-remove').click();expect(queue).to_be_hidden()
                    page.locator('#file-input').set_input_files({'name':'empty.txt','mimeType':'text/plain','buffer':b''})
                    expect(queue).to_be_hidden();assert not posts
                    open_room(0);expect(queue).to_be_visible();expect(input).to_have_value('unsent note');expect(send).to_have_text('Отправить файлы (1)');assert not posts
                    second_url=thumb.locator('img').get_attribute('src');assert second_url!=first_url
                    # Browser back/forward-cache lifecycle revokes and recreates the local preview.
                    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
                    assert not page.evaluate('async url=>{try{await fetch(url);return true;}catch{return false;}}',second_url)
                    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
                    third_url=thumb.locator('img').get_attribute('src');assert third_url!=second_url
                    # Explicit send keeps the encryption and original file unchanged.
                    send.click();expect(queue).to_be_hidden(timeout=15000);expect(input).to_have_value('unsent note');assert len(posts)==1 and f'/rooms/{rooms[0]}/messages' in posts[0],posts
                    assert not page.evaluate('async url=>{try{await fetch(url);return true;}catch{return false;}}',third_url)
                    messages=users[1].get(f'/chat/api/rooms/{rooms[0]}/messages').json
                    sent=next(msg for msg in messages if msg['message_type']=='file' and f'fixture-{width}.png' in SecretBox(Box(keys[1],keys[2].public_key).decrypt(base64.b64decode(msg['envelope']))).decrypt(base64.b64decode(msg['ciphertext'])).decode())
                    raw=SecretBox(Box(keys[1],keys[2].public_key).decrypt(base64.b64decode(sent['envelope']))).decrypt(base64.b64decode(sent['ciphertext']))
                    decoded=json.loads(raw)
                    assert decoded['name']==f'fixture-{width}.png' and decoded['mime']=='image/png' and decoded['data_b64']=='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0uUAAAAASUVORK5CYII='
                    assert users[1].get(f'/chat/api/rooms/{rooms[1]}/messages').json==[]
                    open_room(1);expect(queue).to_be_hidden();expect(input).to_have_value('separate draft')
                    if os.getenv('CHAT_PREVIEW_SCREENSHOTS'):
                        out=Path(os.environ['CHAT_PREVIEW_SCREENSHOTS']);out.mkdir(parents=True,exist_ok=True)
                        # Synthetic training image, no real records or employee data.
                        input.evaluate('''async el=>{const c=document.createElement('canvas');c.width=640;c.height=340;const g=c.getContext('2d');g.fillStyle='#f0f4f7';g.fillRect(0,0,640,340);g.fillStyle='#23384b';g.fillRect(0,0,640,65);g.font='bold 25px sans-serif';g.fillStyle='white';g.fillText('DEMO · INVENTORY',28,42);g.font='20px sans-serif';g.fillStyle='#23384b';g.fillText('Example attachment',28,110);for(let i=0;i<3;i++){g.fillStyle=['#3679c9','#62a08a','#db9d4c'][i];g.fillRect(30,145+i*52,260+i*75,29);}const blob=await new Promise(r=>c.toBlob(r,'image/png'));const dt=new DataTransfer();dt.items.add(new File([blob],'demo-report.png',{type:'image/png'}));el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true}));}''')
                        expect(queue.get_by_role('button',name='Предпросмотр demo-report.png')).to_be_visible()
                        page.locator('#msg-input').fill('Посмотрите вложение перед отправкой')
                        expect(page.locator('#chat-action-toast')).to_be_hidden(timeout=5000)
                        page.screenshot(path=str(out/f'queue-{width}.png'))
                        queue.get_by_role('button',name='Предпросмотр demo-report.png').click()
                        page.wait_for_function("document.querySelector('#attachment-preview-image').naturalWidth===640")
                        page.screenshot(path=str(out/f'preview-{width}.png'))
                        page.keyboard.press('Escape');queue.locator('.attachment-remove').click()
                        expect(queue).to_be_hidden();assert len(posts)==1
                    ctx.close();print(f'Clipboard image and local attachment preview {width}: PASS')
                browser.close()
        finally:server.shutdown()

if __name__=='__main__':main()
