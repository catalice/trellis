"""
Training model — one lean record per user. The coach (Claude) reads the goal +
baseline + real calendar and authors the plan JSON in conversation; this only
carries it. No enums, no session/plan-status machinery — that judgment is Claude's.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID


@dataclass(frozen=True)
class TrainingPlan:
    user_id: UUID
    goal_id: UUID | None
    baseline: str | None
    plan: dict[str, Any]          # Claude-authored: {"arc": "...", "week": [{date,type,detail}, ...]}
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class PlanProposal:
    """A plan change Trellis proposed, held until the person answers it. What
    gets stored on their yes is THIS week — never one re-composed afterwards."""
    id: UUID
    user_id: UUID
    plan: dict[str, Any]          # same shape as TrainingPlan.plan
    replace_week: bool
    status: str                   # open | agreed | superseded | withdrawn
    created_at: datetime
    delivered_at: datetime | None = None   # reached them with its buttons
    resolved_at: datetime | None = None
    kind: str = "week"                     # week | direction — each waits for its own answer
    reasoning: str | None = None           # week: why this week, as the card shows it


@dataclass(frozen=True)
class AthleteEntry:
    """One thing the coach holds about the athlete, and how it knows it.
    basis: said (their words) | read (a record, named in source) | hypothesis
    (the coach's reading) | unknown (kept from before provenance was recorded).
    Never edited: superseded by a newer entry, or retired, each with why."""
    id: UUID
    user_id: UUID
    basis: str
    topic: str
    text: str
    noted_on: date
    created_at: datetime
    source: str | None = None
    status: str = "live"                  # live | superseded | retired
    supersedes: UUID | None = None
    because: str | None = None
    resolved_at: datetime | None = None
    evidence: str | None = None           # Python's summary of what source names, at the time


@dataclass(frozen=True)
class RunLog:
    """A logbook view over a recorded activity (since migration 017 these are
    garmin_activities rows — the watch's record IS the record). note composes
    the Garmin name with the user's words; user_note is their words alone."""
    id: UUID
    user_id: UUID
    ran_on: date
    note: str                     # "Long Run (avg HR 152) — felt strong"
    distance_km: float | None = None
    garmin_activity_id: str | None = None   # the activity's real identity
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    activity_type: str | None = None        # running / strength_training / hiit / ...
    user_note: str | None = None            # the user's layer, sync can't touch it
    name: str | None = None                 # the Garmin name alone
    duration_min: float | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    climb_m: float | None = None            # elevation gained; None when not recorded
    started_at: datetime | None = None


@dataclass(frozen=True)
class PendingNote:
    """Their words for a workout the watch has not delivered yet."""
    id: UUID
    user_id: UUID
    on_date: date
    words: str
    said_at: datetime
    sport: str | None = None


@dataclass(frozen=True)
class SportTotal:
    """One sport's sessions added up. A session with no reading is left out of
    that figure, never counted as zero — and the heart rate says how many
    sessions it rests on."""
    sport: str                    # as the watch names it: running, strength_training, ...
    sessions: int
    minutes: float | None         # over the sessions whose duration is known
    distance_km: float | None     # None when the sport records no distance
    climb_m: float | None
    pace_secs: float | None       # per km, whole-session: total time over total distance
    avg_hr: int | None            # duration-weighted, over the sessions with a heart rate
    hr_known: int                 # how many sessions that average rests on
    longest_km: float | None = None
    longest_minutes: float | None = None


@dataclass(frozen=True)
class WeekTotal:
    """A Monday-anchored week, as much of it as the stretch covers."""
    monday: date
    first_day: date               # the days of this week inside the stretch
    last_day: date
    whole: bool                   # False = the stretch covers only part of this week
    sports: tuple[SportTotal, ...]


@dataclass(frozen=True)
class MonthTotal:
    first_day: date               # the days of this month the record covers
    last_day: date
    whole: bool
    sports: tuple[SportTotal, ...]


@dataclass(frozen=True)
class DayView:
    """One day: what was planned, what the watch recorded. Either may be empty."""
    day: date
    planned: tuple[dict, ...]
    done: tuple[RunLog, ...]


@dataclass(frozen=True)
class Marks:
    """What the record says they have done — capability marks, so the latest
    week is never mistaken for the ceiling. Runs only."""
    longest: RunLog | None                        # the longest run on record
    longest_recent: RunLog | None                 # the longest in the last four weeks
    best_week: WeekTotal | None                   # the week with the most running distance on record
    recent_weeks: tuple[WeekTotal, ...]           # the last four whole weeks before this one


@dataclass(frozen=True)
class Background:
    """What the coach starts from. All of it computed from the record."""
    today: date
    begins: date                                  # the record's first day
    days: tuple[DayView, ...]                     # recent, newest first
    weeks: tuple[WeekTotal, ...]
    months: tuple[MonthTotal, ...]                # newest first
    awaiting: tuple[tuple[PendingNote, int], ...] # their words, and how many activities fit
    marks: Marks | None = None
    weeks_cover: str = ""                         # what the weeks reach back over, in words
    days_cover: str = ""                          # what the days reach back over, in words


@dataclass(frozen=True)
class RunRange:
    """Runs of one kind over a stretch: how many, and the spread of their
    distance and time. A reading nothing recorded is None, never zero."""
    count: int
    km_lo: float | None = None
    km_hi: float | None = None
    min_lo: float | None = None
    min_hi: float | None = None


@dataclass(frozen=True)
class BlockPoint:
    """A stretch of whole weeks read per kind of run — where they are now, or
    where they were at the same point of an earlier build. All Python's."""
    first: date
    last: date
    weeks: int
    week_km_lo: float | None
    week_km_hi: float | None
    easy: RunRange
    hard: RunRange
    long: RunRange
    unlabelled: int                # runs neither name, their words nor the day's kind could place; in the week totals only


@dataclass(frozen=True)
class Gap:
    """Where they are and where the record says they need to be, computed
    every planning turn and never stored (22 Nov 2026: the coach copied its
    own notes; what it was never given was the distance left to cover)."""
    today: date
    race_title: str | None
    race_on: date | None
    weeks_to_race: int | None
    taper_weeks: int | None            # from the agreed destination
    build_weeks_left: int | None       # weeks to the race less the taper
    last_build_monday: date | None
    now: BlockPoint | None
    destination: dict | None           # the agreed direction's destination, with agreed_on and by
    legacy_block: str | None           # a block agreed in an older shape: named, not read
    revisit: date | None = None        # the agreement's look-again date, whatever its shape
    reference_title: str | None = None # the last race on record, if any
    reference_on: date | None = None
    reference_notes: str | None = None
    reference_at_point: BlockPoint | None = None   # the same weeks out from that race
    reference_peak: BlockPoint | None = None       # its biggest running week
    reference_peak_weeks_out: int | None = None


@dataclass(frozen=True)
class Logbook:
    """What was done over a stretch of days: every workout, and the sums over
    ALL of them — a caller that lists fewer still reports the whole."""
    first: date
    last: date
    workouts: tuple[RunLog, ...]  # newest first
    totals: tuple[SportTotal, ...]
    weeks: tuple[WeekTotal, ...]  # newest first; every week of the stretch, empty ones too
