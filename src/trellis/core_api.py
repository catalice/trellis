"""The app's door: a second way in, beside Telegram.

It carries the same turns and the same presses, and adds a read of the
conversation for a screen. It holds no logic of its own: a turn is the
assembler's, a press is `core_actions.Decisions`', one-at-a-time is the
clock's. What it hands over is INFORMATION — a reply in its parts, a card as
its text and buttons — never a message shaped for one front end.

One person per instance, as everywhere: the door serves the person named in
TELEGRAM_ALLOWED_USERS (the id Trellis knows them by), to whoever holds the
token. No token set, no door.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
from datetime import datetime, timezone
from typing import AsyncIterator

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from trellis.core_clock import Clock
from trellis.core_history import SCHEDULED_TURN

_log = logging.getLogger(__name__)

_STILL_WORKING_EVERY = 10.0   # seconds of silence before saying so: a quiet connection gets cut by what sits in front
_MAX_MESSAGE_CHARS = 20_000
_TRANSCRIPT_PAGE = 50
_TRANSCRIPT_MAX = 200
_SHUTDOWN_GRACE = 5           # seconds an open reply gets to finish when Trellis stops

# NEVER claim "nothing was changed": tool calls from earlier in the turn may
# already have committed before the failure.
_TURN_FAILED = ("Something went wrong mid-turn. Anything I'd already done before the error is saved — "
                "ask me what changed before redoing it.")
_NO_REPLY = "Something went wrong — no response was generated. Please try again."
_PRESS_FAILED = "Something went wrong with that button. Ask me what's stored before pressing again."


class ApiTrellis:
    def __init__(self, settings, database, assembler, clock: Clock, *, decisions=None, history=None) -> None:
        self.settings = settings
        self.database = database
        self.assembler = assembler
        self.clock = clock
        self._decisions = decisions
        self._history = history
        self._server: uvicorn.Server | None = None
        self._serving: asyncio.Task | None = None
        self._turns: set[asyncio.Task] = set()   # turns in flight: each runs to its end whoever is still listening

    # --- the door as start-up opens and closes it ---------------------------------

    async def open(self) -> None:
        config = uvicorn.Config(self.app(), host=self.settings.api_host, port=self.settings.api_port,
                                log_level="warning", lifespan="off", timeout_graceful_shutdown=_SHUTDOWN_GRACE)
        self._server = _Server(config)
        self._serving = asyncio.create_task(self._server.serve())
        while not self._server.started:
            if self._serving.done():          # it could not listen (the port is taken, say): say so, don't run without it
                self._serving.result()
                raise RuntimeError("the app's door stopped before it could listen")
            await asyncio.sleep(0.05)
        _log.info("the app's door is listening on %s:%s", self.settings.api_host, self.settings.api_port)

    async def close(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._serving is not None:
            await asyncio.gather(self._serving, return_exceptions=True)
        if self._turns:                       # a turn that has started is finished, not dropped
            await asyncio.gather(*self._turns, return_exceptions=True)
        self._server = self._serving = None

    def app(self) -> Starlette:
        middleware = []
        if self.settings.api_origins:
            middleware.append(Middleware(
                CORSMiddleware, allow_origins=list(self.settings.api_origins),
                allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"]))
        return Starlette(middleware=middleware, routes=[
            Route("/turn", self.turn, methods=["POST"]),
            Route("/cards", self.cards, methods=["GET"]),
            Route("/press", self.press, methods=["POST"]),
            Route("/conversation", self.conversation, methods=["GET"]),
        ])

    # --- who is asking -------------------------------------------------------------

    def _user(self, request: Request):
        """The person this door serves, or None. The token is the whole of it:
        none set admits nobody, and so does a wrong one."""
        expected = self.settings.api_token
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        if not expected or scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), expected.encode()):
            return None
        allowed = sorted(self.settings.telegram_allowed_users)
        if len(allowed) != 1:
            return None
        return self.database.ensure_user(allowed[0], str(self.settings.timezone))

    # --- a message: the same turn Telegram runs -------------------------------------

    async def turn(self, request: Request) -> Response:
        user_id = await asyncio.to_thread(self._user, request)
        if user_id is None:
            return _refused()
        text = await _text_of(request, "text")
        if not text:
            return JSONResponse({"error": "Send {\"text\": \"…\"}."}, status_code=400)
        if len(text) > _MAX_MESSAGE_CHARS:
            return JSONResponse({"error": f"That is over {_MAX_MESSAGE_CHARS} characters — send it in parts."}, status_code=413)
        events: asyncio.Queue = asyncio.Queue()
        task = asyncio.create_task(self._run_turn(user_id, text, events))
        self._turns.add(task)
        task.add_done_callback(self._turns.discard)
        return StreamingResponse(_stream(events), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def _run_turn(self, user_id, text: str, events: asyncio.Queue) -> None:
        """The turn, under their lock, to its end — its own task, so someone
        closing the app mid-reply neither stops it nor lets the next one start
        early. What happens is put on `events` for whoever is listening."""
        loop = asyncio.get_running_loop()

        def on_step(tool: str) -> None:       # called from the turn's thread
            loop.call_soon_threadsafe(events.put_nowait, ("step", {"tool": tool}))

        try:
            async with self.clock.turn_lock(user_id):
                events.put_nowait(("working", {}))
                try:
                    result = await asyncio.to_thread(
                        lambda: self.assembler.take_turn(user_id, text, on_step=on_step))
                    reply = _reply(result)
                except Exception:
                    _log.exception("turn failed for user %s", user_id)
                    reply = {"text": _TURN_FAILED, "said": "", "confirmed": [], "beside": "",
                             "correction": _TURN_FAILED, "failed": True}
                reply["cards"] = await self._new_cards(user_id)
                events.put_nowait(("reply", reply))
        finally:
            events.put_nowait(None)

    async def _new_cards(self, user_id) -> list[dict]:
        """Anything this turn left waiting for their press, handed over WITH the
        reply. Marked delivered once handed over, as on any door."""
        if self._decisions is None:
            return []
        cards = []
        try:
            for decision in await asyncio.to_thread(self._decisions.waiting, user_id):
                cards.append(_card(decision))
                await asyncio.to_thread(self._decisions.delivered, user_id, decision, datetime.now(timezone.utc))
        except Exception:
            _log.warning("could not hand over a waiting decision; it stays waiting", exc_info=True)
        return cards

    # --- cards and presses ----------------------------------------------------------

    async def cards(self, request: Request) -> Response:
        """What is waiting that no door has shown yet — a check-in can leave one
        with nobody talking. Handed over here, it counts as shown."""
        user_id = await asyncio.to_thread(self._user, request)
        if user_id is None:
            return _refused()
        async with self.clock.turn_lock(user_id):
            return JSONResponse({"cards": await self._new_cards(user_id)})

    async def press(self, request: Request) -> Response:
        """A button under a card. Decided in Python — no model turn — under their
        turn lock, so it can't interleave with one."""
        user_id = await asyncio.to_thread(self._user, request)
        if user_id is None:
            return _refused()
        data = await _text_of(request, "data")
        if not data or self._decisions is None:
            return JSONResponse({"error": "Send {\"data\": \"…\"} — a card's button."}, status_code=400)
        async with self.clock.turn_lock(user_id):
            try:
                outcome = await asyncio.to_thread(self._decisions.decide, user_id, data, datetime.now(timezone.utc))
            except Exception:
                _log.exception("a button press failed for user %s", user_id)
                # Nothing is known to have run: the buttons are the way to try again.
                return JSONResponse({"text": _PRESS_FAILED, "buttons_stay": True, "failed": True})
        return JSONResponse({"text": outcome.text, "buttons_stay": outcome.buttons_stay})

    # --- the conversation, read back --------------------------------------------------

    async def conversation(self, request: Request) -> Response:
        user_id = await asyncio.to_thread(self._user, request)
        if user_id is None:
            return _refused()
        if self._history is None:
            return JSONResponse({"turns": []})
        try:
            limit = max(1, min(int(request.query_params.get("limit", _TRANSCRIPT_PAGE)), _TRANSCRIPT_MAX))
            raw = request.query_params.get("before")
            before = datetime.fromisoformat(raw) if raw else None
        except ValueError:
            return JSONResponse({"error": "`limit` is a number; `before` is a time as this door gave it."}, status_code=400)
        turns = await asyncio.to_thread(lambda: self._history.transcript(user_id, before=before, limit=limit))
        return JSONResponse({"turns": [_turn(t) for t in turns]})


# --- what is handed over ---------------------------------------------------------------

def _reply(result) -> dict:
    """A turn's reply in its parts. `text` is all of it joined, as Telegram
    sends it; the parts are for a screen that shows them separately."""
    return {
        "text": result.text or _NO_REPLY,
        "said": getattr(result, "said", "") or "",
        "confirmed": _lines(getattr(result, "confirmed", "")),
        "beside": getattr(result, "beside", "") or "",
        "correction": getattr(result, "correction", "") or "",
        "failed": False,
    }


def _card(decision) -> dict:
    return {"ref": str(decision.ref), "text": decision.text,
            "buttons": [{"label": label, "data": data} for label, data in decision.buttons]}


def _turn(turn) -> dict:
    """One row of the conversation, told for what it is. `kind`: `said` is
    theirs; `reply` is Trellis's; `scheduled` is a check-in's instruction, on
    their side of the record but not their words; `note` is the record's own
    line (a card was sent, a button was pressed) — not something anyone said."""
    content = turn.content or ""
    row = {"id": str(turn.id), "at": turn.created_at.isoformat(), "text": content}
    if turn.role == "user":
        row["kind"] = "scheduled" if content.startswith(SCHEDULED_TURN) else "said"
        return row
    parts = turn.parts
    if parts:
        row.update(kind="reply", text=_without_trace(content), said=parts.get("said", ""),
                   confirmed=_lines(parts.get("confirmed", "")), beside=parts.get("beside", ""),
                   correction=parts.get("correction", ""))
    elif content.startswith("["):
        row["kind"] = "note"
    else:
        row.update(kind="reply", text=_without_trace(content))
    return row


def _without_trace(content: str) -> str:
    """A saved reply carries a last line for the model — which tools ran. It was
    never sent to them, and a screen doesn't show it."""
    head, sep, last = content.rpartition("\n")
    if last.startswith("[actions taken:"):
        return head if sep else ""
    return content


def _lines(text: str) -> list[str]:
    return [line for line in (text or "").splitlines() if line.strip()]


def _refused() -> Response:
    return JSONResponse({"error": "Not for you."}, status_code=401, headers={"WWW-Authenticate": "Bearer"})


async def _text_of(request: Request, field: str) -> str:
    try:
        body = await request.json()
    except Exception:
        return ""
    value = body.get(field) if isinstance(body, dict) else None
    return value.strip() if isinstance(value, str) else ""


async def _stream(events: asyncio.Queue) -> AsyncIterator[str]:
    """What happens in the turn, as it happens: `working` (again whenever it has
    been quiet a while — a silent connection gets cut), `step` for each thing the
    turn reaches for, then `reply`, once, and the stream ends."""
    while True:
        try:
            event = await asyncio.wait_for(events.get(), timeout=_STILL_WORKING_EVERY)
        except asyncio.TimeoutError:
            yield _sse("working", {})
            continue
        if event is None:
            return
        yield _sse(*event)


def _sse(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class _Server(uvicorn.Server):
    """uvicorn, without its own signal handling: start-up owns stopping, for
    every door at once."""

    def install_signal_handlers(self) -> None:   # older uvicorn
        pass

    @contextlib.contextmanager
    def capture_signals(self):                   # newer uvicorn
        yield
