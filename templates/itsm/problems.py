"""Staff-only Problem Management preserving independent incident lifecycles."""
from flask import Blueprint, abort, redirect, request, url_for
from sqlalchemy import and_, func
from sqlalchemy.exc import IntegrityError

from models import AuditEvent, Ticket, db
from templates.auth.admin_scope import admin_csrf, lock_admin_changes
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user
from templates.helpdesk.scope import STATUSES, is_staff, visible_tickets
from templates.itsm.common import (
    has_right,
    private_template,
    require,
    scope_ids,
    utcnow,
)
from templates.itsm.knowledge import SENSITIVE
from templates.itsm.problem_models import Problem, ProblemIncident

problems_bp = Blueprint('itsm_problems', __name__, url_prefix='/itsm/problems')
READ, MANAGE, VERIFY = 'itsm_problem_read', 'itsm_problem_manage', 'itsm_problem_verify'
STATES = {'investigating': 'Расследование', 'known_error': 'Известная ошибка', 'resolved': 'Устранено'}
MAX_LINKS = 100


def available():
    return bool(get_current_user() and is_staff() and has_right(READ) and is_module_enabled('itsm')
                and is_module_enabled('helpdesk'))


@problems_bp.before_request
def access():
    require(READ)
    if not is_staff():
        abort(403)
    if not is_module_enabled('helpdesk'):
        abort(404)
    if request.method == 'POST':
        request.max_content_length = min(request.max_content_length or 48 * 1024, 48 * 1024)
        request.max_form_memory_size = min(request.max_form_memory_size or 48 * 1024, 48 * 1024)
        admin_csrf()
        lock_admin_changes()
        require(READ)
        if not is_staff():
            abort(403)


def scoped():
    return Problem.query.filter(Problem.organization_id.in_(scope_ids()))


def ticket_id():
    raw = request.form.get('ticket_id', '')
    if not raw.isascii() or not raw.isdigit() or len(raw) > 10 or int(raw) > 2147483647:
        abort(400)
    return int(raw)


def read_fields():
    fields = {k: request.form.get(k, '').strip() for k in ('title', 'cause', 'workaround', 'prevention')}
    if not 3 <= len(fields['title']) <= 160 or any(len(fields[k]) > 2000 for k in ('cause','workaround','prevention')):
        abort(400, description='Проверьте длину полей.')
    if SENSITIVE.search('\n'.join(fields.values())) or request.form.get('safe_confirmation') != 'yes':
        abort(400, description='Уберите секреты и персональные данные и подтвердите безопасность текста.')
    if any(ord(c) < 32 and c not in '\t\r\n' for v in fields.values() for c in v):
        abort(400)
    return fields


def incidents(problem):
    return db.session.query(ProblemIncident, Ticket.id, Ticket.status, Ticket.created_at,
                            Ticket.resolved_at, Ticket.closed_at).join(Ticket, Ticket.id == ProblemIncident.ticket_id).filter(
        ProblemIncident.problem_id == problem.id, Ticket.organization_id == problem.organization_id).order_by(Ticket.id)


def audit(problem, action):
    user = get_current_user()
    db.session.add(AuditEvent(organization_id=problem.organization_id, actor_id=user.id, actor=user.username,
                              resource='itsm_problem', record_id=problem.id, action=action))


def mutate(problem, action):
    problem.updated_at = utcnow()
    problem.updated_by = get_current_user().id
    problem.version += 1
    audit(problem, action)
    db.session.commit()
    return redirect(url_for('itsm_problems.detail', problem_id=problem.id), 303)


def locked(problem_id):
    p = scoped().filter(Problem.id == problem_id).with_for_update().first_or_404()
    if request.form.get('version') != str(p.version):
        abort(409, description='Запись уже изменена, обновите страницу.')
    return p


def closed(row):
    return bool(row.status == 'closed' and row.resolved_at and row.closed_at and
                row.created_at <= row.resolved_at <= row.closed_at <= utcnow())


def verified(p, links):
    return bool(p.status == 'resolved' and links and all(closed(r) and r.ProblemIncident.verified_closed_at == r.closed_at for r in links)
                and ProblemIncident.query.filter_by(problem_id=p.id).count() == len(links) == p.verified_incident_count)


@problems_bp.get('/')
def index():
    term = request.args.get('q', '').strip()[:100]
    query = scoped()
    if term:
        query = query.filter(Problem.title.icontains(term, autoescape=True))
    page = query.order_by(Problem.updated_at.desc(), Problem.id.desc()).paginate(
        page=max(1, min(100000, request.args.get('page', 1, type=int))), per_page=20, error_out=False)
    # One bounded aggregate for resolved records only; compare current same-org
    # closure evidence, including removed/moved tickets, with the verified snapshot.
    candidates = {p.id: p.verified_incident_count for p in page.items if p.status == 'resolved'}
    verified_ids = set()
    if candidates:
        intact = and_(Ticket.id.is_not(None), Ticket.status == 'closed',
                      Ticket.resolved_at >= Ticket.created_at, Ticket.closed_at >= Ticket.resolved_at,
                      Ticket.closed_at <= utcnow(), Ticket.closed_at == ProblemIncident.verified_closed_at)
        rows = db.session.query(ProblemIncident.problem_id, func.count(ProblemIncident.id),
            func.count(Ticket.id).filter(intact)).join(Problem, Problem.id == ProblemIncident.problem_id).outerjoin(
            Ticket, and_(Ticket.id == ProblemIncident.ticket_id, Ticket.organization_id == Problem.organization_id)
        ).filter(ProblemIncident.problem_id.in_(candidates)).group_by(ProblemIncident.problem_id).all()
        verified_ids = {pid for pid, total, valid in rows if total == valid == candidates[pid] and total > 0}
    return private_template('itsm/problems_index.html', page=page, term=term, states=STATES,
                            verified_ids=verified_ids, can_manage=has_right(MANAGE))


@problems_bp.route('/new', methods=['GET', 'POST'])
def create():
    require(MANAGE)
    if request.method == 'GET':
        initial = request.args.get('ticket_id', type=int)
        if initial is not None:
            if not 1 <= initial <= 2147483647:
                abort(404)
            visible_tickets().filter(Ticket.id == initial).with_entities(Ticket.id).first_or_404()
        return private_template('itsm/problem_form.html', problem=None, initial_ticket=initial, csrf=browser_csrf_token())
    target = visible_tickets().filter(Ticket.id == ticket_id()).first_or_404()
    now = utcnow()
    user = get_current_user()
    p = Problem(organization_id=target.organization_id, **read_fields(), created_by=user.id,
                updated_by=user.id, created_at=now, updated_at=now)
    db.session.add(p)
    try:
        db.session.flush()
        db.session.add(ProblemIncident(problem_id=p.id, ticket_id=target.id, linked_by=user.id, linked_at=now))
        audit(p, 'created')
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Заявка уже связана с другой проблемой.')
    return redirect(url_for('itsm_problems.detail', problem_id=p.id), 303)


@problems_bp.get('/<int:problem_id>')
def detail(problem_id):
    p = scoped().filter_by(id=problem_id).first_or_404()
    links = incidents(p).limit(MAX_LINKS + 1).all()
    return private_template('itsm/problem_detail.html', problem=p, links=links, verified=verified(p, links),
        unavailable=ProblemIncident.query.filter_by(problem_id=p.id).count() - len(links),
        states=STATES, ticket_states=STATUSES, can_manage=has_right(MANAGE), can_verify=has_right(VERIFY), csrf=browser_csrf_token())


@problems_bp.route('/<int:problem_id>/edit', methods=['GET', 'POST'])
def edit(problem_id):
    require(MANAGE)
    if request.method == 'GET':
        return private_template('itsm/problem_form.html', problem=scoped().filter_by(id=problem_id).first_or_404(), csrf=browser_csrf_token())
    p = locked(problem_id)
    if p.status == 'resolved':
        abort(409, description='Сначала верните проблему в расследование.')
    for key, value in read_fields().items():
        setattr(p, key, value)
    p.status = 'investigating'
    return mutate(p, 'edited')


@problems_bp.post('/<int:problem_id>/link')
def link(problem_id):
    require(MANAGE)
    p = locked(problem_id)
    if p.status == 'resolved' or ProblemIncident.query.filter_by(problem_id=p.id).count() >= MAX_LINKS:
        abort(409)
    t = visible_tickets().filter(Ticket.organization_id == p.organization_id, Ticket.id == ticket_id()).first_or_404()
    db.session.add(ProblemIncident(problem_id=p.id, ticket_id=t.id, linked_by=get_current_user().id, linked_at=utcnow()))
    try:
        return mutate(p, 'linked')
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Заявка уже связана с проблемой.')


@problems_bp.post('/<int:problem_id>/unlink')
def unlink(problem_id):
    require(MANAGE)
    p = locked(problem_id)
    if p.status == 'resolved' or ProblemIncident.query.filter_by(problem_id=p.id).count() <= 1:
        abort(409)
    row = incidents(p).filter(Ticket.id == ticket_id()).first_or_404()
    db.session.delete(row.ProblemIncident)
    return mutate(p, 'unlinked')


@problems_bp.post('/<int:problem_id>/remove-unavailable')
def remove_unavailable(problem_id):
    require(MANAGE)
    p = locked(problem_id)
    if p.status == 'resolved' or request.form.get('confirmed') != 'yes':
        abort(409)
    # The current ticket details may be outside the actor's organization. Never
    # read or return those details; remove only already existing orphaned links.
    visible = db.session.query(Ticket.id).filter(Ticket.organization_id == p.organization_id)
    links = ProblemIncident.query.filter(ProblemIncident.problem_id == p.id,
        ProblemIncident.ticket_id.not_in(visible)).all()
    if not links:
        abort(409)
    for link in links:
        db.session.delete(link)
    return mutate(p, 'removed_unavailable')


@problems_bp.post('/<int:problem_id>/transition')
def transition(problem_id):
    action = request.form.get('action')
    require(VERIFY if action == 'resolve' else MANAGE)
    p = locked(problem_id)
    if action == 'known_error' and p.status == 'investigating' and p.cause and p.workaround:
        p.status = 'known_error'
    elif action == 'reopen' and p.status != 'investigating':
        p.status, p.verified_by, p.verified_at, p.verified_incident_count = 'investigating', None, None, None
    elif action == 'resolve' and p.status == 'known_error' and p.cause and p.prevention:
        editor = AuditEvent.query.filter_by(resource='itsm_problem', record_id=p.id,
            organization_id=p.organization_id, actor_id=get_current_user().id).filter(
                AuditEvent.action.in_(('created', 'edited', 'known_error'))).first()
        if request.form.get('confirmed') != 'yes' or editor or get_current_user().id in (p.created_by, p.updated_by):
            abort(403, description='Нужна независимая проверка внедрения профилактики.')
        # Lock only Ticket rows: lock order is problem first, then tickets; ticket
        # editing never mutates the problem record. Reopening later invalidates evidence.
        links = incidents(p).with_for_update(of=Ticket).all()
        if (len(links) < 1 or len(links) != ProblemIncident.query.filter_by(problem_id=p.id).count()
                or not all(closed(r) for r in links)):
            abort(409, description='Закройте все связанные инциденты.')
        for row in links:
            row.ProblemIncident.verified_closed_at = row.closed_at
        p.status, p.verified_by, p.verified_at = 'resolved', get_current_user().id, utcnow()
        p.verified_incident_count = len(links)
    else:
        abort(409, description='Недопустимый переход или отсутствуют обязательные поля.')
    return mutate(p, action)


@problems_bp.app_context_processor
def helpdesk_problem_hint():
    if request.blueprint != 'helpdesk':
        return {}

    def find(ticket):
        if not available() or ticket.organization_id not in scope_ids():
            return None
        return scoped().join(ProblemIncident).filter(ProblemIncident.ticket_id == ticket.id,
                                                    Problem.organization_id == ticket.organization_id).first()
    return {'itsm_problem_for_ticket': find, 'itsm_problem_can_create': lambda: available() and has_right(MANAGE)}
