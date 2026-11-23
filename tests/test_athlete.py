"""The coach's understanding of the athlete, and what the software guarantees
about it (migration 035):

  - how each entry is known is on the row, and the model cannot make it up:
    'read' must name a record Trellis holds; 'said' is dated by Python;
    'hypothesis' stays one — a plan being stored changes nothing here
  - nothing is edited in place: a correction supersedes, with why; what no
    longer applies is retired, with why; the chain is readable
  - a question the coach holds survives the conversation window, and its
    answer becomes a 'said' entry in the same act
  - a week never reaches them without its reasoning, on the card they press
    under; what was stored carries it
  - the week is the only thing they press: there is no block, ladder or
    destination to agree (22 Nov 2026)
  - the baseline text written before this is kept, marked unknown

What is NOT guaranteed (evaluated, not enforced): that the model records what
it should, labels a hypothesis as one, asks the right question, or writes a
reasoning that agrees with its sessions. Those are the real-model scenarios in
tests/test_coaching_conversations.py.

Everything here runs on a real Postgres (testcontainers) — the storage
boundary is what these prove.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg2
import pytest

from trellis.core_actions import Status
from trellis.domain_move_repo import PostgresMoveRepository
from trellis.domain_move_service import BadSource, MalformedProposal, MoveService, NoSuchEntry
from trellis.domain_move_tool import handle_move_get, handle_move_update, move_context_loader, render_proposal
from trellis.infra_tracking import GarminActivityRecord, GarminDailyHealthRecord, PostgresHealthRepository

TZ = ZoneInfo("Europe/Madrid")
T1 = datetime(2026, 3, 8, 21, 30, tzinfo=timezone.utc)      # a Sunday night
T2 = T1 + timedelta(minutes=5)
T3 = T1 + timedelta(days=3)

WEEK = {"arc": "holding volume", "week": [
    {"date": "2026-03-09", "type": "easy", "detail": "30min"},
    {"date": "2026-03-12", "type": "long", "detail": "70min"},
]}
WHY = "Two easy weeks behind them and the legs held: the long run stays, the midweek stays easy."
class _Goals:
    def list_training_goals(self, user_id): return []


@pytest.fixture
def move(pg_database):
    return MoveService(PostgresMoveRepository(pg_database, TZ), _Goals(), TZ)


@pytest.fixture
def activity(pg_database, pg_user):
    """A synced run on record — a 'read' entry can name it."""
    started = datetime(2026, 3, 7, 8, 0, tzinfo=timezone.utc)
    record = GarminActivityRecord(
        user_id=pg_user, activity_id="act-7", name="Long run", activity_type="running",
        start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=70 * 60_000.0,
        average_heart_rate=149, distance_meters=10_200)
    PostgresHealthRepository(pg_database).upsert_activity(record)
    PostgresHealthRepository(pg_database).upsert_daily_health(GarminDailyHealthRecord(
        user_id=pg_user, observed_on=date(2026, 3, 8), resting_heart_rate=55, sleep_duration_minutes=385,
        sleep_score=58, hrv_last_night=39.0))
    return record


def _context(move, user, at=T2) -> str:
    return move_context_loader(move, _Goals())(user, at)


class TestHowAnEntryIsKnownIsNotTheModelsToSay:
    def test_a_read_entry_must_name_a_record_that_is_held(self, move, pg_user, activity):
        with pytest.raises(BadSource):
            move.note_athlete(pg_user, basis="read", topic="long run", text="held 70 minutes at 149",
                              now=T1)                                               # no source
        with pytest.raises(BadSource):
            move.note_athlete(pg_user, basis="read", topic="long run", text="held 70 minutes at 149",
                              now=T1, source="activity:not-a-record")
        with pytest.raises(BadSource):
            move.note_athlete(pg_user, basis="read", topic="sleep", text="poor night before", now=T1,
                              source="health:2026-03-01")                           # no row that day
        kept = move.note_athlete(pg_user, basis="read", topic="long run", text="held 70 minutes at 149",
                                 now=T1, source="activity:act-7")
        sleep = move.note_athlete(pg_user, basis="read", topic="sleep", text="poor night before", now=T1,
                                  source="health:2026-03-08")
        assert (kept.basis, kept.source) == ("read", "activity:act-7")
        assert sleep.source == "health:2026-03-08"

    def test_through_the_tool_a_read_without_a_record_is_refused_and_named_a_hypothesis(self, move, pg_user):
        result = handle_move_update(pg_user, {"what": "athlete", "basis": "read", "topic": "fatigue",
                                              "text": "tired from the heat"}, T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable
        assert "hypothesis" in result
        assert move.athlete(pg_user) == []

    def test_said_is_dated_by_python_on_their_clock(self, move, pg_user):
        late = datetime(2026, 3, 8, 23, 30, tzinfo=timezone.utc)                  # 00:30 Monday in Madrid
        entry = move.note_athlete(pg_user, basis="said", topic="injury history", text="left achilles, 2024", now=late)
        assert entry.noted_on == date(2026, 3, 9)
        assert entry.source is None

    def test_only_the_three_bases_can_be_claimed(self, move, pg_user):
        with pytest.raises(ValueError):
            move.note_athlete(pg_user, basis="unknown", topic="x", text="y", now=T1)
        with pytest.raises(ValueError):
            move.note_athlete(pg_user, basis="recorded", topic="x", text="y", now=T1)

class TestAHypothesisStaysOne:
    def test_storing_a_week_changes_nothing_in_the_athlete_record(self, move, pg_user):
        guess = move.note_athlete(pg_user, basis="hypothesis", topic="fatigue",
                                  text="the shortened long runs are heat, not load", now=T1)
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        assert move.get_plan(pg_user).plan["week"]
        after = move.entry(pg_user, guess.id)
        assert (after.basis, after.status) == ("hypothesis", "live")
        assert [e.id for e in move.athlete(pg_user)] == [guess.id]

    def test_the_tool_result_says_it_is_a_hypothesis(self, move, pg_user):
        result = handle_move_update(pg_user, {"what": "athlete", "basis": "hypothesis", "topic": "fatigue",
                                              "text": "heat, not load"}, T1, move_service=move)
        assert result.status is Status.SUCCEEDED
        assert "hypothesis" in result and "Say it as one" in result


class TestNothingIsEditedInPlace:
    def test_a_correction_supersedes_with_why_and_the_chain_is_readable(self, move, pg_user):
        first = move.note_athlete(pg_user, basis="hypothesis", topic="fatigue",
                                  text="the low readings are training load", now=T1)
        second = move.note_athlete(pg_user, basis="said", topic="fatigue",
                                   text="a neighbour's party kept them up, not training", now=T2,
                                   replaces=first.id, because="they said what the night was")
        old, new = move.entry(pg_user, first.id), move.entry(pg_user, second.id)
        assert (old.status, old.because) == ("superseded", "they said what the night was")
        assert (new.status, new.supersedes) == ("live", first.id)
        assert [e.id for e in move.athlete(pg_user)] == [second.id]
        page = handle_move_get(pg_user, {"what": "athlete"}, T2, move_service=move)
        assert "[said 8 Mar] fatigue: a neighbour's party" in page
        assert "replaced [hypothesis 8 Mar] fatigue: the low readings are training load — because they said" in page

    def test_a_correction_of_something_already_corrected_is_refused(self, move, pg_user):
        first = move.note_athlete(pg_user, basis="hypothesis", topic="fatigue", text="load", now=T1)
        move.note_athlete(pg_user, basis="said", topic="fatigue", text="a party", now=T2, replaces=first.id)
        with pytest.raises(NoSuchEntry):
            move.note_athlete(pg_user, basis="said", topic="fatigue", text="illness", now=T3, replaces=first.id)
        assert len(move.athlete(pg_user)) == 1
        result = handle_move_update(pg_user, {"what": "athlete", "basis": "said", "topic": "fatigue",
                                              "text": "illness", "replaces": str(first.id)}, T3, move_service=move)
        assert result.status is Status.FAILED and result.correctable

    def test_retired_with_why_and_gone_from_the_live_view(self, move, pg_user):
        entry = move.note_athlete(pg_user, basis="said", topic="constraint", text="no running before 7am", now=T1)
        result = handle_move_update(pg_user, {"what": "athlete", "retire": str(entry.id),
                                              "because": "their hours changed"}, T3, move_service=move)
        assert result.status is Status.SUCCEEDED
        gone = move.entry(pg_user, entry.id)
        assert (gone.status, gone.because) == ("retired", "their hours changed")
        assert move.athlete(pg_user) == []
        assert "Retired:" in handle_move_get(pg_user, {"what": "athlete"}, T3, move_service=move)
        assert "no running before 7am" not in _context(move, pg_user, T3)
        again = handle_move_update(pg_user, {"what": "athlete", "retire": str(entry.id)}, T3, move_service=move)
        assert again.status is Status.FAILED

    def test_a_wrong_id_is_refused_and_nothing_is_kept(self, move, pg_user):
        result = handle_move_update(pg_user, {"what": "athlete", "basis": "said", "topic": "x", "text": "y",
                                              "replaces": "not-an-id"}, T1, move_service=move)
        assert result.status is Status.FAILED
        assert move.athlete(pg_user) == []


class TestTheRecordRidesTheCoachsContext:
    def test_live_entries_and_how_they_are_known_are_in_context(self, move, pg_user, activity):
        move.note_athlete(pg_user, basis="said", topic="injury history", text="left achilles, 2024", now=T1)
        move.note_athlete(pg_user, basis="read", topic="long run", text="held 70 minutes", now=T1,
                          source="activity:act-7")
        move.note_athlete(pg_user, basis="hypothesis", topic="heat", text="summer pace drop is heat", now=T1)
        context = _context(move, pg_user)
        assert "[said 8 Mar] injury history: left achilles, 2024" in context
        assert "[read 8 Mar] long run: held 70 minutes (from activity:act-7)" in context
        assert "[hypothesis 8 Mar] heat: summer pace drop is heat" in context
        assert "hypothesis: yours, unconfirmed" in context
        assert "Baseline:" not in context

    def test_nothing_held_says_so(self, move, pg_user):
        assert "Nothing held yet" in _context(move, pg_user)

    def test_context_is_a_cut_and_says_where_the_rest_is(self, move, pg_user):
        for i in range(23):
            move.note_athlete(pg_user, basis="said", topic="fact", text=f"thing {i}", now=T1 + timedelta(minutes=i))
        context = _context(move, pg_user)
        assert "+3 more — move_get athlete" in context
        whole = handle_move_get(pg_user, {"what": "athlete"}, T2, move_service=move)
        assert all(f"thing {i}" in whole for i in range(23))


class TestAWeekCarriesItsReasoning:
    def test_a_week_without_reasoning_is_not_held(self, move, pg_user):
        with pytest.raises(MalformedProposal):
            move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1)
        result = handle_move_update(pg_user, {"what": "plan", "plan": WEEK}, T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable and "reasoning" in result
        assert move.open_proposals(pg_user) == []

    def test_the_card_is_the_plan_first_then_the_why(self, move, pg_user):
        """18 Oct 2026: a 90-word why over the sessions was unreadable. The plan
        they press under leads, one bullet a session; the why follows."""
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        card = render_proposal(held).splitlines()
        assert card[0] == "Proposed — not stored yet"
        assert card[1].startswith("• Mon 9 Mar — easy: 30min")
        assert card[card.index("") + 1] == f"Why: {WHY}"

    def test_what_was_stored_carries_the_reasoning_they_pressed_under(self, move, pg_user):
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        assert move.get_plan(pg_user).plan["reasoning"] == WHY
        # Theirs, on the card and in the vault — not the coach's to reread: its own
        # notes were what it copied (22 Nov 2026).
        assert "Why the stored week" not in handle_move_get(pg_user, {"what": "plan"}, T2, move_service=move)
        assert WHY not in _context(move, pg_user, T2)

    def test_nothing_checks_the_reasoning_against_the_sessions(self, move, pg_user):
        """Stated so no one relies on it: a reasoning that says one thing and a
        session that says another are both held. Caught in evaluation, not here."""
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1,
                                    reasoning="The long run comes down to thirty minutes.")
        assert held.plan["week"][1]["detail"] == "70min"


MIGRATIONS = sorted((__import__("pathlib").Path(__file__).parent.parent / "src" / "trellis" / "migrations").glob("*.sql"))


class TestTheBaselineIsKeptAsUnknown:
    @pytest.fixture
    def before_athlete(self, pg_database):
        name = f"upgrade_{uuid4().hex[:10]}"
        admin = psycopg2.connect(pg_database.database_url)
        admin.autocommit = True
        admin.cursor().execute(f'CREATE DATABASE "{name}"')
        admin.close()
        from trellis.infra_postgres import PostgresDatabase
        database = PostgresDatabase(pg_database.database_url.rsplit("/", 1)[0] + f"/{name}")
        with database.connect() as conn, conn.cursor() as cur:
            for migration in (m for m in MIGRATIONS if m.name < "035"):
                cur.execute(migration.read_text(encoding="utf-8"))
        return database

    def test_a_baseline_written_before_becomes_an_entry_whose_provenance_is_unknown(self, before_athlete):
        uid = before_athlete.ensure_user(int(uuid4().int % 10**9), "UTC")
        other = before_athlete.ensure_user(int(uuid4().int % 10**9), "UTC")
        with before_athlete.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO training_plan (user_id, baseline, plan, updated_at) VALUES (%s, %s, '{}', %s)",
                        (uid, "Z2 around 7:00/km; longest recent run 12km", datetime(2026, 2, 1, tzinfo=timezone.utc)))
            cur.execute("INSERT INTO training_plan (user_id, baseline, plan) VALUES (%s, '   ', '{}')", (other,))
            for migration in (m for m in MIGRATIONS if m.name >= "035"):
                cur.execute(migration.read_text(encoding="utf-8"))
        repo = PostgresMoveRepository(before_athlete, TZ)
        (kept,) = repo.entries(uid, live_only=True)
        assert (kept.basis, kept.topic, kept.text) == ("unknown", "baseline", "Z2 around 7:00/km; longest recent run 12km")
        assert kept.noted_on == date(2026, 2, 1)
        assert repo.entries(other, live_only=True) == []
        assert repo.get(uid).baseline == "Z2 around 7:00/km; longest recent run 12km"   # the column is not wiped


class TestAnEntryWithoutATopic:
    def test_is_labelled_by_its_own_first_words(self, move, pg_user):
        result = handle_move_update(pg_user, {"what": "athlete", "basis": "said",
                                              "text": "Dropped to two runs a week for five weeks, work, not injury"},
                                    T1, move_service=move)
        assert result.status is Status.SUCCEEDED
        (entry,) = move.athlete(pg_user)
        assert entry.topic == "Dropped to two runs a week"
        nothing = handle_move_update(pg_user, {"what": "athlete", "basis": "said", "topic": "x"}, T1, move_service=move)
        assert nothing.status is Status.FAILED and nothing.correctable


class TestReviewFindings13Oct:
    """Each of these is a defect an independent review found in the first cut."""

    def test_a_reasoning_inside_the_plan_is_not_the_reasoning(self, move, pg_user):
        (week,) = move.propose_plan(pg_user, plan={**WEEK, "reasoning": "smuggled"}, replace_week=False, now=T1,
                                    reasoning=WHY)
        assert week.reasoning == WHY and "reasoning" not in week.plan
        move.approve_proposal(pg_user, week.id, goal_id=None, now=T2)
        assert move.get_plan(pg_user).plan["reasoning"] == WHY

    def test_the_whole_record_shows_what_a_retired_entry_had_replaced(self, move, pg_user):
        first = move.note_athlete(pg_user, basis="hypothesis", topic="fatigue", text="training load", now=T1)
        second = move.note_athlete(pg_user, basis="said", topic="fatigue", text="a party, not load", now=T2,
                                   replaces=first.id, because="they said")
        move.retire_entry(pg_user, second.id, because="no longer relevant", now=T3)
        page = handle_move_get(pg_user, {"what": "athlete"}, T3, move_service=move)
        assert "Retired:" in page
        assert "[said 8 Mar] fatigue: a party, not load — because no longer relevant" in page
        assert "replaced [hypothesis 8 Mar] fatigue: training load — because they said" in page
        assert page.count("training load") == 1


class _DatedGoals:
    def __init__(self, on: date, title: str = "Finish the half marathon", *more: tuple[str, date],
                 past: tuple[str, date, str] | None = None) -> None:
        self._goals = [(title, on), *more]
        self._past = past

    def list_past_races(self, user_id, *, before: date):
        from types import SimpleNamespace
        if self._past is None or self._past[1] >= before:
            return []
        return [SimpleNamespace(title=self._past[0], target_date=self._past[1], notes=self._past[2], label="race")]

    def list_training_goals(self, user_id):
        from types import SimpleNamespace
        return [SimpleNamespace(id=uuid4(), title=title, target_date=on, label="race",
                                summary=(lambda t=title, o=on: f"race: {t} — target {o.isoformat()}"))
                for title, on in self._goals]


# =====================================================================================
# The complete experience's remaining guarantees (13 Oct, second pass)
# =====================================================================================

class TestEvidenceBehindAnEntry:
    def test_a_read_entry_keeps_what_the_record_said(self, move, pg_user, activity):
        entry = move.note_athlete(pg_user, basis="read", topic="long run", text="held 70 minutes at 149",
                                  now=T1, source="activity:act-7")
        assert entry.evidence == "activity:act-7 = 2026-03-07 Long run: 10.2km, 70min, avg HR 149"
        page = handle_move_get(pg_user, {"what": "athlete"}, T2, move_service=move)
        assert "evidence: activity:act-7 = 2026-03-07 Long run: 10.2km, 70min, avg HR 149" in page

    def test_a_hypothesis_may_name_its_evidence_and_several_records(self, move, pg_user, activity):
        said = move.note_athlete(pg_user, basis="said", topic="sleep", text="slept badly before it", now=T1)
        guess = move.note_athlete(pg_user, basis="hypothesis", topic="long run", text="the slow finish was the night, not fitness",
                                  now=T2, source=f"activity:act-7, health:2026-03-08, entry:{said.id}")
        assert "activity:act-7 = 2026-03-07 Long run" in guess.evidence
        assert "health:2026-03-08 = 2026-03-08 health: sleep score 58, sleep min 385, HRV 39, RHR 55" in guess.evidence
        assert f"entry:{said.id} = [said 2026-03-08] sleep: slept badly before it" in guess.evidence

    def test_a_record_that_is_not_held_is_refused_even_beside_ones_that_are(self, move, pg_user, activity):
        with pytest.raises(BadSource):
            move.note_athlete(pg_user, basis="hypothesis", topic="x", text="y", now=T1,
                              source="activity:act-7, activity:never-synced")
        assert move.athlete(pg_user) == []

    def test_a_said_entry_carries_no_evidence_but_its_own_words(self, move, pg_user, activity):
        entry = move.note_athlete(pg_user, basis="said", topic="x", text="y", now=T1, source="activity:act-7")
        assert (entry.source, entry.evidence) == (None, None)


def _plant_run(pg_database, user, on: date, name: str, km: float, minutes: float, hr: int = 148) -> None:
    started = datetime(on.year, on.month, on.day, 8, 0, tzinfo=timezone.utc)
    PostgresHealthRepository(pg_database).upsert_activity(GarminActivityRecord(
        user_id=user, activity_id=f"g-{on.isoformat()}-{name[:4]}", name=name, activity_type="running",
        start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=minutes * 60_000.0,
        average_heart_rate=hr, distance_meters=km * 1000))


class TestTheGap:
    """22 Nov 2026: the coach copied its own notes — last week's prescription, a
    stale assessment, a block of sessions it had agreed — and had never been
    shown its last build. The gap is Python's: weeks to the race, where they
    are now per kind of run, and the build to their last race at the same point
    and at its peak. Where they need to be is the coach's to say; the week is
    the only thing they press."""

    def test_the_gap_says_where_they_are_and_that_nothing_is_agreed(self, pg_database, pg_user):
        goals = _DatedGoals(date(2026, 5, 31))
        move = MoveService(PostgresMoveRepository(pg_database, TZ), goals, TZ)
        for weeks_back, km in ((0, 12.0), (1, 11.0), (2, 10.0), (3, 9.0)):           # a long run named as one, each Sunday — today's too
            _plant_run(pg_database, pg_user, T1.date() - timedelta(weeks=weeks_back), "Long run", km, km * 7)
            _plant_run(pg_database, pg_user, T1.date() - timedelta(weeks=weeks_back, days=3), "Run", 5.0, 33)
        context = move_context_loader(move, goals)(pg_user, T1)
        assert "Where they are, and what the record holds of where they have been (Python's count, from the watch):" in context
        assert "Weeks to Finish the half marathon (31 May 2026): 12.\n" in context
        assert ("Now (the last 4 whole weeks, 9 Feb – 8 Mar): 14–17km a week · easy runs: none · hard sessions: none · "
                "long runs ×4: 9–12km, 63–84 min · 4 runs of no named kind, in the week total only") in context
        assert "Destination" not in context and "AGREED" not in context          # nothing is asked of the coach but the week
        assert "Where they need to be by the race, and the step this week, are yours to say." in context
        assert "Last race:" not in context                                   # no race already run on record

    def test_a_race_already_run_is_the_reference_beside_now(self, pg_database, pg_user):
        goals = _DatedGoals(date(2026, 5, 31), past=("Spring half", date(2025, 6, 1), "Finished in 2:20."))
        move = MoveService(PostgresMoveRepository(pg_database, TZ), goals, TZ)
        for weeks_back, km in ((5, 18.0), (6, 16.0), (12, 10.0), (13, 9.0)):        # the build to it: a peak 5 weeks out
            _plant_run(pg_database, pg_user, date(2025, 6, 1) - timedelta(weeks=weeks_back), "Long run", km, km * 7)
            _plant_run(pg_database, pg_user, date(2025, 6, 1) - timedelta(weeks=weeks_back, days=3), "Intervals", 7.0, 45)
        _plant_run(pg_database, pg_user, date(2025, 2, 1), "Easy run", 5.0, 35)
        context = move_context_loader(move, goals)(pg_user, T1)
        assert "Last race: Spring half, 1 Jun 2025 — Finished in 2:20." in context
        assert "At this point (12 weeks out; 10 Feb – 9 Mar): " in context
        assert ("Peak week (w/c 21 Apr 2025, 5 weeks out): 25km a week · easy runs: none · hard sessions ×1: 7km, 45 min · "
                "long runs ×1: 18km, 126 min") in context

    def test_a_block_sent_with_or_without_a_week_is_refused_by_name(self, move, pg_user):
        """There is nothing to agree but the week. A direction, destination or
        ladder of any shape is refused; a week sent beside one is refused too,
        so nothing of it is held by accident."""
        for block in ({"what": "easier running"}, {"runs": "4 a week", "quality": "hills"},
                      {"destination": {"week_km": 30, "easy_km": 7, "hard_km": 7, "long_km": 14}, "taper_weeks": 2}):
            with pytest.raises(MalformedProposal, match="there is no block to agree"):
                move.propose_plan(pg_user, plan={"direction": block}, replace_week=False, now=T1)
            with pytest.raises(MalformedProposal, match="there is no block to agree"):
                move.propose_plan(pg_user, plan={**WEEK, "direction": block}, replace_week=False, now=T1, reasoning=WHY)
        assert move.open_proposals(pg_user) == []
        result = handle_move_update(pg_user, {"what": "plan", "plan": {"direction": {"what": "x"}}}, T1, move_service=move)
        assert result.status is Status.FAILED and "there is no block to agree" in result

    def test_a_block_held_by_an_older_trellis_only_retires_on_a_press(self, move, pg_user, pg_database):
        from psycopg2.extras import Json
        from trellis.domain_move_service import ProposalNotOpen
        ref = uuid4()
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO plan_proposals (id, user_id, plan, replace_week, status, created_at, kind)"
                        " VALUES (%s, %s, %s, FALSE, 'open', NOW(), 'direction')",
                        (ref, pg_user, Json({"direction": {"what": "easier running"}})))
        assert "blocks are no longer agreed" in render_proposal(move.open_proposal(pg_user))
        with pytest.raises(ProposalNotOpen, match="blocks are no longer agreed"):
            move.approve_proposal(pg_user, ref, goal_id=None, now=T2)
        assert move.open_proposals(pg_user) == [] and move.get_plan(pg_user) is None

    def test_a_run_is_told_by_the_watch_name_first_then_the_kind_set_for_the_day(self):
        from trellis.domain_move_models import RunLog
        from trellis.domain_move_service import run_kind
        run = lambda name: RunLog(id=uuid4(), user_id=uuid4(), ran_on=date(2026, 3, 1), note="", name=name, activity_type="running")
        assert run_kind(run("Barcelona - Long run"), "easy") == "long"       # they ran the long run on the day set easy
        assert run_kind(run("W14 Wed Intervals - Broken Miles"), None) == "hard"
        assert run_kind(run("Tempo 2km Repeats"), None) == "hard"
        assert run_kind(run("Easy run 40min"), None) == "easy"
        assert run_kind(run("Morning Run"), "fartlek") == "hard"
        assert run_kind(run("Morning Run"), "recovery") == "easy"
        assert run_kind(run("Morning Run"), None) is None                     # never guessed from size
        noted = lambda words: RunLog(id=uuid4(), user_id=uuid4(), ran_on=date(2026, 3, 1), note="", name="Morning Run",
                                     activity_type="running", user_note=words)
        assert run_kind(noted("long, boring, slow"), None) == "long"           # their words count
        assert run_kind(noted("running group's birthday run, not easy"), None) is None
        assert run_kind(noted("easy run with 4 strides at the end"), "long") == "easy"   # their words before the day's kind
        assert run_kind(noted("hills explain the HR, first gel"), "long") == "long"      # "hills" in a note is the route, not the session


class TestWhatWasDoneIsSaidByTheRecord:
    """A reply's claim of a save is not what the person relies on: a ✓ line from
    the record follows the reply. Where there is no line, nothing was kept."""

    def _turn(self, move, user, steps):
        from harness import ScriptedModel
        from trellis.core_model import SystemPrompt
        from trellis.core_oracle import Oracle
        from trellis.domain_move_tool import MOVE_UPDATE_TOOL
        handlers = {"move_update": lambda inp: handle_move_update(user, inp, T1, move_service=move)}
        return Oracle(ScriptedModel(steps)).run(SystemPrompt(stable="", volatile=""),
                                                [{"role": "user", "content": "My calf tightened on Sunday."}],
                                                [MOVE_UPDATE_TOOL], handlers).text

    def test_a_refused_write_is_not_confirmed(self, move, pg_user):
        from harness import Step
        text = self._turn(move, pg_user, [
            Step(tools=(("move_update", {"what": "athlete", "basis": "read", "topic": "x", "text": "y"}),)),
            Step(text="Saved.")])
        assert "✓" not in text and "⚠️ Not done" in text


# =====================================================================================
# From reading the transcripts as coaching (14 Oct): what fell short, and the fixes
# =====================================================================================

class TestEachWeekBuildsOnTheLast:
    """22 Nov 2026, late: with nothing of its own left to copy, the coach eased
    three weeks in a row on its own judgement. Python now sets every proposed
    week against last week's record. It passes when it builds, is at the cap or
    is the taper; a hold, an ease or a deload asks — a reason on the card, and
    their press is the yes. The numbers are the user's."""

    # T1 is Sunday 8 Mar 2026 night: last week is 2–8 Mar, the week just run.
    LAST = date(2026, 3, 2)

    def _last_week(self, pg_database, pg_user, *, km=(5.0, 5.0, 7.0, 16.0)):
        easy1, easy2, hard, long = km
        _plant_run(pg_database, pg_user, self.LAST, "Easy run", easy1, easy1 * 7.5)
        _plant_run(pg_database, pg_user, self.LAST + timedelta(days=2), "Intervals", hard, hard * 6.5)
        _plant_run(pg_database, pg_user, self.LAST + timedelta(days=4), "Easy run", easy2, easy2 * 7.5)
        _plant_run(pg_database, pg_user, self.LAST + timedelta(days=6), "Long run", long, long * 7.6)

    @staticmethod
    def _week(*, easy=("6km", "6km"), long="18km", reps=(5, "3min")):
        n, each = reps
        return {"week": [
            {"date": "2026-03-10", "type": "easy", "steps": [{"kind": "run", "distance": easy[0]}], "detail": "easy"},
            {"date": "2026-03-11", "type": "intervals", "steps": [
                {"kind": "warmup", "duration": "10min"},
                {"kind": "repeat", "times": n, "steps": [{"kind": "interval", "duration": each, "pace": "6:00-6:15"},
                                                       {"kind": "recovery", "duration": "2min"}]},
                {"kind": "cooldown", "duration": "10min"}], "detail": "reps"},
            {"date": "2026-03-13", "type": "easy", "steps": [{"kind": "run", "distance": easy[1]}], "detail": "easy"},
            {"date": "2026-03-15", "type": "long", "steps": [{"kind": "run", "distance": long}], "detail": "long"},
        ]}

    def test_a_week_that_builds_passes_and_the_card_says_how(self, move, pg_user, pg_database):
        self._last_week(pg_database, pg_user)
        (held,) = move.propose_plan(pg_user, plan=self._week(), replace_week=False, now=T1, reasoning=WHY)
        line = held.plan["build"]
        # the easy and long runs name km, the reps name minutes: the week is added up in km, the timed steps
        # at last week's pace for their kind, and marked as the estimate it is
        assert line == ("Against last week (2 Mar – 8 Mar, done): week 33 → ≈37.1km (+12%) · long 16 → 18km · "
                        "hard session 45.5 → 45 min — builds on last week: week +12%, long run +2km.")
        assert line in render_proposal(held)
        result = handle_move_update(pg_user, {"what": "plan", "plan": self._week(), "reasoning": WHY}, T1, move_service=move)
        assert "On the card, Python's count: Against last week" in result

    def test_a_week_that_holds_or_eases_is_refused_without_a_reason_and_asks_with_one(self, move, pg_user, pg_database):
        self._last_week(pg_database, pg_user)
        easier = self._week(easy=("5km", "5km"), long="14km", reps=(5, "3min"))
        with pytest.raises(MalformedProposal, match="this week does not build on last week"):
            move.propose_plan(pg_user, plan=easier, replace_week=False, now=T1, reasoning=WHY)
        result = handle_move_update(pg_user, {"what": "plan", "plan": easier, "reasoning": WHY}, T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable and "send eases" in result
        assert move.open_proposals(pg_user) == []
        (held,) = move.propose_plan(pg_user, plan=easier, replace_week=False, now=T1, reasoning=WHY,
                                    eases="your period is due and you asked for a gentler week")
        assert held.plan["build"].endswith("— EASES OFF, because: your period is due and you asked for a gentler week. "
                                           "Store this means you agree.")
        assert held.plan["eases"] == "your period is due and you asked for a gentler week"
        same = self._week(easy=("5km", "5km"), long="16km", reps=(5, "3min"))
        (held,) = move.propose_plan(pg_user, plan=same, replace_week=False, now=T1, reasoning=WHY, eases="a flat week on purpose")
        assert "— HOLDS, because: a flat week on purpose." in held.plan["build"]

    def test_a_build_is_the_week_and_the_long_run_or_the_hard_work_with_nothing_dropping(self, move, pg_user, pg_database):
        """23 Nov 2026, the first live card: +3% on the week, +1km on the long run, the same tempo —
        the smallest step on one side, and 'any one' let it through. A floor alone is a target."""
        self._last_week(pg_database, pg_user)
        # no laps held for last week's session, so the whole hard session is compared, both sides: 45.5 min done
        with pytest.raises(MalformedProposal, match=r"builds on hard session \+4\.5 min only"):      # hard work alone
            move.propose_plan(pg_user, plan=self._week(easy=("5km", "5km"), long="16km", reps=(6, "3min")),
                              replace_week=False, now=T1, reasoning=WHY)
        with pytest.raises(MalformedProposal, match=r"builds on week \+18% only"):                    # the week alone
            move.propose_plan(pg_user, plan=self._week(easy=("8km", "8km"), long="16km", reps=(5, "3min")),
                              replace_week=False, now=T1, reasoning=WHY)
        with pytest.raises(MalformedProposal, match="this week does not build on last week"):         # a drop behind a build
            move.propose_plan(pg_user, plan=self._week(easy=("8km", "8km"), long="18km", reps=(3, "3min")),
                              replace_week=False, now=T1, reasoning=WHY)
        (held,) = move.propose_plan(pg_user, plan=self._week(easy=("7km", "7km"), long="16km", reps=(6, "3min")),
                                    replace_week=False, now=T1, reasoning=WHY)
        assert held.plan["build"].endswith("· hard session 45.5 → 50 min — builds on last week: week +15%, hard session +4.5 min.")

    def test_from_nothing_to_something_builds(self, move, pg_user, pg_database):
        """Last week had no long run and no hard session on record: the first of each is a build, with the week."""
        _plant_run(pg_database, pg_user, self.LAST, "Easy run", 5.0, 38)
        _plant_run(pg_database, pg_user, self.LAST + timedelta(days=4), "Easy run", 5.0, 38)
        # no hard run last week means no pace to borrow: the reps name their distance and pace
        week = {"week": [
            {"date": "2026-03-10", "type": "easy", "steps": [{"kind": "run", "distance": "5km"}], "detail": "easy"},
            {"date": "2026-03-11", "type": "intervals", "steps": [
                {"kind": "warmup", "distance": "2km", "pace": "7:30-7:50"},
                {"kind": "repeat", "times": 4, "steps": [{"kind": "interval", "distance": "800m", "pace": "6:00-6:15"},
                                                       {"kind": "recovery", "distance": "400m", "pace": "8:00-8:30"}]},
                {"kind": "cooldown", "distance": "2km", "pace": "7:30-7:50"}], "detail": "reps"},
            {"date": "2026-03-13", "type": "easy", "steps": [{"kind": "run", "distance": "5km"}], "detail": "easy"},
            {"date": "2026-03-15", "type": "long", "steps": [{"kind": "run", "distance": "10km"}], "detail": "long"},
        ]}
        (held,) = move.propose_plan(pg_user, plan=week, replace_week=False, now=T1, reasoning=WHY)
        line = held.plan["build"]
        assert "· long run: none last week · hard session: none last week — builds on last week: week +" in line
        assert line.endswith("a long run, none last week, a hard session, none last week.")

    def test_the_taper_passes_before_a_dated_race(self, pg_database, pg_user):
        move = MoveService(PostgresMoveRepository(pg_database, TZ), _DatedGoals(date(2026, 3, 22)), TZ)
        self._last_week(pg_database, pg_user)
        (held,) = move.propose_plan(pg_user, plan=self._week(easy=("4km", "4km"), long="10km"), replace_week=False, now=T1, reasoning=WHY)
        assert held.plan["build"].endswith("— taper: 2 weeks and 0 days to Finish the half marathon.")

    def test_a_deload_needs_built_weeks_behind_it_and_a_reason(self, move, pg_user, pg_database):
        self._last_week(pg_database, pg_user)
        easier = self._week(easy=("5km", "5km"), long="12km")
        with pytest.raises(MalformedProposal, match="a deload needs 3 built weeks behind it and the record shows 0"):
            move.propose_plan(pg_user, plan=easier, replace_week=False, now=T1, reasoning=WHY, eases="a trip", deload=True)
        for weeks_back, long in ((1, 14.0), (2, 12.0), (3, 10.0)):             # three weeks, each built on the one before
            monday = self.LAST - timedelta(weeks=weeks_back)
            _plant_run(pg_database, pg_user, monday, "Easy run", 5.0, 38)
            _plant_run(pg_database, pg_user, monday + timedelta(days=6), "Long run", long, long * 7.6)
        with pytest.raises(MalformedProposal, match="a deload says what it is around"):
            move.propose_plan(pg_user, plan=easier, replace_week=False, now=T1, reasoning=WHY, deload=True)
        (held,) = move.propose_plan(pg_user, plan=easier, replace_week=False, now=T1, reasoning=WHY,
                                    eases="Scotland, one pair of shoes", deload=True)
        assert "— DELOAD after 3 built weeks, because: Scotland, one pair of shoes. Store this means you agree." in held.plan["build"]

    def test_at_the_cap_holding_counts(self, move, pg_user, pg_database):
        self._last_week(pg_database, pg_user, km=(10.0, 10.0, 10.0, 21.0))       # 51km, a 21km long run on record
        (held,) = move.propose_plan(pg_user, plan=self._week(easy=("11km", "11km"), long="20km", reps=(9, "3min")),
                                    replace_week=False, now=T1, reasoning=WHY)
        assert "— at the cap (50km weeks, a 21km long run reached): holding counts." in held.plan["build"]

    def test_nothing_run_last_week_means_nothing_to_build_on(self, move, pg_user):
        (held,) = move.propose_plan(pg_user, plan=self._week(), replace_week=False, now=T1, reasoning=WHY)
        assert held.plan["build"] == "Last week (2 Mar – 8 Mar): nothing agreed and nothing run, so nothing to build on."

    T0 = T1 - timedelta(days=7)          # Sunday 1 Mar night: the week 2–8 Mar is agreed then

    @classmethod
    def _paced_week(cls, *, shift_days=0, easy=("6km", "6km"), long="18km", reps=(5, "3min")):
        """`_week` with a pace on every step, so it adds up without borrowing from the record."""
        week = cls._week(easy=easy, long=long, reps=reps)

        def paced(steps):
            for st in steps:
                if st.get("kind") == "repeat":
                    paced(st["steps"])
                else:
                    st.setdefault("pace", "8:00-8:30" if st.get("kind") == "recovery" else "7:30-7:50")
        for s in week["week"]:
            s["date"] = (date.fromisoformat(s["date"]) + timedelta(days=shift_days)).isoformat()
            paced(s["steps"])
        return week

    def test_the_rung_is_the_week_they_agreed_not_the_week_they_ran(self, move, pg_user, pg_database):
        """23 Nov 2026: 'why not on proposed, and if I didn't run it, it asks why?' A week lost to a full
        diary is not a lower rung. What they pressed is the ladder; what they ran is named on the card."""
        agreed = self._paced_week(shift_days=-7, easy=("5km", "5km"), long="16km")       # 3, 4, 6, 8 Mar
        (held,) = move.propose_plan(pg_user, plan=agreed, replace_week=False, now=self.T0, reasoning=WHY)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=self.T0 + timedelta(minutes=5))
        _plant_run(pg_database, pg_user, self.LAST + timedelta(days=1), "Easy run", 5.0, 38)   # Tue, and nothing else
        slump = self._paced_week(easy=("5km", "5km"), long="12km")                      # beats what was run, not what was agreed
        with pytest.raises(MalformedProposal, match=r"\(2 Mar – 8 Mar, agreed; ran 5 of 3\d(\.\d)?km — Wed intervals, Fri easy, Sun long not run\)"):
            move.propose_plan(pg_user, plan=slump, replace_week=False, now=T1, reasoning=WHY)
        (held,) = move.propose_plan(pg_user, plan=self._paced_week(easy=("7km", "7km"), long="18km"),
                                    replace_week=False, now=T1, reasoning=WHY)
        line = held.plan["build"]
        assert "agreed; ran 5 of" in line and "· long 16 → 18km ·" in line and "— builds on last week: week +" in line
        assert "long run +2km." in line

    def test_a_week_agreed_and_run_in_full_reads_as_one(self, move, pg_user, pg_database):
        agreed = self._paced_week(shift_days=-7, easy=("5km", "5km"), long="16km")
        (held,) = move.propose_plan(pg_user, plan=agreed, replace_week=False, now=self.T0, reasoning=WHY)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=self.T0 + timedelta(minutes=5))
        for on, name, km in ((1, "Easy run", 5.0), (2, "Intervals", 7.0), (4, "Easy run", 5.0), (6, "Long run", 20.0)):
            _plant_run(pg_database, pg_user, self.LAST + timedelta(days=on), name, km, km * 7.5)
        (held,) = move.propose_plan(pg_user, plan=self._paced_week(easy=("7km", "7km"), long="21km"), replace_week=False, now=T1, reasoning=WHY)
        line = held.plan["build"]
        assert "(2 Mar – 8 Mar, agreed and run): " in line
        assert "· long 20 → 21km ·" in line                                              # the 20km run counts, not the 16 agreed

    def test_a_session_is_measured_from_its_steps(self):
        from trellis.domain_move_service import planned_session
        reps = planned_session({"type": "intervals", "steps": [
            {"kind": "warmup", "duration": "10min"},
            {"kind": "repeat", "times": 5, "steps": [{"kind": "interval", "duration": "3min", "pace": "6:00-6:15"},
                                                    {"kind": "recovery", "duration": "2min"}]},
            {"kind": "cooldown", "duration": "10min"}]})
        assert (reps.kind, reps.minutes, reps.work_min, reps.km) == ("hard", 45.0, 15.0, None)   # easy steps have no pace: no km
        tempo = planned_session({"type": "tempo", "steps": [                                   # 23 Nov 2026: a steady block
            {"kind": "warmup", "duration": "10min", "pace": "7:30-7:55"},                      # between warmup and cooldown
            {"kind": "run", "duration": "20min", "pace": "6:25-6:40"},                         # read as 0 min of work
            {"kind": "cooldown", "duration": "10min", "pace": "7:30-7:55"}]})
        assert (tempo.kind, tempo.minutes, tempo.work_min) == ("hard", 40.0, 20.0)
        long = planned_session({"type": "long", "steps": [{"kind": "run", "distance": "18km", "pace": "7:38-7:42"}]})
        assert (long.kind, long.km, long.minutes) == ("long", 18.0, 138.0)
        easy = planned_session({"type": "easy", "detail": "Easy 40 min, chat pace"})          # no steps: the one figure named
        assert (easy.kind, easy.minutes, easy.km) == ("easy", 40.0, None)
        assert planned_session({"type": "strength", "detail": "with the trainer"}) is None


class TestThePrescriptionIsSetAgainstTheRecord:
    """Run 7 gave a forty-minute long run to an athlete whose record held
    12km six weeks earlier and no injury. The latest fortnight anchored it.
    Python now puts the marks beside the week — on the card, and in the
    result the coach reads before the card goes out."""

    def _nine_weeks(self, pg_database, pg_user):
        health = PostgresHealthRepository(pg_database)
        monday = date(2026, 1, 5)
        for week in range(9):
            for offset, km, minutes in (((0, 5.0, 33), (2, 6.5, 45), (6, 10 + week * 0.7, 70 + week * 5)) if week < 4
                                        else ((1, 4.1, 28), (6, 4.7 - week * 0.1, 35))):
                on = monday + timedelta(weeks=week, days=offset)
                started = datetime(on.year, on.month, on.day, 8, 0, tzinfo=timezone.utc)
                health.upsert_activity(GarminActivityRecord(
                    user_id=pg_user, activity_id=f"r-{on.isoformat()}", name="Run", activity_type="running",
                    start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=minutes * 60_000.0,
                    average_heart_rate=148, distance_meters=km * 1000))

    def _one_run(self, pg_database, pg_user, on: date) -> None:
        """A run long before the nine weeks, so the record begins early enough for a block to reach back into."""
        started = datetime(on.year, on.month, on.day, 8, 0, tzinfo=timezone.utc)
        PostgresHealthRepository(pg_database).upsert_activity(GarminActivityRecord(
            user_id=pg_user, activity_id=f"r-{on.isoformat()}", name="Run", activity_type="running",
            start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=30 * 60_000.0,
            average_heart_rate=145, distance_meters=4000))

    def test_the_marks_ride_the_background(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        context = _context(move, pg_user, T1)
        assert "What they have done (running, the whole record — the latest week is not the ceiling):" in context
        assert "Longest run: 12.1km, 1:25:00 (1 Feb 2026)" in context
        assert "Biggest week: 3 runs, 23.6km (w/c 26 Jan 2026)" in context
        assert "Last four whole weeks: 2, 2, 2, 2 runs" in context

    def test_the_weeks_in_context_reach_eight_back_before_any_block(self, move, pg_user, pg_database):
        """The wake-up read one week and called two runs 'solid' (run 1 of the
        less-machinery evaluation). The weeks Python puts in context now reach
        back far enough to show the slide — the coach cannot choose less."""
        self._nine_weeks(pg_database, pg_user)
        context = _context(move, pg_user, T1)
        assert "By week, Mon–Sun, recorded time (the last 8 whole weeks):" in context
        monday = T1.date() - timedelta(days=T1.date().weekday())
        first = monday - timedelta(weeks=8)
        assert f"  {first.strftime('%-d %b')} – {(first + timedelta(days=6)).strftime('%-d %b')}:" in context

    def test_the_days_reach_a_fortnight_back_before_any_block(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        context = _context(move, pg_user, T1)
        assert "Day by day, planned beside done (the last 14 days; days with nothing are left out):" in context
        assert "  Mon 5 Jan |" not in context

    def test_a_proposed_week_carries_the_record_beside_its_reasoning(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        against = held.plan["record"]
        assert against.startswith("this week 2 runs; longest run on record 12.1km (1 Feb 2026); biggest week 3 runs 23.6km (w/c 26 Jan 2026); "
                                  "last four weeks 2, 2, 2, 2 runs; longest lately")
        card = render_proposal(held)
        assert "Record: longest 12.1km · best week 23.6km in 3 runs · best month " in card    # the glance, for them
        assert "Against the record" not in card                                                  # the full line is the coach's
        result = handle_move_update(pg_user, {"what": "plan", "plan": WEEK, "reasoning": WHY}, T1, move_service=move)
        assert "On the card, from the record: this week 2 runs; longest run on record 12.1km" in result
        move.approve_proposal(pg_user, move.open_proposal(pg_user).id, goal_id=None, now=T2)
        assert "record" not in move.get_plan(pg_user).plan                      # a fact for the card, not the plan

    def test_the_four_week_counts_read_oldest_first(self, move, pg_user, pg_database):
        """18 Oct 2026: 'last 4 weeks 0, 1, 2, 4' read backwards — the 0 was the latest week."""
        health = PostgresHealthRepository(pg_database)
        monday = T1.date() - timedelta(days=T1.date().weekday())
        for weeks_back, runs in ((4, 1), (3, 2), (2, 3), (1, 4)):          # oldest week 1 run … latest week 4 runs
            for i in range(runs):
                on = monday - timedelta(weeks=weeks_back) + timedelta(days=i)
                started = datetime(on.year, on.month, on.day, 8, 0, tzinfo=timezone.utc)
                health.upsert_activity(GarminActivityRecord(
                    user_id=pg_user, activity_id=f"c-{on.isoformat()}", name="Run", activity_type="running",
                    start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=30 * 60_000.0,
                    average_heart_rate=145, distance_meters=5000))
        assert "last four weeks 1, 2, 3, 4 runs" in move.week_against_record(pg_user, [], now=T1)
        assert "last 4 weeks 1, 2, 3, 4 runs" in move.record_glance(pg_user, now=T1)

    def test_no_record_means_no_line(self, move, pg_user):
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        assert "record" not in held.plan and "Against the record" not in render_proposal(held)


class TestACorrectedProposalIsNotReportedAsNotDone:
    """Run 7, B: two refusals corrected in the same turn still reached the
    athlete as 'Not done' beside the card that did go out."""

    def test_a_refused_then_corrected_week_leaves_no_warning(self, move, pg_user):
        from harness import ScriptedModel, Step
        from trellis.core_model import SystemPrompt
        from trellis.core_oracle import Oracle
        from trellis.domain_move_tool import MOVE_UPDATE_TOOL
        handlers = {"move_update": lambda inp: handle_move_update(pg_user, inp, T1, move_service=move)}
        text = Oracle(ScriptedModel([
            Step(tools=(("move_update", {"what": "plan", "plan": WEEK}),)),                      # no reasoning: refused
            Step(tools=(("move_update", {"what": "plan", "plan": WEEK, "reasoning": WHY}),)),
            Step(text="Here's the week.")])).run(
            SystemPrompt(stable="", volatile=""), [{"role": "user", "content": "Plan?"}], [MOVE_UPDATE_TOOL], handlers).text
        assert "⚠️" not in text and text.startswith("Here's the week.")
        assert len(move.open_proposals(pg_user)) == 1

    def test_a_different_athlete_entry_does_not_clear_a_refused_one(self, move, pg_user):
        from harness import ScriptedModel, Step
        from trellis.core_model import SystemPrompt
        from trellis.core_oracle import Oracle
        from trellis.domain_move_tool import MOVE_UPDATE_TOOL
        handlers = {"move_update": lambda inp: handle_move_update(pg_user, inp, T1, move_service=move)}
        text = Oracle(ScriptedModel([
            Step(tools=(("move_update", {"what": "athlete", "basis": "read", "topic": "x", "text": "y"}),
                        ("move_update", {"what": "athlete", "basis": "said", "topic": "other", "text": "thing"}))),
            Step(text="Saved both.")])).run(
            SystemPrompt(stable="", volatile=""), [{"role": "user", "content": "Note these."}], [MOVE_UPDATE_TOOL], handlers).text
        assert "⚠️ Not done" in text
