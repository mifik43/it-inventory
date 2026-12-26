"""Read-only composition of existing device modules, preserving their access rules."""
from datetime import timedelta

from flask import current_app, render_template

from models import DeviceMonitor, DeviceOutage, StockMovement, Ticket
from templates.availability.profiles import profile_context
from templates.availability.routes import can_read as can_read_monitoring
from templates.availability.service import REASONS, STATES, history, utcnow
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user_permissions
from templates.devices.devices import equipment_context
from templates.expenses.receipts import for_source
from templates.helpdesk.scope import (
    OPEN,
    PRIORITIES,
    STATUSES,
    can_access,
    visible_tickets,
)
from templates.inventory.qr import tag
from templates.roles.permissions import Permissions as P
from templates.sites.scope import sites_for_records
from templates.warehouse.operations import ACTIONS
from templates.warehouse.scope import allowed


def moscow(value):
    return (value + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M') if value else '—'


def render_device_card(device):
    """The caller must first resolve the device in the active organization scope.

    Recheck ownership on every linked record so a device transferred between
    organizations cannot expose the former organization's reports or activity.
    Authentication and all operations stay in the existing source modules.
    """
    permissions = set(get_current_user_permissions())
    registered = current_app.blueprints
    owned = device.organization_id is not None
    monitoring = owned and can_read_monitoring() and 'availability' in registered
    warehouse = owned and 'warehouse' in registered and allowed('warehouse', P.warehouse_read)
    helpdesk = owned and 'helpdesk' in registered and can_access()
    sites = (sites_for_records('devices', [device]).get(device.id, [])
             if owned and 'sites' in registered else [])
    qr = owned and 'inventory' in registered and is_module_enabled('inventory')
    ipam = owned and P.ipam_read in permissions and 'ipam' in registered and is_module_enabled('ipam')
    equipment = equipment_context(device, card=True)
    monitor, outages, tickets, movements = None, [], [], []
    active_count = 0
    outage_ticket_ids = set()
    hardware = {}
    if monitoring:
        monitor = DeviceMonitor.query.filter_by(device_id=device.id, organization_id=device.organization_id).with_entities(
            DeviceMonitor.state, DeviceMonitor.last_signal).first()
        outages = history(device).order_by(DeviceOutage.id.desc()).limit(5).all()
        hardware = profile_context(device, utcnow())
    if helpdesk:
        query = visible_tickets().filter_by(organization_id=device.organization_id, device_id=device.id)
        active_count = query.filter(Ticket.status.in_(OPEN)).count()
        tickets = query.with_entities(Ticket.id, Ticket.title, Ticket.status, Ticket.priority, Ticket.updated_at).order_by(
            Ticket.status.in_(OPEN).desc(), Ticket.updated_at.desc(), Ticket.id.desc()).limit(5).all()
        ids = [row.ticket_id for row in outages if row.ticket_id]
        if ids:
            outage_ticket_ids = {row.id for row in query.filter(Ticket.id.in_(ids)).with_entities(Ticket.id)}
    if warehouse:
        movements = StockMovement.query.filter_by(device_id=device.id, organization_id=device.organization_id).order_by(
            StockMovement.id.desc()).limit(5).all()
    return render_template(
        'devices/card.html', device=device, device_tag=tag(device.id), card_sites=sites,
        card_qr=qr, card_ipam=ipam, card_monitoring=monitoring, card_helpdesk=helpdesk,
        card_warehouse=warehouse, card_vault_link='password_manager' in registered,
        card_check_access=qr and P.inventory_read in permissions and P.sites_read in permissions,
        monitor=monitor, outages=outages, outage_ticket_ids=outage_ticket_ids, tickets=tickets,
        active_count=active_count, movements=movements, open_statuses=OPEN,
        purchase_origins=for_source(device) if warehouse else [],
        monitor_states=STATES, outage_reasons=REASONS, ticket_statuses=STATUSES, ticket_priorities=PRIORITIES,
        stock_actions=ACTIONS, moscow=moscow, ipam_access=ipam, **hardware, **equipment,
    )
