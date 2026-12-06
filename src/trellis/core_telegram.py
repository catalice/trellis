from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from trellis.core_assembler import Assembler
from trellis.core_clock import Clock
from trellis.core_commands import COMMANDS, QuickWrites, _after_command, help_text
from trellis.core_config import Settings
from trellis.infra_memory import MemoryIndex
from trellis.infra_postgres import PostgresDatabase
from trellis.domain_focus_service import ReminderService, TaskService

# (audio_bytes) -> transcript
Transcriber = Callable[[bytes], str]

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
        clock: Clock | None = None,   # what runs on the clock, and one turn at a time (core_clock)
        message_log=None,        # history repo: telegram message registry (chat sweep)
        decisions=None,          # what is waiting for a button press, and what a press does
        tasks: TaskService | None = None,   # with reminders: /task and /remind save without a turn
        preferences=None,        # the preference rows: /prefs and /pref
        brain_changed=None,      # optional hook after a rule or life line changes (none wired today)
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
        self.clock = clock if clock is not None else Clock()
        self._application: Application | None = None   # set once Telegram is up: how the clock's messages go out
        self._running: Application | None = None        # the open door, while it is open
        self._message_log = message_log
        self._decisions = decisions
        self._chat_ttl_hours = getattr(settings, "chat_ttl_hours", 0)
        self._marker_hour = getattr(settings, "marker_hour", -1)
        self._marker_task: asyncio.Task | None = None
        self._chat_sweep_task: asyncio.Task | None = None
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

    # --- the door as start-up opens and closes it (core_main) ----------------------

    async def open(self) -> None:
        """Open the door: connect, say what the commands are, begin listening.
        The same steps, in the same order, the library's own run-forever took —
        but start-up owns the running now, so Telegram is one door among doors."""
        application = self.build()
        await application.initialize()
        await self._post_init(application)

        def polling_error(exc) -> None:     # a hiccup fetching updates goes to the registered error handler
            application.create_task(application.process_error(error=exc, update=None))

        await application.updater.start_polling(allowed_updates=Update.ALL_TYPES, error_callback=polling_error)
        await application.start()
        self._running = application

    async def close(self) -> None:
        application, self._running = getattr(self, "_running", None), None
        if application is None:
            return
        if application.updater.running:
            await application.updater.stop()
        if application.running:
            await application.stop()
        await application.shutdown()
        await self._post_shutdown(application)

    async def _on_error(self, update, context) -> None:
        """Registered handler: polling/network hiccups get one WARNING line
        instead of a naked 'No error handlers are registered' traceback."""
        self.logger.warning("telegram error: %s", context.error)

    async def _post_init(self, application: Application) -> None:
        try:   # the "/" menu in the chat; best-effort, the commands work without it
            await application.bot.set_my_commands([(name, blurb) for name, _usage, blurb in COMMANDS])
        except Exception:
            self.logger.warning("could not register the command menu", exc_info=True)
        self._application = application
        if self._marker_hour >= 0 and self._message_log is not None:
            self._marker_task = asyncio.create_task(self._marker_loop(application))
        if self._chat_ttl_hours > 0 and self._message_log is not None:
            self._chat_sweep_task = asyncio.create_task(
                self._chat_sweep_loop(application)
            )

    async def _post_shutdown(self, application: Application) -> None:
        for attr in ("_marker_task", "_chat_sweep_task"):
            task = getattr(self, attr)
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            setattr(self, attr, None)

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

    # --- the door the clock sends through (core_clock.Door) -----------------------

    def serves(self, address) -> bool:
        return self._is_allowed(address)

    async def send(self, address, text: str) -> bool:
        return await self._send_text(self._application, address, text)

    async def send_waiting(self, address, user_id) -> None:
        await self._send_waiting_decisions(self._application.bot, address, user_id)

    async def working(self, address) -> None:
        await self._typing_keepalive(_ChatShim(self._application.bot, address))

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
        async with self.clock.turn_lock(user_id):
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
        async with self.clock.turn_lock(user_id):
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


_TELEGRAM_LIMIT = 3900  # headroom under Telegram's hard 4096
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
