"""The tool loop's budget: 8 rounds for a message, more for a scheduled turn
that asks for it — and the cap is a stop, never a driver. A model that finishes
early is not made to continue."""
from __future__ import annotations

from trellis.core_oracle import _MAX_TOOL_ITERATIONS, Oracle
from harness import ScriptedModel, Step


def _keeps_calling(n: int) -> list[Step]:
    """A script that would call a tool n times before it ever speaks."""
    return [Step(tools=(("look", {}),)) for _ in range(n)] + [Step(text="done")]


def _run(steps, **kw):
    model = ScriptedModel(steps)
    result = Oracle(model).run("system", [{"role": "user", "content": "go"}],
                               [{"name": "look", "description": "", "input_schema": {"type": "object"}}],
                               {"look": lambda inp: "seen"}, read_only=frozenset({"look"}), **kw)
    return result, model


def test_a_message_stops_at_the_ordinary_cap():
    result, model = _run(_keeps_calling(20))
    assert len(result.tool_calls) == _MAX_TOOL_ITERATIONS == 8
    assert model.steps_left > 0                    # the loop stopped; the script was not played out


def test_a_scheduled_turn_may_take_its_own_budget():
    result, model = _run(_keeps_calling(12), rounds=16)
    assert len(result.tool_calls) == 12
    assert result.text == "done"                    # it reached the end and spoke


def test_a_scheduled_turn_says_how_much_it_used(caplog):
    """The number the budget is set from: logged when the turn ends normally,
    counting the tool rounds, not the round that spoke."""
    import logging
    with caplog.at_level(logging.INFO, logger="trellis.core_oracle"):
        _run(_keeps_calling(3), rounds=16)
    assert "scheduled turn used 3 of 16 tool rounds" in caplog.text


def test_the_budget_is_a_stop_not_a_driver():
    result, _ = _run([Step(tools=(("look", {}),)), Step(text="that was enough")], rounds=16)
    assert len(result.tool_calls) == 1 and result.text == "that was enough"
