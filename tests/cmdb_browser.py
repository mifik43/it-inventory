"""Real browser CMDB workflow; disposable PostgreSQL only. No external traffic."""
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ['KKM_POLLER_ENABLED']='false'
os.environ['MONITOR_WATCHDOG']='false'

from config import config
from models import (
    Device,
    DeviceMonitor,
    IpSubnet,
    Organization,
    Permission,
    Provider,
    ProviderOutage,
    Role,
    Site,
    User,
    UserRole,
    db,
)
from templates.auth.policy import hash_password
from templates.availability.service import utcnow


class QuietHandler(WSGIRequestHandler):
    def log_request(self,*args,**kwargs):
        pass


def main():
    database=config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB')!='1' or database.database!=os.getenv('TEST_DATABASE_NAME','test_db')
            or database.host not in {'localhost','127.0.0.1','::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from templates.base.database_helper import init_db
    from templates.cmdb.models import CmdbDependency, CmdbItem
    from templates.kkm import kkm_config
    with tempfile.TemporaryDirectory(prefix='cmdb-browser-') as tmp:
        app.instance_path=tmp
        kkm_config.OBJECTS_FILE=Path(tmp)/'synthetic-objects.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org=Organization(name='CMDB office')
            foreign=Organization(name='Other office')
            db.session.add_all([org,foreign])
            db.session.flush()
            oid=org.id
            rights=['cmdb_read','cmdb_manage','devices_read','providers_read','ipam_read','sites_read','monitoring_read']
            manager=Role(name='CMDB manager',permissions=Permission.query.filter(Permission.name.in_(rights)).all())
            reader=Role(name='CMDB observer',permissions=Permission.query.filter(Permission.name=='cmdb_read').all())
            user=User(username='cmdb_manager',organization_id=oid,password_hash=hash_password('cmdb-browser-pass'),is_active=True)
            observer=User(username='cmdb_reader',organization_id=oid,password_hash=hash_password('cmdb-browser-pass'),is_active=True)
            db.session.add_all([manager,reader,user,observer])
            db.session.flush()
            db.session.add_all([UserRole(user_id=user.id,role_id=manager.id),UserRole(user_id=observer.id,role_id=reader.id),
                Provider(name='Internet line',service_type='WAN',object_location='Office',organization_id=oid,lk_password_encrypted='browser-provider-secret'),
                Device(name='Edge router',organization_id=oid,type='router',model='Router-A',location='Office',ip_address='192.0.2.3'),
                Device(name='Edge router',organization_id=oid,type='router',model='Router-B',location='Office',ip_address='192.0.2.4'),
                Device(name='Foreign device',organization_id=foreign.id,type='router',location='Other'),
                IpSubnet(name='Local network',organization_id=oid,cidr='192.0.2.0/24'),
                Site(name='POS site',organization_id=oid)])
            db.session.flush()
            router = Device.query.filter_by(name='Edge router', model='Router-A', organization_id=oid).one()
            line = Provider.query.filter_by(name='Internet line', organization_id=oid).one()
            db.session.add_all([
                DeviceMonitor(device_id=router.id, organization_id=oid, token_hash='synthetic-monitor-hash',
                              timeout_minutes=5, state='down', last_signal=utcnow()-timedelta(minutes=10)),
                ProviderOutage(provider_id=line.id, organization_id=oid, provider_name=line.name,
                               started_at=utcnow()-timedelta(minutes=5), opened_by=user.id,
                               request_key='00000000-0000-0000-0000-000000000001'),
            ])
            db.session.commit()
        server=make_server('127.0.0.1',0,app,threaded=True,request_handler=QuietHandler)
        origin=f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN']=origin
        thread=Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args={'headless':True,'args':['--no-sandbox','--disable-dev-shm-usage']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path']=os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser=pw.chromium.launch(**args)
                context=browser.new_context(viewport={'width':1280,'height':800},service_workers='block')
                context.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
                page=context.new_page()
                page.goto(origin+'/users/login')
                page.locator('[name=username]').fill('cmdb_manager')
                page.locator('[name=password]').fill('cmdb-browser-pass')
                page.get_by_role('button',name='Войти',exact=True).click()
                page.goto(origin+'/cmdb/')
                expect(page.get_by_role('heading',name='Карта зависимостей сервисов · CMDB')).to_be_visible()
                root=page.url
                items={}
                for label,name in [('Провайдер','Internet line'),('Устройство','Edge router'),('Подсеть IPAM','Local network'),('Объект','POS site')]:
                    page.goto(root)
                    page.get_by_role('link',name='+ '+label,exact=True).click()
                    expect(page.get_by_text('Foreign device',exact=True)).to_have_count(0)
                    assert 'browser-provider-secret' not in page.content() and '192.0.2.3' not in page.content()
                    if label == 'Устройство':
                        expect(page.get_by_text('Router-A',exact=False)).to_be_visible()
                        expect(page.get_by_text('Router-B',exact=False)).to_be_visible()
                        picker = page.locator('.cmdb-page form[method="get"]').filter(
                            has=page.get_by_role('searchbox', name='Поиск источника'))
                        expect(picker).to_have_count(1)
                        picker.get_by_role('searchbox', name='Поиск источника').fill('192.0.2.3')
                        picker.get_by_role('button', name='Найти', exact=True).click()
                        expect(page.get_by_text('Router-A',exact=False)).to_be_visible()
                        expect(page.get_by_text('Router-B',exact=False)).to_have_count(0)
                    row=page.locator('.cmdb-page .list-group-item').filter(has_text=name)
                    row.get_by_role('button',name='Добавить на карту').click()
                    expect(page.get_by_role('heading',name=name,exact=True)).to_be_visible()
                    items[name]=page.url
                page.goto(root)
                page.get_by_role('link',name='+ ИТ-сервис').click()
                page.get_by_label('Название ИТ-сервиса').fill('Payment service')
                page.get_by_role('button',name='Добавить сервис').click()
                items['Payment service']=page.url
                # Both directions are initially available. Changing direction must
                # explicitly clear the element, never silently choose another.
                picker=page.locator('#cmdb-connection-form')
                direction=picker.get_by_label('Направление')
                other=picker.get_by_label('Другой элемент карты')
                submit=picker.get_by_role('button',name='Добавить связь')
                expect(other).to_have_value('')
                expect(submit).to_be_disabled()
                other.select_option(value=items['Internet line'].rsplit('/',1)[1])
                expect(submit).to_be_enabled()
                direction.select_option('supplies')
                expect(other).to_have_value('')
                expect(submit).to_be_disabled()
                for upstream,dependent in [('Internet line','Edge router'),('Edge router','Local network'),('Local network','Payment service'),('Payment service','POS site')]:
                    page.goto(items[upstream])
                    page.get_by_label('Направление').select_option('supplies')
                    page.get_by_label('Другой элемент карты').select_option(value=items[dependent].rsplit('/',1)[1])
                    page.get_by_role('button',name='Добавить связь').click()
                # Existing source observations must also be present inside
                # direct supplier/dependent rows, without requiring navigation.
                for width in (1280, 390):
                    page.set_viewport_size({'width':width,'height':844})
                    page.goto(items['Edge router'])
                    diagram = page.get_by_role('region', name='Граф прямых зависимостей')
                    supplier = diagram.locator('.cmdb-link').filter(has_text='Internet line')
                    expect(supplier.get_by_text('Открытый простой канала', exact=True)).to_be_visible()
                    page.goto(items['Local network'])
                    upstream = diagram.locator('.cmdb-link').filter(has_text='Edge router')
                    expect(upstream.get_by_text('Агент: нет связи', exact=True)).to_be_visible()
                    assert diagram.evaluate('(e) => e.scrollWidth <= e.clientWidth+1')
                    page.goto(items['Internet line'])
                    dependent = diagram.locator('.cmdb-link').filter(has_text='Edge router')
                    expect(dependent.get_by_text('Агент: нет связи', exact=True)).to_be_visible()
                    assert 'synthetic-monitor-hash' not in page.content()
                    assert diagram.evaluate('(e) => e.scrollWidth <= e.clientWidth+1')
                page.goto(items['Internet line'])
                expect(page.get_by_role('heading',name='При отказе потенциально затронуто: 4')).to_be_visible()
                expect(page.get_by_role('heading',name='Уровень 4 · косвенная зависимость')).to_be_visible()
                page.set_viewport_size({'width':390,'height':844})
                diagram=page.locator('.cmdb-diagram')
                assert diagram.evaluate('(e) => e.scrollWidth <= e.clientWidth+1')
                assert page.locator('.cmdb-page').evaluate('(e) => e.scrollWidth <= e.clientWidth+1')
                # Router has one direct supplier and one direct dependent; no
                # valid upstream choices remain. Indirect downstream shortcuts
                # remain allowed, and the empty placeholder prevents accidental POST.
                page.goto(items['Edge router'])
                picker=page.locator('#cmdb-connection-form')
                direction=picker.get_by_label('Направление')
                other=picker.get_by_label('Другой элемент карты')
                submit=picker.get_by_role('button',name='Добавить связь')
                expect(direction).to_have_value('supplies')
                assert direction.locator('option[value="supplied_by"]').is_disabled()
                for unavailable in ['Internet line','Local network']:
                    assert other.locator(f'option[value="{items[unavailable].rsplit("/",1)[1]}"]').count()==0
                for valid in ['Payment service','POS site']:
                    assert other.locator(f'option[value="{items[valid].rsplit("/",1)[1]}"]').is_enabled()
                expect(other).to_have_value('')
                expect(submit).to_be_disabled()
                assert picker.evaluate('(e) => e.scrollWidth <= e.clientWidth+1')
                other.select_option(value=items['Payment service'].rsplit('/',1)[1])
                expect(submit).to_be_enabled()
                # Select a root-to-leaf relationship from an interior node
                # (both direction choices permitted) and verify filter changes.
                page.goto(items['Local network'])
                picker=page.locator('#cmdb-connection-form')
                direction=picker.get_by_label('Направление')
                other=picker.get_by_label('Другой элемент карты')
                up=other.locator(f'option[value="{items["Internet line"].rsplit("/",1)[1]}"]')
                down=other.locator(f'option[value="{items["POS site"].rsplit("/",1)[1]}"]')
                expect(up).to_be_enabled()
                expect(down).to_be_disabled()
                assert down.evaluate('(e) => e.hidden')
                other.select_option(value=items['Internet line'].rsplit('/',1)[1])
                direction.select_option('supplies')
                expect(up).to_be_disabled()
                assert up.evaluate('(e) => e.hidden')
                expect(down).to_be_enabled()
                expect(other).to_have_value('')
                expect(picker.get_by_role('button',name='Добавить связь')).to_be_disabled()
                with app.app_context():
                    assert CmdbItem.query.filter_by(organization_id=oid).count()==5
                    assert CmdbDependency.query.filter_by(organization_id=oid).count()==4
                context.close()
                reader=browser.new_context(viewport={'width':390,'height':844},service_workers='block')
                reader.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
                p=reader.new_page()
                p.goto(origin+'/users/login')
                p.locator('[name=username]').fill('cmdb_reader')
                p.locator('[name=password]').fill('cmdb-browser-pass')
                p.get_by_role('button',name='Войти',exact=True).click()
                p.goto(root)
                expect(p.get_by_text('Payment service',exact=True)).to_be_visible()
                expect(p.get_by_text('Internet line',exact=True)).to_have_count(0)
                expect(p.get_by_role('heading',name='Добавить элемент')).to_have_count(0)
                assert p.goto(items['Internet line']).status==404
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('CMDB desktop/mobile browser workflow passed')


if __name__=='__main__':
    main()
