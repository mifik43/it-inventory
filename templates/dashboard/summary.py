"""Operational counters shared by both dashboards and the notification center."""
from flask import current_app, request

from models import Device, Site, StockItem, Ticket
from templates.availability.routes import can_read as can_read_monitoring, down_count
from templates.availability.service import utcnow
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import ALL_ORGANIZATIONS, selected_organization_key
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.cubes.cubes import is_global_cube_admin
from templates.dashboard.reminders import dashboard_reminders
from templates.dashboard.scope import organization_dashboard_query
from templates.helpdesk.scope import can_access, overdue_response, visible_tickets
from templates.helpdesk.sla import overdue_resolution
from templates.roles.permissions import Permissions as P
from templates.sites.availability import SITE_STATES, site_counts
from templates.warehouse.operations import REPAIR
from templates.warehouse.scope import LOW, allowed, tracked_in_state


def dashboard_summary(access, org_ids, today):
    if not org_ids:
        return {}
    if access['cubes'] and selected_organization_key(get_current_user()) == ALL_ORGANIZATIONS:
        access = dict(access, cubes=is_global_cube_admin())
    summary = {'reminders': dashboard_reminders(access, org_ids, today, request.args.get('reminder', ''))}
    if can_access():
        now = utcnow()
        tickets = visible_tickets().filter(Ticket.organization_id.in_(org_ids))
        summary['overdue_tickets'] = tickets.filter(overdue_response(now)).count()
        summary['overdue_resolution_tickets'] = tickets.filter(overdue_resolution(now)).count()
    if 'availability' in current_app.blueprints and can_read_monitoring():
        summary['unavailable_devices'] = down_count(org_ids)
        if P.sites_read in get_current_user_permissions() and is_module_enabled('sites'):
            summary['site_counts'] = site_counts(organization_dashboard_query(Site, org_ids))
            summary['site_states'] = SITE_STATES
    if 'warehouse' in current_app.blueprints and allowed('warehouse', P.warehouse_read):
        summary['low_stock_count'] = organization_dashboard_query(StockItem, org_ids).filter(LOW).count()
        if access['devices']:
            summary['repair_count'] = organization_dashboard_query(Device, org_ids).filter(tracked_in_state(REPAIR)).count()
            summary['repair_status'] = REPAIR
    return summary
