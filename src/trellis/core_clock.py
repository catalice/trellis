"""What runs on the clock, whichever door is open.

Trellis's heartbeat: the reminder and check-in clock, the background Garmin
refresh, the Watcher's daily tick — and the rule that one person's turns and
presses are handled one at a time. None of it knows how a message reaches
anyone: a DOOR does that (Telegram today), and the clock hands it what to send.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

from trellis.core_history import SCHEDULED_TURN

# NOTE: check-ins are NOT hardcoded here. When the user wants a morning/evening
# check-in or a weekly review, the oracle creates a real recurring reminder
# (focus_add what='reminder', recurrence daily/weekly/monthly/yearly)
# — persisted, user-owned, editable, and surviving restarts. There is deliberately
# no baked-in ping schedule; that was removed because it wasn't tied to the user's
# choice and silently died on restart.
#
# Two kinds fire from the same loop (the user's design, 15 Sep 2026): kind='remind'
# posts the label back verbatim, no model; kind='check_in' runs a full oracle
# turn with the label as Trellis's own instruction and sends what it writes —
# the first time Trellis speaks unprompted with generated words. It speaks
# once; then it's their turn. No follow-up nagging.

# A check-in's turn may take more tool rounds than a message's (the ordinary cap
# is core_oracle's 8): a brief reads its map, searches, reads several sources and
# files what it found. Only scheduled turns get this; the oracle logs how much of
# it each one used, so the number is set from evidence, not raised on a hunch.
CHECK_IN_TOOL_ROUNDS = 16
_MAX_DELIVERY_ATTEMPTS = 40          # one per 15s tick: about ten minutes of trying, then 'undelivered'
_STALE_CLAIM = timedelta(minutes=10)  # claimed this long with no message = the process died mid-way
_INTERRUPTED = ("A check-in was due ({label}) but it was interrupted before it finished. "
                "Some of it may have happened — I haven't run it again. Say the word and I'll do it now.")
_FAILED_CHECK_IN = ("I was going to check in ({label}) but something went wrong on my side part-way. "
                    "I haven't run it again — say the word and I'll do it now.")


def _check_in_message(label: str) -> str:
    """What the oracle receives when a check-in fires. It arrives on the user
    side of the conversation, so it says plainly that it isn't them speaking."""
    return (
        f"{SCHEDULED_TURN} This is the instruction they set for you to run "
        f"at this time, not a message from them: \"{label}\". "
        "Read what you need, then speak to them first — as if you'd walked in.]"
    )


def _is_stale_claim(reminder, now: datetime) -> bool:
    return reminder.claimed_at is None or now - reminder.claimed_at > _STALE_CLAIM


class Door(Protocol):
    """What the clock needs from a front door. `address` is where that door
    reaches a person (their Telegram id, today)."""

    def serves(self, address) -> bool:
        """Is this person one the door is allowed to reach?"""

    async def send(self, address, text: str) -> bool:
        """Send it. True only if all of it was accepted."""

    async def send_waiting(self, address, user_id) -> None:
        """Send anything waiting for their press."""

    async def working(self, address) -> None:
        """Show that Trellis is working, until cancelled. Never raises."""


class Clock:
    def __init__(
        self,
        database=None,
        assembler=None,
        reminders=None,
        garmin_sync: Callable[[], None] | None = None,
        watcher_tick: Callable[[], None] | None = None,
    ):
        self.database = database
        self.assembler = assembler
        self.reminders = reminders
        self._garmin_sync = garmin_sync
        self._watcher_tick = watcher_tick
        self._tasks: list[asyncio.Task] = []
        # One lock per user: turns are processed strictly in arrival order, so a
        # rapid second message always sees the first exchange in history (and
        # replies can't interleave or land in scrambled order). Every door takes
        # it, so a message through one can't interleave with one through another.
        self._turn_locks: dict = {}
        self._check_ins_running: set = set()   # check-in reminders whose turn is in flight in THIS process
        self.logger = logging.getLogger(__name__)

    def turn_lock(self, user_id) -> asyncio.Lock:
        return self._turn_locks.setdefault(user_id, asyncio.Lock())

    def start(self, door: Door | None = None) -> None:
        """Start what is configured. `door` is the one reminders and check-ins
        go out through, once it can send; with none, nothing due is claimed or
        run — it waits, on the record, for a door that can deliver it."""
        if self.reminders is not None and door is not None:
            self._tasks.append(asyncio.create_task(self._deliver_due_reminders_loop(door)))
        elif self.reminders is not None:
            self.logger.warning("no door can deliver reminders or check-ins: what comes due waits until one can")
        if self._garmin_sync is not None:
            self._tasks.append(asyncio.create_task(self._garmin_sync_loop()))
        if self._watcher_tick is not None:
            self._tasks.append(asyncio.create_task(self._watcher_loop()))

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _garmin_sync_loop(self) -> None:
        """Refresh Garmin data for connected users (health/readiness + recent runs).
        Every 6 hours, not daily: a 24h cadence anchored to the last restart meant
        mornings served yesterday's sleep/HRV as "readiness". Blocking work runs off
        the event loop; failures never crash the bot. A short initial delay keeps
        startup snappy."""
        await asyncio.sleep(60)
        while True:
            try:
                await asyncio.to_thread(self._garmin_sync)
            except Exception:
                self.logger.exception("Garmin sync failed")
            await asyncio.sleep(6 * 3600)

    async def _watcher_loop(self) -> None:
        """Daily tick for the Watcher: verification every tick (cheap, pure
        Python), discovery only when it's been quiet a week (one Claude call).
        First tick after a short startup delay so a restart never skips a day."""
        await asyncio.sleep(120)
        while True:
            try:
                await asyncio.to_thread(self._watcher_tick)
            except Exception:
                self.logger.exception("Watcher tick failed")
            await asyncio.sleep(24 * 3600)

    async def _deliver_due_reminders_loop(self, door: Door) -> None:
        while True:
            try:
                await self.deliver_due_reminders_once(door)
            except Exception:
                self.logger.exception("Reminder delivery loop failed")
            await asyncio.sleep(15)

    async def deliver_due_reminders_once(self, door: Door) -> int:
        """One tick. Returns how many messages the door ACCEPTED.

        A reminder is CLAIMED (it can't fire twice), made READY (its message is
        settled and stored — for a check-in, its turn has run, once), and only
        then sent. Sending is retried on later ticks, a bounded number of
        times; what produced the message is never run again. A duplicate
        notification is preferred to a missed one; a check-in's actions are
        never repeated."""
        accepted = 0
        now = datetime.now(timezone.utc)
        users = await asyncio.to_thread(self.database.list_users)
        for user_id, address in users:
            if not door.serves(address):
                continue
            due = await asyncio.to_thread(self.reminders.upcoming, user_id, hours=0, now=now)
            for reminder in due:
                if not await asyncio.to_thread(self.reminders.claim, reminder.id, now=now):
                    continue                                   # another worker has it
                if reminder.recurrence:
                    await asyncio.to_thread(self.reminders.reschedule, user_id, reminder, now=now)
                if reminder.kind == "check_in":
                    message = await self.run_check_in(door, user_id, address, reminder)
                else:
                    message = f"Reminder: {reminder.label}"
                await asyncio.to_thread(self.reminders.ready, reminder.id, message)

            for reminder in await asyncio.to_thread(self.reminders.awaiting_delivery, user_id):
                message = reminder.message
                if reminder.status == "claimed":
                    # Claimed but never made ready. Running right now in this
                    # process? Leave it. Otherwise the process died in between.
                    if reminder.id in self._check_ins_running or not _is_stale_claim(reminder, now):
                        continue
                    message = (_INTERRUPTED.format(label=reminder.label) if reminder.kind == "check_in"
                               else f"Reminder: {reminder.label}")
                    await asyncio.to_thread(self.reminders.ready, reminder.id, message)
                if await door.send(address, message or f"Reminder: {reminder.label}"):
                    await asyncio.to_thread(self.reminders.accepted, reminder.id, now=now)
                    accepted += 1
                    # A check-in may have proposed something: it goes out the same way.
                    await door.send_waiting(address, user_id)
                else:
                    attempts = await asyncio.to_thread(self.reminders.delivery_failed, reminder.id)
                    if attempts >= _MAX_DELIVERY_ATTEMPTS:
                        self.logger.error("reminder %s undelivered after %d attempts", reminder.id, attempts)
                        await asyncio.to_thread(self.reminders.undelivered, reminder.id)
        return accepted

    async def run_check_in(self, door: Door, user_id, address, reminder) -> str:
        """A reminder that wakes Trellis instead of the user: one ordinary
        oracle turn, the label as its instruction. Returns the reply to deliver;
        sending is the caller's, so a failed send never re-runs this. Takes the
        user's turn lock so it can't interleave with a message they're
        mid-sending. Lands in history like any turn — the user side is marked
        as the scheduled instruction, so the next turn knows who spoke first."""
        self._check_ins_running.add(reminder.id)
        try:
            async with self.turn_lock(user_id):
                working = asyncio.create_task(door.working(address))
                try:
                    return await asyncio.to_thread(
                        lambda: self.assembler.handle_turn(
                            user_id, _check_in_message(reminder.label), rounds=CHECK_IN_TOOL_ROUNDS)
                    ) or ""
                except Exception:
                    # The turn may have acted before it failed. It is not run again.
                    self.logger.exception("Check-in turn failed for user %s", user_id)
                    return _FAILED_CHECK_IN.format(label=reminder.label)
                finally:
                    working.cancel()
                    try:
                        await working
                    except (asyncio.CancelledError, Exception):
                        pass
        finally:
            self._check_ins_running.discard(reminder.id)
