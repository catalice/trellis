"""A standing rule shapes every conversation after it. It is shown to them —
the exact wording, where it applies, what it replaces — and becomes a rule only
on their press. Real database; no model is involved in any of it.

Until September 2026 a rule was written the moment the model sent it. One was
filed where it applied only some of the time, and nothing showed them that.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from trellis.core_actions import Decisions, PostgresActionLog, Status
from trellis.core_history import PostgresConversationHistory
from trellis.core_meta_tool import RuleDecisions, handle_save_preferences, rules_waiting
from trellis.core_profile import LineGuard, PostgresPreferencesRepository

T1 = datetime(2026, 3, 8, 21, 0, tzinfo=timezone.utc)
T2 = T1 + timedelta(minutes=3)
RULE = "Short by default, never at the cost of warmth."


@pytest.fixture
def app(pg_database, pg_user):
    rules = PostgresPreferencesRepository(pg_database)
    refreshed = []
    decisions = RuleDecisions(rules, action_log=lambda uid: PostgresActionLog(pg_database, uid),
                              history=PostgresConversationHistory(pg_database, timezone.utc),
                              brain_changed=refreshed.append)
    return rules, decisions, pg_user, refreshed


def _send(rules, user, **sent):
    return handle_save_preferences(user, sent, T1, preferences_repository=rules, guard=LineGuard())


def _press(decisions, user, choice, decision, at=T2):
    return decisions.decide(user, f"rule:{choice}:{decision.ref}", at).text


def _held(rules, user):
    return [(r["domain"], r["rule"]) for r in rules.list_rules(user)]


class TestTheModelCannotMakeARule:
    @pytest.mark.parametrize("sent", [
        {"action": "add", "text": RULE}, {"action": "add", "text": RULE, "domain": "move"},
    ])
    def test_a_new_rule_is_only_held(self, app, sent):
        rules, _, user, _ = app
        result = _send(rules, user, **sent)
        assert result.status is Status.SUCCEEDED and result.startswith("PROPOSED — NOT ACTIVE")
        assert result.only_version is None and result.beside is not None         # their reply is sent
        assert _held(rules, user) == []
        assert rules.get(user, sent.get("domain", "global")) is None             # nothing a conversation reads

    def test_a_change_and_a_removal_are_only_held(self, app):
        rules, _, user, _ = app
        rules.add_rule(user, "global", "Be concise.")
        (rule,) = rules.list_rules(user)
        _send(rules, user, action="update", rule_id=str(rule["id"]), text=RULE)
        _send(rules, user, action="remove", rule_id=str(rule["id"]))
        assert _held(rules, user) == [("global", "Be concise.")]
        assert [p.action for p in rules.held(user)] == ["update", "remove"]

    def test_what_cannot_be_held_is_refused(self, app):
        rules, _, user, _ = app
        rules.add_rule(user, "global", "Be concise.")
        too_long = _send(rules, user, action="add", text="one two three four five six seven eight nine ten eleven")
        same = _send(rules, user, action="add", text="be concise.")
        nothing = _send(rules, user, action="update", rule_id="7f1f3c0e-0000-4000-8000-000000000000", text=RULE)
        assert [r.status for r in (too_long, same, nothing)] == [Status.FAILED] * 3
        assert rules.held(user) == []


class TestWhatTheyAreShown:
    def test_a_new_rule_shows_its_wording_and_where_it_applies(self, app):
        rules, decisions, user, _ = app
        _send(rules, user, action="add", text=RULE, domain="move")
        (card,) = decisions.waiting(user)
        assert card.text.splitlines() == ["Proposed rule — not active yet:", f'"{RULE}"',
                                          "Applies: in training conversations only"]
        assert [label for label, _ in card.buttons] == ["Store this", "Change it"]

    def test_a_change_shows_what_it_replaces(self, app):
        rules, decisions, user, _ = app
        rules.add_rule(user, "global", "Be concise.")
        _send(rules, user, action="update", rule_id=str(rules.list_rules(user)[0]["id"]), text=RULE)
        (card,) = decisions.waiting(user)
        assert card.text.splitlines() == ["Proposed rule — not active yet:", f'"{RULE}"',
                                          "Applies: in every conversation", 'Replaces: "Be concise."']

    def test_a_removal_shows_the_rule_that_would_go(self, app):
        rules, decisions, user, _ = app
        rules.add_rule(user, "sense", "No reflex referrals.")
        _send(rules, user, action="remove", rule_id=str(rules.list_rules(user)[0]["id"]))
        (card,) = decisions.waiting(user)
        assert card.text.splitlines() == ["Proposed — not done yet:", 'Remove the rule: "No reflex referrals."',
                                          "It applied: in wellbeing conversations only"]

    def test_it_is_sent_once(self, app):
        rules, decisions, user, _ = app
        _send(rules, user, action="add", text=RULE)
        (card,) = decisions.waiting(user)
        decisions.delivered(user, card, T1)
        assert decisions.waiting(user) == [] and len(rules.held(user)) == 1


class TestOnlyTheirPressMakesItARule:
    def test_store_this_applies_exactly_what_was_shown(self, app):
        rules, decisions, user, refreshed = app
        _send(rules, user, action="add", text=RULE, domain="move")
        (card,) = decisions.waiting(user)
        said = _press(decisions, user, "store", card)
        assert said == f'Stored, exactly as shown:\n"{RULE}"\nApplies: in training conversations only'
        assert _held(rules, user) == [("move", RULE)] and rules.held(user) == []
        assert refreshed == [user]                                               # their vault page follows

    def test_change_it_stores_nothing(self, app):
        rules, decisions, user, _ = app
        _send(rules, user, action="add", text=RULE)
        (card,) = decisions.waiting(user)
        assert _press(decisions, user, "change", card).startswith("Nothing changed")
        assert _held(rules, user) == [] and rules.held(user) == []

    def test_a_second_press_changes_nothing(self, app):
        rules, decisions, user, _ = app
        _send(rules, user, action="add", text=RULE)
        (card,) = decisions.waiting(user)
        _press(decisions, user, "store", card)
        assert "already answered" in _press(decisions, user, "store", card)
        assert "already answered" in _press(decisions, user, "change", card)
        assert _held(rules, user) == [("global", RULE)]

    def test_a_change_and_a_removal_apply_on_their_press(self, app):
        rules, decisions, user, _ = app
        rules.add_rule(user, "global", "Be concise.")
        rules.add_rule(user, "global", "No streaks.")
        by_wording = {r["rule"]: r["id"] for r in rules.list_rules(user)}
        _send(rules, user, action="update", rule_id=str(by_wording["Be concise."]), text=RULE)
        _send(rules, user, action="remove", rule_id=str(by_wording["No streaks."]))
        change, removal = sorted(decisions.waiting(user), key=lambda d: d.text.startswith("Proposed — not done"))
        _press(decisions, user, "store", removal)
        assert _held(rules, user) == [("global", "Be concise.")]                 # either order
        _press(decisions, user, "store", change)
        assert _held(rules, user) == [("global", RULE)]

    def test_a_rule_that_changed_since_is_not_overwritten(self, app):
        """Two changes to one rule were proposed. They approved the second;
        the first still described the rule as it had been."""
        rules, decisions, user, _ = app
        rules.add_rule(user, "global", "Be concise.")
        (rule,) = rules.list_rules(user)
        _send(rules, user, action="update", rule_id=str(rule["id"]), text="Short, please.")
        _send(rules, user, action="update", rule_id=str(rule["id"]), text=RULE)
        first, second = decisions.waiting(user)
        _press(decisions, user, "store", second)
        said = _press(decisions, user, "store", first)
        assert "has been changed since it was proposed" in said and "Nothing was changed" in said
        assert _held(rules, user) == [("global", RULE)]
        assert rules.held(user) == []                                            # it cannot be pressed into effect later

    def test_the_press_is_on_the_action_record(self, app, pg_database):
        rules, decisions, user, _ = app
        _send(rules, user, action="add", text=RULE)
        (card,) = decisions.waiting(user)
        _press(decisions, user, "store", card)
        with pg_database.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT tool, status, input->>'choice' FROM action_log WHERE user_id = %s", (user,))
            assert cur.fetchall() == [("rule_decision", "succeeded", "store")]


class TestAWaitingRuleIsNotAPreference:
    """What is guaranteed is narrow: a pending rule is not loaded as one of
    their preferences. Its wording is still in the conversation."""

    def test_it_is_not_among_their_preferences_and_is_said_to_be_waiting(self, app):
        rules, _, user, _ = app
        _send(rules, user, action="add", text=RULE)
        assert rules.get(user, "global") is None
        told = rules_waiting(rules)(user, T1)
        assert told == "Rules: 1 change you proposed is waiting for their answer. Not active."
        assert RULE not in told

    def test_the_next_conversation_as_the_model_is_handed_it(self, pg_database, pg_user, tmp_path, monkeypatch):
        """Through the app as deployed: propose, deliver the card, press
        nothing, send an ordinary message."""
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).parent))
        from harness import ScriptedModel, Step
        from trellis.core_config import Settings
        from trellis.core_main import wire
        for key in ("TAVILY_API_KEY", "GUARDIAN_API_KEY", "GROQ_API_KEY", "HEALTH_WORKER_SECRET", "TRELLIS_SECRET_KEY"):
            monkeypatch.setenv(key, "")
        monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path / "vault"))
        from trellis.core_profile import PostgresUserProfileRepository, UserProfile
        PostgresUserProfileRepository(pg_database).upsert(UserProfile(          # past onboarding
            user_id=pg_user, name="Sam", physical_notes=None, cognitive_notes=None, updated_at=T1))
        model = ScriptedModel([
            Step(tools=(("save_preferences", {"action": "add", "text": RULE}),)),
            Step(text="I've put that to you as a rule."),
            Step(text="Morning.")])
        wiring = wire(Settings.from_env(), pg_database, model, clock=lambda: T1)
        wiring.assembler.handle_turn(pg_user, "Keep it short with me, but don't go cold.")
        for card in wiring.decisions.waiting(pg_user):
            wiring.decisions.delivered(pg_user, card, T1)
        wiring.assembler.handle_turn(pg_user, "Morning!")

        context = model.opened_with["system"].volatile
        assert "Rules: 1 change you proposed is waiting for their answer. Not active." in context
        assert RULE not in context                                   # GUARANTEED: not loaded as a preference
        history = " ".join(str(t.get("content")) for t in model.opened_with["turns"])
        assert RULE in history                                       # NOT guaranteed absent: it is in the conversation
        assert "NOT a rule unless they press" in history             # ... marked for what it is

    def test_nothing_waiting_nothing_said(self, app):
        rules, _, user, _ = app
        assert rules_waiting(rules)(user, T1) is None


class TestOneSeamForEveryKindOfApproval:
    def test_a_press_reaches_the_kind_it_belongs_to(self, app):
        rules, decisions, user, _ = app

        class Plans:
            PREFIX = "plan"
            def waiting(self, user_id): return []
            def delivered(self, user_id, decision, now): raise AssertionError("not a plan")
            def decide(self, user_id, data, now): raise AssertionError("not a plan")

        both = Decisions(Plans(), decisions)
        _send(rules, user, action="add", text=RULE)
        (card,) = both.waiting(user)
        both.delivered(user, card, T1)
        assert both.decide(user, card.buttons[0][1], T2).text.startswith("Stored, exactly as shown")
        assert both.decide(user, "other:store:123", T2).text == "That button isn't one I recognise. Nothing was changed."
