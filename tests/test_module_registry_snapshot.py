"""Read-only HTTP request snapshot avoids repeated per-module queries."""
from flask import Flask, request
from sqlalchemy import event

from models import ModuleSettings, db
from templates.base.module_registry import is_module_enabled


def test_http_read_snapshot_is_per_request_and_never_used_for_mutations():
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', TESTING=True)
    db.init_app(app)

    @app.get('/flags')
    def flags():
        return {'devices': is_module_enabled('devices'), 'monitoring': is_module_enabled('monitoring'),
                'docs': is_module_enabled('documents'), 'devices_again': is_module_enabled('devices')}

    @app.post('/flags')
    def toggle():
        prior = is_module_enabled('devices')
        setting = ModuleSettings.query.filter_by(module_key='devices').one()
        setting.is_enabled = not setting.is_enabled
        db.session.commit()
        return {'prior': prior, 'now': is_module_enabled('devices')}

    @app.get('/socket-like')
    def socket_like():
        request.sid = 'synthetic-only'
        prior = is_module_enabled('devices')
        assert 'inventory.module_settings' not in request.environ
        return {'devices': prior}

    selects = []
    with app.app_context():
        db.create_all()
        db.session.add(ModuleSettings(module_key='devices', display_name='devices', is_enabled=True))
        db.session.add(ModuleSettings(module_key='documents', display_name='docs', is_enabled=False))
        db.session.commit()
        engine = db.engine

    def record(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.lstrip().upper().startswith('SELECT') and 'module_settings' in statement:
            selects.append(statement)

    event.listen(engine, 'before_cursor_execute', record)
    client = app.test_client()
    try:
        assert client.get('/flags').json == {'devices': True, 'monitoring': True,
                                             'docs': False, 'devices_again': True}
        assert len(selects) == 1
        assert client.post('/flags').json == {'prior': True, 'now': False}
        selects.clear()
        assert client.get('/flags').json == {'devices': False, 'monitoring': True,
                                             'docs': False, 'devices_again': False}
        assert len(selects) == 1
        assert client.get('/socket-like').json == {'devices': False}
        assert len(selects) == 2
    finally:
        event.remove(engine, 'before_cursor_execute', record)
        with app.app_context():
            db.drop_all()
