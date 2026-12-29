import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy import event, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from models import (
    ModuleSettings,
    Organization,
    Permission,
    Role,
    Todo,
    User,
    UserRole,
    db,
)
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.recurring_tasks.models import RecurringTaskOccurrence as Occurrence
from templates.recurring_tasks.models import RecurringTaskTemplate as Template
from templates.recurring_tasks.routes import recurring_tasks_bp
from templates.recurring_tasks.service import (
    MANAGE,
    READ,
    active_escalations,
    advance_date,
    run_once,
    utcnow,
)
from templates.todo.todo import bluprint_todo_routes


@pytest.fixture()
def recurring_app(tmp_path):
    app = Flask('recurring-test', root_path=str(Path(__file__).resolve().parents[1]))
    pg_url = os.getenv('RECURRING_TEST_DATABASE_URL')
    if pg_url:
        url=make_url(pg_url)
        if (os.getenv('ALLOW_RECURRING_TEST_DB') != '1' or url.get_backend_name() != 'postgresql'
                or url.host not in {'localhost','127.0.0.1','::1'} or url.database != 'recurring_test'):
            pytest.fail('Для PostgreSQL тестов нужна выделенная локальная БД recurring_test и ALLOW_RECURRING_TEST_DB=1.')
    app.config.update(TESTING=True, SECRET_KEY='test',
                      SQLALCHEMY_DATABASE_URI=pg_url or f'sqlite:///{tmp_path / "recurring.sqlite"}',
                      PUBLIC_ORIGIN='http://localhost')
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.before_request(enforce_browser_security)
    app.register_blueprint(recurring_tasks_bp)
    app.register_blueprint(bluprint_todo_routes)
    db.init_app(app)

    with app.app_context():
        if db.engine.dialect.name == 'sqlite':
            @event.listens_for(db.engine, 'connect')
            def foreign_keys(connection, _):
                connection.execute('PRAGMA foreign_keys=ON')
        db.drop_all()
        db.create_all()
        db.session.add_all([
            Organization(id=1, name='Отдел А'), Organization(id=2, name='Филиал Б'),
            Organization(id=3, name='Дочерний отдел', parent_id=1),
        ])
        db.session.flush()
        db.session.add_all([
            User(id=1, username='manager', password_hash='unused', organization_id=1, is_active=True),
            User(id=2, username='responsible', password_hash='unused', organization_id=1, is_active=True),
            User(id=3, username='outside', password_hash='unused', organization_id=2, is_active=True),
            User(id=4, username='inactive', password_hash='unused', organization_id=1, is_active=False),
            User(id=5, username='reader', password_hash='unused', organization_id=1, is_active=True),
            User(id=6, username='without_task_access', password_hash='unused', organization_id=1, is_active=True),
            User(id=7, username='child_responsible', password_hash='unused', organization_id=3, is_active=True),
            User(id=8, username='child_manager', password_hash='unused', organization_id=1, is_active=True),
        ])
        all_rights = {name: Permission(name=name) for name in (READ, MANAGE, 'todo_read', 'todo_manage', 'organizations_manage_children')}
        db.session.add_all(all_rights.values())
        groups = {
            'manager': [READ, MANAGE, 'todo_read', 'todo_manage'],
            'worker': ['todo_read'],
            'reader': [READ],
            'child_manager': [READ, MANAGE, 'todo_read', 'organizations_manage_children'],
        }
        roles = {name: Role(name=name, permissions=[all_rights[right] for right in rights]) for name, rights in groups.items()}
        db.session.add_all(roles.values())
        db.session.flush()
        for uid, name in [(1,'manager'),(2,'worker'),(3,'worker'),(4,'worker'),(5,'reader'),(7,'worker'),(8,'child_manager')]:
            db.session.add(UserRole(user_id=uid, role_id=roles[name].id))
        db.session.commit()

    def login(user_id):
        client = app.test_client()
        client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        with app.app_context():
            user = db.session.get(User,user_id)
            with client.session_transaction() as state:
                state.update(user_id=user_id, credential_stamp=credential_stamp(user), browser_csrf_token='example-token')
                from auth_fixture import fixture_login
                fixture_login(client,state)
        return client

    yield app, login
    with app.app_context():
        db.session.remove()
        db.drop_all()


def form(**kwargs):
    return {'title': 'Проверить резервное копирование', 'description': 'Проверить журнал выполнения',
                'kind': 'backup', 'cadence': 'daily', 'priority': 'высокий', 'organization_id': 1, 'assignee_id': 2,
                'due_days': 1, 'next_run': utcnow().date().isoformat(), 'enabled': '1', 'escalation_enabled': '1',
                'csrf_token': 'example-token'} | kwargs


def template(**kwargs):
    data={'title': 'Проверка UPS', 'description': 'Уровень заряда', 'organization_id': 1, 'kind': 'maintenance',
              'cadence': 'daily', 'anchor_day': 1, 'next_run': date(2026,1,1), 'due_days': 1, 'creator_id': 1, 'assignee_id': 2}
    return Template(**(data | kwargs))


def test_calendar_math_month_end_and_leap_year():
    assert advance_date(date(2024,1,31),'monthly',31)==date(2024,2,29)
    assert advance_date(date(2024,2,29),'monthly',31)==date(2024,3,31)
    assert advance_date(date(2025,2,28),'monthly',31)==date(2025,3,31)
    assert advance_date(date(2026,12,31),'daily',1)==date(2027,1,1)
    assert advance_date(date(2026,12,31),'weekly',1)==date(2027,1,7)


def test_scoped_form_permission_csrf_and_assignee_validation(recurring_app):
    app, login=recurring_app
    manager,reader,worker=login(1),login(5),login(2)
    assert reader.get('/recurring-tasks/').status_code==200
    assert reader.get('/recurring-tasks/new').status_code==403
    assert reader.post('/recurring-tasks/new',data=form()).status_code==403
    assert worker.get('/recurring-tasks/').status_code==403
    assert manager.post('/recurring-tasks/new',data=form(csrf_token='invalid')).status_code==403
    assert manager.post('/recurring-tasks/new',data=form(organization_id=2,assignee_id=3)).status_code==403
    for assignee in (3,4,6,999):
        assert manager.post('/recurring-tasks/new',data=form(assignee_id=assignee)).status_code==400
    assert manager.post('/recurring-tasks/new',data=form(due_days=366)).status_code==400
    assert manager.post('/recurring-tasks/new',data=form(cadence='arbitrary')).status_code==400
    response=manager.post('/recurring-tasks/new',data=form())
    assert response.status_code==302
    assert manager.get(response.location).status_code==200
    with app.app_context():
        row=Template.query.one()
        assert row.organization_id==1 and row.assignee_id==2 and row.creator_id==1
        assert Todo.query.count()==0  # creating a schedule is not an implicit worker run


def test_cross_org_reads_writes_and_child_scope(recurring_app):
    app,login=recurring_app
    manager,child_manager=login(1),login(8)
    with app.app_context():
        foreign=template(title='Чужой шаблон',organization_id=2,assignee_id=3)
        db.session.add(foreign);db.session.commit();foreign_id=foreign.id
    assert 'Чужой шаблон' not in manager.get('/recurring-tasks/').text
    for endpoint in ('', '/edit'):
        assert manager.get(f'/recurring-tasks/{foreign_id}{endpoint}').status_code==404
    assert manager.post(f'/recurring-tasks/{foreign_id}/enabled',data=form(version=1,enabled=0)).status_code==404
    # Child organization is available only through the user's explicit management permission and selection.
    with child_manager.session_transaction() as state:
        state['current_org_id']=3
    assert child_manager.post('/recurring-tasks/new',data=form(organization_id=3,assignee_id=7)).status_code==302
    with manager.session_transaction() as state:
        state['current_org_id']=3
    assert manager.get('/recurring-tasks/').status_code==403


def test_materializes_todo_and_assignee_once_and_preserves_old_tasks(recurring_app):
    app,_=recurring_app
    with app.app_context():
        old=Todo(title='Старая ручная задача', organization_id=1, due_date=date(2026,1,2))
        t=template(next_run=date(2026,1,1))
        db.session.add_all([old,t]);db.session.commit()
        now=datetime(2026,1,3,12,tzinfo=UTC)
        result=run_once(now=now,max_occurrences=2)
        assert result.created==2 and result.escalated==1
        assert t.next_run==date(2026,1,3)
        assert old.title=='Старая ручная задача' and old.created_by_id is None
        result=run_once(now=now)
        assert result.created==1
        assert t.next_run==date(2026,1,4)
        assert run_once(now=now).created==0
        occurrences=Occurrence.query.order_by(Occurrence.scheduled_on).all()
        assert len(occurrences)==3
        assert [o.scheduled_on for o in occurrences]==[date(2026,1,d) for d in (1,2,3)]
        for o in occurrences:
            assert o.todo.start_date==o.scheduled_on
            assert o.todo.due_date==o.scheduled_on+timedelta(days=1)
            assert o.todo.organization_id==1 and o.todo.created_by_id==1 and o.assignee_id==2
        # Removing the actual task leaves evidence and never recreates it even if next_run is reset.
        db.session.delete(occurrences[0].todo);db.session.commit()
        assert db.session.get(Occurrence,occurrences[0].id).todo_id is None
        t.next_run=date(2026,1,1);db.session.commit()
        result=run_once(now=now)
        assert result.created==0 and result.skipped_existing==3


def test_bounded_catchup_and_unique_occurrence_constraint(recurring_app):
    app,_=recurring_app
    with app.app_context():
        row=template(next_run=date(2026,1,1))
        db.session.add(row);db.session.commit()
        now=datetime(2026,6,30,1)
        result=run_once(now=now,max_occurrences=100)
        assert result.created==10 and row.next_run==date(2026,1,11)
        result=run_once(now=now,max_occurrences=3)
        assert result.created==3 and row.next_run==date(2026,1,14)
        duplicate=Occurrence(template_id=row.id, organization_id=1, scheduled_on=date(2026,1,1))
        db.session.add(duplicate)
        with pytest.raises(IntegrityError):db.session.commit()
        db.session.rollback()
        # Verify exact SQL compilation for PostgreSQL, including row locking.
        stmt=select(Template).where(Template.enabled.is_(True)).with_for_update(skip_locked=True)
        assert 'FOR UPDATE SKIP LOCKED' in str(stmt.compile(dialect=postgresql.dialect()))


def test_once_escalation_complete_reopen_disable_and_module_gate(recurring_app):
    app,_=recurring_app
    with app.app_context():
        row=template(next_run=date(2026,1,1),due_days=0)
        db.session.add(row);db.session.commit()
        now=datetime(2026,1,1,12)
        assert run_once(now=now).created==1
        occurrence=Occurrence.query.one()
        assert not occurrence.escalated_at  # due date is inclusive
        row.enabled=False;db.session.commit()
        now=datetime(2026,1,2,1)
        result=run_once(now=now)
        assert result.created==0 and result.escalated==1
        assert active_escalations([1],now.date()).count()==1
        assert active_escalations([2],now.date()).count()==0
        mark=occurrence.escalated_at
        assert run_once(now=now+timedelta(hours=1)).escalated==0
        occurrence.todo.is_completed=True;occurrence.todo.status='выполнена';db.session.commit()
        assert active_escalations([1],now.date()).count()==0
        occurrence.todo.is_completed=False;occurrence.todo.status='в работе';db.session.commit()
        assert run_once(now=now+timedelta(days=1)).escalated==0
        assert occurrence.escalated_at==mark
        row.enabled=True
        db.session.add(ModuleSettings(module_key='recurring_tasks',display_name='Плановые работы',is_enabled=False))
        db.session.commit()
        assert run_once(now=now).disabled


def test_assignee_or_author_revocation_blocks_then_resumes(recurring_app):
    app,_=recurring_app
    with app.app_context():
        t=template()
        db.session.add(t);db.session.commit()
        db.session.get(User,2).organization_id=2;db.session.commit()
        now=datetime(2026,1,1,12)
        result=run_once(now=now)
        assert result.created==0 and result.blocked==1 and t.blocked_reason=='assignee_unavailable'
        assert t.next_run==date(2026,1,1)
        db.session.get(User,2).organization_id=1;db.session.commit()
        assert run_once(now=now+timedelta(minutes=1)).created==0
        db.session.get(User,1).is_active=False;db.session.commit()
        assert run_once(now=now+timedelta(minutes=16)).blocked==1
        assert t.blocked_reason=='creator_unavailable'
        db.session.get(User,1).is_active=True;db.session.commit()
        assert run_once(now=now+timedelta(minutes=32)).created==1


def test_edit_stale_and_enable_disable_routes(recurring_app):
    app,login=recurring_app
    client=login(1)
    response=client.post('/recurring-tasks/new',data=form())
    rid=int(response.location.rsplit('/',1)[1])
    assert client.get(f'/recurring-tasks/{rid}/edit').status_code==200
    assert client.post(f'/recurring-tasks/{rid}/enabled',data=form(version=1,enabled='0')).status_code==302
    assert client.post(f'/recurring-tasks/{rid}/edit',data=form(version=1)).status_code==409
    with app.app_context():
        row=db.session.get(Template,rid);assert not row.enabled
        assert run_once().created==0
    assert client.post(f'/recurring-tasks/{rid}/enabled',data=form(version=2,enabled='1')).status_code==302
    with app.app_context():
        assert run_once().created==1


def test_moved_todo_does_not_expose_foreign_data_or_escalate(recurring_app):
    app,login=recurring_app
    client=login(1)
    with app.app_context():
        row=template(next_run=date(2026,1,1),due_days=0)
        db.session.add(row);db.session.commit()
        rid=row.id
        assert run_once(now=datetime(2026,1,1,12)).created==1
        todo=Occurrence.query.one().todo
        todo.organization_id=2;todo.title='Новая секретная тема другого филиала';db.session.commit()
        assert run_once(now=datetime(2026,1,2,12)).escalated==0
    html=client.get(f'/recurring-tasks/{rid}').text
    assert 'Новая секретная тема другого филиала' not in html
    assert 'Удалена или недоступна' in html

def test_postgres_concurrent_workers_and_additive_migration(recurring_app):
    app,_=recurring_app
    with app.app_context():
        if db.engine.dialect.name != 'postgresql':
            pytest.skip('Требуется отдельная локальная PostgreSQL recurring_test.')
        old=Todo(title='Старая ручная запись',organization_id=1)
        db.session.add(old);db.session.commit()
        old_id=old.id
        db.session.commit()  # release read locks before exercising DDL on another connection
        # Apply the real additive SQL twice against legacy tables.
        Occurrence.__table__.drop(db.engine)
        Template.__table__.drop(db.engine)
        migration=Path(__file__).resolve().parents[1]/'migrations'/'20261229_z_recurring_tasks.sql'
        for _ in range(2):
            db.session.execute(text(migration.read_text()));db.session.commit()
        assert db.session.get(Todo,old_id).title=='Старая ручная запись'
        row=template(next_run=date(2026,1,1))
        db.session.add(row);db.session.commit()
        rid=row.id
    barrier=Barrier(2)
    def worker():
        with app.app_context():
            barrier.wait(timeout=5)
            return run_once(now=datetime(2026,1,1,12))
    with ThreadPoolExecutor(2) as pool:
        a=pool.submit(worker);b=pool.submit(worker)
        assert a.result(timeout=10).created+b.result(timeout=10).created==1
    with app.app_context():
        assert Occurrence.query.filter_by(template_id=rid).count()==1
        assert Todo.query.count()==2
        assert db.session.get(Template,rid).next_run==date(2026,1,2)


def test_postgres_cli_dryrun_apply_isolated_and_repeated(recurring_app):
    app,_=recurring_app
    with app.app_context():
        if db.engine.dialect.name != 'postgresql':
            pytest.skip('Требуется отдельная локальная PostgreSQL recurring_test.')
        t=template(next_run=utcnow().date())
        db.session.add(t);db.session.commit()
        url=make_url(app.config['SQLALCHEMY_DATABASE_URI'])
        env=os.environ.copy()
        env.update(POSTGRES_HOST=url.host,POSTGRES_PORT=str(url.port or 5432),
                   POSTGRES_DB=url.database,POSTGRES_USER=url.username,POSTGRES_PASSWORD=url.password or '')
    def run(*args):
        return subprocess.run([sys.executable,'-m','templates.recurring_tasks.worker',*args],
                              cwd=Path(__file__).resolve().parents[1],env=env,capture_output=True,
                              text=True,timeout=20,check=True)
    assert 'без изменений' in run().stdout
    with app.app_context():
        assert Todo.query.count()==0
    assert 'Создано: 1' in run('--apply').stdout
    assert 'Создано: 0' in run('--apply').stdout
    with app.app_context():
        assert Todo.query.count()==1 and Occurrence.query.count()==1

def test_assigned_operator_can_complete_own_task_but_not_others(recurring_app):
    app, login = recurring_app
    with app.app_context():
        role = Role.query.filter_by(name='worker').one()
        right = Permission(name='todo_assigned_work')
        db.session.add(right)
        role.permissions = [right]  # remove general read access
        db.session.add(template(next_run=utcnow().date()))
        db.session.add(Todo(title='Unrelated task', organization_id=1))
        db.session.commit()
        assert run_once().created == 1
        own = Occurrence.query.one().todo_id
        stranger = Todo.query.filter_by(title='Unrelated task').one().id
    worker = login(2)
    assert 'Проверка UPS' in worker.get('/todo').text
    assert 'Unrelated task' not in worker.get('/todo').text
    assert worker.get(f'/todo/{own}').status_code == 200
    assert worker.get(f'/todo/{stranger}').status_code == 404
    assert worker.post(f'/complete_todo/{stranger}').status_code == 404
    assert worker.post(f'/edit_todo/{own}', data={'title': 'changed'}).status_code == 403
    assert worker.post(f'/delete_todo/{own}').status_code == 403
    assert worker.post(f'/todo/{own}', data={'body': 'Проверено'}).status_code == 302
    assert worker.post(f'/complete_todo/{own}').status_code == 302
    with app.app_context():
        assert db.session.get(Todo, own).is_completed
        assert not db.session.get(Todo, stranger).is_completed
    assert worker.post(f'/reopen_todo/{own}').status_code == 302
