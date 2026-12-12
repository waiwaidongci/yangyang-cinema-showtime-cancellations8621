from pathlib import Path
import json
import unittest

from service import policy


class Programme(unittest.TestCase):
    def setUp(self):
        fixture = json.loads((Path(__file__).parents[1] / 'fixtures/inputs.json').read_text())
        self.rows = [policy.validate(row) for row in fixture['rows'][:-1]]
        self.invalid = fixture['rows'][-1]
        self.request = policy.query(fixture['query'])

    def test_overnight_screenings(self):
        result = policy.decide(self.rows, self.request)
        self.assertEqual(result['used'], ['orb-7a', 'bay-8a'])
        self.assertEqual(result['reachable'][0]['spare_minutes'], 5)
        self.assertEqual(result['excluded_counts'], {'cancelled': 1})

    def test_earliest_removed(self):
        self.assertEqual(policy.decide(self.rows[1:], self.request)['next_show'], 'late-8')

    def test_future_cancellation_does_not_apply_yet(self):
        self.rows[2]['issued'] = self.request['now'] + 1
        self.assertEqual(policy.decide(self.rows, self.request)['next_show'], 'night-6')

    def test_tied_revision_cancellation_wins(self):
        self.rows[2]['revision'] = 1
        self.assertNotIn('orb-6a', policy.decide(self.rows, self.request)['used'])

    def test_cleanup_of_unrelated_film_can_block_entry(self):
        show = self.rows[0]
        other = show | {'id': 'other', 'show': 'mid', 'title': 'canopy',
                        'starts': show['starts'] - 90, 'ends': show['starts'] - 9}
        self.assertEqual(policy.decide(self.rows + [other], self.request)['next_show'], 'late-8')
        other['ends'] -= 1
        self.assertEqual(policy.decide(self.rows + [other], self.request)['next_show'], 'night-7')

    def test_identical_hall_name_across_cinemas(self):
        self.assertFalse(policy.conflicting_halls([self.rows[0], self.rows[3]]))

    def test_disagreeing_show_revision_quarantined(self):
        extra = self.rows[0] | {'id': 'typo', 'hall': 'D'}
        result = policy.decide(self.rows + [extra], self.request)
        self.assertEqual(result['excluded_counts']['revision_conflict'], 1)

    def test_lowest_duplicate_seat_count_wins(self):
        extra = self.rows[0] | {'id': 'sale', 'seats': 1}
        self.assertEqual(policy.decide(self.rows + [extra], self.request)['next_show'], 'late-8')

    def test_time_budget_must_cover_last_minute(self):
        deadline = self.rows[0]['ends'] - 1
        self.assertIsNone(policy.decide(self.rows, self.request | {'deadline': deadline})['next_show'])

    def test_offset_required(self):
        with self.assertRaises(ValueError):
            policy.validate(self.invalid)

    def test_utc_and_civil_instant_equivalent(self):
        self.assertEqual(policy.minute('2026-11-08T00:10+08:00'), policy.minute('2026-11-07T16:10Z'))

    def test_empty_index(self):
        self.assertFalse(policy.decide([], self.request)['reachable'])
