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