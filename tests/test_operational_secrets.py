"""Synthetic legacy value migration, secret disclosure and bounded imports."""
import io
import os
import zipfile
import subprocess
from pathlib import Path

import pandas as pd
import pytest
from cryptography.fernet import Fernet
from flask import Flask
from sqlalchemy import inspect, text

from models import (AuditEvent, BruteForceResult, GuestWifi, PasswordAttachment, ScanTask,
                    SoftwareCube, SocialPlatform, TimeTrackingEmployee, User, db)
from templates.base.excel_limits import read_excel_bounded
from templates.password_manager.attachment_crypto import decrypt_attachment, migrate_attachments, persist_attachment
from templates.password_manager.operational_migration import migrate_operational_secrets, FIELDS
from test_providers_scope import provider_scope_app, provider_client  # noqa: F401
from test_password_equipment import vault  # noqa: F401


@pytest.mark.parametrize('backend', ['sqlite', 'postgresql'])
def test_legacy_operational_secrets_migrate_atomically_and_idempotently(monkeypatch, backend, tmp_path):
    uri = 'sqlite://'
    if backend == 'postgresql':
        uri = os.getenv('OPERATIONAL_SECRET_TEST_DATABASE_URI')
        if not uri:
            pytest.skip('Use an isolated PostgreSQL test database')
        from sqlalchemy.engine import make_url
        parsed = make_url(uri)
        assert parsed.database == 'operational_secret_test' and parsed.host in ('localhost','127.0.0.1')
    app = Flask('operational-secret-test')
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=uri)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        db.session.add(User(id=1,username='synthetic',password_hash='test'))
        db.session.flush()
        db.session.add_all([
            GuestWifi(id=1,city='test'), SoftwareCube(id=1,name='test',software_type='test',license_type='test',object_location='test'),
            SocialPlatform(id=1,platform_name='test',platform_type='test',user_id=1),
            ScanTask(id=1,name='test',scan_type='port',target='test',user_id=1), TimeTrackingEmployee(id=1,full_name='test')])
        db.session.flush();db.session.add(BruteForceResult(id=1,task_id=1));db.session.commit()
        values={}
        with db.engine.begin() as conn:
            for table, fields in FIELDS.items():
                for field in fields:
                    # Old plaintext values starting with v2: must not be interpreted as ciphertext.
                    raw=f'v2:synthetic-{table}-{field}' if field!='pin_code' else '0123'
                    values[(table,field)]=raw
                    conn.execute(text(f'UPDATE {table} SET {field}=:raw WHERE id=1'),{'raw':raw})
        key=Fernet.generate_key().decode();monkeypatch.setenv('PASSWORD_VAULT_KEY',key)
        monkeypatch.delenv('PASSWORD_VAULT_KEY')
        with pytest.raises(RuntimeError):migrate_operational_secrets()
        with db.engine.connect() as conn:
            for (table,field),raw in values.items():
                assert conn.execute(text(f'SELECT {field} FROM {table} WHERE id=1')).scalar_one()==raw
        monkeypatch.setenv('PASSWORD_VAULT_KEY',key)
        migrate_operational_secrets()
        stored={}
        with db.engine.connect() as conn:
            for (table,field),raw in values.items():
                assert field in {col['name'] for col in inspect(conn).get_columns(table)}
                assert conn.execute(text(f'SELECT {field} FROM {table} WHERE id=1')).scalar_one() is None
                token=conn.execute(text(f'SELECT {field}_encrypted FROM {table} WHERE id=1')).scalar_one()
                assert token.startswith('v2:') and raw not in token
                stored[(table,field)]=token
        assert db.session.get(GuestWifi,1).password == values[('guest_wifi','password')]
        assert db.session.get(SoftwareCube,1).license_key == values[('software_cubes','license_key')]
        assert db.session.get(SocialPlatform,1).api_secret == values[('social_platforms','api_secret')]
        assert db.session.get(BruteForceResult,1).password == values[('bruteforce_results','password')]
        assert db.session.get(TimeTrackingEmployee,1).pin_code == '0123'
        db.session.rollback()
        # Equal restored value is cleared; conflicting old/new values block
        # startup and remain intact rather than silently overwrite the token.
        with db.engine.begin() as conn:
            conn.execute(text("UPDATE guest_wifi SET password='conflict' WHERE id=1"))
        with pytest.raises(RuntimeError, match='Конфликт секретов'):migrate_operational_secrets()
        with db.engine.begin() as conn:
            assert conn.execute(text('SELECT password FROM guest_wifi WHERE id=1')).scalar_one()=='conflict'
            conn.execute(text('UPDATE guest_wifi SET password=:raw WHERE id=1'),{'raw':values[('guest_wifi','password')]})
        migrate_operational_secrets()
        # A restore-image rehearsal with a temporary key must not decrypt
        # already migrated data when no plaintext exists.
        monkeypatch.setenv('PASSWORD_VAULT_KEY',Fernet.generate_key().decode())
        migrate_operational_secrets()
        with db.engine.connect() as conn:
            for (table,field),token in stored.items():
                assert conn.execute(text(f'SELECT {field}_encrypted FROM {table} WHERE id=1')).scalar_one()==token
        pg_bin = os.getenv('OPERATIONAL_SECRET_TEST_PG_BIN')
        if backend == 'postgresql' and pg_bin:
            from sqlalchemy import create_engine
            commands = Path(pg_bin)
            connection = ['-h', parsed.host, '-p', str(parsed.port), '-U', parsed.username]
            dump = tmp_path / 'synthetic.dump'
            dump_db = 'operational_secret_restore_test'
            try:
                subprocess.run([str(commands/'pg_dump'), *connection, '-Fc', '-f', str(dump), parsed.database], check=True)
                subprocess.run([str(commands/'createdb'), *connection, '-T', 'template0', '-E', 'UTF8', dump_db], check=True)
                subprocess.run([str(commands/'pg_restore'), *connection, '-d', dump_db, str(dump)], check=True)
                restored = create_engine(parsed.set(database=dump_db))
                try:
                    with restored.connect() as conn:
                        for (table, field), token in stored.items():
                            assert conn.execute(text(f'SELECT {field} FROM {table} WHERE id=1')).scalar_one() is None
                            assert conn.execute(text(f'SELECT {field}_encrypted FROM {table} WHERE id=1')).scalar_one() == token
                finally:
                    restored.dispose()
            finally:
                subprocess.run([str(commands/'dropdb'), *connection, '--if-exists', dump_db], check=True)
        db.session.remove();db.drop_all()


def test_scoped_reveal_redacted_pages_and_exports(provider_scope_app):
    app=provider_scope_app
    with app.app_context():
        db.session.get(GuestWifi,1).password='synthetic-wifi-secret'
        db.session.get(SoftwareCube,1).license_key='synthetic-license-secret'
        db.session.commit()
        assert 'synthetic-wifi-secret' not in db.session.execute(text('SELECT password_encrypted FROM guest_wifi WHERE id=1')).scalar_one()
        assert 'synthetic-license-secret' not in db.session.execute(text('SELECT license_key_encrypted FROM software_cubes WHERE id=1')).scalar_one()
    c=provider_client(app,1); outsiders=provider_client(app,2)
    for path in ('/guest_wifi','/edit_guest_wifi/1','/cubes','/edit_cube/1'):
        data=c.get(path).text
        assert 'synthetic-wifi-secret' not in data and 'synthetic-license-secret' not in data
    for path,secret in [('/guest-wifi/1/reveal-password','synthetic-wifi-secret'),('/cube/1/reveal-license','synthetic-license-secret')]:
        assert c.post(path).status_code==403
        with app.app_context():
            assert outsiders.post(path,headers={'X-Vault-Action':'reveal'}).status_code==404
        response=c.post(path,headers={'X-Vault-Action':'reveal'})
        assert response.json=={'secret':secret} and response.cache_control.no_store
    assert 'Пароль' not in pd.read_excel(io.BytesIO(c.get('/export/guest_wifi').data)).columns
    with app.app_context():
        assert AuditEvent.query.filter_by(action='reveal').count()==2
    from excel_utils import export_any_type_to_exel
    from flask import session
    from templates.auth.session_security import credential_stamp
    from templates.auth.login_sessions import issue_session
    with app.test_request_context('/export/cubes.cubes'):
        user=db.session.get(User,1);session.update(user_id=1,current_org_id=1,credential_stamp=credential_stamp(user))
        issue_session(1,session);db.session.commit()
        _, out=export_any_type_to_exel('cubes.cubes')
        assert 'license_key' not in pd.read_excel(out).columns
        from excel_utils import import_from_excel
        file=io.BytesIO();pd.DataFrame({'name':['imported'],'software_type':['test'],'license_type':['test'],'object_location':['test'],'license_key':[' 00123 ']}).to_excel(file,index=False)
        ok,_=import_from_excel(file,'cubes.cubes');assert ok
        assert SoftwareCube.query.filter_by(name='imported').one().license_key == ' 00123 '


def test_attachment_upload_download_tamper_quota_and_resumable_migration(vault,tmp_path,monkeypatch):
    app,c=vault;app.instance_path=str(tmp_path)
    content=b'synthetic-private-attachment\x00'
    res=c.post('/passwords/entry/1/attach',data={'attachment':(io.BytesIO(content),'test.txt')})
    assert res.status_code==302
    with app.app_context():
        row=PasswordAttachment.query.one();aid=row.id;name=row.file_path
        assert content not in (tmp_path/'password_files'/name).read_bytes()
    download=c.get(f'/passwords/attachment/{aid}/download')
    assert download.data==content and download.cache_control.no_store
    monkeypatch.setattr('templates.password_manager.routes.MAX_ENTRY_FILES',1)
    assert c.post('/passwords/entry/1/attach',data={'attachment':(io.BytesIO(content),'second.txt')}).status_code==302
    with app.app_context():
        assert PasswordAttachment.query.count()==1
        # A pre-existing durable encrypted copy with a legacy DB reference is
        # an interrupted migration. Re-running must verify and reuse it.
        old='1_legacy.txt';base=tmp_path/'password_files';(base/old).write_bytes(content)
        persist_attachment(old+'.vault',content)
        db.session.add(PasswordAttachment(entry_id=1,filename='legacy.txt',file_path=old,file_size=len(content)))
        db.session.add(PasswordAttachment(entry_id=1,filename='missing.txt',file_path='1_missing.txt',file_size=10))
        db.session.commit();migrate_attachments();migrate_attachments()
        assert PasswordAttachment.query.filter_by(file_path='1_missing.txt').count()==1
        assert not (base/old).exists()
        assert decrypt_attachment(old+'.vault')==content
        assert PasswordAttachment.query.filter_by(file_path=old+'.vault').count()==1
        # A valid Fernet token for another filename is not a valid attachment.
        (base/name).write_bytes((base/(old+'.vault')).read_bytes())
    assert c.get(f'/passwords/attachment/{aid}/download').status_code==503


def test_excel_limits_accept_normal_sheet_and_reject_zip_bombs(monkeypatch):
    output=io.BytesIO();pd.DataFrame({'name':['synthetic'],'license_key':['00123']}).to_excel(output,index=False)
    assert len(read_excel_bounded(output))==1
    archive=io.BytesIO()
    with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('xl/worksheets/sheet1.xml',b'x'*2*1024*1024)
    with pytest.raises(ValueError):read_excel_bounded(archive)
    output=io.BytesIO();pd.DataFrame({'name':['synthetic']}).to_excel(output,index=False)
    source=zipfile.ZipFile(output);corrupt=io.BytesIO()
    with zipfile.ZipFile(corrupt,'w') as z:
        for name in source.namelist():
            raw=source.read(name)
            if name=='xl/worksheets/sheet1.xml':raw=raw.replace(b'A1:A2',b'A1:XFD1048576')
            z.writestr(name,raw)
    with pytest.raises(ValueError):read_excel_bounded(corrupt)
