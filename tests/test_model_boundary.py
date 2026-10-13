"""The model boundary: the conversation engine and everything above it run
without any provider's client, and the Anthropic connector keeps what the inline
code did — caching breakpoints, message shapes, all text blocks."""
from __future__ import annotations

import ast
from pathlib import Path
import pytest
from types import SimpleNamespace

from trellis.core_model import SystemPrompt
from trellis.infra_anthropic import AnthropicConnector

SRC = Path(__file__).parent.parent / "src" / "trellis"
PROVIDER_FREE = ("core_model.py", "core_oracle.py", "core_assembler.py")


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_the_engine_and_assembler_import_no_provider_client():
    for name in PROVIDER_FREE:
        assert not {"anthropic", "openai", "groq", "google"} & _imports(SRC / name), name


def test_the_engine_builds_no_provider_shaped_messages():
    for name in ("core_oracle.py", "core_assembler.py"):
        source = (SRC / name).read_text()
        for marker in ("cache_control", '"tool_result"', "tool_use_id", "stop_reason"):
            assert marker not in source, (name, marker)


class _Client:
    def __init__(self, responses):
        self.seen = []
        self._responses = list(responses)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.seen.append(kwargs)
        return self._responses.pop(0)


def _resp(stop, *blocks):
    return SimpleNamespace(stop_reason=stop, content=list(blocks), usage=None)


def _text(t):
    return SimpleNamespace(type="text", text=t)


def test_stable_parts_become_cache_breakpoints():
    client = _Client([_resp("end_turn", _text("hi"))])
    session = AnthropicConnector(client, "m").open(
        SystemPrompt(stable="constitution", volatile="today's context"),
        [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "reply", "stable_prefix": True},
         {"role": "user", "content": "now"}],
        tools=[{"name": "t"}])
    session.next()
    sent = client.seen[0]
    assert sent["system"][0] == {"type": "text", "text": "constitution", "cache_control": {"type": "ephemeral"}}
    assert sent["system"][1]["text"].endswith("today's context") and "cache_control" not in sent["system"][1]
    assert sent["messages"][1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert sent["messages"][2] == {"role": "user", "content": "now"}
    assert "stable_prefix" not in str(sent["messages"])          # the neutral marker never reaches the provider


def test_tool_results_go_back_in_anthropics_shape_with_the_note_last():
    from trellis.core_model import ToolOutcome
    tool_use = SimpleNamespace(type="tool_use", id="u1", name="save", input={"x": 1})
    client = _Client([_resp("tool_use", _text("On it."), tool_use), _resp("end_turn", _text("Done."))])
    session = AnthropicConnector(client, "m").open("sys", [{"role": "user", "content": "q"}], [{"name": "save"}])
    reply = session.next()
    assert reply.text == "On it." and not reply.finished
    assert [(r.id, r.name, r.input) for r in reply.tool_requests] == [("u1", "save", {"x": 1})]
    session.give_tool_results([ToolOutcome(reply.tool_requests[0], "Saved.")], note="their message")
    assert session.next().finished
    back = client.seen[1]["messages"][-1]["content"]
    assert back[0] == {"type": "tool_result", "tool_use_id": "u1", "content": "Saved."}
    assert back[-1] == {"type": "text", "text": "their message"}


def test_complete_picks_the_small_model_for_background_work():
    client = _Client([_resp("end_turn", _text("a"), _text("b")), _resp("end_turn", _text("c"))])
    connector = AnthropicConnector(client, "big", small_model="small")
    assert connector.complete("s", "u", max_tokens=100) == "a\n\nb"
    connector.complete("s", "u", max_tokens=100, tier="small")
    assert [k["model"] for k in client.seen] == ["big", "small"]


def test_only_the_connector_and_the_factory_know_the_provider():
    """Conversation, synthesis, discovery and summaries all receive a connector;
    the provider's name appears in its own module and the one factory."""
    allowed = {"infra_anthropic.py"}
    for path in SRC.glob("*.py"):
        if path.name in allowed:
            continue
        assert "anthropic" not in _imports(path), path.name


def test_credentials_are_required_only_for_the_selected_provider(tmp_path):
    import dataclasses
    import pytest
    from trellis.core_config import Settings
    base = dataclasses.replace(
        Settings.from_env(), telegram_bot_token="t", database_url="dsn", obsidian_vault=tmp_path,
        telegram_allowed_users=frozenset({1}), anthropic_api_key="")
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        dataclasses.replace(base, model_provider="anthropic").validate()
    with pytest.raises(ValueError, match="not supported"):
        dataclasses.replace(base, model_provider="somewhere-else").validate()


def test_brain_dump_and_discovery_run_on_any_connector():
    from trellis.core_watcher import WatcherDiscovery
    from trellis.domain_focus_claude import BrainDumpClaude

    class Scripted:
        def __init__(self, reply): self.reply, self.asked = reply, []
        def complete(self, system, user, *, max_tokens, tier="main"):
            self.asked.append(user)
            return self.reply

    dump = Scripted('{"type": "idea", "cleaned_text": "plant quince", "action_items": [], "effort_hints": []}')
    result = BrainDumpClaude(dump).synthesise("plant quince maybe", "Mon 1 Jan 2026 09:00")
    assert result is not None and result.cleaned_text == "plant quince"
    assert WatcherDiscovery(Scripted('{"hypotheses": []}')).propose("garden", []) is not None


class TestTheHardCap:
    """A paid run's cap is enforced in the connector, before every billable
    attempt, against that request's worst case — not after the money is spent."""

    def _connector(self, cap, *, input_tokens=1000, create=None):
        from trellis.infra_anthropic import AnthropicConnector
        calls = {"count": 0, "create": 0}

        def count_tokens(**kwargs):
            calls["count"] += 1
            return SimpleNamespace(input_tokens=input_tokens)

        def _create(**kwargs):
            calls["create"] += 1
            if create is not None:
                return create(kwargs)
            return SimpleNamespace(stop_reason="end_turn", content=[_text("hi")],
                                   usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=500,
                                                         cache_read_input_tokens=0, cache_creation_input_tokens=0))
        client = SimpleNamespace(messages=SimpleNamespace(create=_create, count_tokens=count_tokens))
        connector = AnthropicConnector(client, "claude-sonnet-5")
        connector.cap_usd = cap
        return connector, calls

    def test_a_request_that_could_pass_the_cap_is_not_sent(self):
        from trellis.infra_anthropic import OverBudget
        # worst case: 1000 input tokens as cache writes ($0.0025) + 16000 output ($0.16) = $0.1625
        connector, calls = self._connector(0.10)
        with pytest.raises(OverBudget):
            connector.open("sys", [{"role": "user", "content": "hi"}], []).next()
        assert calls["create"] == 0 and calls["count"] == 1

    def test_within_the_cap_it_is_sent_and_the_spend_counts(self):
        connector, calls = self._connector(0.50)
        connector.open("sys", [{"role": "user", "content": "hi"}], []).next()
        assert calls["create"] == 1
        assert abs(connector.spent_usd() - (1000 * 2e-6 + 500 * 10e-6)) < 1e-9
        # a second request would take the worst case over the cap: 0.007 + 0.1625 < 0.5 — fine; a tight cap is not
        connector.cap_usd = 0.16
        from trellis.infra_anthropic import OverBudget
        with pytest.raises(OverBudget):
            connector.open("sys", [{"role": "user", "content": "hi"}], []).next()
        assert calls["create"] == 1

    def test_a_retry_is_checked_again(self):
        import anthropic
        from trellis.infra_anthropic import OverBudget
        state = {"n": 0}

        def flaky(kwargs):
            state["n"] += 1
            raise anthropic.APIConnectionError(request=None)
        connector, calls = self._connector(0.20, create=flaky)
        connector.cap_usd = 0.20
        # First attempt is within the cap and fails; before the retry the cap is checked again — still within,
        # so retries run; then a cap below the worst case stops the next attempt before it is sent.
        import trellis.infra_anthropic as module
        original = module._RETRY_DELAYS
        module._RETRY_DELAYS = (0,)
        try:
            with pytest.raises(anthropic.APIConnectionError):
                connector.open("sys", [{"role": "user", "content": "hi"}], []).next()
            assert state["n"] == 2 and calls["count"] == 2            # checked before each attempt
            connector.cap_usd = 0.01
            with pytest.raises(OverBudget):
                connector.open("sys", [{"role": "user", "content": "hi"}], []).next()
            assert state["n"] == 2                                      # nothing more was sent
        finally:
            module._RETRY_DELAYS = original

    def test_no_cap_means_no_counting_call(self):
        connector, calls = self._connector(None)
        connector.open("sys", [{"role": "user", "content": "hi"}], []).next()
        assert calls == {"count": 0, "create": 1}
