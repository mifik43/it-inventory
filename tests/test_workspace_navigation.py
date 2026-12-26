"""Navigation presentation must not grant or hide authorized module access."""
from html.parser import HTMLParser

from models import ModuleSettings, db


class MenuParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_nav = False
        self.links = []
        self.level = 0
        self.top_groups = 0
        self.active_links = []
        self.open_groups = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'nav' and attrs.get('class') == 'inventory-nav':
            self.in_nav = True
        if not self.in_nav:
            return
        if tag == 'details' and 'menu-group' in attrs.get('class', ''):
            if not self.level:
                self.top_groups += 1
            self.level += 1
            if 'open' in attrs:
                self.open_groups += 1
        if tag == 'a' and attrs.get('href'):
            self.links.append(attrs['href'])
            if attrs.get('aria-current') == 'page':
                self.active_links.append(attrs['href'])

    def handle_endtag(self, tag):
        if self.in_nav and tag == 'nav':
            self.in_nav = False
        elif self.in_nav and tag == 'details' and self.level:
            self.level -= 1


def menu_at(client, path):
    response = client.get(path)
    assert response.status_code == 200
    parser = MenuParser()
    parser.feed(response.text)
    return parser


def test_compact_menu_preserves_destinations_and_context(logged_in_admin):
    client = logged_in_admin
    page = menu_at(client, '/')
    assert page.top_groups == 8
    assert page.open_groups == 0
    assert page.active_links == ['/']
    assert len(page.links) >= 40
    assert len(page.links) == len(set(page.links))
    assert '#' not in page.links
    for path in ('/devices/connections', '/warehouse/printers', '/helpdesk/', '/social/marketing/',
                 '/social/media/', '/social/analytics/', '/social/publications/', '/news/', '/chat/'):
        assert path in page.links, path
    connections = menu_at(client, '/devices/connections')
    assert connections.active_links == ['/devices/connections']
    assert connections.open_groups == 1
    marketing = menu_at(client, '/social/media/')
    assert marketing.active_links == ['/social/media/']
    assert marketing.open_groups == 1


def test_disabled_workspaces_do_not_enter_menu(logged_in_admin):
    client = logged_in_admin
    with client.application.app_context():
        for key in ('social', 'devices', 'warehouse', 'monitoring'):
            db.session.add(ModuleSettings(module_key=key, display_name=key, is_enabled=False))
        db.session.commit()
    menu = menu_at(client, '/')
    assert not any(path.startswith(('/social/', '/devices/', '/warehouse/', '/availability/')) for path in menu.links)
    assert '/news/' in menu.links and '/chat/' in menu.links and '/helpdesk/' in menu.links
