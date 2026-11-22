"""Whose decision a change to the training week is.

In a real weekly review the plan was stored in the turn it was first suggested,
again after a life update, and again after an objection — never once agreed.
Two attempts to have Python tell from the person's WORDS whether they had
agreed, or had given an instruction, were each broken by an independent review:
"Is that plan okay?" approved a proposal; "I have pilates on Friday." rewrote
Friday. So nothing is read from words any more:

  - every change to the week is HELD as a proposal; the model has no way to store one
  - the person is sent the record itself, as its own message, with two buttons
  - only their press of "Store this" stores it — that record, that revision, once
  - the model's reply may not carry a second version of the plan beside it
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from harness import ScriptedModel, Step, assessed
from trellis.core_actions import PostgresActionLog, Status, done
from trellis.core_history import PostgresConversationHistory
from trellis.core_model import SystemPrompt
from trellis.core_oracle import Oracle
from trellis.domain_move_repo import PostgresMoveRepository
from trellis.domain_move_service import MoveService
from trellis.domain_move_tool import (
    MOVE_UPDATE_TOOL, PlanDecisions, handle_move_update, move_context_loader, move_snapshot, render_proposal,
)

TZ = ZoneInfo("UTC")
T1 = datetime(2026, 3, 8, 21, 0, tzinfo=timezone.utc)      # a Sunday evening
T2 = T1 + timedelta(minutes=3)
T3 = T2 + timedelta(minutes=3)

WEEK = {"arc": "holding volume", "week": [
    {"date": "2026-03-09", "type": "easy", "detail": "30min"},
    {"date": "2026-03-11", "type": "intervals", "detail": "4x4min"},
    {"date": "2026-03-13", "type": "easy", "detail": "35min"},
    {"date": "2026-03-15", "type": "long", "detail": "90min"},
]}
WHY = "Legs, not heart: the long run stays while the midweek stays easy."
WEEK_60 = {**WEEK, "week": [*WEEK["week"][:3], {"date": "2026-03-15", "type": "long", "detail": "60min"}]}


class _Goals:
    def list_training_goals(self, user_id): return []


@pytest.fixture
def app(pg_database, pg_user):
    move = MoveService(PostgresMoveRepository(pg_database, TZ), _Goals(), TZ)
    assessed(move, pg_user, T1 - timedelta(days=1))          # a strategy needs one; these tests are about what follows
    history = PostgresConversationHistory(pg_database, TZ)
    decisions = PlanDecisions(move, action_log=lambda uid: PostgresActionLog(pg_database, uid), history=history)
    return move, decisions, pg_user, pg_database


def _stored(move, user):
    plan = move.get_plan(user)
    return (plan.plan.get("week") if plan else None) or []


def _propose(move, user, plan=WEEK, at=T1, **more):
    result = handle_move_update(user, {"what": "plan", "plan": plan, "reasoning": WHY, **more}, at, move_service=move)
    assert result.status is Status.SUCCEEDED, result
    return move.open_proposal(user)


def _press(decisions, user, choice, proposal, at=T2):
    return decisions.decide(user, f"plan:{choice}:{proposal.id}", at).text


class TestTheModelCannotStoreAWeek:
    @pytest.mark.parametrize("extra", [
        {}, {"instructed": "I have pilates on Friday."}, {"instructed": "Put 30 minutes easy on Friday."},
        {"agree": "yes"}, {"replace_week": True},
    ])
    def test_whatever_it_sends_the_week_is_only_held(self, app, extra):
        """Every reviewed way of storing from the model's side, now inert."""
        move, _, user, _ = app
        result = handle_move_update(user, {"what": "plan", "plan": WEEK, "reasoning": WHY, **extra}, T1, move_service=move)
        assert result.startswith("PROPOSED — NOT STORED")
        assert _stored(move, user) == []

    def test_a_pending_proposal_cannot_be_agreed_through_the_tool(self, app):
        """'Is that plan okay?' + the model calling agree used to store it."""
        move, _, user, _ = app
        held = _propose(move, user)
        result = handle_move_update(user, {"what": "plan", "agree": str(held.id)}, T2, move_service=move)
        assert result.status is Status.FAILED
        assert _stored(move, user) == []

    @pytest.mark.parametrize("entries, why", [
        ([{"date": "2026-03-09", "type": "strength", "detail": "gym"}, {"date": "2026-03-09", "type": "easy", "detail": "30min"}],
         "two entries for 2026-03-09"),
        ([{"date": "next monday", "type": "easy", "detail": "30min"}], "real date"),
        ([], "no dated days"),
    ])
    def test_what_cannot_be_stored_as_shown_is_not_held(self, app, entries, why):
        move, _, user, _ = app
        result = handle_move_update(user, {"what": "plan", "plan": {"week": entries}, "reasoning": WHY}, T1, move_service=move)
        assert result.status is Status.FAILED and result.correctable and why in result
        assert move.open_proposal(user) is None


class TestOnlyTheirPressStoresIt:
    def test_the_proposal_waits_to_be_sent_once_as_the_record_with_two_buttons(self, app):
        move, decisions, user, _ = app
        held = _propose(move, user)
        [waiting] = decisions.waiting(user)
        assert waiting.text == render_proposal(held) and "Sun 15 Mar — long: 90min" in waiting.text
        assert [label for label, _ in waiting.buttons] == ["Store this", "Change it"]
        assert all(str(held.id) in data and len(data.encode()) <= 64 for _, data in waiting.buttons)   # Telegram's limit
        decisions.delivered(user, waiting, T1)
        assert decisions.waiting(user) == []                   # sent once; not again after every turn

    def test_a_send_that_failed_is_still_waiting(self, app):
        move, decisions, user, _ = app
        _propose(move, user)
        assert len(decisions.waiting(user)) == 1 and len(decisions.waiting(user)) == 1    # until marked delivered

    def test_store_this_stores_that_record_whole(self, app):
        move, decisions, user, _ = app
        held = _propose(move, user)
        outcome = _press(decisions, user, "store", held)
        assert outcome.startswith("Stored, exactly as shown:") and "Sun 15 Mar — long: 90min" in outcome
        assert _stored(move, user) == WEEK["week"]
        assert move.open_proposal(user) is None

    def test_a_second_press_changes_nothing(self, app):
        move, decisions, user, _ = app
        held = _propose(move, user)
        _press(decisions, user, "store", held)
        again = _press(decisions, user, "store", held, at=T3)
        assert "wasn't stored again" in again
        assert _stored(move, user) == WEEK["week"]

    def test_the_button_under_a_replaced_proposal_stores_nothing(self, app):
        """Approval is bound to the exact revision: the old message's button is dead."""
        move, decisions, user, _ = app
        first = _propose(move, user)
        second = _propose(move, user, WEEK_60, at=T2)
        assert "superseded" in _press(decisions, user, "store", first, at=T3)
        assert _stored(move, user) == []
        _press(decisions, user, "store", second, at=T3)
        assert _stored(move, user)[-1]["detail"] == "60min"

    def test_change_it_stores_nothing_and_retires_that_proposal(self, app):
        move, decisions, user, _ = app
        held = _propose(move, user)
        assert "Nothing stored" in _press(decisions, user, "change", held)
        assert _stored(move, user) == [] and move.open_proposal(user) is None
        assert "withdrawn" in _press(decisions, user, "store", held, at=T3)      # its Store button is dead too
        assert _stored(move, user) == []

    def test_a_proposal_whose_days_have_all_passed_cannot_be_stored(self, app):
        move, decisions, user, _ = app
        held = _propose(move, user)
        later = _press(decisions, user, "store", held, at=T1 + timedelta(days=30))
        assert "out of date" in later and _stored(move, user) == []

    def test_someone_elses_proposal_and_nonsense_are_refused(self, app, pg_database):
        move, decisions, user, _ = app
        held = _propose(move, user)
        stranger = pg_database.ensure_user(int(uuid4().int % 10**9), "UTC")
        assert "can't find" in decisions.decide(stranger, f"plan:store:{held.id}", T2).text
        for data in ("plan:store:not-an-id", "plan:delete:" + str(held.id), "garbage", ""):
            assert "Nothing was changed" in decisions.decide(user, data, T2).text
        assert _stored(move, user) == []

    def test_a_press_is_on_the_record_like_any_action(self, app):
        move, decisions, user, database = app
        held = _propose(move, user)
        _press(decisions, user, "store", held)
        with database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT tool, status, input->>'choice', input->>'proposal' FROM action_log WHERE user_id = %s", (user,))
            assert cur.fetchall() == [("plan_decision", "succeeded", "store", str(held.id))]

    def test_a_press_that_cannot_be_recorded_does_not_run(self, app):
        move, _, user, _ = app
        class _NoLog:
            def begin(self, tool, input): return None
        held = _propose(move, user)
        outcome = PlanDecisions(move, action_log=lambda uid: _NoLog()).decide(user, f"plan:store:{held.id}", T2)
        assert "haven't done it" in outcome.text and _stored(move, user) == []
        assert outcome.buttons_stay                      # told to press again — so there must be something to press
        assert move.open_proposal(user) is not None

    def test_a_save_that_fails_leaves_the_proposal_open_and_a_second_press_stores_it(self, app, monkeypatch):
        """The proposal was marked agreed in one commit and the plan written in
        another: the write failed, the proposal was gone, and its button answered
        'agreed, so it wasn't stored again' about a week that never was."""
        move, decisions, user, _ = app
        move.save_plan(user, plan=WEEK_60)
        held = _propose(move, user, at=T2)
        real = move._merged
        def unwritable(*args, **kwargs):
            record = real(*args, **kwargs)
            record.plan["week"].append({"date": "2026-03-16", "cannot_be_written": {1, 2}})    # the database refuses it
            return record
        monkeypatch.setattr(move, "_merged", unwritable)
        first = decisions.decide(user, f"plan:store:{held.id}", T3)
        assert "nothing was stored" in first.text and first.buttons_stay
        assert _stored(move, user) == WEEK_60["week"]            # the old week, untouched
        assert move.open_proposal(user).id == held.id            # still theirs to press
        monkeypatch.setattr(move, "_merged", real)
        second = decisions.decide(user, f"plan:store:{held.id}", T3 + timedelta(minutes=1))
        assert second.text.startswith("Stored, exactly as shown") and not second.buttons_stay
        assert _stored(move, user) == WEEK["week"]

    def test_settled_presses_take_the_buttons_away(self, app):
        move, decisions, user, _ = app
        held = _propose(move, user)
        assert not decisions.decide(user, f"plan:store:{held.id}", T2).buttons_stay
        assert not decisions.decide(user, f"plan:store:{held.id}", T3).buttons_stay     # already stored: nothing to retry

    def test_what_they_were_sent_and_what_they_pressed_are_in_the_conversation(self, app):
        move, decisions, user, database = app
        held = _propose(move, user)
        [waiting] = decisions.waiting(user)
        decisions.delivered(user, waiting, T1)
        _press(decisions, user, "store", held)
        said = [t.content for t in PostgresConversationHistory(database, TZ).recent(user, limit=5)]
        assert any("Sent to them as its own message" in c and "long: 90min" in c for c in said)
        assert any("They pressed Store this" in c and "Stored, exactly as shown" in c for c in said)


class TestTheReplyGoesBesideTheProposal:
    """The card is what they press under, rendered from the record. The reply
    is sent beside it, as written, with a fixed line saying where the record
    is. (Prose was once silenced beside a week — docs/COACHING.md.)"""

    CLOSING = "The week is in the next message, with why and its buttons. That record is what gets stored."

    def _reply(self, user, move, said: str, also=()) -> str:
        handlers = {"move_update": lambda inp: handle_move_update(user, inp, T1, move_service=move),
                    "save_note": lambda inp: done("Done: Email the landlord about the boiler")}
        tools = (("move_update", {"what": "plan", "plan": WEEK, "reasoning": WHY}), *also)
        model = ScriptedModel([Step(tools=tools), Step(text=said)])
        return Oracle(model).run(
            SystemPrompt(stable="", volatile=""), [{"role": "user", "content": "Plan my week?"}],
            [MOVE_UPDATE_TOOL], handlers).text

    def test_the_reply_is_sent_as_written_then_the_fixed_line(self, app):
        move, _, user, _ = app
        assert self._reply(user, move, "Easy week, long run trimmed.") == "Easy week, long run trimmed.\n\n" + self.CLOSING

    def test_the_fixed_line_is_said_once_whatever_else_was_done(self, app):
        move, _, user, _ = app
        reply = self._reply(user, move, "All sorted.", also=(("save_note", {"text": "x"}),))
        assert reply == "All sorted.\n\n" + self.CLOSING

    def test_a_turn_that_proposed_nothing_is_left_alone(self, app):
        model = ScriptedModel([Step(text="Your long run on Sunday was 80 minutes at 149 bpm.")])
        text = Oracle(model).run(SystemPrompt(stable="", volatile=""), [{"role": "user", "content": "How was Sunday?"}], [], {}).text
        assert text == "Your long run on Sunday was 80 minutes at 149 bpm."

    def test_a_proposal_that_was_refused_does_not_silence_the_reply(self, app):
        move, _, user, _ = app
        handlers = {"move_update": lambda inp: handle_move_update(user, inp, T1, move_service=move)}
        model = ScriptedModel([Step(tools=(("move_update", {"what": "plan", "plan": {"week": []}}),)),
                               Step(text="I couldn't put that together."), Step(text="I couldn't put that together.")])
        text = Oracle(model).run(SystemPrompt(stable="", volatile=""), [{"role": "user", "content": "Plan my week?"}],
                                 [MOVE_UPDATE_TOOL], handlers).text
        assert "I couldn't put that together." in text


class TestUnfinishedBusinessIsARecord:
    def test_an_unanswered_proposal_is_in_front_of_the_next_turn(self, app):
        move, _, user, _ = app
        _propose(move, user)
        tomorrow = T1 + timedelta(days=1)
        context = move_context_loader(move, _Goals())(user, tomorrow)
        assert "You proposed a week (NOT STORED)" in context and "2026-03-13 — easy: 35min" not in context   # named, not re-read
        assert "waiting for their answer" in move_snapshot(move)(user, tomorrow)

    def test_once_answered_it_is_gone_from_both(self, app):
        move, decisions, user, _ = app
        _press(decisions, user, "store", _propose(move, user))
        assert "NOT STORED" not in move_context_loader(move, _Goals())(user, T2)
        assert "waiting" not in (move_snapshot(move)(user, T2) or "")


EASIER = {"direction": {"what": "easier running, no hard sessions",
                        "why": "poor sleep and a cold; they want to enjoy it",
                        "revisit": "2026-03-23"}}


class TestWhatWasAgreedOutlivesTheConversation:
    """An easier approach was agreed in conversation. It was stored nowhere,
    and the next morning a week was prescribed as if it had never been said."""

    def _context(self, move, user, at):
        return move_context_loader(move, _Goals())(user, at)

    def test_a_direction_is_held_like_any_proposal_and_shown_as_the_record(self, app):
        move, decisions, user, _ = app
        result = handle_move_update(user, {"what": "plan", "plan": EASIER}, T1, move_service=move)
        assert result.startswith("PROPOSED — NOT AGREED")
        assert result.beside.closing == ("What we'd be agreeing is in the next message, with its buttons. "
                                         "That record is what gets stored.")
        (decision,) = decisions.waiting(user)
        assert decision.text.splitlines() == [
            "Proposed — not agreed yet",
            "• Direction: easier running, no hard sessions",
            "• Why: poor sleep and a cold; they want to enjoy it",
            "• Look again: Mon 23 Mar — a review check-in is set that morning on your press",
            "(Your training week is not changed by this.)"]
        assert (move.get_plan(user) is None or not (move.get_plan(user).plan.get('direction') or move.get_plan(user).plan.get('week')))

    def test_suggested_is_not_agreed(self, app):
        move, _, user, _ = app
        _propose(move, user, plan=EASIER)
        context = self._context(move, user, T2)
        assert "AGREED — their press" not in context
        assert "You proposed a direction (NOT AGREED)" in context and "easier running" not in context

    def test_their_press_makes_it_agreed_and_it_is_there_days_later(self, app):
        move, decisions, user, _ = app
        move.save_plan(user, plan=WEEK)
        held = _propose(move, user, plan=EASIER)
        said = _press(decisions, user, "store", held)
        assert said.startswith("Stored, exactly as shown:") and "Direction: easier running, no hard sessions" in said
        assert [s["date"] for s in _stored(move, user)] == [s["date"] for s in WEEK["week"]]   # the week is untouched
        context = self._context(move, user, T2 + timedelta(days=4))
        assert ("Agreed instead (their press, 8 Mar): easier running, no hard sessions — why: poor sleep and a cold; "
                "they want to enjoy it.") in context and "Look again: Mon 23 Mar." in context
        assert "due to be looked at again" not in context

    def test_on_the_day_it_is_due_the_coach_is_told_to_raise_it(self, app):
        move, decisions, user, _ = app
        _press(decisions, user, "store", _propose(move, user, plan=EASIER))
        assert "It is due to be looked at again — raise it." in self._context(
            move, user, datetime(2026, 3, 23, 9, 0, tzinfo=timezone.utc))

    def test_a_later_agreement_replaces_it(self, app):
        move, decisions, user, _ = app
        _press(decisions, user, "store", _propose(move, user, plan=EASIER))
        back = {"direction": {"what": "back to the full plan", "why": "slept well all week"}}
        _press(decisions, user, "store", _propose(move, user, plan=back, at=T3), at=T3 + timedelta(minutes=1))
        context = self._context(move, user, T3 + timedelta(days=1))
        assert "Agreed instead (their press, 8 Mar): back to the full plan" in context and "easier running" not in context

    def test_change_it_stores_nothing(self, app):
        move, decisions, user, _ = app
        _press(decisions, user, "change", _propose(move, user, plan=EASIER))
        assert (move.get_plan(user) is None or not (move.get_plan(user).plan.get('direction') or move.get_plan(user).plan.get('week'))) and "AGREED" not in self._context(move, user, T3)
        assert move.open_proposals(user) == []

    @pytest.mark.parametrize("direction, why", [
        ({"why": "tired"}, 'a direction needs "destination"'),
        ({"runs": "4 a week: 1 quality, 2 easy, 1 long"}, "the block is a destination, not a plan of sessions"),
        ({"what": "easier", "revisit": "after the holiday"}, "revisit needs a real date"),
        ("easier running", 'a direction is an object'),
    ])
    def test_a_direction_that_cannot_be_held_as_shown_is_refused(self, app, direction, why):
        move, _, user, _ = app
        result = handle_move_update(user, {"what": "plan", "plan": {"direction": direction}}, T1, move_service=move)
        assert result.status is Status.FAILED and why in result
        assert move.open_proposal(user) is None

    def test_a_direction_alone_cannot_replace_the_week(self, app):
        """Approving "take it easier" emptied the stored week: the card said it
        replaced the week, not that every session would go."""
        move, _, user, _ = app
        move.save_plan(user, plan=WEEK)
        result = handle_move_update(user, {"what": "plan", "plan": EASIER, "replace_week": True}, T1, move_service=move)
        assert result.status is Status.FAILED and "a direction alone cannot replace the week" in result
        assert move.open_proposal(user) is None
        assert len(_stored(move, user)) == len(WEEK["week"])

    def test_a_week_and_an_agreement_wait_side_by_side(self, app):
        """One open proposal for everything: a new agreement withdrew the week
        that was waiting, and its button stopped working."""
        move, decisions, user, _ = app
        week = _propose(move, user, plan=WEEK)
        agreement = _propose(move, user, plan=EASIER, at=T2)
        assert {p.kind: p.id for p in move.open_proposals(user)} == {"week": week.id, "direction": agreement.id}
        assert move.proposal_status(user, week.id) == "open"
        assert [d.ref for d in decisions.waiting(user)] == [week.id, agreement.id]

    @pytest.mark.parametrize("first, second", [("week", "direction"), ("direction", "week")])
    def test_they_can_be_approved_in_either_order_and_neither_touches_the_other(self, app, first, second):
        move, decisions, user, _ = app
        held = {"week": _propose(move, user, plan=WEEK), "direction": _propose(move, user, plan=EASIER, at=T2)}
        assert _press(decisions, user, "store", held[first], at=T3).startswith("Stored, exactly as shown")
        assert move.proposal_status(user, held[second].id) == "open"           # still theirs to press
        assert _press(decisions, user, "store", held[second], at=T3 + timedelta(minutes=1)).startswith("Stored")
        stored = move.get_plan(user).plan
        assert stored["week"] == WEEK["week"]
        assert stored["direction"]["what"] == "easier running, no hard sessions"
        assert move.open_proposals(user) == []

    def test_declining_one_leaves_the_other_waiting(self, app):
        move, decisions, user, _ = app
        week = _propose(move, user, plan=WEEK)
        agreement = _propose(move, user, plan=EASIER, at=T2)
        _press(decisions, user, "change", agreement, at=T3)
        assert [p.id for p in move.open_proposals(user)] == [week.id]

    def test_a_new_one_replaces_only_its_own_kind(self, app):
        move, _, user, _ = app
        week = _propose(move, user, plan=WEEK)
        first = _propose(move, user, plan=EASIER, at=T2)
        second = _propose(move, user, plan={"direction": {"what": "two easy weeks"}}, at=T3)
        assert move.proposal_status(user, first.id) == "superseded"
        assert {p.id for p in move.open_proposals(user)} == {week.id, second.id}

    def test_a_week_sent_with_a_direction_becomes_two_records(self, app):
        """Approving an approach must never approve a schedule with it."""
        move, decisions, user, _ = app
        result = handle_move_update(user, {"what": "plan", "plan": {**WEEK, **EASIER}, "reasoning": WHY}, T1, move_service=move)
        assert result.beside is not None                                         # the reply goes beside the card
        assert "SEPARATE message" in result
        week, agreement = move.open_proposals(user)
        assert (week.kind, "direction" in week.plan) == ("week", False)
        assert (agreement.kind, agreement.plan.get("week")) == ("direction", None)
        _press(decisions, user, "store", agreement)
        assert _stored(move, user) == []                                         # the week was not approved with it

    def test_agreeing_an_approach_leaves_the_schedule_as_it_was(self, app):
        move, decisions, user, _ = app
        move.save_plan(user, plan=WEEK)
        held = _propose(move, user, plan=EASIER)
        assert "replaces the whole stored week" not in render_proposal(held)
        _press(decisions, user, "store", held)
        assert _stored(move, user) == WEEK["week"]


class TestThePressSendsTheRunsToTheWatch:
    """docs/COACHING.md — click go. Their press on a week puts its RUNS on the
    watch in the same press: runs only (strength is their trainer's, rest is
    rest), from today on, as simple timed or open runs Python can stand
    behind. The week is stored whatever the watch says; the record says which
    days went and which did not."""

    class _Port:
        def __init__(self, *, down: bool = False) -> None:
            self.library, self.scheduled, self._n, self.down = {}, {}, 0, down

        def push_workout(self, user_id, workout_json):
            if self.down:
                raise ConnectionError("garmin down")
            self._n += 1
            self.library[f"w{self._n}"] = workout_json
            return f"w{self._n}"

        def schedule_workout(self, user_id, workout_id, on_date):
            self.scheduled[workout_id] = on_date

        def list_workouts(self, user_id, *, limit=30):
            return [{"workoutId": k, "workoutName": v.get("workoutName")} for k, v in self.library.items()]

        def delete_workout(self, user_id, workout_id):
            self.library.pop(workout_id, None)
            self.scheduled.pop(workout_id, None)

    MIXED = {"week": [*WEEK["week"],
                      {"date": "2026-03-10", "type": "strength", "detail": "with the trainer"},
                      {"date": "2026-03-12", "type": "rest", "detail": ""}]}

    def _app(self, pg_database, pg_user, port):
        move = MoveService(PostgresMoveRepository(pg_database, TZ), _Goals(), TZ, garmin_push=port)
        return move, PlanDecisions(move, action_log=lambda uid: PostgresActionLog(pg_database, uid))

    def test_the_runs_go_to_the_watch_and_strength_and_rest_do_not(self, pg_database, pg_user):
        from datetime import date
        port = self._Port()
        move, decisions = self._app(pg_database, pg_user, port)
        held = _propose(move, pg_user, plan=self.MIXED)
        text = _press(decisions, pg_user, "store", held)
        assert text.startswith("Stored, exactly as shown:")
        assert sorted(port.scheduled.values()) == [date(2026, 3, 9), date(2026, 3, 11), date(2026, 3, 13), date(2026, 3, 15)]
        assert {w["workoutName"] for w in port.library.values()} == {
            "Easy run 30min", "Intervals run", "Easy run 35min", "Long run 90min"}
        assert ("On your watch: Mon 9 Mar Easy run 30min · Wed 11 Mar Intervals run · "
                "Fri 13 Mar Easy run 35min · Sun 15 Mar Long run 90min") in text
        assert len(_stored(move, pg_user)) == 6

    def test_past_days_are_not_scheduled(self, pg_database, pg_user):
        from datetime import date
        port = self._Port()
        move, decisions = self._app(pg_database, pg_user, port)
        held = _propose(move, pg_user)
        _press(decisions, pg_user, "store", held, at=datetime(2026, 3, 12, 8, 0, tzinfo=timezone.utc))   # Thursday
        assert sorted(port.scheduled.values()) == [date(2026, 3, 13), date(2026, 3, 15)]

    def test_the_watch_being_down_does_not_stop_the_store_and_the_record_says_so(self, pg_database, pg_user):
        move, decisions = self._app(pg_database, pg_user, self._Port(down=True))
        held = _propose(move, pg_user)
        pressed = decisions.decide(pg_user, f"plan:store:{held.id}", T2)
        assert pressed.text.startswith("Stored, exactly as shown:")
        assert "Not on your watch: Mon 9 Mar (garmin down)" in pressed.text
        assert not pressed.buttons_stay                                   # the week IS stored; nothing to press again
        assert len(_stored(move, pg_user)) == 4
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT status FROM action_log WHERE user_id = %s AND tool = 'plan_decision'", (pg_user,))
            assert [row[0] for row in cur.fetchall()] == ["partial"]

    def test_the_card_says_so_only_when_a_watch_is_wired(self, app, pg_database, pg_user):
        move, decisions, user, _ = app                                     # no watch
        held = _propose(move, user)
        (card,) = decisions.waiting(user)
        assert "watch" not in card.text
        _, with_watch = self._app(pg_database, pg_user, self._Port())
        (card,) = with_watch.waiting(user)
        assert card.text.splitlines()[-1] == "(Store this sends the runs to your watch.)"
        assert held.id == card.ref

    @pytest.mark.parametrize("kind, detail, step", [
        ("easy", "30min conversational", {"kind": "run", "duration": "30min", "note": "30min conversational"}),
        ("long", "10km easy", {"kind": "run", "distance": "10km", "note": "10km easy"}),
        ("intervals", "4x4min hard, 2min jog", {"kind": "run", "note": "4x4min hard, 2min jog"}),
        ("tempo", "20min at threshold", {"kind": "run", "note": "20min at threshold"}),
        ("easy", "20min, then 10min of strides", {"kind": "run", "note": "20min, then 10min of strides"}),
        ("easy", "", {"kind": "run"}),
    ])
    def test_the_run_is_timed_only_when_the_detail_names_one_figure(self, kind, detail, step):
        from trellis.domain_move_service import build_garmin_workout, run_spec
        spec = run_spec(kind, detail)
        assert spec["steps"] == [step]
        build_garmin_workout(spec)                                         # valid by construction

    STEPS = {"week": [
        {"date": "2026-03-09", "type": "easy", "detail": "flat route",
         "steps": [{"kind": "run", "duration": "40min", "hr": "135-150"}]},
        {"date": "2026-03-11", "type": "intervals", "detail": "swap for rest if the cold goes chesty",
         "steps": [{"kind": "warmup", "duration": "12min"},
                   {"kind": "repeat", "times": 6, "steps": [{"kind": "interval", "distance": "400m", "pace": "6:10-6:30"},
                                                            {"kind": "recovery", "duration": "90s"}]},
                   {"kind": "cooldown", "duration": "8min"}]},
        {"date": "2026-03-13", "type": "easy", "detail": "rolling if you fancy it"},                 # no steps, no figure: goes open
        {"date": "2026-03-15", "type": "long", "steps": [{"kind": "run", "distance": "10km", "hr": "135-152"}]},
    ]}

    def test_the_steps_are_on_the_card_and_go_to_the_watch_as_written(self, pg_database, pg_user):
        """18 Oct 2026: the coach wrote '6 x 400m … 90 seconds easy between' and
        'Long easy run, 10km … about 75 minutes'; the watch got two open runs.
        The run IS its steps: shown on the card, pushed as written."""
        port = self._Port()
        move, decisions = self._app(pg_database, pg_user, port)
        held = _propose(move, pg_user, plan=self.STEPS)
        (card,) = decisions.waiting(pg_user)
        assert "• Mon 9 Mar — easy: 40 min HR 135-150 — flat route" in card.text
        assert "• Wed 11 Mar — intervals: 12 min easy · 6 × (400m at 6:10-6:30/km, 90 s jog) · 8 min easy — swap for rest" in card.text
        assert "• Sun 15 Mar — long: 10km HR 135-152" in card.text
        text = _press(decisions, pg_user, "store", held)
        by_name = {v["workoutName"]: v for v in port.library.values()}
        assert len(by_name["Intervals run"]["workoutSegments"][0]["workoutSteps"]) == 3           # warm-up, the repeat, cool-down
        assert "Went as open runs (no steps were written): Fri 13 Mar easy. Ask me to push them with steps." in text

    def test_steps_the_watch_cannot_hold_are_refused_when_the_week_is_held(self, app):
        move, _, user, _ = app
        bad = {"week": [{"date": "2026-03-09", "type": "easy", "steps": [{"kind": "run", "duration": "forty minutes"}]}]}
        result = handle_move_update(user, {"what": "plan", "plan": bad, "reasoning": WHY}, T1, move_service=move)
        assert result.status is Status.FAILED and "2026-03-09 easy: the steps can't go on the watch" in result
        assert move.open_proposals(user) == []

    def test_one_trellis_workout_per_day_whatever_its_name(self, pg_database, pg_user):
        from datetime import date
        port = self._Port()
        move, _ = self._app(pg_database, pg_user, port)
        move.push_workout_to_watch(pg_user, {"name": "Intervals run", "steps": [{"kind": "run"}]}, date(2026, 3, 11))
        move.push_workout_to_watch(pg_user, {"name": "6x400m intervals", "steps": [{"kind": "run", "duration": "40min"}]}, date(2026, 3, 11))
        assert [v["workoutName"] for v in port.library.values()] == ["6x400m intervals"]           # the plain one is gone
        assert list(port.scheduled.values()) == [date(2026, 3, 11)]

    def test_a_workout_they_deleted_by_hand_is_forgotten_not_replaced(self, pg_database, pg_user):
        from datetime import date
        port = self._Port()
        move, _ = self._app(pg_database, pg_user, port)
        move.push_workout_to_watch(pg_user, {"name": "Easy run", "steps": [{"kind": "run", "duration": "30min"}]}, date(2026, 3, 9))
        port.library.clear(); port.scheduled.clear()                                                # deleted in Garmin by hand
        pushed = move.push_workout_to_watch(pg_user, {"name": "Easy run", "steps": [{"kind": "run", "duration": "35min"}]}, date(2026, 3, 9))
        assert pushed.replaced is False and len(port.library) == 1

    def test_the_name_is_short_and_the_detail_is_the_note(self):
        from trellis.domain_move_service import run_spec
        long_detail = "Long run, ~7.7km easy pace, HR under 155 — the step-up resumes after Christmas"
        spec = run_spec("long", long_detail)
        assert spec["name"] == "Long run 7.7km" and spec["steps"][0]["note"] == long_detail
        assert run_spec("easy", "30min conversational")["name"] == "Easy run 30min"
        assert run_spec("intervals", "4x4min hard")["name"] == "Intervals run"
        assert run_spec("easy", "")["name"] == "Easy run"
