"""Organization-scoped editorial workspace. Planning never triggers external publishing."""
import calendar
import hmac
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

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
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import MarketingAssetVersion as AssetVersion
from models import MarketingCampaign as Campaign
from models import MarketingContent as Content
from models import MarketingContentAsset as AssetLink
from models import MarketingContentEvent as Event
from models import Permission, RolePermission, User, UserRole, db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.marketing.channels import AUTO_CHANNELS, CHANNELS, FORMATS
from templates.marketing.media_storage import copy_links, has_assets
from templates.marketing.publication_service import (
    IN_FLIGHT,
    active_job,
    content_locked,
)
from templates.marketing.publish_adapters import text_ready
from templates.roles.permissions import Permissions as P

marketing_bp = Blueprint('marketing', __name__, url_prefix='/social/marketing')

STATES = {
    'draft': 'Черновик', 'review': 'На согласовании', 'revision': 'На доработке',
    'approved': 'Согласовано', 'planned': 'Запланировано', 'published': 'Опубликовано',
    'cancelled': 'Отменено',
}
OPEN = ('draft', 'review', 'revision', 'approved', 'planned')
ACTIONS = {
    'submit': 'На согласование', 'approve': 'Согласовать', 'revise': 'Вернуть на доработку',
    'plan': 'Запланировать размещение', 'reschedule': 'Перенести размещение',
    'publish': 'Отметить опубликованным', 'cancel': 'Отменить',
}
MOSCOW = ZoneInfo('Europe/Moscow')


def now():
    return datetime.now(UTC).replace(tzinfo=None)


def today():
    return datetime.now(MOSCOW).date()


def can_manage():
    return P.social_manage in get_current_user_permissions()


def can_approve():
    return P.social_approve in get_current_user_permissions()


@marketing_bp.before_request
def authorize():
    if not get_current_user():
        abort(401)
    if not is_module_enabled('social'):
        abort(404)
    if not {P.social_read, P.social_manage, P.social_approve, P.social_publish, P.social_accounts_manage}.intersection(get_current_user_permissions()):
        abort(403)
    if request.method == 'POST':
        token = request.form.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(403)
        if any(len(request.form.getlist(key)) != 1 for key in request.form):
            abort(400)


@marketing_bp.context_processor
def common():
    return {'csrf': browser_csrf_token(), 'manager': can_manage(), 'approver': can_approve(),
            'states': STATES, 'channels': CHANNELS, 'formats': FORMATS, 'actions': ACTIONS,
            'today': today(), 'active_states': OPEN, 'auto_channels': AUTO_CHANNELS,
            'publisher': P.social_publish in get_current_user_permissions(),
            'account_admin': P.social_accounts_manage in get_current_user_permissions(),
            'analytics_access': bool({P.social_analytics, P.social_analytics_manage}.intersection(get_current_user_permissions())),
            'moscow': lambda x: (x + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M'),
            'show_integrations': bool({P.social_read, P.social_manage}.intersection(get_current_user_permissions()))}


def orgs():
    return selected_organization_scope()[0]


def scoped(model):
    return model.query.filter(model.organization_id.in_([org.id for org in orgs()]))


def id_value(raw):
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit() or len(raw) > 10 or int(raw) > 2147483647:
        abort(400)
    return int(raw)


def text_field(name, limit, required=False):
    value = request.form.get(name, '').strip()
    if '\x00' in value or len(value) > limit or (required and not value):
        abort(400, description='Проверьте обязательные поля и длину текста.')
    return value


def choice(name, options):
    value = request.form.get(name, '')
    if value not in options:
        abort(400)
    return value


def date_field(name):
    value = request.form.get(name, '')
    if not value:
        return None
    try:
        result = date.fromisoformat(value)
        if not 2000 <= result.year <= 2100 or result.isoformat() != value:
            raise ValueError
        return result
    except ValueError:
        abort(400, description='Укажите корректную дату.')


def plan_field(name='planned_at'):
    value = request.form.get(name, '')
    if not value:
        return None
    try:
        result = datetime.strptime(value, '%Y-%m-%dT%H:%M')
        if not 2000 <= result.year <= 2100 or result.isoformat(timespec='minutes') != value:
            raise ValueError
        return result
    except ValueError:
        abort(400, description='Укажите корректное время по Москве.')


def web_link(name):
    value = text_field(name, 2048)
    if not value:
        return ''
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password
                or any(c.isspace() or ord(c) < 32 for c in value) or '\\' in value):
            raise ValueError
        _ = parsed.port
        return value
    except ValueError:
        abort(400, description='Ссылка должна начинаться с http:// или https:// и не содержать учётных данных.')


def request_key():
    try:
        return str(UUID(request.form.get('request_key', '')))
    except ValueError:
        abort(400)


def require_manager():
    if not can_manage():
        abort(403)


def require_version(row):
    if request.form.get('version') != str(row.version):
        db.session.rollback()
        abort(409, description='Карточка уже изменилась. Обновите страницу.')


def save():
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Запись уже существует или была изменена. Обновите страницу.')


def form_org():
    choices = orgs()
    value = (request.form if request.method == 'POST' else request.args).get('organization_id', '')
    if not value and request.method == 'GET' and len(choices) == 1:
        return choices[0], choices
    if not value and request.method == 'GET':
        return None, choices
    selected = next((org for org in choices if str(org.id) == value), None)
    if selected is None:
        abort(403)
    return selected, choices


def assignees(organization_id):
    members = select(UserRole.user_id).join(RolePermission, RolePermission.role_id == UserRole.role_id).join(
        Permission).where(Permission.name == P.social_manage.value)
    return User.query.filter(User.organization_id == organization_id, User.is_active.is_(True),
                             User.id.in_(members)).order_by(User.username)


def active_campaigns(organization_id):
    return Campaign.query.filter_by(organization_id=organization_id, archived=False).order_by(Campaign.name)


def content_fields(organization_id):
    candidate = request.form.get('campaign_id', '')
    campaign = None
    if candidate:
        # Serialize content creation with campaign archival.
        campaign = active_campaigns(organization_id).filter_by(id=id_value(candidate)).with_for_update().first()
        if not campaign:
            abort(403)
    uid = request.form.get('assignee_id', '')
    assignee = assignees(organization_id).filter_by(id=id_value(uid)).first() if uid else None
    if uid and not assignee:
        abort(403)
    return {
        'campaign_id': campaign.id if campaign else None, 'assignee_id': assignee.id if assignee else None,
        'title': text_field('title', 200, True), 'brief': text_field('brief', 10000),
        'body': text_field('body', 30000), 'channel': choice('channel', CHANNELS), 'format': choice('format', FORMATS),
        'due_on': date_field('due_on'), 'planned_at': plan_field(), 'asset_url': web_link('asset_url'),
    }


def event(row, action, note=''):
    user = get_current_user()
    db.session.add(Event(content_id=row.id, actor_id=user.id, actor_name=user.display_name[:200],
                         action=action, note=note, created_at=now()))


def transitions(row):
    if content_locked(row.id):
        return []
    result = []
    if can_manage():
        if row.status in ('draft', 'revision'):
            result.append('submit')
        if row.status == 'approved':
            result.extend(('plan', 'publish', 'revise'))
        if row.status == 'planned':
            result.extend(('reschedule', 'publish', 'revise'))
        if row.status in OPEN:
            result.append('cancel')
    if can_approve() and row.status == 'review':
        result.extend(('approve', 'revise'))
    return result


def filtered():
    args = request.args
    term = args.get('q', '').strip()[:100]
    status = args.get('status', '')
    channel = args.get('channel', '')
    campaign_id = args.get('campaign_id', '')
    owner = args.get('owner', '')
    org_id = args.get('org', '')
    overdue = args.get('overdue') == '1'
    if (status and status not in STATES) or (channel and channel not in CHANNELS) or owner not in ('', 'mine', 'free'):
        abort(400)
    query = scoped(Content)
    if org_id:
        if id_value(org_id) not in [org.id for org in orgs()]:
            abort(403)
        query = query.filter_by(organization_id=int(org_id))
    if campaign_id:
        parent = scoped(Campaign).filter_by(id=id_value(campaign_id)).first_or_404()
        query = query.filter_by(campaign_id=parent.id, organization_id=parent.organization_id)
    if term:
        query = query.filter(or_(Content.title.icontains(term, autoescape=True),
                                 Content.brief.icontains(term, autoescape=True),
                                 Content.body.icontains(term, autoescape=True)))
    if channel:
        query = query.filter_by(channel=channel)
    if status:
        query = query.filter_by(status=status)
    if owner == 'mine':
        query = query.filter_by(assignee_id=get_current_user().id)
    elif owner == 'free':
        query = query.filter(Content.assignee_id.is_(None))
    if overdue:
        query = query.filter(Content.status.in_(OPEN), Content.due_on < today())
    return query, {'q': term, 'status': status, 'channel': channel, 'campaign_id': campaign_id,
                   'owner': owner, 'org': org_id, 'overdue': '1' if overdue else ''}


def loaded(query):
    return query.options(joinedload(Content.assignee), joinedload(Content.organization), joinedload(Content.campaign))


def ordering():
    return (Content.due_on.is_(None), Content.due_on.asc(), Content.updated_at.desc(), Content.id.desc())


@marketing_bp.get('/')
def index():
    view = request.args.get('view', 'board')
    if view not in ('board', 'list', 'calendar'):
        abort(400)
    query, filters = filtered()
    counts = dict(query.with_entities(Content.status, func.count()).group_by(Content.status).all())
    campaign_choices = scoped(Campaign).order_by(Campaign.name).all()
    active_campaign = next((c for c in campaign_choices if str(c.id) == filters['campaign_id'] and not c.archived), None)
    base = {'view': view, 'filters': filters, 'counts': counts,
            'overdue_count': query.filter(Content.status.in_(OPEN), Content.due_on < today()).count(),
            'organizations': orgs(), 'campaign_choices': campaign_choices, 'active_campaign': active_campaign}
    if view == 'list':
        page = loaded(query).order_by(*ordering()).paginate(page=max(1, min(1000000, request.args.get('page', 1, type=int))),
                                                          per_page=30, error_out=False)
        return render_template('marketing/index.html', page=page, **base)
    if view == 'board':
        columns = [(state, loaded(query.filter_by(status=state)).order_by(*ordering()).limit(25).all())
                   for state in STATES if counts.get(state, 0) or state in OPEN]
        return render_template('marketing/index.html', columns=columns, **base)
    raw = request.args.get('month') or today().strftime('%Y-%m')
    try:
        first = date.fromisoformat(raw + '-01')
        if not 2000 <= first.year <= 2100 or first.strftime('%Y-%m') != raw:
            raise ValueError
    except ValueError:
        abort(400)
    next_month = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    previous = (first - timedelta(days=1)).replace(day=1)
    calendar_query = query.filter(or_(and_(Content.planned_at >= datetime.combine(first, time.min),
                                           Content.planned_at < datetime.combine(next_month, time.min)),
                                      and_(Content.due_on >= first, Content.due_on < next_month)))
    rows = loaded(calendar_query).order_by(Content.planned_at.asc().nulls_last(), Content.id).limit(501).all()
    days = {}
    for row in rows[:500]:
        plan_day = row.planned_at.date() if row.planned_at else None
        if plan_day and first <= plan_day < next_month:
            days.setdefault(plan_day, []).append((row, 'plan'))
        if row.due_on and first <= row.due_on < next_month:
            days.setdefault(row.due_on, []).append((row, 'due'))
    weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(first.year, first.month)
    return render_template('marketing/index.html', weeks=weeks, days=days, month=raw,
                           previous=previous.strftime('%Y-%m'), next_month=next_month.strftime('%Y-%m'),
                           truncated=len(rows) > 500, **base)


@marketing_bp.route('/new', methods=['GET', 'POST'])
def content_create():
    require_manager()
    org, choices = form_org()
    if request.method == 'POST':
        fields = content_fields(org.id)
        row = Content(organization_id=org.id, created_by=get_current_user().id, request_key=request_key(),
                      created_at=now(), updated_at=now(), **fields)
        db.session.add(row)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            abort(409)
        event(row, 'created')
        save()
        return redirect(url_for('marketing.content_detail', content_id=row.id))
    selected = request.args.get('campaign_id', '')
    if selected and (not org or not active_campaigns(org.id).filter_by(id=id_value(selected)).first()):
        abort(403)
    return render_template('marketing/content_form.html', org=org, organizations=choices, row=None,
                           campaign_choices=active_campaigns(org.id).all() if org else [],
                           staff=assignees(org.id).all() if org else [],
                           selected_campaign=selected, request_key=str(uuid4()))


@marketing_bp.get('/<int:content_id>')
def content_detail(content_id):
    row = loaded(scoped(Content)).filter_by(id=content_id).first_or_404()
    history = Event.query.filter_by(content_id=row.id).order_by(Event.id.desc()).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=30, error_out=False)
    publication = active_job(row.id)
    attachments = AssetLink.query.filter_by(content_id=row.id, organization_id=row.organization_id).options(
        joinedload(AssetLink.version_file).joinedload(AssetVersion.asset)).order_by(AssetLink.attached_at).all()
    queueable = (P.social_publish in get_current_user_permissions() and row.status in ('approved', 'planned')
                 and publication is None and not attachments and text_ready(row.channel, row.body, row.format, row.asset_url))
    from models import MarketingPublisher
    manual_profiles = MarketingPublisher.query.filter_by(organization_id=row.organization_id, channel=row.channel,
                                                            mode='manual', active=True).order_by(MarketingPublisher.name).all()
    return render_template('marketing/content_detail.html', row=row, history=history, transitions=transitions(row),
                           publication=publication, queueable=queueable, inflight=IN_FLIGHT, copy_key=str(uuid4()), attachments=attachments, manual_profiles=manual_profiles)


@marketing_bp.post('/<int:content_id>/comment')
def content_comment(content_id):
    if not (can_manage() or can_approve()):
        abort(403)
    row = scoped(Content).filter_by(id=content_id).first_or_404()
    event(row, 'comment', text_field('note', 2000, True))
    save()
    return redirect(url_for('marketing.content_detail', content_id=row.id))


@marketing_bp.post('/<int:content_id>/copy')
def content_copy(content_id):
    require_manager()
    original = scoped(Content).filter_by(id=content_id).with_for_update().first_or_404()
    source_campaign = None
    if original.campaign_id:
        source_campaign = active_campaigns(original.organization_id).filter_by(id=original.campaign_id).with_for_update().first()
    row = Content(organization_id=original.organization_id, campaign_id=source_campaign.id if source_campaign else None,
                  title=original.title[:192] + ' (копия)', brief=original.brief, body=original.body,
                  channel=choice('channel', CHANNELS), format=choice('format', FORMATS),
                  asset_url=original.asset_url, request_key=request_key(), created_by=get_current_user().id,
                  created_at=now(), updated_at=now())
    db.session.add(row)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        abort(409)
    copy_links(original, row)
    event(row, 'created_copy', f'Копия материала №{original.id}; требуется собственное согласование.')
    save()
    return redirect(url_for('marketing.content_detail', content_id=row.id))


@marketing_bp.route('/<int:content_id>/edit', methods=['GET', 'POST'])
def content_edit(content_id):
    require_manager()
    query = scoped(Content).filter_by(id=content_id)
    row = (query.with_for_update() if request.method == 'POST' else query).first_or_404()
    if row.status not in ('draft', 'revision'):
        abort(409, description='Для изменения согласованного материала верните его на доработку.')
    if request.method == 'POST':
        require_version(row)
        fields = content_fields(row.organization_id)
        changed = [key for key, value in fields.items() if getattr(row, key) != value]
        if changed:
            for key, value in fields.items():
                setattr(row, key, value)
            row.version += 1
            row.updated_at = now()
            event(row, 'edited')
            save()
        return redirect(url_for('marketing.content_detail', content_id=row.id))
    return render_template('marketing/content_form.html', org=row.organization, row=row,
                           campaign_choices=active_campaigns(row.organization_id).all(), staff=assignees(row.organization_id).all(),
                           selected_campaign=str(row.campaign_id or ''))


@marketing_bp.post('/<int:content_id>/action')
def content_action(content_id):
    row = scoped(Content).filter_by(id=content_id).with_for_update().first_or_404()
    require_version(row)
    action = request.form.get('action', '')
    if action not in transitions(row):
        abort(403)
    allowed = {'csrf_token', 'version', 'action', 'note'}
    if action in ('plan', 'reschedule'):
        allowed.add('planned_at')
    if action == 'publish':
        allowed.add('publication_url')
    if set(request.form) - allowed:
        abort(400)
    note = text_field('note', 2000, required=action in ('revise', 'cancel', 'publish'))
    if action == 'submit':
        if not row.body and not row.asset_url and not has_assets(row.id):
            abort(400, description='Добавьте текст, файл или ссылку на готовый макет.')
        row.status = 'review'
    elif action == 'approve':
        row.status = 'approved'
    elif action == 'revise':
        row.status = 'revision'
    elif action in ('plan', 'reschedule'):
        planned = plan_field()
        if not planned:
            abort(400, description='Укажите дату и время размещения по Москве.')
        row.planned_at = planned
        row.status = 'planned'
        note = f'{planned:%d.%m.%Y %H:%M} МСК' + (f' · {note}' if note else '')
    elif action == 'publish':
        row.publication_url = web_link('publication_url')
        row.published_at = now()
        row.status = 'published'
    elif action == 'cancel':
        row.status = 'cancelled'
    row.updated_at = now()
    row.version += 1
    event(row, action, note)
    save()
    flash('Статус материала обновлён.', 'success')
    return redirect(url_for('marketing.content_detail', content_id=row.id))


@marketing_bp.get('/campaigns')
def campaigns():
    archived = request.args.get('archived') == '1'
    q = request.args.get('q', '').strip()[:100]
    query = scoped(Campaign).filter_by(archived=archived)
    if q:
        query = query.filter(Campaign.name.icontains(q, autoescape=True))
    page = query.options(joinedload(Campaign.organization)).order_by(Campaign.updated_at.desc(), Campaign.id.desc()).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=20, error_out=False)
    numbers = {cid: (total, done) for cid, total, done in scoped(Content).filter(Content.campaign_id.in_([c.id for c in page.items])).with_entities(
        Content.campaign_id, func.count(), func.sum(case((Content.status == 'published', 1), else_=0))).group_by(Content.campaign_id).all()}
    return render_template('marketing/campaigns.html', page=page, numbers=numbers, archived=archived, q=q)


def campaign_fields():
    starts = date_field('starts_on')
    ends = date_field('ends_on')
    if starts and ends and starts > ends:
        abort(400, description='Дата окончания не может быть раньше начала.')
    return {'name': text_field('name', 200, True), 'goal': text_field('goal', 10000),
            'starts_on': starts, 'ends_on': ends}


@marketing_bp.route('/campaigns/new', methods=['GET', 'POST'])
def campaign_create():
    require_manager()
    org, choices = form_org()
    if request.method == 'POST':
        row = Campaign(organization_id=org.id, created_by=get_current_user().id, request_key=request_key(),
                       created_at=now(), updated_at=now(), **campaign_fields())
        db.session.add(row)
        save()
        return redirect(url_for('marketing.index', campaign_id=row.id))
    return render_template('marketing/campaign_form.html', org=org, organizations=choices, row=None, request_key=str(uuid4()))


@marketing_bp.route('/campaigns/<int:campaign_id>/edit', methods=['GET', 'POST'])
def campaign_edit(campaign_id):
    require_manager()
    query = scoped(Campaign).filter_by(id=campaign_id)
    row = (query.with_for_update() if request.method == 'POST' else query).first_or_404()
    if row.archived:
        abort(409)
    if request.method == 'POST':
        require_version(row)
        for key, value in campaign_fields().items():
            setattr(row, key, value)
        row.version += 1
        row.updated_at = now()
        save()
        return redirect(url_for('marketing.campaigns'))
    return render_template('marketing/campaign_form.html', org=row.organization, row=row)


@marketing_bp.post('/campaigns/<int:campaign_id>/archive')
def campaign_archive(campaign_id):
    require_manager()
    row = scoped(Campaign).filter_by(id=campaign_id).with_for_update().first_or_404()
    require_version(row)
    if row.archived or Content.query.filter_by(campaign_id=row.id, organization_id=row.organization_id).filter(Content.status.in_(OPEN)).first():
        abort(409, description='Сначала завершите или отмените незакрытые материалы кампании.')
    row.archived = True
    row.version += 1
    row.updated_at = now()
    save()
    return redirect(url_for('marketing.campaigns', archived=1))
