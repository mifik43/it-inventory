#!/usr/bin/env python3
"""Independent HTTPS uptime probe; exit code only, never sends notifications."""
import argparse
import json
from http.client import HTTPException
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.error import URLError, HTTPError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def health_url(origin):
    parts = urlsplit(origin)
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in ('', '/') or parts.query or parts.fragment
            or not (parts.port is None or 1 <= parts.port <= 65535) or any(c.isspace() for c in origin) or '\\' in origin):
        raise ValueError('Expected an HTTPS origin without a path or credentials')
    return origin.rstrip('/') + '/healthz'


def healthy(origin, timeout=8, opener=None):
    # No HTTP proxy environment, credentials, redirect or unverified TLS.
    opener = opener or build_opener(ProxyHandler({}), NoRedirect())
    try:
        req = Request(health_url(origin), headers={'Accept': 'application/json', 'Cache-Control': 'no-cache'})
        with opener.open(req, timeout=timeout) as response:
            if response.status != 200 or response.headers.get_content_type() != 'application/json':
                return False
            raw = response.read(1025)
            if len(raw) > 1024:
                return False
            return json.loads(raw) == {'status': 'ok'}
    except (ValueError, OSError, URLError, HTTPError, HTTPException):
        return False


def main():
    parser = argparse.ArgumentParser(description='Check /healthz from an independent network/host')
    parser.add_argument('origin', help='HTTPS origin such as https://inventory.example.org')
    args = parser.parse_args()
    if healthy(args.origin):
        print('IT Inventory health: OK')
        return 0
    print('IT Inventory health: unavailable or unexpected response')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
