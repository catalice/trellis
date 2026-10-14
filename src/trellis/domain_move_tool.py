"""
Tools for the running coach — the coach's hands. The coaching itself happens in the
oracle turn (role in domain_move_claude); these let it read context and persist
the plan. Each description carries what the tool does, when to reach for it, and
the one behaviour that would surprise you — and that fact lives HERE only, never
repeated in the guidance.

Handler signature: (user_id, input_dict, now) -> str
Context loader: move_context_loader (Tier 1b — carries the coach persona)
Snapshot: move_snapshot (Tier 2 — today's run, existence only)
Registration: move_tools(...)
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable
from uuid import UUID

from trellis.core_actions import (
    NOT_ON_RECORD, Beside, Decision, OnlyVersion, Pressed, Reply, ReplyContract, done, failed, partial,
    press_on_record, refused, unknown,
)
from trellis.domain_move_claude import MOVE_COACH_GUIDANCE
from trellis.domain_move_service import (
    AmbiguousWorkout, AssessFirst, BadSource, MalformedProposal, NoSuchEntry, NoSuchProposal, NoSuchQuestion,
    NoSuchWorkout, ProposalNotOpen, ReviewFirst, TooLongText, whole_session_pace,
)

_log = logging.getLogger(__name__)

ContextLoader = Callable[[UUID, datetime], "str | None"]


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

_HISTORY_SHOWN = 40      # workouts LISTED for a stretch; the totals always cover all of them
_KNOWN_READS = ("plan", "week", "today", "athlete", "decisions", "history", "run_detail", "watch")

MOVE_GET_TOOL: dict = {
    "name": "move_get",
    "description": "Read what's stored before saying what's on. Speak from the read, not memory.",
    "input_schema": {
        "type": "object",
        "properties": {
            "what": {
                "type": "string",
                "enum": list(_KNOWN_READS),
                "description": (
                    "plan: the agreed strategy, why the stored week is that week, the arc, the stored week. "
                    "week: this week's real dates + what's stored on each. "
                    "today: today's stored session. "
                    "athlete: everything held about them — each entry with how it is known (said / read / "
                    "hypothesis / unknown), its date, id and the evidence it rests on; corrections under what "
                    "replaced them; every question. The whole record; context carries a cut. "
                    "decisions: what they agreed and what was concluded — agreed weeks with their reasoning, agreed "
                    "directions, reviews (meant / happened / decided). Read before continuing or changing an approach. "
                    "history: a stretch of days — sums per sport and per week, then each workout with its [activity:<id>] to cite. Recorded time: walks in, paused time out. "
                    "run_detail: one workout — the latest, or the one on date. Whole session, moving, phases, laps. The review read. "
                    "watch: what's actually in their Garmin workout library. Check before claiming what's on it. "
                    "(Readiness is in context every turn — not here.)"
                ),
            },
            "since": {
                "type": "string",
                "description": "history: YYYY-MM-DD, first day. Default: 28 days up to until. Any day on record, however old.",
            },
            "until": {
                "type": "string",
                "description": "history: YYYY-MM-DD, last day. Default: today.",
            },
            "date": {
                "type": "string",
                "description": "run_detail: YYYY-MM-DD, the workout's day. Any day on record, however old.",
            },
            "sport": {
                "type": "string",
                "description": "'run', 'strength', … history: only that sport. run_detail with date: needed when the day has more than one; never guessed. Without: the latest of that sport.",
            },
        },
        "required": ["what"],
    },
}

MOVE_UPDATE_TOOL: dict = {
    "name": "move_update",
    "description": (
        "Write to the training record. what=reply: HOW A COACHING TURN ENDS — your explanation to them plus the "
        "consequential questions to ask (empty list if none). The questions are held on the record and put to them "
        "beneath your explanation, from their records. Call it last; nothing you write after it is sent. "
        "what=plan: ANY change to the week — yours or one they asked for — "
        "is HELD as a proposal; nothing is stored. Trellis sends them the week itself as its own message, "
        "built from the record, with your reasoning on it and Store this / Change it buttons. Only their press "
        "stores it; you cannot. The plan you send is the prescription — exact sessions, durations, distances. "
        "In a turn where you propose a WEEK, your written reply is NOT sent (prose beside a week can't be checked "
        "against it): the card carries the why. Owe them an answer? Give it in a turn where you don't propose a week. "
        "A DIRECTION alone is different: your reply IS sent and the agreement follows it, so answer them and "
        "put the agreement to them in the same turn. Once stored, days MERGE by date (days not sent survive; "
        "nothing is removed unless replace_week=true). "
        "what=athlete: one thing you now hold about them, with how you know it. A correction is a new entry "
        "that replaces the old one — nothing is edited in place. "
        "what=question: HOW YOU ASK them something whose answer would change a decision. With asked=true it is "
        "saved and put to them in one act — Trellis appends the question to your reply from the record, so write "
        "the reasoning in your reply, not the question. It survives if they never answer; an answer becomes an "
        "athlete entry in the same call. "
        "what=assessment: your current reading of them — capability, what limits progress, why the approach "
        "fits, what is unknown — with the evidence it rests on, named. Replaces the last; dated by Python. "
        "A direction is not held without one. "
        "what=review: a stretch of training reviewed — what it was for, how they found it, what it supports "
        "or contradicts, what you decided (nothing is a decision). What happened is Python's record, attached. "
        "A week beyond a finished stored week is not held until that week is reviewed; missing data is an honest entry. "
        "what=workout: their words on a recorded workout, any sport — how it felt, what the watch can't see; "
        "appends, never erases. The activity is never guessed: a day with several needs sport. Not synced yet: "
        "their words are kept, awaiting it. Result reports what's now stored — read it."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "what": {
                "type": "string",
                "enum": ["reply", "plan", "athlete", "question", "assessment", "review", "workout"],
            },
            "explanation": {
                "type": "string",
                "description": "reply: what you say to them — the whole reply, in your words. It is sent as written.",
            },
            "questions": {
                "type": "array",
                "description": (
                    "reply: the consequential questions to ask them now, each {\"need\": what you need to know, "
                    "\"why\": the decision its answer changes}. Empty when nothing would change a decision. "
                    "Each is held on the record and put to them after the explanation — don't also write it in the explanation."
                ),
                "items": {"type": "object", "properties": {"need": {"type": "string"}, "why": {"type": "string"}},
                          "required": ["need", "why"]},
            },
            "plan": {
                "type": "object",
                "description": (
                    'plan: {"arc": "<where they are, where this is going>", '
                    '"week": [{"date": "YYYY-MM-DD", '
                    '"type": "easy|long|intervals|tempo|recovery|strength|assessment|rest", '
                    '"detail": "the session"}, ...], '
                    '"direction": {"what": "<the approach you both settled on>", "why": "<why it fits them and the goal>", '
                    '"emphasis": "<what the coming weeks stress>", "reconsider": "<the evidence that would change it>", '
                    '"progression": {"from_km": 6, "to_km": 16, "per_week_pct": 10 or "per_week_km": 1, '
                    '"goal": "<a few words of the goal it is for>", "rebuild_weeks": 2, "taper_weeks": 2}, '
                    '"sources": [{"url": "...", "title": "..."}], '
                    '"revisit": "YYYY-MM-DD"}}. week, direction or both. Real dates from move_get week. '
                    'revisit: on their press a review check-in is set for that morning. '
                    'sources: only pages read THIS turn with web_search read=; the log is checked. '
                    'Strength days are "strength", never "rest". An assessment session says in detail what it would show. '
                    'progression: only when the strategy rests on one. Python counts its weeks against the growth window '
                    '(weeks to that goal, less rebuild_weeks before growth starts and taper_weeks at the end) and refuses one '
                    'that does not fit; rebuild or taper not stated = a count, not a fit. '
                    'direction: the strategy they have settled on, in their terms — send it the turn they settle, '
                    'unasked; it becomes AGREED on their press. Thinking aloud is not settling. '
                    'It goes to them apart from any week, with its own buttons: send a week only when they ask '
                    'for the week to change.'
                ),
            },
            "reasoning": {
                "type": "string",
                "description": (
                    "plan, with a week: why THIS week for THEM — what in their record and words shaped it. "
                    "Shown on the card above the sessions. Under 80 words. No durations or distances here: "
                    "the sessions are the prescription, and two figures for one thing can't both be right."
                ),
            },
            "replace_week": {
                "type": "boolean",
                "default": False,
                "description": "plan: True = the sent week IS the week; unsent days are dropped. Full re-author only.",
            },
            "basis": {
                "type": "string",
                "enum": ["said", "read", "hypothesis"],
                "description": (
                    "athlete: how you know it. said = their words, this conversation. "
                    "read = a record you read this turn — give source, it is checked. "
                    "hypothesis = your reading of the evidence; stays one until they confirm or evidence replaces it. "
                    "question, answered: said (default) when THEY answered; read (+ source) when the record settled it."
                ),
            },
            "topic": {
                "type": "string",
                "description": "athlete: a label of a few words — 'injury history', 'heat', 'weekly capacity'. question with answered: the topic of the entry it becomes (default: the need).",
            },
            "text": {
                "type": "string",
                "description": "athlete: the entry, under 30 words. One thing per entry.",
            },
            "source": {
                "type": "string",
                "description": (
                    "athlete: the record(s) it rests on, comma-separated — activity:<id>, health:<YYYY-MM-DD>, "
                    "goal:<id>, entry:<id>. Required for read; welcome on a hypothesis. Refused if one isn't held; "
                    "Python keeps what each said beside the entry."
                ),
            },
            "capability": {"type": "string", "description": "assessment: what they can do now, under 60 words."},
            "limiter": {"type": "string", "description": "assessment: what limits progress, under 60 words."},
            "fit": {"type": "string", "description": "assessment: why the approach fits them and the goal."},
            "uncertain": {"type": "string", "description": "assessment / review: what is still unknown."},
            "evidence": {
                "type": "string",
                "description": "assessment: the records it rests on, comma-separated — entry:<id>, activity:<id>, health:<date>, goal:<id>. Required.",
            },
            "intended": {"type": "string", "description": "review: what the stretch (since..until) was meant to achieve."},
            "experienced": {"type": "string", "description": "review: how they found it and recovered, as they said."},
            "supports": {"type": "string", "description": "review: what the stretch supports."},
            "contradicts": {"type": "string", "description": "review: what it contradicts."},
            "decision": {"type": "string", "description": "review: what changes — assessment, strategy, next week — or nothing, and why. Required."},
            "replaces": {
                "type": "string",
                "description": "athlete: id of the live entry this corrects or supersedes; it is marked superseded, because says why.",
            },
            "retire": {
                "type": "string",
                "description": "athlete: id of a live entry that no longer applies, with because. Send nothing else.",
            },
            "because": {
                "type": "string",
                "description": "athlete, with replaces or retire: why, in a line.",
            },
            "need": {
                "type": "string",
                "description": "question: what you need to know, under 30 words. New question: need + why; asked=true if you ask it this turn.",
            },
            "why": {
                "type": "string",
                "description": "question: the decision it would change.",
            },
            "asked": {
                "type": "boolean",
                "description": "question, new: true = ask it now. Trellis puts it to them after your reply; it is saved first.",
            },
            "id": {
                "type": "string",
                "description": "question: an existing question's id (from context or move_get athlete) to move with status.",
            },
            "status": {
                "type": "string",
                "enum": ["asked", "answered", "deferred", "dropped", "open"],
                "description": "question, with id: asked (you put it to them) · answered (+ resolution) · deferred (+ until) · dropped.",
            },
            "resolution": {
                "type": "string",
                "description": "question, answered: the answer, under 30 words. Their words -> a 'said' entry; settled by the record instead -> basis=read with source.",
            },
            "until": {
                "type": "string",
                "description": "question, deferred: YYYY-MM-DD, when to raise it again. review: last day of the stretch.",
            },
            "since": {"type": "string", "description": "review: YYYY-MM-DD, first day of the stretch."},
            "date": {
                "type": "string",
                "description": "workout: YYYY-MM-DD (move_get history if unsure).",
            },
            "note": {
                "type": "string",
                "description": "workout: short, in their spirit: 'social run', 'cut short — knee'. Omit it to place words that are waiting: date + sport.",
            },
            "sport": {
                "type": "string",
                "description": "workout: which activity that day — 'run', 'strength', … Needed when the day has more than one; never guessed.",
            },
            "remove": {
                "type": "string",
                "description": "workout: a fragment of their earlier words to take OFF this activity (filed on the wrong one).",
            },
        },
        "required": ["what"],
    },
}

PUSH_TO_WATCH_TOOL: dict = {
    "name": "push_to_watch",
    "description": (
        "Put a structured workout on their Garmin watch for a date. Their watch: agree first. "
        "Pushing again for the same date and name replaces that day's workout; other days are never touched."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "date": {"type": "string", "description": "YYYY-MM-DD, from this week's real dates."},
            "workout": {
                "type": "object",
                "description": (
                    '{"name": "6x400m intervals", "steps": [ ... ]}. Step: "kind" '
                    '(warmup|cooldown|interval|run|recovery|rest|repeat) + "duration" ("10min"/"90s"/"45:00") '
                    'OR "distance" ("400m"/"5km") or neither (open, press lap). Optional "note", '
                    '"pace" ("4:30-4:50" per km), "hr" ("140-150"). "repeat" takes "times" + nested "steps". '
                    'Example: {"name":"6x400m","steps":[{"kind":"warmup","duration":"10min"},'
                    '{"kind":"repeat","times":6,"steps":[{"kind":"interval","distance":"400m","pace":"4:20-4:40"},'
                    '{"kind":"recovery","duration":"90s"}]},{"kind":"cooldown","duration":"10min"}]}'
                ),
            },
        },
        "required": ["date", "workout"],
    },
}

SYNC_GARMIN_TOOL: dict = {
    "name": "sync_garmin",
    "description": (
        "Pull Garmin now: activities + health. Runs daily by itself; call it when they want the latest, or before quoting a number marked stale. "
        "Pulls Garmin's cloud — it can't make the watch upload. Fresh readiness rides back on the receipt."
    ),
    "input_schema": {"type": "object", "properties": {}},
}


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------



def _read_date(input_dict: dict, field: str) -> date | None:
    """A YYYY-MM-DD field, or None when it wasn't sent. ValueError names a bad one."""
    raw = str(input_dict.get(field) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"Invalid {field} {raw!r} — use YYYY-MM-DD.") from None


# What each read takes beside `what`. A stretch is since/until, as in sense_get;
# one workout is a date, as in move_update.
_READ_TAKES = {"history": ("since", "until", "sport"), "run_detail": ("date", "sport")}


def _not_taken(what: str, input_dict: dict) -> str | None:
    """A field this read does not take is refused by name. Ignored, it left the
    read to run on its defaults and the answer to describe days nobody asked
    for; refused vaguely, it cost two more calls to find the right name."""
    takes = _READ_TAKES.get(what, ())
    strangers = sorted(k for k, v in input_dict.items()
                       if k != "what" and k not in takes and v not in (None, ""))
    if not strangers:
        return None
    return (f"{what} does not take {', '.join(strangers)} — it takes "
            + (", ".join(takes) if takes else "nothing beside what") + ". Nothing was read.")


def handle_move_get(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    what = str(input_dict.get("what", ""))
    refusal = _not_taken(what, input_dict) if what in _KNOWN_READS else None
    if refusal:
        return refusal
    try:
        since, until, on_date = (_read_date(input_dict, f) for f in ("since", "until", "date"))
    except ValueError as exc:
        return str(exc)

    if what == "today":
        session = move_service.todays_session(user_id, now)
        if session is None:
            return "Nothing stored for today. If there's no plan yet, offer to build one."
        return "Today: " + _fmt_session(session)

    if what == "week":
        real = move_service.current_week(now)
        stored = {s.get("date"): s for s in move_service.week_sessions(user_id)}
        lines = ["This week (real dates):"]
        for day in real:
            marker = " <- today" if day["is_today"] else ""
            s = stored.get(day["date"])
            planned = f"  {_fmt_session(s)}" if s else "  (nothing planned yet)"
            lines.append(f"{day['weekday']} {day['date']}{marker}:{planned[1:] if s else planned}")
        return "\n".join(lines)

    if what == "plan":
        plan = move_service.get_plan(user_id)
        if plan is None or not plan.plan:
            return "No plan stored yet. Understand their goal + starting point, then build one."
        lines = []
        agreed = _fmt_agreed(plan.plan.get("direction"), now.astimezone(move_service.timezone).date())
        if agreed:
            lines.append(agreed)
        if plan.plan.get("assessment"):
            made = plan.plan["assessment"]
            lines.append(f"Assessment (yours, {date.fromisoformat(made['updated_on']).strftime('%-d %b')}):")
            lines.extend("  " + line for line in _fmt_assessment(made).splitlines())
        lines.append(f"Arc: {plan.plan.get('arc') or '(no arc summary yet)'}")
        if plan.plan.get("reasoning"):
            lines.append(f"Why the stored week: {plan.plan['reasoning']}")
        sessions = move_service.week_sessions(user_id)
        if sessions:
            lines.append("Stored week:")
            lines.extend("  " + _fmt_session(s) for s in sessions)
        return "\n".join(lines)

    if what == "athlete":
        return _fmt_athlete(move_service.athlete(user_id, live_only=False),
                            move_service.questions(user_id, live_only=False),
                            now.astimezone(move_service.timezone).date())

    if what == "decisions":
        weeks, directions, reviews = move_service.decisions(user_id)
        return _fmt_decisions(weeks, directions, reviews, move_service.timezone)

    if what == "history":
        if since is not None and until is not None and until < since:
            return f"until ({until.isoformat()}) is before since ({since.isoformat()})."
        sport = str(input_dict.get("sport") or "").strip() or None
        book = move_service.logbook(user_id, now=now, first=since, last=until, sport=sport)
        if book.last < book.first:
            return f"since ({book.first.isoformat()}) is after today ({book.last.isoformat()})."
        if not book.workouts:
            return _nothing_in(book, sport, move_service.recent_workouts(user_id, limit=1))
        return _fmt_logbook(book, sport)

    if what == "watch":
        try:
            workouts = move_service.watch_workouts(user_id)
        except RuntimeError as exc:
            return str(exc)
        except Exception:
            _log.warning("watch list failed", exc_info=True)
            return failed("Couldn't reach Garmin just now — nothing was read.")
        if not workouts:
            return "No workouts in their Garmin library."
        lines = ["On their Garmin (workout library, newest first):"]
        lines.extend(f"  {w['name']}" for w in workouts)
        return "\n".join(lines)

    if what == "run_detail":
        sport = str(input_dict.get("sport") or "").strip() or None
        try:
            detail = move_service.review_run(user_id, now=now, on_date=on_date, sport=sport)
        except AmbiguousWorkout as exc:
            these = "; ".join(_describe_activity(w) for w in exc.candidates)
            if sport:
                return (f"{on_date.isoformat()} has several {sport} activities ({these}) — "
                        "a date and a sport can't tell them apart, so none was read.")
            return (f"{on_date.isoformat()} has several activities: {these}. "
                    "Read again with sport set to the one they mean.")
        except NoSuchWorkout as exc:
            return (f"No {exc.sport} activity is recorded on {on_date.isoformat()} (that day has: "
                    + "; ".join(_describe_activity(w) for w in exc.that_day) + ").")
        except RuntimeError as exc:
            return str(exc)
        except Exception:
            _log.warning("run_detail failed", exc_info=True)
            return failed("Couldn't reach Garmin just now — nothing was read.")
        if detail is None:
            if on_date is not None:
                return f"Nothing is recorded on {on_date.isoformat()}."
            if sport:
                return f"No {sport} among the latest workouts — find its day in history, then read it by date."
            return "No recent workout found to review. Sync Garmin first."
        return _fmt_run_detail(detail, move_service.timezone)

    return "Unknown request. Use what: " + ", ".join(_KNOWN_READS[:-1]) + f", or {_KNOWN_READS[-1]}."


def handle_move_update(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    """One write door for the training record (the user's call, 15 Sep 2026 — the fold
    that took Move from five tools to four). The proven handlers stay behind it."""
    what = str(input_dict.get("what", "")).strip().lower()
    if what == "reply":
        return _reply(user_id, input_dict, now, move_service=move_service)
    if what == "plan":
        return _plan_change(user_id, input_dict, now, move_service=move_service)
    if what == "athlete":
        return _update_athlete(user_id, input_dict, now, move_service=move_service)
    if what == "question":
        return _update_question(user_id, input_dict, now, move_service=move_service)
    if what == "assessment":
        return _update_assessment(user_id, input_dict, now, move_service=move_service)
    if what == "review":
        return _update_review(user_id, input_dict, now, move_service=move_service)
    if what == "workout":
        return _update_workout(user_id, input_dict, now, move_service=move_service)
    return refused("Unknown request. Use what: reply, plan, athlete, question, assessment, review, or workout.")


def _direction_lines(direction: dict | None) -> list[str]:
    if not direction or not direction.get("what"):
        return []
    lines = [f"Direction: {direction['what']}"]
    if direction.get("why"):
        lines.append(f"Why: {direction['why']}")
    if direction.get("emphasis"):
        lines.append(f"Emphasis now: {direction['emphasis']}")
    if direction.get("reconsider"):
        lines.append(f"Reconsider if: {direction['reconsider']}")
    claim = direction.get("progression")
    if claim and claim.get("from_km") and claim.get("to_km"):
        step = (f"{claim['per_week_pct']:g}% a week" if claim.get("per_week_pct") is not None
                else f"{claim['per_week_km']:g}km a week")
        weeks = f" = {claim['weeks_needed']} weeks" if claim.get("weeks_needed") is not None else ""
        lines.append(f"Progression: {claim['from_km']:g}km to {claim['to_km']:g}km at {step}{weeks} (Python's count)")
        if claim.get("window") is not None:
            lines.append(f"  Growth window: {claim['window']} weeks — {claim['weeks_left']} to {claim['goal']}, "
                         f"less {claim['rebuild_weeks']} rebuilding and {claim['taper_weeks']} taper")
        elif claim.get("weeks_left") is not None:
            lines.append(f"  {claim['weeks_left']} weeks to {claim['goal']}; rebuild and taper not counted — not a fit, a count")
        elif claim.get("unsure"):
            lines.append(f"  Not checked against a date: {claim['unsure']}")
    for cited in direction.get("sources") or []:
        lines.append(f"Source read ({cited.get('reached') or 'reached'}): {cited.get('title') or cited['url']}"
                     + (f" — {cited['url']}" if cited.get("title") else ""))
    if direction.get("revisit"):
        when = date.fromisoformat(direction["revisit"]).strftime("%a %-d %b")
        if "review_reminder_id" not in direction:
            lines.append(f"Look again: {when} — a review check-in is set that morning on your press")
        elif direction.get("review_reminder_id"):
            lines.append(f"Review check-in: {when}, morning")
        else:
            lines.append(f"Look again: {when} — no check-in could be set; the date alone is not a scheduled review")
    return lines


def _week_lines(plan: dict) -> str:
    return "\n".join(["  " + line for line in _direction_lines(plan.get("direction"))]
                     + ["  " + _fmt_session(s) for s in plan.get("week", []) if isinstance(s, dict) and s.get("date")])


_ONLY_THE_PROPOSAL = OnlyVersion(introduction="I've put a week together — it's in the next message, with why and its buttons. "
                                              "Ask me about any of it.")
_BESIDE_AN_AGREEMENT = Beside(closing="What we'd be agreeing is in the next message, with its buttons. "
                                      "That record is what gets stored.")


def _plan_change(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    """Every change to the week is held as a proposal. Nothing here stores."""
    plan = input_dict.get("plan")
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except json.JSONDecodeError:
            plan = None
    if not isinstance(plan, dict):
        return refused("A plan change needs a plan: {'arc': ..., 'week': [{'date', 'type', 'detail'}], 'direction': {...}}.")
    try:
        held = move_service.propose_plan(
            user_id, plan=plan, replace_week=bool(input_dict.get("replace_week", False)), now=now,
            reasoning=str(input_dict.get("reasoning") or ""))
    except MalformedProposal as problem:
        return refused(f"Can't hold that as a proposal: {problem}. It has to be storable exactly as shown.")
    except ReviewFirst as problem:
        return refused(f"Not held — {problem}.", prerequisite=True)
    except AssessFirst as problem:
        return refused(f"Not held — {problem}.", prerequisite=True)
    except TooLongText as problem:
        return refused(f"Can't hold that: {problem}. Shorter — the sessions carry the detail.")
    except Exception:
        _log.warning("move_update propose failed", exc_info=True)
        return unknown("Holding the proposal hit an error — it may or may not be held. Nothing was stored in the plan.")
    if not any(p.kind == "week" for p in held):
        return done(
            "PROPOSED — NOT AGREED. Nothing is stored.\n"
            "Your reply IS sent this turn. The agreement follows it as its own message, built from the record, "
            "with Store this / Change it buttons — only their press makes it agreed. Answer what they said; "
            "don't call it settled.",
            beside=_BESIDE_AN_AGREEMENT,
        )
    against = next((p.plan.get("record") for p in held if p.kind == "week" and p.plan.get("record")), None)
    return done(
        "PROPOSED — NOT STORED. The stored plan is unchanged.\n"
        + (f"On the card, from the record: {against}. A week well below what they have done is visible as one — "
           "if that is right, the reasoning says why; if not, propose again.\n" if against else "")
        + "Trellis sends them the week itself as the next message, built from the record, with Store this / "
        "Change it buttons — only their press stores it. Whatever you write this turn is NOT sent: they get a "
        "fixed line, what else you did this turn (from the record), and the proposal. So say nothing that "
        "matters here. If they want it different, propose again with the full prescription — this one is replaced."
        + ("\nThe direction you sent goes to them as a SEPARATE message, with its own buttons."
           if len(held) > 1 else ""),
        only_version=_ONLY_THE_PROPOSAL,
    )


def render_proposal(proposal) -> str:
    """The proposal as the PERSON sees it — built from the record, so what they
    press Store under is what is held, and what is held is what gets stored."""
    if proposal.kind == "direction":
        return "\n".join(["Proposed — not agreed yet:", *_direction_lines(proposal.plan.get("direction")),
                          "(Your training week is not changed by this.)"])
    lines = ["Proposed — not stored yet:"]
    if proposal.reasoning:
        lines.append(f"Why: {proposal.reasoning}")
    if proposal.plan.get("record"):
        lines.append(f"Against the record: {proposal.plan['record']}")
    for session in proposal.plan.get("week", []):
        day = date.fromisoformat(str(session["date"]))
        detail = str(session.get("detail") or "").strip()
        lines.append(f"{day.strftime('%a %-d %b')} — {session.get('type', 'session')}" + (f": {detail}" if detail else ""))
    if proposal.replace_week:
        lines.append("(This replaces the whole stored week.)")
    return "\n".join(lines)


class PlanDecisions:
    """The seam a front end uses for plan approval — Telegram today. It sends
    what is `waiting`, tells us it was `delivered`, and brings back a press to
    `decide`. No model is involved in any of it."""
    PREFIX = "plan"

    def __init__(self, move_service, *, action_log=None, history=None) -> None:
        self._move = move_service
        self._action_log = action_log        # user_id -> a core_actions.ActionLog
        self._history = history

    def waiting(self, user_id: UUID) -> list[Decision]:
        return [Decision(ref=proposal.id, text=render_proposal(proposal), buttons=(
            ("Store this", f"{self.PREFIX}:store:{proposal.id}"), ("Change it", f"{self.PREFIX}:change:{proposal.id}")))
            for proposal in self._move.undelivered_proposals(user_id)]

    def delivered(self, user_id: UUID, decision: Decision, now: datetime) -> None:
        self._move.proposal_delivered(decision.ref, now=now)
        self._remember(user_id, f"[Sent to them as its own message, with Store this / Change it buttons]\n{decision.text}")

    def decide(self, user_id: UUID, data: str, now: datetime) -> Pressed:
        """One press. On the record before it runs, like any action that changes
        something; if it can't be recorded it doesn't run — and the buttons stay."""
        try:
            _, choice, ref = data.split(":", 2)
            proposal_id = UUID(ref)
        except ValueError:
            return Pressed("That button isn't one I recognise. Nothing was changed.")
        if choice not in ("store", "change"):
            return Pressed("That button isn't one I recognise. Nothing was changed.")
        log = self._action_log(user_id) if self._action_log is not None else None
        result, stay = press_on_record(
            log, "plan_decision", {"choice": choice, "proposal": str(proposal_id)},
            run=lambda: self._decide(user_id, choice, proposal_id, now),
            after_error=lambda: self._after_an_error(user_id, proposal_id))
        if result is None:
            return NOT_ON_RECORD
        self._remember(user_id, f"[They pressed {'Store this' if choice == 'store' else 'Change it'}]\n{result}")
        return Pressed(str(result), buttons_stay=stay)

    def _after_an_error(self, user_id: UUID, proposal_id: UUID):
        """The store and its proposal's resolution are one transaction, so an
        error normally means neither happened. Look before saying so: still
        open = nothing ran, try again; anything else is not offered again."""
        try:
            status = self._move.proposal_status(user_id, proposal_id)
        except Exception:
            status = None
        if status == "open":
            return failed("That hit an error and nothing was stored — the proposal is still open. "
                          "The buttons are still there; press again in a moment."), True
        if status == "agreed":
            return done("That hit an error part-way, but the record shows the week WAS stored."), False
        return unknown("That hit an error and I can't tell whether the week was stored. "
                       "Ask me what's stored before doing anything else."), False

    def _decide(self, user_id: UUID, choice: str, proposal_id: UUID, now: datetime):
        if choice == "change":
            if self._move.decline_proposal(user_id, proposal_id, now=now):
                return done("Nothing stored — that proposal is withdrawn. Tell me what you'd like different.")
            return refused("That proposal was already answered or replaced. Nothing was changed.")
        try:
            goals = self._move.training_goals(user_id)
            proposal, _ = self._move.approve_proposal(user_id, proposal_id, goal_id=goals[0].id if goals else None, now=now)
        except NoSuchProposal:
            return refused("I can't find that proposal. Nothing was stored.")
        except ProposalNotOpen as state:
            return refused(f"That proposal is {state}, so it wasn't stored again. Nothing was changed.")
        stored = done("Stored, exactly as shown:\n" + "\n".join(render_proposal(proposal).splitlines()[1:]))
        if proposal.kind == "direction":
            agreed = (self._move.get_plan(user_id).plan.get("direction") or {})
            if agreed.get("review_reminder_id"):
                return done(str(stored) + f"\nReview check-in set: {date.fromisoformat(agreed['revisit']).strftime('%a %-d %b')}, morning.")
            if agreed.get("revisit"):
                return done(str(stored) + "\nNo review check-in could be set — the date alone is not a scheduled review.")
        return stored

    def _remember(self, user_id: UUID, content: str) -> None:
        if self._history is None:
            return
        try:
            self._history.append(user_id, "assistant", content)
        except Exception:
            _log.warning("could not note a plan decision in history", exc_info=True)


def handle_push_to_watch(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    workout = input_dict.get("workout")
    if isinstance(workout, str):
        try:
            workout = json.loads(workout)
        except json.JSONDecodeError:
            return refused("The workout needs to be an object with a name and steps.")
    if not isinstance(workout, dict):
        return refused("The workout needs to be an object with a name and steps.")
    raw_date = str(input_dict.get("date", "")).strip()
    try:
        on_date = date.fromisoformat(raw_date)
    except ValueError:
        return refused("I need a real date (YYYY-MM-DD) to schedule it — use one of this week's dates.")
    try:
        pushed = move_service.push_workout_to_watch(user_id, workout, on_date)
    except ValueError as exc:  # WorkoutSpecError
        return refused(f"That workout spec didn't work: {exc}. Check the steps and send it again.")
    except RuntimeError as exc:
        return failed(str(exc))
    except Exception:
        _log.warning("push_to_watch failed", exc_info=True)
        return unknown("The push to Garmin hit an error part-way — the workout may or may not be on the watch. Read the watch library before saying which; do not push again blind.")
    day = on_date.strftime('%a %d %b')
    if pushed.old_copy_left:
        return partial(f"Pushed '{pushed.name}' to the watch for {day} — but the earlier copy for that "
                       "day couldn't be removed, so that day shows two. Delete the older one in Garmin.")
    verb = "Replaced" if pushed.replaced else "Pushed"
    return done(f"{verb} '{pushed.name}' on your watch for {day}. Open Garmin and press start.")


def _an_id(input_dict: dict, field: str) -> UUID | None:
    raw = str(input_dict.get(field) or "").strip()
    return UUID(raw) if raw else None


def _update_athlete(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    try:
        retire, replaces = _an_id(input_dict, "retire"), _an_id(input_dict, "replaces")
    except ValueError:
        return refused("retire / replaces take an entry id, from context or move_get athlete.")
    because = str(input_dict.get("because") or "").strip() or None
    if retire is not None:
        try:
            gone = move_service.retire_entry(user_id, retire, because=because, now=now)
        except NoSuchEntry:
            return refused("No live entry has that id — nothing retired. Read move_get athlete for the ids.")
        except TooLongText as problem:
            return refused(f"Not retired — {problem}.")
        except Exception:
            _log.warning("move_update athlete retire failed", exc_info=True)
            return unknown("Retiring that entry hit an error part-way — read move_get athlete before saying which.")
        return done(f"Retired: [{gone.basis}] {gone.topic}: {gone.text}" + (f" — because {because}" if because else ""),
                    confirm=f"Retired from your record: {gone.topic} — {gone.text}")
    basis = str(input_dict.get("basis") or "").strip().lower()
    if basis not in ("said", "read", "hypothesis"):
        return refused("basis is required: said (their words), read (a record, with source) or hypothesis (your reading).")
    try:
        entry = move_service.note_athlete(
            user_id, basis=basis, topic=str(input_dict.get("topic") or ""), text=str(input_dict.get("text") or ""),
            now=now, source=str(input_dict.get("source") or "") or None, replaces=replaces, because=because)
    except BadSource as problem:
        return refused(f"Not kept — {problem}. A 'read' entry needs a record Trellis holds; "
                       "what you worked out from one is a hypothesis.")
    except NoSuchEntry:
        return refused("replaces names no live entry — nothing kept. Read move_get athlete for the ids.")
    except TooLongText as problem:
        return refused(f"Not kept — {problem}. One thing per entry.")
    except ValueError as problem:
        return refused(f"Not kept — {problem}.")
    except Exception:
        _log.warning("move_update athlete failed", exc_info=True)
        return unknown("Keeping that entry hit an error part-way — read move_get athlete before saying which.")
    kept = f"Kept [{entry.basis}] {entry.topic}: {entry.text} (id {entry.id})"
    if entry.evidence:
        kept += f"\nEvidence, as the record says it: {entry.evidence}"
    if entry.supersedes is not None:
        kept += f"\nIt supersedes {entry.supersedes}" + (f" — because {because}" if because else "") + "."
    if entry.basis == "hypothesis":
        kept += "\nA hypothesis, until they confirm it or evidence replaces it. Say it as one."
    return done(kept, confirm=f"On your record ({entry.basis}): {entry.topic} — {entry.text}"
                             + (" (replaces an earlier entry)" if entry.supersedes else ""))


def _update_question(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    try:
        question_id = _an_id(input_dict, "id")
    except ValueError:
        return refused("id takes a question's id, from context or move_get athlete.")
    if question_id is None:
        try:
            held = move_service.hold_question(
                user_id, need=str(input_dict.get("need") or ""), why=str(input_dict.get("why") or ""), now=now,
                asked=bool(input_dict.get("asked", False)))
        except TooLongText as problem:
            return refused(f"Not held — {problem}.")
        except ValueError as problem:
            return refused(f"Not held — {problem}.")
        except Exception:
            _log.warning("move_update question failed", exc_info=True)
            return unknown("Holding that question hit an error part-way — read move_get athlete before saying which.")
        if held.status == "asked":
            # Asking IS this: the question is saved and put to them by Trellis, in
            # one act — after the reply, in the record's own words. Don't write it again.
            return done(f"Held and PUT TO THEM (id {held.id}): {held.need}. Why: {held.why}\n"
                        "Trellis appends the question to your reply, from the record — don't repeat it.",
                        beside=Beside(closing=f"❓ {held.need}\n(It decides: {held.why})"))
        return done(f"Held (not asked yet — ask when it matters): {held.need} (id {held.id}). Why: {held.why}",
                    confirm=f"Question held (to ask): {held.need}")
    status = str(input_dict.get("status") or "").strip().lower()
    if not status:
        return refused("With id, status is required: asked, answered, deferred, dropped or open.")
    try:
        until = _read_date(input_dict, "until")
    except ValueError as exc:
        return refused(str(exc))
    try:
        moved, entry = move_service.move_question(
            user_id, question_id, status=status, now=now, resolution=str(input_dict.get("resolution") or "") or None,
            until=until, topic=str(input_dict.get("topic") or "") or None,
            basis=str(input_dict.get("basis") or "said").strip().lower() or "said",
            source=str(input_dict.get("source") or "") or None)
    except BadSource as problem:
        return refused(f"Not changed — {problem}.")
    except NoSuchQuestion:
        return refused("No question has that id — nothing changed. Read move_get athlete for the ids.")
    except TooLongText as problem:
        return refused(f"Not changed — {problem}.")
    except ValueError as problem:
        return refused(f"Not changed — {problem}.")
    except Exception:
        _log.warning("move_update question failed", exc_info=True)
        return unknown("Moving that question hit an error part-way — read move_get athlete before saying which.")
    if entry is not None:
        return done(f"Answered: {moved.need}\nKept [{entry.basis}] {entry.topic}: {entry.text} (id {entry.id})"
                    + (f"\nEvidence: {entry.evidence}" if entry.evidence else ""),
                    confirm=(f"Answered and on your record: {moved.need} — {entry.text}" if entry.basis == "said"
                             else f"Settled by the record ({entry.source}): {moved.need} — {entry.text}"))
    if moved.status == "deferred":
        return done(f"Deferred until {moved.until.isoformat()}: {moved.need}",
                    confirm=f"Question deferred to {moved.until.strftime('%-d %b')}: {moved.need}")
    return done(f"Now {moved.status}: {moved.need}", confirm=f"Question {moved.status}: {moved.need}")


MOVE_REPLY_CONTRACT = ReplyContract(
    tool="move_update", what="reply",
    instruction=("[Trellis internal — your reply has NOT been sent. A coaching turn ends through the record: call "
                 "move_update what=reply with explanation (the whole reply, as you'd say it) and questions (the "
                 "consequential ones, each with the decision its answer changes; [] if none). Then end the turn.]"),
    bypassed="This reply bypassed the record: no questions were held from it.",
)


def _render_question(question) -> str:
    return f"❓ {question.need}\n(It decides: {question.why})"


def _reply(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    """The reply, taken at the boundary: the explanation is what they get; the
    questions are held through the question service first and rendered from
    their rows beneath it. A question already standing (same need, live) is
    not held twice — it is put to them again from its row."""
    explanation = str(input_dict.get("explanation") or "").strip()
    if not explanation:
        return refused("reply needs explanation — the whole reply to them, in your words.")
    raw = input_dict.get("questions")
    if raw in (None, ""):
        raw = []
    if not isinstance(raw, list) or not all(isinstance(q, dict) for q in raw):
        return refused('questions is a list: [{"need": ..., "why": ...}] — [] when nothing would change a decision.')
    # Every question is checked before any is held: a refusal refuses the whole
    # reply, with nothing half-written behind it.
    checked = []
    try:
        for q in raw:
            checked.append(move_service.question_text(str(q.get("need") or ""), str(q.get("why") or "")))
    except TooLongText as problem:
        return refused(f"Not sent — {problem}. Shorter, then send the reply again.")
    except ValueError:
        return refused("every question needs need and why — nothing was sent; send the reply again.")
    standing = {q.need.strip().lower(): q for q in move_service.questions(user_id) if q.status in ("open", "asked")}
    held, not_held = [], []
    for need, why in checked:
        try:
            if need.lower() in standing:
                again = standing[need.lower()]
                if again.status == "open":
                    again, _ = move_service.move_question(user_id, again.id, status="asked", now=now)
                held.append(again)
            else:
                held.append(move_service.hold_question(user_id, need=need, why=why, now=now, asked=True))
        except Exception:
            _log.warning("move_update reply: holding a question failed", exc_info=True)
            not_held.append(need)
    if not_held:
        # The reply still goes, with what WAS held beneath it; the record says what was not.
        closing = "\n\n".join(_render_question(q) for q in held)
        return partial("Sent, as written. NOT held (an error): " + "; ".join(not_held)
                       + ". They are told. Ask again next turn.", reply=Reply(text=explanation, closing=closing))
    closing = "\n\n".join(_render_question(q) for q in held)
    return done("Sent, as written" + (", with the question(s) held and put to them:\n"
                                      + "\n".join(f"  {q.need} (id {q.id})" for q in held) if held else "")
                + "\nEnd the turn: anything you write now is not sent.",
                reply=Reply(text=explanation, closing=closing))


def _update_assessment(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    try:
        made = move_service.assess(
            user_id, capability=str(input_dict.get("capability") or ""), limiter=str(input_dict.get("limiter") or ""),
            fit=str(input_dict.get("fit") or ""), uncertain=str(input_dict.get("uncertain") or "") or None,
            evidence=str(input_dict.get("evidence") or "") or None, now=now)
    except BadSource as problem:
        return refused(f"Not kept — {problem}.")
    except TooLongText as problem:
        return refused(f"Not kept — {problem}.")
    except ValueError as problem:
        return refused(f"Not kept — {problem}.")
    except Exception:
        _log.warning("move_update assessment failed", exc_info=True)
        return unknown("Keeping the assessment hit an error part-way — read move_get plan before saying which.")
    return done("Assessment kept (replaces the last), dated " + made["updated_on"] + ":\n" + _fmt_assessment(made),
                confirm=f"Assessment updated {date.fromisoformat(made['updated_on']).strftime('%-d %b')}: "
                        f"{made['capability'][:80]}")


def _update_review(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    try:
        first, last = _read_date(input_dict, "since"), _read_date(input_dict, "until")
    except ValueError as exc:
        return refused(str(exc))
    if first is None or last is None:
        return refused("A review takes since and until — the stretch's first and last day.")
    try:
        review = move_service.review(
            user_id, first=first, last=last, intended=str(input_dict.get("intended") or ""),
            decision=str(input_dict.get("decision") or ""), now=now,
            experienced=str(input_dict.get("experienced") or "") or None,
            supports=str(input_dict.get("supports") or "") or None,
            contradicts=str(input_dict.get("contradicts") or "") or None,
            uncertain=str(input_dict.get("uncertain") or "") or None)
    except TooLongText as problem:
        return refused(f"Not kept — {problem}.")
    except ValueError as problem:
        return refused(f"Not kept — {problem}.")
    except Exception:
        _log.warning("move_update review failed", exc_info=True)
        return unknown("Keeping the review hit an error part-way — read move_get decisions before saying which.")
    made = move_service.assessment(user_id)
    bears = ""
    if made:
        bears = (f"\nThe assessment ({date.fromisoformat(made['updated_on']).strftime('%-d %b')}) says — capability: {made['capability']} "
                 f"| limits progress: {made['limiter']}. If this review changes that reading, revise it now (what=assessment); "
                 "if it stands, say so in your reply.")
    return done("Review kept:\n" + _fmt_review(review) + "\nThe record above is Python's: speak from it." + bears,
                confirm=f"Review kept for {_span(review.first_day, review.last_day)} — decided: {review.decision[:80]}")


def _update_workout(user_id: UUID, input_dict: dict, now: datetime, *, move_service) -> str:
    raw_date = str(input_dict.get("date", "")).strip()
    note = str(input_dict.get("note", "")).strip()
    sport = str(input_dict.get("sport", "")).strip() or None
    remove = str(input_dict.get("remove", "")).strip() or None
    try:
        on_date = date.fromisoformat(raw_date)
    except ValueError:
        return refused(f"Invalid date {raw_date!r} — use YYYY-MM-DD (check move_get history).")
    if not note and not remove:
        return _place_waiting(user_id, on_date, sport, now, move_service=move_service)
    def held(why: str) -> str:
        """Their words are kept now; the activity can catch up."""
        if not note:
            return failed(f"Nothing was removed — {why}.")
        move_service.hold_words(user_id, on_date, note, sport=sport, now=now)
        # Nothing failed: their words are saved. Only the attaching waits.
        return done(f"Kept, awaiting the activity — {why}. Their words are saved and go onto it "
                    "when the watch syncs. They are not on a workout yet: say kept and waiting.")

    try:
        workout = move_service.annotate_workout(user_id, on_date, note, sport=sport, remove=remove)
    except AmbiguousWorkout as exc:
        return refused(f"Not saved — {raw_date} has several activities: "
                      + "; ".join(_describe_activity(w) for w in exc.candidates)
                      + ". Send it again with sport set to the one they mean.")
    except NoSuchWorkout as exc:
        try:
            return held(f"no {exc.sport} activity is recorded on {raw_date} yet (that day has: "
                        + "; ".join(_describe_activity(w) for w in exc.that_day) + ")")
        except Exception:
            _log.warning("move_update workout: holding their words failed", exc_info=True)
            return unknown("Keeping their words hit an error part-way — they may or may not be kept. Say so.")
    except Exception:
        _log.warning("move_update workout failed", exc_info=True)
        return unknown("Updating that workout hit an error part-way — it may or may not have saved. Read it back before saying which.")
    if workout is None:
        try:
            return held(f"nothing is recorded on {raw_date} yet")
        except Exception:
            _log.warning("move_update workout: holding their words failed", exc_info=True)
            return unknown("Keeping their words hit an error part-way — they may or may not be kept. Say so.")
    return done(f"Workout on {raw_date} ({workout.activity_type or 'activity'}) now reads: {workout.note}")


def _place_waiting(user_id: UUID, on_date: date, sport: str | None, now: datetime, *, move_service) -> str:
    """No note sent: they have said which activity their waiting words belong to."""
    day = on_date.isoformat()
    try:
        found = move_service.place_held_words(user_id, on_date, sport=sport, now=now)
    except AmbiguousWorkout as exc:
        return refused(f"Not placed — {day} has several activities: "
                       + "; ".join(_describe_activity(w) for w in exc.candidates)
                       + ". Send it again with sport set to the one they mean.")
    except NoSuchWorkout as exc:
        return refused(f"Not placed — no {exc.sport} activity is recorded on {day}.")
    except Exception:
        _log.warning("move_update workout: placing held words failed", exc_info=True)
        return unknown("Placing their words hit an error part-way — read the workout back before saying which.")
    if found is None:
        return refused(f"Nothing is recorded on {day}, and no note was sent.")
    workout, placed = found
    if not placed:
        return refused("note is required — no words are waiting for that activity.")
    return done(f"Their waiting words are now on {day} ({workout.activity_type or 'activity'}): "
                + " — ".join(n.words for n in placed))


def _describe_activity(workout) -> str:
    return f"{workout.name or workout.note.split(' — ')[0]} ({workout.activity_type or 'unknown sport'})"


def handle_sync_garmin(
    user_id: UUID, input_dict: dict, now: datetime, *, move_service, sense_service=None,
) -> str:
    try:
        result = move_service.sync_garmin(user_id, now=now)
    except RuntimeError as exc:
        return failed(str(exc))
    except Exception:
        _log.warning("sync_garmin failed", exc_info=True)
        return failed("Couldn't reach Garmin just now — nothing was synced; stored readings are unchanged.")
    bits = []
    acts = result.get("activities")
    if acts is not None:
        bits.append(f"{acts} activit{'y' if acts == 1 else 'ies'} refreshed")
    if result.get("health_through"):
        days = result.get("health_records")
        bits.append(f"health up to {result['health_through']}" + (f" ({days} day(s))" if days else ""))
    for day, name in result.get("words_attached") or []:
        bits.append(f"their words from earlier are now on {day.isoformat()} ({name})")
    missed = result.get("unavailable") or {}
    out = ("Partly synced Garmin — " if missed else "Synced Garmin — ") + (", ".join(bits) if bits else "done") + "."
    if missed:
        # Partial is said as partial: the readings below may be older than this sync.
        out += "\nNot refreshed (Garmin request failed; stored readings kept): " + "; ".join(
            f"{day}: {', '.join(groups)}" for day, groups in sorted(missed.items()))
    # The fresh numbers ride back on the receipt: a sync that reports "done"
    # without them left the model quoting the pre-sync figure (15 Sep). Sense
    # owns the data; Move borrows it — same _fmt_health as the context line,
    # so one truth path, and what that line leaves out is left out here too.
    if sense_service is not None:
        try:
            from trellis.domain_sense_tool import _fmt_health
            line = _fmt_health(sense_service.recent_health(user_id, now=now))
            if line:
                out += f"\nReadiness now: {line}"
        except Exception:
            _log.warning("sync_garmin: readiness readout failed", exc_info=True)
    return partial(out) if missed else done(out)



def _clock(minutes: float) -> str:
    """Minutes as a stopwatch reads: 31:42, 1:02:18."""
    secs = int(round(minutes * 60))
    h, m, sec = secs // 3600, secs % 3600 // 60, secs % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _per_km(pace_secs: float) -> str:
    secs = int(round(pace_secs))
    return f"{secs // 60}:{secs % 60:02d}/km"


def _span(first: date, last: date) -> str:
    return first.isoformat() if first == last else f"{first.isoformat()} to {last.isoformat()}"


def _of(sport: str | None) -> str:
    return (sport or "unknown").replace("_", " ")


def _fmt_workout(w) -> str:
    """One workout, one line: the day, the sport when it isn't a run, what the
    watch measured over the whole session, then its name and their words."""
    kind = _of(w.activity_type)
    facts = []
    if w.distance_km is not None:
        facts.append(f"{w.distance_km}km")
    if w.duration_min:
        facts.append(_clock(w.duration_min))
    pace = whole_session_pace(w.activity_type, w.distance_km, w.duration_min)
    if pace:
        facts.append(_per_km(pace))
    if w.avg_hr:
        facts.append(f"avg HR {w.avg_hr}")
    if w.climb_m:
        facts.append(f"climb {round(w.climb_m)}m")
    line = f"  {w.ran_on.isoformat()}" + (f" [{kind}]" if "run" not in kind else "")
    if facts:
        line += " — " + ", ".join(facts)
    line += f": {w.name or kind}"
    line += f" — {w.user_note}" if w.user_note else ""
    return line + (f" [activity:{w.garmin_activity_id}]" if w.garmin_activity_id else "")


def _fmt_total(t) -> str:
    facts = []
    if t.distance_km:
        facts.append(f"{t.distance_km}km")
    if t.minutes:
        facts.append(_clock(t.minutes))
    if t.pace_secs:
        facts.append(_per_km(t.pace_secs))
    if t.climb_m:
        facts.append(f"climb {round(t.climb_m)}m")
    if t.avg_hr:
        rests_on = "" if t.hr_known == t.sessions else f" (known for {t.hr_known} of {t.sessions})"
        facts.append(f"avg HR {t.avg_hr}{rests_on}")
    else:
        facts.append("heart rate not recorded")
    return f"{_of(t.sport)} ×{t.sessions}: " + ", ".join(facts)


def _fmt_week(week) -> str:
    one_day = week.first_day == week.last_day
    days = week.first_day.strftime('%-d %b') + ("" if one_day else f" – {week.last_day.strftime('%-d %b')}")
    if not week.whole:
        which = week.first_day.strftime('%a') + ("" if one_day else f"–{week.last_day.strftime('%a')}")
        days += f" (part week: {which} only)"
    done = " · ".join(_fmt_total(t) for t in week.sports) if week.sports else "nothing recorded"
    return f"  {days}: {done}"


def _fmt_logbook(book, sport: str | None) -> str:
    only = f", {sport} only" if sport else ""
    count = len(book.workouts)
    lines = [f"Logbook {_span(book.first, book.last)}{only} — {count} workout{'s' if count != 1 else ''}. "
             "Recorded time: walks in, paused time out."]
    lines.append("Totals:")
    lines.extend("  " + _fmt_total(t) for t in book.totals)
    if len(book.weeks) > 1:
        lines.append("By week (Monday to Sunday, newest first):")
        lines.extend(_fmt_week(w) for w in book.weeks)
    shown = book.workouts[:_HISTORY_SHOWN]
    if count > len(shown):
        lines.append(f"Workouts — the latest {len(shown)} of {count}; the sums cover all {count}. "
                     f"Earlier ones: since={book.first.isoformat()} until={shown[-1].ran_on.isoformat()}")
    else:
        lines.append("Workouts (most recent first):")
    lines.extend(_fmt_workout(w) for w in shown)
    return "\n".join(lines)


_WORDS_SHOWN = 240       # of their words on a day line; run_detail has them whole
_SPORTS_IN_A_MONTH = 3   # named in a month line; the rest are counted


def _fmt_volume(t) -> str:
    """How much, not how fast: a count, a distance, a time, a longest."""
    facts = []
    if t.distance_km:
        facts.append(f"{t.distance_km}km")
    if t.minutes:
        facts.append(_clock(t.minutes))
    if t.sessions > 1 and t.longest_km:
        facts.append(f"longest {t.longest_km}km")
    elif t.sessions > 1 and t.longest_minutes:
        facts.append(f"longest {_clock(t.longest_minutes)}")
    return f"{_of(t.sport)} ×{t.sessions}" + (": " + ", ".join(facts) if facts else "")


def _fmt_month(month) -> str:
    name = month.first_day.strftime("%b %Y")
    if not month.whole:
        name += f" (part: {month.first_day.day}–{month.last_day.day})"
    if not month.sports:
        return f"  {name}: nothing recorded"
    named, rest = month.sports[:_SPORTS_IN_A_MONTH], month.sports[_SPORTS_IN_A_MONTH:]
    said = " · ".join(_fmt_volume(t) for t in named)
    if rest:
        said += f" · other ×{sum(t.sessions for t in rest)}"
    return f"  {name}: {said}"


def _fmt_done(w) -> str:
    facts = []
    if w.distance_km is not None:
        facts.append(f"{w.distance_km}km")
    if w.duration_min:
        facts.append(_clock(w.duration_min))
    pace = whole_session_pace(w.activity_type, w.distance_km, w.duration_min)
    if pace:
        facts.append(_per_km(pace))
    if w.avg_hr:
        facts.append(f"avg HR {w.avg_hr}")
    if w.climb_m:
        facts.append(f"climb {round(w.climb_m)}m")
    said = f"{_of(w.activity_type)} " + ", ".join(facts)
    if w.name:
        said += f" ({w.name})"
    if w.user_note:
        words = w.user_note if len(w.user_note) <= _WORDS_SHOWN else w.user_note[:_WORDS_SHOWN].rstrip() + "… [cut here]"
        said += f' — they said: "{words}"'
    return said


def _fmt_day(view, today: date) -> str:
    label = view.day.strftime("%a %-d %b") + (" (today)" if view.day == today else "")
    planned = "; ".join(f"{p.get('type', 'session')}" + (f": {p['detail']}" if p.get("detail") else "")
                        for p in view.planned) or "nothing"
    if view.done:
        done = "; ".join(_fmt_done(w) for w in view.done)
    else:
        done = "nothing recorded yet" if view.day == today else "nothing recorded"
    return f"  {label} | planned: {planned} | done: {done}"


def _fmt_background(bg) -> str | None:
    """What the coach starts from. Short lines; every figure from the record."""
    if bg is None:
        return None
    lines = ["Training record. From the watch: observations, not conclusions.",
             "planned = intention. done = the record. nothing recorded = not known, not skipped."]
    if bg.days:
        lines.append(f"Last {len(bg.days)} days with anything planned or done:")
        lines.extend(_fmt_day(d, bg.today) for d in bg.days)
    else:
        lines.append("Nothing planned or done in the last 14 days.")
    if bg.awaiting:
        lines.append("Their words, awaiting an activity:")
        for note, fits in bg.awaiting:
            state = "no activity recorded yet" if fits == 0 else f"{fits} activities fit — ask which"
            lines.append(f'  {note.on_date.strftime("%a %-d %b")}: "{note.words}" ({state})')
    if any(w.sports for w in bg.weeks):
        lines.append("By week, Mon–Sun, recorded time:")
        lines.extend(_fmt_week(w) for w in bg.weeks)
    if bg.months:
        lines.append(f"By month, volume only. The record begins {bg.begins.strftime('%-d %b %Y')}:")
        lines.extend(_fmt_month(m) for m in bg.months)
    marks = _fmt_marks(bg.marks)
    if marks:
        lines.append(marks)
    lines.append("Other days, or a comparison: move_get history. One stretch's figures are never another's.")
    return "\n".join(lines)


def _fmt_marks(marks) -> str | None:
    """What they have done, from the whole record — beside what they did lately."""
    if marks is None or marks.longest is None:
        return None
    lines = ["What they have done (running, the whole record — the latest week is not the ceiling):"]
    w = marks.longest
    lines.append(f"  Longest run: {w.distance_km:g}km" + (f", {_clock(w.duration_min)}" if w.duration_min else "")
                 + f" ({w.ran_on.strftime('%-d %b %Y')})")
    r = marks.longest_recent
    lines.append("  Longest in the last four weeks: " + (f"{r.distance_km:g}km ({r.ran_on.strftime('%-d %b')})" if r else "none recorded"))
    if marks.best_week is not None:
        t = next(t for t in marks.best_week.sports if t.distance_km is not None)
        lines.append(f"  Biggest week: {t.sessions} runs, {t.distance_km:g}km (w/c {marks.best_week.monday.strftime('%-d %b %Y')})")
    if marks.recent_weeks:
        runs = [next((t for t in wk.sports if t.distance_km is not None and "run" in t.sport.lower()), None) for wk in marks.recent_weeks]
        counts = [t.sessions if t else 0 for t in runs]
        kms = [t.distance_km if t else 0.0 for t in runs]
        lines.append(f"  Last four whole weeks: {', '.join(str(c) for c in counts)} runs; {', '.join(f'{k:g}' for k in kms)}km")
    return "\n".join(lines)


def _fmt_agreed(direction: dict | None, today: date) -> str | None:
    """What they agreed to, by their press — not what was only suggested."""
    lines = _direction_lines(direction)
    if not lines:
        return None
    when = direction.get("agreed_on")
    head = "AGREED — their press" + (f", {date.fromisoformat(when).strftime('%-d %b')}" if when else "") + ":"
    due = direction.get("revisit")
    if due and date.fromisoformat(due) <= today:
        lines.append("It is due to be looked at again — raise it.")
    return head + "\n" + "\n".join("  " + line for line in lines)


_ENTRIES_IN_CONTEXT = 20   # live athlete entries that ride the coach's context; the rest are a count
_QUESTIONS_IN_CONTEXT = 6
_BASIS_KEY = "said: their words · read: a record · hypothesis: yours, unconfirmed · unknown: how it was known was not recorded"


def _fmt_entry(entry, *, with_id: bool) -> str:
    line = f"[{entry.basis} {entry.noted_on.strftime('%-d %b')}] {entry.topic}: {entry.text}"
    if entry.source:
        line += f" (from {entry.source})"
    if with_id:
        line += f" (id {entry.id})"
    return line


def _fmt_question(question, today: date, *, with_id: bool) -> str:
    if question.status == "open":
        state = "not asked yet"
    elif question.status == "asked":
        state = f"asked {question.asked_on.strftime('%-d %b')}, unanswered" if question.asked_on else "asked, unanswered"
    elif question.status == "deferred":
        due = question.until
        state = ("deferred, due now" if due and due <= today else
                 f"deferred until {due.strftime('%-d %b')}" if due else "deferred")
    else:
        state = question.status
    line = f"{state}: {question.need} — why: {question.why}"
    if question.resolution and question.status != "open":
        line += f" — {question.resolution}"
    if with_id:
        line += f" (id {question.id})"
    return line


def _fmt_assessment(made: dict) -> str:
    lines = [f"Capability: {made['capability']}", f"Limits progress: {made['limiter']}", f"Why the approach fits: {made['fit']}"]
    if made.get("uncertain"):
        lines.append(f"Still unknown: {made['uncertain']}")
    if made.get("evidence"):
        lines.append(f"Evidence: {made['evidence']}")
    return "\n".join(lines)


def _fmt_review(review) -> str:
    lines = [f"Review {_span(review.first_day, review.last_day)}:", f"  Meant: {review.intended}",
             "  Happened (Python's record):"]
    lines.extend("    " + line for line in review.record.splitlines())
    for label, value in (("Experienced", review.experienced), ("Supports", review.supports),
                         ("Contradicts", review.contradicts), ("Uncertain", review.uncertain)):
        if value:
            lines.append(f"  {label}: {value}")
    lines.append(f"  Decided: {review.decision}")
    return "\n".join(lines)


def _fmt_decisions(weeks: list, directions: list, reviews: list, tz) -> str:
    lines = ["Agreed directions (their press), newest first:"]
    if not directions:
        lines.append("  none yet")
    for p in directions:
        when = (p.resolved_at or p.created_at).astimezone(tz).strftime("%-d %b")
        lines.append(f"  agreed {when}:")
        lines.extend("    " + line for line in _direction_lines(p.plan.get("direction")))
    lines.append("Agreed weeks (their press), newest first:")
    if not weeks:
        lines.append("  none yet")
    for p in weeks:
        when = (p.resolved_at or p.created_at).astimezone(tz).strftime("%-d %b")
        lines.append(f"  agreed {when}" + (f" — why: {p.reasoning}" if p.reasoning else "") + ":")
        lines.extend("    " + _fmt_session(x) for x in p.plan.get("week", []) if isinstance(x, dict) and x.get("date"))
    lines.append("Reviews, newest first:")
    if not reviews:
        lines.append("  none yet")
    for r in reviews:
        lines.extend("  " + line for line in _fmt_review(r).splitlines())
    lines.append("Proposed = yours, unanswered (in context). Agreed = their press. Planned = the stored week. "
                 "Done = what the watch recorded (history).")
    return "\n".join(lines)


def _fmt_athlete(entries: list, questions: list, today: date) -> str:
    """The whole record: live entries, each with what it replaced beneath it;
    retired entries after, with their chains too; anything superseded that
    neither chain reaches, last. Every entry appears once."""
    by_id = {e.id: e for e in entries}
    shown: set = set()

    def chain(entry) -> list[str]:
        lines, older = [], by_id.get(entry.supersedes)
        while older is not None and older.id not in shown:
            shown.add(older.id)
            lines.append(f"    replaced {_fmt_entry(older, with_id=False)}"
                         + (f" — because {older.because}" if older.because else ""))
            older = by_id.get(older.supersedes)
        return lines

    lines = [f"Athlete record ({_BASIS_KEY}):"]
    live = [e for e in entries if e.status == "live"]
    if not live:
        lines.append("  Nothing held yet.")
    for entry in live:
        shown.add(entry.id)
        lines.append("  " + _fmt_entry(entry, with_id=True))
        if entry.evidence:
            lines.append(f"    evidence: {entry.evidence}")
        lines.extend(chain(entry))
    retired = [e for e in entries if e.status == "retired"]
    if retired:
        lines.append("Retired:")
        for entry in retired:
            shown.add(entry.id)
            lines.append("  " + _fmt_entry(entry, with_id=False) + (f" — because {entry.because}" if entry.because else ""))
            lines.extend(chain(entry))
    left = [e for e in entries if e.id not in shown]
    if left:
        lines.append("Superseded, replacement gone:")
        lines.extend("  " + _fmt_entry(e, with_id=False) + (f" — because {e.because}" if e.because else "") for e in left)
    lines.append("Questions:")
    if not questions:
        lines.append("  None held.")
    lines.extend("  " + _fmt_question(q, today, with_id=True) for q in questions)
    return "\n".join(lines)


def _fmt_athlete_context(entries: list, questions: list, today: date) -> str:
    """The cut that rides every Move turn: live entries, newest first, to a
    ceiling; the questions still standing, with ids so an answer is one call."""
    lines = [f"Athlete record ({_BASIS_KEY}):"]
    if not entries:
        lines.append("  Nothing held yet. Read the record; what you work out is a hypothesis; what they tell you is said.")
    lines.extend("  " + _fmt_entry(e, with_id=False) for e in entries[:_ENTRIES_IN_CONTEXT])
    if len(entries) > _ENTRIES_IN_CONTEXT:
        lines.append(f"  +{len(entries) - _ENTRIES_IN_CONTEXT} more — move_get athlete")
    lines.append("  To correct or retire one: move_get athlete for its id.")
    standing = [q for q in questions if q.status in ("open", "asked")
                or (q.status == "deferred" and q.until is not None and q.until <= today)]
    if not standing:
        lines.append("  No question held. Asking one whose answer would change a decision: hold it (what=question, asked=true).")
    if standing:
        lines.append("Questions you hold (ask when it would change a decision; record the answer with its id):")
        lines.extend("  " + _fmt_question(q, today, with_id=True) for q in standing[:_QUESTIONS_IN_CONTEXT])
        if len(standing) > _QUESTIONS_IN_CONTEXT:
            lines.append(f"  +{len(standing) - _QUESTIONS_IN_CONTEXT} more — move_get athlete")
    return "\n".join(lines)


def _nothing_in(book, sport: str | None, latest: list) -> str:
    what = f"No {sport} is" if sport else "Nothing is"
    said = f"{what} recorded for {_span(book.first, book.last)}."
    if latest:
        said += f" The latest workout on record is {latest[0].ran_on.isoformat()}."
    else:
        said += " Nothing is recorded at all yet — sync_garmin pulls recent activities from their watch."
    return said


def _fmt_type_total(row: dict) -> str:
    facts = [_clock(row["secs"] / 60)]
    if row.get("distance_km") is not None:
        facts.append(f"{row['distance_km']}km")
    if row.get("pace_secs"):
        facts.append(_per_km(row["pace_secs"]))
    if row.get("avg_hr"):
        facts.append(f"avg HR {row['avg_hr']}")
    times = f" ×{row['count']}" if row.get("count", 1) > 1 else ""
    return f"{row['label']}{times} " + ", ".join(facts)


def _fmt_laps_state(laps: dict, tz) -> str | None:
    """What is NOT known about this workout's detail, and why. Never fetched,
    a fetch that failed, and a detail that arrived with no laps in it are three
    different things; the coach is told which."""
    if laps.get("state") != "incomplete":
        return None
    missing = laps.get("missing") or []
    what = "this workout's detail" if "fetch" in missing else ", ".join(missing)
    said = f"Fetch failed: {what}"
    if laps.get("tried_at"):
        said += f", tried {laps['tried_at'].astimezone(tz).strftime('%-d %b %H:%M')}"
    if laps.get("asked_again_after"):
        said += f", retried after {laps['asked_again_after'].astimezone(tz).strftime('%H:%M')}"
    return said + ". Not an empty answer. Below: what was stored before."


def _fmt_run_detail(detail: dict, tz=timezone.utc) -> str:
    o = detail["overall"]
    head = o.get("name") or "run"
    bits = []
    if o.get("date"):
        bits.append(o["date"])
    if o.get("distance_km") is not None:
        bits.append(f"{o['distance_km']}km")
    if o.get("duration_min") is not None:
        bits.append(_clock(o["duration_min"]))
    if o.get("pace_secs"):
        bits.append(_per_km(o["pace_secs"]))
    if o.get("avg_hr"):
        bits.append(f"avg HR {o['avg_hr']}")
    if o.get("max_hr"):
        bits.append(f"max HR {o['max_hr']}")
    if o.get("climb_m"):
        bits.append(f"climb {round(o['climb_m'])}m")
    lines = [f"{head} — " + ", ".join(bits) if bits else head]
    if o.get("pace_secs"):
        lines[0] += " — whole session, recorded time: walks in, paused time out"
    if o.get("activity_id"):
        lines[0] += f" [activity:{o['activity_id']}]"
    if o.get("their_words"):
        lines.append(f"Their words: {o['their_words']}")
    if detail.get("moving"):
        lines.append("Moving (what the watch detected): "
                     + " · ".join(_fmt_type_total(r) for r in detail["moving"]))
    if detail.get("phases"):
        lines.append("Phases (what the workout set, however it was covered): "
                     + " · ".join(_fmt_type_total(r) for r in detail["phases"]))
    laps = detail.get("laps") or {}
    failed_fetch = _fmt_laps_state(laps, tz)
    if failed_fetch:
        lines.append(failed_fetch)
    splits = detail.get("splits") or []
    if splits:
        aggregated = any(s.get("count") for s in splits)
        lines.append(
            "Split totals by TYPE (no lap-by-lap data for this activity):"
            if aggregated else "Splits (in order):"
        )
        for s in splits:
            if aggregated:
                seg = [f"  {s.get('type', 'segment')} ×{s.get('count', 1)}"]
                if s.get("distance_km") is not None:
                    seg.append(f"{s['distance_km']}km total")
                if s.get("time"):
                    seg.append(f"{s['time']} total")
            else:
                head = f"  #{s['i']}"
                if s.get("type"):
                    head += f" {s['type']}"
                seg = [head]
                if s.get("distance_km") is not None:
                    seg.append(f"{s['distance_km']}km")
                if s.get("time"):
                    seg.append(s["time"])
            if s.get("pace"):
                seg.append(s["pace"])
            if s.get("avg_hr"):
                seg.append(f"HR {s['avg_hr']}")
            if s.get("max_hr"):
                seg.append(f"(max {s['max_hr']})")
            lines.append(" ".join(seg))
    elif laps.get("state") == "never":
        lines.append("(laps never fetched)")
    elif laps.get("state") == "incomplete":
        lines.append("(no laps stored yet)")
    else:
        lines.append("(fetched whole: Garmin has no laps for it)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Context loader (Tier 1b) + snapshot (Tier 2)
# ---------------------------------------------------------------------------

def move_context_loader(move_service, goal_reader) -> ContextLoader:
    """Loaded only when training is routed. Carries the role + the goal + the
    stored plan + what was done lately + THIS WEEK's real dates, so the coach
    speaks from reality and never invents dates."""
    def loader(user_id: UUID, now: datetime) -> str | None:
        parts: list[str] = [MOVE_COACH_GUIDANCE]

        try:
            goals = goal_reader.list_training_goals(user_id)
            if goals:
                parts.append("Training goal(s):\n" + "\n".join(f"  {g.summary()}" for g in goals))
            else:
                parts.append("No training goal set yet — help them define a realistic one.")
            left = move_service.time_to_goals(user_id, now=now)
            if left:
                parts.append("Time left (Python's count):\n" + "\n".join(
                    f"  {t.title}: " + (f"{t.weeks} weeks and {t.extra_days} days" if t.days >= 0
                                        else f"passed {abs(t.days)} days ago") for t in left))
        except Exception:
            _log.warning("training_context: goals load failed", exc_info=True)

        try:
            plan = move_service.get_plan(user_id)
            if plan is None or not plan.plan:
                parts.append("No plan stored yet — understand their starting point, then build one.\n"
                             "No assessment yet: read the record, then keep one (what=assessment) before a strategy.")
            else:
                if plan.plan.get("arc"):
                    parts.append("Arc: " + str(plan.plan["arc"]))
                agreed = _fmt_agreed(plan.plan.get("direction"), now.astimezone(move_service.timezone).date())
                if agreed:
                    parts.append(agreed)
                if plan.plan.get("reasoning"):
                    parts.append("Why the stored week: " + str(plan.plan["reasoning"]))
                if plan.plan.get("assessment"):
                    made = plan.plan["assessment"]
                    stale = " — A REVIEW HAS BEEN KEPT SINCE: revise this, or say in your reply why it stands" \
                        if move_service.assessment_older_than_review(user_id) else " — revise it when the evidence does"
                    parts.append(f"Assessment (yours, {date.fromisoformat(made['updated_on']).strftime('%-d %b')}{stale}):\n"
                                 + "\n".join("  " + line for line in _fmt_assessment(made).splitlines()
                                              if not line.startswith("Evidence:")))
                else:
                    parts.append("No assessment yet: read the record, then keep one (what=assessment) before a strategy.")
        except Exception:
            _log.warning("training_context: plan load failed", exc_info=True)

        # What is held about them, and how each thing is known. Their press on a
        # week never changes this; only a new entry does.
        try:
            parts.append(_fmt_athlete_context(
                move_service.athlete(user_id), move_service.questions(user_id),
                now.astimezone(move_service.timezone).date()))
        except Exception:
            _log.warning("training_context: athlete record failed", exc_info=True)

        # What was DONE, beside what was planned: the plan is the path chosen,
        # not evidence. Without this the coach met every conversation with the
        # plan, the readiness numbers, and nothing of the running itself.
        try:
            record = _fmt_background(move_service.background(user_id, now=now))
            if record:
                parts.append(record)
        except Exception:
            _log.warning("training_context: training record failed", exc_info=True)

        # Unfinished business is a RECORD, not something to remember: a proposal
        # they haven't answered is shown until they do.
        try:
            for waiting in move_service.open_proposals(user_id):
                what = "NOT AGREED" if waiting.kind == "direction" else "NOT STORED"
                parts.append(
                    f"PROPOSED BY YOU, {what} — sent to them with Store this / Change it buttons, "
                    f"{waiting.created_at.astimezone(move_service.timezone).strftime('%a %-d %b %H:%M')}; not answered yet:\n"
                    f"{_week_lines(waiting.plan)}\n"
                    "Only their press stores it. If they want it different, propose again."
                )
        except Exception:
            _log.warning("training_context: open proposal failed", exc_info=True)

        # Readiness/recovery (sleep, HRV, resting heart rate) lives in the Sense room and
        # is surfaced every turn by sense_snapshot; the coach reads it from context
        # and factors it into how hard to push.

        # The real calendar, so sessions land on real days. A stored week left
        # in the past is REPORTED: what to do about it depends on what they said.
        try:
            week = move_service.current_week(now)
            parts.append(
                "This week's real dates:\n"
                + "\n".join(f"  {d['weekday']} {d['date']}" + (" (today)" if d["is_today"] else "") for d in week)
            )
            monday = week[0]["date"]
            stored = [str(s.get("date", "")) for s in move_service.week_sessions(user_id) if s.get("date")]
            if stored and all(d < monday for d in stored):
                parts.append(f"The stored week has passed (last planned day {max(stored)}). "
                             "Nothing is planned for this week.")
        except Exception:
            _log.warning("training_context: week dates failed", exc_info=True)

        return "[Training]\n" + "\n\n".join(parts)

    return loader


def move_snapshot(move_service) -> ContextLoader:
    """Tier 2 — every turn, whatever the routing. What exists: today's
    session, a proposal waiting, what was agreed, words awaiting an activity."""
    def loader(user_id: UUID, now: datetime) -> str | None:
        lines = []
        try:
            session = move_service.todays_session(user_id, now)
            if session:
                lines.append(f"Today's run: {session.get('type', 'run')} — {str(session.get('detail', ''))[:50]}")
        except Exception:
            _log.warning("move_snapshot session failed", exc_info=True)
        try:
            for waiting in move_service.open_proposals(user_id):
                what = "an agreement" if waiting.kind == "direction" else "a week"
                lines.append(f"Training: {what} you proposed is waiting for their answer.")
        except Exception:
            _log.warning("move_snapshot proposal failed", exc_info=True)
        # Whatever the message is about: what they agreed, and words still waiting.
        try:
            plan = move_service.get_plan(user_id)
            agreed = (plan.plan.get("direction") if plan and plan.plan else None) or {}
            if agreed.get("what"):
                due = agreed.get("revisit")
                lines.append(f"Training, agreed with them: {agreed['what']}"
                             + (f" (look again {date.fromisoformat(due).strftime('%-d %b')})" if due else ""))
            waiting = len(move_service.held_words(user_id))
            if waiting:
                lines.append(f"Training: their words on {waiting} workout{'s' if waiting != 1 else ''} await the activity.")
        except Exception:
            _log.warning("move_snapshot agreement failed", exc_info=True)
        return "\n".join(lines) or None

    return loader


# ---------------------------------------------------------------------------
# Routing signals
# ---------------------------------------------------------------------------

MOVE_SIGNALS: list[str] = [
    "run", "running", "ran", "jog", "training", "train",
    "workout", "session", "long run", "easy run", "intervals", "tempo",
    "pace", "mileage", "marathon", "5k", "10k", "half marathon", "race", "coach",
]

# The rooms inside the move house (running coach), for semantic routing. Each
# phrase is embedded separately and the house scores by its BEST-matching room.
# Recovery/readiness rooms belong to the sense house, deliberately absent here.
MOVE_ROOMS: list[str] = [
    "running and training",
    "workout plans and sessions",
    "intervals and long runs",
    "tempo and pace",
    "weekly mileage",
    "races and race goals",
    "building fitness",
    "mobility and stretching",
    "warm-ups and activation",
    "pushing workouts to the Garmin watch",
]


# ---------------------------------------------------------------------------
# Registration factory
# ---------------------------------------------------------------------------

def move_tools(move_service, sense_service=None) -> list[tuple[dict, Any]]:
    return [
        (MOVE_GET_TOOL,
         lambda uid, inp, now: handle_move_get(uid, inp, now, move_service=move_service)),
        (MOVE_UPDATE_TOOL,
         lambda uid, inp, now: handle_move_update(uid, inp, now, move_service=move_service)),
        (PUSH_TO_WATCH_TOOL,
         lambda uid, inp, now: handle_push_to_watch(uid, inp, now, move_service=move_service)),
        (SYNC_GARMIN_TOOL,
         lambda uid, inp, now: handle_sync_garmin(
             uid, inp, now, move_service=move_service, sense_service=sense_service)),
    ]


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _fmt_session(s: dict) -> str:
    stype = s.get("type", "run")
    detail = s.get("detail", "")
    day = s.get("date", "")
    line = f"{day} — {stype}"
    if detail:
        line += f": {detail}"
    return line
