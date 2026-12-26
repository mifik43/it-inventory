from sqlalchemy import select

from models import Device, StockItem, StockMovement, User, db
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user_permissions
from templates.roles.permissions import Permissions as P

LOW = StockItem.quantity <= StockItem.minimum


def allowed(module, *permissions):
    return set(permissions).issubset(get_current_user_permissions()) and is_module_enabled(module)


def can_view_devices():
    return allowed('devices', P.devices_read)


def can_move_devices():
    return allowed('devices', P.devices_read, P.devices_manage) and P.warehouse_manage in get_current_user_permissions()


def can_issue():
    return allowed('users', P.users_read) or allowed('users', P.users_manage)


def can_transfer():
    return allowed('sites', P.sites_read, P.sites_manage)


def org_ids():
    organizations, _ = selected_organization_scope()
    return [org.id for org in organizations]


def stock_items():
    return StockItem.query.filter(StockItem.organization_id.in_(org_ids()))


def employees(org_id):
    return User.query.filter_by(organization_id=org_id, is_active=True).order_by(User.full_name, User.username)


def tracked_devices():
    return select(StockMovement.device_id).where(StockMovement.device_id.is_not(None))


def tracked_in_state(status):
    return (Device.status == status) & Device.id.in_(tracked_devices())


def tracked_ids(rows):
    if not rows:
        return set()
    ids = [row.id for row in rows]
    return set(db.session.scalars(tracked_devices().where(StockMovement.device_id.in_(ids)).distinct()))


def is_tracked(device_id):
    return StockMovement.query.filter_by(device_id=device_id).first() is not None
