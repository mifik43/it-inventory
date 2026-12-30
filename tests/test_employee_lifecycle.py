# ruff: noqa: F811 - pytest imports the existing app fixture by name
from datetime import timedelta

import pytest

from models import (
    AuditEvent,
    Device,
    LoginSession,
    ModuleSettings,
    Permission,
    Role,
    StockMovement,
    User,
    UserRole,
    db,
)
from templates.auth.users import bluprint_user_routes
from templates.chat import chat_models  # noqa: F401 - register revocation tables before fixture create_all
from templates.employee_lifecycle.models import EmployeeLifecycle as Case
from templates.employee_lifecycle.models import EmployeeLifecycleEvent as Event
from templates.employee_lifecycle.models import EmployeeLifecycleStep as Step
from templates.employee_lifecycle.models import utcnow
from templates.employee_lifecycle.routes import employee_lifecycle_bp
from templates.warehouse.routes import warehouse_bp
from tests.test_sites import app, login  # noqa: F401


@pytest.fixture
def admin(app):
    app.register_blueprint(employee_lifecycle_bp)
    app.register_blueprint(bluprint_user_routes)
    app.register_blueprint(warehouse_bp)
    with app.app_context():
        db.session.add_all([User(id=5, username='owner', password_hash='unused', organization_id=1),
                            User(id=6, username='employeeB', password_hash='private-hash', organization_id=2),
                            User(id=7, username='lifecycle_manager', password_hash='unused', organization_id=1)])
        db.session.flush()
        reader = Role.query.filter_by(name='Reader').one()
        permission = Permission.query.filter_by(name='employee_lifecycle_read').one()
        if permission not in reader.permissions:
            reader.permissions.append(permission)
        role = Role(name='LifecycleManager', description='test')
        role.permissions = Permission.query.filter(Permission.name.in_([
            'users_read', 'users_manage', 'employee_lifecycle_read', 'employee_lifecycle_manage',
        ])).all()
        db.session.add(role)
        db.session.flush()
        db.session.add(UserRole(user_id=7, role_id=role.id))
        db.session.commit()
    client = login(app)
    assert client.get('/employee-lifecycle/').status_code == 200
    return client


def csrf(client):
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def post(client, path, **data):
    return client.post(path, data=dict(csrf_token=csrf(client), **data))


def create(client, kind='admission', **overrides):
    data = {'kind': kind, 'organization_id': 1, 'employee_id': 3, 'assignee_id': 5, 'confirm': 1}
    data.update(overrides)
    return post(client, '/employee-lifecycle/new', **data)


def confirm(client, path, version, step, **data):
    return post(client, path, action='confirm', version=version, step=step, confirm=1, **data)


def edit_user(client, active=False, org=1, user=3):
    return post(client, f'/users/admin/edit/{user}', username='reader', last_name='Reader',
                first_name='Employee', organization_id=org, **({'is_active': 'on'} if active else {}))


def test_admission_order_audit_and_no_side_effects(app, admin):
    assert admin.get('/employee-lifecycle/new').status_code == 200
    assert admin.post('/employee-lifecycle/new', data={}).status_code == 403
    assert create(admin, confirm=0).status_code == 400
    assert create(admin, employee_id=6).status_code == 404
    assert create(admin, assignee_id=6).status_code == 404
    assert create(admin, employee_id=1).status_code == 403
    path = create(admin).location
    assert path and admin.get(path).status_code == 200
    assert create(admin).status_code == 409
    assert confirm(admin, path, 1, 'active_account').status_code == 409
    assert confirm(admin, path, 1, 'assets_issued').status_code == 400
    assert confirm(admin, path, 1, 'assets_issued', evidence_no=81, evidence_kind='warehouse').status_code == 409
    assert confirm(admin, path, 1, 'assets_issued', evidence_no=81, evidence_kind='act').status_code == 302
    assert confirm(admin, path, 1, 'assets_issued', evidence_no=81).status_code == 409
    assert post(admin, path, action='complete', version=2, confirm=1).status_code == 409
    assert confirm(admin, path, 2, 'access_review', evidence_no=82).status_code == 302
    assert confirm(admin, path, 3, 'active_account').status_code == 302
    assert post(admin, path, action='complete', version=4, confirm=1).status_code == 302
    assert post(admin, path, action='cancel', version=5, confirm=1).status_code == 409
    assert 'Завершён' in admin.get(path).text
    with app.app_context():
        row = Case.query.one()
        assert row.state == 'completed' and row.version == 5
        assert Event.query.count() == 5 and Step.query.count() == 3
        assert AuditEvent.query.filter_by(resource='employee_lifecycle').count() == 5
        assert User.query.get(3).password_hash == 'unused' and User.query.get(3).is_active
        assert UserRole.query.filter_by(user_id=3).count() == 1
        assert all(e.actor_id == 1 for e in row.events)


def test_scopes_and_role_confirmation(app, admin):
    path = create(admin).location
    assert app.test_client().get(path).status_code == 401
    foreign = login(app, org=2)
    assert foreign.get("/employee-lifecycle/").status_code == 200
    assert foreign.get(path).status_code == 404
    assert foreign.post(path, data={'csrf_token': csrf(foreign), 'action': 'cancel', 'version': 1, 'confirm': 1}).status_code == 404
    reader = login(app, 3)
    assert reader.get(path).status_code == 200
    assert post(reader, path, action='cancel', version=1, confirm=1).status_code == 403
    manager = login(app, 7)
    assert manager.get(path).status_code == 200
    assert confirm(manager, path, 1, 'assets_issued', evidence_no=1).status_code == 403
    # Delegation: manager cannot manage a Reader with rights outside their own role.
    assert create(manager).status_code == 403
    assert 'private-hash' not in admin.get(path).text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='employee_lifecycle', display_name='Lifecycle', is_enabled=False))
        db.session.commit()
    assert admin.get(path).status_code == 404


def test_offboarding_verifies_protected_operations(app, admin):
    path = create(admin, kind='offboarding').location
    with app.app_context():
        device = db.session.get(Device, 1)
        device.assigned_to = 'reader'
        db.session.add(StockMovement(organization_id=1, device_id=1, action='issue', actor_id=1,
                                     actor_name='user1', employee_id=3, employee_name='reader', after='issued'))
        db.session.add(LoginSession(user_id=3, token_hash='x'*64, expires_at=utcnow()+timedelta(days=1)))
        db.session.commit()
        ver = StockMovement.query.one().id
    assert confirm(admin, path, 1, 'source_assets', evidence_no=51).status_code == 409
    assert 'href="/warehouse/devices/1"' in admin.get(path).text
    assert post(admin, '/warehouse/devices/1', action='return', version=ver).status_code == 302
    assert 'href="/warehouse/devices/1"' not in admin.get(path).text
    assert confirm(admin, path, 1, 'source_assets', evidence_no=51).status_code == 302
    assert confirm(admin, path, 2, 'external_revoke', evidence_no=52).status_code == 302
    assert confirm(admin, path, 3, 'roles_clear').status_code == 409
    assert edit_user(admin).status_code == 302
    assert confirm(admin, path, 3, 'roles_clear').status_code == 302
    assert confirm(admin, path, 4, 'disabled_account').status_code == 302
    assert post(admin, path, action='complete', version=5, confirm=1).status_code == 302
    with app.app_context():
        target = db.session.get(User, 3)
        assert not target.is_active and target.password_hash == 'unused'
        assert LoginSession.query.filter_by(user_id=3).count() == 0


def test_legacy_source_blocker_handoff_and_manual_return(app, admin):
    path = create(admin, kind='offboarding').location
    with app.app_context():
        source = db.session.get(Device, 1)
        source.assigned_to = 'reader'
        source.status = 'В использовании'
        # Identical legacy label in a different organization is never evidence
        # of a source asset and must not be exposed in this case.
        db.session.get(Device, 2).assigned_to = 'reader'
        db.session.commit()
    assert confirm(admin, path, 1, 'source_assets', evidence_no=51).status_code == 409
    # The existing employee filter cannot find this untracked legacy item;
    # the lifecycle's exact verification scope must make it reachable.
    assert 'Router1' not in admin.get('/warehouse/?employee_id=3').text
    html = admin.get(path).text
    assert 'href="/warehouse/devices/1"' in html and 'Router1' in html
    assert 'Router2' not in html and '/warehouse/devices/2' not in html
    assert 'Оборудование для сверки' in html
    reader = login(app, 3)
    assert 'Router1' not in reader.get(path).text
    assert '/warehouse/devices/1' not in reader.get(path).text
    with app.app_context():
        # GET never registers/moves/clears an asset or confirms a step.
        assert StockMovement.query.count() == 0
        assert db.session.get(Device, 1).assigned_to == 'reader'
        assert Case.query.one().version == 1
    assert post(admin, '/warehouse/devices/1', action='register', version=0).status_code == 302
    assert confirm(admin, path, 1, 'source_assets', evidence_no=51).status_code == 409
    assert '/warehouse/devices/1' in admin.get(path).text
    with app.app_context():
        version = StockMovement.query.one().id
    assert post(admin, '/warehouse/devices/1', action='return', version=version).status_code == 302
    html = admin.get(path).text
    assert 'href="/warehouse/devices/1"' not in html and 'Router1' not in html
    assert 'По текущим данным исходной организации препятствий нет' in html
    assert confirm(admin, path, 1, 'source_assets', evidence_no=51).status_code == 302
    with app.app_context():
        assert db.session.get(Device, 2).assigned_to == 'reader'
        assert StockMovement.query.count() == 2


def test_transfer_source_blockers_after_employee_moves_are_not_destination_assets(app, admin):
    client = login(app, org='all')
    assert client.get('/employee-lifecycle/').status_code == 200
    path = create(client, kind='transfer', destination_org_id=2).location
    assert confirm(client, path, 1, 'source_assets', evidence_no=10).status_code == 302
    assert confirm(client, path, 2, 'external_revoke', evidence_no=11).status_code == 302
    assert edit_user(client, active=True).status_code == 302
    assert confirm(client, path, 3, 'roles_clear').status_code == 302
    assert edit_user(client, active=True, org=2).status_code == 302
    assert confirm(client, path, 4, 'moved_org').status_code == 302
    with app.app_context():
        # Original case name differs after the account edit. The historical
        # employee name must still be checked in the source organization.
        assert Case.query.one().employee_name == 'reader'
        assert db.session.get(User, 3).display_name != 'reader'
        db.session.get(Device, 1).assigned_to = 'reader'
        db.session.get(Device, 1).status = 'В использовании'
        db.session.get(Device, 2).assigned_to = 'reader'
        db.session.commit()
    html = client.get(path).text
    assert 'href="/warehouse/devices/1"' in html
    assert 'href="/warehouse/devices/2"' not in html and 'Router2' not in html
    # Transfer is viewable per selected organization, but its source
    # inspection requires both selected organizations and management rights.
    assert 'href="/warehouse/devices/1"' not in admin.get(path).text
    assert 'href="/warehouse/devices/1"' not in login(app, org=2).get(path).text
    assert confirm(client, path, 5, 'assets_issued', evidence_no=12, evidence_kind='act').status_code == 302
    assert confirm(client, path, 6, 'access_review', evidence_no=13).status_code == 302
    assert confirm(client, path, 7, 'active_account').status_code == 302
    assert post(client, path, action='complete', version=8, confirm=1).status_code == 409
    assert 'href="/warehouse/devices/1"' in client.get(path).text
    assert post(client, '/warehouse/devices/1', action='register', version=0).status_code == 302
    with app.app_context():
        version = StockMovement.query.filter_by(device_id=1).one().id
    assert post(client, '/warehouse/devices/1', action='return', version=version).status_code == 302
    assert post(client, path, action='complete', version=8, confirm=1).status_code == 302
    with app.app_context():
        assert db.session.get(Device, 2).assigned_to == 'reader'


def test_source_blockers_require_independent_warehouse_rights(app, admin):
    with app.app_context():
        db.session.get(Device, 1).assigned_to = 'owner'
        db.session.commit()
    manager = login(app, 7)
    assert manager.get('/employee-lifecycle/new').status_code == 200
    path = create(manager, kind='offboarding', employee_id=5, assignee_id=3).location
    html = manager.get(path).text
    assert 'Открыть защищённое редактирование пользователя' in html
    assert 'Router1' not in html and '/warehouse/devices/1' not in html
    # Admin can inspect the same case through the existing independent scope.
    assert 'href="/warehouse/devices/1"' in admin.get(path).text


def test_source_blockers_list_bounded_without_hiding_next_batch(app, admin):
    path = create(admin, kind='offboarding').location
    with app.app_context():
        db.session.add_all(Device(name=f'Fixture blocking device {i:02d}', organization_id=1,
                                  type='ПК', location='Office', assigned_to='reader')
                           for i in range(27))
        db.session.commit()
    html = admin.get(path).text
    assert 'Показаны первые 25 позиций' in html
    assert 'Fixture blocking device 24' in html and 'Fixture blocking device 25' not in html
    # A refresh after the two earliest records were manually reconciled
    # brings the remaining two into the same bounded view.
    with app.app_context():
        for i in range(2):
            Device.query.filter_by(name=f'Fixture blocking device {i:02d}').one().assigned_to = None
        db.session.commit()
    html = admin.get(path).text
    assert 'Fixture blocking device 26' in html
    assert 'Показаны первые 25 позиций' not in html


def test_transfer_both_org_and_actual_destination(app, admin):
    assert create(admin, kind='transfer', destination_org_id=2).status_code == 403
    client = login(app, org='all')
    assert client.get('/employee-lifecycle/').status_code == 200
    path = create(client, kind='transfer', destination_org_id=2).location
    assert admin.get(path).status_code == 200
    assert confirm(admin, path, 1, 'source_assets', evidence_no=10).status_code == 403
    assert login(app, 3, org=1).get(path).status_code == 404
    assert confirm(client, path, 1, 'source_assets', evidence_no=10).status_code == 302
    assert confirm(client, path, 2, 'external_revoke', evidence_no=11).status_code == 302
    assert edit_user(client, active=True).status_code == 302
    assert confirm(client, path, 3, 'roles_clear').status_code == 302
    assert confirm(client, path, 4, 'moved_org').status_code == 409
    assert edit_user(client, active=True, org=2).status_code == 302
    assert confirm(client, path, 4, 'moved_org').status_code == 302
    assert confirm(client, path, 5, 'assets_issued', evidence_no=12, evidence_kind='act').status_code == 302
    assert confirm(client, path, 6, 'access_review', evidence_no=13).status_code == 302
    assert confirm(client, path, 7, 'active_account').status_code == 302
    assert post(client, path, action='complete', version=8, confirm=1).status_code == 302
    with app.app_context():
        assert db.session.get(User, 3).organization_id == 2


def test_cancel_reassign_and_strict_form(app, admin):
    with app.app_context():
        db.session.add(User(id=8, username='new_owner', password_hash='unused', organization_id=1))
        db.session.commit()
    path = create(admin).location
    assert post(admin, path, action='reassign', version=1, assignee_id=8, confirm=1, password='secret').status_code == 400
    assert post(admin, path, action='reassign', version=1, assignee_id=6, confirm=1).status_code == 404
    assert post(admin, path, action='reassign', version=1, assignee_id=8, confirm=1).status_code == 302
    assert post(admin, path, action='cancel', version=1, confirm=1).status_code == 409
    assert post(admin, path, action='cancel', version=2, confirm=1).status_code == 302
    assert create(admin).status_code == 302
    assert 'new_owner' in admin.get(path).text


def test_warehouse_issuance_verified_and_rechecked_at_closure(app, admin):
    path = create(admin).location
    with app.app_context():
        device = db.session.get(Device, 1)
        device.status = 'На складе'
        received = StockMovement(organization_id=1, device_id=1, action='receive', actor_id=1, actor_name='user1', after='stored')
        db.session.add(received)
        db.session.commit()
        ver = received.id
    assert confirm(admin, path, 1, 'assets_issued', evidence_no=ver, evidence_kind='warehouse').status_code == 409
    assert post(admin, '/warehouse/devices/1', action='issue', version=ver, employee_id=3).status_code == 302
    with app.app_context():
        movement = StockMovement.query.filter_by(action='issue').one()
        issue = movement.id
    assert confirm(admin, path, 1, 'assets_issued', evidence_no=issue, evidence_kind='warehouse').status_code == 302
    assert confirm(admin, path, 2, 'access_review', evidence_no=123).status_code == 302
    assert confirm(admin, path, 3, 'active_account').status_code == 302
    assert post(admin, '/warehouse/devices/1', action='return', version=issue).status_code == 302
    assert post(admin, path, action='complete', version=4, confirm=1).status_code == 409


def test_recheck_offboarding_after_reactivation(app, admin):
    path = create(admin, kind='offboarding').location
    assert confirm(admin, path, 1, 'source_assets', evidence_no=1).status_code == 302
    assert confirm(admin, path, 2, 'external_revoke', evidence_no=2).status_code == 302
    assert edit_user(admin).status_code == 302
    assert confirm(admin, path, 3, 'roles_clear').status_code == 302
    assert confirm(admin, path, 4, 'disabled_account').status_code == 302
    assert edit_user(admin, active=True).status_code == 302
    assert post(admin, path, action='complete', version=5, confirm=1).status_code == 409
    assert edit_user(admin).status_code == 302
    assert post(admin, path, action='complete', version=5, confirm=1).status_code == 302
