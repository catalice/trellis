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
from trellis.domain_move_service import AssessFirst, BadSource, MalformedProposal, MoveService, NoSuchEntry, ReviewFirst, TooLongText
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

    def test_an_entry_is_one_thing_not_a_paragraph(self, move, pg_user):
        with pytest.raises(TooLongText):
            move.note_athlete(pg_user, basis="said", topic="background",
                              text=" ".join(["word"] * 31), now=T1)
        result = handle_move_update(pg_user, {"what": "athlete", "basis": "said", "topic": "background",
                                              "text": " ".join(["word"] * 31)}, T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable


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


class TestWhatTheCoachStillNeedsToKnow:
    def test_a_question_outlives_the_conversation_and_shows_whether_it_was_asked(self, move, pg_user):
        held = move.hold_question(pg_user, need="whether the achilles still limits downhill running",
                                  why="decides whether hills go in the long run", now=T1)
        later = T1 + timedelta(days=5)                                              # past any history window
        context = _context(move, pg_user, later)
        assert "not asked yet: whether the achilles still limits downhill running — why: decides" in context
        assert str(held.id) in context
        move.move_question(pg_user, held.id, status="asked", now=later)
        assert "asked 13 Mar, unanswered" in _context(move, pg_user, later + timedelta(days=1))

    def test_an_answer_becomes_a_said_entry_in_the_same_act_and_the_question_is_closed(self, move, pg_user):
        held = move.hold_question(pg_user, need="their longest run in the last year", why="sets the long run's start",
                                  now=T1, asked=True)
        result = handle_move_update(pg_user, {"what": "question", "id": str(held.id), "status": "answered",
                                              "resolution": "about 14km, last autumn, no trouble after"},
                                    T2, move_service=move)
        assert result.status is Status.SUCCEEDED
        (entry,) = move.athlete(pg_user)
        assert (entry.basis, entry.topic, entry.text) == ("said", "their longest run in the last",
                                                          "about 14km, last autumn, no trouble after")
        answered = move.question(pg_user, held.id)
        assert (answered.status, answered.entry_id) == ("answered", entry.id)
        assert "Questions you hold" not in _context(move, pg_user, T3)            # not re-asked
        assert "answered: their longest run in the last year" in handle_move_get(
            pg_user, {"what": "athlete"}, T3, move_service=move)

    def test_an_answer_needs_their_answer(self, move, pg_user):
        held = move.hold_question(pg_user, need="x", why="y", now=T1)
        result = handle_move_update(pg_user, {"what": "question", "id": str(held.id), "status": "answered"},
                                    T2, move_service=move)
        assert result.status is Status.FAILED and result.correctable
        assert move.question(pg_user, held.id).status == "open" and move.athlete(pg_user) == []

    def test_deferred_is_quiet_until_its_day_then_raised(self, move, pg_user):
        held = move.hold_question(pg_user, need="the race's exact date", why="the build counts back from it", now=T1)
        result = handle_move_update(pg_user, {"what": "question", "id": str(held.id), "status": "deferred",
                                              "until": "2026-03-20"}, T2, move_service=move)
        assert result.status is Status.SUCCEEDED
        assert "the race's exact date" not in _context(move, pg_user, T1 + timedelta(days=5))
        assert "deferred, due now: the race's exact date" in _context(move, pg_user, T1 + timedelta(days=12))
        no_day = handle_move_update(pg_user, {"what": "question", "id": str(held.id), "status": "deferred"},
                                    T2, move_service=move)
        assert no_day.status is Status.FAILED

    def test_dropped_is_gone_from_context_but_on_record(self, move, pg_user):
        held = move.hold_question(pg_user, need="shoe mileage", why="might explain the shin", now=T1)
        move.move_question(pg_user, held.id, status="dropped", now=T2)
        assert "shoe mileage" not in _context(move, pg_user, T3)
        assert "dropped: shoe mileage" in handle_move_get(pg_user, {"what": "athlete"}, T3, move_service=move)

    def test_a_question_through_the_tool(self, move, pg_user):
        result = handle_move_update(pg_user, {"what": "question", "need": "how the knee is on stairs",
                                              "why": "decides whether intervals go back in", "asked": True},
                                    T1, move_service=move)
        assert result.status is Status.SUCCEEDED and "PUT TO THEM" in result
        assert result.beside.closing == "❓ how the knee is on stairs\n(It decides: decides whether intervals go back in)"
        (held,) = move.questions(pg_user)
        assert (held.status, held.asked_on) == ("asked", date(2026, 3, 8))
        wrong = handle_move_update(pg_user, {"what": "question", "id": str(uuid4()), "status": "asked"},
                                   T1, move_service=move)
        assert wrong.status is Status.FAILED


class TestAWeekCarriesItsReasoning:
    def test_a_week_without_reasoning_is_not_held(self, move, pg_user):
        with pytest.raises(MalformedProposal):
            move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1)
        result = handle_move_update(pg_user, {"what": "plan", "plan": WEEK}, T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable and "reasoning" in result
        assert move.open_proposals(pg_user) == []

    def test_the_reasoning_is_on_the_card_above_the_sessions(self, move, pg_user):
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        card = render_proposal(held).splitlines()
        assert card[0] == "Proposed — not stored yet:"
        assert card[1] == f"Why: {WHY}"
        assert card[2].startswith("Mon 9 Mar — easy: 30min")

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

    def test_reasoning_is_short(self, move, pg_user):
        with pytest.raises(TooLongText):
            move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=" ".join(["w"] * 81))
        result = handle_move_update(pg_user, {"what": "plan", "plan": WEEK, "reasoning": " ".join(["w"] * 81)},
                                    T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable
        assert move.open_proposals(pg_user) == []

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

    def test_answering_saves_the_answer_and_resolves_the_question_as_one(self, move, pg_user, pg_database, monkeypatch):
        """A failure between the two writes used to leave an answer with no
        resolved question, or a resolved question with no answer."""
        held = move.hold_question(pg_user, need="longest run last year", why="sets the long run's start", now=T1, asked=True)
        repo = move._repo
        real = repo.answer_question

        def breaks(question, entry):
            raise RuntimeError("the lights went out")
        monkeypatch.setattr(repo, "answer_question", breaks)
        with pytest.raises(RuntimeError):
            move.move_question(pg_user, held.id, status="answered", now=T2, resolution="about 14km")
        assert move.athlete(pg_user) == [] and move.question(pg_user, held.id).status == "asked"
        monkeypatch.setattr(repo, "answer_question", real)
        # And the real write is one transaction: a question the row can't resolve leaves no entry
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM coach_questions WHERE id = %s", (held.id,))
        from trellis.domain_move_models import AthleteEntry, CoachQuestion
        gone = CoachQuestion(id=held.id, user_id=pg_user, need="x", why="y", status="answered", created_at=T1,
                             updated_at=T2, resolution="about 14km")
        orphan = AthleteEntry(id=uuid4(), user_id=pg_user, basis="said", topic="t", text="about 14km",
                              noted_on=T2.date(), created_at=T2)
        with pytest.raises(LookupError):
            repo.answer_question(gone, orphan)
        assert move.entry(pg_user, orphan.id) is None

    def test_the_same_answer_again_changes_nothing(self, move, pg_user):
        held = move.hold_question(pg_user, need="longest run last year", why="sets the long run's start", now=T1, asked=True)
        first, entry = move.move_question(pg_user, held.id, status="answered", now=T2, resolution="about 14km")
        again, same = move.move_question(pg_user, held.id, status="answered", now=T3, resolution="about 14km")
        assert same.id == entry.id and again.entry_id == entry.id
        assert [e.id for e in move.athlete(pg_user, live_only=False)] == [entry.id]
        result = handle_move_update(pg_user, {"what": "question", "id": str(held.id), "status": "answered",
                                              "resolution": "about 14km"}, T3, move_service=move)
        assert result.status is Status.SUCCEEDED
        assert len(move.athlete(pg_user, live_only=False)) == 1

    def test_a_different_answer_supersedes_the_earlier_one(self, move, pg_user):
        held = move.hold_question(pg_user, need="longest run last year", why="sets the long run's start", now=T1, asked=True)
        _, first = move.move_question(pg_user, held.id, status="answered", now=T2, resolution="about 14km")
        moved, second = move.move_question(pg_user, held.id, status="answered", now=T3,
                                           resolution="actually 18km, a trail race in May")
        assert [e.id for e in move.athlete(pg_user)] == [second.id]
        old = move.entry(pg_user, first.id)
        assert (old.status, old.because) == ("superseded", "they answered again")
        assert (second.supersedes, moved.entry_id, moved.resolution) == (first.id, second.id, "actually 18km, a trail race in May")
        page = handle_move_get(pg_user, {"what": "athlete"}, T3, move_service=move)
        assert "replaced [said 8 Mar] longest run last year: about 14km — because they answered again" in page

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


class TestTheReviewAndTheDecisions:
    def test_what_happened_is_pythons_record_beside_what_was_meant(self, move, pg_user, activity):
        (held,) = move.propose_plan(pg_user, plan={"week": [
            {"date": "2026-03-07", "type": "long", "detail": "70min"}, {"date": "2026-03-09", "type": "easy", "detail": "30min"}]},
            replace_week=False, now=T1, reasoning=WHY)
        move.approve_proposal(pg_user, held.id, goal_id=None, now=T1)
        move.annotate_workout(pg_user, date(2026, 3, 7), "legs heavy from the start", sport="run")
        result = handle_move_update(pg_user, {
            "what": "review", "since": "2026-03-06", "until": "2026-03-09", "intended": "confirm the long run at 70",
            "experienced": "heavy legs, fine the next day", "supports": "the 70 holds", "contradicts": "",
            "decision": "nothing changes; the long run grows next week as agreed"}, T3, move_service=move)
        assert result.status is Status.SUCCEEDED and result.confirm.startswith("Review kept for")
        (review,) = move.reviews(pg_user)
        assert "Sat 7 Mar: planned long (70min); running 10.2km 70min HR 149 — their words: legs heavy from the start" in review.record
        assert "Mon 9 Mar: planned easy (30min); nothing recorded" in review.record
        assert "Totals 2026-03-06 to 2026-03-09: running: 1 session(s), 10.2km, 70min" in review.record
        page = handle_move_get(pg_user, {"what": "decisions"}, T3, move_service=move)
        assert "Agreed weeks (their press), newest first:" in page and f"why: {WHY}" in page
        assert "Decided: nothing changes; the long run grows next week as agreed" in page
        assert "Proposed = yours, unanswered" in page

    def test_a_review_needs_its_purpose_and_a_decision(self, move, pg_user):
        result = handle_move_update(pg_user, {"what": "review", "since": "2026-03-02", "until": "2026-03-08",
                                              "intended": "x"}, T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable
        assert move.reviews(pg_user) == []
        backwards = handle_move_update(pg_user, {"what": "review", "since": "2026-03-08", "until": "2026-03-02",
                                                 "intended": "x", "decision": "y"}, T1, move_service=move)
        assert backwards.status is Status.FAILED

    def test_decisions_tell_agreed_from_proposed(self, assessed_move, pg_user):
        move = assessed_move
        (first,) = move.propose_plan(pg_user, plan={"direction": {"what": "easy month", "why": "tired"}}, replace_week=False, now=T1)
        move.approve_proposal(pg_user, first.id, goal_id=None, now=T1)
        move.propose_plan(pg_user, plan={"direction": {"what": "a harder month", "why": "rested"}}, replace_week=False, now=T2)
        page = handle_move_get(pg_user, {"what": "decisions"}, T3, move_service=move)
        assert "Direction: easy month" in page and "a harder month" not in page


class TestAnAgreedRevisitIsAScheduledReview:
    def _service(self, pg_database, reminders, user=None):
        from harness import assessed
        move = MoveService(PostgresMoveRepository(pg_database, TZ), _Goals(), TZ, reminders=reminders)
        if user is not None:
            assessed(move, user, T1 - timedelta(days=1))
        return move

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

    def test_a_kept_entry_and_a_held_question_are_confirmed_beside_the_reply(self, move, pg_user):
        from harness import Step
        text = self._turn(move, pg_user, [
            Step(tools=(("move_update", {"what": "athlete", "basis": "said", "topic": "right calf", "text": "tightens on long runs"}),
                        ("move_update", {"what": "question", "need": "sore the day after?", "why": "decides the long run", "asked": True}))),
            Step(text="Noted — I'll keep an eye on the calf. How is it today?")])
        assert text.startswith("Noted — I'll keep an eye on the calf. How is it today?")
        assert "✓ On your record (said): right calf — tightens on long runs" in text
        assert "❓ sore the day after?\n(It decides: decides the long run)" in text        # asked BY the record

    def test_a_claim_with_nothing_behind_it_is_denied_by_the_record(self, move, pg_user):
        """Independent review of 2ab22d8: the absence of a ✓ was not enough —
        the claim itself reached them unchanged. Now the draft is not shipped
        as written, and the record's denial is stated, last."""
        from harness import Step
        claim = "Logged that, and I've put the week to you."
        text = self._turn(move, pg_user, [Step(text=claim)])
        assert text != claim
        assert "⚠️ Not done: no week or direction was proposed — nothing is waiting for your press this turn." in text
        assert "⚠️ Not done: nothing was saved, logged or recorded this turn." in text
        assert text.splitlines()[-1].startswith("⚠️ Not done")                 # the record speaks last

    def test_a_saved_note_does_not_back_a_claimed_week(self, move, pg_user):
        from harness import Step
        text = self._turn(move, pg_user, [
            Step(tools=(("move_update", {"what": "athlete", "basis": "said", "topic": "calf", "text": "tight on Sunday"}),)),
            Step(text="Noted the calf, and I've proposed the week — it'll land with the usual buttons.")])
        assert "✓ On your record (said): calf — tight on Sunday" in text
        assert "⚠️ Not done: no week or direction was proposed" in text
        assert "nothing was saved" not in text

    @pytest.mark.parametrize("promise", [
        "That direction is still sitting in the message with Store this / Change it. Once it's stored, I'll turn it into the week.",
        "Once I have those two answers I'll put next week together properly rather than guessing around them.",
        "If you say yes I'll log that and set a check-in for Monday.",
    ])
    def test_a_promise_or_a_condition_is_not_a_claim(self, move, pg_user, promise):
        """Run 5 (13 Oct): two honest replies were denied for saying what would
        happen next. Only what HAS happened is checked against the record."""
        from harness import Step
        text = self._turn(move, pg_user, [Step(text=promise)])
        assert text == promise

    def test_a_backed_claim_is_left_alone(self, move, pg_user):
        from harness import Step
        text = self._turn(move, pg_user, [
            Step(tools=(("move_update", {"what": "question", "need": "sore after?", "why": "decides the long run", "asked": True}),)),
            Step(text="I've held that question — tell me tomorrow.")])
        assert text.startswith("I've held that question — tell me tomorrow.")
        assert "⚠️" not in text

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
    def test_1_a_false_save_or_proposal_claim_is_not_delivered_unchanged(self):
        from harness import ScriptedModel, Step
        from trellis.core_model import SystemPrompt
        from trellis.core_oracle import Oracle
        claim = "Logged that, and I've put the week to you."
        result = Oracle(ScriptedModel([Step(text=claim)])).run(
            SystemPrompt(stable="", volatile=""),
            [{"role": "user", "content": "Keep this and propose a week."}], [], {})
        assert not result.actions
        assert result.text != claim
        assert "⚠️ Not done: no week or direction was proposed" in result.text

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

    def test_3_a_review_keeps_the_week_that_was_agreed_for_those_days(self, move, pg_user):
        (first,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        move.approve_proposal(pg_user, first.id, goal_id=None, now=T1)
        next_week = {"week": [{"date": "2026-03-16", "type": "easy", "detail": "25min"}]}
        with pytest.raises(ReviewFirst):                                                  # the finished week first
            move.propose_plan(pg_user, plan=next_week, replace_week=True, now=T1 + timedelta(days=5), reasoning="A new training week")
        move.review(pg_user, first=date(2026, 3, 9), last=date(2026, 3, 12), intended="the first week", decision="carry on",
                    now=T1 + timedelta(days=5))
        (second,) = move.propose_plan(pg_user, plan=next_week, replace_week=True,
                                     now=T1 + timedelta(days=5), reasoning="A new training week")
        move.approve_proposal(pg_user, second.id, goal_id=None, now=T1 + timedelta(days=5))
        assert [s["date"] for s in move.week_sessions(pg_user)] == ["2026-03-16"]      # the stored week moved on
        review = move.review(pg_user, first=date(2026, 3, 9), last=date(2026, 3, 12),
                             intended="Review the previous agreed week", decision="Keep intensity steady",
                             now=T1 + timedelta(days=8))
        assert "Mon 9 Mar: planned easy (30min)" in review.record
        assert "Thu 12 Mar: planned long (70min)" in review.record

    def test_3b_a_revision_of_a_day_is_the_version_reviewed(self, move, pg_user):
        (first,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        move.approve_proposal(pg_user, first.id, goal_id=None, now=T1)
        (revised,) = move.propose_plan(pg_user, plan={"week": [{"date": "2026-03-12", "type": "long", "detail": "50min, calf"}]},
                                       replace_week=False, now=T2, reasoning="shorter for the calf")
        move.approve_proposal(pg_user, revised.id, goal_id=None, now=T2)
        review = move.review(pg_user, first=date(2026, 3, 12), last=date(2026, 3, 12), intended="x", decision="y", now=T3)
        assert "Thu 12 Mar: planned long (50min, calf)" in review.record and "70min" not in review.record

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

    def test_the_marks_ride_the_background(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        context = _context(move, pg_user, T1)
        assert "What they have done (running, the whole record — the latest week is not the ceiling):" in context
        assert "Longest run: 12.1km, 1:25:00 (1 Feb 2026)" in context
        assert "Biggest week: 3 runs, 23.6km (w/c 26 Jan 2026)" in context
        assert "Last four whole weeks: 2, 2, 2, 2 runs" in context

    def test_a_proposed_week_carries_the_record_beside_its_reasoning(self, move, pg_user, pg_database):
        self._nine_weeks(pg_database, pg_user)
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        against = held.plan["record"]
        assert against.startswith("this week 2 runs; longest run on record 12.1km (1 Feb); biggest week 3 runs 23.6km (w/c 26 Jan); "
                                  "last four weeks 2, 2, 2, 2 runs; longest lately")
        card = render_proposal(held)
        assert card.splitlines()[2] == f"Against the record: {against}"
        result = handle_move_update(pg_user, {"what": "plan", "plan": WEEK, "reasoning": WHY}, T1, move_service=move)
        assert "On the card, from the record: this week 2 runs; longest run on record 12.1km" in result
        move.approve_proposal(pg_user, move.open_proposal(pg_user).id, goal_id=None, now=T2)
        assert "record" not in move.get_plan(pg_user).plan                      # a fact for the card, not the plan

    def test_no_record_means_no_line(self, move, pg_user):
        (held,) = move.propose_plan(pg_user, plan=WEEK, replace_week=False, now=T1, reasoning=WHY)
        assert "record" not in held.plan and "Against the record" not in render_proposal(held)


class TestTheAssessmentKnowsWhenAReviewHasPassedIt:
    """Run 8's review contradicted the 'nothing hurt' limiter; the assessment
    was never revised. Now the review result names the assessment it bears
    on, and the context marks an assessment older than the latest review."""

    def test_the_review_result_names_the_standing_reading(self, move, pg_user, activity):
        move.assess(pg_user, capability="seventy minutes easy", limiter="nothing physical reported", fit="pick up",
                    evidence="activity:act-7", now=T1)
        result = handle_move_update(pg_user, {"what": "review", "since": "2026-03-02", "until": "2026-03-08",
                                              "intended": "ease back in", "contradicts": "a calf flare, the second",
                                              "decision": "hold the long run"}, T2, move_service=move)
        assert result.status is Status.SUCCEEDED
        assert "The assessment (8 Mar) says — capability: seventy minutes easy | limits progress: nothing physical reported." in result
        assert "If this review changes that reading, revise it now (what=assessment); if it stands, say so in your reply." in result

    def test_context_marks_an_assessment_a_review_has_passed(self, move, pg_user, activity):
        move.assess(pg_user, capability="a", limiter="b", fit="c", evidence="activity:act-7", now=T1)
        assert "revise it when the evidence does" in _context(move, pg_user, T2)
        move.review(pg_user, first=date(2026, 3, 2), last=date(2026, 3, 8), intended="x", decision="y", now=T3)
        marked = _context(move, pg_user, T3 + timedelta(hours=1))
        assert "A REVIEW HAS BEEN KEPT SINCE: revise this, or say in your reply why it stands" in marked
        move.assess(pg_user, capability="a2", limiter="the calf", fit="c", evidence="activity:act-7", now=T3 + timedelta(hours=2))
        assert "A REVIEW HAS BEEN KEPT SINCE" not in _context(move, pg_user, T3 + timedelta(hours=3))


class TestAnAnswerSettledByTheRecord:
    """Run 8 resolved a clarification from the watch's record and filed it as
    their words. The provenance is the record's when it wasn't theirs."""

    def test_is_filed_as_read_with_its_evidence(self, move, pg_user, activity):
        held = move.hold_question(pg_user, need="which run the calf flagged on", why="which session carries the note", now=T1, asked=True)
        result = handle_move_update(pg_user, {"what": "question", "id": str(held.id), "status": "answered", "basis": "read",
                                              "source": "activity:act-7", "resolution": "the Saturday long run; nothing on Thursday"},
                                    T2, move_service=move)
        assert result.status is Status.SUCCEEDED and result.confirm.startswith("Settled by the record (activity:act-7)")
        (entry,) = move.athlete(pg_user)
        assert (entry.basis, entry.source) == ("read", "activity:act-7") and "2026-03-07 Long run" in entry.evidence
        assert move.question(pg_user, held.id).status == "answered"

    def test_read_without_a_source_is_refused_and_said_needs_none(self, move, pg_user):
        held = move.hold_question(pg_user, need="x", why="y", now=T1, asked=True)
        bad = handle_move_update(pg_user, {"what": "question", "id": str(held.id), "status": "answered", "basis": "read",
                                           "resolution": "z"}, T2, move_service=move)
        assert bad.status is Status.FAILED and move.question(pg_user, held.id).status == "asked"
        ok = handle_move_update(pg_user, {"what": "question", "id": str(held.id), "status": "answered",
                                          "resolution": "they said z"}, T2, move_service=move)
        assert ok.status is Status.SUCCEEDED and move.athlete(pg_user)[0].basis == "said"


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
