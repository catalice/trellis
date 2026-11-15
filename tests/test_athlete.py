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
  - a direction is a strategy: emphasis and what would change it ride the
    card and the agreed record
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
STRATEGY = {"what": "Build the long run, keep everything else easy",
            "why": "Their record shows volume drops when midweek sessions get hard; the goal is distance, not pace",
            "emphasis": "one long run a week, growing slowly; the rest conversational",
            "reconsider": "two long runs cut short in a row, or any pain that lasts past the next day",
            "revisit": "2026-04-05"}


class _Goals:
    def list_training_goals(self, user_id): return []


@pytest.fixture
def move(pg_database):
    return MoveService(PostgresMoveRepository(pg_database, TZ), _Goals(), TZ)


@pytest.fixture
def assessed_move(move, pg_user):
    """The same service, with the assessment a strategy proposal needs."""
    from harness import assessed
    assessed(move, pg_user, T1 - timedelta(days=1))
    return move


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

    def test_agreeing_a_direction_changes_nothing_in_the_athlete_record(self, assessed_move, pg_user):
        move = assessed_move
        guess = move.note_athlete(pg_user, basis="hypothesis", topic="capacity",
                                  text="three runs a week is the ceiling for now", now=T1)
        (held,) = move.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        assert move.entry(pg_user, guess.id).basis == "hypothesis"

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
        page = handle_move_get(pg_user, {"what": "plan"}, T2, move_service=move)
        assert f"Why the stored week: {WHY}" in page
        assert f"Why the stored week: {WHY}" in _context(move, pg_user, T2)

    def test_a_direction_alone_needs_no_week_reasoning(self, assessed_move, pg_user):
        move = assessed_move
        (held,) = move.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        assert held.kind == "direction" and held.reasoning is None

    def test_nothing_checks_the_reasoning_against_the_sessions(self, move, pg_user):
        """Stated so no one relies on it: a reasoning that says one thing and a
        session that says another are both held. Caught in evaluation, not here."""
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1,
                                    reasoning="The long run comes down to thirty minutes.")
        assert held.plan["week"][1]["detail"] == "70min"


class TestADirectionIsAStrategy:
    def test_emphasis_and_what_would_change_it_ride_the_card_and_the_record(self, assessed_move, pg_user):
        move = assessed_move
        (held,) = move.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        card = render_proposal(held)
        assert "Direction: Build the long run, keep everything else easy" in card
        assert "Emphasis now: one long run a week, growing slowly" in card
        assert "Reconsider if: two long runs cut short in a row" in card
        assert "Look again: Sun 5 Apr" in card
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        agreed = move.get_plan(pg_user).plan["direction"]
        assert agreed["emphasis"] == STRATEGY["emphasis"] and agreed["reconsider"] == STRATEGY["reconsider"]
        context = _context(move, pg_user, T2)
        assert "AGREED — their press, 8 Mar:" in context and "Reconsider if:" in context

    def test_the_old_shape_still_holds(self, assessed_move, pg_user):
        move = assessed_move
        (held,) = move.propose_plan(pg_user, plan={"direction": {"what": "two easy weeks", "why": "tired"}},
                                    replace_week=False, now=T1)
        assert held.plan["direction"]["emphasis"] is None
        assert "Emphasis now" not in render_proposal(held)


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

    def test_agreeing_a_direction_leaves_the_weeks_reasoning_alone(self, assessed_move, pg_user):
        """The direction card does not show the week's reasoning, so its press
        must not store one — the model used to be able to smuggle it in."""
        move = assessed_move
        (week,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        move.approve_proposal(pg_user, week.id, goal_id=None, now=T2)
        (direction,) = move.propose_plan(
            pg_user, plan={"direction": STRATEGY, "reasoning": "a reasoning the card never showed", "arc": "a new arc"},
            replace_week=False, now=T2)
        assert "reasoning" not in direction.plan and "arc" not in direction.plan
        move.approve_proposal(pg_user, direction.id, goal_id=None, now=T3)
        stored = move.get_plan(pg_user).plan
        assert stored["reasoning"] == WHY
        assert stored["arc"] == "holding volume"
        assert stored["direction"]["what"] == STRATEGY["what"]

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
    def __init__(self, on: date, title: str = "Finish the half marathon", *more: tuple[str, date]) -> None:
        self._goals = [(title, on), *more]

    def list_training_goals(self, user_id):
        from types import SimpleNamespace
        return [SimpleNamespace(id=uuid4(), title=title, target_date=on, label="race",
                                summary=(lambda t=title, o=on: f"race: {t} — target {o.isoformat()}"))
                for title, on in self._goals]


def _assessed_service(pg_database, user, goals):
    from harness import assessed
    move = MoveService(PostgresMoveRepository(pg_database, TZ), goals, TZ)
    assessed(move, user, T1 - timedelta(days=1))
    return move


class TestTheNumbersAreCheckedAgainstTheTimeLeft:
    """The evaluated coach promised 16–18km from 4km at ~10% a week inside a
    timeline that does not hold it. The arithmetic is Python's now."""

    def test_weeks_to_grow(self):
        from trellis.domain_move_service import weeks_to_grow
        assert weeks_to_grow(4.1, 16, pct=10) == 15
        assert weeks_to_grow(6, 16, km=1) == 10
        assert weeks_to_grow(16, 16, pct=10) == 0
        assert weeks_to_grow(10, 5, km=1) == 0

    def test_time_left_is_in_context_as_pythons_count(self, pg_database, pg_user):
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        context = move_context_loader(move, _DatedGoals(date(2026, 5, 31)))(pg_user, T1)
        assert "Time left (Python's count):\n  Finish the half marathon: 12 weeks and 0 days" in context
        later = move_context_loader(move, _DatedGoals(date(2026, 5, 31)))(pg_user, T1 + timedelta(days=100))
        assert "passed 16 days ago" in later

    def test_more_weeks_than_are_left_is_not_put_to_them(self, pg_database, pg_user):
        """Even before any rebuild or taper, fifteen weeks into twelve is refused."""
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        too_far = {**STRATEGY, "progression": {"from_km": 4.1, "to_km": 16, "per_week_pct": 10}}
        with pytest.raises(MalformedProposal, match="takes 15 weeks and Finish the half marathon is 12 weeks away"):
            move.propose_plan(pg_user, plan={"direction": too_far}, replace_week=False, now=T1)
        assert move.open_proposals(pg_user) == []
        result = handle_move_update(pg_user, {"what": "plan", "plan": {"direction": too_far}}, T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable and "provisional" in result

    def test_insufficient_growth_time_once_rebuild_and_taper_are_counted(self, pg_database, pg_user):
        """Ten weeks of growth fit twelve weeks — not twelve less two rebuilding and two taper."""
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        squeezed = {**STRATEGY, "progression": {"from_km": 4.1, "to_km": 16, "per_week_km": 1.3,
                                                 "rebuild_weeks": 2, "taper_weeks": 2}}
        with pytest.raises(MalformedProposal, match=r"takes 10 weeks and the growth window is 8 weeks \(12 to Finish the half marathon, less 2 rebuilding and 2 taper\)"):
            move.propose_plan(pg_user, plan={"direction": squeezed}, replace_week=False, now=T1)
        assert move.open_proposals(pg_user) == []
        roomier = {**STRATEGY, "progression": {"from_km": 4.1, "to_km": 14, "per_week_km": 1.3,
                                                "rebuild_weeks": 2, "taper_weeks": 2}}
        (held,) = move.propose_plan(pg_user, plan={"direction": roomier}, replace_week=False, now=T1)
        claim = held.plan["direction"]["progression"]
        assert (claim["weeks_needed"], claim["window"], claim["fits"]) == (8, 8, True)
        card = render_proposal(held)
        assert "Progression: 4.1km to 14km at 1.3km a week = 8 weeks (Python's count)" in card
        assert "Growth window: 8 weeks — 12 to Finish the half marathon, less 2 rebuilding and 2 taper" in card

    def test_an_unrelated_earlier_goal_is_not_the_one_measured_against(self, pg_database, pg_user):
        """A 5k in two weeks must not shrink the window of a half in twelve."""
        goals = _DatedGoals(date(2026, 5, 31), "Finish the half marathon", ("Local 5k with friends", date(2026, 3, 22)))
        move = _assessed_service(pg_database, pg_user, goals)
        for_the_half = {**STRATEGY, "progression": {"from_km": 6, "to_km": 14, "per_week_km": 1, "goal": "half marathon",
                                                     "rebuild_weeks": 1, "taper_weeks": 2}}
        (held,) = move.propose_plan(pg_user, plan={"direction": for_the_half}, replace_week=False, now=T1)
        claim = held.plan["direction"]["progression"]
        assert (claim["goal"], claim["weeks_left"], claim["window"], claim["fits"]) == ("Finish the half marathon", 12, 9, True)
        # Named for the 5k instead: it plainly does not fit two weeks.
        for_the_5k = {**for_the_half, "progression": {**for_the_half["progression"], "goal": "5k"}}
        with pytest.raises(MalformedProposal, match="Local 5k with friends"):
            move.propose_plan(pg_user, plan={"direction": for_the_5k}, replace_week=False, now=T1)
        # Not named, with two dated goals ahead: the count is reported and no verdict is given.
        unnamed = {**for_the_half, "progression": {k: v for k, v in for_the_half["progression"].items() if k != "goal"}}
        (held,) = move.propose_plan(pg_user, plan={"direction": unnamed}, replace_week=False, now=T1)
        claim = held.plan["direction"]["progression"]
        assert (claim["goal"], claim["fits"]) == (None, None) and "which goal?" in claim["unsure"]
        card = render_proposal(held)
        assert "= 8 weeks (Python's count)" in card and "Not checked against a date: which goal?" in card
        assert "Growth window" not in card

    def test_rebuild_and_taper_not_stated_is_a_count_not_a_fit(self, pg_database, pg_user):
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        unstated = {**STRATEGY, "progression": {"from_km": 6, "to_km": 14, "per_week_km": 1}}
        (held,) = move.propose_plan(pg_user, plan={"direction": unstated}, replace_week=False, now=T1)
        claim = held.plan["direction"]["progression"]
        assert (claim["weeks_needed"], claim["weeks_left"], claim["window"], claim["fits"]) == (8, 12, None, None)
        card = render_proposal(held)
        assert "Progression: 6km to 14km at 1km a week = 8 weeks (Python's count)" in card
        assert "12 weeks to Finish the half marathon; rebuild and taper not counted — not a fit, a count" in card
        assert "fits" not in card.lower().replace("not a fit", "")
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        assert move.get_plan(pg_user).plan["direction"]["progression"]["to_km"] == 14

    def test_no_dated_goal_means_no_verdict_but_the_count_still_shows(self, assessed_move, pg_user):
        move = assessed_move
        claim = {**STRATEGY, "progression": {"from_km": 6, "to_km": 14, "per_week_km": 1}}
        (held,) = move.propose_plan(pg_user, plan={"direction": claim}, replace_week=False, now=T1)
        card = render_proposal(held)
        assert "= 8 weeks" in card and "Not checked against a date: no dated goal ahead" in card

    def test_a_named_goal_that_fits_none_is_the_only_goal_when_there_is_one(self, pg_database, pg_user):
        """Run 5: the model named the goal 'half marathon peak long run before taper' and the
        count went unchecked although only one dated goal existed. A description of the only
        goal is the only goal; with two or more ahead, a name that fits none still gives no verdict."""
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        claim = {**STRATEGY, "progression": {"from_km": 6, "to_km": 14, "per_week_km": 1,
                                              "goal": "half marathon peak long run before taper",
                                              "rebuild_weeks": 0, "taper_weeks": 0}}
        (held,) = move.propose_plan(pg_user, plan={"direction": claim}, replace_week=False, now=T1)
        assert (held.plan["direction"]["progression"]["goal"], held.plan["direction"]["progression"]["fits"]) == ("Finish the half marathon", True)
        two = _DatedGoals(date(2026, 5, 31), "Finish the half marathon", ("Local 5k with friends", date(2026, 3, 22)))
        move = MoveService(PostgresMoveRepository(pg_database, TZ), two, TZ)      # the assessment is already on record
        claim["progression"]["goal"] = "ultra"
        (held,) = move.propose_plan(pg_user, plan={"direction": claim}, replace_week=False, now=T1)
        assert held.plan["direction"]["progression"]["fits"] is None
        assert "no dated goal is called 'ultra'" in render_proposal(held)

    def test_bad_numbers_are_refused(self, assessed_move, pg_user):
        move = assessed_move
        for bad in ({"from_km": 6}, {"from_km": 6, "to_km": 14}, {"from_km": 0, "to_km": 14, "per_week_km": 1},
                    {"from_km": "six", "to_km": 14, "per_week_pct": 10}, "10%",
                    {"from_km": 6, "to_km": 14, "per_week_km": 1, "rebuild_weeks": -1},
                    {"from_km": 6, "to_km": 14, "per_week_km": 1, "taper_weeks": "two"}):
            with pytest.raises(MalformedProposal):
                move.propose_plan(pg_user, plan={"direction": {**STRATEGY, "progression": bad}}, replace_week=False, now=T1)
        assert move.open_proposals(pg_user) == []

    def test_a_direction_without_a_progression_is_still_fine(self, assessed_move, pg_user):
        move = assessed_move
        (held,) = move.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        assert held.plan["direction"]["progression"] is None
        assert "Progression:" not in render_proposal(held)


# =====================================================================================
# The complete experience's remaining guarantees (13 Oct, second pass)
# =====================================================================================

class _Reminders:
    """The check-in machinery's shape, remembered."""
    def __init__(self) -> None:
        self.set_calls: list[dict] = []
        self.cancelled: list = []

    def set(self, user_id, label, remind_at, *, task_id=None, recurrence=None, kind="remind", now):
        from types import SimpleNamespace
        made = SimpleNamespace(id=uuid4(), user_id=user_id, label=label, remind_at=remind_at, kind=kind)
        self.set_calls.append({"label": label, "remind_at": remind_at, "kind": kind})
        return made

    def cancel(self, reminder_id) -> bool:
        self.cancelled.append(reminder_id)
        return True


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


class TestTheCurrentAssessment:
    def test_kept_dated_with_its_evidence_and_shown_in_context(self, move, pg_user, activity):
        read = move.note_athlete(pg_user, basis="read", topic="long run", text="held 70 minutes at 149", now=T1,
                                 source="activity:act-7")
        result = handle_move_update(pg_user, {
            "what": "assessment", "capability": "comfortable at 70 minutes easy; nothing faster on record",
            "limiter": "long-run specific endurance after five thin weeks", "fit": "rebuild frequency first, then distance",
            "uncertain": "whether the thin weeks were hours or the body", "evidence": f"entry:{read.id}, activity:act-7"},
            T2, move_service=move)
        assert result.status is Status.SUCCEEDED and result.confirm.startswith("Assessment updated 8 Mar")
        made = move.assessment(pg_user)
        assert made["updated_on"] == "2026-03-08" and "activity:act-7 = 2026-03-07 Long run" in made["evidence"]
        context = _context(move, pg_user, T3)
        assert "Assessment (yours, 8 Mar — revise it when the evidence does):" in context
        assert "Capability: comfortable at 70 minutes easy" in context and "Still unknown: whether the thin weeks" in context
        assert "Evidence:" not in context                                             # the cut; the read has it
        page = handle_move_get(pg_user, {"what": "plan"}, T3, move_service=move)
        assert "Assessment (yours, 8 Mar):" in page and "Evidence: entry:" in page

    def test_without_evidence_it_is_refused(self, move, pg_user):
        result = handle_move_update(pg_user, {"what": "assessment", "capability": "a", "limiter": "b", "fit": "c"},
                                    T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable and "evidence" in result
        assert move.assessment(pg_user) is None
        assert "No assessment yet" in _context(move, pg_user, T1)

    def test_a_later_one_replaces_it_and_the_stored_week_survives(self, move, pg_user, activity):
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T1)
        move.assess(pg_user, capability="a", limiter="b", fit="c", evidence="activity:act-7", now=T2)
        move.assess(pg_user, capability="a2", limiter="b2", fit="c2", evidence="activity:act-7", now=T3)
        assert move.assessment(pg_user)["capability"] == "a2"
        assert len(move.get_plan(pg_user).plan["week"]) == 2 and move.get_plan(pg_user).plan["reasoning"] == WHY


class TestTheBlockIsSlots:
    """18 Oct 2026: a 'Direction' box got an essay and the card was a wall. The
    block is slots, one fact a line; Python counts the peak date; a missing
    slot is absent, never refused; the first shape still renders."""

    BLOCK = {"runs": "4 a week — 3 easy, 1 long on Sunday; hills replace an easy run from week 3",
             "quality": "hills from week 3 for strength; short reps from week 6; race-pace blocks in the long run from week 8",
             "other_training": "2 strength with the trainer, plus mobility",
             "eases_when": "a checkpoint Sunday shows dragging legs or high easy HR",
             "why": "the base is deep; the gap is the long run",
             "taper_note": "about half the volume, still 4 runs",
             "progression": {"from_km": 6, "to_km": 12, "per_week_km": 1, "rebuild_weeks": 2, "taper_weeks": 2},
             "revisit": "2026-03-29"}

    def test_the_card_is_one_line_a_slot_and_the_peak_date_is_pythons(self, pg_database, pg_user):
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        (held,) = move.propose_plan(pg_user, plan={"direction": self.BLOCK}, replace_week=False, now=T1)
        lines = render_proposal(held).splitlines()
        assert lines[:9] == [
            "Proposed — not agreed yet",
            "• Runs: 4 a week — 3 easy, 1 long on Sunday; hills replace an easy run from week 3",
            "• Quality sessions: hills from week 3 for strength; short reps from week 6; race-pace blocks in the long run from week 8",
            "• Long run: 6km now → 12km on Sun 17 May, +1km a week (6 weeks; fits the 8-week window)",
            "• Taper: last 2 weeks — about half the volume, still 4 runs",
            "• Other training: 2 strength with the trainer, plus mobility",
            "• Eases when: a checkpoint Sunday shows dragging legs or high easy HR",
            "• Why: the base is deep; the gap is the long run",
            "• Look again: Sun 29 Mar — a review check-in is set that morning on your press"]
        assert "Direction:" not in "\n".join(lines) and "Emphasis" not in "\n".join(lines)

    def test_a_missing_slot_is_absent_not_refused(self, move, pg_user):
        block = {"runs": "3 easy runs a week", "quality": "none this block: all easy, time on feet first"}
        (held,) = move.propose_plan(pg_user, plan={"direction": block}, replace_week=False, now=T1)
        assert render_proposal(held).splitlines() == [
            "Proposed — not agreed yet", "• Runs: 3 easy runs a week",
            "• Quality sessions: none this block: all easy, time on feet first",
            "(Your training week is not changed by this.)"]

    def test_without_runs_it_is_refused_by_name(self, move, pg_user):
        with pytest.raises(MalformedProposal, match='a direction needs "runs"'):
            move.propose_plan(pg_user, plan={"direction": {"why": "x"}}, replace_week=False, now=T1)

    def test_without_quality_it_is_refused_by_name(self, move, pg_user):
        """15 Nov 2026: a block with a long-run ladder and '1 quality (interval)'
        left every Sunday's hard session to be invented from last week's — one
        more rep each time. The coach writes what the hard work is for, once."""
        with pytest.raises(MalformedProposal, match='a direction needs "quality"'):
            move.propose_plan(pg_user, plan={"direction": {"runs": "4 a week: 1 quality, 2 easy, 1 long"}},
                              replace_week=False, now=T1)

    def test_a_block_agreed_before_the_slot_shows_the_hole_in_context(self, move, pg_user, pg_database):
        """A block stored before quality was a slot (as the record holds it — no
        validation re-run on what is already agreed) names the hole every turn."""
        from trellis.domain_move_models import TrainingPlan
        PostgresMoveRepository(pg_database, TZ).upsert(TrainingPlan(
            user_id=pg_user, goal_id=None, baseline=None,
            plan={"direction": {"runs": "4 a week: 1 quality, 2 easy, 1 long", "agreed_on": "2026-03-01"}}))
        context = _context(move, pg_user, T1)
        assert "Quality sessions: NOTHING AGREED" in context and "Propose the direction again with quality" in context

    def test_the_press_stores_the_slots_and_the_first_shape_still_renders(self, pg_database, pg_user):
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        (held,) = move.propose_plan(pg_user, plan={"direction": self.BLOCK}, replace_week=False, now=T1)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        agreed = move.get_plan(pg_user).plan["direction"]
        assert agreed["runs"] == self.BLOCK["runs"] and "what" not in agreed
        assert agreed["agreed_on"] == T2.astimezone(move.timezone).date().isoformat()
        (old,) = move.propose_plan(pg_user, plan={"direction": {"what": "easier running", "emphasis": "easy"}}, replace_week=False, now=T3)
        assert render_proposal(old).splitlines()[1:3] == ["• Direction: easier running", "• Emphasis now: easy"]


class TestTheArcIsTheLadder:
    """18 Oct 2026: the best thing the coach produced was a week-by-week outline
    of long runs, in chat, where it would lapse in two days. The arc is that
    ladder, inside the block: one entry per week (any date names its week — a
    long run has no fixed day), consecutive, ending by the race. Python finds
    the peak; the card prints it as it read; their press stores it whole."""

    LADDER = [{"week": "2026-03-15", "long_km": 10},                     # Sundays name their weeks
              {"date": "2026-03-22", "long_km": 12, "note": "easier if the cold lingers"},
              {"week": "2026-03-29", "long_km": 14, "note": "peak"}]

    def test_weeks_are_normalised_rendered_and_stored_whole(self, pg_database, pg_user):
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        plan = {"direction": {"runs": "4 a week", "quality": "hills", "arc": self.LADDER}}
        (held,) = move.propose_plan(pg_user, plan=plan, replace_week=False, now=T1)
        assert [w["week"] for w in held.plan["direction"]["arc"]] == ["2026-03-09", "2026-03-16", "2026-03-23"]
        lines = render_proposal(held).splitlines()
        assert lines[1:8] == [
            "• Runs: 4 a week",
            "• Quality sessions: hills",
            "• Long run: 10km now → peak 14km in the week of 23 Mar, over 3 weeks",
            "• Long runs, by week:",
            "  w/c 9 Mar — 10km",
            "  w/c 16 Mar — 12km, easier if the cold lingers",
            "  w/c 23 Mar — 14km, peak"]
        assert held.plan.get("record") is None                                   # no activities planted here: no record line
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        agreed = move.get_plan(pg_user).plan["direction"]
        assert agreed["arc"] == held.plan["direction"]["arc"]
        context = move_context_loader(move, _DatedGoals(date(2026, 5, 31)))(pg_user, T3)
        assert "w/c 23 Mar — 14km, peak" in context

    @pytest.mark.parametrize("arc, why", [
        ([{"week": "2026-03-15", "long_km": 10}, {"week": "2026-04-05", "long_km": 12}], "consecutive"),
        ([{"week": "next sunday", "long_km": 10}], "real date"),
        ([{"week": "2026-03-15", "long_km": "ten"}], "number"),
        ("10, 12, 14", "list of weeks"),
    ])
    def test_a_broken_ladder_is_refused_by_name(self, move, pg_user, arc, why):
        with pytest.raises(MalformedProposal, match=why):
            move.propose_plan(pg_user, plan={"direction": {"runs": "4 a week", "quality": "hills", "arc": arc}}, replace_week=False, now=T1)

    def test_a_ladder_past_the_race_is_refused(self, pg_database, pg_user):
        move = _assessed_service(pg_database, pg_user, _DatedGoals(date(2026, 5, 31)))
        weeks = [{"week": (date(2026, 3, 9) + timedelta(weeks=i)).isoformat(), "long_km": 10 + i} for i in range(13)]
        assert weeks[-1]["week"] == "2026-06-01"
        with pytest.raises(MalformedProposal, match="runs past the race"):
            move.propose_plan(pg_user, plan={"direction": {"runs": "4 a week", "quality": "hills", "arc": weeks}}, replace_week=False, now=T1)

    def test_the_old_free_text_arc_still_shows_when_there_is_no_ladder(self, move, pg_user):
        (held,) = move.propose_plan(pg_user, plan={"arc": "back to base, then build", "week": WEEK["week"]},
                                    replace_week=False, now=T1, reasoning=WHY)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        assert "Arc: back to base, then build" in _context(move, pg_user, T3)


class TestAnAgreedRevisitIsAScheduledReview:
    def _service(self, pg_database, reminders, user=None):
        from harness import assessed
        move = MoveService(PostgresMoveRepository(pg_database, TZ), _Goals(), TZ, reminders=reminders)
        if user is not None:
            assessed(move, user, T1 - timedelta(days=1))
        return move

    def test_a_slotted_block_sets_its_check_in_too(self, pg_database, pg_user):
        """18 Oct 2026, live: the first slotted block stored, and the review check-in
        was not set — the label was built from the old 'what' field. Caught, logged,
        the block left knowing no check-in. Never again."""
        reminders = _Reminders()
        move = self._service(pg_database, reminders, pg_user)
        block = {"runs": "4 a week: 1 quality, 2 easy, 1 long", "quality": "short reps, then threshold", "revisit": "2026-04-05"}
        (held,) = move.propose_plan(pg_user, plan={"direction": block}, replace_week=False, now=T1)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        (made,) = reminders.set_calls
        assert made["label"] == "Review the training direction: 4 a week: 1 quality, 2 easy, 1 long"
        assert move.get_plan(pg_user).plan["direction"]["review_reminder_id"]

    def test_the_press_sets_a_check_in_that_morning_on_their_clock(self, pg_database, pg_user):
        reminders = _Reminders()
        move = self._service(pg_database, reminders, pg_user)
        (held,) = move.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        assert "Look again: Sun 5 Apr — a review check-in is set that morning on your press" in render_proposal(held)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        (made,) = reminders.set_calls
        assert made["kind"] == "check_in" and made["label"].startswith("Review the training direction: Build the long run")
        assert made["remind_at"] == datetime(2026, 4, 5, 9, 0, tzinfo=TZ)
        agreed = move.get_plan(pg_user).plan["direction"]
        assert agreed["review_reminder_id"]
        assert "Review check-in: Sun 5 Apr, morning" in _context(move, pg_user, T3)

    def test_a_new_direction_replaces_the_check_in(self, pg_database, pg_user):
        reminders = _Reminders()
        move = self._service(pg_database, reminders, pg_user)
        (first,) = move.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        move.approve_proposal(pg_user, first.id, goal_id=None, now=T1)
        earlier = move.get_plan(pg_user).plan["direction"]["review_reminder_id"]
        (second,) = move.propose_plan(pg_user, plan={"direction": {**STRATEGY, "what": "ease off", "revisit": "2026-03-22"}},
                                      replace_week=False, now=T2)
        move.approve_proposal(pg_user, second.id, goal_id=None, now=T2)
        assert [str(c) for c in reminders.cancelled] == [earlier]
        assert len(reminders.set_calls) == 2 and reminders.set_calls[1]["remind_at"].date() == date(2026, 3, 22)

    def test_no_revisit_or_a_past_one_sets_nothing_and_the_record_says_so(self, pg_database, pg_user):
        reminders = _Reminders()
        move = self._service(pg_database, reminders, pg_user)
        (held,) = move.propose_plan(pg_user, plan={"direction": {"what": "two easy weeks", "why": "tired"}}, replace_week=False, now=T1)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T1)
        (past,) = move.propose_plan(pg_user, plan={"direction": {**STRATEGY, "revisit": "2026-03-01"}}, replace_week=False, now=T2)
        move.approve_proposal(pg_user, past.id, goal_id=None, now=T2)
        assert reminders.set_calls == []
        assert move.get_plan(pg_user).plan["direction"]["review_reminder_id"] is None
        assert "no check-in could be set; the date alone is not a scheduled review" in _context(move, pg_user, T3)

    def test_without_the_machinery_the_date_is_kept_and_nothing_is_claimed(self, assessed_move, pg_user):
        move = assessed_move
        (held,) = move.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        assert move.get_plan(pg_user).plan["direction"]["review_reminder_id"] is None
        assert "no check-in could be set" in _context(move, pg_user, T3)


class TestASourceCitedWasRead:
    def _read(self, pg_database, pg_user, url: str, at: datetime, status: str = "succeeded",
              summary: str = "SOURCE TEXT — FULL TEXT — Long run progression — {url}") -> None:
        from trellis.core_actions import PostgresActionLog, Status as S
        log = PostgresActionLog(pg_database, pg_user)
        handle = log.begin("web_search", {"read": url})
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE action_log SET started_at = %s WHERE id = %s", (at, handle.id))
        log.finish(handle, S.SUCCEEDED if status == "succeeded" else S.FAILED, summary.format(url=url))

    def test_a_source_not_read_this_turn_is_not_cited(self, assessed_move, pg_user):
        move = assessed_move
        cited = {**STRATEGY, "sources": [{"url": "https://example.org/long-run-progression", "title": "Long run progression"}]}
        with pytest.raises(MalformedProposal, match="was not read this turn"):
            move.propose_plan(pg_user, plan={"direction": cited}, replace_week=False, now=T1)
        assert move.open_proposals(pg_user) == []

    def test_a_source_read_this_turn_rides_the_card(self, assessed_move, pg_user, pg_database):
        move = assessed_move
        url = "https://example.org/long-run-progression"
        self._read(pg_database, pg_user, url, T1 - timedelta(minutes=2))
        cited = {**STRATEGY, "sources": [{"url": url, "title": "Long run progression"}]}
        (held,) = move.propose_plan(pg_user, plan={"direction": cited}, replace_week=False, now=T1)
        assert f"Source read (full text): Long run progression — {url}" in render_proposal(held)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T2)
        assert move.get_plan(pg_user).plan["direction"]["sources"][0]["url"] == url

    def test_a_read_long_ago_or_one_that_failed_does_not_count(self, assessed_move, pg_user, pg_database):
        move = assessed_move
        url = "https://example.org/old"
        self._read(pg_database, pg_user, url, T1 - timedelta(hours=3))
        self._read(pg_database, pg_user, "https://example.org/failed", T1 - timedelta(minutes=1), status="failed")
        self._read(pg_database, pg_user, "https://example.org/not-read", T1 - timedelta(minutes=1),
                   summary="NOT READ — that source's text could not be reached")
        for bad in (url, "https://example.org/failed", "https://example.org/not-read"):
            with pytest.raises(MalformedProposal):
                move.propose_plan(pg_user, plan={"direction": {**STRATEGY, "sources": [bad]}}, replace_week=False, now=T1)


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
# Independent review of 2ab22d8 — four reproductions, ported, with their fixes
# =====================================================================================

class TestReviewOf2ab22d8:
    def test_2_a_failed_direction_store_leaves_the_review_schedule_unchanged(self, pg_database, pg_user, monkeypatch):
        reminders = _Reminders()
        service = MoveService(PostgresMoveRepository(pg_database, TZ), _Goals(), TZ, reminders=reminders)
        from harness import assessed
        assessed(service, pg_user, T1 - timedelta(days=1))
        (first,) = service.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        service.approve_proposal(pg_user, first.id, goal_id=None, now=T1)
        old_id = service.get_plan(pg_user).plan["direction"]["review_reminder_id"]
        (second,) = service.propose_plan(
            pg_user, plan={"direction": {**STRATEGY, "what": "A revised approach", "revisit": "2026-04-12"}},
            replace_week=False, now=T2)

        def fail_store(*args, **kwargs):
            raise RuntimeError("database write failed")
        monkeypatch.setattr(service._repo, "store_agreed", fail_store)
        with pytest.raises(RuntimeError):
            service.approve_proposal(pg_user, second.id, goal_id=None, now=T2)
        assert service.get_plan(pg_user).plan["direction"]["review_reminder_id"] == old_id
        assert service.get_plan(pg_user).plan["direction"]["what"] == STRATEGY["what"]
        assert service.proposal_status(pg_user, second.id) == "open"
        assert reminders.cancelled == [] and len(reminders.set_calls) == 1
        # The retry, once the store works, replaces the review in one go.
        monkeypatch.undo()
        service.approve_proposal(pg_user, second.id, goal_id=None, now=T2)
        agreed = service.get_plan(pg_user).plan["direction"]
        assert agreed["what"] == "A revised approach" and agreed["review_reminder_id"] not in (None, old_id)
        assert [str(c) for c in reminders.cancelled] == [old_id] and len(reminders.set_calls) == 2

    def test_2b_a_reminder_failure_after_the_store_leaves_an_honest_record(self, pg_database, pg_user):
        class Broken(_Reminders):
            def set(self, *args, **kwargs):
                raise RuntimeError("reminders down")
        reminders = Broken()
        service = MoveService(PostgresMoveRepository(pg_database, TZ), _Goals(), TZ, reminders=reminders)
        from harness import assessed
        assessed(service, pg_user, T1 - timedelta(days=1))
        (held,) = service.propose_plan(pg_user, plan={"direction": STRATEGY}, replace_week=False, now=T1)
        service.approve_proposal(pg_user, held.id, goal_id=None, now=T1)
        agreed = service.get_plan(pg_user).plan["direction"]
        assert agreed["what"] == STRATEGY["what"] and agreed["review_reminder_id"] is None
        assert "no check-in could be set" in _context(service, pg_user, T2)

    def test_4_an_unreachable_source_cannot_be_cited_as_read(self, assessed_move, pg_user, pg_database):
        move = assessed_move
        from harness import ScriptedModel, Step
        from trellis.core_actions import PostgresActionLog
        from trellis.core_model import SystemPrompt
        from trellis.core_oracle import Oracle
        from trellis.domain_focus_tool import WEB_SEARCH_TOOL, handle_web_search

        class Unreachable:
            def read(self, url):
                return None
        now = datetime.now(timezone.utc)
        url = "https://example.org/unreachable-training-source"
        handler = lambda inp: handle_web_search(pg_user, inp, now, web_search=Unreachable())
        result = Oracle(ScriptedModel([
            Step(tools=(("web_search", {"read": url}),)), Step(text="The source was unavailable.")
        ])).run(SystemPrompt(stable="", volatile=""),
               [{"role": "user", "content": "Read this source."}], [WEB_SEARCH_TOOL],
               {"web_search": handler}, actions=PostgresActionLog(pg_database, pg_user),
               read_only=frozenset({"web_search"}))
        assert result.actions[0].summary.startswith("NOT READ")
        with pytest.raises(MalformedProposal, match="was not read"):
            move.propose_plan(pg_user, plan={"direction": {"what": "An approach", "sources": [{"url": url, "title": "Unread"}]}},
                              replace_week=False, now=now)

    def test_4b_what_was_reached_is_the_logs_word_and_rides_the_card(self, assessed_move, pg_user, pg_database):
        move = assessed_move
        from harness import ScriptedModel, Step
        from types import SimpleNamespace
        from trellis.core_actions import PostgresActionLog
        from trellis.core_model import SystemPrompt
        from trellis.core_oracle import Oracle
        from trellis.domain_focus_tool import WEB_SEARCH_TOOL, handle_web_search

        class AbstractOnly:
            def read(self, url):
                return SimpleNamespace(url=url, title="Long run progression", basis="abstract only",
                                       text="Abstract: gradual weekly increases in long-run duration were tolerated.")
        now = datetime.now(timezone.utc)
        url = "https://example.org/progression-paper"
        Oracle(ScriptedModel([Step(tools=(("web_search", {"read": url}),)), Step(text="Read.")])).run(
            SystemPrompt(stable="", volatile=""), [{"role": "user", "content": "Read it."}], [WEB_SEARCH_TOOL],
            {"web_search": lambda inp: handle_web_search(pg_user, inp, now, web_search=AbstractOnly())},
            actions=PostgresActionLog(pg_database, pg_user), read_only=frozenset({"web_search"}))
        (held,) = move.propose_plan(
            pg_user, plan={"direction": {"what": "An approach", "sources": [{"url": url, "title": "Long run progression"}]}},
            replace_week=False, now=now)
        assert held.plan["direction"]["sources"][0]["reached"] == "abstract only"
        assert f"Source read (abstract only): Long run progression — {url}" in render_proposal(held)


# =====================================================================================
# From reading the transcripts as coaching (14 Oct): what fell short, and the fixes
# =====================================================================================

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

    def test_the_weeks_reach_back_to_the_block_once_one_is_agreed(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        self._one_run(pg_database, pg_user, date(2025, 11, 2))
        long_ago = T1 - timedelta(weeks=11)
        (held,) = move.propose_plan(pg_user, plan={"direction": {"what": "build the long run first"}}, replace_week=False, now=long_ago)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=long_ago)
        context = _context(move, pg_user, T1)
        agreed_on = long_ago.astimezone(move.timezone).date()
        assert f"By week, Mon–Sun, recorded time (the block since it was agreed, {agreed_on.strftime('%-d %b')}):" in context
        block_monday = agreed_on - timedelta(days=agreed_on.weekday())
        assert f"  {block_monday.strftime('%-d %b')} – {(block_monday + timedelta(days=6)).strftime('%-d %b')}:" in context

    def test_the_days_reach_a_fortnight_back_before_any_block(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        context = _context(move, pg_user, T1)
        assert "Day by day, planned beside done (the last 14 days; days with nothing are left out):" in context
        assert "  Mon 5 Jan |" not in context

    def test_the_days_reach_back_to_the_block_once_one_is_agreed(self, move, pg_user, pg_database):
        """A week is built from the block's SESSIONS, not its totals (15 Nov 2026:
        the coach had three weeks of kilometres and a fortnight of sessions, and
        proposed intervals without knowing what the last four had been). The
        days in context now reach as far as the weeks do."""
        self._nine_weeks(pg_database, pg_user)
        self._one_run(pg_database, pg_user, date(2025, 11, 2))
        long_ago = T1 - timedelta(weeks=11)
        (held,) = move.propose_plan(pg_user, plan={"direction": {"what": "build the long run first"}}, replace_week=False, now=long_ago)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=long_ago)
        context = _context(move, pg_user, T1)
        agreed_on = long_ago.astimezone(move.timezone).date()
        assert (f"Day by day, planned beside done (the block since it was agreed, {agreed_on.strftime('%-d %b')}; "
                "days with nothing are left out):") in context
        assert "  Mon 5 Jan | planned: nothing | done: running 5.0km, 33:00" in context   # the block's first run

    def test_a_block_older_than_the_cap_is_cut_at_the_cap(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        self._one_run(pg_database, pg_user, date(2025, 6, 1))
        long_ago = T1 - timedelta(weeks=30)
        (held,) = move.propose_plan(pg_user, plan={"direction": {"what": "a long block"}}, replace_week=False, now=long_ago)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=long_ago)
        context = _context(move, pg_user, T1)
        assert "— cut at 16 weeks):" in context
        monday = T1.date() - timedelta(days=T1.date().weekday())
        first = monday - timedelta(weeks=16)
        assert f"  {first.strftime('%-d %b')} – {(first + timedelta(days=6)).strftime('%-d %b')}:" in context
        assert f"  {(first - timedelta(days=7)).strftime('%-d %b')} –" not in context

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

    def test_a_proposed_block_carries_the_record_beside_its_peak(self, move, pg_user, pg_database):
        """15 Oct 2026: a 19km peak and three runs were proposed over a record holding
        20km and four-run weeks, and nothing showed it. The block now carries the
        marks like a week does; the press still stores the direction alone."""
        self._nine_weeks(pg_database, pg_user)
        plan = {"direction": {"what": "build the long run first",
                              "progression": {"from_km": 5, "to_km": 10, "per_week_km": 1, "goal": "the half"}}}
        (held,) = move.propose_plan(pg_user, plan=plan, replace_week=False, now=T1)
        against = held.plan["record"]
        assert against.startswith("peak long run proposed 10km; longest run on record 12.1km (1 Feb 2026); "
                                  "biggest week 3 runs 23.6km (w/c 26 Jan 2026); biggest month ")
        assert "last four weeks 2, 2, 2, 2 runs" in against
        card = render_proposal(held)
        assert "Record: longest 12.1km · best week 23.6km in 3 runs" in card and "Against the record" not in card
        assert card.splitlines()[-1] == "(Your training week is not changed by this.)"
        result = handle_move_update(pg_user, {"what": "plan", "plan": plan}, T1, move_service=move)
        assert "On the block's card, from the record: peak long run proposed 10km" in result
        move.approve_proposal(pg_user, move.open_proposal(pg_user).id, goal_id=None, now=T2)
        agreed = move.get_plan(pg_user).plan
        assert "record" not in agreed and "record" not in agreed["direction"]          # the card's line, not the plan's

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

    def test_a_sub_line_on_the_block_card_sits_under_its_bullet(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        plan = {"direction": {"what": "build the long run", "progression": {"from_km": 5, "to_km": 10, "per_week_km": 1}}}
        (held,) = move.propose_plan(pg_user, plan=plan, replace_week=False, now=T1)
        lines = render_proposal(held).splitlines()
        sub = [ln for ln in lines if ln.startswith("  ")]
        assert sub and not any(ln.startswith("•  ") for ln in lines)          # indented, never a stray bullet
        assert lines[lines.index(sub[0]) - 1].startswith("• Progression:")

    def test_the_record_line_reads_the_peak_from_the_ladder(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        ladder = [{"week": "2026-03-15", "long_km": 9}, {"week": "2026-03-22", "long_km": 11}]
        (held,) = move.propose_plan(pg_user, plan={"direction": {"runs": "4 a week", "quality": "hills", "arc": ladder}}, replace_week=False, now=T1)
        assert held.plan["record"].startswith("peak long run proposed 11km; longest run on record 12.1km")

    def test_a_block_without_a_progression_still_carries_the_record(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        (held,) = move.propose_plan(pg_user, plan={"direction": {"what": "easy running only"}}, replace_week=False, now=T1)
        assert held.plan["record"].startswith("no peak long run named; longest run on record 12.1km")

    def test_no_record_means_no_line(self, move, pg_user):
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        assert "record" not in held.plan and "Against the record" not in render_proposal(held)
        (block,) = move.propose_plan(pg_user, plan={"direction": {"what": "x"}}, replace_week=False, now=T2)
        assert "record" not in block.plan and "Against the record" not in render_proposal(block)


class TestACorrectedProposalIsNotReportedAsNotDone:
    """Run 7, B: two refusals corrected in the same turn still reached the
    athlete as 'Not done' beside the card that did go out."""

    def test_a_refused_then_corrected_direction_leaves_no_warning(self, assessed_move, pg_user):
        from harness import ScriptedModel, Step
        from trellis.core_model import SystemPrompt
        from trellis.core_oracle import Oracle
        from trellis.domain_move_tool import MOVE_UPDATE_TOOL
        move = assessed_move
        goals = _DatedGoals(date(2026, 5, 31))
        dated = MoveService(move._repo, goals, TZ)
        too_far = {**STRATEGY, "progression": {"from_km": 4.1, "to_km": 16, "per_week_pct": 10}}
        fits = {**STRATEGY, "progression": {"from_km": 4.1, "to_km": 16, "per_week_km": 1.5}}
        handlers = {"move_update": lambda inp: handle_move_update(pg_user, inp, T1, move_service=dated)}
        text = Oracle(ScriptedModel([
            Step(tools=(("move_update", {"what": "plan", "plan": {"direction": too_far}}),)),
            Step(tools=(("move_update", {"what": "plan", "plan": {"direction": fits}}),)),
            Step(text="Here's the direction.")])).run(
            SystemPrompt(stable="", volatile=""), [{"role": "user", "content": "Plan?"}], [MOVE_UPDATE_TOOL], handlers).text
        assert "⚠️" not in text and text.startswith("Here's the direction.")
        assert len(dated.open_proposals(pg_user)) == 1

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
