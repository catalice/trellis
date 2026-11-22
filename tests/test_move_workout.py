"""
Deterministic tests for the Garmin structured-workout builder and CSV baseline.
No network — run offline with:  uv run pytest tests/test_move_workout.py -q
"""
from __future__ import annotations

import unittest
import uuid

from trellis.domain_move_service import (
    WorkoutSpecError,
    build_garmin_workout,
)


def _steps(workout: dict) -> list[dict]:
    return workout["workoutSegments"][0]["workoutSteps"]


class TestBuildGarminWorkout(unittest.TestCase):
    def test_simple_easy_run_by_time(self):
        w = build_garmin_workout({"name": "Easy 30", "steps": [
            {"kind": "run", "duration": "30min", "note": "conversational"},
        ]})
        self.assertEqual(w["workoutName"], "Easy 30")
        self.assertEqual(w["sportType"]["sportTypeKey"], "running")
        steps = _steps(w)
        self.assertEqual(len(steps), 1)
        step = steps[0]
        self.assertEqual(step["type"], "ExecutableStepDTO")
        self.assertEqual(step["stepType"]["stepTypeKey"], "interval")
        self.assertEqual(step["endCondition"]["conditionTypeKey"], "time")
        self.assertEqual(step["endConditionValue"], 1800.0)   # 30min
        self.assertEqual(step["targetType"]["workoutTargetTypeKey"], "no.target")
        self.assertEqual(step["description"], "conversational")

    def test_6x400m_intervals(self):
        w = build_garmin_workout({"name": "6x400m intervals", "steps": [
            {"kind": "warmup", "duration": "10min"},
            {"kind": "repeat", "times": 6, "steps": [
                {"kind": "interval", "distance": "400m", "pace": "4:20-4:40", "note": "fast"},
                {"kind": "recovery", "duration": "90s"},
            ]},
            {"kind": "cooldown", "duration": "10min"},
        ]})
        steps = _steps(w)
        self.assertEqual(len(steps), 3)
        self.assertEqual(steps[0]["stepType"]["stepTypeKey"], "warmup")
        rpt = steps[1]
        self.assertEqual(rpt["type"], "RepeatGroupDTO")
        self.assertEqual(rpt["numberOfIterations"], 6)
        self.assertEqual(len(rpt["workoutSteps"]), 2)
        interval = rpt["workoutSteps"][0]
        self.assertEqual(interval["endCondition"]["conditionTypeKey"], "distance")
        self.assertEqual(interval["endConditionValue"], 400.0)
        self.assertEqual(interval["targetType"]["workoutTargetTypeKey"], "pace.zone")
        # slower pace = lower m/s; valueOne is the low bound
        self.assertLess(interval["targetValueOne"], interval["targetValueTwo"])
        recovery = rpt["workoutSteps"][1]
        self.assertEqual(recovery["stepType"]["stepTypeKey"], "recovery")
        self.assertEqual(recovery["endConditionValue"], 90.0)
        self.assertEqual(steps[2]["stepType"]["stepTypeKey"], "cooldown")

    def test_long_run_with_tempo_reps_by_time(self):
        w = build_garmin_workout({"name": "Long w/ tempo", "steps": [
            {"kind": "warmup", "duration": "15min"},
            {"kind": "repeat", "times": 3, "steps": [
                {"kind": "interval", "duration": "10min", "hr": "150-160", "note": "tempo"},
                {"kind": "recovery", "duration": "3min"},
            ]},
            {"kind": "cooldown", "duration": "10min"},
        ]})
        rpt = _steps(w)[1]
        self.assertEqual(rpt["numberOfIterations"], 3)
        tempo = rpt["workoutSteps"][0]
        self.assertEqual(tempo["endCondition"]["conditionTypeKey"], "time")
        self.assertEqual(tempo["endConditionValue"], 600.0)
        self.assertEqual(tempo["targetType"]["workoutTargetTypeKey"], "heart.rate.zone")
        self.assertEqual((tempo["targetValueOne"], tempo["targetValueTwo"]), (150.0, 160.0))

    def test_open_step_uses_lap_button(self):
        w = build_garmin_workout({"name": "Open", "steps": [{"kind": "warmup"}]})
        step = _steps(w)[0]
        self.assertEqual(step["endCondition"]["conditionTypeKey"], "lap.button")
        self.assertIsNone(step.get("endConditionValue"))

    def test_output_validates_against_garmin_model(self):
        """The real guarantee: our output is a VALID Garmin workout — built on and
        checked against garminconnect's own pydantic model, so the format can't
        silently drift from what Garmin accepts."""
        from garminconnect.workout import RunningWorkout
        specs = [
            {"name": "Easy", "steps": [{"kind": "run", "distance": "5km", "pace": "6:00-6:30"}]},
            {"name": "6x400", "steps": [
                {"kind": "warmup", "duration": "10min"},
                {"kind": "repeat", "times": 6, "steps": [
                    {"kind": "interval", "distance": "400m", "pace": "4:20-4:40"},
                    {"kind": "recovery", "duration": "90s"}]},
                {"kind": "cooldown", "duration": "10min"}]},
            {"name": "Tempo", "steps": [
                {"kind": "warmup", "duration": "15min"},
                {"kind": "interval", "duration": "20min", "hr": "150-165"},
                {"kind": "cooldown", "duration": "10min"}]},
        ]
        for spec in specs:
            RunningWorkout.model_validate(build_garmin_workout(spec))  # raises if invalid

    def test_distance_units_km_and_mi(self):
        w = build_garmin_workout({"name": "d", "steps": [
            {"kind": "run", "distance": "5km"},
            {"kind": "run", "distance": "1mi"},
        ]})
        steps = _steps(w)
        self.assertEqual(steps[0]["endConditionValue"], 5000.0)
        self.assertAlmostEqual(steps[1]["endConditionValue"], 1609.34, places=2)

    def test_continuous_unique_step_order(self):
        w = build_garmin_workout({"name": "o", "steps": [
            {"kind": "warmup", "duration": "5min"},
            {"kind": "repeat", "times": 2, "steps": [
                {"kind": "interval", "distance": "1km"},
                {"kind": "recovery", "duration": "2min"},
            ]},
            {"kind": "cooldown", "duration": "5min"},
        ]})
        orders = []
        def collect(steps):
            for s in steps:
                orders.append(s["stepOrder"])
                if s.get("type") == "RepeatGroupDTO":
                    collect(s["workoutSteps"])
        collect(_steps(w))
        self.assertEqual(len(orders), len(set(orders)))  # unique

    def test_malformed_specs_raise(self):
        for bad in (
            "not a dict",
            {"name": "x"},                                    # no steps
            {"name": "x", "steps": []},                        # empty
            {"steps": [{"kind": "bogus", "duration": "5min"}]},  # unknown kind
            {"steps": [{"kind": "repeat", "steps": [{"kind": "run"}]}]},  # repeat, no times
            {"steps": [{"kind": "run", "duration": "not-a-time"}]},       # bad duration
        ):
            with self.assertRaises(WorkoutSpecError):
                build_garmin_workout(bad)


class TestActivityVisibility(unittest.TestCase):
    """The coach must SEE every activity type (the Friday-strength bug: the old
    runs-only reader made 'my most recent workout' answer with an older run).
    The run LOG stays runs-only — it feeds the running baseline."""

    def _service(self, activities):
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService

        from datetime import datetime, timezone as tzu
        from uuid import uuid4
        from trellis.domain_move_models import RunLog

        def view(act):
            return RunLog(
                id=uuid4(), user_id=uuid4(),
                ran_on=datetime.fromtimestamp(
                    act.start_time_epoch_seconds, tz=tzu.utc).date(),
                note=act.name, name=act.name,
                distance_km=(round(act.distance_meters / 1000, 2)
                             if act.distance_meters else None),
                garmin_activity_id=act.activity_id,
                activity_type=act.activity_type,
                duration_min=round(act.duration_milliseconds / 60000, 1),
                avg_hr=act.average_heart_rate, max_hr=act.maximum_heart_rate,
            )

        class FakeRepo:
            def recent_workouts(self, user_id, *, limit):
                return [view(a) for a in activities[:limit]]
            def recent_runs(self, user_id, limit=200):
                return []

        self.repo = FakeRepo()
        return MoveService(self.repo, goals=None, tz=ZoneInfo("Europe/Madrid"))

    @staticmethod
    def _act(activity_type, name, epoch, distance=None, hr=None):
        from types import SimpleNamespace
        return SimpleNamespace(
            activity_id="a1", name=name, activity_type=activity_type,
            start_time_epoch_seconds=epoch, distance_meters=distance,
            duration_milliseconds=3_600_000, average_heart_rate=hr,
            maximum_heart_rate=None,
        )

    def test_review_most_recent_includes_strength(self):
        svc = self._service([
            self._act("strength_training", "Strength", 1785492678, hr=116),
            self._act("running", "Morning Running", 1785446606, distance=3255.0),
        ])
        detail = svc.review_run(uuid.uuid4())
        self.assertEqual(detail["overall"]["name"], "Strength")
        self.assertIsNone(detail["overall"]["distance_km"])
        self.assertEqual(detail["overall"]["avg_hr"], 116)

    def test_sync_upsert_never_touches_user_note(self):
        # THE logbook invariant (migration 017): the user's words live in
        # user_note and sync's upsert must never name that column.
        import inspect
        from trellis.infra_tracking import PostgresHealthRepository
        sql = inspect.getsource(PostgresHealthRepository.upsert_activity)
        self.assertNotIn("user_note", sql)


class TestSplitExtraction(unittest.TestCase):
    """Audit item 26: run-walk workouts have an EMPTY lap array; the old code
    fell through to splitSummaries (aggregates per type) and presented them as
    sequential laps — muddled nonsense. Typed chronological splits win now."""

    class _Detail:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    def test_typed_splits_preferred_over_summaries(self):
        from trellis.domain_move_service import _extract_splits
        detail = self._Detail(
            splits=[],
            split_summaries={"splitSummaries": [
                {"splitType": "RWD_RUN", "noOfSplits": 14, "distance": 2110.0,
                 "duration": 1500.0, "averageHR": 152.0},
            ]},
            typed_splits={"splits": [
                {"type": "RWD_RUN", "distance": 640.0, "duration": 252.0,
                 "averageHR": 168.0, "maxHR": 191.0},
                {"type": "RWD_WALK", "distance": 90.0, "duration": 61.0,
                 "averageHR": 142.0},
            ]},
        )
        rows = _extract_splits(detail)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["type"], "run")
        self.assertEqual(rows[1]["type"], "walk")
        self.assertNotIn("count", rows[0])

    def test_a_lap_carries_its_climb_flat_equivalent_pace_and_cadence(self):
        """21 Oct 2026: the watch sends climb, descent, grade-adjusted speed and
        cadence per lap; Trellis stored them and printed none. Facts, each named."""
        from trellis.domain_move_service import _extract_splits
        from trellis.domain_move_tool import _fmt_run_detail
        detail = self._Detail(
            splits={"lapDTOs": [
                {"lapIndex": 1, "intensityType": "ACTIVE", "distance": 1000.0, "duration": 477.9, "averageHR": 151.0,
                 "elevationGain": 7.0, "elevationLoss": 8.0, "avgGradeAdjustedSpeed": 2.098, "averageRunCadence": 165.14},
                {"lapIndex": 2, "intensityType": "ACTIVE", "distance": 1000.0, "duration": 450.0, "averageHR": 158.0,
                 "elevationGain": 31.0, "elevationLoss": 2.0, "avgGradeAdjustedSpeed": 2.45, "averageRunCadence": 168.0},
                {"lapIndex": 3, "intensityType": "ACTIVE", "distance": 1000.0, "duration": 460.0, "averageHR": 155.0},
            ]}, split_summaries={}, typed_splits={})
        rows = _extract_splits(detail)
        assert (rows[0]["climb_m"], rows[0]["descent_m"], rows[0]["cadence"]) == (7, 8, 165)
        assert "gap" not in rows[0]                                      # flat already: 7:58 vs 7:57 — not worth a figure
        assert (rows[1]["climb_m"], rows[1]["gap"]) == (31, "6:48/km")  # 7:30/km up a hill was 6:48 on the flat
        assert all(k not in rows[2] for k in ("climb_m", "gap", "cadence"))   # the watch gave none: nothing invented
        text = _fmt_run_detail({"overall": {"name": "Run", "sport": "running", "distance_km": 3.0, "duration_min": 23.1},
                                "moving": [], "phases": [], "splits": rows, "laps": {"state": "whole"}})
        assert "  #2 run 1.0km 7:30 7:30/km HR 158 +31/-2m flat-equivalent 6:48/km 168spm" in text
        assert "Splits (in order; +climb/-descent in metres; flat-equivalent = grade-adjusted pace; spm = cadence):" in text

    def test_summaries_marked_as_aggregates(self):
        from trellis.domain_move_service import _extract_splits
        detail = self._Detail(
            splits=[], typed_splits={},
            split_summaries={"splitSummaries": [
                {"splitType": "RWD_RUN", "noOfSplits": 14, "distance": 2110.0,
                 "duration": 1500.0, "averageHR": 152.0},
                {"splitType": "RWD_WALK", "noOfSplits": 13, "distance": 900.0,
                 "duration": 780.0, "averageHR": 130.0},
            ]},
        )
        rows = _extract_splits(detail)
        self.assertEqual(rows[0]["type"], "run")
        self.assertEqual(rows[0]["count"], 14)

    def test_interval_types_get_coaching_labels(self):
        from trellis.domain_move_service import _split_label
        self.assertEqual(_split_label("INTERVAL_ACTIVE"), "work")
        self.assertEqual(_split_label("INTERVAL_REST"), "recovery")
        self.assertEqual(_split_label("RWD_STAND"), "stand")

    def test_formatter_labels_aggregates_honestly(self):
        from trellis.domain_move_tool import _fmt_run_detail
        text = _fmt_run_detail({
            "overall": {"name": "Run-walk", "date": "2026-08-05"},
            "splits": [
                {"i": 1, "type": "run", "count": 14, "distance_km": 2.11,
                 "time": "25:00", "avg_hr": 152},
            ],
        })
        self.assertIn("Split totals by TYPE", text)
        self.assertIn("run ×14", text)
        self.assertNotIn("#1", text)


class TestAnnotateWorkout(unittest.TestCase):
    """Audit item 28 + logbook restructure: their account of ANY workout lands
    in user_note on the activity row — the column sync can't touch."""

    class _Repo:
        def __init__(self, workouts):
            self._w = {w.garmin_activity_id: w for w in workouts}

        def recent_workouts(self, user_id, *, limit):
            return list(self._w.values())

        def workouts_between(self, user_id, first, last, *, limit):
            return [w for w in self._w.values() if first <= w.ran_on <= last][:limit]

        def recent_runs(self, user_id, *, limit):
            return [w for w in self._w.values()
                    if "run" in (w.activity_type or "").lower()]

        def set_user_note(self, user_id, activity_id, note):
            from dataclasses import replace
            if activity_id in self._w:
                w = self._w[activity_id]
                base = w.note.split(" — ")[0]
                self._w[activity_id] = replace(
                    w, user_note=note, note=f"{base} — {note}")
                return True
            return False

        def append_words(self, user_id, activity_id, words):
            if activity_id not in self._w:
                return None
            now = self._w[activity_id].user_note or ""
            if words.lower() not in now.lower():
                self.set_user_note(user_id, activity_id, f"{now} — {words}" if now else words)
            return self._w[activity_id].user_note

        def get(self, user_id): return None
        def upsert(self, record): return record

    @staticmethod
    def _workout(day, name, kind="running", user_note=None, aid="a1"):
        from uuid import uuid4
        from trellis.domain_move_models import RunLog
        note = f"{name} — {user_note}" if user_note else name
        return RunLog(id=uuid4(), user_id=uuid4(), ran_on=day, note=note,
                      distance_km=6.41, garmin_activity_id=aid,
                      activity_type=kind, user_note=user_note)

    def _service(self, workouts):
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService

        class _Goals:
            def list_training_goals(self, uid): return []

        return MoveService(self._Repo(workouts), _Goals(), ZoneInfo("Europe/Madrid"))

    def test_annotation_lands_in_user_note(self):
        import datetime as dt
        w = self._workout(dt.date(2026, 8, 5), "Morning Running")
        svc = self._service([w])
        updated = svc.annotate_workout(w.user_id, dt.date(2026, 8, 5), "social run")
        self.assertEqual(updated.user_note, "social run")
        self.assertEqual(updated.note, "Morning Running — social run")

    def test_any_sport_annotatable(self):
        import datetime as dt
        w = self._workout(dt.date(2026, 8, 5), "Strength", kind="strength_training")
        svc = self._service([w])
        updated = svc.annotate_workout(w.user_id, dt.date(2026, 8, 5), "trainer destroyed my legs")
        self.assertEqual(updated.user_note, "trainer destroyed my legs")

    def test_two_activities_and_no_sport_named_is_refused_not_guessed(self):
        """It used to prefer the run, else take the first — and once filed the
        account of a run on a strength session, then said it had logged the run."""
        import datetime as dt
        from trellis.domain_move_service import AmbiguousWorkout
        d = dt.date(2026, 8, 5)
        strength = self._workout(d, "Strength", kind="strength_training", aid="s1")
        run = self._workout(d, "Morning Running", aid="r1")
        svc = self._service([strength, run])
        with self.assertRaises(AmbiguousWorkout) as caught:
            svc.annotate_workout(run.user_id, d, "social run")
        self.assertEqual({w.garmin_activity_id for w in caught.exception.candidates}, {"s1", "r1"})
        self.assertIsNone(strength.user_note)                       # nothing was written anywhere

    def test_naming_the_sport_picks_that_activity(self):
        import datetime as dt
        d = dt.date(2026, 8, 5)
        strength = self._workout(d, "Strength", kind="strength_training", aid="s1")
        run = self._workout(d, "Morning Running", aid="r1")
        svc = self._service([strength, run])
        self.assertEqual(svc.annotate_workout(run.user_id, d, "social run", sport="run").garmin_activity_id, "r1")
        self.assertEqual(svc.annotate_workout(run.user_id, d, "heavy legs", sport="strength").garmin_activity_id, "s1")

    def test_a_run_that_has_not_synced_yet_is_not_filed_on_the_strength_session(self):
        """The 16 Sep failure: the run wasn't on record yet, only the strength session was."""
        import datetime as dt
        from trellis.domain_move_service import NoSuchWorkout
        d = dt.date(2026, 8, 5)
        strength = self._workout(d, "Strength", kind="strength_training", aid="s1")
        svc = self._service([strength])
        with self.assertRaises(NoSuchWorkout) as caught:
            svc.annotate_workout(strength.user_id, d, "easy 5k, felt good", sport="run")
        self.assertEqual([w.garmin_activity_id for w in caught.exception.that_day], ["s1"])

    def test_a_note_filed_on_the_wrong_activity_can_be_taken_off(self):
        import datetime as dt
        d = dt.date(2026, 8, 5)
        strength = self._workout(d, "Strength", kind="strength_training", aid="s1",
                                 user_note="heavy legs — easy 5k, felt good")
        svc = self._service([strength])
        updated = svc.annotate_workout(strength.user_id, d, "", sport="strength", remove="easy 5k, felt good")
        self.assertEqual(updated.user_note, "heavy legs")

    def test_no_workout_that_date_returns_none(self):
        import datetime as dt
        from uuid import uuid4
        svc = self._service([])
        self.assertIsNone(svc.annotate_workout(uuid4(), dt.date(2026, 8, 5), "social run"))

    def test_duplicate_annotation_is_a_noop(self):
        import datetime as dt
        w = self._workout(dt.date(2026, 8, 5), "Morning Running", user_note="social run")
        svc = self._service([w])
        updated = svc.annotate_workout(w.user_id, dt.date(2026, 8, 5), "Social run")
        self.assertEqual(updated.user_note, "social run")


class TestPlanSaveMerges(unittest.TestCase):
    """12 Aug: an arc-note save wiped six days of stored week — the tool obeyed
    a wholesale replace. Saves now MERGE; only replace_week can drop days."""

    class _Repo:
        def __init__(self):
            self.stored = None

        def get(self, user_id):
            return self.stored

        def upsert(self, record):
            self.stored = record
            return record

        def add_run(self, run): return run
        def recent_runs(self, user_id, *, limit): return []
        def update_run_note(self, user_id, run_id, note): return False

    def _service(self):
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService

        class _Goals:
            def list_training_goals(self, uid): return []

        repo = self._Repo()
        return MoveService(repo, _Goals(), ZoneInfo("Europe/Madrid")), repo

    def _seed_week(self, svc, uid):
        week = [{"date": f"2026-08-{d:02d}", "type": "easy", "detail": f"day {d}"}
                for d in range(10, 17)]
        svc.save_plan(uid, plan={"arc": "the arc", "week": week}, replace_week=True)

    def test_arc_only_save_keeps_the_week(self):
        from uuid import uuid4
        svc, repo = self._service()
        uid = uuid4()
        self._seed_week(svc, uid)
        svc.save_plan(uid, plan={"arc": "the arc — with a strength note"})
        self.assertEqual(len(repo.stored.plan["week"]), 7)
        self.assertIn("strength note", repo.stored.plan["arc"])

    def test_one_day_merges_others_survive(self):
        from uuid import uuid4
        svc, repo = self._service()
        uid = uuid4()
        self._seed_week(svc, uid)
        svc.save_plan(uid, plan={"week": [
            {"date": "2026-08-12", "type": "easy", "detail": "UPDATED"}]})
        week = repo.stored.plan["week"]
        self.assertEqual(len(week), 7)
        updated = [s for s in week if s["date"] == "2026-08-12"][0]
        self.assertEqual(updated["detail"], "UPDATED")

    def test_replace_week_is_the_only_way_to_shrink(self):
        from uuid import uuid4
        svc, repo = self._service()
        uid = uuid4()
        self._seed_week(svc, uid)
        svc.save_plan(uid, plan={"week": [
            {"date": "2026-08-18", "type": "rest", "detail": "only day"}]},
            replace_week=True)
        self.assertEqual(len(repo.stored.plan["week"]), 1)


class TestPushReplaces(unittest.TestCase):
    """A pushed workout is a DATED SESSION, identified by what Trellis itself
    pushed for that date — never by its name. (The first version deleted every
    same-named workout before uploading: pushing Wednesday's "Easy Run" removed
    Monday's, and a failed upload had already deleted the old one.)"""

    class _Port:
        def __init__(self, fail_push=False, fail_schedule=False, fail_delete=False):
            self.library = {}                 # workout_id -> name
            self.scheduled = {}               # workout_id -> date
            self.deleted = []
            self._n = 0
            self.fail_push, self.fail_schedule, self.fail_delete = fail_push, fail_schedule, fail_delete

        def list_workouts(self, user_id, *, limit=30):
            return [{"workoutId": k, "workoutName": v} for k, v in self.library.items()]

        def delete_workout(self, user_id, workout_id):
            if self.fail_delete:
                raise ConnectionError("garmin down")
            self.deleted.append(workout_id)
            self.library.pop(workout_id, None)
            self.scheduled.pop(workout_id, None)

        def push_workout(self, user_id, workout_json):
            if self.fail_push:
                raise ConnectionError("garmin down")
            self._n += 1
            self.library[f"w{self._n}"] = workout_json.get("workoutName")
            return f"w{self._n}"

        def schedule_workout(self, user_id, workout_id, on_date):
            if self.fail_schedule:
                raise ConnectionError("garmin down")
            self.scheduled[workout_id] = on_date

    class _Repo:
        def __init__(self): self.pushes = {}
        def get(self, uid): return None
        def upsert(self, r): return r
        def recent_runs(self, uid, *, limit): return []
        def get_watch_push(self, uid, on_date, name): return self.pushes.get((on_date, name))
        def record_watch_push(self, uid, on_date, name, workout_id): self.pushes[(on_date, name)] = workout_id
        def watch_pushes_on(self, uid, on_date): return [(n, i) for (d, n), i in self.pushes.items() if d == on_date]
        def forget_watch_push(self, uid, workout_id):
            for key in [k for k, v in self.pushes.items() if v == workout_id]:
                del self.pushes[key]

    EASY = {"name": "Easy Run", "steps": [{"kind": "run", "duration": "40min"}]}

    def _svc(self, port, repo=None):
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService

        class _Goals:
            def list_training_goals(self, uid): return []
        return MoveService(repo or self._Repo(), _Goals(), ZoneInfo("Europe/Madrid"), garmin_push=port)

    def test_two_days_with_the_same_name_both_stay_on_the_watch(self):
        import datetime as dt
        port, uid = self._Port(), uuid.uuid4()
        svc = self._svc(port)
        svc.push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 9))       # Monday
        svc.push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))      # Wednesday, same name
        self.assertEqual(port.deleted, [])
        self.assertEqual(sorted(port.scheduled.values()), [dt.date(2026, 3, 9), dt.date(2026, 3, 11)])

    def test_a_repush_for_the_same_day_replaces_only_that_days_workout(self):
        import datetime as dt
        port, uid = self._Port(), uuid.uuid4()
        svc = self._svc(port)
        svc.push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 9))
        svc.push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))
        result = svc.push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))   # a correction
        self.assertTrue(result.replaced and not result.old_copy_left)
        self.assertEqual(port.deleted, ["w2"])                                      # Wednesday's old one only
        self.assertEqual(port.scheduled, {"w1": dt.date(2026, 3, 9), "w3": dt.date(2026, 3, 11)})

    def test_a_failed_upload_leaves_the_previous_workout_in_place(self):
        import datetime as dt
        port, repo, uid = self._Port(), self._Repo(), uuid.uuid4()
        self._svc(port, repo).push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))
        port.fail_push = True
        with self.assertRaises(ConnectionError):
            self._svc(port, repo).push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))
        self.assertEqual(port.deleted, [])
        self.assertEqual(port.scheduled, {"w1": dt.date(2026, 3, 11)})
        self.assertEqual(repo.pushes[(dt.date(2026, 3, 11), "Easy Run")], "w1")

    def test_an_upload_that_cannot_be_scheduled_is_taken_back_and_the_old_one_kept(self):
        import datetime as dt
        port, repo, uid = self._Port(), self._Repo(), uuid.uuid4()
        self._svc(port, repo).push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))
        port.fail_schedule = True
        with self.assertRaises(ConnectionError):
            self._svc(port, repo).push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))
        self.assertEqual(port.deleted, ["w2"])                          # only the unscheduled newcomer
        self.assertEqual(list(port.library), ["w1"])
        self.assertEqual(repo.pushes[(dt.date(2026, 3, 11), "Easy Run")], "w1")

    def test_an_old_copy_that_cannot_be_removed_is_reported_not_hidden(self):
        import datetime as dt
        port, repo, uid = self._Port(), self._Repo(), uuid.uuid4()
        self._svc(port, repo).push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))
        port.fail_delete = True
        result = self._svc(port, repo).push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))
        self.assertTrue(result.old_copy_left)
        self.assertEqual(repo.pushes[(dt.date(2026, 3, 11), "Easy Run")], "w2")     # the new one is the record

    def test_a_workout_trellis_did_not_push_is_never_deleted_by_name(self):
        import datetime as dt
        port, uid = self._Port(), uuid.uuid4()
        port.library["theirs"] = "Easy Run"                             # made by hand in Garmin
        self._svc(port).push_workout_to_watch(uid, self.EASY, dt.date(2026, 3, 11))
        self.assertIn("theirs", port.library)


class TestStructuredSplitFilter(unittest.TestCase):
    """30 Aug: a 5-interval VO2max read as '~7 rounds' because Garmin's
    run-walk auto-detection buried the 12 real INTERVAL_* segments in 65
    RWD_* micro-segments. Structured workouts are described by their
    structure alone; counting is Python's job."""

    class _Detail:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    def test_interval_segments_win_over_rwd_noise(self):
        from trellis.domain_move_service import _extract_splits
        noise = [{"type": t, "distance": 50.0, "duration": 30.0}
                 for t in ["RWD_RUN", "RWD_WALK", "RWD_STAND"] * 10]
        structure = (
            [{"type": "INTERVAL_WARMUP", "distance": 1000.0, "duration": 600.0}]
            + [{"type": "INTERVAL_ACTIVE", "distance": 600.0, "duration": 180.0,
                "averageHR": 175.0},
               {"type": "INTERVAL_RECOVERY", "distance": 200.0, "duration": 120.0}] * 5
            + [{"type": "INTERVAL_COOLDOWN", "distance": 800.0, "duration": 480.0}]
        )
        detail = self._Detail(
            splits=[], split_summaries={},
            typed_splits={"splits": noise[:15] + structure + noise[15:]},
        )
        rows = _extract_splits(detail)
        self.assertEqual(len(rows), 12)
        self.assertEqual(sum(1 for r in rows if r["type"] == "work"), 5)

    def test_rwd_only_sessions_unaffected(self):
        from trellis.domain_move_service import _extract_splits
        detail = self._Detail(
            splits=[], split_summaries={},
            typed_splits={"splits": [
                {"type": "RWD_RUN", "distance": 640.0, "duration": 252.0},
                {"type": "RWD_WALK", "distance": 90.0, "duration": 61.0},
            ]},
        )
        rows = _extract_splits(detail)
        self.assertEqual(len(rows), 2)


class TestSteadyRunReadsLaps(unittest.TestCase):
    """15 Sep: 'it says my HR was X overall but I was walking'. Two causes —
    plain laps carry their label in intensityType (unread: every lap reached
    the coach untyped), and a single-step workout's structured view is ONE
    30-minute 'work' row, hiding the per-km story. Now: laps are labelled, a
    single-effort structure yields to the km laps. (Python also stated a
    "running portion" with warm-up and cool-down taken out; it still held the
    recoveries and any walk — see TestFiguresAreNamedForWhatTheyMeasure.)"""

    class _Detail:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    def _easy_run(self):
        laps = [
            {"intensityType": "WARMUP", "distance": 5.0, "duration": 3.0, "averageHR": 83.0},
            {"intensityType": "ACTIVE", "distance": 1000.0, "duration": 490.0, "averageHR": 141.0},
            {"intensityType": "ACTIVE", "distance": 1000.0, "duration": 456.0, "averageHR": 160.0},
            {"intensityType": "ACTIVE", "distance": 1000.0, "duration": 495.0, "averageHR": 155.0},
            {"intensityType": "ACTIVE", "distance": 733.0, "duration": 359.0, "averageHR": 158.0},
            {"intensityType": "COOLDOWN", "distance": 2.0, "duration": 1.0, "averageHR": 159.0},
        ]
        return self._Detail(
            splits={"lapDTOs": laps}, split_summaries={},
            typed_splits={"splits": [
                {"type": "INTERVAL_WARMUP", "distance": 5.0, "duration": 3.0, "averageHR": 83.0},
                {"type": "INTERVAL_ACTIVE", "distance": 3733.0, "duration": 1800.0, "averageHR": 153.0},
            ]},
        )

    def test_lap_intensity_type_is_read(self):
        from trellis.domain_move_service import _extract_splits
        rows = _extract_splits(self._Detail(
            splits={"lapDTOs": [
                {"intensityType": "WARMUP", "distance": 400.0, "duration": 240.0},
                {"intensityType": "ACTIVE", "distance": 1000.0, "duration": 480.0},
                {"intensityType": "COOLDOWN", "distance": 300.0, "duration": 200.0},
            ]}, split_summaries={}, typed_splits={},
        ))
        self.assertEqual([r["type"] for r in rows], ["warmup", "run", "cooldown"])

    def test_single_effort_structure_yields_to_km_laps(self):
        from trellis.domain_move_service import _extract_splits
        rows = _extract_splits(self._easy_run())
        self.assertEqual(len(rows), 6)
        self.assertEqual([r["avg_hr"] for r in rows if r["type"] == "run"], [141, 160, 155, 158])

    def test_multi_effort_structure_still_wins(self):
        from trellis.domain_move_service import _extract_splits
        detail = self._Detail(
            splits={"lapDTOs": [{"intensityType": "ACTIVE", "distance": 1000.0, "duration": 400.0}] * 8},
            split_summaries={},
            typed_splits={"splits": [
                {"type": "INTERVAL_ACTIVE", "distance": 500.0, "duration": 180.0},
                {"type": "INTERVAL_RECOVERY", "distance": 200.0, "duration": 120.0},
            ] * 4},
        )
        rows = _extract_splits(detail)
        self.assertEqual(sum(1 for r in rows if r["type"] == "work"), 4)


class TestFiguresAreNamedForWhatTheyMeasure(unittest.TestCase):
    """A session has three different sets of figures, and the coach was handed
    one blend of them called "the running portion (walks excluded)" — which
    took out only the warm-up and cool-down, and was to be "judged on". Five
    minutes running at 160 with three minutes of recovery at 100 came out as
    eight minutes at 138. Now each is named for what it is: the whole session,
    what the watch detected the body doing, and what the workout set."""

    class _Detail:
        def __init__(self, summaries):
            self.split_summaries = {"splitSummaries": summaries}
            self.splits, self.typed_splits, self.raw = {}, {}, {}

    SESSION = [
        {"splitType": "INTERVAL_WARMUP", "noOfSplits": 1, "duration": 300.0, "distance": 400.0, "averageHR": 95.0},
        {"splitType": "INTERVAL_ACTIVE", "noOfSplits": 5, "duration": 300.0, "distance": 1000.0, "averageHR": 160.0, "maxHR": 171.0},
        {"splitType": "INTERVAL_RECOVERY", "noOfSplits": 4, "duration": 180.0, "distance": 250.0, "averageHR": 100.0},
        {"splitType": "INTERVAL_REST", "noOfSplits": 1, "duration": 60.0, "distance": 50.0, "averageHR": 110.0},
        {"splitType": "INTERVAL_COOLDOWN", "noOfSplits": 1, "duration": 4.0, "distance": 3.0, "averageHR": 120.0},
        {"splitType": "RWD_RUN", "noOfSplits": 9, "duration": 420.0, "distance": 1300.0, "averageHR": 150.0},
        {"splitType": "RWD_WALK", "noOfSplits": 7, "duration": 380.0, "distance": 390.0, "averageHR": 104.0},
        {"splitType": "RWD_STAND", "noOfSplits": 3, "duration": 40.0, "distance": 13.0, "averageHR": 98.0},
    ]

    def _totals(self, summaries=None):
        from trellis.domain_move_service import type_totals
        return type_totals(self._Detail(self.SESSION if summaries is None else summaries))

    def test_recovery_is_not_counted_as_running(self):
        moving, phases = self._totals()
        work = next(r for r in phases if r["label"] == "work")
        self.assertEqual((work["secs"], work["avg_hr"], work["count"]), (300.0, 160, 5))
        everything = [r["avg_hr"] for r in moving + phases]
        self.assertNotIn(138, everything)                      # the old blend is nowhere

    def test_moving_is_what_the_watch_detected_and_nothing_else(self):
        moving, _ = self._totals()
        self.assertEqual([r["label"] for r in moving], ["running", "walking", "standing"])
        running = moving[0]
        self.assertEqual((running["secs"], running["distance_km"], running["avg_hr"]), (420.0, 1.3, 150))
        self.assertAlmostEqual(running["pace_secs"], 420.0 / 1.3)
        self.assertNotIn("count", running)                     # how often the watch changed its mind

    def test_phases_are_in_the_order_of_a_session_and_like_ones_are_one(self):
        _, phases = self._totals()
        self.assertEqual([r["label"] for r in phases], ["warmup", "work", "rest/recovery", "cooldown"])
        recovery = phases[2]                                   # RECOVERY + REST, as the timeline labels them
        self.assertEqual((recovery["secs"], recovery["count"]), (240.0, 5))
        self.assertEqual(recovery["avg_hr"], round((100 * 180 + 110 * 60) / 240))

    def test_short_efforts_are_the_work_and_are_never_dropped_for_being_short(self):
        """Three eight-second efforts total 24 seconds. A floor on duration
        took them for a button press and the summary showed no work at all."""
        _, phases = self._totals([
            {"splitType": "INTERVAL_WARMUP", "noOfSplits": 1, "duration": 600.0, "distance": 1200.0},
            {"splitType": "INTERVAL_ACTIVE", "noOfSplits": 3, "duration": 24.0, "distance": 150.0, "averageHR": 171.0},
            {"splitType": "INTERVAL_RECOVERY", "noOfSplits": 3, "duration": 360.0, "distance": 500.0},
            {"splitType": "INTERVAL_COOLDOWN", "noOfSplits": 1, "duration": 600.0, "distance": 1100.0},
        ])
        work = next(r for r in phases if r["label"] == "work")
        self.assertEqual((work["secs"], work["count"], work["distance_km"], work["avg_hr"]), (24.0, 3, 0.15, 171))
        self.assertNotIn("pace_secs", work)                    # 150 metres: no pace, the time and distance stand
        from trellis.domain_move_tool import _fmt_type_total
        self.assertEqual(_fmt_type_total(work), "work ×3 0:24, 0.15km, avg HR 171")

    def test_a_single_phase_is_still_given_with_its_count(self):
        moving, phases = self._totals([
            {"splitType": "INTERVAL_ACTIVE", "noOfSplits": 4, "duration": 1800.0, "distance": 4000.0, "averageHR": 150.0},
            {"splitType": "RWD_RUN", "noOfSplits": 3, "duration": 1790.0, "distance": 3990.0, "averageHR": 150.0},
        ])
        self.assertEqual([(r["label"], r["count"]) for r in phases], [("work", 4)])
        self.assertEqual([r["label"] for r in moving], ["running"])

    def test_a_type_with_no_recorded_time_is_not_a_row(self):
        _, phases = self._totals([{"splitType": "INTERVAL_ACTIVE", "noOfSplits": 1, "duration": 0.0, "distance": 0.0}])
        self.assertEqual(phases, [])

    def test_no_pace_for_standing_or_for_a_few_metres(self):
        moving, _ = self._totals([
            {"splitType": "RWD_RUN", "noOfSplits": 1, "duration": 1800.0, "distance": 4000.0},
            {"splitType": "RWD_WALK", "noOfSplits": 2, "duration": 31.0, "distance": 60.0},
            {"splitType": "RWD_STAND", "noOfSplits": 2, "duration": 600.0, "distance": 900.0},
        ])
        self.assertEqual([("pace_secs" in r) for r in moving], [True, False, False])

    def test_a_watch_that_recorded_neither_gives_neither(self):
        self.assertEqual(self._totals([]), ([], []))
        self.assertEqual(self._totals([{"splitType": "SOMETHING_NEW", "duration": 900.0}]), ([], []))

    def test_the_review_names_each_figure_and_tells_nobody_which_to_judge_by(self):
        from trellis.domain_move_tool import _fmt_run_detail
        moving, phases = self._totals()
        text = _fmt_run_detail({
            "overall": {"name": "Intervals", "date": "2026-03-10", "sport": "running", "distance_km": 3.0,
                        "duration_min": 14.0, "pace_secs": 280.0, "avg_hr": 128, "max_hr": 171,
                        "climb_m": 42.0, "their_words": "legs heavy on the hill"},
            "moving": moving, "phases": phases, "splits": [], "laps": {"state": "whole"},
        })
        lines = text.splitlines()
        self.assertEqual(lines[0], "Intervals — 2026-03-10, 3.0km, 14:00, 4:40/km, avg HR 128, max HR 171, "
                                   "climb 42m — whole session, recorded time: walks in, paused time out")
        self.assertEqual(lines[1], "Their words: legs heavy on the hill")
        self.assertTrue(lines[2].startswith("Moving (what the watch detected): running 7:00, 1.3km, 5:23/km, avg HR 150"))
        self.assertTrue(lines[3].startswith("Phases (what the workout set, however it was covered): warmup 5:00"))
        self.assertIn("work ×5 5:00, 1.0km, 5:00/km, avg HR 160", lines[3])
        self.assertIn("rest/recovery ×5 4:00", lines[3])
        self.assertIn("cooldown 0:04", lines[3])
        for claim in ("judge", "Running portion", "walks excluded"):
            self.assertNotIn(claim, text)

    def test_nothing_the_model_is_told_still_promises_walks_excluded(self):
        from trellis.domain_move_claude import MOVE_COACH_GUIDANCE
        from trellis.domain_move_tool import MOVE_GET_TOOL
        told = MOVE_COACH_GUIDANCE + str(MOVE_GET_TOOL)
        for claim in ("walks excluded", "Running portion", "running portion"):
            self.assertNotIn(claim, told)

    def test_nothing_the_model_is_told_promises_that_pauses_are_counted(self):
        """The stored duration is the watch's timer: time it was paused is not
        in it. 5km in 30 recorded minutes is 6:00/km however long was spent
        stopped — so nothing may say the pauses are included."""
        from trellis.domain_move_claude import MOVE_COACH_GUIDANCE
        from trellis.domain_move_service import whole_session_pace
        from trellis.domain_move_tool import MOVE_GET_TOOL, _fmt_run_detail
        self.assertEqual(whole_session_pace("running", 5.0, 30.0), 360.0)
        review = _fmt_run_detail({"overall": {"name": "Run", "sport": "running", "distance_km": 5.0,
                                              "duration_min": 30.0, "pace_secs": 360.0},
                                  "moving": [], "phases": [], "splits": [], "laps": {"state": "whole"}})
        for claim in ("every walk and pause", "pauses in it", "pause is in", "pause in it"):
            self.assertNotIn(claim, MOVE_COACH_GUIDANCE)
        for told in (str(MOVE_GET_TOOL), review):
            for claim in ("every walk and pause", "pauses in it", "pause is in", "pause in it"):
                self.assertNotIn(claim, told)
            self.assertIn("paused", told)                      # and each says what IS left out

    def test_a_session_that_is_not_paced_makes_no_claim_about_walks(self):
        from trellis.domain_move_tool import _fmt_run_detail
        text = _fmt_run_detail({"overall": {"name": "Gym", "date": "2026-03-10", "sport": "strength_training",
                                            "duration_min": 60.0, "pace_secs": None, "avg_hr": 107},
                                "moving": [], "phases": [], "splits": [], "laps": {"state": "whole"}})
        self.assertEqual(text.splitlines()[0], "Gym — 2026-03-10, 1:00:00, avg HR 107")


class TestSyncReportsReadiness(unittest.TestCase):
    """15 Sep: sync_garmin said 'done' and the model kept quoting the pre-sync
    figure. The fresh numbers ride the receipt — the ones context carries."""

    def test_sync_receipt_carries_fresh_readiness(self):
        from datetime import datetime, timezone
        from trellis.domain_move_tool import handle_sync_garmin

        class Move:
            def sync_garmin(self, uid, *, now):
                return {"activities": 1, "health_records": 3, "health_through": "2026-09-15"}

        class Sense:
            def recent_health(self, uid, now=None):
                return {"date": "2026-09-15", "stale_days": 0, "synced_at": "07:17",
                        "sleep_score": 81, "resting_hr": 49}

        out = handle_sync_garmin(uuid.uuid4(), {}, datetime.now(timezone.utc),
                                 move_service=Move(), sense_service=Sense())
        self.assertIn("Synced Garmin — 1 activity refreshed, health up to 2026-09-15 (3 day(s)).", out)
        self.assertIn("Readiness now: TODAY, synced 07:17, sleep 81, RHR 49", out)
        self.assertNotIn("battery", out.lower())

    def test_sync_without_sense_is_unchanged(self):
        from datetime import datetime, timezone
        from trellis.domain_move_tool import handle_sync_garmin

        class Move:
            def sync_garmin(self, uid, *, now):
                return {"activities": 0}

        out = handle_sync_garmin(uuid.uuid4(), {}, datetime.now(timezone.utc), move_service=Move())
        self.assertEqual(out, "Synced Garmin — 0 activities refreshed.")


if __name__ == "__main__":
    unittest.main()


class TestMoveUpdateFold(unittest.TestCase):
    """15 Sep 2026: save_training_plan + update_workout folded into one write
    door, move_update(what=plan|athlete|question|workout). The dispatcher must reach the
    proven handlers; the retired baseline door stores nothing."""

    def _service(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService
        from trellis.domain_move_models import RunLog, TrainingPlan
        from uuid import uuid4

        w = RunLog(id=uuid4(), user_id=uuid4(), ran_on=dt.date(2026, 9, 14),
                   note="Morning Running", distance_km=5.0, garmin_activity_id="a1",
                   activity_type="running", user_note=None)

        class _Repo:
            def __init__(self):
                self.plan = None
                self.workouts = [w]
            def get(self, user_id): return self.plan
            def open_proposal(self, user_id): return None
            def upsert(self, record):
                self.plan = record
                return record
            def recent_workouts(self, user_id, *, limit): return self.workouts
            def workouts_between(self, user_id, first, last, *, limit):
                return [x for x in self.workouts if first <= x.ran_on <= last][:limit]
            def recent_runs(self, user_id, *, limit): return self.workouts
            def set_user_note(self, user_id, activity_id, note):
                import dataclasses
                for i, x in enumerate(self.workouts):
                    if x.garmin_activity_id == activity_id:
                        self.workouts[i] = dataclasses.replace(x, user_note=note, note=f"{x.note} — {note}")
                        return True
                return False
            def append_words(self, user_id, activity_id, words):
                for x in self.workouts:
                    if x.garmin_activity_id == activity_id:
                        now = x.user_note or ""
                        if words.lower() not in now.lower():
                            self.set_user_note(user_id, activity_id, f"{now} — {words}" if now else words)
                        return next(y.user_note for y in self.workouts if y.garmin_activity_id == activity_id)
                return None

        class _Goals:
            def list_training_goals(self, uid): return []

        self.repo = _Repo()
        self.user = w.user_id
        return MoveService(self.repo, _Goals(), ZoneInfo("Europe/Madrid"))

    def test_baseline_is_no_longer_a_write(self):
        """The baseline text became an athlete entry (migration 035). The old
        door is closed — nothing stored, and the stored week untouched."""
        from datetime import datetime, timezone
        from trellis.domain_move_tool import handle_move_update
        svc = self._service()
        now = datetime.now(timezone.utc)
        svc.save_plan(self.user, plan={"arc": "base", "week": [{"date": "2026-09-15", "type": "easy", "detail": "5k"}]})
        out = handle_move_update(self.user, {"what": "baseline", "baseline": "Z2 ~7:00/km"},
                                 now, move_service=svc)
        self.assertIn("plan, athlete, or workout", out)
        self.assertIsNone(self.repo.plan.baseline)
        self.assertEqual(len(self.repo.plan.plan["week"]), 1)

    def test_workout_note_appends(self):
        from datetime import datetime, timezone
        from trellis.domain_move_tool import handle_move_update
        svc = self._service()
        out = handle_move_update(self.user, {"what": "workout", "date": "2026-09-14",
                                             "note": "social run"},
                                 datetime.now(timezone.utc), move_service=svc)
        self.assertIn("social run", out)

    def test_unknown_what(self):
        from datetime import datetime, timezone
        from trellis.domain_move_tool import handle_move_update
        out = handle_move_update(self.user if hasattr(self, "user") else uuid.uuid4(),
                                 {"what": "race"}, datetime.now(timezone.utc),
                                 move_service=self._service())
        self.assertIn("plan, athlete, or workout", out)


from datetime import datetime as _dt, timezone as _tz

_NOON = _dt(2026, 3, 10, 12, 0, tzinfo=_tz.utc)


class TestPartialSyncReceipt:
    """A sync where a Garmin request failed is reported as partial, naming what
    wasn't refreshed — never a plain 'Synced'."""

    class _Move:
        def __init__(self, unavailable):
            self._unavailable = unavailable

        def sync_garmin(self, user_id, *, now):
            return {"activities": 1, "health_records": 3, "health_through": "2026-03-10",
                    "unavailable": self._unavailable}

    def test_partial_names_the_day_and_the_groups(self):
        from trellis.domain_move_tool import handle_sync_garmin
        out = handle_sync_garmin(uuid.uuid4(), {}, _NOON,
                                 move_service=self._Move({"2026-03-10": ("sleep", "hrv")}))
        assert out.startswith("Partly synced Garmin")
        assert "2026-03-10: sleep, hrv" in out

    def test_complete_sync_reads_as_before(self):
        from trellis.domain_move_tool import handle_sync_garmin
        out = handle_sync_garmin(uuid.uuid4(), {}, _NOON,
                                 move_service=self._Move({}))
        assert out.startswith("Synced Garmin") and "Not refreshed" not in out


class TestWholeSessionContainer:
    """A container row duplicates the whole session and must go; a long real
    effort must never be mistaken for one."""

    @staticmethod
    def _detail(rows):
        from trellis.infra_garmin import GarminActivityDetail
        return GarminActivityDetail(activity_id="x", raw={"typedSplits": {"splits": rows}})

    def test_a_dominant_real_effort_is_kept(self):
        from trellis.domain_move_service import _extract_splits
        rows = [{"type": "RWD_WALK", "duration": 300.0, "distance": 400.0},
                {"type": "RWD_RUN", "duration": 1800.0, "distance": 5000.0},
                {"type": "RWD_STAND", "duration": 120.0, "distance": 5.0},
                {"type": "RWD_WALK", "duration": 300.0, "distance": 400.0}]
        assert [s["time"] for s in _extract_splits(self._detail(rows))] == ["5:00", "30:00", "2:00", "5:00"]

    def test_a_row_enclosing_the_others_in_time_is_dropped(self):
        from trellis.domain_move_service import _extract_splits
        def row(kind, start, secs):
            h, m = divmod(start // 60, 60)
            eh, em = divmod((start + secs) // 60, 60)
            return {"type": kind, "duration": float(secs), "distance": 100.0,
                    "startTimeGMT": f"2026-03-10T{8 + h:02d}:{m:02d}:00.0",
                    "endTimeGMT": f"2026-03-10T{8 + eh:02d}:{em:02d}:00.0"}
        rows = [row("RWD_RUN", 0, 2520), row("RWD_WALK", 0, 300), row("RWD_RUN", 300, 1800),
                row("RWD_STAND", 2100, 120), row("RWD_WALK", 2220, 300)]
        assert [s["time"] for s in _extract_splits(self._detail(rows))] == ["5:00", "30:00", "2:00", "5:00"]

    def test_without_times_nothing_is_dropped_on_duration(self):
        """5 + 15 + 5 + 5: the 15 equals the rest combined and is the actual run.
        Duration is never evidence of a container."""
        from trellis.domain_move_service import _extract_splits
        rows = [{"type": "RWD_WALK", "duration": 300.0, "distance": 400.0},
                {"type": "RWD_RUN", "duration": 900.0, "distance": 2500.0},
                {"type": "RWD_STAND", "duration": 300.0, "distance": 5.0},
                {"type": "RWD_WALK", "duration": 300.0, "distance": 400.0}]
        assert [s["time"] for s in _extract_splits(self._detail(rows))] == ["5:00", "15:00", "5:00", "5:00"]


class TestGarminIsAskedOnlyForWhatIsNotHeld:
    """The record is Trellis's. A finished activity's detail was fetched again
    on every sync — five activities, six requests each, four times a day — and
    a read used whatever was stored, even a fetch that had failed part-way,
    for ever. Now there are three states and the coach is told which:
    never fetched, a fetch that failed, and a detail that arrived with no laps."""

    LAPS = {"lapDTOs": [{"distance": 1000.0, "duration": 360.0, "averageHR": 150.0}]}

    class _Store:
        """Holds detail the way the repository does: a failed section keeps
        what was stored, and each write is stamped."""
        def __init__(self, clock):
            self.rows, self.clock, self.writes = {}, clock, 0

        def get_activity_detail(self, uid, aid):
            row = self.rows.get(aid)
            return None if row is None else dict(row)

        def upsert_activity_detail(self, *, user_id, activity_id, raw_data, sync_run_id):
            self.writes += 1
            failed = [k[:-5] for k in raw_data if k.endswith("Error")]
            row = self.rows.setdefault(activity_id, {"splits": [], "splitSummaries": {}, "typedSplits": {}, "exerciseSets": {}})
            for key in ("splits", "splitSummaries", "typedSplits", "exerciseSets"):
                if raw_data.get(key):
                    row[key] = raw_data[key]
            row["unavailable"], row["tried_at"] = failed, self.clock()
            return tuple(failed)

    class _Garmin:
        def __init__(self, answers):
            self.answers, self.asked = list(answers), 0

        def activity_detail(self, uid, aid):
            from trellis.infra_garmin import GarminActivityDetail
            self.asked += 1
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return GarminActivityDetail(activity_id=aid, raw=answer)

    def _service(self, answers):
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService
        self.now = _NOON
        act = SimpleNamespace(garmin_activity_id="g1", name="Morning Run", ran_on=_NOON.date(),
                              distance_km=5.0, duration_min=30.0, avg_hr=150, max_hr=165, climb_m=None,
                              note=None, user_note=None, activity_type="running")
        self.store, self.garmin = self._Store(lambda: self.now), self._Garmin(answers)
        svc = MoveService(SimpleNamespace(recent_workouts=lambda uid, limit: [act]), None, ZoneInfo("UTC"),
                          garmin_read=self.garmin, health_repo=self.store)
        return svc

    def _read(self, svc):
        from trellis.domain_move_tool import handle_move_get
        return handle_move_get(uuid.uuid4(), {"what": "run_detail"}, self.now, move_service=svc)

    def _later(self, minutes):
        from datetime import timedelta
        self.now = self.now + timedelta(minutes=minutes)

    def test_never_fetched_is_fetched_once_and_then_read_from_the_record(self):
        svc = self._service([{"splits": self.LAPS}])
        first = self._read(svc)
        self._later(600)
        second = self._read(svc)
        assert self.garmin.asked == 1
        assert "#1" in first and first == second

    def test_a_detail_that_arrived_with_no_laps_is_whole_and_is_not_asked_for_again(self):
        svc = self._service([{"activity": {"summaryDTO": {"averageHR": 150}}}])
        out = self._read(svc)
        self._later(600)
        again = self._read(svc)
        assert self.garmin.asked == 1
        assert "(fetched whole: Garmin has no laps for it)" in out and out == again
        assert "Fetch failed" not in out                             # an empty answer is not a failure

    def test_a_failed_section_is_named_with_when_and_is_not_asked_for_again_at_once(self):
        svc = self._service([{"splitsError": "upstream timeout", "typedSplits": {"splits": []}},
                             {"splits": self.LAPS}])
        out = self._read(svc)
        assert "Fetch failed: splits, tried 10 Mar 12:00, retried after 12:30. Not an empty answer." in out
        assert "(no laps stored yet)" in out
        self._later(29)
        self._read(svc)
        assert self.garmin.asked == 1                                 # within the wait: the record is read, Garmin is not
        self._later(2)
        healed = self._read(svc)
        assert self.garmin.asked == 2
        assert "#1" in healed and "Fetch failed" not in healed

    def test_a_request_that_fails_outright_is_remembered_and_said(self):
        """It was logged, and the coach was told there was no detail for this run."""
        svc = self._service([ConnectionError("worker unreachable"), ConnectionError("still unreachable")])
        out = self._read(svc)
        assert "Fetch failed: this workout's detail, tried 10 Mar 12:00" in out
        self._later(5)
        self._read(svc)
        assert self.garmin.asked == 1                                 # reading it again does not hammer Garmin
        assert self.store.rows["g1"]["unavailable"] == ["fetch"]

    def test_a_failed_fetch_keeps_the_laps_that_were_stored(self):
        svc = self._service([ConnectionError("worker unreachable")])
        self.store.rows["g1"] = {"splits": self.LAPS, "splitSummaries": {}, "typedSplits": {}, "exerciseSets": {},
                                 "unavailable": ["typedSplits"], "tried_at": _NOON}
        self._later(60)
        out = self._read(svc)
        assert self.garmin.asked == 1
        assert "#1" in out and "Below: what was stored before." in out

    def test_with_no_garmin_connection_nothing_is_asked_and_that_is_what_is_said(self):
        svc = self._service([])
        svc._garmin_read = None
        assert "(laps never fetched)" in self._read(svc)

    def test_when_to_ask_is_decided_in_one_place(self):
        from datetime import timedelta
        from trellis.infra_tracking import DETAIL_RETRY_AFTER, detail_is_due
        assert detail_is_due(None, _NOON)
        assert not detail_is_due({"unavailable": []}, _NOON)
        assert not detail_is_due({"unavailable": [], "tried_at": _NOON - timedelta(days=90)}, _NOON)
        tried = {"unavailable": ["splits"], "tried_at": _NOON}
        assert not detail_is_due(tried, _NOON + DETAIL_RETRY_AFTER - timedelta(seconds=1))
        assert detail_is_due(tried, _NOON + DETAIL_RETRY_AFTER)


class TestSyncFetchesOnlyWhatIsMissing:
    def _sync(self, held, answers):
        from types import SimpleNamespace
        from trellis.infra_garmin import GarminActivityDetail, GarminSyncService
        asked = []

        class Client:
            def activity_detail(self, user_id, aid):
                asked.append(aid)
                answer = answers[aid]
                if isinstance(answer, Exception):
                    raise answer
                return GarminActivityDetail(activity_id=aid, raw=answer)

        class Health:
            def __init__(self): self.written = {}
            def latest_activities(self, uid, *, limit, activity_type=None):
                return tuple(SimpleNamespace(activity_id=a, name=a) for a in ("new", "whole", "broken", "just-tried"))[:limit]
            def get_activity_detail(self, uid, aid): return held.get(aid)
            def upsert_activity_detail(self, *, user_id, activity_id, raw_data, sync_run_id):
                self.written[activity_id] = raw_data
                return tuple(k[:-5] for k in raw_data if k.endswith("Error"))
            def start_sync(self, run): return run
            def finish_sync(self, run): return run

        health = Health()
        service = GarminSyncService(connection_repository=None, health_repository=health, client=Client())
        return service, health, asked

    def test_only_the_missing_and_the_incomplete_are_asked_for(self):
        from datetime import timedelta
        held = {"whole": {"unavailable": [], "tried_at": _NOON - timedelta(days=3)},
                "broken": {"unavailable": ["splits"], "tried_at": _NOON - timedelta(hours=6)},
                "just-tried": {"unavailable": ["splits"], "tried_at": _NOON - timedelta(minutes=5)}}
        service, health, asked = self._sync(held, {"new": {"splits": [1]}, "broken": {"splits": [1]}})
        count, _ = service._sync_activity_details(uuid.uuid4(), now=_NOON, limit=5)
        assert asked == ["new", "broken"] and count == 2

    def test_a_request_that_fails_is_remembered_before_the_sync_gives_up(self):
        import pytest
        service, health, asked = self._sync({}, {"new": TimeoutError("no answer")})
        with pytest.raises(TimeoutError):
            service._sync_activity_details(uuid.uuid4(), now=_NOON, limit=5)
        assert asked == ["new"] and list(health.written["new"]) == ["fetchError"]


class TestReadingTheLogbookByDate:
    """The logbook is read by DATE, as far back as the record goes. Reading
    only "the latest few" hid every workout older than a fortnight from the
    coach, though all of it was stored."""

    class _Logbook:
        def __init__(self, workouts):
            self.workouts = sorted(workouts, key=lambda w: w.ran_on, reverse=True)
            self.notes = {}

        def recent_workouts(self, user_id, *, limit):
            return self.workouts[:limit]

        def workouts_between(self, user_id, first, last, *, limit):
            return [w for w in self.workouts if first <= w.ran_on <= last][:limit]

        def set_user_note(self, user_id, activity_id, note):
            self.notes[activity_id] = note
            return True

        def append_words(self, user_id, activity_id, words):
            now = self.notes.get(activity_id) or ""
            if words.lower() not in now.lower():
                self.notes[activity_id] = f"{now} — {words}" if now else words
            return self.notes[activity_id]

        def get(self, user_id): return None

    @staticmethod
    def _workout(day, name, kind="running", aid=None, km=5.0):
        from uuid import uuid4
        from trellis.domain_move_models import RunLog
        return RunLog(id=uuid4(), user_id=uuid4(), ran_on=day, note=name, name=name,
                      distance_km=km, garmin_activity_id=aid or f"{day}-{kind}",
                      activity_type=kind)

    def _service(self, workouts):
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService

        class _Goals:
            def list_training_goals(self, uid): return []

        self.repo = self._Logbook(workouts)
        return MoveService(self.repo, _Goals(), ZoneInfo("UTC"))

    def _get(self, svc, **asked):
        from trellis.domain_move_tool import handle_move_get
        return handle_move_get(uuid.uuid4(), asked, _NOON, move_service=svc)

    def _months(self):
        """A workout every third day for four months, newest 10 Mar 2026."""
        from datetime import timedelta
        return [self._workout(_NOON.date() - timedelta(days=3 * i), f"Run {i}") for i in range(40)]

    # -- one workout ----------------------------------------------------------

    def test_a_workout_months_old_is_read_by_its_date(self):
        months = self._months()
        old = months[-1]
        out = self._get(self._service(months), what="run_detail", date=old.ran_on.isoformat())
        assert out.startswith(f"{old.name} — {old.ran_on.isoformat()}")

    def test_no_date_still_reads_the_most_recent(self):
        out = self._get(self._service(self._months()), what="run_detail")
        assert out.startswith("Run 0 — 2026-03-10")

    def test_a_day_with_two_activities_is_never_guessed(self):
        import datetime as dt
        day = dt.date(2026, 2, 3)
        svc = self._service([self._workout(day, "Morning Run"),
                             self._workout(day, "Gym", kind="strength_training", km=None)])
        out = self._get(svc, what="run_detail", date="2026-02-03")
        assert "several activities" in out and "Morning Run" in out and "Gym" in out
        assert "sport" in out
        named = self._get(svc, what="run_detail", date="2026-02-03", sport="strength")
        assert named.startswith("Gym — 2026-02-03")

    def test_two_of_the_same_sport_on_a_day_says_it_cannot_tell_them_apart(self):
        import datetime as dt
        day = dt.date(2026, 2, 3)
        svc = self._service([self._workout(day, "Morning Run", aid="a"),
                             self._workout(day, "Evening Run", aid="b")])
        out = self._get(svc, what="run_detail", date="2026-02-03", sport="run")
        assert "can't tell them apart" in out and "none was read" in out

    def test_a_sport_not_on_record_that_day_names_what_the_day_holds(self):
        import datetime as dt
        svc = self._service([self._workout(dt.date(2026, 2, 3), "Gym", kind="strength_training")])
        out = self._get(svc, what="run_detail", date="2026-02-03", sport="run")
        assert out.startswith("No run activity is recorded on 2026-02-03") and "Gym" in out

    def test_an_empty_day_says_so(self):
        out = self._get(self._service(self._months()), what="run_detail", date="2025-01-01")
        assert out == "Nothing is recorded on 2025-01-01."

    def test_a_sport_without_a_date_is_the_latest_of_that_sport(self):
        import datetime as dt
        svc = self._service([self._workout(dt.date(2026, 3, 9), "Gym", kind="strength_training"),
                             self._workout(dt.date(2026, 3, 7), "Easy Run")])
        assert self._get(svc, what="run_detail").startswith("Gym")
        assert self._get(svc, what="run_detail", sport="run").startswith("Easy Run — 2026-03-07")

    # -- a stretch of days ----------------------------------------------------

    @staticmethod
    def _listed(out):
        """The workout lines of a logbook: the ones that begin with a date."""
        return [line for line in out.splitlines() if line[:2] == "  " and line[2:6].isdigit() and line[6] == "-"]

    def test_history_for_a_stretch_lists_those_days_and_no_others(self):
        out = self._get(self._service(self._months()), what="history",
                        since="2025-12-01", until="2025-12-31")
        days = [line.strip()[:10] for line in self._listed(out)]
        assert out.startswith("Logbook 2025-12-01 to 2025-12-31 — ")
        assert days and all("2025-12-01" <= d <= "2025-12-31" for d in days)
        assert days == sorted(days, reverse=True)

    def test_history_for_one_day_is_that_day_twice(self):
        out = self._get(self._service(self._months()), what="history", since="2026-03-10", until="2026-03-10")
        assert out.startswith("Logbook 2026-03-10 — 1 workout.")
        assert self._listed(out) == ["  2026-03-10 — 5.0km: Run 0 [activity:2026-03-10-running]"]   # citable
        assert "By week" not in out                                  # one day is not a week-by-week story

    def test_history_without_a_date_is_the_last_28_days(self):
        out = self._get(self._service(self._months()), what="history")
        assert out.startswith("Logbook 2026-02-11 to 2026-03-10 — 10 workouts.")
        assert len(self._listed(out)) == 10

    def test_a_stretch_holding_more_than_is_listed_says_so_and_still_adds_all_of_it_up(self):
        import datetime as dt
        from trellis.domain_move_tool import _HISTORY_SHOWN
        day = dt.date(2026, 1, 1)
        many = [self._workout(day + dt.timedelta(days=i), f"Run {i}") for i in range(_HISTORY_SHOWN + 5)]
        out = self._get(self._service(many), what="history", since="2026-01-01", until="2026-12-31")
        assert len(self._listed(out)) == _HISTORY_SHOWN
        oldest_listed = (day + dt.timedelta(days=5)).isoformat()
        assert (f"Workouts — the latest {_HISTORY_SHOWN} of {_HISTORY_SHOWN + 5}; the sums cover all "
                f"{_HISTORY_SHOWN + 5}. Earlier ones: since=2026-01-01 until={oldest_listed}") in out
        assert f"  running ×{_HISTORY_SHOWN + 5}: {5.0 * (_HISTORY_SHOWN + 5)}km" in out

    def test_an_empty_stretch_says_so_and_where_the_record_is(self):
        out = self._get(self._service(self._months()), what="history",
                        since="2024-01-01", until="2024-01-31")
        assert out == ("Nothing is recorded for 2024-01-01 to 2024-01-31. "
                       "The latest workout on record is 2026-03-10.")

    def test_an_empty_record_says_that(self):
        out = self._get(self._service([]), what="history")
        assert "Nothing is recorded at all yet" in out

    def test_dates_that_cannot_be_read_are_refused_by_name(self):
        svc = self._service(self._months())
        assert "Invalid since '3 March'" in self._get(svc, what="history", since="3 March")
        assert "Invalid until 'soon'" in self._get(svc, what="history", since="2026-03-01", until="soon")
        assert "Invalid date 'last Tuesday'" in self._get(svc, what="run_detail", date="last Tuesday")
        assert "is before since" in self._get(svc, what="history", since="2026-03-05", until="2026-03-01")
        assert "is after today" in self._get(svc, what="history", since="2026-04-01")

    def test_since_alone_runs_to_today_and_until_alone_is_the_28_days_before_it(self):
        svc = self._service(self._months())
        assert self._get(svc, what="history", since="2026-01-01").startswith("Logbook 2026-01-01 to 2026-03-10 — ")
        assert self._get(svc, what="history", until="2026-01-31").startswith("Logbook 2026-01-04 to 2026-01-31 — ")

    def test_a_field_the_read_does_not_take_is_refused_by_name_and_nothing_is_read(self):
        """The model asked for a stretch with `since` when the field was `date`.
        It was ignored, the refusal named a different field, and it took three
        calls to read two stretches."""
        svc = self._service(self._months())
        out = self._get(svc, what="history", date="2026-01-01", until="2026-01-31")
        assert out == "history does not take date — it takes since, until, sport. Nothing was read."
        out = self._get(svc, what="run_detail", since="2026-01-01")
        assert out == "run_detail does not take since — it takes date, sport. Nothing was read."
        out = self._get(svc, what="history", since="2026-01-01", frm="2026-01-01", limit="5")
        assert out == "history does not take frm, limit — it takes since, until, sport. Nothing was read."
        assert self._get(svc, what="plan", since="2026-01-01") == (
            "plan does not take since — it takes nothing beside what. Nothing was read.")

    def test_the_names_are_the_ones_the_other_houses_use(self):
        from trellis.domain_move_tool import MOVE_GET_TOOL, MOVE_UPDATE_TOOL
        from trellis.domain_sense_tool import SENSE_GET_TOOL
        reads = set(MOVE_GET_TOOL["input_schema"]["properties"])
        assert {"since", "until"} <= reads and {"since", "until"} <= set(SENSE_GET_TOOL["input_schema"]["properties"])
        assert "date" in reads and "date" in MOVE_UPDATE_TOOL["input_schema"]["properties"]

    # -- one way of finding a workout ------------------------------------------

    def test_a_note_reaches_a_workout_however_many_came_after_it(self):
        """The note used to search the latest 200 activities for the day: past
        that, an older workout could not be written on."""
        import datetime as dt
        first = dt.date(2025, 1, 1)
        many = [self._workout(first + dt.timedelta(days=i), f"Run {i}") for i in range(260)]
        svc = self._service(many)
        updated = svc.annotate_workout(uuid.uuid4(), first, "the first one")
        assert updated is not None and updated.user_note == "the first one"
        assert self.repo.notes == {many[0].garmin_activity_id: "the first one"}

    def test_reading_and_writing_choose_the_same_activity(self):
        import datetime as dt
        day = dt.date(2026, 2, 3)
        svc = self._service([self._workout(day, "Morning Run", aid="run-1"),
                             self._workout(day, "Gym", kind="strength_training", aid="gym-1")])
        svc.annotate_workout(uuid.uuid4(), day, "heavy legs", sport="strength")
        assert list(self.repo.notes) == ["gym-1"]
        assert svc.review_run(uuid.uuid4(), on_date=day, sport="strength")["overall"]["name"] == "Gym"

    def test_the_read_tool_names_a_workout_as_the_write_tool_does(self):
        from trellis.domain_move_tool import MOVE_GET_TOOL, MOVE_UPDATE_TOOL
        reads = MOVE_GET_TOOL["input_schema"]["properties"]
        writes = MOVE_UPDATE_TOOL["input_schema"]["properties"]
        assert {"date", "sport"} <= set(reads) and {"date", "sport"} <= set(writes)
        assert set(reads) == {"what", "since", "until", "date", "sport"}      # a position number is not a name


class TestWhereADayBegins:
    """A day is cut on the user's clock — including the two days a year that
    are not 24 hours long."""

    def test_a_day_begins_at_local_midnight(self):
        from datetime import date
        from zoneinfo import ZoneInfo
        from trellis.domain_move_repo import _day_starts
        utc = _day_starts(date(2026, 3, 11), ZoneInfo("UTC"))
        assert _day_starts(date(2026, 3, 11), ZoneInfo("Asia/Tokyo")) == utc - 9 * 3600

    def test_the_day_the_clocks_change_is_its_real_length(self):
        from datetime import date
        from zoneinfo import ZoneInfo
        from trellis.domain_move_repo import _day_starts
        tz = ZoneInfo("Europe/London")
        assert _day_starts(date(2026, 3, 30), tz) - _day_starts(date(2026, 3, 29), tz) == 23 * 3600
        assert _day_starts(date(2026, 10, 26), tz) - _day_starts(date(2026, 10, 25), tz) == 25 * 3600


class TestTheLogbookShowsWhatWasDone:
    """The coach compares one stretch of training with another. It was handed a
    date, a distance and a name per workout — no time, no pace, no climb, no
    sums — and left to open runs one at a time and do the arithmetic."""

    @staticmethod
    def _w(day, kind="running", km=None, minutes=None, hr=None, climb=None, name=None, words=None):
        import datetime as dt
        from uuid import uuid4
        from trellis.domain_move_models import RunLog
        name = name or kind.replace("_", " ").title()
        return RunLog(id=uuid4(), user_id=uuid4(), ran_on=dt.date.fromisoformat(day),
                      note=name, name=name, distance_km=km, duration_min=minutes, avg_hr=hr,
                      climb_m=climb, activity_type=kind, user_note=words,
                      garmin_activity_id=f"{day}-{kind}-{km}")

    def _book(self, workouts, **asked):
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService
        from trellis.domain_move_tool import handle_move_get

        class _Repo:
            def workouts_between(self, user_id, first, last, *, limit):
                found = sorted((w for w in workouts if first <= w.ran_on <= last),
                               key=lambda w: w.ran_on, reverse=True)
                return found[:limit]
            def recent_workouts(self, user_id, *, limit):
                return sorted(workouts, key=lambda w: w.ran_on, reverse=True)[:limit]

        svc = MoveService(_Repo(), None, ZoneInfo("UTC"))
        return handle_move_get(uuid.uuid4(), {"what": "history", **asked}, _NOON, move_service=svc)

    def test_a_workout_line_carries_time_pace_heart_rate_climb_and_their_words(self):
        out = self._book([self._w("2026-03-04", km=8.0, minutes=40.0, hr=150, climb=120.0,
                                  name="Easy Run", words="hilly route, felt comfortable")],
                         since="2026-03-04", until="2026-03-04")
        assert ("  2026-03-04 — 8.0km, 40:00, 5:00/km, avg HR 150, climb 120m: "
                "Easy Run — hilly route, felt comfortable [activity:2026-03-04-running-8.0]") in out.splitlines()

    def test_a_sport_without_distance_is_not_given_a_pace(self):
        out = self._book([self._w("2026-03-04", "strength_training", minutes=61.5, hr=110, name="Gym"),
                          self._w("2026-03-05", "cycling", km=20.0, minutes=60.0)], since="2026-03-04", until="2026-03-05")
        lines = out.splitlines()
        assert "  2026-03-04 [strength training] — 1:01:30, avg HR 110: Gym [activity:2026-03-04-strength_training-None]" in lines
        assert "  2026-03-05 [cycling] — 20.0km, 1:00:00: Cycling [activity:2026-03-05-cycling-20.0]" in lines   # km per hour sport: no min/km

    def test_totals_are_per_sport_and_pace_is_total_time_over_total_distance(self):
        out = self._book([self._w("2026-03-02", km=10.0, minutes=50.0, hr=160, climb=100.0),
                          self._w("2026-03-04", km=5.0, minutes=40.0, hr=130, climb=20.0),
                          self._w("2026-03-05", "strength_training", minutes=60.0)],
                         since="2026-03-02", until="2026-03-08")
        assert "  running ×2: 15.0km, 1:30:00, 6:00/km, climb 120m, avg HR 147" in out     # (160×50 + 130×40) / 90
        assert "  strength training ×1: 1:00:00, heart rate not recorded" in out

    def test_a_missing_heart_rate_is_unknown_never_zero(self):
        out = self._book([self._w("2026-03-02", km=5.0, minutes=30.0, hr=150),
                          self._w("2026-03-03", km=5.0, minutes=30.0, hr=None),
                          self._w("2026-03-04", km=5.0, minutes=30.0, hr=160)],
                         since="2026-03-02", until="2026-03-04")
        assert "avg HR 155 (known for 2 of 3)" in out

    def test_every_week_of_the_stretch_is_there_part_weeks_say_so_and_an_empty_one_is_named(self):
        out = self._book([self._w("2026-03-19", km=6.0, minutes=36.0),        # Thu
                          self._w("2026-03-03", km=5.0, minutes=30.0)],       # Tue, two weeks before
                         since="2026-03-03", until="2026-03-19")
        weeks = out[out.index("By week"):out.index("Workouts")].splitlines()[1:]
        assert weeks == [
            "  16 Mar – 19 Mar (part week: Mon–Thu only): running ×1: 6.0km, 36:00, 6:00/km, heart rate not recorded",
            "  9 Mar – 15 Mar: nothing recorded",
            "  3 Mar – 8 Mar (part week: Tue–Sun only): running ×1: 5.0km, 30:00, 6:00/km, heart rate not recorded",
        ]

    def test_a_sport_can_be_asked_for_alone(self):
        out = self._book([self._w("2026-03-02", km=5.0, minutes=30.0),
                          self._w("2026-03-02", "strength_training", minutes=60.0),
                          self._w("2026-03-03", "trail_running", km=7.0, minutes=50.0)],
                         since="2026-03-01", until="2026-03-07", sport="run")
        assert out.startswith("Logbook 2026-03-01 to 2026-03-07, run only — 2 workouts.")
        assert "strength" not in out

    def test_a_sport_not_done_in_the_stretch_says_so(self):
        out = self._book([self._w("2026-03-02", km=5.0, minutes=30.0)],
                         since="2026-03-01", until="2026-03-07", sport="swim")
        assert out == "No swim is recorded for 2026-03-01 to 2026-03-07. The latest workout on record is 2026-03-02."

    def test_the_logbook_says_what_its_figures_are_measured_over(self):
        out = self._book([self._w("2026-03-02", km=5.0, minutes=30.0)], since="2026-03-02", until="2026-03-02")
        first = out.splitlines()[0]
        assert first.endswith("Recorded time: walks in, paused time out.")
        assert "every walk and pause" not in out


class TestTheCoachStartsFromWhatWasDone:
    """Every turn the coach was handed the goal, the plan, this week's dates and
    the readiness numbers — and nothing of what had actually been run. It
    proposed a long run the day after one was cut short, without having seen it."""

    def _context(self, workouts, week=(), held=(), now=_NOON):
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService
        from trellis.domain_move_tool import move_context_loader

        class _Repo:
            def get(self, user_id):
                return SimpleNamespace(plan={"week": list(week)}, baseline=None) if week else None
            def open_proposal(self, user_id): return None
            def workouts_between(self, user_id, first, last, *, limit):
                found = sorted((w for w in workouts if first <= w.ran_on <= last),
                               key=lambda w: w.ran_on, reverse=True)
                return found[:limit]
            def first_workout_day(self, user_id):
                return min((w.ran_on for w in workouts), default=None)
            def held_notes(self, user_id): return list(held)

        class _Goals:
            def list_training_goals(self, uid): return []

        svc = MoveService(_Repo(), _Goals(), ZoneInfo("UTC"))
        return move_context_loader(svc, _Goals())(uuid.uuid4(), now)

    _w = staticmethod(TestTheLogbookShowsWhatWasDone._w)

    def _section(self, context, starts, ends):
        return context[context.index(starts):context.index(ends)].splitlines()[1:]

    def test_planned_sits_beside_done_with_their_words(self):
        context = self._context(                                     # today is Tuesday 10 March 2026
            [self._w("2026-03-09", km=6.0, minutes=47.0, hr=155, name="Morning Run", words="cut it short, too hot"),
             self._w("2026-03-06", "strength_training", minutes=60.0, name="Gym")],
            week=[{"date": "2026-03-09", "type": "long", "detail": "65min"},
                  {"date": "2026-03-07", "type": "easy", "detail": "30min"},
                  {"date": "2026-03-10", "type": "rest", "detail": ""}])
        days = self._section(context, "Day by day, planned beside done (the last 14 days; days with nothing are left out):", "By week")
        assert days == [
            "  Tue 10 Mar (today) | planned: rest | done: nothing recorded yet",
            '  Mon 9 Mar | planned: long | done: running 6.0km, 47:00, 7:50/km, avg HR 155 (Morning Run)'
            ' — they said: "cut it short, too hot"',
            "  Sat 7 Mar | planned: easy | done: nothing recorded",
            "  Fri 6 Mar | planned: nothing | done: strength training 1:00:00 (Gym)",
        ]

    def test_what_is_not_known_is_said_to_be_not_known(self):
        context = self._context([self._w("2026-03-04", km=8.0, minutes=48.0)])
        assert "nothing recorded = not known, not skipped." in context
        assert "From the watch: observations, not conclusions." in context

    def test_their_words_awaiting_an_activity_are_in_front_of_the_coach(self):
        from uuid import uuid4
        from trellis.domain_move_models import PendingNote
        note = PendingNote(id=uuid4(), user_id=uuid4(), on_date=_NOON.date(), words="stopped at 47 minutes", said_at=_NOON)
        context = self._context([self._w("2026-03-04", km=8.0, minutes=48.0)], held=[note])
        assert self._section(context, "Their words, awaiting an activity:", "By week") == [
            '  Tue 10 Mar: "stopped at 47 minutes" (no activity recorded yet)']

    def test_words_that_several_activities_fit_are_to_be_asked_about(self):
        from dataclasses import replace
        from uuid import uuid4
        from trellis.domain_move_models import PendingNote
        note = PendingNote(id=uuid4(), user_id=uuid4(), on_date=_NOON.date(), words="felt strong", said_at=_NOON)
        two = [replace(self._w("2026-03-10", km=5.0, minutes=30.0), garmin_activity_id=a) for a in ("a", "b")]
        assert '"felt strong" (2 activities fit — ask which)' in self._context(two, held=[note])

    def test_this_week_so_far_and_the_eight_whole_weeks_before_it(self):
        context = self._context([
            self._w("2026-03-10", km=5.0, minutes=30.0, hr=150),
            self._w("2026-03-04", km=8.0, minutes=48.0, hr=152),
            self._w("2026-01-12", km=6.0, minutes=36.0),              # the first day of the nine weeks
            self._w("2026-01-11", km=42.0, minutes=300.0),            # the day before them
        ])
        weeks = self._section(context, "By week, Mon–Sun, recorded time (the last 8 whole weeks):", "By month")
        assert [w.strip().split(":")[0] for w in weeks] == [
            "9 Mar – 10 Mar (part week", "2 Mar – 8 Mar", "23 Feb – 1 Mar", "16 Feb – 22 Feb", "9 Feb – 15 Feb",
            "2 Feb – 8 Feb", "26 Jan – 1 Feb", "19 Jan – 25 Jan", "12 Jan – 18 Jan"]
        assert "nothing recorded" in weeks[2] and "42.0km" not in "\n".join(weeks)

    def test_the_months_are_volume_and_say_what_they_cover(self):
        context = self._context([
            self._w("2026-03-04", km=8.0, minutes=48.0, hr=152),
            self._w("2026-02-20", km=12.0, minutes=80.0),
            self._w("2026-02-08", km=6.0, minutes=40.0),
            self._w("2026-02-03", "strength_training", minutes=60.0),
            self._w("2025-12-17", km=5.0, minutes=30.0),
        ])
        months = self._section(context, "By month, volume only. The record begins 17 Dec 2025:", "What they have done")
        assert months == [
            "  Mar 2026 (part: 1–10): running ×1: 8.0km, 48:00",
            "  Feb 2026: running ×2: 18.0km, 2:00:00, longest 12.0km · strength training ×1: 1:00:00",
            "  Jan 2026: nothing recorded",
            "  Dec 2025 (part: 17–31): running ×1: 5.0km, 30:00",
        ]
        assert not [m for m in months if "/km" in m or "HR" in m]     # how much, never how fast
        marks = self._section(context, "What they have done (running, the whole record — the latest week is not the ceiling):", "Other days")
        assert marks[0] == "  Longest run: 12km, 1:20:00 (20 Feb 2026)"
        assert marks[1] == "  Longest in the last four weeks: 12km (20 Feb)"         # today is 10 Mar; four weeks reach 9 Feb
        assert marks[2].startswith("  Biggest week: 1 runs, 12km (w/c 16 Feb 2026)")

    def test_a_month_names_three_sports_and_counts_the_rest(self):
        kinds = ("running", "running", "running", "cycling", "cycling", "strength_training", "yoga", "hiking")
        context = self._context([self._w(f"2026-02-{i + 1:02d}", kind, km=5.0, minutes=30.0)
                                 for i, kind in enumerate(kinds)])
        assert "  Feb 2026: running ×3: 15.0km, 1:30:00, longest 5.0km · cycling ×2: 10.0km, 1:00:00, longest 5.0km · " in context
        assert context.count("other ×2") == 1

    def test_it_says_what_it_is_not(self):
        context = self._context([self._w("2026-03-04", km=8.0, minutes=48.0)])
        assert "Other days, or a comparison: move_get history. One stretch's figures are never another's." in context

    def test_no_record_no_claim(self):
        assert "From the watch: observations" not in self._context([])

    def test_their_words_are_cut_at_a_length_and_the_cut_is_said(self):
        long = "word " * 80
        context = self._context([self._w("2026-03-09", km=6.0, minutes=47.0, words=long.strip())])
        assert "… [cut here]" in context


class TestTheirWordsAreKeptBeforeTheWatchCatchesUp:
    """They finished a run and said how it went. The run had not synced, so the
    save failed, nothing tried again, and the run sits on record with no note."""

    class _Repo:
        def __init__(self):
            self.workouts, self.held, self.notes = [], [], {}

        def workouts_between(self, user_id, first, last, *, limit):
            return [w for w in self.workouts if first <= w.ran_on <= last][:limit]

        def hold_note(self, note):
            self.held.append(note)
            return note

        def held_notes(self, user_id):
            return list(self.held)

        def append_words(self, user_id, activity_id, words):
            """As the database does it: onto the note as it is NOW."""
            now = self.notes.get(activity_id) or next(
                (w.user_note for w in self.workouts if w.garmin_activity_id == activity_id), None) or ""
            if words.lower() not in now.lower():
                self.set_user_note(user_id, activity_id, f"{now} — {words}" if now else words)
            return self.notes.get(activity_id, now)

        def attach_note(self, note, activity_id, at):
            if note.id not in {n.id for n in self.held}:
                return False
            self.held = [n for n in self.held if n.id != note.id]
            self.append_words(note.user_id, activity_id, note.words)
            return True

        def set_user_note(self, user_id, activity_id, note):
            from dataclasses import replace
            self.notes[activity_id] = note
            self.workouts = [replace(w, user_note=note) if w.garmin_activity_id == activity_id else w
                             for w in self.workouts]
            return True

        def get(self, user_id): return None

    def _service(self):
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService
        self.repo = self._Repo()
        return MoveService(self.repo, None, ZoneInfo("UTC"))

    @staticmethod
    def _run(aid, hour, kind="running", name="Morning Run"):
        from uuid import uuid4
        from trellis.domain_move_models import RunLog
        started = _NOON.replace(hour=hour, minute=0)
        return RunLog(id=uuid4(), user_id=uuid4(), ran_on=started.date(), note=name, name=name,
                      distance_km=6.0, garmin_activity_id=aid, activity_type=kind, started_at=started)

    def _say(self, svc, words="stopped short, legs heavy", **more):
        from trellis.domain_move_tool import handle_move_update
        return handle_move_update(uuid.uuid4(), {"what": "workout", "date": "2026-03-10", "note": words, **more},
                                  _NOON, move_service=svc)

    def test_words_for_a_run_not_yet_synced_are_kept_and_that_is_what_is_said(self):
        from trellis.core_actions import Status
        svc = self._service()
        out = self._say(svc)
        assert out.status is Status.SUCCEEDED                          # nothing failed: they are saved
        assert str(out).startswith("Kept, awaiting the activity — nothing is recorded on 2026-03-10 yet.")
        assert "not on a workout yet" in str(out)
        (held,) = self.repo.held
        assert (held.words, held.on_date.isoformat(), held.said_at) == ("stopped short, legs heavy", "2026-03-10", _NOON)

    def test_they_go_onto_the_run_when_it_arrives(self):
        svc = self._service()
        self._say(svc)
        self.repo.workouts = [self._run("g1", hour=9)]
        attached = svc.attach_held_words(uuid.uuid4(), now=_NOON)
        assert [(n.words, w.garmin_activity_id) for n, w in attached] == [("stopped short, legs heavy", "g1")]
        assert self.repo.notes == {"g1": "stopped short, legs heavy"} and self.repo.held == []
        assert svc.attach_held_words(uuid.uuid4(), now=_NOON) == []            # once

    def test_a_run_begun_after_they_spoke_is_not_the_one_they_meant(self):
        svc = self._service()
        self._say(svc)                                                       # said at 12:00
        self.repo.workouts = [self._run("evening", hour=18)]
        assert svc.attach_held_words(uuid.uuid4(), now=_NOON) == []
        assert self.repo.notes == {} and len(self.repo.held) == 1

    def test_when_several_fit_it_waits_and_is_never_guessed(self):
        svc = self._service()
        self._say(svc)
        self.repo.workouts = [self._run("early", hour=7), self._run("later", hour=10)]
        assert svc.attach_held_words(uuid.uuid4(), now=_NOON) == []
        ((note, fits),) = svc.held_words(uuid.uuid4())
        assert [w.garmin_activity_id for w in fits] == ["early", "later"]

    def test_a_named_sport_waits_for_that_sport(self):
        svc = self._service()
        self.repo.workouts = [self._run("gym", hour=8, kind="strength_training", name="Gym")]
        out = self._say(svc, sport="run")
        assert "no run activity is recorded on 2026-03-10 yet (that day has: Gym (strength_training))" in str(out)
        assert self.repo.notes == {}                                         # not put on whatever the day holds
        self.repo.workouts.append(self._run("run", hour=9))
        assert [w.garmin_activity_id for _, w in svc.attach_held_words(uuid.uuid4(), now=_NOON)] == ["run"]

    def test_two_notes_for_one_run_both_land(self):
        """Both were worked out from the run as it first arrived: the second
        replaced the first, and both were reported attached."""
        svc = self._service()
        self._say(svc, "stopped short, legs heavy")
        self._say(svc, "the route was hilly")
        self.repo.workouts = [self._run("g1", hour=9)]
        assert len(svc.attach_held_words(uuid.uuid4(), now=_NOON)) == 2
        assert self.repo.notes["g1"] == "stopped short, legs heavy — the route was hilly"
        assert self.repo.held == []

    def test_words_already_on_the_run_are_kept(self):
        from dataclasses import replace
        svc = self._service()
        self._say(svc, "the route was hilly")
        self.repo.workouts = [replace(self._run("g1", hour=9), user_note="new shoes")]
        svc.attach_held_words(uuid.uuid4(), now=_NOON)
        assert self.repo.notes["g1"] == "new shoes — the route was hilly"

    def test_saying_which_activity_places_the_words_and_ends_the_question(self):
        """They answered "the run". The words went on; the note stayed waiting,
        and the coach was still told to ask which."""
        from trellis.domain_move_tool import handle_move_update
        svc = self._service()
        self._say(svc)
        self.repo.workouts = [self._run("run", hour=9), self._run("gym", hour=10, kind="strength_training", name="Gym")]
        assert svc.attach_held_words(uuid.uuid4(), now=_NOON) == []            # two fit: it waits
        out = handle_move_update(uuid.uuid4(), {"what": "workout", "date": "2026-03-10", "sport": "run"},
                                 _NOON, move_service=svc)
        assert str(out) == "Their waiting words are now on 2026-03-10 (running): stopped short, legs heavy"
        assert self.repo.notes == {"run": "stopped short, legs heavy"}
        assert svc.held_words(uuid.uuid4()) == []                              # nothing left to ask about

    def test_repeating_the_waiting_words_places_them_once(self):
        svc = self._service()
        self._say(svc)
        self.repo.workouts = [self._run("run", hour=9), self._run("gym", hour=10, kind="strength_training", name="Gym")]
        self._say(svc, "stopped short, legs heavy", sport="run")
        assert self.repo.notes == {"run": "stopped short, legs heavy"}
        assert svc.held_words(uuid.uuid4()) == []

    def test_a_shortened_repeat_does_not_shorten_their_account(self):
        """Naming the run, the model repeated only "legs heavy". The whole note
        was attached — then replaced, from a copy read earlier, by the repeat."""
        svc = self._service()
        self._say(svc, "stopped short, legs heavy")
        self.repo.workouts = [self._run("run", hour=9), self._run("gym", hour=10, kind="strength_training", name="Gym")]
        out = self._say(svc, "legs heavy", sport="run")
        assert self.repo.notes == {"run": "stopped short, legs heavy"}
        assert "stopped short, legs heavy" in str(out)
        assert svc.held_words(uuid.uuid4()) == []

    def test_a_longer_repeat_keeps_both(self):
        svc = self._service()
        self._say(svc, "legs heavy")
        self.repo.workouts = [self._run("run", hour=9), self._run("gym", hour=10, kind="strength_training", name="Gym")]
        self._say(svc, "legs heavy from the first kilometre", sport="run")
        assert self.repo.notes == {"run": "legs heavy — legs heavy from the first kilometre"}
        assert svc.held_words(uuid.uuid4()) == []

    def test_a_note_is_added_to_what_is_stored_not_to_the_copy_in_hand(self):
        from dataclasses import replace
        svc = self._service()
        self.repo.workouts = [self._run("run", hour=9)]
        in_hand = self.repo.workouts[0]                                        # read before anything landed
        self.repo.set_user_note(in_hand.user_id, "run", "stopped short")        # something lands
        updated = svc._add_words(uuid.uuid4(), in_hand, "very hot")
        assert self.repo.notes == {"run": "stopped short — very hot"}
        assert updated.user_note == "stopped short — very hot"

    def test_a_different_note_on_the_other_activity_leaves_the_words_waiting(self):
        svc = self._service()
        self._say(svc)
        self.repo.workouts = [self._run("run", hour=9), self._run("gym", hour=10, kind="strength_training", name="Gym")]
        self._say(svc, "heavy squats", sport="strength")
        assert self.repo.notes == {"gym": "heavy squats"}
        assert len(svc.held_words(uuid.uuid4())) == 1                          # not swept onto the gym session

    def test_no_note_and_nothing_waiting_is_refused(self):
        from trellis.core_actions import Status
        from trellis.domain_move_tool import handle_move_update
        svc = self._service()
        self.repo.workouts = [self._run("run", hour=9)]
        out = handle_move_update(uuid.uuid4(), {"what": "workout", "date": "2026-03-10"}, _NOON, move_service=svc)
        assert out.status is Status.FAILED and "note is required" in str(out)

    def test_the_sync_that_brings_the_run_says_the_words_are_now_on_it(self):
        from types import SimpleNamespace
        from trellis.domain_move_tool import handle_sync_garmin
        svc = self._service()
        self._say(svc)
        self.repo.workouts = [self._run("g1", hour=9)]
        svc._garmin_sync = SimpleNamespace(sync_recent=lambda uid, days: SimpleNamespace(
            activity_records=1, daily_health_records=1, end_date=_NOON.date(), unavailable={}))
        out = handle_sync_garmin(uuid.uuid4(), {}, _NOON, move_service=svc)
        assert "their words from earlier are now on 2026-03-10 (Morning Run)" in str(out)


class TestWhatTheCoachIsToldToDo:
    """15 Oct 2026: fifty-three lines of guidance, each a fix for one bad run,
    made the coach dive into cards without a conversation and set every block
    soft. The guidance is the role and what the figures are — nothing about
    how to coach. A failure seen twice earns one line, as a principle."""

    def test_the_guidance_is_the_role_and_the_figures_and_nothing_else(self):
        from trellis.domain_move_claude import MOVE_COACH_GUIDANCE as told
        lines = [ln for ln in told.splitlines() if ln.strip()]
        assert lines[0] == "You are their running coach. The plan fits this person and their life, not a template."
        assert "When their week changes, reconsider the week." in lines      # theirs: their weeks change a lot
        assert "A week is proposed once their week is known." in lines       # theirs: asking and proposing at once made no sense
        assert ("You get them to their goal: each week builds on the last. Ease off only if they ask; if you have a reason, "
                "it must be approved by them first.") in lines
        assert "Strength is not yours to set unless they ask." in lines
        # theirs, 22 Nov 2026: with nothing of its own to copy, the coach read one hilly high-HR run and backed
        # everything off — a role, not a tactic: which way a coach leans
        assert len(lines) <= 6

    def test_no_tactics_are_told(self):
        from trellis.domain_move_claude import MOVE_COACH_GUIDANCE as told
        for tactic in ("keep every session", "don't wait to be asked", "Decide rather than ask", "Decide. Say why",
                       "set against those marks", "not a debt", "assessment session", "ask what they aspire"):
            assert tactic not in told

    def test_the_lines_stay_short(self):
        from trellis.domain_move_claude import MOVE_COACH_GUIDANCE as told
        assert max(len(line.split()) for line in told.splitlines()) <= 30

    def test_a_plan_that_has_passed_is_reported_not_made_an_order(self):
        """Context said: review what was run, then author this week, before
        anything else — beside a rule that ordinary talk stays ordinary."""
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService
        from trellis.domain_move_tool import move_context_loader

        class _Repo:
            def get(self, user_id):
                return SimpleNamespace(baseline=None, plan={"week": [{"date": "2026-02-20", "type": "easy", "detail": "30min"}]})
            def open_proposal(self, user_id): return None
            def first_workout_day(self, user_id): return None

        class _Goals:
            def list_training_goals(self, uid): return []

        context = move_context_loader(MoveService(_Repo(), _Goals(), ZoneInfo("UTC")), _Goals())(uuid.uuid4(), _NOON)
        assert "The stored week has passed (last planned day 2026-02-20). Nothing is planned for this week." in context
        for order in ("before anything else", "author this week", "Review what was run"):
            assert order not in context
