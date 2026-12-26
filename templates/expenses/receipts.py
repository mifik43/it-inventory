"""Physical receipts linked to the financial plan, with independent module rights."""
import hashlib
import json
from uuid import UUID, uuid4

from flask import abort, current_app, flash, request
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import Device, ITPurchase, PurchaseReceipt, StockItem, StockMovement, db
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P
from templates.warehouse.operations import (
    CATEGORIES,
    adjust_balance,
    create_stock_item,
    quantity,
    receive_device,
)
from templates.warehouse.scope import can_move_devices, can_view_devices, org_ids

OPEN_RECEIPT = ('ordered', 'received', 'posted')
KINDS = {'device': 'Новая техника', 'new_item': 'Новый расходник', 'item': 'Пополнение остатка',
         'link': 'Связать существующий приход'}
FIELDS = {'device': {'name', 'type', 'model', 'serial_number', 'location', 'note'},
          'new_item': {'name', 'category', 'unit', 'quantity', 'minimum', 'note'},
          'item': {'item_id', 'quantity', 'note'}, 'link': {'movement_id'}}


def access(org_id):
    perms = set(get_current_user_permissions())
    if ('expenses' not in current_app.blueprints or 'warehouse' not in current_app.blueprints
            or not is_module_enabled('expenses') or not is_module_enabled('warehouse')
            or P.warehouse_read not in perms or not perms.intersection({P.expenses_view, P.expenses_manage})):
        return False
    if P.organizations_manage_all not in perms and get_current_user().organization_id != org_id:
        return False
    return org_id in org_ids()


def receipt_kinds(org_id):
    if not access(org_id) or P.warehouse_manage not in get_current_user_permissions():
        return {}
    result = {k: v for k, v in KINDS.items() if k != 'device' or can_move_devices()}
    return result


def sources_in_org(org_id, *, editing=False):
    """A movement is readable only if its current source also belongs to this organization."""
    allowed = StockMovement.item.has(StockItem.organization_id == org_id)
    device_access = can_move_devices() if editing else can_view_devices()
    if device_access:
        allowed = or_(allowed, StockMovement.device.has(Device.organization_id == org_id))
    return allowed


def visible_receipts(org_id):
    if not access(org_id):
        return None
    return PurchaseReceipt.query.join(ITPurchase, PurchaseReceipt.purchase_id == ITPurchase.id).join(
        StockMovement, PurchaseReceipt.movement_id == StockMovement.id).filter(
        PurchaseReceipt.organization_id == org_id, ITPurchase.organization_id == org_id,
        StockMovement.organization_id == org_id, sources_in_org(org_id)).options(
        joinedload(PurchaseReceipt.purchase), joinedload(PurchaseReceipt.movement).joinedload(StockMovement.device),
        joinedload(PurchaseReceipt.movement).joinedload(StockMovement.item))


def for_source(source):
    if not source.organization_id:
        return []
    query = visible_receipts(source.organization_id)
    if query is None:
        return []
    column = StockMovement.device_id if isinstance(source, Device) else StockMovement.item_id
    return query.filter(column == source.id).order_by(PurchaseReceipt.id.desc()).limit(5).all()


def purchase_receipt_context(purchase):
    if purchase.category != 'hardware' or not access(purchase.organization_id):
        return {'receipt_page': None, 'receipt_kinds': {}}
    page = max(1, min(1000000, request.args.get('receipt_page', 1, type=int)))
    receipts = visible_receipts(purchase.organization_id).filter(PurchaseReceipt.purchase_id == purchase.id).order_by(
        PurchaseReceipt.id.desc()).paginate(page=page, per_page=20, error_out=False)
    return {'receipt_page': receipts, 'receipt_kinds': receipt_kinds(purchase.organization_id)
            if purchase.status in OPEN_RECEIPT else {}}


def unlinked_movements(org_id):
    # Only actual incoming operations, not returns, repairs or registration.
    return StockMovement.query.filter(
        StockMovement.organization_id == org_id, StockMovement.action == 'receive', sources_in_org(org_id, editing=True),
        StockMovement.id.not_in(select(PurchaseReceipt.movement_id)))


def receipt_form_context(purchase, kind):
    org_id = purchase.organization_id
    term = request.args.get('q', '').strip()[:100]
    items, movements = [], []
    if kind == 'item':
        query = StockItem.query.filter_by(organization_id=org_id)
        if term:
            query = query.filter(StockItem.name.ilike(f'%{term}%'))
        items = query.order_by(StockItem.name, StockItem.id).limit(100).all()
    if kind == 'link':
        query = unlinked_movements(org_id)
        if term:
            query = query.filter(or_(StockMovement.device.has(Device.name.ilike(f'%{term}%')),
                                     StockMovement.device.has(Device.serial_number.ilike(f'%{term}%')),
                                     StockMovement.item.has(StockItem.name.ilike(f'%{term}%'))))
        movements = query.options(joinedload(StockMovement.device), joinedload(StockMovement.item)).order_by(
            StockMovement.id.desc()).limit(100).all()
    return {'purchase': purchase, 'kind': kind, 'kind_label': KINDS[kind], 'items': items, 'movements': movements,
            'term': term, 'categories': CATEGORIES, 'key': str(uuid4())}


def make_receipt(purchase, kind, check_form):
    """Locking the purchase serializes receipts with cancellation; a unique key protects retries."""
    check_form(FIELDS[kind] | {'key'})
    try:
        key = str(UUID(request.form.get('key', '')))
    except ValueError:
        abort(400, 'Обновите форму приёмки')
    user = get_current_user()
    fingerprint = hashlib.sha256(json.dumps({k: request.form.get(k, '') for k in sorted(FIELDS[kind])},
                                             ensure_ascii=False).encode()).hexdigest()
    match = {'request_key': key, 'organization_id': purchase.organization_id, 'purchase_id': purchase.id,
             'kind': kind, 'actor_id': user.id, 'fingerprint': fingerprint}
    existing = PurchaseReceipt.query.filter_by(request_key=key).first()
    if existing:
        if not PurchaseReceipt.query.filter_by(**match).first():
            abort(409, 'Форма уже использована. Обновите страницу.')
        return
    org_id = purchase.organization_id
    count, unit = None, None
    try:
        if kind == 'device':
            _, movement = receive_device(org_id, with_movement=True)
            count, unit = 1, 'шт.'
        elif kind == 'new_item':
            count = quantity('quantity')  # A receipt is positive, unlike a generic opening balance.
            source, movement = create_stock_item(org_id, with_movement=True)
            unit = source.unit
        elif kind == 'item':
            count = quantity('quantity')
            item_id = request.form.get('item_id', '')
            if not item_id.isascii() or not item_id.isdigit() or len(item_id) > 10 or int(item_id) > 2147483647:
                raise ValueError('Выберите расходник.')
            source = StockItem.query.filter_by(id=int(item_id), organization_id=org_id).with_for_update().first_or_404()
            unit = source.unit
            movement = adjust_balance(source, 'receive', count)
        else:
            movement_id = request.form.get('movement_id', '')
            if not movement_id.isascii() or not movement_id.isdigit() or len(movement_id) > 10 or int(movement_id) > 2147483647:
                raise ValueError('Выберите приход.')
            movement = unlinked_movements(org_id).filter(StockMovement.id == int(movement_id)).with_for_update().first_or_404()
            if movement.device_id:
                count, unit = 1, 'шт.'
            # Never guess quantities from legacy free-text snapshots. The original operation is shown.
        db.session.flush()
        db.session.add(PurchaseReceipt(movement_id=movement.id, quantity=count, unit=unit, **match))
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        abort(400, str(exc))
    except IntegrityError:
        db.session.rollback()
        if not PurchaseReceipt.query.filter_by(**match).first():
            abort(409, 'Приход уже связан или данные изменились. Проверьте остатки и обновите форму.')
    flash('Приёмка записана. Финансовый статус и сумма закупки не изменены.', 'success')


def links_for_movements(movements):
    """Keep old procurement sources reachable from every paginated warehouse event."""
    groups = {}
    for movement in movements:
        groups.setdefault(movement.organization_id, []).append(movement.id)
    results = {}
    for org_id, ids in groups.items():
        query = visible_receipts(org_id)
        if query is not None:
            results.update({r.movement_id: r for r in query.filter(PurchaseReceipt.movement_id.in_(ids)).all()})
    return results
