"""Destructive browser actions must never accept GET (including link prefetch)."""
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask, g, render_template, session
from jinja2 import ChoiceLoader, DictLoader

from templates.auth.session_security import browser_csrf_token, enforce_browser_security
from templates.cubes.cubes import bluprint_cubes_routes
from templates.guest_wifi.guest_wify import bluprint_guest_wifi_routes
from templates.knowledge.articles.articles import bluprint_articles_routes
from templates.knowledge.notes.notes import bluprint_notes_routes
from templates.organizations.organizations import bluprint_organizations_routes
from templates.providers.providers import bluprint_provider_routes
from templates.shifts.shifts import bluprint_shifts_routes
from templates.social.social_routes import bluprint_social_routes
from templates.wtware.wtware import bluprint_wtware_routes

DESTRUCTIVE_PATHS = (
    '/delete_wtware/1',
    '/social/platforms/1/delete',
    '/social/delete_post/1',
    '/social/cancel_scheduled/1',
    '/delete_shift/1',
    '/delete_provider/1',
    '/delete_organization/1',
    '/delete_guest_wifi/1',
    '/delete_cube/1',
    '/delete_note/1',
    '/delete_article/1',
    '/delete_screenshot/1',
)


@pytest.fixture()
def destructive_app():
    app = Flask('destructive-post', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', PUBLIC_ORIGIN='http://localhost')
    app.jinja_env.globals['browser_action_csrf'] = browser_csrf_token
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])

    @app.before_request
    def no_permissions():
        # Keep denied requests independent of any database or real record.
        g._cached_user = None
        g._cached_permissions = []

    app.before_request(enforce_browser_security)
    for blueprint in (
        bluprint_wtware_routes, bluprint_social_routes, bluprint_shifts_routes,
        bluprint_provider_routes, bluprint_organizations_routes,
        bluprint_guest_wifi_routes, bluprint_cubes_routes, bluprint_notes_routes,
        bluprint_articles_routes,
    ):
        app.register_blueprint(blueprint)
    return app


@pytest.mark.parametrize('path', DESTRUCTIVE_PATHS)
def test_destructive_routes_reject_safe_methods_and_cross_origin_posts(destructive_app, path):
    client = destructive_app.test_client()
    with client.session_transaction() as browser_session:
        browser_session.update(user_id=1, browser_csrf_token='test-csrf')

    assert client.get(path).status_code == 405
    assert client.head(path).status_code == 405
    assert client.post(path).status_code == 403
    assert client.post(path, headers={'Origin': 'http://other.example'},
                       data={'csrf_token': 'test-csrf'}).status_code == 403
    # Valid origin (or token fallback) still cannot bypass the original authorization.
    assert client.post(path, headers={'Origin': 'http://localhost'}).status_code in (401, 403)
    assert client.post(path, data={'csrf_token': 'test-csrf'}).status_code in (401, 403)


@pytest.mark.parametrize('path', DESTRUCTIVE_PATHS)
def test_anonymous_post_cannot_reach_destructive_handler(destructive_app, path):
    client = destructive_app.test_client()
    assert client.post(path, headers={'Origin': 'http://localhost'}).status_code in (401, 403)


class FormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.form = None
        self.forms = {}
        self.buttons = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            assert self.form is None, 'Nested HTML forms are invalid'
            self.form = attrs.get('id', '_anonymous')
            self.forms[self.form] = {'attrs': attrs, 'token': None}
        elif tag == 'input' and attrs.get('name') == 'csrf_token' and self.form:
            self.forms[self.form]['token'] = attrs.get('value')
        elif tag == 'button' and attrs.get('form'):
            self.buttons.add(attrs['form'])

    def handle_endtag(self, tag):
        if tag == 'form':
            self.form = None


@pytest.mark.parametrize(('template', 'context', 'expected'), [
    ('organizations/edit_organization.html',
     {'org': SimpleNamespace(id=1, name='Org & "name"')},
     {'delete-organization-form': '/delete_organization/1'}),
    ('knowledge/notes/edit_note.html',
     {'note': SimpleNamespace(id=1, title='Note & "title"')},
     {'delete-note-form': '/delete_note/1'}),
    ('knowledge/articles/edit_article.html',
     {'article': SimpleNamespace(id=1, title='Article & "title"'),
      'screenshots': [SimpleNamespace(id=1, filename='test.png', original_filename='test.png',
                                      file_size=1024, description='')]},
     {'delete-article-form': '/delete_article/1', 'delete-screenshot-1': '/delete_screenshot/1'}),
])
def test_edit_pages_use_separate_post_forms(destructive_app, template, context, expected):
    with destructive_app.test_request_context('/edit'):
        html = render_template(template, **context)
        token = session['browser_csrf_token']
    parser = FormParser()
    parser.feed(html)
    assert parser.form is None
    for form_id, path in expected.items():
        assert form_id in parser.buttons
        assert parser.forms[form_id]['attrs']['method'].lower() == 'post'
        assert parser.forms[form_id]['attrs']['action'] == path
        assert parser.forms[form_id]['token'] == token
