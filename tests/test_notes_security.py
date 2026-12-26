from flask import Flask, g
from models import Note, User, db
from templates.knowledge.notes.notes import bluprint_notes_routes
from templates.roles.permissions import Permissions


def test_pin_note_requires_post_csrf_and_ownership():
    app = Flask('note-security')
    app.config.update(TESTING=True, SECRET_KEY='test-only', SQLALCHEMY_DATABASE_URI='sqlite://')
    db.init_app(app)
    app.register_blueprint(bluprint_notes_routes)

    @app.before_request
    def actor():
        g._cached_user = db.session.get(User, 1)
        g._cached_permissions = [Permissions.notes_manage]

    with app.app_context():
        db.create_all()
        db.session.add_all([User(id=1, username='owner', password_hash='unused'),
                            User(id=2, username='other', password_hash='unused')])
        db.session.add_all([Note(id=1, title='Fixture', content='Fixture', author_id=1),
                            Note(id=2, title='Other', content='Fixture', author_id=2)])
        db.session.commit()
    client = app.test_client()
    with client.session_transaction() as state:
        state.update(user_id=1, browser_csrf_token='test-csrf')
    assert client.get('/toggle_pin_note/1').status_code == 405
    assert client.post('/toggle_pin_note/1').status_code == 403
    assert client.post('/toggle_pin_note/1', data={'csrf_token': 'test-csrf'}).status_code == 302
    assert client.post('/toggle_pin_note/2', data={'csrf_token': 'test-csrf'}).status_code == 302
    with app.app_context():
        assert db.session.get(Note, 1).is_pinned
        assert not db.session.get(Note, 2).is_pinned
        db.session.remove()
        db.drop_all()
