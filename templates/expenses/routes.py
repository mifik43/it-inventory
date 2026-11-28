import re
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError

from models import InternalExpense, Organization, db
from templates.base.requirements import (get_current_user, get_current_user_permissions,
                                         login_required, module_enabled, permissions_required)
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
    return render_template('expenses/report.html', org=org, orgs=orgs, month=month.strftime('%Y-%m'),
                           rows=rows, totals=totals, total=sum(totals.values()), categories=CATEGORIES,
                           reversed_ids={r.reversal_of for r in rows if r.reversal_of}, money=money,
                           can_manage=P.expenses_manage in get_current_user_permissions(), key=str(uuid4()))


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
    fields = dict(organization_id=org_id, month=month, category=category, description=description,
                  amount_kopecks=cents, created_by=get_current_user().id)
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