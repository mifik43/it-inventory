"""Private encrypted draft API, tested using isolated Chat-only data."""
import base64

from nacl.secret import SecretBox
from nacl.utils import random
from test_chat import chat, signed_in  # noqa: F401 - shared isolated fixture
from test_migrations import migration_database  # noqa: F401 - isolated PostgreSQL fixture

from models import db
from templates.chat.chat_models import ChatDraft


def encrypted(text):
    return base64.b64encode(SecretBox(random(32)).encrypt(text.encode())).decode()


def test_draft_is_account_owned_and_cas_tombstone_prevents_resurrection(chat):  # noqa: F811 - pytest fixture
    app, _ = chat
    first, second, peer, outsider = [signed_in(app, i) for i in (1, 1, 2, 3)]
    rid = first.post('/chat/api/dm/2').json['id']
    path = f'/chat/api/rooms/{rid}/draft'
    assert first.get(path).json == {'room_id':rid, 'revision':0, 'ciphertext':None}
    assert outsider.get(path).status_code == 403
    assert outsider.put(path, json={'revision':0, 'ciphertext':encrypted('no')}).status_code == 403
    ours, theirs = encrypted('our encrypted text'), encrypted('peer encrypted text')
    response = first.put(path, json={'revision':0, 'ciphertext':ours})
    assert response.status_code == 200 and response.json['revision'] == 1
    assert second.get('/chat/api/drafts').json == [response.json]
    assert peer.get('/chat/api/drafts').json == []
    assert peer.get(path).json['revision'] == 0
    assert peer.put(path, json={'revision':0, 'ciphertext':theirs}).json['revision'] == 1
    assert first.put(path, json={'revision':0, 'ciphertext':encrypted('stale')}).status_code == 409
    assert first.get(path).json['ciphertext'] == ours
    assert second.put(path, json={'revision':1, 'ciphertext':None}).json['revision'] == 2
    assert first.put(path, json={'revision':1, 'ciphertext':encrypted('stale')}).status_code == 409
    assert first.get(path).json == {'room_id':rid,'revision':2,'ciphertext':None}
    assert peer.get(path).json['ciphertext'] == theirs
    with app.app_context():
        assert db.session.get(ChatDraft,(1,rid)).ciphertext is None
        assert db.session.get(ChatDraft,(2,rid)).ciphertext == theirs
    assert first.delete(f'/chat/api/rooms/{rid}/members/2').status_code == 200
    assert peer.get(path).status_code == 403 and peer.get('/chat/api/drafts').json == []
    assert first.get(path).json['revision'] == 2


def test_draft_requires_membership_and_bounded_opaque_payload(chat):  # noqa: F811 - pytest fixture
    app, _ = chat
    owner, peer = [signed_in(app, i) for i in (1, 2)]
    rid = owner.post('/chat/api/rooms', json={'name':'Public draft', 'is_private':False}).json['id']
    path=f'/chat/api/rooms/{rid}/draft'
    assert peer.get(f'/chat/api/rooms/{rid}/messages').status_code == 200
    assert peer.get(path).status_code == 403
    assert peer.put(path, json={'revision':0,'ciphertext':encrypted('not joined')}).status_code == 403
    assert owner.get(path, headers={'X-Chat-User':'2'}).status_code == 403
    for data in [
        {'revision':0,'ciphertext':'plaintext'},
        {'revision':True,'ciphertext':None},
        {'revision':-1,'ciphertext':None},
        {'revision':9_007_199_254_740_991,'ciphertext':None},
        {'revision':0,'ciphertext':base64.b64encode(b'a'*40).decode()},
        {'revision':0,'ciphertext':base64.b64encode(b'a'*50_001).decode()},
        {'revision':0,'ciphertext':None,'text':'should not be accepted'},
    ]:
        assert owner.put(path,json=data).status_code == 400
    assert owner.get('/chat/api/drafts').json == []
    valid=encrypted('synthetic secret')
    assert owner.put(path,json={'revision':0,'ciphertext':valid}).status_code == 200
    assert owner.get(path).json['ciphertext'] == valid


def test_postgresql_draft_concurrent_cas(migration_database):  # noqa: F811 - pytest fixture
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import text

    from migrate_database import apply_sql_migrations
    from models import Organization, User
    from templates.chat.chat_models import ChatRoom, ChatRoomMember
    from templates.chat.chat_routes import bluprint_chat_routes

    app = migration_database
    app.config['SECRET_KEY'] = 'isolated-draft-test'
    app.register_blueprint(bluprint_chat_routes)
    with app.app_context():
        apply_sql_migrations(app)
        # Re-apply migration to a populated schema without a draft table.
        db.session.execute(text('DROP TABLE chat_draft'))
        db.session.add(Organization(id=1,name='Draft test'))
        db.session.add(User(id=1,username='draft-test',password_hash='unused',organization_id=1))
        db.session.commit()
        from templates.roles.database_roles import create_roles_tables
        create_roles_tables(db.session)
        db.session.commit()
        apply_sql_migrations(app)
        db.session.add(ChatRoom(id=1,name='Draft room',organization_id=1,creator_id=1,is_private=True))
        db.session.flush()
        db.session.add(ChatRoomMember(room_id=1,user_id=1))
        db.session.commit()

    client=signed_in(app,1)
    assert client.put('/chat/api/rooms/1/draft',json={'revision':0,'ciphertext':encrypted('initial')}).status_code==200
    db.session.remove()
    cookie=client.get_cookie('session').value
    barrier=Barrier(2)
    def write(value):
        other=app.test_client()
        other.set_cookie('session',cookie)
        other.environ_base['HTTP_X_CHAT_USER']='1'
        barrier.wait(timeout=10)
        return other.put('/chat/api/rooms/1/draft',json={'revision':1,'ciphertext':value}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcome=list(pool.map(write,[None,encrypted('new')]))
    assert sorted(outcome)==[200,409]
    assert client.get('/chat/api/rooms/1/draft').json['revision']==2
