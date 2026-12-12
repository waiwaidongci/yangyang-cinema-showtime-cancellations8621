"""Night charter rebooking: trial plans, signed promises and dispatch.

A charter binds one batch of route slips: two stations, the same nights, common
viewing conditions and at most four circled screenings.  The alliance pays for a
fixed number of whole teams per night and the seats blocked for each screening
may never exceed what is left.  The same split is used every night.

Signing records the split, the two guaranteed minima -- worst-case reception
over all still-possible pairings and worst-case count of big-bus nights -- and
the service's reason.  Only one un-dispatched charter may exist across the
league.  Late recognition, schedule corrections, rollbacks and temporary
exclusions can all be survived by switching the split, as long as some split
still honours the signed minima.  Dispatch is fixed to a split chosen before the
two stations report tonight's slip numbers, and closes the charter.
"""
from collections import Counter
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import uuid

from .. import charter as planner
from .. import policy
from ..codec import encode
from ..errors import ServiceError
from . import gates, releases

MAX_TRAVEL = 360


def _policy_hash():
    material = Path(planner.__file__).read_bytes() + Path(policy.__file__).read_bytes()
    return sha256(material).hexdigest()


POLICY_HASH = _policy_hash()


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS charters (
            charter TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK(status IN ('open','dispatched')),
            conditions TEXT NOT NULL,
            east TEXT NOT NULL,
            west TEXT NOT NULL,
            sessions TEXT NOT NULL,
            budget INTEGER NOT NULL,
            allocation TEXT NOT NULL,
            floor_reception TEXT NOT NULL,
            floor_big_bus INTEGER NOT NULL,
            reason TEXT NOT NULL,
            generation INTEGER NOT NULL REFERENCES releases(generation),
            gate_epoch INTEGER NOT NULL,
            policy_hash TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            dispatched_at TEXT,
            dispatch_generation INTEGER REFERENCES releases(generation),
            dispatch_report TEXT,
            dispatch_allocation TEXT,
            dispatch_destinations TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS charter_recognitions (
            batch TEXT NOT NULL,
            east_slip TEXT NOT NULL,
            west_slip TEXT NOT NULL,
            sequence INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(batch, east_slip),
            UNIQUE(batch, west_slip)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS charter_plans (
            charter TEXT PRIMARY KEY REFERENCES charters(charter),
            allocation TEXT NOT NULL,
            generation INTEGER NOT NULL REFERENCES releases(generation),
            gate_epoch INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)


# -- parsing ---------------------------------------------------------------
def conditions(value):
    if not isinstance(value, dict):
        raise ValueError('query must be a JSON object')
    now = policy.minute(value.get('as_of'))
    deadline = policy.minute(value.get('leave_by'))
    if not now < deadline <= now + 2 * 24 * 60:
        raise ValueError('Choose a positive window within two days')
    formats = value.get('formats', [])
    if not isinstance(formats, list) or len(formats) > 8:
        raise ValueError('Expected a format list')
    return {'title': policy.key(value.get('title')), 'now': now, 'deadline': deadline,
            'formats': [policy.key(kind) for kind in formats],
            'party': policy.count(value.get('party', 1), 1, 100),
            'buffer': policy.count(value.get('buffer', 5), 0, 120)}


def session_specs(value):
    if not isinstance(value, list) or not 1 <= len(value) <= planner.MAX_SESSIONS:
        raise ValueError(f'Circle 1–{planner.MAX_SESSIONS} bookable screenings')
    result, seen = [], set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError('Each bookable screening must be an object')
        venue = policy.key(item.get('venue'))
        show = policy.key(item.get('show'))
        if (venue, show) in seen:
            raise ValueError('Circle each screening once')
        seen.add((venue, show))
        result.append((venue, show))
    return result


def slips(value, station):
    if not isinstance(value, list) or not planner.MIN_SLIPS <= len(value) <= planner.MAX_SLIPS:
        raise ValueError(f'Each station submits {planner.MIN_SLIPS}–{planner.MAX_SLIPS} slips')
    result, seen = [], set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError(f'Each {station} slip must be an object')
        number = policy.key(item.get('slip'))
        if number in seen:
            raise ValueError(f'{station} slip numbers must be unique')
        seen.add(number)
        teams = item.get('teams')
        if not isinstance(teams, list) or len(teams) != planner.TEAMS_PER_SLIP:
            raise ValueError(f'Each slip carries exactly {planner.TEAMS_PER_SLIP} teams')
        parsed = []
        for team in teams:
            if not isinstance(team, dict) or not isinstance(team.get('travel'), dict):
                raise ValueError('Each team needs travel minutes to nearby cinemas')
            access = team['travel']
            if not 1 <= len(access) <= 50:
                raise ValueError('Each team needs travel minutes to nearby cinemas')
            parsed.append({'travel': {policy.key(venue): policy.count(minutes, 0, MAX_TRAVEL)
                                      for venue, minutes in access.items()}})
        result.append({'slip': number, 'teams': parsed})
    return result


def links(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError('known must be a list of recognised nights')
    result = []
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError('A recognised night is a pair of slip numbers')
        result.append((policy.key(pair[0]), policy.key(pair[1])))
    return result


def allocation_value(value):
    if not isinstance(value, dict):
        raise ValueError('allocation must map a screening to a blocked team count')
    return {str(name): value[name] for name in value}


def floor_value(value):
    if not isinstance(value, dict):
        raise ValueError('floors must be an object')
    try:
        reception = Fraction(str(value.get('reception')))
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError('Reception floor must be a nonnegative fraction') from exc
    if not 0 <= reception <= 1:
        raise ValueError('Reception floor must lie between zero and one')
    return reception, policy.count(value.get('big_bus_nights'), 0, planner.TEAMS_PER_NIGHT)


def budget_of(value):
    return policy.count(value, 0, planner.TEAMS_PER_NIGHT)


# -- live state ------------------------------------------------------------
def resolve(db, specs, cond, overlay=None, rows=None):
    """Active sessions for ``specs`` plus any that are no longer active.

    ``rows`` overrides the live release content for a trial proposal.
    """
    if rows is None:
        rows = releases.rows_for(db, releases.current(db))
    if overlay is not None:
        rows = overlay.select(rows)
    documents = [releases.payload(row) for row in rows.values()]
    request = {'now': cond['now'], 'travel': {venue: 0 for venue, _ in specs}}
    if cond.get('buffer'):
        request['buffer'] = cond['buffer']
    active = policy.revisions(documents, request, Counter())
    found = {(row['venue'], row['show']): row for row in active}
    sessions_out, missing = [], []
    for venue, show in specs:
        row = found.get((venue, show))
        if row is None:
            missing.append(f'{venue}/{show}')
            continue
        sessions_out.append({
            'key': f'{venue}/{show}', 'venue': venue, 'show': show,
            'title': row['title'], 'format': row['format'],
            'starts': row['starts'], 'ends': row['ends'], 'seats': row['seats'],
            'starts_utc': policy.utc(row['starts']), 'ends_utc': policy.utc(row['ends']),
            'team_capacity': row['seats'] // cond['party'],
        })
    return sessions_out, missing


def _live(db, record, overlay=None, rows=None):
    cond = json.loads(record['conditions'])
    specs = [tuple(item) for item in json.loads(record['sessions'])]
    sessions_out, missing = resolve(db, specs, cond, overlay, rows)
    if missing:
        raise ServiceError(409, 'session_unavailable',
                           'Circled screening is not active: ' + ', '.join(missing))
    caps = [session['team_capacity'] for session in sessions_out]
    east = json.loads(record['east'])
    west = json.loads(record['west'])
    known = _recognised(db, east, west)
    board = planner.Board(east, west, known, sessions_out, cond)
    return cond, sessions_out, caps, board


def _batch(east, west):
    """A stable key for a route-slip batch: identical content shares recognitions."""
    return encode({'east': east, 'west': west})


def _merge_recognised(db, east, west, explicit):
    """Late recognitions recorded against the same slips join the signed batch."""
    merged = list(explicit)
    for pair in _recognised(db, east, west):
        if pair not in merged:
            merged.append(pair)
    return merged


def _recognised(db, east, west):
    batch = _batch(east, west)
    return [(row['east_slip'], row['west_slip']) for row in db.execute(
        'SELECT east_slip,west_slip FROM charter_recognitions WHERE batch=? ORDER BY sequence',
        (batch,))]


def open_charter(db):
    return db.execute("SELECT * FROM charters WHERE status='open' "
                      'ORDER BY created_at,charter LIMIT 1').fetchone()


def _floors(record):
    return Fraction(record['floor_reception']), record['floor_big_bus']


def _usable(db, record, overlay=None, rows=None):
    """Splits of the budget that still meet the signed floors under live state."""
    cond, sessions_out, caps, board = _live(db, record, overlay, rows)
    rows, feasible, _ = planner.search(board, sessions_out, cond, record['budget'],
                                       _floors(record))
    return [_option(row, sessions_out) for row in feasible]


def _option(row, sessions_out):
    return {'allocation': _allocation_list(sessions_out, row['counts']),
            'min_reception': _ratio(row['measured']['min_reception']),
            'min_big_bus_nights': row['measured']['min_big_bus_nights']}


def _signed_map(record):
    return json.loads(record['allocation'])


def _preferred(record, usable):
    signed = _signed_map(record)
    for option in usable:
        if _as_map(option['allocation']) == signed:
            return option
    return max(usable, key=lambda item: (item['min_reception'], item['min_big_bus_nights'],
                                         [(-entry['teams']) for entry in item['allocation']]))


def _as_map(allocation):
    return {f"{entry['venue']}/{entry['show']}": entry['teams'] for entry in allocation}


def _allocation_list(sessions_out, counts):
    return [{'venue': session['venue'], 'show': session['show'], 'teams': count}
            for session, count in zip(sessions_out, counts, strict=True)]


def _ratio(value):
    return round(float(value), 6)


def _fraction_text(value):
    return f'{value.numerator}/{value.denominator}'


def _public_conditions(cond):
    return {'title': cond['title'], 'as_of': policy.utc(cond['now']),
            'leave_by': policy.utc(cond['deadline']), 'formats': cond['formats'],
            'party': cond['party'], 'buffer': cond['buffer']}


def _report(measured, sessions_out, counts):
    return {
        'allocation': _allocation_list(sessions_out, counts),
        'blocked_teams': sum(counts),
        'teams': measured['teams'],
        'pairings': measured['pairings'],
        'min_reception': _ratio(measured['min_reception']),
        'min_reception_pairing': measured['min_pairing'],
        'average_reception': _ratio(measured['average_reception']),
        'max_reception': _ratio(measured['max_reception']),
        'max_reception_pairing': measured['max_pairing'],
        'min_big_bus_nights': measured['min_big_bus_nights'],
        'min_big_bus_pairing': measured['min_big_bus_pairing'],
        'average_big_bus_nights': _ratio(measured['average_big_bus_nights']),
        'max_big_bus_nights': measured['max_big_bus_nights'],
        'max_big_bus_pairing': measured['max_big_bus_pairing'],
    }


# -- trial -----------------------------------------------------------------
def trial(db, body):
    cond = conditions(body.get('query'))
    specs = session_specs(body.get('sessions'))
    east = slips(body.get('east'), 'east')
    west = slips(body.get('west'), 'west')
    known = links(body.get('known'))
    known = _merge_recognised(db, east, west, known)
    sessions_out, missing = resolve(db, specs, cond, gates.snapshot(db))
    if missing:
        raise ServiceError(409, 'session_unavailable',
                           'Circled screening is not active: ' + ', '.join(missing))
    caps = [session['team_capacity'] for session in sessions_out]
    board = planner.Board(east, west, known, sessions_out, cond)
    floors_value = floor_value(body['floors']) if body.get('floors') is not None else None
    result = {
        'generation': releases.current(db),
        'gate_epoch': gates.epoch(db),
        'policy_hash': POLICY_HASH,
        'sessions': sessions_out,
        'nights': len(east),
        'teams': planner.TEAMS_PER_NIGHT * len(east),
        'pairings': board.pairings(),
        'conditions': _public_conditions(cond),
        'floors': _floors_out(floors_value),
    }
    given = body.get('allocation')
    if given is not None:
        allocation = allocation_value(given)
        unknown = set(allocation) - {session['key'] for session in sessions_out}
        if unknown:
            raise ValueError(f'Unknown screening in allocation: {sorted(unknown)[0]}')
        counts = [allocation.get(session['key'], 0) for session in sessions_out]
        for count in counts:
            if type(count) is not int or count < 0:
                raise ValueError('Blocked teams must be a nonnegative integer per screening')
        for session, count in zip(sessions_out, counts, strict=True):
            if count > session['team_capacity']:
                raise ServiceError(409, 'insufficient_seats',
                                   f"{session['key']} has only {session['team_capacity']} "
                                   'whole teams left')
        measured = board.measure(allocation, caps)
        report = _report(measured, sessions_out, counts)
        report['meets_floors'] = (_meets(measured, floors_value)
                                  if floors_value is not None else None)
        result.update(report)
        result['chosen'] = report
        result['pool'] = [report]
        result['feasible'] = (report['meets_floors'] if floors_value is not None else None)
        return result

    budget = budget_of(body.get('budget'))
    if budget > sum(caps):
        raise ServiceError(409, 'insufficient_seats',
                           'Not enough remaining seats to block the requested teams')
    rows, feasible, _ = planner.search(board, sessions_out, cond, budget,
                                       floors_value or (Fraction(0), 0))
    if floors_value is None:
        feasible = []
        for row in rows:
            row['meets_floors'] = None
    pool = []
    for row in rows:
        entry = _report(row['measured'], sessions_out, list(row['counts']))
        entry['meets_floors'] = row['meets_floors'] if floors_value is not None else None
        pool.append(entry)
    result['pool'] = pool
    result['budget'] = budget
    if floors_value is not None:
        result['feasible'] = bool(feasible)
        result['feasible_count'] = len(feasible)
        chosen = _choose(feasible, sessions_out)
    else:
        result['feasible'] = None
        chosen = _best(rows, sessions_out)
    result['chosen'] = chosen
    result['lowest'] = {
        'min_reception': min(entry['min_reception'] for entry in pool),
        'min_big_bus_nights': min(entry['min_big_bus_nights'] for entry in pool),
    }
    return result


def _meets(measured, floors_value):
    return (measured['min_reception'] >= floors_value[0]
            and measured['min_big_bus_nights'] >= floors_value[1])


def _entry(row, sessions_out):
    entry = _report(row['measured'], sessions_out, list(row['counts']))
    entry['meets_floors'] = row.get('meets_floors')
    return entry


def _choose(feasible, sessions_out):
    chosen, frontier = planner.choose(feasible)
    if chosen is None:
        return None
    entry = _entry(chosen, sessions_out)
    entry['meets_floors'] = True
    entry['frontier'] = [{'allocation': _option(item, sessions_out)['allocation'],
                          'min_reception': _option(item, sessions_out)['min_reception'],
                          'min_big_bus_nights': item['measured']['min_big_bus_nights']}
                         for item in frontier]
    return entry


def _best(rows, sessions_out):
    if not rows:
        return None
    best = max(rows, key=lambda row: (row['measured']['min_reception'],
                                      row['measured']['min_big_bus_nights'],
                                      tuple(-count for count in row['counts'])))
    return _entry(best, sessions_out)


def _floors_out(floors_value):
    if floors_value is None:
        return None
    return {'reception': _ratio(floors_value[0]),
            'reception_exact': _fraction_text(floors_value[0]),
            'big_bus_nights': floors_value[1]}


# -- signing ---------------------------------------------------------------
def sign(db, body):
    if open_charter(db) is not None:
        raise ServiceError(409, 'charter_open', 'Only one un-dispatched charter may exist')
    cond = conditions(body.get('query'))
    specs = session_specs(body.get('sessions'))
    east = slips(body.get('east'), 'east')
    west = slips(body.get('west'), 'west')
    known = _merge_recognised(db, east, west, links(body.get('known')))
    floors_value = floor_value(body.get('floors'))
    budget = budget_of(body.get('budget'))
    sessions_out, missing = resolve(db, specs, cond, None)
    if missing:
        raise ServiceError(409, 'session_unavailable',
                           'Circled screening is not active: ' + ', '.join(missing))
    caps = [session['team_capacity'] for session in sessions_out]
    if budget > sum(caps):
        raise ServiceError(409, 'insufficient_seats',
                           'Not enough remaining seats to block the requested teams')
    board = planner.Board(east, west, known, sessions_out, cond)
    rows, feasible, _ = planner.search(board, sessions_out, cond, budget, floors_value)
    if not feasible:
        raise ServiceError(409, 'no_allocation',
                           'No split of the blocked teams meets both floors')
    chosen, _ = planner.choose(feasible)
    measured = chosen['measured']
    keys = [session['key'] for session in sessions_out]
    reason = (f"Split {', '.join(f'{key}:{count}' for key, count in zip(keys, chosen['counts']))} "
              f"teams: the highest worst-case reception among splits meeting both floors, "
              f"keeping at least {measured['min_big_bus_nights']} big-bus night(s).")
    charter_id = uuid.uuid4().hex
    db.execute("""
        INSERT INTO charters(charter,status,conditions,east,west,sessions,budget,allocation,
            floor_reception,floor_big_bus,reason,generation,gate_epoch,policy_hash)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (charter_id, 'open', encode(cond), encode(east), encode(west),
          encode([list(spec) for spec in specs]), budget,
          encode(dict(zip(keys, chosen['counts']))),
          _fraction_text(measured['min_reception']), measured['min_big_bus_nights'], reason,
          releases.current(db), gates.epoch(db), POLICY_HASH))
    signed = {'floors': _floors_out((measured['min_reception'],
                                     measured['min_big_bus_nights']))}
    return read(db, {'charter': charter_id}) | signed


# -- reading ---------------------------------------------------------------
def _load(db, body):
    name = body.get('charter')
    if not isinstance(name, str) or not name:
        raise ValueError('charter must be an identifier')
    record = db.execute('SELECT * FROM charters WHERE charter=?', (name,)).fetchone()
    if record is None:
        raise ServiceError(404, 'unknown_charter', 'Charter was never signed')
    return record


def read(db, body):
    record = _load(db, body)
    known = _recognised(db, json.loads(record['east']), json.loads(record['west']))
    result = {
        'charter': record['charter'],
        'status': record['status'],
        'signed_generation': record['generation'],
        'signed_gate_epoch': record['gate_epoch'],
        'policy_hash': record['policy_hash'],
        'conditions': _public_conditions(json.loads(record['conditions'])),
        'sessions': [{'venue': venue, 'show': show}
                     for venue, show in json.loads(record['sessions'])],
        'budget': record['budget'],
        'signed_allocation': _signed_map(record),
        'floors': _floors_out(_floors(record)),
        'reason': record['reason'],
        'recognitions': [list(pair) for pair in known],
        'created_at': record['created_at'],
        'dispatched': record['status'] == 'dispatched',
    }
    if record['status'] == 'dispatched':
        result['dispatch'] = {
            'generation': record['dispatch_generation'],
            'allocation': json.loads(record['dispatch_allocation']),
            'report': json.loads(record['dispatch_report']),
            'nights': json.loads(record['dispatch_destinations']),
            'dispatched_at': record['dispatched_at'],
        }
    return result


def _standing(db, record, overlay=None, rows=None):
    """Whether the signed promise can still be met, and with which splits."""
    result = {'charter': record['charter'], 'generation': releases.current(db),
              'gate_epoch': gates.epoch(db), 'floors': _floors_out(_floors(record))}
    try:
        usable = _usable(db, record, overlay, rows)
    except ServiceError as exc:
        return result | {'preserved': False, 'reason': exc.code, 'detail': str(exc),
                         'usable': []}
    result['preserved'] = bool(usable)
    result['usable'] = usable
    if not usable:
        result['reason'] = 'floor_unreachable'
    return result


def options(db, body):
    record = _load(db, body)
    standing = _standing(db, record)
    if standing['preserved']:
        standing['chosen'] = _preferred(record, standing['usable'])
    return standing


# -- recognition -----------------------------------------------------------
def recognise(db, body):
    """Recognise one night, either before signing or on the open charter.

    Late records may arrive while the desk is still trialling a batch, so a
    recognition is keyed on the route-slip content and carries over to the
    signed charter when it uses the same slips.
    """
    record = None
    if body.get('charter') is not None:
        record = _load(db, body)
        if record['status'] != 'open':
            raise ServiceError(409, 'charter_closed',
                               'A dispatched charter no longer accepts recognition')
        east = json.loads(record['east'])
        west = json.loads(record['west'])
        charter_id = record['charter']
    else:
        east = slips(body.get('east_slips'), 'east')
        west = slips(body.get('west_slips'), 'west')
        charter_id = None
    east_id = policy.key(body.get('east'))
    west_id = policy.key(body.get('west'))
    east_ids = {slip['slip'] for slip in east}
    west_ids = {slip['slip'] for slip in west}
    if east_id not in east_ids or west_id not in west_ids:
        raise ValueError('A recognised night refers to an unknown slip')
    known = _recognised(db, east, west)
    batch = _batch(east, west)
    if (east_id, west_id) in known:
        return _recognise_result(db, charter_id, east, west) | {'recognised': False}
    if any(pair[0] == east_id for pair in known) or any(pair[1] == west_id for pair in known):
        raise ServiceError(409, 'slip_conflict', 'A slip can belong to only one recognised night')
    db.execute('INSERT INTO charter_recognitions(batch,east_slip,west_slip) VALUES (?,?,?)',
               (batch, east_id, west_id))
    return _recognise_result(db, charter_id, east, west) | {'recognised': True}


def _recognise_result(db, charter_id, east, west):
    if charter_id is not None:
        fresh = db.execute('SELECT * FROM charters WHERE charter=?', (charter_id,)).fetchone()
        return _standing(db, fresh)
    return {'recognised': True, 'recognitions': [list(pair) for pair in _recognised(db, east, west)]}


# -- dispatch --------------------------------------------------------------
def plan(db, body):
    record = _load(db, body)
    if record['status'] != 'open':
        raise ServiceError(409, 'charter_closed', 'The charter is already dispatched')
    standing = _standing(db, record)
    if not standing['preserved']:
        raise ServiceError(409, 'charter_suspended',
                           'No split can honour the signed floors under current conditions')
    given = body.get('allocation')
    if given is None:
        chosen = _preferred(record, standing['usable'])
    else:
        wanted = allocation_value(given)
        chosen = next((option for option in standing['usable']
                       if _as_map(option['allocation']) == wanted), None)
        if chosen is None:
            raise ServiceError(409, 'allocation_unavailable',
                               'The requested split cannot honour the signed floors')
    db.execute("""
        INSERT INTO charter_plans(charter,allocation,generation,gate_epoch) VALUES (?,?,?,?)
        ON CONFLICT(charter) DO UPDATE SET allocation=excluded.allocation,
            generation=excluded.generation, gate_epoch=excluded.gate_epoch,
            created_at=CURRENT_TIMESTAMP
    """, (record['charter'], encode(_as_map(chosen['allocation'])),
          releases.current(db), gates.epoch(db)))
    return {'charter': record['charter'], 'generation': releases.current(db),
            'gate_epoch': gates.epoch(db), 'allocation': chosen['allocation'],
            'min_reception': chosen['min_reception'],
            'min_big_bus_nights': chosen['min_big_bus_nights']}


def _planned_map(db, record):
    row = db.execute('SELECT allocation FROM charter_plans WHERE charter=?',
                     (record['charter'],)).fetchone()
    return json.loads(row['allocation']) if row is not None else _signed_map(record)


def dispatch(db, body):
    record = _load(db, body)
    east_id = policy.key(body.get('east'))
    west_id = policy.key(body.get('west'))
    if record['status'] == 'dispatched':
        if json.loads(record['dispatch_report']) == [east_id, west_id]:
            return read(db, {'charter': record['charter']})
        raise ServiceError(409, 'already_dispatched', 'The charter has already been dispatched')
    east_ids = {slip['slip'] for slip in json.loads(record['east'])}
    west_ids = {slip['slip'] for slip in json.loads(record['west'])}
    if east_id not in east_ids or west_id not in west_ids:
        raise ValueError("Tonight's report refers to an unknown slip")
    known = _recognised(db, json.loads(record['east']), json.loads(record['west']))
    for known_east, known_west in known:
        if known_east == east_id and known_west != west_id:
            raise ServiceError(409, 'report_conflict',
                               'The east slip is already recognised for another night')
        if known_west == west_id and known_east != east_id:
            raise ServiceError(409, 'report_conflict',
                               'The west slip is already recognised for another night')
    planned = _planned_map(db, record)
    try:
        cond, sessions_out, caps, board = _live(db, record, gates.snapshot(db))
    except ServiceError as exc:
        raise ServiceError(409, 'charter_suspended', str(exc)) from exc
    allocation = {session['key']: planned.get(session['key'], 0) for session in sessions_out}
    if any(allocation[session['key']] > cap for session, cap in zip(sessions_out, caps, strict=True)):
        raise ServiceError(409, 'charter_suspended',
                           'The planned split no longer fits the seats left')
    measured = board.measure(allocation, caps)
    if not _meets(measured, _floors(record)):
        raise ServiceError(409, 'charter_suspended',
                           'The planned split can no longer honour the signed floors')
    nights, seated = board.destinations([(east_id, west_id)], allocation, caps)
    db.execute("""
        UPDATE charters SET status='dispatched', dispatched_at=CURRENT_TIMESTAMP,
            dispatch_generation=?, dispatch_report=?, dispatch_allocation=?,
            dispatch_destinations=? WHERE charter=? AND status='open'
    """, (releases.current(db), encode([east_id, west_id]), encode(allocation), encode(nights),
          record['charter']))
    return read(db, {'charter': record['charter']}) | {
        'seated': seated, 'big_bus': seated >= planner.BIG_BUS_TEAMS}


# -- schedule changes ------------------------------------------------------
def schedule_preserved(db, rows=None):
    """Whether the open charter's promise survives a proposed release content.

    ``rows`` is a candidate row mapping when previewing a draft change; the live
    release is used when it is omitted.
    """
    record = open_charter(db)
    if record is None:
        return None
    result = {'charter': record['charter'], 'floors': _floors_out(_floors(record))}
    try:
        _usable(db, record, None, rows)
    except ServiceError as exc:
        return result | {'preserved': False, 'reason': exc.code, 'detail': str(exc)}
    return result | {'preserved': True}
