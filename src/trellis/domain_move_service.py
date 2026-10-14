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
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Protocol
from uuid import UUID, uuid4

from trellis.domain_move_models import (
    AthleteEntry, Background, CoachQuestion, CoachingReview, DayView, Logbook, Marks, MonthTotal, PendingNote,
    PlanProposal, RunLog, SportTotal, TrainingPlan, WeekTotal,
)
from trellis.domain_move_repo import TrainingRepository

_log = logging.getLogger(__name__)


class GoalReader(Protocol):
    """Training-relevant goals, read from the second brain — training stores none."""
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


class TooLongText(ValueError):
    """Over the word cap. Refused, never trimmed — the model rewrites."""
    def __init__(self, what: str, words: int, limit: int) -> None:
        super().__init__(f"{what} is {words} words; the limit is {limit}")
        self.what, self.words, self.limit = what, words, limit


class NoSuchEntry(LookupError):
    """No live athlete entry with that id for this person."""


class BadSource(ValueError):
    """A 'read' entry names no record Trellis holds."""


class NoSuchQuestion(LookupError):
    """No question with that id for this person."""


class ReviewFirst(ValueError):
    """A week beyond a completed stored week is proposed before that week was reviewed."""
    def __init__(self, first: date, last: date) -> None:
        super().__init__(f"the stored week {first.isoformat()} to {last.isoformat()} has finished and has not been "
                         f"reviewed — review it first (what=review since={first.isoformat()} until={last.isoformat()}; "
                         "missing data and uncertainty are honest entries), then propose")
        self.first, self.last = first, last


class AssessFirst(ValueError):
    """A strategy is proposed before any assessment is kept."""


@dataclass(frozen=True)
class TimeToGoal:
    """How long is actually left before a dated goal. Python's sum, not the model's."""
    title: str
    on: date
    days: int                  # negative once it has passed
    weeks: int                 # whole weeks of those days
    extra_days: int


@dataclass(frozen=True)
class Progression:
    """A progression the model claimed, and what the arithmetic says of it.
    from_km to to_km, growing by per_week_pct or per_week_km each week.
    weeks_needed is how many weekly steps that takes. The growth window is
    the weeks left to the goal it is for, less a stated rebuild period before
    growth starts and a stated taper at the end. fits is a verdict only when
    the window is known: None means the count is reported, nothing claimed."""
    from_km: float
    to_km: float
    per_week_pct: float | None
    per_week_km: float | None
    weeks_needed: int
    goal: str | None             # the goal it is for; None when none could be told
    weeks_left: int | None       # to that goal
    rebuild_weeks: int | None    # stated weeks before growth starts
    taper_weeks: int | None      # stated weeks of taper at the end
    window: int | None           # weeks_left - rebuild - taper, when all three are known
    fits: bool | None            # needed <= window; None when the window is not known
    unsure: str | None = None    # why no verdict: which goal, or what was not stated


class NoSuchWorkout(LookupError):
    """The day has activities, but none of the sport named (not synced yet?)."""
    def __init__(self, sport: str, that_day: list) -> None:
        super().__init__(f"no {sport} activity that day")
        self.sport, self.that_day = sport, that_day


_TOPIC_WORDS = 6         # an entry's label
_ENTRY_WORDS = 30        # one athlete entry; a longer one is two
_REASONING_WORDS = 80    # why this week, on the card
_QUESTION_WORDS = 30     # the need, and the why, each
_ASSESSMENT_WORDS = 60   # each part of the assessment
_REVIEW_WORDS = 60       # each part of a review
_DECISIONS_SHOWN = 6     # agreed weeks, agreed directions, reviews — each
_AGREED_WEEKS_READ = 200 # approved weeks searched for what a stretch had planned — years of them
_SOURCE_READ_WITHIN = timedelta(minutes=30)   # a source cited on a direction was read this recently
_REVIEW_HOUR = 9         # a review check-in wakes at this hour, their clock
_BASES = ("said", "read", "hypothesis")   # what the model may claim; 'unknown' is the migration's alone
_RUN_TYPES = ("easy", "long", "intervals", "tempo", "recovery", "assessment")
_MOST_IN_A_DAY = 50      # activities read for one day — far past any real day
_LATEST_SEARCHED = 30    # how far back "the latest of that sport" looks
_LOGBOOK_CEILING = 5000  # activities read for one stretch — years of training
_RECENT_DAYS = 28        # the stretch read when no days are named
_WEEKS_OF_BACKGROUND = 4 # whole weeks, before this one, that ride the coach's context
_DAYS_OF_BACKGROUND = 14 # days shown one by one, planned beside done
_MONTHS_OF_BACKGROUND = 12
_PACED = ("run", "walk", "hik")   # the sports spoken of in minutes per km
_PACE_NEEDS_M = 200      # a pace over less ground than this is noise; its time and distance are still given
_MOVING = {"run": "running", "walk": "walking", "stand": "standing"}
_PHASES = {"warmup": "warmup", "work": "work", "recovery": "rest/recovery", "cooldown": "cooldown"}


def existing_direction(plan: TrainingPlan | None) -> dict | None:
    return (plan.plan.get("direction") if plan and plan.plan else None) or None


def _of_its_kind(proposal: PlanProposal) -> dict:
    """What a press on this proposal may store: a direction stores the
    direction alone; a week stores no direction — and nothing its card
    did not show."""
    if proposal.kind == "direction":
        return {"direction": proposal.plan.get("direction")}
    return {k: v for k, v in proposal.plan.items() if k != "direction"}


def _words(text: str) -> int:
    return len(str(text).split())


def _capped(what: str, text: Any, limit: int) -> str | None:
    """The text, stripped; None when empty; TooLongText over the cap."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    if _words(cleaned) > limit:
        raise TooLongText(what, _words(cleaned), limit)
    return cleaned


def _weeks_or_none(raw: Any, what: str) -> int | None:
    if raw in (None, ""):
        return None
    try:
        weeks = int(raw)
    except (TypeError, ValueError):
        raise MalformedProposal(f"progression {what} needs a whole number of weeks")
    if weeks < 0:
        raise MalformedProposal(f"progression {what} cannot be negative")
    return weeks


def _progression_claim(raw: Any) -> dict | None:
    """The numbers a direction rests on, as sent. None when none were.
    MalformedProposal when they were sent and can't be read."""
    if raw in (None, "", {}):
        return None
    if not isinstance(raw, dict):
        raise MalformedProposal('progression is {"from_km": .., "to_km": .., "per_week_pct": .. or "per_week_km": .., '
                                '"goal": "<which goal>", "rebuild_weeks": .., "taper_weeks": ..}')
    try:
        start, end = float(raw.get("from_km")), float(raw.get("to_km"))
        pct = float(raw["per_week_pct"]) if raw.get("per_week_pct") not in (None, "") else None
        km = float(raw["per_week_km"]) if raw.get("per_week_km") not in (None, "") else None
    except (TypeError, ValueError):
        raise MalformedProposal("progression needs numbers: from_km, to_km, and per_week_pct or per_week_km")
    if start <= 0 or end <= 0 or (pct is None and km is None) or (pct is not None and pct <= 0) or (km is not None and km <= 0):
        raise MalformedProposal("progression needs from_km and to_km above zero and one positive weekly step")
    return {"from_km": start, "to_km": end, "per_week_pct": pct, "per_week_km": km,
            "goal": str(raw.get("goal") or "").strip() or None,
            "rebuild_weeks": _weeks_or_none(raw.get("rebuild_weeks"), "rebuild_weeks"),
            "taper_weeks": _weeks_or_none(raw.get("taper_weeks"), "taper_weeks")}


def weeks_to_grow(start: float, end: float, *, pct: float | None = None, km: float | None = None) -> int:
    """Weekly steps from start to end, growing by pct percent or km each week.
    0 when end is already reached. Capped so a tiny step can't spin."""
    if end <= start:
        return 0
    weeks, now = 0, start
    while now < end and weeks < 520:
        now = now * (1 + pct / 100) if pct is not None else now + km
        weeks += 1
    return weeks


def _direction(raw: Any) -> dict | None:
    """What was agreed about the approach — the strategy: what, why it fits
    this athlete and goal, the current emphasis, what evidence would make it
    reconsider, when to look again. None: none was sent. MalformedProposal:
    one was, and can't be held."""
    if raw in (None, "", {}):
        return None
    if not isinstance(raw, dict) or not str(raw.get("what") or "").strip():
        raise MalformedProposal('a direction needs "what": {"what": ..., "why": ..., "emphasis": ..., '
                                '"reconsider": ..., "revisit": "YYYY-MM-DD"}')
    held = {"what": str(raw["what"]).strip(), "why": str(raw.get("why") or "").strip() or None,
            "emphasis": str(raw.get("emphasis") or "").strip() or None,
            "reconsider": str(raw.get("reconsider") or "").strip() or None, "revisit": None,
            "progression": _progression_claim(raw.get("progression"))}
    if raw.get("revisit"):
        try:
            held["revisit"] = date.fromisoformat(str(raw["revisit"])).isoformat()
        except ValueError:
            raise MalformedProposal(f"revisit needs a real date (YYYY-MM-DD): {raw['revisit']!r}")
    sources = raw.get("sources")
    if sources not in (None, "", []):
        if not isinstance(sources, list) or not all(isinstance(x, (str, dict)) for x in sources):
            raise MalformedProposal('sources is a list: [{"url": ..., "title": ...}, ...]')
        held["sources"] = [{"url": str(x.get("url") if isinstance(x, dict) else x).strip(),
                            "title": str(x.get("title") or "").strip() if isinstance(x, dict) else ""}
                           for x in sources]
        if any(not x["url"] for x in held["sources"]):
            raise MalformedProposal("every source needs its url")
    return held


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
        projection=None,   # vault view with .plan_changed(user_id); best-effort
        reminders=None,    # the check-in machinery: .set(user_id, label, remind_at, kind=, now=) / .cancel(id)
    ) -> None:
        self._repo = repo
        self._goals = goals
        self._tz = tz
        self._garmin_push = garmin_push
        self._garmin_read = garmin_read
        self._garmin_sync = garmin_sync
        self._health = health_repo
        self._projection = projection
        self._reminders = reminders

    @property
    def timezone(self) -> tzinfo:
        return self._tz

    def _project_plan(self, user_id: UUID) -> None:
        """Refresh the vault's Training/Plan.md. Never raises — a failed vault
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

    def check_progression(self, user_id: UUID, direction: dict, *, now: datetime) -> Progression | None:
        """What the arithmetic says of the progression a direction claims.
        None when it claims none. The goal is the one named (a few words of
        its title); with one dated goal ahead, that one. Two or more and none
        named, or a name that fits none or several: the count is reported and
        no verdict is given. The window needs the rebuild and taper stated;
        unstated, no verdict either — the count against the weeks left is a
        floor, never a fit."""
        claim = direction.get("progression") if direction else None
        if not claim:
            return None
        needed = weeks_to_grow(claim["from_km"], claim["to_km"], pct=claim["per_week_pct"], km=claim["per_week_km"])
        rebuild, taper, named = claim.get("rebuild_weeks"), claim.get("taper_weeks"), claim.get("goal")
        ahead = [t for t in self.time_to_goals(user_id, now=now) if t.days >= 0]
        unsure = None
        if named:
            matches = [t for t in ahead if named.lower() in t.title.lower() or t.title.lower() in named.lower()]
            if len(matches) == 1:
                goal = matches[0]
            elif not matches and len(ahead) == 1:
                goal = ahead[0]                        # the name was a description; the only goal is the goal
            else:
                goal = None
                unsure = (f"no dated goal is called {named!r}" if not matches
                          else f"{named!r} fits {len(matches)} dated goals: " + "; ".join(t.title for t in matches))
        elif len(ahead) == 1:
            goal = ahead[0]
        else:
            goal = None
            unsure = ("no dated goal ahead" if not ahead
                      else "which goal? " + "; ".join(f"{t.title} ({t.weeks}w)" for t in ahead) + " — name it in progression.goal")
        left = goal.weeks if goal else None
        window = fits = None
        if goal is not None:
            if rebuild is not None and taper is not None:
                window = left - rebuild - taper
                fits = needed <= window
            else:
                unsure = "rebuild_weeks and taper_weeks not stated — the count is a floor, not a fit"
                if needed > left:
                    fits = False                       # cannot fit even with nothing before or after it
        return Progression(from_km=claim["from_km"], to_km=claim["to_km"], per_week_pct=claim["per_week_pct"],
                           per_week_km=claim["per_week_km"], weeks_needed=needed, goal=goal.title if goal else None,
                           weeks_left=left, rebuild_weeks=rebuild, taper_weeks=taper, window=window, fits=fits,
                           unsure=unsure)

    def propose_plan(self, user_id: UUID, *, plan: dict, replace_week: bool, now: datetime,
                     reasoning: str | None = None) -> list[PlanProposal]:
        """Held exactly as it will be stored. Storing merges BY DATE, so two
        entries on one date would show as two and save as one — refused here,
        as is any entry without a real date (it used to be dropped silently).
        A week and a direction are held SEPARATELY, each with its own answer:
        approving an approach never approves a schedule with it.
        A week needs its reasoning: it is on the card they press under. Nothing
        checks the reasoning against the sessions — the sessions are the
        prescription; the reasoning is why."""
        week = plan.get("week") or []
        why = _capped("reasoning", reasoning, _REASONING_WORDS)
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
        direction = _direction(plan.get("direction"))
        if not seen and direction is None:
            raise MalformedProposal("no dated days and no direction")
        today = now.astimezone(self._tz).date()
        if seen:
            # Progressing past a finished week means that week was reviewed: the
            # review is part of planning the next, not a separate chore.
            unreviewed = self._finished_week_unreviewed(user_id, today, proposed=sorted(seen))
            if unreviewed is not None:
                raise ReviewFirst(*unreviewed)
        if direction is not None and self.assessment(user_id) is None:
            raise AssessFirst("no assessment is kept — keep one first (what=assessment: capability, limiter, fit, "
                              "what is unknown, with its evidence), then propose the direction")
        if direction is not None:
            # A source cited on a strategy was READ this turn, or it is not cited:
            # the action log is the witness.
            for cited in direction.get("sources") or []:
                reached = self._repo.source_reached(user_id, cited["url"], since=now - _SOURCE_READ_WITHIN)
                if reached is None:
                    raise MalformedProposal(
                        f"source {cited['url']} was not read this turn (web_search read= returned its text) — only "
                        "what was read is cited; drop it or read it")
                cited["reached"] = reached                       # the log's word on how much, not the model's
            # A progression that does not fit the time left is not put to them.
            # Python's arithmetic, the model's numbers: it re-proposes with ones that fit.
            sums = self.check_progression(user_id, direction, now=now)
            if sums is not None:
                direction["progression"] = {**direction["progression"], "weeks_needed": sums.weeks_needed,
                                            "goal": sums.goal or direction["progression"].get("goal"),
                                            "weeks_left": sums.weeks_left, "window": sums.window,
                                            "fits": sums.fits, "unsure": sums.unsure}
            if sums is not None and sums.fits is False:
                step = f"{sums.per_week_pct:g}% a week" if sums.per_week_pct is not None else f"{sums.per_week_km:g}km a week"
                room = (f"the growth window is {sums.window} weeks ({sums.weeks_left} to {sums.goal}, less {sums.rebuild_weeks} "
                        f"rebuilding and {sums.taper_weeks} taper)" if sums.window is not None
                        else f"{sums.goal} is {sums.weeks_left} weeks away, before any rebuild or taper")
                raise MalformedProposal(
                    f"the progression doesn't fit the time: {sums.from_km:g}km to {sums.to_km:g}km at {step} takes "
                    f"{sums.weeks_needed} weeks and {room}. Change the numbers, "
                    "or make the target provisional and say what it rests on")
        if not seen and replace_week:
            raise MalformedProposal("a direction alone cannot replace the week — it would remove every stored "
                                    "session. Send it without replace_week, or send the week you mean")
        rest = {k: v for k, v in plan.items() if k not in ("week", "direction", "reasoning", "record")}
        made = []
        if seen:
            # The week is set against what they have done — Python's marks, on
            # the card beside the reasoning. A week far below the record is
            # visible as one; whether that is right is the coach's to say.
            record = self.week_against_record(user_id, week, now=now)
            made.append(self._repo.save_proposal(PlanProposal(
                id=uuid4(), user_id=user_id,
                plan={**rest, "week": sorted(week, key=lambda s: str(s["date"])), **({"record": record} if record else {})},
                replace_week=replace_week, status="open", created_at=now, kind="week", reasoning=why,
            )))
        if direction is not None:
            # A direction card shows the direction. That is all its press may store.
            made.append(self._repo.save_proposal(PlanProposal(
                id=uuid4(), user_id=user_id, plan={"direction": direction},
                replace_week=False, status="open", created_at=now, kind="direction",
            )))
        return made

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
        today = now.astimezone(self._tz).date()
        week = proposal.plan.get("week") or []
        if week and all(date.fromisoformat(str(s["date"])) < today for s in week):
            self._repo.resolve_proposal(proposal.id, "withdrawn", now)
            raise ProposalNotOpen("out of date — every day in it has passed")
        # What a press stores is what its card showed: a direction card shows the
        # direction; a week card shows the sessions and the reasoning on it.
        agreed = _of_its_kind(proposal)
        agreed.pop("reasoning", None)
        if proposal.kind == "week" and proposal.reasoning:
            agreed["reasoning"] = proposal.reasoning
        record = self._merged(user_id, plan=agreed, baseline=None, goal_id=goal_id,
                              replace_week=proposal.replace_week, agreed_on=today)
        previous = existing_direction(self._repo.get(user_id))
        if proposal.kind == "direction":
            # The old check-in is carried until the store has committed: a failed
            # write leaves the old strategy AND its review as they were.
            record = TrainingPlan(user_id=record.user_id, goal_id=record.goal_id, baseline=record.baseline,
                                  plan={**record.plan, "direction": {**record.plan["direction"],
                                                                     "review_reminder_id": (previous or {}).get("review_reminder_id")}},
                                  updated_at=record.updated_at)
        if not self._repo.store_agreed(proposal.id, record, now):      # one transaction; one press wins
            raise ProposalNotOpen("no longer open")
        if proposal.kind == "direction":
            record = self._reschedule_review(user_id, record, previous=previous, now=now)
        self._project_plan(user_id)
        return proposal, record

    def _reschedule_review(self, user_id: UUID, record: TrainingPlan, *, previous: dict | None,
                           now: datetime) -> TrainingPlan:
        """An agreed revisit date is a scheduled review, not a line on a card:
        a check-in on that morning, through the reminder machinery they already
        use. Runs AFTER the direction is stored. The old check-in is cancelled
        and the new one set, and the stored direction is told its id; if any of
        that fails, the direction is left knowing no check-in — the record then
        says none could be set, never that one was. No reminder machinery wired
        (tests, a bare service): nothing is scheduled, and the record says so."""
        direction = dict(record.plan.get("direction") or {})
        old_id = (previous or {}).get("review_reminder_id")
        new_id = None
        try:
            if old_id and self._reminders is not None:
                self._reminders.cancel(UUID(str(old_id)))
            if direction.get("revisit") and self._reminders is not None:
                when = datetime.combine(date.fromisoformat(direction["revisit"]), time(hour=_REVIEW_HOUR), tzinfo=self._tz)
                if when > now:
                    new_id = str(self._reminders.set(
                        user_id, f"Review the training direction: {direction['what']}", when, kind="check_in", now=now).id)
        except Exception:
            _log.warning("the review check-in could not be rescheduled", exc_info=True)
            new_id = None
        direction["review_reminder_id"] = new_id
        updated = TrainingPlan(user_id=record.user_id, goal_id=record.goal_id, baseline=record.baseline,
                               plan={**record.plan, "direction": direction}, updated_at=record.updated_at)
        try:
            self._repo.upsert(updated)
        except Exception:
            _log.warning("the stored direction could not be told its check-in", exc_info=True)
            return record
        return updated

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
            direction = _direction(plan.get("direction"))
            if direction is not None:
                # A new direction replaces the old one. The day is their press.
                merged["direction"] = {**direction, "agreed_on": agreed_on.isoformat() if agreed_on else None}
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
        entry_text = _capped("text", text, _ENTRY_WORDS)
        if entry_text is None:
            raise ValueError("text is needed — the one thing you now hold")
        # No topic sent: the entry's own first words label it (the model left it out in evaluation).
        topic_text = _capped("topic", topic, _TOPIC_WORDS) or " ".join(entry_text.split()[:_TOPIC_WORDS])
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
            supersedes=replaces, because=_capped("because", because, _ENTRY_WORDS) if replaces else None,
        )
        try:
            self._repo.save_entry(entry)
        except LookupError:
            raise NoSuchEntry(str(replaces))
        self._project_plan(user_id)
        return self._repo.get_entry(user_id, entry.id) or entry

    def retire_entry(self, user_id: UUID, entry_id: UUID, *, because: str | None, now: datetime) -> AthleteEntry:
        if not self._repo.resolve_entry(user_id, entry_id, "retired", _capped("because", because, _ENTRY_WORDS), now):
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

    # -- the current assessment ----------------------------------------------------
    # The coach's reading of where they are: capability, what limits progress,
    # why the approach fits, what is still unknown. Its evidence is named and
    # summarised by Python. Revisable without a press — it is the coach's, not
    # an agreement — and dated.

    def assess(self, user_id: UUID, *, capability: str, limiter: str, fit: str, now: datetime,
               uncertain: str | None = None, evidence: str | None = None) -> dict:
        parts = {"capability": _capped("capability", capability, _ASSESSMENT_WORDS),
                 "limiter": _capped("limiter", limiter, _ASSESSMENT_WORDS),
                 "fit": _capped("fit", fit, _ASSESSMENT_WORDS),
                 "uncertain": _capped("uncertain", uncertain, _ASSESSMENT_WORDS)}
        if not all(parts[k] for k in ("capability", "limiter", "fit")):
            raise ValueError("an assessment needs capability, limiter and fit")
        refs = str(evidence or "").strip() or None
        if refs is None:
            raise BadSource("an assessment names its evidence: entry:<id>, activity:<id>, health:<date> or goal:<id>, "
                            "comma-separated")
        assessment = {**parts, "evidence": self._evidence_for(user_id, refs),
                      "updated_on": now.astimezone(self._tz).date().isoformat()}
        existing = self._repo.get(user_id)
        plan = dict(existing.plan) if existing and existing.plan else {}
        self._repo.upsert(TrainingPlan(
            user_id=user_id, goal_id=existing.goal_id if existing else None,
            baseline=existing.baseline if existing else None, plan={**plan, "assessment": assessment}))
        self._project_plan(user_id)
        return assessment

    def assessment(self, user_id: UUID) -> dict | None:
        plan = self._repo.get(user_id)
        return (plan.plan.get("assessment") if plan and plan.plan else None) or None

    # -- the review: what was meant, what happened, what it means ---------------------

    def review(self, user_id: UUID, *, first: date, last: date, intended: str, decision: str, now: datetime,
               experienced: str | None = None, supports: str | None = None, contradicts: str | None = None,
               uncertain: str | None = None) -> CoachingReview:
        """What happened is Python's: the sessions stored for those days beside
        what the watch recorded, every sport, and their words on it."""
        if last < first:
            raise ValueError("the stretch ends before it starts")
        meant, decided = _capped("intended", intended, _REVIEW_WORDS), _capped("decision", decision, _REVIEW_WORDS)
        if meant is None or decided is None:
            raise ValueError("a review needs what the stretch was for, and what was decided — nothing is a decision too")
        review = CoachingReview(
            id=uuid4(), user_id=user_id, first_day=first, last_day=last, intended=meant,
            record=self._record_of(user_id, first, last, now=now), decision=decided, created_at=now,
            experienced=_capped("experienced", experienced, _REVIEW_WORDS),
            supports=_capped("supports", supports, _REVIEW_WORDS),
            contradicts=_capped("contradicts", contradicts, _REVIEW_WORDS),
            uncertain=_capped("uncertain", uncertain, _REVIEW_WORDS))
        self._repo.save_review(review)
        return review

    def assessment_older_than_review(self, user_id: UUID) -> bool:
        """Whether the latest review was kept after the assessment was last
        revised — evidence has been read that the standing reading predates."""
        made = self.assessment(user_id)
        latest = self._repo.reviews(user_id, limit=1)
        if not made or not latest:
            return False
        return date.fromisoformat(made["updated_on"]) < latest[0].created_at.astimezone(self._tz).date()

    def _record_of(self, user_id: UUID, first: date, last: date, *, now: datetime) -> str:
        """Planned beside recorded, day by day, for a stretch — computed, never written by the model."""
        planned = self._planned_between(user_id, first, last)
        book = self.logbook(user_id, now=now, first=first, last=last)
        done_by_day: dict[str, list[RunLog]] = {}
        for w in book.workouts:
            done_by_day.setdefault(w.ran_on.isoformat(), []).append(w)
        lines = []
        day = first
        while day <= last:
            key = day.isoformat()
            plan = planned.get(key)
            done = done_by_day.get(key, [])
            if plan or done:
                meant = f"planned {plan.get('type', 'session')}" + (f" ({plan.get('detail')})" if plan and plan.get("detail") else "") if plan else "nothing planned"
                did = "; ".join(
                    (w.activity_type or "activity") + (f" {w.distance_km:g}km" if w.distance_km is not None else "")
                    + (f" {w.duration_min:g}min" if w.duration_min is not None else "")
                    + (f" HR {w.avg_hr}" if w.avg_hr is not None else "")
                    + (f" — their words: {w.user_note}" if w.user_note else "") for w in done) or "nothing recorded"
                lines.append(f"{day.strftime('%a %-d %b')}: {meant}; {did}")
            day += timedelta(days=1)
        totals = "; ".join(f"{t.sport}: {t.sessions} session(s)" + (f", {t.distance_km:g}km" if t.distance_km is not None else "")
                           + (f", {t.minutes:g}min" if t.minutes is not None else "") for t in book.totals)
        return "\n".join(lines + [f"Totals {first.isoformat()} to {last.isoformat()}: {totals or 'nothing recorded'}"])

    def _finished_week_unreviewed(self, user_id: UUID, today: date, *, proposed: list[str]) -> tuple[date, date] | None:
        """The stored week's span when it has wholly passed, the proposal lies
        beyond it, and no review covers it. None otherwise."""
        stored = sorted(str(x.get("date")) for x in self.week_sessions(user_id) if x.get("date"))
        if not stored:
            return None
        first, last = date.fromisoformat(stored[0]), date.fromisoformat(stored[-1])
        if last >= today or proposed[0] <= last.isoformat():
            return None                                   # still running, or a change inside it
        for review in self._repo.reviews(user_id, limit=_DECISIONS_SHOWN * 4):
            if review.first_day <= first and review.last_day >= last:
                return None
        return first, last

    def _planned_between(self, user_id: UUID, first: date, last: date) -> dict[str, dict]:
        """What was PLANNED for each day of a stretch: the latest agreed version
        of that day across every approved week (revisions included), so a week
        replaced since is still the week that was agreed for those days. Days no
        approval covers fall back to the stored week (a seeded plan)."""
        planned: dict[str, dict] = {}
        for agreed in self._repo.agreed_proposals(user_id, limit=_AGREED_WEEKS_READ):
            if agreed.kind != "week":
                continue
            for session in agreed.plan.get("week") or []:
                day = str(session.get("date") if isinstance(session, dict) else "")
                if day and first.isoformat() <= day <= last.isoformat() and day not in planned:
                    planned[day] = session
        for session in self.week_sessions(user_id):
            day = str(session.get("date") or "")
            if day and first.isoformat() <= day <= last.isoformat() and day not in planned:
                planned[day] = session
        return planned

    def reviews(self, user_id: UUID, *, limit: int = _DECISIONS_SHOWN) -> list[CoachingReview]:
        return self._repo.reviews(user_id, limit=limit)

    def decisions(self, user_id: UUID, *, limit: int = _DECISIONS_SHOWN) -> tuple[list[PlanProposal], list[PlanProposal], list[CoachingReview]]:
        """What they agreed and what was concluded: agreed weeks with their
        reasoning, agreed directions, reviews — newest first, each to a limit."""
        agreed = self._repo.agreed_proposals(user_id, limit=limit * 2)
        weeks = [p for p in agreed if p.kind == "week"][:limit]
        directions = [p for p in agreed if p.kind == "direction"][:limit]
        return weeks, directions, self._repo.reviews(user_id, limit=limit)

    # -- what the coach still needs to know -------------------------------------

    @staticmethod
    def question_text(need: str, why: str) -> tuple[str, str]:
        """What a question may be held as — checked without writing, so a batch
        can be refused whole before any of it is kept."""
        need_text, why_text = _capped("need", need, _QUESTION_WORDS), _capped("why", why, _QUESTION_WORDS)
        if need_text is None or why_text is None:
            raise ValueError("a question needs what is needed, and why it matters")
        return need_text, why_text

    def hold_question(self, user_id: UUID, *, need: str, why: str, now: datetime,
                      asked: bool = False) -> CoachQuestion:
        need_text, why_text = self.question_text(need, why)
        today = now.astimezone(self._tz).date()
        return self._repo.save_question(CoachQuestion(
            id=uuid4(), user_id=user_id, need=need_text, why=why_text, status="asked" if asked else "open",
            created_at=now, updated_at=now, asked_on=today if asked else None))

    def question(self, user_id: UUID, question_id: UUID) -> CoachQuestion | None:
        return self._repo.get_question(user_id, question_id)

    def questions(self, user_id: UUID, *, live_only: bool = True) -> list[CoachQuestion]:
        return self._repo.questions(user_id, live_only=live_only)

    def move_question(self, user_id: UUID, question_id: UUID, *, status: str, now: datetime,
                      resolution: str | None = None, until: date | None = None,
                      topic: str | None = None, basis: str = "said",
                      source: str | None = None) -> tuple[CoachQuestion, AthleteEntry | None]:
        """asked / answered / deferred / dropped / open. An answer is their
        words read by the coach — a 'said' entry — or, when the record settled
        it rather than they did, a 'read' entry with its source: the provenance
        is never their words when it wasn't. Linked, and the question resolved,
        in ONE transaction. The same answer again changes nothing (a retry). A
        different answer supersedes the earlier one, with why: never two live."""
        found = self._repo.get_question(user_id, question_id)
        if found is None:
            raise NoSuchQuestion(str(question_id))
        if status not in ("open", "asked", "answered", "deferred", "dropped"):
            raise ValueError("status must be open, asked, answered, deferred or dropped")
        today = now.astimezone(self._tz).date()
        said = _capped("resolution", resolution, _ENTRY_WORDS)
        if status == "deferred" and until is None:
            raise ValueError("deferred needs until — the day to raise it again")
        if status != "answered":
            moved = CoachQuestion(
                id=found.id, user_id=user_id, need=found.need, why=found.why, status=status,
                created_at=found.created_at, updated_at=now,
                asked_on=today if status == "asked" else found.asked_on,
                until=until if status == "deferred" else None,
                resolution=said if status in ("deferred", "dropped") else None,
                entry_id=found.entry_id)
            return self._repo.save_question(moved), None
        if said is None:
            raise ValueError("answered needs resolution — their answer, as you read it")
        if basis not in ("said", "read"):
            raise ValueError("an answer is said (their words) or read (settled by a record, with source)")
        evidence = None
        if basis == "read":
            if not str(source or "").strip():
                raise BadSource("an answer settled by the record names it: source=activity:<id>, health:<date>, entry:<id>")
            evidence = self._evidence_for(user_id, str(source))
        previous = self._repo.get_entry(user_id, found.entry_id) if found.entry_id else None
        if found.status == "answered" and previous is not None and previous.status == "live" and previous.text == said:
            return found, previous                                  # the same answer again: nothing to do
        # No topic given: the question's need, cut to a label. The whole need stays on the question.
        label = _capped("topic", topic, _TOPIC_WORDS) or " ".join(found.need.split()[:_TOPIC_WORDS])
        replaces = previous.id if previous is not None and previous.status == "live" else None
        entry = AthleteEntry(
            id=uuid4(), user_id=user_id, basis=basis, topic=label, text=said, noted_on=today, created_at=now,
            source=str(source).strip() if basis == "read" else None, evidence=evidence,
            supersedes=replaces, because="they answered again" if replaces else None)
        moved = CoachQuestion(
            id=found.id, user_id=user_id, need=found.need, why=found.why, status="answered",
            created_at=found.created_at, updated_at=now, asked_on=found.asked_on, until=None,
            resolution=said, entry_id=entry.id)
        self._repo.answer_question(moved, entry)
        self._project_plan(user_id)
        return moved, self._repo.get_entry(user_id, entry.id) or entry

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
        since = today - timedelta(days=_DAYS_OF_BACKGROUND - 1)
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
            for d in (today - timedelta(days=i) for i in range(_DAYS_OF_BACKGROUND))
            if d in planned or d in done
        )
        first_week = monday - timedelta(weeks=_WEEKS_OF_BACKGROUND)
        return Background(
            today=today, begins=begins, days=days,
            weeks=by_week([w for w in every if w.ran_on >= first_week], max(first_week, begins), today),
            months=by_month(every, far, today),
            awaiting=tuple((note, len(fits)) for note, fits in self.held_words(user_id)),
            marks=self.marks(user_id, now=now),
        )

    def week_against_record(self, user_id: UUID, week: list, *, now: datetime) -> str | None:
        """One line of Python's facts under a proposed week: how many runs it
        holds, beside the longest run, the biggest week and the last four
        weeks on record. None when there is no record."""
        marks = self.marks(user_id, now=now)
        if marks is None or marks.longest is None:
            return None
        runs = sum(1 for s in week if isinstance(s, dict) and str(s.get("type", "")).lower() in _RUN_TYPES)
        parts = [f"this week {runs} run{'s' if runs != 1 else ''}",
                 f"longest run on record {marks.longest.distance_km:g}km ({marks.longest.ran_on.strftime('%-d %b')})"]
        if marks.best_week is not None:
            t = next(t for t in marks.best_week.sports if t.distance_km is not None)
            parts.append(f"biggest week {t.sessions} runs {t.distance_km:g}km (w/c {marks.best_week.monday.strftime('%-d %b')})")
        if marks.recent_weeks:
            counts = [next((t.sessions for t in wk.sports if "run" in t.sport.lower()), 0) for wk in marks.recent_weeks]
            parts.append("last four weeks " + ", ".join(str(c) for c in counts) + " runs")
        if marks.longest_recent is not None:
            parts.append(f"longest lately {marks.longest_recent.distance_km:g}km")
        return "; ".join(parts)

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
            raise RuntimeError("Garmin isn't set up. Connect it with /garmin_setup first.")
        workout = build_garmin_workout(spec)               # raises WorkoutSpecError
        name = str(workout.get("workoutName") or "workout")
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

        old_copy_left = False
        if previous and previous != workout_id:
            try:
                self._garmin_push.delete_workout(user_id, previous)
            except Exception:
                old_copy_left = True
                _log.warning("push: the previous workout %s could not be removed", previous, exc_info=True)
        return WatchPush(name=name, replaced=bool(previous), old_copy_left=old_copy_left)

    def sync_garmin(self, user_id: UUID, *, now: datetime, days: int = 3) -> dict:
        """Refresh this user's Garmin data: daily health + activities + details
        into the one store (the logbook reads activities directly — there is no
        separate import step since migration 017). One shared path for the
        on-demand tool and the daily background job. Raises RuntimeError only
        if the user isn't connected."""
        if self._garmin_sync is None:
            raise RuntimeError("Garmin isn't set up. Connect it with /garmin_setup first.")
        summary = self._garmin_sync.sync_recent(user_id, days=days)
        end = getattr(summary, "end_date", None)
        # What arrived may be what their words were waiting for.
        try:
            attached = self.attach_held_words(user_id, now=now)
        except Exception:
            _log.warning("sync_garmin: attaching held words failed", exc_info=True)
            attached = []
        # New activities tick off planned sessions in the vault.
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
            raise RuntimeError("Garmin isn't set up. Connect it with /garmin_setup first.")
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
#   {"name": "6x400m intervals",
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
