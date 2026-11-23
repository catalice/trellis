from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from trellis.core_assembler import Assembler
from trellis.core_config import Settings
from trellis.core_history import SCHEDULED_TURN
from trellis.core_profile import WORD_LIMIT
from trellis.infra_memory import MemoryIndex
from trellis.infra_postgres import PostgresDatabase
from trellis.domain_focus_service import ReminderService, TaskService
from uuid import uuid4

# (audio_bytes) -> transcript
Transcriber = Callable[[bytes], str]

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


def _check_in_message(label: str) -> str:
    """What the oracle receives when a check-in fires. It arrives on the user
    side of the conversation, so it says plainly that it isn't them speaking."""
    return (
        f"{SCHEDULED_TURN} This is the instruction they set for you to run "
        f"at this time, not a message from them: \"{label}\". "
        "Read what you need, then speak to them first — as if you'd walked in.]"
    )


class _ChatShim:
    """Just enough of a Chat for the typing keepalive when there's no Update."""
    def __init__(self, bot, chat_id) -> None:
        self._bot, self._chat_id = bot, chat_id

    async def send_action(self, action: str) -> None:
        await self._bot.send_chat_action(chat_id=self._chat_id, action=action)


def make_transcriber(groq_client, model: str = "whisper-large-v3-turbo") -> Transcriber:
    def transcribe(audio: bytes) -> str:
        response = groq_client.audio.transcriptions.create(
            file=("voice.ogg", audio),
            model=model,
        )
        return response.text.strip()
    return transcribe


class TelegramTrellis:
    def __init__(
        self,
        settings: Settings,
        database: PostgresDatabase,
        assembler: Assembler,
        reminders: ReminderService | None = None,
        transcriber: Transcriber | None = None,
        memory: MemoryIndex | None = None,
        garmin_sync: Callable[[], None] | None = None,
        watcher_tick: Callable[[], None] | None = None,
        message_log=None,        # history repo: telegram message registry (chat sweep)
        decisions=None,          # what is waiting for a button press, and what a press does
        tasks: TaskService | None = None,   # with reminders: /task and /remind save without a turn
        preferences=None,        # the preference rows: /prefs and /pref
        brain_changed=None,      # re-projects the vault's Brain pages after a rule changes
        context=None,            # life-context lines: /brain
        athlete=None,            # the coach's memory (MoveService): /brain
    ):
        self.settings = settings
        self.database = database
        self.assembler = assembler
        self.reminders = reminders
        self._quick = (QuickWrites(tasks, reminders, settings.timezone, history=message_log,
                                   preferences=preferences, brain_changed=brain_changed,
                                   context=context, athlete=athlete)
                       if tasks is not None and reminders is not None else None)
        self.transcriber = transcriber
        self.memory = memory
        self._garmin_sync = garmin_sync
        self._watcher_tick = watcher_tick
        self._message_log = message_log
        self._decisions = decisions
        self._chat_ttl_hours = getattr(settings, "chat_ttl_hours", 0)
        self._marker_hour = getattr(settings, "marker_hour", -1)
        self._watcher_task: asyncio.Task | None = None
        self._reminder_delivery_task: asyncio.Task | None = None
        self._garmin_sync_task: asyncio.Task | None = None
        self._marker_task: asyncio.Task | None = None
        self._chat_sweep_task: asyncio.Task | None = None
        # One lock per user: turns are processed strictly in arrival order, so a
        # rapid second message always sees the first exchange in history (and
        # replies can't interleave or land in scrambled order).
        self._turn_locks: dict = {}
        self._check_ins_running: set = set()   # check-in reminders whose turn is in flight in THIS process
        self.logger = logging.getLogger(__name__)

    def build(self) -> Application:
        application = (
            Application.builder()
            .token(self.settings.telegram_bot_token)
            # The library defaults to 5s for connect/read/write. A brief network
            # stall (Docker on a laptop, a Wi-Fi blip) once timed out a reply
            # send and the whole turn was dropped — 30s rides that out.
            .connect_timeout(_TELEGRAM_TIMEOUT)
            .read_timeout(_TELEGRAM_TIMEOUT)
            .write_timeout(_TELEGRAM_TIMEOUT)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        application.add_handler(CommandHandler("start", self.start))
        application.add_handler(CommandHandler("help", self.help))
        application.add_handler(CommandHandler("task", self.task))
        application.add_handler(CommandHandler("tasks", self.tasks))
        application.add_handler(CommandHandler("remind", self.remind))
        application.add_handler(CommandHandler("checkin", self.checkin))
        application.add_handler(CommandHandler("reminders", self.reminders_list))
        application.add_handler(CommandHandler("checkins", self.checkins_list))
        application.add_handler(CommandHandler("clear", self.fresh))
        application.add_handler(CommandHandler("fresh", self.fresh))      # the old name still works; the menu shows /clear
        application.add_handler(CommandHandler("prefs", self.prefs))
        application.add_handler(CommandHandler("pref", self.pref))
        application.add_handler(CommandHandler("brain", self.brain))
        application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.message)
        )
        application.add_handler(MessageHandler(filters.VOICE, self.voice))
        application.add_handler(CallbackQueryHandler(self.pressed))
        application.add_error_handler(self._on_error)
        return application

    async def _on_error(self, update, context) -> None:
        """Registered handler: polling/network hiccups get one WARNING line
        instead of a naked 'No error handlers are registered' traceback."""
        self.logger.warning("telegram error: %s", context.error)

    async def _post_init(self, application: Application) -> None:
        try:   # the "/" menu in the chat; best-effort, the commands work without it
            await application.bot.set_my_commands([(name, blurb) for name, _usage, blurb in COMMANDS])
        except Exception:
            self.logger.warning("could not register the command menu", exc_info=True)
        if self.reminders is not None:
            self._reminder_delivery_task = asyncio.create_task(
                self._deliver_due_reminders_loop(application)
            )
        if self._garmin_sync is not None:
            self._garmin_sync_task = asyncio.create_task(self._garmin_sync_loop())
        if self._marker_hour >= 0 and self._message_log is not None:
            self._marker_task = asyncio.create_task(self._marker_loop(application))
        if self._chat_ttl_hours > 0 and self._message_log is not None:
            self._chat_sweep_task = asyncio.create_task(
                self._chat_sweep_loop(application)
            )
        if self._watcher_tick is not None:
            self._watcher_task = asyncio.create_task(self._watcher_loop())

    async def _post_shutdown(self, application: Application) -> None:
        for attr in ("_reminder_delivery_task", "_garmin_sync_task", "_watcher_task",
                     "_marker_task", "_chat_sweep_task"):
            task = getattr(self, attr)
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            setattr(self, attr, None)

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

    async def _marker_loop(self, application: Application) -> None:
        """The memory-horizon marker (the user's design): one line each morning —
        everything below it is verbatim memory; older lives in the records.
        Yesterday's marker is deleted so they never pile up."""
        from datetime import timedelta
        while True:
            now_local = datetime.now(self.settings.timezone)
            target = now_local.replace(hour=self._marker_hour, minute=0,
                                       second=0, microsecond=0)
            if target <= now_local:
                target += timedelta(days=1)
            await asyncio.sleep((target - now_local).total_seconds())
            try:
                users = await asyncio.to_thread(self.database.list_users)
                for user_id, tg_id in users:
                    if not self._is_allowed(tg_id):
                        continue
                    old = await asyncio.to_thread(self._message_log.get_marker, tg_id)
                    sent = await application.bot.send_message(
                        chat_id=tg_id,
                        text=("☀️ — everything below this I remember "
                              "word-for-word; older, ask me to look it up."),
                    )
                    await asyncio.to_thread(
                        self._message_log.set_marker, tg_id, sent.message_id
                    )
                    if old:
                        try:
                            await application.bot.delete_message(chat_id=tg_id, message_id=old)
                        except Exception:
                            pass
            except Exception:
                self.logger.exception("marker loop failed")

    async def _chat_sweep_loop(self, application: Application) -> None:
        """The user's design: the visible chat matches the verbatim window. Messages
        older than the TTL are deleted (Telegram allows deletion only within
        48h, so undeletable stragglers are forgotten, not retried)."""
        from datetime import timedelta
        await asyncio.sleep(300)
        while True:
            try:
                cutoff = datetime.now(timezone.utc) - timedelta(hours=self._chat_ttl_hours)
                hard = datetime.now(timezone.utc) - timedelta(hours=47, minutes=30)
                swept = 0
                sweepable = await asyncio.to_thread(
                    self._message_log.sweepable_telegram_messages, older_than=cutoff
                )
                for chat_id, message_id, sent_at in sweepable:
                    if sent_at > hard:
                        try:
                            await application.bot.delete_message(chat_id=chat_id, message_id=message_id)
                            swept += 1
                        except Exception:
                            pass   # already gone, or refused — forget either way
                    await asyncio.to_thread(
                        self._message_log.forget_telegram_message, chat_id, message_id
                    )
                if swept:
                    self.logger.info("chat sweep: %d message(s) aged out", swept)
            except Exception:
                self.logger.exception("chat sweep failed")
            await asyncio.sleep(6 * 3600)

    async def _deliver_due_reminders_loop(self, application: Application) -> None:
        while True:
            try:
                await self._deliver_due_reminders_once(application)
            except Exception:
                self.logger.exception("Reminder delivery loop failed")
            await asyncio.sleep(15)

    async def _deliver_due_reminders_once(self, application: Application) -> int:
        """One tick. Returns how many messages Telegram ACCEPTED.

        A reminder is CLAIMED (it can't fire twice), made READY (its message is
        settled and stored — for a check-in, its turn has run, once), and only
        then sent. Sending is retried on later ticks, a bounded number of
        times; what produced the message is never run again. A duplicate
        notification is preferred to a missed one; a check-in's actions are
        never repeated."""
        accepted = 0
        now = datetime.now(timezone.utc)
        users = await asyncio.to_thread(self.database.list_users)
        for user_id, telegram_user_id in users:
            if not self._is_allowed(telegram_user_id):
                continue
            due = await asyncio.to_thread(self.reminders.upcoming, user_id, hours=0, now=now)
            for reminder in due:
                if not await asyncio.to_thread(self.reminders.claim, reminder.id, now=now):
                    continue                                   # another worker has it
                if reminder.recurrence:
                    await asyncio.to_thread(self.reminders.reschedule, user_id, reminder, now=now)
                if reminder.kind == "check_in":
                    message = await self._run_check_in(application, user_id, telegram_user_id, reminder)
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
                if await self._send_text(application, telegram_user_id, message or f"Reminder: {reminder.label}"):
                    await asyncio.to_thread(self.reminders.accepted, reminder.id, now=now)
                    accepted += 1
                    # A check-in may have proposed something: it goes out the same way.
                    await self._send_waiting_decisions(application.bot, telegram_user_id, user_id)
                else:
                    attempts = await asyncio.to_thread(self.reminders.delivery_failed, reminder.id)
                    if attempts >= _MAX_DELIVERY_ATTEMPTS:
                        self.logger.error("reminder %s undelivered after %d attempts", reminder.id, attempts)
                        await asyncio.to_thread(self.reminders.undelivered, reminder.id)
        return accepted

    async def _send_text(self, application: Application, telegram_user_id, text: str) -> bool:
        """True only if Telegram accepted EVERY chunk. (Accepted — that it was
        read is something nobody can know.)"""
        for chunk in _chunk_message(text or ""):
            if not chunk.strip():
                continue
            try:
                self._record_msg(await application.bot.send_message(
                    chat_id=telegram_user_id, text=chunk, parse_mode="Markdown"))
            except Exception:
                try:
                    self._record_msg(await application.bot.send_message(
                        chat_id=telegram_user_id, text=chunk))
                except Exception:
                    self.logger.warning("Telegram did not accept a reminder message", exc_info=True)
                    return False
        return True

    async def _run_check_in(self, application: Application, user_id, telegram_user_id, reminder) -> str:
        """A reminder that wakes Trellis instead of the user: one ordinary
        oracle turn, the label as its instruction. Returns the reply to deliver;
        sending is the caller's, so a failed send never re-runs this. Takes the
        user's turn lock so it can't interleave with a message they're
        mid-sending. Lands in history like any turn — the user side is marked
        as the scheduled instruction, so the next turn knows who spoke first."""
        self._check_ins_running.add(reminder.id)
        try:
            lock = self._turn_locks.setdefault(user_id, asyncio.Lock())
            async with lock:
                typing = asyncio.create_task(self._typing_keepalive(
                    _ChatShim(application.bot, telegram_user_id)
                ))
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
                    typing.cancel()
                    try:
                        await typing
                    except (asyncio.CancelledError, Exception):
                        pass
        finally:
            self._check_ins_running.discard(reminder.id)

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._user(update) is None:
            chat = update.effective_chat
            if chat is not None and chat.type == "private":
                # Setup help, nothing private: their own id is what the
                # allowlist needs.
                await update.message.reply_text(
                    f"This Trellis isn't set up for you. Your Telegram id is "
                    f"{update.effective_user.id} — its owner adds it to TELEGRAM_ALLOWED_USERS."
                )
            return
        await update.message.reply_text(
            "Trellis is ready. Send tasks, ideas, questions or a full brain dump. "
            "I'll preserve the original and organise what's useful."
        )

    async def message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._user(update)
        if user_id is None:
            return
        await self._respond(update, user_id, update.message.text)

    # --- quick writes: a command is a save, not a conversation ---------------------

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._user(update) is None:
            return
        self._record_msg(update.message)
        self._record_msg(await update.message.reply_text(help_text()))

    async def task(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """`/task buy milk` → the task repo, no model turn. ✓ comes back at once."""
        user_id = self._user(update)
        if user_id is None or self._quick is None:
            return
        self._record_msg(update.message)
        try:
            reply = await asyncio.to_thread(
                self._quick.task, user_id, _after_command(update.message.text), datetime.now(timezone.utc))
        except Exception:
            self.logger.exception("/task failed for user %s", user_id)
            reply = "Couldn't save that — try again, or say it in a message."
        self._record_msg(await update.message.reply_text(reply))

    async def remind(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """`/remind 18:30 call the dentist` sets it; `/remind call the dentist`
        offers times as buttons and their press sets it. Decided in Python."""
        await self._quick_reply(update, lambda uid, text, now: self._quick.remind(uid, text, now))

    async def checkin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """`/checkin 07:30 daily <instruction>` — a reminder that wakes Trellis
        and runs the instruction as a turn when it fires."""
        await self._quick_reply(update, lambda uid, text, now: self._quick.remind(uid, text, now, check_in=True))

    async def tasks(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Open tasks, a Done button each. No turn."""
        await self._quick_reply(update, lambda uid, text, now: self._quick.tasks(uid, now))

    async def reminders_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """What is scheduled, Cancel and Edit under each. No turn."""
        await self._quick_reply(update, lambda uid, text, now: self._quick.reminders(uid, now))

    async def checkins_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """The same screen, check-ins only."""
        await self._quick_reply(update, lambda uid, text, now: self._quick.reminders(uid, now, only_check_ins=True))

    async def fresh(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A fresh start: the next turn reads nothing said before this moment."""
        await self._quick_reply(update, lambda uid, text, now: (self._quick.fresh(uid, now), []))

    async def prefs(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Their rules, a ✕ under each; a house name after the command narrows the list."""
        await self._quick_reply(update, self._quick.prefs)

    async def pref(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/pref [house] <rule> — a rule they wrote is saved at once; no card, their words ARE the press."""
        await self._quick_reply(update, lambda uid, text, now: (self._quick.pref(uid, text, now), []))

    async def brain(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """What Trellis holds about them — life lines and the coach's memory — a ✕ under each. No turn."""
        await self._quick_reply(update, self._quick.brain)

    async def _quick_reply(self, update: Update, run) -> None:
        user_id = self._user(update)
        if user_id is None or self._quick is None:
            return
        self._record_msg(update.message)
        try:
            text, buttons = await asyncio.to_thread(
                run, user_id, _after_command(update.message.text), datetime.now(timezone.utc))
        except Exception:
            self.logger.exception("a quick command failed for user %s", user_id)
            text, buttons = "Couldn't do that — try again, or say it in a message.", []
        self._record_msg(await update.message.reply_text(text, reply_markup=_keyboard(buttons)))

    async def voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._user(update)
        if user_id is None:
            return
        if self.transcriber is None:
            await update.message.reply_text(
                "Voice notes aren't set up right now — send it as text instead."
            )
            return

        await update.message.chat.send_action("typing")
        try:
            voice_file = await update.message.voice.get_file()
            audio = bytes(await voice_file.download_as_bytearray())
            transcript = await asyncio.to_thread(self.transcriber, audio)
        except Exception:
            self.logger.exception("Voice transcription failed for user %s", user_id)
            await update.message.reply_text(
                "Couldn't transcribe that voice note — try again or send it as text."
            )
            return

        if not transcript:
            await update.message.reply_text(
                "That voice note came through empty — try again?"
            )
            return

        await self._respond(update, user_id, transcript)

    def _record_msg(self, message) -> None:
        """Register a Telegram message id for the chat sweep. Never raises."""
        if self._message_log is None or message is None:
            return
        try:
            self._message_log.record_telegram_message(message.chat_id, message.message_id)
        except Exception:
            self.logger.warning("message record failed", exc_info=True)

    async def _respond(self, update: Update, user_id, text: str) -> None:
        lock = self._turn_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            self._record_msg(update.message)
            # Visible feedback for the whole turn: Telegram's typing indicator
            # only lasts ~5s, so it's re-sent until the reply is ready. It is
            # best-effort — a failed send costs nothing. (A "working…" message
            # bubble used to do this job; sending it sat outside any error
            # handling, and one 5s timeout on that send dropped the entire turn.)
            typing = asyncio.create_task(self._typing_keepalive(update.message.chat))
            try:
                reply = await asyncio.to_thread(
                    self.assembler.handle_turn, user_id, text
                )
            except Exception:
                self.logger.exception("Oracle failed for user %s", user_id)
                # NEVER claim "nothing was changed": tool calls from earlier in
                # the turn may already have committed before the failure.
                reply = ("Something went wrong mid-turn. Anything I'd already "
                         "done before the error is saved — ask me what changed "
                         "before redoing it.")
            finally:
                typing.cancel()
                try:
                    await typing
                except (asyncio.CancelledError, Exception):
                    pass

            final = reply or "Something went wrong — no response was generated. Please try again."
            await self._deliver(update, final)
            await self._send_waiting_decisions(update.get_bot(), update.effective_chat.id, user_id)
            await self._maybe_alert_embed_failures(update)

    async def _send_waiting_decisions(self, bot, chat_id, user_id) -> None:
        """Anything waiting for their press goes out as ITS OWN message — the
        record, rendered by Python, with its buttons. Marked delivered only once
        Telegram has taken it, so a failed send is tried again after the next turn."""
        decisions = getattr(self, "_decisions", None)
        if decisions is None:
            return
        try:
            for decision in await asyncio.to_thread(decisions.waiting, user_id):
                keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data)
                                                  for label, data in decision.buttons]])
                self._record_msg(await bot.send_message(chat_id=chat_id, text=decision.text, reply_markup=keyboard))
                await asyncio.to_thread(decisions.delivered, user_id, decision, datetime.now(timezone.utc))
        except Exception:
            self.logger.warning("could not send a waiting decision; it stays waiting", exc_info=True)

    async def pressed(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A button under a proposal. Same door as a message: a private chat
        with an allowed person, or nothing. The press is decided in Python —
        no model turn — under their turn lock, so it can't interleave with one."""
        query = update.callback_query
        user_id = self._user(update)
        quick = getattr(self, "_quick", None)
        if query is not None and user_id is not None and quick is not None and quick.is_mine(query.data or ""):
            await query.answer()
            try:
                text, buttons = await asyncio.to_thread(quick.press, user_id, query.data, datetime.now(timezone.utc))
            except Exception:
                self.logger.exception("a quick-command press failed for user %s", user_id)
                text, buttons = "Couldn't do that — send the command again.", []
            try:
                await query.edit_message_text(text, reply_markup=_keyboard(buttons))
            except Exception:
                await self._send_text(context.application, update.effective_chat.id, text)
            return
        if query is None or user_id is None or self._decisions is None:
            if query is not None:
                await query.answer()
            return
        await query.answer()
        lock = self._turn_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            try:
                outcome = await asyncio.to_thread(
                    self._decisions.decide, user_id, query.data or "", datetime.now(timezone.utc))
            except Exception:
                self.logger.exception("a button press failed for user %s", user_id)
                outcome = None
            text = outcome.text if outcome is not None else (
                "Something went wrong with that button. Ask me what's stored before pressing again.")
            # The buttons go only when the matter is settled. When nothing ran and
            # the proposal is still open, they ARE the way to try again.
            if outcome is None or not outcome.buttons_stay:
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
            await self._send_text(context.application, update.effective_chat.id, text)

    async def _typing_keepalive(self, chat, interval: float = 4.0) -> None:
        """Keep the typing indicator alive until cancelled. Never raises."""
        while True:
            try:
                await chat.send_action("typing")
            except Exception:
                pass
            await asyncio.sleep(interval)

    async def _deliver(self, update: Update, text: str) -> None:
        """Land the reply no matter what. Over-limit texts are CHUNKED at
        paragraph boundaries first (Telegram hard-caps messages at 4096 chars —
        a 6,439-char reply once vanished into Message_too_long with the user
        told nothing). Then: Markdown first; if Telegram can't parse it (an
        unbalanced * or _) fall back to PLAIN text — so a reply is never lost
        to a formatting quirk."""
        for chunk in _chunk_message(text):
            await self._deliver_once(update, chunk)

    async def _deliver_once(self, update: Update, text: str) -> None:
        try:
            self._record_msg(await update.message.reply_text(text, parse_mode="Markdown"))
        except Exception:
            try:
                self._record_msg(await update.message.reply_text(text))
            except Exception:
                self.logger.warning("Failed to deliver reply", exc_info=True)

    async def _maybe_alert_embed_failures(self, update: Update) -> None:
        """One-time heads-up when embeds have been failing in a row (dead token,
        endpoint down). Single blips stay silent — the text is saved and sitting
        in this chat, and the backfill sweeps it up. Checked after the turn, so no
        concurrent turn is mutating the failure counter."""
        if self.memory is None or not self.memory.take_failure_alert():
            return
        try:
            await update.message.reply_text(
                "⚠️ Heads up — I haven't been able to file the last few into "
                "semantic memory, so recall may be stale. Worth a look when you can."
            )
        except Exception:
            self.logger.warning("Failed to send embed-failure alert", exc_info=True)

    def _is_allowed(self, telegram_user_id: int) -> bool:
        """Only ids named in TELEGRAM_ALLOWED_USERS. An empty list admits
        nobody — an unconfigured bot must not be an open one."""
        return telegram_user_id in self.settings.telegram_allowed_users

    def _user(self, update: Update):
        # A private chat with an allowed person, or nothing. In a group the
        # reply — built from their private context — would be read by everyone.
        chat = update.effective_chat
        if chat is None or chat.type != "private":
            return None
        telegram_user_id = update.effective_user.id
        if not self._is_allowed(telegram_user_id):
            return None
        return self.database.ensure_user(
            telegram_user_id,
            str(self.settings.timezone),
        )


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


def _keyboard(buttons) -> InlineKeyboardMarkup | None:
    """Time offers sit two to a row; a task row is one Done button; a reminder
    row is its Cancel and Edit side by side; numbered rule removers, five a row."""
    if not buttons:
        return None
    kinds = {data.split(":")[1] for _, data in buttons}
    per_row = 1 if "done" in kinds else 5 if kinds <= {"unrule", "unlife", "unmem"} else 2
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data) for label, data in buttons[i:i + per_row]]
         for i in range(0, len(buttons), per_row)])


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
        self._brain_changed = brain_changed      # re-projects the vault after a rule changes; may be None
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
            logging.getLogger(__name__).warning("vault refresh after a rule change failed", exc_info=True)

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


_TELEGRAM_LIMIT = 3900  # headroom under Telegram's hard 4096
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


def _is_stale_claim(reminder, now: datetime) -> bool:
    return reminder.claimed_at is None or now - reminder.claimed_at > _STALE_CLAIM
_TELEGRAM_TIMEOUT = 30.0  # seconds; library default is 5


def _tg_len(text: str) -> int:
    """Telegram's 4096 cap counts UTF-16 code units (astral chars count as
    2), not Python code points — an emoji-dense reply near the limit would
    otherwise still exceed the wire cap and be lost."""
    return len(text.encode("utf-16-le")) // 2


def _chunk_message(text: str, limit: int = _TELEGRAM_LIMIT) -> list[str]:
    """Split at paragraph boundaries, hard-splitting any monster paragraph."""
    if _tg_len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        while _tg_len(para) > limit:        # a single over-limit paragraph
            if current:
                chunks.append(current)
                current = ""
            # limit//2 code points can never exceed `limit` UTF-16 units.
            head_len = limit if _tg_len(para[:limit]) <= limit else limit // 2
            chunks.append(para[:head_len])
            para = para[head_len:]
        candidate = f"{current}\n\n{para}" if current else para
        if _tg_len(candidate) > limit:
            chunks.append(current)
            current = para
        else:
            current = candidate
    if current:
        chunks.append(current)
    return [c for c in chunks if c.strip()]
