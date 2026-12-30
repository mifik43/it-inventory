"""Internal, scope-checked solutions. Never copy ticket conversations or attachments."""
import re
import unicodedata

from flask import Blueprint, abort, flash, redirect, request, url_for
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from models import AuditEvent, Ticket, db
from templates.auth.admin_scope import admin_csrf
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user
from templates.helpdesk.scope import is_staff, visible_tickets
from templates.itsm.common import (
    has_right,
    private_template,
    require,
    scope_ids,
    utcnow,
)
from templates.itsm.models import HelpdeskSolution, HelpdeskSolutionReuse

itsm_knowledge_bp = Blueprint('itsm_knowledge', __name__, url_prefix='/itsm/knowledge')
READ = 'itsm_knowledge_read'
MANAGE = 'itsm_knowledge_manage'
APPROVE = 'itsm_knowledge_approve'
STATES = {'draft': 'Черновик', 'published': 'Одобрено', 'retired': 'Снято'}
MAX_CANDIDATES = 160
STOP = {'это', 'как', 'для', 'при', 'что', 'или', 'нет', 'есть', 'был', 'была', 'the', 'and', 'for', 'with'}
# Best-effort rejection of obvious secrets, not a DLP guarantee. The internal
# audience and explicit author/reviewer attestations remain mandatory.
SENSITIVE = re.compile(
    r'-----BEGIN [^-\n]{0,40}PRIVATE KEY-----|\bbearer\s+\S+|https?://[^\s/@:]+:[^\s/@]+@|'
    r'\b(?:password|passwd|secret|api[_ -]?key|token|пароль|токен|секрет|ключ доступа)\s*[:=]\s*\S+|'
    r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b',
    re.IGNORECASE,
)


def available():
    return bool(get_current_user() and is_staff() and has_right(READ) and
                is_module_enabled('helpdesk') and is_module_enabled('itsm'))


@itsm_knowledge_bp.before_request
def access():
    require(READ)
    if not is_staff():
        abort(403)
    if not is_module_enabled('helpdesk'):
        abort(404)
    if request.method == 'POST':
        request.max_content_length = min(request.max_content_length or 48 * 1024, 48 * 1024)
        request.max_form_memory_size = min(request.max_form_memory_size or 48 * 1024, 48 * 1024)
        if request.content_length is not None and request.content_length > 48 * 1024:
            abort(413)
        admin_csrf()
        from templates.auth.admin_scope import lock_admin_changes
        lock_admin_changes()
        require(READ)
        if not is_staff():
            abort(403)


def terms(value, limit=12):
    result = []
    for token in re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', value).casefold()):
        if 3 <= len(token) <= 64 and token not in STOP and token not in result:
            result.append(token)
            if len(result) == limit:
                break
    return result


def _query(ids):
    return HelpdeskSolution.query.join(Ticket, and_(Ticket.id == HelpdeskSolution.source_ticket_id,
                                                    Ticket.organization_id == HelpdeskSolution.organization_id)).filter(
        HelpdeskSolution.organization_id.in_(ids))


def _verified(query):
    return query.filter(
        HelpdeskSolution.status == 'published', Ticket.status == 'closed',
        Ticket.closed_at.is_not(None), Ticket.resolved_at.is_not(None),
        Ticket.resolved_at >= Ticket.created_at, Ticket.closed_at >= Ticket.resolved_at,
        Ticket.closed_at <= utcnow(), Ticket.closed_at == HelpdeskSolution.verified_closed_at,
    )


def _moderates():
    return has_right(MANAGE) or has_right(APPROVE)


def _records():
    query = _query(scope_ids())
    return query if _moderates() else _verified(query)


def find_solutions(organization_id, text, *, exclude_ticket=None, limit=5):
    """Only acknowledged same-org publications from the current verified closure."""
    if not available() or organization_id not in scope_ids():
        return []
    tokens = terms((text or '')[:200])
    if not tokens:
        return []
    query = _verified(_query({organization_id}))
    if exclude_ticket is not None:
        query = query.filter(HelpdeskSolution.source_ticket_id != exclude_ticket)
    query = query.filter(or_(*(
        column.icontains(token, autoescape=True)
        for token in tokens for column in (HelpdeskSolution.title, HelpdeskSolution.keywords)
    )))
    wanted = set(tokens)
    scored = []
    for row in query.order_by(HelpdeskSolution.updated_at.desc(), HelpdeskSolution.id.desc()).limit(MAX_CANDIDATES):
        match = wanted.intersection(terms(row.title + ' ' + row.keywords, 80))
        # One exact meaningful lexical match is enough for a suggestion, not proof.
        if match:
            scored.append((len(match), row.id, row))
    return [row for _, _, row in sorted(scored, key=lambda val: (-val[0], -val[1]))[:max(0, min(10, limit))]]


def ticket_hints(ticket):
    if not available() or ticket.organization_id not in scope_ids():
        return {}
    # The unique relation belongs to the already visible ticket. Inspect only
    # references when checking for a conflict, never another organization's
    # solution content. Its title and revision require the same scope/published
    # policy as the solution detail page.
    own = HelpdeskSolution.query.filter_by(source_ticket_id=ticket.id).with_entities(
        HelpdeskSolution.id, HelpdeskSolution.organization_id).first()
    reuse = HelpdeskSolutionReuse.query.filter_by(ticket_id=ticket.id).with_entities(
        HelpdeskSolutionReuse.solution_id, HelpdeskSolutionReuse.organization_id,
        HelpdeskSolutionReuse.solution_version, HelpdeskSolutionReuse.verified_closed_at).first() if not own else None
    ref = own or reuse
    manage = has_right(MANAGE)
    moderates = _moderates()
    closed = _valid_closure(ticket)
    linked = None
    if ref and ref.organization_id == ticket.organization_id:
        ident = own.id if own else reuse.solution_id
        query = _query({ticket.organization_id}).filter(HelpdeskSolution.id == ident)
        row = (query if moderates else _verified(query)).options(load_only(
            HelpdeskSolution.id, HelpdeskSolution.title, HelpdeskSolution.status, HelpdeskSolution.version)).first()
        if row:
            approved = not moderates or _verified(query).with_entities(HelpdeskSolution.id).first() is not None
            current = bool(reuse and approved and closed and reuse.solution_version == row.version
                           and reuse.verified_closed_at == ticket.closed_at)
            linked = {'row': row, 'own': bool(own), 'approved': approved, 'current': current,
                      'can_reconfirm': bool(reuse and manage and closed and approved and not current)}
    # Suggestions remain reference-only once a ticket is linked. A stale
    # existing relation is available for explicit reconfirmation regardless
    # of whether its new approved title still matches the lexical search.
    solutions = find_solutions(ticket.organization_id, ticket.title, exclude_ticket=ticket.id)
    if linked:
        solutions = [row for row in solutions if row.id != linked['row'].id]
    can_create = manage and closed and not ref
    return {'solutions': solutions, 'linked': linked, 'link_unavailable': bool(ref and moderates and not linked),
            'can_create': can_create,
            'csrf': browser_csrf_token() if can_create or (linked and linked['can_reconfirm']) else None}


@itsm_knowledge_bp.app_context_processor
def helpdesk_hints():
    if request.blueprint != 'helpdesk':
        return {}
    return {'itsm_knowledge_available': available, 'itsm_ticket_hints': ticket_hints}


def _source(ticket_id, *, lock=False):
    # Load only the closed-ticket evidence, never its body/contact/resolution/events.
    query = visible_tickets().filter(Ticket.id == ticket_id).options(load_only(
        Ticket.id, Ticket.organization_id, Ticket.status, Ticket.created_at,
        Ticket.resolved_at, Ticket.closed_at,
    ))
    if lock:
        query = query.with_for_update()
    return query.first_or_404()


def _valid_closure(ticket):
    return bool(ticket.status == 'closed' and ticket.closed_at is not None and ticket.resolved_at is not None
                and ticket.created_at <= ticket.resolved_at <= ticket.closed_at <= utcnow())


def _closed(ticket):
    if not _valid_closure(ticket):
        abort(409, description='Нужна фактически закрытая заявка. После возврата в работу одобрение нужно повторить.')


def _values():
    title = request.form.get('title', '').strip()
    keywords = request.form.get('keywords', '').strip()
    body = request.form.get('solution', '').strip()
    if not (3 <= len(title) <= 160 and 1 <= len(keywords) <= 240 and 10 <= len(body) <= 5000):
        abort(400, description='Проверьте длину темы, ключевых слов и решения.')
    if not terms(title + ' ' + keywords) or not terms(keywords):
        abort(400, description='Укажите содержательные ключевые слова.')
    if any(ord(ch) < 32 and ch not in '\n\r\t' for ch in title + keywords + body):
        abort(400, description='Недопустимый формат текста.')
    if SENSITIVE.search(title + '\n' + keywords + '\n' + body):
        abort(400, description='Уберите пароли, токены и другие учётные данные.')
    if request.form.get('safe_confirmation') != 'yes':
        abort(400, description='Подтвердите отсутствие персональных данных, секретов и закрытой переписки.')
    return {'title': title, 'keywords': keywords, 'solution': body}


def _audit(row, action):
    user = get_current_user()
    db.session.add(AuditEvent(organization_id=row.organization_id, actor_id=user.id,
                              actor=user.username, resource='itsm_solution', record_id=row.id, action=action))


def _lock_solution(solution_id):
    # Match the ticket workflow's lock ordering: ticket first, solution second.
    record = _query(scope_ids()).filter(HelpdeskSolution.id == solution_id).with_entities(
        HelpdeskSolution.source_ticket_id).first_or_404()
    ticket = _source(record.source_ticket_id, lock=True)
    row = HelpdeskSolution.query.filter_by(id=solution_id, source_ticket_id=ticket.id,
                                            organization_id=ticket.organization_id).with_for_update().first_or_404()
    version = request.form.get('version', '')
    if not version.isascii() or not version.isdigit() or len(version) > 10 or int(version) != row.version:
        abort(409, description='Запись изменена. Обновите страницу.')
    return row, ticket


def _contributed(row, actor_id=None):
    actor_id = actor_id or get_current_user().id
    if actor_id in (row.created_by, row.updated_by):
        return True
    return AuditEvent.query.filter(AuditEvent.organization_id == row.organization_id,
        AuditEvent.resource == 'itsm_solution', AuditEvent.record_id == row.id,
        AuditEvent.actor_id == actor_id, AuditEvent.action.in_(('draft_created', 'draft_edited'))).first() is not None


def _clear_review(row, status):
    row.status = status
    row.approved_by = row.approved_at = row.verified_closed_at = None


def _save(row, action):
    row.updated_at = utcnow()
    row.updated_by = get_current_user().id
    row.version += 1
    _audit(row, action)
    db.session.commit()


@itsm_knowledge_bp.get('/')
def index():
    term = request.args.get('q', '').strip()[:100]
    status = request.args.get('status', 'all' if _moderates() else 'published')
    if status not in (*STATES, 'all') or (status != 'published' and not _moderates()):
        abort(400)
    query = _records()
    if status == 'published':
        query = _verified(query)
    elif status != 'all':
        query = query.filter(HelpdeskSolution.status == status)
    if term:
        query = query.filter(or_(HelpdeskSolution.title.icontains(term, autoescape=True),
                                 HelpdeskSolution.keywords.icontains(term, autoescape=True)))
    page = query.order_by(HelpdeskSolution.updated_at.desc(), HelpdeskSolution.id.desc()).paginate(
        page=max(1, min(100000, request.args.get('page', 1, type=int))), per_page=20, error_out=False)
    return private_template('itsm/knowledge_index.html', page=page, term=term, status=status,
                            states=STATES, moderates=_moderates())


@itsm_knowledge_bp.get('/<int:solution_id>')
def detail(solution_id):
    row = _records().filter(HelpdeskSolution.id == solution_id).first_or_404()
    verified = bool(_verified(_query({row.organization_id})).filter(HelpdeskSolution.id == row.id).first())
    reused = HelpdeskSolutionReuse.query.join(Ticket, and_(Ticket.id == HelpdeskSolutionReuse.ticket_id,
        Ticket.organization_id == HelpdeskSolutionReuse.organization_id)).filter(
        HelpdeskSolutionReuse.organization_id == row.organization_id, HelpdeskSolutionReuse.solution_id == row.id,
        HelpdeskSolutionReuse.solution_version == row.version, Ticket.status == 'closed',
        Ticket.closed_at == HelpdeskSolutionReuse.verified_closed_at, Ticket.resolved_at >= Ticket.created_at,
        Ticket.closed_at >= Ticket.resolved_at, Ticket.closed_at <= utcnow()).count() if verified else 0
    return private_template('itsm/knowledge_detail.html', row=row, verified=verified, reused=reused,
                            state=STATES[row.status], can_manage=has_right(MANAGE),
                            can_approve=has_right(APPROVE) and not _contributed(row), can_retire=_moderates(), csrf=browser_csrf_token())


@itsm_knowledge_bp.route('/from-ticket/<int:ticket_id>', methods=['GET', 'POST'])
def create(ticket_id):
    require(MANAGE)
    ticket = _source(ticket_id, lock=request.method == 'POST')
    _closed(ticket)
    existing = _query({ticket.organization_id}).filter(HelpdeskSolution.source_ticket_id == ticket.id).first()
    if existing:
        return redirect(url_for('itsm_knowledge.detail', solution_id=existing.id), 303)
    # The uniqueness rule also covers historical references after a ticket's
    # organization changes. Do not create a second relation or reveal its owner.
    existing_ref = HelpdeskSolution.query.filter_by(source_ticket_id=ticket.id).with_entities(
        HelpdeskSolution.id).first()
    reuse = HelpdeskSolutionReuse.query.filter_by(ticket_id=ticket.id).with_entities(HelpdeskSolutionReuse.id).first()
    if existing_ref or reuse:
        abort(409, description='У заявки уже существует решение или связь. Откройте карточку заявки.')
    if request.method == 'GET':
        return private_template('itsm/knowledge_form.html', row=None, ticket_id=ticket.id, csrf=browser_csrf_token())
    user = get_current_user()
    now = utcnow()
    row = HelpdeskSolution(organization_id=ticket.organization_id, source_ticket_id=ticket.id, **_values(),
                           created_at=now, updated_at=now, created_by=user.id, updated_by=user.id)
    db.session.add(row)
    try:
        db.session.flush()
        _audit(row, 'draft_created')
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Запись уже существует. Обновите страницу.')
    return redirect(url_for('itsm_knowledge.detail', solution_id=row.id), 303)


@itsm_knowledge_bp.route('/<int:solution_id>/edit', methods=['GET', 'POST'])
def edit(solution_id):
    require(MANAGE)
    if request.method == 'GET':
        row = _records().filter(HelpdeskSolution.id == solution_id).first_or_404()
        return private_template('itsm/knowledge_form.html', row=row, ticket_id=row.source_ticket_id,
                                csrf=browser_csrf_token())
    row, _ = _lock_solution(solution_id)
    for name, value in _values().items():
        setattr(row, name, value)
    _clear_review(row, 'draft')
    _save(row, 'draft_edited')
    return redirect(url_for('itsm_knowledge.detail', solution_id=row.id), 303)


@itsm_knowledge_bp.post('/<int:solution_id>/approve')
def approve(solution_id):
    require(APPROVE)
    row, ticket = _lock_solution(solution_id)
    _closed(ticket)
    if row.status != 'draft':
        abort(409)
    if _contributed(row):
        abort(403, description='Автор или редактор решения не может его одобрить.')
    if request.form.get('confirmed') != 'yes' or SENSITIVE.search(row.title + '\n' + row.keywords + '\n' + row.solution):
        abort(400, description='Подтвердите проверку решения и отсутствие секретов.')
    row.status = 'published'
    row.approved_by = get_current_user().id
    row.approved_at = utcnow()
    row.verified_closed_at = ticket.closed_at
    _save(row, 'published')
    flash('Решение проверено и доступно в подсказках сотрудников поддержки.', 'success')
    return redirect(url_for('itsm_knowledge.detail', solution_id=row.id), 303)


@itsm_knowledge_bp.post('/<int:solution_id>/retire')
def retire(solution_id):
    if not _moderates():
        abort(403)
    row, _ = _lock_solution(solution_id)
    if row.status == 'retired':
        abort(409)
    _clear_review(row, 'retired')
    _save(row, 'retired')
    return redirect(url_for('itsm_knowledge.detail', solution_id=row.id), 303)


@itsm_knowledge_bp.post('/<int:solution_id>/reuse/<int:ticket_id>')
def reuse(solution_id, ticket_id):
    require(MANAGE)
    if request.form.get('confirmed') != 'yes':
        abort(400, description='Подтвердите проверенное устранение проблемы этим способом.')
    record = _query(scope_ids()).filter(HelpdeskSolution.id == solution_id).with_entities(
        HelpdeskSolution.source_ticket_id).first_or_404()
    if record.source_ticket_id == ticket_id:
        abort(409)
    # Stable ordering of ticket locks; closure and draft creation also lock the ticket.
    tickets = {t.id: t for t in visible_tickets().filter(
        Ticket.id.in_([record.source_ticket_id, ticket_id])).options(load_only(
        Ticket.id, Ticket.organization_id, Ticket.status, Ticket.created_at, Ticket.resolved_at,
        Ticket.closed_at)).order_by(Ticket.id).with_for_update().all()}
    if len(tickets) != 2 or tickets[ticket_id].organization_id != tickets[record.source_ticket_id].organization_id:
        abort(404)
    source, target = tickets[record.source_ticket_id], tickets[ticket_id]
    _closed(source)
    _closed(target)
    row = HelpdeskSolution.query.filter_by(id=solution_id, organization_id=target.organization_id,
        source_ticket_id=source.id).with_for_update().first_or_404()
    if (row.status != 'published' or row.verified_closed_at != source.closed_at
            or request.form.get('version') != str(row.version)):
        abort(409, description='Решение больше не одобрено в этой редакции.')
    if HelpdeskSolution.query.filter_by(source_ticket_id=target.id).first():
        abort(409, description='У заявки уже есть собственное решение.')
    link = HelpdeskSolutionReuse.query.filter_by(ticket_id=target.id).with_for_update().first()
    if link:
        if link.organization_id != target.organization_id or link.solution_id != row.id:
            abort(409, description='У заявки уже есть связь с другим решением.')
        if link.solution_version == row.version and link.verified_closed_at == target.closed_at:
            return redirect(url_for('itsm_knowledge.detail', solution_id=row.id), 303)
    else:
        link = HelpdeskSolutionReuse(organization_id=target.organization_id, ticket_id=target.id,
                                     solution_id=row.id)
        db.session.add(link)
    link.solution_version = row.version
    link.verified_closed_at = target.closed_at
    link.linked_at = utcnow()
    link.linked_by = get_current_user().id
    _audit(row, 'reused')
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Связь уже была изменена. Обновите страницу.')
    return redirect(url_for('itsm_knowledge.detail', solution_id=row.id), 303)
