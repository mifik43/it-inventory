"""Chat-only app: does not import app.py, open the inventory DB or start pollers."""

import base64
import json
import os
import subprocess
import uuid
from io import BytesIO
from sqlalchemy.engine import URL
from pathlib import Path

from templates.auth.session_security import credential_stamp
import pytest
from flask import Flask
from flask_socketio import SocketIO
from nacl.public import Box, PrivateKey
from nacl.secret import SecretBox
from nacl.utils import random

from models import Organization, User
from templates.base.database_helper import db
from templates.chat.chat_models import ChatIdentity, ChatMessage, ChatRoom, ChatRoomMember, ChatCommunity, ChatCommunityMember, PinnedMessage, ChatReaction, ChatPollVote
from templates.chat.chat_events import register_chat_handlers
from templates.chat.chat_routes import bluprint_chat_routes


def chat_app():
    root = Path(__file__).resolve().parents[1]
    app = Flask("chat-test", root_path=str(root))
    uri = os.getenv("CHAT_TEST_DATABASE_URI", "sqlite://")
    pg_socket = os.getenv("CHAT_TEST_PG_SOCKET")
    if pg_socket:
        # Only a private Unix socket explicitly supplied by the test runner.
        if not Path(pg_socket).is_absolute() or Path(pg_socket).stat().st_mode & 0o077:
            raise ValueError("Expected a private PostgreSQL test socket directory")
        name = "chat_test_" + uuid.uuid4().hex
        subprocess.run(
            ["createdb", "-h", pg_socket, "-p", "55432", "-U", "chat_test", name],
            check=True,
        )
        uri = URL.create(
            "postgresql+psycopg2",
            username="chat_test",
            database=name,
            query={"host": pg_socket, "port": "55432"},
        )
    app.config.update(TESTING=True, SECRET_KEY="test-only", CHAT_KEY_ENCRYPTION_KEY="cZsPpJ4lb0Y15W_xzCMx8kCDg_99lGv66UGYb8M9zGQ=", SQLALCHEMY_DATABASE_URI=uri)
    db.init_app(app)
    app.register_blueprint(bluprint_chat_routes)
    app.add_url_rule('/', 'index', lambda: 'test home')
    from templates.auth.users import bluprint_user_routes
    app.register_blueprint(bluprint_user_routes)
    socket = SocketIO(app, async_mode="threading")
    register_chat_handlers(socket)
    with app.app_context():
        db.create_all()
        db.session.add_all([Organization(id=i, name=str(i)) for i in [1, 2]])
        db.session.add_all(
            [
                User(
                    id=i,
                    username=f"u{i}",
                    password_hash="unused",
                    organization_id=2 if i == 3 else 1,
                )
                for i in (1, 2, 3)
            ]
        )
        from models import UserRole
        from templates.roles.database_roles import save_role
        from templates.roles.permissions import Permissions, Role
        role = Role(None, 'Fixture corporate chat', permissions={Permissions.chat_access})
        save_role(role, db=db.session, commit=False)
        db.session.add_all([UserRole(user_id=uid, role_id=role.id) for uid in (1, 2, 3)])
        db.session.commit()
    return app, socket


def signed_in(app, uid):
    c = app.test_client()
    with app.app_context(), c.session_transaction() as sess:
        sess["credential_stamp"] = credential_stamp(db.session.get(User, uid))
        sess["user_id"] = uid
        from auth_fixture import fixture_login
        fixture_login(c, sess)
    c.environ_base["HTTP_X_CHAT_USER"] = str(uid)
    return c


@pytest.fixture
def chat():
    return chat_app()


def test_isolation(chat):
    app, socket = chat
    a, b, outsider = [signed_in(app, i) for i in (1, 2, 3)]
    assert not socket.test_client(app).is_connected()
    assert app.test_client().get("/chat/").status_code == 401
    assert a.get("/chat/").status_code == 200
    assert (
        a.post("/chat/api/rooms", json={"name": "x", "organization_id": 2}).status_code
        == 403
    )
    assert a.get("/chat/api/rooms", headers={"X-Chat-User": "2"}).status_code == 403
    a.set_cookie("current_org_id", "2")
    # The unsigned cookie must not override a server-authorized default.
    created = a.post("/chat/api/rooms", json={"name": "x", "is_private": True})
    assert created.status_code == 201
    with app.app_context():
        from templates.chat.chat_models import ChatRoom
        assert db.session.get(ChatRoom, created.json["id"]).organization_id == 1
    a.delete_cookie("current_org_id")
    assert a.post("/chat/api/dm/3").status_code == 403
    rid = a.post("/chat/api/rooms", json={"name": "private", "is_private": True}).json[
        "id"
    ]
    for c in (b, outsider):
        assert not c.get("/chat/api/rooms").json
        assert c.get(f"/chat/api/rooms/{rid}/messages").status_code == 403
        assert c.get(f"/chat/api/rooms/{rid}/members").status_code == 403


def test_encrypted_delivery(chat):
    app, socket = chat
    a, b = [signed_in(app, i) for i in (1, 2)]
    sub = socket.test_client(app, flask_test_client=b)
    keys = [PrivateKey.generate(), PrivateKey.generate()]
    b64 = lambda v: base64.b64encode(v).decode()
    pubs = {str(i): b64(bytes(k.public_key)) for i, k in enumerate(keys, 1)}
    for i, c in enumerate((a, b), 1):
        assert (
            c.post("/chat/api/me/key", json={"public_key": pubs[str(i)], "private_key": base64.b64encode(bytes(keys[i-1])).decode()}).status_code
            == 200
        )
    assert b.post("/chat/api/me/key", json={"public_key": pubs["1"], "private_key": base64.b64encode(bytes(keys[0])).decode()}).status_code == 409
    replacement = PrivateKey.generate()
    replacement_pub = b64(bytes(replacement.public_key))
    assert a.post("/chat/api/me/key", json={"public_key": replacement_pub, "private_key": b64(bytes(replacement))}).status_code == 409
    restored = a.get('/chat/api/me/key').json
    assert restored['public_key'] == pubs['1']
    assert restored['private_key'] == base64.b64encode(bytes(keys[0])).decode()
    with app.app_context():
        stored = ChatIdentity.query.filter_by(user_id=1).one().private_key_encrypted
        assert stored and base64.b64encode(bytes(keys[0])).decode() not in stored
    replaced = a.post('/chat/api/me/key', json={
        'public_key': replacement_pub,
        'private_key': b64(bytes(replacement)),
        'replace_existing': True,
    })
    assert replaced.status_code == 200 and replaced.json['replaced'] is True
    assert a.get('/chat/api/me/key').json['public_key'] == replacement_pub
    keys[0] = replacement
    pubs['1'] = replacement_pub
    rid = a.post("/chat/api/dm/2").json["id"]
    url = f"/chat/api/rooms/{rid}/messages"
    key = random(32)
    text = b"test message"
    encrypted = SecretBox(key).encrypt(text)
    packet = dict(
        keys=pubs,
        envelopes={
            str(i): b64(Box(keys[0], k.public_key).encrypt(key))
            for i, k in enumerate(keys, 1)
        },
        ciphertext=b64(encrypted),
        message_type="text",
    )
    assert a.post(url, json=packet).status_code == 201
    stored_message_id = a.get(url).json[0]["id"]
    notifications = [e for e in sub.get_received() if e["name"] == "chat_refresh"]
    assert notifications
    assert notifications[-1]["args"][0]["room_id"] == rid
    assert notifications[-1]["args"][0]["sender_id"] == 1
    for c, k in zip((a, b), keys):
        msg = c.get(url).json[0]
        unwrapped = Box(k, keys[0].public_key).decrypt(
            base64.b64decode(msg["envelope"])
        )
        assert SecretBox(unwrapped).decrypt(base64.b64decode(msg["ciphertext"])) == text
        response = c.get(f"/chat/api/rooms/previews?ids={rid}")
        assert response.status_code == 200 and response.cache_control.no_store
        preview = response.json[0]
        assert preview["id"] == stored_message_id and "file_envelope" not in preview
        assert text.decode() not in response.get_data(as_text=True)
        preview_key = Box(k, keys[0].public_key).decrypt(base64.b64decode(preview["envelope"]))
        assert SecretBox(preview_key).decrypt(base64.b64decode(preview["ciphertext"])) == text
    assert b.get("/chat/api/rooms").json[0]["unread_count"] == 1
    assert a.get(url).json[0]["read_receipts"] == {"read_count": 0, "recipient_count": 1}
    assert "read_receipts" not in b.get(url).json[0]
    assert b.put(f"/chat/api/rooms/{rid}/read-cursor", json={"message_id":stored_message_id}).status_code == 200
    assert a.get(url).json[0]["read_receipts"] == {"read_count": 1, "recipient_count": 1}
    assert b.get("/chat/api/rooms").json[0]["read_cursor_id"] == stored_message_id
    assert signed_in(app, 3).get(f"/chat/api/rooms/previews?ids={rid}").json == []
    with app.app_context():
        db.session.remove()
        stored_message = db.session.get(ChatMessage, stored_message_id)
        assert stored_message is not None
        assert text.decode() not in stored_message.ciphertext
        assert a.get(url).json[0]["id"] == stored_message_id
    assert a.delete(f"/chat/api/rooms/{rid}/members/2").status_code == 200
    assert b.get(url).status_code == 403
    assert b.get(f"/chat/api/rooms/previews?ids={rid}").json == []
    assert a.post(url, json=packet).status_code == 409


def test_voice_note_metadata_and_recording_remain_encrypted(chat):
    app, _ = chat
    sender, recipient = signed_in(app, 1), signed_in(app, 2)
    keys = [PrivateKey.generate(), PrivateKey.generate()]
    b64 = lambda value: base64.b64encode(bytes(value)).decode()
    for uid, key, client in zip((1,2), keys, (sender,recipient)):
        assert client.post('/chat/api/me/key', json={
            'public_key':b64(key.public_key), 'private_key':b64(key),
        }).status_code == 200
    room = sender.post('/chat/api/dm/2').json['id']
    # Use the repository's existing tiny audio fixture (not a real microphone).
    audio = (Path(__file__).resolve().parents[1] / 'static/chat/message-notification.wav').read_bytes()
    plain = {'type':'file', 'room_id':room, 'sender_id':1, 'name':'voice.wav',
             'mime':'audio/wav', 'size':len(audio), 'data_b64':b64(audio),
             'display_mode':'inline', 'voice_note':{'duration_ms':280}}
    secret = random(32)
    url = f'/chat/api/rooms/{room}/messages'
    sent = sender.post(url, json={
        'keys':{str(uid):b64(key.public_key) for uid,key in enumerate(keys,1)},
        'envelopes':{str(uid):b64(Box(keys[0],key.public_key).encrypt(secret))
                     for uid,key in enumerate(keys,1)},
        'ciphertext':b64(SecretBox(secret).encrypt(json.dumps(plain).encode())),
        'message_type':'file',
    })
    assert sent.status_code == 201
    message = recipient.get(url).json[0]
    assert message['message_type'] == 'file'
    assert 'voice_note' not in message and 'name' not in message
    unwrapped = Box(keys[1], keys[0].public_key).decrypt(base64.b64decode(message['envelope']))
    decoded = json.loads(SecretBox(unwrapped).decrypt(base64.b64decode(message['ciphertext'])))
    assert decoded == plain
    with app.app_context():
        stored = db.session.get(ChatMessage, sent.json['id']).ciphertext
        assert 'voice.wav' not in stored and 'voice_note' not in stored and b64(audio) not in stored


def test_typing_socket_event_is_limited_to_authorized_room_members(chat):
    app, socket = chat
    owner, member, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    room_id = owner.post('/chat/api/rooms', json={
        'name': 'Typing test', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    sender_socket = socket.test_client(app, flask_test_client=owner)
    member_socket = socket.test_client(app, flask_test_client=member)
    outsider_socket = socket.test_client(app, flask_test_client=outsider)

    assert sender_socket.emit('typing', {'room_id': room_id}, callback=True) == {'ok': True}
    events = member_socket.get_received()
    assert any(event['name'] == 'typing' and event['args'][0]['room_id'] == room_id
               and event['args'][0]['user_id'] == 1 for event in events)
    assert not any(event['name'] == 'typing' for event in outsider_socket.get_received())
    assert sender_socket.emit('typing', {'room_id': room_id, 'stopped': True}, callback=True) == {'ok': True}
    stopped = member_socket.get_received()
    assert any(event['name'] == 'typing' and event['args'][0].get('stopped') is True
               for event in stopped)
    assert sender_socket.emit('typing', {'room_id': 999999}, callback=True) == {'ok': False}


def test_large_attachment_chunks_require_sender_and_room_access(chat):
    app, _ = chat
    a, b, outsider = [signed_in(app, i) for i in (1, 2, 3)]
    keys = [PrivateKey.generate(), PrivateKey.generate()]
    b64 = lambda value: base64.b64encode(value).decode()
    pubs = {str(i): b64(bytes(key.public_key)) for i, key in enumerate(keys, 1)}
    for client, key, uid in zip((a, b), keys, (1, 2)):
        assert client.post('/chat/api/me/key', json={'public_key': pubs[str(uid)], 'private_key': b64(bytes(key))}).status_code == 200
    rid = a.post('/chat/api/dm/2').json['id']
    file_key, message_key = random(32), random(32)
    envelopes = {str(i): b64(Box(keys[0], k.public_key).encrypt(message_key)) for i, k in enumerate(keys, 1)}
    file_envelopes = {str(i): b64(Box(keys[0], k.public_key).encrypt(file_key)) for i, k in enumerate(keys, 1)}
    metadata = b64(bytes(41))
    packet = dict(keys=pubs, envelopes=envelopes, ciphertext=metadata, file_envelopes=file_envelopes,
                  size=1, chunk_count=1)
    created = a.post(f'/chat/api/rooms/{rid}/attachments', json=packet)
    assert created.status_code == 201
    aid = created.json['id']
    encrypted_chunk = random(1 + 40)
    headers = {'X-Chat-User': '1', 'Content-Type': 'application/octet-stream'}
    assert a.put(f'/chat/api/attachments/{aid}/chunks/0', data=encrypted_chunk, headers=headers).status_code == 204
    assert a.post(f'/chat/api/attachments/{aid}/complete', json={}).status_code == 200
    assert b.get(f'/chat/api/attachments/{aid}/chunks/0').data == encrypted_chunk
    assert outsider.get(f'/chat/api/attachments/{aid}/chunks/0').status_code == 404


def test_removed_group_member_loses_history_and_attachment_access(chat):
    app, _ = chat
    owner, former_member = signed_in(app, 1), signed_in(app, 2)
    room_id = owner.post('/chat/api/rooms', json={
        'name': 'Отзыв доступа', 'is_group': True, 'is_private': True,
        'member_ids': [2],
    }).json['id']
    with app.app_context():
        message = ChatMessage(room_id=room_id, sender_id=1, ciphertext='ciphertext', counter=0)
        db.session.add(message)
        db.session.commit()
        message_id = message.id
        from templates.chat.chat_models import ChatAttachment, ChatAttachmentChunk
        attachment = ChatAttachment(
            id='a' * 32, room_id=room_id, sender_id=1, message_id=message_id,
            chunk_count=1, size_bytes=1, uploaded_chunks=1, complete=True,
        )
        db.session.add(attachment)
        db.session.add(ChatAttachmentChunk(
            attachment_id=attachment.id, chunk_index=0, ciphertext=b'x' * 41,
        ))
        db.session.commit()

    assert former_member.get(f'/chat/api/rooms/{room_id}/messages').status_code == 200
    assert former_member.get(f"/chat/api/attachments/{'a' * 32}/chunks/0").status_code == 200
    assert owner.delete(f'/chat/api/rooms/{room_id}/members/2').status_code == 200
    assert former_member.get(f'/chat/api/rooms/{room_id}/messages').status_code == 403
    assert former_member.get(f"/chat/api/attachments/{'a' * 32}/chunks/0").status_code == 404
    # Membership revocation cannot erase copies/key material the client already received.
    with app.app_context():
        assert db.session.get(ChatMessage, message_id) is not None
        assert db.session.get(ChatAttachment, 'a' * 32).complete is True


def test_deactivated_member_cannot_read_chat_history_or_attachment(chat):
    app, _ = chat
    owner, member = signed_in(app, 1), signed_in(app, 2)
    room_id = owner.post('/chat/api/rooms', json={
        'name': 'Деактивированный участник', 'is_group': True, 'is_private': True,
        'member_ids': [2],
    }).json['id']
    with app.app_context():
        from templates.chat.chat_models import ChatAttachment, ChatAttachmentChunk
        message = ChatMessage(room_id=room_id, sender_id=1, ciphertext='ciphertext', counter=0)
        db.session.add(message)
        db.session.flush()
        db.session.add(ChatAttachment(
            id='d' * 32, room_id=room_id, sender_id=1, message_id=message.id,
            chunk_count=1, size_bytes=1, uploaded_chunks=1, complete=True,
        ))
        db.session.add(ChatAttachmentChunk(
            attachment_id='d' * 32, chunk_index=0, ciphertext=b'x' * 41,
        ))
        db.session.get(User, 2).is_active = False
        db.session.commit()

    assert member.get(f'/chat/api/rooms/{room_id}/messages').status_code == 401
    assert member.get(f"/chat/api/attachments/{'d' * 32}/chunks/0").status_code == 401


def test_chat_old_session_revoked_by_password_change_and_deactivation(chat):
    app, _ = chat
    from templates.auth.policy import hash_password

    with app.app_context():
        db.session.get(User, 2).password_hash = hash_password('old-test-password-123')
        db.session.commit()
    old_session = signed_in(app, 2)
    replacement = signed_in(app, 2)
    response = replacement.post('/users/change_password', data={
        'old_password': 'old-test-password-123',
        'new_password': 'new-test-password-123',
        'confirm_password': 'new-test-password-123',
    })
    assert response.status_code == 302
    assert old_session.get('/chat/api/rooms').status_code == 401
    # Password rotation preserves the session that performed the change.
    assert replacement.get('/chat/api/rooms').status_code == 200

    active_session = signed_in(app, 2)
    with app.app_context():
        db.session.get(User, 2).is_active = False
        db.session.commit()
    assert active_session.get('/chat/api/rooms').status_code == 401


def test_late_group_member_does_not_receive_old_message_envelope(chat):
    app, _ = chat
    owner, member, late_member = [signed_in(app, uid) for uid in (1, 2, 3)]
    with app.app_context():
        db.session.get(User, 3).organization_id = 1
        db.session.commit()
    keys = [PrivateKey.generate(), PrivateKey.generate()]
    b64 = lambda value: base64.b64encode(bytes(value)).decode()
    for uid, key, client in ((1, keys[0], owner), (2, keys[1], member)):
        assert client.post('/chat/api/me/key', json={
            'public_key': b64(key.public_key), 'private_key': b64(key),
        }).status_code == 200
    room_id = owner.post('/chat/api/rooms', json={
        'name': 'Позднее вступление', 'is_group': True, 'is_private': True,
        'member_ids': [2],
    }).json['id']
    message_key = random(32)
    payload = {
        'keys': {'1': b64(keys[0].public_key), '2': b64(keys[1].public_key)},
        'envelopes': {
            str(uid): b64(Box(keys[0], key.public_key).encrypt(message_key))
            for uid, key in ((1, keys[0]), (2, keys[1]))
        },
        'ciphertext': b64(SecretBox(message_key).encrypt(b'x')),
        'message_type': 'text',
    }
    message_url = f'/chat/api/rooms/{room_id}/messages'
    assert owner.post(message_url, json=payload).status_code == 201
    assert owner.post(f'/chat/api/rooms/{room_id}/members', json={'user_id': 3}).status_code == 200

    history = late_member.get(message_url)
    assert history.status_code == 200 and len(history.json) == 1
    assert history.json[0]['envelope'] is None
    assert history.json[0]['ciphertext']
    message_id = history.json[0]['id']
    assert late_member.put(f'/chat/api/rooms/{room_id}/read-cursor', json={'message_id': message_id}).status_code == 200
    assert owner.get(message_url).json[0]['read_receipts'] == {'read_count': 0, 'recipient_count': 1}
    assert member.put(f'/chat/api/rooms/{room_id}/read-cursor', json={'message_id': message_id}).status_code == 200
    assert owner.get(message_url).json[0]['read_receipts'] == {'read_count': 1, 'recipient_count': 1}
    assert 'read_receipts' not in late_member.get(message_url).json[0]


def test_rtc_signaling_requires_room_membership_and_bounds_payload(chat):
    app, socket = chat
    a, b, outsider = [signed_in(app, i) for i in (1, 2, 3)]
    rid = a.post('/chat/api/dm/2').json['id']
    sa = socket.test_client(app, flask_test_client=a)
    sb = socket.test_client(app, flask_test_client=b)
    sx = socket.test_client(app, flask_test_client=outsider)
    assert sa.emit('rtc_join', {'room_id':rid}, callback=True)['ok']
    assert sb.emit('rtc_join', {'room_id':rid}, callback=True)['ok']
    assert not sx.emit('rtc_join', {'room_id':rid}, callback=True)['ok']
    assert not sx.emit('rtc_signal', {'room_id':rid,'target_id':1,'kind':'offer','payload':{'sdp':'offer'}}, callback=True)['ok']
    assert sa.emit('rtc_signal', {'room_id':rid,'target_id':2,'kind':'offer','payload':{'sdp':'offer'}}, callback=True)['ok']
    relayed = sb.get_received()
    assert any(e['name']=='rtc_signal' and e['args'][0]['sender_id']==1 for e in relayed)
    with app.app_context():
        ChatRoomMember.query.filter_by(room_id=rid,user_id=2).delete()
        db.session.commit()
    assert not sa.emit('rtc_signal', {'room_id':rid,'target_id':2,'kind':'offer','payload':{'sdp':'offer'}}, callback=True)['ok']
    assert not sa.emit('rtc_signal', {'room_id':rid,'target_id':2,'kind':'admin','payload':{}}, callback=True)['ok']
    assert not sa.emit('rtc_signal', {'room_id':rid,'target_id':2,'kind':'ice','payload':{'sdp':'x'*17000}}, callback=True)['ok']


def test_pairing_mailbox(chat):
    from templates.chat.pairing import ChatPairing
    from nacl.public import SealedBox

    app, _ = chat
    trusted, phone, other = [signed_in(app, i) for i in (1, 1, 2)]
    root = "/chat/api/pairing"
    key, ephemeral = PrivateKey.generate(), PrivateKey.generate()

    def b64(data):
        return base64.b64encode(bytes(data)).decode()

    assert trusted.post("/chat/api/me/key", json={"public_key": b64(key.public_key), "private_key": b64(key)}).status_code == 200

    def create():
        return phone.post(root, json={"public_key": b64(ephemeral.public_key)})

    r = create().json
    path = f"{root}/{r['id']}"
    claim = {"claim": r["claim"]}
    assert phone.post(path + "/receive", json=claim).json == {"envelope": None}
    assert other.get(root).json == []
    assert other.post(path + "/receive", json=claim).status_code == 404
    assert trusted.post(path + "/receive", json={"claim": "x" * 43}).status_code == 403
    assert "claim" not in trusted.get(root).json[0]
    env = {"envelope": b64(SealedBox(ephemeral.public_key).encrypt(bytes(key)))}
    assert other.post(path + "/approve", json=env).status_code == 404
    assert trusted.post(path + "/approve", json=env).status_code == 200
    assert trusted.post(path + "/approve", json=env).status_code == 409
    assert SealedBox(ephemeral).decrypt(
        base64.b64decode(phone.post(path + "/receive", json=claim).json["envelope"])
    ) == bytes(key)
    assert phone.delete(path).status_code == 200
    assert phone.post(path + "/receive", json=claim).status_code == 404
    rows = [create().json for _ in range(3)]
    assert create().status_code == 429
    with app.app_context():
        db.session.get(ChatPairing, rows[0]["id"]).expires = 0
        db.session.commit()
    assert (
        phone.post(
            f"{root}/{rows[0]['id']}/receive", json={"claim": rows[0]["claim"]}
        ).status_code
        == 404
    )
    assert create().status_code == 201


def test_superadmin_lists_users_and_creates_room(chat):
    from templates.roles.database_roles import save_role, save_roles_to_user_by_id
    from templates.roles.permissions import create_full_access_role

    app, _ = chat
    with app.app_context():
        role = create_full_access_role()
        save_role(role, db=db.session)
        save_roles_to_user_by_id(1, [role.id], db=db.session)
    admin = signed_in(app, 1)
    with admin.session_transaction() as state:
        state['current_org_id'] = 'all'
    response = admin.get('/chat/api/users')
    assert response.status_code == 200
    assert {u['id'] for u in response.json} == {1, 2, 3}
    assert admin.get('/chat/api/rooms').json == []
    assert admin.get('/chat/api/contacts').status_code == 200
    with admin.session_transaction() as state:
        state['current_org_id'] = 2
    result = admin.post('/chat/api/rooms', json={'name':'Команда', 'member_ids':[3], 'is_private':True})
    assert result.status_code == 201
    assert signed_in(app, 3).get('/chat/api/rooms').json[0]['id'] == result.json['id']
    assert signed_in(app, 2).get('/chat/api/rooms').json == []


@pytest.mark.parametrize('social_enabled', [False, True])
def test_chat_menu_with_chat_only_role(chat, social_enabled):
    from flask import session
    from templates.base.navigation import create_social_menu, create_chat_link
    from models import ModuleSettings

    app, _ = chat
    with app.app_context():
        db.session.add(ModuleSettings(module_key='social', display_name='Соцсети', is_enabled=social_enabled))
        db.session.get(User, 2).organization_id = None
        db.session.commit()
    with app.test_request_context('/'):
        assert create_social_menu().draw('index') == ''
    with app.test_request_context('/chat/'):
        session['credential_stamp'] = credential_stamp(db.session.get(User, 2))
        session['user_id'] = 2
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        db.session.commit()
        menu = create_chat_link().draw('chat.chat_page') + create_social_menu().draw('chat.chat_page')
        assert 'href="/chat/"' in menu and 'Чат' in menu
        assert 'Настройки платформ' not in menu and 'История публикаций' not in menu
    assert signed_in(app, 2).get('/chat/').status_code == 200
    assert app.test_client().get('/chat/').status_code == 401


def test_module_registry_covers_registered_application_blueprints():
    from flask import Blueprint
    from templates.base.module_registry import BLUEPRINT_MODULES, CORE_BLUEPRINTS

    app = Flask('module-registry-test')
    for blueprint_name in (
        'users', 'roles', 'providers', 'devices', 'cubes', 'guest_wifi',
        'organizations', 'notes', 'articles', 'todo', 'shifts', 'network_scan',
        'wtware', 'script', 'social', 'checklist', 'password_manager',
        'security_scan', 'help', 'admin_modules', 'monitoring', 'db_monitoring',
        'admin_settings', 'time_tracking', 'documents', 'expenses', 'kkm',
        'chat', 'global_search',
    ):
        app.register_blueprint(Blueprint(blueprint_name, __name__))

    assert set(app.blueprints) - set(BLUEPRINT_MODULES) - CORE_BLUEPRINTS - {'users', 'roles'} == set()


def grant_broadcast(app, uid=1):
    from templates.roles.database_roles import save_role, save_roles_to_user_by_id
    from templates.roles.permissions import Role, Permissions
    with app.app_context():
        role = Role(None, 'Рассылка', permissions={Permissions.organizations_manage_all, Permissions.chat_access})
        save_role(role, db=db.session)
        save_roles_to_user_by_id(uid, [role.id], db=db.session)


def test_broadcast_privacy_and_scope(chat):
    app, _ = chat
    grant_broadcast(app)
    admin, bob, eve = [signed_in(app,i) for i in (1,2,3)]
    url='/chat/api/broadcast/audience'
    assert bob.get(url).status_code == 403
    assert admin.get(url).json == []
    assert admin.post('/chat/api/contacts',json={'user_id':2}).status_code == 200
    assert [p['id'] for p in admin.get(url).json]==[2]
    assert admin.get(url+'?scope=contacts&organization_id=2').json==[]
    assert [p['id'] for p in admin.get(url+'?scope=employees&organization_id=2').json]==[3]
    assert not any(p['ready'] for p in admin.get(url+'?scope=employees').json)
    clients={1:admin,2:bob,3:eve}; keys={uid:PrivateKey.generate() for uid in clients}
    def b64(data):return base64.b64encode(bytes(data)).decode()
    for uid,c in clients.items():assert c.post('/chat/api/me/key',json={'public_key':b64(keys[uid].public_key),'private_key':b64(keys[uid])}).status_code==200
    room_ids=[]
    for uid in (2,3):
        rid=admin.post(f'/chat/api/dm/{uid}').json['id'];room_ids.append(rid)
        assert admin.post(f'/chat/api/dm/{uid}').json['id']==rid
        msgkey=random(32); msgurl=f'/chat/api/rooms/{rid}/messages'
        packet=dict(keys={str(i):b64(keys[i].public_key) for i in (1,uid)},envelopes={str(i):b64(Box(keys[1],keys[i].public_key).encrypt(msgkey)) for i in (1,uid)},message_type='text',ciphertext=b64(SecretBox(msgkey).encrypt(b'encrypted notice')),broadcast={'scope':'employees','organization_id':3,'peer_id':uid})
        assert admin.post(msgurl,json=packet).status_code==409
        packet['broadcast']['organization_id']=None
        assert clients[uid].post(msgurl,json=packet).status_code==403
        if uid==3:
            packet['broadcast']['scope']='contacts';assert admin.post(msgurl,json=packet).status_code==409
            packet['broadcast']['scope']='employees'
        assert admin.post(msgurl,json=packet).status_code==201
        data=clients[uid].get(msgurl).json[0]
        assert 'envelopes' not in data and SecretBox(Box(keys[uid],keys[1].public_key).decrypt(base64.b64decode(data['envelope']))).decrypt(base64.b64decode(data['ciphertext']))==b'encrypted notice'
        assert clients[5-uid].get(msgurl).status_code==403
        assert clients[uid].get('/chat/api/rooms').json[0]['name']=='u1'
    assert len(set(room_ids))==2


def test_invite_across_sites_and_without_site(chat):
    app, _ = chat
    grant_cross_org_chat_members(app)
    with app.app_context():
        db.session.get(User, 2).organization_id = None
        db.session.commit()
    admin, invited, outside = [signed_in(app, uid) for uid in (1, 2, 3)]
    room = admin.post('/chat/api/rooms', json=dict(name='Отдел', is_private=True, is_group=True, organization_id=1, member_ids=[3])).json['id']
    root = f'/chat/api/rooms/{room}'
    assert invited.get(root+'/members').status_code == 403
    assert [u['id'] for u in admin.get(f'/chat/api/users?room_id={room}').json] == [2]
    assert outside.post(root+'/members', json={'user_id':2}).status_code == 403
    assert admin.post(root+'/members', json={'user_id':2}).status_code == 200
    assert {u['user_id'] for u in invited.get(root+'/members').json} == {1,2,3}
    assert room in [r['id'] for r in invited.get('/chat/api/rooms').json]
    assert admin.delete(root+'/members/2').status_code == 200
    assert invited.get(root+'/messages').status_code == 403
    assert invited.get('/chat/api/broadcast/organizations').status_code == 403


def test_room_owner_transfer_is_limited_to_owner(chat):
    app, _ = chat
    owner, member, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    room = owner.post('/chat/api/rooms', json={'name':'Передача','is_group':True,'is_private':True,'member_ids':[2]}).json['id']
    endpoint=f'/chat/api/rooms/{room}/owner'
    assert member.post(endpoint, json={'user_id':1}).status_code == 403
    assert owner.post(endpoint, json={'user_id':3}).status_code == 400
    assert owner.post(endpoint, json={'user_id':2}).json['owner_id'] == 2
    assert member.delete(f'/chat/api/rooms/{room}/members/1').status_code == 200
    assert outsider.post(endpoint, json={'user_id':2}).status_code == 403


def test_any_authenticated_user_can_join_public_room(chat):
    app, _ = chat
    owner, outsider = [signed_in(app, uid) for uid in (1, 3)]
    room = owner.post('/chat/api/rooms', json={'name':'Общий','is_group':True,'is_private':False}).json['id']
    assert room in [r['id'] for r in outsider.get('/chat/api/rooms').json]
    assert outsider.post(f'/chat/api/rooms/{room}/join', json={}).status_code == 200
    assert outsider.get(f'/chat/api/rooms/{room}/messages').status_code == 200


def test_room_list_is_ordered_by_latest_message(chat):
    app, _ = chat
    client = signed_in(app, 1)
    first = client.post('/chat/api/rooms', json={'name':'Первая','is_group':True}).json['id']
    second = client.post('/chat/api/rooms', json={'name':'Вторая','is_group':True}).json['id']
    with app.app_context():
        db.session.add(ChatMessage(room_id=first, sender_id=1, ciphertext='x', counter=0))
        db.session.commit()
        db.session.add(ChatMessage(room_id=second, sender_id=1, ciphertext='x', counter=0))
        db.session.commit()
    response = client.get('/chat/api/rooms')
    assert response.status_code == 200
    assert response.json[0]['id'] == second

    assert response.json[0]['last_message_id'] > response.json[1]['last_message_id']


def test_room_preferences_are_personal_persistent_and_joined_only(chat):
    app, _ = chat
    owner, recipient, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    first = owner.post('/chat/api/rooms', json={
        'name': 'Первый', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    second = owner.post('/chat/api/rooms', json={
        'name': 'Второй', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    public = owner.post('/chat/api/rooms', json={'name':'Общий','is_group':True}).json['id']
    endpoint = f'/chat/api/rooms/{first}/preference'
    assert outsider.put(endpoint, json={'state':'pinned'}).status_code == 403
    assert recipient.put(f'/chat/api/rooms/{public}/preference', json={'state':'archived'}).status_code == 403
    assert owner.put(endpoint, json={'state':'wrong'}).status_code == 400
    assert owner.put(endpoint, json={'state':'pinned', 'user_id':2}).status_code == 400
    pin = owner.put(endpoint, json={'state':'pinned'})
    assert pin.status_code == 200 and pin.json['state'] == 'pinned'
    assert owner.put(endpoint, json={'state':'pinned'}).json['updated_at'] == pin.json['updated_at']
    other_device = signed_in(app, 1)
    assert other_device.get('/chat/api/rooms').json[0]['id'] == first
    assert next(r for r in recipient.get('/chat/api/rooms').json if r['id']==first)['preference_state'] == 'normal'
    assert other_device.put(endpoint, json={'state':'archived'}).json['state'] == 'archived'
    assert next(r for r in owner.get('/chat/api/rooms').json if r['id']==first)['preference_state'] == 'archived'
    assert recipient.put(f'/chat/api/rooms/{second}/preference', json={'state':'pinned'}).json['state'] == 'pinned'
    assert other_device.put(endpoint, json={'state':'normal'}).json['state'] == 'normal'
    assert next(r for r in owner.get('/chat/api/rooms').json if r['id']==first)['preference_state'] == 'normal'


def test_room_previews_are_bounded_and_require_joined_room(chat):
    app, _ = chat
    owner, outsider = signed_in(app, 1), signed_in(app, 3)
    room = owner.post('/chat/api/rooms', json={'name':'Общий','is_group':True,'is_private':False}).json['id']
    with app.app_context():
        large = ChatMessage(room_id=room, sender_id=1, ciphertext='x' * 70000,
                            message_type='file', counter=1, key_version=-1)
        db.session.add(large)
        db.session.commit()
        message_id = large.id
    assert outsider.get(f'/chat/api/rooms/previews?ids={room}').json == []
    preview = owner.get(f'/chat/api/rooms/previews?ids={room}').json[0]
    assert preview['id'] == message_id and preview['message_type'] == 'file'
    assert 'ciphertext' not in preview and 'envelope' not in preview
    assert owner.get('/chat/api/rooms/previews?ids=' + ','.join(map(str, range(1,32)))).status_code == 400
    assert owner.get('/chat/api/rooms/previews?ids=bad').status_code == 400
    assert app.test_client().get(f'/chat/api/rooms/previews?ids={room}').status_code == 401


def test_room_read_cursor_syncs_across_requests_and_reports_unread_counts(chat):
    app, _ = chat
    owner, recipient = signed_in(app, 1), signed_in(app, 2)
    room = owner.post('/chat/api/rooms', json={
        'name': 'Счётчик непрочитанных', 'is_group': True, 'is_private': True,
        'member_ids': [2],
    }).json['id']
    with app.app_context():
        db.session.add_all([
            ChatMessage(room_id=room, sender_id=1, ciphertext='a', counter=0),
            ChatMessage(room_id=room, sender_id=2, ciphertext='b', counter=0),
            ChatMessage(room_id=room, sender_id=1, ciphertext='c', counter=1),
        ])
        db.session.commit()

    response = recipient.get('/chat/api/rooms')
    assert response.status_code == 200
    assert response.json[0]['unread_count'] == 2
    assert recipient.get('/chat/api/rooms').json[0]['unread_count'] == 2

    assert recipient.put(f'/chat/api/rooms/{room}/read-cursor', json={'message_id': 1}).json['message_id'] == 1
    response = recipient.get('/chat/api/rooms')
    assert response.json[0]['unread_count'] == 1

    assert recipient.get(f'/chat/api/rooms/{room}/read-cursor').json['message_id'] == 1
    assert recipient.put(f'/chat/api/rooms/{room}/read-cursor', json={'message_id': 3}).json['message_id'] == 3
    assert recipient.get('/chat/api/rooms').json[0]['unread_count'] == 0
    recipient.put(f'/chat/api/rooms/{room}/read-cursor', json={'message_id': 2})
    assert recipient.put(f'/chat/api/rooms/{room}/read-cursor', json={'message_id': 1}).json['message_id'] == 3
    assert recipient.put(f'/chat/api/rooms/{room}/read-cursor', json={'message_id': 999999}).status_code == 400
    outsider = signed_in(app, 3)
    assert outsider.put(f'/chat/api/rooms/{room}/read-cursor', json={'message_id': 1}).status_code == 403


def test_group_receipts_count_only_current_encrypted_recipients(chat):
    app, _ = chat
    owner, member, second = [signed_in(app, uid) for uid in (1, 2, 3)]
    with app.app_context():
        db.session.get(User, 3).organization_id = 1
        db.session.commit()
    room = owner.post('/chat/api/rooms', json={
        'name':'Групповое прочтение', 'is_group':True, 'is_private':True, 'member_ids':[2,3],
    }).json['id']
    keys = [PrivateKey.generate() for _ in range(3)]
    b64 = lambda value: base64.b64encode(bytes(value)).decode()
    for uid, key, client in zip((1,2,3), keys, (owner,member,second)):
        assert client.post('/chat/api/me/key', json={
            'public_key':b64(key.public_key), 'private_key':b64(key),
        }).status_code == 200
    secret = random(32)
    url = f'/chat/api/rooms/{room}/messages'
    sent = owner.post(url, json={
        'keys':{str(uid):b64(key.public_key) for uid,key in enumerate(keys,1)},
        'envelopes':{str(uid):b64(Box(keys[0],key.public_key).encrypt(secret))
                     for uid,key in enumerate(keys,1)},
        'ciphertext':b64(SecretBox(secret).encrypt(b'test')),
        'message_type':'text',
    })
    assert sent.status_code == 201
    mid = sent.json['id']
    assert owner.get(url).json[0]['read_receipts'] == {'read_count':0,'recipient_count':2}
    assert member.put(f'/chat/api/rooms/{room}/read-cursor', json={'message_id':mid}).status_code == 200
    assert owner.get(url).json[0]['read_receipts'] == {'read_count':1,'recipient_count':2}
    assert 'read_receipts' not in second.get(url).json[0]
    assert second.put(f'/chat/api/rooms/{room}/read-cursor', json={'message_id':mid}).status_code == 200
    assert owner.get(url).json[0]['read_receipts'] == {'read_count':2,'recipient_count':2}


def test_message_reactions_are_member_scoped_and_toggle_idempotently(chat):
    app, _ = chat
    owner, recipient, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    room = owner.post('/chat/api/rooms', json={
        'name': 'Реакции', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    with app.app_context():
        message = ChatMessage(room_id=room, sender_id=1, ciphertext='encrypted', counter=0)
        db.session.add(message)
        db.session.commit()
        message_id = message.id

    endpoint = f'/chat/api/messages/{message_id}/reactions'
    assert recipient.post(endpoint, json={'emoji': '👍'}).status_code == 200
    assert recipient.post(endpoint, json={'emoji': '👍'}).status_code == 200
    listed = recipient.get(f'/chat/api/rooms/{room}/messages').json
    assert listed[0]['reactions'] == [{'emoji': '👍', 'count': 1, 'mine': True}]
    assert owner.get(f'/chat/api/rooms/{room}/messages').json[0]['reactions'] == [
        {'emoji': '👍', 'count': 1, 'mine': False}
    ]
    assert outsider.post(endpoint, json={'emoji': '👍'}).status_code == 403
    assert recipient.post(endpoint, json={'emoji': '<script>'}).status_code == 400
    assert recipient.delete(endpoint, json={'emoji': '👍'}).status_code == 200
    assert recipient.get(f'/chat/api/rooms/{room}/messages').json[0]['reactions'] == []


def test_poll_votes_are_member_scoped_single_choice_and_opaque(chat):
    app, _ = chat
    owner, recipient, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    room = owner.post('/chat/api/rooms', json={
        'name': 'Опрос', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    option_a, option_b = 'a' * 32, 'b' * 32
    with app.app_context():
        message = ChatMessage(room_id=room, sender_id=1, ciphertext=json.dumps({
            'sender_key': 'x', 'ciphertext': 'opaque', 'envelopes': {},
            'poll_option_ids': [option_a, option_b], 'poll_multiple_choice': False,
        }), message_type='poll', key_version=-1, counter=0)
        db.session.add(message)
        db.session.commit()
        message_id = message.id

    endpoint = f'/chat/api/messages/{message_id}/poll-vote'
    assert recipient.post(endpoint, json={'option_id': option_a}).status_code == 200
    assert recipient.post(endpoint, json={'option_id': option_b}).status_code == 200
    assert recipient.post(endpoint, json={'option_id': 'c' * 32}).status_code == 400
    assert outsider.post(endpoint, json={'option_id': option_a}).status_code == 403
    poll = recipient.get(f'/chat/api/rooms/{room}/messages').json[0]
    assert poll['poll_votes'] == {'counts': {option_b: 1}, 'mine': [option_b]}
    assert owner.get(f'/chat/api/rooms/{room}/messages').json[0]['poll_votes'] == {
        'counts': {option_b: 1}, 'mine': [],
    }
    assert recipient.delete(endpoint, json={'option_id': option_b}).status_code == 200
    assert recipient.get(f'/chat/api/rooms/{room}/messages').json[0]['poll_votes']['counts'] == {}
    assert recipient.post(endpoint, json={'option_id': option_a}).status_code == 200
    close_endpoint = f'/chat/api/messages/{message_id}/poll-close'
    assert recipient.post(close_endpoint, json={}).status_code == 403
    assert owner.post(close_endpoint, json={}).status_code == 200
    assert recipient.post(endpoint, json={'option_id': option_b}).status_code == 409
    assert recipient.get(f'/chat/api/rooms/{room}/messages').json[0]['poll_closed_at']
    assert recipient.delete(endpoint, json={'option_id': option_a}).status_code == 409
    assert owner.delete(close_endpoint, json={}).status_code == 200
    assert recipient.post(endpoint, json={'option_id': option_b}).status_code == 200


def test_multiple_choice_poll_keeps_multiple_votes_and_toggles_each(chat):
    app, _ = chat
    owner, recipient = signed_in(app, 1), signed_in(app, 2)
    room = owner.post('/chat/api/rooms', json={
        'name': 'Множественный опрос', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    option_a, option_b = 'd' * 32, 'e' * 32
    with app.app_context():
        message = ChatMessage(room_id=room, sender_id=1, ciphertext=json.dumps({
            'sender_key': 'x', 'ciphertext': 'opaque', 'envelopes': {},
            'poll_option_ids': [option_a, option_b], 'poll_multiple_choice': True,
        }), message_type='poll', key_version=-1, counter=0)
        db.session.add(message)
        db.session.commit()
        message_id = message.id

    endpoint = f'/chat/api/messages/{message_id}/poll-vote'
    assert recipient.post(endpoint, json={'option_id': option_a}).status_code == 200
    assert recipient.post(endpoint, json={'option_id': option_b}).status_code == 200
    poll = recipient.get(f'/chat/api/rooms/{room}/messages').json[0]
    assert poll['poll_votes'] == {'counts': {option_a: 1, option_b: 1}, 'mine': [option_a, option_b]}
    assert recipient.post(endpoint, json={'option_id': option_a}).status_code == 200
    poll = recipient.get(f'/chat/api/rooms/{room}/messages').json[0]
    assert poll['poll_votes'] == {'counts': {option_b: 1}, 'mine': [option_b]}


def test_favorites_virtual_room_lists_only_accessible_saved_messages(chat):
    app, _ = chat
    owner, recipient = signed_in(app, 1), signed_in(app, 2)
    room_id = owner.post('/chat/api/rooms', json={
        'name': 'Избранное в тесте', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    with app.app_context():
        message = ChatMessage(room_id=room_id, sender_id=1, ciphertext='encrypted', counter=0)
        db.session.add(message)
        db.session.commit()
        message_id = message.id

    assert recipient.post('/chat/api/favorites', json={'message_id': message_id}).status_code == 200
    saved = recipient.get('/chat/api/rooms/0/messages?limit=40').json
    assert [item['id'] for item in saved] == [message_id]
    assert saved[0]['source_room_id'] == room_id
    assert recipient.delete(f'/chat/api/favorites/{message_id}').status_code == 200
    assert recipient.get('/chat/api/rooms/0/messages').json == []


def test_message_edit_is_author_only_and_keeps_ciphertext_opaque(chat):
    app, _ = chat
    owner, recipient, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    room_id = owner.post('/chat/api/rooms', json={
        'name': 'Редактирование', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    with app.app_context():
        private_keys = {uid: PrivateKey.generate() for uid in (1, 2)}
        keys = {str(uid): base64.b64encode(bytes(key.public_key)).decode() for uid, key in private_keys.items()}
    for uid, client in ((1, owner), (2, recipient)):
        assert client.post('/chat/api/me/key', json={
            'public_key': keys[str(uid)], 'private_key': base64.b64encode(bytes(private_keys[uid])).decode(),
        }).status_code == 200
    original = owner.post(f'/chat/api/rooms/{room_id}/messages', json={
        'keys': keys, 'envelopes': {'1': base64.b64encode(b'A' * 72).decode(), '2': base64.b64encode(b'B' * 72).decode()},
        'ciphertext': 'A' * 60, 'message_type': 'text',
    })
    assert original.status_code == 201
    message_id = original.json['id']
    updated = owner.patch(f'/chat/api/messages/{message_id}', json={
        'keys': keys, 'envelopes': {'1': base64.b64encode(b'C' * 72).decode(), '2': base64.b64encode(b'D' * 72).decode()}, 'ciphertext': base64.b64encode(b'E' * 60).decode(),
    })
    assert updated.status_code == 200
    edited_at = recipient.get(f'/chat/api/rooms/{room_id}/messages').json[0]['edited_at']
    assert edited_at is not None
    listed = next(room for room in recipient.get('/chat/api/rooms').json if room['id'] == room_id)
    assert listed['last_message_edited_at'] == edited_at
    assert recipient.get(f'/chat/api/rooms/previews?ids={room_id}').json[0]['edited_at'] == edited_at
    assert recipient.patch(f'/chat/api/messages/{message_id}', json={
        'keys': keys, 'envelopes': {'1': base64.b64encode(b'C' * 72).decode(), '2': base64.b64encode(b'D' * 72).decode()}, 'ciphertext': base64.b64encode(b'F' * 60).decode(),
    }).status_code == 404
    assert outsider.patch(f'/chat/api/messages/{message_id}', json={
        'keys': keys, 'envelopes': {'1': base64.b64encode(b'C' * 72).decode(), '2': base64.b64encode(b'D' * 72).decode()}, 'ciphertext': base64.b64encode(b'F' * 60).decode(),
    }).status_code == 404
    assert recipient.delete(f'/chat/api/messages/{message_id}').status_code == 403
    assert owner.delete(f'/chat/api/messages/{message_id}').status_code == 200
    assert recipient.get(f'/chat/api/rooms/{room_id}/messages').json == []


def test_communities_group_rooms_and_membership_isolation(chat):
    app, _ = chat
    owner, member, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    created = owner.post('/chat/api/communities', json={
        'name': 'Инженеры', 'is_private': True, 'member_ids': [2],
    })
    assert created.status_code == 201
    community_id = created.json['id']
    room = owner.post(f'/chat/api/communities/{community_id}/rooms', json={'name':'Объявления'})
    assert room.status_code == 201
    room_id = room.json['id']
    assert room_id in [item['id'] for item in member.get('/chat/api/rooms').json]
    assert room_id not in [item['id'] for item in outsider.get('/chat/api/rooms').json]
    assert outsider.get(f'/chat/api/rooms/{room_id}/messages').status_code == 403
    assert outsider.post(f'/chat/api/communities/{community_id}/rooms', json={'name':'Чужой чат'}).status_code == 404
    assert owner.get('/chat/api/communities').json[0]['rooms'][0]['id'] == room_id


def test_room_message_pinning_is_room_scoped_and_owner_managed(chat):
    app, _ = chat
    owner, member, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    room_id = owner.post('/chat/api/rooms', json={
        'name':'Закрепы', 'is_group':True, 'is_private':True, 'member_ids':[2],
    }).json['id']
    with app.app_context():
        message = ChatMessage(room_id=room_id, sender_id=1, ciphertext='secret-ciphertext', counter=0)
        db.session.add(message); db.session.commit(); message_id = message.id
    endpoint=f'/chat/api/rooms/{room_id}/pinned/{message_id}'
    assert owner.post(endpoint, json={}).status_code == 200
    pinned = owner.get(f'/chat/api/rooms/{room_id}/pinned').json
    assert len(pinned) == 1 and pinned[0]['message']['id'] == message_id
    assert 'ciphertext' not in pinned[0]
    assert member.post(endpoint, json={}).status_code == 403
    assert outsider.get(f'/chat/api/rooms/{room_id}/pinned').status_code == 403
    assert member.get(f'/chat/api/rooms/{room_id}/messages').json[0]['pinned'] is True
    assert member.delete(endpoint).status_code == 403
    assert owner.delete(endpoint).status_code == 200


def test_profile_full_name_update_does_not_deactivate_account(chat):
    app, _ = chat
    client = signed_in(app, 1)
    assert client.post('/users/profile/full-name', json={'last_name':'Петров'}).status_code == 400
    response = client.post('/users/profile/full-name', json={
        'last_name':'  Петров ', 'first_name':' Пётр ', 'patronymic':'Петрович'
    })
    assert response.status_code == 200
    assert response.json == {'ok':True,'full_name':'Петров Пётр Петрович',
                             'last_name':'Петров','first_name':'Пётр','is_active':True}
    with app.app_context():
        assert db.session.get(User, 1).is_active is True
        assert db.session.get(User, 1).patronymic == 'Петрович'


def test_contact_surname_search_is_organization_scoped(chat):
    app, _ = chat
    with app.app_context():
        db.session.get(User, 2).organization_id = 2
        db.session.get(User, 3).organization_id = 1
        db.session.get(User, 1).organization_id = 1
        db.session.get(User, 1).last_name = 'Иванов'
        db.session.get(User, 1).first_name = 'Иван'
        db.session.get(User, 2).last_name = 'Петров'
        db.session.get(User, 2).first_name = 'Борис'
        db.session.get(User, 3).last_name = 'Петров'
        db.session.get(User, 3).first_name = 'Виктор'
        db.session.commit()
    client = signed_in(app, 1)
    matches = client.get('/chat/api/contacts?last_name=Петров')
    assert matches.status_code == 200
    assert matches.json == []
    assert client.post('/chat/api/contacts', json={'user_id':2}).status_code == 403


def test_contact_edit_block_delete_and_dm_block(chat):
    app, _ = chat
    owner, peer = signed_in(app, 1), signed_in(app, 2)
    assert owner.post('/chat/api/contacts', json={'user_id': 2}).status_code == 200
    room_id = owner.post('/chat/api/dm/2').json['id']
    changed = owner.patch('/chat/api/contacts/2', json={'nickname': 'Коллега', 'is_blocked': True})
    assert changed.status_code == 200 and changed.json['nickname'] == 'Коллега'
    assert owner.post('/chat/api/dm/2').status_code == 403
    assert owner.post(f'/chat/api/rooms/{room_id}/messages', json={}).status_code == 403
    assert peer.post(f'/chat/api/rooms/{room_id}/messages', json={}).status_code == 403
    assert owner.patch('/chat/api/contacts/2', json={'is_blocked': False}).json['is_blocked'] is False
    assert owner.get('/chat/api/contacts').json[0]['nickname'] == 'Коллега'
    assert owner.delete('/chat/api/contacts/2').status_code == 200
    assert owner.patch('/chat/api/contacts/2', json={'nickname': 'x'}).status_code == 404


def test_room_transfer_and_cover_are_owner_scoped(chat):
    from PIL import Image

    app, _ = chat
    owner, member, outsider = [signed_in(app, uid) for uid in (1, 2, 3)]
    room_id = owner.post('/chat/api/rooms', json={
        'name': 'Права', 'is_group': True, 'is_private': True, 'member_ids': [2],
    }).json['id']
    image = BytesIO()
    Image.new('RGB', (4, 3), 'red').save(image, format='PNG')
    payload = {'data': 'data:image/png;base64,' + base64.b64encode(image.getvalue()).decode()}
    assert member.put(f'/chat/api/rooms/{room_id}/cover', json=payload).status_code == 403
    assert owner.put(f'/chat/api/rooms/{room_id}/cover', json=payload).status_code == 200
    assert member.get(f'/chat/api/rooms/{room_id}/cover').data
    assert outsider.get(f'/chat/api/rooms/{room_id}/cover').status_code == 404
    assert outsider.post(f'/chat/api/rooms/{room_id}/transfer', json={'user_id': 2}).status_code == 403
    assert owner.post(f'/chat/api/rooms/{room_id}/transfer', json={'user_id': 2}).json['creator_id'] == 2
    assert member.delete(f'/chat/api/rooms/{room_id}').status_code == 200


def test_contact_card_is_client_encrypted_and_rendered(chat):
    app, _ = chat
    owner, peer = signed_in(app, 1), signed_in(app, 2)
    room_id = owner.post('/chat/api/dm/2').json['id']
    # Contact payloads use the same opaque ciphertext format as text messages.
    assert 'contact' not in owner.get(f'/chat/api/rooms/{room_id}/messages').get_data(as_text=True)


def test_cross_org_chat_members_requires_dedicated_permission(chat):
    from templates.roles.database_roles import save_role, save_roles_to_user_by_id
    from templates.roles.permissions import Permissions, Role

    app, _ = chat
    with app.app_context():
        role = Role(None, 'Cross-org chat invitations', permissions={Permissions.chat_cross_org_members, Permissions.chat_access})
        save_role(role, db=db.session)
        save_roles_to_user_by_id(1, [role.id], db=db.session)
        room = ChatRoom(
            name='Cross-org', organization_id=1, is_group=True, is_private=True, creator_id=1
        )
        db.session.add(room); db.session.flush()
        db.session.add(ChatRoomMember(room_id=room.id, user_id=1, role='owner'))
        db.session.commit(); room_id = room.id
    admin = signed_in(app, 1)
    assert [u['id'] for u in admin.get(f'/chat/api/users?room_id={room_id}').json] == [2, 3]
    with app.app_context():
        ChatRoomMember.query.filter_by(room_id=room_id, user_id=1).delete()
        db.session.query(ChatRoom).filter_by(id=room_id).delete()
        db.session.commit()
        room = ChatRoom(name='Cross-org', organization_id=2, is_group=True, is_private=True, creator_id=1)
        db.session.add(room); db.session.flush()
        db.session.add(ChatRoomMember(room_id=room.id, user_id=1, role='owner'))
        db.session.commit(); room_id = room.id
    assert [u['id'] for u in admin.get(f'/chat/api/users?room_id={room_id}').json] == [2, 3]
    assert admin.post(f'/chat/api/rooms/{room_id}/members', json={'user_id':3}).status_code == 200
    with app.app_context():
        regular_room = ChatRoom(name='Regular', organization_id=1, is_group=True, is_private=True, creator_id=2)
        db.session.add(regular_room); db.session.flush()
        db.session.add(ChatRoomMember(room_id=regular_room.id, user_id=2, role='owner'))
        db.session.commit(); regular_room_id = regular_room.id
    assert signed_in(app, 2).get(f'/chat/api/users?room_id={regular_room_id}').json == [
        item for item in signed_in(app, 2).get('/chat/api/users').json if item['id'] == 1
    ]
    assert signed_in(app, 2).post(
        f'/chat/api/rooms/{regular_room_id}/members', json={'user_id':3}
    ).status_code == 403


def grant_cross_org_chat_members(app, uid=1):
    from templates.roles.database_roles import save_role, save_roles_to_user_by_id
    from templates.roles.permissions import Permissions, Role
    with app.app_context():
        role = Role(None, 'Cross-org chat invitations', permissions={Permissions.chat_cross_org_members, Permissions.chat_access})
        save_role(role, db=db.session)
        save_roles_to_user_by_id(uid, [role.id], db=db.session)


def test_profile_edit_button_opens_name_form(chat):
    from jinja2 import DictLoader, ChoiceLoader

    app, _ = chat
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    client = signed_in(app, 1)
    response = client.get('/users/profile')
    assert response.status_code == 200
    assert b'id="edit-profile-button"' in response.data
    assert b'id="edit-profile-details"' in response.data
    assert b"document.getElementById('edit-profile-details').open = true" in response.data
    assert b"document.getElementById('profile-last-name').focus()" in response.data


def test_profile_full_name_update_requires_login(chat):
    app, _ = chat
    assert app.test_client().post('/users/profile/full-name', json={'full_name':'Иванов Иван'}).status_code == 401


def test_avatar_upload_is_validated_private_and_keeps_account_active(chat, tmp_path):
    from PIL import Image

    app, _ = chat
    app.instance_path = str(tmp_path)
    client = signed_in(app, 1)
    image = Image.new('RGB', (32, 24), color='blue')
    content = BytesIO()
    image.save(content, format='PNG')
    response = client.post('/users/profile/avatar', data={
        'avatar': (BytesIO(content.getvalue()), 'avatar.png')
    }, content_type='multipart/form-data')
    assert response.status_code == 302
    with app.app_context():
        user = db.session.get(User, 1)
        assert user.avatar == 'user-1.jpg'
        assert user.is_active is True
    assert client.get('/users/avatar/1').status_code == 200
    dm = client.post('/chat/api/dm/2').json['id']
    assert client.get(f'/chat/api/rooms/{dm}/members').json[0]['avatar'] == '/users/avatar/1'
    recipient_room = next(room for room in signed_in(app, 2).get('/chat/api/rooms').json if room['id'] == dm)
    assert recipient_room['avatar_url'] == '/users/avatar/1'
    assert client.get(f'/chat/api/rooms/{dm}/messages').status_code == 200
    assert app.test_client().get('/users/avatar/1').status_code == 401

    invalid = client.post('/users/profile/avatar', data={
        'avatar': (BytesIO(b'not an image'), 'avatar.png')
    }, content_type='multipart/form-data')
    assert invalid.status_code == 302
    assert client.get('/users/avatar/1').status_code == 200


def _push_config(app):
    from cryptography.hazmat.primitives.asymmetric import ec
    from templates.chat.push import b64url
    key = ec.generate_private_key(ec.SECP256R1())
    app.config.update(
        CHAT_VAPID_PRIVATE_KEY=b64url(key.private_numbers().private_value.to_bytes(32, 'big')),
        CHAT_VAPID_SUBJECT='mailto:test@example.invalid',
    )


def _push_subscription(number):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from templates.chat.push import b64url
    point = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint)
    return {'endpoint': f'https://fcm.googleapis.com/fcm/send/test-{number}',
            'keys': {'p256dh': b64url(point), 'auth': b64url(random(16))}}


def test_push_opt_in_session_and_endpoint_validation(chat):
    from templates.chat.chat_models import ChatPushSubscription
    app, _ = chat
    a, b = [signed_in(app, i) for i in (1, 2)]
    url = '/chat/api/push'
    assert a.get(url).json == {'enabled': False, 'public_key': None}
    assert a.post(url, json=_push_subscription(1)).status_code == 503
    _push_config(app)
    assert a.get(url).json['public_key']
    assert app.test_client().post(url, json=_push_subscription(1)).status_code == 401
    assert a.post(url, json=_push_subscription(1), headers={'X-Chat-User': '2'}).status_code == 403
    sub = _push_subscription(1)
    for endpoint in ['http://fcm.googleapis.com/fcm/send/a',
                     'https://127.0.0.1/x', 'https://fcm.googleapis.com.evil.invalid/fcm/send/x',
                     'https://fcm.googleapis.com:443/fcm/send/x',
                     'https://fcm.googleapis.com@evil.invalid/fcm/send/x',
                     'https://fcm.googleapis.com/fcm/send/../x',
                     'https://fcm.googleapis.com/fcm/send/a?x=1',
                     'https://fcm.googleapis.com/fcm/send/a\n']:
        assert a.post(url, json={**sub, 'endpoint': endpoint}).status_code == 400
    assert a.post(url, json={**sub, 'keys': {'p256dh': 'bad', 'auth': 'a'}}).status_code == 400
    assert a.post(url, json=sub).status_code == 200
    assert a.get(url).json['enabled']
    assert a.get(url).cache_control.no_store
    assert b.post(url, json=sub).status_code == 409
    assert b.get(url).json['enabled'] is False
    second = signed_in(app, 1)
    assert not second.get(url).json['enabled']
    assert second.post(url, json=_push_subscription(2)).status_code == 200
    assert a.post(url, json=sub).status_code == 200
    assert a.delete(url).json == {'enabled': False}
    assert second.get(url).json['enabled']
    # Logging out revokes only the active browser's subscription.
    assert second.post('/users/logout').status_code == 302
    with app.app_context():
        assert ChatPushSubscription.query.count() == 0


def test_push_only_unread_current_members_and_no_plaintext(chat, monkeypatch):
    from templates.chat import push
    from templates.chat.chat_models import ChatPushSubscription
    app, _ = chat
    _push_config(app)
    a, b, outsider = [signed_in(app, i) for i in (1, 2, 3)]
    for uid, client in enumerate((a, b, outsider), 1):
        assert client.post('/chat/api/push', json=_push_subscription(uid)).status_code == 200
    jobs, calls = [], []
    monkeypatch.setattr(push, 'enqueue_push', jobs.append)
    monkeypatch.setattr(push, 'webpush', lambda sub, **kwargs: calls.append((sub, kwargs)))
    keys = [PrivateKey.generate(), PrivateKey.generate()]
    b64 = lambda value: base64.b64encode(bytes(value)).decode()
    for i, client in enumerate((a, b)):
        assert client.post('/chat/api/me/key', json={
            'public_key': b64(keys[i].public_key), 'private_key': b64(keys[i])}).status_code == 200
    rid = a.post('/chat/api/dm/2').json['id']
    secret = random(32)
    packet = dict(keys={str(i): b64(key.public_key) for i, key in enumerate(keys, 1)},
                  envelopes={str(i): b64(Box(keys[0], key.public_key).encrypt(secret)) for i, key in enumerate(keys, 1)},
                  ciphertext=b64(SecretBox(secret).encrypt(b'private message')), message_type='text')
    mid = a.post(f'/chat/api/rooms/{rid}/messages', json=packet).json['id']
    assert jobs == [mid]
    push.deliver(app, mid)
    assert len(calls) == 1
    assert calls[0][0]['endpoint'].endswith('test-2')
    assert json.loads(calls[0][1]['data']) == {'message_id': mid}
    assert calls[0][1]['ttl'] == 120
    notice = f'/chat/api/push/notice/{mid}'
    assert b.get(notice).json == {'show': True, 'room_id': rid, 'account_id': 2}
    assert b.get(notice).cache_control.no_store
    assert a.get(notice).json == outsider.get(notice).json == {'show': False}
    assert signed_in(app, 2).get(notice).json == {'show': False}
    assert outsider.put(f'/chat/api/rooms/{rid}/push-muted', json={'muted': True}).status_code == 403
    assert b.put(f'/chat/api/rooms/{rid}/push-muted', json={'muted': True}).status_code == 200
    assert b.get('/chat/api/rooms').json[0]['push_muted']
    assert b.put(f'/chat/api/rooms/{rid}/preference', json={'state': 'pinned'}).status_code == 200
    assert b.get('/chat/api/rooms').json[0]['push_muted']
    assert b.get(notice).json == {'show': False}
    calls.clear()
    push.deliver(app, mid)
    assert not calls
    assert b.put(f'/chat/api/rooms/{rid}/push-muted', json={'muted': False}).status_code == 200
    assert b.get('/chat/api/rooms').json[0]['preference_state'] == 'pinned'
    assert b.put(f'/chat/api/rooms/{rid}/read-cursor', json={'message_id': mid}).status_code == 200
    assert b.get(notice).json == {'show': False}
    push.deliver(app, mid)
    assert not calls
    second = a.post(f'/chat/api/rooms/{rid}/messages', json=packet).json['id']
    assert b.get(f'/chat/api/push/notice/{second}').json['show']
    assert a.delete(f'/chat/api/rooms/{rid}/members/2').status_code == 200
    assert b.get(f'/chat/api/push/notice/{second}').json == {'show': False}
    push.deliver(app, second)
    assert not calls
    with app.app_context():
        assert ChatPushSubscription.query.count() == 3


def test_push_attachment_only_after_completion_and_expired_subscription(chat, monkeypatch):
    from templates.chat import push
    from templates.chat.chat_models import ChatPushSubscription
    from datetime import datetime, timedelta
    app, _ = chat
    _push_config(app)
    a, b = [signed_in(app, i) for i in (1, 2)]
    sub = _push_subscription(2)
    assert b.post('/chat/api/push', json=sub).status_code == 200
    jobs = []
    monkeypatch.setattr(push, 'enqueue_push', jobs.append)
    keys = [PrivateKey.generate(), PrivateKey.generate()]
    b64 = lambda value: base64.b64encode(bytes(value)).decode()
    pubs = {str(i): b64(key.public_key) for i, key in enumerate(keys, 1)}
    for uid, client in enumerate((a, b), 1):
        assert client.post('/chat/api/me/key', json={
            'public_key': pubs[str(uid)], 'private_key': b64(keys[uid-1])}).status_code == 200
    rid = a.post('/chat/api/dm/2').json['id']
    file_key, message_key = random(32), random(32)
    packet = dict(keys=pubs, ciphertext=b64(bytes(41)), size=1, chunk_count=1,
                  envelopes={str(i): b64(Box(keys[0], k.public_key).encrypt(message_key)) for i, k in enumerate(keys, 1)},
                  file_envelopes={str(i): b64(Box(keys[0], k.public_key).encrypt(file_key)) for i, k in enumerate(keys, 1)})
    aid = a.post(f'/chat/api/rooms/{rid}/attachments', json=packet).json['id']
    mid = b.get(f'/chat/api/rooms/{rid}/messages').json[0]['id']
    assert not jobs
    notice = f'/chat/api/push/notice/{mid}'
    assert b.get(notice).json == {'show': False}
    assert a.put(f'/chat/api/attachments/{aid}/chunks/0', data=random(41),
                 headers={'Content-Type': 'application/octet-stream'}).status_code == 204
    for _ in range(2):
        assert a.post(f'/chat/api/attachments/{aid}/complete', json={}).status_code == 200
    assert jobs == [mid]
    assert b.get(notice).json['show']
    class Expired:
        status_code = 410
    def gone(*args, **kwargs):
        raise push.WebPushException('gone', response=Expired())
    monkeypatch.setattr(push, 'webpush', gone)
    push.deliver(app, mid)
    with app.app_context():
        assert ChatPushSubscription.query.count() == 0
    assert b.get(notice).json == {'show': False}
    assert b.post('/chat/api/push', json=sub).status_code == 200
    with app.app_context():
        ChatPushSubscription.query.one().expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
    assert not b.get('/chat/api/push').json['enabled']
    assert b.get(notice).json == {'show': False}


def test_push_transport_encrypts_and_does_not_follow_redirects(chat, monkeypatch):
    from templates.chat import push
    import requests
    app, _ = chat
    _push_config(app)
    a, b = [signed_in(app, i) for i in (1, 2)]
    sub = _push_subscription(2)
    assert b.post('/chat/api/push', json=sub).status_code == 200
    rid = a.post('/chat/api/dm/2').json['id']
    with app.app_context():
        message = ChatMessage(room_id=rid, sender_id=1, key_version=-1, counter=1,
                              ciphertext=json.dumps({'envelopes': {'1':'opaque', '2':'opaque'}}))
        db.session.add(message)
        db.session.commit()
        mid = message.id
    calls = []
    def post(transport, url, **kwargs):
        calls.append((url, kwargs, transport.trust_env))
        response = requests.Response()
        response.status_code = 201
        response._content = b''
        return response
    monkeypatch.setattr(requests.Session, 'post', post)
    push.deliver(app, mid)
    assert len(calls) == 1
    url, options, trust_env = calls[0]
    assert url == sub['endpoint']
    assert options['allow_redirects'] is False
    assert trust_env is False
    assert options['timeout'] == 5
    assert options['headers']['content-encoding'] == 'aes128gcm'
    assert options['headers']['authorization'].startswith('vapid ')
    assert b'message_id' not in options['data']


def test_bulk_message_actions_are_atomic_and_account_scoped(chat):
    from templates.chat.chat_models import ChatAttachment, ChatAttachmentChunk, FavoriteMessage
    app, _ = chat
    sender, recipient, outsider = [signed_in(app, i) for i in (1, 2, 3)]
    rid = sender.post('/chat/api/dm/2').json['id']
    other = sender.post('/chat/api/rooms', json={'name':'Other', 'is_private':True}).json['id']
    with app.app_context():
        messages = [
            ChatMessage(room_id=rid, sender_id=1, ciphertext='opaque-1', counter=1),
            ChatMessage(room_id=rid, sender_id=1, ciphertext='opaque-2', counter=2),
            ChatMessage(room_id=rid, sender_id=2, ciphertext='opaque-3', counter=1),
            ChatMessage(room_id=other, sender_id=1, ciphertext='opaque-4', counter=1),
        ]
        db.session.add_all(messages)
        db.session.flush()
        first, second, peer, foreign = [m.id for m in messages]
        attachment = ChatAttachment(id='e' * 32, room_id=rid, sender_id=1, message_id=second,
                                    size_bytes=1, chunk_count=1, uploaded_chunks=1, complete=True)
        db.session.add(attachment)
        db.session.flush()
        db.session.add(ChatAttachmentChunk(attachment_id=attachment.id, chunk_index=0, ciphertext=b'x' * 41))
        db.session.add_all([PinnedMessage(room_id=rid, message_id=first, pinned_by=1),
                            ChatReaction(message_id=first, user_id=2, emoji='👍'),
                            ChatPollVote(message_id=first, user_id=2, option_id='a' * 32)])
        db.session.commit()
    favorite = f'/chat/api/rooms/{rid}/favorites/bulk'
    delete = f'/chat/api/rooms/{rid}/messages/bulk-delete'
    for ids in ([], [first, first], [True], ['1'], [0], list(range(1, 52))):
        assert sender.post(delete, json={'message_ids':ids}).status_code == 400
        assert sender.post(favorite, json={'message_ids':ids, 'favorite':True}).status_code == 400
    assert sender.post(favorite, json={'message_ids':[first], 'favorite':'true'}).status_code == 400
    assert outsider.post(favorite, json={'message_ids':[first], 'favorite':True}).status_code == 403
    assert outsider.post(delete, json={'message_ids':[first]}).status_code == 403
    assert sender.post(favorite, json={'message_ids':[first, foreign], 'favorite':True}).status_code == 403
    assert not sender.get('/chat/api/favorites').json
    for _ in range(2):
        assert recipient.post(favorite, json={'message_ids':[first, second], 'favorite':True}).status_code == 200
    assert set(recipient.get('/chat/api/favorites').json) == {first, second}
    assert not sender.get('/chat/api/favorites').json
    assert sender.post(favorite, json={'message_ids':[first, peer], 'favorite':True}).status_code == 200
    assert sender.post(favorite, json={'message_ids':[peer], 'favorite':False}).status_code == 200
    assert sender.get('/chat/api/favorites').json == [first]
    for ids in ([first, peer], [first, foreign], [first, 999999]):
        assert sender.post(delete, json={'message_ids':ids}).status_code == 403
    assert {m['id'] for m in sender.get(f'/chat/api/rooms/{rid}/messages').json} == {first, second, peer}
    assert sender.post(delete, json={'message_ids':[first, second]}).json == {'deleted':[first, second]}
    assert {m['id'] for m in recipient.get(f'/chat/api/rooms/{rid}/messages').json} == {peer}
    assert not recipient.get('/chat/api/favorites').json
    assert not sender.get('/chat/api/favorites').json
    with app.app_context():
        assert db.session.get(ChatMessage, foreign) is not None
        assert FavoriteMessage.query.count() == 0
        assert PinnedMessage.query.count() == 0
        assert ChatReaction.query.count() == 0
        assert ChatPollVote.query.count() == 0
        assert ChatAttachment.query.count() == 0
        assert ChatAttachmentChunk.query.count() == 0


def test_personal_chat_folders_are_private_and_revisioned(chat):
    from templates.chat.chat_models import ChatFolder, ChatFolderRoom
    app, _ = chat
    a, b, outsider = [signed_in(app, i) for i in (1, 2, 3)]
    rid = a.post('/chat/api/dm/2').json['id']
    private = a.post('/chat/api/rooms', json={'name':'Private', 'is_private':True}).json['id']
    public = a.post('/chat/api/rooms', json={'name':'Public', 'is_private':False}).json['id']
    url = '/chat/api/folders'
    assert app.test_client().get(url).status_code == 401
    assert a.get(url).json == b.get(url).json == []
    assert a.get(url).cache_control.no_store
    for name in ('', ' ', 'x'*41, 'a\x00b'):
        assert a.post(url, json={'name':name, 'room_ids':[]}).status_code == 400
    for ids in ([rid, rid], ['1'], [True], [0], [999999]):
        expected = 403 if ids == [999999] else 400
        assert a.post(url, json={'name':'Bad', 'room_ids':ids}).status_code == expected
    assert outsider.post(url, json={'name':'No access', 'room_ids':[rid]}).status_code == 403
    assert b.post(url, json={'name':'No membership', 'room_ids':[public]}).status_code == 403
    result = a.post(url, json={'name':' Работа ', 'room_ids':[rid, private]})
    assert result.status_code == 201
    folder = result.json
    assert folder['name'] == 'Работа' and folder['revision'] == 1
    assert set(folder['room_ids']) == {rid, private}
    fid = folder['id']
    assert a.post(url, json={'name':'работа', 'room_ids':[]}).status_code == 409
    other = b.post(url, json={'name':'Работа', 'room_ids':[rid]})
    assert other.status_code == 201 and other.json['id'] != fid
    assert len(b.get(url).json) == 1 and outsider.get(url).json == []
    target = f'{url}/{fid}'
    assert b.put(target, json={'name':'Steal', 'room_ids':[rid], 'revision':1}).status_code == 404
    assert b.delete(target+'?revision=1').status_code == 404
    assert a.put(target, json={'name':'New', 'room_ids':[999999], 'revision':1}).status_code == 403
    assert a.get(url).json == [folder]
    updated = a.put(target, json={'name':'Проекты', 'room_ids':[rid], 'revision':1})
    assert updated.status_code == 200 and updated.json['revision'] == 2
    assert a.put(target, json={'name':'Stale', 'room_ids':[], 'revision':1}).status_code == 409
    assert a.delete(target+'?revision=1').status_code == 409
    assert a.get(url).json[0]['name'] == 'Проекты'
    # Removing a member makes that member's folder entry inaccessible without
    # affecting the room, the other participant's folder or their messages.
    assert a.delete(f'/chat/api/rooms/{rid}/members/2').status_code == 200
    assert b.get(url).json[0]['room_ids'] == []
    assert a.get(url).json[0]['room_ids'] == [rid]
    assert a.delete(target+'?revision=2').json == {'ok':True}
    assert a.get(url).json == []
    assert a.get(f'/chat/api/rooms/{rid}/messages').status_code == 200
    with app.app_context():
        assert ChatFolder.query.filter_by(user_id=1).count() == 0
        assert ChatFolderRoom.query.filter_by(folder_id=fid).count() == 0
        assert db.session.get(ChatRoom, rid) is not None


def test_chat_folder_count_limit_and_multiple_membership(chat):
    app, _ = chat
    a = signed_in(app, 1)
    rid = a.post('/chat/api/rooms', json={'name':'Shared', 'is_private':True}).json['id']
    for i in range(20):
        assert a.post('/chat/api/folders', json={'name':f'Папка {i}', 'room_ids':[rid]}).status_code == 201
    assert len(a.get('/chat/api/folders').json) == 20
    assert all(f['room_ids'] == [rid] for f in a.get('/chat/api/folders').json)
    assert a.post('/chat/api/folders', json={'name':'Extra', 'room_ids':[]}).status_code == 409


def test_logout_revokes_copied_cookie_and_open_socket(chat):
    app, socket = chat
    a, b = [signed_in(app, i) for i in (1, 2)]
    room = a.post('/chat/api/dm/2').json['id']
    ac = socket.test_client(app, flask_test_client=a)
    bc = socket.test_client(app, flask_test_client=b)
    copied = app.test_client()
    name = app.config['SESSION_COOKIE_NAME']
    copied.set_cookie(name, a.get_cookie(name).value)
    assert copied.get('/chat/api/rooms').status_code == 200
    assert a.post('/users/logout').status_code == 302
    assert not ac.is_connected()
    assert copied.get('/chat/api/rooms').status_code == 401
    assert bc.is_connected()
    assert bc.emit('typing', {'room_id':room}, callback=True) == {'ok':True}


def test_admin_revocation_survives_reactivation(chat):
    from templates.auth.login_sessions import revoke_user_sessions
    app, socket = chat
    a = signed_in(app, 1)
    ac = socket.test_client(app, flask_test_client=a)
    with app.app_context():
        db.session.get(User, 1).is_active = False
        revoke_user_sessions(1)
        db.session.commit()
        db.session.get(User, 1).is_active = True
        db.session.commit()
    assert not ac.is_connected()
    assert a.get('/chat/api/rooms').status_code == 401
    assert signed_in(app, 1).get('/chat/api/rooms').status_code == 200


def test_blocked_contact_cannot_create_or_complete_attachment(chat):
    app, _ = chat
    a, b = [signed_in(app, i) for i in (1, 2)]
    keys = [PrivateKey.generate(), PrivateKey.generate()]
    b64 = lambda value: base64.b64encode(value).decode()
    pubs = {str(i): b64(bytes(key.public_key)) for i, key in enumerate(keys, 1)}
    for i, client in enumerate((a,b),1):
        assert client.post('/chat/api/me/key', json={'public_key':pubs[str(i)], 'private_key':b64(bytes(keys[i-1]))}).status_code == 200
    room = b.post('/chat/api/dm/1').json['id']
    env = {str(i):b64(Box(keys[1], key.public_key).encrypt(random(32))) for i,key in enumerate(keys,1)}
    packet = dict(keys=pubs, envelopes=env, file_envelopes=env, ciphertext=b64(bytes(41)), size=1, chunk_count=1)
    aid = b.post(f'/chat/api/rooms/{room}/attachments', json=packet).json['id']
    assert b.put(f'/chat/api/attachments/{aid}/chunks/0', data=random(41), headers={'Content-Type':'application/octet-stream'}).status_code == 204
    assert a.post('/chat/api/contacts',json={'user_id':2}).status_code == 200
    assert a.patch('/chat/api/contacts/2',json={'is_blocked':True}).status_code == 200
    for client in (a,b):
        assert client.post(f'/chat/api/rooms/{room}/attachments',json=packet).status_code == 403
    assert b.post(f'/chat/api/attachments/{aid}/complete',json={}).status_code == 404
    assert a.get(f'/chat/api/attachments/{aid}/chunks/0').status_code == 404


def test_login_form_issues_session_and_legacy_cookie_fails_closed(chat):
    from templates.auth.policy import hash_password
    app, socket = chat
    with app.app_context():
        user = db.session.get(User, 1)
        user.password_hash = hash_password('synthetic-password-123')
        db.session.commit()
    legacy = app.test_client()
    with app.app_context(), legacy.session_transaction() as state:
        state.update(user_id=1, credential_stamp=credential_stamp(db.session.get(User, 1)))
    assert legacy.get('/chat/api/rooms').status_code == 401
    browser = app.test_client()
    response = browser.post('/users/login',data={'username':'u1','password':'synthetic-password-123'})
    assert response.status_code == 302
    assert browser.get('/chat/api/rooms').status_code == 200
    conn = socket.test_client(app, flask_test_client=browser)
    assert conn.is_connected()
    browser.post('/users/logout')
    assert not conn.is_connected()


def test_live_global_notices_only_new_authorized_messages(chat):
    from templates.chat.chat_events import notify_message
    from templates.auth.login_sessions import revoke_user_sessions
    from models import ModuleSettings
    app, socket = chat
    a, b, outsider = [signed_in(app, i) for i in (1, 2, 3)]
    sockets = [socket.test_client(app, flask_test_client=c) for c in (a,b,outsider)]
    keys = [PrivateKey.generate(), PrivateKey.generate()]
    b64 = lambda value: base64.b64encode(bytes(value)).decode()
    pubs = {str(i):b64(key.public_key) for i,key in enumerate(keys,1)}
    for i,c in enumerate((a,b),1):
        assert c.post('/chat/api/me/key', json={'public_key':pubs[str(i)],'private_key':b64(keys[i-1])}).status_code == 200
    rid = a.post('/chat/api/dm/2').json['id']
    def notices(s):
        return [e['args'][0] for e in s.get_received() if e['name']=='chat_notice']
    def packet():
        key = random(32)
        return dict(keys=pubs, envelopes={str(i):b64(Box(keys[0], k.public_key).encrypt(key)) for i,k in enumerate(keys,1)}, ciphertext=b64(SecretBox(key).encrypt(b'private message')), message_type='text')
    def send():
        res=a.post(f'/chat/api/rooms/{rid}/messages',json=packet())
        assert res.status_code==201
        return res.json['id']
    mid=send()
    assert notices(sockets[0])==notices(sockets[2])==[]
    assert notices(sockets[1])==[{'message_id':mid,'room_id':rid,'account_id':2}]
    assert b.put(f'/chat/api/rooms/{rid}/push-muted',json={'muted':True}).status_code==200
    muted_mid=send(); assert notices(sockets[1])==[{'message_id':muted_mid,'room_id':rid,'account_id':2}]
    assert b.put(f'/chat/api/rooms/{rid}/push-muted',json={'muted':False}).status_code==200
    # Attachments do not alert before completion, or twice on retry.
    attach=packet(); attach.update(size=1,chunk_count=1,file_envelopes=attach['envelopes'],ciphertext=b64(bytes(41)))
    aid=a.post(f'/chat/api/rooms/{rid}/attachments',json=attach).json['id']
    assert notices(sockets[1])==[]
    assert a.put(f'/chat/api/attachments/{aid}/chunks/0',data=random(41),headers={'Content-Type':'application/octet-stream'}).status_code==204
    assert a.post(f'/chat/api/attachments/{aid}/complete',json={}).status_code==200
    assert len(notices(sockets[1]))==1
    assert a.post(f'/chat/api/attachments/{aid}/complete',json={}).status_code==200
    assert notices(sockets[1])==[]
    with app.app_context():
        db.session.add(ModuleSettings(module_key='chat',display_name='Chat',is_enabled=False));db.session.commit()
        notify_message(mid)
    assert notices(sockets[1])==[]
    with app.app_context():
        revoke_user_sessions(2);db.session.commit()
    assert not sockets[1].is_connected()



def test_corporate_chat_permission_revokes_http_socket_and_invites(chat):
    from models import UserRole
    from templates.chat.chat_events import notify_users
    app, sio = chat
    sender, recipient = signed_in(app, 1), signed_in(app, 2)
    socket = sio.test_client(app, flask_test_client=recipient)
    assert socket.is_connected()
    assert recipient.get('/chat/').status_code == 200
    with app.app_context():
        UserRole.query.filter_by(user_id=2).delete()
        db.session.commit()
        notify_users([2])
    assert not socket.is_connected()
    assert not sio.test_client(app, flask_test_client=recipient).is_connected()
    assert recipient.get('/chat/').status_code == 403
    assert recipient.get('/chat/api/me/key').status_code == 403
    assert recipient.get('/chat/api/rooms').status_code == 403
    assert sender.post('/chat/api/dm/2').status_code == 404
    assert 2 not in {row['id'] for row in sender.get('/chat/api/users').json}


def test_create_room_rollback_does_not_log_private_sql_values(chat, monkeypatch, capsys, caplog):
    from sqlalchemy.exc import IntegrityError
    app, _ = chat
    owner = signed_in(app, 1)
    recipient = signed_in(app, 2)
    def failure():
        raise IntegrityError('synthetic private room insert', {'name': 'SYNTHETIC-PRIVATE-ROOM'}, RuntimeError('synthetic failure'))
    with monkeypatch.context() as patch:
        patch.setattr(db.session, 'commit', failure)
        failed = owner.post('/chat/api/rooms', json={'name':'SYNTHETIC-PRIVATE-ROOM', 'is_group':True, 'is_private':True, 'member_ids':[2]})
    assert failed.status_code == 500
    captured = capsys.readouterr()
    assert 'SYNTHETIC-PRIVATE-ROOM' not in failed.text + captured.out + captured.err + caplog.text
    assert 'synthetic private room insert' not in failed.text + captured.out + captured.err + caplog.text
    with app.app_context():
        assert ChatRoom.query.count() == 0
        assert ChatRoomMember.query.count() == 0
    assert recipient.get('/chat/api/rooms').json == []
    created = owner.post('/chat/api/rooms', json={'name':'SYNTHETIC-PRIVATE-ROOM', 'is_group':True, 'is_private':True, 'member_ids':[2]})
    assert created.status_code == 201
    assert recipient.get('/chat/api/rooms').json[0]['id'] == created.json['id']
    assert signed_in(app, 3).get(f'/chat/api/rooms/{created.json["id"]}/members').status_code == 403


def test_create_room_committed_even_if_live_notification_fails(chat, monkeypatch, caplog, capsys):
    from templates.chat import chat_events
    app, _ = chat
    owner = signed_in(app, 1)
    recipient = signed_in(app, 2)
    def fail(*args):
        raise RuntimeError('SYNTHETIC-NOTIFICATION-PRIVATE-DETAIL')
    monkeypatch.setattr(chat_events, 'notify_member_added', fail)
    created = owner.post('/chat/api/rooms', json={'name':'Committed private room', 'is_group':True, 'is_private':True, 'member_ids':[2]})
    assert created.status_code == 201
    assert recipient.get('/chat/api/rooms').json[0]['id'] == created.json['id']
    with app.app_context():
        assert ChatRoom.query.count() == 1
        assert ChatRoomMember.query.count() == 2
    captured = capsys.readouterr()
    assert 'SYNTHETIC-NOTIFICATION-PRIVATE-DETAIL' not in created.text + captured.out + captured.err + caplog.text
