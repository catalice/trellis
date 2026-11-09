"""A command is a save, not a conversation: `/task` and `/remind` land without a
model turn (the user's design, Oct 2026). Decided in Python, like a press."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from trellis.core_telegram import QuickWrites, _after_command, remind_offers

TZ = ZoneInfo("Europe/Madrid")
UID = uuid4()
MORNING = datetime(2026, 11, 9, 10, 0, tzinfo=TZ)      # Monday 10:00 local
EVENING = datetime(2026, 11, 9, 19, 45, tzinfo=TZ)


class _Tasks:
    def __init__(self): self.created = []
    def create(self, user_id, title, *, now):
        self.created.append((user_id, title))
        return SimpleNamespace(title=title)


class _Reminders:
    def __init__(self): self.set_calls = []
    def set(self, user_id, label, remind_at, *, now, **kw):
        self.set_calls.append((user_id, label, remind_at))
        return SimpleNamespace(label=label, remind_at=remind_at)


def _quick():
    tasks, reminders = _Tasks(), _Reminders()
    return QuickWrites(tasks, reminders, TZ), tasks, reminders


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


class TestRemindOffers:
    def test_a_morning_offers_tonight_and_tomorrow(self):
        names = [n for n, _ in remind_offers(MORNING)]
        assert names == ["In 1 hour", "In 3 hours", "Tonight 20:00", "Tomorrow 09:00", "Tomorrow 18:00"]

    def test_late_evening_has_no_tonight(self):
        offers = dict(remind_offers(EVENING))
        assert "Tonight 20:00" not in offers
        assert offers["Tomorrow 09:00"] == datetime(2026, 11, 10, 9, 0, tzinfo=TZ)

    def test_times_are_on_their_clock(self):
        offers = dict(remind_offers(MORNING))
        assert offers["In 1 hour"] == MORNING + timedelta(hours=1)
        assert offers["Tonight 20:00"].tzinfo is TZ and offers["Tonight 20:00"].hour == 20


class TestRemind:
    def test_the_offer_names_the_label_and_a_press_sets_it(self):
        quick, _, reminders = _quick()
        text, buttons = quick.offer(UID, "call the dentist", MORNING)
        assert text == "Remind you: call the dentist\nWhen?"
        assert [b for b, _ in buttons] == ["In 1 hour", "In 3 hours", "Tonight 20:00", "Tomorrow 09:00",
                                            "Tomorrow 18:00", "Cancel"]
        assert all(QuickWrites.is_mine(data) and len(data.encode()) <= 64 for _, data in buttons)
        reply = quick.press(UID, buttons[3][1], MORNING + timedelta(seconds=30))
        assert reply == "✓ Reminder: call the dentist — Tue 10 Nov 09:00"
        (call,) = reminders.set_calls
        assert call == (UID, "call the dentist", datetime(2026, 11, 10, 9, 0, tzinfo=TZ))

    def test_a_press_is_good_once(self):
        quick, _, reminders = _quick()
        _, buttons = quick.offer(UID, "x", MORNING)
        quick.press(UID, buttons[0][1], MORNING)
        assert "expired" in quick.press(UID, buttons[0][1], MORNING)
        assert len(reminders.set_calls) == 1

    def test_cancel_sets_nothing(self):
        quick, _, reminders = _quick()
        _, buttons = quick.offer(UID, "x", MORNING)
        assert quick.press(UID, buttons[-1][1], MORNING) == "Cancelled — nothing set."
        assert reminders.set_calls == []

    def test_someone_elses_offer_is_not_theirs_to_press(self):
        quick, _, reminders = _quick()
        _, buttons = quick.offer(UID, "x", MORNING)
        assert "expired" in quick.press(uuid4(), buttons[0][1], MORNING)
        assert reminders.set_calls == []

    def test_a_forgotten_or_mangled_offer_says_so(self):
        quick, _, _ = _quick()
        assert "expired" in quick.press(UID, "qw:nosuch:0", MORNING)
        assert "expired" in quick.press(UID, "qw:", MORNING)

    def test_an_offer_half_an_hour_old_is_swept(self):
        quick, _, reminders = _quick()
        _, old = quick.offer(UID, "old", MORNING)
        quick.offer(UID, "new", MORNING + timedelta(minutes=31))
        assert "expired" in quick.press(UID, old[0][1], MORNING + timedelta(minutes=32))

    def test_a_time_already_past_when_pressed_is_refused(self):
        quick, _, reminders = _quick()
        _, buttons = quick.offer(UID, "x", MORNING)
        assert "passed" in quick.press(UID, buttons[0][1], MORNING + timedelta(hours=2))
        assert reminders.set_calls == []

    def test_no_label_is_usage(self):
        quick, _, _ = _quick()
        text, buttons = quick.offer(UID, "", MORNING)
        assert text.startswith("Usage: /remind") and buttons == []
