"""Behaviour proven against a real Postgres — the faults that fake repositories
hide. Skipped when Docker isn't reachable (see conftest.pg_database)."""
from __future__ import annotations

import pytest

from datetime import date

from trellis.infra_tracking import GarminDailyHealthRecord, PostgresHealthRepository

DAY = date(2026, 3, 10)


class TestPartialGarminSync:
    """A sync where one Garmin endpoint failed returns that day with the failed
    fields missing. Missing must never erase a reading already stored."""

    def test_a_missing_field_keeps_the_stored_reading(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_daily_health(GarminDailyHealthRecord(
            user_id=pg_user, observed_on=DAY, steps=4000,
            sleep_duration_minutes=432, sleep_score=81, hrv_last_night=55.0,
            raw={"steps": 4000, "sleep_score": 81, "sleep_deep_minutes": 70},
        ))
        # Later sync: the sleep and HRV requests failed, steps moved on.
        repo.upsert_daily_health(GarminDailyHealthRecord(
            user_id=pg_user, observed_on=DAY, steps=9000,
            raw={"steps": 9000, "unavailable": ["sleep", "hrv"]},
        ))
        stored = repo.latest_daily_health(pg_user)
        assert stored.steps == 9000
        assert (stored.sleep_duration_minutes, stored.sleep_score, stored.hrv_last_night) == (432, 81, 55.0)
        assert stored.raw["sleep_deep_minutes"] == 70      # the raw sleep detail survives too
        assert stored.raw["unavailable"] == ["sleep", "hrv"]

    def test_a_new_reading_still_replaces_an_old_one(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_daily_health(GarminDailyHealthRecord(user_id=pg_user, observed_on=DAY, sleep_score=60))
        repo.upsert_daily_health(GarminDailyHealthRecord(user_id=pg_user, observed_on=DAY, sleep_score=74))
        assert repo.latest_daily_health(pg_user).sleep_score == 74

    def test_a_complete_later_sync_clears_the_unavailable_mark(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_daily_health(GarminDailyHealthRecord(
            user_id=pg_user, observed_on=DAY, steps=1, raw={"steps": 1, "unavailable": ["sleep"]}))
        repo.upsert_daily_health(GarminDailyHealthRecord(
            user_id=pg_user, observed_on=DAY, steps=2, sleep_score=70, raw={"steps": 2, "sleep_score": 70}))
        assert "unavailable" not in repo.latest_daily_health(pg_user).raw


class TestActivitySplitsSurviveStorage:
    """Garmin sends laps as {"lapDTOs": [...]}. They must come back out of the
    database as they went in — the coach reads laps from the stored detail."""

    RAW = {
        "splits": {"lapDTOs": [{"distance": 1000.0, "duration": 360.0, "averageHR": 141.0},
                               {"distance": 1000.0, "duration": 350.0, "averageHR": 155.0}]},
        "typedSplits": {"splits": [{"type": "INTERVAL_ACTIVE", "duration": 710.0}]},
    }

    def test_lap_object_round_trips(self, pg_database, pg_user):
        from trellis.infra_garmin import GarminActivityDetail
        from trellis.domain_move_service import _lap_rows
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_activity_detail(user_id=pg_user, activity_id="a1", raw_data=self.RAW, sync_run_id=None)
        stored = repo.get_activity_detail(pg_user, "a1")
        assert stored["splits"] == self.RAW["splits"]
        laps = _lap_rows(GarminActivityDetail(activity_id="a1", raw=stored))
        assert [lap["averageHR"] for lap in laps] == [141.0, 155.0]

    def test_a_plain_lap_list_still_round_trips(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        raw = {"splits": [{"distance": 1000.0, "duration": 360.0}]}
        repo.upsert_activity_detail(user_id=pg_user, activity_id="a2", raw_data=raw, sync_run_id=None)
        assert repo.get_activity_detail(pg_user, "a2")["splits"] == raw["splits"]


class TestWordsAwaitingAnActivity:
    SAID = None

    def _repo_and_notes(self, pg_database, pg_user, *words):
        from datetime import date as _date, datetime, timedelta, timezone
        from uuid import uuid4
        from trellis.domain_move_models import PendingNote
        from trellis.domain_move_repo import PostgresMoveRepository
        repo = PostgresMoveRepository(pg_database)
        said = datetime(2026, 3, 10, 10, 2, tzinfo=timezone.utc)
        notes = [repo.hold_note(PendingNote(id=uuid4(), user_id=pg_user, on_date=_date(2026, 3, 10),
                                            words=w, said_at=said + timedelta(minutes=i), sport="run"))
                 for i, w in enumerate(words)]
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO garmin_activities (user_id, activity_id, name, activity_type, start_time_epoch_seconds)"
                        " VALUES (%s, 'g1', 'Morning Run', 'running', %s)", (pg_user, int(said.timestamp()) - 3600))
        return repo, notes, said

    @staticmethod
    def _on_the_run(pg_database, pg_user):
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT user_note FROM garmin_activities WHERE user_id = %s AND activity_id = 'g1'", (pg_user,))
            return cur.fetchone()[0]

    def test_held_until_attached_and_attached_once(self, pg_database, pg_user):
        repo, (note,), said = self._repo_and_notes(pg_database, pg_user, "stopped short")
        assert [(h.id, h.words, h.sport) for h in repo.held_notes(pg_user)] == [(note.id, "stopped short", "run")]
        assert repo.attach_note(note, "g1", said) is True
        assert repo.attach_note(note, "g1", said) is False                     # one attachment wins
        assert repo.held_notes(pg_user) == []
        assert self._on_the_run(pg_database, pg_user) == "stopped short"       # and it was written once

    def test_two_notes_for_one_run_both_land_on_it(self, pg_database, pg_user):
        repo, notes, said = self._repo_and_notes(pg_database, pg_user, "stopped short, legs heavy", "the route was hilly")
        assert [repo.attach_note(n, "g1", said) for n in notes] == [True, True]
        assert self._on_the_run(pg_database, pg_user) == "stopped short, legs heavy — the route was hilly"

    def test_what_was_already_on_the_run_is_kept(self, pg_database, pg_user):
        repo, (note,), said = self._repo_and_notes(pg_database, pg_user, "the route was hilly")
        repo.set_user_note(pg_user, "g1", "new shoes")
        repo.attach_note(note, "g1", said)
        assert self._on_the_run(pg_database, pg_user) == "new shoes — the route was hilly"

    def test_words_are_added_to_the_note_as_it_is_now(self, pg_database, pg_user):
        repo, _, _ = self._repo_and_notes(pg_database, pg_user)
        assert repo.append_words(pg_user, "g1", "stopped short, legs heavy") == "stopped short, legs heavy"
        assert repo.append_words(pg_user, "g1", "Legs Heavy") == "stopped short, legs heavy"      # already said
        assert repo.append_words(pg_user, "g1", "very hot") == "stopped short, legs heavy — very hot"
        assert repo.append_words(pg_user, "no-such-activity", "anything") is None

    def test_naming_the_activity_with_a_shortened_repeat_keeps_the_whole_account(self, pg_database, pg_user):
        """Through the service and the real store: the reviewed reproduction."""
        from datetime import date as _date, timedelta
        from zoneinfo import ZoneInfo
        from trellis.domain_move_service import MoveService
        repo, (note,), said = self._repo_and_notes(pg_database, pg_user, "stopped short, legs heavy")
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pending_workout_notes SET sport = NULL WHERE id = %s", (note.id,))
            cur.execute("INSERT INTO garmin_activities (user_id, activity_id, name, activity_type, start_time_epoch_seconds)"
                        " VALUES (%s, 'gym', 'Gym', 'strength_training', %s)", (pg_user, int(said.timestamp()) - 1800))
        move = MoveService(repo, None, ZoneInfo("UTC"))
        assert move.attach_held_words(pg_user, now=said + timedelta(hours=1)) == []      # two fit: it waits
        updated = move.annotate_workout(pg_user, _date(2026, 3, 10), "legs heavy", sport="run")
        assert updated.user_note == "stopped short, legs heavy"
        assert self._on_the_run(pg_database, pg_user) == "stopped short, legs heavy"
        assert repo.held_notes(pg_user) == []

    def test_an_activity_that_is_not_there_leaves_the_note_waiting(self, pg_database, pg_user):
        repo, (note,), said = self._repo_and_notes(pg_database, pg_user, "stopped short")
        with pytest.raises(LookupError):
            repo.attach_note(note, "no-such-activity", said)
        assert [h.id for h in repo.held_notes(pg_user)] == [note.id]           # the claim was rolled back


class TestConversationReadBackInFull:
    def _said(self, pg_database, pg_user, turns):
        from datetime import timezone
        from trellis.core_history import PostgresConversationHistory
        history = PostgresConversationHistory(pg_database, timezone.utc)
        for role, content in turns:
            history.append(pg_user, role, content)
        return history

    def _window(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        return now - timedelta(hours=1), now + timedelta(hours=1)

    def test_a_fresh_start_opens_the_window_there_and_keeps_the_past_for_recall(self, pg_database, pg_user):
        """/fresh (15 Nov 2026): the next turn reads nothing said before the cut;
        nothing is deleted, so recall (between) still reaches it."""
        history = self._said(pg_database, pg_user, [("user", "a tangled evening"), ("assistant", "yes")])
        history.cut(pg_user)
        history.append(pg_user, "user", "a clean morning")
        since, until = self._window()
        window = history.recent_window(pg_user, since=since, cap=60)
        assert [t.content for t in window] == ["a clean morning"]
        turns, _ = history.between(pg_user, since, until, limit=10)
        assert "a tangled evening" in [t.content for t in turns]

    def test_a_fresh_start_also_cuts_the_summaries_and_what_the_summariser_reads(self, pg_database, pg_user):
        """22 Nov 2026: /fresh cut the chat, and the Focus summary of that chat —
        the coach's old ladder and session list, retold — rode the next turn. A
        summary from before the cut no longer rides; the summariser reads only
        turns after it, so the next summary cannot bring the old chat back."""
        history = self._said(pg_database, pg_user, [("user", "the old ladder"), ("assistant", "16, 18, 20")])
        history.save_domain_summary(pg_user, "move", "they agreed a ladder: 16, 18, 20", turns_covered=2)
        assert history.domain_summary(pg_user, "move") is not None
        history.cut(pg_user)
        assert history.domain_summary(pg_user, "move") is None
        assert history.recent(pg_user, limit=10) == []
        history.append(pg_user, "user", "a clean morning")
        assert [t.content for t in history.recent(pg_user, limit=10)] == ["a clean morning"]
        history.save_domain_summary(pg_user, "move", "a clean morning, nothing agreed", turns_covered=3)
        assert history.domain_summary(pg_user, "move")[0] == "a clean morning, nothing agreed"

    def test_the_words_are_searched_before_anything_is_cut_off(self, pg_database, pg_user):
        """The newest turns were taken first and searched second: an agreement
        just before them was reported as never said."""
        history = self._said(pg_database, pg_user,
                             [("user", "Can we agree on easier running?")] + [("user", f"chatter {i}") for i in range(6)])
        since, until = self._window()
        turns, matched = history.between(pg_user, since, until, limit=3, words=("easier",))
        assert [t.content for t in turns] == ["Can we agree on easier running?"] and matched == 1

    def test_the_rest_of_a_long_stretch_is_reached_with_before(self, pg_database, pg_user):
        history = self._said(pg_database, pg_user, [("user", f"turn {i}") for i in range(7)])
        since, until = self._window()
        latest, matched = history.between(pg_user, since, until, limit=3)
        assert [t.content for t in latest] == ["turn 4", "turn 5", "turn 6"] and matched == 7
        earlier, remaining = history.between(pg_user, since, until, limit=3, before=latest[0].id)
        assert [t.content for t in earlier] == ["turn 1", "turn 2", "turn 3"] and remaining == 4

    def test_one_turn_is_read_whole_by_the_start_of_its_id(self, pg_database, pg_user):
        long = "word " * 500 + "and the agreement was at the very end"
        history = self._said(pg_database, pg_user, [("user", long)])
        since, until = self._window()
        (listed,), _ = history.between(pg_user, since, until, limit=3)
        assert history.turn(pg_user, str(listed.id)[:8]).content.endswith("the agreement was at the very end")
        assert history.turn(pg_user, "zzzzzzzz") is None and history.turn(pg_user, "ab") is None


class TestWhatIsHeldOfADetail:
    """The three states of an activity's detail, as the store holds them —
    detail_is_due reads exactly this."""

    LAPS = {"lapDTOs": [{"distance": 1000.0, "duration": 360.0}]}

    def test_never_fetched_is_nothing_at_all(self, pg_database, pg_user):
        assert PostgresHealthRepository(pg_database).get_activity_detail(pg_user, "d0") is None

    def test_a_whole_detail_with_no_laps_is_whole(self, pg_database, pg_user):
        from datetime import datetime, timedelta, timezone
        from trellis.infra_tracking import detail_is_due
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_activity_detail(user_id=pg_user, activity_id="d1", sync_run_id=None,
                                    raw_data={"activity": {"summaryDTO": {"averageHR": 120}}})
        held = repo.get_activity_detail(pg_user, "d1")
        assert held["unavailable"] == [] and held["splits"] == []
        assert not detail_is_due(held, datetime.now(timezone.utc) + timedelta(days=365))

    def test_a_request_that_failed_outright_is_held_as_an_attempt_and_keeps_what_was_stored(self, pg_database, pg_user):
        from datetime import datetime, timedelta, timezone
        from trellis.infra_tracking import DETAIL_RETRY_AFTER, WHOLE_FETCH_FAILED, detail_is_due
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_activity_detail(user_id=pg_user, activity_id="d2", sync_run_id=None, raw_data={"splits": self.LAPS})
        repo.upsert_activity_detail(user_id=pg_user, activity_id="d2", sync_run_id=None, raw_data=dict(WHOLE_FETCH_FAILED))
        held = repo.get_activity_detail(pg_user, "d2")
        assert held["unavailable"] == ["fetch"] and held["splits"] == self.LAPS
        now = datetime.now(timezone.utc)
        assert abs((held["tried_at"] - now).total_seconds()) < 60
        assert not detail_is_due(held, now) and detail_is_due(held, now + DETAIL_RETRY_AFTER + timedelta(seconds=1))
        repo.upsert_activity_detail(user_id=pg_user, activity_id="d2", sync_run_id=None, raw_data={"splits": self.LAPS})
        assert repo.get_activity_detail(pg_user, "d2")["unavailable"] == []      # a whole fetch clears it


class TestActivityHeartRateIsNotErased:
    """An activity's heart rate has two writers: the activity list, and the
    detail's summary. A sync that arrives with no heart rate is a sync that has
    nothing to say about it — it must not blank what the other stored."""

    @staticmethod
    def _activity(user, **readings):
        from trellis.infra_tracking import GarminActivityRecord
        return GarminActivityRecord(user_id=user, activity_id="h1", name="Morning Run",
                                    activity_type="running", start_time_epoch_seconds=1_770_000_000, **readings)

    @staticmethod
    def _stored(database, user):
        with database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT average_heart_rate, maximum_heart_rate FROM garmin_activities"
                        " WHERE user_id = %s AND activity_id = 'h1'", (user,))
            return cur.fetchone()

    def test_a_later_sync_without_heart_rate_keeps_what_the_detail_stored(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_activity(self._activity(pg_user))
        repo.upsert_activity_detail(user_id=pg_user, activity_id="h1", sync_run_id=None,
                                    raw_data={"activity": {"summaryDTO": {"averageHR": 150, "maxHR": 171}}})
        assert self._stored(pg_database, pg_user) == (150, 171)
        repo.upsert_activity(self._activity(pg_user))                       # the next routine sync
        assert self._stored(pg_database, pg_user) == (150, 171)

    def test_a_real_reading_always_replaces(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_activity(self._activity(pg_user, average_heart_rate=150, maximum_heart_rate=171))
        repo.upsert_activity(self._activity(pg_user, average_heart_rate=152, maximum_heart_rate=174))
        assert self._stored(pg_database, pg_user) == (152, 174)


class TestPartialActivityDetail:
    """The worker names a failed section as '<key>Error' and leaves the section
    out. A failed section must keep what is stored — laps AND the raw payload
    they can be recovered from."""

    FULL = {
        "activity": {"summaryDTO": {"averageHR": 150}},
        "splits": {"lapDTOs": [{"distance": 1000.0, "duration": 360.0}]},
        "typedSplits": {"splits": [{"type": "INTERVAL_ACTIVE", "duration": 360.0}]},
        "splitSummaries": {"splitSummaries": [{"splitType": "RWD_RUN", "duration": 360.0}]},
    }

    def test_a_failed_section_keeps_the_stored_one_and_its_raw_source(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_activity_detail(user_id=pg_user, activity_id="p1", raw_data=self.FULL, sync_run_id=None)
        later = {"activity": {"summaryDTO": {"averageHR": 151}},
                 "typedSplits": self.FULL["typedSplits"],
                 "splitsError": "upstream timeout", "splitSummariesError": "upstream timeout"}
        failed = repo.upsert_activity_detail(user_id=pg_user, activity_id="p1", raw_data=later, sync_run_id=None)
        assert failed == ("splits", "splitSummaries")
        stored = repo.get_activity_detail(pg_user, "p1")
        assert stored["splits"] == self.FULL["splits"]
        assert stored["splitSummaries"] == self.FULL["splitSummaries"]
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT raw_data FROM garmin_activity_details WHERE activity_id = 'p1'")
            (raw,) = cur.fetchone()
        assert raw["splits"] == self.FULL["splits"]                 # the recovery source survives
        assert raw["activity"]["summaryDTO"]["averageHR"] == 151    # what did arrive is updated
        assert raw["unavailable"] == ["splits", "splitSummaries"]

    def test_a_complete_later_fetch_replaces_and_clears_the_mark(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_activity_detail(user_id=pg_user, activity_id="p2",
                                    raw_data={"splitsError": "x", "typedSplits": self.FULL["typedSplits"]},
                                    sync_run_id=None)
        assert repo.upsert_activity_detail(user_id=pg_user, activity_id="p2", raw_data=self.FULL, sync_run_id=None) == ()
        assert repo.get_activity_detail(pg_user, "p2")["splits"] == self.FULL["splits"]
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT raw_data ? 'unavailable' FROM garmin_activity_details WHERE activity_id = 'p2'")
            assert cur.fetchone() == (False,)


class TestKeptReadingsStaySaidToBeOld:
    """A reading kept because its refresh failed must not read as fresh later:
    the last good refresh of each group is recorded, and survives the merge."""

    def test_each_group_remembers_its_last_good_refresh(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        repo.upsert_daily_health(GarminDailyHealthRecord(
            user_id=pg_user, observed_on=DAY, steps=4000, sleep_score=81,
            raw={"steps": 4000, "sleep_score": 81,
                 "refreshed_at": {"stats": "2026-03-10T07:00:00+00:00", "sleep": "2026-03-10T07:00:00+00:00"}}))
        repo.upsert_daily_health(GarminDailyHealthRecord(
            user_id=pg_user, observed_on=DAY, steps=9000,
            raw={"steps": 9000, "unavailable": ["sleep"],
                 "refreshed_at": {"stats": "2026-03-10T19:00:00+00:00"}}))
        raw = repo.latest_daily_health(pg_user).raw
        assert raw["refreshed_at"] == {"stats": "2026-03-10T19:00:00+00:00",
                                       "sleep": "2026-03-10T07:00:00+00:00"}


class TestEveryWorkerFailureIsKept:
    def test_a_failed_section_without_its_own_column_is_still_reported_and_preserved(self, pg_database, pg_user):
        repo = PostgresHealthRepository(pg_database)
        first = {"activity": {"summaryDTO": {"averageHR": 150}}, "details": {"metrics": [1, 2, 3]},
                 "splits": {"lapDTOs": [{"distance": 1000.0, "duration": 360.0}]}}
        repo.upsert_activity_detail(user_id=pg_user, activity_id="e1", raw_data=first, sync_run_id=None)
        later = {"activityError": "timeout", "detailsError": "timeout", "splits": first["splits"]}
        failed = repo.upsert_activity_detail(user_id=pg_user, activity_id="e1", raw_data=later, sync_run_id=None)
        assert set(failed) == {"activity", "details"}
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT raw_data FROM garmin_activity_details WHERE activity_id = 'e1'")
            (raw,) = cur.fetchone()
        assert raw["activity"] == first["activity"] and raw["details"] == first["details"]
        assert set(raw["unavailable"]) == {"activity", "details"}
        assert set(repo.get_activity_detail(pg_user, "e1")["unavailable"]) == {"activity", "details"}


class TestDurableActionRecord:
    def test_an_attempt_is_on_record_before_it_is_closed_and_reads_unknown(self, pg_database, pg_user):
        from trellis.core_actions import PostgresActionLog, Status
        log = PostgresActionLog(pg_database, pg_user)
        handle = log.begin("save_note", {"text": "boiler"})
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT tool, status, finished_at, input->>'text' FROM action_log WHERE user_id = %s", (pg_user,))
            assert cur.fetchall() == [("save_note", "unknown", None, "boiler")]     # the process could die here
        log.finish(handle, Status.FAILED, "Save failed; nothing changed.")
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT status, summary, finished_at IS NOT NULL FROM action_log WHERE user_id = %s", (pg_user,))
            assert cur.fetchall() == [("failed", "Save failed; nothing changed.", True)]

    def test_an_attempt_that_cannot_be_recorded_is_reported_as_such_and_never_raises(self, pg_user):
        """`begin` returns None: the engine then does not start a changing action
        (tests/test_truthful_outcomes.py::TestNoRecordNoAction)."""
        from trellis.core_actions import PostgresActionLog

        class Down:
            def connect(self):
                raise ConnectionError("database is down")

        log = PostgresActionLog(Down(), pg_user)
        assert log.begin("save_note", {"text": "x"}) is None        # must not raise
        assert log.entries == []

class TestWatchPushRecord:
    def test_a_dated_session_is_remembered_and_a_correction_replaces_its_id(self, pg_database, pg_user):
        from datetime import date as _date
        from trellis.domain_move_repo import PostgresMoveRepository
        repo = PostgresMoveRepository(pg_database)
        monday, wednesday = _date(2026, 3, 9), _date(2026, 3, 11)
        assert repo.get_watch_push(pg_user, monday, "Easy Run") is None
        repo.record_watch_push(pg_user, monday, "Easy Run", "w1")
        repo.record_watch_push(pg_user, wednesday, "Easy Run", "w2")       # same name, another day
        repo.record_watch_push(pg_user, wednesday, "Easy Run", "w3")       # a correction
        assert repo.get_watch_push(pg_user, monday, "Easy Run") == "w1"
        assert repo.get_watch_push(pg_user, wednesday, "Easy Run") == "w3"


class TestWorkoutsByDay:
    """The logbook read by date, at the storage boundary: the day is the
    user's, so a run either side of midnight lands on the day it was run."""

    def _record(self, database, user, activity_id, local: str, tz):
        from datetime import datetime
        epoch = int(datetime.fromisoformat(local).replace(tzinfo=tz).timestamp())
        with database.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO garmin_activities (user_id, activity_id, name, activity_type, start_time_epoch_seconds)"
                " VALUES (%s, %s, %s, 'running', %s)", (user, activity_id, activity_id, epoch))

    def test_a_late_night_run_stays_on_its_own_day(self, pg_database, pg_user):
        from datetime import date as _date
        from zoneinfo import ZoneInfo
        from trellis.domain_move_repo import PostgresMoveRepository
        tz = ZoneInfo("Asia/Tokyo")                                  # nine hours ahead: UTC's date differs
        repo = PostgresMoveRepository(pg_database, tz)
        self._record(pg_database, pg_user, "late", "2026-03-10T23:30:00", tz)
        self._record(pg_database, pg_user, "after-midnight", "2026-03-11T00:30:00", tz)
        tenth = repo.workouts_between(pg_user, _date(2026, 3, 10), _date(2026, 3, 10), limit=10)
        eleventh = repo.workouts_between(pg_user, _date(2026, 3, 11), _date(2026, 3, 11), limit=10)
        assert [(w.name, w.ran_on) for w in tenth] == [("late", _date(2026, 3, 10))]
        assert [(w.name, w.ran_on) for w in eleventh] == [("after-midnight", _date(2026, 3, 11))]

    def test_what_the_watch_measured_comes_back_with_the_workout(self, pg_database, pg_user):
        from datetime import date as _date
        from zoneinfo import ZoneInfo
        from trellis.domain_move_repo import PostgresMoveRepository
        tz = ZoneInfo("UTC")
        self._record(pg_database, pg_user, "hilly", "2026-07-01T09:00:00", tz)
        self._record(pg_database, pg_user, "flat", "2026-07-02T09:00:00", tz)
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE garmin_activities SET elevation_gain_meters = 139.4, duration_milliseconds = 3738000,"
                        " distance_meters = 8293, average_heart_rate = 160 WHERE user_id = %s AND activity_id = 'hilly'",
                        (pg_user,))
        flat, hilly = PostgresMoveRepository(pg_database, tz).workouts_between(
            pg_user, _date(2026, 7, 1), _date(2026, 7, 2), limit=10)
        assert (hilly.climb_m, hilly.duration_min, hilly.distance_km, hilly.avg_hr) == (139.4, 62.3, 8.29, 160)
        assert flat.climb_m is None                                  # not recorded is not zero

    def test_where_the_record_begins_is_a_day_on_their_clock(self, pg_database, pg_user):
        from datetime import date as _date
        from zoneinfo import ZoneInfo
        from trellis.domain_move_repo import PostgresMoveRepository
        tz = ZoneInfo("Asia/Tokyo")
        repo = PostgresMoveRepository(pg_database, tz)
        assert repo.first_workout_day(pg_user) is None
        self._record(pg_database, pg_user, "later", "2026-02-01T09:00:00", tz)
        self._record(pg_database, pg_user, "first", "2026-01-11T00:30:00", tz)      # 10 Jan in UTC
        assert repo.first_workout_day(pg_user) == _date(2026, 1, 11)

    def test_a_stretch_includes_both_its_ends_newest_first_and_nobody_elses(self, pg_database, pg_user):
        from datetime import date as _date
        from zoneinfo import ZoneInfo
        from trellis.domain_move_repo import PostgresMoveRepository
        tz = ZoneInfo("UTC")
        repo = PostgresMoveRepository(pg_database, tz)
        other = pg_database.ensure_user(987654321, "UTC")
        for name, local in (("before", "2026-04-30T12:00:00"), ("first", "2026-05-01T00:00:00"),
                            ("middle", "2026-05-15T12:00:00"), ("last", "2026-05-31T23:59:59"),
                            ("after", "2026-06-01T00:00:00")):
            self._record(pg_database, pg_user, name, local, tz)
        self._record(pg_database, other, "theirs", "2026-05-15T12:00:00", tz)
        found = repo.workouts_between(pg_user, _date(2026, 5, 1), _date(2026, 5, 31), limit=10)
        assert [w.name for w in found] == ["last", "middle", "first"]
        assert [w.name for w in repo.workouts_between(
            pg_user, _date(2026, 5, 1), _date(2026, 5, 31), limit=2)] == ["last", "middle"]


class TestReminderDeliveryStates:
    def _reminder(self, database, user):
        from datetime import datetime, timedelta, timezone
        from uuid import uuid4
        from trellis.domain_focus_models import Reminder
        from trellis.domain_focus_repo import PostgresReminderRepository
        repo = PostgresReminderRepository(database)
        now = datetime.now(timezone.utc)
        saved = repo.save(Reminder(id=uuid4(), user_id=user, label="check the oven",
                                   remind_at=now - timedelta(minutes=1), status="scheduled"))
        return repo, saved, now

    def test_only_one_claim_wins_and_a_claimed_reminder_is_no_longer_due(self, pg_database, pg_user):
        from datetime import timedelta
        repo, reminder, now = self._reminder(pg_database, pg_user)
        assert repo.claim(reminder.id, now=now) is True
        assert repo.claim(reminder.id, now=now) is False
        assert repo.list_upcoming(pg_user, before=now + timedelta(hours=1)) == []

    def test_the_message_is_stored_before_sending_and_acceptance_is_recorded(self, pg_database, pg_user):
        repo, reminder, now = self._reminder(pg_database, pg_user)
        repo.claim(reminder.id, now=now)
        repo.ready(reminder.id, "Reminder: check the oven")
        (waiting,) = repo.awaiting_delivery(pg_user)
        assert (waiting.status, waiting.message, waiting.attempts) == ("executed", "Reminder: check the oven", 0)
        assert repo.delivery_failed(reminder.id) == 1
        repo.accepted(reminder.id, now=now)
        assert repo.awaiting_delivery(pg_user) == []
        assert repo.get(reminder.id).status == "accepted"

    def test_a_cancelled_or_already_claimed_reminder_cannot_be_made_ready_again(self, pg_database, pg_user):
        repo, reminder, now = self._reminder(pg_database, pg_user)
        repo.claim(reminder.id, now=now)
        repo.ready(reminder.id, "first")
        repo.ready(reminder.id, "second")                   # a second 'ready' must not replace the stored reply
        assert repo.get(reminder.id).message == "first"


class TestEraseAtTheStorageBoundary:
    def test_a_capture_can_be_read_back_before_it_is_erased(self, pg_database, pg_user):
        from datetime import datetime, timezone
        from uuid import uuid4
        from trellis.domain_focus_models import Capture, CaptureType
        from trellis.domain_focus_repo import PostgresCaptureRepository
        repo = PostgresCaptureRepository(pg_database)
        saved = repo.save(Capture(id=uuid4(), user_id=pg_user, raw="a private thought", capture_type=CaptureType.IDEA,
                                  synthesis=None, summary="Private", effort_id=None,
                                  created_at=datetime.now(timezone.utc)))
        assert repo.get(pg_user, saved.id).raw == "a private thought"
        assert repo.get(uuid4(), saved.id) is None                  # never another person's
        assert repo.delete(pg_user, saved.id) and repo.get(pg_user, saved.id) is None

    def test_the_action_log_keeps_thirty_days(self, pg_database, pg_user):
        from trellis.core_actions import PostgresActionLog
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO action_log (id, user_id, tool, input, started_at) VALUES"
                        " (gen_random_uuid(), %s, 'old', '{}'::jsonb, NOW() - INTERVAL '45 days'),"
                        " (gen_random_uuid(), %s, 'recent', '{}'::jsonb, NOW() - INTERVAL '5 days')", (pg_user, pg_user))
        PostgresActionLog(pg_database, pg_user).begin("new", {})
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT tool FROM action_log WHERE user_id = %s ORDER BY started_at", (pg_user,))
            assert [r[0] for r in cur.fetchall()] == ["recent", "new"]


class TestRollbackReconcilesInFlightReminders:
    """Rolling the code back must not strand a reminder the new code had picked
    up — and must never cause a check-in's actions to run again."""

    def test_in_flight_reminders_become_deliverable_by_stage_one_without_any_rerun(self, pg_database, pg_user):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        from uuid import uuid4
        from trellis.domain_focus_models import Reminder
        from trellis.domain_focus_repo import PostgresReminderRepository
        repo = PostgresReminderRepository(pg_database)
        now = datetime.now(timezone.utc)

        def add(label, kind, *, recurrence=None):
            return repo.save(Reminder(id=uuid4(), user_id=pg_user, label=label, kind=kind, recurrence=recurrence,
                                      remind_at=now - timedelta(minutes=1), status="scheduled"))

        plain, ran, interrupted = add("check the oven", "remind"), add("weekly review", "check_in", recurrence="weekly"), \
            add("ask about the run", "check_in")
        untouched = add("tomorrow's thing", "remind")
        for r in (plain, ran, interrupted):
            repo.claim(r.id, now=now)
        repo.ready(ran.id, "Here's how the week went — three runs, all easy.")

        sql = (Path(__file__).parent.parent / "scripts" / "rollback_stages_2_3.sql").read_text()
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute(sql)

        after = {r.id: r for r in (repo.get(x.id) for x in (plain, ran, interrupted, untouched))}
        assert all(r.status == "scheduled" for r in after.values())          # stage 1 will see every one
        assert all(r.kind == "remind" for r in after.values())               # none will wake the model
        assert after[plain.id].label == "check the oven"
        assert after[ran.id].label == "Here's how the week went — three runs, all easy."   # its stored reply, verbatim
        assert after[ran.id].recurrence is None                              # the next weekly one already exists
        assert "interrupted" in after[interrupted.id].label and "not been run again" in after[interrupted.id].label
        assert after[untouched.id].label == "tomorrow's thing"


class TestLastRoutedHouses:
    def test_the_persons_latest_message_gives_its_houses(self, pg_database, pg_user):
        from trellis.core_history import PostgresConversationHistory
        history = PostgresConversationHistory(pg_database)
        assert history.last_routed(pg_user) is None
        history.append(pg_user, "user", "shall we move the run?", metadata={"domains": ["move"]})
        history.append(pg_user, "assistant", "I'd move it to Thursday — good?")
        houses, when = history.last_routed(pg_user)
        assert houses == ["move"] and when is not None          # the assistant's turn is skipped


class TestIndexReconciliationAgainstPostgres:
    class _Embedder:
        def embed(self, texts):
            return [[0.0] * 384 for _ in texts]

    def test_rows_with_words_but_no_vector_are_found_and_repaired(self, pg_database, pg_user):
        """Migration 010 cleared every vector; the old repair looked only for
        MISSING rows and reported a searchless index as up to date."""
        from uuid import uuid4
        from trellis.infra_memory import MemoryIndex
        index = MemoryIndex(pg_database, self._Embedder())
        kept, stale, orphan = uuid4(), uuid4(), uuid4()
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM memory_index WHERE user_id = %s", (pg_user,))
            for eid, content in ((kept, "alpha"), (stale, "old words"), (orphan, "its record is gone")):
                cur.execute("INSERT INTO memory_index (user_id, entity_kind, entity_id, content, embedding)"
                            " VALUES (%s, 'capture', %s, %s, NULL)", (pg_user, eid, content))
        mine = {k: v for k, v in index.held().items() if k[1] in (kept, stale, orphan)}
        assert all(has_vector is False for _, has_vector in mine.values())

        report = index.reconcile({("capture", kept): (pg_user, "alpha"), ("capture", stale): (pg_user, "new words")})
        assert (report["unembedded"], report["stale"], report["failed"]) == (1, 1, 0)
        after = index.held()
        assert after[("capture", kept)] == ("alpha", True) and after[("capture", stale)] == ("new words", True)
        assert ("capture", orphan) not in after
