"""
Training storage — the plan (one row per user) and the logbook view over
garmin_activities. The plan is a JSON doc Claude authors in conversation;
Python only persists it. Typed data, never strings.

The logbook (since migration 017): the watch's record IS the record —
garmin_activities rows — with the user's words in user_note beside it.
Sync upserts never name user_note, so their words are structurally safe.
This repo composes RunLog views from those rows; there is no separate
runs table to drift out of step.
"""
from __future__ import annotations

import logging
from typing import Any, Protocol
from datetime import date, datetime, time, timedelta
from uuid import UUID

from psycopg2.extras import Json, RealDictCursor

from trellis.domain_move_models import (
    AthleteEntry, CoachQuestion, CoachingReview, PendingNote, PlanProposal, RunLog, TrainingPlan,
)

_log = logging.getLogger(__name__)


class TrainingRepository(Protocol):
    def get(self, user_id: UUID) -> TrainingPlan | None: ...
    def upsert(self, record: TrainingPlan) -> TrainingPlan: ...
    def recent_runs(self, user_id: UUID, *, limit: int) -> list[RunLog]: ...
    def recent_workouts(self, user_id: UUID, *, limit: int) -> list[RunLog]: ...
    def workouts_between(self, user_id: UUID, first: date, last: date, *, limit: int) -> list[RunLog]: ...
    def first_workout_day(self, user_id: UUID) -> date | None: ...
    def hold_note(self, note: PendingNote) -> PendingNote: ...
    def held_notes(self, user_id: UUID) -> list[PendingNote]: ...
    def attach_note(self, note: PendingNote, activity_id: str, at: datetime) -> bool: ...
    def set_user_note(self, user_id: UUID, activity_id: str, note: str) -> bool: ...
    def append_words(self, user_id: UUID, activity_id: str, words: str) -> str | None: ...
    def get_watch_push(self, user_id: UUID, on_date: date, name: str) -> str | None: ...
    def record_watch_push(self, user_id: UUID, on_date: date, name: str, workout_id: str) -> None: ...
    def save_proposal(self, proposal: PlanProposal) -> PlanProposal: ...
    def open_proposal(self, user_id: UUID) -> PlanProposal | None: ...
    def open_proposals(self, user_id: UUID) -> list[PlanProposal]: ...
    def get_proposal(self, user_id: UUID, proposal_id: UUID) -> PlanProposal | None: ...
    def resolve_proposal(self, proposal_id: UUID, status: str, at: datetime) -> bool: ...
    def mark_proposal_delivered(self, proposal_id: UUID, at: datetime) -> None: ...
    def store_agreed(self, proposal_id: UUID, record: TrainingPlan, at: datetime) -> bool: ...
    # the athlete record
    def save_entry(self, entry: AthleteEntry) -> AthleteEntry: ...
    def get_entry(self, user_id: UUID, entry_id: UUID) -> AthleteEntry | None: ...
    def entries(self, user_id: UUID, *, live_only: bool) -> list[AthleteEntry]: ...
    def resolve_entry(self, user_id: UUID, entry_id: UUID, status: str, because: str | None, at: datetime) -> bool: ...
    # what the coach still needs to know
    def save_question(self, question: CoachQuestion) -> CoachQuestion: ...
    def answer_question(self, question: CoachQuestion, entry: AthleteEntry) -> None: ...
    def get_question(self, user_id: UUID, question_id: UUID) -> CoachQuestion | None: ...
    def questions(self, user_id: UUID, *, live_only: bool) -> list[CoachQuestion]: ...
    def record_summary(self, user_id: UUID, source: str) -> str | None: ...
    def source_reached(self, user_id: UUID, url: str, *, since: datetime) -> str | None: ...
    # the learning record
    def save_review(self, review: CoachingReview) -> CoachingReview: ...
    def reviews(self, user_id: UUID, *, limit: int) -> list[CoachingReview]: ...
    def agreed_proposals(self, user_id: UUID, *, limit: int) -> list[PlanProposal]: ...


_ACTIVITY_COLS = (
    "SELECT id, user_id, activity_id, name, activity_type, "
    "start_time_epoch_seconds, distance_meters, average_heart_rate, "
    "maximum_heart_rate, elevation_gain_meters, "
    "duration_milliseconds, user_note, updated_at FROM garmin_activities"
)


# Their words are added to the note AS IT IS NOW, in the database. A write
# worked out from a copy read earlier replaced what had landed in between.
_APPEND_WORDS = (
    "UPDATE garmin_activities SET updated_at = NOW(), user_note = CASE"
    "   WHEN COALESCE(user_note, '') = '' THEN %s"
    "   WHEN POSITION(LOWER(%s) IN LOWER(user_note)) > 0 THEN user_note"
    "   ELSE user_note || ' — ' || %s END"
    " WHERE user_id = %s AND activity_id = %s RETURNING user_note"
)


class PostgresMoveRepository:
    def __init__(self, database: Any, tz: Any = None) -> None:
        from zoneinfo import ZoneInfo
        self._db = database
        self._tz = tz or ZoneInfo("UTC")

    def get(self, user_id: UUID) -> TrainingPlan | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM training_plan WHERE user_id = %s", (user_id,))
                row = cur.fetchone()
                return _row(row) if row else None

    def upsert(self, record: TrainingPlan) -> TrainingPlan:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                _upsert_plan(cur, record)
        return record

    def store_agreed(self, proposal_id: UUID, record: TrainingPlan, at: datetime) -> bool:
        """The proposal's resolution and the plan it becomes, in ONE transaction.
        Claimed first in a separate commit, a failed plan write left a proposal
        marked agreed that had never been stored — and its button refusing to try
        again. False = it was no longer open (a second press, a replacement):
        nothing is written. An error rolls both back; the proposal stays open."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE plan_proposals SET status = 'agreed', resolved_at = %s WHERE id = %s AND status = 'open'",
                            (at, proposal_id))
                if cur.rowcount != 1:
                    return False
                _upsert_plan(cur, record)
        return True

    def recent_runs(self, user_id: UUID, *, limit: int) -> list[RunLog]:
        """Runs only — feeds baseline math, plan ticks, and run reviews."""
        return self._recent(user_id, limit=limit, runs_only=True)

    def recent_workouts(self, user_id: UUID, *, limit: int) -> list[RunLog]:
        """Every sport the watch recorded — the whole-body logbook."""
        return self._recent(user_id, limit=limit, runs_only=False)

    def workouts_between(self, user_id: UUID, first: date, last: date, *, limit: int) -> list[RunLog]:
        """Every sport recorded from `first` to `last`, both days included,
        newest first. The days are the USER's — cut on the same clock that
        dates each row, so a late-night run stays on the day it was run."""
        return self._recent(user_id, limit=limit, runs_only=False, days=(first, last))

    def _recent(
        self, user_id: UUID, *, limit: int, runs_only: bool,
        days: tuple[date, date] | None = None,
    ) -> list[RunLog]:
        type_filter = " AND activity_type ILIKE '%%run%%'" if runs_only else ""
        span, bounds = "", ()
        if days is not None:
            span = " AND start_time_epoch_seconds >= %s AND start_time_epoch_seconds < %s"
            bounds = (_day_starts(days[0], self._tz), _day_starts(days[1] + timedelta(days=1), self._tz))
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"{_ACTIVITY_COLS} WHERE user_id = %s AND start_time_epoch_seconds IS NOT NULL{type_filter}{span}"
                    " ORDER BY start_time_epoch_seconds DESC NULLS LAST LIMIT %s",
                    (user_id, *bounds, limit),
                )
                return [_run_row(r, self._tz) for r in cur.fetchall()]

    def first_workout_day(self, user_id: UUID) -> date | None:
        """Where the record begins, on the user's clock. None: nothing recorded."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MIN(start_time_epoch_seconds) FROM garmin_activities"
                    " WHERE user_id = %s AND start_time_epoch_seconds IS NOT NULL",
                    (user_id,),
                )
                (epoch,) = cur.fetchone()
                return datetime.fromtimestamp(epoch, tz=self._tz).date() if epoch else None

    def hold_note(self, note: PendingNote) -> PendingNote:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO pending_workout_notes (id, user_id, on_date, sport, words, said_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s)",
                    (note.id, note.user_id, note.on_date, note.sport, note.words, note.said_at),
                )
        return note

    def held_notes(self, user_id: UUID) -> list[PendingNote]:
        """Still awaiting an activity, oldest first."""
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT id, user_id, on_date, sport, words, said_at FROM pending_workout_notes"
                    " WHERE user_id = %s AND attached_at IS NULL ORDER BY said_at",
                    (user_id,),
                )
                return [PendingNote(**row) for row in cur.fetchall()]

    def attach_note(self, note: PendingNote, activity_id: str, at: datetime) -> bool:
        """Their waiting words onto one activity, and the note resolved — ONE
        transaction. Appended in the database to what is there NOW, so two
        notes for one run both land. False: already attached; nothing written."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE pending_workout_notes SET activity_id = %s, attached_at = %s"
                    " WHERE id = %s AND attached_at IS NULL",
                    (activity_id, at, note.id),
                )
                if cur.rowcount != 1:
                    return False
                cur.execute(_APPEND_WORDS, (note.words, note.words, note.words, note.user_id, activity_id))
                if cur.rowcount != 1:
                    raise LookupError(f"no activity {activity_id} to attach to")      # rolls the claim back
        return True

    def append_words(self, user_id: UUID, activity_id: str, words: str) -> str | None:
        """Their words added to the note as it is now. Words already in it are
        not added twice. Returns the note as it now reads; None: no such activity."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(_APPEND_WORDS, (words, words, words, user_id, activity_id))
                row = cur.fetchone()
                return row[0] if row else None

    def set_user_note(self, user_id: UUID, activity_id: str, note: str) -> bool:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE garmin_activities SET user_note = %s, updated_at = NOW()"
                    " WHERE user_id = %s AND activity_id = %s",
                    (note, user_id, activity_id),
                )
                return cur.rowcount > 0

    def save_proposal(self, proposal: PlanProposal) -> PlanProposal:
        """The new proposal and the retirement of the one OF ITS KIND it
        replaces, together: never two open of a kind. A week waiting is not
        touched by a new agreement, nor an agreement by a new week."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE plan_proposals SET status = 'superseded', resolved_at = %s"
                    " WHERE user_id = %s AND status = 'open' AND kind = %s",
                    (proposal.created_at, proposal.user_id, proposal.kind),
                )
                cur.execute(
                    "INSERT INTO plan_proposals (id, user_id, plan, replace_week, status, created_at, kind, reasoning)"
                    " VALUES (%s, %s, %s, %s, 'open', %s, %s, %s)",
                    (proposal.id, proposal.user_id, Json(proposal.plan), proposal.replace_week,
                     proposal.created_at, proposal.kind, proposal.reasoning),
                )
        return proposal

    def open_proposals(self, user_id: UUID) -> list[PlanProposal]:
        """Everything waiting for their answer: at most one of each kind."""
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM plan_proposals WHERE user_id = %s AND status = 'open'"
                            " ORDER BY created_at, kind DESC", (user_id,))
                return [_proposal(row) for row in cur.fetchall()]

    def open_proposal(self, user_id: UUID) -> PlanProposal | None:
        """The one put to them last."""
        waiting = self.open_proposals(user_id)
        return waiting[-1] if waiting else None

    def get_proposal(self, user_id: UUID, proposal_id: UUID) -> PlanProposal | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM plan_proposals WHERE user_id = %s AND id = %s", (user_id, proposal_id))
                row = cur.fetchone()
                return _proposal(row) if row else None

    def resolve_proposal(self, proposal_id: UUID, status: str, at: datetime) -> bool:
        """Only an OPEN proposal can be resolved, and only once: two presses of
        the same button, or a press racing a replacement, leave one winner."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE plan_proposals SET status = %s, resolved_at = %s WHERE id = %s AND status = 'open'",
                            (status, at, proposal_id))
                return cur.rowcount == 1

    def mark_proposal_delivered(self, proposal_id: UUID, at: datetime) -> None:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE plan_proposals SET delivered_at = %s WHERE id = %s", (at, proposal_id))

    # -- the athlete record --------------------------------------------------

    def save_entry(self, entry: AthleteEntry) -> AthleteEntry:
        """A new entry, and — when it supersedes one — that one's retirement,
        in ONE transaction: the old belief is never gone without its replacement
        on record, nor two live at once."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                if entry.supersedes is not None:
                    cur.execute(
                        "UPDATE athlete_entries SET status = 'superseded', because = %s, resolved_at = %s"
                        " WHERE id = %s AND user_id = %s AND status = 'live'",
                        (entry.because, entry.created_at, entry.supersedes, entry.user_id))
                    if cur.rowcount != 1:
                        raise LookupError(f"entry {entry.supersedes} is not live")
                cur.execute(
                    "INSERT INTO athlete_entries (id, user_id, basis, topic, text, source, noted_on, status,"
                    " supersedes, because, created_at, evidence)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, 'live', %s, NULL, %s, %s)",
                    (entry.id, entry.user_id, entry.basis, entry.topic, entry.text, entry.source,
                     entry.noted_on, entry.supersedes, entry.created_at, entry.evidence))
        return entry

    def get_entry(self, user_id: UUID, entry_id: UUID) -> AthleteEntry | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM athlete_entries WHERE user_id = %s AND id = %s", (user_id, entry_id))
                row = cur.fetchone()
                return _entry(row) if row else None

    def entries(self, user_id: UUID, *, live_only: bool) -> list[AthleteEntry]:
        """Newest first. live_only=False includes what was superseded or retired."""
        where = " AND status = 'live'" if live_only else ""
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(f"SELECT * FROM athlete_entries WHERE user_id = %s{where}"
                            " ORDER BY noted_on DESC, created_at DESC", (user_id,))
                return [_entry(row) for row in cur.fetchall()]

    def resolve_entry(self, user_id: UUID, entry_id: UUID, status: str, because: str | None, at: datetime) -> bool:
        """Only a LIVE entry can be retired, once."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE athlete_entries SET status = %s, because = %s, resolved_at = %s"
                            " WHERE id = %s AND user_id = %s AND status = 'live'",
                            (status, because, at, entry_id, user_id))
                return cur.rowcount == 1

    # -- what the coach still needs to know ------------------------------------

    def save_question(self, question: CoachQuestion) -> CoachQuestion:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO coach_questions (id, user_id, need, why, status, asked_on, until, resolution,"
                    " entry_id, created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status, asked_on = EXCLUDED.asked_on,"
                    " until = EXCLUDED.until, resolution = EXCLUDED.resolution, entry_id = EXCLUDED.entry_id,"
                    " updated_at = EXCLUDED.updated_at",
                    (question.id, question.user_id, question.need, question.why, question.status,
                     question.asked_on, question.until, question.resolution, question.entry_id,
                     question.created_at, question.updated_at))
        return question

    def answer_question(self, question: CoachQuestion, entry: AthleteEntry) -> None:
        """The answer as an entry, the earlier answer's retirement when there
        was one, and the question's resolution — ONE transaction. An error
        leaves the question as it was and no entry behind."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                if entry.supersedes is not None:
                    cur.execute(
                        "UPDATE athlete_entries SET status = 'superseded', because = %s, resolved_at = %s"
                        " WHERE id = %s AND user_id = %s AND status = 'live'",
                        (entry.because, entry.created_at, entry.supersedes, entry.user_id))
                    if cur.rowcount != 1:
                        raise LookupError(f"entry {entry.supersedes} is not live")
                cur.execute(
                    "INSERT INTO athlete_entries (id, user_id, basis, topic, text, source, noted_on, status,"
                    " supersedes, because, created_at, evidence)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, 'live', %s, NULL, %s, %s)",
                    (entry.id, entry.user_id, entry.basis, entry.topic, entry.text, entry.source,
                     entry.noted_on, entry.supersedes, entry.created_at, entry.evidence))
                cur.execute(
                    "UPDATE coach_questions SET status = 'answered', resolution = %s, entry_id = %s, until = NULL,"
                    " updated_at = %s WHERE id = %s AND user_id = %s",
                    (question.resolution, entry.id, question.updated_at, question.id, question.user_id))
                if cur.rowcount != 1:
                    raise LookupError(f"question {question.id} not found")

    def get_question(self, user_id: UUID, question_id: UUID) -> CoachQuestion | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM coach_questions WHERE user_id = %s AND id = %s", (user_id, question_id))
                row = cur.fetchone()
                return _question(row) if row else None

    def questions(self, user_id: UUID, *, live_only: bool) -> list[CoachQuestion]:
        """Oldest first — the longest-standing gap is raised first."""
        where = " AND status IN ('open', 'asked', 'deferred')" if live_only else ""
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(f"SELECT * FROM coach_questions WHERE user_id = %s{where} ORDER BY created_at",
                            (user_id,))
                return [_question(row) for row in cur.fetchall()]

    def record_summary(self, user_id: UUID, source: str) -> str | None:
        """What the record a source names says, in Python's words — the
        evidence an entry rests on, as it stood. None when nothing is held:
        activity:<id>, health:<YYYY-MM-DD>, goal:<uuid>, entry:<uuid>."""
        kind, _, ref = source.partition(":")
        ref = ref.strip()
        if not ref:
            return None
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                if kind == "activity":
                    cur.execute(f"{_ACTIVITY_COLS} WHERE user_id = %s AND activity_id = %s", (user_id, ref))
                    row = cur.fetchone()
                    if not row:
                        return None
                    w = _run_row(row, self._tz)
                    head = f"{w.ran_on.isoformat() if w.ran_on else 'undated'} {w.name or w.activity_type or 'activity'}"
                    bits = []
                    if w.distance_km is not None:
                        bits.append(f"{w.distance_km:g}km")
                    if w.duration_min is not None:
                        bits.append(f"{w.duration_min:g}min")
                    if w.avg_hr is not None:
                        bits.append(f"avg HR {w.avg_hr}")
                    if w.user_note:
                        bits.append(f"their words: {w.user_note[:120]}")
                    return head + (": " + ", ".join(bits) if bits else "")
                if kind == "health":
                    try:
                        day = date.fromisoformat(ref)
                    except ValueError:
                        return None
                    cur.execute("SELECT resting_heart_rate, sleep_duration_minutes, sleep_score, hrv_last_night,"
                                " body_battery_maximum FROM garmin_daily_health WHERE user_id = %s AND observed_on = %s",
                                (user_id, day))
                    row = cur.fetchone()
                    if not row:
                        return None
                    bits = []
                    for key, label in (("sleep_score", "sleep score"), ("sleep_duration_minutes", "sleep min"),
                                       ("hrv_last_night", "HRV"), ("resting_heart_rate", "RHR"),
                                       ("body_battery_maximum", "body battery max")):
                        if row.get(key) is not None:
                            bits.append(f"{label} {float(row[key]):g}")
                    return f"{day.isoformat()} health: " + (", ".join(bits) if bits else "no readings")
                if kind == "goal":
                    try:
                        goal_id = UUID(ref)
                    except ValueError:
                        return None
                    cur.execute("SELECT title, target_date FROM goals WHERE user_id = %s AND id = %s", (user_id, goal_id))
                    row = cur.fetchone()
                    if not row:
                        return None
                    return f"goal: {row['title']}" + (f", {row['target_date'].isoformat()}" if row.get("target_date") else "")
                if kind == "entry":
                    try:
                        entry_id = UUID(ref)
                    except ValueError:
                        return None
                    cur.execute("SELECT basis, topic, text, noted_on, status FROM athlete_entries"
                                " WHERE user_id = %s AND id = %s", (user_id, entry_id))
                    row = cur.fetchone()
                    if not row:
                        return None
                    state = "" if row["status"] == "live" else f" {row['status']}"
                    return f"[{row['basis']} {row['noted_on'].isoformat()}{state}] {row['topic']}: {row['text']}"
        return None

    def source_reached(self, user_id: UUID, url: str, *, since: datetime) -> str | None:
        """How much of a source web_search read= actually returned for them
        since the time given — 'full text', 'abstract only', 'page text', … —
        taken from the action log's own summary of that read. None when it was
        never read, or the read came back NOT READ: a call that ran is not a
        source that was reached."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT summary FROM action_log WHERE user_id = %s AND tool = 'web_search'"
                            " AND status = 'succeeded' AND input->>'read' = %s AND started_at >= %s"
                            " ORDER BY started_at DESC", (user_id, url, since))
                for (summary,) in cur.fetchall():
                    reached = _basis_of(summary or "")
                    if reached:
                        return reached
        return None

    def save_review(self, review: CoachingReview) -> CoachingReview:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO coaching_reviews (id, user_id, first_day, last_day, intended, record, experienced,"
                    " supports, contradicts, uncertain, decision, created_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (review.id, review.user_id, review.first_day, review.last_day, review.intended, review.record,
                     review.experienced, review.supports, review.contradicts, review.uncertain, review.decision,
                     review.created_at))
        return review

    def reviews(self, user_id: UUID, *, limit: int) -> list[CoachingReview]:
        """Newest first."""
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM coaching_reviews WHERE user_id = %s ORDER BY last_day DESC, created_at DESC"
                            " LIMIT %s", (user_id, limit))
                return [_review(row) for row in cur.fetchall()]

    def agreed_proposals(self, user_id: UUID, *, limit: int) -> list[PlanProposal]:
        """What they pressed Store on, newest first — weeks and directions."""
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM plan_proposals WHERE user_id = %s AND status = 'agreed'"
                            " ORDER BY resolved_at DESC NULLS LAST, created_at DESC LIMIT %s", (user_id, limit))
                return [_proposal(row) for row in cur.fetchall()]

    def get_watch_push(self, user_id: UUID, on_date: date, name: str) -> str | None:
        """The Garmin workout id Trellis last pushed for this date and name."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT workout_id FROM watch_pushes WHERE user_id = %s AND on_date = %s AND name = %s",
                    (user_id, on_date, name),
                )
                row = cur.fetchone()
                return row[0] if row else None

    def record_watch_push(self, user_id: UUID, on_date: date, name: str, workout_id: str) -> None:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO watch_pushes (user_id, on_date, name, workout_id)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (user_id, on_date, name)
                    DO UPDATE SET workout_id = EXCLUDED.workout_id, pushed_at = NOW()
                    """,
                    (user_id, on_date, name, workout_id),
                )


def _upsert_plan(cur, record: TrainingPlan) -> None:
    cur.execute(
        """
        INSERT INTO training_plan (user_id, goal_id, baseline, plan, updated_at)
        VALUES (%s, %s, %s, %s, NOW())
        ON CONFLICT (user_id) DO UPDATE SET
            goal_id = EXCLUDED.goal_id,
            baseline = EXCLUDED.baseline,
            plan = EXCLUDED.plan,
            updated_at = NOW()
        """,
        (record.user_id, record.goal_id, record.baseline, Json(record.plan)),
    )


def _proposal(row: dict) -> PlanProposal:
    return PlanProposal(
        id=row["id"], user_id=row["user_id"], plan=row["plan"] or {}, replace_week=bool(row["replace_week"]),
        status=row["status"], created_at=row["created_at"], delivered_at=row.get("delivered_at"),
        resolved_at=row.get("resolved_at"), kind=row.get("kind") or "week", reasoning=row.get("reasoning"),
    )


def _basis_of(summary: str) -> str | None:
    """'SOURCE TEXT — FULL TEXT — title — url' -> 'full text'. Anything else
    (NOT READ, a listing, a missing part) is not a reached source."""
    head = summary.strip()
    if not head.startswith("SOURCE TEXT — "):
        return None
    parts = head.split(" — ")
    return parts[1].strip().lower() if len(parts) > 1 and parts[1].strip() else None


def _entry(row: dict) -> AthleteEntry:
    return AthleteEntry(
        id=row["id"], user_id=row["user_id"], basis=row["basis"], topic=row["topic"], text=row["text"],
        noted_on=row["noted_on"], created_at=row["created_at"], source=row.get("source"),
        status=row.get("status") or "live", supersedes=row.get("supersedes"), because=row.get("because"),
        resolved_at=row.get("resolved_at"), evidence=row.get("evidence"),
    )


def _review(row: dict) -> CoachingReview:
    return CoachingReview(
        id=row["id"], user_id=row["user_id"], first_day=row["first_day"], last_day=row["last_day"],
        intended=row["intended"], record=row["record"], decision=row["decision"], created_at=row["created_at"],
        experienced=row.get("experienced"), supports=row.get("supports"), contradicts=row.get("contradicts"),
        uncertain=row.get("uncertain"),
    )


def _question(row: dict) -> CoachQuestion:
    return CoachQuestion(
        id=row["id"], user_id=row["user_id"], need=row["need"], why=row["why"], status=row["status"],
        created_at=row["created_at"], updated_at=row["updated_at"], asked_on=row.get("asked_on"),
        until=row.get("until"), resolution=row.get("resolution"), entry_id=row.get("entry_id"),
    )


def _row(row: dict) -> TrainingPlan:
    return TrainingPlan(
        user_id=row["user_id"],
        goal_id=row.get("goal_id"),
        baseline=row.get("baseline"),
        plan=row.get("plan") or {},
        updated_at=row["updated_at"],
    )


def _day_starts(day: date, tz) -> int:
    """The epoch second a calendar day begins, on the user's clock."""
    return int(datetime.combine(day, time.min, tzinfo=tz).timestamp())


def _run_row(row: dict, tz) -> RunLog:
    """A logbook view over an activity row: note = the Garmin name plus the
    user's words, exactly the shape every consumer has always read. Dates are
    the USER's local date — a 00:30 run belongs to that day, not UTC's."""
    epoch = row.get("start_time_epoch_seconds")
    ran_on = datetime.fromtimestamp(epoch, tz=tz).date() if epoch else None
    note = (row.get("name") or "").strip()
    if row.get("average_heart_rate"):
        note += f" (avg HR {row['average_heart_rate']})"
    if row.get("user_note"):
        note = f"{note} — {row['user_note']}" if note else row["user_note"]
    # numeric columns arrive as Decimal — cast before any float math downstream
    meters = float(row["distance_meters"]) if row.get("distance_meters") else None
    return RunLog(
        id=row["id"],
        user_id=row.get("user_id"),
        ran_on=ran_on,
        note=note,
        distance_km=round(meters / 1000, 2) if meters else None,
        garmin_activity_id=row.get("activity_id"),
        created_at=row.get("updated_at"),
        activity_type=row.get("activity_type"),
        user_note=row.get("user_note"),
        name=row.get("name"),
        duration_min=(
            round(float(row["duration_milliseconds"]) / 60000, 1)
            if row.get("duration_milliseconds") else None
        ),
        avg_hr=row.get("average_heart_rate"),
        max_hr=row.get("maximum_heart_rate"),
        climb_m=(
            float(row["elevation_gain_meters"])
            if row.get("elevation_gain_meters") is not None else None
        ),
        started_at=datetime.fromtimestamp(epoch, tz=tz) if epoch else None,
    )
