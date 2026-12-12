"""Pure planning maths for night charter rebooking.

Two stations each hand in one route slip per night.  A slip names its two teams
and, for every cinema, the minutes each team needs to get there.  The two
stations record the same nights, but the dates are illegible; only the slip
numbers survive.  An east slip and a west slip belong to the same night only
when a late record says so.  Slips with identical content are still distinct
because each keeps its own number.

A night seats as many of its four teams as the blocked seats allow.  A team
either watches together in one screening or stays behind, and it is sent at most
once even when several screenings are reachable.  Reception over the batch is
the share of teams seated; the fleet's big-bus nights are the nights seating at
least three teams.

Every one-to-one pairing consistent with the recognised slips is treated as
equally likely.  This module reports the worst-case reception, the worst-case
number of big-bus nights and the exact uniform average reception, each with a
witness pairing.  A pairing's total is a sum of independent per-night scores,
so the worst case is a minimum-cost perfect matching and the average is
closed-form: no factorial enumeration, and repeated runs are bit-identical.
"""

from fractions import Fraction
from math import factorial

BIG_BUS_TEAMS = 3
TEAMS_PER_SLIP = 2
TEAMS_PER_NIGHT = 2 * TEAMS_PER_SLIP
MIN_SLIPS = 4
MAX_SLIPS = 12
MAX_SESSIONS = 4


def can_attend(travel, session, cond):
    """Whether one team can catch one screening, as in the normal lookup."""
    if session['title'] != cond['title']:
        return False
    if cond['formats'] and session['format'] not in cond['formats']:
        return False
    minutes = travel.get(session['venue'])
    if minutes is None:
        return False
    if session['starts'] < cond['now'] + minutes + cond['buffer']:
        return False
    return session['ends'] <= cond['deadline']


def reach_mask(travel, sessions, cond):
    mask = 0
    for index, session in enumerate(sessions):
        if can_attend(travel, session, cond):
            mask |= 1 << index
    return mask


def _slots(caps):
    slots = []
    for index, capacity in enumerate(caps):
        # A night has four teams, so a deeper block never seats more.
        for _ in range(min(capacity, TEAMS_PER_NIGHT)):
            slots.append(index)
    return slots


def seat_night(masks, caps):
    """Maximum teams seated under per-screening caps, plus one destination each.

    Returns ``(count, assignment)`` where ``assignment[i]`` is a screening
    index or ``None``.  Teams are matched to screening slots, so a team with
    several reachable screenings is still sent only once.
    """
    slots = _slots(caps)
    team_slot = [-1] * len(masks)
    slot_team = [-1] * len(slots)

    def augment(team, seen):
        for position, session in enumerate(slots):
            if position in seen or not (masks[team] >> session) & 1:
                continue
            seen.add(position)
            holder = slot_team[position]
            if holder == -1 or augment(holder, seen):
                slot_team[position] = team
                team_slot[team] = position
                return True
        return False

    for team in sorted(range(len(masks)), key=lambda item: (bin(masks[item]).count('1'), item)):
        augment(team, set())
    assignment = [None if position < 0 else slots[position] for position in team_slot]
    return sum(position >= 0 for position in team_slot), assignment


def hungarian(cost):
    """Minimum-cost perfect matching on a square integer matrix.

    Returns the column chosen for each row.  Ties break on scan order, which
    keeps repeated runs deterministic.
    """
    size = len(cost)
    if size == 0:
        return []
    infinity = float('inf')
    u = [0] * (size + 1)
    v = [0] * (size + 1)
    p = [0] * (size + 1)
    way = [0] * (size + 1)
    for row in range(1, size + 1):
        p[0] = row
        column0 = 0
        minv = [infinity] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[column0] = True
            row0 = p[column0]
            delta = infinity
            column1 = 0
            for column in range(1, size + 1):
                if used[column]:
                    continue
                current = cost[row0 - 1][column - 1] - u[row0] - v[column]
                if current < minv[column]:
                    minv[column] = current
                    way[column] = column0
                if minv[column] < delta:
                    delta = minv[column]
                    column1 = column
            for column in range(size + 1):
                if used[column]:
                    u[p[column]] += delta
                    v[column] -= delta
                else:
                    minv[column] -= delta
            column0 = column1
            if p[column0] == 0:
                break
        while True:
            column1 = way[column0]
            p[column0] = p[column1]
            column0 = column1
            if column0 == 0:
                break
    assignment = [0] * size
    for column in range(1, size + 1):
        assignment[p[column] - 1] = column - 1
    return assignment


def assignment_value(matrix, maximise=False):
    """(value, column per row) for a min or max perfect matching."""
    if not matrix:
        return 0, []
    cost = [[-value for value in line] for line in matrix] if maximise else matrix
    columns = hungarian(cost)
    return sum(matrix[row][columns[row]] for row in range(len(matrix))), columns


def compose(capacities, budget):
    """Every way to block exactly ``budget`` whole teams across the screenings."""
    caps = [min(capacity, budget, TEAMS_PER_NIGHT * MAX_SLIPS) for capacity in capacities]
    result = []

    def walk(index, left, chosen):
        if index == len(caps):
            if left == 0:
                result.append(tuple(chosen))
            return
        for count in range(min(caps[index], left) + 1):
            chosen.append(count)
            walk(index + 1, left - count, chosen)
            chosen.pop()

    walk(0, budget, [])
    return result


def frontier(rows, fields=('min_reception', 'min_big_bus_nights')):
    """Indices of rows not dominated on ``fields`` (all maximised)."""
    keep = []
    for index, row in enumerate(rows):
        dominated = any(
            other_index != index
            and all(other[field] >= row[field] for field in fields)
            and any(other[field] > row[field] for field in fields)
            for other_index, other in enumerate(rows)
        )
        if not dominated:
            keep.append(index)
    return keep


class Board:
    """All pairing-dependent scores for one plan on one set of screenings."""

    def __init__(self, east, west, known, sessions, cond):
        self.east = east
        self.west = west
        self.sessions = sessions
        self.cond = cond
        self.east_ids = [slip['slip'] for slip in east]
        self.west_ids = [slip['slip'] for slip in west]
        self.size = len(east)
        self.index_east = {name: position for position, name in enumerate(self.east_ids)}
        self.index_west = {name: position for position, name in enumerate(self.west_ids)}
        self.known = self._links(known)
        self.east_masks = [[reach_mask(team['travel'], sessions, cond) for team in slip['teams']]
                           for slip in east]
        self.west_masks = [[reach_mask(team['travel'], sessions, cond) for team in slip['teams']]
                           for slip in west]
        fixed = [(self.index_east[e], self.index_west[w]) for e, w in self.known]
        busy_east = {i for i, _ in fixed}
        busy_west = {j for _, j in fixed}
        self.fixed = fixed
        self.free_east = [i for i in range(self.size) if i not in busy_east]
        self.free_west = [j for j in range(self.size) if j not in busy_west]
        self._cache = {}

    # -- validation ---------------------------------------------------------
    def _links(self, known):
        if len(self.east_ids) != len(self.west_ids) \
                or len(set(self.east_ids)) != len(self.east_ids) \
                or len(set(self.west_ids)) != len(self.west_ids):
            raise ValueError('Both stations need the same number of uniquely numbered slips')
        if not MIN_SLIPS <= self.size <= MAX_SLIPS:
            raise ValueError(f'Each station submits {MIN_SLIPS}–{MAX_SLIPS} slips')
        east_seen, west_seen, pairs = set(), set(), []
        for pair in known or []:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError('A recognised night is a pair of slip numbers')
            east_id, west_id = pair
            if east_id not in self.index_east or west_id not in self.index_west:
                raise ValueError('A recognised night refers to an unknown slip')
            if east_id in east_seen or west_id in west_seen:
                raise ValueError('A slip can belong to only one recognised night')
            east_seen.add(east_id)
            west_seen.add(west_id)
            pairs.append((east_id, west_id))
        return pairs

    # -- scoring ------------------------------------------------------------
    def seats(self, east_index, west_index, caps):
        masks = self.east_masks[east_index] + self.west_masks[west_index]
        return seat_night(masks, caps)[0]

    def _matrices(self, caps):
        key = tuple(caps)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        seated = [[self.seats(i, j, caps) for j in range(self.size)] for i in range(self.size)]
        big = [[1 if count >= BIG_BUS_TEAMS else 0 for count in line] for line in seated]
        known_seated = sum(seated[i][j] for i, j in self.fixed)
        known_big = sum(big[i][j] for i, j in self.fixed)
        seated_cost = [[seated[i][j] for j in self.free_west] for i in self.free_east]
        big_cost = [[big[i][j] for j in self.free_west] for i in self.free_east]
        cached = (known_seated, known_big, seated_cost, big_cost)
        self._cache[key] = cached
        return cached

    def pairings(self):
        return factorial(len(self.free_east))

    def measure(self, allocation, caps):
        """Worst, best and exact average figures for one allocation."""
        known_seated, known_big, seated_cost, big_cost = self._matrices(caps)
        min_extra, min_columns = assignment_value(seated_cost)
        max_extra, max_columns = assignment_value(seated_cost, maximise=True)
        min_big, min_big_columns = assignment_value(big_cost)
        max_big, max_big_columns = assignment_value(big_cost, maximise=True)
        free = len(self.free_east)
        teams = TEAMS_PER_NIGHT * self.size
        average_extra = Fraction(sum(map(sum, seated_cost)), free) if free else Fraction(0)
        average_big = Fraction(sum(map(sum, big_cost)), free) if free else Fraction(0)
        average_seated = known_seated + average_extra
        return {
            'teams': teams,
            'pairings': self.pairings(),
            'min_seated': known_seated + min_extra,
            'min_reception': Fraction(known_seated + min_extra, teams),
            'min_pairing': self._pairing(min_columns),
            'max_seated': known_seated + max_extra,
            'max_reception': Fraction(known_seated + max_extra, teams),
            'max_pairing': self._pairing(max_columns),
            'average_seated': average_seated,
            'average_reception': average_seated / teams,
            'min_big_bus_nights': known_big + min_big,
            'min_big_bus_pairing': self._pairing(min_big_columns),
            'max_big_bus_nights': known_big + max_big,
            'max_big_bus_pairing': self._pairing(max_big_columns),
            'average_big_bus_nights': known_big + average_big,
        }

    def _pairing(self, columns):
        pairs = list(self.known)
        for position, row in enumerate(self.free_east):
            pairs.append((self.east_ids[row], self.west_ids[self.free_west[columns[position]]]))
        return sorted(pairs)

    # -- outputs ------------------------------------------------------------
    def destinations(self, pairing, allocation, caps):
        """Concrete team destinations for a set of fully recognised nights."""
        east_by_id = {slip['slip']: slip for slip in self.east}
        west_by_id = {slip['slip']: slip for slip in self.west}
        nights = []
        seated_total = 0
        for east_id, west_id in sorted(pairing):
            if east_id not in east_by_id or west_id not in west_by_id:
                raise ValueError('A reported night refers to an unknown slip')
            teams = east_by_id[east_id]['teams'] + west_by_id[west_id]['teams']
            masks = [reach_mask(team['travel'], self.sessions, self.cond) for team in teams]
            seated, assignment = seat_night(masks, caps)
            seated_total += seated
            entries = []
            for position, team in enumerate(teams):
                station = 'east' if position < TEAMS_PER_SLIP else 'west'
                slot = assignment[position]
                entries.append({
                    'station': station,
                    'slip': east_id if station == 'east' else west_id,
                    'team': position % TEAMS_PER_SLIP,
                    'travel': dict(team['travel']),
                    'session': None if slot is None else {
                        'key': self.sessions[slot]['key'],
                        'venue': self.sessions[slot]['venue'],
                        'show': self.sessions[slot]['show'],
                    },
                })
            nights.append({'east': east_id, 'west': west_id, 'seated': seated,
                           'big_bus': seated >= BIG_BUS_TEAMS, 'teams': entries})
        return nights, seated_total


def search(board, sessions, cond, budget, floors):
    """All allocations of ``budget`` teams with their measured guarantees.

    ``floors`` is ``(reception Fraction, big-bus integer)``; allocations meeting
    both are also returned separately as ``feasible``.
    """
    caps = [session['seats'] // cond['party'] for session in sessions]
    if budget < 0 or budget > TEAMS_PER_NIGHT * len(board.east):
        raise ValueError('Blocked teams exceed the batch')
    if budget > sum(caps):
        raise ValueError('Not enough remaining seats to block the requested teams')
    rows = []
    for counts in compose(caps, budget):
        measured = board.measure(dict(zip([session['key'] for session in sessions], counts)), caps)
        rows.append({'counts': counts, 'caps': caps, 'measured': measured})
    feasible = []
    for row in rows:
        measured = row['measured']
        reception = Fraction(measured['min_seated'], measured['teams'])
        big = measured['min_big_bus_nights']
        row['meets_floors'] = reception >= floors[0] and big >= floors[1]
        if row['meets_floors']:
            feasible.append(row)
    return rows, feasible, caps


def choose(feasible):
    """Best feasible allocation, with the frontier for transparency.

    The service desk decides the split.  Among the allocations that meet both
    floors it keeps the one with the highest worst-case reception, then the
    most worst-case big-bus nights.  Any allocation that another meets or beats
    on both guarantees at least once is refused, so the signed pair is never
    dominated.
    """
    if not feasible:
        return None, []
    keep = frontier([row['measured'] for row in feasible])
    best = max((feasible[index] for index in keep),
               key=lambda row: (row['measured']['min_reception'],
                                row['measured']['min_big_bus_nights'],
                                tuple(-count for count in row['counts'])))
    return best, [feasible[index] for index in keep]
