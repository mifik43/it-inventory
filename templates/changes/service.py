"""Maintenance affects automation only; never stops or rewrites observations."""
from datetime import UTC, datetime

from sqlalchemy import and_, exists, false, inspect

from models import DeviceMonitor, DeviceOutage, KKMIncidentWatch, Provider, db
from templates.base.module_registry import is_module_enabled

from .models import Change, ChangeAsset, ChangeDeferral

_REQUIRED_TABLES = frozenset({'itsm_changes', 'itsm_change_assets', 'itsm_change_events', 'itsm_change_deferrals'})


def changes_storage_ready():
    """Degrade to normal monitoring if a partial schema is encountered.

    Never catch UndefinedTable after a source observation has mutated the
    transaction: PostgreSQL would roll back the raw event. Inspect before
    deferral queries; cache only in the current transaction, not process-wide.
    A healthy schema still permits expired-window catch-up when module off.
    """
    session = db.session()
    connection = session.connection()
    transaction = session.get_transaction()
    cached = session.info.get('itsm_change_storage')
    if cached is not None and cached[0] is transaction:
        return cached[1]
    ready = _REQUIRED_TABLES.issubset(inspect(connection).get_table_names())
    session.info['itsm_change_storage'] = (transaction, ready)
    return ready


def utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


def _active(now):
    # Approval is not enough: actual work must start inside the approved
    # window, and the observation's onset must be after the actual start.
    return and_(Change.status == 'in_progress', Change.approved_by.isnot(None),
                Change.approved_by != Change.creator_id, Change.approved_at.isnot(None),
                Change.started_at.isnot(None), Change.started_at <= now,
                Change.window_start <= now, Change.window_end > now)


def _deferral_active(now):
    if not is_module_enabled('changes'):
        return false()
    return exists().where(Change.id == ChangeDeferral.change_id,
                          Change.organization_id == ChangeDeferral.organization_id,
                          _active(now), Change.started_at <= ChangeDeferral.observed_at,
                          ChangeAsset.change_id == Change.id,
                          ChangeAsset.organization_id == ChangeDeferral.organization_id,
                          ChangeAsset.kind == ChangeDeferral.source_kind,
                          ChangeAsset.resource_id == ChangeDeferral.resource_id)


def _plan(kind, resource, org, onset, now, *, site_id=None, revision=None):
    if not is_module_enabled('changes') or onset > now or not changes_storage_ready():
        return None
    query = Change.query.join(ChangeAsset, ChangeAsset.change_id == Change.id).filter(
        Change.organization_id == org, ChangeAsset.organization_id == org, ChangeAsset.kind == kind,
        ChangeAsset.resource_id == str(resource), _active(now), Change.started_at <= onset)
    if kind == 'kkm':
        if site_id is None or not revision:
            return None
        query = query.filter(ChangeAsset.site_id == site_id, ChangeAsset.binding_revision == revision)
    # Never choose arbitrarily if corruption or a race left overlap.
    matches = query.order_by(Change.id).limit(2).all()
    return matches[0] if len(matches) == 1 else None


def matching_deferral(kind, outage, resource):
    """Do not attach historical deferrals to an unrelated reused source id."""
    if not changes_storage_ready():
        return None
    row = db.session.get(ChangeDeferral, (kind, outage.id))
    if (row and row.organization_id == outage.organization_id and row.resource_id == str(resource)
            and row.observed_at == outage.started_at):
        return row
    return None


def observe_planned(kind, outage, resource, now, *, site_id=None, revision=None):
    """Preserve the association even when auto-ticketing is not configured.

    An annotation alone is never permission to create a ticket after the
    window. Only the already-authorized automatic paths set auto_deferred.
    """
    if not is_module_enabled('changes') or not changes_storage_ready():
        return None
    db.session.flush()
    prior = db.session.get(ChangeDeferral, (kind, outage.id))
    if prior:
        return matching_deferral(kind, outage, resource)
    change = _plan(kind, resource, outage.organization_id, outage.started_at, now,
                   site_id=site_id, revision=revision)
    if not change:
        return None
    row = ChangeDeferral(source_kind=kind, source_id=outage.id, change_id=change.id,
                         organization_id=outage.organization_id, resource_id=str(resource),
                         observed_at=outage.started_at, deferred_at=now, auto_deferred=False)
    db.session.add(row)
    db.session.flush()
    return row


def defer_ticket(kind, outage, resource, now, *, site_id=None, revision=None):
    """Call under source lock, after its normal authorization checks."""
    row = observe_planned(kind, outage, resource, now, site_id=site_id, revision=revision)
    if row and active_deferral(row, now, site_id=site_id, revision=revision):
        row.auto_deferred = True
        return True
    # A specific outage is only associated with its original window, never
    # rolled over into a second change or used to hide a preexisting outage.
    return False


def active_deferral(row, now, *, site_id=None, revision=None):
    if row.released_at is not None or not changes_storage_ready():
        return False
    query = Change.query.join(ChangeAsset, ChangeAsset.change_id == Change.id).filter(
        Change.id == row.change_id, Change.organization_id == row.organization_id,
        ChangeAsset.organization_id == row.organization_id, ChangeAsset.kind == row.source_kind,
        ChangeAsset.resource_id == row.resource_id, _active(now),
        Change.started_at <= row.observed_at)
    if not is_module_enabled('changes'):
        return False
    if row.source_kind == 'kkm':
        if site_id is None or revision is None:
            return False
        query = query.filter(ChangeAsset.site_id == site_id, ChangeAsset.binding_revision == revision)
    return query.first() is not None


def active_device_plan(now):
    """Correlated read-only annotation for the current DeviceMonitor episode.

    Count all affected devices normally. The workspace may distinguish an
    observation with an active originally matched window, regardless of
    whether automation was enabled. Never infer a plan from an asset alone.
    """
    if not is_module_enabled('changes') or not changes_storage_ready():
        return false()
    return exists().where(
        DeviceOutage.device_id == DeviceMonitor.device_id,
        DeviceOutage.organization_id == DeviceMonitor.organization_id,
        DeviceOutage.ended_at.is_(None),
        ChangeDeferral.source_kind == 'device',
        ChangeDeferral.source_id == DeviceOutage.id,
        ChangeDeferral.organization_id == DeviceOutage.organization_id,
        ChangeDeferral.resource_id == db.cast(DeviceOutage.device_id, db.String),
        ChangeDeferral.observed_at == DeviceOutage.started_at,
        ChangeDeferral.released_at.is_(None),
        _deferral_active(now),
    ).correlate(DeviceMonitor)


def due_deferrals(kind, now, limit=100):
    """Only expired/stopped windows; no lock before acquiring the source lock."""
    if not changes_storage_ready():
        return []
    return ChangeDeferral.query.filter_by(source_kind=kind, released_at=None, auto_deferred=True).filter(
        ~_deferral_active(now)).order_by(ChangeDeferral.source_id).limit(limit).all()


def release(row, now, reason):
    if row and row.released_at is None:
        row.released_at, row.release_reason = now, reason


def suppress_escalation(kind, source_id, org, resource, now, *, source_model, kkm_site=None):
    """Correlate only with the original explicitly deferred episode."""
    if not is_module_enabled('changes') or not changes_storage_ready():
        return false()
    cond = [ChangeDeferral.source_kind == kind, ChangeDeferral.source_id == source_id,
            ChangeDeferral.organization_id == org, ChangeDeferral.resource_id == db.cast(resource, db.String),
            ChangeDeferral.observed_at == source_model.started_at,
            ChangeDeferral.released_at.is_(None), ChangeDeferral.auto_deferred.is_(True), Change.id == ChangeDeferral.change_id,
            Change.organization_id == org, _active(now), Change.started_at <= ChangeDeferral.observed_at,
            ChangeAsset.change_id == Change.id, ChangeAsset.organization_id == org,
            ChangeAsset.kind == kind, ChangeAsset.resource_id == ChangeDeferral.resource_id]
    if kind == 'kkm':
        cond += [ChangeAsset.site_id == kkm_site, KKMIncidentWatch.object_id == resource,
                 KKMIncidentWatch.organization_id == org, ChangeAsset.site_id == KKMIncidentWatch.site_id,
                 ChangeAsset.binding_revision == KKMIncidentWatch.revision]
    elif kind == 'provider':
        cond += [Provider.id == resource, Provider.organization_id == org]
    # The outer device link already checks its current organization. Explicit
    # correlation prevents a fresh inner scan of unrelated outage records.
    return exists().where(*cond).correlate(source_model)


def deferrals_for(kind, rows, now=None):
    """Page-local status; match org snapshot so foreign histories do not bleed."""
    if not rows or not changes_storage_ready():
        return {}
    now = now or utcnow()
    ids = {row.id: row for row in rows}
    records = ChangeDeferral.query.filter(
        ChangeDeferral.source_kind == kind, ChangeDeferral.source_id.in_(ids)
    ).all()
    result = {}
    for record in records:
        source = ids[record.source_id]
        resource_id = source.object_id if kind == 'kkm' else source.device_id if kind == 'device' else source.provider_id
        if (record.organization_id != source.organization_id or record.resource_id != str(resource_id)
                or record.observed_at != source.started_at):
            continue
        if kind == 'kkm':
            watch = db.session.get(KKMIncidentWatch, source.object_id)
            active = bool(watch and watch.organization_id == source.organization_id and
                          active_deferral(record, now, site_id=watch.site_id, revision=watch.revision))
        else:
            active = active_deferral(record, now)
        result[source.id] = {'active': active and source.ended_at is None, 'auto_deferred': record.auto_deferred,
                             'released': record.released_at is not None or source.ended_at is not None}
    return result
