"""No live API calls: exact wire contract, rights, queue, cancellation and uncertain outcomes."""
from uuid import uuid4

import pytest
import requests
from cryptography.fernet import Fernet

from models import MarketingContent as Content
from models import MarketingPublication as Job
from models import MarketingPublisher as Account
from models import UserRole, db
from templates.marketing.publication_service import run_one
from templates.marketing.publish_adapters import Delivery, deliver
from tests.test_marketing import action, app, content, login, post  # noqa: F401 - pytest fixture

PUB = '/social/publications'
TOKEN = '123456:synthetic_token_only'
MAX_TOKEN = 'synthetic.MAX-token'


def pubpost(client, path, **fields):
    return client.post(PUB + path, data={'csrf_token': 'test-csrf', **fields})


def create_account(client, channel='telegram', token=TOKEN, target='-10012345', org=1, **fields):
    return pubpost(client, '/accounts/new', **{'organization_id': org, 'name': 'Test channel', 'channel': channel,
                                             'target': target, 'token': token, **fields})


def create_approved(editor, reviewer, cid, channel='telegram', **fields):
    assert content(editor, channel=channel, format='post', **fields).status_code == 302
    assert action(editor, 1, 'submit', content_id=cid).status_code == 302
    assert action(reviewer, 2, 'approve', content_id=cid).status_code == 302


def enqueue(client, cid, version=3, account_id=1, **fields):
    return pubpost(client, f'/content/{cid}/queue', **{'version': version, 'account_id': account_id, 'mode': 'now',
                                                    'confirmed': '1', 'request_key': str(uuid4()), **fields})


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv('MARKETING_PUBLISH_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('MARKETING_PUBLISH_ENABLED', '1')


def test_account_rights_queue_and_success(app, enabled, monkeypatch):  # noqa: F811
    editor, reviewer, publisher, accounts, reader, outside = [login(app, uid, 2 if uid == 4 else 1)
                                                             for uid in (1, 2, 8, 9, 3, 4)]
    assert editor.get(PUB + '/accounts').status_code == 403
    assert create_account(editor).status_code == 403
    assert create_account(accounts, org=2).status_code == 403
    assert create_account(accounts, target='123').status_code == 400
    assert create_account(accounts, token='bad-token').status_code == 400
    assert create_account(accounts).status_code == 302
    assert create_account(accounts).status_code == 409
    assert TOKEN not in accounts.get(PUB + '/accounts/1/edit').text
    with app.app_context():
        assert db.session.get(Account, 1).encrypted_token != TOKEN
        assert TOKEN not in db.session.get(Account, 1).encrypted_token
    create_approved(editor, reviewer, 1, title='Send verified')
    assert enqueue(editor, 1).status_code == 403
    assert enqueue(reader, 1).status_code == 403
    assert enqueue(outside, 1).status_code in (403, 404)
    assert enqueue(publisher, 1, confirmed='0').status_code == 400
    monkeypatch.setenv('MARKETING_PUBLISH_ENABLED','0')
    assert enqueue(publisher, 1).status_code == 409
    monkeypatch.setenv('MARKETING_PUBLISH_ENABLED','1')
    assert enqueue(publisher, 1).status_code == 302
    assert enqueue(publisher, 1).status_code == 409
    assert action(editor, 4, 'revise', note='Change while sending').status_code == 403
    assert 'Send verified' in publisher.get(PUB + '/').text
    assert 'Send verified' not in outside.get(PUB + '/').text
    calls = []

    def fake(*args):
        calls.append(args)
        return Delivery('succeeded', provider_id='42', url='https://t.me/example/42')

    with app.app_context():
        assert run_one(fake)
        assert not run_one(fake)
        row, job = db.session.get(Content,1), db.session.get(Job,1)
        assert row.status == 'published' and job.status == 'succeeded' and job.provider_id == '42'
        assert row.publication_url == 'https://t.me/example/42'
    assert calls == [('telegram','-10012345',TOKEN,'Synthetic copy')]
    assert TOKEN not in publisher.get(PUB + '/').text


def test_copy_comments_cancel_unknown_and_permission_revocation(app, enabled):  # noqa: F811
    editor, reviewer, publisher, accounts = [login(app, uid) for uid in (1, 2, 8, 9)]
    assert create_account(accounts, channel='max', token=MAX_TOKEN, target='-1234').status_code == 302
    create_approved(editor, reviewer, 1, channel='max', title='MAX message')
    copy = post(editor, '/1/copy', channel='youtube', format='video', request_key=str(uuid4()))
    assert copy.status_code == 302 and copy.location.endswith('/2')
    assert post(reviewer, '/1/comment', note='Internal review').status_code == 302
    with app.app_context():
        row = db.session.get(Content,2)
        assert row.status == 'draft' and row.channel == 'youtube' and row.assignee_id is None and row.planned_at is None
    assert 'Internal review' in publisher.get('/social/marketing/1').text
    assert enqueue(publisher, 1).status_code == 302
    assert pubpost(publisher, '/1/action', version=1, action='cancel').status_code == 302
    with app.app_context():
        assert not run_one(lambda *_: pytest.fail('Cancelled job sent'))
    assert enqueue(publisher, 1, version=5).status_code == 302
    with app.app_context():
        assert run_one(lambda *_: Delivery('unknown','connection_or_response'))
        assert not run_one(lambda *_: pytest.fail('Unknown job automatically retried'))
        assert db.session.get(Job,2).status == 'unknown'
    assert enqueue(publisher, 1, version=6).status_code == 409
    assert pubpost(accounts, '/accounts/1/edit', version=1, name='Changed', active=1).status_code == 409
    assert pubpost(publisher, '/2/action', version=3, action='confirm_absent', note='Checked', verified=0).status_code == 400
    assert pubpost(publisher, '/2/action', version=3, action='confirm_absent', note='Checked channel: no post', verified=1).status_code == 302
    assert enqueue(publisher, 1, version=7).status_code == 302
    with app.app_context():
        db.session.query(UserRole).filter_by(user_id=8).delete()
        db.session.commit()
        assert run_one(lambda *_: pytest.fail('Revoked sender dispatched'))
        assert db.session.get(Job,3).status == 'failed' and db.session.get(Job,3).error_code == 'permission_revoked'
        assert db.session.get(Content,1).status == 'planned'


class Response:
    def __init__(self, status, data):
        self.status_code, self.data = status, data

    def json(self):
        return self.data


class Wire:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def test_official_adapters_fixed_hosts_and_no_retry():
    telegram = Wire(Response(200, {'ok': True, 'result':{'type':'channel','id':-10012345,'username':'public_channel'}}),
                    Response(200, {'ok':True,'result':{'message_id':42,'chat':{'id':-10012345,'type':'channel'}}}))
    result = deliver('telegram','-10012345',TOKEN,'Synthetic',http=telegram)
    assert result.status == 'succeeded' and result.provider_id == '42'
    assert telegram.calls[1][1] == f'https://api.telegram.org/bot{TOKEN}/sendMessage'
    assert telegram.calls[1][2]['json'] == {'chat_id':-10012345,'text':'Synthetic'}
    assert all(call[2]['allow_redirects'] is False for call in telegram.calls)

    maxwire = Wire(Response(200, {'type':'channel','chat_id':-1234,'status':'active'}),
                   Response(200, {'message':{'body':{'mid':'mid.synthetic'},'recipient':{'chat_id':-1234,'chat_type':'channel'},'url':'https://max.ru/example'}}))
    result = deliver('max','-1234',MAX_TOKEN,'Synthetic',http=maxwire)
    assert result.status == 'succeeded' and result.provider_id == 'mid.synthetic'
    assert maxwire.calls[1][1] == 'https://platform-api2.max.ru/messages'
    assert maxwire.calls[1][2]['params'] == {'chat_id':-1234}
    assert maxwire.calls[1][2]['headers'] == {'Authorization':MAX_TOKEN}
    assert maxwire.calls[1][2]['json'] == {'text':'Synthetic'}
    assert MAX_TOKEN not in maxwire.calls[1][1]

    wrong = Wire(Response(200, {'type':'dialog','chat_id':-1234,'status':'active'}))
    assert deliver('max','-1234',MAX_TOKEN,'Synthetic',http=wrong).status == 'failed'
    assert len(wrong.calls) == 1
    timeout = Wire(Response(200, {'type':'channel','chat_id':-1234,'status':'active'}), requests.Timeout('not logged'))
    assert deliver('max','-1234',MAX_TOKEN,'Synthetic',http=timeout).status == 'unknown'
    assert len(timeout.calls) == 2
    unsupported = Wire()
    assert deliver('youtube','-1234',MAX_TOKEN,'Synthetic',http=unsupported).status == 'failed'
    assert not unsupported.calls


def test_scheduled_time_and_missed_window(app, enabled):  # noqa: F811
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo
    editor, reviewer, publisher, accounts = [login(app, uid) for uid in (1, 2, 8, 9)]
    assert create_account(accounts).status_code == 302
    create_approved(editor, reviewer, 1)
    planned = (datetime.now(ZoneInfo('Europe/Moscow')) + timedelta(hours=1)).replace(second=0, microsecond=0)
    assert enqueue(publisher,1,mode='schedule',planned_at=planned.isoformat(timespec='minutes')[:16]).status_code == 302
    with app.app_context():
        job = db.session.get(Job,1)
        assert job.scheduled_at == planned.astimezone(UTC).replace(tzinfo=None)
        assert not run_one(lambda *_: pytest.fail('Early delivery'))
        job.scheduled_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=16)
        db.session.commit()
        assert run_one(lambda *_: pytest.fail('Late delivery'))
        assert db.session.get(Job,1).status == 'failed' and db.session.get(Job,1).error_code == 'missed_window'
