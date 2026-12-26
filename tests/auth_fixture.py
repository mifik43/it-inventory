"""Synthetic sign-in for tests which do not exercise the login form."""
from models import db
from templates.auth.login_sessions import issue_session


def fixture_login(client, target):
    with client.application.app_context():
        issue_session(target['user_id'], target)
        db.session.commit()
