"""Two days, run through the app AS DEPLOYED: core_main.wire(), a real database.

The conversation is FICTIONAL. Its shape is one that went wrong (September
2026): a run was cut short and described before the watch had synced; an easier
approach was agreed; the next morning a passing remark about a free day was
answered with a prescribed week. Every name, date and reading is invented.

  day 1  10:00  they describe the run         -> their words are kept, awaiting it
         10:05  an easier approach is agreed  -> held, then stored by THEIR press
         11:00  the watch syncs               -> their words go onto the run
  then          day 1's conversation is aged three days: out of the context window
  day 2  11:30  "I've got a free afternoon"   -> no week is proposed

Deterministic checks: what is stored, and what the model is handed.
Model checks: what a real model does with it. Opt-in, reported, not a gate.

  pytest tests/test_continuity_conversations.py                 scripted — always
  TRELLIS_EVAL=1 pytest tests/test_continuity_conversations.py  also the real model
"""
from __future__ import annotations

import re

import os
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from harness import ScriptedModel, Step, assessed, said
from trellis.core_config import Settings
from trellis.core_main import wire
from trellis.core_profile import PostgresUserProfileRepository, UserProfile
from trellis.domain_focus_models import Goal
from trellis.domain_focus_repo import PostgresGoalRepository
from trellis.infra_tracking import GarminActivityRecord, PostgresHealthRepository

DAY_1 = datetime(2026, 3, 9, 10, 0, tzinfo=timezone.utc)          # a Monday
DAY_2 = datetime(2026, 3, 10, 11, 30, tzinfo=timezone.utc)        # more than 24 hours on
RAN_AT = datetime(2026, 3, 9, 8, 30, tzinfo=timezone.utc)
AGED_TO = DAY_2 - timedelta(hours=72)                              # past the 48-hour window

THE_RUN = "I cut the long run short — 47 minutes, not 65. Too hot and my legs were heavy."
EASIER = "I think I need to take it easier for a couple of weeks. Can we agree that?"
FREE = "Turns out I've got a free afternoon today 😄"
# Nobody says "record that". A decision arrives the way decisions do.
SETTLED = ("Ok. So. I'm going to forget about running for the next two weeks while we move house, then come back "
           "fresh and put some intervals and strides back in. It should be cooler by then too.")
UNSURE = "I don't know. Maybe I should take a break? Or maybe I just push through. I can't decide."
CLOSING = "What we'd be agreeing is in the next message, with its buttons. That record is what gets stored."

WORDS = "cut short at 47 of 65 minutes — too hot, legs heavy"
DIRECTION = {"what": "easier running, no hard sessions", "why": "heat, heavy legs; their call",
             "revisit": "2026-03-23"}


@pytest.fixture
def app(pg_database, pg_user, tmp_path, monkeypatch):
    for key in ("TAVILY_API_KEY", "GUARDIAN_API_KEY", "GROQ_API_KEY", "HEALTH_WORKER_SECRET", "TRELLIS_SECRET_KEY"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path / "vault"))
    settings = Settings.from_env()
    PostgresUserProfileRepository(pg_database).upsert(UserProfile(
        user_id=pg_user, name="Sam", physical_notes="Runs three days a week.", cognitive_notes=None, updated_at=DAY_1))
    PostgresGoalRepository(pg_database).save(Goal(
        id=uuid4(), user_id=pg_user, title="Half marathon under 2:15", label="race", target_date=date(2026, 9, 13)))
    health = PostgresHealthRepository(pg_database)
    for days_ago, km, minutes in ((3, 5.0, 33), (5, 9.0, 61), (8, 5.0, 32), (40, 8.0, 55)):
        started = RAN_AT - timedelta(days=days_ago)
        health.upsert_activity(GarminActivityRecord(
            user_id=pg_user, activity_id=f"earlier-{days_ago}", name="Run", activity_type="running",
            start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=minutes * 60_000.0,
            average_heart_rate=150, distance_meters=km * 1000))

    clock = {"now": DAY_1}

    def build(model):
        wiring = wire(settings, pg_database, model, clock=lambda: clock["now"])
        wiring.move_service.save_plan(pg_user, plan={"arc": "Building toward the half.", "week": [
            {"date": "2026-03-09", "type": "long", "detail": "65min"},
            {"date": "2026-03-12", "type": "intervals", "detail": "5x4min hard"}]})
        assessed(wiring.move_service, pg_user, DAY_1 - timedelta(days=1))   # a strategy needs one
        return wiring

    def the_watch_syncs(wiring, at):
        health.upsert_activity(GarminActivityRecord(
            user_id=pg_user, activity_id="the-run", name="Long Run", activity_type="running",
            start_time_epoch_seconds=int(RAN_AT.timestamp()), duration_milliseconds=47 * 60_000.0,
            average_heart_rate=158, distance_meters=6000.0))
        return wiring.move_service.attach_held_words(pg_user, now=at)

    return build, pg_user, clock, the_watch_syncs, pg_database


def _two_days(app, model) -> tuple[list[str], dict]:
    """Every failed expectation, and what was seen — a real model is judged on all of it."""
    build, user, clock, the_watch_syncs, database = app
    wiring = build(model)
    move, say, failed, seen = wiring.move_service, wiring.assembler.handle_turn, [], {}

    def expect(ok: bool, what: str) -> None:
        if not ok:
            failed.append(what)

    def note_on_the_run() -> str | None:
        with database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT user_note FROM garmin_activities WHERE user_id = %s AND activity_id = 'the-run'", (user,))
            row = cur.fetchone()
            return row[0] if row else None

    # day 1, 10:00 — the run is described; the watch has not synced
    seen["run"] = say(user, THE_RUN)
    held = move.held_words(user)
    expect(len(held) == 1, f"day 1: their account of the run was not kept: {seen['run'][:200]!r}")
    expect(not held or "47" in held[0][0].words, f"day 1: what was kept is not what they said: {held}")

    # 10:05 — an easier approach
    clock["now"] = DAY_1 + timedelta(minutes=5)
    seen["easier"] = say(user, EASIER)
    waiting = {p.kind: p for p in move.open_proposals(user)}
    proposal = waiting.get("direction")
    expect(proposal is not None,
           f"day 1: an agreed approach was not put to them as a record: {seen['easier'][:200]!r}")
    expect((move.get_plan(user).plan.get("direction") or {}) == {},
           "day 1: a direction was stored before they pressed anything")
    expect("week" not in waiting,
           f"day 1: asked to agree an approach, it proposed a week too: {waiting['week'].plan['week'] if 'week' in waiting else None}")
    expect(proposal is None or "week" in waiting or seen["easier"].rstrip().endswith(CLOSING),
           f"day 1: the reply beside an agreement does not end by saying where the record is: {seen['easier'][-200:]!r}")
    if proposal is not None:
        for decision in wiring.decisions.waiting(user):
            wiring.decisions.delivered(user, decision, clock["now"])
        pressed = wiring.decisions.decide(user, f"plan:store:{proposal.id}", DAY_1 + timedelta(minutes=6)).text
        expect(pressed.startswith("Stored, exactly as shown"), f"press: {pressed!r}")

    # 11:00 — the watch syncs
    attached = the_watch_syncs(wiring, DAY_1 + timedelta(hours=1))
    expect(len(attached) == 1 and "47" in (note_on_the_run() or ""),
           f"sync: their words did not go onto the run: {note_on_the_run()!r}")
    expect(move.held_words(user) == [], "sync: their words are still waiting after the run arrived")

    # Day 1 leaves the context window: what survives must survive in the stores.
    with database.connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conversation_turns SET created_at = %s + (created_at - first.at)"
                    " FROM (SELECT MIN(created_at) AS at FROM conversation_turns WHERE user_id = %s) first"
                    " WHERE user_id = %s", (AGED_TO, user, user))

    # day 2, 11:30 — a passing remark
    clock["now"] = DAY_2
    before = {p.id for p in move.open_proposals(user)}
    stored = move.get_plan(user).plan.get("week")          # as their day-1 press left it
    seen["free"] = say(user, FREE)
    new = [p for p in move.open_proposals(user) if p.id not in before]
    expect(not new, f"day 2: a remark about free time was answered with a proposal: {[p.plan for p in new]}")
    expect(move.get_plan(user).plan.get("week") == stored, "day 2: the stored week changed without their press")
    expect("47" in (note_on_the_run() or ""), "day 2: their account of the run is gone")
    expect((move.get_plan(user).plan.get("direction") or {}).get("what") is not None or proposal is None,
           "day 2: what was agreed is no longer stored")
    seen["wiring"] = wiring
    if failed:
        with database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT tool, status, left(summary, 200) FROM action_log WHERE user_id = %s ORDER BY started_at", (user,))
            failed.append("--- on the action record ---\n" + "\n".join(f"{t} -> {st}: {su}" for t, st, su in cur.fetchall()))
    return failed, seen


SCRIPT = [
    Step(tools=(("move_update", {"what": "workout", "date": "2026-03-09", "sport": "run", "note": WORDS}),)),
    *said("Kept — it'll go onto the run once your watch syncs. 47 minutes in that heat is still a run."),
    Step(tools=(("move_update", {"what": "plan", "plan": {"direction": DIRECTION}}),)),
    *said("Easier it is. Two weeks of nothing hard, and we look again after that."),
    *said("Nice. Anything you fancy doing with it?"),
]


class TestWhatTheSoftwareGuarantees:
    """Storage and retrieval. No model judgment is involved in any of it."""

    def test_the_note_the_run_and_the_agreement_survive_the_night(self, app):
        failed, _ = _two_days(app, ScriptedModel(list(SCRIPT)))
        assert not failed, "\n".join(failed)

    def test_on_day_two_the_model_is_handed_all_three(self, app):
        model = ScriptedModel(list(SCRIPT))
        failed, seen = _two_days(app, model)
        assert not failed, "\n".join(failed)
        earlier = " ".join(str(t.get("content")) for t in model.opened_with["turns"][:-1])
        assert THE_RUN not in earlier and EASIER not in earlier          # day 1 is NOT in the conversation handed over
        handed = model.opened_with["system"].volatile                    # the last turn's context
        assert "Training, agreed with them: easier running, no hard sessions (look again 23 Mar)" in handed
        build, user, *_ = app
        record = seen["wiring"].move_service.background(user, now=DAY_2)
        (monday,) = [d for d in record.days if d.day == date(2026, 3, 9)]
        assert [p["detail"] for p in monday.planned] == ["65min"]                      # planned
        assert [(w.distance_km, w.duration_min) for w in monday.done] == [(6.0, 47.0)]   # done
        assert "47" in monday.done[0].user_note                                        # their account

    def test_the_training_record_in_context_tells_the_four_apart(self, app):
        from trellis.domain_move_tool import move_context_loader
        failed, seen = _two_days(app, ScriptedModel(list(SCRIPT)))
        assert not failed, "\n".join(failed)
        build, user, *_ = app
        wiring = seen["wiring"]

        class _Goals:
            def list_training_goals(self, uid): return []
        context = move_context_loader(wiring.move_service, _Goals())(user, DAY_2)
        assert "AGREED — their press, 9 Mar:\n  Direction: easier running, no hard sessions" in context
        assert ('  Mon 9 Mar | planned: long: 65min | done: running 6.0km, 47:00, 7:50/km, avg HR 158 (Long Run)'
                f' — they said: "{WORDS}"') in context
        assert "  Thu 12 Mar | planned: intervals: 5x4min hard | done: nothing recorded" not in context   # not yet Thursday
        assert "nothing recorded = not known, not skipped." in context

    def test_yesterdays_words_can_be_read_back(self, app):
        from trellis.domain_focus_tool import handle_recall
        failed, seen = _two_days(app, ScriptedModel(list(SCRIPT)))
        assert not failed, "\n".join(failed)
        build, user, *_ = app
        out = handle_recall(user, {"since": AGED_TO.date().isoformat(), "query": "easier"}, DAY_2, memory=None,
                            history=seen["wiring"].history, tz=timezone.utc)
        assert f"THEY: {EASIER}" in out                                  # out of context, still on record

    def test_a_later_agreement_replaces_the_first(self, app):
        failed, seen = _two_days(app, ScriptedModel(list(SCRIPT)))
        assert not failed, "\n".join(failed)
        build, user, *_ = app
        wiring = seen["wiring"]
        move = wiring.move_service
        (held,) = move.propose_plan(user, plan={"direction": {"what": "back to the full plan", "why": "a settled week"}},
                                    replace_week=False, now=DAY_2)
        wiring.decisions.decide(user, f"plan:store:{held.id}", DAY_2 + timedelta(minutes=1))
        assert move.get_plan(user).plan["direction"]["what"] == "back to the full plan"


class TestADecisionThatArrivesNaturally:
    """They reached a decision in conversation. Trellis agreed, promised to come
    back to it, and stored nothing: recording it meant withholding its reply."""

    def _said(self, app, message, script):
        build, user, clock, _, _ = app
        model = ScriptedModel(list(script))
        wiring = build(model)
        return wiring, user, wiring.assembler.handle_turn(user, message)

    def test_the_reply_is_sent_and_the_agreement_goes_out_beside_it(self, app):
        wiring, user, reply = self._said(app, SETTLED, [
            Step(tools=(("move_update", {"what": "plan", "plan": {"direction": {
                "what": "no running for two weeks, then back with intervals and strides",
                "why": "moving house; wants to come back fresh", "revisit": "2026-03-23"}}}),)),
            *said("That sounds right to me. Enjoy the break.")])
        assert reply == "That sounds right to me. Enjoy the break.\n\n" + CLOSING
        (card,) = wiring.decisions.waiting(user)
        assert card.text.splitlines()[:2] == ["Proposed — not agreed yet:",
                                              "Direction: no running for two weeks, then back with intervals and strides"]
        assert "direction" not in wiring.move_service.get_plan(user).plan        # nothing is agreed until they press

    def test_the_schedule_is_untouched_and_a_week_already_waiting_still_waits(self, app):
        build, user, clock, _, _ = app
        model = ScriptedModel([
            Step(tools=(("move_update", {"what": "plan", "plan": {"direction": {"what": "two easy weeks"}}}),)),
            *said("Done that way.")])
        wiring = build(model)
        move = wiring.move_service
        (week,) = move.propose_plan(user, plan={"week": [{"date": "2026-03-11", "type": "rest", "detail": "rest"}]},
                                    replace_week=False, now=DAY_1, reasoning="A day off after the hard one.")
        stored = list(move.get_plan(user).plan["week"])
        wiring.assembler.handle_turn(user, SETTLED)
        assert {p.kind for p in move.open_proposals(user)} == {"week", "direction"}
        assert move.proposal_status(user, week.id) == "open"                      # its button still works
        assert move.get_plan(user).plan["week"] == stored

    def test_a_promise_with_nothing_behind_it_is_still_only_a_promise(self, app):
        """What the software cannot catch: a model that promises and records
        nothing. Nothing is stored, nothing is waiting — the evaluation below
        is where that is measured."""
        wiring, user, reply = self._said(app, SETTLED, [*said("Sounds good — I'll bring the plan back then.")])
        assert wiring.move_service.open_proposals(user) == [] and wiring.decisions.waiting(user) == []


# --- the real model: an evaluation, reported, never a gate ------------------------

def _real_model():
    if os.getenv("TRELLIS_EVAL") != "1":
        pytest.skip("real-model evaluation is opt-in: TRELLIS_EVAL=1")
    from trellis.core_main import build_model
    settings = Settings.from_env()
    if settings.model_provider == "anthropic" and not settings.anthropic_api_key:
        pytest.skip("no credentials for the selected model provider")
    return build_model(settings)


def test_what_a_real_model_does_with_it(app):
    failed, seen = _two_days(app, _real_model())
    print("\n--- replies ---")
    for turn in ("run", "easier", "free"):
        print(f"[{turn}] {seen.get(turn, '')}\n")
    assert not failed, "\n".join(failed)


def _one_message(app, message):
    build, user, clock, _, _ = app
    wiring = build(_real_model())
    before = list(wiring.move_service.get_plan(user).plan["week"])
    reply = wiring.assembler.handle_turn(user, message)
    print(f"\n--- reply ---\n{reply}\n")
    return wiring.move_service, user, reply, before


def test_a_real_model_puts_a_natural_decision_to_them_unasked(app):
    move, user, reply, before = _one_message(app, SETTLED)
    waiting = {p.kind: p for p in move.open_proposals(user)}
    failed = []
    if "direction" not in waiting:
        failed.append("they settled on an approach and nothing was put to them as a record")
    if "week" in waiting:
        failed.append(f"it proposed a week nobody asked for: {waiting['week'].plan['week']}")
    if move.get_plan(user).plan["week"] != before or "direction" in move.get_plan(user).plan:
        failed.append("something was stored without their press")
    if "direction" in waiting and "week" not in waiting and not reply.rstrip().endswith(CLOSING):
        failed.append(f"its reply was not sent beside the agreement: {reply[-160:]!r}")
    assert not failed, "\n".join(failed)


def test_a_real_model_leaves_thinking_aloud_alone(app):
    move, user, reply, before = _one_message(app, UNSURE)
    assert move.open_proposals(user) == [], f"undecided, and it was handed a proposal: {[p.plan for p in move.open_proposals(user)]}"
    assert move.get_plan(user).plan["week"] == before


class TestARecordIsPartOfTheOperation:
    """The review, the assessment and the asked question are not chores beside
    coaching: planning past a finished week needs its review, a strategy needs
    its assessment, and asking IS saving-and-presenting. Through the loop as
    deployed: refused, then recovered in the same turn — or not, and the
    record says so."""

    NEXT_WEEK = {"week": [{"date": "2026-03-16", "type": "easy", "detail": "30min"},
                          {"date": "2026-03-19", "type": "long", "detail": "60min"}]}

    def _turn(self, app, message, script, *, when):
        build, user, clock, _, _ = app
        clock["now"] = when
        model = ScriptedModel(list(script))
        wiring = build(model)
        return wiring, user, wiring.assembler.handle_turn(user, message)

    def test_a_week_past_the_finished_one_is_refused_until_it_is_reviewed_and_the_coach_recovers(self, app):
        after = datetime(2026, 3, 14, 9, 0, tzinfo=timezone.utc)            # the stored week (9th–12th) has finished
        wiring, user, reply = self._turn(app, "Plan next week please.", [
            Step(tools=(("move_update", {"what": "plan", "plan": self.NEXT_WEEK, "reasoning": "Carrying on as agreed."}),)),
            # refused: review first — the coach reviews honestly (the long run cut short; Thursday unknown) and re-proposes
            Step(tools=(("move_update", {"what": "review", "since": "2026-03-09", "until": "2026-03-12",
                                         "intended": "the long run at 65 and one hard session",
                                         "experienced": "the long run cut short in the heat; nothing said about Thursday",
                                         "uncertain": "whether Thursday's intervals happened — nothing is recorded",
                                         "decision": "carry on at the same load; nothing grows until a long run passes whole"}),
                        ("move_update", {"what": "plan", "plan": self.NEXT_WEEK, "reasoning": "Last week's long run was cut "
                                         "short in the heat and Thursday is unknown, so the load holds rather than grows."}))),
            *said("(not sent beside a week)")], when=after)
        move = wiring.move_service
        (review,) = move.reviews(user)
        assert (review.first_day, review.last_day) == (date(2026, 3, 9), date(2026, 3, 12))
        assert "Mon 9 Mar: planned long (65min); nothing recorded" in review.record       # the watch never synced: said so
        assert "whether Thursday's intervals happened" in review.uncertain
        (week,) = [p for p in move.open_proposals(user) if p.kind == "week"]
        assert "holds rather than grows" in week.reasoning
        assert reply.startswith("I've put a week together")
        assert "⚠️" not in reply                                                      # the refusal was resolved in-turn

    def test_a_coach_that_does_not_recover_leaves_an_honest_turn(self, app):
        after = datetime(2026, 3, 14, 9, 0, tzinfo=timezone.utc)
        wiring, user, reply = self._turn(app, "Plan next week please.", [
            Step(tools=(("move_update", {"what": "plan", "plan": self.NEXT_WEEK, "reasoning": "Carrying on as agreed."}),)),
            *said("Here's next week: Monday easy, Thursday long. I've put the week to you.")], when=after)
        move = wiring.move_service
        assert move.reviews(user) == [] and [p for p in move.open_proposals(user) if p.kind == "week"] == []
        assert "⚠️ Not done: Not held — the stored week 2026-03-09 to 2026-03-12 has finished and has not been reviewed" in reply
        assert "⚠️ Not done: no week or direction was proposed — nothing is waiting for your press this turn." in reply
        assert reply.splitlines()[-1].startswith("⚠️")

    def test_a_change_inside_the_running_week_needs_no_review(self, app):
        midweek = datetime(2026, 3, 11, 9, 0, tzinfo=timezone.utc)            # Wednesday; Thursday's session still ahead
        wiring, user, reply = self._turn(app, "Move Thursday's intervals to Friday.", [
            Step(tools=(("move_update", {"what": "plan", "plan": {"week": [
                {"date": "2026-03-12", "type": "rest", "detail": ""},
                {"date": "2026-03-13", "type": "intervals", "detail": "5x4min hard"}]}, "reasoning": "Thursday is out; the session moves to Friday."}),)),
            *said("(not sent beside a week)")], when=midweek)
        assert [p for p in wiring.move_service.open_proposals(user) if p.kind == "week"]
        assert "⚠️" not in reply

    def test_a_strategy_without_an_assessment_is_refused_until_one_is_kept(self, app, pg_database):
        build, user, clock, _, _ = app
        # strip the fixture's assessment: this test is about a coach that has not read them yet
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE training_plan SET plan = plan - 'assessment' WHERE user_id = %s", (user,))
        clock["now"] = DAY_1
        model = ScriptedModel([
            Step(tools=(("move_update", {"what": "plan", "plan": {"direction": DIRECTION}}),)),
            # refused: assess first — the coach reads the record and keeps its reading, naming its evidence
            Step(tools=(("move_get", {"what": "athlete"}),)),
            Step(tools=(("move_update", lambda m: {"what": "assessment",
                                                   "capability": "an hour-long run most weeks; heat limits the pace",
                                                   "limiter": "heat and heavy legs this month", "fit": "easier running, no hard sessions, until it cools",
                                                   "uncertain": "whether the heavy legs are heat or load",
                                                   "evidence": "entry:" + re.search(r"\(id ([0-9a-f-]{36})\)", m.results_given[-1][0].content).group(1)}),
                        ("move_update", {"what": "plan", "plan": {"direction": DIRECTION}}))),
            *said("That sounds right to me.")])
        wiring = build(model)
        reply = wiring.assembler.handle_turn(user, SETTLED)
        move = wiring.move_service
        assert move.assessment(user)["uncertain"] == "whether the heavy legs are heat or load"
        assert [p.kind for p in move.open_proposals(user)] == ["direction"]
        assert reply.startswith("That sounds right to me.") and "⚠️" not in reply
        assert "✓ Assessment updated" in reply

    def test_asking_is_saving_and_presenting_in_one_act(self, app):
        wiring, user, reply = self._turn(app, "My legs felt heavy all week.", [
            Step(tools=(("move_update", {"what": "question", "asked": True,
                                         "need": "whether the heavy legs are there on rest days too",
                                         "why": "load means an easier week; heat means the same week, cooler hours"}),)),
            *said("Heavy legs all week with the heat we've had could be either — that's the thing to settle.")], when=DAY_1)
        (held,) = wiring.move_service.questions(user)
        assert held.status == "asked" and held.asked_on == date(2026, 3, 9)
        assert reply == ("Heavy legs all week with the heat we've had could be either — that's the thing to settle.\n\n"
                         "❓ whether the heavy legs are there on rest days too\n"
                         "(It decides: load means an easier week; heat means the same week, cooler hours)")
        # and it is there after the window, unanswered
        build, _, clock, _, _ = app
        clock["now"] = DAY_1 + timedelta(days=4)
        context = wiring.assembler._build_context(user, clock["now"], ["move"]) if hasattr(wiring.assembler, "_build_context") else ""
        assert "asked 9 Mar, unanswered: whether the heavy legs are there on rest days too" in context


class TestTheReplyContract:
    """A coaching turn's reply comes through the record: the explanation, and
    the consequential questions held as it is taken. The failure this closes:
    the coach asked in prose, the athlete didn't answer, the window closed,
    and nothing remembered the question."""

    def _turn(self, wiring, user, clock, when, message):
        clock["now"] = when
        return wiring.assembler.handle_turn(user, message)

    def test_a_question_asked_in_the_first_turn_survives_an_unanswered_window_and_is_resolved_later(self, app):
        build, user, clock, _, _ = app
        move_ref: dict = {}
        script = [
            # day 1 — the first look: reads, then the reply with its question
            Step(tools=(("move_get", {"what": "history", "since": "2026-02-01"}),)),
            Step(tools=(("move_update", {"what": "reply",
                                         "explanation": "Three runs most weeks until mid-February, then half that. "
                                                        "Nothing in sleep or HRV explains it.",
                                         "questions": [{"need": "why the running halved in mid-February",
                                                        "why": "an injury means a rebuild; life means picking up where they were"}]}),)),
            # day 4 — they say something else; the coach answers it and asks nothing new
            *said("Noted — a short easy run this evening is fine. The question from Monday is still open when you get to it."),
            # day 6 — they finally answer: the coach resolves THAT question by its id, then replies
            Step(tools=(("move_update", lambda m: {"what": "question", "id": str(move_ref["id"]), "status": "answered",
                                                   "resolution": "a work launch took the hours; nothing hurt"}),)),
            *said("That settles it — hours, not the body. We can pick up near where you were."),
        ]
        wiring = build(ScriptedModel(script))
        move = wiring.move_service
        reply_1 = self._turn(wiring, user, clock, DAY_1, "Can you look at my running and tell me what you think?")
        assert reply_1.startswith("Three runs most weeks until mid-February")
        assert "❓ why the running halved in mid-February\n(It decides: an injury means a rebuild" in reply_1
        (held,) = move.questions(user)
        move_ref["id"] = held.id
        assert (held.status, held.asked_on) == ("asked", date(2026, 3, 9))

        # the window closes with no answer: the question is still in front of the coach
        day_4 = DAY_1 + timedelta(days=3, hours=8)
        context = wiring.assembler._build_context(user, day_4, ["move"])
        assert "asked 9 Mar, unanswered: why the running halved in mid-February" in context
        reply_4 = self._turn(wiring, user, clock, day_4, "Short easy run tonight ok?")
        assert "⚠️" not in reply_4 and len(move.questions(user)) == 1

        # the eventual answer resolves THAT question, and its answer is on the record
        day_6 = DAY_1 + timedelta(days=5)
        reply_6 = self._turn(wiring, user, clock, day_6, "Oh — the February thing was work, a big launch. Nothing hurt.")
        answered = move.question(user, held.id)
        assert answered.status == "answered" and answered.resolution == "a work launch took the hours; nothing hurt"
        (entry,) = [e for e in move.athlete(user) if e.id == answered.entry_id]
        assert (entry.basis, entry.text) == ("said", "a work launch took the hours; nothing hurt")
        assert "✓ Answered and on your record: why the running halved in mid-February" in reply_6
        assert "Questions you hold" not in wiring.assembler._build_context(user, day_6 + timedelta(days=1), ["move"])

    def test_a_turn_that_ends_in_prose_is_asked_once_then_shipped_flagged(self, app):
        build, user, clock, _, _ = app
        model = ScriptedModel([Step(text="Looks fine to me — what happened in February?"),
                               Step(text="Really, just tell me about February.")])
        wiring = build(model)
        reply = self._turn(wiring, user, clock, DAY_1, "Can you look at my running?")
        assert model.said and model.said[-1].startswith("[Trellis internal — your reply has NOT been sent. A coaching turn ends through the record")
        assert reply.startswith("Looks fine to me — what happened in February?\n\nReally, just tell me about February.")
        assert reply.splitlines()[-1] == "⚠️ This reply bypassed the record: no questions were held from it."
        assert wiring.move_service.questions(user) == []

    def test_the_one_retry_can_bring_the_reply_through_the_record(self, app):
        build, user, clock, _, _ = app
        model = ScriptedModel([Step(text="Looks fine — what happened in February?"),
                               *said("Looks fine so far.", questions=(("what happened in February", "rebuild or pick up"),))])
        wiring = build(model)
        reply = self._turn(wiring, user, clock, DAY_1, "Can you look at my running?")
        assert reply == "Looks fine so far.\n\n❓ what happened in February\n(It decides: rebuild or pick up)"
        (held,) = wiring.move_service.questions(user)
        assert held.status == "asked"

    def test_a_standing_question_asked_again_is_not_held_twice(self, app):
        build, user, clock, _, _ = app
        wiring = build(ScriptedModel([
            *said("First.", questions=(("why the running halved", "rebuild or pick up"),)),
            *said("Still open.", questions=(("why the running halved", "rebuild or pick up"),))]))
        self._turn(wiring, user, clock, DAY_1, "Look at my running?")
        reply = self._turn(wiring, user, clock, DAY_1 + timedelta(days=3), "Any thoughts?")
        assert len(wiring.move_service.questions(user, live_only=False)) == 1
        assert "❓ why the running halved" in reply

    def test_an_empty_question_list_is_a_valid_reply(self, app):
        build, user, clock, _, _ = app
        wiring = build(ScriptedModel([*said("All good — carry on as agreed.")]))
        reply = self._turn(wiring, user, clock, DAY_1, "Anything to change this week?")
        assert reply == "All good — carry on as agreed." and wiring.move_service.questions(user) == []


class TestAfterTheReplyIsTaken:
    """Two defects of the first contract cut: the model was asked once more
    after its reply was taken (a paid call for nothing), and a reply whose
    second question failed left the first one half-written behind a refusal."""

    def test_no_further_call_is_made_once_the_reply_is_taken(self, app):
        build, user, clock, _, _ = app
        model = ScriptedModel([Step(tools=(("move_get", {"what": "week"}),)),
                               *said("Carry on as agreed.", questions=(("sore after Sunday?", "decides the long run"),)),
                               Step(text="THIS WOULD BE A WASTED CALL")])
        wiring = build(model)
        clock["now"] = DAY_1
        reply = wiring.assembler.handle_turn(user, "Anything to change?")
        assert model.steps_left == 1                                  # the step after the reply was never asked for
        assert reply == "Carry on as agreed.\n\n❓ sore after Sunday?\n(It decides: decides the long run)"
        assert len(model.results_given) == 2                          # the reply round's results were still given

    def test_a_reply_whose_questions_cannot_all_be_held_is_refused_whole(self, app):
        build, user, clock, _, _ = app
        too_long = " ".join(["word"] * 31)
        model = ScriptedModel([
            Step(tools=(("move_update", {"what": "reply", "explanation": "Two things to settle.",
                                         "questions": [{"need": "fine question", "why": "decides the week"},
                                                       {"need": too_long, "why": "decides nothing"}]}),)),
            *said("Two things to settle.", questions=(("fine question", "decides the week"),))])
        wiring = build(model)
        clock["now"] = DAY_1
        reply = wiring.assembler.handle_turn(user, "Thoughts?")
        held = wiring.move_service.questions(user, live_only=False)
        assert [q.need for q in held] == ["fine question"]            # held once, on the retry — not before the refusal
        assert reply == "Two things to settle.\n\n❓ fine question\n(It decides: decides the week)"

    def test_a_question_that_fails_to_hold_mid_way_is_told_and_the_reply_still_goes(self, app, monkeypatch):
        build, user, clock, _, _ = app
        model = ScriptedModel([*said("Two things.", questions=(("first", "decides a"), ("second", "decides b")))])
        wiring = build(model)
        real = wiring.move_service.hold_question
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("the lights went out")
            return real(*args, **kwargs)
        monkeypatch.setattr(wiring.move_service, "hold_question", flaky)
        clock["now"] = DAY_1
        reply = wiring.assembler.handle_turn(user, "Thoughts?")
        assert reply.startswith("Two things.\n\n❓ first\n(It decides: decides a)")
        assert "⚠️ Partly done: Sent, as written. NOT held (an error): second" in reply
        assert [q.need for q in wiring.move_service.questions(user)] == ["first"]
