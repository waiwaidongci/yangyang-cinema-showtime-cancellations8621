"""Night charter rebooking: pairing maths, samples, signing and dispatch."""
import itertools
import time
import unittest

from service import charter as planner
from service.errors import ServiceError
from tests import DomainTestCase


def teams(letters, first, second):
    return [{'travel': dict(first if mark == '甲' else second)} for mark in letters]


EAST = {'orb': 15, 'bay': 40}
WEST = {'orb': 25, 'bay': 20}
EAST_SLIPS = ['甲甲', '甲甲', '甲甲', '甲乙']
WEST_SLIPS = ['甲甲', '甲甲', '乙乙', '乙乙']
QUERY = {'title': 'river', 'as_of': '2026-11-07T23:30+08:00',
         'leave_by': '2026-11-08T02:00+08:00', 'formats': ['2D'], 'party': 3, 'buffer': 5}
SCREENINGS = [{'venue': 'orb', 'show': 'night-7'}, {'venue': 'bay', 'show': 'late-8'}]


def slips(letters_list, first=EAST, second=WEST):
    return [{'slip': str(index + 1), 'teams': teams(mark, first, second)}
            for index, mark in enumerate(letters_list)]


def show_row(identifier, venue, hall, show, starts, seats, title='river', runtime=60):
    return {'id': identifier, 'venue': venue, 'hall': hall, 'show': show, 'revision': 1,
            'issued': '2026-11-07T16:00+08:00', 'state': 'scheduled', 'title': title,
            'format': '2D', 'starts': starts, 'runtime': runtime, 'seats': seats}


def screening(venue, show, starts, ends, seats, title='river', kind='2D'):
    from service.policy import minute
    return {'key': f'{venue}/{show}', 'venue': venue, 'show': show, 'title': title,
            'format': kind, 'seats': seats, 'starts': minute(starts), 'ends': minute(ends)}


def condition(**overrides):
    from service.policy import minute
    base = {'title': 'river', 'now': minute('2026-11-07T23:30+08:00'),
            'deadline': minute('2026-11-08T02:00+08:00'), 'formats': {'2D'},
            'party': 3, 'buffer': 5}
    return base | overrides


SIX = [screening('orb', 'night-7', '2026-11-07T23:55+08:00', '2026-11-08T01:19+08:00', 6),
       screening('bay', 'late-8', '2026-11-08T00:10+08:00', '2026-11-08T01:34+08:00', 6)]
SMALL = [screening('orb', 'night-7', '2026-11-07T23:55+08:00', '2026-11-08T01:19+08:00', 6),
         screening('bay', 'late-8', '2026-11-08T00:10+08:00', '2026-11-08T01:34+08:00', 3)]


class PairingMaths(unittest.TestCase):
    def board(self, sessions, known=(), east=None, west=None):
        return planner.Board(east or slips(EAST_SLIPS), west or slips(WEST_SLIPS),
                             list(known), sessions, condition())

    def test_sample_averages_match_the_desk_figures(self):
        board = self.board(SMALL)
        self.assertEqual(board.measure({'orb/night-7': 2, 'bay/late-8': 1}, [2, 1])['min_reception'], 0.5625)
        self.assertEqual(
            float(board.measure({'orb/night-7': 2, 'bay/late-8': 1}, [2, 1])['average_reception']),
            0.625)
        self.assertEqual(
            float(board.measure({'orb/night-7': 1, 'bay/late-8': 1}, [1, 1])['average_reception']),
            0.40625)

    def test_average_matches_explicit_enumeration(self):
        board = self.board(SIX)
        caps = [2, 2]
        allocation = {'orb/night-7': 2, 'bay/late-8': 1}
        measured = board.measure(allocation, caps)
        scores = [[board.seats(i, j, caps) for j in range(4)] for i in range(4)]
        totals = [sum(scores[i][perm[i]] for i in range(4))
                  for perm in itertools.permutations(range(4))]
        self.assertEqual(measured['min_seated'], min(totals))
        self.assertEqual(measured['max_seated'], max(totals))
        self.assertEqual(measured['average_seated'], sum(totals) / len(totals))
        self.assertEqual(measured['min_big_bus_nights'],
                         min(sum(1 for count in [scores[i][perm[i]] for i in range(4)]
                                 if count >= 3) for perm in itertools.permutations(range(4))))
        self.assertEqual(measured['pairings'], 24)

    def test_known_nights_shrink_the_pairing_space(self):
        known = [('1', '1')]
        board = self.board(SIX, known=known)
        self.assertEqual(board.pairings(), 6)
        report = board.measure({'orb/night-7': 2, 'bay/late-8': 1}, [2, 2])
        self.assertTrue(all(pair == ('1', '1') or pair[0] != '1' for pair in report['min_pairing']))
        self.assertEqual(len(report['min_pairing']), 4)

    def test_team_with_two_destinations_is_sent_once(self):
        sessions = [screening('orb', 'night-7', '2026-11-07T23:55+08:00',
                              '2026-11-08T01:19+08:00', 9),
                    screening('bay', 'late-8', '2026-11-08T00:10+08:00',
                              '2026-11-08T01:34+08:00', 9)]
        both = [{'travel': {'orb': 15, 'bay': 20}}]
        self.assertEqual(planner.seat_night(
            [planner.reach_mask(team['travel'], sessions, condition()) for team in both], [2, 2])[0], 1)

    def test_doubling_party_and_seats_keeps_the_rates(self):
        doubled = [screening('orb', 'night-7', '2026-11-07T23:55+08:00',
                             '2026-11-08T01:19+08:00', 12),
                   screening('bay', 'late-8', '2026-11-08T00:10+08:00',
                             '2026-11-08T01:34+08:00', 6)]
        once = self.board(SMALL).measure({'orb/night-7': 2, 'bay/late-8': 1}, [2, 1])
        twice = self.board(doubled).measure({'orb/night-7': 2, 'bay/late-8': 1}, [2, 1])
        self.assertEqual(once['average_reception'], twice['average_reception'])
        self.assertEqual(once['min_reception'], twice['min_reception'])

    def test_repeated_runs_are_identical_and_fast(self):
        board = self.board(SMALL)
        first = board.measure({'orb/night-7': 2, 'bay/late-8': 1}, [2, 1])
        start = time.perf_counter()
        for _ in range(30):
            self.assertEqual(board.measure({'orb/night-7': 2, 'bay/late-8': 1}, [2, 1]), first)
        self.assertLess((time.perf_counter() - start) / 30, 0.1)

    def test_allocation_must_fit_the_remaining_seats(self):
        rows, _, caps = planner.search(self.board(SMALL), SMALL, condition(), 3, (0, 0))
        self.assertEqual(caps, [2, 1])
        self.assertTrue(all(sum(row['counts']) == 3 for row in rows))
        self.assertTrue(all(row['counts'][0] <= 2 and row['counts'][1] <= 1 for row in rows))


class CharterFlow(DomainTestCase):
    def setUp(self):
        super().setUp()
        self.call('seed', {'seed': 'charter', 'rows': [
            show_row('orb-7a', 'orb', 'A', 'night-7', '2026-11-07T23:55+08:00', 6),
            show_row('bay-8a', 'bay', 'A', 'late-8', '2026-11-08T00:10+08:00', 6),
        ]})
        self.batch = {'query': QUERY, 'sessions': SCREENINGS,
                      'east': slips(EAST_SLIPS), 'west': slips(WEST_SLIPS)}

    def trial(self, **extra):
        return self.call('charter-trial', self.batch | extra)

    def test_trial_reports_bounds_and_average(self):
        report = self.trial(budget=3)
        self.assertEqual(report['pairings'], 24)
        self.assertEqual(report['chosen']['average_reception'], 0.75)
        self.assertEqual(report['chosen']['min_reception'], 0.6875)
        self.assertEqual(report['chosen']['min_big_bus_nights'], 2)
        self.assertIsNone(report['chosen']['meets_floors'])
        self.assertIsNone(report['feasible'])

    def test_named_allocation_is_measured_directly(self):
        report = self.trial(allocation={'orb/night-7': 2, 'bay/late-8': 1})
        self.assertEqual(report['chosen']['average_reception'], 0.75)
        self.assertEqual(report['chosen']['min_reception'], 0.6875)
        self.assertTrue(all(entry['teams'] >= 0 for entry in report['chosen']['allocation']))

    def test_impossible_allocation_is_refused(self):
        with self.assertRaises(ServiceError) as failed:
            self.trial(allocation={'orb/night-7': 3, 'bay/late-8': 1})
        self.assertEqual(failed.exception.code, 'insufficient_seats')

    def test_sign_refuses_when_no_split_meets_the_floors(self):
        with self.assertRaises(ServiceError) as failed:
            self.call('charter-sign', self.batch | {'budget': 3,
                                                    'floors': {'reception': 0.9,
                                                               'big_bus_nights': 3}})
        self.assertEqual(failed.exception.code, 'no_allocation')

    def test_sign_picks_the_best_met_split_and_records_a_reason(self):
        signed = self.call('charter-sign', self.batch | {'budget': 3, 'floors': {
            'reception': '1/2', 'big_bus_nights': 1}})
        self.assertEqual(signed['signed_allocation'], {'orb/night-7': 1, 'bay/late-8': 2})
        self.assertEqual(signed['floors'], {'reception': 0.6875, 'reception_exact': '11/16',
                                            'big_bus_nights': 2})
        self.assertIn('highest worst-case reception', signed['reason'])

    def test_signed_pair_is_never_dominated(self):
        from fractions import Fraction
        rows, feasible, _ = planner.search(
            planner.Board(slips(EAST_SLIPS), slips(WEST_SLIPS), [], SIX, condition()),
            SIX, condition(), 3, (Fraction(1, 2), 1))
        self.assertEqual(len(feasible), 2)
        chosen, frontier = planner.choose(feasible)
        for other in feasible:
            if other is chosen:
                continue
            self.assertFalse(
                other['measured']['min_reception'] >= chosen['measured']['min_reception']
                and other['measured']['min_big_bus_nights'] >= chosen['measured']['min_big_bus_nights']
                and (other['measured']['min_reception'] > chosen['measured']['min_reception']
                     or other['measured']['min_big_bus_nights'] > chosen['measured']['min_big_bus_nights']))

    def test_only_one_open_charter_exists(self):
        body = self.batch | {'budget': 3, 'floors': {'reception': '1/2', 'big_bus_nights': 1}}
        self.call('charter-sign', body)
        with self.assertRaises(ServiceError) as failed:
            self.call('charter-sign', body)
        self.assertEqual(failed.exception.code, 'charter_open')

    def sign(self):
        return self.call('charter-sign', self.batch | {
            'budget': 3, 'floors': {'reception': '1/2', 'big_bus_nights': 1}})

    def test_late_recognition_applies_to_later_trials(self):
        self.call('charter-recognise', {'east_slips': slips(EAST_SLIPS),
                                        'west_slips': slips(WEST_SLIPS),
                                        'east': '1', 'west': '2'})
        report = self.trial(budget=3)
        self.assertEqual(report['pairings'], 6)

    def test_recognition_carries_from_trial_into_the_signed_charter(self):
        self.call('charter-recognise', {'east_slips': slips(EAST_SLIPS),
                                        'west_slips': slips(WEST_SLIPS),
                                        'east': '1', 'west': '2'})
        signed = self.sign()
        self.assertEqual(signed['recognitions'], [['1', '2']])

    def test_switch_the_split_to_survive_an_exclusion(self):
        signed = self.sign()
        self.call('exclude', {'id': 'orb-7a', 'reason': 'temporary check', 'expected_epoch': 0})
        options = self.call('charter-options', {'charter': signed['charter']})
        self.assertTrue(options['preserved'])
        self.assertEqual(len(options['usable']), 2)

    def test_a_schedule_change_that_breaks_the_promise_is_refused(self):
        self.sign()
        self.call('stage-rows', {'draft': 'drop', 'rows': [{'id': 'bay-8a', 'op': 'withdraw'}]})
        with self.assertRaises(ServiceError) as failed:
            self.call('publish', {'draft': 'drop', 'expected_generation': 1})
        self.assertEqual(failed.exception.code, 'charter_suspended')

    def test_trial_release_reports_the_charter_outcome(self):
        self.sign()
        self.call('stage-rows', {'draft': 'drop', 'rows': [{'id': 'bay-8a', 'op': 'withdraw'}]})
        outcome = self.call('trial-release', {'draft': 'drop', 'expected_generation': 1,
                                              'review': 'r1', 'expected_epoch': 0,
                                              'queries': [QUERY | {'travel': {'orb': 15,
                                                                              'bay': 20}}]})
        self.assertFalse(outcome['permitted'])
        self.assertFalse(outcome['charter']['preserved'])

    def test_dispatch_is_fixed_before_the_report_and_closes_the_charter(self):
        signed = self.sign()
        self.call('charter-plan', {'charter': signed['charter'],
                                   'allocation': {'orb/night-7': 1, 'bay/late-8': 2}})
        dispatched = self.call('charter-dispatch', {'charter': signed['charter'],
                                                    'east': '4', 'west': '3'})
        self.assertTrue(dispatched['dispatched'])
        self.assertEqual(dispatched['dispatch']['report'], ['4', '3'])
        again = self.call('charter-dispatch', {'charter': signed['charter'], 'east': '4', 'west': '3'})
        self.assertEqual(again['dispatch']['report'], ['4', '3'])
        read = self.call('charter-read', {'charter': signed['charter']})
        self.assertEqual(read['dispatch']['allocation'], {'orb/night-7': 1, 'bay/late-8': 2})
        self.assertEqual(read['floors']['big_bus_nights'], 2)

    def test_report_that_contradicts_a_recognised_night_is_refused(self):
        signed = self.sign()
        self.call('charter-recognise', {'charter': signed['charter'], 'east': '1', 'west': '2'})
        with self.assertRaises(ServiceError) as failed:
            self.call('charter-dispatch', {'charter': signed['charter'],
                                           'east': '1', 'west': '3'})
        self.assertEqual(failed.exception.code, 'report_conflict')

    def test_a_survivable_change_keeps_the_charter(self):
        signed = self.sign()
        self.call('stage-rows', {'draft': 'add', 'rows': [
            show_row('extra', 'orb', 'C', 'other', '2026-11-07T22:00+08:00', 2)]})
        self.assertEqual(self.call('publish', {'draft': 'add', 'expected_generation': 1})['generation'], 2)
        options = self.call('charter-options', {'charter': signed['charter']})
        self.assertTrue(options['preserved'])
        dispatched = self.call('charter-dispatch', {'charter': signed['charter'],
                                                    'east': '1', 'west': '2'})
        self.assertEqual(dispatched['dispatch']['report'], ['1', '2'])
        self.assertEqual(dispatched['dispatch']['generation'], 2)

    def test_exclusion_suspends_then_restore_allows_dispatch(self):
        signed = self.sign()
        self.call('exclude', {'id': 'orb-7a', 'reason': 'temporary check', 'expected_epoch': 0})
        self.call('exclude', {'id': 'bay-8a', 'reason': 'temporary check', 'expected_epoch': 1})
        with self.assertRaises(ServiceError) as failed:
            self.call('charter-dispatch', {'charter': signed['charter'],
                                           'east': '1', 'west': '2'})
        self.assertEqual(failed.exception.code, 'charter_suspended')
        self.call('restore', {'id': 'orb-7a', 'reason': 'cleared', 'expected_epoch': 2})
        self.call('restore', {'id': 'bay-8a', 'reason': 'cleared', 'expected_epoch': 3})
        dispatched = self.call('charter-dispatch', {'charter': signed['charter'],
                                                    'east': '1', 'west': '2'})
        self.assertTrue(dispatched['dispatched'])

    def test_dispatch_is_suspended_when_no_split_survives(self):
        signed = self.sign()
        self.call('exclude', {'id': 'orb-7a', 'reason': 'temporary check', 'expected_epoch': 0})
        self.call('exclude', {'id': 'bay-8a', 'reason': 'temporary check', 'expected_epoch': 1})
        with self.assertRaises(ServiceError) as failed:
            self.call('charter-dispatch', {'charter': signed['charter'],
                                           'east': '1', 'west': '2'})
        self.assertEqual(failed.exception.code, 'charter_suspended')


class CharterTiming(DomainTestCase):
    def test_thirty_trials_stay_under_the_p95_budget(self):
        self.call('seed', {'seed': 'timing', 'rows': [
            show_row('orb-7a', 'orb', 'A', 'night-7', '2026-11-07T23:55+08:00', 6),
            show_row('bay-8a', 'bay', 'A', 'late-8', '2026-11-08T00:10+08:00', 6),
        ]})
        batch = {'query': QUERY, 'sessions': SCREENINGS, 'east': slips(EAST_SLIPS),
                 'west': slips(WEST_SLIPS), 'budget': 3}
        times, answers = [], set()
        for _ in range(30):
            start = time.perf_counter()
            report = self.call('charter-trial', batch)
            times.append(time.perf_counter() - start)
            answers.add((report['chosen']['average_reception'],
                         report['chosen']['min_reception'],
                         report['chosen']['min_big_bus_nights']))
        self.assertEqual(len(answers), 1)
        times.sort()
        self.assertLess(times[int(0.95 * len(times)) - 1], 0.1)
