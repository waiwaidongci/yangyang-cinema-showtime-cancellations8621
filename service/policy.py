"""Resolve cinema schedule revisions and expose only reachable, uncontested sessions."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import re


STAMP = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})')


def minute(value):
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        raise ValueError('Use an ISO timestamp with offset and minute precision')
    if not value.endswith('Z') and (int(value[-5:-3]) > 14 or int(value[-2:]) >= 60):
        raise ValueError('Invalid clock offset')
    stamp = datetime.fromisoformat(value)
    if not 2000 <= stamp.year <= 2200:
        raise ValueError('Outside programme calendar')
    return int(stamp.timestamp() // 60)


def utc(value):
    stamp = datetime.fromtimestamp(value * 60, tz=timezone.utc)
    return stamp.isoformat(timespec='minutes')


def key(value):
    if not isinstance(value, str) or not re.fullmatch(r'[\w-]{1,40}', value):
        raise ValueError('Unknown programme identifier format')
    return value


def count(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'Expected integer between {low} and {high}')
    return value


def validate(row):
    base = {'id': row['id'], 'show': key(row.get('show')), 'venue': key(row.get('venue')),
            'revision': count(row.get('revision'), 1, 999999), 'issued': minute(row.get('issued')),
            'state': row.get('state')}
    if base['state'] == 'cancelled':
        return base
    if base['state'] != 'scheduled':
        raise ValueError('Unrecognized screening state')
    start = minute(row.get('starts'))
    runtime = count(row.get('runtime'), 1, 600)
    return base | {'title': key(row.get('title')), 'hall': key(row.get('hall')),
                   'starts': start, 'ends': start + runtime, 'format': key(row.get('format')),
                   'seats': count(row.get('seats'), 0, 5000),
                   'cleanup': count(row.get('cleanup', 10), 0, 90)}


def query(body):
    now = minute(body.get('as_of'))
    deadline = minute(body.get('leave_by'))
    if not now < deadline <= now + 2 * 24 * 60:
        raise ValueError('Choose a positive window within two days')
    access = body.get('travel')
    if not isinstance(access, dict) or not 1 <= len(access) <= 50:
        raise ValueError('Supply travel times for nearby cinemas')
    formats = body.get('formats', [])
    if not isinstance(formats, list) or len(formats) > 8:
        raise ValueError('Expected a format list')
    return {'now': now, 'deadline': deadline, 'title': key(body.get('title')),
            'travel': {key(venue): count(delay, 0, 360) for venue, delay in access.items()},
            'formats': {key(kind) for kind in formats},
            'party': count(body.get('party', 1), 1, 100),
            'buffer': count(body.get('buffer', 5), 0, 120)}


def revisions(rows, request, dropped):
    groups = defaultdict(list)
    for row in rows:
        if row['issued'] <= request['now'] and row['venue'] in request['travel']:
            groups[row['venue'], row['show']].append(row)
    active = []
    for entries in groups.values():
        revision = max(item['revision'] for item in entries)
        latest = [item for item in entries if item['revision'] == revision]
        if any(item['state'] == 'cancelled' for item in latest):
            dropped['cancelled'] += 1
            continue
        layouts = {(item['starts'], item['ends'], item['hall'], item['cleanup'], item['title'], item['format'])
                   for item in latest}
        if len(layouts) != 1:
            dropped['revision_conflict'] += 1
            continue
        active.append(min(latest, key=lambda item: (item['seats'], item['id'])))
    return active


def conflicting_halls(active):
    screens = defaultdict(list)
    for row in active:
        screens[row['venue'], row['hall']].append(row)
    conflicts = set()
    for shows in screens.values():
        farthest = None
        free_at = -1
        for row in sorted(shows, key=lambda item: (item['starts'], item['id'])):
            if row['starts'] < free_at:
                conflicts.update([farthest, row['id']])
            available = row['ends'] + row['cleanup']
            if available > free_at:
                free_at = available
                farthest = row['id']
    return conflicts


def check(row, request, conflicts):
    if row['id'] in conflicts:
        return 'hall_conflict'
    if request['formats'] and row['format'] not in request['formats']:
        return 'unsupported_format'
    if row['seats'] < request['party']:
        return 'insufficient_seats'
    earliest = request['now'] + request['travel'][row['venue']] + request['buffer']
    if earliest > row['starts']:
        return 'too_late_to_enter'
    if row['ends'] > request['deadline']:
        return 'ends_after_deadline'
    return None


def decide(rows, request):
    dropped = Counter()
    active = revisions(rows, request, dropped)
    conflicts = conflicting_halls(active)
    results = []
    for row in active:
        if row['title'] != request['title']:
            continue
        reason = check(row, request, conflicts)
        if reason:
            dropped[reason] += 1
            continue
        travel = request['travel'][row['venue']]
        results.append({'source': row['id'], 'show': row['show'], 'venue': row['venue'],
                        'hall': row['hall'], 'starts_utc': utc(row['starts']), 'ends_utc': utc(row['ends']),
                        'travel_minutes': travel, 'spare_minutes': row['starts'] - request['now'] - travel - request['buffer'],
                        'revision': row['revision'], 'seats': row['seats']})
    results.sort(key=lambda item: (item['ends_utc'], item['travel_minutes'], -item['seats'], item['source']))
    return {'next_show': results[0]['show'] if results else None, 'reachable': results,
            'used': [item['source'] for item in results], 'excluded_counts': dict(sorted(dropped.items()))}
