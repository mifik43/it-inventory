"""Operational HelpDesk analytics for the active organization selection.

All durations are wall-clock minutes. Current assignment and current resolution
state are not historical attribution to a technician. Read only scalar columns,
not descriptions, comments, solutions, attachments, or credential data.
"""
from collections import Counter
from datetime import UTC, datetime, timedelta

from flask import abort, render_template, request
from sqlalchemy import or_

from models import Organization, Ticket, User
from templates.helpdesk.scope import (
    OPEN,
    PRIORITIES,
    STATUSES,
    is_staff,
    visible_tickets,
)

PERIODS = (7, 30, 90)


def bucket():
    return Counter()


def deadline_state(done, due, active, now):
    if due is None:
        return 'unknown'
    if done is not None:
        return 'met' if done <= due else 'late'
    if active:
        return 'overdue' if due < now else 'pending'
    return 'unknown'


def add_counts(counters, row, active, in_period, now):
    response = deadline_state(row.first_response_at, row.response_due_at, active, now)
    # A previous resolution is not an active resolution after reopening.
    resolved = row.resolved_at if row.status in ('resolved', 'closed') else None
    resolution = deadline_state(resolved, row.resolution_due_at, active, now)
    for count in counters:
        if active:
            count['queue'] += 1
            if response == 'overdue':
                count['queue_response_overdue'] += 1
            if resolution == 'overdue':
                count['queue_resolution_overdue'] += 1
        if not in_period:
            continue
        count['created'] += 1
        count['open'] += int(active)
        count['finished'] += int(row.status in ('resolved', 'closed'))
        count['spent_minutes'] += max(0, row.spent_minutes or 0)
        count['response_' + response] += 1
        count['resolution_' + resolution] += 1
        if row.first_response_at is not None and row.first_response_at >= row.created_at:
            count['response_count'] += 1
            count['response_seconds'] += (row.first_response_at - row.created_at).total_seconds()
        if resolved is not None and resolved >= row.created_at:
            count['resolution_count'] += 1
            count['resolution_seconds'] += (resolved - row.created_at).total_seconds()


def summarize(query, days, now):
    start = now - timedelta(days=days)
    total = bucket()
    states, priorities, incoming = Counter(), Counter(), Counter()
    organizations, assignees = {}, {}
    # Cohort created in period, plus all current open requests (including old
    # ones) for workload. Exclude terminal old items and future-dated rows.
    rows = (query.join(Organization, Ticket.organization_id == Organization.id)
            .outerjoin(User, Ticket.assignee_id == User.id)
            .filter(Ticket.created_at <= now,
                    or_(Ticket.created_at >= start, Ticket.status.in_(OPEN)))
            .with_entities(
                Ticket.organization_id, Organization.name.label('organization'),
                Ticket.assignee_id, User.username, User.full_name,
                Ticket.status, Ticket.priority, Ticket.created_at,
                Ticket.first_response_at, Ticket.response_due_at,
                Ticket.resolved_at, Ticket.resolution_due_at, Ticket.spent_minutes,
            ).yield_per(500))
    for row in rows:
        active = row.status in OPEN
        in_period = start <= row.created_at <= now
        org = organizations.setdefault(row.organization_id, (row.organization, bucket()))[1]
        name = (row.full_name or '').strip() or row.username or 'Без исполнителя'
        assignee = assignees.setdefault(row.assignee_id, (name, bucket()))[1]
        add_counts((total, org, assignee), row, active, in_period, now)
        if in_period:
            states[row.status] += 1
            priorities[row.priority] += 1
            incoming[(row.created_at + timedelta(hours=3)).date()] += 1
    # The first/last Moscow calendar days may be partial when using an exact
    # rolling window; show them honestly instead of claiming full days.
    start_date = (start + timedelta(hours=3)).date()
    end_date = (now + timedelta(hours=3)).date()
    dates = [start_date + timedelta(days=offset) for offset in range((end_date - start_date).days + 1)]
    daily = [(date.strftime('%d.%m'), incoming[date]) for date in dates]
    return {
        'total': total, 'states': [(label, states[key]) for key, label in STATUSES.items()],
        'priorities': [(label, priorities[key]) for key, label in PRIORITIES.items()],
        'daily': daily,
        'organizations': sorted(organizations.values(), key=lambda item: (-item[1]['queue'], item[0].casefold())),
        'assignees': sorted(assignees.values(), key=lambda item: (-item[1]['queue'], item[0].casefold())),
        'start': start, 'end': now,
    }


def compliance(count, kind):
    met = count[kind + '_met']
    missed = count[kind + '_late'] + count[kind + '_overdue']
    return round(100 * met / (met + missed)) if met + missed else None


def duration(seconds):
    if seconds is None:
        return '—'
    minutes = max(0, round(seconds / 60))
    if minutes < 1:
        return '< 1 мин'
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    return (f'{days} д ' if days else '') + (f'{hours} ч ' if hours else '') + f'{minutes} мин'


def mean_duration(count, kind):
    divisor = count[kind + '_count']
    return duration(count[kind + '_seconds'] / divisor if divisor else None)


def statistics_view():
    if not is_staff():
        abort(403)
    days = request.args.get('days', 30, type=int)
    if days not in PERIODS:
        abort(400)
    now = datetime.now(UTC).replace(tzinfo=None)
    result = summarize(visible_tickets(), days, now)
    return render_template('helpdesk/statistics.html', **result, periods=PERIODS,
                           days=days, compliance=compliance, duration=duration,
                           mean_duration=mean_duration)
