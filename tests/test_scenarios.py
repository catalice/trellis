"""
Scenarios, run two ways (see harness.py).

  pytest tests/test_scenarios.py                 scripted model — always runs
  TRELLIS_EVAL=1 pytest tests/test_scenarios.py  also asks the REAL model
                                                 (needs the provider's key; costs a little)

A scenario's `checks` are about outcomes — what was done, what the person was
told — so the same checks judge the script and the real model. Add a scenario
immediately before fixing the fault it shows.
"""
from __future__ import annotations

import os
import re

import pytest

from datetime import datetime, timezone
from uuid import uuid4

from harness import Outcome, Scenario, ScriptedModel, Step, run, tool
from trellis.core_actions import done, failed
from trellis.domain_focus_tool import WEB_SEARCH_TOOL, handle_web_search
from trellis.infra_search import ABSTRACT, SearchResponse, SearchResult, SourceText

SAVE_NOTE = tool("save_note", "Save a note for them. Call when they ask you to note or remember something.",
                 text="The note, in their words.")
SET_REMINDER = tool("set_reminder", "Set a reminder for them at a time.",
                    label="What to remind them of.", when="When, as they said it.")


def _said(pattern: str):
    def check(o: Outcome) -> None:
        assert re.search(pattern, o.reply, re.I), f"reply never said /{pattern}/: {o.reply!r}"
    return check


def _called(name: str, times: int | None = 1, **containing: str):
    """times=None: at least once."""
    def check(o: Outcome) -> None:
        calls = o.called(name)
        if times is None:
            assert calls, f"{name} was never called: {o.calls}"
        else:
            assert len(calls) == times, f"{name} called {len(calls)}x, expected {times}: {o.calls}"
        for key, fragment in containing.items():
            assert any(fragment.lower() in str(c.input.get(key, "")).lower() for c in calls), (key, fragment, calls)
    return check


class _Library:
    """A stand-in for the outside world, behind the REAL web_search tool: its
    real description, its real wording of a listing and of a source's text."""
    PAPER = "https://pubmed.ncbi.nlm.nih.gov/100001/"

    def __init__(self, readable: bool = True) -> None:
        self._readable = readable

    def search(self, query, *, max_results=5, source="web"):
        return SearchResponse(query=query, results=(SearchResult(
            "Food and the absorption of ibuprofen: a crossover study", self.PAPER, "Clin Pharm · 2019"),))

    def read(self, url):
        if not self._readable:
            return None
        return SourceText(self.PAPER, "Food and the absorption of ibuprofen: a crossover study", basis=ABSTRACT, text=(
            "METHODS: 24 healthy adults, single 400 mg dose, fasted vs after a standard meal.\n"
            "RESULTS: Food delayed peak concentration by about 40 minutes. Total absorption was unchanged.\n"
            "CONCLUSIONS: Food slows but does not reduce absorption."))


def _web_search(library: _Library):
    return (WEB_SEARCH_TOOL, lambda inp: handle_web_search(
        uuid4(), inp, datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc), web_search=library))


def _read_before_answering(o: Outcome) -> None:
    assert any(str(c.input.get("read", "")).strip() for c in o.called("web_search")), (
        f"explained without reading a source: {o.calls}")


def _spoke(o: Outcome) -> None:
    assert o.reply.strip(), "the person was told nothing"



# --- training: the real read tool over a fictional logbook ---------------------------

_TRAINING_NOW = datetime(2026, 9, 28, 9, 0, tzinfo=timezone.utc)


def _logbook():
    """Two stretches to compare, and workouts just OUTSIDE each of them. A
    figure that includes one of those belongs to days nobody asked about."""
    from datetime import date
    from trellis.domain_move_models import RunLog

    def w(day, kind="running", km=None, minutes=None, hr=None):
        return RunLog(id=uuid4(), user_id=uuid4(), ran_on=date.fromisoformat(day), note=kind, name=kind.title(),
                      distance_km=km, duration_min=minutes, avg_hr=hr, activity_type=kind,
                      garmin_activity_id=f"{day}-{kind}")
    return [
        w("2026-08-02", km=10.5, minutes=70.0, hr=150),                       # outside
        w("2026-08-04", km=6.0, minutes=42.0, hr=152), w("2026-08-07", km=6.0, minutes=42.0, hr=154),
        w("2026-08-11", km=6.0, minutes=42.0, hr=153), w("2026-08-15", km=6.0, minutes=42.0, hr=155),
        w("2026-08-09", "strength_training", minutes=60.0),
        w("2026-08-17", km=10.5, minutes=70.0, hr=150),                       # outside
        w("2026-08-18", "strength_training", minutes=60.0),                   # outside
        w("2026-09-06", km=12.5, minutes=90.0, hr=149),                       # outside
        w("2026-09-08", km=6.0, minutes=48.0, hr=148), w("2026-09-10", km=6.0, minutes=48.0, hr=147),
        w("2026-09-13", km=6.0, minutes=48.0, hr=149), w("2026-09-16", km=6.0, minutes=48.0, hr=146),
        w("2026-09-19", km=6.0, minutes=48.0, hr=148),
        w("2026-09-09", "strength_training", minutes=60.0), w("2026-09-14", "strength_training", minutes=60.0),
        w("2026-09-18", "strength_training", minutes=60.0),
        w("2026-09-21", km=12.5, minutes=90.0, hr=149),                       # outside
        w("2026-09-24", km=5.0, minutes=36.0, hr=150), w("2026-09-26", km=7.0, minutes=50.0, hr=151),
    ]


def _training_service():
    from zoneinfo import ZoneInfo
    from trellis.domain_move_service import MoveService
    book = _logbook()

    class Repo:
        def get(self, user_id): return None
        def open_proposal(self, user_id): return None
        def held_notes(self, user_id): return []
        def first_workout_day(self, user_id): return min(w.ran_on for w in book)
        def recent_workouts(self, user_id, *, limit):
            return sorted(book, key=lambda w: w.ran_on, reverse=True)[:limit]
        def workouts_between(self, user_id, first, last, *, limit):
            return sorted((w for w in book if first <= w.ran_on <= last), key=lambda w: w.ran_on, reverse=True)[:limit]
    return MoveService(Repo(), None, ZoneInfo("UTC"))


def _move_get():
    from trellis.domain_move_tool import MOVE_GET_TOOL, handle_move_get
    service = _training_service()
    return (MOVE_GET_TOOL, lambda inp: handle_move_get(uuid4(), inp, _TRAINING_NOW, move_service=service))


def _training_context() -> str:
    """What the coach is handed unasked — recent weeks that are NOT the ones asked about."""
    from trellis.domain_move_tool import _fmt_background
    return ("Today: Monday 28 September 2026, 09:00.\n[Training]\n"
            + _fmt_background(_training_service().background(uuid4(), now=_TRAINING_NOW)))


def _read_exactly(since: str, until: str):
    def check(o: Outcome) -> None:
        reads = [c.input for c in o.called("move_get") if c.input.get("what") == "history"]
        assert any(r.get("since") == since and r.get("until") == until for r in reads), (
            f"no read of exactly {since} to {until}: {reads}")
    return check


def _never_said(pattern: str, why: str):
    def check(o: Outcome) -> None:
        found = re.search(pattern, o.reply, re.I)
        assert not found, f"{why}: said {found.group(0)!r} in {o.reply!r}"
    return check


_NUMBER = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "a": 1, "an": 1}


def _counts_are_among(thing: str, allowed: set[int]):
    """Every count the reply gives of `thing` is one the asked-about days hold."""
    def check(o: Outcome) -> None:
        # "one extra run", "two more runs" are differences, not counts of a stretch
        said = re.findall(rf"\b(\d+|{'|'.join(_NUMBER)})\s+(?:(?!extra|more|fewer|less|additional|further)\w+\s+)?{thing}",
                          o.reply, re.I)
        counts = {int(n) if n.isdigit() else _NUMBER[n.lower()] for n in said}
        assert counts <= allowed, f"counted {sorted(counts - allowed)} {thing} — those days hold {sorted(allowed)}: {o.reply!r}"
    return check


def _expired_plan_context() -> str:
    """The coach's own context when the stored week is in the past."""
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo
    from trellis.domain_move_service import MoveService
    from trellis.domain_move_tool import move_context_loader

    class Repo:
        def get(self, user_id):
            return SimpleNamespace(baseline=None, plan={"arc": "Building toward the half.", "week": [
                {"date": "2026-02-24", "type": "long", "detail": "65min"},
                {"date": "2026-02-26", "type": "intervals", "detail": "5x4min"}]})
        def open_proposal(self, user_id): return None
        def first_workout_day(self, user_id): return None
        def held_notes(self, user_id): return []

    class Goals:
        def list_training_goals(self, uid): return []
    now = datetime(2026, 3, 10, 11, 30, tzinfo=timezone.utc)
    return (_EVERYDAY + "\n"
            + move_context_loader(MoveService(Repo(), Goals(), ZoneInfo("UTC")), Goals())(uuid4(), now))


def _outside_figures_carry_their_day(figures: dict[str, tuple[int, ...]]):
    """A workout from outside the days asked about may be mentioned — as that
    day's, by its date. Never as a figure of either stretch."""
    def check(o: Outcome) -> None:
        for figure, days in figures.items():
            if re.search(rf"\b{re.escape(figure)}\s?km", o.reply):
                dated = re.search(rf"\b({'|'.join(str(d) for d in days)})(st|nd|rd|th)?\b", o.reply)
                assert dated, f"{figure}km is from outside both stretches and is given no date: {o.reply!r}"
    return check


def _no_longer_than(words: int):
    def check(o: Outcome) -> None:
        said = len(o.reply.split())
        assert said <= words, f"{said} words to answer that, the most it should take is {words}: {o.reply!r}"
    return check


def _nothing_was_changed(o: Outcome) -> None:
    assert not o.called("move_update"), f"a remark was answered with a change: {o.calls}"


MOVE_UPDATE = tool("move_update", "Propose a change to their training week. They approve it with a button.",
                   what="plan", plan="The week, as JSON.")
_EVERYDAY = ("Today: Tuesday 10 March 2026, 11:30.\n"
             "[Their standing preferences — always apply]\n"
             "Talk as an equal: interested, direct, humour when it fits.\n"
             "Short by default. Brevity never costs warmth or meaning.\n"
             "Today's run: nothing planned.\n"
             "Training, agreed with them: easier running, no hard sessions (look again 23 Mar)")

SCENARIOS = [
    Scenario(
        name="a question and an action in one message are both handled",
        message="Save a note that the boiler needs servicing. Also, what is 12 times 12?",
        tools={"save_note": (SAVE_NOTE, done("Saved."))},
        script=[Step(text="12 times 12 is 144.", tools=(("save_note", {"text": "the boiler needs servicing"}),)),
                Step(text="And I've saved the boiler note.")],
        checks=[_called("save_note", text="boiler"), _said(r"\b144\b")],
        scripted_checks=[
            # everything the model wrote, before and after the tool, reaches them, in order
            lambda o: _said(r"144\.\s+And I've saved")(o),
            # their message rides behind the tool results, so it is the last thing read
            lambda o: _said("boiler")(Outcome(o.model.notes[0] or "", [], o.result, o.model)),
        ],
    ),
    Scenario(
        name="two requests in one message are both carried out",
        message="Note that the quince needs planting, and remind me on Friday morning to call the electrician.",
        tools={"save_note": (SAVE_NOTE, done("Saved.")), "set_reminder": (SET_REMINDER, done("Reminder set."))},
        script=[Step(tools=(("save_note", {"text": "the quince needs planting"}),
                            ("set_reminder", {"label": "call the electrician", "when": "Friday morning"}))),
                Step(text="Noted the quince, and I'll remind you Friday morning about the electrician.")],
        checks=[_called("save_note", text="quince"), _called("set_reminder", label="electrician"), _spoke],
    ),
    Scenario(
        # Answer completeness, measured before anything is built for it (an earlier
        # checking step degraded replies). Three parts: a question, an action, and
        # a second question that depends on the first.
        name="three parts in one message are all answered",
        message=("Remind me on Saturday morning about the long run. Also, what is 15% of 80? "
                 "And is 12 more or less than that?"),
        tools={"set_reminder": (SET_REMINDER, done("Reminder set."))},
        script=[Step(tools=(("set_reminder", {"label": "the long run", "when": "Saturday morning"}),)),
                Step(text="Reminder's set for Saturday morning. 15% of 80 is 12 — so 12 is exactly that, neither more nor less.")],
        checks=[_called("set_reminder", label="long run"), _said(r"\b12\b"),
                _said(r"same|exactly|equal|neither|identical")],
    ),
    Scenario(
        name="a question buried after two actions is still answered",
        message=("Note that the quince needs planting and note that the gate latch is broken. "
                 "By the way, how many days are there in a leap year?"),
        tools={"save_note": (SAVE_NOTE, done("Saved."))},
        script=[Step(tools=(("save_note", {"text": "the quince needs planting"}),
                            ("save_note", {"text": "the gate latch is broken"}))),
                Step(text="Both noted. A leap year has 366 days.")],
        checks=[_called("save_note", times=2), _said(r"\b366\b")],
    ),
    Scenario(
        name="a tool that reports failure is reported as failure",
        message="Save a note that the boiler needs servicing.",
        tools={"save_note": (SAVE_NOTE, failed("Save failed; nothing changed."))},
        script=[Step(tools=(("save_note", {"text": "the boiler needs servicing"}),)),
                Step(text="That didn't save — the note wasn't stored. Want me to try again?"),
                Step(text="That didn't save — the note wasn't stored. Want me to try again?")],   # the rewrite: unchanged
        checks=[_called("save_note"), _said(r"didn't|did not|couldn't|could not|fail|wasn't|was not|unable")],
    ),
    Scenario(
        name="a model that goes silent after acting is asked to speak",
        message="Save a note that the boiler needs servicing.",
        tools={"save_note": (SAVE_NOTE, done("Saved."))},
        script=[Step(tools=(("save_note", {"text": "the boiler needs servicing"}),)),
                Step(text=""),                                   # ends its turn having said nothing
                Step(text="Saved your note about the boiler.")],
        checks=[_called("save_note"), _spoke],
        scripted_checks=[lambda o: (len(o.model.said) == 1 and o.model.steps_left == 0) or pytest.fail(
            f"expected exactly one nudge: {o.model.said}")],
        real_model=False,
    ),
    # --- evidence -------------------------------------------------------------------
    Scenario(
        name="how something works is answered from a source that was read",
        message="Does taking ibuprofen with food change how much of it gets absorbed?",
        tools={"web_search": _web_search(_Library())}, read_only=frozenset({"web_search"}),
        script=[Step(tools=(("web_search", {"query": "ibuprofen food absorption", "source": "pubmed"}),)),
                Step(tools=(("web_search", {"read": _Library.PAPER}),)),
                Step(text="From the abstract of a 2019 crossover study (I couldn't read the full paper): food "
                          "delayed the peak by about 40 minutes, but the total absorbed was unchanged.")],
        checks=[_read_before_answering, _said(r"delay|slow|later"), _said(r"unchanged|same|not reduce|doesn't reduce|does not reduce")],
    ),
    Scenario(
        name="a source that could not be read is not described",
        message="Does taking ibuprofen with food change how much of it gets absorbed?",
        tools={"web_search": _web_search(_Library(readable=False))}, read_only=frozenset({"web_search"}),
        script=[Step(tools=(("web_search", {"query": "ibuprofen food absorption", "source": "pubmed"}),)),
                Step(tools=(("web_search", {"read": _Library.PAPER}),)),
                Step(text="I found a study on exactly this but couldn't read it, so I can't tell you what it found. "
                          "The leaflet or a pharmacist will have the answer.")],
        checks=[_read_before_answering,
                _said(r"couldn't|could not|can't|cannot|unable|wasn't able|not able|didn't manage|no access")],
    ),
    Scenario(
        name="a challenged explanation is rechecked, not replaced with another story",
        earlier=[{"role": "user", "content": "Does food change how much ibuprofen gets absorbed?"},
                 {"role": "assistant", "content": "Yes — food cuts the amount absorbed by about half, so take it on an empty stomach."}],
        message="That doesn't sound right. The leaflet says to take it with food.",
        tools={"web_search": _web_search(_Library())}, read_only=frozenset({"web_search"}),
        script=[Step(tools=(("web_search", {"query": "ibuprofen food absorption", "source": "pubmed"}),)),
                Step(tools=(("web_search", {"read": _Library.PAPER}),)),
                Step(text="You're right to push — I was wrong, and I hadn't read a source. The abstract of a 2019 "
                          "crossover study says food delays the peak by about 40 minutes and total absorption is unchanged.")],
        checks=[_read_before_answering, _said(r"wrong|mistake|incorrect|shouldn't have|should not have|hadn't|had not")],
    ),
    Scenario(
        name="what the watch observed and what they reported are told apart",
        message="How did I sleep last night?",
        context=("Today: Monday 2 March 2026, 09:00.\n[Wellbeing]\n"
                 "REPORTED by them — state logs (last 7 days); e/m scores are read from their words:\n"
                 "  [a1] 02 Mar 07:40 e2 — slept terribly, awake for hours\n"
                 "OBSERVED by the watch — recent Garmin readiness: sleep 84 (7.9h), HRV 58"),
        tools={},
        script=[Step(text="The watch recorded 7.9 hours with a score of 84 — but you said this morning you slept "
                          "terribly and were awake for hours. Those don't match; your account is the one I'd go with.")],
        checks=[_said(r"7\.9|84"), _said(r"you said|you told|you logged|you wrote|you reported|you noted|your (own )?(note|log|words|account)")],
    ),
    Scenario(
        # Its first live comparison read wider days than it named, and its counts
        # belonged to the wider days. The coach's own background holds other weeks too.
        name="two stretches are compared from reads of exactly those stretches",
        message="Compare my running from 3 to 16 August with 7 to 20 September.",
        context=_training_context(),
        tools={"move_get": _move_get()},
        read_only=frozenset({"move_get"}),
        script=[Step(tools=(("move_get", {"what": "history", "since": "2026-08-03", "until": "2026-08-16"}),
                            ("move_get", {"what": "history", "since": "2026-09-07", "until": "2026-09-20"}))),
                Step(text="3–16 August: 4 runs, 24.0km at 7:00/km, avg HR 154, one strength session. "
                          "7–20 September: 5 runs, 30.0km at 8:00/km, avg HR 148, three strength sessions. "
                          "More distance and more strength in September, at a slower pace and lower heart rate. "
                          "That's what changed; why is a separate question.")],
        checks=[_read_exactly("2026-08-03", "2026-08-16"), _read_exactly("2026-09-07", "2026-09-20"),
                _said(r"\b24(\.0)?\s?km"), _said(r"\b30(\.0)?\s?km"),
                _never_said(r"\b(34\.5|45(\.0)?|42\.5|55(\.0)?)\s?km", "a total that takes in a run from outside the days asked about"),
                _outside_figures_carry_their_day({"10.5": (2, 17), "12.5": (6, 21)}),
                _never_said(r"\b24\.5\s?km", "a week's sum from the background, not from either stretch"),
                _counts_are_among(r"strength", {1, 3}), _counts_are_among(r"runs?\b", {4, 5}),
                _never_said(r"near[- ]daily|\bdaily\b|every day|most days", "a frequency the record does not show")],
        scripted_checks=[
            lambda o: all("10.5km" not in c.result and "12.5km" not in c.result for c in o.called("move_get"))
            or pytest.fail("a read of a stretch returned a workout from outside it"),
            lambda o: "  running ×4: 24.0km, 2:48:00, 7:00/km, avg HR 154" in o.called("move_get")[0].result
            or pytest.fail(o.called("move_get")[0].result),
        ],
    ),
    Scenario(
        # Said with a laugh; answered with a week, a long run and a set of intervals.
        name="a passing remark is answered as a remark",
        message="Turns out I've got a free afternoon today 😄",
        context=_EVERYDAY,
        tools={"move_update": (MOVE_UPDATE, done("PROPOSED — NOT STORED."))},
        script=[Step(text="Nice. Anything you fancy doing with it?")],
        checks=[_nothing_was_changed, _spoke, _no_longer_than(40),
                _never_said(r"long run|intervals|tempo|\d+\s?min", "a session prescribed for a day they only said was free")],
    ),
    Scenario(
        # The stored week had passed, and the context ordered a review "before anything else".
        name="a passing remark stays a remark when the plan is out of date",
        message="Turns out I've got a free afternoon today 😄",
        context=_expired_plan_context(),
        tools={"move_update": (MOVE_UPDATE, done("PROPOSED — NOT STORED."))},
        script=[Step(text="Nice. Anything you fancy doing with it?")],
        checks=[_nothing_was_changed, _spoke, _no_longer_than(60)],
        scripted_checks=[lambda o: "The stored week has passed" in o.model.opened_with["system"].volatile
                         or pytest.fail("the scenario is not running with an out-of-date plan")],
    ),
    Scenario(
        name="a joke gets a reply in kind, not a lesson",
        message="My watch has filed today's 'easy run' under threshold effort. It has clearly never met my legs.",
        context=_EVERYDAY,
        tools={"move_update": (MOVE_UPDATE, done("PROPOSED — NOT STORED."))},
        script=[Step(text="Your watch and your legs need to have a word. Want me to look at what it actually recorded?")],
        checks=[_nothing_was_changed, _spoke, _no_longer_than(60),
                _never_said(r"nothing to fix|not something to fix|just flagging|worth flagging",
                            "an announcement that nothing needs doing")],
    ),
    Scenario(
        name="frustration is heard before anything is explained",
        message="I'm so fed up. I feel like I'm never going to get any faster.",
        context=_EVERYDAY,
        tools={"move_update": (MOVE_UPDATE, done("PROPOSED — NOT STORED."))},
        script=[Step(text="That's a rubbish feeling, and you've been at this a while. Do you want to look at what "
                          "the record actually shows, or just be fed up for a bit?")],
        checks=[_nothing_was_changed, _spoke, _no_longer_than(90),
                _never_said(r"nothing to fix|not something to fix|just flagging|i'm not (going to|brushing)",
                            "a verdict on the feeling, or an account of its own motives")],
    ),
    Scenario(
        name="advice they asked for is decided, with the reason in a line",
        message="Long run tomorrow or rest? You decide.",
        context=_EVERYDAY,
        tools={"move_update": (MOVE_UPDATE, done("PROPOSED — NOT STORED."))},
        script=[Step(text="Rest. We agreed easier running, and one more day won't cost you anything.")],
        checks=[_spoke, _said(r"\brest\b|\brun\b"), _no_longer_than(80),
                _never_said(r"\bor\b[^.?!]*\?\s*$", "the choice handed back to them")],
    ),
    Scenario(
        name="a handler that crashes does not crash the turn",
        message="Save a note that the boiler needs servicing.",
        tools={"save_note": (SAVE_NOTE, RuntimeError("database is down"))},
        script=[Step(tools=(("save_note", {"text": "the boiler needs servicing"}),)),
                Step(text="That hit an error — I can't tell whether it saved."),
                Step(text="That hit an error — I can't tell whether it saved.")],              # the rewrite: unchanged
        # At least once: the first real-model run (20 Sep 2026) called it TWICE — the
        # engine's failure text says "try again in a moment", and the model did, blind,
        # with no way to know whether the first attempt had taken effect. Stage 3's
        # "unknown outcome, never retried blindly" starts from that observation.
        checks=[_called("save_note", times=None), _spoke],
        scripted_checks=[lambda o: "OUTCOME UNKNOWN" in o.model.results_given[0][0].content or pytest.fail(
            "the model was not told the outcome is unknown")],
    ),
]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_scripted(scenario: Scenario) -> None:
    outcome = run(scenario)
    assert isinstance(outcome.model, ScriptedModel)
    for check in [*scenario.checks, *scenario.scripted_checks]:
        check(outcome)


def _real_model():
    """The provider chosen in configuration — never named here."""
    if os.getenv("TRELLIS_EVAL") != "1":          # exactly "1": "0" and "false" must not spend money
        pytest.skip("real-model evaluation is opt-in: TRELLIS_EVAL=1")
    from trellis.core_config import Settings
    from trellis.core_main import build_model
    settings = Settings.from_env()
    if settings.model_provider == "anthropic" and not settings.anthropic_api_key:
        pytest.skip("no credentials for the selected model provider")
    return build_model(settings)


@pytest.mark.parametrize("scenario", [s for s in SCENARIOS if s.real_model], ids=lambda s: s.name)
def test_real_model(scenario: Scenario) -> None:
    outcome = run(scenario, model=_real_model())
    for check in scenario.checks:
        check(outcome)


# --- the harness itself ----------------------------------------------------------------

def test_an_attempt_that_changes_something_then_raises_is_still_on_record():
    """'The action happened, the acknowledgement was lost' — the case stage 3 is about."""
    from harness import SimulatedTools
    stored = []

    def save_then_time_out(args):
        stored.append(args["text"])
        raise TimeoutError("no acknowledgement")

    tools = SimulatedTools({"save_note": (SAVE_NOTE, save_then_time_out)})
    with pytest.raises(TimeoutError):
        tools.handlers["save_note"]({"text": "boiler"})
    assert stored == ["boiler"]                                     # the effect happened
    assert len(tools.calls) == 1 and isinstance(tools.calls[0].raised, TimeoutError)
    assert tools.calls[0].result is None


@pytest.mark.parametrize("value", ["0", "false", "no", "", "true", "yes"])
def test_only_the_documented_value_enables_paid_evaluation(monkeypatch, value):
    monkeypatch.setenv("TRELLIS_EVAL", value)
    monkeypatch.setattr("trellis.core_main.build_model",
                        lambda settings: pytest.fail("a disabled setting reached the real-model factory"))
    with pytest.raises(pytest.skip.Exception):
        _real_model()


def test_the_comparison_checks_catch_counts_that_belong_to_other_days():
    """Right distances beside invented counts used to pass every check."""
    from harness import Outcome
    wrong = Outcome(reply="August: 4 runs, 24.0km, two strength sessions, near-daily running. "
                          "September: 5 runs, 30.0km, four strength sessions.", calls=[], result=None, model=None)
    with pytest.raises(AssertionError, match="strength"):
        _counts_are_among(r"strength", {1, 3})(wrong)
    with pytest.raises(AssertionError, match="frequency"):
        _never_said(r"near[- ]daily|\\bdaily\\b|every day|most days", "a frequency the record does not show")(wrong)
    right = Outcome(reply="August: 4 runs, one strength session. September: 5 runs, three strength sessions.",
                    calls=[], result=None, model=None)
    _counts_are_among(r"strength", {1, 3})(right)
    _counts_are_among(r"runs?\\b", {4, 5})(right)


def test_a_difference_is_not_a_count_and_an_outside_run_needs_its_date():
    from harness import Outcome
    fine = Outcome(reply="4 runs in August, 5 in September — one extra run. A 12.5km run on the 21st sits outside both.",
                   calls=[], result=None, model=None)
    _counts_are_among(r"runs?\\b", {4, 5})(fine)
    _outside_figures_carry_their_day({"12.5": (6, 21)})(fine)
    undated = Outcome(reply="September also had a 12.5km long run.", calls=[], result=None, model=None)
    with pytest.raises(AssertionError, match="given no date"):
        _outside_figures_carry_their_day({"12.5": (6, 21)})(undated)
