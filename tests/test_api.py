"""The app's door (core_api) and the start-up that opens doors (core_main.run).

The door carries the same turn Telegram does and hands it over in parts; it
admits nobody without the token; a press is decided in Python under the turn
lock; the conversation reads back as it was had. Start-up owns the running:
doors are opened, the clock started, everything closed in turn.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from harness import ScriptedModel, Step
from trellis.core_actions import Decision, Pressed, done
from trellis.core_api import ApiTrellis
from trellis.core_clock import Clock
from trellis.core_config import API_TOKEN_MIN_CHARS, Settings
from trellis.core_history import SCHEDULED_TURN, ConversationTurn
from trellis.core_main import run, wire
from trellis.core_oracle import Oracle, OracleResult

TOKEN = "t" * 48
UID = uuid4()
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class _Assembler:
    """A turn that reaches for two things, then replies in parts."""
    def __init__(self, clock: Clock, fails=False):
        self.clock, self.fails, self.messages, self.locked_during = clock, fails, [], None

    def take_turn(self, user_id, message, *, rounds=None, on_step=None):
        self.messages.append(message)
        self.locked_during = self.clock.turn_lock(user_id).locked()
        if on_step:
            on_step("focus_get")
            on_step("focus_add")
        if self.fails:
            raise RuntimeError("the model went away")
        return OracleResult("Added it.\n\n✓ Task: buy milk", said="Added it.", confirmed="✓ Task: buy milk")


class _Decisions:
    def __init__(self, waiting=(), raises=False, stay=False):
        self._waiting, self.raises, self.stay = list(waiting), raises, stay
        self.delivered_refs, self.pressed = [], []

    def waiting(self, user_id):
        return list(self._waiting)

    def delivered(self, user_id, decision, now):
        self.delivered_refs.append(decision.ref)
        self._waiting = [d for d in self._waiting if d.ref != decision.ref]

    def decide(self, user_id, data, now):
        if self.raises:
            raise RuntimeError("the database went away")
        self.pressed.append(data)
        return Pressed("Stored: the week of 7 Dec.", buttons_stay=self.stay)


class _History:
    def __init__(self, turns):
        self.turns, self.asked = turns, None

    def transcript(self, user_id, *, before=None, limit=50):
        self.asked = (before, limit)
        return self.turns


def _door(*, token=TOKEN, allowed=frozenset({12345}), decisions=None, history=None, fails=False):
    settings = SimpleNamespace(api_token=token, telegram_allowed_users=allowed, timezone=timezone.utc,
                               api_origins=(), api_host="127.0.0.1", api_port=0)
    database = SimpleNamespace(ensure_user=lambda telegram_id, tz: UID)
    clock = Clock()
    assembler = _Assembler(clock, fails=fails)
    door = ApiTrellis(settings, database, assembler, clock, decisions=decisions, history=history)
    return door, assembler, TestClient(door.app())


def _events(response) -> list[tuple[str, dict]]:
    out = []
    for block in response.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        out.append((lines["event"], json.loads(lines["data"])))
    return out


CARD = Decision(ref=uuid4(), text="Week of 7 Dec\nMon easy 30min", buttons=(("Store this", "plan:store:1"), ("Change it", "plan:change:1")))


# --- who gets in ---------------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN},
                                     {"Authorization": f"Basic {TOKEN}"}])
def test_without_the_token_every_way_in_is_refused(headers):
    door, assembler, client = _door(decisions=_Decisions([CARD]), history=_History([]))
    assert client.post("/turn", json={"text": "hi"}, headers=headers).status_code == 401
    assert client.get("/cards", headers=headers).status_code == 401
    assert client.post("/press", json={"data": "plan:store:1"}, headers=headers).status_code == 401
    assert client.get("/conversation", headers=headers).status_code == 401
    assert assembler.messages == []


def test_no_token_set_admits_nobody_whatever_is_sent():
    door, assembler, client = _door(token="")
    for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer anything"}):
        assert client.post("/turn", json={"text": "hi"}, headers=headers).status_code == 401
    assert assembler.messages == []


def test_the_token_serves_only_when_one_person_is_named():
    door, assembler, client = _door(allowed=frozenset())
    assert client.post("/turn", json={"text": "hi"}, headers=AUTH).status_code == 401
    assert assembler.messages == []


# --- a turn ---------------------------------------------------------------------------

def test_a_message_runs_the_turn_and_comes_back_in_its_parts():
    door, assembler, client = _door()
    events = _events(client.post("/turn", json={"text": "  buy milk  "}, headers=AUTH))
    assert assembler.messages == ["buy milk"]
    assert [name for name, _ in events] == ["working", "step", "step", "reply"]
    assert [data["tool"] for name, data in events if name == "step"] == ["focus_get", "focus_add"]
    reply = events[-1][1]
    assert reply["text"] == "Added it.\n\n✓ Task: buy milk"          # what Telegram would send, whole
    assert reply["said"] == "Added it." and reply["confirmed"] == ["✓ Task: buy milk"]
    assert reply["correction"] == "" and reply["failed"] is False and reply["cards"] == []


def test_the_turn_runs_under_their_turn_lock_and_lets_go_of_it():
    door, assembler, client = _door()
    client.post("/turn", json={"text": "hi"}, headers=AUTH)
    assert assembler.locked_during is True
    assert door.clock.turn_lock(UID).locked() is False


def test_a_card_the_turn_left_waiting_comes_with_the_reply_and_counts_as_shown():
    decisions = _Decisions([CARD])
    door, _, client = _door(decisions=decisions)
    reply = _events(client.post("/turn", json={"text": "plan next week"}, headers=AUTH))[-1][1]
    assert reply["cards"] == [{"ref": str(CARD.ref), "text": CARD.text, "buttons": [
        {"label": "Store this", "data": "plan:store:1"}, {"label": "Change it", "data": "plan:change:1"}]}]
    assert decisions.delivered_refs == [CARD.ref]
    assert client.get("/cards", headers=AUTH).json() == {"cards": []}      # shown once, not twice


def test_a_turn_that_fails_says_so_without_claiming_nothing_changed():
    door, _, client = _door(fails=True)
    reply = _events(client.post("/turn", json={"text": "hi"}, headers=AUTH))[-1][1]
    assert reply["failed"] is True and "already done before the error is saved" in reply["text"]
    assert "nothing" not in reply["text"].lower()
    assert door.clock.turn_lock(UID).locked() is False


@pytest.mark.parametrize("body", [{}, {"text": ""}, {"text": "   "}, {"text": 7}, ["hi"]])
def test_an_empty_message_is_not_a_turn(body):
    door, assembler, client = _door()
    assert client.post("/turn", json=body, headers=AUTH).status_code == 400
    assert assembler.messages == []


def test_a_silent_stretch_says_still_working():
    """A quiet connection gets cut by what sits in front of the door; the stream
    speaks whenever the turn has been silent a while."""
    import trellis.core_api as api

    async def go():
        events: asyncio.Queue = asyncio.Queue()
        stream = api._stream(events)
        first = await stream.__anext__()
        events.put_nowait(("reply", {"text": "done"}))
        events.put_nowait(None)
        rest = [chunk async for chunk in stream]
        return first, rest

    old, api._STILL_WORKING_EVERY = api._STILL_WORKING_EVERY, 0.01
    try:
        first, rest = asyncio.run(go())
    finally:
        api._STILL_WORKING_EVERY = old
    assert first.startswith("event: working")
    assert rest[-1].startswith("event: reply")


# --- cards and presses -----------------------------------------------------------------

def test_a_card_left_by_a_check_in_is_handed_over_once():
    decisions = _Decisions([CARD])
    door, _, client = _door(decisions=decisions)
    assert [c["ref"] for c in client.get("/cards", headers=AUTH).json()["cards"]] == [str(CARD.ref)]
    assert decisions.delivered_refs == [CARD.ref]
    assert client.get("/cards", headers=AUTH).json() == {"cards": []}


def test_a_press_is_decided_by_the_record_not_a_turn():
    decisions = _Decisions()
    door, assembler, client = _door(decisions=decisions)
    out = client.post("/press", json={"data": "plan:store:1"}, headers=AUTH).json()
    assert out == {"text": "Stored: the week of 7 Dec.", "buttons_stay": False}
    assert decisions.pressed == ["plan:store:1"] and assembler.messages == []


def test_when_nothing_ran_the_buttons_stay():
    door, _, client = _door(decisions=_Decisions(stay=True))
    assert client.post("/press", json={"data": "plan:store:1"}, headers=AUTH).json()["buttons_stay"] is True


def test_a_press_that_errors_keeps_its_buttons_and_does_not_say_what_happened():
    door, _, client = _door(decisions=_Decisions(raises=True))
    out = client.post("/press", json={"data": "plan:store:1"}, headers=AUTH).json()
    assert out["failed"] is True and out["buttons_stay"] is True
    assert "Ask me what's stored" in out["text"]


# --- the conversation, read back -----------------------------------------------------------

def test_the_conversation_reads_back_each_row_for_what_it_is():
    at = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)

    def row(role, content, parts=None, minutes=0):
        return ConversationTurn(id=uuid4(), user_id=UID, role=role, content=content,
                                created_at=at + timedelta(minutes=minutes), parts=parts)

    history = _History([
        row("user", "buy milk"),
        row("assistant", "Added it.\n\n✓ Task: buy milk\n[actions taken: focus_add → saved]",
            parts={"said": "Added it.", "confirmed": "✓ Task: buy milk"}, minutes=1),
        row("user", f"{SCHEDULED_TURN} This is the instruction they set…]", minutes=2),
        row("assistant", "Morning. Here is the day.\n[actions taken: focus_get → 3 tasks]", minutes=3),   # saved before parts were kept
        row("assistant", "[Sent to them as its own message, with Store this / Change it buttons]\nWeek…", minutes=4),
    ])
    door, _, client = _door(history=history)
    turns = client.get("/conversation?limit=20", headers=AUTH).json()["turns"]
    assert [t["kind"] for t in turns] == ["said", "reply", "scheduled", "reply", "note"]
    assert turns[1]["said"] == "Added it." and turns[1]["confirmed"] == ["✓ Task: buy milk"]
    assert turns[1]["text"] == "Added it.\n\n✓ Task: buy milk"             # the model's own trace line is not shown
    assert turns[3]["text"] == "Morning. Here is the day." and "said" not in turns[3]
    assert history.asked == (None, 20)


def test_an_earlier_page_is_asked_for_by_time():
    history = _History([])
    door, _, client = _door(history=history)
    when = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
    assert client.get("/conversation", params={"before": when.isoformat(), "limit": "5000"}, headers=AUTH).status_code == 200
    assert history.asked == (when, 200)                                    # a page has a ceiling
    assert client.get("/conversation?before=yesterday", headers=AUTH).status_code == 400


# --- the turn's parts and steps (core_oracle) ---------------------------------------------

def test_the_reply_is_its_parts_joined_and_each_step_is_told():
    told = []
    model = ScriptedModel([Step(text="On it.", tools=(("save", {"what": "milk"}),)), Step(text="Saved.")])
    result = Oracle(model).run("system", [{"role": "user", "content": "buy milk"}],
                               [{"name": "save"}], {"save": lambda _in: done("kept", confirm="Task: buy milk")},
                               on_step=told.append)
    assert told == ["save"]
    assert result.said == "On it.\n\nSaved." and result.confirmed and result.correction == ""
    assert result.text == "\n\n".join(p for p in (result.said, result.beside, result.confirmed, result.correction) if p)


def test_a_door_that_cannot_show_a_step_does_not_cost_the_turn():
    def broken(_name):
        raise RuntimeError("nobody is listening")
    model = ScriptedModel([Step(tools=(("look", {}),)), Step(text="Here it is.")])
    result = Oracle(model).run("system", [{"role": "user", "content": "show me"}],
                               [{"name": "look"}], {"look": lambda _in: "three tasks"},
                               read_only={"look"}, on_step=broken)
    assert result.text == "Here it is."


# --- settings: which doors -------------------------------------------------------------------

def _settings(**changes) -> Settings:
    base = Settings(telegram_bot_token="bot-token", telegram_allowed_users=frozenset({12345}), anthropic_api_key="key",
                    anthropic_model="m", database_url="postgres://x", timezone=timezone.utc, trellis_secret_key="")
    return dataclasses.replace(base, **changes)


def test_telegram_alone_is_still_a_whole_trellis():
    _settings().validate()


def test_the_apps_door_alone_is_a_whole_trellis():
    _settings(telegram_bot_token="", api_token=TOKEN).validate()


def test_no_door_at_all_is_refused():
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN is required"):
        _settings(telegram_bot_token="").validate()


def test_a_guessable_token_is_refused():
    with pytest.raises(ValueError, match="too short"):
        _settings(api_token="x" * (API_TOKEN_MIN_CHARS - 1)).validate()


def test_the_apps_door_needs_to_know_whose_data_it_serves():
    with pytest.raises(ValueError, match="does not name one person"):
        _settings(api_token=TOKEN, telegram_allowed_users=frozenset()).validate()


def test_the_door_listens_on_this_machine_only_unless_told():
    assert _settings().api_host == "127.0.0.1" and _settings().api_token == ""


# --- start-up owns the running (core_main.run) ---------------------------------------------

class _Door:
    def __init__(self, name, log, fails=False):
        self.name, self.log, self.fails = name, log, fails

    async def open(self):
        if self.fails:
            raise RuntimeError(f"{self.name} could not open")
        self.log.append(f"open {self.name}")

    async def close(self):
        self.log.append(f"close {self.name}")


class _Clock:
    def __init__(self, log):
        self.log = log

    def start(self, door=None):
        self.log.append(f"clock on, delivering through {getattr(door, 'name', None)}")

    async def stop(self):
        self.log.append("clock off")


def _run(doors, clock, **kw):
    async def go():
        stop = asyncio.Event()
        running = asyncio.create_task(run(doors, clock, stop=stop, **kw))
        await asyncio.sleep(0.01)
        stop.set()
        await running
    asyncio.run(go())


def test_doors_open_then_the_clock_starts_and_everything_closes_in_turn():
    log = []
    telegram, api = _Door("telegram", log), _Door("api", log)
    _run([telegram, api], _Clock(log), delivers=telegram)
    assert log == ["open telegram", "open api", "clock on, delivering through telegram",
                   "clock off", "close api", "close telegram"]


def test_the_apps_door_alone_runs_with_the_clock_and_no_delivery():
    log = []
    _run([_Door("api", log)], _Clock(log))
    assert log == ["open api", "clock on, delivering through None", "clock off", "close api"]


def test_a_door_that_cannot_open_stops_the_start_and_closes_what_had_opened():
    log = []
    with pytest.raises(RuntimeError, match="api could not open"):
        _run([_Door("telegram", log), _Door("api", log, fails=True)], _Clock(log))
    assert log == ["open telegram", "clock off", "close telegram"]         # the clock never started


def test_with_no_door_to_deliver_nothing_due_is_claimed():
    """Reminders wait on the record for a door that can deliver them: the clock
    does not claim or run what it has nobody to hand to."""
    claimed = []
    reminders = SimpleNamespace(upcoming=lambda *a, **k: claimed.append("looked") or [])

    async def go():
        clock = Clock(database=SimpleNamespace(list_users=lambda: [(UID, 12345)]), reminders=reminders)
        clock.start(None)
        await asyncio.sleep(0.05)
        await clock.stop()
    asyncio.run(go())
    assert claimed == []


# --- Telegram is a door start-up opens and closes --------------------------------------------

def test_telegram_opens_and_closes_in_the_order_its_own_run_forever_did():
    from trellis.core_telegram import TelegramTrellis
    log = []

    class _Updater:
        running = True

        async def start_polling(self, **kw):
            log.append("listen")

        async def stop(self):
            log.append("stop listening")

    class _Application:
        running = True
        updater = _Updater()
        bot = SimpleNamespace()

        async def initialize(self):
            log.append("connect")

        async def start(self):
            log.append("start")

        async def stop(self):
            log.append("stop")

        async def shutdown(self):
            log.append("disconnect")

    async def commands(_commands):
        log.append("commands")
    _Application.bot.set_my_commands = commands

    door = TelegramTrellis.__new__(TelegramTrellis)
    door.build = lambda: _Application()
    door._message_log, door._marker_hour, door._chat_ttl_hours = None, -1, 0
    door._marker_task = door._chat_sweep_task = None
    import logging
    door.logger = logging.getLogger("test")

    async def go():
        await door.open()
        await door.close()
        await door.close()                                                # closing twice is harmless
    asyncio.run(go())
    assert log == ["connect", "commands", "listen", "start", "stop listening", "stop", "disconnect"]


# --- as deployed: the same turn, whichever door ------------------------------------------------

def test_a_message_through_the_door_is_the_turn_telegram_runs(pg_database, monkeypatch):
    """core_main.wire(), a real database, a scripted model: the same message
    sent through each door leaves the same record and the same reply."""
    for key in ("TAVILY_API_KEY", "GUARDIAN_API_KEY", "GROQ_API_KEY", "TRELLIS_SECRET_KEY"):
        monkeypatch.setenv(key, "")

    def script():
        return ScriptedModel([Step(tools=(("focus_add", {"what": "task", "title": "Book the dentist"}),)),
                              Step(text="Booked in your list.")])

    def person():
        telegram_id = int(uuid4().int % 10**9)
        user = pg_database.ensure_user(telegram_id, "UTC")
        settings = dataclasses.replace(Settings.from_env(), telegram_allowed_users=frozenset({telegram_id}),
                                       api_token=TOKEN, timezone=timezone.utc)
        wiring = wire(settings, pg_database, script())
        return user, settings, wiring

    def record(wiring, user):
        # Each person's task has its own id; everything else must match word for word.
        turns = wiring.history.transcript(user, limit=20)
        return [(t.role, re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "<id>", t.content)) for t in turns]

    # Onboarding is its own conversation; these two are past it.
    from trellis.core_profile import PostgresUserProfileRepository, UserProfile
    now = datetime.now(timezone.utc)

    by_telegram, _, wired = person()
    PostgresUserProfileRepository(pg_database).upsert(UserProfile(
        user_id=by_telegram, name="Sam", physical_notes=None, cognitive_notes=None, updated_at=now))
    text = wired.assembler.handle_turn(by_telegram, "book the dentist")

    by_app, settings, wired_app = person()
    PostgresUserProfileRepository(pg_database).upsert(UserProfile(
        user_id=by_app, name="Sam", physical_notes=None, cognitive_notes=None, updated_at=now))
    door = ApiTrellis(settings, pg_database, wired_app.assembler, Clock(),
                      decisions=wired_app.decisions, history=wired_app.history)
    client = TestClient(door.app())
    events = _events(client.post("/turn", json={"text": "book the dentist"}, headers=AUTH))
    reply = events[-1][1]

    assert reply["text"] == text and "Booked in your list." in reply["said"]
    assert ("step", {"tool": "focus_add"}) in events
    assert record(wired_app, by_app) == record(wired, by_telegram)          # the same record, word for word
    assert [t.title for t in wired_app.task_service.list_open(by_app)] == ["Book the dentist"]

    # And it reads back through the door as it was shown.
    turns = client.get("/conversation", headers=AUTH).json()["turns"]
    assert [t["kind"] for t in turns] == ["said", "reply"]
    assert turns[1]["said"] == reply["said"] and turns[1]["confirmed"] == reply["confirmed"]
    assert "[actions taken" not in turns[1]["text"]
