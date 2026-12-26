import hmac
import re
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from flask import (
    Blueprint,
    abort,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from models import (
    InternalExpense,
    ITBudgetRevision,
    ITPurchase,
    ITPurchaseEvent,
    Organization,
    PurchaseReceipt,
    db,
)
from templates.auth.session_security import browser_csrf_token
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    login_required,
    module_enabled,
    permissions_required,
)
from templates.expenses.receipts import (
    OPEN_RECEIPT,
    make_receipt,
    purchase_receipt_context,
    receipt_form_context,
    receipt_kinds,
)
from templates.roles.permissions import Permissions as P

expenses_bp = Blueprint('expenses', __name__, url_prefix='/expenses')
CATEGORIES = {'telecom': 'Связь', 'software': 'ПО', 'hardware': 'Оборудование'}


def org_scope():
    query = Organization.query
    if P.organizations_manage_all not in get_current_user_permissions():
        query = query.filter(Organization.id == get_current_user().organization_id)
    return query


def period(value):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}', value):
        abort(400, 'Неверный месяц')
    try:
        return date.fromisoformat(value + '-01')
    except ValueError:
        abort(400, 'Неверный месяц')


def money(kopecks):
    return f'{Decimal(kopecks) / 100:,.2f}'.replace(',', ' ').replace('.', ',')


def back(row):
    return redirect(url_for('expenses.report', month=row.month.strftime('%Y-%m'), org=row.organization_id), 303)


@expenses_bp.get('/')
@login_required
@permissions_required([P.expenses_view, P.expenses_manage])
@module_enabled('expenses')
def report():
    month = period(request.args.get('month', date.today().strftime('%Y-%m')))
    orgs = org_scope().order_by(Organization.name, Organization.id).all()
    org_id = request.args.get('org')
    org = next((o for o in orgs if str(o.id) == org_id), None) if org_id else next(iter(orgs), None)
    if org_id and not org:
        abort(404)
    totals = dict.fromkeys(CATEGORIES, 0)
    rows = []
    if org:
        rows = InternalExpense.query.filter_by(organization_id=org.id, month=month).order_by(InternalExpense.id.desc()).all()
        for row in rows:
            totals[row.category] += row.amount_kopecks
    summary = plan_summary(org.id, month, totals) if org else {}
    response = make_response(render_template('expenses/report.html', org=org, orgs=orgs, month=month.strftime('%Y-%m'),
                           rows=rows, totals=totals, total=sum(totals.values()), categories=CATEGORIES,
                           reversed_ids={r.reversal_of for r in rows if r.reversal_of}, money=money,
                           can_manage=P.expenses_manage in get_current_user_permissions(), key=str(uuid4()),
                           summary=summary, csrf=browser_csrf_token()))
    response.cache_control.no_store = True
    return response


@expenses_bp.post('/<int:org_id>/add')
@login_required
@permissions_required([P.expenses_manage])
@module_enabled('expenses')
def add(org_id):
    org_scope().filter_by(id=org_id).first_or_404()
    form = request.form
    month = period(form.get('month', ''))
    category, description = form.get('category'), form.get('description', '').strip()
    amount = form.get('amount', '').strip().replace(',', '.')
    if category not in CATEGORIES or not 1 <= len(description) <= 250 or not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,2})?', amount):
        abort(400, 'Проверьте категорию, сумму и основание расхода')
    cents = int(Decimal(amount) * 100)
    if cents <= 0:
        abort(400, 'Сумма должна быть положительной')
    try:
        key = str(UUID(form.get('key', '')))
    except ValueError:
        abort(400, 'Обновите форму расхода')
    fields = {'organization_id': org_id, 'month': month, 'category': category, 'description': description,
                  'amount_kopecks': cents, 'created_by': get_current_user().id}
    row = InternalExpense(request_key=key, **fields)
    db.session.add(row)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        row = InternalExpense.query.filter_by(request_key=key, **fields).first()
        if row is None:
            abort(409, 'Форма устарела. Обновите страницу.')
    flash('Расход учтён.', 'success')
    return back(row)


@expenses_bp.post('/<int:org_id>/<int:entry_id>/reverse')
@login_required
@permissions_required([P.expenses_manage])
@module_enabled('expenses')
def reverse(org_id, entry_id):
    org_scope().filter_by(id=org_id).first_or_404()
    row = InternalExpense.query.filter_by(id=entry_id, organization_id=org_id, reversal_of=None).first_or_404()
    reversal = InternalExpense(organization_id=org_id, month=row.month, category=row.category,
                               amount_kopecks=-row.amount_kopecks, description=f'Сторно записи №{row.id}',
                               created_by=get_current_user().id, reversal_of=row.id, request_key=str(uuid4()))
    db.session.add(reversal)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if not InternalExpense.query.filter_by(reversal_of=entry_id).first():
            raise
    flash('Расход сторнирован.', 'success')
    return back(row)

# Planning is deliberately separate from actual expenses, with no external orders or payments.
STATUSES = {'planned': 'Запланировано', 'approved': 'Согласовано', 'ordered': 'Заказано',
            'received': 'Получено', 'posted': 'Учтено в расходах', 'cancelled': 'Отменено'}
TRANSITIONS = {'planned': ('approved', 'cancelled'), 'approved': ('ordered', 'cancelled'),
               'ordered': ('received', 'cancelled'), 'received': ('posted', 'cancelled')}
COMMITTED = ('approved', 'ordered', 'received')


def check_form(allowed):
    token = request.form.get('csrf_token', '')
    if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
        abort(403, 'Обновите страницу и повторите действие')
    if set(request.form) - set(allowed) - {'csrf_token'} or request.files or any(
            len(request.form.getlist(k)) != 1 for k in request.form):
        abort(400)


def amount_kopecks(value, *, zero=False):
    normalized = value.strip().replace(',', '.')
    if not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,2})?', normalized):
        abort(400, 'Укажите сумму в рублях с точностью до копейки')
    amount = int(Decimal(normalized) * 100)
    if not zero and amount <= 0:
        abort(400, 'Сумма должна быть положительной')
    return amount


def field(name, maximum, *, required=True):
    value = request.form.get(name, '').strip()
    if len(value) > maximum or (required and not value) or '\x00' in value:
        abort(400, 'Проверьте заполненные поля')
    return value


def latest_limits(org_id, month):
    ids = db.session.query(func.max(ITBudgetRevision.version).label('version'), ITBudgetRevision.category).filter_by(
        organization_id=org_id, month=month).group_by(ITBudgetRevision.category).subquery()
    rows = ITBudgetRevision.query.filter_by(organization_id=org_id, month=month).join(
        ids, (ITBudgetRevision.version == ids.c.version) & (ITBudgetRevision.category == ids.c.category)).all()
    return {row.category: row for row in rows}


def plan_summary(org_id, month, actual):
    limits = latest_limits(org_id, month)
    sums = db.session.query(ITPurchase.category, ITPurchase.status, func.sum(ITPurchase.planned_kopecks)).filter(
        ITPurchase.organization_id == org_id, ITPurchase.month == month,
        ITPurchase.status.in_(('planned', *COMMITTED))).group_by(ITPurchase.category, ITPurchase.status).all()
    rows = {category: {'limit': limits.get(category), 'planned': 0, 'committed': 0, 'actual': actual[category]}
            for category in CATEGORIES}
    for category, status, value in sums:
        rows[category]['planned' if status == 'planned' else 'committed'] += int(value)
    for row in rows.values():
        row['forecast'] = row['actual'] + row['committed']
        row['remaining'] = row['limit'].limit_kopecks - row['forecast'] if row['limit'] else None
    return rows


def render_private(template, **context):
    response = make_response(render_template(template, **context))
    response.cache_control.no_store = True
    return response


@expenses_bp.post('/<int:org_id>/budget')
@login_required
@permissions_required(P.expenses_manage)
@module_enabled('expenses')
def set_budget(org_id):
    org_scope().filter_by(id=org_id).first_or_404()
    check_form({'month', 'category', 'amount', 'version', 'reason'})
    month = period(request.form.get('month', ''))
    category = request.form.get('category')
    if category not in CATEGORIES:
        abort(400)
    limit = amount_kopecks(request.form.get('amount', ''), zero=True)
    reason = field('reason', 250)
    previous = ITBudgetRevision.query.filter_by(organization_id=org_id, month=month, category=category).order_by(
        ITBudgetRevision.version.desc()).first()
    version = previous.version if previous else 0
    if request.form.get('version') != str(version):
        abort(409, 'Лимит уже изменён. Обновите страницу.')
    if not previous or previous.limit_kopecks != limit:
        db.session.add(ITBudgetRevision(organization_id=org_id, month=month, category=category,
                                        version=version + 1, limit_kopecks=limit, reason=reason,
                                        actor_id=get_current_user().id))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            abort(409, 'Лимит уже изменён. Обновите страницу.')
        flash('Лимит сохранён.', 'success')
    return redirect(url_for('expenses.report', org=org_id, month=month.strftime('%Y-%m')), 303)


@expenses_bp.get('/<int:org_id>/budget/history')
@login_required
@permissions_required([P.expenses_view, P.expenses_manage])
@module_enabled('expenses')
def budget_history(org_id):
    org = org_scope().filter_by(id=org_id).first_or_404()
    month = period(request.args.get('month', date.today().strftime('%Y-%m')))
    pagination = ITBudgetRevision.query.filter_by(organization_id=org_id, month=month).order_by(
        ITBudgetRevision.id.desc()).paginate(page=max(1, request.args.get('page', 1, type=int)), per_page=30, error_out=False)
    return render_private('expenses/budget_history.html', org=org, month=month.strftime('%Y-%m'),
                          pagination=pagination, money=money, categories=CATEGORIES)


@expenses_bp.get('/<int:org_id>/purchases')
@login_required
@permissions_required([P.expenses_view, P.expenses_manage])
@module_enabled('expenses')
def purchases(org_id):
    org = org_scope().filter_by(id=org_id).first_or_404()
    month = period(request.args.get('month', date.today().strftime('%Y-%m')))
    status = request.args.get('status', '')
    if status and status not in STATUSES:
        abort(400)
    query = ITPurchase.query.filter_by(organization_id=org_id, month=month)
    if status:
        query = query.filter_by(status=status)
    pagination = query.order_by(ITPurchase.id.desc()).paginate(page=max(1, request.args.get('page', 1, type=int)),
                                                               per_page=30, error_out=False)
    return render_private('expenses/purchases.html', org=org, month=month.strftime('%Y-%m'), status=status,
                          statuses=STATUSES, pagination=pagination, categories=CATEGORIES, money=money,
                          can_manage=P.expenses_manage in get_current_user_permissions(), csrf=browser_csrf_token(),
                          key=str(uuid4()))


@expenses_bp.post('/<int:org_id>/purchases/add')
@login_required
@permissions_required(P.expenses_manage)
@module_enabled('expenses')
def purchase_add(org_id):
    org_scope().filter_by(id=org_id).first_or_404()
    check_form({'month', 'category', 'title', 'supplier', 'amount', 'key', 'reason'})
    month = period(request.form.get('month', ''))
    category = request.form.get('category')
    if category not in CATEGORIES:
        abort(400)
    try:
        key = str(UUID(request.form.get('key', '')))
    except ValueError:
        abort(400, 'Обновите форму')
    fields = {'organization_id': org_id, 'month': month, 'category': category, 'title': field('title', 200),
                  'supplier': field('supplier', 200, required=False), 'planned_kopecks': amount_kopecks(request.form.get('amount', '')),
                  'created_by': get_current_user().id}
    reason = field('reason', 250)
    row = ITPurchase(request_key=key, **fields)
    db.session.add(row)
    try:
        db.session.flush()
        db.session.add(ITPurchaseEvent(purchase_id=row.id, version=1, status='planned', reason=reason,
                                       actor_id=get_current_user().id))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        row = ITPurchase.query.filter_by(request_key=key, **fields).first()
        if row is None or not ITPurchaseEvent.query.filter_by(purchase_id=row.id, version=1, reason=reason).first():
            abort(409, 'Форма устарела. Обновите страницу.')
    flash('Закупка добавлена в план.', 'success')
    return redirect(url_for('expenses.purchase_detail', org_id=org_id, purchase_id=row.id), 303)


@expenses_bp.get('/<int:org_id>/purchases/<int:purchase_id>')
@login_required
@permissions_required([P.expenses_view, P.expenses_manage])
@module_enabled('expenses')
def purchase_detail(org_id, purchase_id):
    org = org_scope().filter_by(id=org_id).first_or_404()
    row = ITPurchase.query.filter_by(organization_id=org_id, id=purchase_id).first_or_404()
    events = ITPurchaseEvent.query.filter_by(purchase_id=row.id).order_by(ITPurchaseEvent.version.desc()).all()
    expense = InternalExpense.query.filter_by(id=row.expense_id, organization_id=org_id).first() if row.expense_id else None
    reversed_ = bool(expense and InternalExpense.query.filter_by(organization_id=org_id, reversal_of=expense.id).first())
    actual = dict(db.session.query(InternalExpense.category, func.sum(InternalExpense.amount_kopecks)).filter_by(
        organization_id=org_id, month=row.month).group_by(InternalExpense.category).all())
    budget = plan_summary(org_id, row.month, {category: int(actual.get(category, 0)) for category in CATEGORIES})[row.category]
    projected = budget['forecast'] + (row.planned_kopecks if row.status == 'planned' else 0)
    over_limit = max(0, projected - budget['limit'].limit_kopecks) if budget['limit'] else None
    return render_private('expenses/purchase_detail.html', org=org, row=row, events=events, statuses=STATUSES,
                          transitions=TRANSITIONS.get(row.status, ()), expense=expense, reversed_=reversed_,
                          categories=CATEGORIES, money=money, can_manage=P.expenses_manage in get_current_user_permissions(),
                          csrf=browser_csrf_token(), budget=budget, projected=projected, over_limit=over_limit,
                          has_receipts=PurchaseReceipt.query.filter_by(purchase_id=row.id, organization_id=org_id).first() is not None,
                          **purchase_receipt_context(row))


@expenses_bp.post('/<int:org_id>/purchases/<int:purchase_id>/transition')
@login_required
@permissions_required(P.expenses_manage)
@module_enabled('expenses')
def purchase_transition(org_id, purchase_id):
    org_scope().filter_by(id=org_id).first_or_404()
    check_form({'version', 'status', 'reason', 'actual_month', 'actual_amount'})
    row = ITPurchase.query.filter_by(organization_id=org_id, id=purchase_id).with_for_update().first_or_404()
    if request.form.get('version') != str(row.version):
        abort(409, 'Закупка уже изменилась. Обновите страницу.')
    status = request.form.get('status')
    if status not in TRANSITIONS.get(row.status, ()):
        abort(400, 'Недопустимый переход')
    if status == 'cancelled' and PurchaseReceipt.query.filter_by(purchase_id=row.id, organization_id=org_id).first():
        abort(409, 'Закупка имеет приёмку на склад. Отмена не удаляет физические операции; сохраните историю.')
    reason = field('reason', 250)
    if status == 'posted':
        month = period(request.form.get('actual_month', ''))
        amount = amount_kopecks(request.form.get('actual_amount', ''))
    elif 'actual_month' in request.form or 'actual_amount' in request.form:
        abort(400)
    # The versioned history is unique, so even on SQLite concurrent submissions
    # cannot create two expenses. PostgreSQL also locks the purchase row.
    old_version = row.version
    try:
        if status == 'posted':
            expense = InternalExpense(organization_id=org_id, month=month, category=row.category,
                                      amount_kopecks=amount, description=f'Закупка №{row.id}: {row.title}',
                                      created_by=get_current_user().id, request_key=str(uuid4()))
            db.session.add(expense)
            db.session.flush()
            row.expense_id = expense.id
        row.status = status
        row.version = old_version + 1
        db.session.add(ITPurchaseEvent(purchase_id=row.id, version=row.version, status=status,
                                       reason=reason, actor_id=get_current_user().id))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, 'Закупка уже изменилась. Обновите страницу.')
    flash('Статус закупки обновлён.', 'success')
    return redirect(url_for('expenses.purchase_detail', org_id=org_id, purchase_id=purchase_id), 303)


@expenses_bp.route('/<int:org_id>/purchases/<int:purchase_id>/receipt/<kind>', methods=['GET', 'POST'])
@login_required
@permissions_required([P.expenses_view, P.expenses_manage])
@module_enabled('expenses')
def purchase_receipt(org_id, purchase_id, kind):
    org_scope().filter_by(id=org_id).first_or_404()
    if kind not in receipt_kinds(org_id):
        abort(403)
    query = ITPurchase.query.filter_by(organization_id=org_id, id=purchase_id)
    row = (query.with_for_update() if request.method == 'POST' else query).first_or_404()
    if row.category != 'hardware' or row.status not in OPEN_RECEIPT:
        abort(409, 'Приёмка доступна для закупки оборудования после заказа.')
    if request.method == 'POST':
        make_receipt(row, kind, check_form)
        return redirect(url_for('expenses.purchase_detail', org_id=org_id, purchase_id=purchase_id), 303)
    return render_private('expenses/receipt.html', csrf=browser_csrf_token(), **receipt_form_context(row, kind))
