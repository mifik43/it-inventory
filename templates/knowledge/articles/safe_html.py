"""Conservative rich-text formatting: emit only fixed tag names and escaped text."""
from html import escape
from html.parser import HTMLParser

from markupsafe import Markup


class ArticleFormatter(HTMLParser):
    allowed = frozenset(['p', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'strong', 'b', 'em', 'i', 'u', 's', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'hr', 'div', 'span'])

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.allowed:
            self.parts.append(f'<{tag}>')

    def handle_endtag(self, tag):
        if tag in self.allowed and tag not in ('br', 'hr'):
            self.parts.append(f'</{tag}>')

    def handle_data(self, data):
        self.parts.append(escape(data).replace('\n', '<br>'))


def safe_article_html(value):
    formatter = ArticleFormatter()
    formatter.feed(value or '')
    formatter.close()
    return Markup(''.join(formatter.parts))
