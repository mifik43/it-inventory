"""CMDB: manually declared dependencies, not discovery or outage diagnosis."""
import hmac
import re

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from models import AuditEvent, KKMRegistryObject, Organization, db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.cmdb.graph import MAX_EDGES, MAX_ITEMS, PAGE_SIZE, distances, would_cycle
from templates.cmdb.models import CmdbDependency, CmdbItem
from templates.cmdb.scope import (
    LABELS,
    MODELS,
    allowed_kinds,
    kkm_labels,
    observations,
    organization,
    source_query,
    stale_items,
    visible_items,
)
from templates.roles.permissions import Permissions as P

cmdb_bp = Blueprint('cmdb', __name__, url_prefix='/cmdb')


def can_manage():
    return {P.cmdb_read, P.cmdb_manage}.issubset(get_current_user_permissions())


@cmdb_bp.before_request
def authorize():
    if not is_module_enabled('cmdb'):
        abort(404)
    if P.cmdb_read not in get_current_user_permissions():
        abort(403)
    if request.method == 'POST':
        if not can_manage():
            abort(403)
        limit = 16 * 1024
        request.max_content_length = min(request.max_content_length or limit, limit)
        request.max_form_memory_size = min(request.max_form_memory_size or limit, limit)
        if request.content_length is not None and request.content_length > limit:
            abort(413)
        token = request.form.get('csrf_token', '')
        expected = session.get('browser_csrf_token', '')
        if not expected or not token or not token.isascii() or len(request.form.getlist('csrf_token')) != 1 or not hmac.compare_digest(token, expected):
            abort(400)
        from templates.auth.admin_scope import lock_admin_changes
        if not {'cmdb_read', 'cmdb_manage'}.issubset(lock_admin_changes()):
            abort(403)


def page_number():
    return min(100000, max(1, request.args.get('page', 1, type=int)))


def page_of(rows):
    page = page_number()
    count = len(rows)
    pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    return rows[(page-1)*PAGE_SIZE:page*PAGE_SIZE], page, page < pages


def lock_org(oid):
    # The same lock covers graph validation, all inserts and deletes, so two
    # concurrent requests cannot each add one half of a cycle or exceed caps.
    if db.session.get_bind().dialect.name == 'sqlite':
        conn = db.session.connection()
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
    Organization.query.filter_by(id=oid).with_for_update().first_or_404()


def all_edges(oid):
    rows = (db.session.query(CmdbDependency.id, CmdbDependency.upstream_id, CmdbDependency.dependent_id)
            .filter(CmdbDependency.organization_id == oid).order_by(CmdbDependency.id).limit(MAX_EDGES+1).all())
    if len(rows) > MAX_EDGES:
        abort(409, description='Карта превысила допустимый размер.')
    return rows


def graph(oid):
    nodes = visible_items(oid)
    edges = [row for row in all_edges(oid) if row.upstream_id in nodes and row.dependent_id in nodes]
    return nodes, edges


def known(nodes, node_id):
    if node_id not in nodes:
        abort(404)
    return nodes[node_id]


def audit(oid, record, resource, action):
    user = get_current_user()
    db.session.add(AuditEvent(organization_id=oid, actor_id=user.id, actor=user.username,
                              resource=resource, record_id=record, action=action))


def commit():
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Карта изменилась или запись уже существует. Обновите страницу.')


def require_kind(oid, kind):
    if kind not in LABELS:
        abort(400)
    if kind not in allowed_kinds(oid):
        abort(403)


def source_id(kind):
    value = request.form.get('source_id', '')
    if kind == 'kkm':
        if not re.fullmatch(r'[\w.-]{1,128}', value):
            abort(400)
        return value
    if not re.fullmatch(r'[1-9][0-9]{0,9}', value) or int(value) > 2**31-1:
        abort(400)
    return int(value)


def service_name():
    name = request.form.get('name', '').strip()
    if not name or len(name) > 160 or not name.isprintable():
        abort(400, description='Укажите название ИТ-сервиса (до 160 символов).')
    return name


@cmdb_bp.get('/')
def index():
    orgs = selected_organization_scope()[0]
    raw = request.args.get('organization_id')
    if raw is not None:
        oid = request.args.get('organization_id', type=int)
        if oid is None:
            abort(400)
        return redirect(url_for('cmdb.map_view', oid=organization(oid).id))
    if len(orgs) == 1:
        return redirect(url_for('cmdb.map_view', oid=orgs[0].id))
    return render_template('cmdb/organizations.html', organizations=orgs)


@cmdb_bp.get('/organizations/<int:oid>')
def map_view(oid):
    org = organization(oid)
    nodes, edges = graph(oid)
    kinds = allowed_kinds(oid)
    kind = request.args.get('kind', '')
    if kind:
        require_kind(oid, kind)
    term = request.args.get('q', '').strip()[:100]
    matching = [node for node in nodes.values() if (not kind or node['kind'] == kind)
                and (not term or term.casefold() in node['name'].casefold())]
    matching.sort(key=lambda node: (node['name'].casefold(), node['id']))
    rows, page, more = page_of(matching)
    counts = {nid: [0, 0] for nid in nodes}
    for edge in edges:
        counts[edge.upstream_id][1] += 1
        counts[edge.dependent_id][0] += 1
    return render_template('cmdb/index.html', org=org, rows=rows, counts=counts,
                           total=len(matching), kinds=kinds, kind=kind, term=term, labels=LABELS,
                           page=page, more=more, manage=can_manage(), facts=observations(oid, {n['id']:n for n in rows}),
                           csrf=browser_csrf_token())


@cmdb_bp.route('/organizations/<int:oid>/new/<kind>', methods=['GET', 'POST'])
def create(oid, kind):
    org = organization(oid)
    if not can_manage():
        abort(403)
    require_kind(oid, kind)
    if request.method == 'POST':
        lock_org(oid)
        if CmdbItem.query.filter_by(organization_id=oid).count() >= MAX_ITEMS:
            abort(409, description='Достигнут лимит размера карты.')
        item = CmdbItem(organization_id=oid, kind=kind)
        if kind == 'service':
            item.name = service_name()
        else:
            sid = source_id(kind)
            column = KKMRegistryObject.object_id if kind == 'kkm' else MODELS[kind].id
            # Source ownership and module read are checked again on submit.
            if not source_query(kind, oid).filter(column == sid).first():
                abort(404)
            if kind == 'kkm' and sid not in kkm_labels([sid]):
                abort(404)
            setattr(item, kind + '_id', sid)
        db.session.add(item)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            abort(409, description='Элемент уже добавлен или источник изменился.')
        audit(oid, item.id, 'cmdb_items', 'create')
        nid = item.id
        commit()
        flash('Элемент добавлен на карту.', 'success')
        return redirect(url_for('cmdb.detail', oid=oid, nid=nid))
    term = request.args.get('q', '').strip()[:100]
    page = page_number()
    rows, more = [], False
    if kind != 'service':
        column = KKMRegistryObject.object_id if kind == 'kkm' else MODELS[kind].id
        linked = db.session.query(getattr(CmdbItem, kind + '_id')).filter_by(organization_id=oid, kind=kind)
        query = source_query(kind, oid).filter(column.not_in(linked.statement))
        if kind == 'device':
            # Reuse the inventory search, but retain the CMDB source projection:
            # no IP, MAC, serial, employee or credential values are returned.
            # source_query already requires devices_read and the exact organization.
            from templates.devices.devices import search_devices
            device_model = MODELS['device']
            if term:
                query = search_devices(query, term)
            query = query.add_columns(device_model.model, device_model.type)
        elif term:
            query = query.filter((column if kind == 'kkm' else MODELS[kind].name).icontains(term, autoescape=True))
        order = (column,) if kind == 'kkm' else (MODELS[kind].name, column)
        found = query.order_by(*order).offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE+1).all()
        more = len(found) > PAGE_SIZE
        found = found[:PAGE_SIZE]
        if kind == 'kkm':
            names = kkm_labels([r.id for r in found])
            rows = [{'id': r.id, 'name': names[r.id]} for r in found if r.id in names]
        elif kind == 'device':
            rows = [{'id': r.id, 'name': r.name,
                     'identity': ' · '.join(v for v in (r.model, r.type) if v)}
                    for r in found]
        else:
            rows = [{'id': r.id, 'name': r.name} for r in found]
    return render_template('cmdb/create.html', org=org, kind=kind, label=LABELS[kind], rows=rows,
                           term=term, page=page, more=more, csrf=browser_csrf_token())


@cmdb_bp.get('/organizations/<int:oid>/items/<int:nid>')
def detail(oid, nid):
    org = organization(oid)
    nodes, edges = graph(oid)
    node = known(nodes, nid)
    pairs = [(edge.upstream_id, edge.dependent_id) for edge in edges]
    impact = distances(nid, pairs)
    supplies = sorted([(nodes[e.upstream_id], e.id) for e in edges if e.dependent_id == nid], key=lambda x:x[0]['name'].casefold())
    dependents = sorted([(nodes[e.dependent_id], e.id) for e in edges if e.upstream_id == nid], key=lambda x:x[0]['name'].casefold())
    ordered = sorted(impact, key=lambda x: (impact[x], nodes[x]['name'].casefold(), x))
    result, page, more = page_of([(nodes[key], impact[key]) for key in ordered])
    # Guide the picker with the exact visible graph only. Do not infer hidden
    # paths or capacity from all_edges here: their existence is not displayable.
    # connect() still validates every edge under the organization lock.
    ancestors = distances(nid, [(target, source) for source, target in pairs])
    direct_suppliers = {row['id'] for row, _ in supplies}
    direct_dependents = {row['id'] for row, _ in dependents}
    candidates = []
    directions = set()
    for key, candidate in sorted(nodes.items(), key=lambda entry: (entry[1]['name'].casefold(), entry[0])):
        if key == nid:
            continue
        allowed = []
        if key not in impact and key not in direct_suppliers:
            allowed.append('supplied_by')
        if key not in ancestors and key not in direct_dependents:
            allowed.append('supplies')
        if allowed:
            candidates.append({**candidate, 'directions': allowed})
            directions.update(allowed)
    # The direct diagram is the navigation point during an incident. Reuse
    # the same scoped observation batch for its suppliers and dependents,
    # including suppliers which cannot occur in the downstream impact list.
    observed = {n['id']: n for n, _ in supplies + dependents + result}
    observed[nid] = node
    return render_template('cmdb/detail.html', org=org, node=node, labels=LABELS,
                           supplies=supplies, dependents=dependents, impact=result, impact_total=len(impact),
                           facts=observations(oid, observed),
                           page=page, more=more, candidates=candidates, directions=directions,
                           manage=can_manage(), csrf=browser_csrf_token())


@cmdb_bp.post('/organizations/<int:oid>/items/<int:nid>/rename')
def rename(oid, nid):
    organization(oid)
    lock_org(oid)
    node = known(visible_items(oid), nid)
    if node['kind'] != 'service':
        abort(400)
    item = CmdbItem.query.filter_by(organization_id=oid, id=nid).first_or_404()
    item.name = service_name()
    audit(oid, nid, 'cmdb_items', 'update')
    commit()
    return redirect(url_for('cmdb.detail', oid=oid, nid=nid))


@cmdb_bp.post('/organizations/<int:oid>/items/<int:nid>/delete')
def delete_item(oid, nid):
    organization(oid)
    lock_org(oid)
    known(visible_items(oid), nid)
    # Do not let removal of a visible item silently alter unseen dependencies.
    # Restrict to isolated entries; source itself is never deleted.
    if CmdbDependency.query.filter_by(organization_id=oid).filter(or_(
            CmdbDependency.upstream_id == nid, CmdbDependency.dependent_id == nid)).first():
        abort(409, description='Элемент нельзя удалить до удаления всех его связей.')
    item = CmdbItem.query.filter_by(organization_id=oid, id=nid).first_or_404()
    db.session.delete(item)
    audit(oid, nid, 'cmdb_items', 'delete')
    commit()
    return redirect(url_for('cmdb.map_view', oid=oid))


@cmdb_bp.post('/organizations/<int:oid>/items/<int:nid>/dependencies')
def connect(oid, nid):
    organization(oid)
    lock_org(oid)
    nodes = visible_items(oid)
    known(nodes, nid)
    other = request.form.get('other_id', type=int)
    known(nodes, other)
    direction = request.form.get('direction')
    if direction not in ('supplied_by', 'supplies'):
        abort(400)
    upstream, dependent = (other, nid) if direction == 'supplied_by' else (nid, other)
    # Include hidden edges for integrity, never display their identities/counts.
    edges = all_edges(oid)
    pairs = [(e.upstream_id,e.dependent_id) for e in edges]
    if (upstream,dependent) in pairs:
        abort(409, description='Такая связь уже существует.')
    if len(edges) >= MAX_EDGES or would_cycle(upstream, dependent, pairs):
        abort(409, description='Связь не добавлена: карта должна быть ацикличной и не превышать допустимый размер.')
    edge = CmdbDependency(organization_id=oid, upstream_id=upstream, dependent_id=dependent)
    db.session.add(edge)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Связь уже существует или карта изменилась.')
    audit(oid, edge.id, 'cmdb_dependencies', 'create')
    commit()
    return redirect(url_for('cmdb.detail', oid=oid, nid=nid))


@cmdb_bp.post('/organizations/<int:oid>/items/<int:nid>/dependencies/<int:eid>/delete')
def disconnect(oid, nid, eid):
    organization(oid)
    lock_org(oid)
    nodes = visible_items(oid)
    known(nodes, nid)
    edge = CmdbDependency.query.filter_by(organization_id=oid, id=eid).first_or_404()
    if nid not in (edge.upstream_id, edge.dependent_id):
        abort(404)
    known(nodes, edge.upstream_id)
    known(nodes, edge.dependent_id)
    db.session.delete(edge)
    audit(oid, eid, 'cmdb_dependencies', 'delete')
    commit()
    return redirect(url_for('cmdb.detail', oid=oid, nid=nid))

@cmdb_bp.get('/organizations/<int:oid>/stale')
def stale_view(oid):
    org = organization(oid)
    if not can_manage():
        abort(403)
    rows, page, more = page_of(stale_items(oid))
    return render_template('cmdb/stale.html', org=org, rows=rows, page=page,
                           more=more, labels=LABELS, csrf=browser_csrf_token())


@cmdb_bp.post('/organizations/<int:oid>/stale/<int:nid>/cleanup')
def cleanup_stale(oid, nid):
    organization(oid)
    lock_org(oid)
    if request.form.get('confirmed') != 'yes':
        abort(400)
    if nid not in {row['id'] for row in stale_items(oid)}:
        abort(404)
    item = CmdbItem.query.filter_by(organization_id=oid, id=nid).first_or_404()
    # Only the obsolete graph node and its edges, never the source record.
    edges = CmdbDependency.query.filter_by(organization_id=oid).filter(or_(
        CmdbDependency.upstream_id == nid, CmdbDependency.dependent_id == nid)).all()
    for edge in edges:
        audit(oid, edge.id, 'cmdb_dependencies', 'delete')
        db.session.delete(edge)
    db.session.flush()
    db.session.delete(item)
    audit(oid, nid, 'cmdb_items', 'delete')
    commit()
    flash('Устаревшая связь удалена с карты. Исходная запись не изменена.', 'success')
    return redirect(url_for('cmdb.stale_view', oid=oid))
