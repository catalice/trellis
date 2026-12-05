"""Unit tests for core pieces: router defaults, oracle tool trace, the oracle's delivery guarantees."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from trellis.core_actions import done
from trellis.core_oracle import OracleResult, ToolCall
from trellis.core_router import Router

NOW = datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)
UID = uuid4()


class TestRouter:
    SIGNALS = {"focus": ["task", "remind"], "move": ["run", "garmin"]}

    def test_matches_signal(self):
        r = Router(self.SIGNALS, default_domain="focus")
        assert r.route("how was my run") == {"move"}

    def test_multiple_domains(self):
        r = Router(self.SIGNALS, default_domain="focus")
        assert r.route("task list before my run") == {"focus", "move"}

    def test_unmatched_goes_to_default(self):
        r = Router(self.SIGNALS, default_domain="focus")
        assert r.route("hello there") == {"focus"}

    def test_reminder_variants_route(self):
        r = Router(self.SIGNALS, default_domain="focus")
        assert r.route("could you add a reminder please") == {"focus"}
        assert r.route("remind me tomorrow") == {"focus"}

    def test_no_default_returns_empty(self):
        r = Router(self.SIGNALS)
        assert r.route("hello there") == set()


class TestOracleTrace:
    def test_trace_renders_calls(self):
        result = OracleResult("Done.", (
            ToolCall("create_task", "Task created: Buy dresses"),
            ToolCall("set_reminder", "Reminder set: Fitting"),
        ))
        assert result.trace() == (
            "[actions taken: create_task → Task created: Buy dresses; "
            "set_reminder → Reminder set: Fitting]"
        )

    def test_no_calls_no_trace(self):
        assert OracleResult("Just chat.").trace() is None


class TestOracleSilentFinish:
    """The 2 Aug 'Something went wrong' bug: the model called tools (which
    succeeded — task dropped, effort updated) then ended its turn with no text.
    Empty text after successful tool calls must fall back to the tool results,
    never surface as a failure."""

    class _Resp:
        def __init__(self, stop_reason, content):
            self.stop_reason = stop_reason
            self.content = content

    class _Block:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    def _oracle(self, responses):
        from trellis.core_oracle import Oracle

        class FakeMessages:
            def __init__(self, resps): self._resps = list(resps)
            def create(self, **kwargs): return self._resps.pop(0)

        class FakeClient:
            def __init__(self, resps): self.messages = FakeMessages(resps)

        # Through the real Anthropic connector, fed Anthropic-shaped responses:
        # the behaviour these tests lock must hold across the model boundary.
        from trellis.infra_anthropic import AnthropicConnector
        return Oracle(AnthropicConnector(FakeClient(responses), "test"))

    def test_silent_end_turn_is_nudged_once(self):
        """A silent end_turn after tools now gets ONE nudge call asking the
        model to speak — the model's own words beat a receipt dump."""
        tool_use = self._Block(type="tool_use", name="save_to_effort", id="t1",
                               input={"text": "cabinet door"})
        oracle = self._oracle([
            self._Resp("tool_use", [tool_use]),
            self._Resp("end_turn", []),          # model goes silent
            self._Resp("end_turn", [self._Block(type="text", text="Kept that on your Dining Area page.")]),
        ])
        result = oracle.run("sys", [{"role": "user", "content": "hi"}],
                            tools=[{"name": "save_to_effort"}],
                            handlers={"save_to_effort": lambda inp: done("Saved to effort 'Dining Area Upgrade'.")})
        assert result.text == "Kept that on your Dining Area page."
        assert result.tool_calls[0].name == "save_to_effort"

    def test_silent_after_nudge_falls_back_to_tool_results(self):
        """If the nudge ALSO comes back silent, the deterministic fallback
        (tool-result receipts) still guarantees a reply — never a failure."""
        tool_use = self._Block(type="tool_use", name="save_to_effort", id="t1",
                               input={"text": "cabinet door"})
        oracle = self._oracle([
            self._Resp("tool_use", [tool_use]),
            self._Resp("end_turn", []),          # silent
            self._Resp("end_turn", []),          # nudge ignored — still silent
        ])
        result = oracle.run("sys", [{"role": "user", "content": "hi"}],
                            tools=[{"name": "save_to_effort"}],
                            handlers={"save_to_effort": lambda inp: done("Saved to effort 'Dining Area Upgrade'.")})
        assert result.text == "Saved to effort 'Dining Area Upgrade'."

    def test_text_reply_unchanged(self):
        oracle = self._oracle([
            self._Resp("end_turn", [self._Block(type="text", text="All done!")]),
        ])
        result = oracle.run("sys", [{"role": "user", "content": "hi"}], tools=[], handlers={})
        assert result.text == "All done!"


class TestOracleDeliversEveryStep:
    """The 15 Sep 'in the message I sent above' bug: the model answered in FULL
    and called log_state in the same step; only the final step's text shipped,
    so the answer existed in the model's history and never reached the user —
    the follow-up then read 'as I laid out above'. Every step's text ships."""

    _Resp = TestOracleSilentFinish._Resp
    _Block = TestOracleSilentFinish._Block
    _oracle = TestOracleSilentFinish._oracle

    def _tool(self):
        return self._Block(type="tool_use", name="log_state", id="t1", input={"text": "anxious"})

    def test_pre_tool_text_is_delivered_before_final_text(self):
        oracle = self._oracle([
            self._Resp("tool_use", [self._Block(type="text", text="Well done for running."), self._tool()]),
            self._Resp("end_turn", [self._Block(type="text", text="Logged the mood too.")]),
        ])
        result = oracle.run("sys", [{"role": "user", "content": "I ran! mood anxious"}],
                            tools=[{"name": "log_state"}], handlers={"log_state": lambda inp: done("State logged.")})
        assert result.text == "Well done for running.\n\nLogged the mood too."

    def test_exact_restatement_after_tool_is_not_doubled(self):
        oracle = self._oracle([
            self._Resp("tool_use", [self._Block(type="text", text="Well done."), self._tool()]),
            self._Resp("end_turn", [self._Block(type="text", text="Well done.")]),
        ])
        result = oracle.run("sys", [{"role": "user", "content": "I ran!"}],
                            tools=[{"name": "log_state"}], handlers={"log_state": lambda inp: done("State logged.")})
        assert result.text == "Well done."

    def test_pre_tool_text_then_silence_needs_no_nudge(self):
        """The model spoke, then called a tool, then ended silently: the user
        already has the words — no nudge call, the spoken text ships."""
        oracle = self._oracle([
            self._Resp("tool_use", [self._Block(type="text", text="Logged, and well done."), self._tool()]),
            self._Resp("end_turn", []),
        ])
        result = oracle.run("sys", [{"role": "user", "content": "I ran!"}],
                            tools=[{"name": "log_state"}], handlers={"log_state": lambda inp: done("State logged.")})
        assert result.text == "Logged, and well done."

    def test_rider_tells_the_model_its_earlier_text_ships(self):
        seen: list[dict] = []

        class Msgs:
            def __init__(self, resps): self._r = list(resps)
            def create(self, **kw):
                seen.append(kw)
                return self._r.pop(0)

        class Client:
            def __init__(self, resps): self.messages = Msgs(resps)

        from trellis.core_oracle import Oracle
        from trellis.infra_anthropic import AnthropicConnector
        oracle = Oracle(AnthropicConnector(Client([
            self._Resp("tool_use", [self._Block(type="text", text="Answer."), self._tool()]),
            self._Resp("end_turn", [self._Block(type="text", text="More.")]),
        ]), "test"))
        oracle.run("sys", [{"role": "user", "content": "q"}],
                   tools=[{"name": "log_state"}], handlers={"log_state": lambda inp: done("ok")})
        rider = seen[1]["messages"][-1]["content"][-1]["text"]
        assert "WILL reach them" in rider and "don't point them at it" in rider


class TestAnswerCheckRetired:
    """Item 29's gate was RETIRED 2 Sep 2026: near-silent for weeks, then it
    degraded replies (leaked its ACTIONS/DRAFT scaffold to the user, invented
    a duplicate message). The 29b prevention - their message re-attached behind
    every tool round - is the surviving fix. This locks the retirement."""

    def test_oracle_has_no_answer_check(self):
        import trellis.core_oracle as oracle
        assert not hasattr(oracle.Oracle, "_answer_checked")
        assert not hasattr(oracle, "_ANSWER_CHECK_SYSTEM")

class TestPreferencesLoading:
    """Preferences were written but never read (the 'saved under learn' black
    hole). Now: global preferences load every turn; domain preferences load with
    their routed domain."""

    class _FakePrefs:
        def __init__(self, data): self._data = data
        def get(self, user_id, domain): return self._data.get(domain)

    class _FakeHistory:
        def domain_summary(self, user_id, domain): return None

    def _assembler(self, prefs):
        from trellis.core_assembler import Assembler
        from trellis.core_registry import TrellisRegistry
        registry = TrellisRegistry()
        registry.add_domain("move", lambda uid, now: None, [], ["run"])
        return Assembler(
            oracle=None, registry=registry, history=self._FakeHistory(),
            permanent=[], always_tools=[],
            preferences=self._FakePrefs(prefs),
        )

    def test_global_prefs_load_every_turn(self):
        a = self._assembler({"global": "You never use tables."})
        ctx = a._build_context(UID, NOW, domains=set())
        assert "You never use tables." in ctx
        assert "always apply" in ctx

    def test_domain_prefs_load_when_routed(self):
        a = self._assembler({"move": "You prefer shorter sessions."})
        assert "shorter sessions" in a._build_context(UID, NOW, domains={"move"})
        assert "shorter sessions" not in a._build_context(UID, NOW, domains=set())

    def test_no_prefs_no_crash(self):
        a = self._assembler({})
        assert a._build_context(UID, NOW, domains={"move"}) is not None


class TestMessageChunking:
    """31 Aug: a 6,439-char reply vanished into Telegram's 4096 hard cap with
    the user told nothing. Over-limit texts chunk at paragraph boundaries."""

    def test_short_text_untouched(self):
        from trellis.core_telegram import _chunk_message
        assert _chunk_message("hello\n\nworld") == ["hello\n\nworld"]

    def test_long_text_chunks_under_limit(self):
        from trellis.core_telegram import _chunk_message
        text = "\n\n".join(f"para {i} " + "x" * 500 for i in range(15))
        chunks = _chunk_message(text)
        assert len(chunks) > 1
        assert all(len(c) <= 3900 for c in chunks)
        assert "para 0" in chunks[0]
        assert "para 14" in chunks[-1]

    def test_monster_paragraph_hard_splits(self):
        from trellis.core_telegram import _chunk_message
        chunks = _chunk_message("y" * 9000)
        assert all(len(c) <= 3900 for c in chunks)
        assert sum(len(c) for c in chunks) == 9000


class TestTurnFeedback:
    """14 Sep: the "🧠 on it…" placeholder send timed out (5s default) and,
    sitting outside any error handling, dropped the whole turn silently.
    Feedback is now a best-effort typing keep-alive; the reply is sent fresh."""

    @staticmethod
    def _bot(reply="the reply"):
        import asyncio
        from unittest.mock import MagicMock, AsyncMock
        from trellis.core_clock import Clock
        from trellis.core_telegram import TelegramTrellis
        bot = TelegramTrellis.__new__(TelegramTrellis)
        bot.clock = Clock()
        bot._message_log = None
        bot.logger = MagicMock()
        bot.assembler = MagicMock(handle_turn=MagicMock(return_value=reply))
        bot._maybe_alert_embed_failures = AsyncMock()
        update = MagicMock()
        update.message.chat.send_action = AsyncMock()
        update.message.reply_text = AsyncMock()
        return bot, update

    def test_reply_sent_fresh_with_typing_not_placeholder(self):
        import asyncio
        bot, update = self._bot()
        asyncio.run(bot._respond(update, "u1", "hi"))
        update.message.chat.send_action.assert_awaited_with("typing")
        sent = [c.args[0] for c in update.message.reply_text.await_args_list]
        assert sent == ["the reply"]           # no "on it…" bubble

    def test_typing_failure_does_not_cost_the_turn(self):
        import asyncio
        bot, update = self._bot()
        update.message.chat.send_action.side_effect = TimeoutError("Timed out")
        asyncio.run(bot._respond(update, "u1", "hi"))
        sent = [c.args[0] for c in update.message.reply_text.await_args_list]
        assert sent == ["the reply"]

    def test_markdown_failure_falls_back_to_plain(self):
        import asyncio
        bot, update = self._bot()
        update.message.reply_text.side_effect = [ValueError("bad markdown"), None]
        asyncio.run(bot._respond(update, "u1", "hi"))
        calls = update.message.reply_text.await_args_list
        assert calls[0].kwargs == {"parse_mode": "Markdown"}
        assert calls[1].kwargs == {}


class TestGuardianNews:
    """15 Sep: relevance over the whole archive — 'UK news today' returned June
    pieces about the Today programme. 9 Nov: newest-first matching any one word
    — 'Ukraine ceasefire talks' returned NHS pay talks. Both lessons hold at
    once only as RELEVANCE INSIDE A WINDOW; the window is the caller's, stated,
    never hidden in here."""

    def _ask(self, monkeypatch, **kw):
        from unittest.mock import MagicMock
        import trellis.infra_search as m
        captured = {}
        def fake_get(url, params, timeout):
            captured.update(params)
            resp = MagicMock()
            resp.json.return_value = {"response": {"results": [
                {"webTitle": "Story", "webUrl": "https://g/1", "sectionName": "UK news",
                 "webPublicationDate": "2026-09-15T08:00:00Z", "fields": {"trailText": "t"}}]}}
            return resp
        monkeypatch.setattr(m.httpx, "get", fake_get)
        return captured, m.guardian_search("UK news today", "key", **kw)

    def test_guardian_asks_relevance_and_carries_the_date(self, monkeypatch):
        captured, out = self._ask(monkeypatch)
        assert captured["order-by"] == "relevance"
        assert "from-date" not in captured          # no hidden window: the caller states one
        assert out.results[0].published == "2026-09-15"
        assert out.results[0].snippet.startswith("The Guardian · UK news")

    def test_the_callers_window_is_passed_on(self, monkeypatch):
        from datetime import date
        captured, _ = self._ask(monkeypatch, since=date(2026, 9, 8))
        assert captured["from-date"] == "2026-09-08"


class TestEarlierConversationCanBeReadBack:
    """A busy day pushed the morning out of the context window, and what was
    said that morning could not be read again."""

    class _History:
        """Searches first, then takes the newest — as the database does."""
        def __init__(self, turns):
            from types import SimpleNamespace
            from uuid import UUID
            self.turns = [SimpleNamespace(id=UUID(int=(i + 1) << 100), role=r, content=c, created_at=at)
                          for i, (at, r, c) in enumerate(turns)]

        def between(self, user_id, since, until, *, limit, words=(), before=None):
            found = [t for t in self.turns if since <= t.created_at < until
                     and all(w in t.content.lower() for w in words)]
            if before is not None:
                edge = next(t.created_at for t in self.turns if t.id == before)
                found = [t for t in found if t.created_at < edge]
            return found[-limit:], len(found)

        def turn(self, user_id, ref):
            found = [t for t in self.turns if str(t.id).startswith(ref)]
            return found[0] if len(found) == 1 else None

    def _read(self, turns, **asked):
        from datetime import timezone
        from uuid import uuid4
        from trellis.domain_focus_tool import handle_recall
        self.history = self._History(turns)
        return handle_recall(uuid4(), asked, None, memory=None, history=self.history, tz=timezone.utc)

    @staticmethod
    def _at(day, hour, minute=0):
        from datetime import datetime, timezone
        return datetime(2026, 3, day, hour, minute, tzinfo=timezone.utc)

    @staticmethod
    def _said(out):
        return [line.split("] ", 1)[1] for line in out.splitlines() if line.startswith("  [")]

    def test_a_day_is_read_in_order(self):
        out = self._read([(self._at(9, 10, 2), "user", "What if I took it easier?"),
                          (self._at(9, 10, 3), "assistant", "That could be the more direct route."),
                          (self._at(10, 9), "user", "Morning.")], since="2026-03-09")
        assert self._said(out) == ["9 Mar 10:02 THEY: What if I took it easier?",
                                   "9 Mar 10:03 YOU: That could be the more direct route."]

    def test_what_trellis_said_is_marked_as_only_that(self):
        out = self._read([(self._at(9, 10), "assistant", "Easier is better.")], since="2026-03-09")
        assert "YOU said = only what you said: not agreed, not a fact, unless a record says so." in out.splitlines()[0]

    def test_something_said_before_a_busy_stretch_is_still_found(self):
        from datetime import timedelta
        turns = [(self._at(9, 8), "user", "Can we agree on easier running?")]
        turns += [(self._at(9, 9) + timedelta(minutes=i), "user", f"chatter {i}") for i in range(300)]
        out = self._read(turns, since="2026-03-09", query="easier")
        assert self._said(out) == ["9 Mar 08:00 THEY: Can we agree on easier running?"]

    def test_more_than_is_shown_is_said_with_how_to_read_the_rest(self):
        from datetime import timedelta
        turns = [(self._at(9, 8) + timedelta(minutes=i), "user", f"message {i}") for i in range(55)]
        out = self._read(turns, since="2026-03-09")
        oldest = str(self.history.turns[15].id)[:8]
        assert out.splitlines()[-1] == (f"The latest 40 of 55 are shown. NOT the whole stretch. "
                                        f"Earlier ones: the same read with before={oldest}.")
        earlier = self._read(turns, since="2026-03-09", before=oldest)
        assert self._said(earlier)[0].endswith("message 0") and self._said(earlier)[-1].endswith("message 14")
        assert "NOT the whole stretch" not in earlier

    def test_a_long_turn_is_cut_and_can_be_read_whole(self):
        long = "word " * 400 + "and the agreement came at the very end"
        out = self._read([(self._at(9, 10), "user", long)], since="2026-03-09", query="agreement")
        ref = str(self.history.turns[0].id)[:8]
        assert out.rstrip().endswith(f"… [cut — whole: recall turn={ref}]")
        assert "at the very end" not in out
        whole = self._read([(self._at(9, 10), "user", long)], turn=ref)
        assert whole.startswith("9 Mar 2026 10:00 THEY, whole:") and whole.endswith("and the agreement came at the very end")

    def test_an_empty_day_a_bad_date_and_an_unknown_turn_are_said(self):
        assert self._read([], since="2026-03-09") == "Nothing on record for 2026-03-09."
        assert self._read([], since="yesterday") == "since and until are days: YYYY-MM-DD."
        assert self._read([], until="2026-03-09") == "until and before need since — the first day."
        assert self._read([], turn="deadbeef").startswith("No single turn begins 'deadbeef'.")
