"""
Training service — thin. The coaching judgment lives in the oracle turn (see
domain_move_claude); this only: persists the plan, reads the goal from the
second brain, OWNS THE CALENDAR (the real dates of this week — so the coach never
invents them), refreshes Garmin data, and builds structured workouts. Returns
typed data only — string formatting belongs to the tool handler.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Protocol
from uuid import UUID, uuid4

from trellis.domain_move_models import (
    AthleteEntry, Background, BlockPoint, DayView, Gap, Logbook, Marks, MonthTotal, PendingNote,
    PlanProposal, RunLog, RunRange, SportTotal, TrainingPlan, WeekTotal,
)
from trellis.domain_move_repo import TrainingRepository

_log = logging.getLogger(__name__)


class GoalReader(Protocol):
    """Training-relevant goals, read from the second brain — training stores none.
    `list_past_races` is optional on a reader: without it there is no reference build."""
    def list_training_goals(self, user_id: UUID) -> list: ...


class GarminWorkoutPort(Protocol):
    """Watch workouts: push, schedule, list, delete (infra_garmin.GarminDirectService)."""
    def push_workout(self, user_id: UUID, workout_json: Any) -> str: ...
    def schedule_workout(self, user_id: UUID, workout_id: str, on_date: date) -> None: ...
    def list_workouts(self, user_id: UUID, *, limit: int = 30) -> list[dict]: ...
    def delete_workout(self, user_id: UUID, workout_id: str) -> None: ...


class GarminActivityPort(Protocol):
    """Read recent activities (any type) + one activity's full detail from Garmin
    (see infra_garmin.GarminActivityReader). Recent + small only — the CSV path is
    for bulk history."""
    def recent_activities(self, user_id: UUID, *, limit: int) -> list: ...
    def activity_detail(self, user_id: UUID, activity_id: str) -> Any: ...


class GarminSyncPort(Protocol):
    """Refresh synced Garmin data (daily health + activities + details) for a user
    (see infra_garmin.GarminSyncService). Returns a summary with record counts."""
    def sync_recent(self, user_id: UUID, *, days: int) -> Any: ...


class WorkoutSpecError(ValueError):
    """The coach's workout spec couldn't be turned into a Garmin workout."""


class AmbiguousWorkout(ValueError):
    """More than one recorded activity fits — which one is theirs to say."""
    def __init__(self, candidates: list) -> None:
        super().__init__("several activities fit")
        self.candidates = candidates


class NoSuchProposal(LookupError):
    """No proposal with that id for this person."""


class ProposalNotOpen(ValueError):
    """Already answered, or replaced by a newer one — its status is the message."""


class MalformedProposal(ValueError):
    """It could not be stored as shown."""


class NoSuchEntry(LookupError):
    """No live athlete entry with that id for this person."""


class BadSource(ValueError):
    """A 'read' entry names no record Trellis holds."""


@dataclass(frozen=True)
class TimeToGoal:
    """How long is actually left before a dated goal. Python's sum, not the model's."""
    title: str
    on: date
    days: int                  # negative once it has passed
    weeks: int                 # whole weeks of those days
    extra_days: int


@dataclass(frozen=True)
class PlannedSession:
    """One proposed session added up from its steps. A figure that cannot be
    told from the steps is None, and `whole` says whether every step counted."""
    kind: str                      # easy | hard | long
    km: float | None
    minutes: float | None
    work_min: float | None         # minutes at effort: interval and run steps — a tempo's steady block is its work
    km_whole: bool
    min_whole: bool
    estimated: bool = False        # a step borrowed last week's pace for its kind


@dataclass(frozen=True)
class DoneWeek:
    """Last week, from the watch, per kind of run. None = not recorded."""
    first: date
    last: date
    runs: int
    km: float | None
    minutes: float | None
    long_km: float | None
    long_min: float | None
    hard_work_min: float | None    # minutes at effort from the laps when held, else the hard session whole
    hard_from_laps: bool
    paces: dict[str, float] = field(default_factory=dict)   # seconds per km by kind, whole-session, for estimates
    ran_on: tuple[date, ...] = ()                            # the days a run was recorded


@dataclass(frozen=True)
class AgreedWeek:
    """The week they pressed for those dates, added up from its steps. None = not told from the steps."""
    km: float | None
    minutes: float | None
    long_km: float | None
    long_min: float | None
    hard_work_min: float | None    # minutes at effort in the hard session's steps
    estimated: bool
    run_days: tuple[tuple[date, str], ...]   # (date, type) of every run on it


@dataclass(frozen=True)
class BuildCheck:
    """What Python says of a proposed week against last week's record."""
    state: str                     # first | builds | cap | taper | holds | eases | deload | unmeasured
    line: str                      # on the card and in the tool result
    needs_yes: bool                # their press is the approval of a hold, ease or deload


class NoSuchWorkout(LookupError):
    """The day has activities, but none of the sport named (not synced yet?)."""
    def __init__(self, sport: str, that_day: list) -> None:
        super().__init__(f"no {sport} activity that day")
        self.sport, self.that_day = sport, that_day


_TOPIC_WORDS = 6         # an entry's label, when none is given: its own first words
_BASES = ("said", "read", "hypothesis")   # what the model may claim; 'unknown' is the migration's alone
_RUN_TYPES = ("easy", "long", "intervals", "tempo", "hills", "fartlek", "progression", "recovery", "assessment")
# What kind of run a session was, for the gap: the planned type first, else words in the watch's name.
_EASY_TYPES = ("easy", "recovery")
_HARD_TYPES = ("intervals", "tempo", "hills", "fartlek")
_LONG_TYPES = ("long", "progression")
_LONG_WORDS = re.compile(r"\blong\b", re.I)
_HARD_WORDS = re.compile(r"interval|tempo|fartlek|hill|repeat|\breps?\b|time trial|race pace|race effort|progress|threshold"
                         r"|\d\s*[x×]\s*\d", re.I)
_EASY_WORDS = re.compile(r"\beasy\b|recovery|\bjog\b|shake", re.I)
_GAP_WEEKS = 4           # whole weeks read as "now", and as "at this point" of the last build
_REFERENCE_WEEKS = 16    # weeks before the last race searched for its peak week
# The build check (22 Nov 2026, the user's numbers): a proposed week is set against LAST WEEK'S
# RECORD — what the watch holds — and passes when it builds, is at the cap, or is the taper.
# Everything else (a hold, an ease, a deload) asks: a reason on the card, and their press is the yes.
BUILD_WEEK_PCT = 8.0       # the week's total, up at least this much — AND... (5 for one card: the coach lands just over
                           # the floor, so the floor is the step; 8 reaches the cap from 30km in seven weeks)
BUILD_LONG_KM = 1.0        # ...the long run, up at least this...
BUILD_LONG_MIN = 7.0       # (when both sides are only timed)
BUILD_HARD_MIN = 3.0       # ...or the hard session's work, up at least this. With nothing dropping (23 Nov 2026).
CAP_WEEK_KM = 50.0         # past this, holding the week counts as built (from the goal's arithmetic, not an old block)
CAP_LONG_KM = 21.0         # reached once, holding the long run counts as built
TAPER_WEEKS = 3            # the last weeks before a dated race: easing passes
DELOAD_AFTER_BUILDS = 3    # a deload needs this many built weeks behind it
HOLD_PCT = 5.0             # within this of last week is a hold, not an ease
_MOST_IN_A_DAY = 50      # activities read for one day — far past any real day
_LATEST_SEARCHED = 30    # how far back "the latest of that sport" looks
_LOGBOOK_CEILING = 5000  # activities read for one stretch — years of training
_RECENT_DAYS = 28        # the stretch read when no days are named
_WEEKS_OF_BACKGROUND = 8      # whole weeks before this one that ride the coach's context — at least
_DAYS_OF_BACKGROUND = 14 # days shown one by one, planned beside done
_MONTHS_OF_BACKGROUND = 12
_PACED = ("run", "walk", "hik")   # the sports spoken of in minutes per km
_PACE_NEEDS_M = 200      # a pace over less ground than this is noise; its time and distance are still given
_MOVING = {"run": "running", "walk": "walking", "stand": "standing"}
_PHASES = {"warmup": "warmup", "work": "work", "recovery": "rest/recovery", "cooldown": "cooldown"}


def _of_its_kind(proposal: PlanProposal) -> dict:
    """What a press on this proposal may store: the week — and nothing its card
    did not show. A `direction` key a record happens to hold is not stored:
    there are no blocks to agree (22 Nov 2026)."""
    return {k: v for k, v in proposal.plan.items() if k != "direction"}


def _text(text: Any) -> str | None:
    """The text, stripped; None when empty. No cap: what the coach writes is
    the coach's; only always-loaded slots are shaped by Python."""
    cleaned = str(text or "").strip()
    return cleaned or None


def _sport_is(name: str | None, sport: str) -> bool:
    return bool(name) and sport.lower().rstrip("s") in str(name).lower()


def _is_sport(workout: RunLog, sport: str) -> bool:
    """'run' fits 'running' and 'trail_running'; 'strength' fits 'strength_training'."""
    want = sport.strip().lower().replace(" ", "_")
    kind = (workout.activity_type or "").lower()
    return bool(want) and (want in kind or kind in want or want.rstrip("s") in kind)


@dataclass(frozen=True)
class WatchPush:
    name: str
    replaced: bool = False          # this date already had a workout Trellis pushed
    old_copy_left: bool = False     # ...and removing that older copy failed


@dataclass(frozen=True)
class WeekPush:
    """What their press on a week sent to the watch: the runs that went, by
    day, and the days that could not (with why). Rest and strength days are
    not the watch's; past days are not scheduled."""
    pushed: tuple[tuple[date, str], ...] = ()
    failed: tuple[tuple[date, str], ...] = ()
    open: tuple[tuple[date, str], ...] = ()     # runs the coach wrote without steps: on the watch as open runs


_ONE_DURATION = re.compile(r"(?<![\dx×])(\d+)\s*(?:min|mins|minutes)\b", re.I)
_ONE_DISTANCE = re.compile(r"(?<![\dx×])(\d+(?:\.\d+)?)\s*(?:km|k)\b", re.I)
_STRUCTURED = ("intervals", "tempo", "hills", "fartlek")   # the detail is a structure, not one figure: pushed open, detail in the name


def steps_summary(steps: list) -> str:
    """The coach's steps as one line a person reads: '12 min easy · 6 × (400m at
    6:10–6:30/km, 90 s jog) · 8 min easy'. Rendering only — nothing is added."""
    def measure(step: dict) -> str:
        if step.get("duration"):
            raw = str(step["duration"]).strip()
            if raw.endswith("min"):
                return f"{raw[:-3]} min"
            if raw.endswith("s") and raw[:-1].isdigit():
                return f"{raw[:-1]} s"
            return raw
        if step.get("distance"):
            return str(step["distance"]).strip()
        return "open"

    def one(step: dict) -> str:
        if str(step.get("kind", "")).lower() == "repeat":
            inner = ", ".join(one(x) for x in step.get("steps") or [])
            return f"{step.get('times')} × ({inner})"
        kind = str(step.get("kind", "")).lower()
        label = {"warmup": "easy", "cooldown": "easy", "recovery": "jog", "rest": "rest"}.get(kind, "")
        parts = [measure(step)]
        if label:
            parts.append(label)
        if step.get("pace"):
            parts.append(f"at {step['pace']}/km")
        if step.get("hr"):
            parts.append(f"HR {step['hr']}")
        return " ".join(parts)

    return " · ".join(one(x) for x in steps if isinstance(x, dict))


def _pace_secs(value: Any) -> float | None:
    """The middle of a pace band, in seconds per km. None when unreadable."""
    parts = [p for p in re.split(r"\s*[-–]\s*", str(value or "").strip()) if p]
    secs = [x for x in (_pace_to_seconds(p) for p in parts) if x]
    return sum(secs) / len(secs) if secs else None


def _leaf_measure(step: dict, assumed_pace: float | None) -> tuple[float | None, float | None, bool]:
    """One step as km and minutes: a timed step at a pace is a distance too, a
    measured step at a pace is a time too. A step with no pace of its own
    borrows `assumed_pace` (last week's, for that kind of run) and says so.
    Open steps measure nothing."""
    secs = _parse_duration_seconds(str(step["duration"])) if step.get("duration") else None
    metres = _parse_distance_meters(str(step["distance"])) if step.get("distance") else None
    pace = _pace_secs(step.get("pace"))
    assumed = pace is None and assumed_pace is not None and bool(secs) != bool(metres)
    pace = pace or assumed_pace
    km = metres / 1000 if metres else (secs / pace if secs and pace else None)
    minutes = secs / 60 if secs else (metres / 1000 * pace / 60 if metres and pace else None)
    return km, minutes, assumed


def planned_session(session: dict, paces: dict[str, float] | None = None) -> PlannedSession | None:
    """A proposed run added up from its steps — or from the one figure its
    detail names when it has none. `paces`: seconds per km by kind of run,
    borrowed by a step that names no pace (an estimate, marked). None for a
    day that is not a run."""
    kind = _run_family(str(session.get("type") or ""))
    if kind is None:
        return None
    steps = session.get("steps")
    if steps in (None, "", []):
        steps = run_spec(str(session.get("type") or "run"), str(session.get("detail") or "")).get("steps") or []
    borrowed = (paces or {}).get(kind)
    km = minutes = work = 0.0
    km_whole = min_whole = True
    seen = estimated = False

    def walk(items: list, times: int) -> None:
        nonlocal km, minutes, work, km_whole, min_whole, seen, estimated
        for step in items:
            if not isinstance(step, dict):
                continue
            kind_ = str(step.get("kind", "")).lower()
            if kind_ == "repeat":
                walk(step.get("steps") or [], times * max(int(step.get("times") or 1), 1))
                continue
            if kind_ == "rest":
                continue
            seen = True
            step_km, step_min, assumed = _leaf_measure(step, borrowed)
            estimated = estimated or assumed
            if step_km is None:
                km_whole = False
            else:
                km += step_km * times
            if step_min is None:
                min_whole = False
            else:
                minutes += step_min * times
                if kind_ in ("interval", "run"):   # a steady block in a tempo is the work; warmup/cooldown/recovery are not
                    work += step_min * times

    walk(steps, 1)
    if not seen:
        return PlannedSession(kind=kind, km=None, minutes=None, work_min=None, km_whole=False, min_whole=False)
    return PlannedSession(kind=kind, km=round(km, 2) if km_whole else None, minutes=round(minutes, 1) if min_whole else None,
                          work_min=round(work, 1) if min_whole and kind == "hard" else None,
                          km_whole=km_whole, min_whole=min_whole, estimated=estimated)


def _run_family(session_type: str) -> str | None:
    t = session_type.lower()
    if t in _LONG_TYPES:
        return "long"
    if t in _HARD_TYPES or t == "assessment":
        return "hard"
    if t in _EASY_TYPES:
        return "easy"
    return None


def run_spec(kind: str, detail: str) -> dict:
    """A session on an agreed week -> the simplest watch workout Python can
    stand behind: one run step, timed or measured when the detail names
    exactly ONE figure, open (press lap) otherwise. The name is short — the
    kind and that one figure ("Long run 10km", "Intervals run"); the whole
    detail rides as the step's note, which the watch shows. No judgment here
    — structure is the coach's, through push_to_watch."""
    kind = (kind or "run").strip().lower()
    text = " ".join(str(detail or "").split())
    step: dict = {"kind": "run"}
    figure = ""
    if kind not in _STRUCTURED:
        minutes, kms = _ONE_DURATION.findall(text), _ONE_DISTANCE.findall(text)
        if len(minutes) == 1 and not kms:
            step["duration"] = figure = f"{int(minutes[0])}min"
        elif len(kms) == 1 and not minutes:
            step["distance"] = figure = f"{float(kms[0]):g}km"
    if text:
        step["note"] = text
    name = f"{kind.capitalize()} run" + (f" {figure}" if figure else "")
    return {"name": name, "steps": [step]}


class MoveService:
    def __init__(
        self,
        repo: TrainingRepository,
        goals: GoalReader,
        tz: tzinfo,
        *,
        garmin_push: GarminWorkoutPort | None = None,
        garmin_read: GarminActivityPort | None = None,
        garmin_sync: GarminSyncPort | None = None,
        health_repo=None,  # stored activity details (fetch-through cache)
        projection=None,   # optional view with .plan_changed(user_id); none wired today
    ) -> None:
        self._repo = repo
        self._goals = goals
        self._tz = tz
        self._garmin_push = garmin_push
        self._garmin_read = garmin_read
        self._garmin_sync = garmin_sync
        self._health = health_repo
        self._projection = projection

    @property
    def timezone(self) -> tzinfo:
        return self._tz

    def _project_plan(self, user_id: UUID) -> None:
        """Refresh the projected plan page, if a view is wired. Never raises — a failed
        write must not break the bot."""
        if self._projection is None:
            return
        try:
            self._projection.plan_changed(user_id)
        except Exception:
            _log.warning("plan projection failed", exc_info=True)

    # -- plan (persist what the coach authors) --------------------------------

    def get_plan(self, user_id: UUID) -> TrainingPlan | None:
        return self._repo.get(user_id)

    # -- Whose decision a plan change is ---------------------------------------
    # The plan was stored in the turn it was first suggested, then stored again,
    # differently, after they objected. Two attempts to have Python tell from
    # their WORDS whether they had agreed, or instructed, were each broken by an
    # independent review ("Is that plan okay?" approved; "I have pilates on
    # Friday" rewrote Friday). So nothing is read from words: every change to
    # the week is HELD as a proposal, they are shown the record itself, and the
    # only thing that stores it is their press of the button under it.

    def time_to_goals(self, user_id: UUID, *, now: datetime) -> list[TimeToGoal]:
        """How long is left to each dated training goal, on their clock."""
        today = now.astimezone(self._tz).date()
        found = []
        for goal in self._goals.list_training_goals(user_id):
            if getattr(goal, "target_date", None):
                days = (goal.target_date - today).days
                found.append(TimeToGoal(title=goal.title, on=goal.target_date, days=days,
                                        weeks=days // 7 if days >= 0 else -((-days) // 7), extra_days=abs(days) % 7))
        return found

    def propose_plan(self, user_id: UUID, *, plan: dict, replace_week: bool, now: datetime,
                     reasoning: str | None = None, eases: str | None = None, deload: bool = False) -> list[PlanProposal]:
        """Held exactly as it will be stored. Storing merges BY DATE, so two
        entries on one date would show as two and save as one — refused here,
        as is any entry without a real date (it used to be dropped silently).
        A week needs its reasoning: it is on the card they press under. Nothing
        checks the reasoning against the sessions — the sessions are the
        prescription; the reasoning is why."""
        week = plan.get("week") or []
        why = _text(reasoning)
        if week and why is None:
            raise MalformedProposal("a week needs its reasoning — why this week, for them, on the card")
        seen: set[str] = set()
        for session in week:
            try:
                day = str(date.fromisoformat(str(session.get("date") if isinstance(session, dict) else None)))
            except ValueError:
                raise MalformedProposal(f"every day needs a real date (YYYY-MM-DD): {session!r}")
            if day in seen:
                raise MalformedProposal(f"two entries for {day} — one entry per day; put both sessions in its detail")
            seen.add(day)
            steps = session.get("steps")
            if steps not in (None, "", []):
                # The run as the watch will run it: checked now, so a press never
                # finds a workout the watch cannot hold. Content is the coach's.
                try:
                    build_garmin_workout({"name": str(session.get("type") or "run"), "steps": steps})
                except WorkoutSpecError as problem:
                    raise MalformedProposal(f"{day} {session.get('type')}: the steps can't go on the watch — {problem}")
        if plan.get("direction") not in (None, "", {}):
            raise MalformedProposal("there is no block to agree — the week is what they press (22 Nov 2026). Where it "
                                    "is heading belongs in the reasoning, in words")
        if not seen:
            raise MalformedProposal("no dated days")
        rest = {k: v for k, v in plan.items() if k not in ("week", "direction", "reasoning", "record", "glance", "build", "eases")}
        # Each week builds on the last, or asks: Python's count against the
        # record; the coach's reason; their press the yes. Refused without one.
        check = self.build_check(user_id, week, now=now, eases=eases, deload=deload)
        # The week is set against what they have done — Python's marks, on
        # the card beside the reasoning. A week far below the record is
        # visible as one; whether that is right is the coach's to say.
        record = self.week_against_record(user_id, week, now=now)
        glance = self.record_glance(user_id, now=now)
        return [self._repo.save_proposal(PlanProposal(
            id=uuid4(), user_id=user_id,
            plan={**rest, "week": sorted(week, key=lambda s: str(s["date"])), "build": check.line,
                  **({"eases": _text(eases)} if _text(eases) else {}),
                  **({"record": record} if record else {}), **({"glance": glance} if glance else {})},
            replace_week=replace_week, status="open", created_at=now, kind="week", reasoning=why,
        ))]

    def open_proposal(self, user_id: UUID) -> PlanProposal | None:
        return self._repo.open_proposal(user_id)

    def open_proposals(self, user_id: UUID) -> list[PlanProposal]:
        return self._repo.open_proposals(user_id)

    def undelivered_proposals(self, user_id: UUID) -> list[PlanProposal]:
        return [p for p in self._repo.open_proposals(user_id) if p.delivered_at is None]

    def proposal_delivered(self, proposal_id: UUID, *, now: datetime) -> None:
        self._repo.mark_proposal_delivered(proposal_id, now)

    def approve_proposal(self, user_id: UUID, proposal_id: UUID, *, goal_id: UUID | None, now: datetime) -> tuple[PlanProposal, TrainingPlan]:
        """Their press of "Store this" under one specific proposal. Stores that
        record and nothing else. A replaced, withdrawn or already-stored
        proposal cannot apply again, nor one whose days have all gone by."""
        proposal = self._repo.get_proposal(user_id, proposal_id)
        if proposal is None:
            raise NoSuchProposal(str(proposal_id))
        if proposal.status != "open":
            raise ProposalNotOpen(proposal.status)
        if proposal.kind == "direction":
            # A block held from before 22 Nov 2026: blocks are no longer agreed. Its button retires.
            self._repo.resolve_proposal(proposal.id, "withdrawn", now)
            raise ProposalNotOpen("a block from an older Trellis — blocks are no longer agreed, the week is what you press")
        today = now.astimezone(self._tz).date()
        week = proposal.plan.get("week") or []
        if week and all(date.fromisoformat(str(s["date"])) < today for s in week):
            self._repo.resolve_proposal(proposal.id, "withdrawn", now)
            raise ProposalNotOpen("out of date — every day in it has passed")
        # What a press stores is what its card showed: the sessions and the reasoning on it.
        agreed = _of_its_kind(proposal)
        agreed.pop("reasoning", None)
        if proposal.kind == "week" and proposal.reasoning:
            agreed["reasoning"] = proposal.reasoning
        record = self._merged(user_id, plan=agreed, baseline=None, goal_id=goal_id,
                              replace_week=proposal.replace_week, agreed_on=today)
        if not self._repo.store_agreed(proposal.id, record, now):      # one transaction; one press wins
            raise ProposalNotOpen("no longer open")
        self._project_plan(user_id)
        return proposal, record

    def proposal_status(self, user_id: UUID, proposal_id: UUID) -> str | None:
        proposal = self._repo.get_proposal(user_id, proposal_id)
        return proposal.status if proposal else None

    def decline_proposal(self, user_id: UUID, proposal_id: UUID, *, now: datetime) -> bool:
        """"Change it": nothing is stored and this proposal can no longer be."""
        proposal = self._repo.get_proposal(user_id, proposal_id)
        return proposal is not None and self._repo.resolve_proposal(proposal.id, "withdrawn", now)

    def _merged(self, user_id: UUID, *, plan: dict | None, baseline: str | None, goal_id: UUID | None,
                replace_week: bool, agreed_on: date | None = None) -> TrainingPlan:
        """The record a save would write — computed, not written."""
        existing = self._repo.get(user_id)
        stored = dict(existing.plan) if existing and existing.plan else {}
        merged = dict(stored)
        if plan:
            if plan.get("arc"):
                merged["arc"] = plan["arc"]
            if plan.get("reasoning"):
                merged["reasoning"] = str(plan["reasoning"])
            incoming = plan.get("week")
            if isinstance(incoming, list) and (incoming or replace_week):
                incoming = [s for s in incoming if isinstance(s, dict) and s.get("date")]
                if replace_week:
                    merged["week"] = sorted(incoming, key=lambda x: str(x["date"]))
                else:
                    by_date = {str(x["date"]): x for x in stored.get("week", [])
                               if isinstance(x, dict) and x.get("date")}
                    for sess in incoming:
                        by_date[str(sess["date"])] = sess
                    merged["week"] = [by_date[d] for d in sorted(by_date)]
        return TrainingPlan(
            user_id=user_id,
            goal_id=goal_id if goal_id is not None else (existing.goal_id if existing else None),
            baseline=baseline if baseline is not None else (existing.baseline if existing else None),
            plan=merged,
            updated_at=datetime.now(timezone.utc),
        )

    def save_plan(
        self,
        user_id: UUID,
        *,
        plan: dict | None = None,
        baseline: str | None = None,
        goal_id: UUID | None = None,
        replace_week: bool = False,
    ) -> TrainingPlan:
        """Upsert the coach's plan — MERGING, never destroying (12 Aug: an
        arc-note save wiped six days of stored week; the tool obeyed. Never
        again — in code, not in a prompt). arc replaces arc only when sent;
        incoming week days replace SAME-DATED days, all other stored days
        survive. replace_week=True is the only way to drop days (the weekly
        full re-author)."""
        saved = self._repo.upsert(self._merged(user_id, plan=plan, baseline=baseline, goal_id=goal_id,
                                               replace_week=replace_week))
        self._project_plan(user_id)
        return saved

    def training_goals(self, user_id: UUID) -> list:
        return self._goals.list_training_goals(user_id)

    # -- the athlete record ----------------------------------------------------
    # What the coach holds about them, each entry saying how it is known.
    # 'read' is checked against the record it names; 'said' is dated by Python;
    # 'hypothesis' stays one — nothing here is ever promoted by a plan press.

    def note_athlete(self, user_id: UUID, *, basis: str, topic: str, text: str, now: datetime,
                     source: str | None = None, replaces: UUID | None = None,
                     because: str | None = None) -> AthleteEntry:
        if basis not in _BASES:
            raise ValueError(f"basis must be one of {', '.join(_BASES)}")
        entry_text = _text(text)
        if entry_text is None:
            raise ValueError("text is needed — the one thing you now hold")
        # No topic sent: the entry's own first words label it (the model left it out in evaluation).
        topic_text = _text(topic) or " ".join(entry_text.split()[:_TOPIC_WORDS])
        ref = str(source or "").strip() or None
        if basis == "read" and ref is None:
            raise BadSource("a 'read' entry names the record it was read from: activity:<id>, "
                            "health:<YYYY-MM-DD> or goal:<id>")
        if basis == "said":
            ref = None                                            # their words are their own evidence
        evidence = self._evidence_for(user_id, ref) if ref else None
        if replaces is not None:
            old = self._repo.get_entry(user_id, replaces)
            if old is None or old.status != "live":
                raise NoSuchEntry(str(replaces))
        entry = AthleteEntry(
            id=uuid4(), user_id=user_id, basis=basis, topic=topic_text, text=entry_text,
            noted_on=now.astimezone(self._tz).date(), created_at=now, source=ref, evidence=evidence,
            supersedes=replaces, because=_text(because) if replaces else None,
        )
        try:
            self._repo.save_entry(entry)
        except LookupError:
            raise NoSuchEntry(str(replaces))
        self._project_plan(user_id)
        return self._repo.get_entry(user_id, entry.id) or entry

    def retire_entry(self, user_id: UUID, entry_id: UUID, *, because: str | None, now: datetime) -> AthleteEntry:
        if not self._repo.resolve_entry(user_id, entry_id, "retired", _text(because), now):
            raise NoSuchEntry(str(entry_id))
        self._project_plan(user_id)
        return self._repo.get_entry(user_id, entry_id)

    def athlete(self, user_id: UUID, *, live_only: bool = True) -> list[AthleteEntry]:
        return self._repo.entries(user_id, live_only=live_only)

    def entry(self, user_id: UUID, entry_id: UUID) -> AthleteEntry | None:
        return self._repo.get_entry(user_id, entry_id)

    def _evidence_for(self, user_id: UUID, refs: str) -> str:
        """Python's summary of each record named (comma-separated refs). A ref
        that names nothing held is BadSource — existence is checked here;
        whether the record SUPPORTS the text is for the reader, with the
        figures beside it."""
        parts = []
        for ref in (r.strip() for r in refs.split(",") if r.strip()):
            summary = self._repo.record_summary(user_id, ref)
            if summary is None:
                raise BadSource(f"no record {ref!r} is held for them")
            parts.append(f"{ref} = {summary}")
        if not parts:
            raise BadSource("source names no record")
        return "; ".join(parts)

    # (The assessment — the coach's dated reading of capability, limiter and fit —
    # was retired 22 Nov 2026: written once on 15 Oct, never revised, and read
    # every turn as if current. The gap below says the same things from the
    # record, recomputed each turn. A stored one is left in the row, unread.)

    # -- completed runs (the coach plans the next from the last) ---------------

    def recent_runs(self, user_id: UUID, *, limit: int = 12) -> list[RunLog]:
        return self._repo.recent_runs(user_id, limit=limit)

    def recent_workouts(self, user_id: UUID, *, limit: int = 12) -> list[RunLog]:
        """Every sport, not just runs — the whole-body logbook."""
        return self._repo.recent_workouts(user_id, limit=limit)

    def logbook(
        self, user_id: UUID, *, now: datetime,
        first: date | None = None, last: date | None = None, sport: str | None = None,
    ) -> Logbook:
        """What was done from `first` to `last`, both days included, as far back
        as the record goes — every workout, and the sums over all of them. No
        last day: today. No first day: the 28 days up to the last. A sport
        named: only that sport."""
        if last is None:
            last = now.astimezone(self._tz).date()
        if first is None:
            first = last - timedelta(days=_RECENT_DAYS - 1)
        found = self._repo.workouts_between(user_id, first, last, limit=_LOGBOOK_CEILING)
        if sport:
            found = [w for w in found if _is_sport(w, sport)]
        return Logbook(first=first, last=last, workouts=tuple(found),
                       totals=by_sport(found), weeks=by_week(found, first, last))

    def background(self, user_id: UUID, *, now: datetime) -> Background | None:
        """What the coach starts from: recent days, planned beside done; the
        weeks; the months. None: nothing was ever recorded."""
        begins = self._repo.first_workout_day(user_id)
        if begins is None:
            return None
        today = now.astimezone(self._tz).date()
        monday = today - timedelta(days=today.weekday())
        far = max(begins, (today.replace(day=1) - timedelta(days=31 * (_MONTHS_OF_BACKGROUND - 1))).replace(day=1))
        every = self._repo.workouts_between(user_id, far, today, limit=_LOGBOOK_CEILING)
        first_day, days_cover = self._days_window(user_id, today)
        planned: dict[date, list[dict]] = {}
        for session in self.week_sessions(user_id):
            try:
                planned.setdefault(date.fromisoformat(str(session.get("date"))), []).append(session)
            except ValueError:
                continue
        done: dict[date, list[RunLog]] = {}
        for w in every:
            done.setdefault(w.ran_on, []).append(w)
        days = tuple(
            DayView(day=d, planned=tuple(planned.get(d, ())), done=tuple(done.get(d, ())))
            for d in (today - timedelta(days=i) for i in range((today - first_day).days + 1))
            if d in planned or d in done
        )
        first_week, cover = self._weeks_window(user_id, monday)
        weeks = by_week([w for w in every if w.ran_on >= first_week], max(first_week, begins), today)
        if self._health is not None:
            weeks = with_steps(weeks, {r.observed_on: r.steps for r in self._health.daily_health_since(
                user_id, since=first_week) if r.steps is not None})
        return Background(
            today=today, begins=begins, days=days,
            weeks=weeks,
            months=by_month(every, far, today),
            awaiting=tuple((note, len(fits)) for note, fits in self.held_words(user_id)),
            marks=self.marks(user_id, now=now),
            weeks_cover=cover,
            days_cover=days_cover,
        )

    def _weeks_window(self, user_id: UUID, monday: date) -> tuple[date, str]:
        """How far back the weeks in context reach: the last _WEEKS_OF_BACKGROUND
        whole weeks. Python decides, so a wake-up never reads a week and calls it
        the story."""
        return monday - timedelta(weeks=_WEEKS_OF_BACKGROUND), f"the last {_WEEKS_OF_BACKGROUND} whole weeks"

    def _days_window(self, user_id: UUID, today: date) -> tuple[date, str]:
        """How far back the days in context reach, planned beside done: the last
        _DAYS_OF_BACKGROUND days. A week is built from sessions, not totals."""
        return today - timedelta(days=_DAYS_OF_BACKGROUND - 1), f"the last {_DAYS_OF_BACKGROUND} days"

    # -- the build check: a week against last week's record ------------------------
    # 22 Nov 2026: with nothing of its own left to copy, the coach eased three
    # weeks in a row on its own judgement. Each week builds on the last, or it
    # asks. Python counts; the coach states the reason; their press is the yes.

    def build_check(self, user_id: UUID, week: list, *, now: datetime,
                    eases: str | None = None, deload: bool = False) -> BuildCheck:
        today = now.astimezone(self._tz).date()
        monday = today - timedelta(days=today.weekday())
        end = monday + timedelta(days=7) if today.weekday() == 6 else monday
        record = self._done_week(user_id, end - timedelta(days=7), end - timedelta(days=1), now=now)
        agreed = self._agreed_week(user_id, record.first, record.last, record.paces)
        if record.runs == 0 and agreed is None:
            return BuildCheck("first", f"Last week ({record.first.strftime('%-d %b')} – {record.last.strftime('%-d %b')}): "
                              "nothing agreed and nothing run, so nothing to build on.", False)
        done, against_label = self._rung(record, agreed)
        planned = [m for m in (planned_session(s, record.paces) for s in week if isinstance(s, dict)) if m is not None]
        about = "≈" if any(m.estimated for m in planned) or (agreed is not None and agreed.estimated) else ""
        plan_km = round(sum(m.km for m in planned), 1) if planned and all(m.km is not None for m in planned) else None
        plan_min = round(sum(m.minutes for m in planned)) if planned and all(m.minutes is not None for m in planned) else None
        longs = [m for m in planned if m.kind == "long"]
        plan_long_km = max((m.km for m in longs if m.km is not None), default=None)
        plan_long_min = max((m.minutes for m in longs if m.minutes is not None), default=None)
        # The hard session: minutes at effort when last week's laps are held; else the whole session, both sides.
        if done.hard_from_laps:
            plan_work = max((m.work_min for m in planned if m.kind == "hard" and m.work_min is not None), default=None)
        else:
            plan_work = max((m.minutes for m in planned if m.kind == "hard" and m.minutes is not None), default=None)
        hard_label = "hard work" if done.hard_from_laps else "hard session"

        parts: list[str] = []
        builds: list[str] = []
        holds = eases_on = 0
        week_built = False
        # the week
        if plan_km is not None and done.km is not None:
            change = (plan_km - done.km) / done.km * 100 if done.km else 0.0
            parts.append(f"week {done.km:g} → {about}{plan_km:g}km ({change:+.0f}%)")
            if change >= BUILD_WEEK_PCT:
                builds.append(f"week {change:+.0f}%")
                week_built = True
            elif change >= -HOLD_PCT:
                holds += 1
            else:
                eases_on += 1
        elif plan_min is not None and done.minutes is not None:
            change = (plan_min - done.minutes) / done.minutes * 100 if done.minutes else 0.0
            parts.append(f"week {done.minutes:g} → {about}{plan_min:g} min ({change:+.0f}%)")
            if change >= BUILD_WEEK_PCT:
                builds.append(f"week {change:+.0f}%")
                week_built = True
            elif change >= -HOLD_PCT:
                holds += 1
            else:
                eases_on += 1
        else:
            parts.append("week not measured (a run with no figure)")
        # the long run
        if plan_long_km is not None and done.long_km is not None:
            parts.append(f"long {done.long_km:g} → {plan_long_km:g}km")
            if plan_long_km - done.long_km >= BUILD_LONG_KM:
                builds.append(f"long run +{plan_long_km - done.long_km:g}km")
            elif plan_long_km >= done.long_km - BUILD_LONG_KM:
                holds += 1
            else:
                eases_on += 1
        elif plan_long_min is not None and done.long_min is not None:
            parts.append(f"long {done.long_min:g} → {plan_long_min:g} min")
            if plan_long_min - done.long_min >= BUILD_LONG_MIN:
                builds.append(f"long run +{plan_long_min - done.long_min:g} min")
            elif plan_long_min >= done.long_min - BUILD_LONG_MIN:
                holds += 1
            else:
                eases_on += 1
        elif done.long_km is None and done.long_min is None and (plan_long_km is not None or plan_long_min is not None):
            parts.append("long run: none last week")
            builds.append("a long run, none last week")                     # from nothing to something builds
        elif longs or done.long_km is not None:
            parts.append("long run not measured")
        # the hard session's work
        if plan_work is not None and done.hard_work_min is not None:
            parts.append(f"{hard_label} {done.hard_work_min:g} → {plan_work:g} min")
            if plan_work - done.hard_work_min >= BUILD_HARD_MIN:
                builds.append(f"{hard_label} +{round(plan_work - done.hard_work_min, 1):g} min")
            elif plan_work >= done.hard_work_min - BUILD_HARD_MIN:
                holds += 1
            else:
                eases_on += 1
        elif done.hard_work_min is None and plan_work is not None:
            parts.append(f"{hard_label}: none last week")
            builds.append("a hard session, none last week")
        else:
            parts.append(f"{hard_label} not measured")
        against = f"Against last week {against_label}: " + " · ".join(parts)

        race = next(iter(sorted((t for t in self.time_to_goals(user_id, now=now) if t.days >= 0), key=lambda t: t.days)), None)
        if race is not None and race.weeks < TAPER_WEEKS:
            return BuildCheck("taper", f"{against} — taper: {race.weeks} weeks and {race.extra_days} days to {race.title}.", False)
        # A build is the week AND one of the long run or the hard work, with nothing dropping (23 Nov 2026: the
        # first live card built by the smallest step on one side only — a floor on its own is a target).
        if week_built and len(builds) >= 2 and eases_on == 0:
            return BuildCheck("builds", f"{against} — builds on last week: {', '.join(builds)}.", False)
        at_cap = ((record.km is not None and record.km >= CAP_WEEK_KM) and self._long_reached(user_id, CAP_LONG_KM, today))   # done, not agreed
        if at_cap and eases_on == 0:
            return BuildCheck("cap", f"{against} — at the cap ({CAP_WEEK_KM:g}km weeks, a {CAP_LONG_KM:g}km long run reached): holding counts.", False)
        measured = holds + eases_on
        reason = _text(eases)
        if deload:
            built = self._built_weeks_before(user_id, end - timedelta(days=7), now=now)
            if built < DELOAD_AFTER_BUILDS:
                raise MalformedProposal(f"a deload needs {DELOAD_AFTER_BUILDS} built weeks behind it and the record shows {built}: "
                                        f"{against}. Build on last week instead, or send eases with the reason and no deload")
            if reason is None:
                raise MalformedProposal("a deload says what it is around — a trip, a plan, fatigue — in eases, to them; "
                                        "their press is the yes")
            return BuildCheck("deload", f"{against} — DELOAD after {built} built weeks, because: {reason}. Store this means you agree.", True)
        if measured == 0:
            return BuildCheck("unmeasured", f"{against} — not measured against last week: write the runs as steps the watch can hold.", False)
        state = "eases" if eases_on else "holds"
        if reason is None:
            built = f" It builds on {', '.join(builds)} only." if builds else ""
            raise MalformedProposal(
                f"this week does not build on last week — {against}.{built} Each week builds on the last: +{BUILD_WEEK_PCT:g}% on "
                f"the week AND +{BUILD_LONG_KM:g}km on the long run or +{BUILD_HARD_MIN:g} min of hard work, with nothing "
                "dropping. To hold or ease, send eases: the reason, written to them — it goes on the card and their press is "
                "the approval")
        word = "EASES OFF" if state == "eases" else "HOLDS"
        return BuildCheck(state, f"{against} — {word}, because: {reason}. Store this means you agree.", True)

    def _done_week(self, user_id: UUID, first: date, last: date, *, now: datetime) -> DoneWeek:
        planned = self._planned_types(user_id)
        runs = [w for w in self._repo.workouts_between(user_id, first, last, limit=_LOGBOOK_CEILING) if _is_sport(w, "run")]
        far = [w.distance_km for w in runs if w.distance_km]
        timed = [w.duration_min for w in runs if w.duration_min]
        kinds = {w.id: run_kind(w, planned.get(w.ran_on)) for w in runs}
        longs = [w for w in runs if kinds[w.id] == "long"]
        hards = [w for w in runs if kinds[w.id] == "hard"]
        work: list[tuple[float, bool]] = []
        for w in hards:
            from_laps = self._work_minutes_from_laps(user_id, w, now)
            if from_laps is not None:
                work.append((from_laps, True))
            elif w.duration_min:
                work.append((w.duration_min, False))
        best = max(work, key=lambda pair: pair[0], default=None)
        paces: dict[str, float] = {}
        for family in ("easy", "hard", "long"):
            of_kind = [w for w in runs if kinds[w.id] == family and w.distance_km and w.duration_min]
            if of_kind:
                paces[family] = sum(w.duration_min for w in of_kind) * 60 / sum(w.distance_km for w in of_kind)
        return DoneWeek(first=first, last=last, runs=len(runs), paces=paces, ran_on=tuple(sorted({w.ran_on for w in runs})),
                        km=round(sum(far), 1) if far else None, minutes=round(sum(timed)) if timed else None,
                        long_km=max((w.distance_km for w in longs if w.distance_km), default=None),
                        long_min=max((w.duration_min for w in longs if w.duration_min), default=None),
                        hard_work_min=round(best[0], 1) if best else None, hard_from_laps=bool(best and best[1]))

    def _agreed_week(self, user_id: UUID, first: date, last: date, paces: dict[str, float]) -> AgreedWeek | None:
        """The week they pressed for these dates, added up from its steps — the newest press per day.
        A timed step with no pace borrows the record's pace for its kind, like a proposed one."""
        sessions: dict[date, dict] = {}
        for p in self._repo.agreed_proposals(user_id, limit=_LOGBOOK_CEILING):
            if p.kind != "week":
                continue
            for s in p.plan.get("week") or []:
                if not isinstance(s, dict) or not s.get("date"):
                    continue
                try:
                    on = date.fromisoformat(str(s["date"]))
                except ValueError:
                    continue
                if first <= on <= last and on not in sessions:
                    sessions[on] = s
        runs = {on: m for on, m in ((on, planned_session(s, paces)) for on, s in sessions.items()) if m is not None}
        if not runs:
            return None
        longs = [m for m in runs.values() if m.kind == "long"]
        return AgreedWeek(
            km=round(sum(m.km for m in runs.values()), 1) if all(m.km is not None for m in runs.values()) else None,
            minutes=round(sum(m.minutes for m in runs.values())) if all(m.minutes is not None for m in runs.values()) else None,
            long_km=max((m.km for m in longs if m.km is not None), default=None),
            long_min=max((m.minutes for m in longs if m.minutes is not None), default=None),
            hard_work_min=max((m.work_min for m in runs.values() if m.kind == "hard" and m.work_min is not None), default=None),
            estimated=any(m.estimated for m in runs.values()),
            run_days=tuple((on, str(sessions[on].get("type") or "run").lower()) for on in sorted(runs)))

    @staticmethod
    def _rung(record: DoneWeek, agreed: AgreedWeek | None) -> tuple[DoneWeek, str]:
        """What this week must build on: the week they agreed, or what they ran where that was more
        (the user, 23 Nov 2026: a week lost to a full diary is not a lower rung — what they pressed is the
        ladder, what they ran is the question, asked on the card). The label names the shortfall."""
        span = f"{record.first.strftime('%-d %b')} – {record.last.strftime('%-d %b')}"
        if agreed is None:
            return record, f"({span}, done)"

        def higher(a: float | None, b: float | None) -> float | None:
            return b if a is None else a if b is None else max(a, b)

        # the hard session: minutes at effort on both sides when the agreed week names them, unless the laps show more
        if agreed.hard_work_min is not None and (not record.hard_from_laps or record.hard_work_min is None
                                                 or agreed.hard_work_min >= record.hard_work_min):
            hard, from_laps = agreed.hard_work_min, True
        else:
            hard, from_laps = record.hard_work_min, record.hard_from_laps
        rung = DoneWeek(first=record.first, last=record.last, runs=record.runs, paces=record.paces, ran_on=record.ran_on,
                        km=higher(record.km, agreed.km), minutes=higher(record.minutes, agreed.minutes),
                        long_km=higher(record.long_km, agreed.long_km), long_min=higher(record.long_min, agreed.long_min),
                        hard_work_min=hard, hard_from_laps=from_laps)
        if record.runs == 0:
            return rung, f"({span}, agreed; nothing run)"
        short: list[str] = []
        if record.km is not None and agreed.km is not None and record.km < agreed.km:
            short.append(f"ran {record.km:g} of {agreed.km:g}km")
        missed = [f"{on:%a} {kind}" for on, kind in agreed.run_days if on not in record.ran_on]
        if missed:
            short.append(", ".join(missed) + " not run")
        if short:
            return rung, f"({span}, agreed; " + " — ".join(short) + ")"
        return rung, f"({span}, agreed and run)"

    def _work_minutes_from_laps(self, user_id: UUID, w: RunLog, now: datetime) -> float | None:
        """Minutes at effort in a hard session, from the laps the watch holds — the
        'work' phases the workout set. None when no detail is held."""
        if self._health is None or not w.garmin_activity_id:
            return None
        try:
            stored = self._detail_of(user_id, w.garmin_activity_id, now)
            if not stored:
                return None
            from trellis.infra_garmin import GarminActivityDetail
            _, phases = type_totals(GarminActivityDetail(activity_id=w.garmin_activity_id, raw=stored))
        except Exception:
            _log.warning("build check: laps could not be read", exc_info=True)
            return None
        secs = sum(row["secs"] for row in phases if row.get("label") == "work")
        return round(secs / 60, 1) if secs else None

    def _long_reached(self, user_id: UUID, km: float, today: date) -> bool:
        begins = self._repo.first_workout_day(user_id)
        if begins is None:
            return False
        return any(w.distance_km and w.distance_km >= km for w in self._repo.workouts_between(user_id, begins, today, limit=_LOGBOOK_CEILING)
                   if _is_sport(w, "run"))

    def _built_weeks_before(self, user_id: UUID, monday: date, *, now: datetime) -> int:
        """How many weeks in a row, ending with the week that starts on `monday`,
        built on the one before — by the same floors, from the record."""
        built = 0
        later = self._done_week(user_id, monday, monday + timedelta(days=6), now=now)
        for _ in range(DELOAD_AFTER_BUILDS):
            monday -= timedelta(days=7)
            earlier = self._done_week(user_id, monday, monday + timedelta(days=6), now=now)
            if earlier.runs == 0 or later.runs == 0:
                break
            week_grew = bool(later.km is not None and earlier.km and (later.km - earlier.km) / earlier.km * 100 >= BUILD_WEEK_PCT)
            long_grew = later.long_km is not None and (earlier.long_km is None or later.long_km - earlier.long_km >= BUILD_LONG_KM)
            hard_grew = later.hard_work_min is not None and (earlier.hard_work_min is None
                                                             or later.hard_work_min - earlier.hard_work_min >= BUILD_HARD_MIN)
            grew = week_grew and (long_grew or hard_grew)
            if not grew:
                break
            built += 1
            later = earlier
        return built

    def week_against_record(self, user_id: UUID, week: list, *, now: datetime) -> str | None:
        """One line of Python's facts under a proposed week: how many runs it
        holds, beside the longest run, the biggest week and the last four
        weeks on record. None when there is no record."""
        marks = self.marks(user_id, now=now)
        if marks is None or marks.longest is None:
            return None
        runs = sum(1 for s in week if isinstance(s, dict) and str(s.get("type", "")).lower() in _RUN_TYPES)
        return "; ".join([f"this week {runs} run{'s' if runs != 1 else ''}", *self._marks_parts(marks)])

    def record_glance(self, user_id: UUID, *, now: datetime) -> str | None:
        """The record at a glance, for the CARD: one short line a person reads
        in a second. The full line (week_against_record / block_against_record)
        is the coach's, in its result. None when there is no record."""
        marks = self.marks(user_id, now=now)
        if marks is None or marks.longest is None:
            return None
        parts = [f"longest {marks.longest.distance_km:.1f}km"]
        if marks.best_week is not None:
            t = next(t for t in marks.best_week.sports if t.distance_km is not None)
            parts.append(f"best week {t.distance_km:.1f}km in {t.sessions} runs")
        month = self._biggest_month(user_id, now=now)
        if month is not None:
            parts.append(f"best month {month[1]:.0f}km")
        if marks.recent_weeks:
            counts = [next((t.sessions for t in wk.sports if "run" in t.sport.lower()), 0) for wk in marks.recent_weeks]
            parts.append("last 4 weeks " + ", ".join(str(c) for c in reversed(counts)) + " runs")   # oldest first, as time reads
        return " · ".join(parts)

    @staticmethod
    def _marks_parts(marks: Marks) -> list[str]:
        parts = [f"longest run on record {marks.longest.distance_km:g}km ({marks.longest.ran_on.strftime('%-d %b %Y')})"]
        if marks.best_week is not None:
            t = next(t for t in marks.best_week.sports if t.distance_km is not None)
            parts.append(f"biggest week {t.sessions} runs {t.distance_km:g}km (w/c {marks.best_week.monday.strftime('%-d %b %Y')})")
        if marks.recent_weeks:
            counts = [next((t.sessions for t in wk.sports if "run" in t.sport.lower()), 0) for wk in marks.recent_weeks]
            parts.append("last four weeks " + ", ".join(str(c) for c in reversed(counts)) + " runs")   # oldest first, as time reads
        if marks.longest_recent is not None:
            parts.append(f"longest lately {marks.longest_recent.distance_km:g}km")
        return parts

    # -- the gap: where they are, and what the record holds of where they have been --
    # Computed every planning turn from the watch and the goals, never stored
    # (22 Nov 2026). The coach had always been told WHEN the race was; it had
    # never been shown its last build at the same point — so it copied the week
    # before. Where they need to be, and this week's step, are the coach's to say.

    def gap(self, user_id: UUID, *, now: datetime) -> Gap | None:
        today = now.astimezone(self._tz).date()
        monday = today - timedelta(days=today.weekday())
        # "Now" is the last whole weeks. On a Sunday the week just run is one of them:
        # the planning turn happens on Sunday night, and that week is its evidence.
        end = monday + timedelta(days=7) if today.weekday() == 6 else monday
        ahead = [t for t in self.time_to_goals(user_id, now=now) if t.days >= 0]
        race = min(ahead, key=lambda t: t.days) if ahead else None
        planned = self._planned_types(user_id)
        begins = self._repo.first_workout_day(user_id)
        now_point = None
        if begins is not None:
            now_point = self._block_point(user_id, end - timedelta(weeks=_GAP_WEEKS), end - timedelta(days=1), planned)
        made = Gap(today=today, race_title=race.title if race else None, race_on=race.on if race else None,
                   weeks_to_race=race.weeks if race else None, now=now_point)
        reference = self._last_race(user_id, before=today)
        if reference is None or begins is None:
            return made
        ref_monday = reference.target_date - timedelta(days=reference.target_date.weekday())
        at_point = None
        if race is not None:
            then = ref_monday - timedelta(weeks=race.weeks) + (end - monday)   # the same weeks out from that race, same cut
            if then - timedelta(weeks=_GAP_WEEKS) >= begins - timedelta(days=6):
                at_point = self._block_point(user_id, then - timedelta(weeks=_GAP_WEEKS), then - timedelta(days=1), planned)
        peak = peak_out = None
        first = ref_monday - timedelta(weeks=_REFERENCE_WEEKS)
        runs = [w for w in self._repo.workouts_between(user_id, first, ref_monday - timedelta(days=1), limit=_LOGBOOK_CEILING)
                if _is_sport(w, "run")]
        weeks = [wk for wk in by_week(runs, first, ref_monday - timedelta(days=1)) if wk.whole]
        with_km = [(wk, t) for wk in weeks for t in wk.sports if _sport_is(t.sport, "run") and t.distance_km]
        if with_km:
            top = max(with_km, key=lambda pair: pair[1].distance_km)[0]
            peak = self._block_point(user_id, top.monday, top.monday + timedelta(days=6), planned)
            peak_out = (ref_monday - top.monday).days // 7
        return Gap(**{**made.__dict__, "reference_title": reference.title, "reference_on": reference.target_date,
                      "reference_notes": (reference.notes or "").strip() or None, "reference_at_point": at_point,
                      "reference_peak": peak, "reference_peak_weeks_out": peak_out})

    def _last_race(self, user_id: UUID, *, before: date):
        """The most recent race already run, from the goals — or None. A reader
        without `list_past_races` holds no reference."""
        past = getattr(self._goals, "list_past_races", None)
        if past is None:
            return None
        try:
            races = past(user_id, before=before)
        except Exception:
            _log.warning("past races could not be read", exc_info=True)
            return None
        return max(races, key=lambda g: g.target_date, default=None)

    def _planned_types(self, user_id: UUID) -> dict[date, str]:
        """What kind of session was planned on each date, from every agreed week
        and the stored one — the first word on a run's kind."""
        kinds: dict[date, str] = {}
        sessions = [s for p in self._repo.agreed_proposals(user_id, limit=_LOGBOOK_CEILING) if p.kind == "week"
                    for s in p.plan.get("week") or []]
        sessions.extend(self.week_sessions(user_id))
        for s in sessions:
            if not isinstance(s, dict) or not s.get("date") or not s.get("type"):
                continue
            try:
                kinds[date.fromisoformat(str(s["date"]))] = str(s["type"]).lower()
            except ValueError:
                continue
        return kinds

    def _block_point(self, user_id: UUID, first: date, last: date, planned: dict[date, str]) -> BlockPoint:
        """A stretch of whole weeks read per kind of run. Every figure from the record."""
        runs = [w for w in self._repo.workouts_between(user_id, first, last, limit=_LOGBOOK_CEILING) if _is_sport(w, "run")]
        weeks = [wk for wk in by_week(runs, first, last) if wk.whole]
        totals = [next((t.distance_km for t in wk.sports if _sport_is(t.sport, "run") and t.distance_km is not None), None)
                  for wk in weeks]
        known = [t for t in totals if t is not None]
        kinds: dict[str, list[RunLog]] = {"easy": [], "hard": [], "long": []}
        unlabelled = 0
        for w in runs:
            kind = run_kind(w, planned.get(w.ran_on))
            if kind is None:
                unlabelled += 1          # never placed by size: an easy run and intervals can be the same length
            else:
                kinds[kind].append(w)
        return BlockPoint(first=first, last=last, weeks=len(weeks),
                          week_km_lo=round(min(known), 1) if known else None,
                          week_km_hi=round(max(known), 1) if known else None,
                          easy=_run_range(kinds["easy"]), hard=_run_range(kinds["hard"]), long=_run_range(kinds["long"]),
                          unlabelled=unlabelled)

    def _biggest_month(self, user_id: UUID, *, now: datetime) -> tuple[str, float] | None:
        """The calendar month with the most running distance on record: ('Nov 2025', 125.8)."""
        begins = self._repo.first_workout_day(user_id)
        if begins is None:
            return None
        today = now.astimezone(self._tz).date()
        totals: dict[tuple[int, int], float] = {}
        for w in self._repo.workouts_between(user_id, begins, today, limit=_LOGBOOK_CEILING):
            if _is_sport(w, "run") and w.distance_km is not None:
                key = (w.ran_on.year, w.ran_on.month)
                totals[key] = totals.get(key, 0.0) + w.distance_km
        if not totals:
            return None
        (year, month), km = max(totals.items(), key=lambda kv: kv[1])
        return date(year, month, 1).strftime("%b %Y"), round(km, 1)

    def marks(self, user_id: UUID, *, now: datetime) -> Marks | None:
        """Capability marks from the whole record: the longest run, the longest
        in the last four weeks, the biggest running week, the last four whole
        weeks. Python's, so a prescription can be set against what they have
        done rather than against the latest fortnight."""
        begins = self._repo.first_workout_day(user_id)
        if begins is None:
            return None
        today = now.astimezone(self._tz).date()
        monday = today - timedelta(days=today.weekday())
        every = [w for w in self._repo.workouts_between(user_id, begins, today, limit=_LOGBOOK_CEILING) if _is_sport(w, "run")]
        with_distance = [w for w in every if w.distance_km is not None]
        four_weeks_ago = monday - timedelta(weeks=4)
        recent = [w for w in with_distance if w.ran_on >= four_weeks_ago]
        weeks = [wk for wk in by_week(every, begins, today) if wk.whole or wk.monday < monday]
        running = [(wk, next((t for t in wk.sports if _sport_is(t.sport, "run")), None)) for wk in weeks]
        running = [(wk, t) for wk, t in running if t is not None and t.distance_km is not None]
        best = max(running, key=lambda pair: pair[1].distance_km, default=(None, None))[0]
        return Marks(
            longest=max(with_distance, key=lambda w: w.distance_km, default=None),
            longest_recent=max(recent, key=lambda w: w.distance_km, default=None),
            best_week=best,
            recent_weeks=tuple(wk for wk in weeks if four_weeks_ago <= wk.monday < monday),
        )

    def _workout_on(self, user_id: UUID, on_date: date, sport: str | None) -> RunLog | None:
        """The ONE activity recorded that day — the single way a workout is
        found by date, for reading it and for writing on it. Never guessed.
        One activity that day (of that sport, if a sport is named) is the one;
        several raise AmbiguousWorkout; a named sport that isn't on record that
        day raises NoSuchWorkout. None if nothing at all is recorded that day."""
        day = self._repo.workouts_between(user_id, on_date, on_date, limit=_MOST_IN_A_DAY)
        if not day:
            return None
        matches = [w for w in day if _is_sport(w, sport)] if sport else day
        if not matches:
            raise NoSuchWorkout(sport or "", day)
        if len(matches) > 1:
            raise AmbiguousWorkout(matches)
        return matches[0]

    def annotate_workout(
        self, user_id: UUID, on_date: date, annotation: str,
        *, sport: str | None = None, remove: str | None = None,
    ) -> RunLog | None:
        """Attach the user's account of a workout — any sport — to its activity
        row (user_note, the column sync can't touch). APPENDS to their earlier
        words, never replaces. Returns the updated view, or None if nothing at
        all is recorded that day.

        The activity is never guessed (`_workout_on`). NoSuchWorkout here is
        typically a session that hasn't synced yet, which must not land on
        whatever else the day holds. `remove` takes a fragment of their words
        back off (a note that was filed on the wrong activity)."""
        workout = self._workout_on(user_id, on_date, sport)
        if workout is None:
            return None
        self._settle_repeated(user_id, workout, annotation)
        if remove and remove.strip():
            kept = [part for part in (workout.user_note or "").split(" — ")
                    if part.strip().lower() != remove.strip().lower()]
            words = " — ".join(kept)
            if words != (workout.user_note or ""):
                if not self._repo.set_user_note(user_id, workout.garmin_activity_id, words):
                    return None
                self._project_plan(user_id)
                from dataclasses import replace as _swap
                workout = _swap(workout, user_note=words or None,
                                note=f"{workout.name or workout.note.split(' — ')[0]}" + (f" — {words}" if words else ""))
        return self._add_words(user_id, workout, annotation)

    def _settle_repeated(self, user_id: UUID, workout: RunLog, said: str) -> None:
        """Words put on an activity that are the words waiting for it: the
        waiting note is resolved, so nobody is asked about it again."""
        clean = " ".join(said.lower().split())
        if not clean:
            return
        try:
            for note, fits in self.held_words(user_id):
                waiting = " ".join(note.words.lower().split())
                if (note.on_date == workout.ran_on and (waiting in clean or clean in waiting)
                        and any(w.garmin_activity_id == workout.garmin_activity_id for w in fits)):
                    self._repo.attach_note(note, workout.garmin_activity_id, datetime.now(timezone.utc))
        except Exception:
            _log.warning("annotate: settling held words failed", exc_info=True)

    def _add_words(self, user_id: UUID, workout: RunLog, said: str) -> RunLog | None:
        """Append to their words on one activity. None: the write did not land.
        The store does the appending, to the note as it is NOW — `workout` may
        be a copy read before something else landed. Words already there are
        not added twice (against THEIR words only, never the activity's name)."""
        clean = said.strip()
        if not clean:
            return workout
        words = self._repo.append_words(user_id, workout.garmin_activity_id, clean)
        if words is None:
            return None
        self._project_plan(user_id)
        was = f" — {workout.user_note}" if workout.user_note else ""
        named = workout.note[:-len(was)] if was and workout.note.endswith(was) else workout.note
        from dataclasses import replace as _replace
        return _replace(workout, user_note=words, note=f"{named} — {words}")

    # -- their words, said before the watch delivered the workout ---------------

    def hold_words(self, user_id: UUID, on_date: date, said: str, *,
                   sport: str | None, now: datetime) -> PendingNote:
        """Kept at once, awaiting its activity."""
        return self._repo.hold_note(PendingNote(
            id=uuid4(), user_id=user_id, on_date=on_date, words=said.strip(), said_at=now, sport=sport))

    def held_words(self, user_id: UUID) -> list[tuple[PendingNote, list[RunLog]]]:
        """Each note still waiting, with the activities that fit it now."""
        return [(note, self._fitting(user_id, note)) for note in self._repo.held_notes(user_id)]

    def _fitting(self, user_id: UUID, note: PendingNote) -> list[RunLog]:
        """That day, that sport if named, started before the words were said."""
        day = self._repo.workouts_between(user_id, note.on_date, note.on_date, limit=_MOST_IN_A_DAY)
        return [w for w in day
                if (not note.sport or _is_sport(w, note.sport))
                and (w.started_at is None or w.started_at <= note.said_at)]

    def attach_held_words(self, user_id: UUID, *, now: datetime) -> list[tuple[PendingNote, RunLog]]:
        """A note goes onto its activity when exactly ONE fits. Several: it
        waits, and they are asked. Returns what was attached."""
        attached = []
        for note, fits in self.held_words(user_id):
            if len(fits) == 1 and self._repo.attach_note(note, fits[0].garmin_activity_id, now):
                attached.append((note, fits[0]))
        if attached:
            self._project_plan(user_id)
        return attached

    def place_held_words(self, user_id: UUID, on_date: date, *, sport: str | None,
                         now: datetime) -> tuple[RunLog, list[PendingNote]] | None:
        """They said which activity: the words waiting for that day go onto it.
        None: nothing is recorded that day. Raises as `_workout_on` does."""
        workout = self._workout_on(user_id, on_date, sport)
        if workout is None:
            return None
        placed = [note for note, fits in self.held_words(user_id)
                  if note.on_date == on_date
                  and any(w.garmin_activity_id == workout.garmin_activity_id for w in fits)
                  and self._repo.attach_note(note, workout.garmin_activity_id, now)]
        if placed:
            self._project_plan(user_id)
        return workout, placed

    # -- push a structured workout to the watch (the executive-function win) ----

    @property
    def watch_wired(self) -> bool:
        return self._garmin_push is not None

    def push_week_to_watch(self, user_id: UUID, week: list, *, today: date) -> WeekPush | None:
        """Their press on a week sends its RUNS to the watch (docs/COACHING.md:
        click go). Runs only — strength is their trainer's, rest is rest — and
        only days from today on. One day failing does not stop the next; the
        caller says which went. None when no watch is wired."""
        if self._garmin_push is None:
            return None
        pushed, failed, went_open = [], [], []
        for session in week:
            if not isinstance(session, dict) or str(session.get("type", "")).lower() not in _RUN_TYPES:
                continue
            try:
                day = date.fromisoformat(str(session.get("date")))
            except ValueError:
                continue
            if day < today:
                continue
            kind = str(session.get("type") or "run").strip().lower()
            if session.get("steps"):
                spec = {"name": f"{kind.capitalize()} run", "steps": session["steps"]}      # the coach's steps, as written
            else:
                spec = run_spec(kind, str(session.get("detail") or ""))
                if not any(k in spec["steps"][0] for k in ("duration", "distance")):
                    went_open.append((day, kind))
            try:
                self.push_workout_to_watch(user_id, spec, day)
                pushed.append((day, spec["name"]))
            except Exception as problem:
                _log.warning("push on press: %s not pushed", day, exc_info=True)
                failed.append((day, str(problem)))
        return WeekPush(tuple(pushed), tuple(failed), tuple(went_open))

    def push_workout_to_watch(self, user_id: UUID, spec: dict, on_date: date) -> "WatchPush":
        """Build a Garmin workout from the coach's spec and schedule it on on_date.
        Raises WorkoutSpecError on a bad spec, RuntimeError if Garmin isn't
        wired/connected, and whatever Garmin raised if the upload or scheduling
        failed — in which case the watch is as it was.

        A pushed workout is a DATED SESSION: what identifies it is the record of
        what Trellis pushed for that date, never its name. The new workout goes
        up and is scheduled FIRST; only then is this date's previous one
        removed. So a correction replaces that day and no other, a failed
        upload changes nothing, and a workout made by hand is never touched."""
        if self._garmin_push is None:
            raise RuntimeError("Garmin isn't set up. Run `trellis-garmin-setup` to connect it.")
        workout = build_garmin_workout(spec)               # raises WorkoutSpecError
        name = str(workout.get("workoutName") or "workout")
        # What Trellis believes it put on this day, checked against the library
        # first: a workout they deleted by hand is forgotten, never "replaced".
        mine = self._repo.watch_pushes_on(user_id, on_date)
        try:
            in_library = {str(w.get("workoutId")) for w in self._garmin_push.list_workouts(user_id, limit=200)}
            for _, gone in [(n, i) for n, i in mine if str(i) not in in_library]:
                self._repo.forget_watch_push(user_id, gone)
            mine = [(n, i) for n, i in mine if str(i) in in_library]
        except Exception:
            _log.warning("push: the watch library could not be read; trusting the record", exc_info=True)
        previous = self._repo.get_watch_push(user_id, on_date, name)

        workout_id = self._garmin_push.push_workout(user_id, workout)
        try:
            self._garmin_push.schedule_workout(user_id, workout_id, on_date)
        except Exception:
            # Uploaded but not scheduled: take the newcomer back, so the watch
            # is as it was. If even that fails, the caller still hears the error.
            try:
                self._garmin_push.delete_workout(user_id, workout_id)
            except Exception:
                _log.warning("push: could not remove the unscheduled upload %s", workout_id, exc_info=True)
            raise
        self._repo.record_watch_push(user_id, on_date, name, workout_id)

        # One Trellis workout per day (18 Oct 2026: a plain run and its structured
        # version sat on the same day). Every OTHER workout Trellis pushed for this
        # date goes, whatever its name, after the new one is safely scheduled. A
        # workout made by hand is not in the record and is never touched.
        old_copy_left = False
        others = [(n, i) for n, i in mine if str(i) != str(workout_id)]
        for _, old in others:
            try:
                self._garmin_push.delete_workout(user_id, old)
                self._repo.forget_watch_push(user_id, old)
            except Exception:
                old_copy_left = True
                _log.warning("push: the earlier workout %s could not be removed", old, exc_info=True)
        return WatchPush(name=name, replaced=bool(others or previous), old_copy_left=old_copy_left)

    def sync_garmin(self, user_id: UUID, *, now: datetime, days: int = 3) -> dict:
        """Refresh this user's Garmin data: daily health + activities + details
        into the one store (the logbook reads activities directly — there is no
        separate import step since migration 017). One shared path for the
        on-demand tool and the daily background job. Raises RuntimeError only
        if the user isn't connected."""
        if self._garmin_sync is None:
            raise RuntimeError("Garmin isn't set up. Run `trellis-garmin-setup` to connect it.")
        summary = self._garmin_sync.sync_recent(user_id, days=days)
        end = getattr(summary, "end_date", None)
        # What arrived may be what their words were waiting for.
        try:
            attached = self.attach_held_words(user_id, now=now)
        except Exception:
            _log.warning("sync_garmin: attaching held words failed", exc_info=True)
            attached = []
        # New activities tick off planned sessions in any projected view.
        self._project_plan(user_id)
        return {
            "words_attached": [(note.on_date, workout.name or workout.activity_type) for note, workout in attached],
            "activities": getattr(summary, "activity_records", None),
            "health_records": getattr(summary, "daily_health_records", None),
            "health_through": end.isoformat() if end is not None else None,
            # ISO date -> groups a failed Garmin request left un-refreshed.
            "unavailable": dict(getattr(summary, "unavailable", None) or {}),
        }

    def _detail_of(self, user_id: UUID, activity_id: str | None, now: datetime) -> dict | None:
        """An activity's detail AS STORED — asking Garmin first only when it is
        due (infra_tracking.detail_is_due). Whatever the fetch does, what comes
        back is read from the store: one truth path, the same one a later read
        takes. A fetch that fails outright is stored as an attempt, so the next
        read waits instead of asking again. None: nothing is stored."""
        from trellis.infra_tracking import WHOLE_FETCH_FAILED, detail_is_due
        if self._health is None or not activity_id:
            return None
        stored = self._health.get_activity_detail(user_id, activity_id)
        if self._garmin_read is None or not detail_is_due(stored, now):
            return stored
        try:
            raw = dict(getattr(self._garmin_read.activity_detail(user_id, activity_id), "raw", None) or {})
        except Exception:
            _log.warning("review_run: detail fetch failed for %s", activity_id, exc_info=True)
            raw = {}
        try:
            self._health.upsert_activity_detail(
                user_id=user_id, activity_id=activity_id,
                raw_data=raw or dict(WHOLE_FETCH_FAILED), sync_run_id=None,
            )
        except Exception:
            _log.warning("review_run: detail store failed", exc_info=True)
            return stored
        return self._health.get_activity_detail(user_id, activity_id)

    def review_run(
        self, user_id: UUID, *, now: datetime | None = None,
        on_date: date | None = None, sport: str | None = None,
    ) -> dict | None:
        """Full detail for one activity of ANY type (runs, strength, whatever
        the watch recorded): the overall summary + for runs a per-split
        breakdown (pace + HR per lap/rep). With a date, the activity recorded
        that day (`_workout_on` — never guessed, raises as it does). Without
        one, the most recent — of that sport, if one is named. The activity
        and its detail come from the DB; Garmin is asked only for a detail
        that is missing or incomplete (`_detail_of`). `laps` says which of the
        three states the detail is in. None if nothing is recorded."""
        from trellis.infra_tracking import DETAIL_RETRY_AFTER
        now = now or datetime.now(timezone.utc)
        if on_date is not None:
            act = self._workout_on(user_id, on_date, sport)
        else:
            latest = self._repo.recent_workouts(user_id, limit=_LATEST_SEARCHED if sport else 1)
            act = next((w for w in latest if not sport or _is_sport(w, sport)), None)
        if act is None:
            return None
        overall: dict[str, Any] = {
            "name": act.name or "workout",
            "date": act.ran_on.isoformat() if act.ran_on else None,
            "sport": act.activity_type,
            "distance_km": act.distance_km,
            "duration_min": act.duration_min,
            "pace_secs": whole_session_pace(act.activity_type, act.distance_km, act.duration_min),
            "avg_hr": act.avg_hr,
            "max_hr": act.max_hr,
            "climb_m": act.climb_m,
            "their_words": act.user_note,
            "activity_id": act.garmin_activity_id,
        }
        splits: list[dict] = []
        moving: list[dict] = []
        phases: list[dict] = []
        stored = self._detail_of(user_id, act.garmin_activity_id, now)
        if stored is not None:
            try:
                from trellis.infra_garmin import GarminActivityDetail
                detail = GarminActivityDetail(activity_id=act.garmin_activity_id, raw=stored)
                splits = _extract_splits(detail)
                moving, phases = type_totals(detail)
            except Exception:
                _log.warning("review_run: detail parse failed", exc_info=True)
        for e in splits:
            e.pop("_secs", None)
            e.pop("_dist_m", None)
        missing = list((stored or {}).get("unavailable") or [])
        tried = (stored or {}).get("tried_at")
        laps = {
            "state": "never" if stored is None else ("incomplete" if missing else "whole"),
            "missing": missing,
            "tried_at": tried if missing else None,
            "asked_again_after": tried + DETAIL_RETRY_AFTER if missing and tried else None,
        }
        return {"overall": overall, "moving": moving, "phases": phases, "splits": splits, "laps": laps}

    def watch_workouts(self, user_id: UUID, *, limit: int = 15) -> list[dict]:
        """What's actually in their Garmin workout library (newest first) — so
        claims about the watch are checkable, never guessed."""
        if self._garmin_push is None:
            raise RuntimeError("Garmin isn't set up. Run `trellis-garmin-setup` to connect it.")
        return [
            {"id": str(w.get("workoutId") or ""), "name": str(w.get("workoutName") or "")}
            for w in self._garmin_push.list_workouts(user_id, limit=limit)
        ]

    # -- calendar (Python owns real dates — the coach never does date math) ----

    def current_week(self, now: datetime) -> list[dict]:
        """This week's real dates, Monday-anchored: [{date, weekday, is_today}, ...].
        Handed to the coach so runs land on real days and day/date can't drift."""
        today = now.astimezone(self._tz).date()
        monday = today - timedelta(days=today.weekday())
        out = []
        for i in range(7):
            d = monday + timedelta(days=i)
            out.append({"date": d.isoformat(), "weekday": d.strftime("%A"), "is_today": d == today})
        return out

    def week_sessions(self, user_id: UUID) -> list[dict]:
        """The coach-authored sessions for the stored week (as-is)."""
        plan = self._repo.get(user_id)
        if plan is None:
            return []
        week = plan.plan.get("week")
        return [s for s in week if isinstance(s, dict)] if isinstance(week, list) else []

    def todays_session(self, user_id: UUID, now: datetime) -> dict | None:
        today = now.astimezone(self._tz).date().isoformat()
        for s in self.week_sessions(user_id):
            if s.get("date") == today:
                return s
        return None


# ---------------------------------------------------------------------------
# Parse helpers
# ---------------------------------------------------------------------------

def _parse_float(value: str) -> float | None:
    if not value:
        return None
    cleaned = re.sub(r"[^\d.]", "", value.replace(",", ""))
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None



_MAX_SPLITS = 60


def _extract_splits(detail: Any) -> list[dict]:
    """Pull a per-split/lap breakdown from a GarminActivityDetail, defensively —
    Garmin's split payloads vary in shape and key casing. Returns compact dicts:
    {i, type, distance_km, time, pace, avg_hr, max_hr, count?}. Empty list if
    nothing usable. count > 1 marks an AGGREGATE row (splitSummaries totals one
    row per segment TYPE) — the formatter must present those as per-type totals,
    never as a lap-by-lap timeline (audit item 26: run-walk workouts have an
    empty lap array, and the aggregates dressed up as laps read as nonsense)."""
    rows = _split_rows(detail)
    # A STRUCTURED workout (INTERVAL_* segments present) is described by those
    # segments ALONE: warmup, work, recovery, cooldown. Garmin's run-walk
    # auto-detection interleaves dozens of RWD_* micro-segments around them,
    # and feeding that noise to the model made it miscount their intervals
    # (30 Aug: "7 rounds" for a 5-interval session). Counting is Python's job.
    structured = [
        r for r in rows
        if isinstance(r, dict)
        and str(r.get("type") or r.get("splitType") or "").upper().startswith("INTERVAL")
    ]
    if structured:
        rows = structured
        # A single-step workout (one INTERVAL_ACTIVE spanning the whole run —
        # every easy/long run pushed to the watch) is one row: right for
        # intervals, blind for a steady run. The per-km laps carry the story
        # there (14 Sep: 141/160/155/158 on a zone-2 run, invisible as "work
        # 30:00 HR 153"). Use the laps whenever the structure holds ≤1 effort.
        efforts = [r for r in structured if _split_label(r.get("type") or r.get("splitType")) == "work"]
        laps = _lap_rows(detail)
        if len(efforts) <= 1 and len(laps) > len(structured):
            rows = laps
    out: list[dict] = []
    for i, row in enumerate(rows[:_MAX_SPLITS], start=1):
        if not isinstance(row, dict):
            continue
        dist_m = _num(row, "distance", "totalDistance")
        secs = _num(row, "duration", "elapsedDuration", "movingDuration", "elapsedTime")
        avg_hr = _num(row, "averageHR", "averageHr", "avgHr")
        max_hr = _num(row, "maxHR", "maxHr", "maximumHr")
        speed = _num(row, "averageSpeed", "avgSpeed")  # m/s
        entry: dict[str, Any] = {"i": i}
        raw_type = row.get("type") or row.get("splitType")
        if raw_type:
            entry["type"] = _split_label(raw_type)
        elif row.get("intensityType"):
            # Plain lap payloads (lapDTOs) carry their label here — WARMUP /
            # ACTIVE / COOLDOWN / REST. Unread until 15 Sep: every lap reached
            # the coach untyped, so a warm-up walk and a run looked the same.
            entry["type"] = _intensity_label(row["intensityType"])
        count = _num(row, "noOfSplits")
        if count and count > 1:
            entry["count"] = int(count)
        if dist_m:
            entry["distance_km"] = round(dist_m / 1000, 3)
        if secs:
            entry["time"] = _mmss(secs)
        pace_secs = None
        if dist_m and secs and dist_m > 0:
            pace_secs = secs / (dist_m / 1000)
        elif speed and speed > 0:
            pace_secs = 1000 / speed
        if pace_secs:
            entry["pace"] = _mmss(pace_secs) + "/km"
        if avg_hr:
            entry["avg_hr"] = int(avg_hr)
        if max_hr:
            entry["max_hr"] = int(max_hr)
        # What the watch also recorded per lap and nobody printed (21 Oct 2026):
        # the climb and descent, the pace the lap would have been on the flat,
        # the cadence. Facts, each named; absent when the watch gave none.
        climb, descent = _num(row, "elevationGain"), _num(row, "elevationLoss")
        if climb is not None and descent is not None and (climb >= 1 or descent >= 1):
            entry["climb_m"], entry["descent_m"] = int(round(climb)), int(round(descent))
        gap_speed = _num(row, "avgGradeAdjustedSpeed")
        if gap_speed and gap_speed > 0 and pace_secs and abs(1000 / gap_speed - pace_secs) >= 5:   # a flat lap says nothing new
            entry["gap"] = _mmss(1000 / gap_speed) + "/km"
        cadence = _num(row, "averageRunCadence", "avgRunCadence", "averageCadence")
        if cadence:
            entry["cadence"] = int(round(cadence))
        if secs:
            entry["_secs"] = secs
        if dist_m:
            entry["_dist_m"] = dist_m
        span = _time_span(row, secs)
        if span:
            entry["_span"] = span
        # A type label alone isn't a split — keep only rows carrying a metric.
        if any(k in entry for k in ("distance_km", "time", "pace", "avg_hr", "max_hr")):
            out.append(entry)
    # Typed payloads can wrap the real segments in a whole-session container row
    # (one INTERVAL_ACTIVE spanning everything) — it duplicates the overall line
    # and wrecks the timeline. A container is known by STRUCTURE: its time range
    # encloses other rows. Duration can't tell it from a long real effort, so
    # without timestamps nothing is dropped.
    if len(out) > 3:
        out = [e for e in out if not _is_container(e, out)]
    for e in out:
        e.pop("_span", None)
    for n, e in enumerate(out, start=1):
        e["i"] = n
    return out


def _time_span(row: dict, secs: float | None) -> tuple[float, float] | None:
    """(start, end) in epoch seconds from Garmin's GMT stamps, else None."""
    def _at(key: str) -> float | None:
        raw = row.get(key)
        if not raw:
            return None
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "")).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None
    start, end = _at("startTimeGMT"), _at("endTimeGMT")
    if start is not None and end is None and secs:
        end = start + secs
    return (start, end) if start is not None and end is not None and end > start else None


def _is_container(entry: dict, rows: list[dict]) -> bool:
    """Positive evidence only: this row's time range encloses at least two
    others. No timestamps, no verdict — an ambiguous row is kept. Duration is
    never evidence: 5 + 15 + 5 + 5 minutes is four real segments, and the 15 is
    the run."""
    span = entry.get("_span")
    if not span:
        return False
    inside = [e for e in rows if e is not entry and e.get("_span")
              and e["_span"][0] >= span[0] - 1 and e["_span"][1] <= span[1] + 1]
    return len(inside) >= 2


def whole_session_pace(sport: str | None, distance_km: float | None, minutes: float | None) -> float | None:
    """Seconds per km over the whole session: its RECORDED time over its
    distance. Recorded time is the watch's timer — a walk is in it, time the
    watch was paused is not (Garmin's elapsed time, which holds the pauses, is
    not what is stored). Only for the sports spoken of that way."""
    if not distance_km or not minutes or not any(p in (sport or "").lower() for p in _PACED):
        return None
    return minutes * 60 / distance_km


def type_totals(detail: Any) -> tuple[list[dict], list[dict]]:
    """Garmin's own sums per segment type, as the two different things they
    describe — never blended, and neither called "the run":

      MOVING — what the watch detected the body doing: running, walking,
               standing (RWD_*).
      PHASES — what the workout set: warm-up, work, recovery, cool-down
               (INTERVAL_*). A phase says nothing of how it was covered: a
               recovery may be jogged, walked or stood; a warm-up may be run.

    Rows: {label, secs, count?, distance_km?, pace_secs?, avg_hr?, max_hr?} —
    numbers; how they read is the tool's. EVERY type the watch recorded time
    for is given, however short: three eight-second efforts are the session's
    work, and a filter on duration dropped them. `count` is kept for phases
    (six efforts) and dropped for moving (how often the watch changed its mind
    is not a fact about the session). REST and RECOVERY are one row, as the
    lap timeline labels them. Either list is empty when the watch recorded
    none."""
    sums: dict[str, dict[str, dict[str, float]]] = {"RWD_": {}, "INTERVAL_": {}}
    for row in _as_split_list(getattr(detail, "split_summaries", None)):
        if not isinstance(row, dict):
            continue
        kind = str(row.get("splitType") or row.get("type") or "").upper()
        family = next((f for f in sums if kind.startswith(f)), None)
        secs = _num(row, "duration", "elapsedDuration")
        if family is None or not secs:
            continue
        into = sums[family].setdefault(_split_label(kind), {"secs": 0.0, "m": 0.0, "count": 0.0, "beats": 0.0, "beat_secs": 0.0, "max": 0.0})
        into["secs"] += secs
        into["m"] += _num(row, "distance", "totalDistance") or 0.0
        into["count"] += _num(row, "noOfSplits") or 1
        hr = _num(row, "averageHR", "averageHr", "avgHr")
        if hr:
            into["beats"] += hr * secs
            into["beat_secs"] += secs
        into["max"] = max(into["max"], _num(row, "maxHR", "maxHr", "maximumHr") or 0.0)

    def rows(family: str, order: tuple[str, ...]) -> list[dict]:
        def place(label: str) -> int:
            return order.index(label) if label in order else len(order)
        out = []
        for label, t in sorted(sums[family].items(), key=lambda kv: (place(kv[0]), kv[0])):
            entry: dict[str, Any] = {"label": label, "secs": t["secs"]}
            if family == "INTERVAL_":
                entry["count"] = int(t["count"])
            if t["m"] >= 1:
                entry["distance_km"] = round(t["m"] / 1000, 2)
            if t["m"] >= _PACE_NEEDS_M and label != "stand":
                entry["pace_secs"] = t["secs"] / (t["m"] / 1000)
            if t["beat_secs"]:
                entry["avg_hr"] = int(round(t["beats"] / t["beat_secs"]))
            if t["max"]:
                entry["max_hr"] = int(t["max"])
            out.append(entry)
        return out

    moving, phases = rows("RWD_", tuple(_MOVING)), rows("INTERVAL_", tuple(_PHASES))
    for row in moving:
        row["label"] = _MOVING.get(row["label"], row["label"])
    for row in phases:
        row["label"] = _PHASES.get(row["label"], row["label"])
    return moving, phases


def _kind_in(text: str) -> str | None:
    if _LONG_WORDS.search(text):
        return "long"
    if _HARD_WORDS.search(text):
        return "hard"
    if _EASY_WORDS.search(text):
        return "easy"
    return None


_NEGATED = re.compile(r"\bnot\s+\w+", re.I)   # "not easy" does not say easy
# Their note names the session, or it doesn't: "hills" in a note is terrain ("hills explain the HR" on a 16km
# long run, 22 Nov 2026), so only a session's own name counts there — never a word that could be the route.
_LONG_SAID = re.compile(r"\blong\b", re.I)                # the note is on that run: "long, boring, slow" names it
_HARD_SAID = re.compile(r"\bintervals?\b|\btempo\b|\bfartlek\b|\bhill reps\b|\breps\b|\btime trial\b", re.I)
_EASY_SAID = re.compile(r"\beasy run\b|\brecovery run\b|\bshake-?out\b|\bjog\b", re.I)


def run_kind(w: RunLog, planned_type: str | None) -> str | None:
    """easy, hard or long — from words in the watch's name first (it is what they
    ran, whatever the day was set as), then their own words on the run, then the
    kind of session set for that date; None when none says. Never guessed from
    size: an easy run and intervals can be the same length."""
    found = _kind_in(w.name or "")
    if found is None and w.user_note:
        said = _NEGATED.sub("", w.user_note)
        found = "long" if _LONG_SAID.search(said) else "hard" if _HARD_SAID.search(said) else "easy" if _EASY_SAID.search(said) else None
    if found is not None:
        return found
    kind = (planned_type or "").lower()
    if kind in _LONG_TYPES:
        return "long"
    if kind in _HARD_TYPES:
        return "hard"
    if kind in _EASY_TYPES:
        return "easy"
    return None


def _run_range(runs: list[RunLog]) -> RunRange:
    far = [w.distance_km for w in runs if w.distance_km]
    timed = [w.duration_min for w in runs if w.duration_min]
    return RunRange(count=len(runs),
                    km_lo=round(min(far), 1) if far else None, km_hi=round(max(far), 1) if far else None,
                    min_lo=round(min(timed)) if timed else None, min_hi=round(max(timed)) if timed else None)


def by_sport(workouts: list[RunLog]) -> tuple[SportTotal, ...]:
    """Each sport's sessions added up, the most-done sport first. A session
    without a reading is left out of that figure — never counted as zero."""
    groups: dict[str, list[RunLog]] = {}
    for w in workouts:
        groups.setdefault(w.activity_type or "unknown", []).append(w)
    out = []
    for sport, sessions in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        timed = [w for w in sessions if w.duration_min]
        far = [w for w in sessions if w.distance_km]
        climbed = [w for w in sessions if w.climb_m is not None]
        hearts = [w for w in timed if w.avg_hr]
        both = [w for w in timed if w.distance_km]
        out.append(SportTotal(
            sport=sport,
            sessions=len(sessions),
            minutes=round(sum(w.duration_min for w in timed), 1) if timed else None,
            distance_km=round(sum(w.distance_km for w in far), 2) if far else None,
            climb_m=float(round(sum(w.climb_m for w in climbed))) if climbed else None,
            pace_secs=whole_session_pace(
                sport, sum(w.distance_km for w in both), sum(w.duration_min for w in both)) if both else None,
            avg_hr=int(round(sum(w.avg_hr * w.duration_min for w in hearts)
                             / sum(w.duration_min for w in hearts))) if hearts else None,
            hr_known=len(hearts),
            longest_km=max((w.distance_km for w in far), default=None),
            longest_minutes=max((w.duration_min for w in timed), default=None),
        ))
    return tuple(out)


def by_month(workouts: list[RunLog], first: date, last: date) -> tuple[MonthTotal, ...]:
    """The stretch month by month, newest first. Every month in it, an empty
    one included. A month only partly covered says which days it has."""
    held: dict[date, list[RunLog]] = {}
    for w in workouts:
        held.setdefault(w.ran_on.replace(day=1), []).append(w)
    out = []
    month = last.replace(day=1)
    while month >= first.replace(day=1):
        ends = (month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        lo, hi = max(month, first), min(ends, last)
        out.append(MonthTotal(first_day=lo, last_day=hi, whole=(lo == month and hi == ends),
                              sports=by_sport(held.get(month, []))))
        month = (month - timedelta(days=1)).replace(day=1)
    return tuple(out)


def by_week(workouts: list[RunLog], first: date, last: date) -> tuple[WeekTotal, ...]:
    """The stretch week by week, Monday-anchored, newest first — EVERY week in
    it, an empty one included: a week with nothing recorded is part of the
    story. A week the stretch only partly covers says which days it has."""
    held: dict[date, list[RunLog]] = {}
    for w in workouts:
        held.setdefault(w.ran_on - timedelta(days=w.ran_on.weekday()), []).append(w)
    out = []
    monday = last - timedelta(days=last.weekday())
    while monday + timedelta(days=6) >= first:
        sunday = monday + timedelta(days=6)
        lo, hi = max(monday, first), min(sunday, last)
        out.append(WeekTotal(monday=monday, first_day=lo, last_day=hi,
                             whole=(lo == monday and hi == sunday),
                             sports=by_sport(held.get(monday, []))))
        monday -= timedelta(days=7)
    return tuple(out)


def with_steps(weeks: tuple[WeekTotal, ...], steps: dict[date, int]) -> tuple[WeekTotal, ...]:
    """Each week with the watch's steps over the days that have a reading. A day
    with none is unknown, never zero — the count of days read says how much it covers."""
    out = []
    for wk in weeks:
        read = [steps[d] for d in (wk.first_day + timedelta(days=i) for i in range((wk.last_day - wk.first_day).days + 1))
                if d in steps]
        out.append(replace(wk, steps=sum(read) if read else None, steps_days=len(read)))
    return tuple(out)


def _intensity_label(raw: Any) -> str:
    t = str(raw).upper()
    return {
        "ACTIVE": "run", "INTERVAL": "work", "WARMUP": "warmup",
        "COOLDOWN": "cooldown", "REST": "recovery", "RECOVERY": "recovery",
    }.get(t, t.lower().replace("_", " "))


def _split_label(raw_type: Any) -> str:
    """Garmin segment type -> a label a human reads: RWD_RUN -> run,
    INTERVAL_ACTIVE -> work, INTERVAL_REST -> recovery."""
    t = str(raw_type).upper()
    for prefix in ("RWD_", "INTERVAL_"):
        if t.startswith(prefix):
            t = t[len(prefix):]
    return {"ACTIVE": "work", "REST": "recovery"}.get(t, t.lower().replace("_", " "))


def _split_rows(detail: Any) -> list:
    """Find the list of split/lap dicts across Garmin's varying shapes.
    Preference order matters: typed splits FIRST (the chronological, labelled
    timeline — run-walk workouts often have an empty lap array), then laps,
    then splitSummaries LAST (aggregates per type, not a timeline)."""
    candidates = []
    for source in ("typed_splits", "splits", "split_summaries"):
        val = getattr(detail, source, None)
        candidates.append(val)
    raw = getattr(detail, "raw", None)
    if isinstance(raw, dict):
        candidates.extend([raw.get("typedSplits"), raw.get("splits"), raw.get("splitSummaries")])
    for val in candidates:
        rows = _as_split_list(val)
        if rows:
            return rows
    return []


def _lap_rows(detail: Any) -> list:
    """The plain lap list (lapDTOs) specifically — the km-by-km timeline."""
    for val in (getattr(detail, "splits", None), (getattr(detail, "raw", None) or {}).get("splits")):
        if isinstance(val, dict) and isinstance(val.get("lapDTOs"), list):
            return [r for r in val["lapDTOs"] if isinstance(r, dict)]
    return []


def _as_split_list(val: Any) -> list:
    if isinstance(val, list):
        return val
    if isinstance(val, dict):
        for key in ("lapDTOs", "splitSummaries", "splits", "typedSplits"):
            inner = val.get(key)
            if isinstance(inner, list):
                return inner
    return []


def _num(row: dict, *keys: str) -> float | None:
    for k in keys:
        v = row.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _mmss(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


# ---------------------------------------------------------------------------
# Garmin structured-workout builder — deterministic. The coach AUTHORS a simple
# spec; this turns it into valid Garmin Connect workout JSON for add_workout.
#
# Spec grammar (what the coach writes):
#   {"name": "<what the session is>",
#    "steps": [
#      {"kind": "warmup", "duration": "10min", "note": "easy jog"},
#      {"kind": "repeat", "times": 6, "steps": [
#          {"kind": "interval", "distance": "400m", "note": "fast", "pace": "4:30-4:50"},
#          {"kind": "recovery", "duration": "90s"}]},
#      {"kind": "cooldown", "duration": "10min"}]}
#
# Per step: kind (warmup|cooldown|interval|run|recovery|rest|repeat); one of
# duration ("10min"/"90s"/"45:00"/"1h") OR distance ("400m"/"5km"/"1.5mi"),
# or neither -> open (press lap to advance). Optional note, pace ("M:SS-M:SS"
# per km), hr ("140-150" bpm). repeat needs times + nested steps.
# ---------------------------------------------------------------------------

# Step kinds -> Garmin (id, key), matching garminconnect.workout.StepType.
_STEP_KIND = {
    "warmup": (1, "warmup"), "cooldown": (2, "cooldown"),
    "interval": (3, "interval"), "run": (3, "interval"),
    "recovery": (4, "recovery"), "rest": (5, "rest"),
}
# When neither duration nor distance is given, estimate this many seconds for the
# duration total (Garmin recomputes on device; this is only for estimatedDuration).
_OPEN_STEP_SECONDS = 60
_DEFAULT_PACE_SECS_PER_KM = 360  # ~6:00/km, only for estimating distance-step time


def build_garmin_workout(spec: dict) -> dict:
    """Spec -> a VALID Garmin Connect workout dict, built on garminconnect's own
    typed models (so the format is correct by construction, pydantic-validated).
    Raises WorkoutSpecError on anything malformed — never returns junk.
    Ready for garminconnect.Garmin.upload_workout."""
    try:
        from garminconnect.workout import ExecutableStep, RepeatGroup, RunningWorkout, WorkoutSegment
    except Exception as exc:  # workout extra / pydantic missing
        raise WorkoutSpecError(f"workout builder unavailable: {exc}") from exc

    if not isinstance(spec, dict):
        raise WorkoutSpecError("workout spec must be an object")
    name = str(spec.get("name") or "Trellis workout").strip()[:80]
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        raise WorkoutSpecError("workout needs a non-empty 'steps' list")

    counter = _Counter()
    total_secs = 0.0
    workout_steps = []
    for s in steps:
        model, secs = _build_step(s, counter, ExecutableStep, RepeatGroup)
        workout_steps.append(model)
        total_secs += secs

    try:
        workout = RunningWorkout(
            workoutName=name,
            estimatedDurationInSecs=int(round(total_secs)),
            workoutSegments=[WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1},
                workoutSteps=workout_steps,
            )],
        )
    except Exception as exc:  # pydantic validation = malformed spec
        raise WorkoutSpecError(f"couldn't build a valid workout: {exc}") from exc
    return workout.to_dict()


class _Counter:
    def __init__(self) -> None:
        self.n = 0

    def next(self) -> int:
        self.n += 1
        return self.n


def _build_step(step: dict, counter: _Counter, ExecutableStep, RepeatGroup):
    """Return (model, estimated_seconds). Model is an ExecutableStep or RepeatGroup."""
    if not isinstance(step, dict):
        raise WorkoutSpecError("each step must be an object")
    kind = str(step.get("kind", "interval")).strip().lower()

    if kind == "repeat":
        times = step.get("times")
        if not isinstance(times, int) or times < 1:
            raise WorkoutSpecError("a repeat step needs a positive integer 'times'")
        nested = step.get("steps")
        if not isinstance(nested, list) or not nested:
            raise WorkoutSpecError("a repeat step needs a non-empty nested 'steps' list")
        order = counter.next()
        children = []
        child_secs = 0.0
        for s in nested:
            m, sec = _build_step(s, counter, ExecutableStep, RepeatGroup)
            children.append(m)
            child_secs += sec
        group = RepeatGroup(
            stepOrder=order,
            stepType={"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6},
            numberOfIterations=times,
            smartRepeat=False,
            workoutSteps=children,
        )
        return group, child_secs * times

    kind_pair = _STEP_KIND.get(kind)
    if kind_pair is None:
        raise WorkoutSpecError(f"unknown step kind '{kind}'")
    step_type_id, step_type_key = kind_pair

    end_cond, end_val, est_secs = _end_condition(step)
    target_type_id, target_key, v1, v2 = _target(step)
    fields: dict[str, Any] = {
        "stepOrder": counter.next(),
        "stepType": {"stepTypeId": step_type_id, "stepTypeKey": step_type_key, "displayOrder": step_type_id},
        "endCondition": end_cond,
        "endConditionValue": end_val,
        "targetType": {"workoutTargetTypeId": target_type_id, "workoutTargetTypeKey": target_key, "displayOrder": target_type_id},
        "targetValueOne": v1,
        "targetValueTwo": v2,
    }
    note = step.get("note")
    if note:
        fields["description"] = str(note)[:512]
    return ExecutableStep(**fields), est_secs


def _end_condition(step: dict) -> tuple[dict, float | None, float]:
    """Return (endCondition dict, endConditionValue, estimated_seconds)."""
    if step.get("duration"):
        seconds = _parse_duration_seconds(str(step["duration"]))
        if seconds is None:
            raise WorkoutSpecError(f"couldn't read duration '{step['duration']}'")
        return ({"conditionTypeId": 2, "conditionTypeKey": "time", "displayOrder": 2, "displayable": True},
                float(seconds), float(seconds))
    if step.get("distance"):
        meters = _parse_distance_meters(str(step["distance"]))
        if meters is None:
            raise WorkoutSpecError(f"couldn't read distance '{step['distance']}'")
        est = meters / 1000.0 * _DEFAULT_PACE_SECS_PER_KM
        return ({"conditionTypeId": 3, "conditionTypeKey": "distance", "displayOrder": 3, "displayable": True},
                float(meters), est)
    # Neither given -> open step, advanced by the lap button.
    return ({"conditionTypeId": 1, "conditionTypeKey": "lap.button", "displayOrder": 1, "displayable": True},
            None, float(_OPEN_STEP_SECONDS))


def _target(step: dict) -> tuple[int, str, float | None, float | None]:
    if step.get("pace"):
        lo, hi = _parse_pace_to_speed_range(str(step["pace"]))
        return 6, "pace.zone", lo, hi
    if step.get("hr"):
        lo, hi = _parse_range(str(step["hr"]))
        return 4, "heart.rate.zone", lo, hi
    return 1, "no.target", None, None


def _parse_duration_seconds(value: str) -> int | None:
    v = value.strip().lower()
    if ":" in v:  # "45:00" or "1:30:00"
        parts = v.split(":")
        try:
            nums = [int(p) for p in parts]
        except ValueError:
            return None
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        if len(nums) == 3:
            return nums[0] * 3600 + nums[1] * 60 + nums[2]
        return None
    total = 0
    matched = False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|seconds)", v):
        matched = True
        n = float(num)
        if unit.startswith("h"):
            total += n * 3600
        elif unit.startswith("s"):
            total += n
        else:
            total += n * 60
    if matched:
        return int(round(total))
    if v.isdigit():  # bare number -> minutes
        return int(v) * 60
    return None


def _parse_distance_meters(value: str) -> float | None:
    v = value.strip().lower().replace(",", "")
    match = re.match(r"(\d+(?:\.\d+)?)\s*(km|k|mi|mile|miles|m)?$", v)
    if not match:
        return None
    n = float(match.group(1))
    unit = match.group(2) or "m"
    if unit in ("km", "k"):
        return n * 1000
    if unit in ("mi", "mile", "miles"):
        return n * 1609.34
    return n  # metres


def _parse_pace_to_speed_range(value: str) -> tuple[float | None, float | None]:
    """'M:SS-M:SS' per km -> (low_speed_mps, high_speed_mps). Slower pace = lower m/s."""
    parts = re.split(r"\s*[-–]\s*", value.strip())
    speeds = []
    for p in parts:
        secs = _pace_to_seconds(p)
        if secs:
            speeds.append(1000.0 / secs)
    if not speeds:
        raise WorkoutSpecError(f"couldn't read pace '{value}' (use M:SS or M:SS-M:SS per km)")
    lo, hi = min(speeds), max(speeds)
    return round(lo, 3), round(hi, 3)


def _pace_to_seconds(value: str) -> int | None:
    v = value.strip()
    if ":" not in v:
        return None
    mins, _, secs = v.partition(":")
    try:
        return int(mins) * 60 + int(secs)
    except ValueError:
        return None


def _parse_range(value: str) -> tuple[float | None, float | None]:
    parts = re.split(r"\s*[-–]\s*", value.strip())
    nums = []
    for p in parts:
        f = _parse_float(p)
        if f is not None:
            nums.append(f)
    if not nums:
        raise WorkoutSpecError(f"couldn't read range '{value}'")
    return min(nums), max(nums)
