"""What can be done directly, with no model turn.

A command is a save, not a conversation: the list of commands, what each one
does, and the small fixed grammar that reads a time. Nothing here knows which
door it was typed at — a door passes the words in and shows what comes back
(text, and buttons as (label, data) pairs).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import uuid4

from trellis.core_profile import WORD_LIMIT


def _after_command(text: str | None) -> str:
    """'/task buy milk' → 'buy milk'; '/task@TrellisBot buy milk' too."""
    return " ".join((text or "").split()[1:])


# (name, usage, one-line blurb) — the "/" menu Telegram shows, and /help's text.
COMMANDS: tuple[tuple[str, str, str], ...] = (
    ("task", "/task <what>", "save a task at once"),
    ("tasks", "/tasks", "open tasks, a Done button each"),
    ("remind", "/remind [when] <what>", "set a reminder; no time → pick one"),
    ("checkin", "/checkin [when] <instruction>", "a reminder that wakes Trellis to run it"),
    ("reminders", "/reminders", "everything scheduled; cancel or edit each"),
    ("checkins", "/checkins", "just the check-ins; cancel or edit each"),
    ("clear", "/clear", "clear the chat: what was said before this point is no longer read; what's saved stays"),
    ("prefs", "/prefs [house]", "your rules for how Trellis talks and works; ✕ removes one"),
    ("pref", "/pref [house] <rule>", "add a rule, 10 words at most; house = move, sense, focus or learn, else it applies everywhere"),
    ("brain", "/brain [life|move]", "what Trellis holds about you — life lines and the coach's memory; ✕ removes one"),
    ("help", "/help", "this list"),
)


def help_text() -> str:
    lines = ["Commands save or show without a conversation:"]
    lines += [f"{usage} — {blurb}" for _, usage, blurb in COMMANDS]
    lines.append("Times: 18:30, 9am, tomorrow 9, tonight, fri 10:00, in 45m, in 2h; add daily or weekly to repeat.")
    lines.append("To change a reminder or check-in, send it again with the same first sentence: it replaces the old one.")
    lines.append("To change a rule, ✕ the old one in /prefs and /pref the new one.")
    lines.append("Everything else you send is a conversation.")
    return "\n".join(lines)


Buttons = list[tuple[str, str]]          # (label, callback data) — data stays under Telegram's 64 bytes
_LIST_CAP = 15                            # rows (and buttons) one screen shows
_RULES_CAP = 40                           # rules shown at once (a ✕ each; Telegram allows 100 buttons)
_HOUSES = ("move", "sense", "focus", "learn")
_BRAIN_SECTIONS = ("life", "move")
_MEMORY_PAGE = 25                         # coach's memories a page: entries have no word cap, a message has 4096 chars
_LINE_CUT = 120                           # a listing shows fragments and says so; the ✕ shows the whole


def _cut(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _LINE_CUT else text[:_LINE_CUT - 1].rstrip() + "…"


class QuickWrites:
    """Saves and reads without a model turn (the user's design, Oct 2026,
    `docs/COACHING.md` "Writes without a turn"). `/task <what>` lands on the task
    repo. `/remind [when] <what>` and `/checkin [when] <instruction>` set at once
    when a time is written, else offer times as buttons. `/tasks` lists open
    tasks with a Done button each; `/reminders` lists what is scheduled with a
    Cancel button each. Decided in Python, like a press on a card. Offers are
    held in this process for half an hour — a restart forgets them and the
    press says so."""

    OFFER_TTL = timedelta(minutes=30)

    def __init__(self, tasks, reminders, tz, history=None, preferences=None, brain_changed=None,
                 context=None, athlete=None) -> None:
        self._tasks = tasks
        self._reminders = reminders
        self._tz = tz
        self._history = history                  # for /clear (née /fresh); None = the command says it can't
        self._prefs = preferences                # the preference rows; None = /prefs and /pref say they can't
        self._brain_changed = brain_changed      # optional hook after a rule changes; may be None
        self._context = context                  # life-context lines (CurrentContextService); None = /brain says it can't
        self._athlete = athlete                  # the coach's memory (MoveService.athlete / retire_entry); may be None
        self._offers: dict[str, tuple] = {}     # token -> (user_id, label, kind, recurrence, (when, ...), offered_at)

    # --- rules (preferences) --------------------------------------------------------
    # A rule the model proposes needs their press (migration 034). A rule THEY type
    # is their press: saved at once, shaped only as the model's would be — ten words.

    def prefs(self, user_id, text: str, now: datetime) -> tuple[str, Buttons]:
        if self._prefs is None:
            return "Rules aren't wired here.", []
        house = " ".join(text.split()).lower()
        if house and house not in _HOUSES:
            return f"Houses: {', '.join(_HOUSES)} — or no house for all your rules.", []
        rules = self._prefs.list_rules(user_id, house or None)
        if not rules:
            return ("No rules yet." if not house else f"No {house} rules yet.") + " /pref <rule> adds one.", []
        # The whole rule is in the text (a button label is cut at the screen's
        # edge, 17 Nov 2026); the buttons carry its number. A house at a time
        # (/prefs learn) fits one screen.
        lines, buttons, current = [f"Your rules ({len(rules)}):"], [], None
        for n, r in enumerate(rules[:_RULES_CAP], start=1):
            if r["domain"] != current:
                current = r["domain"]
                lines.append("")
                lines.append("EVERYWHERE, every turn:" if current == "global" else f"{current.upper()}, only in that house:")
            lines.append(f"{n}. {r['rule']}")
            buttons.append((f"✕ {n}", f"qw:unrule:{r['id'].hex}"))
        lines.append("")
        lines.append("✕ with the number removes that rule. To change one: ✕ it, then /pref the new wording."
                     + ("" if house else " One house at a time fits a screen: /prefs learn."))
        if len(rules) > _RULES_CAP:
            lines.append(f"… and {len(rules) - _RULES_CAP} more — /prefs <house> shows a house's own")
        return "\n".join(lines), buttons

    def pref(self, user_id, text: str, now: datetime) -> str:
        if self._prefs is None:
            return "Rules aren't wired here."
        words = text.split()
        house = "global"
        if words and words[0].lower() in _HOUSES:
            house, words = words[0].lower(), words[1:]
        rule = " ".join(words)
        if not rule:
            return ("Usage: /pref [house] <rule> — e.g. /pref A good run gets said so first, then the numbers. "
                    f"Houses: {', '.join(_HOUSES)}; none = everywhere. Ten words at most.")
        if len(words) > WORD_LIMIT:
            return (f"That's {len(words)} words; a rule is {WORD_LIMIT} at most — one line the model reads "
                    "every turn, not a paragraph. Shorten it and send again.")
        self._prefs.add_rule(user_id, house, rule)
        self._refresh(user_id)
        where = "everywhere" if house == "global" else f"in {house}"
        return f"✓ Rule, {where}: {rule}"

    def _unrule(self, user_id, rule_hex: str, now: datetime) -> tuple[str, Buttons]:
        from uuid import UUID
        try:
            removed = self._prefs.remove_rule(user_id, UUID(hex=rule_hex)) if self._prefs else False
        except ValueError:
            removed = False
        if removed:
            self._refresh(user_id)
        head = "✕ Removed." if removed else "That rule was already gone."
        text, buttons = self.prefs(user_id, "", now)
        return f"{head}\n\n{text}", buttons

    def _refresh(self, user_id) -> None:
        if self._brain_changed is None:
            return
        try:
            self._brain_changed(user_id)
        except Exception:
            logging.getLogger(__name__).warning("the after-change hook failed", exc_info=True)

    # --- the brain: what Trellis holds about them, a ✕ each (23 Nov 2026) ----------------
    # Trust needs sight. The two stores the model writes about the person and reads back
    # every turn — life lines (every turn) and the coach's memory (every Move turn) — are
    # listed in full and pruned by a press, no model. A life line is removed; a memory is
    # never edited, so it is RETIRED with the reason, and the chain keeps it.

    def brain(self, user_id, text: str, now: datetime) -> tuple[str, Buttons]:
        words = " ".join(text.split()).lower().split()
        section = words[0] if words and words[0] in _BRAIN_SECTIONS else None
        if words and section is None:
            return "Sections: /brain life (lines read every turn), /brain move (the coach's memory) — or /brain for both.", []
        page = int(words[1]) if len(words) > 1 and words[1].isdigit() and int(words[1]) > 0 else 1
        today = now.astimezone(self._tz).date()
        lines, buttons = ["What Trellis holds about you:"], []
        n = 0
        if section in (None, "life"):
            lines.append("")
            if self._context is None:
                lines.append("LIFE: not wired here.")
            else:
                live = sorted(self._context.live(user_id, today), key=lambda e: (e.said_on, e.text))
                lines.append(f"LIFE, read every turn ({len(live)}; each lapses on its own):")
                if not live:
                    lines.append("nothing.")
                for e in live:
                    n += 1
                    lines.append(f"{n}. {_cut(e.text)} — until {e.expires_on:%-d %b}")
                    buttons.append((f"✕ {n}", f"qw:unlife:{e.id.hex}"))
        if section in (None, "move"):
            lines.append("")
            if self._athlete is None:
                lines.append("COACH'S MEMORY: not wired here.")
            else:
                entries = self._athlete.athlete(user_id, live_only=True)
                lines.append(f"COACH'S MEMORY (Move), read when you talk training ({len(entries)}):")
                if not entries:
                    lines.append("nothing.")
                start = (page - 1) * _MEMORY_PAGE
                shown = entries[start:start + _MEMORY_PAGE]
                if entries and not shown:
                    lines.append(f"no page {page}.")
                for e in shown:
                    n += 1
                    lines.append(f"{n}. {e.noted_on:%-d %b} · {e.basis} · {_cut(e.text)}")
                    buttons.append((f"✕ {n}", f"qw:unmem:{e.id.hex}:{page}"))
                if len(entries) > start + _MEMORY_PAGE:
                    lines.append(f"… and {len(entries) - start - _MEMORY_PAGE} more: /brain move {page + 1}")
        lines.append("")
        lines.append("✕ with the number removes a life line, or retires a memory (kept as retired, with the reason "
                     "\"removed by you\"). A line is cut here to fit; the ✕ shows it whole."
                     + ("" if section else " One section fits a screen: /brain life, /brain move."))
        return "\n".join(lines), buttons

    def _unlife(self, user_id, entry_hex: str, now: datetime) -> tuple[str, Buttons]:
        from uuid import UUID
        try:
            removed = self._context.forget(user_id, UUID(hex=entry_hex)) if self._context else False
        except ValueError:
            removed = False
        if removed:
            self._refresh(user_id)
        head = "✕ Removed." if removed else "That line was already gone."
        text, buttons = self.brain(user_id, "life", now)
        return f"{head}\n\n{text}", buttons

    def _unmem(self, user_id, rest: str, now: datetime) -> tuple[str, Buttons]:
        from uuid import UUID
        entry_hex, _, page = rest.partition(":")
        head = "That memory was already gone."
        if self._athlete is not None:
            try:
                entry = self._athlete.retire_entry(user_id, UUID(hex=entry_hex), because="removed by you, from /brain", now=now)
                head = f"✕ Retired: {entry.text}"
            except (ValueError, LookupError):
                pass
            except Exception as e:                       # NoSuchEntry is the service's own
                if type(e).__name__ != "NoSuchEntry":
                    raise
        text, buttons = self.brain(user_id, f"move {page or 1}", now)
        return f"{head}\n\n{text}", buttons

    # --- writes ------------------------------------------------------------------

    def fresh(self, user_id, now: datetime) -> str:
        """A fresh start (15 Nov 2026): a long, tangled chat was confusing the
        next turn. The verbatim window opens here from now on. Nothing is
        deleted — the stores are the truth, and recall still reads the past."""
        if self._history is None:
            return "Can't start fresh here — the conversation history isn't wired."
        self._history.cut(user_id)                # the database stamps it, on the clock that stamps the turns
        return ("✓ Cleared. Trellis no longer reads the chat before this point. "
                "Nothing is deleted: what's saved stays, and recall can still find what was said.")

    def task(self, user_id, text: str, now: datetime) -> str:
        title = " ".join(text.split())
        if not title:
            return "Usage: /task <what> — saved as a task straight away, no conversation."
        task = self._tasks.create(user_id, title, now=now)
        return f"✓ Task: {task.title}"

    def remind(self, user_id, text: str, now: datetime, *, check_in: bool = False) -> tuple[str, Buttons]:
        """A time written in the text sets it now; none offers the buttons."""
        command = "/checkin" if check_in else "/remind"
        noun = "Check-in" if check_in else "Reminder"
        parsed = parse_when(text, now.astimezone(self._tz))
        label = " ".join(parsed.rest.split())
        if not label:
            return (f"Usage: {command} [when] <what> — e.g. {command} 18:30 …, {command} tomorrow 9 …, "
                    f"{command} in 45m …, {command} fri 10:00 …, add daily/weekly to repeat. "
                    f"No time: pick one from the buttons."), []
        kind = "check_in" if check_in else "remind"
        if parsed.when is not None:
            if parsed.when <= now:
                return f"{_say_when(parsed.when, self._tz, now)} has passed — pick a time ahead.", []
            replaced = self._replace_same_name(user_id, label, kind)
            reminder = self._reminders.set(user_id, label, parsed.when, recurrence=parsed.recurrence, kind=kind, now=now)
            return _set_line(noun, reminder, self._tz, now) + replaced, []
        self._sweep(now)
        token = uuid4().hex[:10]
        offers = remind_offers(now.astimezone(self._tz))
        self._offers[token] = (user_id, label, kind, parsed.recurrence, tuple(w for _, w in offers), now)
        buttons = [(name, f"qw:{token}:{i}") for i, (name, _) in enumerate(offers)]
        buttons.append(("Cancel", f"qw:{token}:x"))
        repeat = f" ({parsed.recurrence})" if parsed.recurrence else ""
        return f"{noun}: {label}{repeat}\nWhen?", buttons

    # --- reads, with the one button each row needs ------------------------------------

    def tasks(self, user_id, now: datetime) -> tuple[str, Buttons]:
        open_tasks = self._tasks.list_open(user_id)
        if not open_tasks:
            return "No open tasks.", []
        open_tasks.sort(key=lambda t: (t.due_at is None, t.due_at or now, t.created_at))
        shown = open_tasks[:_LIST_CAP]
        lines = [f"Open tasks ({len(open_tasks)}):"]
        for t in shown:
            due = f" — due {_say_day(t.due_at, self._tz, now)}" if t.due_at else ""
            lines.append(f"• {t.title}{due}")
        if len(open_tasks) > _LIST_CAP:
            lines.append(f"… and {len(open_tasks) - _LIST_CAP} more")
        lines.append("Press one to mark it done.")
        buttons = [(f"✓ {_short(t.title)}", f"qw:done:{t.id.hex}") for t in shown]
        return "\n".join(lines), buttons

    def reminders(self, user_id, now: datetime, *, only_check_ins: bool = False) -> tuple[str, Buttons]:
        scheduled = self._reminders.all_scheduled(user_id)
        if only_check_ins:
            scheduled = [r for r in scheduled if r.kind == "check_in"]
        if not scheduled:
            return ("No check-ins scheduled." if only_check_ins else "Nothing scheduled."), []
        scheduled.sort(key=lambda r: r.remind_at)
        shown = scheduled[:_LIST_CAP]
        lines = [f"{'Check-ins' if only_check_ins else 'Scheduled'} ({len(scheduled)}):"]
        for r in shown:
            mark = "↻ " if r.kind == "check_in" else ""
            repeat = f", {r.recurrence}" if r.recurrence else ""
            lines.append(f"• {mark}{r.label} — {_say_when(r.remind_at, self._tz, now)}{repeat}")
        if len(scheduled) > _LIST_CAP:
            lines.append(f"… and {len(scheduled) - _LIST_CAP} more")
        lines.append("↻ = a check-in Trellis runs. ✕ cancels; ✎ hands you the command to change and resend.")
        buttons: Buttons = []
        for r in shown:
            buttons.append((f"✕ {_short(r.label, 22)}", f"qw:cancel:{r.id.hex}"))
            buttons.append(("✎ edit", f"qw:edit:{r.id.hex}"))
        return "\n".join(lines), buttons

    # --- presses ------------------------------------------------------------------

    @staticmethod
    def is_mine(data: str) -> bool:
        return data.startswith("qw:")

    def press(self, user_id, data: str, now: datetime) -> tuple[str, Buttons]:
        """What a press does, and what the message should now show. An empty
        button list means the matter is settled and the buttons go."""
        _, kind, rest = (data.split(":", 2) + ["", ""])[:3]
        if kind == "done":
            return self._done(user_id, rest, now)
        if kind == "cancel":
            return self._cancel(user_id, rest, now)
        if kind == "edit":
            return self._edit(user_id, rest, now)
        if kind == "unrule":
            return self._unrule(user_id, rest, now)
        if kind == "unlife":
            return self._unlife(user_id, rest, now)
        if kind == "unmem":
            return self._unmem(user_id, rest, now)
        return self._choose(user_id, kind, rest, now)

    def _done(self, user_id, task_hex: str, now: datetime) -> tuple[str, Buttons]:
        from uuid import UUID
        try:
            task = self._tasks.complete(user_id, UUID(hex=task_hex), now=now)
        except (ValueError, LookupError):
            text, buttons = self.tasks(user_id, now)
            return f"That task isn't open any more.\n\n{text}", buttons
        text, buttons = self.tasks(user_id, now)
        return f"✓ Done: {task.title}\n\n{text}", buttons

    def _cancel(self, user_id, reminder_hex: str, now: datetime) -> tuple[str, Buttons]:
        from uuid import UUID
        try:
            cancelled = self._reminders.cancel(UUID(hex=reminder_hex))
        except ValueError:
            cancelled = False
        head = "✕ Cancelled." if cancelled else "That one wasn't scheduled any more."
        text, buttons = self.reminders(user_id, now)
        return f"{head}\n\n{text}", buttons

    def _choose(self, user_id, token: str, choice: str, now: datetime) -> tuple[str, Buttons]:
        held = self._offers.pop(token, None)
        if held is None or held[0] != user_id:
            return "That offer has expired — send /remind again.", []
        _, label, kind, recurrence, whens, _offered = held
        if choice == "x":
            return "Cancelled — nothing set.", []
        try:
            when = whens[int(choice)]
        except (ValueError, IndexError):
            return "That offer has expired — send /remind again.", []
        if when <= now:
            return "That time has passed — send /remind again.", []
        replaced = self._replace_same_name(user_id, label, kind)
        reminder = self._reminders.set(user_id, label, when, recurrence=recurrence, kind=kind, now=now)
        return _set_line("Check-in" if kind == "check_in" else "Reminder", reminder, self._tz, now) + replaced, []

    def _replace_same_name(self, user_id, label: str, kind: str) -> str:
        """Editing is resending: a new one whose NAME (its first sentence) matches
        a scheduled one of the same kind takes its place. Says what it replaced."""
        name = _name_of(label)
        gone = [r for r in self._reminders.all_scheduled(user_id)
                if r.kind == kind and _name_of(r.label) == name]
        for r in gone:
            self._reminders.cancel(r.id)
        return f"\n(replaced the earlier “{name}”)" if gone else ""

    def _edit(self, user_id, reminder_hex: str, now: datetime) -> tuple[str, Buttons]:
        """Hand back the command that would set this one, to copy, change and
        resend — sending it replaces this one because the name matches."""
        from uuid import UUID
        try:
            wanted = UUID(hex=reminder_hex)
        except ValueError:
            wanted = None
        reminder = next((r for r in self._reminders.all_scheduled(user_id) if r.id == wanted), None)
        if reminder is None:
            text, buttons = self.reminders(user_id, now)
            return f"That one isn't scheduled any more.\n\n{text}", buttons
        command = command_for(reminder, self._tz, now)
        if command is None:
            return ("That one is set for a date the commands can't write. Cancel it here and set the new one, "
                    "or just tell me the change in a message."), []
        return ("Copy this, change what you want, and send it. Sending it replaces the current one "
                "(same name = same reminder):\n\n" + command), []

    def _sweep(self, now: datetime) -> None:
        for token, held in list(self._offers.items()):
            if now - held[-1] > self.OFFER_TTL:
                del self._offers[token]


def remind_offers(now_local: datetime) -> list[tuple[str, datetime]]:
    """The times offered when none was written, from the user's clock: soon,
    tonight if there is still an evening, and tomorrow morning and evening."""
    offers = [("In 1 hour", now_local + timedelta(hours=1)), ("In 3 hours", now_local + timedelta(hours=3))]
    tonight = now_local.replace(hour=20, minute=0, second=0, microsecond=0)
    if tonight - now_local >= timedelta(minutes=30):
        offers.append(("Tonight 20:00", tonight))
    tomorrow = (now_local + timedelta(days=1)).replace(second=0, microsecond=0)
    offers.append(("Tomorrow 09:00", tomorrow.replace(hour=9, minute=0)))
    offers.append(("Tomorrow 18:00", tomorrow.replace(hour=18, minute=0)))
    return offers


# --- a small fixed grammar for "when" — read by Python, never guessed --------------

@dataclass(frozen=True)
class When:
    when: datetime | None       # None = no time written: offer the buttons
    recurrence: str | None      # daily | weekly | monthly | yearly | None
    rest: str                   # the words that were not the time: the label


_WEEKDAYS = {"mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
             "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4, "friday": 4,
             "sat": 5, "saturday": 5, "sun": 6, "sunday": 6}
_RECURRENCE = {"daily": "daily", "weekly": "weekly", "monthly": "monthly", "yearly": "yearly",
               "everyday": "daily", "every day": "daily", "every week": "weekly"}
_CLOCK = re.compile(r"^(\d{1,2})(?::(\d{2}))?(am|pm|h)?$")
_SPAN = re.compile(r"^(\d+)\s*(m|min|mins|minutes?|h|hr|hrs|hours?)$")
_DEFAULT_HOUR = 9


def parse_when(text: str, now_local: datetime) -> When:
    """Reads a time from the START of the text, and a repeat word from its start
    or end: `18:30`, `9am`, `tomorrow 9`, `tonight`, `fri 10:00`, `in 45m`,
    `in 2h`, with `daily`/`weekly`/… anywhere at the edges. Anything else is
    the label — the buttons take over. `18:30` means today if still ahead,
    otherwise tomorrow."""
    words = text.split()
    recurrence = None
    # a repeat word at either edge…
    for edge in (0, -1):
        if words and words[edge].lower() in _RECURRENCE:
            recurrence = _RECURRENCE[words.pop(edge).lower()]
            break
    if len(words) >= 2 and " ".join(w.lower() for w in words[:2]) in _RECURRENCE:
        recurrence = _RECURRENCE[" ".join(w.lower() for w in words[:2])]
        words = words[2:]
    when, used = _read_time(words, now_local)
    # …or straight after the time: "07:30 daily brief me"
    if when is not None and recurrence is None and used < len(words) and words[used].lower() in _RECURRENCE:
        recurrence = _RECURRENCE[words[used].lower()]
        used += 1
    return When(when=when, recurrence=recurrence, rest=" ".join(words[used:]))


def _read_time(words: list[str], now_local: datetime) -> tuple[datetime | None, int]:
    if not words:
        return None, 0
    first = words[0].lower()
    if first == "in" and len(words) >= 2:
        span, used = _read_span(words[1:])
        if span is not None:
            return (now_local + span).replace(second=0, microsecond=0), 1 + used
        return None, 0
    if first == "tonight":
        return now_local.replace(hour=20, minute=0, second=0, microsecond=0), 1
    if first == "tomorrow":
        day = (now_local + timedelta(days=1)).date()
        clock, used = _read_clock(words[1:], bare_hour=True)
        return _at(day, clock or (_DEFAULT_HOUR, 0), now_local), 1 + used
    if first in _WEEKDAYS:
        ahead = (_WEEKDAYS[first] - now_local.weekday()) % 7 or 7
        day = (now_local + timedelta(days=ahead)).date()
        clock, used = _read_clock(words[1:], bare_hour=True)
        return _at(day, clock or (_DEFAULT_HOUR, 0), now_local), 1 + used
    clock, used = _read_clock(words)
    if clock is not None:
        when = _at(now_local.date(), clock, now_local)
        if when <= now_local:
            when = _at((now_local + timedelta(days=1)).date(), clock, now_local)
        return when, used
    return None, 0


def _read_clock(words: list[str], *, bare_hour: bool = False) -> tuple[tuple[int, int] | None, int]:
    """'18:30' | '9am' | '9:30pm' | '9h' → (hour, minute). A bare number ('3')
    is a time only after 'tomorrow' or a weekday, where '9' is plainly nine
    o'clock; on its own it is a count ('3 eggs')."""
    if not words:
        return None, 0
    m = _CLOCK.match(words[0].lower())
    if not m:
        return None, 0
    hour, minute, suffix = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    used = 1
    if suffix is None and len(words) >= 2 and words[1].lower() in ("am", "pm"):
        suffix, used = words[1].lower(), 2
    if suffix is None and m.group(2) is None and not bare_hour:
        return None, 0
    if suffix == "pm" and hour < 12:
        hour += 12
    if suffix == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None, 0
    return (hour, minute), used


def _read_span(words: list[str]) -> tuple[timedelta | None, int]:
    joined = words[0].lower() + (words[1].lower() if len(words) >= 2 and words[1][:1].isalpha() else "")
    used = 2 if len(words) >= 2 and words[1][:1].isalpha() and not _SPAN.match(words[0].lower()) else 1
    m = _SPAN.match(joined) or _SPAN.match(words[0].lower())
    if not m:
        return None, 0
    n, unit = int(m.group(1)), m.group(2)
    return (timedelta(minutes=n) if unit.startswith("m") else timedelta(hours=n)), used


def _at(day: date, clock: tuple[int, int], like: datetime) -> datetime:
    return datetime(day.year, day.month, day.day, clock[0], clock[1], tzinfo=like.tzinfo)


# --- how a time is said back ------------------------------------------------------

def _say_when(dt: datetime, tz, now: datetime) -> str:
    local, today = dt.astimezone(tz), now.astimezone(tz).date()
    clock = local.strftime("%H:%M")
    if local.date() == today:
        return f"today {clock}"
    if local.date() == today + timedelta(days=1):
        return f"tomorrow {clock}"
    if 0 < (local.date() - today).days < 7:
        return f"{local.strftime('%a')} {clock}"
    return f"{local.strftime('%a %d %b')} {clock}"


def _say_day(dt: datetime, tz, now: datetime) -> str:
    local, today = dt.astimezone(tz).date(), now.astimezone(tz).date()
    if local == today:
        return "today"
    if local == today + timedelta(days=1):
        return "tomorrow"
    if local < today:
        return f"{local.strftime('%d %b')} (overdue)"
    if (local - today).days < 7:
        return local.strftime("%a")
    return local.strftime("%d %b")


def _set_line(noun: str, reminder, tz, now: datetime) -> str:
    repeat = f", {reminder.recurrence}" if reminder.recurrence else ""
    return f"✓ {noun}: {reminder.label} — {_say_when(reminder.remind_at, tz, now)}{repeat}"


def _short(text: str, width: int = 28) -> str:
    return text if len(text) <= width else text[:width - 1].rstrip() + "…"


def _name_of(label: str) -> str:
    """A reminder's NAME is its first sentence: "The World Today. Build on…" is
    The World Today; "call the dentist" is itself."""
    first = re.split(r"[.!?:]\s|[.!?:]$", label.strip(), maxsplit=1)[0]
    return " ".join(first.split()).lower()


_WEEKDAY_WORDS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def command_for(reminder, tz, now: datetime) -> str | None:
    """The command that would set this reminder as it stands — the grammar in
    reverse. None when its date can't be written in that grammar (a one-off
    more than a week out, or a monthly/yearly repeat)."""
    local = reminder.remind_at.astimezone(tz)
    clock = local.strftime("%H:%M")
    recurrence = reminder.recurrence
    if recurrence == "daily":
        when = f"{clock} daily"
    elif recurrence == "weekly":
        when = f"{_WEEKDAY_WORDS[local.weekday()]} {clock} weekly"
    elif recurrence:
        return None
    else:
        today = now.astimezone(tz).date()
        days = (local.date() - today).days
        if days == 0:
            when = clock
        elif days == 1:
            when = f"tomorrow {clock}"
        elif 1 < days < 7:
            when = f"{_WEEKDAY_WORDS[local.weekday()]} {clock}"
        else:
            return None
    command = "/checkin" if reminder.kind == "check_in" else "/remind"
    return f"{command} {when} {reminder.label}"
