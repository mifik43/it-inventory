"""Manual cumulative campaign observations, with unknown values never treated as zero."""
import csv
import hmac
import io
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from flask import (
    Blueprint,
    Response,
    abort,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import joinedload

from models import MarketingCampaign as Campaign
from models import MarketingContent as Content
from models import MarketingObservation as Observation
from models import db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P

from .channels import CHANNELS
from .media_routes import PLAN_RIGHTS
from .routes import (
    MOSCOW,
    id_value,
    now,
    orgs,
    request_key,
    save,
    scoped,
    text_field,
    today,
)

analytics_bp = Blueprint('marketing_analytics', __name__, url_prefix='/social/analytics')
FIELDS = {
    'views': 'Просмотры', 'reach': 'Охват', 'reactions': 'Реакции', 'comments': 'Комментарии',
    'shares': 'Репосты', 'clicks': 'Переходы', 'leads': 'Заявки / лиды',
    'spend_kopecks': 'Расход, ₽', 'revenue_kopecks': 'Выручка, ₽',
}
MONEY = {'spend_kopecks', 'revenue_kopecks'}


def can_record():
    return P.social_analytics_manage in get_current_user_permissions()


@analytics_bp.before_request
def authorize():
    if not get_current_user():
        abort(401)
    if not is_module_enabled('social'):
        abort(404)
    if not {P.social_analytics, P.social_analytics_manage}.intersection(get_current_user_permissions()):
        abort(403)
    if request.method == 'POST':
        token = request.form.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(403)
        if any(len(request.form.getlist(k)) != 1 for k in request.form):
            abort(400)


@analytics_bp.context_processor
def common():
    rights = set(get_current_user_permissions())
    return {'csrf': browser_csrf_token(), 'analytics_access': True, 'analytics_writer': can_record(),
            'plan_access': bool(PLAN_RIGHTS.intersection(rights)), 'manager': P.social_manage in rights,
            'account_admin': P.social_accounts_manage in rights, 'publisher': P.social_publish in rights,
            'show_integrations': bool({P.social_read, P.social_manage}.intersection(rights)),
            'channels': CHANNELS, 'metric_fields': FIELDS, 'metric_money': MONEY,
            'metric_value': display, 'today': today(),
            'moscow': lambda x: (x + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M')}


def display(field, value):
    if value is None:
        return '—'
    if field in MONEY:
        return f'{Decimal(value)/100:,.2f}'.replace(',', ' ').replace('.', ',')
    return f'{value:,}'.replace(',', ' ')


def report_date(name, default=None, source=None):
    form = request.args if source is None else source
    raw = form.get(name, '')
    if not raw and default is not None:
        return default
    try:
        value = date.fromisoformat(raw)
        if not 2000 <= value.year <= 2100 or value.isoformat() != raw:
            raise ValueError
        return value
    except ValueError:
        abort(400, description='Укажите корректные даты отчёта.')


def utc_midnight(day):
    return datetime.combine(day, time.min, tzinfo=MOSCOW).astimezone(UTC).replace(tzinfo=None)


def report():
    end_default = today()
    begin = report_date('from', end_default - timedelta(days=29))
    end = report_date('to', end_default)
    as_of = report_date('as_of', end_default)
    if not begin <= end <= as_of <= today() or (end-begin).days > 730:
        abort(400, description='Проверьте период: не более 731 дня, дата замера не раньше конца периода.')
    org_ids = [org.id for org in orgs()]
    channel, campaign_id = request.args.get('channel', ''), request.args.get('campaign_id', '')
    if channel and channel not in CHANNELS:
        abort(400)
    # Latest cumulative observation per post at the requested cutoff, not a sum of daily snapshots.
    ranked = select(Observation.id.label('obs_id'), Observation.content_id.label('cid'),
                    Observation.organization_id.label('oid'),
                    func.row_number().over(partition_by=Observation.content_id,
                                         order_by=(Observation.observed_on.desc(), Observation.id.desc())).label('rank')).where(
        Observation.organization_id.in_(org_ids), Observation.observed_on <= as_of).subquery()
    query = db.session.query(Content, Observation).outerjoin(
        ranked, and_(ranked.c.cid == Content.id, ranked.c.oid == Content.organization_id, ranked.c.rank == 1)
    ).outerjoin(Observation, Observation.id == ranked.c.obs_id).filter(
        Content.organization_id.in_(org_ids), Content.status == 'published',
        Content.published_at >= utc_midnight(begin), Content.published_at < utc_midnight(end+timedelta(days=1)))
    if channel:
        query = query.filter(Content.channel == channel)
    if campaign_id:
        campaign = scoped(Campaign).filter_by(id=id_value(campaign_id)).first_or_404()
        query = query.filter(Content.campaign_id == campaign.id, Content.organization_id == campaign.organization_id)
    return query, {'from': begin.isoformat(), 'to': end.isoformat(), 'as_of': as_of.isoformat(),
                   'channel': channel, 'campaign_id': campaign_id}


def ratio_parts(numerator, denominator, label):
    n, d = getattr(Observation, numerator), getattr(Observation, denominator)
    both = and_(n.is_not(None), d.is_not(None), d > 0)
    return [func.sum(case((both, n), else_=None)).label(label+'_n'),
            func.sum(case((both, d), else_=None)).label(label+'_d'),
            func.count(case((both, 1))).label(label+'_count')]


def aggregate(query, group=None):
    columns = [func.count(Content.id).label('posts'), func.count(Observation.id).label('observed')]
    for field in FIELDS:
        value = getattr(Observation, field)
        columns += [func.sum(value).label(field), func.count(value).label(field+'_count')]
    columns += ratio_parts('clicks', 'views', 'ctr')
    columns += ratio_parts('spend_kopecks', 'leads', 'cpl')
    columns += ratio_parts('revenue_kopecks', 'spend_kopecks', 'roas')
    if group is not None:
        return [dict(row._mapping) for row in query.with_entities(group.label('group'), *columns).group_by(group).all()]
    return dict(query.with_entities(*columns).one()._mapping)


def rates(row):
    result = {}
    factors = {'ctr':100, 'cpl':Decimal('0.01'), 'roas':1}
    for key, factor in factors.items():
        numerator, denominator = row[key+'_n'], row[key+'_d']
        result[key] = (f'{Decimal(numerator)/Decimal(denominator)*Decimal(factor):,.2f}'.replace(',', ' ').replace('.', ',')
                       if numerator is not None and denominator else '—')
    return result


@analytics_bp.get('/')
def index():
    query, filters = report()
    summary = aggregate(query)
    grouped = aggregate(query, Content.channel)
    choices = scoped(Campaign).order_by(Campaign.name).all()
    grouped_campaigns = aggregate(query, Content.campaign_id)
    page = query.options(joinedload(Content.campaign), joinedload(Content.organization)).order_by(
        Content.published_at.desc(), Content.id.desc()).paginate(page=max(1, min(1000000, request.args.get('page', 1, type=int))),
                                                                per_page=30, error_out=False)
    return render_template('marketing/analytics_index.html', filters=filters, page=page, summary=summary, rates=rates(summary),
                           grouped=grouped, grouped_campaigns=grouped_campaigns, campaign_choices=choices,
                           campaign_names={c.id: c.name for c in choices})


def integer_field(name):
    value = request.form.get(name, '').strip()
    if not value:
        return None
    if not value.isascii() or not value.isdigit() or len(value) > 13 or int(value) > 10**12:
        abort(400, description='Показатели должны быть целыми неотрицательными числами.')
    return int(value)


def money_field(name):
    value = request.form.get(name, '').strip().replace(',', '.')
    if not value:
        return None
    if not re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,2})?', value):
        abort(400, description='Сумма должна быть неотрицательной, до двух знаков после запятой.')
    return int(Decimal(value)*100)


@analytics_bp.route('/content/<int:content_id>', methods=['GET', 'POST'])
def record(content_id):
    row = scoped(Content).filter_by(id=content_id, status='published').first_or_404()
    if not row.published_at:
        abort(409)
    if request.method == 'POST':
        if not can_record():
            abort(403)
        observed = report_date('observed_on', source=request.form)
        published_day = row.published_at.replace(tzinfo=UTC).astimezone(MOSCOW).date()
        if not published_day <= observed <= today():
            abort(400, description='Замер должен быть не раньше размещения и не в будущем.')
        values = {key: money_field(key) if key in MONEY else integer_field(key) for key in FIELDS}
        if all(value is None for value in values.values()):
            abort(400, description='Укажите хотя бы один измеренный показатель.')
        actor = get_current_user()
        obs = Observation(content_id=row.id, organization_id=row.organization_id, observed_on=observed,
                          note=text_field('note', 2000), recorded_by=actor.id, recorder_name=actor.display_name[:200],
                          request_key=request_key(), created_at=now(), **values)
        db.session.add(obs)
        save()
        return redirect(url_for('marketing_analytics.record', content_id=row.id))
    page = Observation.query.filter_by(content_id=row.id, organization_id=row.organization_id).order_by(
        Observation.observed_on.desc(), Observation.id.desc()).paginate(page=max(1, min(1000000, request.args.get('page', 1, type=int))),
                                                                        per_page=20, error_out=False)
    return render_template('marketing/analytics_record.html', row=row, page=page, request_key=str(uuid4()))


def safe_cell(value):
    text = str(value or '')
    # Keep formula-like user text inert in spreadsheets, even after leading whitespace.
    return "'" + text if text.startswith(('\t', '\r', '\n')) or text.lstrip().startswith(('=', '+', '-', '@')) else text


@analytics_bp.get('/export')
def export():
    query, _ = report()
    rows = query.options(joinedload(Content.organization), joinedload(Content.campaign)).order_by(Content.id).limit(5001).all()
    if len(rows) > 5000:
        abort(400, description='Сузьте период отчёта: экспорт до 5000 материалов.')
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=';')
    writer.writerow(['Организация', 'Кампания', 'Материал', 'Канал', 'Размещено (МСК)', 'Дата замера', *FIELDS.values()])
    for row, obs in rows:
        values = [] if not obs else [getattr(obs, key) for key in FIELDS]
        formatted = [(str(Decimal(value)/100) if key in MONEY else str(value)) if value is not None else ''
                     for key, value in zip(FIELDS, values, strict=False)]
        writer.writerow([safe_cell(row.organization.name), safe_cell(row.campaign.name if row.campaign else ''),
                         safe_cell(row.title), CHANNELS.get(row.channel, ''),
                         (row.published_at+timedelta(hours=3)).strftime('%d.%m.%Y %H:%M'),
                         obs.observed_on.isoformat() if obs else '', *(formatted or [''] * len(FIELDS))])
    response = Response('\ufeff' + buffer.getvalue(), mimetype='text/csv')
    response.headers['Content-Disposition'] = 'attachment; filename="marketing-report.csv"'
    response.headers['Cache-Control'] = 'private, no-store'
    return response
