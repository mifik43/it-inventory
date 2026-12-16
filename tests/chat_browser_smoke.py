"""Manual Chromium smoke test. Requires local chromedriver; isolated temporary DB."""

import os, sys, threading, subprocess, time, socket, tempfile
from pathlib import Path
import requests
from werkzeug.serving import make_server

root = Path(__file__).resolve().parents[1]
_db_file = tempfile.NamedTemporaryFile(prefix="chat-browser-smoke-", suffix=".sqlite", delete=False)
_db_file.close()
os.environ["CHAT_TEST_DATABASE_URI"] = "sqlite:///" + _db_file.name
sys.path.insert(0, str(root / "tests"))
sys.path.insert(0, str(root))
from test_chat import chat_app, signed_in, grant_broadcast

app, sio = chat_app()
grant_broadcast(app)
from models import db, User
with app.app_context():
    User.query.update({User.organization_id: None})  # Local installation: staff not assigned to sites.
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
        opts = {"args": ["--headless", "--disable-dev-shm-usage", "--no-sandbox"]}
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
    run(
        a,
        "window.confirm=()=>true;document.getElementById('broadcast-open').click()",
    )
    wait(
        a,
        "return !!document.querySelector('#broadcast-list input:disabled') && [...document.querySelectorAll('#broadcast-list input:disabled')].every(input=>!input.checked)",
    )
    run(a, "if(document.querySelector('#broadcast-org').options.length!==4)throw Error('Missing empty sites');document.getElementById('broadcast-close').click()")
    run(a, "document.getElementById('broadcast-close').click()")
    run(a, "openDM(2)")
    wait(a, "return document.body.classList.contains('in-room')")
    run(b, "openDM(1)")
    wait(b, "return document.body.classList.contains('in-room')")
    assert run(a, "document.getElementById('msg-input').value='Первая строка';document.getElementById('msg-input').dispatchEvent(new Event('input',{bubbles:true}));return document.getElementById('message-counter').textContent==='13 / 8000' && document.getElementById('msg-input').style.height!=='0px'")
    run(a, "document.getElementById('msg-input').value='';document.getElementById('msg-input').dispatchEvent(new Event('input',{bubbles:true}))")
    assert run(a, "const input=document.getElementById('file-input'),transfer=new DataTransfer();transfer.items.add(new File(['demo'],'demo.txt',{type:'text/plain'}));input.files=transfer.files;input.dispatchEvent(new Event('change',{bubbles:true}));return document.querySelectorAll('#attachment-list .attachment-queue-item').length===1")
    assert run(a, "return !document.getElementById('attachment-queue').hidden && document.getElementById('attachment-list').textContent.includes('demo.txt') && document.getElementById('send-attachments').disabled===false")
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
    run(a, "document.querySelector('#messages [data-reply]').closest('.msg').querySelector('[aria-label=\"Закрепить сообщение\"]').click()")
    wait(a, "return !!document.querySelector('#messages [aria-label=\"Открепить сообщение\"]')")
    wait(a, "return !document.getElementById('pinned-banner').hidden && document.querySelector('#pinned-banner').textContent.includes('Проверка связи')")
    pinned_id = run(a, "return Number(document.querySelector('#messages [aria-label=\"Открепить сообщение\"]').closest('.msg').id.replace('message-',''))")
    run(a, "document.getElementById('messages').scrollTop=0;document.getElementById('messages').dispatchEvent(new Event('scroll'))")
    run(a, "document.querySelector('#pinned-banner .pinned-preview').click()")
    wait(a, f"return !!document.querySelector('#messages #message-{pinned_id}')")
    wait(b, "return Number(document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .unread-badge')?.textContent || 0) >= 1")
    run(b, "document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .room-more-menu summary').click()")
    wait(b, "return [...document.querySelectorAll('#rooms-list .room-item[data-room-id=\"1\"] [role=menuitem]')].some(button=>button.textContent.includes('Отметить прочитанным'))")
    run(b, "[...document.querySelectorAll('#rooms-list .room-item[data-room-id=\"1\"] [role=menuitem]')].find(button=>button.textContent.includes('Отметить прочитанным')).click()")
    wait(b, "return !document.querySelector('#rooms-list .room-item[data-room-id=\"1\"] .unread-badge')")
    assert run(a, "return !!document.querySelector('#room-search') && !!document.querySelector('#show-favorites')")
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
    run(b, "window.toggleReaction(Number(document.querySelector('[data-reply]').dataset.reply),'👍',true)")
    wait(b, "return !document.querySelector('.msg-reactions .msg-reaction')")
    run(b, "toggleFavorite(Number(document.querySelector('[data-reply]').dataset.reply))")
    wait(b, "return document.querySelector('.msg-btn.on')!==null")
    run(b, "document.getElementById('show-favorites').click()")
    wait(b, "return document.getElementById('history-status').textContent.includes('Найдено:')")
    assert run(b, "return !!document.querySelector('#history-results button')")
    run(b, "document.querySelector('[data-reply]').click()")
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
    cmd("/session/" + a + "/refresh", {})
    wait(a, "return !!window.openRoom && document.querySelector('.room-name')!==null")
    run(a, "openRoom(1)")
    wait(
        a,
        "return document.querySelector('#messages').textContent.includes('Проверка связи') && document.querySelector('#messages').textContent.includes('Ответ с телефона')",
    )
    run(
        a,
        "window.prompt=()=> 'browser-test-only-pass';const original=URL.createObjectURL.bind(URL);URL.createObjectURL=b=>{if(b.type==='application/json')b.text().then(t=>window.encryptedBackup=t);return original(b)};document.querySelector('#backup').click();",
    )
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
    print("PASS: broadcast access, room actions/colors, private drafts, encrypted reply, history search, desktop/mobile exchange and automatic key recovery")

finally:
    for i in ids:
        requests.delete(wd + "/session/" + i, timeout=10)
    driver.terminate()
    server.shutdown()
    Path(_db_file.name).unlink(missing_ok=True)
