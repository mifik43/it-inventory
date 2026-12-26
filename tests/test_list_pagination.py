"""Large lists are scoped before paging; counters reflect all filtered rows."""
from datetime import date, datetime, timedelta

from models import (
    GuestWifi,
    Organization,
    Provider,
    SoftwareCube,
    TimeRecord,
    TimeTrackingEmployee,
    Todo,
    db,
)
from tests.test_migrations import migration_database  # noqa: F401
from tests.test_providers_scope import provider_client, provider_scope_app  # noqa: F401
from tests.test_time_tracking_departments import hr_app  # noqa: F401
from tests.test_todo_search import todo_app  # noqa: F401


def test_provider_pages_and_filtered_statistics(provider_scope_app):  # noqa: F811
    app = provider_scope_app
    with app.app_context():
        db.session.add_all([Provider(name=f'Fixture provider {index:03d}', service_type='Интернет',
                                     object_location='Fixture', city='Тула', price=100, organization_id=1)
                            for index in range(60)])
        db.session.add(Provider(name='Foreign paged provider', service_type='Интернет', object_location='Fixture',
                                city='Тула', price=999999, organization_id=2))
        db.session.commit()
    client = provider_client(app, 1)
    first = client.get('/providers?city=Тула&per_page=25').text
    assert 'Найдено: 60' in first and '1–25 из 60' in first and '6 000.00' in first
    assert 'Fixture provider 059' in first and 'Fixture provider 000' not in first
    assert 'Foreign paged provider' not in first and '999999' not in first
    second = client.get('/providers?city=Тула&per_page=25&page=2').text
    assert '26–50 из 60' in second and 'Fixture provider 059' not in second
    final = client.get('/providers?city=Тула&per_page=25&page=99999').text
    assert '51–60 из 60' in final and 'Fixture provider 000' in final
    assert 'Foreign paged provider' not in client.get('/providers?org=2').text
    assert 'Провайдеры не найдены' in client.get('/providers?org=2').text


def test_todo_page_and_status_filter(todo_app):  # noqa: F811
    app, client = todo_app
    with app.app_context():
        db.session.add(Organization(id=2, name='Foreign tasks'))
        db.session.add_all([Todo(title=f'Synthetic paged task {i:03d}', organization_id=1,
                                 priority='высокий', status='в работе') for i in range(55)])
        db.session.add(Todo(title='Foreign paged task', organization_id=2, priority='высокий', status='в работе'))
        db.session.commit()
    first = client.get('/todo?priority=высокий&status=в+работе&per_page=25').text
    assert '1–25 из 55' in first and 'Synthetic paged task 054' in first and 'Synthetic paged task 000' not in first
    final = client.get('/todo?priority=высокий&status=в+работе&per_page=25&page=3').text
    assert '51–55 из 55' in final and 'Synthetic paged task 000' in final and 'Foreign paged task' not in final


def test_time_records_not_silently_truncated(hr_app):  # noqa: F811
    app, client, _ = hr_app
    with app.app_context():
        employee = TimeTrackingEmployee(full_name='Synthetic employee', organization_id=1)
        foreign = TimeTrackingEmployee(full_name='Foreign paged employee', organization_id=2)
        db.session.add_all([employee, foreign])
        db.session.flush()
        base = datetime(2026, 12, 1, 8)
        db.session.add_all([TimeRecord(employee_id=employee.id, organization_id=1, site_name='Fixture',
                                      work_date=date(2026, 12, 1), check_in_at=base + timedelta(seconds=i),
                                      check_out_at=base+timedelta(days=1, hours=2, seconds=i)) for i in range(501)])
        db.session.add(TimeRecord(employee_id=foreign.id, organization_id=2, work_date=date(2026, 12, 1)))
        db.session.commit()
    response = client.get('/time-tracking/records?per_page=25&page=21')
    assert response.status_code == 200 and '501–501 из 501' in response.text
    assert 'Synthetic employee' in response.text and '26ч 0м' in response.text
    assert 'Foreign paged employee' not in response.text


def test_organization_pages_preserve_scope_and_counts(provider_scope_app):  # noqa: F811
    app = provider_scope_app
    with app.app_context():
        db.session.add_all([Organization(name=f'Филиал {i:03d}', type='ООО', parent_id=1) for i in range(32)])
        db.session.add(Organization(name='Филиал чужой', type='ООО', parent_id=2))
        db.session.commit()
    client = provider_client(app, 1)
    first = client.get('/organizations?q=Филиал&type=ООО&per_page=25').text
    assert '1–25 из 32' in first and 'Филиал 000' in first and 'Филиал 031' not in first
    assert 'Филиал чужой' not in first
    second = client.get('/organizations?q=Филиал&type=ООО&per_page=25&page=2').text
    assert '26–32 из 32' in second and 'Филиал 031' in second and 'Филиал чужой' not in second


def test_query_indexes_present_after_postgresql_migration(migration_database):  # noqa: F811
    from sqlalchemy import text

    import templates.chat.chat_models  # noqa: F401 - register schema as in app.py
    from migrate_database import apply_sql_migrations
    app = migration_database
    with app.app_context():
        apply_sql_migrations(app)
        apply_sql_migrations(app)
        keys = set(db.session.scalars(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")))
        assert {'ix_providers_org_created_id', 'ix_providers_created_id', 'ix_todos_org_completed_due',
                'ix_tt_records_org_date_checkin_id', 'ix_tt_records_employee_date'} <= keys


def test_wifi_and_software_use_bounded_scope(provider_scope_app):  # noqa: F811
    app = provider_scope_app
    with app.app_context():
        db.session.add_all([GuestWifi(city='Тула', ssid=f'Paged WiFi {i:03d}', organization_id=1,
                                     status='Активен', price=10) for i in range(30)])
        db.session.add(GuestWifi(city='Тула', ssid='Foreign paged WiFi', organization_id=2))
        db.session.add_all([SoftwareCube(name=f'Paged software {i:03d}', city='Тула', organization_id=1,
                                        object_location='Fixture', software_type='Office', license_type='Team', price=20)
                            for i in range(30)])
        db.session.add(SoftwareCube(name='Foreign paged software', city='Тула', organization_id=2,
                                    object_location='Fixture', software_type='Office', license_type='Team'))
        db.session.commit()
    client = provider_client(app, 1)
    result = client.get('/guest_wifi?city=Тула&per_page=25&page=2')
    assert result.status_code == 200 and '26–30 из 30' in result.text
    assert 'Foreign paged WiFi' not in result.text and 'Paged WiFi 029' in result.text
    result = client.get('/cubes?city=Тула&per_page=25&page=2')
    assert result.status_code == 200 and 'Paged software 000' in result.text
    assert 'Foreign paged software' not in result.text and 'Paged software 029' not in result.text
