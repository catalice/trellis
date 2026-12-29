"""Steps and the watch's calorie estimate: read in Sense's day view, summed per week in Move.
A day with no reading is unknown, never zero."""
from __future__ import annotations

import unittest
from datetime import date
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from trellis.core_watcher import build_daily_frame
from trellis.domain_move_models import WeekTotal
from trellis.domain_move_service import with_steps
from trellis.domain_move_tool import _fmt_week

TZ = ZoneInfo("Europe/London")


class StepsTest(unittest.TestCase):
    def test_the_day_frame_carries_steps_and_calories_when_read(self):
        health = [SimpleNamespace(observed_on=date(2026, 6, 3), steps=12000, calories=2600, sleep_score=None,
                                  sleep_duration_minutes=None, hrv_last_night=None, body_battery_end=None,
                                  body_battery_maximum=None, resting_heart_rate=None, average_stress=None),
                  SimpleNamespace(observed_on=date(2026, 6, 4), steps=None, calories=None, sleep_score=None,
                                  sleep_duration_minutes=None, hrv_last_night=None, body_battery_end=None,
                                  body_battery_maximum=None, resting_heart_rate=None, average_stress=None)]
        frame = build_daily_frame(uuid4(), states=[], events=[], health_rows=health, runs=[],
                                  tz=TZ, today=date(2026, 6, 5))
        self.assertEqual(frame[date(2026, 6, 3)]["steps"], 12000)
        self.assertEqual(frame[date(2026, 6, 3)]["watch_calories"], 2600)
        self.assertNotIn("steps", frame[date(2026, 6, 4)])        # not read = absent, never 0

    def _week(self, first=date(2026, 6, 1), last=date(2026, 6, 7)):
        return WeekTotal(monday=first, first_day=first, last_day=last, whole=True, sports=())

    def test_a_week_sums_the_days_read_and_says_how_many(self):
        (wk,) = with_steps((self._week(),), {date(2026, 6, 1): 10000, date(2026, 6, 2): 8000})
        self.assertEqual((wk.steps, wk.steps_days), (18000, 2))
        self.assertIn("steps 18,000 (read on 2 of 7 days)", _fmt_week(wk))

    def test_a_week_with_no_reading_says_nothing_about_steps(self):
        (wk,) = with_steps((self._week(),), {})
        self.assertIsNone(wk.steps)
        self.assertNotIn("steps", _fmt_week(wk))


if __name__ == "__main__":
    unittest.main()
