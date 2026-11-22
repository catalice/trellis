from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any
from uuid import UUID

from psycopg2.extras import RealDictCursor

from trellis.domain_focus_models import (
    Capture,
    CaptureType,
    Effort,
    EffortIntensity,
    Goal,
    GoalStatus,
    Reminder,
    Task,
    TaskEnergy,
    TaskEvent,
    TaskKind,
    TaskPriority,
    TaskStatus,
)

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# CaptureRepository — Postgres
# ---------------------------------------------------------------------------

class PostgresCaptureRepository:
    # list_for_effort lives below with the other list methods.
    def __init__(self, database: Any) -> None:
        self._db = database

    def save(self, capture: Capture) -> Capture:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO captures (
                        id, user_id, raw, capture_type, synthesis, summary,
                        effort_id, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        capture.id,
                        capture.user_id,
                        capture.raw,
                        str(capture.capture_type),
                        capture.synthesis,
                        capture.summary,
                        capture.effort_id,
                        capture.created_at,
                    ),
                )
        return capture

    def list_recent(self, user_id: UUID, *, limit: int) -> list[Capture]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM captures
                    WHERE user_id = %s AND archived = false
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (user_id, limit),
                )
                return [_capture(r) for r in cur.fetchall()]

    def count_unassigned_before(self, user_id: UUID, *, before: date) -> int:
        """Unhomed captures OLDER than the inbox window — so 'nothing here' is
        never said about captures that simply weren't looked at."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM captures WHERE user_id = %s AND effort_id IS NULL"
                    " AND archived = false AND created_at::date < %s",
                    (user_id, before),
                )
                return int(cur.fetchone()[0])

    def list_unassigned(self, user_id: UUID, *, since: date) -> list[Capture]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM captures
                    WHERE user_id = %s
                      AND effort_id IS NULL
                      AND archived = false
                      AND created_at::date >= %s
                    ORDER BY created_at ASC
                    """,
                    (user_id, since),
                )
                return [_capture(r) for r in cur.fetchall()]

    def list_for_effort(self, user_id: UUID, effort_id: UUID) -> list[Capture]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT * FROM captures WHERE user_id = %s AND effort_id = %s"
                    " AND archived = false ORDER BY created_at",
                    (user_id, effort_id),
                )
                return [_capture(r) for r in cur.fetchall()]

    def assign_to_effort(self, user_id: UUID, capture_id: UUID, effort_id: UUID | None) -> Capture:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    UPDATE captures SET effort_id = %s
                    WHERE id = %s AND user_id = %s
                    RETURNING *
                    """,
                    (effort_id, capture_id, user_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise LookupError(capture_id)
                return _capture(row)

    def archive(self, capture_id: UUID) -> None:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE captures SET archived = true WHERE id = %s",
                    (capture_id,),
                )

    def get(self, user_id: UUID, capture_id: UUID) -> Capture | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM captures WHERE id = %s AND user_id = %s", (capture_id, user_id))
                row = cur.fetchone()
                return _capture(row) if row else None

    def delete(self, user_id: UUID, capture_id: UUID) -> bool:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM captures WHERE id = %s AND user_id = %s",
                    (capture_id, user_id),
                )
                return cur.rowcount > 0


# ---------------------------------------------------------------------------
# EffortRepository — Postgres
# ---------------------------------------------------------------------------

class PostgresEffortRepository:
    def __init__(self, database: Any) -> None:
        self._db = database

    def save(self, effort: Effort) -> Effort:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO efforts (
                        id, user_id, title, intensity, notes,
                        obsidian_path, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        effort.id,
                        effort.user_id,
                        effort.title,
                        str(effort.intensity),
                        effort.notes,
                        effort.obsidian_path,
                        effort.created_at,
                        effort.updated_at,
                    ),
                )
        return effort

    def get(self, effort_id: UUID) -> Effort | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM efforts WHERE id = %s", (effort_id,))
                row = cur.fetchone()
                return _effort(row) if row else None

    def get_by_title(self, user_id: UUID, title: str) -> Effort | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT * FROM efforts WHERE user_id = %s AND lower(title) = lower(%s) LIMIT 1",
                    (user_id, title.strip()),
                )
                row = cur.fetchone()
                return _effort(row) if row else None

    def delete(self, user_id: UUID, effort_id: UUID) -> bool:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM efforts WHERE id = %s AND user_id = %s",
                    (effort_id, user_id),
                )
                return cur.rowcount > 0

    def rename(self, user_id: UUID, effort_id: UUID, title: str, obsidian_path: str) -> bool:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE efforts SET title = %s, obsidian_path = %s, updated_at = NOW()"
                    " WHERE id = %s AND user_id = %s",
                    (title.strip(), obsidian_path, effort_id, user_id),
                )
                return cur.rowcount > 0

    def list_all(self, user_id: UUID) -> list[Effort]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM efforts
                    WHERE user_id = %s
                    ORDER BY
                        CASE intensity
                            WHEN 'active' THEN 1
                            WHEN 'simmering' THEN 2
                            WHEN 'dormant' THEN 3
                            WHEN 'future' THEN 4
                        END, title
                    """,
                    (user_id,),
                )
                return [_effort(r) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# TaskRepository — Postgres
# ---------------------------------------------------------------------------

class PostgresTaskRepository:
    def __init__(self, database: Any) -> None:
        self._db = database

    def save(self, task: Task) -> Task:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO tasks (
                        id, user_id, title, status, priority, energy, kind,
                        description, due_at, source_capture_id,
                        created_at, updated_at, completed_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        task.id, task.user_id, task.title,
                        str(task.status), str(task.priority), str(task.energy),
                        str(task.kind),
                        task.description, task.due_at, task.source_capture_id,
                        task.created_at, task.updated_at, task.completed_at,
                    ),
                )
        return task

    def get(self, task_id: UUID) -> Task | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM tasks WHERE id = %s", (task_id,))
                row = cur.fetchone()
                return _task(row) if row else None

    def list_open(self, user_id: UUID) -> list[Task]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM tasks
                    WHERE user_id = %s AND status = 'open'
                    ORDER BY
                        CASE priority WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
                        due_at NULLS LAST,
                        created_at
                    """,
                    (user_id,),
                )
                return [_task(r) for r in cur.fetchall()]

    def list_parked(self, user_id: UUID) -> list[Task]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM tasks
                    WHERE user_id = %s AND status = 'parked'
                    ORDER BY updated_at DESC
                    """,
                    (user_id,),
                )
                return [_task(r) for r in cur.fetchall()]

    def list_recent(self, user_id: UUID, *, limit: int) -> list[Task]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM tasks
                    WHERE user_id = %s
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (user_id, limit),
                )
                return [_task(r) for r in cur.fetchall()]

    def update(self, task_id: UUID, **kwargs: Any) -> Task:
        if not kwargs:
            raise ValueError("update called with no fields")
        allowed = {
            "title", "status", "priority", "energy", "kind",
            "description", "due_at", "updated_at", "completed_at",
        }
        unknown = set(kwargs) - allowed
        if unknown:
            raise ValueError(f"unknown task fields: {unknown}")
        # Serialize enum values
        serialised = {
            k: str(v) if hasattr(v, "value") else v
            for k, v in kwargs.items()
        }
        cols = ", ".join(f"{k} = %s" for k in serialised)
        vals = list(serialised.values()) + [task_id]
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"UPDATE tasks SET {cols} WHERE id = %s RETURNING *",
                    vals,
                )
                row = cur.fetchone()
                if row is None:
                    raise LookupError(task_id)
                return _task(row)

    def delete(self, user_id: UUID, task_id: UUID) -> bool:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM tasks WHERE id = %s AND user_id = %s",
                    (task_id, user_id),
                )
                return cur.rowcount > 0

    def events_since(self, user_id: UUID, *, since: datetime) -> list[TaskEvent]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT * FROM task_events WHERE user_id = %s AND occurred_at >= %s"
                    " ORDER BY occurred_at",
                    (user_id, since),
                )
                return [TaskEvent(id=r["id"], task_id=r["task_id"], user_id=r["user_id"],
                                  event_type=r["event_type"], reason=r.get("reason"),
                                  occurred_at=r["occurred_at"]) for r in cur.fetchall()]

    def save_event(self, event: TaskEvent) -> None:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO task_events (
                        id, task_id, user_id, event_type, reason, occurred_at
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        event.id, event.task_id, event.user_id,
                        event.event_type, event.reason, event.occurred_at,
                    ),
                )


# ---------------------------------------------------------------------------
# ReminderRepository — Postgres
# ---------------------------------------------------------------------------

class PostgresReminderRepository:
    def __init__(self, database: Any) -> None:
        self._db = database

    def save(self, reminder: Reminder) -> Reminder:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO reminders (
                        id, user_id, label, remind_at, status,
                        task_id, recurrence, kind, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        reminder.id, reminder.user_id, reminder.label,
                        reminder.remind_at, reminder.status,
                        reminder.task_id, reminder.recurrence,
                        reminder.kind, reminder.created_at,
                    ),
                )
        return reminder

    def get(self, reminder_id: UUID) -> Reminder | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM reminders WHERE id = %s", (reminder_id,))
                row = cur.fetchone()
                return _reminder(row) if row else None

    def list_upcoming(self, user_id: UUID, *, before: datetime) -> list[Reminder]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM reminders
                    WHERE user_id = %s AND status = 'scheduled' AND remind_at <= %s
                    ORDER BY remind_at
                    """,
                    (user_id, before),
                )
                return [_reminder(r) for r in cur.fetchall()]

    def list_scheduled(self, user_id: UUID) -> list[Reminder]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM reminders
                    WHERE user_id = %s AND status = 'scheduled'
                    ORDER BY remind_at
                    """,
                    (user_id,),
                )
                return [_reminder(r) for r in cur.fetchall()]

    def list_recent(self, user_id: UUID, *, limit: int) -> list[Reminder]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM reminders
                    WHERE user_id = %s
                    ORDER BY remind_at DESC
                    LIMIT %s
                    """,
                    (user_id, limit),
                )
                return [_reminder(r) for r in cur.fetchall()]

    def cancel(self, reminder_id: UUID) -> bool:
        """True only if a scheduled reminder actually changed state — a blind
        UPDATE reporting success for a mistyped id lets the real one still fire."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE reminders SET status = 'cancelled'"
                    " WHERE id = %s AND status = 'scheduled'",
                    (reminder_id,),
                )
                return cur.rowcount > 0

    def claim(self, reminder_id: UUID, *, now: datetime) -> bool:
        """Take a due reminder. True only for the one caller that moved it out
        of 'scheduled' — it cannot fire twice."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE reminders SET status = 'claimed', claimed_at = %s"
                    " WHERE id = %s AND status = 'scheduled'",
                    (now, reminder_id),
                )
                return cur.rowcount > 0

    def ready(self, reminder_id: UUID, message: str) -> None:
        """Its message is settled and stored — for a check-in, its turn has run."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE reminders SET status = 'executed', message = %s"
                    " WHERE id = %s AND status = 'claimed'",
                    (message, reminder_id),
                )

    def awaiting_delivery(self, user_id: UUID) -> list[Reminder]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT * FROM reminders WHERE user_id = %s AND status IN ('claimed', 'executed')"
                    " ORDER BY remind_at",
                    (user_id,),
                )
                return [_reminder(r) for r in cur.fetchall()]

    def delivery_failed(self, reminder_id: UUID) -> int:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE reminders SET attempts = attempts + 1 WHERE id = %s RETURNING attempts",
                    (reminder_id,),
                )
                row = cur.fetchone()
                return row[0] if row else 0

    def accepted(self, reminder_id: UUID, *, now: datetime) -> None:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE reminders SET status = 'accepted', accepted_at = %s WHERE id = %s",
                    (now, reminder_id),
                )

    def undelivered(self, reminder_id: UUID) -> None:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE reminders SET status = 'undelivered' WHERE id = %s", (reminder_id,))


# ---------------------------------------------------------------------------
# GoalRepository — Postgres
# ---------------------------------------------------------------------------

class PostgresGoalRepository:
    def __init__(self, database: Any) -> None:
        self._db = database

    def save(self, goal: Goal) -> Goal:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO goals (
                        id, user_id, title, label, status,
                        target_date, is_fixed_date, notes,
                        created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        goal.id, goal.user_id, goal.title,
                        goal.label, str(goal.status),
                        goal.target_date, goal.is_fixed_date, goal.notes,
                        goal.created_at, goal.updated_at,
                    ),
                )
        return goal

    def get(self, goal_id: UUID) -> Goal | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM goals WHERE id = %s", (goal_id,))
                row = cur.fetchone()
                return _goal(row) if row else None

    def list_active(self, user_id: UUID) -> list[Goal]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT * FROM goals
                    WHERE user_id = %s AND status = 'active'
                    ORDER BY target_date NULLS LAST, created_at
                    """,
                    (user_id,),
                )
                return [_goal(r) for r in cur.fetchall()]

    def list_dated(self, user_id: UUID) -> list[Goal]:
        """Every goal with a date, whatever its status — a race already run is
        the record of an earlier build."""
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT * FROM goals WHERE user_id = %s AND target_date IS NOT NULL ORDER BY target_date",
                    (user_id,),
                )
                return [_goal(r) for r in cur.fetchall()]

    def update(self, goal_id: UUID, **kwargs: Any) -> Goal:
        if not kwargs:
            raise ValueError("update called with no fields")
        allowed = {"title", "label", "status", "target_date", "is_fixed_date", "notes", "updated_at"}
        unknown = set(kwargs) - allowed
        if unknown:
            raise ValueError(f"unknown goal fields: {unknown}")
        serialised = {
            k: str(v) if hasattr(v, "value") else v
            for k, v in kwargs.items()
        }
        cols = ", ".join(f"{k} = %s" for k in serialised)
        vals = list(serialised.values()) + [goal_id]
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"UPDATE goals SET {cols} WHERE id = %s RETURNING *",
                    vals,
                )
                row = cur.fetchone()
                if row is None:
                    raise LookupError(goal_id)
                return _goal(row)


# ---------------------------------------------------------------------------
# Row → dataclass helpers
# ---------------------------------------------------------------------------


def _capture(row: dict) -> Capture:
    return Capture(
        id=row["id"],
        user_id=row["user_id"],
        raw=row["raw"],
        capture_type=CaptureType(row["capture_type"]),
        synthesis=row.get("synthesis"),
        summary=row.get("summary"),
        effort_id=row.get("effort_id"),
        created_at=row["created_at"],
    )


def _effort(row: dict) -> Effort:
    return Effort(
        id=row["id"],
        user_id=row["user_id"],
        title=row["title"],
        intensity=EffortIntensity(row["intensity"]),
        notes=row.get("notes"),
        obsidian_path=row.get("obsidian_path"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _task(row: dict) -> Task:
    return Task(
        id=row["id"],
        user_id=row["user_id"],
        title=row["title"],
        status=TaskStatus(row["status"]),
        priority=TaskPriority(row["priority"]),
        energy=TaskEnergy(row["energy"]),
        kind=TaskKind(row.get("kind", "todo")),
        description=row.get("description"),
        due_at=row.get("due_at"),
        source_capture_id=row.get("source_capture_id"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row.get("completed_at"),
    )


def _reminder(row: dict) -> Reminder:
    return Reminder(
        id=row["id"],
        user_id=row["user_id"],
        label=row["label"],
        remind_at=row["remind_at"],
        status=row["status"],
        task_id=row.get("task_id"),
        recurrence=row.get("recurrence"),
        kind=row.get("kind") or "remind",
        created_at=row["created_at"],
        message=row.get("message"),
        attempts=row.get("attempts") or 0,
        claimed_at=row.get("claimed_at"),
    )


def _goal(row: dict) -> Goal:
    return Goal(
        id=row["id"],
        user_id=row["user_id"],
        title=row["title"],
        label=row.get("label"),
        status=GoalStatus(row["status"]),
        target_date=row.get("target_date"),
        is_fixed_date=row.get("is_fixed_date", False),
        notes=row.get("notes"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
