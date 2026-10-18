"""
Obsidian vault projection — the visible window into the second brain.

Write-only (version 1): Trellis writes, the user reads. The DB is the source of
truth; edits made in Obsidian do not sync back.

Vault layout (see the path constants below):
    Calendar/Captures/<YYYY-MM-DD>.md   the day's log — captures + receipts, append-only
    Calendar/Tasks.md                   todos + parked — rewritten on every change
    Calendar/Seeds.md                   the exploration menu — rewritten on change
    Calendar/Tracking/Recent.md         last 14 days, every entry — rewritten on change
    Calendar/Tracking/History/<YYYY-MM>.md  full detail, month by month
    Calendar/Tracking/Overview.base     all-days table over daily-note properties
    Calendar/Training/Training.md       arc, baseline, this week with runs ticked
    Calendar/Training/Weeks/<YYYY-Www>.md   week archive: planned vs run
    Efforts/<Title>.md                  one page per effort; its captures accumulate

Capture notes hold inputs and one-line receipts of what each input produced —
records of events, never live data (data echoes go stale; receipts stay true).
Current truth lives only in the rewritten views. Capture notes and effort pages
are append-only: anything the user writes there is never touched.

Every public method swallows and logs failures — a vault write must never
break the bot.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from uuid import UUID

from trellis.domain_focus_models import (
    Capture,
    Effort,
    Task,
    TaskKind,
    TaskStatus,
)
from trellis.domain_sense_models import StateLog, TrackingEventType

_log = logging.getLogger(__name__)


def _range_or_value(scores: list) -> "str | int":
    """A day's 1-5 scores as a single value or an en-dash range: 3, or "2–4"."""
    lo, hi = min(scores), max(scores)
    return lo if lo == hi else f"{lo}–{hi}"


def _title_from_daily_path(path: Path) -> str | None:
    """Daily-note title from its YYYY-MM-DD filename; None for non-daily paths."""
    try:
        return date.fromisoformat(path.stem).strftime("%A %d %B %Y")
    except ValueError:
        return None

_TASKS_HEADER = """\
# Tasks

> Live view — managed by Trellis. Edits here won't sync back; tell Trellis instead.
"""

_SEEDS_HEADER = """\
# Seeds

> Things planted with zero obligation. Some grow into Efforts, some don't, \
none of them nag. Ask Trellis "what could I explore?" on a day with room in it.
"""

_TRACKING_HEADER = """\
# Tracking

> Live view — managed by Trellis. Each entry is energy/mood scored 1-5 at the \
time it was felt (e.g. `09:12 e2/m4`), so switches show as switches — no \
averaging. Meds, sleep, and cycle ride alongside.
"""

_UPCOMING_REMINDER_DAYS = 14
_RECENTLY_COMPLETED_LIMIT = 8
_TRACKING_DAYS = 14

# Vault layout — the user's chosen structure. Change here, nowhere else.
_DAILY_DIR = "Calendar/Captures"
_TASKS_PATH = "Calendar/Tasks.md"
_SEEDS_PATH = "Calendar/Seeds.md"
_TRACKING_PATH = "Calendar/Tracking/Recent.md"
_TRACKING_BASE_PATH = "Calendar/Tracking/Overview.base"
_TRAINING_PLAN_PATH = "Calendar/Training/Training.md"
_TRACKING_HISTORY_DIR = "Calendar/Tracking/History"
_TRAINING_WEEKS_DIR = "Calendar/Training/Weeks"
_WATCHER_PATH = "Atlas/Watcher.md"

# Written ONCE if absent, then never touched — it's the user's file to tweak in
# Obsidian's Bases UI. It turns the daily notes' frontmatter into a sortable
# table of every day ever (the long view; Tracking.md stays the 14-day glance).
_TRACKING_BASE_CONTENT = """\
filters:
  and:
    - file.inFolder("Calendar/Captures")
views:
  - type: table
    name: All days
    order:
      - file.name
      - energy
      - mood
      - sleep_hours
      - meds
      - cycle_day
      - entries
    sort:
      - property: file.name
        direction: DESC
"""


def _write_atomically(path: Path, text: str) -> None:
    """Write the whole page beside its destination, then swap it in. Opening a
    file for writing truncates it first, so a write that dies half-way (disk
    full) would otherwise take the page — and any handwriting on it — with it.
    On failure the original is untouched and nothing is left behind."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


_MAP_BEGIN = "<!-- trellis:map:{}:begin — generated; your own notes go outside these markers -->"
_MAP_END = "<!-- trellis:map:{}:end -->"


def _merge_map_page(existing: str, region: str, title: str, body: str, tag: str) -> str | None:
    """The page text with this thread's generated region refreshed, everything
    else untouched. None when the page isn't this thread's to write."""
    begin, end = _MAP_BEGIN.format(tag), _MAP_END.format(tag)
    if begin in existing and end in existing:
        head, rest = existing.split(begin, 1)
        _, tail = rest.split(end, 1)
        return head + region + tail
    if "<!-- trellis:map:" in existing:
        return None                      # another thread's page
    if not (existing.startswith(f"# {title}\n") and "*Updated " in existing):
        return None                      # not a page Trellis generated
    # A page from before markers existed. If it is exactly what Trellis would
    # have written (the dated line aside), it converts cleanly. Anything else
    # may hold writing done by hand, so all of it is kept below the new region.
    def undated(text: str) -> str:
        return "\n".join(ln for ln in text.strip().splitlines() if not ln.startswith("*Updated "))
    if undated(existing) == undated(f"# {title}\n\n{body}"):
        return region + "\n"
    return (region + "\n\n---\n*The page as it was before Trellis began marking its own part. "
            "Anything you wrote is in here; delete what you don't need.*\n\n" + existing)


def _has_authored_content(page: str) -> bool:
    """True when an effort page holds anything beyond what effort_created wrote:
    its title line, the intensity line, the section heading. Only the FIRST
    heading is the generated title — a later one is someone's note. Effort notes
    and filed captures count as content; when in doubt, the page is kept."""
    seen_title = False
    for line in page.splitlines():
        line = line.strip()
        if not line or line == "## Research & notes":
            continue
        if line.startswith("# ") and not seen_title:
            seen_title = True
            continue
        if line.startswith("_Intensity:") and line.endswith("_"):
            continue
        return True
    return False


class ObsidianVault:
    def __init__(
        self,
        vault: Path,
        tz: tzinfo,
        task_repo,
        reminder_repo,
        effort_repo,
        state_repo=None,
        move_repo=None,
        health_repo=None,   # activities read — lets strength sessions tick off
    ) -> None:
        self._vault = vault
        self._tz = tz
        self._tasks = task_repo
        self._reminders = reminder_repo
        self._efforts = effort_repo
        self._states = state_repo
        self._move = move_repo
        self._health = health_repo

    # --- Daily notes (journal) ---------------------------------------------

    def capture_saved(self, capture: Capture, tasks: tuple[Task, ...] = ()) -> None:
        try:
            local = capture.created_at.astimezone(self._tz)
            path = self._vault / _DAILY_DIR / f"{local.strftime('%Y-%m-%d')}.md"
            path.parent.mkdir(parents=True, exist_ok=True)

            entry = self._render_capture(capture, tasks, local)
            if path.exists():
                with path.open("a", encoding="utf-8") as f:
                    f.write(entry)
            else:
                title = f"# {local.strftime('%A %d %B %Y')}\n"
                path.write_text(title + entry, encoding="utf-8")
        except Exception:
            _log.warning("obsidian: daily note write failed", exc_info=True)

    def capture_erased(self, capture: Capture) -> list[str]:
        """Take an erased capture's text out of the vault. Only what Trellis
        itself wrote is removed, and only while it still reads exactly as
        written: its block in the day's note, its line or research block on an
        effort page, its receipt. Anything typed by hand stays. Returns the
        pages where its text could NOT be removed (someone has edited it) — the
        caller says so. Never raises."""
        left: list[str] = []
        try:
            local = capture.created_at.astimezone(self._tz)
            day = f"{_DAILY_DIR}/{local.strftime('%Y-%m-%d')}.md"
            summary = capture.summary or capture.raw[:80]
            body = (capture.synthesis or capture.raw).strip()
            effort = self._efforts.get(capture.effort_id) if capture.effort_id and self._efforts else None

            core = self._render_capture(capture, (), local)
            receipt = (f"\n- {local.strftime('%H:%M')} · research → [[{effort.title}]]: {capture.summary or ''}\n"
                       if effort else None)
            in_day = [core] + ([receipt] if receipt else [])
            # What betrays a block that is still there. The raw text is written
            # one "> line" at a time, so it is looked for line by line — as one
            # string, an edited multi-line capture went undetected. The block's
            # own heading is the surest sign of all.
            heading = core.strip().splitlines()[0]
            telltales = [heading, body, *[ln for ln in capture.raw.splitlines() if len(ln.strip()) >= 8]]
            self._remove_generated(day, in_day, telltales or [capture.raw], left)
            if effort and effort.obsidian_path:
                self._remove_generated(
                    effort.obsidian_path,
                    [f"- [[{local.strftime('%Y-%m-%d')}]] — {summary}\n",
                     f"\n---\n_{local.strftime('%d %b %Y, %H:%M')}_\n\n{body}\n"],
                    [body, *[ln for ln in capture.raw.splitlines() if len(ln.strip()) >= 8]], left)
        except Exception:
            _log.warning("obsidian: capture erase failed", exc_info=True)
            left.append("the vault (an error stopped the clean-up)")
        return left

    def _remove_generated(self, relative: str, generated: list[str], telltales: list[str], left: list[str]) -> None:
        """Remove each generated string that is present verbatim. If afterwards
        the page still carries the capture's own words, its text was edited by
        hand — leave it and name the page."""
        path = self._vault / relative
        if not path.exists():
            return
        text = original = path.read_text(encoding="utf-8")
        for block in generated:
            if block and block in text:
                text = text.replace(block, "", 1)
        if text != original:
            _write_atomically(path, text)
        if any(t and t.strip() and t.strip() in text for t in telltales):
            left.append(relative)

    def _render_capture(self, capture: Capture, tasks: tuple[Task, ...], local: datetime) -> str:
        heading = capture.summary or capture.capture_type.value.replace("_", " ")
        lines = [f"\n## {local.strftime('%H:%M')} — {heading}\n"]
        if capture.synthesis:
            lines.append(f"{capture.synthesis}\n")
        lines.append("\n> [!quote]- Raw")
        for raw_line in capture.raw.splitlines() or [""]:
            lines.append(f"> {raw_line}")
        lines.append("")
        todos = [t for t in tasks if t.kind == TaskKind.TODO]
        seeds = [t for t in tasks if t.kind == TaskKind.SEED]
        if todos:
            lines.append("\n**Added to tasks:**")
            for t in todos:
                due = f" — due {self._fmt(t.due_at)}" if t.due_at else ""
                lines.append(f"- {t.title}{due}")
            lines.append("")
        if seeds:
            lines.append("\n**Seeds planted:**")
            for t in seeds:
                lines.append(f"- {t.title}")
            lines.append("")
        return "\n".join(lines)

    # --- Task centre --------------------------------------------------------

    def tasks_changed(self, user_id: UUID) -> None:
        try:
            now = datetime.now(timezone.utc)
            all_open = self._tasks.list_open(user_id)
            open_tasks = [t for t in all_open if t.kind == TaskKind.TODO]
            seeds = [t for t in all_open if t.kind == TaskKind.SEED]
            parked = self._tasks.list_parked(user_id)
            recent = self._tasks.list_recent(user_id, limit=30)
            completed = [t for t in recent if t.status == TaskStatus.DONE][:_RECENTLY_COMPLETED_LIMIT]
            upcoming_reminders = self._reminders.list_upcoming(
                user_id, before=now + timedelta(days=_UPCOMING_REMINDER_DAYS)
            )

            today = now.astimezone(self._tz).date()
            overdue = [t for t in open_tasks if t.is_overdue(now)]
            due_today = [
                t for t in open_tasks
                if t.due_at and not t.is_overdue(now)
                and t.due_at.astimezone(self._tz).date() == today
            ]
            shown = {t.id for t in overdue} | {t.id for t in due_today}
            upcoming = [
                t for t in open_tasks
                if t.due_at and t.id not in shown
            ]
            anytime = [t for t in open_tasks if not t.due_at]

            parts = [_TASKS_HEADER]
            parts.append(f"_Updated {datetime.now(self._tz).strftime('%a %d %b, %H:%M')}_\n")

            if overdue:
                parts.append("## Overdue\n")
                parts.extend(f"- [ ] {t.title} — was due {self._fmt(t.due_at)}" for t in overdue)
                parts.append("")
            if due_today:
                parts.append("## Today\n")
                parts.extend(f"- [ ] {t.title} — {self._fmt_time(t.due_at)}" for t in due_today)
                parts.append("")
            if upcoming:
                parts.append("## Upcoming\n")
                parts.extend(f"- [ ] {t.title} — {self._fmt(t.due_at)}" for t in upcoming)
                parts.append("")
            if anytime:
                parts.append("## Anytime\n")
                parts.extend(f"- [ ] {t.title}" for t in anytime)
                parts.append("")
            if parked:
                parts.append("## Parked\n")
                parts.append("_Not now — consciously shelved. Say the word to bring one back._\n")
                parts.extend(f"- {t.title}" for t in parked)
                parts.append("")
            if upcoming_reminders:
                parts.append("## Reminders\n")
                for r in upcoming_reminders:
                    recur = f" ({r.recurrence})" if r.recurrence else ""
                    icon = "🗣️" if getattr(r, "kind", "remind") == "check_in" else "🔔"
                    parts.append(f"- {icon} {r.label} — {self._fmt(r.remind_at)}{recur}")
                parts.append("")
            if completed:
                parts.append("## Recently completed\n")
                parts.extend(
                    f"- [x] {t.title} — {self._fmt_date(t.completed_at)}" for t in completed
                )
                parts.append("")

            if not any([overdue, due_today, upcoming, anytime, parked, upcoming_reminders, completed]):
                parts.append("Nothing on the list. Enjoy the quiet.\n")

            path = self._vault / _TASKS_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(parts), encoding="utf-8")

            self._write_seeds(seeds)
        except Exception:
            _log.warning("obsidian: Tasks.md write failed", exc_info=True)

    def _write_seeds(self, seeds: list[Task]) -> None:
        parts = [_SEEDS_HEADER]
        parts.append(f"_Updated {datetime.now(self._tz).strftime('%a %d %b, %H:%M')}_\n")
        if seeds:
            for t in seeds:
                parts.append(f"- {t.title}")
            parts.append("")
        else:
            parts.append("Nothing planted yet. Dump an idea and see what takes root.\n")
        path = self._vault / _SEEDS_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(parts), encoding="utf-8")

    # --- Self-tracking ------------------------------------------------------

    def state_logged(self, log: StateLog) -> None:
        """Append a one-line receipt to the day's capture note.

        A receipt records the event ("a state was logged now") — it stays true
        even if the data is later corrected. Current truth lives in Tracking.md;
        the full note text lives there too, never echoed here."""
        try:
            local = log.logged_at.astimezone(self._tz)
            path = self._vault / _DAILY_DIR / f"{local.strftime('%Y-%m-%d')}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            scores = "/".join(
                s for s in (
                    f"e{log.energy}" if log.energy else "",
                    f"m{log.mood}" if log.mood else "",
                ) if s
            )
            felt = ""
            if log.felt_at.astimezone(self._tz).date() != local.date() or abs(
                (log.felt_at - log.logged_at).total_seconds()
            ) > 3600:
                felt = f" (felt {log.felt_at.astimezone(self._tz).strftime('%d %b %H:%M')})"
            line = f"\n- {local.strftime('%H:%M')} · tracking {scores or 'noted'}{felt}\n"
            if path.exists():
                with path.open("a", encoding="utf-8") as f:
                    f.write(line)
            else:
                title = f"# {local.strftime('%A %d %B %Y')}\n"
                path.write_text(title + line, encoding="utf-8")
            felt_day = log.felt_at.astimezone(self._tz).date()
            self._update_daily_properties(log.user_id, felt_day)
            if felt_day != local.date():
                self._update_daily_properties(log.user_id, local.date())
        except Exception:
            _log.warning("obsidian: state receipt write failed", exc_info=True)

    def tracking_changed(self, user_id: UUID) -> bool:
        """Rewrite Tracking/Recent.md (last two weeks) and the current month's
        History file — one shared renderer, two windows. False = Recent.md could
        not be rewritten."""
        if self._states is None:
            return True
        written = True
        try:
            now = datetime.now(self._tz)
            since = now - timedelta(days=_TRACKING_DAYS)
            states = self._states.list_states_since(user_id, since=since)
            events = self._states.list_events_since(user_id, since=since)
            period_start = self._states.last_period_start(user_id)
            garmin_by_day = self._garmin_sleep_range(user_id, since.date())

            parts = [_TRACKING_HEADER]
            parts.append(f"_Updated {now.strftime('%a %d %b, %H:%M')}_\n")
            day_parts = self._render_tracking_days(states, events, period_start, garmin_by_day)
            if day_parts:
                parts.extend(day_parts)
            else:
                parts.append("No entries yet. Just tell Trellis how you're doing.\n")

            path = self._vault / _TRACKING_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_atomically(path, "\n".join(parts))
        except Exception:
            _log.warning("obsidian: Tracking Recent write failed", exc_info=True)
            written = False
        try:
            today = datetime.now(self._tz).date()
            self.write_tracking_month(user_id, today.year, today.month)
        except Exception:
            _log.warning("obsidian: Tracking month write failed", exc_info=True)
        self._ensure_tracking_base()
        # Events (meds/sleep/period) don't say which day changed — refresh the
        # last few days' properties so the Base stays true without new wiring.
        try:
            today = datetime.now(self._tz).date()
            for offset in range(3):
                self._update_daily_properties(user_id, today - timedelta(days=offset))
        except Exception:
            _log.warning("obsidian: daily property refresh failed", exc_info=True)
        return written

    def tracking_day_changed(self, user_id: UUID, day: date) -> list[str]:
        """An entry was ADDED to a day that isn't today (a backdated account):
        the same views need rewriting as when one is erased — that day's note
        and that month's History page. Returns the pages that couldn't be."""
        return self.tracking_entry_erased(user_id, day)

    def tracking_entry_erased(self, user_id: UUID, day: date) -> list[str]:
        """An entry felt on `day` was erased: rewrite the views it was IN — that
        day's note properties and that month's History page — not just the
        current ones. Never raises. Returns the pages that could NOT be
        rewritten: the erased words may still be on them, and the caller must
        say so."""
        stale: list[str] = []
        try:
            self._update_daily_properties(user_id, day)
        except Exception:
            _log.warning("obsidian: daily properties refresh after erase failed", exc_info=True)
            stale.append(f"{_DAILY_DIR}/{day.isoformat()}.md")
        if not self.write_tracking_month(user_id, day.year, day.month):
            stale.append(f"{_TRACKING_HISTORY_DIR}/{day.year:04d}-{day.month:02d}.md")
        if not self.tracking_changed(user_id):
            stale.append(_TRACKING_PATH)
        return stale

    def write_tracking_month(self, user_id: UUID, year: int, month: int) -> bool:
        """(Re)write one month's History file — every entry, full detail. The
        current month rewrites as entries land; past months are only touched by
        an explicit backfill or an erase. False = the page could not be written."""
        if self._states is None:
            return True
        try:
            month_start = datetime(year, month, 1, tzinfo=self._tz)
            next_month = datetime(year + (month == 12), (month % 12) + 1, 1, tzinfo=self._tz)
            states = [
                st for st in self._states.list_states_since(user_id, since=month_start)
                if st.felt_at.astimezone(self._tz) < next_month
            ]
            events = [
                e for e in self._states.list_events_since(user_id, since=month_start)
                if e.occurred_at.astimezone(self._tz) < next_month
            ]
            path = self._vault / _TRACKING_HISTORY_DIR / f"{year:04d}-{month:02d}.md"
            if not states and not events:
                # A month emptied by an erase must not keep the erased words:
                # returning early here left them on the page.
                if path.exists():
                    _write_atomically(path, f"# Tracking — {month_start.strftime('%B %Y')}\n\n*Nothing logged.*\n")
                return True
            period_start = self._states.last_period_start(user_id)
            garmin_by_day = self._garmin_sleep_range(user_id, month_start.date())
            parts = [f"# Tracking — {month_start.strftime('%B %Y')}\n"]
            parts.extend(self._render_tracking_days(states, events, period_start, garmin_by_day))
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_atomically(path, "\n".join(parts))
            return True
        except Exception:
            _log.warning("obsidian: Tracking month write failed", exc_info=True)
            return False

    def _garmin_sleep_range(self, user_id: UUID, since: date) -> dict:
        if self._health is None:
            return {}
        try:
            return {r.observed_on: r for r in
                    self._health.daily_health_since(user_id, since=since)}
        except Exception:
            return {}

    def _render_tracking_days(self, states, events, period_start,
                              garmin_by_day: dict | None = None) -> list[str]:
        """Day-by-day tracking sections (newest first) — shared by Recent.md and
        the monthly History files so the two views can never drift."""
        by_day_states: dict = {}
        for st in states:
            by_day_states.setdefault(st.felt_at.astimezone(self._tz).date(), []).append(st)
        by_day_events: dict = {}
        for e in events:
            by_day_events.setdefault(e.occurred_at.astimezone(self._tz).date(), []).append(e)

        parts: list[str] = []
        days = sorted(set(by_day_states) | set(by_day_events), reverse=True)
        for day in days:
            day_states = sorted(by_day_states.get(day, []), key=lambda st: st.felt_at)
            day_events = by_day_events.get(day, [])
            parts.append(f"**{day.strftime('%a %d %b')}**")
            timeline = _timeline(day_states, self._tz)
            if timeline:
                parts.append(f"`{timeline}`")

            meds, sleeps, cycle_notes = [], [], []
            for e in day_events:
                if e.event_type == TrackingEventType.MEDS:
                    t = e.occurred_at.astimezone(self._tz).strftime("%H:%M")
                    meds.append(f"{e.detail or 'meds'} {t}")
                elif e.event_type == TrackingEventType.SLEEP:
                    bits = []
                    if e.value is not None:
                        bits.append(f"{e.value:g}h")
                    if e.detail:
                        bits.append(e.detail)
                    sleeps.append(" ".join(bits) if bits else "logged")
                elif e.event_type == TrackingEventType.PERIOD_START:
                    cycle_notes.append("period started")
                elif e.event_type == TrackingEventType.PERIOD_END:
                    cycle_notes.append("period ended")

            cycle_day = None
            if period_start is not None:
                delta = (day - period_start.occurred_at.astimezone(self._tz).date()).days
                if 0 <= delta < 60:
                    cycle_day = delta + 1

            if meds:
                parts.append(f"**Meds:** {', '.join(meds)}")
            g = (garmin_by_day or {}).get(day)
            g_bits = []
            if g is not None and g.sleep_duration_minutes is not None:
                g_bits.append(f"{round(g.sleep_duration_minutes / 60, 1)}h")
                if g.sleep_score is not None:
                    g_bits.append(f"score {g.sleep_score}")
            if g_bits and sleeps:
                parts.append(f"**Sleep:** {' '.join(g_bits)} (Garmin) · their report: {', '.join(sleeps)}")
            elif g_bits:
                parts.append(f"**Sleep:** {' '.join(g_bits)} (Garmin)")
            elif sleeps:
                parts.append(f"**Sleep:** {', '.join(sleeps)}")
            if cycle_day is not None or cycle_notes:
                cyc = ([f"day {cycle_day}"] if cycle_day is not None else []) + cycle_notes
                parts.append(f"**Cycle:** {' · '.join(cyc)}")

            for st in day_states:
                t = st.felt_at.astimezone(self._tz).strftime("%H:%M")
                retro = ""
                # Compare LOCAL dates — UTC dates flip at midnight UTC, not theirs.
                if (st.felt_at.astimezone(self._tz).date()
                        != st.logged_at.astimezone(self._tz).date()):
                    retro = f" _(logged {st.logged_at.astimezone(self._tz).strftime('%d %b')})_"
                parts.append(f"  - {t} — {st.note}{retro}")
            parts.append("")
        return parts

    def _ensure_tracking_base(self) -> None:
        """Write Tracking.base ONCE if absent — never overwrite: after creation
        it's the user's file to reshape in Obsidian's Bases UI."""
        try:
            path = self._vault / _TRACKING_BASE_PATH
            if not path.exists() and self._vault.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(_TRACKING_BASE_CONTENT, encoding="utf-8")
        except Exception:
            _log.warning("obsidian: Tracking.base write failed", exc_info=True)

    def _update_daily_properties(self, user_id: UUID, day: date) -> None:
        """Upsert frontmatter properties on the day's note (energy, mood, sleep,
        meds, cycle day) so Bases can table the whole history. Body untouched —
        the note stays append-only; only the metadata block is rewritten."""
        if self._states is None:
            return
        try:
            day_start = datetime.combine(day, datetime.min.time(), tzinfo=self._tz)
            states = [
                s for s in self._states.list_states_since(user_id, since=day_start)
                if s.felt_at.astimezone(self._tz).date() == day
            ]
            events = [
                e for e in self._states.list_events_since(user_id, since=day_start)
                if e.occurred_at.astimezone(self._tz).date() == day
            ]
            props: dict = {}
            energies = [s.energy for s in states if s.energy]
            moods = [s.mood for s in states if s.mood]
            # Ranges, not averages — a spiky day must look spiky even at the
            # horizon zoom ("2–4", not a flattened 3.0).
            if energies:
                props["energy"] = _range_or_value(energies)
            if moods:
                props["mood"] = _range_or_value(moods)
            if states:
                props["entries"] = len(states)
            # Sleep: Garmin is the source of truth when synced (their call, 12 Aug
            # — hours, score, and the stage splits); their own report is the
            # fallback for watchless nights.
            garmin_sleep = self._garmin_sleep_for(user_id, day)
            if garmin_sleep:
                props.update(garmin_sleep)
            else:
                sleeps = [e.value for e in events
                          if e.event_type == TrackingEventType.SLEEP and e.value is not None]
                if sleeps:
                    props["sleep_hours"] = round(float(sleeps[-1]), 1)
            meds = [e.detail for e in events
                    if e.event_type == TrackingEventType.MEDS and e.detail]
            if meds:
                props["meds"] = meds
            period_start = self._states.last_period_start(user_id)
            if period_start is not None:
                delta = (day - period_start.occurred_at.astimezone(self._tz).date()).days
                if 0 <= delta < 60:
                    props["cycle_day"] = delta + 1
            if not props:
                return
            path = self._vault / _DAILY_DIR / f"{day.strftime('%Y-%m-%d')}.md"
            self._upsert_frontmatter(path, props)
        except Exception:
            _log.warning("obsidian: daily properties update failed", exc_info=True)

    # The frontmatter keys Trellis owns. Everything else in a note's frontmatter
    # is the USER'S (added in Obsidian) and must survive a rewrite — the
    # append-only promise covers their metadata, not just their body text.
    _MANAGED_FRONTMATTER_KEYS = (
        "energy", "mood", "entries", "sleep_hours", "sleep_score",
        "sleep_deep_h", "sleep_rem_h", "sleep_light_h", "sleep_awake_h",
        "meds", "cycle_day",
    )

    def _garmin_sleep_for(self, user_id: UUID, day: date) -> dict:
        """Garmin's sleep for one day as frontmatter props: hours, score, and
        the REM/deep/light/awake splits (stages live in the raw payload).
        Empty dict when nothing synced — caller falls back to self-report."""
        if self._health is None:
            return {}
        try:
            rows = [r for r in self._health.daily_health_since(user_id, since=day)
                    if r.observed_on == day]
        except Exception:
            _log.warning("obsidian: garmin sleep load failed", exc_info=True)
            return {}
        if not rows:
            return {}
        r = rows[0]
        props: dict = {}
        if r.sleep_duration_minutes is not None:
            props["sleep_hours"] = round(r.sleep_duration_minutes / 60, 1)
        if r.sleep_score is not None:
            props["sleep_score"] = r.sleep_score
        raw = r.raw or {}
        for raw_key, prop in (("sleep_deep_minutes", "sleep_deep_h"),
                              ("sleep_rem_minutes", "sleep_rem_h"),
                              ("sleep_light_minutes", "sleep_light_h"),
                              ("sleep_awake_minutes", "sleep_awake_h")):
            val = raw.get(raw_key)
            if isinstance(val, (int, float)):
                props[prop] = round(val / 60, 1)
        return props

    def _upsert_frontmatter(self, path: Path, props: dict) -> None:
        user_lines: list[str] = []
        body = ""
        if path.exists():
            text = path.read_text(encoding="utf-8")
            if text.startswith("---\n"):
                end = text.find("\n---\n", 4)
                if end != -1:
                    in_managed_list = False
                    for line in text[4:end].splitlines():
                        if line.startswith("  - ") and in_managed_list:
                            continue
                        in_managed_list = False
                        key = line.split(":", 1)[0].strip() if ":" in line else None
                        if key in self._MANAGED_FRONTMATTER_KEYS:
                            in_managed_list = line.rstrip().endswith(":")
                            continue
                        user_lines.append(line)
                    body = text[end + 5:]
                else:
                    body = text
            else:
                body = text

        lines = ["---", *user_lines]
        for key, val in props.items():
            if isinstance(val, list):
                lines.append(f"{key}:")
                # A stray newline in a value would corrupt the YAML block and
                # mis-file user lines on the NEXT rewrite — flatten it.
                lines.extend(f"  - {str(v).replace(chr(10), ' ')}" for v in val)
            else:
                lines.append(f"{key}: {str(val).replace(chr(10), ' ')}")
        lines.append("---")
        block = "\n".join(lines) + "\n"

        if path.exists():
            path.write_text(block + body, encoding="utf-8")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            title = f"# {day_title}\n" if (day_title := _title_from_daily_path(path)) else ""
            path.write_text(block + title, encoding="utf-8")

    # --- Training plan page --------------------------------------------------

    def plan_changed(self, user_id: UUID) -> None:
        """Rewrite Training/Plan.md — the arc, baseline, this week's sessions
        with completed runs matched by date, and recent runs. Write-only view,
        same contract as Tasks.md: edits there don't sync back."""
        if self._move is None:
            return
        try:
            plan = self._move.get(user_id)
            runs = self._move.recent_runs(user_id, limit=12)
            runs_by_date = {r.ran_on.isoformat(): r for r in runs}
            now = datetime.now(self._tz)
            acts_by_date = self._activity_types_by_date(user_id, now)

            parts = [
                "# Training Plan\n",
                "> Live view — managed by Trellis (your coach). Edits here won't "
                "sync back; tell Trellis instead.\n",
                f"_Updated {now.strftime('%d %b %Y, %H:%M')}_\n",
            ]
            plan_doc = plan.plan if plan is not None and plan.plan else {}
            direction = plan_doc.get("direction") or {}
            if direction.get("runs") or direction.get("what"):
                strategy = [f"## Strategy (agreed {direction['agreed_on']})" if direction.get("agreed_on") else "## Strategy"]
                if direction.get("runs"):
                    for key, label in (("runs", "Runs"), ("other_training", "Other training"), ("eases_when", "Eases when"),
                                       ("why", "Why"), ("taper_note", "Taper"), ("revisit", "Look again")):
                        if direction.get(key):
                            strategy.append(f"- {label}: {direction[key]}")
                    if isinstance(direction.get("arc"), list):
                        strategy.append("- Long runs, by week:")
                        for w in direction["arc"]:
                            km = f"{float(w['long_km']):g}km" if w.get("long_km") else ""
                            body = ", ".join(p for p in (km, str(w.get("note") or "")) if p) or "—"
                            strategy.append(f"    - w/c {w['week']}: {body}")
                else:
                    strategy.append(f"- {direction['what']}")
                    for key, label in (("why", "Why"), ("emphasis", "Emphasis now"), ("reconsider", "Reconsider if"),
                                       ("revisit", "Look again")):
                        if direction.get(key):
                            strategy.append(f"- {label}: {direction[key]}")
                parts.append("\n".join(strategy) + "\n")
            made = plan_doc.get("assessment") or {}
            if made.get("capability"):
                parts.append("\n".join([f"## Assessment ({made.get('updated_on', '')})",
                                        f"- Capability: {made['capability']}", f"- Limits progress: {made.get('limiter', '')}",
                                        f"- Why the approach fits: {made.get('fit', '')}"]
                                       + ([f"- Still unknown: {made['uncertain']}"] if made.get("uncertain") else [])
                                       + ([f"- Evidence: {made['evidence']}"] if made.get("evidence") else [])) + "\n")
            arc = plan_doc.get("arc")
            if arc and not isinstance(direction.get("arc"), list):
                parts.append(f"## Arc\n{arc}\n")
            if plan_doc.get("reasoning"):
                parts.append(f"## Why this week\n{plan_doc['reasoning']}\n")
            athlete = self._athlete_lines(user_id)
            if athlete:
                parts.append("\n".join(["## Athlete", *athlete]) + "\n")

            week = plan_doc.get("week") or []
            session_lines, matched_dates = self._session_lines(week, runs_by_date, acts_by_date)
            if session_lines:
                dated = [str(s.get("date")) for s in week if isinstance(s, dict) and s.get("date")]
                span = f" ({dated[0]} to {dated[-1]})" if dated else ""
                parts.append("\n".join([f"## This Week{span}\n", *session_lines]) + "\n")

            extra_runs = [r for r in runs if r.ran_on.isoformat() not in matched_dates]
            if extra_runs:
                lines = ["## Recent Runs\n"]
                for r in extra_runs[:8]:
                    dist = f" — {r.distance_km}km" if r.distance_km is not None else ""
                    lines.append(f"- {r.ran_on.strftime('%a %d %b')}{dist}: {r.note}")
                parts.append("\n".join(lines) + "\n")

            if len(parts) == 3:
                parts.append("_No plan yet — ask Trellis to build one._\n")

            path = self._vault / _TRAINING_PLAN_PATH
            if not self._vault.exists():
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(parts), encoding="utf-8")
            self._write_training_week(week, runs_by_date, acts_by_date, now)
        except Exception:
            _log.warning("obsidian: Training plan write failed", exc_info=True)

    def _athlete_lines(self, user_id: UUID) -> list[str]:
        """What the coach holds about them, live entries only, each saying how
        it is known. Read-only here, like the rest of the page."""
        entries = getattr(self._move, "entries", None)
        if entries is None:
            return []
        try:
            live = entries(user_id, live_only=True)
        except Exception:
            _log.warning("obsidian: athlete entries unreadable", exc_info=True)
            return []
        return [f"- _{e.basis}, {e.noted_on.strftime('%-d %b %Y')}_ — **{e.topic}**: {e.text}"
                + (f" (from {e.source})" if e.source else "") for e in live]

    def _activity_types_by_date(self, user_id: UUID, now: datetime) -> dict:
        """date-iso -> [activity types] from synced Garmin — how non-run
        sessions (strength) get ticked off."""
        if self._health is None:
            return {}
        try:
            out: dict = {}
            since = (now - timedelta(days=14)).date()
            for a in self._health.activities_since(user_id, since=since):
                epoch = getattr(a, "start_time_epoch_seconds", None)
                if not epoch:
                    continue
                d = datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone(self._tz).date().isoformat()
                out.setdefault(d, []).append((a.activity_type or "").lower())
            return out
        except Exception:
            _log.warning("obsidian: activity types load failed", exc_info=True)
            return {}

    def _session_lines(self, week: list, runs_by_date: dict,
                       acts_by_date: dict | None = None) -> "tuple[list[str], set[str]]":
        """Checkbox lines for a week's sessions — runs ticked by the run log,
        strength sessions ticked by a strength activity on the day (they were
        structurally untickable before 12 Aug: only runs could match). Shared
        by the main page and the week archive so they can never drift."""
        acts_by_date = acts_by_date or {}
        lines: list[str] = []
        matched: set[str] = set()
        for sess in week:
            s_date = str(sess.get("date", ""))
            s_type = sess.get("type", "session")
            s_detail = sess.get("detail", "")
            run = runs_by_date.get(s_date)
            try:
                day_name = date.fromisoformat(s_date).strftime("%a %d %b")
            except ValueError:
                day_name = s_date
            if run is not None:
                matched.add(s_date)
                dist = f" — {run.distance_km}km done" if run.distance_km else " — done"
                lines.append(f"- [x] {day_name} — {s_type}: {s_detail}{dist}")
                continue
            is_strength = "strength" in f"{s_type} {s_detail}".lower()
            if is_strength and any(
                "strength" in t or "training" in t for t in acts_by_date.get(s_date, [])
            ):
                lines.append(f"- [x] {day_name} — {s_type}: {s_detail} — done")
                continue
            lines.append(f"- [ ] {day_name} — {s_type}: {s_detail}")
        return lines, matched

    def _write_training_week(self, week: list, runs_by_date: dict,
                             acts_by_date: dict, now: datetime) -> None:
        """Archive the plan's week to Weeks/<YYYY-Www>.md. Rewritten while it's
        the live week; once the plan moves on, the file is simply left behind —
        a frozen record of planned vs run."""
        if not week:
            return
        try:
            first = date.fromisoformat(str(week[0].get("date", "")))
        except ValueError:
            return
        # Named by DATE, not ISO week number — "2026-08-10 week" means something
        # to a human; "2026-W33" means nothing (their words, 12 Aug).
        lines = [
            f"# Week of {first.strftime('%-d %B %Y')}\n",
            f"_Updated {now.strftime('%d %b %Y, %H:%M')}_\n",
        ]
        session_lines, _matched = self._session_lines(week, runs_by_date, acts_by_date)
        lines.extend(session_lines)
        path = self._vault / _TRAINING_WEEKS_DIR / f"{first.isoformat()} week.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # --- The Watcher's window ------------------------------------------------

    def brain_changed(self, user_id, profile=None, context=None,
                      pref_rules=None, kinds=None) -> None:
        """The window into what's saved about THEM (the user's ask, 2 Sep: 'I should
        be able to see everything rather than it going into a black hole').
        Atlas/Brain/: Profile, Context, Preferences (with rule ids), Tracked
        kinds. Caller supplies the data; write-only, never raises."""
        try:
            folder = self._vault / "Atlas" / "Brain"
            folder.mkdir(parents=True, exist_ok=True)
            stamp = f"*Updated {datetime.now(self._tz).strftime('%a %-d %b, %H:%M')}*\n"

            lines = ["# Profile\n", stamp]
            if profile is not None:
                for label, val in (("Name", getattr(profile, "name", None)),
                                   ("Physical", getattr(profile, "physical_notes", None)),
                                   ("Cognitive", getattr(profile, "cognitive_notes", None))):
                    if val:
                        lines.append(f"**{label}:** {val}\n")
            else:
                lines.append("*Empty — onboarding fills this.*\n")
            (folder / "Profile.md").write_text("\n".join(lines), encoding="utf-8")

            lines = ["# Current context\n", stamp,
                     "*One line each, dated. To drop one, tell Trellis — quote it.*\n"]
            if context:
                for e in context:
                    lines.append(f"- {e.said_on.strftime('%-d %b')}: {e.text}  \n"
                                 f"  *until {e.expires_on.strftime('%-d %b')}*\n")
            else:
                lines.append("*Empty — tell Trellis what's live in your life.*\n")
            (folder / "Context.md").write_text("\n".join(lines), encoding="utf-8")

            lines = ["# Preferences\n", stamp,
                     "*One rule per line. To change one, tell Trellis — "
                     "quote the rule or its id.*\n"]
            current_domain = None
            for r in (pref_rules or []):
                if r["domain"] != current_domain:
                    current_domain = r["domain"]
                    lines.append(f"\n## {current_domain}\n")
                lines.append(f"- {r['rule']}  \n  ^`{r['id']}`\n")
            if not pref_rules:
                lines.append("*None yet.*\n")
            (folder / "Preferences.md").write_text("\n".join(lines), encoding="utf-8")

            lines = ["# Tracked kinds\n", stamp,
                     "*Every dimension ever logged — new ones cost nothing, "
                     "just mention them.*\n"]
            for k in (kinds or []):
                lines.append(f"- {k}")
            (folder / "Tracked kinds.md").write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            _log.warning("brain pages write failed", exc_info=True)

    def learn_map(self, title: str, body: str, thread_id=None) -> None:
        """One map page per Learn thread (Atlas/Maps/<title>.md). The map is
        drawn by the user in conversation; this is its window. Same write-only
        never-raise contract as every projection.

        Only the GENERATED REGION is ever replaced — the text between this
        thread's begin/end markers. Anything written above or below it by hand
        stays. A name taken by another thread, or by a page Trellis didn't
        generate, sends this map to '<title> (<id>).md' instead."""
        try:
            if not self._vault.exists():
                return
            safe = "".join(c for c in title if c.isalnum() or c in " -_'").strip() or "Untitled"
            folder = self._vault / "Atlas" / "Maps"
            folder.mkdir(parents=True, exist_ok=True)
            tag = str(thread_id) if thread_id else "map"
            region = (f"{_MAP_BEGIN.format(tag)}\n# {title}\n\n{body}\n{_MAP_END.format(tag)}")
            for path in (folder / f"{safe}.md", folder / f"{safe} ({tag[:8]}).md"):
                if not path.exists():
                    _write_atomically(path, region + "\n")
                    return
                merged = _merge_map_page(path.read_text(encoding="utf-8"), region, title, body, tag)
                if merged is not None:
                    _write_atomically(path, merged)
                    return
            _log.warning("learn map: no free page name for %r — not written", title)
        except Exception:
            _log.warning("learn map write failed", exc_info=True)

    def watcher_page(self, body: str) -> None:
        """The window into the slow mind — everything the Watcher is thinking,
        by status. Rewritten on every tick/verdict; same write-only contract."""
        try:
            if not self._vault.exists():
                return
            path = self._vault / _WATCHER_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            header = (
                "> Everything the slow mind is thinking. It speaks in chat only "
                "when something verifies — verdicts go to Trellis, not here.\n\n"
                f"*Updated {datetime.now(self._tz).strftime('%a %-d %b, %H:%M')}*\n\n"
            )
            path.write_text(header + body, encoding="utf-8")
        except Exception:
            _log.warning("obsidian: Watcher page write failed", exc_info=True)

    # --- Effort pages -------------------------------------------------------

    def effort_created(self, effort: Effort) -> None:
        try:
            path = self._effort_path(effort)
            if path is None or path.exists():
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = [f"# {effort.title}\n", f"_Intensity: {effort.intensity.value}_\n"]
            if effort.notes:
                lines.append(f"{effort.notes}\n")
            lines.append("## Research & notes\n")
            path.write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            _log.warning("obsidian: effort page write failed", exc_info=True)

    def page_exists(self, obsidian_path: str) -> bool:
        """Is this vault path already taken — by any page, whoever wrote it?"""
        try:
            return (self._vault / obsidian_path).exists()
        except Exception:
            return False

    def effort_page_removed(self, obsidian_path: str) -> str:
        """Remove an erased (empty) effort's page — only if nothing was written
        on it by hand. 'removed' | 'kept' | 'missing'. The database knows the
        effort had no captures; it cannot know what was typed into the page."""
        try:
            path = self._vault / obsidian_path
            if not path.exists():
                return "missing"
            if _has_authored_content(path.read_text(encoding="utf-8")):
                return "kept"
            path.unlink()
            return "removed"
        except Exception:
            _log.warning("obsidian: effort page removal failed", exc_info=True)
            return "kept"

    def effort_page_moved(self, old_path: str | None, effort: Effort, keep_old: bool = False) -> str:
        """Rename = move the page: write under the new name, remove the old.
        Content is preserved; a ghost is never left behind; a page already at
        the destination is never overwritten. 'moved' | 'created' | 'collision'
        | 'unchanged'."""
        try:
            new = self._effort_path(effort)
            if new is None:
                return "unchanged"
            old = (self._vault / old_path) if old_path else None
            if old is not None and old.exists() and old != new:
                if new.exists():
                    return "collision"
                new.parent.mkdir(parents=True, exist_ok=True)
                body = old.read_text(encoding="utf-8")
                lines = body.splitlines()
                if lines and lines[0].startswith("# "):
                    lines[0] = f"# {effort.title}"
                # Temp + atomic replace: a failed write (disk full) leaves the
                # old page intact and no truncated new one behind.
                _write_atomically(new, "\n".join(lines))
                if not keep_old:        # a page another effort still uses is copied, not moved
                    old.unlink()
                return "moved"
            if not new.exists():
                self.effort_created(effort)
                return "created"
            return "unchanged"
        except Exception:
            _log.warning("obsidian: effort page move failed", exc_info=True)
            return "unchanged"

    def capture_assigned(self, capture: Capture) -> None:
        if capture.effort_id is None:
            return
        try:
            effort = self._efforts.get(capture.effort_id)
            if effort is None:
                return
            path = self._effort_path(effort)
            if path is None:
                return
            if not path.exists():
                self.effort_created(effort)
            local = capture.created_at.astimezone(self._tz)
            summary = capture.summary or capture.raw[:80]
            date_link = local.strftime("%Y-%m-%d")
            line = f"- [[{date_link}]] — {summary}\n"
            with path.open("a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            _log.warning("obsidian: effort capture append failed", exc_info=True)

    def research_saved(self, capture: Capture) -> None:
        """Research/notes kept onto an effort: full text on the effort page,
        a one-line receipt in the day's log (which links back to the effort)."""
        if capture.effort_id is None:
            return
        try:
            effort = self._efforts.get(capture.effort_id)
            if effort is None:
                return
            page = self._effort_path(effort)
            if page is None:
                return
            if not page.exists():
                self.effort_created(effort)
            local = capture.created_at.astimezone(self._tz)
            body = (capture.synthesis or capture.raw).strip()
            block = f"\n---\n_{local.strftime('%d %b %Y, %H:%M')}_\n\n{body}\n"
            with page.open("a", encoding="utf-8") as f:
                f.write(block)

            # Receipt in the day's log, linking to the effort page.
            daily = self._vault / _DAILY_DIR / f"{local.strftime('%Y-%m-%d')}.md"
            daily.parent.mkdir(parents=True, exist_ok=True)
            effort_link = effort.title
            receipt = f"\n- {local.strftime('%H:%M')} · research → [[{effort_link}]]: {capture.summary or ''}\n"
            if daily.exists():
                with daily.open("a", encoding="utf-8") as f:
                    f.write(receipt)
            else:
                daily.write_text(f"# {local.strftime('%A %d %B %Y')}\n{receipt}", encoding="utf-8")
        except Exception:
            _log.warning("obsidian: research write failed", exc_info=True)

    # --- Helpers ------------------------------------------------------------

    def _effort_path(self, effort: Effort) -> Path | None:
        if not effort.obsidian_path:
            return None
        return self._vault / effort.obsidian_path

    def _fmt(self, dt: datetime | None) -> str:
        if dt is None:
            return ""
        local = dt.astimezone(self._tz)
        if local.hour == 0 and local.minute == 0:
            return local.strftime("%a %d %b")
        return local.strftime("%a %d %b %H:%M")

    def _fmt_time(self, dt: datetime | None) -> str:
        return dt.astimezone(self._tz).strftime("%H:%M") if dt else ""

    def _fmt_date(self, dt: datetime | None) -> str:
        return dt.astimezone(self._tz).strftime("%a %d %b") if dt else ""


def _timeline(states: list, tz: tzinfo) -> str:
    """The day's actual curve: each scored entry at its felt time, in order,
    e.g. "09:12 e2/m4 → 12:54 e1/m1". No averaging — a switch shows as a switch."""
    points = []
    for s in states:
        scores = "/".join(
            p for p in (
                f"e{s.energy}" if s.energy else "",
                f"m{s.mood}" if s.mood else "",
            ) if p
        )
        if not scores:
            continue
        points.append(f"{s.felt_at.astimezone(tz).strftime('%H:%M')} {scores}")
    return " → ".join(points)
