"""Bounded, deterministic page selection shared by large inventory lists."""
from flask import request

PAGE_SIZES = (25, 50, 100)


def list_page(query, *, default_size=25):
    size = request.args.get('per_page', default_size, type=int)
    if size not in PAGE_SIZES:
        size = default_size
    number = max(1, min(100000, request.args.get('page', 1, type=int)))
    page = query.paginate(page=number, per_page=size, error_out=False)
    # Deleting or filtering the last item cannot strand a user on an empty page.
    if page.total and page.page > page.pages:
        page = query.paginate(page=page.pages, per_page=size, error_out=False)
    return page
