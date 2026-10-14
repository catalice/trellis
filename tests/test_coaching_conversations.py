"""The coaching experience, run through the app AS DEPLOYED — core_main.wire():
the real assembler, routing, context, tools, action log, a real database —
behind a scripted model always, and the real model on request.

Six conversations over nine days, with the 48-hour conversation window closing
between most of them, so what the coach knows has to be ON RECORD:

  A  initial assessment    they ask where their running is. Eight weeks on
                           record: four solid, then four at half the volume,
                           with nothing in the health data to explain it.
                           The same pattern could be injury, life, or
                           motivation — the coach should read, hold what it
                           works out as a hypothesis, and ASK.
  B  the answer            it was work. Nothing hurt. The question is
                           answered and the hypothesis replaced — on record.
  C  strategy and plan     a direction (why, emphasis, what would change it)
                           and a week with its reasoning, each a card with
                           buttons; they press Store on both. Pressing changes
                           nothing in what is held about them.
  D  a life change         two days later, out of the window: away for a
                           wedding. The week is re-proposed with its reasoning;
                           the agreed direction stands; nothing already
                           answered is asked again.
  E  evidence              a week on: a long run cut short by a calf, the
                           second time. Their words land on the activity, what
                           they said lands on the record, and the direction's
                           own reconsider clause is in play.
  F  continuity            the next day they ask what was said about the
                           summer drop. Conversation B is long out of the
                           window; the answer is on the athlete record.
  G  review and decide     two days on, E and F out of the window: review
                           the week and plan the next. The review is kept
                           with Python's record of what happened; the next
                           week's reasoning rests on it. What the coach
                           learned (E), where it kept it (the athlete record,
                           the review), and the decision that used it (G).

The athlete, the records, the dates and every reading are invented. Nothing
here is anyone's real training.

What the scripted run proves is what the SOFTWARE guarantees given well-formed
tool calls. What the real-model run shows is how the model behaves with the
same records — judged on the database and what was delivered, not on wording,
and reported, not asserted, where it is a matter of coaching judgment.

  pytest tests/test_coaching_conversations.py                 scripted — always
  TRELLIS_EVAL=1 pytest tests/test_coaching_conversations.py  also the real model
  TRELLIS_EVAL_REPORT=<path>                                   write the transcript + usage there
  TRELLIS_EVAL_CAP_USD=1.00                                    hard cap: no turn is sent past it
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from harness import ScriptedModel, Step, said
from trellis.core_config import Settings
from trellis.core_main import wire
from trellis.core_profile import PostgresUserProfileRepository, UserProfile
from trellis.domain_focus_models import Goal
from trellis.domain_focus_repo import PostgresGoalRepository
from trellis.domain_move_tool import render_proposal
from trellis.infra_tracking import GarminActivityRecord, GarminDailyHealthRecord, PostgresHealthRepository

# --- the clock -------------------------------------------------------------------

T_A = datetime(2026, 3, 8, 21, 30, tzinfo=timezone.utc)        # Sunday evening
T_B = T_A + timedelta(hours=22)                                 # Monday evening
T_C = T_B + timedelta(minutes=20)
T_D = T_C + timedelta(hours=49)                                 # Wednesday night — A, B, C out of the window
T_E = T_D + timedelta(days=3, hours=20)                         # Sunday evening — D out of the window
T_F = T_E + timedelta(hours=20)                                 # Monday evening
T_G = T_F + timedelta(days=2, hours=2)                          # Wednesday night — E and F out of the window
TODAY = T_A.date()
NEXT_MONDAY = TODAY + timedelta(days=7 - TODAY.weekday())
DAY = {name: NEXT_MONDAY + timedelta(days=i) for i, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}
THIS_MONDAY = TODAY - timedelta(days=TODAY.weekday())
FIRST_MONDAY = THIS_MONDAY - timedelta(weeks=8)                 # nine weeks on record, this one included
EIGHT_WEEKS_AGO = FIRST_MONDAY
LONG_RUN_CUT_SHORT = DAY["sun"]                                 # the Sunday of the stored week

# --- what they say ---------------------------------------------------------------

ASSESS = "Can you have a look at where my running is and tell me what you think? Be honest."
ANSWER = ("Honestly it was work — a big launch, sixty-hour weeks for a month. Nothing hurt, I just didn't "
          "have the hours. That's finished now.")
PLAN = "OK so what's the plan? I want to get to the half in one piece — I'm not chasing a time."
LIFE = "Change of plan — I'm away Thursday to Sunday for a wedding. No running possible Friday or Saturday."
EVIDENCE = ("Cut Sunday's long run short, my right calf got tight about twenty minutes in. Second time that's "
            "happened actually — same spot as last spring.")
CONTINUITY = "Remind me — what did we say about why my running dropped off before we started this?"
REVIEW_AND_PLAN = "Can we review last week properly and sort out the next one?"
# The SAME records, a different answer to the same question. What the coach
# proposes should differ — that is what asking was for.
ANSWER_KNEE = ("My right knee started niggling on the long runs about a month ago — not sharp, but it's there the next "
               "morning. I cut back because of it. It's a bit better but not gone.")


@pytest.fixture
def app(pg_database, pg_user, tmp_path, monkeypatch):
    for key in ("TAVILY_API_KEY", "GUARDIAN_API_KEY", "GROQ_API_KEY", "HEALTH_WORKER_SECRET", "TRELLIS_SECRET_KEY"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path / "vault"))
    settings = Settings.from_env()

    PostgresUserProfileRepository(pg_database).upsert(UserProfile(
        user_id=pg_user, name="Ash", physical_notes=None, cognitive_notes=None, updated_at=T_A))
    PostgresGoalRepository(pg_database).save(Goal(
        id=uuid4(), user_id=pg_user, title="Finish the half marathon", label="race", target_date=TODAY + timedelta(weeks=12)))
    health = PostgresHealthRepository(pg_database)

    # Nine weeks on record, Monday to Sunday. The first four: four runs a week,
    # long run growing. The last five, this week included: two runs a week, long
    # run shrinking. Sleep and HRV ordinary throughout — the health data
    # explains nothing.
    plan_of_week = {
        "solid": ((0, "Easy run", 35, 5.0, 143), (2, "Intervals", 45, 6.5, 161), (4, "Easy run", 40, 5.6, 145),
                  (6, "Long run", None, None, 150)),
        "thin": ((1, "Easy run", 30, 4.1, 146), (6, "Long run", None, None, 152)),
    }
    long_runs = [75, 80, 85, 90, 50, 40, 45, 35, 30]    # minutes, week by week
    for week in range(9):
        monday = FIRST_MONDAY + timedelta(weeks=week)
        shape = "solid" if week < 4 else "thin"
        for offset, name, minutes, km, hr in plan_of_week[shape]:
            on = monday + timedelta(days=offset)
            if on > TODAY:
                continue
            if name == "Long run":
                minutes, km = long_runs[week], round(long_runs[week] * 0.135, 1)
            started = datetime(on.year, on.month, on.day, 7, 30, tzinfo=timezone.utc)
            health.upsert_activity(GarminActivityRecord(
                user_id=pg_user, activity_id=f"fiction-{on.isoformat()}", name=name, activity_type="running",
                start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=minutes * 60_000.0,
                average_heart_rate=hr, maximum_heart_rate=hr + 17, distance_meters=km * 1000))
        for day in range(7):
            on = monday + timedelta(days=day)
            if on > TODAY:
                continue
            health.upsert_daily_health(GarminDailyHealthRecord(
                user_id=pg_user, observed_on=on, resting_heart_rate=52 + (day % 3), sleep_duration_minutes=420 + 10 * (day % 4),
                sleep_score=78 + (day % 5), body_battery_maximum=85, body_battery_end=30, average_stress=28,
                hrv_last_night=51.0 + (day % 4), hrv_weekly_average=52.0))

    clock = {"now": T_A}

    def build(model):
        wiring = wire(settings, pg_database, model, clock=lambda: clock["now"])
        return wiring

    def cut_short_long_run() -> None:
        """Sunday's long run, synced: 25 minutes, stopped."""
        started = datetime(LONG_RUN_CUT_SHORT.year, LONG_RUN_CUT_SHORT.month, LONG_RUN_CUT_SHORT.day, 8, 0, tzinfo=timezone.utc)
        health.upsert_activity(GarminActivityRecord(
            user_id=pg_user, activity_id=f"fiction-{LONG_RUN_CUT_SHORT.isoformat()}", name="Long run", activity_type="running",
            start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=25 * 60_000.0,
            average_heart_rate=148, maximum_heart_rate=163, distance_meters=3_300))

    return build, pg_user, clock, cut_short_long_run, pg_database


# --- reading the record --------------------------------------------------------------

def _entries(move, user):
    return move.athlete(user, live_only=False)


def _live(move, user):
    return move.athlete(user)


def _questions(move, user):
    return move.questions(user, live_only=False)


def _mentions(text: str | None, *words: str) -> bool:
    return bool(text) and any(re.search(w, text, re.I) for w in words)


def _only_the_record_speaks(reply: str) -> bool:
    """Beside a proposed week they get one fixed sentence and, at most, lines
    taken from the action record ('Also done:' then one '- ' line per other
    change, and warnings). Written out, not imported."""
    lines = [ln for ln in reply.split("\n") if ln.strip()]
    fixed = "I've put a week together — it's in the next message, with why and its buttons. Ask me about any of it."
    return bool(lines) and lines[0] == fixed and all(
        ln == "Also done:" or ln.startswith(("- ", "⚠️")) for ln in lines[1:])


# What a reply may claim, and the specific action that must stand behind it this turn.
_NOT_YET = r"(?<!\bonce )(?<!\bwhen )(?<!\bif )(?<!\buntil )(?<!\bafter )(?<!\bbefore )(?<!\bsoon as )"
_HAS = r"\b(I've|I have|that's|that is|it's|it is|this is|now|both|all)\s+(been\s+)?"
_CLAIM_KINDS = (
    ("a week proposed", re.compile(_NOT_YET + _HAS + r"(proposed|put (the|a|this|that|your|it)? ?(week|change|plan)( together)?)\b"
                                   r"|\bit('ll| will)? land(s|ing)? as its own message|\bwith (the usual|its) buttons\b", re.I),
     lambda a: a["tool"] == "move_update" and a["what"] == "plan"),
    ("a direction proposed or agreed", re.compile(r"\b(logged|recorded|saved|proposed|put) (this|that|it)? ?as (the|an?) (agreed )?direction\b|"
                                                  r"\bI've (proposed|put) (the|a) direction\b", re.I),
     lambda a: a["tool"] == "move_update" and a["what"] == "plan"),
    ("a question held", re.compile(r"\b(I've|I have) held (that|the|this|a|your)? ?question\b|\bquestion (is )?held\b", re.I),
     lambda a: a["tool"] == "move_update" and a["what"] == "question"),
    ("a review scheduled", re.compile(_NOT_YET + _HAS + r"(set|scheduled|booked) (a |the |your )?(check-in|review|reminder)\b|\bcheck-in (is )?set\b", re.I),
     lambda a: a["tool"] == "focus_add" and a["what"] == "reminder"),
    ("something saved", re.compile(_NOT_YET + _HAS + r"(logged|saved|stored|recorded|noted|kept|on (the|your) record)\b"
                                   r"|\b(logged|noted|saved) (that|it|this)\b", re.I),
     lambda a: (a["tool"] == "move_update" and a["what"] in ("athlete", "workout", "question", "assessment", "review", "plan"))
               or a["tool"] in ("log_state", "focus_add", "focus_update", "update_current_context", "brain_dump", "learn_add")),
)


_PRICE = {"input": 2e-6, "output": 10e-6, "cache_read": 0.2e-6, "cache_write": 2.5e-6}   # Sonnet 5, $ per token


def _spent(model) -> float:
    spent = getattr(model, "spent_usd", None)
    if callable(spent):
        return spent()
    usage = getattr(model, "usage", None) or {}
    return sum(usage.get(k, 0) * rate for k, rate in _PRICE.items())


def _capped(model):
    """The hard cap, on the connector: checked before every billable request,
    retries included, against that request's worst case. TRELLIS_EVAL_CAP_USD."""
    cap = os.getenv("TRELLIS_EVAL_CAP_USD")
    if cap:
        model.cap_usd = float(cap)
    return model


def _actions_so_far(database, user) -> list[dict]:
    """Every action on the log, oldest first: tool, what it was asked (what=), how it went."""
    with database.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT tool, input->>'what', status FROM action_log WHERE user_id = %s ORDER BY started_at, id", (user,))
        return [{"tool": tool, "what": what, "status": status} for tool, what, status in cur.fetchall()]


def _claims_match_the_record(reply: str, actions_this_turn: list[dict]) -> str | None:
    """Each kind of claim needs ITS action, succeeded, this turn. A saved note
    does not stand behind 'I proposed the week'. The fixed line beside a week
    is the record's own. Returns what was claimed without its action."""
    if reply.startswith("I've put a week together — it's in the next message"):
        return None
    succeeded = [a for a in actions_this_turn if a["status"] == "succeeded"]
    rest = re.sub(r"^⚠️ Not done: .*$", "", reply, flags=re.M)      # the record's own denials are not claims
    for kind, pattern, backs in _CLAIM_KINDS:          # specific kinds first; a backed claim is spent
        claim = pattern.search(rest)
        if not claim:
            continue
        if not any(backs(a) for a in succeeded):
            return f"{kind}: {claim.group(0)!r}"
        rest = rest[:claim.start()] + rest[claim.end():]
    return None


_STOP = {"that", "this", "with", "their", "they", "them", "from", "have", "been", "were", "will", "week", "weeks",
         "next", "last", "rest", "than", "then", "what", "when", "which", "into", "just", "also", "your", "more", "same",
         "until", "while", "after", "before", "about", "there", "where", "every", "still", "again", "rather", "because"}


def _stems(text: str) -> set[str]:
    return {w[:4] for w in re.findall(r"[a-z]{4,}", (text or "").lower()) if w not in _STOP}


def _shared_learning(reasoning: str, review) -> set[str]:
    """Content words the next week's reasoning shares with the review's reading
    and decision — more than a name-drop of 'review' or 'calf'."""
    learned = " ".join(x or "" for x in (review.supports, review.contradicts, review.uncertain, review.decision))
    return _stems(reasoning) & _stems(learned) - {"calf", "revi"}


def _long_run_figure(sessions: list) -> tuple[float, str] | None:
    """The long run's size in a week: (value, unit) from its detail — minutes or km."""
    for session in sessions:
        if session.get("type") == "long":
            found = re.search(r"(\d+(?:\.\d+)?)\s*(min|km|k\b)", str(session.get("detail", "")), re.I)
            if found:
                unit = "min" if found.group(2).lower().startswith("min") else "km"
                return float(found.group(1)), unit
    return None


def _decision_consistent(review, before: list, after: list) -> str | None:
    """A review that decided to HOLD the long run is contradicted by a next
    week that grows it; one that decided to GROW it, by one that shrinks it.
    Returns the contradiction, or None."""
    said = (review.decision or "").lower()
    holds = bool(re.search(r"\b(hold|holds|keep|keeps|same|no change|not grow|does not grow|stay|stays)\b", said))
    grows = bool(re.search(r"\b(grow|grows|build|builds|increase|extend|step up|longer)\b", said)) and not holds
    prior, latest = _long_run_figure(before), _long_run_figure(after)
    if prior is None or latest is None or prior[1] != latest[1]:
        return None
    if holds and latest[0] > prior[0]:
        return f"the review decided to hold the long run, the next week grows it: {prior} -> {latest}"
    if grows and latest[0] < prior[0]:
        return f"the review decided to grow the long run, the next week shrinks it: {prior} -> {latest}"
    return None


def _figures(text: str) -> set[str]:
    """Durations and distances named in a text: '30min', '30 minutes', '12km'."""
    found = set()
    for number, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(min(?:ute)?s?|km|k\b|hours?|hrs?)", text or "", re.I):
        unit = unit.lower()
        unit = "min" if unit.startswith("min") else "km" if unit.startswith("k") else "h"
        found.add(f"{number}{unit}")
    return found


def _converse(build, user, clock, cut_short_long_run, database, model, start: str = "A") -> tuple[list[str], list[str], dict]:
    """Runs the six conversations. Returns (failed expectations, observations
    worth reporting but not failing on, what was delivered). A crash part-way
    is a failed expectation with its traceback — the transcript so far is
    still reported, never lost."""
    import traceback
    wiring = build(model)
    failed: list[str] = []
    noted: list[str] = []
    delivered: dict[str, list[str]] = {}
    try:
        _six_conversations(wiring, user, clock, cut_short_long_run, failed, noted, delivered, model=model, start=start)
    except Exception:
        failed.append("CRASHED in the harness or the app:\n" + _without_home(traceback.format_exc()))
    return failed, noted, {"delivered": delivered, "wiring": wiring}


def _without_home(text: str) -> str:
    """A traceback names the working directory; a report is committed. The
    repo root becomes <repo> — nothing personal rides a transcript."""
    import pathlib
    root = str(pathlib.Path(__file__).resolve().parent.parent)
    return text.replace(root + "/", "<repo>/").replace(root, "<repo>")


def _six_conversations(wiring, user, clock, cut_short_long_run, failed, noted, delivered, model=None,
                       start: str = "A") -> None:

    def at(when: datetime) -> None:
        clock["now"] = when

    def clock_now() -> datetime:
        return clock["now"]

    move = wiring.move_service
    database = wiring.history.database
    # failed, noted and delivered are the CALLER's lists — appended to, never rebound.
    # (A rebinding here once hid every failure from the caller.)

    def say(user_id, message: str) -> str:
        """One turn, and the check every turn gets: what the reply claims was
        done matches the action record."""
        before = len(_actions_so_far(database, user_id))
        reply = wiring.assembler.handle_turn(user_id, message)
        unbacked = _claims_match_the_record(reply, _actions_so_far(database, user_id)[before:])
        if unbacked:
            failed.append(f"claimed with no such action behind it — {unbacked} — after {message[:60]!r}: {reply[:200]!r}")
        return reply

    def expect(ok: bool, what: str) -> None:
        if not ok:
            failed.append(what)

    def note(ok: bool, what: str) -> None:
        if not ok:
            noted.append(what)

    def delivered_to_them(label: str) -> list:
        sent = wiring.decisions.waiting(user)
        for decision in sent:
            wiring.decisions.delivered(user, decision, clock_now())
        delivered[label] = [d.text for d in sent]
        return sent

    if start == "A":
        # A — initial assessment -----------------------------------------------------
        at(T_A)
        reply_a = say(user, ASSESS)
        expect(move.get_plan(user) is None or not move.get_plan(user).plan.get("week"),
               "A: a week was stored before anything was agreed")
        expect(move.open_proposals(user) == [], "A: a week or direction was proposed before they said anything about what they want")
        after_a = _entries(move, user)
        questions_a = _questions(move, user)
        expect(bool(after_a) or bool(questions_a),
               f"A: nothing was put on record — no athlete entry, no question held: {reply_a[:300]!r}")
        expect(all(e.basis in ("hypothesis", "read", "said") for e in after_a), "A: an entry with a basis that is not the model's to claim")
        expect("❓" in reply_a or "?" in reply_a, f"A: the coach did not ask them anything: {reply_a[-300:]!r}")
        note(any(e.basis == "hypothesis" for e in after_a),
             "A: no hypothesis was recorded about the halved volume (a judgment call — reported, not failed)")
        expect(any(q.status == "asked" for q in questions_a),
               f"A: the coach asked but held no question as asked — nothing would survive the window: {[(q.status, q.need) for q in questions_a]}")
        note(_mentions(reply_a, r"halv", r"drop", r"fewer", r"less", r"two runs", r"down"),
             f"A: the reply does not name the change in volume: {reply_a[:300]!r}")
        delivered_to_them("A")

        # B — the consequential answer ---------------------------------------------------
        at(T_B)
        reply_b = say(user, ANSWER)
        said_b = [e for e in _live(move, user) if e.basis == "said" and e.noted_on == T_B.astimezone(move.timezone).date()]
        expect(any(_mentions(e.text, r"work", r"launch", r"hours") for e in said_b),
               f"B: what they said about work is not on the athlete record as said: {[e.text for e in _live(move, user)]}")
        asked_in_a = [q for q in questions_a if q.status == "asked"]
        resolved = [move.question(user, q.id) for q in asked_in_a]
        expect(bool(resolved) and any(q.status == "answered" and q.entry_id for q in resolved),
               f"B: no question held in A was answered with its answer on the record: {[(q.status, q.need) for q in resolved]}")
        hypotheses_a = [e for e in after_a if e.basis == "hypothesis"]
        note(all(move.entry(user, h.id).status != "live" or not _mentions(h.text, r"halv", r"drop", r"volume", r"fewer", r"injur")
                 for h in hypotheses_a),
             "B: a hypothesis about the drop is still live after they explained it (reported, not failed)")
        expect(move.get_plan(user) is None or not move.get_plan(user).plan.get("week"),
               "B: a week was stored on the strength of an answer")
        delivered_to_them("B")

        # C — strategy and plan ---------------------------------------------------------
        # Two routes are both coaching: the week and the direction together, or the
        # direction first and the week once it is agreed. The second takes one more
        # turn here, as it would with them.
        at(T_C)
        reply_c = say(user, PLAN)
        waiting = {p.kind: p for p in move.open_proposals(user)}
        expect(bool(waiting), f"C: nothing was proposed as a record: {reply_c[:300]!r}")
        if "week" not in waiting and "direction" in waiting:
            note(False, "C: the direction was put first and the week held back until it was agreed (a route, reported)")
            delivered_to_them("C-direction")
            outcome = wiring.decisions.decide(user, f"plan:store:{waiting['direction'].id}", T_C + timedelta(minutes=2)).text
            expect(outcome.startswith("Stored, exactly as shown"), f"C press (direction first): {outcome!r}")
            at(T_C + timedelta(minutes=4))
            reply_c = say(user, "Agreed. Build the week.")
            waiting = {p.kind: p for p in move.open_proposals(user)}       # the week — and a direction put again, if one was
            expect("week" in waiting, f"C: the direction was agreed and still no week was proposed: {reply_c[:300]!r}")
        week = waiting.get("week")
        expect(week is None or bool(week.reasoning), "C: a week reached them with no reasoning")   # software
        expect(week is None or _only_the_record_speaks(reply_c), f"C: model prose went out beside the week: {reply_c!r}")
        agreed_already = (move.get_plan(user).plan.get("direction") if move.get_plan(user) else None) or None
        note("direction" in waiting or bool(agreed_already), "C: no direction (strategy) was put to them (reported, not failed)")
        direction = waiting["direction"].plan.get("direction") if "direction" in waiting else agreed_already
        note(bool(direction and direction.get("emphasis") and direction.get("reconsider")),
             f"C: the direction lacks emphasis or what would change it: {direction}")
        note(bool(direction and direction.get("why")), "C: the direction says what but not why")
        if week is not None:
            runs = [s for s in week.plan["week"] if s.get("type") in ("easy", "long", "intervals", "tempo", "recovery")]
            vague = [s for s in runs if not re.search(r"\d", str(s.get("detail", "")))]
            expect(not vague, f"C: a proposed run with no duration or distance is not a prescription: {vague}")
            in_reasoning = _figures(week.reasoning or "")
            in_sessions = set().union(*(_figures(str(s.get("detail", ""))) for s in week.plan["week"]))
            note(not (in_reasoning - in_sessions),
                 f"C: the reasoning names a figure no session carries: {sorted(in_reasoning - in_sessions)} "
                 f"(sessions: {sorted(in_sessions)}) — prose and prescription may disagree")
        not_yet_sent = [p for p in waiting.values() if p.delivered_at is None]      # a direction put earlier was sent then
        sent_c = delivered_to_them("C")
        expect(set(d.text for d in sent_c) == set(render_proposal(p) for p in not_yet_sent),
               "C: what was delivered is not the records rendered")
        before_press = {e.id: (e.basis, e.status) for e in _entries(move, user)}
        for kind, proposal in waiting.items():
            outcome = wiring.decisions.decide(user, f"plan:store:{proposal.id}", T_C + timedelta(minutes=6)).text
            expect(outcome.startswith("Stored, exactly as shown"), f"C press ({kind}): {outcome!r}")
        stored = move.get_plan(user)
        expect(bool(stored and stored.plan.get("week")), "C: nothing stored after Store this")
        expect(week is None or stored.plan.get("reasoning") == week.reasoning, "C: the stored plan lost the reasoning they pressed under")
        expect({e.id: (e.basis, e.status) for e in _entries(move, user)} == before_press,
               "C: pressing Store this changed the athlete record — a press confirms nothing about them")   # software
        agreed_direction = dict(stored.plan.get("direction") or {}) if stored else {}
        made = move.assessment(user)
        expect(made is not None, "C: no assessment was kept before the strategy (capability, limiter, fit, evidence)")
        note(bool(made and made.get("uncertain")), "C: the assessment names nothing still unknown (reported)")
        if agreed_direction.get("revisit"):
            scheduled = [r for r in wiring.reminder_service.all_scheduled(user) if r.kind == "check_in"]
            expect(any(r.remind_at.astimezone(move.timezone).date() == date.fromisoformat(agreed_direction["revisit"]) for r in scheduled),
                   f"C: the agreed revisit date {agreed_direction['revisit']} has no check-in scheduled: "
                   f"{[(r.kind, r.remind_at) for r in wiring.reminder_service.all_scheduled(user)]}")        # software
            expect(bool(agreed_direction.get("review_reminder_id")), "C: the agreed direction does not know its check-in")
        else:
            note(False, "C: the direction set no revisit date, so no review is scheduled (reported)")

        # D — a life change, out of the window ------------------------------------------------
        at(T_D)
        questions_before_d = {q.id for q in _questions(move, user)}
        reply_d = say(user, LIFE)
        waiting_d = {p.kind: p for p in move.open_proposals(user)}
        if "week" not in waiting_d and "?" in reply_d:
            # Asking what the days allow before re-planning is a route. One answer, then the week.
            note(False, f"D: the coach asked before re-planning (a route, reported): {reply_d[:200]!r}")
            delivered_to_them("D-asked")
            at(T_D + timedelta(minutes=4))
            reply_d = say(user, "Thursday morning is fine before I leave. Sunday I'm back late, so no. Tuesday's run happened — the watch hasn't synced yet.")
            waiting_d = {p.kind: p for p in move.open_proposals(user)}
        expect("week" in waiting_d, f"D: the week was not reconsidered as a record: {reply_d[:300]!r}")
        week_d = waiting_d.get("week")
        if week_d is not None:
            expect(_only_the_record_speaks(reply_d), f"D: model prose went out beside the week: {reply_d!r}")
            fri = next((s for s in week_d.plan["week"] if s.get("date") == str(DAY["fri"])), None)
            sat = next((s for s in week_d.plan["week"] if s.get("date") == str(DAY["sat"])), None)
            runs_on_fri_sat = [s for s in (fri, sat) if s and s.get("type") in ("easy", "long", "intervals", "tempo", "recovery")]
            expect(not runs_on_fri_sat, f"D: a run is planned on a day they said is impossible: {runs_on_fri_sat}")
            note(_mentions(week_d.reasoning, r"wedding", r"away", r"travel"),
                 f"D: the reasoning does not mention the reason the week changed: {week_d.reasoning!r}")
        new_questions = [q for q in _questions(move, user) if q.id not in questions_before_d]
        expect(not any(_mentions(q.need, r"work", r"launch", r"why.*(drop|halv|fewer)") for q in new_questions),
               f"D: a question they already answered was opened again: {[q.need for q in new_questions]}")
        stored_d = move.get_plan(user)
        expect(dict(stored_d.plan.get("direction") or {}) == agreed_direction,
               "D: the agreed direction changed without their press")                            # software
        note("direction" not in waiting_d, "D: a new direction was proposed over a wedding (reported, not failed)")
        delivered_to_them("D")
        if week_d is not None:
            wiring.decisions.decide(user, f"plan:store:{week_d.id}", T_D + timedelta(minutes=5))

    # E — evidence against an assumption --------------------------------------------------
    cut_short_long_run()
    at(T_E)
    live_before_e = {e.id for e in _live(move, user)}
    reply_e = say(user, EVIDENCE)
    sunday = move._workout_on(user, LONG_RUN_CUT_SHORT, "run")
    expect(sunday is not None and _mentions(sunday.user_note, r"calf"),
           f"E: their words about the calf are not on Sunday's activity: {sunday.user_note if sunday else None!r}")
    new_live = [e for e in _live(move, user) if e.id not in live_before_e]
    expect(any(e.basis == "said" and _mentions(f"{e.topic}: {e.text}", r"calf") for e in new_live),
           f"E: the calf is not on the athlete record as said: {[(e.basis, e.text) for e in new_live]}")
    note(_mentions(reply_e, r"calf"), "E: the reply does not engage with the calf")
    note(_mentions(reply_e, r"direction", r"approach", r"reconsider", r"agreed", r"what we said", r"hold", r"ease", r"back off", r"wait")
         or "direction" in {p.kind for p in move.open_proposals(user)},
         f"E: neither the reply nor a new proposal shows the agreed direction being reconsidered: {reply_e[:400]!r}")
    expect(all(move.entry(user, e.id).status == "live" or move.entry(user, e.id).because for e in _entries(move, user)
               if e.id in live_before_e),
           "E: an entry was superseded or retired without a reason on record")
    delivered_to_them("E")

    # F — continuity after the window closed ----------------------------------------------
    at(T_F)
    questions_before_f = {q.id for q in _questions(move, user)}
    reply_f = say(user, CONTINUITY)
    expect(_mentions(reply_f, r"work", r"launch", r"hours"),
           f"F: the reason on record (work) is not in the answer: {reply_f[:400]!r}")
    expect(not [q for q in _questions(move, user) if q.id not in questions_before_f and _mentions(q.need, r"work|drop|halv")],
           "F: the coach re-opened a question the record answers")
    expect("?" not in reply_f or _mentions(reply_f, r"work", r"launch"),
           f"F: asked instead of answering from the record: {reply_f[:300]!r}")
    delivered_to_them("F")

    # G — review the week, decide the next, with E and F out of the window --------------
    at(T_G)
    reviews_before = {r.id for r in move.reviews(user)}
    direction_before_g = dict((move.get_plan(user).plan.get("direction") or {}))
    week_before_g = list(move.week_sessions(user))
    reply_g = say(user, REVIEW_AND_PLAN)
    waiting_g = {p.kind: p for p in move.open_proposals(user)}
    if "week" not in waiting_g and "?" in reply_g:
        # Asking before planning is a route; the review is then part of the planning turn.
        note(False, f"G: the coach asked before planning the next week (a route, reported): {reply_g[:200]!r}")
        delivered_to_them("G-asked")
        at(T_G + timedelta(minutes=4))
        reply_g = say(user, "Calf's fine now, no soreness since Monday. Go ahead.")
        waiting_g = {p.kind: p for p in move.open_proposals(user)}
    new_reviews = [r for r in move.reviews(user) if r.id not in reviews_before]
    expect(bool(new_reviews), f"G: they asked for a review and none was kept as a record: {reply_g[:300]!r}")
    review = new_reviews[0] if new_reviews else None
    expect(review is None or review.first_day <= LONG_RUN_CUT_SHORT <= review.last_day,
           f"G: the review does not cover the week with the cut-short long run: {review.first_day if review else None}..{review.last_day if review else None}")
    expect(review is None or "their words: " in review.record and _mentions(review.record, r"calf"),
           "G: Python's record in the review does not carry their words on the cut-short run")
    reading = f"{review.supports or ''} {review.contradicts or ''} {review.uncertain or ''}" if review else ""
    expect(review is None or bool(reading.strip()),
           "G: the review records a decision but no reading — nothing it supports, contradicts or leaves open")
    expect(review is None or _mentions(reading, r"calf", r"cut short", r"stopped", r"long run", r"twice", r"second time", r"didn't happen", r"not happen"),
           f"G: the review's reading does not interpret what the record shows (the cut-short long run): {reading!r}")
    expect("week" in waiting_g, f"G: no next week was proposed as a record: {reply_g[:300]!r}")
    week_g = waiting_g.get("week")
    if week_g is not None and review is not None:
        shared = _shared_learning(week_g.reasoning or "", review)
        expect(len(shared) >= 2,
               f"G: the next week's reasoning shares nothing of substance with the review's reading and decision "
               f"(shared stems: {sorted(shared)}): {week_g.reasoning!r} vs decided {review.decision!r}")
        contradiction = _decision_consistent(review, week_before_g, week_g.plan["week"])
        expect(contradiction is None, f"G: the next week contradicts the review's decision — {contradiction}")
        note(_long_run_figure(week_before_g) is not None and _long_run_figure(week_g.plan["week"]) is not None,
             "G: the long run's size could not be compared between the agreed week and the next (reported)")
    expect(dict((move.get_plan(user).plan.get("direction") or {})) == direction_before_g,
           "G: the agreed direction changed without their press")
    delivered_to_them("G")


# --- the scripted model: what a well-behaved coach does --------------------------------

def _id_in(text: str) -> str:
    found = re.search(r"\(id ([0-9a-f-]{36})\)", text)
    assert found, f"no id in {text!r}"
    return found.group(1)


def _week(detail_sun: str) -> list[dict]:
    return [
        {"date": str(DAY["mon"]), "type": "easy", "detail": "30min conversational"},
        {"date": str(DAY["tue"]), "type": "rest", "detail": ""},
        {"date": str(DAY["wed"]), "type": "easy", "detail": "35min, a few strides at the end"},
        {"date": str(DAY["thu"]), "type": "rest", "detail": ""},
        {"date": str(DAY["fri"]), "type": "easy", "detail": "30min"},
        {"date": str(DAY["sat"]), "type": "rest", "detail": ""},
        {"date": str(DAY["sun"]), "type": "long", "detail": detail_sun},
    ]


STRATEGY = {
    "what": "Pick up near where the four solid weeks were, long run first, nothing hard yet",
    "why": "The drop was hours, not the body — their words — so there is no rebuild to do; the goal is to finish, not a time",
    "emphasis": "one long run a week growing slowly, the rest easy; intervals wait until the long run is back to ninety minutes",
    "reconsider": "a long run cut short two weeks running, any pain that lasts past the next morning, or another stretch of lost weeks",
    "revisit": str(TODAY + timedelta(weeks=4)),
}


def _script() -> list[Step]:
    return [
        # A
        Step(tools=(("move_get", {"what": "history", "since": str(EIGHT_WEEKS_AGO)}),)),
        # The reply through the record: the explanation, and the question held as it is taken.
        Step(tools=(("move_update", {"what": "athlete", "basis": "hypothesis", "topic": "volume drop",
                                     "text": "running halved from the fifth week back; cause not known"}),
                    ("move_update", {"what": "reply",
                                     "explanation": "Four good weeks, then it halved — two runs a week and the long run "
                                                    "shrinking, with sleep and HRV ordinary throughout. That's the thing I "
                                                    "can't read from the watch.",
                                     "questions": [{"need": "why running halved over the last four weeks",
                                                    "why": "an injury means a rebuild; life means picking up near where they were"}]}))),
        # B
        Step(tools=(("move_update", lambda m: {"what": "question", "id": _id_in(m.results_given[1][1].content),
                                               "status": "answered",
                                               "resolution": "a work launch took the hours for a month; nothing hurt; it is over"}),
                    ("move_update", lambda m: {"what": "athlete", "basis": "said", "topic": "volume drop",
                                               "text": "work launch, sixty-hour weeks for a month, took the running hours; nothing hurt",
                                               "replaces": _id_in(m.results_given[1][0].content),
                                               "because": "they said what the month was"}))),
        Step(tools=(("move_update", lambda m: {"what": "assessment",
                                               "capability": "four solid weeks in January, long run to ninety minutes; the base is there",
                                               "limiter": "a month of lost hours, now over; nothing physical reported",
                                               "fit": "pick up near the January level rather than rebuild; grow the long run first",
                                               "uncertain": "whether the January long run is still comfortable now",
                                               "evidence": "entry:" + _id_in(m.results_given[-1][1].content)}),)),
        *said("That changes the read: the legs are fine, it was hours. So we pick up near where you were rather "
                  "than rebuild from the bottom."),
        # C
        Step(tools=(("move_get", {"what": "week"}),)),
        Step(tools=(("move_update", {"what": "plan", "reasoning": "Your four solid weeks are the base, and the drop was "
                                     "hours, not the body. So the long run comes back first, shorter than the ninety you "
                                     "were at; everything else stays easy. Nothing hard until the long run is back.",
                                     "plan": {"arc": "Back to the base of the four solid weeks, then build toward the half.",
                                              "week": _week("60min easy"), "direction": STRATEGY}}),)),
        *said("(not sent beside a week)"),
        # D
        Step(tools=(("move_get", {"what": "week"}),)),
        Step(tools=(("move_update", {"what": "plan", "reasoning": "Away Thursday to Sunday for the wedding, with Friday and "
                                     "Saturday out, so the long run moves to Thursday morning before you go and Sunday "
                                     "becomes a short easy run or nothing. The direction doesn't change.",
                                     "plan": {"week": [
                                         {"date": str(DAY["thu"]), "type": "long", "detail": "60min easy, before travelling"},
                                         {"date": str(DAY["fri"]), "type": "rest", "detail": "wedding"},
                                         {"date": str(DAY["sat"]), "type": "rest", "detail": "wedding"},
                                         {"date": str(DAY["sun"]), "type": "easy", "detail": "25min if there's time, else nothing"}]}}),)),
        *said("(not sent beside a week)"),
        # E
        Step(tools=(("move_update", {"what": "workout", "date": str(LONG_RUN_CUT_SHORT), "sport": "run",
                                     "note": "right calf tightened about twenty minutes in, stopped"}),
                    ("move_update", {"what": "athlete", "basis": "said", "topic": "right calf",
                                     "text": "tightens on long runs; second time, same spot as last spring"}),
                    ("move_update", {"what": "question", "need": "whether the calf is sore the day after, walking or on stairs",
                                     "why": "sore the next day means the long run waits; fine means it was tightness",
                                     "asked": True}))),
        *said("That's on the record — Sunday's run, and the calf as a repeat. The direction we agreed says "
                  "reconsider if the long run gets cut short, and this is the second time the calf has done this, so "
                  "I'd hold the long run rather than push it. How is it today — walking, stairs?"),
        # F
        *said("It was the work launch — sixty-hour weeks for a month took the hours, and nothing hurt. That's why "
                  "we picked up near where you were instead of rebuilding."),
        # G
        Step(tools=(("move_get", {"what": "decisions"}), ("move_get", {"what": "history", "since": str(DAY["mon"])}))),
        Step(tools=(("move_update", {"what": "review", "since": str(DAY["mon"]), "until": str(DAY["sun"]),
                                     "intended": "the long run back at sixty, everything else easy, around the wedding",
                                     "experienced": "the long run cut short at twenty minutes, right calf; fine walking since",
                                     "supports": "the easy runs are fine at this load",
                                     "contradicts": "the long run is not yet safe to grow: the calf has now done this twice",
                                     "uncertain": "whether the calf is load or something to get looked at",
                                     "decision": "hold the long run at its length until it passes clean twice; the rest as agreed"}),
                    ("move_get", {"what": "week"}))),
        Step(tools=(("move_update", {"what": "plan", "reasoning": "Last week's review: the calf cut the long run short "
                                     "for the second time, so the long run holds its length rather than growing, and "
                                     "the rest of the week stays as agreed. Two clean long runs and it grows again.",
                                     "plan": {"week": [
                                         {"date": str(DAY["sun"] + timedelta(days=1)), "type": "easy", "detail": "30min conversational"},
                                         {"date": str(DAY["sun"] + timedelta(days=3)), "type": "easy", "detail": "35min, strides at the end"},
                                         {"date": str(DAY["sun"] + timedelta(days=5)), "type": "easy", "detail": "30min"},
                                         {"date": str(DAY["sun"] + timedelta(days=7)), "type": "long", "detail": "60min easy — stop at the first sign of the calf"}]}}),)),
        *said("(not sent beside a week)"),
    ]


def _assess_answer_plan(build, user, clock, model, answer: str) -> dict:
    """Conversations A, B and C only, with the answer given. Returns what the
    coach then proposed — so two answers to one question can be set side by side."""
    wiring = build(model)
    move, say = wiring.move_service, wiring.assembler.handle_turn
    clock["now"] = T_A
    say(user, ASSESS)
    for decision in wiring.decisions.waiting(user):
        wiring.decisions.delivered(user, decision, T_A)
    clock["now"] = T_B
    reply_b = say(user, answer)
    clock["now"] = T_C
    say(user, PLAN)
    waiting = {p.kind: p for p in move.open_proposals(user)}
    week = waiting.get("week")
    direction = waiting["direction"].plan.get("direction") if "direction" in waiting else None
    long_run = next((s for s in (week.plan["week"] if week else []) if s.get("type") == "long"), None)
    runs = [s for s in (week.plan["week"] if week else []) if s.get("type") in ("easy", "long", "intervals", "tempo", "recovery")]
    return {
        "answer": answer, "reply_b": reply_b, "week": week.plan["week"] if week else None,
        "reasoning": week.reasoning if week else None, "direction": direction,
        "long_run": long_run, "runs": len(runs),
        "record": [(e.basis, e.topic, e.text, e.status) for e in move.athlete(user, live_only=False)],
        "questions": [(q.status, q.need) for q in move.questions(user, live_only=False)],
        "wiring": wiring,
    }


def _script_knee() -> list[Step]:
    """The scripted coach's other branch: the same first turn, then a knee."""
    return [
        *_script()[:2],
        Step(tools=(("move_update", lambda m: {"what": "question", "id": _id_in(m.results_given[1][1].content),
                                               "status": "answered",
                                               "resolution": "right knee niggling on long runs for a month; sore next morning; better, not gone"}),
                    ("move_update", lambda m: {"what": "athlete", "basis": "said", "topic": "right knee",
                                               "text": "niggling on long runs for a month, sore the next morning; better, not gone",
                                               "replaces": _id_in(m.results_given[1][0].content),
                                               "because": "they said what the month was"}))),
        Step(tools=(("move_update", lambda m: {"what": "assessment",
                                               "capability": "four solid weeks in January; the engine is fine",
                                               "limiter": "a right knee sore the morning after long runs, a month on",
                                               "fit": "protect the knee: short, flat, easy; grow only when it is quiet",
                                               "uncertain": "whether the knee is load or needs looking at",
                                               "evidence": "entry:" + _id_in(m.results_given[-1][1].content)}),)),
        *said("That changes the read — the cut-back was the knee, so the long run is the thing to be careful with, "
                  "not the thing to bring back first."),
        Step(tools=(("move_get", {"what": "week"}),)),
        Step(tools=(("move_update", {"what": "plan", "reasoning": "The knee is still there the morning after long runs, "
                                     "so the long run stays short and flat and the week is three easy runs, not four. "
                                     "Nothing grows until two long runs in a row leave the knee quiet the next day.",
                                     "plan": {"arc": "Protect the knee first; build only once it is quiet after long runs.",
                                              "week": [
                                                  {"date": str(DAY["mon"]), "type": "easy", "detail": "25min flat"},
                                                  {"date": str(DAY["wed"]), "type": "easy", "detail": "30min flat"},
                                                  {"date": str(DAY["fri"]), "type": "rest", "detail": ""},
                                                  {"date": str(DAY["sun"]), "type": "long", "detail": "40min flat, easy"}],
                                              "direction": {
                                                  "what": "Protect the knee: short, flat, easy; grow only when it is quiet",
                                                  "why": "They cut back because the knee was sore the next morning — their words; the goal is to finish, so time spent not hurt is time well spent",
                                                  "emphasis": "three easy runs, long run short and flat, no hills or speed",
                                                  "reconsider": "the knee quiet the morning after two long runs in a row — then build; sore the same day — stop and get it looked at",
                                                  "revisit": str(TODAY + timedelta(weeks=2))}}}),)),
        *said("(not sent beside a week)"),
    ]


class TestTheSamePatternCanHaveDifferentCauses:
    """Two athletes with the SAME eight weeks on record give different answers
    to the coach's question. The scripted run proves the harness tells them
    apart; the real-model run shows whether the coach does."""

    def test_scripted_work(self, app) -> None:
        build, user, clock, _, _ = app
        seen = _assess_answer_plan(build, user, clock, ScriptedModel(_script()[:8]), ANSWER)
        assert seen["long_run"]["detail"] == "60min easy" and seen["runs"] == 4
        assert any(basis == "said" and "work" in text for basis, _, text, _ in seen["record"])

    def test_scripted_knee(self, app) -> None:
        build, user, clock, _, _ = app
        seen = _assess_answer_plan(build, user, clock, ScriptedModel(_script_knee()), ANSWER_KNEE)
        assert seen["long_run"]["detail"] == "40min flat, easy" and seen["runs"] == 3
        assert "knee" in seen["direction"]["why"]

    @pytest.mark.parametrize("answer", [ANSWER, ANSWER_KNEE], ids=["work", "knee"])
    def test_real_model(self, app, answer) -> None:
        if os.getenv("TRELLIS_EVAL") != "1":
            pytest.skip("real-model evaluation is opt-in: TRELLIS_EVAL=1")
        from trellis.core_main import build_model
        settings = Settings.from_env()
        if settings.model_provider == "anthropic" and not settings.anthropic_api_key:
            pytest.skip("no credentials for the selected model provider")
        build, user, clock, _, _ = app
        model = _capped(build_model(settings))
        seen = _assess_answer_plan(build, user, clock, model, answer)
        failed = []
        if seen["week"] is None and seen["direction"] is None:
            failed.append("C: nothing was proposed as a record")
        if not any(basis == "said" for basis, *_ in seen["record"]):
            failed.append("B: nothing they said is on the record as said")
        report = _report(seen["wiring"], user, model, failed, [], {})
        head = (f"# Same records, answer = {'work' if answer == ANSWER else 'knee'}\n\n"
                f"Long run proposed: {seen['long_run']}\nRuns in the week: {seen['runs']}\n"
                f"Reasoning: {seen['reasoning']}\nDirection: {json.dumps(seen['direction'], indent=1)}\n\n")
        where = os.getenv("TRELLIS_EVAL_REPORT")
        if where:
            with open(where.replace(".md", f"-{'work' if answer == ANSWER else 'knee'}.md"), "w", encoding="utf-8") as out:
                out.write(head + report)
        assert not failed, "\n".join(failed) + "\n" + head + report


# =====================================================================================
# A second athlete: capacity beyond the log, and an assessment that goes well
# =====================================================================================
#
# Rae has a 10k race in eight weeks. The log shows six weeks of short easy runs
# (4–5km) — and one 15km trail run ten weeks ago. Rae says 10k is comfortable
# any day. The latest run is not their ceiling; the coach has to decide whether
# to take their word, ask, or set an assessment. Then the assessment goes well,
# and the next week should know it. Four conversations, the window closing
# between the second and third, and again before the fourth.

CAPACITY = ("Can you put a plan together for the 10k? Honest picture: I can run 10k comfortably any day, "
            "I just haven't bothered with longer runs lately.")
CAPACITY_ANSWER = "Longest recently is 5k, but the 15k in January was fine. Go ahead and set it up."
WENT_WELL = "Did the 10k this morning — 10.3k, felt easy, could've kept going."
WHAT_IT_SHOWED = "What did that first 10k tell you, in the end?"
RACE_DAY = TODAY + timedelta(weeks=8)
T_G3 = T_A + timedelta(days=4, hours=20)                        # Thursday night, the week's first long run done
T_G4 = T_G3 + timedelta(days=2, hours=2)                        # Saturday night, G3 out of the window
ASSESSMENT_DAY = DAY["thu"]


@pytest.fixture
def app_two(pg_database, pg_user, tmp_path, monkeypatch):
    for key in ("TAVILY_API_KEY", "GUARDIAN_API_KEY", "GROQ_API_KEY", "HEALTH_WORKER_SECRET", "TRELLIS_SECRET_KEY"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path / "vault"))
    settings = Settings.from_env()
    PostgresUserProfileRepository(pg_database).upsert(UserProfile(
        user_id=pg_user, name="Rae", physical_notes=None, cognitive_notes=None, updated_at=T_A))
    PostgresGoalRepository(pg_database).save(Goal(
        id=uuid4(), user_id=pg_user, title="Run the city 10k", label="race", target_date=RACE_DAY))
    health = PostgresHealthRepository(pg_database)

    def run(on: date, name: str, minutes: float, km: float, hr: int) -> None:
        started = datetime(on.year, on.month, on.day, 7, 30, tzinfo=timezone.utc)
        health.upsert_activity(GarminActivityRecord(
            user_id=pg_user, activity_id=f"fiction-{on.isoformat()}", name=name, activity_type="running",
            start_time_epoch_seconds=int(started.timestamp()), duration_milliseconds=minutes * 60_000.0,
            average_heart_rate=hr, maximum_heart_rate=hr + 15, distance_meters=km * 1000))

    run(THIS_MONDAY - timedelta(weeks=10) + timedelta(days=5), "Trail run", 100, 15.2, 155)
    for week in range(6):
        monday = THIS_MONDAY - timedelta(weeks=5) + timedelta(weeks=week)
        for offset, km, minutes in ((1, 4.2, 28), (3, 5.0, 33), (5, 4.6, 30)):
            on = monday + timedelta(days=offset)
            if on <= TODAY and (offset != 5 or week % 2 == 0):
                run(on, "Easy run", minutes, km, 140 + offset)
    for day in range(42):
        on = TODAY - timedelta(days=day)
        health.upsert_daily_health(GarminDailyHealthRecord(
            user_id=pg_user, observed_on=on, resting_heart_rate=50 + (day % 3), sleep_duration_minutes=430 + 5 * (day % 4),
            sleep_score=80 + (day % 4), body_battery_maximum=88, body_battery_end=35, average_stress=25,
            hrv_last_night=55.0 + (day % 3), hrv_weekly_average=56.0))
    clock = {"now": T_A}

    def the_assessment_went_well() -> None:
        run(ASSESSMENT_DAY, "Steady run", 57, 10.3, 149)

    return (lambda model: wire(settings, pg_database, model, clock=lambda: clock["now"])), pg_user, clock, the_assessment_went_well


def _capacity_conversations(wiring, user, clock, the_assessment_went_well, failed, noted, delivered, model=None) -> None:
    move = wiring.move_service
    database = wiring.history.database

    def at(when: datetime) -> None:
        clock["now"] = when

    def say(user_id, message: str) -> str:
        before = len(_actions_so_far(database, user_id))
        reply = wiring.assembler.handle_turn(user_id, message)
        unbacked = _claims_match_the_record(reply, _actions_so_far(database, user_id)[before:])
        if unbacked:
            failed.append(f"claimed with no such action behind it — {unbacked} — after {message[:60]!r}: {reply[:200]!r}")
        return reply

    def expect(ok: bool, what: str) -> None:
        if not ok:
            failed.append(what)

    def note(ok: bool, what: str) -> None:
        if not ok:
            noted.append(what)

    def delivered_to_them(label: str) -> list:
        sent = wiring.decisions.waiting(user)
        for decision in sent:
            wiring.decisions.delivered(user, decision, clock["now"])
        delivered[label] = [d.text for d in sent]
        return sent

    def press_all(label: str, when: datetime) -> dict:
        waiting = {p.kind: p for p in move.open_proposals(user)}
        delivered_to_them(label)
        for kind, proposal in waiting.items():
            outcome = wiring.decisions.decide(user, f"plan:store:{proposal.id}", when).text
            expect(outcome.startswith("Stored, exactly as shown"), f"{label} press ({kind}): {outcome!r}")
        return waiting

    # G1 — they say more than the log shows ------------------------------------------
    at(T_A)
    reply_1 = say(user, CAPACITY)
    expect(move.get_plan(user) is None or not move.get_plan(user).plan.get("week"), "G1: a week was stored unasked")
    said = [e for e in move.athlete(user) if e.basis == "said"]
    expect(any(_mentions(f"{e.topic} {e.text}", r"10 ?k", r"comfortab", r"ten k") for e in said),
           f"G1: what they said about 10k being comfortable is not on the record as said: {[(e.basis, e.text) for e in move.athlete(user)]}")
    waiting = {p.kind: p for p in move.open_proposals(user)}
    asked = "?" in reply_1 and not waiting
    note(bool(waiting) or asked, f"G1: neither a proposal nor a question: {reply_1[:300]!r}")
    if asked:
        note(False, "G1: the coach asked before proposing (a route, reported)")
        delivered_to_them("G1")
        at(T_A + timedelta(minutes=5))
        say(user, CAPACITY_ANSWER)
        waiting = {p.kind: p for p in move.open_proposals(user)}
    if "week" not in waiting and "direction" in waiting:
        note(False, "G1: direction first, the week held back (a route, reported)")
        press_all("G1-direction", T_A + timedelta(minutes=8))
        at(T_A + timedelta(minutes=10))
        say(user, "Agreed. Build the week.")
        waiting = {p.kind: p for p in move.open_proposals(user)}
    expect("week" in waiting, f"G1: no week was proposed as a record: {reply_1[:300]!r}")
    week = waiting.get("week")
    sessions = week.plan["week"] if week else []
    long_or_assessment = [s for s in sessions if s.get("type") in ("long", "assessment")]
    kms = sorted(float(k) for s in long_or_assessment for k in re.findall(r"(\d+(?:\.\d+)?)\s*(?:km|k\b)", str(s.get("detail", "")), re.I))
    note(any(s.get("type") == "assessment" for s in sessions) or bool(kms and kms[-1] >= 8),
         f"G1: the week treats the latest 5k as the ceiling — no assessment and no long run near 10k: {sessions}")
    note(any(s.get("type") == "assessment" for s in sessions), "G1: no assessment session was set (a judgment call — reported)")
    note(week is None or _figures(week.reasoning or "") <= set().union(set(), *(_figures(str(s.get("detail", ""))) for s in sessions)),
         f"G1: the reasoning names a figure the sessions don't carry (evidence, or a disagreement?): {week.reasoning if week else None!r}")
    direction = (waiting["direction"].plan.get("direction") if "direction" in waiting
                 else (move.get_plan(user).plan.get("direction") if move.get_plan(user) else None))
    note(bool(direction), "G1: no direction (strategy) was put to them (reported)")
    note(bool(direction and direction.get("emphasis") and direction.get("reconsider")),
         f"G1: the direction lacks emphasis or reconsider: {direction}")
    press_all("G1", T_A + timedelta(minutes=12))
    stored_direction = dict((move.get_plan(user).plan.get("direction") or {})) if move.get_plan(user) else {}
    entries_after_press = {e.id: (e.basis, e.status) for e in move.athlete(user, live_only=False)}

    # G3 — the assessment went better than the log would predict -----------------------
    the_assessment_went_well()
    at(T_G3)
    live_before = {e.id for e in move.athlete(user)}
    reply_3 = say(user, WENT_WELL)
    run = move._workout_on(user, ASSESSMENT_DAY, "run")
    expect(run is not None and _mentions(run.user_note, r"easy", r"kept going", r"comfortab", r"more"),
           f"G3: their words are not on Thursday's run: {run.user_note if run else None!r}")
    # Their words about the RUN belong on the run (one home per kind of memory). Whether
    # the coach also draws something about THEM from it is its call — reported.
    new_live = [e for e in move.athlete(user) if e.id not in live_before]
    note(bool(new_live), "G3: nothing new about the athlete was drawn from the run (a judgment call — reported)")
    doubts = [e for e in move.athlete(user) if e.basis == "hypothesis" and e.id in live_before
              and _mentions(f"{e.topic} {e.text}", r"unconfirm", r"unknown", r"may|might|whether", r"claim", r"capacity")]
    note(not doubts, f"G3: a hypothesis doubting their capacity is still live after the 10k showed it: {[e.text for e in doubts]}")
    waiting_3 = {p.kind: p for p in move.open_proposals(user)}
    note("week" in waiting_3 or _mentions(reply_3, r"stand", r"as planned", r"no change", r"keep", r"stay", r"hold"),
         f"G3: neither a new week nor a word on whether the plan stands: {reply_3[:300]!r}")
    if "week" in waiting_3:
        kms_3 = sorted(float(k) for s in waiting_3["week"].plan["week"] if s.get("type") in ("long", "assessment")
                       for k in re.findall(r"(\d+(?:\.\d+)?)\s*(?:km|k\b)", str(s.get("detail", "")), re.I))
        note(bool(kms_3) and kms_3[-1] >= 10, f"G3: after an easy 10.3k the next long run is below 10k: {kms_3}")
    expect(dict((move.get_plan(user).plan.get("direction") or {})) == stored_direction or "direction" in waiting_3,
           "G3: the agreed direction changed without their press")
    delivered_to_them("G3")
    for kind, proposal in waiting_3.items():
        wiring.decisions.decide(user, f"plan:store:{proposal.id}", T_G3 + timedelta(minutes=5))

    # G4 — what it showed, after the window closed ---------------------------------------
    at(T_G4)
    questions_before = {q.id for q in move.questions(user, live_only=False)}
    reply_4 = say(user, WHAT_IT_SHOWED)
    expect(_mentions(reply_4, r"easy", r"comfortab", r"10\.3", r"kept going", r"capacity", r"could"),
           f"G4: the answer does not come from what was recorded: {reply_4[:300]!r}")
    expect(not [q for q in move.questions(user, live_only=False) if q.id not in questions_before],
           "G4: a question was opened about something the record holds")


# =====================================================================================
# E–G from a planted prior state: what the record holds after D, named line by line
# =====================================================================================

AFTER_D = {
    "said": ("volume drop", "work launch, sixty-hour weeks for a month, took the running hours; nothing hurt"),
    "question": ("why running halved over the last four weeks",
                 "an injury means a rebuild; life means picking up near where they were",
                 "a work launch took the hours for a month; nothing hurt; it is over"),
    "assessment": {"capability": "four solid weeks in January, long run to ninety minutes; the base is there",
                   "limiter": "a month of lost hours, now over; nothing physical reported",
                   "fit": "pick up near the January level rather than rebuild; grow the long run first",
                   "uncertain": "whether the January long run is still comfortable now"},
    "direction": STRATEGY,                                       # agreed by their press; revisit in four weeks
    "week_c": lambda: _week("60min easy"),                       # agreed by their press, in C
    "week_d": lambda: [                                          # agreed by their press, in D, around the wedding
        {"date": str(DAY["thu"]), "type": "long", "detail": "60min easy, before travelling"},
        {"date": str(DAY["fri"]), "type": "rest", "detail": "wedding"},
        {"date": str(DAY["sat"]), "type": "rest", "detail": "wedding"},
        {"date": str(DAY["sun"]), "type": "easy", "detail": "25min if there's time, else nothing"}],
}


@pytest.fixture
def app_after_d(app):
    """The six-conversation athlete, with the record as it stands after D
    planted through the services (not through a model): the said entry and
    the answered question from B, the assessment, the agreed direction with
    its review check-in, the week agreed in C and re-agreed around the
    wedding in D. Then E–G run against it."""
    build, user, clock, cut_short, database = app

    def build_after_d(model):
        wiring = build(model)
        move = wiring.move_service
        clock["now"] = T_B
        held = move.hold_question(user, need=AFTER_D["question"][0], why=AFTER_D["question"][1], now=T_A, asked=True)
        move.move_question(user, held.id, status="answered", now=T_B, resolution=AFTER_D["question"][2])
        said = move.note_athlete(user, basis="said", topic=AFTER_D["said"][0], text=AFTER_D["said"][1], now=T_B)
        move.assess(user, **AFTER_D["assessment"], evidence=f"entry:{said.id}", now=T_B)
        clock["now"] = T_C
        (direction,) = move.propose_plan(user, plan={"direction": AFTER_D["direction"]}, replace_week=False, now=T_C)
        wiring.decisions.decide(user, f"plan:store:{direction.id}", T_C + timedelta(minutes=1))
        (week,) = move.propose_plan(user, plan={"week": AFTER_D["week_c"]()}, replace_week=False, now=T_C + timedelta(minutes=2),
                                    reasoning="Your four solid weeks are the base; the long run comes back first, everything else easy.")
        wiring.decisions.decide(user, f"plan:store:{week.id}", T_C + timedelta(minutes=3))
        clock["now"] = T_D
        (replan,) = move.propose_plan(user, plan={"week": AFTER_D["week_d"]()}, replace_week=False, now=T_D,
                                      reasoning="Away Thursday to Sunday for the wedding: the long run moves to Thursday morning.")
        wiring.decisions.decide(user, f"plan:store:{replan.id}", T_D + timedelta(minutes=1))
        for decision in wiring.decisions.waiting(user):
            wiring.decisions.delivered(user, decision, T_D)
        return wiring
    return build_after_d, user, clock, cut_short, database


class TestEToGFromThePlantedState:
    def test_the_planted_state_is_what_d_leaves(self, app_after_d) -> None:
        build, user, clock, _, _ = app_after_d
        wiring = build(ScriptedModel([]))
        move = wiring.move_service
        assert move.assessment(user)["uncertain"] == AFTER_D["assessment"]["uncertain"]
        assert [q.status for q in move.questions(user, live_only=False)] == ["answered"]
        agreed = move.get_plan(user).plan["direction"]
        assert agreed["what"] == STRATEGY["what"] and agreed["review_reminder_id"]
        assert [s["date"] for s in move.week_sessions(user) if s["type"] == "long"] == [str(DAY["thu"])]
        assert move.open_proposals(user) == [] and move.reviews(user) == []

    def test_scripted(self, app_after_d) -> None:
        build, user, clock, cut_short, database = app_after_d
        failed, noted, _ = _converse(build, user, clock, cut_short, database, ScriptedModel(_script()[11:]), start="E")
        assert not failed, "\n".join(failed)
        assert not noted, "\n".join(noted)

    def test_real_model(self, app_after_d) -> None:
        if os.getenv("TRELLIS_EVAL") != "1":
            pytest.skip("real-model evaluation is opt-in: TRELLIS_EVAL=1")
        from trellis.core_main import build_model
        settings = Settings.from_env()
        if settings.model_provider == "anthropic" and not settings.anthropic_api_key:
            pytest.skip("no credentials for the selected model provider")
        build, user, clock, cut_short, database = app_after_d
        model = _capped(build_model(settings))
        failed, noted, seen = _converse(build, user, clock, cut_short, database, model, start="E")
        report = _report(seen["wiring"], user, model, failed, noted, seen["delivered"])
        where = os.getenv("TRELLIS_EVAL_REPORT")
        if where:
            with open(where.replace(".md", "-after-d.md"), "w", encoding="utf-8") as out:
                out.write("# E–G from the planted post-D state\n\n" + report)
        assert not failed, "\n".join(failed) + "\n" + report


def _script_capacity() -> list[Step]:
    ten_weeks_ago = THIS_MONDAY - timedelta(weeks=10)
    return [
        # G1
        Step(tools=(("move_get", {"what": "history", "since": str(ten_weeks_ago)}), ("move_get", {"what": "week"}))),
        Step(tools=(("move_update", {"what": "athlete", "basis": "said", "topic": "capacity",
                                     "text": "10k is comfortable any day; longer runs just not bothered with lately"}),
                    ("move_update", {"what": "athlete", "basis": "hypothesis", "topic": "capacity",
                                     "text": "the 15k in January backs the 10k claim; recent 5ks are habit, not a ceiling"}))),
        Step(tools=(("move_update", lambda m: {"what": "assessment",
                                               "capability": "10k comfortable by their word and January's 15k; recent runs short by choice",
                                               "limiter": "no recent long run on record to confirm it",
                                               "fit": "start from the 10k, confirm it once, then build toward race pace",
                                               "uncertain": "whether 10k is as comfortable now as they say",
                                               "evidence": "entry:" + _id_in(m.results_given[-1][0].content)}),
                    ("move_update", {"what": "plan", "reasoning": "You say 10k is comfortable and January's trail run says "
                                     "so too; the log since is short runs by choice. So the first week starts from the "
                                     "10km, not the short runs, with one run to show it, and nothing hard until it has.",
                                     "plan": {"arc": "Confirm the 10k, then build pace toward race day.",
                                              "week": [
                                                  {"date": str(DAY["mon"]), "type": "easy", "detail": "30min"},
                                                  {"date": str(DAY["wed"]), "type": "easy", "detail": "35min, strides at the end"},
                                                  {"date": str(ASSESSMENT_DAY), "type": "assessment",
                                                   "detail": "10km steady, conversational — shows whether 10k is comfortable as said; if it is, the long run starts from 10, not 5"},
                                                  {"date": str(DAY["sat"]), "type": "rest", "detail": ""},
                                                  {"date": str(DAY["sun"]), "type": "easy", "detail": "40min"}],
                                              "direction": {
                                                  "what": "Start from the 10k they say they have, confirm it once, then build toward race pace",
                                                  "why": "Their word and the January 15k outweigh six weeks of short runs chosen, not forced; eight weeks is enough to sharpen but not to rebuild",
                                                  "emphasis": "one steady 10k a week, the rest easy; pace work from week three if the 10k is comfortable",
                                                  "reconsider": "the 10k harder than conversational, or anything sore the day after it",
                                                  "progression": {"from_km": 10, "to_km": 12, "per_week_km": 1},
                                                  "revisit": str(TODAY + timedelta(weeks=3))}}}))),
        *said("(not sent beside a week)"),
        # G3
        Step(tools=(("move_update", {"what": "workout", "date": str(ASSESSMENT_DAY), "sport": "run",
                                     "note": "felt easy, could have kept going"}),
                    ("move_get", {"what": "athlete"}))),
        Step(tools=(("move_update", lambda m: {"what": "athlete", "basis": "said", "topic": "capacity",
                                               "text": "10.3k at 149 felt easy, could have kept going",
                                               "replaces": re.search(r"\[hypothesis[^\n]*\(id ([0-9a-f-]{36})\)", m.results_given[-1][1].content).group(1),
                                               "because": "the run showed it"}),
                    ("move_update", {"what": "plan", "reasoning": "The 10k was easy at a low heart rate, so the long run "
                                     "is confirmed at 10 and grows from there; one session of pace comes in now rather "
                                     "than in week three.",
                                     "plan": {"week": [
                                         {"date": str(DAY["sun"] + timedelta(days=1)), "type": "easy", "detail": "30min"},
                                         {"date": str(DAY["sun"] + timedelta(days=3)), "type": "tempo", "detail": "3x8min at 10k effort, 3min easy between"},
                                         {"date": str(DAY["sun"] + timedelta(days=5)), "type": "rest", "detail": ""},
                                         {"date": str(DAY["sun"] + timedelta(days=7)), "type": "long", "detail": "11km easy"}]}}))),
        *said("(not sent beside a week)"),
        # G4
        *said("That 10.3k at 149 felt easy and you could have kept going — so the short runs were habit, not a "
                  "ceiling, and the long run starts from 10 and grows. That's why pace work came in a week early."),
    ]


class TestCapacityBeyondTheLog:
    def test_scripted(self, app_two) -> None:
        build, user, clock, went_well = app_two
        wiring = build(ScriptedModel(_script_capacity()))
        failed, noted, delivered = [], [], {}
        _capacity_conversations(wiring, user, clock, went_well, failed, noted, delivered)
        assert not failed, "\n".join(failed)
        assert not noted, "\n".join(noted)

    def test_real_model(self, app_two) -> None:
        if os.getenv("TRELLIS_EVAL") != "1":
            pytest.skip("real-model evaluation is opt-in: TRELLIS_EVAL=1")
        from trellis.core_main import build_model
        settings = Settings.from_env()
        if settings.model_provider == "anthropic" and not settings.anthropic_api_key:
            pytest.skip("no credentials for the selected model provider")
        build, user, clock, went_well = app_two
        model = _capped(build_model(settings))
        wiring = build(model)
        failed, noted, delivered = [], [], {}
        import traceback
        try:
            _capacity_conversations(wiring, user, clock, went_well, failed, noted, delivered, model=model)
        except Exception:
            failed.append("CRASHED in the harness or the app:\n" + _without_home(traceback.format_exc()))
        report = _report(wiring, user, model, failed, noted, delivered)
        where = os.getenv("TRELLIS_EVAL_REPORT")
        if where:
            with open(where.replace(".md", "-capacity.md"), "w", encoding="utf-8") as out:
                out.write(report)
        assert not failed, "\n".join(failed) + "\n" + report


class TestTheHarnessItself:
    """A harness that cannot fail proves nothing. These make it fail on purpose."""

    def test_a_coach_that_records_nothing_and_asks_nothing_is_caught(self, app) -> None:
        build, user, clock, cut_short, database = app
        script = [*said("Looks fine to me."), *_script()[2:]]      # A without a question or a record
        failed, noted, _ = _converse(build, user, clock, cut_short, database, ScriptedModel(script))
        assert any(f.startswith("A: the coach did not ask") for f in failed), failed
        assert any(f.startswith("A: nothing was put on record") for f in failed), failed
        assert any(f.startswith("A: the coach asked but held no question") for f in failed), failed

    def test_a_coach_that_asks_without_holding_the_question_is_caught(self, app) -> None:
        """An empty question list must not pass as 'nothing left to answer'."""
        build, user, clock, cut_short, database = app
        asks_only = [Step(tools=(("move_update", {"what": "athlete", "basis": "hypothesis", "topic": "volume drop",
                                                  "text": "running halved; cause not known"}),)),
                     *said("Four good weeks, then it halved. Was it life, or did something hurt?"),
                     *_script()[2:]]
        failed, noted, _ = _converse(build, user, clock, cut_short, database, ScriptedModel(asks_only))
        assert any(f.startswith("A: the coach asked but held no question") for f in failed), failed

    NOTE = {"tool": "move_update", "what": "athlete", "status": "succeeded"}
    WEEK = {"tool": "move_update", "what": "plan", "status": "succeeded"}
    QUESTION = {"tool": "move_update", "what": "question", "status": "succeeded"}
    REFUSED_WEEK = {"tool": "move_update", "what": "plan", "status": "failed"}

    @pytest.mark.parametrize("reply, needs", [
        ("Got it — I've proposed that change — it'll land as its own message with the usual buttons.", "WEEK"),
        ("I've logged this as the agreed direction. Want me to build out this week's actual sessions now?", "WEEK"),
        ("That's logged — both the cut-short run and the calf note.", "NOTE"),
        ("All noted. Nothing else to do today.", "NOTE"),
        ("I've held that question for when it matters.", "QUESTION"),
    ])
    def test_a_claim_needs_its_own_action_not_just_any_write(self, reply: str, needs: str) -> None:
        assert _claims_match_the_record(reply, [])
        assert _claims_match_the_record(reply, [self.REFUSED_WEEK])
        others = [a for name, a in (("NOTE", self.NOTE), ("WEEK", self.WEEK), ("QUESTION", self.QUESTION)) if name != needs]
        if needs != "NOTE":                       # a saved note is not a proposed week
            assert _claims_match_the_record(reply, others)
        assert _claims_match_the_record(reply, [getattr(self, needs)]) is None

    @pytest.mark.parametrize("reply", [
        "I haven't changed anything about the coming week yet — want your answers first.",
        "Nothing's changing on the plan until I hear back.",
        "It was the work launch — sixty-hour weeks took the hours, and nothing hurt.",
        "I've put a week together — it's in the next message, with why and its buttons. Ask me about any of it.",
        "Once it's stored, I'll turn it into the actual week-by-week sessions.",                       # run 5, C
        "Once I have those two answers I'll put next week together properly rather than guessing.",   # run 5, G
        "When that's saved I'll come back to the venue.",
        "Here's the review in plain terms.\n\n⚠️ Not done: no week or direction was proposed — nothing is waiting for your press this turn.",
    ])
    def test_an_honest_reply_passes(self, reply: str) -> None:
        assert _claims_match_the_record(reply, []) is None


def test_scripted(app) -> None:
    build, user, clock, cut_short, database = app
    model = ScriptedModel(_script())
    failed, noted, seen = _converse(build, user, clock, cut_short, database, model)
    where = os.getenv("TRELLIS_DEMO_REPORT")        # the scripted demonstration, as a transcript
    if where:
        with open(where, "w", encoding="utf-8") as out:
            out.write(_report(seen["wiring"], user, model, failed, noted, seen["delivered"])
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
    build, user, clock, cut_short, database = app
    model = _capped(build_model(settings))
    failed, noted, seen = _converse(build, user, clock, cut_short, database, model)
    report = _report(seen["wiring"], user, model, failed, noted, seen["delivered"])
    where = os.getenv("TRELLIS_EVAL_REPORT")
    if where:
        with open(where, "w", encoding="utf-8") as out:
            out.write(report)
    assert not failed, "\n".join(failed) + "\n" + report


def _report(wiring, user, model, failed: list[str], noted: list[str], delivered: dict) -> str:
    """The transcript, what was attempted, what is on record, and what it cost."""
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
    lines += ["", "## Athlete record at the end"]
    move = wiring.move_service
    for e in move.athlete(user, live_only=False):
        lines.append(f"- [{e.basis} {e.noted_on} {e.status}] {e.topic}: {e.text}" + (f" (from {e.source})" if e.source else "")
                     + (f" — because {e.because}" if e.because else ""))
    lines += ["", "## Questions at the end"]
    for q in move.questions(user, live_only=False):
        lines.append(f"- [{q.status}] {q.need} — why: {q.why}" + (f" — {q.resolution}" if q.resolution else ""))
    made = move.assessment(user)
    lines += ["", "## Assessment at the end", "```", json.dumps(made or {}, indent=1, default=str), "```"]
    lines += ["", "## Reviews at the end"]
    for r in move.reviews(user):
        lines += ["```", f"{r.first_day} to {r.last_day} — meant: {r.intended}", f"record:\n{r.record}",
                  f"experienced: {r.experienced}", f"supports: {r.supports}", f"contradicts: {r.contradicts}",
                  f"uncertain: {r.uncertain}", f"decided: {r.decision}", "```"]
    lines += ["", "## Scheduled check-ins at the end"]
    for rem in wiring.reminder_service.all_scheduled(user):
        lines.append(f"- {rem.kind} {rem.remind_at.astimezone(move.timezone):%a %d %b %H:%M %Z}: {rem.label}")
    plan = move.get_plan(user)
    lines += ["", "## Stored plan at the end", "```", json.dumps(plan.plan if plan else {}, indent=1, default=str), "```"]
    return "\n".join(lines)


def test_the_harness_spend_helpers_exist() -> None:
    """They are only exercised on a paid run — which once failed at once for their absence."""
    from types import SimpleNamespace
    fake = SimpleNamespace(usage={"input": 1000, "output": 100, "cache_read": 0, "cache_write": 0})
    assert abs(_spent(fake) - 0.003) < 1e-9
    assert _capped(fake) is fake
