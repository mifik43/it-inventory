from pathlib import Path
from uuid import uuid4

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import db, InternalExpense, Organization, User, UserRole
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.expenses.routes import expenses_bp
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P, Role


@pytest.fixture()
def ledger():
    app = Flask('ledger', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.register_blueprint(expenses_bp)
    app.before_request(enforce_browser_security)
    db.init_app(app)
    clients = []
    with app.app_context():
        db.create_all()
        db.session.add_all([Organization(id=1, name='Первая'), Organization(id=2, name='Чужая')])
        for i, perms in enumerate([{P.expenses_manage}, {P.expenses_view}, {P.expenses_view, P.organizations_manage_all}, {P.organizations_manage_all}], 1):
            role = Role(None, f'r{i}', permissions=perms)
            save_role(role, db=db.session)
            user = User(id=i, username=f'u{i}', password_hash='unused', organization_id=1)
            db.session.add_all([user, UserRole(user_id=i, role_id=role.id)])
            db.session.commit()
            client = app.test_client()
            client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
            with client.session_transaction() as s:
                s.update(user_id=i, credential_stamp=credential_stamp(user))
                from auth_fixture import fixture_login
                fixture_login(client, s)
            clients.append(client)
    return app, clients


def expense(category='telecom', amount='1500,11'):
    return dict(month='2026-10', category=category, description='Акт № 17', amount=amount, key=str(uuid4()))


def test_money_and_audit(ledger):
    app, (writer, reader, _, _) = ledger
    url = '/expenses/1/add'
    first = expense()
    for entry in [first, first, expense('hardware', '500.02'), expense('software', '0.10')]:
        assert writer.post(url, data=entry).status_code == 303
    assert writer.post(url, data=dict(first, amount='7')).status_code == 409
    report = '/expenses/?month=2026-10&org=1'
    assert '2 000,23 ₽' in reader.get(report).text
    assert 'записей нет' in reader.get('/expenses/?month=2026-09').text
    for _ in range(2):
        assert writer.post('/expenses/1/1/reverse').status_code == 303
    assert '500,12 ₽' in reader.get(report).text
    with app.app_context():
        assert InternalExpense.query.count() == 4
        reversal = InternalExpense.query.filter_by(reversal_of=1).one()
        assert reversal.amount_kopecks == -150011 and reversal.created_by == 1


def test_scope_and_validation(ledger):
    app, (writer, reader, global_reader, nonfinancial) = ledger
    assert 'Чужая' not in writer.get('/expenses/').text
    assert global_reader.get('/expenses/?org=2').status_code == 200
    assert nonfinancial.get('/expenses/').status_code == 403
    assert writer.get('/expenses/?org=2').status_code == 404
    assert writer.post('/expenses/2/add', data=expense()).status_code == 404
    assert writer.post('/expenses/2/1/reverse').status_code == 404
    assert reader.post('/expenses/1/add', data=expense()).status_code == 403
    assert reader.post('/expenses/1/1/reverse').status_code == 403
    assert writer.post('/expenses/1/add', headers={'Origin': 'https://elsewhere.example'}, data=expense()).status_code == 403
    for invalid in ({'month': '2026-13'}, {'category': 'other'}, {'amount': '0'}, {'amount': '-1'}, {'amount': '2.999'}, {'description': ' '}):
        assert writer.post('/expenses/1/add', data=dict(expense(), **invalid)).status_code == 400
    with app.app_context():
        assert InternalExpense.query.count() == 0

def csrf(client):
    client.get('/expenses/?org=1&month=2026-10')
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def limit_form(token, **overrides):
    return {'month': '2026-10', 'category': 'hardware', 'amount': '1000', 'version': '0',
            'reason': 'Лимит на оборудование', 'csrf_token': token, **overrides}


def purchase_form(token, **overrides):
    return {'month': '2026-10', 'category': 'hardware', 'title': 'Тестовый монитор', 'supplier': 'Тестовый поставщик',
            'amount': '750,50', 'reason': 'Замена', 'key': str(uuid4()), 'csrf_token': token, **overrides}


def test_budget_limits_versions_and_exact_amounts(ledger):
    from models import ITBudgetRevision

    app, (writer, reader, _, _) = ledger
    token = csrf(writer)
    form = limit_form(token, amount='0')
    assert writer.post('/expenses/1/budget', data=form).status_code == 303
    assert '0,00' in reader.get('/expenses/?org=1&month=2026-10').text
    assert writer.post('/expenses/1/budget', data=form).status_code == 409
    assert writer.post('/expenses/1/budget', data=limit_form(token, version='1', amount='1000,01')).status_code == 303
    assert writer.post('/expenses/1/budget', data=limit_form(token, version='2', amount='1000,01')).status_code == 303
    for invalid in ({'amount': '-1'}, {'amount': 'abc'}, {'amount': '1.999'}, {'reason': ''}, {'version': 'x'}, {'category': 'other'}):
        expected = 409 if 'version' in invalid else 400
        assert writer.post('/expenses/1/budget', data=limit_form(token, version='2') | invalid).status_code == expected
    assert writer.post('/expenses/1/add', data=expense('hardware', '1200,02')).status_code == 303
    report = reader.get('/expenses/?org=1&month=2026-10')
    assert '1 000,01' in report.text and 'Превышение 200,01' in report.text
    assert report.cache_control.no_store
    assert 'Превышение' not in reader.get('/expenses/?org=1&month=2026-09').text
    history = reader.get('/expenses/1/budget/history?month=2026-10')
    assert 'Лимит на оборудование' in history.text and '1 000,01' in history.text
    assert 'name="amount"' not in report.text
    with app.app_context():
        revisions = ITBudgetRevision.query.order_by(ITBudgetRevision.version).all()
        assert [(r.version, r.limit_kopecks, r.actor_id) for r in revisions] == [(1, 0, 1), (2, 100001, 1)]


def test_purchase_lifecycle_commitments_and_atomic_posting(ledger):
    from models import ITPurchase, ITPurchaseEvent

    app, (writer, reader, _, _) = ledger
    token = csrf(writer)
    report_url = '/expenses/?org=1&month=2026-10'
    assert writer.post('/expenses/1/budget', data=limit_form(token)).status_code == 303
    form = purchase_form(token)
    response = writer.post('/expenses/1/purchases/add', data=form)
    assert response.status_code == 303
    path = response.location
    assert writer.post('/expenses/1/purchases/add', data=form).location == path
    assert writer.post('/expenses/1/purchases/add', data=form | {'amount': '1'}).status_code == 409
    assert writer.post('/expenses/1/purchases/add', data=form | {'reason': 'Другое'}).status_code == 409
    assert 'Тестовый монитор' in reader.get(path).text
    assert 'Тестовый монитор' in reader.get('/expenses/1/purchases?month=2026-10&status=planned').text
    assert 'Тестовый монитор' not in reader.get('/expenses/1/purchases?month=2026-10&status=approved').text
    assert 'Всего обязательств: <strong>0,00 ₽' in reader.get(report_url).text
    def move(version, status, **extra):
        return writer.post(path + '/transition', data={'version': version, 'status': status, 'reason': 'Тестовый документ',
                                                      'csrf_token': token, **extra})
    assert move(1, 'posted', actual_month='2026-10', actual_amount='1').status_code == 400
    assert move(1, 'approved').status_code == 303
    assert move(1, 'ordered').status_code == 409
    assert 'Всего обязательств: <strong>750,50 ₽' in reader.get(report_url).text
    assert move(2, 'ordered').status_code == 303
    assert move(3, 'received').status_code == 303
    assert move(4, 'posted', actual_month='2026-11', actual_amount='0').status_code == 400
    assert move(4, 'posted', actual_month='2026-11', actual_amount='825,55').status_code == 303
    assert move(4, 'posted', actual_month='2026-11', actual_amount='825,55').status_code == 409
    assert move(5, 'cancelled').status_code == 400
    assert 'Всего обязательств: <strong>0,00 ₽' in reader.get(report_url).text
    assert '825,55 ₽' in reader.get('/expenses/?org=1&month=2026-11').text
    with app.app_context():
        purchase = ITPurchase.query.one()
        entry = InternalExpense.query.one()
        assert purchase.expense_id == entry.id and entry.amount_kopecks == 82555
        assert entry.month.isoformat() == '2026-11-01' and entry.category == 'hardware'
        assert [e.status for e in ITPurchaseEvent.query.order_by(ITPurchaseEvent.version)] == [
            'planned', 'approved', 'ordered', 'received', 'posted'
        ]
        entry_id = entry.id
    assert writer.post(f'/expenses/1/{entry_id}/reverse').status_code == 303
    assert 'Сторнирован в журнале' in reader.get(path).text
    assert 'Всего учтено</dt><dd class="col-6"><strong>0,00 ₽' in reader.get('/expenses/?org=1&month=2026-11').text


def test_planning_scope_and_csrf(ledger):
    from models import ITBudgetRevision, ITPurchase

    app, (writer, reader, global_reader, nonfinancial) = ledger
    token = csrf(writer)
    reader_token = csrf(reader)
    assert writer.post('/expenses/1/budget', data=limit_form('wrong')).status_code == 403
    assert writer.post('/expenses/1/budget', data=limit_form(token), headers={'Origin': 'https://other.invalid'}).status_code == 403
    assert writer.post('/expenses/2/budget', data=limit_form(token)).status_code == 404
    assert reader.post('/expenses/1/budget', data=limit_form(reader_token)).status_code == 403
    assert writer.post('/expenses/2/purchases/add', data=purchase_form(token)).status_code == 404
    assert writer.post('/expenses/1/purchases/add', data=purchase_form('wrong')).status_code == 403
    assert writer.post('/expenses/1/purchases/add', data=purchase_form(token, title='')).status_code == 400
    assert writer.post('/expenses/1/purchases/add', data=purchase_form(token, supplier='x' * 201)).status_code == 400
    path = writer.post('/expenses/1/purchases/add', data=purchase_form(token)).location
    other = path.replace('/expenses/1/', '/expenses/2/')
    assert writer.get(other).status_code == 404
    assert global_reader.get(other).status_code == 404
    assert nonfinancial.get(path).status_code == 403
    assert writer.get('/expenses/2/budget/history').status_code == 404
    assert nonfinancial.get('/expenses/1/purchases').status_code == 403
    assert global_reader.get('/expenses/2/purchases').status_code == 200
    assert reader.post(path + '/transition', data={'version': '1', 'status': 'approved', 'reason': 'x', 'csrf_token': reader_token}).status_code == 403
    assert writer.post(path + '/transition', data={'version': '1', 'status': 'approved', 'reason': 'x', 'csrf_token': 'wrong'}).status_code == 403
    assert writer.post(path + '/transition', data={'version': '1', 'status': 'cancelled', 'reason': 'Отказ', 'csrf_token': token}).status_code == 303
    with app.app_context():
        assert ITPurchase.query.one().status == 'cancelled' and ITBudgetRevision.query.count() == 0
        assert InternalExpense.query.count() == 0
