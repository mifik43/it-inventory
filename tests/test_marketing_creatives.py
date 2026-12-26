"""Private creative versions, approval pinning and cumulative analytics."""
import csv
from io import BytesIO, StringIO
from pathlib import Path
from uuid import uuid4

from PIL import Image

from models import MarketingAsset as Asset
from models import MarketingAssetVersion as Version
from models import MarketingContent as Content
from models import MarketingContentAsset as Link
from models import MarketingObservation as Observation
from models import db
from templates.marketing.routes import today
from tests.test_marketing import action, app, campaign, content, login, post  # noqa: F401 - fixture

MEDIA = '/social/media'
REPORT = '/social/analytics'


def png(color):
    data = BytesIO()
    Image.new('RGB', (32, 20), color=color).save(data, format='PNG')
    return data.getvalue()


def media_post(client, route, **fields):
    return client.post(MEDIA + route, data={'csrf_token': 'test-csrf', **fields})


def upload(client, raw, filename='banner.png', org=1, **fields):
    return media_post(client, '/new', **{'organization_id': org, 'title':'Campaign asset', 'category':'banner',
        'request_key':str(uuid4()), 'file':(BytesIO(raw), filename), **fields})


def version(client, raw, asset=1, current=1, **fields):
    return media_post(client, f'/{asset}/version',
                      **{'version':current,'file':(BytesIO(raw),'banner.png'),'request_key':str(uuid4()),**fields})


def attach(client, cid, file_id, current):
    return media_post(client, f'/content/{cid}/attach', version=current, version_id=file_id)


def test_private_asset_upload_and_version_pinning(app):  # noqa: F811
    editor, reviewer, reader, outside, analyst = [login(app, uid, 2 if uid==4 else 1) for uid in (1,2,3,4,10)]
    raw, updated, newest = png('red'), png('blue'), png('green')
    assert upload(reader,raw).status_code == 403
    assert upload(editor,raw,org=2).status_code == 403
    assert upload(editor,b'<html>fake</html>').status_code == 400
    assert upload(editor,b'<svg/>','x.svg').status_code == 400
    assert upload(editor,raw,filename='x.pdf').status_code == 400
    with app.app_context():
        assert Asset.query.count() == 0
        assert not list((Path(app.instance_path)/'marketing-assets').glob('*'))
    assert upload(editor,raw).status_code == 302
    assert reader.get(MEDIA + '/').status_code == 200
    assert 'Campaign asset' in reader.get(MEDIA + '/').text
    response = reader.get(MEDIA + '/version/1/download')
    assert response.data == raw
    assert 'attachment' in response.headers['Content-Disposition'] and 'no-store' in response.headers['Cache-Control']
    preview = reader.get(MEDIA + '/version/1/preview')
    assert preview.status_code == 200 and preview.mimetype == 'image/jpeg'
    assert outside.get(MEDIA + '/version/1/download').status_code == 404
    assert outside.get(MEDIA + '/1').status_code == 404
    assert analyst.get(MEDIA + '/').status_code == 403
    assert 'Campaign asset' not in outside.get(MEDIA + '/').text

    assert content(editor,channel='telegram',format='post',title='Asset post',body='').status_code == 302
    assert action(editor,1,'submit').status_code == 400
    assert reader.get(MEDIA + '/pick/1').status_code == 403
    assert attach(editor,1,1,1).status_code == 302
    assert action(editor,2,'submit').status_code == 302
    assert action(reviewer,3,'approve').status_code == 302
    assert version(editor,updated).status_code == 302
    assert version(editor,newest,current=1).status_code == 409
    assert attach(editor,1,2,4).status_code == 409
    assert action(editor,4,'revise',note='Use new creative').status_code == 302
    assert attach(editor,1,2,5).status_code == 302
    assert version(editor,newest,current=2).status_code == 302
    with app.app_context():
        link = db.session.get(Link,(1,1))
        assert link.version_id == 2  # A newer upload must not rewrite a pinned version.
        assert db.session.get(Asset,1).latest_number == 3
        assert Version.query.count() == 3
    assert reader.get(MEDIA + '/version/1/download').data == raw
    assert reader.get(MEDIA + '/version/2/download').data == updated
    assert 'Версия 2' in reader.get('/social/marketing/1').text
    assert action(editor,6,'submit').status_code == 302
    assert action(reviewer,7,'approve').status_code == 302
    assert login(app,8).get('/social/publications/content/1/queue').status_code == 400
    # Copy pins the same version, not the newest version; starts a separate draft.
    assert post(editor,'/1/copy',channel='youtube',format='video',request_key=str(uuid4())).status_code == 302
    with app.app_context():
        assert db.session.get(Link,(2,1)).version_id == 2
        assert db.session.get(Content,2).status == 'draft'
    assert media_post(editor,'/1/archive',version=3,archived='1').status_code == 302
    assert reader.get(MEDIA + '/version/2/download').data == updated
    assert version(editor,newest,current=4).status_code == 409
    assert attach(editor,2,3,1).status_code == 404
    assert media_post(editor,'/content/2/detach/1',version=1).status_code == 302


def metric(client,cid,**fields):
    return client.post(f'{REPORT}/content/{cid}',data={'csrf_token':'test-csrf','observed_on':today().isoformat(),
                                                    'request_key':str(uuid4()),**fields})


def placed(editor, reviewer, cid, **fields):
    assert content(editor, **fields).status_code == 302
    assert action(editor,1,'submit',content_id=cid).status_code == 302
    assert action(reviewer,2,'approve',content_id=cid).status_code == 302
    assert action(editor,3,'publish',content_id=cid,note='Synthetic placement').status_code == 302


def test_cumulative_analytics_coverage_and_export(app):  # noqa: F811
    editor, reviewer, reader, analyst, writer, outside, admin = [login(app,uid,2 if uid==4 else 'all' if uid==6 else 1)
                                                                for uid in (1,2,3,10,11,4,6)]
    assert campaign(editor,name='Spring').status_code == 302
    placed(editor,reviewer,1,title='=FORMULA()',campaign_id=1)
    placed(editor,reviewer,2,title='Second post',channel='telegram',campaign_id=1)
    placed(editor,reviewer,3,title='No stats')
    placed(outside,admin,4,org=2,title='Foreign post')
    assert editor.get(REPORT + '/').status_code == 403
    assert reader.get(REPORT + '/').status_code == 403
    assert metric(analyst,1,views=5).status_code == 403
    assert metric(writer,4,views=5).status_code == 404
    assert metric(writer,1).status_code == 400
    assert metric(writer,1,views=-1).status_code == 400
    assert metric(writer,1,spend_kopecks='1e3').status_code == 400
    assert metric(writer,1,observed_on='2020-01-01',views=5).status_code == 400
    assert metric(writer,1,views=100,clicks=20,leads=2,spend_kopecks='10',revenue_kopecks='20').status_code == 302
    assert metric(writer,1,views=200,clicks=30,leads=3,spend_kopecks='15,00',revenue_kopecks='60',note='Corrected').status_code == 302
    assert metric(writer,2,views=400,spend_kopecks='100',reactions=0).status_code == 302
    with app.app_context():
        assert Observation.query.filter_by(content_id=1).count() == 2
        assert Observation.query.filter_by(content_id=2).one().clicks is None
    response=analyst.get(REPORT + '/')
    assert response.status_code == 200
    html=response.text
    for part in ('600','15,00','5,00','4,00','2 из 3','Spring','No stats'):
        assert part in html, part
    assert 'Foreign post' not in html
    assert 'Внести замер показателей' not in analyst.get(REPORT + '/content/1').text
    assert 'Corrected' in writer.get(REPORT + '/content/1').text
    assert analyst.get(REPORT + '/content/4').status_code == 404
    assert 'No stats' not in analyst.get(REPORT + '/?campaign_id=1').text
    export = analyst.get(REPORT + '/export')
    assert export.status_code == 200
    rows=list(csv.reader(StringIO(export.data.decode('utf-8-sig')),delimiter=';'))
    assert len(rows)==4 and all(len(r)==len(rows[0]) for r in rows)
    first=next(r for r in rows if r[2]=="'=FORMULA()")
    assert first[6]=='200'
    assert 'Foreign post' not in export.text
    assert reader.get(REPORT+'/export').status_code==403
