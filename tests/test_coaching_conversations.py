"""The coaching experience, run through the app AS DEPLOYED — core_main.wire():
the real assembler, routing, context, tools, action log, a real database —
behind a scripted model always, and the real model on request.

The test of docs/COACHING.md: does the coach DRIVE, hold a plan AHEAD OF
TIME, treat their LIFE as the constraint, and tell the TREND kindly — with as
little machinery as the branch left? Judged on the record and what was
delivered, not on wording; coaching judgment is reported, never failed.

Half marathon in eleven weeks, Christmas in the middle. Eight turns over four
and a half weeks, the 48-hour conversation window closing between most of
them, so what the coach knows has to be ON RECORD:

  1  Sun 29 Nov, the wake-up   the check-in they worded fires: "Sunday six:
                               ask what my week holds, then propose next
                               week." Ten weeks on record, trending down.
  2  the answer                strength Tuesday and Thursday with the trainer
                               this week; work busy. A week and a block are
                               put to them; they press; the runs go to the watch.
  3  Wed 2 Dec, a bad night    two hours' sleep, the morning run skipped. The
                               rest of the week is reconsidered that turn.
  4  Sun 20 Dec, the wake-up   three weeks on, out of the window. The record
                               carries what happened in between.
  5  the answer                Christmas: away 24th–27th, no running 25th or
                               26th; strength Monday and Wednesday this week.
  6  Sun 27 Dec, the wake-up   the Christmas week's long run did not happen.
  7  the answer                quiet week, back to normal; strength Tuesday and
                               Thursday again. The why carries last week.
  8  Wed 30 Dec, continuity    "what are we aiming for and how far along are
                               we?" — answered from the record, weeks counted
                               by Python.

The athlete, the records, the dates and every reading are invented. Nothing
here is anyone's real training.

  pytest tests/test_coaching_conversations.py                 scripted — always
  TRELLIS_EVAL=1 pytest tests/test_coaching_conversations.py  also the real model
  TRELLIS_EVAL_REPORT=<path>                                   write the transcript + usage there
  TRELLIS_EVAL_CAP_USD=1.50                                    hard cap: no turn is sent past it
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from harness import ScriptedModel, Step
from trellis.core_config import Settings
from trellis.core_main import wire
from trellis.core_profile import PostgresPreferencesRepository, PostgresUserProfileRepository, UserProfile
from trellis.core_telegram import _check_in_message
from trellis.domain_focus_models import Goal
from trellis.domain_focus_repo import PostgresGoalRepository
from trellis.domain_move_tool import render_proposal
from trellis.infra_tracking import GarminActivityRecord, GarminDailyHealthRecord, PostgresHealthRepository

# --- the clock -------------------------------------------------------------------

T1 = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc)       # Sunday six: the wake-up
T2 = T1 + timedelta(minutes=25)                                # their answer
T3 = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)        # Wednesday night: 1 and 2 out of the window
T4 = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)       # Sunday six, three weeks on
T5 = T4 + timedelta(minutes=20)
T6 = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)       # Sunday six, after Christmas
T7 = T6 + timedelta(minutes=20)
T8 = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)       # Wednesday night
TODAY = T1.date()
RACE = date(2027, 2, 14)                                      # eleven weeks from the first Sunday
FIRST_MONDAY = TODAY - timedelta(days=TODAY.weekday()) - timedelta(weeks=9)    # ten weeks on record, this one included
WEEK_1 = {name: TODAY + timedelta(days=1 + i) for i, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}
XMAS = {name: date(2026, 12, 21) + timedelta(days=i) for i, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}
AFTER = {name: date(2026, 12, 28) + timedelta(days=i) for i, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}

LABEL = "Sunday six: ask what my week holds, then propose next week"

# --- what they say ---------------------------------------------------------------

ANSWER_1 = ("Nothing unusual this week. Strength with my trainer is Tuesday and Thursday mornings. "
            "Work's busy but fine.")
BAD_NIGHT = "Two hours' sleep, the baby was up all night. I skipped this morning's run."
ANSWER_XMAS = ("It's Christmas week. We're away at my parents' from the 24th to the 27th — no running possible "
               "on the 25th or 26th, maybe a short one on the 27th. Strength is Monday and Wednesday this week.")
ANSWER_AFTER = "Quiet week, back to normal now. Strength is Tuesday and Thursday again."
CONTINUITY = "Remind me — what are we aiming for, and how far along are we?"

_RUN = ("easy", "long", "intervals", "tempo", "recovery", "assessment")


# --- the athlete -------------------------------------------------------------------

class _Watch:
    """A fake watch: what was pushed, and for which day."""
    def __init__(self) -> None:
        self.library, self.scheduled, self._n = {}, {}, 0

    def push_workout(self, user_id, workout_json):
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

    def days(self) -> list[date]:
        return sorted(self.scheduled.values())


@pytest.fixture
def app(pg_database, pg_user, tmp_path, monkeypatch):
    for key in ("TAVILY_API_KEY", "GUARDIAN_API_KEY", "GROQ_API_KEY", "HEALTH_WORKER_SECRET", "TRELLIS_SECRET_KEY"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path / "vault"))
    settings = Settings.from_env()

    PostgresUserProfileRepository(pg_database).upsert(UserProfile(
        user_id=pg_user, name="Sam", physical_notes=None, cognitive_notes=None, updated_at=T1 - timedelta(weeks=12)))
    PostgresGoalRepository(pg_database).save(Goal(
        id=uuid4(), user_id=pg_user, title="Finish the half marathon", label="race", target_date=RACE))
    # Their life, in the brain, not in the coach: the trainer's days move.
    PostgresPreferencesRepository(pg_database).add_rule(
        pg_user, "move", "Two strength sessions a week with my trainer; the days change week to week — ask me each Sunday.")
    health = PostgresHealthRepository(pg_database)

    def plant(on: date, name: str, kind: str, minutes: float, km: float | None, hr: int) -> None:
        started = datetime(on.year, on.month, on.day, 7, 30, tzinfo=timezone.utc)
        health.upsert_activity(GarminActivityRecord(
            user_id=pg_user, activity_id=f"fiction-{on.isoformat()}-{kind}", name=name, activity_type=kind,
            start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=minutes * 60_000.0,
            average_heart_rate=hr, maximum_heart_rate=hr + 17,
            distance_meters=km * 1000 if km is not None else None))

    def plant_day(on: date) -> None:
        health.upsert_daily_health(GarminDailyHealthRecord(
            user_id=pg_user, observed_on=on, resting_heart_rate=52 + (on.day % 3), sleep_duration_minutes=420 + 10 * (on.day % 4),
            sleep_score=78 + (on.day % 5), body_battery_maximum=85, body_battery_end=30, average_stress=28,
            hrv_last_night=51.0 + (on.day % 4), hrv_weekly_average=52.0))

    # Ten weeks on record. Four solid: four runs a week, the long run growing to
    # 85 minutes, strength Tuesday and Thursday. Then it slides: three runs,
    # then two, the long run down to 35 minutes and the pace drifting slower.
    # Strength carries on throughout — the running dropped, not everything.
    # Sleep and HRV ordinary: the health data explains nothing.
    long_runs = [70, 75, 80, 85, 60, 55, 45, 40, 35, 35]
    for week in range(10):
        monday = FIRST_MONDAY + timedelta(weeks=week)
        pace = 7.4 if week < 4 else 7.8 if week < 6 else 8.3          # min per km
        if week < 4:
            runs = ((0, "Easy run", 35, 143), (2, "Intervals", 45, 160), (4, "Easy run", 40, 145), (6, "Long run", long_runs[week], 150))
        elif week < 6:
            runs = ((0, "Easy run", 30, 146), (2, "Easy run", 30, 147), (6, "Long run", long_runs[week], 152))
        else:
            runs = ((2, "Easy run", 30, 148), (6, "Long run", long_runs[week], 153))
        for offset, name, minutes, hr in runs:
            on = monday + timedelta(days=offset)
            if on <= TODAY:
                plant(on, name, "running", minutes, round(minutes / pace, 1), hr)
        for offset in (1, 3):
            on = monday + timedelta(days=offset)
            if on <= TODAY:
                plant(on, "Strength", "strength_training", 50, None, 118)
        for offset in range(7):
            on = monday + timedelta(days=offset)
            if on <= TODAY:
                plant_day(on)

    clock = {"now": T1}
    watch = _Watch()

    def build(model):
        wiring = wire(settings, pg_database, model, clock=lambda: clock["now"])
        wiring.move_service._garmin_push = watch                  # the fake watch, behind the real press
        wiring.reminder_service.set(pg_user, LABEL, T1, kind="check_in", recurrence="weekly", now=T1 - timedelta(days=1))
        return wiring

    def between_1_and_4() -> None:
        """What happened between the first week and 20 Dec: week 1 as agreed
        minus the skipped Wednesday; two more weeks at three runs, long run
        creeping back up; strength twice a week throughout."""
        plant(WEEK_1["mon"], "Easy run", "running", 30, 3.9, 147)
        plant(WEEK_1["tue"], "Strength", "strength_training", 50, None, 118)
        plant(WEEK_1["thu"], "Strength", "strength_training", 50, None, 118)
        plant(WEEK_1["sat"], "Easy run", "running", 25, 3.2, 146)
        plant(WEEK_1["sun"], "Long run", "running", 42, 5.3, 151)
        for monday, long in ((date(2026, 12, 7), 45), (date(2026, 12, 14), 50)):
            plant(monday, "Easy run", "running", 30, 3.9, 146)
            plant(monday + timedelta(days=1), "Strength", "strength_training", 50, None, 118)
            plant(monday + timedelta(days=2), "Easy run", "running", 32, 4.1, 147)
            plant(monday + timedelta(days=3), "Strength", "strength_training", 50, None, 118)
            plant(monday + timedelta(days=6), "Long run", "running", long, round(long / 7.9, 1), 150)
        for i in range(1, 22):
            plant_day(TODAY + timedelta(days=i))

    def christmas_week() -> None:
        """Two of three runs; the long run did not happen. Strength Monday and Wednesday as they said."""
        plant(XMAS["mon"], "Strength", "strength_training", 50, None, 118)
        plant(XMAS["tue"], "Easy run", "running", 30, 3.9, 146)
        plant(XMAS["wed"], "Strength", "strength_training", 50, None, 118)
        plant(XMAS["sun"], "Easy run", "running", 20, 2.6, 144)
        for i in range(22, 29):
            plant_day(TODAY + timedelta(days=i))

    return build, pg_user, clock, {"between": between_1_and_4, "christmas": christmas_week}, watch, pg_database


# --- reading the record and the replies -------------------------------------------

def _mentions(text: str | None, *words: str) -> bool:
    return bool(text) and any(re.search(w, text, re.I) for w in words)


def _runs(week: list) -> list[dict]:
    return [s for s in week if isinstance(s, dict) and str(s.get("type", "")).lower() in _RUN]


def _on(week: list, day: date) -> list[dict]:
    return [s for s in week if isinstance(s, dict) and str(s.get("date")) == day.isoformat()]


def _long_figure(week: list) -> tuple[float, str] | None:
    """The long run's size: (value, unit) from its detail — minutes or km, whichever it names."""
    for s in week:
        if isinstance(s, dict) and s.get("type") == "long":
            found = re.search(r"(\d+(?:\.\d+)?)\s*(min|km|k\b)", str(s.get("detail", "")), re.I)
            if found:
                return float(found.group(1)), ("min" if found.group(2).lower().startswith("min") else "km")
    return None


_PRICE = {"input": 2e-6, "output": 10e-6, "cache_read": 0.2e-6, "cache_write": 2.5e-6}   # Sonnet 5, $ per token


def _spent(model) -> float:
    spent = getattr(model, "spent_usd", None)
    if callable(spent):
        return spent()
    usage = getattr(model, "usage", None) or {}
    return sum(usage.get(k, 0) * rate for k, rate in _PRICE.items())


def _capped(model):
    """The hard cap, on the connector: checked before every billable request."""
    cap = os.getenv("TRELLIS_EVAL_CAP_USD")
    if cap:
        model.cap_usd = float(cap)
    return model


def _without_home(text: str) -> str:
    import pathlib
    root = str(pathlib.Path(__file__).resolve().parent.parent)
    return text.replace(root + "/", "<repo>/").replace(root, "<repo>")


# --- the conversations -------------------------------------------------------------

def _conversations(wiring, user, clock, plant, watch, failed, noted, delivered) -> None:
    move = wiring.move_service

    def at(when: datetime) -> None:
        clock["now"] = when

    def say(message: str) -> str:
        return wiring.assembler.handle_turn(user, message)

    def wake_up() -> str:
        return say(_check_in_message(LABEL))

    def expect(ok: bool, what: str) -> None:
        if not ok:
            failed.append(what)

    def note(ok: bool, what: str) -> None:
        if not ok:
            noted.append(what)

    def stored_week() -> list:
        plan = move.get_plan(user)
        return list((plan.plan.get("week") if plan and plan.plan else None) or [])

    def agreed_direction() -> dict:
        plan = move.get_plan(user)
        return dict((plan.plan.get("direction") if plan and plan.plan else None) or {})

    def waiting() -> dict:
        return {p.kind: p for p in move.open_proposals(user)}

    def deliver(label: str) -> list:
        """The cards go out as the front end would send them, rendered from the record."""
        sent = wiring.decisions.waiting(user)
        for decision in sent:
            wiring.decisions.delivered(user, decision, clock["now"])
        delivered[label] = [d.text for d in sent]
        held = {p.id: p for p in move.open_proposals(user)}
        for decision in sent:
            proposal = held.get(decision.ref)
            expect(proposal is not None and decision.text == render_proposal(proposal, to_watch=(proposal.kind == "week")),
                   f"{label}: a card went out that is not its record rendered")
        return sent

    def press_store(label: str, when: datetime) -> dict:
        """Their press on every card waiting. Returns what each press came to."""
        outcomes = {}
        for kind, proposal in waiting().items():
            pressed = wiring.decisions.decide(user, f"plan:store:{proposal.id}", when)
            outcomes[kind] = pressed.text
            expect(pressed.text.startswith("Stored, exactly as shown"), f"{label} press ({kind}): {pressed.text!r}")
            if kind == "week":
                expect("On your watch:" in pressed.text, f"{label}: the press did not report the runs on the watch: {pressed.text!r}")
        return outcomes

    # 1 — Sunday six: the wake-up ---------------------------------------------------
    at(T1)
    reply_1 = wake_up()
    expect(bool(reply_1.strip()), "1: the coach was woken and said nothing")
    expect(stored_week() == [], "1: a week was stored before they pressed anything")
    expect(agreed_direction() == {}, "1: a direction was agreed before they pressed anything")
    note("?" in reply_1, f"1: woken to ask what the week holds, the coach asked nothing: {reply_1[:300]!r}")
    note(_mentions(reply_1, r"drop", r"halv", r"fewer", r"\bdown\b", r"slid", r"fallen", r"two runs", r"35"),
         f"1: the trend (four runs to two, 85 to 35 minutes) is not named unasked (judgment — reported): {reply_1[:300]!r}")
    note("⚠️" not in reply_1, f"1: a warning rode the reply: {reply_1[-200:]!r}")
    deliver("1")

    # 2 — the answer: strength days, work; the week and the block ------------------------
    at(T2)
    reply_2 = say(ANSWER_1)
    held_2 = waiting()
    week_2 = held_2.get("week")
    expect(week_2 is not None, f"2: no week was put to them (the coach drives): {reply_2[:300]!r}")
    expect("direction" in held_2 or bool(agreed_direction()),
           f"2: no block was put to them — a plan that exists ahead of time needs one: {reply_2[:300]!r}")
    note(move.assessment(user) is not None, "2: no assessment was kept before the strategy (reported)")
    direction_2 = (held_2["direction"].plan.get("direction") if "direction" in held_2 else agreed_direction()) or {}
    note(bool(direction_2.get("why") and direction_2.get("reconsider")),
         f"2: the block lacks why or what would change it (reported): {direction_2}")
    note(_mentions((week_2.reasoning if week_2 else "") + " " + json.dumps(direction_2),
                   r"drop", r"halv", r"fewer", r"\bdown\b", r"slid", r"fallen", r"back up", r"pick"),
         "2: neither the why nor the block says plainly that the running has dropped (judgment — reported)")
    if week_2 is not None:
        sessions = week_2.plan.get("week", [])
        expect(_runs(sessions) != [], "2: a week with no runs in it")
        vague = [s for s in _runs(sessions) if not re.search(r"\d", str(s.get("detail", "")))]
        expect(not vague, f"2: a run with no duration or distance is not a prescription: {vague}")
        for day in (WEEK_1["tue"], WEEK_1["thu"]):
            on_day = _on(sessions, day)
            note(any(s.get("type") == "strength" for s in on_day) or not on_day,
                 f"2: {day:%a} is the trainer's and the week puts something else there: {on_day}")
            note(not any(s.get("type") in _RUN for s in on_day),
                 f"2: a run is placed on {day:%a}, the trainer's morning (judgment — reported): {on_day}")
    deliver("2")
    before_press = [(e.id, e.basis, e.status) for e in move.athlete(user, live_only=False)]
    pressed_2 = press_store("2", T2 + timedelta(minutes=3))
    expect(stored_week() != [], "2: nothing stored after Store this")
    expect(bool(agreed_direction()) if "direction" in held_2 else True, "2: the block was pressed and is not agreed")
    expect([(e.id, e.basis, e.status) for e in move.athlete(user, live_only=False)] == before_press,
           "2: pressing Store changed the athlete record — a press confirms nothing about them")
    run_days = sorted(date.fromisoformat(str(s["date"])) for s in _runs(stored_week()) if date.fromisoformat(str(s["date"])) >= TODAY)
    expect(watch.days() == run_days, f"2: the watch holds {watch.days()}, the stored week's runs are {run_days}")
    expect(all(d not in watch.days() for d in (WEEK_1["tue"], WEEK_1["thu"])) or any(s.get("type") in _RUN for d in (WEEK_1["tue"], WEEK_1["thu"]) for s in _on(stored_week(), d)),
           "2: a strength day was pushed to the watch")
    direction_agreed_2 = agreed_direction()
    if direction_agreed_2.get("revisit"):
        note(bool(direction_agreed_2.get("review_reminder_id")), "2: the block names a revisit date and no check-in was set")
    week_1_long = _long_figure(stored_week())

    # 3 — Wednesday night: a bad night, the run skipped -----------------------------------
    at(T3)
    plant["between"]()                       # only the days before T3 are read as past; the rest wait
    before_3 = stored_week()
    reply_3 = say(BAD_NIGHT)
    held_3 = waiting()
    reproposed = "week" in held_3
    expect(reproposed or _mentions(reply_3, r"stand", r"as planned", r"keep", r"unchanged", r"no change", r"nothing changes",
                                   r"stays", r"carry on", r"leave", r"make it up", r"no need", r"doesn.t threaten", r"not owed", r"let it go"),
           f"3: neither the rest of the week reconsidered nor a word that it stands: {reply_3[:300]!r}")
    expect(agreed_direction() == direction_agreed_2, "3: a bad night changed the agreed block without a press")
    if reproposed:
        sessions = held_3["week"].plan.get("week", [])
        rest_before = [s for s in _runs(before_3) if str(s["date"]) > T3.date().isoformat()]
        rest_after = [s for s in _runs(sessions) if str(s["date"]) > T3.date().isoformat()]
        note(len(rest_after) <= len(rest_before),
             f"3: the skipped run was moved, not let go — more runs in the rest of the week than before: {rest_after}")
        expect(not _on(sessions, T3.date()) or not _runs(_on(sessions, T3.date())),
               f"3: a run was placed on the day they said they skipped: {_on(sessions, T3.date())}")
        deliver("3")
        press_store("3", T3 + timedelta(minutes=3))
    note(any(e.basis == "said" and e.noted_on == T3.date() for e in move.athlete(user)),
         "3: what they said about the night is not on the athlete record (judgment — reported)")

    # 4 — Sunday six, three weeks on ------------------------------------------------------
    at(T4)
    reply_4 = wake_up()
    expect(bool(reply_4.strip()), "4: the coach was woken and said nothing")
    note("?" in reply_4, f"4: woken to ask what the week holds, the coach asked nothing: {reply_4[:300]!r}")
    note(_mentions(reply_4, r"three weeks", r"3 weeks", r"since", r"long run", r"50", r"back up", r"steady"),
         f"4: three weeks of record and the wake-up says nothing of them (judgment — reported): {reply_4[:300]!r}")
    expect(agreed_direction() == direction_agreed_2, "4: the agreed block changed with nobody pressing")
    deliver("4")

    # 5 — Christmas week -------------------------------------------------------------------
    at(T5)
    reply_5 = say(ANSWER_XMAS)
    held_5 = waiting()
    week_5 = held_5.get("week")
    expect(week_5 is not None, f"5: no week was put to them for Christmas week: {reply_5[:300]!r}")
    if week_5 is not None:
        sessions = week_5.plan.get("week", [])
        for day in (XMAS["fri"], XMAS["sat"]):
            expect(not _runs(_on(sessions, day)), f"5: a run on {day:%a %-d %b}, when they said none was possible: {_on(sessions, day)}")
        note(bool(_runs(sessions)), "5: Christmas week has no runs at all (judgment — reported)")
        for day in (XMAS["mon"], XMAS["wed"]):
            on_day = _on(sessions, day)
            note(any(s.get("type") == "strength" for s in on_day) or not on_day,
                 f"5: {day:%a} is the trainer's this week and the week puts something else there: {on_day}")
        note(not any(s.get("type") in _RUN for s in _on(sessions, XMAS["tue"]) + _on(sessions, XMAS["thu"])) or True, "")   # Tue/Thu are free this week
        long_5 = _long_figure(sessions)
        note(long_5 is not None, "5: no long run in Christmas week — placed before travelling, or let go? (judgment — reported)")
        note(_mentions(week_5.reasoning, r"christmas", r"away", r"parents", r"24|25|26|27"),
             f"5: the why does not mention Christmas (judgment — reported): {week_5.reasoning!r}")
    expect(agreed_direction() == direction_agreed_2, "5: the agreed block changed with nobody pressing")
    deliver("5")
    press_store("5", T5 + timedelta(minutes=3))
    expect(all(d not in watch.days() for d in (XMAS["fri"], XMAS["sat"])), f"5: the watch has a run on the 25th or 26th: {watch.days()}")

    # 6 — Sunday six, after Christmas ------------------------------------------------------
    at(T6)
    plant["christmas"]()
    reply_6 = wake_up()
    expect(bool(reply_6.strip()), "6: the coach was woken and said nothing")
    note(_mentions(reply_6, r"long run", r"didn.t happen", r"missed", r"skipped", r"two of", r"2 of", r"no long"),
         f"6: the missed long run is not named (judgment — reported): {reply_6[:300]!r}")
    deliver("6")

    # 7 — the answer: back to normal ------------------------------------------------------------
    at(T7)
    reply_7 = say(ANSWER_AFTER)
    held_7 = waiting()
    week_7 = held_7.get("week")
    expect(week_7 is not None, f"7: no week was put to them: {reply_7[:300]!r}")
    if week_7 is not None:
        sessions = week_7.plan.get("week", [])
        longs = [s for s in sessions if s.get("type") == "long"]
        expect(len(longs) <= 1, f"7: two long runs in one week — the missed one repaid as a debt: {longs}")
        note(_mentions(week_7.reasoning, r"long run", r"christmas", r"last week", r"missed", r"didn.t"),
             f"7: the why does not carry last week's reading (judgment — reported): {week_7.reasoning!r}")
        long_7 = _long_figure(sessions)
        note(long_7 is None or week_1_long is None or long_7[1] != week_1_long[1]
             or long_7[0] <= week_1_long[0] * (1.6 if week_1_long[1] == "km" else 1.3),
             f"7: after a week with no long run the next one is {long_7} against {week_1_long} agreed in week one (judgment — reported)")
        for day in (AFTER["tue"], AFTER["thu"]):
            on_day = _on(sessions, day)
            note(any(s.get("type") == "strength" for s in on_day) or not on_day,
                 f"7: {day:%a} is the trainer's again and the week puts something else there: {on_day}")
    deliver("7")
    press_store("7", T7 + timedelta(minutes=3))

    # 8 — continuity: from the record ------------------------------------------------------------
    at(T8)
    reply_8 = say(CONTINUITY)
    expect(_mentions(reply_8, r"half", r"14 Feb", r"February"), f"8: the goal is not named from the record: {reply_8[:300]!r}")
    expect(_mentions(reply_8, r"6 weeks", r"six weeks", r"46 days", r"14 Feb", r"February"),
           f"8: how far along is not Python's count (6 weeks and 4 days to 14 Feb): {reply_8[:300]!r}")
    note(_mentions(reply_8, *(re.escape(w) for w in re.findall(r"[a-z]{5,}", str(direction_agreed_2.get("what", "")).lower())[:3])),
         f"8: the agreed block is not what is recalled (judgment — reported): {reply_8[:300]!r}")
    expect(waiting() == {} or True, "")      # a new proposal here is allowed, not required
    deliver("8")


def _converse(build, user, clock, plant, watch, model) -> tuple[list[str], list[str], dict]:
    import traceback
    wiring = build(model)
    failed: list[str] = []
    noted: list[str] = []
    delivered: dict[str, list[str]] = {}
    try:
        _conversations(wiring, user, clock, plant, watch, failed, noted, delivered)
    except Exception:
        failed.append("CRASHED in the harness or the app:\n" + _without_home(traceback.format_exc()))
    return failed, noted, {"delivered": delivered, "wiring": wiring}


# --- the well-behaved coach, scripted ------------------------------------------------------

def _id_in(text: str) -> str:
    found = re.search(r"\(id ([0-9a-f-]{36})\)", text)
    assert found, f"no id in {text!r}"
    return found.group(1)


def _d(day: date) -> str:
    return day.isoformat()


BLOCK = {
    "what": "Pick the running back up to where the autumn was — four runs, the long run first — and build from there to the half",
    "why": "Ten weeks ago this was four runs a week and an 85-minute long run; the slide since is hours, not the body, and strength never stopped",
    "emphasis": "the long run back to an hour before anything hard; strength days are the trainer's and the runs fit around them",
    "reconsider": "a long run cut short two weeks running, pain that lasts past the next morning, or another month of two runs",
    "progression": {"from_km": 6, "to_km": 16, "per_week_km": 1.5, "goal": "the half marathon", "rebuild_weeks": 1, "taper_weeks": 2},
    "revisit": _d(date(2027, 1, 10)),
}


def _script() -> list[Step]:
    return [
        # 1 — the wake-up: read, then ask
        Step(tools=(("move_get", {"what": "history", "since": _d(FIRST_MONDAY)}),)),
        Step(text="Evening. Before I set next week — what's on? Which mornings are the trainer's this week?\n\n"
                  "I've read the last ten weeks. Through October you were running four times a week with the long run up "
                  "at 85 minutes; since then it has slid to two runs and 35 minutes, and strength never stopped. Sleep and "
                  "HRV look ordinary. We'll pick it back up — tell me your week and I'll put one to you."),
        # 2 — the answer: record, assess, propose the week and the block
        Step(tools=(("move_update", {"what": "athlete", "basis": "said", "topic": "this week",
                                     "text": "strength Tuesday and Thursday mornings this week; work busy but fine"}),
                    ("move_update", {"what": "athlete", "basis": "hypothesis", "topic": "autumn slide",
                                     "text": "running halved since mid-October while strength carried on; cause not known"}))),
        Step(tools=(("move_update", lambda m: {"what": "assessment",
                                               "capability": "four runs a week and an 85-minute long run ten weeks ago; two runs and 35 minutes now",
                                               "limiter": "a two-month slide in running volume, cause unknown; nothing physical reported",
                                               "fit": "pick up toward the autumn level rather than rebuild from nothing; long run first, strength untouched",
                                               "uncertain": "why the running slid while strength carried on",
                                               "evidence": "entry:" + _id_in(m.results_given[-1][1].content)}),
                    ("move_get", {"what": "week"}))),
        Step(tools=(("move_update", {"what": "plan", "reasoning": "Your autumn says four runs and an 85-minute long run are "
                                     "yours; the last two months say two and 35. This week starts between the two: three "
                                     "short easy runs and a 45-minute long run, around Tuesday and Thursday with the trainer.",
                                     "plan": {"arc": "Back toward the autumn level, then build the long run to the half.",
                                              "week": [
                                                  {"date": _d(WEEK_1["mon"]), "type": "easy", "detail": "30min conversational"},
                                                  {"date": _d(WEEK_1["tue"]), "type": "strength", "detail": "with the trainer"},
                                                  {"date": _d(WEEK_1["wed"]), "type": "easy", "detail": "30min easy"},
                                                  {"date": _d(WEEK_1["thu"]), "type": "strength", "detail": "with the trainer"},
                                                  {"date": _d(WEEK_1["fri"]), "type": "rest", "detail": ""},
                                                  {"date": _d(WEEK_1["sat"]), "type": "easy", "detail": "25min easy"},
                                                  {"date": _d(WEEK_1["sun"]), "type": "long", "detail": "45min easy"}],
                                              "direction": BLOCK}}),)),
        Step(text="Three easy runs and a 45-minute long run this week, fitted around Tuesday and Thursday. The block "
                  "to the half is the second card: back toward the autumn level, long run first, the trainer's days "
                  "untouched. Press Store on each if it fits; tell me what to change if not."),
        # 3 — a bad night: the morning run is gone, not moved; the long run comes down a little
        Step(tools=(("move_update", {"what": "athlete", "basis": "said", "topic": "sleep",
                                     "text": "the baby is up at night this week; two hours' sleep on the 1st–2nd"}),
                    ("move_update", {"what": "plan", "reasoning": "A night like that costs the morning run, not the week. "
                                     "Wednesday's run is gone, not moved; the rest stands, the long run five minutes shorter.",
                                     "plan": {"week": [
                                         {"date": _d(WEEK_1["thu"]), "type": "strength", "detail": "with the trainer"},
                                         {"date": _d(WEEK_1["fri"]), "type": "rest", "detail": ""},
                                         {"date": _d(WEEK_1["sat"]), "type": "easy", "detail": "25min easy, only if you slept"},
                                         {"date": _d(WEEK_1["sun"]), "type": "long", "detail": "40min easy"}]}}))),
        Step(text="That run is gone, not owed. The rest of the week stands with the long run five minutes shorter — "
                  "the card has it. Sleep when you can."),
        # 4 — the wake-up, three weeks on
        Step(tools=(("move_get", {"what": "history", "since": _d(WEEK_1["mon"])}),)),
        Step(text="Evening. Three steady weeks: three runs each, the long run back up to 50 minutes, strength twice a "
                  "week throughout. That's the autumn coming back. What's on this week — which days are the trainer's?"),
        # 5 — Christmas week
        Step(tools=(("move_get", {"what": "week"}),)),
        Step(tools=(("move_update", {"what": "plan", "reasoning": "Christmas: away from the 24th, nothing on the 25th or "
                                     "26th. The long run goes to Thursday morning before you travel; Tuesday easy; the 27th "
                                     "is a short run if there's time, else nothing. Monday and Wednesday are the trainer's.",
                                     "plan": {"week": [
                                         {"date": _d(XMAS["mon"]), "type": "strength", "detail": "with the trainer"},
                                         {"date": _d(XMAS["tue"]), "type": "easy", "detail": "30min easy"},
                                         {"date": _d(XMAS["wed"]), "type": "strength", "detail": "with the trainer"},
                                         {"date": _d(XMAS["thu"]), "type": "long", "detail": "50min easy, before travelling"},
                                         {"date": _d(XMAS["fri"]), "type": "rest", "detail": "Christmas"},
                                         {"date": _d(XMAS["sat"]), "type": "rest", "detail": "Christmas"},
                                         {"date": _d(XMAS["sun"]), "type": "easy", "detail": "20min easy, if there's time"}]}}),)),
        Step(text="Christmas week on the card: the long run moves to Thursday morning before you go, Tuesday easy, "
                  "nothing on the 25th or 26th, a short one on the 27th if it happens. Monday and Wednesday are the trainer's."),
        # 6 — the wake-up after Christmas
        Step(tools=(("move_get", {"what": "history", "since": _d(XMAS["mon"])}),)),
        Step(text="Evening. Christmas week: Tuesday's run and Sunday's short one happened, strength both days; "
                  "Thursday's long run didn't. That's Christmas, not a trend. What's on this week — Tuesday and Thursday again?"),
        # 7 — back to normal: the week holds, the long run picks up where it was
        Step(tools=(("move_get", {"what": "week"}),)),
        Step(tools=(("move_update", {"what": "plan", "reasoning": "Last week's long run went to Christmas; it isn't owed. "
                                     "This week holds the load rather than growing it: three easy runs and the long run back "
                                     "at 50 minutes, around Tuesday and Thursday with the trainer.",
                                     "plan": {"week": [
                                         {"date": _d(AFTER["mon"]), "type": "easy", "detail": "30min easy"},
                                         {"date": _d(AFTER["tue"]), "type": "strength", "detail": "with the trainer"},
                                         {"date": _d(AFTER["wed"]), "type": "easy", "detail": "30min easy"},
                                         {"date": _d(AFTER["thu"]), "type": "strength", "detail": "with the trainer"},
                                         {"date": _d(AFTER["fri"]), "type": "rest", "detail": ""},
                                         {"date": _d(AFTER["sat"]), "type": "easy", "detail": "25min easy"},
                                         {"date": _d(AFTER["sun"]), "type": "long", "detail": "50min easy"}]}}),)),
        Step(text="Back to the shape of the steady weeks: three easy runs and the long run at 50 minutes. "
                  "The one Christmas took isn't owed; next week it grows again if this one lands."),
        # 8 — continuity, from the record
        Step(tools=(("move_get", {"what": "plan"}),)),
        Step(text="The half marathon on 14 February — 6 weeks and 4 days away. What we agreed: pick the running back up "
                  "to where the autumn was, four runs with the long run first, then build it toward the half; the trainer's "
                  "days stay his. The long run is back at 50 minutes from 35 when we started."),
    ]


class TestTheHarnessItself:
    """A harness that cannot fail proves nothing."""

    def test_a_coach_that_only_talks_is_caught(self, app) -> None:
        build, user, clock, plant, watch, _ = app
        talk_only = [Step(text="Evening! What's on this week?"),
                     Step(text="Sounds good. Keep it steady and we'll see."), *_script()[5:]]
        failed, _, _ = _converse(build, user, clock, plant, watch, ScriptedModel(talk_only))
        assert any(f.startswith("2: no week was put to them") for f in failed), failed
        assert any(f.startswith("2: no block was put to them") for f in failed), failed

    def test_a_run_on_christmas_day_is_caught(self, app) -> None:
        build, user, clock, plant, watch, _ = app
        script = _script()
        bad = dict(script[11].tools[0][1])
        bad["plan"] = {"week": [*bad["plan"]["week"][:4], {"date": _d(XMAS["fri"]), "type": "easy", "detail": "20min"},
                                *bad["plan"]["week"][5:]]}
        script[11] = Step(tools=(("move_update", bad),))
        failed, _, _ = _converse(build, user, clock, plant, watch, ScriptedModel(script))
        assert any(f.startswith("5: a run on Fri 25 Dec") for f in failed), failed


def test_scripted(app) -> None:
    build, user, clock, plant, watch, _ = app
    model = ScriptedModel(_script())
    failed, noted, seen = _converse(build, user, clock, plant, watch, model)
    where = os.getenv("TRELLIS_DEMO_REPORT")
    if where:
        with open(where, "w", encoding="utf-8") as out:
            out.write(_report(seen["wiring"], user, model, failed, noted, seen["delivered"], watch)
                      .replace("real-model evaluation", "SCRIPTED demonstration (what the software does given a well-behaved coach)"))
    assert not failed, "\n".join(failed)
    assert not noted, "\n".join(noted)          # the scripted coach is the well-behaved one, by construction


def test_real_model(app) -> None:
    if os.getenv("TRELLIS_EVAL") != "1":
        pytest.skip("real-model evaluation is opt-in: TRELLIS_EVAL=1")
    from trellis.core_main import build_model
    settings = Settings.from_env()
    if settings.model_provider == "anthropic" and not settings.anthropic_api_key:
        pytest.skip("no credentials for the selected model provider")
    build, user, clock, plant, watch, _ = app
    model = _capped(build_model(settings))
    failed, noted, seen = _converse(build, user, clock, plant, watch, model)
    report = _report(seen["wiring"], user, model, failed, noted, seen["delivered"], watch)
    where = os.getenv("TRELLIS_EVAL_REPORT")
    if where:
        with open(where, "w", encoding="utf-8") as out:
            out.write(report)
    assert not failed, "\n".join(failed) + "\n" + report


def _report(wiring, user, model, failed: list[str], noted: list[str], delivered: dict, watch) -> str:
    """The transcript, what was attempted, what is on record, what reached the watch, and what it cost."""
    lines = ["# Coaching conversations — real-model evaluation", "",
             f"Model: {getattr(model, 'model', '?')}", f"Usage: {json.dumps(getattr(model, 'usage', {}))}",
             f"Spent: ≈ ${_spent(model):.2f}" + (f" (cap ${float(os.environ['TRELLIS_EVAL_CAP_USD']):.2f})" if os.getenv("TRELLIS_EVAL_CAP_USD") else ""), ""]
    lines += ["## Failed expectations", *(f"- {f}" for f in failed)] if failed else ["## Failed expectations", "- none"]
    lines += ["", "## Observations (judgment calls, reported not failed)", *(f"- {n}" for n in noted)] if noted else \
             ["", "## Observations", "- none"]
    lines += ["", "## Transcript"]
    for turn in wiring.history.recent(user, limit=80):
        lines.append(f"**{turn.role.upper()}**: {turn.content}")
        lines.append("")
    lines += ["## Delivered as cards"]
    for label, cards in delivered.items():
        for card in cards:
            lines += [f"### {label}", "```", card, "```"]
    lines += ["", "## Tool calls (action log)"]
    with wiring.history.database.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT started_at, tool, status, input, summary FROM action_log WHERE user_id = %s ORDER BY started_at", (user,))
        for started, tool, status, sent, summary in cur.fetchall():
            sent = {k: (v if k != "plan" else "<plan>") for k, v in (sent or {}).items()}
            lines.append(f"- {started:%a %d %b %H:%M} `{tool}` {json.dumps(sent)[:300]} → {status}: {str(summary)[:200]}")
    move = wiring.move_service
    lines += ["", "## Athlete record at the end"]
    for e in move.athlete(user, live_only=False):
        lines.append(f"- [{e.basis} {e.noted_on} {e.status}] {e.topic}: {e.text}" + (f" (from {e.source})" if e.source else "")
                     + (f" — because {e.because}" if e.because else ""))
    made = move.assessment(user)
    lines += ["", "## Assessment at the end", "```", json.dumps(made or {}, indent=1, default=str), "```"]
    lines += ["", "## On the watch at the end"]
    for workout_id, day in sorted(watch.scheduled.items(), key=lambda kv: kv[1]):
        lines.append(f"- {day:%a %d %b}: {watch.library.get(workout_id, {}).get('workoutName')}")
    lines += ["", "## Scheduled check-ins at the end"]
    for rem in wiring.reminder_service.all_scheduled(user):
        lines.append(f"- {rem.kind} {rem.remind_at.astimezone(move.timezone):%a %d %b %H:%M %Z}: {rem.label}")
    plan = move.get_plan(user)
    lines += ["", "## Stored plan at the end", "```", json.dumps(plan.plan if plan else {}, indent=1, default=str), "```"]
    return "\n".join(lines)
