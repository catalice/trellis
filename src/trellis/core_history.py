from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any
from uuid import UUID

from trellis.infra_postgres import PostgresDatabase

_log = logging.getLogger(__name__)


# How a turn Trellis starts by itself is marked on the user side of the conversation.
SCHEDULED_TURN = "[Scheduled check-in."


@dataclass(frozen=True)
class ConversationTurn:
    id: UUID
    user_id: UUID
    role: str
    content: str
    created_at: datetime
    parts: dict | None = None      # a reply's parts (said / beside / confirmed / correction), when it was saved with them


class PostgresConversationHistory:
    def __init__(self, database: PostgresDatabase, timezone: tzinfo | None = None):
        self.database = database
        self._timezone = timezone

    def append(self, user_id: UUID, role: str, content: str, metadata: dict | None = None) -> None:
        import json
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO conversation_turns (user_id, role, content, metadata)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (user_id, role, content, json.dumps(metadata or {})),
                )

    def recent(self, user_id: UUID, limit: int = 12) -> list[ConversationTurn]:
        """The newest turns — never from before a fresh start (`cut`): what the
        summariser and onboarding read is cut where the window is."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, user_id, role, content, created_at
                    FROM conversation_turns
                    WHERE user_id = %s
                      AND created_at >= COALESCE((SELECT cut_at FROM conversation_cuts WHERE user_id = %s), '-infinity')
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (user_id, user_id, limit),
                )
                rows = cur.fetchall()
        # Return in chronological order (oldest first) for the messages API.
        return [
            ConversationTurn(
                id=row[0],
                user_id=row[1],
                role=row[2],
                content=row[3],
                created_at=row[4],
            )
            for row in reversed(rows)
        ]

    def last_routed(self, user_id: UUID) -> tuple[list[str], datetime] | None:
        """Which houses the person's most recent message was routed to, and when
        — so a bare reply ("yes") can stay in the house it answers."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT metadata->'domains', created_at FROM conversation_turns
                    WHERE user_id = %s AND role = 'user'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (user_id,),
                )
                row = cur.fetchone()
        if not row or not isinstance(row[0], list):
            return None
        return [str(d) for d in row[0]], row[1]

    def recent_window(self, user_id: UUID, *, since, cap: int = 60) -> list[ConversationTurn]:
        """Verbatim memory is TIME-based (the user's design): everything since `since`,
        capped so a wild day can't run away — and never from before a fresh start
        (`cut`). Newest-first query, returned oldest-first."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, user_id, role, content, created_at
                    FROM conversation_turns
                    WHERE user_id = %s
                      AND created_at >= GREATEST(
                          %s, COALESCE((SELECT cut_at FROM conversation_cuts WHERE user_id = %s), %s))
                    ORDER BY created_at DESC LIMIT %s
                    """,
                    (user_id, since, user_id, since, cap),
                )
                rows = cur.fetchall()
        return [
            ConversationTurn(
                id=row[0], user_id=row[1], role=row[2],
                content=row[3], created_at=row[4],
            )
            for row in reversed(rows)
        ]

    def transcript(self, user_id: UUID, *, before: datetime | None = None, limit: int = 50) -> list[ConversationTurn]:
        """The conversation as it was had, for a door that shows it: the newest
        `limit` turns older than `before` (the newest of all when None), oldest
        first, each reply with its parts when it was saved with them. This is
        the record, not the model's window: a fresh start does not hide it."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, user_id, role, content, created_at, metadata->'parts'
                    FROM conversation_turns
                    WHERE user_id = %s AND created_at < COALESCE(%s::timestamptz, 'infinity')
                    ORDER BY created_at DESC LIMIT %s
                    """,
                    (user_id, before, limit),
                )
                rows = cur.fetchall()
        return [
            ConversationTurn(id=row[0], user_id=row[1], role=row[2], content=row[3], created_at=row[4],
                             parts=row[5] if isinstance(row[5], dict) else None)
            for row in reversed(rows)
        ]

    def cut(self, user_id: UUID, at: datetime | None = None) -> None:
        """A fresh start: the verbatim window opens here from now on, and a
        summary written before it no longer rides. Nothing is deleted — recall
        still reaches everything before it.
        Stamped by the database clock, the one that stamps the turns, so a turn
        saved a moment before the cut is always before it."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO conversation_cuts (user_id, cut_at) VALUES (%s, COALESCE(%s, NOW()))
                    ON CONFLICT (user_id) DO UPDATE SET cut_at = EXCLUDED.cut_at
                    """,
                    (user_id, at),
                )

    def between(self, user_id: UUID, since: datetime, until: datetime, *, limit: int,
                words: tuple[str, ...] = (), before: UUID | None = None) -> tuple[list[ConversationTurn], int]:
        """What was said from `since` up to `until`, oldest first. The words are
        searched FIRST, over the whole stretch; then the newest `limit` of what
        matched is returned, with how many matched in all. `before`: only turns
        older than that one — how the rest of a long stretch is read."""
        wanted = "".join(" AND content ILIKE %s" for _ in words)
        older = " AND created_at < (SELECT created_at FROM conversation_turns WHERE id = %s)" if before else ""
        found = [f"%{w.replace('%', '').replace('_', '')}%" for w in words]
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, user_id, role, content, created_at, COUNT(*) OVER () FROM conversation_turns"
                    f" WHERE user_id = %s AND created_at >= %s AND created_at < %s{wanted}{older}"
                    " ORDER BY created_at DESC LIMIT %s",
                    (user_id, since, until, *found, *([before] if before else []), limit),
                )
                rows = cur.fetchall()
        turns = [ConversationTurn(id=r[0], user_id=r[1], role=r[2], content=r[3], created_at=r[4])
                 for r in reversed(rows)]
        return turns, (rows[0][5] if rows else 0)

    def turn(self, user_id: UUID, ref: str) -> ConversationTurn | None:
        """One turn, whole, by the start of its id. None: no such turn, or
        more than one begins that way."""
        ref = "".join(c for c in ref.lower() if c in "0123456789abcdef-")
        if len(ref) < 8:
            return None
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, user_id, role, content, created_at FROM conversation_turns"
                    " WHERE user_id = %s AND id::text LIKE %s LIMIT 2",
                    (user_id, ref + "%"),
                )
                rows = cur.fetchall()
        if len(rows) != 1:
            return None
        r = rows[0]
        return ConversationTurn(id=r[0], user_id=r[1], role=r[2], content=r[3], created_at=r[4])

    # --- Telegram message registry (chat sweep) ----------------------------

    def record_telegram_message(self, chat_id: int, message_id: int) -> None:
        try:
            with self.database.connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO telegram_messages (chat_id, message_id)"
                        " VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (chat_id, message_id),
                    )
        except Exception:
            _log.warning("telegram message record failed", exc_info=True)

    def sweepable_telegram_messages(self, *, older_than) -> list[tuple[int, int, Any]]:
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT chat_id, message_id, sent_at FROM telegram_messages"
                    " WHERE sent_at < %s ORDER BY sent_at",
                    (older_than,),
                )
                return list(cur.fetchall())

    def get_marker(self, chat_id: int) -> int | None:
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT message_id FROM chat_markers WHERE chat_id = %s", (chat_id,))
                row = cur.fetchone()
                return row[0] if row else None

    def set_marker(self, chat_id: int, message_id: int) -> None:
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO chat_markers (chat_id, message_id, sent_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (chat_id) DO UPDATE
                        SET message_id = EXCLUDED.message_id, sent_at = NOW()
                    """,
                    (chat_id, message_id),
                )

    def forget_telegram_message(self, chat_id: int, message_id: int) -> None:
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM telegram_messages WHERE chat_id = %s AND message_id = %s",
                    (chat_id, message_id),
                )

    def to_messages(self, turns: list[ConversationTurn]) -> list[dict[str, Any]]:
        # The API needs the first message to be the user's; a window that opens
        # on assistant turns (e.g. a delivered reminder) drops them — log it so
        # the loss is visible.
        dropped = 0
        while turns and turns[0].role == "assistant":
            turns = turns[1:]
            dropped += 1
        if dropped:
            _log.debug("to_messages: dropped %d leading assistant turn(s)", dropped)
        result = []
        for t in turns:
            ts = t.created_at
            if self._timezone is not None and ts.tzinfo is not None:
                ts = ts.astimezone(self._timezone)
            prefix = ts.strftime("[%a %d %b %H:%M] ")
            entry = {"role": t.role, "content": f"{prefix}{t.content}"}
            if result and result[-1]["role"] == t.role:
                result[-1]["content"] += f"\n{entry['content']}"
            else:
                result.append(entry)
        return result

    def prune(self, user_id: UUID, keep: int = 50) -> None:
        """Delete old turns, keeping the most recent `keep` per user."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM conversation_turns
                    WHERE user_id = %s
                      AND id NOT IN (
                        SELECT id FROM conversation_turns
                        WHERE user_id = %s
                        ORDER BY created_at DESC
                        LIMIT %s
                      )
                    """,
                    (user_id, user_id, keep),
                )

    def domain_summary(self, user_id: UUID, domain: str) -> tuple[str, datetime] | None:
        """The stored conversation summary for this user+domain and when it was
        written — a summary with no date reads as the present. None if empty, or
        written before a fresh start (22 Nov 2026: /fresh cut the chat, and the
        summary of that chat — the coach's own old plans, retold — rode on)."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT summary, updated_at FROM conversation_summaries
                    WHERE user_id = %s AND domain = %s
                      AND updated_at >= COALESCE((SELECT cut_at FROM conversation_cuts WHERE user_id = %s), '-infinity')
                    """,
                    (user_id, domain, user_id),
                )
                row = cur.fetchone()
        return (row[0], row[1]) if row and row[0] else None

    def save_domain_summary(
        self, user_id: UUID, domain: str, summary: str, turns_covered: int
    ) -> None:
        """Upserts the conversation summary for this user+domain."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO conversation_summaries (user_id, domain, summary, turns_covered, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (user_id, domain) DO UPDATE SET
                        summary = EXCLUDED.summary,
                        turns_covered = EXCLUDED.turns_covered,
                        updated_at = NOW()
                    """,
                    (user_id, domain, summary, turns_covered),
                )

    def max_turns_covered(self, user_id: UUID) -> int:
        """The turn_count recorded at the most recent summarisation, across all
        domains — the summariser's cursor. Lives in the DB, not process memory,
        so a restart doesn't re-trigger summarisation (0 if never summarised)."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COALESCE(MAX(turns_covered), 0) FROM conversation_summaries"
                    " WHERE user_id = %s",
                    (user_id,),
                )
                row = cur.fetchone()
        return row[0] if row else 0

    def turn_count(self, user_id: UUID) -> int:
        """Returns total number of turns stored for this user."""
        with self.database.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM conversation_turns WHERE user_id = %s",
                    (user_id,),
                )
                row = cur.fetchone()
        return row[0] if row else 0
