"""One active-equipment planning row per device, without guessed dates or financial data."""
from datetime import timedelta

from flask import abort, make_response, render_template, request
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import joinedload

from models import Device, ServiceDeadline, db
from templates.base.organization_utils import selected_organization_scope
from templates.deadlines.service import KINDS, RETIRED_STATUS, today
from templates.devices.devices import search_devices

PLAN_KINDS = ('warranty', 'maintenance', 'replacement')
VIEWS = {'all': 'Вся техника', 'past': 'Просрочено', 'soon': 'В горизонте', 'missing': 'Срок не задан'}
HORIZONS = (30, 90, 365)


def render_assets(manage):
    organizations, _ = selected_organization_scope()
    ids = [org.id for org in organizations]
    now = today()
    view = request.args.get('view', 'all')
    kind = request.args.get('kind', '')
    term = request.args.get('q', '').strip()[:100]
    horizon_raw = request.args.get('days', '90')
    if view not in VIEWS or (kind and kind not in PLAN_KINDS) or horizon_raw not in [str(n) for n in HORIZONS]:
        abort(400)
    horizon = int(horizon_raw)
    end = now + timedelta(days=horizon)
    # Only current, same-organization records, and one minimum date per asset/type.
    upcoming = db.session.query(ServiceDeadline.organization_id, ServiceDeadline.device_id, *(
        func.min(case((ServiceDeadline.kind == name, ServiceDeadline.due_on))).label(name) for name in PLAN_KINDS
    )).filter(ServiceDeadline.organization_id.in_(ids), ServiceDeadline.device_id.is_not(None),
              ServiceDeadline.archived.is_(False), ServiceDeadline.kind.in_(PLAN_KINDS)).group_by(
        ServiceDeadline.organization_id, ServiceDeadline.device_id).subquery()
    base = Device.query.filter(Device.organization_id.in_(ids), Device.status != RETIRED_STATUS).outerjoin(
        upcoming, and_(upcoming.c.device_id == Device.id, upcoming.c.organization_id == Device.organization_id))
    if term:
        base = search_devices(base, term)
    columns = {name: getattr(upcoming.c, name) for name in PLAN_KINDS}
    # Counters use distinct device rows, not task counts; maintenance may contain many tasks.
    aggregates = [func.count(Device.id)]
    for col in columns.values():
        aggregates.extend([func.sum(case((col < now, 1), else_=0)),
                           func.sum(case((col.between(now, end), 1), else_=0)),
                           func.sum(case((col.is_(None), 1), else_=0))])
    counted = base.with_entities(*aggregates).one()
    summary = {name: {'past': counted[1 + i * 3] or 0, 'soon': counted[2 + i * 3] or 0,
                      'missing': counted[3 + i * 3] or 0} for i, name in enumerate(PLAN_KINDS)}
    selected = [columns[kind]] if kind else list(columns.values())
    past = or_(*(col < now for col in selected))
    soon = or_(*(col.between(now, end) for col in selected))
    missing = or_(*(col.is_(None) for col in selected))
    query = base.add_columns(*(columns[name].label(name) for name in PLAN_KINDS))
    if view != 'all':
        query = query.filter({'past': past, 'soon': soon, 'missing': missing}[view])
    priority = case((past, 0), (soon, 1), (missing, 2), else_=3)
    page = query.options(joinedload(Device.organization)).order_by(priority, Device.name, Device.id).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=30, error_out=False)
    # Fetch only the nearest record's ID, in bulk for this page, for the useful detail links.
    device_ids = [row[0].id for row in page.items]
    nearest = {}
    if device_ids:
        records = db.session.query(ServiceDeadline.device_id, ServiceDeadline.kind, ServiceDeadline.id,
                                   ServiceDeadline.due_on).join(Device, and_(Device.id == ServiceDeadline.device_id,
                                   Device.organization_id == ServiceDeadline.organization_id)).filter(
            Device.id.in_(device_ids), ServiceDeadline.archived.is_(False), ServiceDeadline.kind.in_(PLAN_KINDS)).order_by(
            ServiceDeadline.due_on, ServiceDeadline.id)
        for record in records.yield_per(200):
            nearest.setdefault((record.device_id, record.kind, record.due_on), record.id)
    # Make the template independent of SQLAlchemy row key implementation.
    rows = [{'device': row[0], 'schedule': dict(zip(PLAN_KINDS, row[1:])), 'nearest': nearest} for row in page.items]
    response = make_response(render_template('deadlines/assets.html', rows=rows, plans=PLAN_KINDS, kinds=KINDS,
                                             summary=summary, total=counted[0], views=VIEWS, view=view, kind=kind,
                                             q=term, horizon=horizon, horizons=HORIZONS, now=now, end=end,
                                             page=page, manage=manage))
    response.cache_control.no_store = True
    return response
