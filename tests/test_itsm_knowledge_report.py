"""Isolated HTTP tests for ITSM proposals, approval, scope and measured reports."""
# ruff: noqa: F811
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from flask import g

from models import (
    SITE_LINKS,
    DeviceOutage,
    InternalExpense,
    ModuleSettings,
    Permission,
    Provider,
    ProviderOutage,
    Role,
    Site,
    Ticket,
    User,
    UserRole,
    db,
)
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.itsm.knowledge import itsm_knowledge_bp
from templates.itsm.models import HelpdeskSolution
from templates.itsm.report import itsm_report_bp, report_period
from templates.roles.permissions import Permissions as P
from tests.test_helpdesk import app as helpdesk_app  # noqa: F401
from tests.test_helpdesk import login

ROOT = '/itsm/knowledge/'
REPORT = '/itsm/report/'
RIGHTS = {
    2: ('itsm_knowledge_read', 'itsm_knowledge_manage', 'itsm_report_read'),
    3: ('itsm_knowledge_read',),
    4: ('itsm_knowledge_read', 'itsm_knowledge_manage', 'itsm_knowledge_approve', 'itsm_report_read'),
    5: ('itsm_report_read',),
    7: ('itsm_knowledge_read', 'itsm_knowledge_manage', 'itsm_knowledge_approve', 'itsm_report_read'),
    10: ('itsm_knowledge_read', 'itsm_knowledge_approve', 'itsm_report_read'),
}


@pytest.fixture
def app(helpdesk_app):
    app = helpdesk_app
    app.register_blueprint(itsm_knowledge_bp)
    app.register_blueprint(itsm_report_bp)
    new_permissions_registered = hasattr(P, 'itsm_knowledge_read')
    with app.app_context():
        grants = {
            'itsm-author-fixture': ['helpdesk_manage', 'sites_read', 'devices_read', 'monitoring_read',
                                    'expenses_view', 'providers_read'],
            'itsm-approver-fixture': ['helpdesk_manage'],
        }
        for name, rights in grants.items():
            db.session.add(Role(name=name, permissions=Permission.query.filter(Permission.name.in_(rights)).all()))
        db.session.flush()
        db.session.add(User(id=10, organization_id=1, username='approver', password_hash='unused', is_active=True))
        db.session.add(UserRole(user_id=10, role_id=Role.query.filter_by(name='itsm-approver-fixture').one().id))
        db.session.add(UserRole(user_id=2, role_id=Role.query.filter_by(name='itsm-author-fixture').one().id))
        if new_permissions_registered:
            for uid, rights in RIGHTS.items():
                role = Role(name=f'itsm-fixture-{uid}', permissions=Permission.query.filter(Permission.name.in_(rights)).all())
                db.session.add(role)
                db.session.flush()
                db.session.add(UserRole(user_id=uid, role_id=role.id))
        db.session.commit()

    if not new_permissions_registered:
        # Standalone patch testing before central Enum integration. Existing
        # authentication, role and scope logic is real; only the four new
        # permission names are injected. Integrated CI uses actual role rows.
        @app.before_request
        def add_draft_rights():
            user = get_current_user()
            if user:
                g._cached_permissions = list(get_current_user_permissions()) + list(RIGHTS.get(user.id, ()))
    return app


def ticket(org, *, status='closed', title='Printer paper jam', days=3, site=None, device=None, assignee=None):
    now = datetime.now(UTC).replace(tzinfo=None)
    created = now - timedelta(days=days)
    done = status in ('resolved', 'closed')
    row = Ticket(organization_id=org, requester_id=1, assignee_id=assignee, site_id=site, device_id=device,
                 title=title, description='NEVER-COPY-PRIVATE-CHAT', priority='high', status=status,
                 created_at=created, updated_at=created + timedelta(hours=4),
                 response_due_at=created + timedelta(hours=1),
                 resolution_due_at=created + timedelta(hours=8),
                 first_response_at=created + timedelta(minutes=20),
                 resolved_at=created + timedelta(hours=2) if done else None,
                 closed_at=created + timedelta(hours=4) if status == 'closed' else None,
                 resolution='NEVER-COPY-SECRET-RESOLUTION', spent_minutes=30)
    db.session.add(row)
    db.session.flush()
    return row.id


def csrf(client):
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def fields(client, **changes):
    return {'csrf_token': csrf(client), 'title': 'Printer paper jam',
            'keywords': 'printer paper rollers', 'solution': 'Switch off the printer and inspect the paper rollers.',
            'safe_confirmation': 'yes', **changes}


def test_knowledge_manually_written_reviewed_reopen_and_no_cross_org(app):
    with app.app_context():
        first = ticket(1)
        foreign = ticket(2)
        reopened = ticket(1, status='in_progress')
        db.session.commit()
    author = login(app, 2)
    reviewer = login(app, 10)
    other = login(app, 4, 2)
    applicant = login(app, 3)
    path = ROOT + f'from-ticket/{first}'
    form = author.get(path)
    assert form.status_code == 200 and 'NEVER-COPY' not in form.text
    assert author.get(ROOT + f'from-ticket/{foreign}').status_code == 404
    assert author.get(ROOT + f'from-ticket/{reopened}').status_code == 409
    assert applicant.get(ROOT).status_code == 403
    assert author.post(path, data=fields(author, csrf_token='invalid')).status_code == 403
    assert author.post(path, data=fields(author, solution='password: secret123')).status_code == 400
    assert author.post(path, data=fields(author, safe_confirmation='no')).status_code == 400
    result = author.post(path, data=fields(author))
    assert result.status_code == 303
    card = result.location
    assert author.get(card).status_code == 200
    assert other.get(card).status_code == 404
    assert reviewer.get(card).status_code == 200
    assert author.post(card + '/approve', data={'csrf_token': csrf(author), 'version': 1, 'confirmed': 'yes'}).status_code == 403
    assert reviewer.post(card + '/approve', data={'csrf_token': csrf(reviewer), 'version': 1, 'confirmed': 'yes'}).status_code == 303
    assert reviewer.post(card + '/approve', data={'csrf_token': csrf(reviewer), 'version': 1, 'confirmed': 'yes'}).status_code == 409
    from templates.itsm.knowledge import find_solutions
    with app.test_request_context('/'):
        from flask import session
        # Use the same authenticated session snapshot as author.
        with author.session_transaction() as saved:
            session.update(saved)
        g._cached_permissions = [P.helpdesk_manage, 'itsm_knowledge_read']
        assert len(find_solutions(1, 'A printer jam', exclude_ticket=reopened)) == 1
        assert not find_solutions(2, 'Printer')
        assert not find_solutions(1, 'unrelated')
    with app.app_context():
        row = db.session.get(Ticket, first)
        row.status = 'in_progress'
        row.closed_at = row.resolved_at = None
        db.session.commit()
    assert 'исключена из подсказок' in author.get(card).text
    assert 'Printer paper jam' not in author.get(ROOT + '?status=published').text
    with app.app_context():
        record = HelpdeskSolution.query.one()
        assert 'NEVER-COPY' not in record.title + record.solution


def test_report_scope_measured_repeat_and_financial_sources(app):
    now = datetime.now(UTC).replace(tzinfo=None)
    with app.app_context():
        ticket(1, title='Printer issue', site=1, device=1, assignee=2)
        ticket(1, title='printer ISSUE', site=1, device=1, assignee=2, days=2)
        ticket(2, title='FOREIGN-TOPIC', site=2, device=2, assignee=4)
        db.session.get(User, 4).full_name = 'FOREIGN EMPLOYEE PRIVATE NAME'
        ticket(1, title='Historical assignment', assignee=4)
        ticket(1, title='SAME-TITLE-BUT-NO-ANCHOR')
        ticket(1, title='SAME-TITLE-BUT-NO-ANCHOR')
        db.session.add(Site(id=3, organization_id=1, name='SpareSite'))
        db.session.add_all([
            Provider(id=1, organization_id=1, name='ISP local', service_type='internet', object_location='test', price=Decimal('1200.00')),
            Provider(id=2, organization_id=2, name='ISP FOREIGN', service_type='internet', object_location='test', price=Decimal('99999.00')),
            Provider(id=3, organization_id=1, name='ISP ambiguous', service_type='internet', object_location='test', price=Decimal('3210.00')),
        ])
        db.session.flush()
        db.session.execute(SITE_LINKS['providers'].insert(), [
            {'site_id': 1, 'resource_id': 1}, {'site_id': 2, 'resource_id': 2},
            {'site_id': 1, 'resource_id': 3}, {'site_id': 3, 'resource_id': 3},
        ])
        for oid in (1, 2):
            db.session.add(InternalExpense(organization_id=oid, month=now.date().replace(day=1), category='hardware',
                                          amount_kopecks=10000 if oid == 1 else 9999900,
                                          description='SECRET-EXPENSE-DESCRIPTION', created_by=2,
                                          request_key=str(uuid4())))
            db.session.add(ProviderOutage(provider_id=oid, organization_id=oid, provider_name='SECRET-ISP-NAME',
                                         started_at=now-timedelta(hours=2), ended_at=now-timedelta(hours=1),
                                         opened_by=2, cause='provider_confirmed' if oid == 1 else 'unknown',
                                         request_key=str(uuid4())))
        db.session.add(DeviceOutage(device_id=1, organization_id=1, started_at=now-timedelta(hours=2),
                                    ended_at=now-timedelta(hours=1), reason='timeout', stopped=False))
        db.session.commit()
    author = login(app, 2)
    response = author.get(REPORT)
    assert response.status_code == 200, response.text
    assert 'Org1' in response.text and 'Org2' not in response.text and 'FOREIGN' not in response.text
    assert 'Бывший или недоступный исполнитель' in response.text
    assert '1 200,00 ₽/мес.' in response.text and 'неоднозначно 1' in response.text
    assert '1 групп, 1 повторных заявок' in response.text
    assert 'Причина подтверждена провайдером' in response.text
    for private in ('SECRET-EXPENSE-DESCRIPTION', 'SECRET-ISP-NAME', 'NEVER-COPY', 'printer ISSUE', 'SAME-TITLE'):
        assert private not in response.text
    assert author.get(REPORT + '?start=2020-01-01&end=2020-06-01').status_code == 400
    assert login(app, 2, 2).get(REPORT).status_code == 403
    assert login(app, 3).get(REPORT).status_code == 403
    # Report right without HelpDesk or expense access never grants those sources.
    reader = login(app, 5).get(REPORT)
    assert reader.status_code == 200
    assert 'Нет доступа к служебным показателям HelpDesk' in reader.text
    assert 'Нет разрешённого источника общих расходов' in reader.text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='itsm', display_name='ITSM', is_enabled=False))
        db.session.commit()
    assert author.get(REPORT).status_code == 404
    assert author.get(ROOT).status_code == 404


def test_date_moscow_half_open_bounds(app):
    with app.test_request_context('/'):
        now = datetime(2026, 12, 29, 10, 0)
        start, end, begin, finish = report_period('2026-12-27', '2026-12-28', now)
        assert start.isoformat() == '2026-12-27' and end.isoformat() == '2026-12-28'
        assert begin == datetime(2026, 12, 26, 21, 0)
        assert finish == datetime(2026, 12, 28, 21, 0)


def test_verified_reuse_of_same_approved_revision(app):
    with app.app_context():
        source, target, foreign = ticket(1), ticket(1), ticket(2)
        db.session.commit()
    author, reviewer = login(app, 2), login(app, 10)
    assert author.get(ROOT + f'from-ticket/{source}').status_code == 200
    result = author.post(ROOT + f'from-ticket/{source}', data=fields(author))
    card = result.location
    assert reviewer.get(card).status_code == 200
    assert reviewer.post(card + '/approve', data={'csrf_token': csrf(reviewer), 'version': 1, 'confirmed': 'yes'}).status_code == 303
    link = {'csrf_token': csrf(author), 'version': 2, 'confirmed': 'yes'}
    assert author.post(card + f'/reuse/{foreign}', data=link).status_code == 404
    assert author.post(card + f'/reuse/{source}', data=link).status_code == 409
    assert author.post(card + f'/reuse/{target}', data=link).status_code == 303
    assert author.post(card + f'/reuse/{target}', data=link).status_code == 303
    assert 'этой редакции: 1' in author.get(card).text
    assert author.get(ROOT + f'from-ticket/{target}').status_code == 409
    with app.app_context():
        db.session.get(Ticket, target).closed_at += timedelta(minutes=10)
        db.session.commit()
    assert 'этой редакции: 0' in author.get(card).text
    assert author.post(card + f'/reuse/{target}', data=link).status_code == 303
    assert 'этой редакции: 1' in author.get(card).text

def test_author_with_approval_right_cannot_publish_own_solution(app):
    with app.app_context():
        tid = ticket(1)
        db.session.commit()
    combined = login(app, 7, 1)
    reviewer = login(app, 10)
    path = ROOT + f'from-ticket/{tid}'
    assert combined.get(path).status_code == 200
    card = combined.post(path, data=fields(combined)).location
    assert card
    assert 'Одобрить для внутреннего использования' not in combined.get(card).text
    assert combined.post(card + '/approve', data={'csrf_token': csrf(combined), 'version': 1, 'confirmed': 'yes'}).status_code == 403
    assert reviewer.get(card).status_code == 200
    assert reviewer.post(card + '/approve', data={'csrf_token': csrf(reviewer), 'version': 1, 'confirmed': 'yes'}).status_code == 303
