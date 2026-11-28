"""Pure work weights by person and reporting day, without inferring human budget.

Interval events use the protocol fields. Optional attribution is
{mode: independent|current, requirement_id: ID} or
{mode: equal, requirement_ids: [ID, ...]}. Independent means a separately
identified shared requirement, not a copy attributed to every participant.
Equal shares conserve each interval; fractional shares use largest remainder
at microsecond precision (or finer explicit manual precision), stable ID ties; same-requirement overlaps use the maximum
active share, so parallel agents do not multiply that requirement's duration.

Manual events: {event_id, person_id, requirement_id, record_type:
manual_duration, mode: add|replace, duration_seconds: decimal string, date:
YYYY-MM-DD, replaces: [event_id, ...]}. Date is the chosen reporting date;
replace excludes whole identified interval sources, which must belong to the
same person and requirement. Input events remain immutable. Conflicting or
multiple replacements fail; historical revisions must be selected upstream.
Unknown/incomplete intervals have no automatic requirement weight and retain
known duration as unassigned. Open intervals are reported as issues only.
Accepts direct events or shared-store {kind, id, data} work/adjustment envelopes.
"""
from datetime import datetime, date, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from collections import defaultdict
import re


def _timezone(name):
    if name == 'UTC':
        return timezone.utc
    match = re.fullmatch(r'UTC([+-])(\d{2}):(\d{2})', name)
    if match:
        hours, minutes = int(match[2]), int(match[3])
        if hours > 23 or minutes > 59:
            raise ValueError('Invalid fixed UTC offset')
        offset = timedelta(hours=hours, minutes=minutes)
        return timezone(offset if match[1] == '+' else -offset)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
        raise ValueError('Reporting timezone data unavailable: ' + str(name)) from exc


def _timestamp(value):
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError('Timestamp must be timezone aware')
        return result.astimezone(timezone.utc)
    except (TypeError, ValueError) as exc:
        raise ValueError('Invalid aware timestamp') from exc


def _seconds(delta):
    return Fraction(delta.days * 86400 + delta.seconds) + Fraction(delta.microseconds, 1000000)


def _render(value):
    with localcontext() as context:
        context.prec = 50
        number = Decimal(value.numerator) / Decimal(value.denominator)
        return format(number, 'f').rstrip('0').rstrip('.') if '.' in format(number, 'f') else format(number, 'f')


def _shares(event):
    attribution = event.get('attribution')
    if not attribution:
        requirement = event.get('requirement_id')
        if requirement is not None and (not isinstance(requirement, str) or not requirement):
            raise ValueError('Invalid requirement identity')
        return {requirement: Fraction(1)}
    mode = attribution.get('mode')
    if mode in ('independent', 'current'):
        requirement = attribution.get('requirement_id')
        if not isinstance(requirement, str) or not requirement:
            raise ValueError('Shared attribution requires requirement ID')
        return {requirement: Fraction(1)}
    if mode == 'equal':
        requirements = attribution.get('requirement_ids')
        if not isinstance(requirements, list) or not requirements or any(not isinstance(r, str) or not r for r in requirements):
            raise ValueError('Equal attribution requires requirement IDs')
        if len(set(requirements)) != len(requirements):
            raise ValueError('Duplicate shared requirement')
        return {r: Fraction(1, len(requirements)) for r in sorted(requirements)}
    raise ValueError('Unknown attribution mode')


def summarize_work(records, reporting_timezone):
    zone = _timezone(reporting_timezone)
    unique, issues = {}, []
    decimal_places = 6
    for record in records:
        event = dict(record)
        if 'data' in record:
            if record.get('kind') not in ('work', 'adjustment'):
                continue
            event = dict(record['data'])
            if event.get('event_id', record['id']) != record['id']:
                raise ValueError('Envelope event identity conflict')
            event.setdefault('event_id', record['id'])
        identity = event.get('event_id')
        if not isinstance(identity, str) or not identity:
            raise ValueError('Event ID required')
        if identity in unique and unique[identity] != event:
            raise ValueError('Conflicting duplicate event: ' + identity)
        unique[identity] = event
        if not isinstance(event.get('person_id'), str) or not event['person_id']:
            raise ValueError('Person ID required')
    removed = set()
    for event in unique.values():
        if event.get('record_type') != 'manual_duration':
            continue
        if event.get('mode') not in ('add', 'replace'):
            raise ValueError('Manual mode must be add or replace')
        if event['mode'] == 'replace':
            targets = event.get('replaces')
            if not isinstance(targets, list) or not targets or len(set(targets)) != len(targets):
                raise ValueError('Replacement requires unique source IDs')
            for target in targets:
                source = unique.get(target)
                if not source or target in removed or source.get('record_type') == 'manual_duration':
                    raise ValueError('Missing or multiply replaced source')
                if source['person_id'] != event['person_id'] or _shares(source) != _shares(event):
                    raise ValueError('Replacement identity mismatch')
                removed.add(target)
        elif event.get('replaces'):
            raise ValueError('Add cannot replace sources')
    buckets = {}
    def bucket(person, day):
        return buckets.setdefault((person, day), {'segments': [], 'manual': defaultdict(Fraction), 'sources': set()})
    for identity, event in unique.items():
        shares = _shares(event)
        person = event['person_id']
        if event.get('record_type') == 'manual_duration':
            value = event.get('duration_seconds')
            if isinstance(value, (float, bool)):
                raise ValueError('Manual duration must be a decimal string')
            try:
                duration = Decimal(value)
                if not duration.is_finite() or duration < 0:
                    raise ValueError('Invalid manual duration')
                day = date.fromisoformat(event['date'])
                if day.isoformat() != event['date']:
                    raise ValueError('Canonical date required')
            except (KeyError, TypeError, InvalidOperation) as exc:
                raise ValueError('Manual duration and reporting date required') from exc
            decimal_places = max(decimal_places, -duration.as_tuple().exponent)
            entry = bucket(person, day.isoformat())
            for requirement, share in shares.items():
                entry['manual'][requirement] += Fraction(duration) * share
            entry['sources'].update([identity, *event.get('replaces', [])])
            continue
        required = ('task_id','binding_revision','origin_device_id','run_id','actor_id','start','kind','source','complete')
        if any(key not in event for key in required):
            raise ValueError('Missing protocol interval fields')
        if any(not isinstance(event[key], str) or not event[key] for key in ('task_id', 'origin_device_id', 'run_id', 'actor_id')):
            raise ValueError('Stable interval identities required')
        if not isinstance(event['binding_revision'], int) or isinstance(event['binding_revision'], bool) or event['binding_revision'] < 1:
            raise ValueError('Positive binding revision required')
        if event['kind'] not in ('discussion','research','design','development','debug','test','review','docs'):
            raise ValueError('Invalid work kind')
        if event['source'] not in ('agent','process','manual') or not isinstance(event['complete'], bool):
            raise ValueError('Invalid interval source/completeness')
        start = _timestamp(event['start'])
        if not event.get('end'):
            if event['complete']:
                raise ValueError('Complete interval requires end')
            issues.append('incomplete_interval:' + identity)
            continue
        end = _timestamp(event['end'])
        if end < start:
            raise ValueError('Negative interval')
        if not event['complete']:
            shares = {None: Fraction(1)}
            issues.append('incomplete_interval:' + identity)
        current = start
        while current < end:
            local_day = current.astimezone(zone).date()
            boundary = datetime.combine(local_day + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc)
            stop = min(end, boundary)
            if stop <= current:
                raise ValueError('Timezone day boundary does not advance')
            entry = bucket(person, local_day.isoformat())
            entry['sources'].add(identity)
            if identity not in removed:
                entry['segments'].append((current, stop, shares, identity))
            current = stop
    days = []
    for (person, day), entry in sorted(buckets.items()):
        totals = defaultdict(Fraction, entry['manual'])
        boundaries = defaultdict(list)
        for start, end, shares, identity in entry['segments']:
            boundaries[start].append((identity, shares))
            boundaries[end].append((identity, None))
        active, last = {}, None
        for point in sorted(boundaries):
            if last is not None:
                duration = _seconds(point - last)
                requirements = {r for shares in active.values() for r in shares}
                for requirement in requirements:
                    totals[requirement] += duration * max(shares.get(requirement, Fraction(0)) for shares in active.values())
            for identity, shares in boundaries[point]:
                if shares is None:
                    active.pop(identity, None)
                else:
                    active[identity] = shares
            last = point
        scale = 10 ** decimal_places
        exact = {r: value * scale for r, value in totals.items()}
        rounded = {r: value.numerator // value.denominator for r, value in exact.items()}
        whole = sum(exact.values(), Fraction(0))
        target = (whole.numerator * 2 + whole.denominator) // (2 * whole.denominator)
        order = sorted(exact, key=lambda r: (-(exact[r] - rounded[r]), r is None, r or ''))
        for requirement in order[:target - sum(rounded.values())]:
            rounded[requirement] += 1
        totals = {r: Fraction(value, scale) for r, value in rounded.items()}
        days.append({'person_id': person, 'date': day,
                     'weights': {r: _render(totals[r]) for r in sorted(r for r in totals if r is not None) if totals[r]},
                     'unassigned_seconds': _render(totals.get(None, Fraction(0))), 'source_ids': sorted(entry['sources'])})
    return {'days': days, 'issues': sorted(set(issues))}
