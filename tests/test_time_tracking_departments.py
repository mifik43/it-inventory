from pathlib import Path

import pytest
from flask import Flask, g, session
from jinja2 import ChoiceLoader, DictLoader

from datetime import date

from models import db, Organization, TimeTrackingDepartment, TimeTrackingEmployee, TimeRecord, User
from templates.roles.permissions import Permissions as P
from templates.time_tracking.time_tracking import bluprint_time_tracking


@pytest.fixture
def hr_app():
    app = Flask('hr-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(bluprint_time_tracking)
    db.init_app(app)
    permissions = [P.time_tracking_manage]

    @app.before_request
    def test_identity():
        g._cached_user = db.session.get(User, 1)
        g._cached_permissions = permissions

    @app.before_request
    def select_default_organization():
        if 'current_org_id' not in session:
            session['current_org_id'] = '1'

    with app.app_context():
        db.create_all()
        db.session.add_all([
            Organization(id=1, name='Организация 1'),
            Organization(id=2, name='Организация 2'),
            User(id=1, username='hr', password_hash='unused', is_active=True, organization_id=1),
        ])
        db.session.commit()
    yield app, app.test_client(), permissions
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_department_crud_and_employee_assignment(hr_app):
    app, client, _ = hr_app
    with app.app_context():
        org1 = db.session.get(Organization, 1)
        org2 = db.session.get(Organization, 2)
        dept = TimeTrackingDepartment(name='Бухгалтерия', organization=org1)
        other_dept = TimeTrackingDepartment(name='Продажи', organization=org2)
        db.session.add_all([dept, other_dept])
        db.session.commit()
        dept_id, other_id = dept.id, other_dept.id
        db.session.add_all([
            TimeTrackingEmployee(full_name='Анна Смирнова', position='Бухгалтер', phone='111',
                                 organization_id=1, department_id=dept_id),
            TimeTrackingEmployee(full_name='Борис Петров', position='Менеджер', phone='222',
                                 organization_id=2, department_id=other_id),
        ])
        db.session.commit()

    assert client.post('/time-tracking/departments/add', data={
        'organization_id': '1', 'name': 'Кадры',
    }).status_code == 302
    assert client.post(f'/time-tracking/departments/{dept_id}/edit', data={
        'name': 'Финансы',
    }).status_code == 302
    assert client.post('/time-tracking/employees/add', data={
        'full_name': 'Иван Иванов', 'organization_id': '1', 'department_id': str(other_id),
    }).status_code == 302
    assert client.post('/time-tracking/employees/add', data={
        'full_name': 'Иван Иванов', 'organization_id': '1', 'department_id': str(dept_id),
    }).status_code == 302

    with app.app_context():
        employee = TimeTrackingEmployee.query.filter_by(full_name='Иван Иванов').one()
        assert employee.department.name == 'Финансы'
        assert TimeTrackingDepartment.query.filter_by(name='Кадры').one()

    assert client.post(f'/time-tracking/departments/{dept_id}/delete').status_code == 302
    with app.app_context():
        assert TimeTrackingEmployee.query.filter_by(full_name='Иван Иванов').one().department_id is None
        assert db.session.get(TimeTrackingDepartment, dept_id) is None


def test_department_endpoints_require_time_tracking_manage(hr_app):
    app, client, permissions = hr_app
    permissions.clear()
    assert client.get('/time-tracking/employees').status_code == 403
    assert client.post('/time-tracking/departments/add', data={
        'organization_id': '1', 'name': 'Закрытое',
    }).status_code == 403


def test_employee_search_and_filters_are_combined_and_validated(hr_app):
    app, client, _ = hr_app
    with app.app_context():
        dept = TimeTrackingDepartment(name='Бухгалтерия', organization_id=1)
        other = TimeTrackingDepartment(name='Продажи', organization_id=2)
        db.session.add_all([dept, other])
        db.session.flush()
        db.session.add_all([
            TimeTrackingEmployee(full_name='Анна Смирнова', position='Бухгалтер', phone='111', organization_id=1, department_id=dept.id),
            TimeTrackingEmployee(full_name='Борис Петров', position='Менеджер', phone='222', organization_id=2, department_id=other.id),
        ])
        db.session.commit()
    assert 'Анна Смирнова' in client.get('/time-tracking/employees?q=111').text
    assert 'Борис Петров' not in client.get('/time-tracking/employees?q=111').text
    response = client.get('/time-tracking/employees?organization_id=1&department_id=1')
    assert 'Анна Смирнова' in response.text
    assert 'Борис Петров' not in response.text
    assert client.get('/time-tracking/employees?organization_id=1&department_id=2').status_code == 404
    assert client.get('/time-tracking/employees?organization_id=999').status_code == 404


def test_employee_crud_cannot_read_or_write_other_organization(hr_app):
    app, client, _ = hr_app
    with app.app_context():
        foreign_department = TimeTrackingDepartment(name='Продажи', organization_id=2)
        db.session.add(foreign_department)
        db.session.flush()
        foreign_employee = TimeTrackingEmployee(
            full_name='Скрытый сотрудник', organization_id=2, department_id=foreign_department.id,
        )
        db.session.add(foreign_employee)
        db.session.commit()
        employee_id, department_id = foreign_employee.id, foreign_department.id

    assert 'Скрытый сотрудник' not in client.get('/time-tracking/employees').text
    assert client.get('/time-tracking/employees?organization_id=2').status_code == 404
    assert client.post(f'/time-tracking/employees/{employee_id}/edit', data={
        'full_name': 'Изменено', 'organization_id': '1',
    }).status_code == 404
    assert client.post(f'/time-tracking/employees/{employee_id}/delete').status_code == 404
    assert client.post(f'/time-tracking/departments/{department_id}/delete').status_code == 404
    assert client.post('/time-tracking/departments/add', data={
        'organization_id': '2', 'name': 'Запрещено',
    }).status_code == 403
    with app.app_context():
        assert TimeTrackingDepartment.query.filter_by(name='Запрещено').count() == 0


def test_session_organization_narrows_hr_list_and_mutations(hr_app):
    app, client, _ = hr_app
    with app.app_context():
        db.session.add(TimeTrackingEmployee(full_name='Второй филиал', organization_id=2))
        db.session.commit()
    with client.session_transaction() as sess:
        sess['current_org_id'] = 'all'
    assert client.get('/time-tracking/employees').status_code == 403
    with client.session_transaction() as sess:
        sess['current_org_id'] = '1'
    assert 'Второй филиал' not in client.get('/time-tracking/employees').text
    assert client.post('/time-tracking/employees/add', data={
        'full_name': 'Чужой филиал', 'organization_id': '2',
    }).status_code == 403


def test_records_and_kiosk_actions_are_limited_to_visible_organization(hr_app):
    app, client, _ = hr_app
    with app.app_context():
        own = TimeTrackingEmployee(full_name='Своя сотрудница', organization_id=1)
        foreign = TimeTrackingEmployee(full_name='Чужая сотрудница', organization_id=2)
        db.session.add_all([own, foreign])
        db.session.flush()
        db.session.add_all([
            TimeRecord(employee_id=own.id, organization_id=1, work_date=date.today(), status='at_work'),
            TimeRecord(employee_id=foreign.id, organization_id=2, work_date=date.today(), status='at_work'),
        ])
        foreign_id = foreign.id
        db.session.commit()

    assert 'Своя сотрудница' in client.get('/time-tracking/').text
    assert 'Чужая сотрудница' not in client.get('/time-tracking/').text
    records = client.get('/time-tracking/records')
    assert 'Своя сотрудница' in records.text
    assert 'Чужая сотрудница' not in records.text
    assert client.post(f'/time-tracking/employee/{foreign_id}/check-in', data={
        'photo': 'data:image/png;base64,aGVsbG8=',
    }).status_code == 404


@pytest.mark.parametrize('data', [
    {'full_name': '   ', 'organization_id': '1'},
    {'full_name': 'А' * 201, 'organization_id': '1'},
    {'full_name': 'Тест', 'position': 'Б' * 101, 'organization_id': '1'},
    {'full_name': 'Тест', 'phone': '1' * 21, 'organization_id': '1'},
    {'full_name': 'Тест', 'site_name': 'П' * 201, 'organization_id': '1'},
    {'full_name': 'Тест', 'pin_code': '12a4', 'organization_id': '1'},
])
def test_invalid_employee_fields_are_rejected_without_creating_profile(hr_app, data):
    app, client, _ = hr_app
    assert client.post('/time-tracking/employees/add', data=data).status_code == 302
    with app.app_context():
        assert TimeTrackingEmployee.query.count() == 0


def test_invalid_employee_edit_does_not_modify_existing_profile(hr_app):
    app, client, _ = hr_app
    with app.app_context():
        employee = TimeTrackingEmployee(
            full_name='Исходное ФИО', position='Оператор', phone='123',
            site_name='Площадка', organization_id=1,
        )
        db.session.add(employee)
        db.session.commit()
        employee_id = employee.id

    response = client.post(f'/time-tracking/employees/{employee_id}/edit', data={
        'full_name': 'Новое ФИО', 'position': 'Д' * 101, 'organization_id': '1',
    })
    assert response.status_code == 302
    with app.app_context():
        employee = db.session.get(TimeTrackingEmployee, employee_id)
        assert employee.full_name == 'Исходное ФИО'
        assert employee.position == 'Оператор'
        assert employee.phone == '123'

def test_absence_history_and_month_are_scoped(hr_app):
    from models import TimeAbsence

    app, client, permissions = hr_app
    history = '/time-tracking/employees/1/absences'
    month = '/time-tracking/absences'
    assert client.get(history).status_code == 403
    permissions.append(P.roles_manage)
    with app.app_context():
        db.session.add_all([
            TimeTrackingEmployee(id=1, full_name='Иван Иванов', organization_id=1),
            TimeTrackingEmployee(id=2, full_name='Анна Смирнова', organization_id=2),
            TimeAbsence(id=1, employee_id=2, date_from=date(2026, 9, 1), date_to=date(2026, 9, 2),
                        absence_type='vacation', reason='Чужой отпуск'),
        ])
        db.session.commit()
    data = dict(employee_id=1, absence_type='business_trip', date_from='2026-08-31',
                date_to='2026-09-01', reason='Филиал')
    assert client.post(month + '/add', data=data).status_code == 302
    response = client.get(month + '?year=2026&month=9')
    assert history in response.text and 'Филиал' in response.text
    assert 'Анна Смирнова' not in response.text and 'Чужой отпуск' not in response.text
    assert history in client.get('/time-tracking/employees').text
    response = client.get(history)
    assert response.status_code == 200 and 'Командировка' in response.text and '31.08.2026' in response.text
    assert client.get('/time-tracking/employees/2/absences').status_code == 404
    assert client.post(month + '/add', data={**data, 'employee_id': 2}).status_code == 404
    assert client.post(month + '/1/delete').status_code == 404
    assert client.get(month + '?month=13').status_code == 400


def test_hr_can_link_new_account_only_within_selected_organization(hr_app):
    app, client, _ = hr_app
    with app.app_context():
        db.session.add_all([
            User(id=2, username='newlocal', password_hash='unused', is_active=True, organization_id=1),
            User(id=3, username='newforeign', password_hash='unused', is_active=True, organization_id=2),
        ])
        db.session.commit()
    assert client.post('/time-tracking/employees/add', data={
        'full_name': 'New local', 'organization_id': '1', 'user_id': '2'
    }).status_code == 302
    assert client.post('/time-tracking/employees/add', data={
        'full_name': 'New foreign', 'organization_id': '1', 'user_id': '3'
    }).status_code == 404
    with app.app_context():
        assert TimeTrackingEmployee.query.filter_by(user_id=2, organization_id=1).one()
        assert not TimeTrackingEmployee.query.filter_by(user_id=3).first()
