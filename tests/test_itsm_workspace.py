"""Operational workspace scope, permission isolation and bounded read-only queue."""
from datetime import date, timedelta
from uuid import uuid4

import pytest

from models import (
    DeviceMonitor,
    KKMIncident,
    ModuleSettings,
    Permission,
    ProviderOutage,
    Role,
    Ticket,
    Todo,
    UserRole,
    db,
)
from templates.changes.models import Change
from templates.itsm.common import utcnow
from templates.itsm.workspace import workspace_bp
from tests.test_helpdesk import app as helpdesk_app  # noqa: F401
from tests.test_helpdesk import login


@pytest.fixture
def app(helpdesk_app):  # noqa: F811
    app = helpdesk_app
    app.register_blueprint(workspace_bp)
    now = utcnow()
    with app.app_context():
        role = Role(name='workspace_operator', permissions=Permission.query.filter(
            Permission.name.in_(['todo_read', 'change_read', 'monitoring_read', 'providers_read'])).all())
        db.session.add(role)
        db.session.flush()
        db.session.add(UserRole(user_id=2, role_id=role.id))
        for oid in (1, 2):
            db.session.add(Ticket(organization_id=oid, title=f'Ticket-Org-{oid}', description='PRIVATE-DESCRIPTION',
                                  contact='PRIVATE-CONTACT', priority='critical', status='new',
                                  created_at=now-timedelta(hours=2), updated_at=now,
                                  response_due_at=now-timedelta(hours=1),
                                  resolution_due_at=now+timedelta(hours=1)))
            db.session.add(Todo(organization_id=oid, title=f'Todo-Org-{oid}', description='PRIVATE-TASK-BODY',
                                priority='высокий', status='новая', is_completed=False,
                                due_date=date.today()-timedelta(days=1)))
            db.session.add(Change(organization_id=oid, creator_id=2, status='review', revision=1,
                                  title=f'Change-Org-{oid}', risk='high', risk_reason='PRIVATE-CHANGE-REASON',
                                  impact='Private impact', plan='Private plan', rollback_plan='Private rollback',
                                  checklist=[], window_start=now+timedelta(days=1),
                                  window_end=now+timedelta(days=1, hours=2), created_at=now, updated_at=now))
            db.session.add(DeviceMonitor(device_id=oid, organization_id=oid, token_hash=f'PRIVATE-TOKEN-{oid}',
                                         timeout_minutes=5, state='down', last_signal=now-timedelta(hours=2)))
            db.session.add(ProviderOutage(provider_id=oid, organization_id=oid, provider_name=f'Provider-Org-{oid}',
                                          started_at=now-timedelta(hours=2), opened_by=2, request_key=str(uuid4())))
            db.session.add(KKMIncident(object_id=f'PRIVATE-ID-{oid}', object_name=f'PRIVATE-KKM-{oid}', site_id=oid,
                                       organization_id=oid, started_at=now-timedelta(minutes=20),
                                       confirmed_at=now-timedelta(minutes=10), stopped=False))
        db.session.commit()
    return app


def test_workspace_scope_and_permission_recheck(app):
    staff = login(app, 2)
    result = staff.get('/itsm/workspace/')
    assert result.status_code == 200 and 'no-store' in result.headers['Cache-Control']
    html = result.text
    for value in ('Ticket-Org-1', 'Todo-Org-1', 'Change-Org-1', 'PC1', 'Provider-Org-1', 'Нарушения SLA', 'Просрочено'):
        assert value in html
    assert all(value not in html for value in ('Ticket-Org-2', 'Todo-Org-2', 'Change-Org-2', 'Provider-Org-2', 'PC2', 'PRIVATE-', 'Инциденты ККМ'))
    assert html.index('Ticket-Org-1') < html.index('Change-Org-1')
    assert staff.post('/itsm/workspace/').status_code == 405
    assert login(app, 3).get('/itsm/workspace/').status_code == 403
    assert login(app, 8, 2).get('/itsm/workspace/').status_code == 403
    global_html = login(app, 7, 'all').get('/itsm/workspace/').text
    assert 'Ticket-Org-1' in global_html and 'Ticket-Org-2' in global_html
    assert 'Change-Org-1' in global_html and 'Change-Org-2' in global_html
    assert 'Инциденты ККМ' in global_html and 'PRIVATE-' not in global_html
    assert 'Инцидент №1' in global_html and 'Инцидент №2' in global_html
    selected_html = login(app, 7, 1).get('/itsm/workspace/').text
    assert 'Инцидент №1' in selected_html and 'Инцидент №2' not in selected_html
    with app.app_context():
        role = Role.query.filter_by(name='workspace_operator').one()
        role.permissions = []
        db.session.commit()
    html = staff.get('/itsm/workspace/').text
    assert 'Ticket-Org-1' in html and 'Todo-Org-1' not in html and 'Change-Org-1' not in html and 'PC1' not in html


def test_workspace_bounded_preview_and_disabled_module(app):
    with app.app_context():
        now = utcnow()
        for i in range(50):
            db.session.add(Ticket(organization_id=1, title=f'Bounded ticket {i:02}', description='DO-NOT-READ',
                                  priority='normal', status='new', created_at=now, updated_at=now,
                                  response_due_at=now+timedelta(hours=4)))
        db.session.commit()
    staff = login(app, 2)
    result = staff.get('/itsm/workspace/')
    assert result.status_code == 200
    assert result.text.count('Bounded ticket ') == 11
    assert 'DO-NOT-READ' not in result.text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='helpdesk', display_name='HelpDesk', is_enabled=False))
        db.session.commit()
    result = staff.get('/itsm/workspace/')
    assert result.status_code == 200 and 'Ticket-Org-1' not in result.text and 'Todo-Org-1' in result.text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='itsm', display_name='ITSM', is_enabled=False))
        db.session.commit()
    assert staff.get('/itsm/workspace/').status_code == 404
    with app.app_context():
        assert Ticket.query.count() == 52 and Todo.query.count() == 2 and Change.query.count() == 2


def test_problem_card_requires_both_scoped_rights_and_decorative_icon(app):
    from templates.itsm.problems import problems_bp

    app.register_blueprint(problems_bp)
    staff = login(app, 2)
    assert 'Управление проблемами' not in staff.get('/itsm/workspace/').text
    with app.app_context():
        role = Role.query.filter_by(name='workspace_operator').one()
        problem_read = Permission.query.filter_by(name='itsm_problem_read').one()
        role.permissions.append(problem_read)
        db.session.commit()
    body = staff.get('/itsm/workspace/').text
    assert 'Управление проблемами' in body and 'href="/itsm/problems/"' in body
    assert 'class="bi bi-bug" aria-hidden="true"' in body
    with app.app_context():
        role = Role.query.filter_by(name='workspace_operator').one()
        role.permissions = [p for p in role.permissions if p.name != 'itsm_problem_read']
        db.session.commit()
    assert 'Управление проблемами' not in staff.get('/itsm/workspace/').text
