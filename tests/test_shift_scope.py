from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from flask import Flask, g
from jinja2 import ChoiceLoader, DictLoader
from openpyxl import load_workbook

from models import db, Organization, Shift, TimeTrackingEmployee, User, UserRole
from templates.roles.permissions import Permissions as P, Role
from templates.roles.database_roles import save_role
from templates.shifts.shifts import bluprint_shifts_routes


@pytest.fixture
def shifts_app():
    app = Flask('shift-scope', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(bluprint_shifts_routes)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        db.session.add_all([
            Organization(id=1, name='Первая'), Organization(id=2, name='Чужая'),
            User(id=1, username='manager', full_name='Иван Иванов', password_hash='unused', organization_id=1),
            User(id=2, username='other', full_name='Пётр Петров', password_hash='unused', organization_id=2),
        ])
        role = Role(None, 'shift manager', permissions={P.shifts_read, P.shifts_manage})
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        db.session.add_all([
            Shift(organization_id=1, employee_name='Свой', shift_date=date(2026, 11, 1), shift_type='День'),
            Shift(organization_id=2, employee_name='Чужой', shift_date=date(2026, 11, 1), shift_type='День'),
            Shift(user_id=1, shift_date=date(2026, 11, 2), shift_type='День'),
            Shift(employee_name='Иван Иванов', shift_date=date(2026, 11, 4), shift_type='День'),
            Shift(employee_name='Пётр Петров', shift_date=date(2026, 11, 5), shift_type='День'),
            Shift(employee_name='Без организации', shift_date=date(2026, 11, 3), shift_type='День'),
            TimeTrackingEmployee(full_name='Мария Сидорова', organization_id=1),
            Shift(employee_name='Мария Сидорова', shift_date=date(2026, 11, 6), shift_type='День'),
        ])
        db.session.commit()

    @app.before_request
    def test_identity():
        g._cached_user = db.session.get(User, 1)

    client = app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = 1
        sess['current_org_id'] = '1'
    yield app, client
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_shifts_list_and_excel_are_limited_to_active_visible_org(shifts_app):
    _, client = shifts_app
    page = client.get('/shifts')
    assert 'Свой' in page.text and 'Чужой' not in page.text
    assert client.get('/shifts?organization_id=2').status_code == 403
    denied_export = client.get('/shifts/export.xlsx?organization_id=2')
    assert denied_export.status_code == 403

    response = client.get('/shifts/export.xlsx')
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.data), read_only=True)
    names = [row[1] for row in workbook.active.iter_rows(min_row=2, values_only=True)]
    assert 'Свой' in names
    assert 'Чужой' not in names
    assert 'Иван Иванов' in names


def test_calendar_includes_legacy_shifts_without_organization(shifts_app):
    _, client = shifts_app
    page = client.get('/shifts/calendar?year=2026&month=11')
    assert page.status_code == 200
    assert 'manager' in page.text
    assert 'Иван Иванов' in page.text
    assert 'Мария Сидорова' in page.text
    assert 'Без организации' in page.text
    assert 'Чужой' not in page.text
    # Legacy row only has a name, so it cannot be attributed to org 2 reliably.
    assert 'Пётр Петров' in page.text


def test_calendar_uses_active_organization_cookie(shifts_app):
    _, client = shifts_app
    with client.session_transaction() as sess:
        sess.pop('current_org_id', None)
    client.set_cookie('current_org_id', '1')
    page = client.get('/shifts/calendar?year=2026&month=11')
    assert page.status_code == 200
    assert 'manager' in page.text


def test_user_without_org_does_not_get_unscoped_shifts(shifts_app):
    app, client = shifts_app
    with app.app_context():
        user = db.session.get(User, 1)
        user.organization_id = None
        db.session.commit()
    with client.session_transaction() as sess:
        sess.pop('current_org_id', None)
    assert 'Свой' not in client.get('/shifts').text
    response = client.get('/shifts/export.xlsx')
    workbook = load_workbook(BytesIO(response.data), read_only=True)
    assert list(workbook.active.iter_rows(min_row=2, values_only=True)) == []


def test_all_organizations_mode_requires_permission(shifts_app):
    _, client = shifts_app
    with client.session_transaction() as sess:
        sess['current_org_id'] = 'all'
    assert client.get('/shifts').status_code == 403
    assert client.get('/shifts/export.xlsx').status_code == 403


def test_export_does_not_take_position_from_another_organization(shifts_app):
    app, client = shifts_app
    with app.app_context():
        user = db.session.get(User, 1)
        db.session.add(TimeTrackingEmployee(
            full_name='Сотрудник другой организации', position='Чужая должность',
            organization_id=2, user=user,
        ))
        db.session.commit()

    response = client.get('/shifts/export.xlsx')
    workbook = load_workbook(BytesIO(response.data), read_only=True)
    rows = list(workbook.active.iter_rows(min_row=2, values_only=True))
    assert rows[0][1] == 'Свой'
    assert rows[0][2] is None