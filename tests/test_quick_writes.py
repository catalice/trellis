"""A command is a save, not a conversation: /task, /remind, /checkin, /tasks and
/reminders land without a model turn (the user's design, Oct 2026). Decided in
Python, like a press. A time is READ from a small fixed grammar, never guessed."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from trellis.core_telegram import (
    COMMANDS, QuickWrites, _after_command, _name_of, command_for, help_text, parse_when, remind_offers,
)

TZ = ZoneInfo("Europe/Madrid")
UID = uuid4()
MORNING = datetime(2026, 11, 9, 10, 0, tzinfo=TZ)      # Monday 10:00 local
EVENING = datetime(2026, 11, 9, 19, 45, tzinfo=TZ)


class _Tasks:
    def __init__(self, open_tasks=()):
        self.created, self.completed = [], []
        self._open = list(open_tasks)
    def create(self, user_id, title, *, now):
        self.created.append((user_id, title))
        return SimpleNamespace(title=title)
    def list_open(self, user_id):
        return list(self._open)
    def complete(self, user_id, task_id, *, now):
        for t in self._open:
            if t.id == task_id:
                self._open.remove(t); self.completed.append(t.title)
                return t
        raise LookupError(task_id)


class _Reminders:
    def __init__(self, scheduled=()):
        self.set_calls, self.cancelled = [], []
        self._scheduled = list(scheduled)
    def set(self, user_id, label, remind_at, *, now, recurrence=None, kind="remind", **kw):
        self.set_calls.append((user_id, label, remind_at, recurrence, kind))
        return SimpleNamespace(label=label, remind_at=remind_at, recurrence=recurrence, kind=kind)
    def all_scheduled(self, user_id):
        return list(self._scheduled)
    def cancel(self, reminder_id):
        before = len(self._scheduled)
        self._scheduled = [r for r in self._scheduled if r.id != reminder_id]
        self.cancelled.append(reminder_id)
        return len(self._scheduled) < before


def _task(title, due=None):
    return SimpleNamespace(id=uuid4(), title=title, due_at=due, created_at=MORNING)


def _reminder(label, at, kind="remind", recurrence=None):
    return SimpleNamespace(id=uuid4(), label=label, remind_at=at, kind=kind, recurrence=recurrence)


class _History:
    def __init__(self):
        self.cuts = []
    def cut(self, user_id, at=None):
        self.cuts.append(user_id)


class _Prefs:
    def __init__(self, rules=()):
        self.rules = [dict(r) for r in rules]
    def list_rules(self, user_id, domain=None):
        return [r for r in self.rules if domain is None or r["domain"] == domain]
    def add_rule(self, user_id, domain, rule):
        self.rules.append({"id": uuid4(), "domain": domain, "rule": rule})
    def remove_rule(self, user_id, rule_id):
        before = len(self.rules)
        self.rules = [r for r in self.rules if r["id"] != rule_id]
        return len(self.rules) < before


class _Context:
    """Life lines: live(user_id, today) and forget(user_id, id), as CurrentContextService has them."""
    def __init__(self, lines=()):
        self.lines = list(lines)
    def live(self, user_id, today):
        return list(self.lines)
    def forget(self, user_id, entry_id):
        before = len(self.lines)
        self.lines = [e for e in self.lines if e.id != entry_id]
        return len(self.lines) < before


class _Athlete:
    """The coach's memory: athlete(user_id, live_only=True) and retire_entry(...), as MoveService has them."""
    def __init__(self, entries=()):
        self.entries, self.retired = list(entries), []
    def athlete(self, user_id, *, live_only=True):
        return list(self.entries)
    def retire_entry(self, user_id, entry_id, *, because, now):
        for e in self.entries:
            if e.id == entry_id:
                self.entries.remove(e); self.retired.append((e.text, because))
                return e
        raise LookupError(entry_id)


def _line(text, said, lapses):
    return SimpleNamespace(id=uuid4(), text=text, said_on=said, expires_on=lapses)


def _memory(text, noted, basis="said"):
    return SimpleNamespace(id=uuid4(), text=text, noted_on=noted, basis=basis)


def _quick(tasks=None, reminders=None, history=None, prefs=None, brain_changed=None, context=None, athlete=None):
    tasks = tasks or _Tasks()
    reminders = reminders or _Reminders()
    return QuickWrites(tasks, reminders, TZ, history=history, preferences=prefs, brain_changed=brain_changed,
                       context=context, athlete=athlete), tasks, reminders


class TestTheBrain:
    """/brain (23 Nov 2026): the two stores the model writes about the person and reads back
    every turn, listed whole with a ✕ each, no model. A life line is removed; a memory is
    retired with the reason, never edited. Trust needs sight."""

    def test_both_sections_are_listed_and_numbered_through(self):
        from datetime import date
        context = _Context([_line("Away Thursday to Sunday.", date(2026, 11, 9), date(2026, 11, 23)),
                            _line("Period due this week.", date(2026, 11, 8), date(2026, 11, 22))])
        athlete = _Athlete([_memory("Wants variety in quality sessions, not the same 400s each week.", date(2026, 10, 21)),
                            _memory("Easy runs needn't be equal length.", date(2026, 11, 2), basis="hypothesis")])
        quick, _, _ = _quick(context=context, athlete=athlete)
        text, buttons = quick.brain(UID, "", EVENING)
        assert text.splitlines()[:9] == [
            "What Trellis holds about you:", "",
            "LIFE, read every turn (2; each lapses on its own):",
            "1. Period due this week. — until 22 Nov",
            "2. Away Thursday to Sunday. — until 23 Nov", "",
            "COACH'S MEMORY (Move), read when you talk training (2):",
            "3. 21 Oct · said · Wants variety in quality sessions, not the same 400s each week.",
            "4. 2 Nov · hypothesis · Easy runs needn't be equal length."]
        assert [label for label, _ in buttons] == ["✕ 1", "✕ 2", "✕ 3", "✕ 4"]
        assert buttons[0][1] == f"qw:unlife:{context.lines[1].id.hex}"          # the earlier-said line is 1
        assert buttons[2][1] == f"qw:unmem:{athlete.entries[0].id.hex}:1"
        only_life, life_buttons = quick.brain(UID, "life", EVENING)
        assert "COACH'S MEMORY" not in only_life and len(life_buttons) == 2
        assert quick.brain(UID, "kitchen", EVENING)[0].startswith("Sections: /brain life")

    def test_a_life_line_is_removed_by_its_press_and_the_vault_refreshed(self):
        from datetime import date
        context, refreshed = _Context([_line("Away Thursday to Sunday.", date(2026, 11, 9), date(2026, 11, 23))]), []
        quick, _, _ = _quick(context=context, athlete=_Athlete(), brain_changed=refreshed.append)
        gone = context.lines[0].id
        text, buttons = quick.press(UID, f"qw:unlife:{gone.hex}", EVENING)
        assert text.startswith("✕ Removed.") and "nothing." in text and buttons == [] and refreshed == [UID]
        again, _ = quick.press(UID, f"qw:unlife:{gone.hex}", EVENING)
        assert again.startswith("That line was already gone.")

    def test_a_memory_is_retired_with_the_reason_never_deleted(self):
        from datetime import date
        athlete = _Athlete([_memory("4-min reps feel harder than 400s. Start conservative, speed up next time.", date(2026, 10, 28)),
                            _memory("Hills are a flavour on an easy run.", date(2026, 10, 14))])
        quick, _, _ = _quick(context=_Context(), athlete=athlete)
        gone = athlete.entries[0].id
        text, buttons = quick.press(UID, f"qw:unmem:{gone.hex}:1", EVENING)
        assert text.startswith("✕ Retired: 4-min reps feel harder than 400s. Start conservative, speed up next time.")
        assert athlete.retired == [("4-min reps feel harder than 400s. Start conservative, speed up next time.", "removed by you, from /brain")]
        assert "Hills are a flavour" in text and [label for label, _ in buttons] == ["✕ 1"]
        again, _ = quick.press(UID, f"qw:unmem:{gone.hex}:1", EVENING)
        assert again.startswith("That memory was already gone.")

    def test_a_long_memory_is_paged_and_cut_in_the_listing(self):
        from datetime import date
        athlete = _Athlete([_memory(f"memory {i} " + "x" * 130, date(2026, 10, 1)) for i in range(30)])
        quick, _, _ = _quick(context=_Context(), athlete=athlete)
        text, buttons = quick.brain(UID, "move", EVENING)
        assert len(buttons) == 25 and "… and 5 more: /brain move 2" in text and "x…" in text and "x" * 130 not in text
        page_2, buttons_2 = quick.brain(UID, "move 2", EVENING)
        assert len(buttons_2) == 5 and buttons_2[0][1].endswith(":2") and "more:" not in page_2


class TestRules:
    """A rule the model proposes needs their press; a rule THEY type is the press.
    Saved at once, shaped like the model's would be: ten words."""

    def test_a_typed_rule_is_saved_everywhere_and_the_vault_refreshed(self):
        prefs, refreshed = _Prefs(), []
        quick, _, _ = _quick(prefs=prefs, brain_changed=refreshed.append)
        text = quick.pref(UID, "A good run gets said so first, then the numbers.", EVENING)
        assert text == "✓ Rule, everywhere: A good run gets said so first, then the numbers."
        assert prefs.rules[0]["domain"] == "global" and refreshed == [UID]

    def test_a_house_named_first_scopes_the_rule(self):
        prefs = _Prefs()
        quick, _, _ = _quick(prefs=prefs)
        assert quick.pref(UID, "move Say well done before the numbers.", EVENING) == "✓ Rule, in move: Say well done before the numbers."
        assert prefs.rules[0]["domain"] == "move"

    def test_more_than_ten_words_is_refused_not_trimmed(self):
        prefs = _Prefs()
        quick, _, _ = _quick(prefs=prefs)
        text = quick.pref(UID, "one two three four five six seven eight nine ten eleven", EVENING)
        assert text.startswith("That's 11 words; a rule is 10 at most") and prefs.rules == []

    def test_the_list_groups_by_house_with_a_remove_button_each(self):
        prefs = _Prefs([{"id": uuid4(), "domain": "global", "rule": "Short by default."},
                        {"id": uuid4(), "domain": "move", "rule": "One exact prescription per session."}])
        quick, _, _ = _quick(prefs=prefs)
        text, buttons = quick.prefs(UID, "", EVENING)
        assert text.splitlines()[:7] == ["Your rules (2):", "", "EVERYWHERE, every turn:", "1. Short by default.", "",
                                         "MOVE, only in that house:", "2. One exact prescription per session."]
        assert buttons == [("✕ 1", f"qw:unrule:{prefs.rules[0]['id'].hex}"), ("✕ 2", f"qw:unrule:{prefs.rules[1]['id'].hex}")]
        only_move, move_buttons = quick.prefs(UID, "move", EVENING)
        assert "Short by default" not in only_move and len(move_buttons) == 1
        assert quick.prefs(UID, "kitchen", EVENING)[0].startswith("Houses: move, sense, focus, learn")

    def test_the_remove_button_removes_and_shows_the_rest(self):
        prefs, refreshed = _Prefs([{"id": uuid4(), "domain": "global", "rule": "No reassurance she didn't ask for."},
                                   {"id": uuid4(), "domain": "global", "rule": "Short by default."}]), []
        quick, _, _ = _quick(prefs=prefs, brain_changed=refreshed.append)
        gone = prefs.rules[0]["id"]
        text, buttons = quick.press(UID, f"qw:unrule:{gone.hex}", EVENING)
        assert text.startswith("✕ Removed.") and "Short by default" in text and "No reassurance" not in text
        assert [label for label, _ in buttons] == ["✕ 1"] and refreshed == [UID]
        again, _ = quick.press(UID, f"qw:unrule:{gone.hex}", EVENING)
        assert again.startswith("That rule was already gone.")


class TestFresh:
    def test_a_fresh_start_cuts_the_window_at_now_and_deletes_nothing(self):
        history = _History()
        quick, _, _ = _quick(history=history)
        text = quick.fresh(UID, EVENING)
        assert history.cuts == [UID]
        assert text.startswith("✓ Fresh start") and "Nothing is deleted" in text

    def test_without_a_history_it_says_so(self):
        quick, _, _ = _quick()
        assert quick.fresh(UID, EVENING).startswith("Can't start fresh")


def test_help_names_every_command_and_the_times_it_reads():
    text = help_text()
    assert all(f"/{name}" in text for name, _, _ in COMMANDS)
    assert "tomorrow 9" in text and "daily" in text
    assert {name for name, _, _ in COMMANDS} == {"task", "tasks", "remind", "checkin", "reminders", "checkins",
                                                 "fresh", "prefs", "pref", "brain", "help"}


def test_the_command_word_is_dropped_whatever_follows_it():
    assert _after_command("/task buy  milk") == "buy milk"
    assert _after_command("/task@TrellisBot buy milk") == "buy milk"
    assert _after_command("/task") == "" and _after_command(None) == ""


class TestTask:
    def test_saves_at_once_and_says_so(self):
        quick, tasks, _ = _quick()
        assert quick.task(UID, "buy milk", MORNING) == "✓ Task: buy milk"
        assert tasks.created == [(UID, "buy milk")]

    def test_nothing_to_save_is_usage_not_a_blank_task(self):
        quick, tasks, _ = _quick()
        assert quick.task(UID, "   ", MORNING).startswith("Usage: /task")
        assert tasks.created == []


# --- the grammar for "when" ----------------------------------------------------------

class TestParseWhen:
    def _p(self, text, now=MORNING):
        return parse_when(text, now)

    def test_a_clock_time_today_if_still_ahead(self):
        p = self._p("18:30 call the dentist")
        assert (p.when, p.rest, p.recurrence) == (MORNING.replace(hour=18, minute=30), "call the dentist", None)

    def test_a_clock_time_already_past_means_tomorrow(self):
        p = self._p("9:00 stretch")
        assert p.when == datetime(2026, 11, 10, 9, 0, tzinfo=TZ)

    def test_am_pm_with_or_without_a_space(self):
        assert self._p("9pm x").when.hour == 21
        assert self._p("9 pm x").when.hour == 21 and self._p("9 pm x").rest == "x"
        assert self._p("12am x").when.hour == 0

    def test_tomorrow_with_a_bare_hour_and_without(self):
        assert self._p("tomorrow 9 pay the bill").when == datetime(2026, 11, 10, 9, 0, tzinfo=TZ)
        assert self._p("tomorrow 17:15 x").when == datetime(2026, 11, 10, 17, 15, tzinfo=TZ)
        p = self._p("tomorrow pay the bill")
        assert p.when == datetime(2026, 11, 10, 9, 0, tzinfo=TZ) and p.rest == "pay the bill"

    def test_tonight_is_eight(self):
        assert self._p("tonight water the plants").when == MORNING.replace(hour=20, minute=0)

    def test_a_weekday_is_the_next_one_never_today(self):
        assert self._p("fri 10:00 x").when == datetime(2026, 11, 13, 10, 0, tzinfo=TZ)
        assert self._p("monday x").when == datetime(2026, 11, 16, 9, 0, tzinfo=TZ)   # today is Monday

    def test_in_a_span(self):
        assert self._p("in 45m x").when == MORNING + timedelta(minutes=45)
        assert self._p("in 2h x").when == MORNING + timedelta(hours=2)
        p = self._p("in 20 min x")
        assert p.when == MORNING + timedelta(minutes=20) and p.rest == "x"
        p = self._p("in 3 hours x")
        assert p.when == MORNING + timedelta(hours=3) and p.rest == "x"

    def test_a_repeat_word_at_either_edge(self):
        p = self._p("07:30 daily brief me on the map")
        assert (p.recurrence, p.rest) == ("daily", "brief me on the map")
        p = self._p("weekly mon 9 plan the week")
        assert (p.recurrence, p.when.weekday(), p.rest) == ("weekly", 0, "plan the week")
        p = self._p("take the meds daily")
        assert (p.recurrence, p.when, p.rest) == ("daily", None, "take the meds")

    def test_no_time_leaves_everything_as_the_label(self):
        p = self._p("call the dentist about the thing at some point")
        assert p.when is None and p.rest == "call the dentist about the thing at some point"

    def test_a_number_that_is_not_a_time_is_not_one(self):
        assert self._p("3 eggs").when is None          # a bare number with no colon or am/pm
        assert self._p("25:00 x").when is None
        assert self._p("in a while x").when is None

    def test_the_time_is_on_their_clock(self):
        assert self._p("18:30 x").when.tzinfo is TZ


# --- /remind and /checkin -----------------------------------------------------------

class TestRemind:
    def test_a_written_time_sets_it_at_once(self):
        quick, _, reminders = _quick()
        text, buttons = quick.remind(UID, "18:30 call the dentist", MORNING)
        assert (text, buttons) == ("✓ Reminder: call the dentist — today 18:30", [])
        (call,) = reminders.set_calls
        assert call == (UID, "call the dentist", MORNING.replace(hour=18, minute=30), None, "remind")

    def test_a_repeat_is_set_and_said(self):
        quick, _, reminders = _quick()
        text, _ = quick.remind(UID, "tomorrow 8 daily take the meds", MORNING)
        assert text == "✓ Reminder: take the meds — tomorrow 08:00, daily"
        assert reminders.set_calls[0][3] == "daily"

    def test_a_checkin_wakes_trellis(self):
        quick, _, reminders = _quick()
        text, _ = quick.remind(UID, "07:30 daily brief me on my map", MORNING, check_in=True)
        assert text == "✓ Check-in: brief me on my map — tomorrow 07:30, daily"
        assert reminders.set_calls[0][4] == "check_in"

    def test_a_time_behind_us_is_refused_not_set(self):
        quick, _, reminders = _quick()
        text, _ = quick.remind(UID, "in 0m x", MORNING)
        assert "passed" in text and reminders.set_calls == []

    def test_no_time_offers_the_buttons(self):
        quick, _, reminders = _quick()
        text, buttons = quick.remind(UID, "call the dentist", MORNING)
        assert text == "Reminder: call the dentist\nWhen?"
        assert [b for b, _ in buttons] == ["In 1 hour", "In 3 hours", "Tonight 20:00", "Tomorrow 09:00",
                                            "Tomorrow 18:00", "Cancel"]
        assert all(QuickWrites.is_mine(data) and len(data.encode()) <= 64 for _, data in buttons)
        assert reminders.set_calls == []
        text, left = quick.press(UID, buttons[3][1], MORNING + timedelta(seconds=30))
        assert (text, left) == ("✓ Reminder: call the dentist — tomorrow 09:00", [])
        assert reminders.set_calls[0][2] == datetime(2026, 11, 10, 9, 0, tzinfo=TZ)

    def test_a_repeat_rides_the_buttons_too(self):
        quick, _, reminders = _quick()
        text, buttons = quick.remind(UID, "stretch daily", MORNING)
        assert text == "Reminder: stretch (daily)\nWhen?"
        quick.press(UID, buttons[3][1], MORNING)
        assert reminders.set_calls[0][3] == "daily"

    def test_a_time_only_is_usage(self):
        quick, _, reminders = _quick()
        text, buttons = quick.remind(UID, "18:30", MORNING)
        assert text.startswith("Usage: /remind") and buttons == [] and reminders.set_calls == []

    def test_a_press_is_good_once(self):
        quick, _, reminders = _quick()
        _, buttons = quick.remind(UID, "x", MORNING)
        quick.press(UID, buttons[0][1], MORNING)
        assert "expired" in quick.press(UID, buttons[0][1], MORNING)[0]
        assert len(reminders.set_calls) == 1

    def test_cancel_sets_nothing(self):
        quick, _, reminders = _quick()
        _, buttons = quick.remind(UID, "x", MORNING)
        assert quick.press(UID, buttons[-1][1], MORNING) == ("Cancelled — nothing set.", [])
        assert reminders.set_calls == []

    def test_someone_elses_offer_is_not_theirs_to_press(self):
        quick, _, reminders = _quick()
        _, buttons = quick.remind(UID, "x", MORNING)
        assert "expired" in quick.press(uuid4(), buttons[0][1], MORNING)[0]
        assert reminders.set_calls == []

    def test_a_forgotten_or_mangled_offer_says_so(self):
        quick, _, _ = _quick()
        assert "expired" in quick.press(UID, "qw:nosuch:0", MORNING)[0]
        assert "expired" in quick.press(UID, "qw:", MORNING)[0]

    def test_an_offer_half_an_hour_old_is_swept(self):
        quick, _, _ = _quick()
        _, old = quick.remind(UID, "old", MORNING)
        quick.remind(UID, "new", MORNING + timedelta(minutes=31))
        assert "expired" in quick.press(UID, old[0][1], MORNING + timedelta(minutes=32))[0]


class TestRemindOffers:
    def test_a_morning_offers_tonight_and_tomorrow(self):
        names = [n for n, _ in remind_offers(MORNING)]
        assert names == ["In 1 hour", "In 3 hours", "Tonight 20:00", "Tomorrow 09:00", "Tomorrow 18:00"]

    def test_late_evening_has_no_tonight(self):
        assert "Tonight 20:00" not in dict(remind_offers(EVENING))


# --- /tasks and /reminders: one screen, one button a row -------------------------------

class TestTasks:
    def test_lists_open_tasks_due_first_with_a_done_button_each(self):
        due = _task("pay the bill", due=datetime(2026, 11, 11, 12, 0, tzinfo=TZ))
        plain = _task("buy milk")
        quick, tasks, _ = _quick(tasks=_Tasks([plain, due]))
        text, buttons = quick.tasks(UID, MORNING)
        assert text == "Open tasks (2):\n• pay the bill — due Wed\n• buy milk\nPress one to mark it done."
        assert buttons == [("✓ pay the bill", f"qw:done:{due.id.hex}"), ("✓ buy milk", f"qw:done:{plain.id.hex}")]
        assert all(len(data.encode()) <= 64 for _, data in buttons)

    def test_a_press_marks_it_done_and_the_screen_shows_what_is_left(self):
        a, b = _task("a"), _task("b")
        quick, tasks, _ = _quick(tasks=_Tasks([a, b]))
        _, buttons = quick.tasks(UID, MORNING)
        text, left = quick.press(UID, buttons[0][1], MORNING)
        assert text.startswith("✓ Done: a\n\nOpen tasks (1):\n• b")
        assert tasks.completed == ["a"] and [l for l, _ in left] == ["✓ b"]

    def test_the_last_one_done_leaves_no_buttons(self):
        a = _task("a")
        quick, _, _ = _quick(tasks=_Tasks([a]))
        text, left = quick.press(UID, f"qw:done:{a.id.hex}", MORNING)
        assert text == "✓ Done: a\n\nNo open tasks." and left == []

    def test_a_task_already_gone_is_said_not_crashed(self):
        quick, _, _ = _quick(tasks=_Tasks([_task("a")]))
        text, left = quick.press(UID, f"qw:done:{uuid4().hex}", MORNING)
        assert text.startswith("That task isn't open any more.") and len(left) == 1

    def test_overdue_is_named_and_long_titles_fit_a_button(self):
        late = _task("a task with a very long title that will not fit on a button at all",
                     due=datetime(2026, 11, 1, 9, 0, tzinfo=TZ))
        quick, _, _ = _quick(tasks=_Tasks([late]))
        text, buttons = quick.tasks(UID, MORNING)
        assert "due 01 Nov (overdue)" in text
        assert buttons[0][0] == "✓ a task with a very long tit…"

    def test_no_tasks_is_said_plainly(self):
        quick, _, _ = _quick()
        assert quick.tasks(UID, MORNING) == ("No open tasks.", [])


class TestReminders:
    def test_lists_what_is_scheduled_soonest_first_marking_check_ins(self):
        later = _reminder("dentist", datetime(2026, 11, 12, 10, 0, tzinfo=TZ))
        brief = _reminder("brief me", datetime(2026, 11, 10, 7, 30, tzinfo=TZ), kind="check_in", recurrence="daily")
        quick, _, reminders = _quick(reminders=_Reminders([later, brief]))
        text, buttons = quick.reminders(UID, MORNING)
        assert text.startswith("Scheduled (2):\n• ↻ brief me — tomorrow 07:30, daily\n• dentist — Thu 10:00\n")
        assert buttons == [("✕ brief me", f"qw:cancel:{brief.id.hex}"), ("✎ edit", f"qw:edit:{brief.id.hex}"),
                           ("✕ dentist", f"qw:cancel:{later.id.hex}"), ("✎ edit", f"qw:edit:{later.id.hex}")]

    def test_a_press_cancels_and_the_screen_shows_what_is_left(self):
        a = _reminder("a", MORNING + timedelta(hours=2))
        b = _reminder("b", MORNING + timedelta(hours=3))
        quick, _, reminders = _quick(reminders=_Reminders([a, b]))
        text, left = quick.press(UID, f"qw:cancel:{a.id.hex}", MORNING)
        assert text.startswith("✕ Cancelled.\n\nScheduled (1):\n• b — today 13:00")
        assert reminders.cancelled == [a.id] and [l for l, _ in left] == ["✕ b", "✎ edit"]


class TestEditing:
    """Editing is resending: same name, same reminder."""

    def test_a_name_is_the_first_sentence(self):
        assert _name_of("The World Today. Build on what you've told me.") == "the world today"
        assert _name_of("call the dentist") == "call the dentist"
        assert _name_of("Beneath the Surface: choose one question") == "beneath the surface"

    def test_resending_the_same_name_replaces_the_scheduled_one(self):
        old = _reminder("The World Today. Two stories.", datetime(2026, 11, 10, 7, 30, tzinfo=TZ),
                        kind="check_in", recurrence="daily")
        quick, _, reminders = _quick(reminders=_Reminders([old]))
        text, _ = quick.remind(UID, "08:00 daily The World Today. Three stories now.", MORNING, check_in=True)
        assert text == "✓ Check-in: The World Today. Three stories now. — tomorrow 08:00, daily\n(replaced the earlier “the world today”)"
        assert reminders.cancelled == [old.id] and len(reminders.set_calls) == 1

    def test_a_different_kind_with_the_same_name_is_left_alone(self):
        plain = _reminder("The World Today", MORNING + timedelta(hours=1))        # a plain reminder
        quick, _, reminders = _quick(reminders=_Reminders([plain]))
        text, _ = quick.remind(UID, "08:00 daily The World Today. Brief me.", MORNING, check_in=True)
        assert "replaced" not in text and reminders.cancelled == []

    def test_the_edit_button_hands_back_the_command(self):
        weekly = _reminder("How We Got Here. Continue from where we got to.", datetime(2026, 11, 11, 19, 0, tzinfo=TZ),
                           kind="check_in", recurrence="weekly")
        quick, _, _ = _quick(reminders=_Reminders([weekly]))
        text, buttons = quick.press(UID, f"qw:edit:{weekly.id.hex}", MORNING)
        assert text.endswith("\n\n/checkin wed 19:00 weekly How We Got Here. Continue from where we got to.")
        assert "replaces the current one" in text and buttons == []

    def test_the_command_is_the_grammar_in_reverse(self):
        assert command_for(_reminder("x", datetime(2026, 11, 10, 7, 30, tzinfo=TZ), recurrence="daily"), TZ, MORNING) \
            == "/remind 07:30 daily x"
        assert command_for(_reminder("x", MORNING + timedelta(hours=2)), TZ, MORNING) == "/remind 12:00 x"
        assert command_for(_reminder("x", datetime(2026, 11, 10, 9, 0, tzinfo=TZ)), TZ, MORNING) == "/remind tomorrow 09:00 x"
        assert command_for(_reminder("x", datetime(2026, 11, 13, 10, 0, tzinfo=TZ)), TZ, MORNING) == "/remind fri 10:00 x"
        assert command_for(_reminder("x", datetime(2026, 12, 1, 10, 0, tzinfo=TZ)), TZ, MORNING) is None
        assert command_for(_reminder("x", MORNING, recurrence="monthly"), TZ, MORNING) is None

    def test_a_date_the_grammar_cannot_write_says_so(self):
        far = _reminder("x", datetime(2026, 12, 1, 10, 0, tzinfo=TZ))
        quick, _, _ = _quick(reminders=_Reminders([far]))
        text, _ = quick.press(UID, f"qw:edit:{far.id.hex}", MORNING)
        assert "can't write" in text and "tell me the change" in text

    def test_one_already_gone_is_said(self):
        quick, _, _ = _quick(reminders=_Reminders([_reminder("a", MORNING + timedelta(hours=2))]))
        text, _ = quick.press(UID, f"qw:cancel:{uuid4().hex}", MORNING)
        assert text.startswith("That one wasn't scheduled any more.")

    def test_nothing_scheduled_is_said_plainly(self):
        quick, _, _ = _quick()
        assert quick.reminders(UID, MORNING) == ("Nothing scheduled.", [])
        assert quick.reminders(UID, MORNING, only_check_ins=True) == ("No check-ins scheduled.", [])

    def test_checkins_is_the_same_screen_filtered(self):
        plain = _reminder("dentist", MORNING + timedelta(hours=2))
        brief = _reminder("brief me", MORNING + timedelta(hours=3), kind="check_in", recurrence="daily")
        quick, _, _ = _quick(reminders=_Reminders([plain, brief]))
        text, buttons = quick.reminders(UID, MORNING, only_check_ins=True)
        assert text.startswith("Check-ins (1):\n• ↻ brief me")
        assert "dentist" not in text and [b for b, _ in buttons] == ["✕ brief me", "✎ edit"]
