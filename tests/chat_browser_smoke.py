"""Manual Chromium smoke test. Requires local chromedriver; isolated temporary DB."""

import os, sys, threading, subprocess, time, socket, tempfile
from pathlib import Path
import requests
from werkzeug.serving import make_server

root = Path(__file__).resolve().parents[1]
_db_file = tempfile.NamedTemporaryFile(prefix="chat-browser-smoke-", suffix=".sqlite", delete=False)
_db_file.close()
_download_dir = tempfile.TemporaryDirectory(prefix="chat-browser-downloads-")
os.environ["CHAT_TEST_DATABASE_URI"] = "sqlite:///" + _db_file.name
sys.path.insert(0, str(root / "tests"))
sys.path.insert(0, str(root))
from test_chat import chat_app, signed_in, grant_cross_org_chat_members

app, sio = chat_app()
grant_cross_org_chat_members(app)
from models import db, User
with app.app_context():
    User.query.update({User.organization_id: 1})
    db.session.commit()
server = make_server("127.0.0.1", 0, app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = "http://127.0.0.1:" + str(server.server_port)
s = socket.socket()
s.bind(("127.0.0.1", 0))
port = s.getsockname()[1]
s.close()
driver = subprocess.Popen(
    ["chromedriver", "--port=" + str(port)],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
wd = "http://127.0.0.1:" + str(port)
ids = []


def cmd(path, data=None):
    r = requests.request(
        "GET" if data is None else "POST", wd + path, json=data, timeout=25
    )
    r.raise_for_status()
    return r.json()["value"]


def run(i, js):
    return cmd("/session/" + i + "/execute/sync", {"script": js, "args": []})


def wait(i, js):
    for _ in range(60):
        if run(i, js):
            return
        time.sleep(0.2)
    raise Exception(
        "browser check timed out: "
        + js
        + " "
        + str(run(i, "return document.body.innerText.slice(-1200)"))
    )


try:
    time.sleep(1)
    for uid in (1, 2):
        opts = {"args": ["--headless", "--disable-dev-shm-usage", "--no-sandbox",
                         "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                         "--use-file-for-fake-audio-capture=" + str(root / "static/chat/message-notification.wav")],
                "prefs": {"download.default_directory": _download_dir.name,
                          "download.prompt_for_download": False, "download.directory_upgrade": True}}
        if uid == 2:
            opts["mobileEmulation"] = {
                "deviceMetrics": {
                    "width": 390,
                    "height": 844,
                    "pixelRatio": 2,
                    "mobile": True,
                    "touch": True,
                }
            }
        i = cmd(
            "/session",
            {
                "capabilities": {
                    "alwaysMatch": {"browserName": "chrome", "goog:chromeOptions": opts}
                }
            },
        )["sessionId"]
        ids.append(i)
        pre = "/session/" + i
        # Explicitly route headless downloads away from the real user's download folder.
        cmd(pre + "/goog/cdp/execute", {"cmd": "Browser.setDownloadBehavior", "params": {
            "behavior": "allow", "downloadPath": _download_dir.name}})
        cmd(pre + "/url", {"url": base + "/"})
        cmd(
            pre + "/cookie",
            {
                "cookie": {
                    "name": "session",
                    "value": signed_in(app, uid).get_cookie("session").value,
                }
            },
        )
        cmd(pre + "/url", {"url": base + "/chat/"})
        wait(i, "return document.querySelector('#sync-label').textContent.includes('Ключ готов') || document.querySelector('#sync-label').textContent.includes('Чат доступен')")
        wait(
            i,
            "return document.querySelector('#sync-label').innerText.includes('Ключ готов') || document.querySelector('#sync-label').innerText.includes('Чат доступен')",
        )
        run(i, "window.confirm=()=>true;if(!window.identity)document.getElementById('create-device-key').click()")
        wait(i, "return document.querySelector('#sync-label').textContent.includes('Ключ создан на этом ПК') || document.querySelector('#sync-label').textContent.includes('Ключ готов')")
    a, b = ids
    run(a, "openDM(2)")
    wait(a, "return document.body.classList.contains('in-room')")
    run(b, "openDM(1)")
    wait(b, "return document.body.classList.contains('in-room')")
    assert run(a, "document.getElementById('msg-input').value='Первая строка';document.getElementById('msg-input').dispatchEvent(new Event('input',{bubbles:true}));return document.getElementById('message-counter').textContent==='13 / 8000' && document.getElementById('msg-input').style.height!=='0px'")
    run(a, "document.getElementById('msg-input').value='';document.getElementById('msg-input').dispatchEvent(new Event('input',{bubbles:true}))")
    assert run(a, "return document.getElementById('image-display-choice').getClientRects().length===0")
    assert run(a, "const input=document.getElementById('file-input'),transfer=new DataTransfer();transfer.items.add(new File(['demo'],'demo.txt',{type:'text/plain'}));input.files=transfer.files;input.dispatchEvent(new Event('change',{bubbles:true}));return document.querySelectorAll('#attachment-list .attachment-queue-item').length===1")
    assert run(a, "return !document.getElementById('attachment-queue').hidden && document.getElementById('attachment-list').textContent.includes('demo.txt') && document.getElementById('send-attachments').disabled===false")
    assert run(a, "return document.getElementById('image-display-choice').getClientRects().length>0")
    run(a, "document.querySelector('#attachment-list .attachment-remove').click()")
    assert run(a, "return document.getElementById('attachment-queue').hidden")
    run(a, "document.getElementById('msg-input').value='печатаю';document.getElementById('msg-input').dispatchEvent(new Event('input',{bubbles:true}))")
    wait(b, "return document.getElementById('typing-label').textContent.includes('печатает')")
    run(b, "showRoom(null)")
    run(a, "document.querySelector('#msg-input').value='Личный черновик';openDM(3)")
    wait(
        a,
        "return document.getElementById('chat-title').textContent==='u3' && document.querySelector('#msg-input').value===''",
    )
    run(a, "openRoom(1)")
    wait(a, "return document.querySelector('#msg-input').value==='Личный черновик'")
    # Verify room action menu and color controls on desktop and mobile layouts.
    run(a, "document.querySelector('#rooms-list .room-item[data-room-id=\"2\"] .room-more-menu button:nth-child(2)').click()")
    wait(b, "return document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .room-more-menu summary')!==null")
    run(a, "document.querySelector('#rooms-list .room-item[data-room-id=\"2\"] .room-more-menu summary').click()")
    wait(a, "return !!document.querySelector('#rooms-list .room-item[data-room-id=\"2\"] .room-action-panel [role=menuitem]')")
    run(a, "document.querySelector('#rooms-list .room-item[data-room-id=\"2\"] .room-action-panel button:nth-child(2)').click()")
    wait(a, "return document.querySelector('#room-colors-2[open] input[type=color]')!==null")
    run(a, "document.querySelector('#room-colors-2 input[type=color]').value='#336699';document.querySelector('#room-colors-2 input[type=color]').dispatchEvent(new Event('change',{bubbles:true}))")
    wait(a, "return document.querySelector('#rooms-list .room-item[data-room-id=\"2\"]').getAttribute('style').includes('#336699')")
    run(a, "resetRoomColors(2)")
    run(b, "loadRooms()")
    wait(b, "return !!document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .room-more-menu summary')")
    assert run(b, "return document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .room-more-menu summary').getBoundingClientRect().width>0")
    run(
        a,
        "document.querySelector('#msg-input').value='Проверка связи'; sendFromInput()",
    )
    wait(
        a,
        "return document.querySelector('#messages').textContent.includes('Проверка связи')",
    )
    wait(a, "return [...document.querySelectorAll('#rooms-list .room-preview')].some(item=>item.textContent.includes('Проверка связи'))")
    wait(a, "return !!document.querySelector('#messages .message-date')")
    run(a, "document.querySelector('#messages .message-menu summary').click()")
    assert run(a, "return document.querySelector('#messages .message-menu[open] [data-reply]').getBoundingClientRect().width>0")
    run(a, "document.querySelector('#messages .message-menu summary').click()")
    run(a, "document.querySelector('#messages [data-reply]').closest('.msg').querySelector('[aria-label=\"Закрепить сообщение\"]').click()")
    wait(a, "return !!document.querySelector('#messages [aria-label=\"Открепить сообщение\"]')")
    wait(a, "return !document.getElementById('pinned-banner').hidden && document.querySelector('#pinned-banner').textContent.includes('Проверка связи')")
    pinned_id = run(a, "return Number(document.querySelector('#messages [aria-label=\"Открепить сообщение\"]').closest('.msg').id.replace('message-',''))")
    run(a, "document.getElementById('messages').scrollTop=0;document.getElementById('messages').dispatchEvent(new Event('scroll'))")
    run(a, "document.querySelector('#pinned-banner .pinned-preview').click()")
    wait(a, f"return !!document.querySelector('#messages #message-{pinned_id}')")
    wait(b, "return Number(document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .unread-badge')?.textContent || 0) >= 1")
    # Chat organization is personal; archived unread messages remain unread.
    run(b, "document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .room-more-menu summary').click()")
    run(b, "[...document.querySelectorAll('#rooms-list .room-item[data-room-id=\"1\"] [role=menuitem]')].find(button=>button.textContent.includes('В архив')).click()")
    wait(b, "return document.querySelector('#rooms-list .room-item[data-room-id=\"1\"]')?.dataset.preference==='archived'")
    run(b, "document.querySelector('#room-filters [data-filter=archive]').click()")
    wait(b, "return !document.querySelector('#rooms-list .room-item[data-room-id=\"1\"]').hidden && !document.getElementById('archive-unread').hidden")
    run(b, "document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .room-more-menu summary').click()")
    run(b, "[...document.querySelectorAll('#rooms-list .room-item[data-room-id=\"1\"] [role=menuitem]')].find(button=>button.textContent.includes('Вернуть из архива')).click()")
    wait(b, "return document.querySelector('#rooms-list .room-item[data-room-id=\"1\"]')?.dataset.preference==='normal'")
    wait(b, "return document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .room-preview')?.textContent.includes('Проверка связи')")
    assert run(b, "return !JSON.stringify([localStorage,sessionStorage]).includes('Проверка связи')")
    run(b, "document.querySelector('#room-filters [data-filter=unread]').click()")
    assert run(b, "return !document.querySelector('#rooms-list .room-item[data-room-id=\"1\"]').hidden")
    run(b, "document.querySelector('#room-filters [data-filter=group]').click()")
    assert run(b, "return document.querySelector('#rooms-list .room-item[data-room-id=\"1\"]').hidden")
    run(b, "document.querySelector('#room-filters [data-filter=all]').click()")
    run(b, "document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .room-more-menu summary').click()")
    wait(b, "return [...document.querySelectorAll('#rooms-list .room-item[data-room-id=\"1\"] [role=menuitem]')].some(button=>button.textContent.includes('Отметить прочитанным'))")
    run(b, "[...document.querySelectorAll('#rooms-list .room-item[data-room-id=\"1\"] [role=menuitem]')].find(button=>button.textContent.includes('Отметить прочитанным')).click()")
    wait(b, "return !document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .unread-badge')")
    run(a, "doSync()")
    wait(a, "return document.querySelector('#messages .msg.mine .message-read')!==null")
    assert run(a, "return !!document.querySelector('#room-search') && !!document.querySelector('#show-favorites')")
    assert run(a, "return !!document.getElementById('forward-dialog')")
    assert run(a, "return Number(document.getElementById('room-member-count').textContent.match(/\\d+/)?.[0])>=2")
    run(a, "document.getElementById('room-info').click()")
    wait(a, "return document.getElementById('members-panel').style.display==='block'")
    run(a, "document.getElementById('room-menu-members').click()")
    wait(a, "return document.getElementById('members-panel').style.display==='none'")
    run(a, "document.getElementById('room-header-menu').open=true")
    assert run(a, "return ['room-menu-members','room-menu-search','room-menu-pinned','transfer-room'].every(id=>{const el=document.getElementById(id);return !el.hidden&&el.getClientRects().length>0})")
    assert run(a, "return !document.getElementById('room-cover-control').hidden&&document.getElementById('room-cover-control').getClientRects().length>0")
    run(a, "document.getElementById('room-header-menu').open=false")
    run(b, "loadRooms().then(()=>openRoom(1))")
    wait(
        b,
        "return document.querySelector('#messages').textContent.includes('Проверка связи') || document.body.classList.contains('in-room')",
    )
    wait(
        b,
        "return document.querySelector('#messages').textContent.includes('Проверка связи')",
    )
    run(
        b,
        "const s=document.getElementById('message-search');s.value='Проверка';s.dispatchEvent(new Event('input'));document.getElementById('history-search').click()",
    )
    wait(
        b,
        "return document.querySelector('#history-results button')?.textContent.includes('Проверка связи')",
    )
    run(b, "document.querySelector('#history-results button').click()")
    wait(
        b,
        "return document.querySelector('#messages').textContent.includes('Проверка связи') && !!document.querySelector('[data-reply]')",
    )
    run(b, "window.toggleReaction(Number(document.querySelector('[data-reply]').dataset.reply),'👍',false)")
    wait(b, "return [...document.querySelectorAll('.msg-reactions .msg-reaction')].some(button=>button.textContent.includes('👍'))")
    wait(b, "return [...document.querySelectorAll('.msg-reactions .msg-reaction')].some(button=>button.textContent.includes('👍'))")
    run(b, "window.toggleReaction(Number(document.querySelector('[data-reply]').dataset.reply),'👍',true)")
    wait(b, "return !document.querySelector('.msg-reactions .msg-reaction')")
    run(b, "toggleFavorite(Number(document.querySelector('[data-reply]').dataset.reply))")
    wait(b, "return document.querySelector('.msg-btn.on')!==null")
    run(b, "document.getElementById('show-favorites').click()")
    wait(b, "return document.getElementById('history-status').textContent.includes('Найдено:')")
    assert run(b, "return !!document.querySelector('#history-results button')")
    # Full-history search must scan other accessible conversations, not only
    # the currently opened DM. Create a second private room with keyed members.
    second_room = signed_in(app, 1).post('/chat/api/rooms', json={
        'name': 'Поиск в другом чате', 'is_group': True, 'is_private': True,
        'member_ids': [2],
    }).json['id']
    run(b, f"loadRooms().then(()=>openRoom({second_room}))")
    wait(b, "return document.getElementById('chat-title').textContent==='Поиск в другом чате'")
    run(b, "document.getElementById('msg-input').value='Уникальный поиск в другом чате';sendFromInput()")
    wait(b, "return document.getElementById('messages').textContent.includes('Уникальный поиск в другом чате')")
    run(b, "window.forwardOwn(Number(document.querySelector('[onclick*=forwardOwn]').getAttribute('onclick').match(/forwardOwn\\((\\d+)\\)/)[1]))")
    wait(b, "return document.getElementById('forward-dialog').open")
    run(b, "[...document.querySelectorAll('#forward-room-list button')].find(button=>button.textContent.includes('u1')).click()")
    wait(b, "return !document.getElementById('forward-dialog').open")
    run(b, "openDM(1)")
    wait(b, "return document.getElementById('chat-title').textContent==='u1'")
    wait(b, "return document.querySelector('#messages').textContent.includes('Переслано от u2')")
    run(b, "const s=document.getElementById('message-search');s.value='Уникальный поиск';s.dispatchEvent(new Event('input'));document.getElementById('history-search').click()")
    wait(b, "return [...document.querySelectorAll('#history-results button')].some(button=>button.textContent.includes('Уникальный поиск в другом чате'))")
    run(b, f"openRoom({second_room});document.getElementById('message-search').value='Уникальный поиск';document.getElementById('room-history-search').click()")
    wait(b, "return [...document.querySelectorAll('#history-results button')].some(button=>button.textContent.includes('Уникальный поиск в другом чате'))")
    assert run(b, "return document.getElementById('history-status').textContent.includes('Поиск завершён')")
    run(b, "[...document.querySelectorAll('#history-results button')].find(button=>button.textContent.includes('Уникальный поиск в другом чате')).click()")
    wait(b, "return document.getElementById('chat-title').textContent==='Поиск в другом чате' && document.getElementById('messages').textContent.includes('Уникальный поиск в другом чате')")
    run(b, "openRoom(1)")
    wait(b, "return document.getElementById('messages').textContent.includes('Проверка связи')")
    run(b, "document.querySelector('[data-reply]').click()")
    reply_id = run(b, "return Number(document.querySelector('[data-reply]').dataset.reply)")
    assert run(
        b,
        "return document.querySelector('#back').offsetWidth>0 && document.body.scrollWidth<=innerWidth",
    )
    run(
        b,
        "document.querySelector('#msg-input').value='Ответ с телефона';sendFromInput()",
    )
    wait(a, "return document.querySelector('#messages').textContent.includes('Ответ с телефона')")
    wait(
        a,
        "return document.querySelector('#messages').textContent.includes('Ответ с телефона')",
    )
    wait(
        a,
        "return !![...document.querySelectorAll('.reply-quote')].find(el=>el.textContent.includes('Проверка связи'))",
    )
    run(a, f"document.querySelector('.reply-quote[data-jump-message=\"{reply_id}\"]').click()")
    wait(a, f"return !!document.getElementById('message-{reply_id}')")
    # Quick edit preserves the normal draft, and emoji enter the current composer.
    run(a, "const input=document.getElementById('msg-input');input.value='Обычный черновик';input.dispatchEvent(new Event('input',{bubbles:true}));window.editOwn(Number(document.querySelector('.msg.mine [data-copy-message]').dataset.copyMessage))")
    wait(a, "return !document.getElementById('edit-bar').hidden")
    run(a, "document.getElementById('edit-cancel').click()")
    assert run(a, "return document.getElementById('msg-input').value==='Обычный черновик'")
    run(a, "document.getElementById('emoji-picker').open=true;document.querySelector('#emoji-grid button').click()")
    assert run(a, "return document.getElementById('msg-input').value.length>'Обычный черновик'.length")
    run(a, "const input=document.getElementById('msg-input');input.value='';input.dispatchEvent(new Event('input',{bubbles:true}));document.getElementById('emoji-picker').open=false;input.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowUp',bubbles:true}))")
    wait(a, "return !document.getElementById('edit-bar').hidden")
    run(a, "document.getElementById('edit-cancel').click()")
    # Record from the repository's existing test audio, never a real microphone.
    run(a, "document.getElementById('voice-record').click()")
    wait(a, "return document.getElementById('voice-status').textContent.includes('Запись голосового')")
    time.sleep(1)
    run(a, "document.getElementById('voice-stop').click()")
    wait(a, "return !document.getElementById('voice-preview').hidden && document.getElementById('voice-preview').src.startsWith('blob:')")
    assert run(a, "return !document.querySelector('.voice-message.is-voice-note')")
    run(a, "document.getElementById('voice-send').click()")
    wait(a, "return !!document.querySelector('.voice-message.is-voice-note audio') && document.getElementById('voice-panel').hidden")
    wait(b, "return !!document.querySelector('.voice-message.is-voice-note audio')")
    run(b, "document.getElementById('room-menu-media').click()")
    wait(b, "return document.getElementById('media-gallery').open && document.getElementById('media-gallery-list').textContent.includes('Голосовое сообщение')")
    run(b, "document.querySelector('#media-gallery-filters [data-media-filter=audio]').click()")
    assert run(b, "return document.querySelectorAll('#media-gallery-list .gallery-file').length>=1")
    run(b, "document.getElementById('media-gallery-close').click()")
    cmd("/session/" + a + "/refresh", {})
    wait(a, "return !!window.openRoom && document.querySelector('.room-name')!==null")
    run(a, "openRoom(1)")
    wait(
        a,
        "return document.querySelector('#messages').textContent.includes('Проверка связи') && document.querySelector('#messages').textContent.includes('Ответ с телефона')",
    )
    run(
        a,
        "window.prompt=()=> 'browser-test-only-pass';const original=URL.createObjectURL.bind(URL);URL.createObjectURL=b=>{if(b.type==='application/json')b.text().then(t=>window.encryptedBackup=t);return original(b)};document.querySelector('#backup').closest('details').open=true;document.querySelector('#backup').click();",
    )
    assert not run(a, "return !!window.encryptedBackup")
    element = cmd("/session/" + a + "/element", {"using": "css selector", "value": "#backup"})
    cmd("/session/" + a + "/element/" + element["element-6066-11e4-a52e-4f735466cecf"] + "/click", {})
    wait(a, "return !!window.encryptedBackup")
    backup = run(a, "return window.encryptedBackup")
    assert "priv" not in backup
    # A second, mobile browser profile signs in as the first employee; key recovery is automatic.
    cmd(
        "/session/" + b + "/cookie",
        {
            "cookie": {
                "name": "session",
                "value": signed_in(app, 1).get_cookie("session").value,
            }
        },
    )
    cmd("/session/" + b + "/url", {"url": base + "/chat/"})
    wait(b, "return document.querySelector('#sync-label').textContent.includes('Ключ готов') || document.querySelector('#sync-label').textContent.includes('Чат доступен')")
    wait(
        b,
        "return document.querySelector('#sync-label').textContent.includes('Ключ готов') || document.querySelector('#sync-label').textContent.includes('Чат доступен')",
    )
    assert run(b, "return JSON.parse(localStorage.getItem('chat.identity.1')).pub") == run(a, "return JSON.parse(localStorage.getItem('chat.identity.1')).pub")
    assert run(b, "return !!JSON.parse(localStorage.getItem('chat.identity.1')).priv")
    assert not run(b, "return !!document.querySelector('#pairing')")
    run(b, "loadRooms().then(()=>openRoom(1))")
    wait(b, "return document.body.classList.contains('in-room') || document.body.innerText.includes('Unauthorized')")
    wait(
        b,
        "return document.querySelector('#messages').textContent.includes('Проверка связи') && document.querySelector('#messages').textContent.includes('Ответ с телефона')",
    )
    print("PASS: broadcast access, room actions/colors, private drafts, current-chat and cross-chat history search, encrypted reply, encrypted voice, emoji, inline edit, media gallery, desktop/mobile exchange and automatic key recovery", flush=True)

finally:
    try:
        for i in ids:
            try:
                requests.delete(wd + "/session/" + i, timeout=10)
            except requests.RequestException:
                pass
        driver.terminate()
        try:
            driver.wait(timeout=10)
        except subprocess.TimeoutExpired:
            driver.kill()
            driver.wait(timeout=5)
    finally:
        server.shutdown()
        Path(_db_file.name).unlink(missing_ok=True)
        _download_dir.cleanup()
