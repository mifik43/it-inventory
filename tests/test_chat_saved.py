"""Saved Messages: self-only encryption, access and PostgreSQL migration."""
import base64

import pytest
from nacl.public import Box, PrivateKey
from nacl.secret import SecretBox
from nacl.utils import random
from sqlalchemy import text
from test_chat import chat_app, signed_in
from test_migrations import migration_database  # noqa: F401 - isolated PostgreSQL fixture

from models import Organization, User, db
from templates.auth.session_security import credential_stamp
from templates.chat.chat_models import ChatMessage, ChatRoom, ChatRoomMember
from templates.chat.chat_routes import bluprint_chat_routes


@pytest.fixture
def saved_chat():
    return chat_app()


def b64(value):
    return base64.b64encode(bytes(value)).decode()


def test_saved_room_is_private_single_member_and_uses_existing_encryption(saved_chat):
    app, _ = saved_chat
    a, b = [signed_in(app, i) for i in (1, 2)]
    url = '/chat/api/me/saved-room'
    first = a.post(url, json={})
    assert first.status_code == 201
    rid = first.json['id']
    assert a.post(url, json={}).json == first.json
    other = b.post(url, json={})
    assert other.status_code == 201 and other.json['id'] != rid
    assert {room['id'] for room in a.get('/chat/api/rooms').json} == {rid}
    assert {room['id'] for room in b.get('/chat/api/rooms').json} == {other.json['id']}
    assert a.get('/chat/api/rooms').json[0]['is_saved']
    assert a.get('/chat/api/rooms').json[0]['member_count'] == 1
    assert not a.get('/chat/api/rooms').json[0]['can_manage_room']
    for client, uid, key in [(a, 1, PrivateKey.generate()), (b, 2, PrivateKey.generate())]:
        assert client.post('/chat/api/me/key', json={'public_key':b64(key.public_key), 'private_key':b64(key)}).status_code == 200
        if uid == 1:
            owner_key = key
    assert [member['user_id'] for member in a.get(f'/chat/api/rooms/{rid}/members').json] == [1]
    packet_key = random(32)
    envelope = b64(Box(owner_key, owner_key.public_key).encrypt(packet_key))
    packet = {'keys':{'1':b64(owner_key.public_key)}, 'envelopes':{'1':envelope},
              'ciphertext':b64(SecretBox(packet_key).encrypt(b'private self note')), 'message_type':'text'}
    result = a.post(f'/chat/api/rooms/{rid}/messages', json=packet)
    assert result.status_code == 201
    mid = result.json['id']
    note = a.get(f'/chat/api/rooms/{rid}/messages').json[0]
    assert SecretBox(packet_key).decrypt(base64.b64decode(note['ciphertext'])) == b'private self note'
    assert b.get(f'/chat/api/rooms/{rid}/messages').status_code == 403
    assert b.get(f'/chat/api/rooms/{rid}/members').status_code == 403
    assert b.get(f'/chat/api/rooms/previews?ids={rid}').json == []
    assert b.post(f'/chat/api/rooms/{rid}/messages', json=packet).status_code == 403
    assert a.post(f'/chat/api/rooms/{rid}/members', json={'user_id':2}).status_code == 403
    assert a.post(f'/chat/api/rooms/{rid}/transfer', json={'user_id':2}).status_code == 403
    assert a.post(f'/chat/api/rooms/{rid}/owner', json={'user_id':2}).status_code == 403
    assert a.delete(f'/chat/api/rooms/{rid}').status_code == 403
    assert a.post(f'/chat/api/rooms/{rid}/leave', json={}).status_code == 403
    assert b.post(f'/chat/api/rooms/{rid}/join', json={}).status_code == 404
    assert a.put(f'/chat/api/rooms/{rid}/preference', json={'state':'archived'}).status_code == 403
    assert a.post('/chat/api/folders', json={'name':'Bad', 'room_ids':[rid]}).status_code == 403
    assert a.post(f'/chat/api/rooms/{rid}/pinned/{mid}', json={}).status_code == 200
    assert b.post('/chat/api/favorites', json={'message_id':mid}).status_code == 403
    # Malformed legacy membership must never grant access or change the roster.
    with app.app_context():
        db.session.add(ChatRoomMember(room_id=rid, user_id=2, role='member'))
        db.session.commit()
    assert [member['user_id'] for member in a.get(f'/chat/api/rooms/{rid}/members').json] == [1]
    assert b.get(f'/chat/api/rooms/{rid}/messages').status_code == 403
    assert rid not in {room['id'] for room in b.get('/chat/api/rooms').json}
    assert a.post('/chat/api/dm/2').json['id'] != rid
    assert b.delete(f'/chat/api/messages/{mid}').status_code == 403
    assert a.delete(f'/chat/api/messages/{mid}').status_code == 200
    with app.app_context():
        assert db.session.get(ChatRoom, rid).saved_owner_id == 1
        assert db.session.get(ChatMessage, mid) is None


def test_saved_draft_sync_is_owner_only(saved_chat):
    app, _ = saved_chat
    a, same, b = [signed_in(app, i) for i in (1, 1, 2)]
    rid = a.post('/chat/api/me/saved-room', json={}).json['id']
    path = f'/chat/api/rooms/{rid}/draft'
    ciphertext = b64(SecretBox(random(32)).encrypt(b'private self draft'))
    assert a.put(path, json={'revision':0, 'ciphertext':ciphertext}).status_code == 200
    assert same.get(path).json == {'room_id':rid, 'revision':1, 'ciphertext':ciphertext}
    assert b.get(path).status_code == 403
    assert b.get('/chat/api/drafts').json == []
    assert same.put(path, json={'revision':1, 'ciphertext':None}).json['revision'] == 2
    assert a.put(path, json={'revision':1, 'ciphertext':ciphertext}).status_code == 409


def test_saved_room_attachment_acl(saved_chat):
    app, _ = saved_chat
    a, b = [signed_in(app, i) for i in (1, 2)]
    key = PrivateKey.generate()
    assert a.post('/chat/api/me/key', json={'public_key':b64(key.public_key), 'private_key':b64(key)}).status_code == 200
    rid = a.post('/chat/api/me/saved-room', json={}).json['id']
    message_key, file_key = random(32), random(32)
    packet = {'keys':{'1':b64(key.public_key)}, 'envelopes':{'1':b64(Box(key,key.public_key).encrypt(message_key))},
              'file_envelopes':{'1':b64(Box(key,key.public_key).encrypt(file_key))}, 'ciphertext':b64(bytes(41)),
              'size':1, 'chunk_count':1}
    created = a.post(f'/chat/api/rooms/{rid}/attachments', json=packet)
    assert created.status_code == 201
    aid = created.json['id']
    chunk = random(41)
    assert a.put(f'/chat/api/attachments/{aid}/chunks/0', data=chunk, headers={'Content-Type':'application/octet-stream'}).status_code == 204
    assert a.post(f'/chat/api/attachments/{aid}/complete', json={}).status_code == 200
    assert a.get(f'/chat/api/attachments/{aid}/chunks/0').data == chunk
    assert b.get(f'/chat/api/attachments/{aid}/chunks/0').status_code == 404


def test_saved_room_migration_and_account_lock_on_postgresql(migration_database):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from migrate_database import apply_sql_migrations

    app = migration_database
    app.config['SECRET_KEY'] = 'isolated-saved-test'
    app.register_blueprint(bluprint_chat_routes)
    with app.app_context():
        apply_sql_migrations(app)
        # Rehearse an upgrade with existing ordinary room.
        org = Organization(name='Test')
        db.session.add(org)
        db.session.flush()
        user = User(username='saved-test', password_hash='unused', organization_id=org.id)
        db.session.add(user)
        db.session.flush()
        from templates.roles.database_roles import create_roles_tables
        create_roles_tables(db.session)
        room = ChatRoom(name='Existing room', organization_id=org.id, creator_id=user.id)
        db.session.add(room)
        db.session.commit()
        rid, uid = room.id, user.id
        stamp = credential_stamp(user)
        db.session.execute(text('ALTER TABLE chat_room DROP COLUMN saved_owner_id'))
        db.session.commit()
        db.session.remove()
        apply_sql_migrations(app)
        assert db.session.get(ChatRoom, rid).saved_owner_id is None
        db.session.remove()
    barrier = Barrier(2)

    def create(_):
        c = app.test_client()
        c.environ_base['HTTP_X_CHAT_USER'] = str(uid)
        with c.session_transaction() as browser_session:
            browser_session.update(user_id=uid, credential_stamp=stamp)
            from auth_fixture import fixture_login
            fixture_login(c, browser_session)
        barrier.wait(timeout=10)
        response = c.post('/chat/api/me/saved-room', json={})
        return response.status_code, response.json['id']

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, (1, 2)))
    assert sorted(status for status, _ in results) == [200, 201]
    assert results[0][1] == results[1][1] != rid
    assert ChatRoom.query.filter_by(saved_owner_id=uid).count() == 1
