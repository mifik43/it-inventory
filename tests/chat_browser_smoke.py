"""Manual Chromium smoke test. Requires local chromedriver; isolated in-memory DB."""

import sys, threading, subprocess, time, socket
from pathlib import Path
import requests
from werkzeug.serving import make_server

root = Path(__file__).resolve().parents[1]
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
        cmd(pre + "/url", {"url": base + "/static/chat/manifest.json"})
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
        wait(
            i,
            "return document.querySelector('#sync-label').innerText.includes('Ключ готов')",
        )
    a, b = ids
    run(
        a,
        "window.confirm=()=>true;document.getElementById('broadcast-open').click()",
    )
    wait(
        a,
        "return !!document.querySelector('#broadcast-list input:checked') && !!document.querySelector('#broadcast-list input:disabled')",
    )
    run(
        a,
        "if(document.querySelector('#broadcast-org').options.length!==4)throw Error('Missing empty sites');const o=document.querySelector('#broadcast-org');o.value='none';o.dispatchEvent(new Event('change'))",
    )
    run(
        a,
        "const t=document.getElementById('broadcast-text');t.value='Объявление отдела';t.dispatchEvent(new Event('input'));document.getElementById('broadcast-send').click()",
    )
    wait(
        a,
        "return document.getElementById('broadcast-result').textContent.includes('Отправлено: 1/1')",
    )
    run(a, "document.getElementById('broadcast-close').click()")
    run(a, "openDM(2)")
    wait(a, "return document.body.classList.contains('in-room')")
    run(a, "document.querySelector('#msg-input').value='Личный черновик';openDM(3)")
    wait(
        a,
        "return document.getElementById('chat-title').textContent==='u3' && document.querySelector('#msg-input').value===''",
    )
    run(a, "openRoom(1)")
    wait(a, "return document.querySelector('#msg-input').value==='Личный черновик'")
    run(
        a,
        "document.querySelector('#msg-input').value='Проверка связи'; sendFromInput()",
    )
    wait(
        a,
        "return document.querySelector('#messages').textContent.includes('Проверка связи')",
    )
    run(b, "loadRooms().then(()=>openRoom(1))")
    wait(
        b,
        "return document.querySelector('#messages').textContent.includes('Проверка связи')",
    )
    wait(
        b,
        "return document.querySelector('#messages').textContent.includes('Объявление отдела')",
    )
    run(
        b,
        "const s=document.getElementById('message-search');s.value='Объявление';s.dispatchEvent(new Event('input'));document.getElementById('history-search').click()",
    )
    wait(
        b,
        "return document.querySelector('#history-results button')?.textContent.includes('Объявление отдела')",
    )
    run(b, "document.querySelector('#history-results button').click()")
    wait(
        b,
        "return !document.querySelector('#messages').textContent.includes('Проверка связи') && !!document.querySelector('[data-reply]')",
    )
    run(b, "document.querySelector('[data-reply]').click()")
    assert run(
        b,
        "return document.querySelector('#back').offsetWidth>0 && document.body.scrollWidth<=innerWidth",
    )
    run(
        b,
        "document.querySelector('#msg-input').value='Ответ с телефона';sendFromInput()",
    )
    wait(
        a,
        "return document.querySelector('#messages').textContent.includes('Ответ с телефона')",
    )
    wait(
        a,
        "return !![...document.querySelectorAll('.reply-quote')].find(el=>el.textContent.includes('Объявление отдела'))",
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
    # A second, mobile browser profile signs in as the first employee, without their key.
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
    wait(b, "return document.querySelector('#pair-code').textContent.length===14")
    code = run(b, "return document.querySelector('#pair-code').textContent")
    cmd("/session/" + b + "/refresh", {})
    wait(b, "return document.querySelector('#pair-code').textContent.length===14")
    assert run(b, "return document.querySelector('#pair-code').textContent") == code
    assert not run(b, "return localStorage.getItem('chat.identity.1')")
    run(
        a,
        "document.querySelector('#pair-trusted').open=true;document.querySelector('#pair-input').value='0000 0000 0000';document.querySelector('#pair-approve').click()",
    )
    wait(
        a,
        "return document.querySelector('#sync-label').textContent.includes('Код не найден')",
    )
    cmd(
        "/session/" + a + "/execute/sync",
        {
            "args": [code],
            "script": "document.querySelector('#pair-input').value=arguments[0];document.querySelector('#pair-approve').click()",
        },
    )
    wait(
        b,
        "return document.querySelector('#sync-label').textContent.includes('Ключ готов')",
    )
    run(b, "loadRooms().then(()=>openRoom(1))")
    wait(
        b,
        "return document.querySelector('#messages').textContent.includes('Проверка связи') && document.querySelector('#messages').textContent.includes('Ответ с телефона')",
    )
    print(
        "PASS: broadcast, private drafts, encrypted reply, history search, desktop/mobile exchange and device pairing"
    )

finally:
    for i in ids:
        requests.delete(wd + "/session/" + i, timeout=10)
    driver.terminate()
    server.shutdown()
