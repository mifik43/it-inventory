"""Authenticated help catalogue, contextual API and restricted documentation editor."""
import hmac
import re
from collections import defaultdict
from datetime import UTC, datetime

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from models import HelpBlock, HelpSection
from templates.auth.session_security import browser_csrf_token
from templates.base.database_helper import db
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    login_required,
    permissions_required,
)
from templates.roles.permissions import Permissions as P

from .help_access import GROUP_ORDER, TOPICS, can_view, quick_links
from .help_data import HELP_CONTENT, get_help_for_endpoint, sync_section

bluprint_help_routes = Blueprint('help', __name__, url_prefix='/help')
KEY_RE = re.compile(r'[a-z][a-z0-9_]{0,99}\Z', re.ASCII)
ICON_RE = re.compile(r'bi-[a-z0-9-]{1,97}\Z', re.ASCII)
MAX_BLOCKS = 50


@bluprint_help_routes.before_request
def module_gate():
    if not is_module_enabled('help'):
        abort(404)


def current_rights():
    return set(get_current_user_permissions())


def visible_sections(rights):
    return [section for section in HelpSection.query.order_by(HelpSection.title, HelpSection.id).all()
            if can_view(section.key, rights)]


def visible_section(key, rights):
    if not can_view(key, rights):
        return None
    return HelpSection.query.filter_by(key=key).first()


def group_for(key):
    return TOPICS.get(key, ('Дополнительные инструкции', (), ()))[0]


@bluprint_help_routes.get('/')
@login_required
def index():
    rights = current_rights()
    sections = visible_sections(rights)
    q = request.args.get('q', '').strip()[:100]
    blocks_by_section = defaultdict(list)
    if sections:
        blocks = HelpBlock.query.filter(HelpBlock.section_id.in_([s.id for s in sections])).order_by(
            HelpBlock.order_index, HelpBlock.id).all()
        for block in blocks:
            blocks_by_section[block.section_id].append(block)
    grouped = defaultdict(list)
    for section in sections:
        blocks = blocks_by_section[section.id]
        haystack = ' '.join([section.title, section.description or '', *[b.title + ' ' + b.content for b in blocks]])
        if q and not all(term in haystack.casefold() for term in q.casefold().split()):
            continue
        grouped[group_for(section.key)].append({'section': section, 'count': len(blocks)})
    groups = [(name, grouped[name]) for name in GROUP_ORDER if grouped[name]]
    return render_template('help/index.html', groups=groups, q=q, total=sum(len(items) for _, items in groups),
                           is_admin=P.help_manage in rights)


@bluprint_help_routes.get('/section/<key>')
@login_required
def section(key):
    rights = current_rights()
    data = visible_section(key, rights)
    if data is None:
        return render_template('help/not_found.html'), 404
    return render_template('help/section.html', section=data, help_all=visible_sections(rights),
                           links=quick_links(key, rights), is_admin=P.help_manage in rights,
                           built_in=key in HELP_CONTENT)


@bluprint_help_routes.get('/api/for-endpoint')
@login_required
def api_for_endpoint():
    endpoint = request.args.get('endpoint', '')
    key = get_help_for_endpoint(endpoint)
    if not key or endpoint not in current_app.view_functions:
        return jsonify({'found': False})
    rights = current_rights()
    data = visible_section(key, rights)
    if data is None:
        return jsonify({'found': False})
    return jsonify({
        'found': True, 'key': data.key, 'title': data.title,
        'icon': data.icon if ICON_RE.fullmatch(data.icon or '') else 'bi-question-circle',
        'description': data.description or '',
        'sections': [{'title': b.title, 'content': b.content} for b in data.blocks.all()],
        'links': quick_links(key, rights),
    })


def safe_post():
    token = request.form.get('csrf_token', '')
    expected = session.get('browser_csrf_token', '')
    if not token or not token.isascii() or not hmac.compare_digest(token, expected):
        abort(403)
    for name in ('key', 'title', 'description', 'icon', 'csrf_token'):
        if len(request.form.getlist(name)) > 1:
            abort(400)


def editor_values():
    key = request.form.get('key', '').strip().lower().replace(' ', '_')
    title = request.form.get('title', '').strip()
    icon = request.form.get('icon', 'bi-question-circle').strip() or 'bi-question-circle'
    description = request.form.get('description', '').strip()
    titles, contents = request.form.getlist('block_title[]'), request.form.getlist('block_content[]')
    if len(titles) != len(contents) or len(titles) > MAX_BLOCKS:
        raise ValueError(f'Допускается не более {MAX_BLOCKS} подразделов.')
    if not title or len(title) > 200 or not ICON_RE.fullmatch(icon) or len(description) > 2000:
        raise ValueError('Укажите название до 200 символов, допустимую иконку bi-* и описание до 2000 символов.')
    blocks = []
    for t, c in zip(titles, contents):
        t, c = t.strip(), c.strip()
        if not t and not c:
            continue
        if not t or not c or len(t) > 300 or len(c) > 20000:
            raise ValueError('В каждом подразделе нужен заголовок до 300 и текст до 20 000 символов.')
        blocks.append({'title': t, 'content': c})
    if any('\x00' in value for value in (key, title, icon, description, *titles, *contents)):
        raise ValueError('Удалите недопустимые символы.')
    return key, {'title': title, 'icon': icon, 'description': description, 'sections': blocks}


def editor_form(data=None, error=None, status=200):
    submitted = request.form if request.method == 'POST' and error else {}
    if submitted:
        blocks = [{'title': title, 'content': body} for title, body in
                  zip(submitted.getlist('block_title[]'), submitted.getlist('block_content[]'))][:MAX_BLOCKS]
    else:
        blocks = data.blocks.all() if data else []
    return render_template('help/edit_section.html', section=data, error=error, submitted=submitted,
                           blocks=blocks, csrf=browser_csrf_token(), built_in=data is not None and data.key in HELP_CONTENT), status


def save_manual(section, values):
    sync_section(section, values)
    section.updated_by = get_current_user().id
    section.updated_at = datetime.now(UTC).replace(tzinfo=None)
    db.session.commit()


@bluprint_help_routes.route('/admin/edit/<key>', methods=['GET', 'POST'])
@login_required
@permissions_required(P.help_manage)
def edit_section(key):
    data = visible_section(key, current_rights())
    if data is None:
        return render_template('help/not_found.html'), 404
    if request.method == 'POST':
        safe_post()
        try:
            _, values = editor_values()
        except ValueError as exc:
            return editor_form(data, str(exc), 400)
        save_manual(data, values)
        return redirect(url_for('help.section', key=key))
    return editor_form(data)


@bluprint_help_routes.route('/admin/create', methods=['GET', 'POST'])
@login_required
@permissions_required(P.help_manage)
def create_section():
    if request.method == 'POST':
        safe_post()
        try:
            key, values = editor_values()
            if not KEY_RE.fullmatch(key):
                raise ValueError('Ключ: латинские буквы, цифры и подчёркивание, до 100 символов.')
            if key in HELP_CONTENT or HelpSection.query.filter_by(key=key).first():
                raise ValueError('Раздел с таким ключом уже существует.')
        except ValueError as exc:
            return editor_form(error=str(exc), status=400)
        data = HelpSection(key=key, title=values['title'])
        db.session.add(data)
        db.session.flush()
        save_manual(data, values)
        return redirect(url_for('help.section', key=key))
    return editor_form()


@bluprint_help_routes.post('/admin/delete/<key>')
@login_required
@permissions_required(P.help_manage)
def delete_section(key):
    safe_post()
    data = visible_section(key, current_rights())
    if data is None:
        abort(404)
    if key in HELP_CONTENT:
        abort(409, description='Встроенный раздел можно восстановить, а не удалить.')
    db.session.delete(data)
    db.session.commit()
    return redirect(url_for('help.index'))


@bluprint_help_routes.post('/admin/reset/<key>')
@login_required
@permissions_required(P.help_manage)
def reset_section(key):
    safe_post()
    data = visible_section(key, current_rights())
    if data is None or key not in HELP_CONTENT:
        abort(404)
    sync_section(data, HELP_CONTENT[key])
    data.updated_by = None
    data.updated_at = datetime.now(UTC).replace(tzinfo=None)
    db.session.commit()
    flash('Текущая встроенная инструкция восстановлена.', 'success')
    return redirect(url_for('help.section', key=key))
