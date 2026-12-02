"""
Always-available tools — passed to the assembler regardless of domain routing.

Tools Claude always has access to:
  - update_current_context: record what's going on right now
  - save_preferences: save standing preferences — global (every turn) or per-domain
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from uuid import UUID

from uuid import uuid4

from trellis.core_actions import (
    NOT_ON_RECORD, Beside, Decision, Pressed, done, failed, press_on_record, refused, unknown,
)
from trellis.core_profile import AtCap, CurrentContextService, LineGuard, RuleProposal, TooLong

_log = logging.getLogger(__name__)


# --- update_current_context -------------------------------------------------

UPDATE_CONTEXT_TOOL = {
    "name": "update_current_context",
    "description": (
        "Their life right now, as dated one-liners: decisions and facts no store "
        "holds. add when they decide or tell you something that changes the "
        "picture. Their words, no interpretation. Over 10 words is refused. "
        "Lines lapse after 14 days unless until is set."
    ),
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["add", "remove"], "default": "add"},
            "text": {"type": "string", "description": "add: the line, 10 words max. remove: words from the line to drop."},
            "until": {"type": "string", "description": "add: YYYY-MM-DD it stays true until. Optional."},
        },
        "required": ["text"],
    },
}


def _too_long(exc: TooLong) -> str:
    return refused(f"Not saved — {exc.words} words, the limit is {exc.limit}. "
                   "One line; split it if it's two things.")


def handle_update_current_context(
    user_id: UUID,
    input_dict: dict,
    now: datetime,
    *,
    context_service: CurrentContextService,
) -> str:
    action = str(input_dict.get("action") or "add").strip()
    text = str(input_dict.get("text") or "").strip()
    if not text:
        return refused("text is required.")
    today = now.date()
    try:
        if action == "remove":
            gone = context_service.remove(user_id, text, today=today)
            if gone is None:
                live = context_service.live(user_id, today)
                return refused("No single line matches that. Live lines:\n" + "\n".join(
                    f"  {e.text}" for e in live)) if live else failed("Nothing live to remove.")
            return done(f"Removed: {gone.text}", confirm=f"Out of your context: {gone.text}")
        until = None
        raw_until = str(input_dict.get("until") or "").strip()
        if raw_until:
            try:
                until = date.fromisoformat(raw_until)
            except ValueError:
                return refused("until must be YYYY-MM-DD.")
        entry, similar = context_service.add(user_id, text, today=today, until=until)
        out = f"Saved: {entry.text}"
        if similar:
            out += f"\nClose to a line already there: \"{similar}\" — remove that one if this replaces it."
        return done(out, confirm=f"In your context: {entry.text}")
    except TooLong as exc:
        return _too_long(exc)
    except AtCap as exc:
        return failed("Not saved — the context is full. Remove one first:\n"
                      + "\n".join(f"  {e.text}" for e in exc.entries))
    except Exception:
        _log.exception("update_current_context failed for user %s", user_id)
        return unknown("That hit an error part-way — it may or may not have saved. Read what is stored before saying which.")


# --- save_preferences -------------------------------------------------------

SAVE_PREFERENCES_TOOL = {
    "name": "save_preferences",
    "description": (
        "Their standing rules for you, one per row with an id. add: a new rule "
        "(global = every turn; a house domain = with that house). list: every "
        "rule with its id — read before update or remove. update/remove: one "
        "rule by rule_id. Over 10 words is refused. add, update and remove are "
        "HELD: the rule goes to them as its own message with Store this / Change it "
        "buttons, and only their press makes it a rule. Your reply is sent; never call it saved."
    ),
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "list", "update", "remove"],
                "default": "add",
            },
            "domain": {
                "type": "string",
                "enum": ["global", "focus", "sense", "move", "learn"],
                "description": "add: where it applies. global when in doubt.",
            },
            "text": {"type": "string", "description": "add/update: the rule, second person, 10 words max. Two things = two rows."},
            "rule_id": {"type": "string", "description": "update/remove: from list."},
        },
        "required": ["action"],
    },
}


def handle_save_preferences(
    user_id: UUID,
    input_dict: dict,
    now: datetime,
    *,
    preferences_repository,
    brain_changed=None,   # optional hook after a change (none wired today)
    guard: LineGuard | None = None,
) -> str:
    action = str(input_dict.get("action", "add")).strip()
    text = str(input_dict.get("text", "")).strip()

    def _refresh():
        if brain_changed is not None:
            try:
                brain_changed()
            except Exception:
                _log.warning("brain page refresh failed", exc_info=True)

    try:
        if action == "list":
            rules = preferences_repository.list_rules(user_id)
            if not rules:
                return done("No preference rules saved yet.")
            lines = ["Preference rules:"]
            for r in rules:
                lines.append(f"  [{r['id']}] ({r['domain']}) {r['rule']}")
            return done("\n".join(lines))

        if action == "add":
            domain = str(input_dict.get("domain", "")).strip() or "global"
            if not text:
                return refused("text is required to add a rule.")
            if guard is not None:
                guard.check_length(text)
            held = preferences_repository.list_rules(user_id)
            if any(r["domain"] == domain and r["rule"].strip().lower() == text.lower() for r in held):
                return refused("That rule is already held, word for word. Nothing to add.")
            similar = guard.similar(text, [r["rule"] for r in held]) if guard is not None else None
            preferences_repository.hold(RuleProposal(
                id=uuid4(), user_id=user_id, action="add", domain=domain, rule=text, created_at=now))
            return _proposed(similar)

        if action in ("update", "remove"):
            rid = str(input_dict.get("rule_id", "")).strip()
            if not rid or (action == "update" and not text):
                return refused("rule_id and text are required to update." if action == "update"
                               else "rule_id is required to remove.")
            if action == "update" and guard is not None:
                guard.check_length(text)
            target = next((r for r in preferences_repository.list_rules(user_id) if r["id"] == UUID(rid)), None)
            if target is None:
                return refused("No rule with that id — action='list' shows them.")
            preferences_repository.hold(RuleProposal(
                id=uuid4(), user_id=user_id, action=action, domain=target["domain"],
                rule=text if action == "update" else None, rule_id=target["id"], was=target["rule"], created_at=now))
            return _proposed(None)

        return refused("Unknown action. Use: add, list, update, remove.")
    except TooLong as exc:
        return _too_long(exc)
    except ValueError:
        return refused("That rule_id isn't a valid id.")
    except Exception:
        _log.exception("save_preferences failed for user %s", user_id)
        return unknown("That hit an error part-way — it may or may not have saved. Read what is stored before saying which.")

_BESIDE_A_RULE = Beside(closing="The rule is in the next message, with its buttons. "
                                "It applies only once you press Store this.")


def _proposed(similar: str | None) -> str:
    out = ("PROPOSED — NOT ACTIVE. Nothing is stored and nothing has changed.\n"
           "Your reply IS sent this turn. The rule follows it as its own message, built from the record, "
           "with Store this / Change it buttons — only their press makes it a rule. Don't call it saved, "
           "and don't act on it until it is.")
    if similar:
        out += f'\nClose to one already held: "{similar}" — one home per rule; say so.'
    return done(out, beside=_BESIDE_A_RULE)


_APPLIES = {"global": "in every conversation", "move": "in training conversations only",
            "sense": "in wellbeing conversations only", "focus": "in organising conversations only",
            "learn": "in learning conversations only"}


def render_rule_proposal(proposal: RuleProposal) -> str:
    """The change as the PERSON sees it, built from the record: the exact
    wording, where it applies, and what it replaces."""
    where = _APPLIES.get(proposal.domain, f"with {proposal.domain} only")
    if proposal.action == "remove":
        return f'Proposed — not done yet:\nRemove the rule: "{proposal.was}"\nIt applied: {where}'
    lines = ["Proposed rule — not active yet:", f'"{proposal.rule}"', f"Applies: {where}"]
    if proposal.action == "update":
        lines.append(f'Replaces: "{proposal.was}"')
    return "\n".join(lines)


class RuleDecisions:
    """Approval of a change to a standing rule — the same seam as the plan's
    (core_actions.Decisions). No model is involved in any of it."""
    PREFIX = "rule"

    def __init__(self, preferences_repository, *, action_log=None, history=None, brain_changed=None) -> None:
        self._rules = preferences_repository
        self._action_log = action_log
        self._history = history
        self._brain_changed = brain_changed

    def waiting(self, user_id: UUID) -> list[Decision]:
        return [Decision(ref=p.id, text=render_rule_proposal(p), buttons=(
            ("Store this", f"{self.PREFIX}:store:{p.id}"), ("Change it", f"{self.PREFIX}:change:{p.id}")))
            for p in self._rules.held(user_id, undelivered=True)]

    def delivered(self, user_id: UUID, decision: Decision, now: datetime) -> None:
        self._rules.proposal_delivered(decision.ref, now)
        self._remember(user_id, "[Sent to them as its own message, with Store this / Change it buttons — "
                                f"NOT a rule unless they press]\n{decision.text}")

    def decide(self, user_id: UUID, data: str, now: datetime) -> Pressed:
        try:
            _, choice, ref = data.split(":", 2)
            proposal_id = UUID(ref)
        except ValueError:
            return Pressed("That button isn't one I recognise. Nothing was changed.")
        if choice not in ("store", "change"):
            return Pressed("That button isn't one I recognise. Nothing was changed.")
        log = self._action_log(user_id) if self._action_log is not None else None
        result, stay = press_on_record(
            log, "rule_decision", {"choice": choice, "proposal": str(proposal_id)},
            run=lambda: self._decide(user_id, choice, proposal_id, now),
            after_error=lambda: self._after_an_error(user_id, proposal_id))
        if result is None:
            return NOT_ON_RECORD
        self._remember(user_id, f"[They pressed {'Store this' if choice == 'store' else 'Change it'}]\n{result}")
        return Pressed(str(result), buttons_stay=stay)

    def _decide(self, user_id: UUID, choice: str, proposal_id: UUID, now: datetime):
        proposal = self._rules.proposal(user_id, proposal_id)
        if proposal is None:
            return refused("I can't find that proposal. Nothing was changed.")
        if choice == "change":
            if self._rules.withdraw(proposal.id, now):
                return done("Nothing changed — that proposal is withdrawn. Tell me what you'd like different.")
            return refused("That proposal was already answered. Nothing was changed.")
        outcome = self._rules.apply(proposal, now)
        if outcome == "answered":
            return refused("That proposal was already answered, so it wasn't applied again. Nothing was changed.")
        if outcome == "moved on":
            return refused("The rule this would change has been changed since it was proposed, so it wasn't "
                           "applied. Nothing was changed.")
        if self._brain_changed is not None:
            try:
                self._brain_changed(user_id)
            except Exception:
                _log.warning("brain page refresh failed", exc_info=True)
        return done("Stored, exactly as shown:\n" + "\n".join(render_rule_proposal(proposal).splitlines()[1:]))

    def _after_an_error(self, user_id: UUID, proposal_id: UUID):
        """Applying and resolving are one transaction: look before saying which."""
        try:
            found = self._rules.proposal(user_id, proposal_id)
            status = found.status if found else None
        except Exception:
            status = None
        if status == "open":
            return failed("That hit an error and nothing was changed — the proposal is still open. "
                          "The buttons are still there; press again in a moment."), True
        if status == "agreed":
            return done("That hit an error part-way, but the record shows the rule WAS stored."), False
        return unknown("That hit an error and I can't tell whether the rule was stored. "
                       "Ask me what's stored before doing anything else."), False

    def _remember(self, user_id: UUID, content: str) -> None:
        if self._history is None:
            return
        try:
            self._history.append(user_id, "assistant", content)
        except Exception:
            _log.warning("could not note a rule decision in history", exc_info=True)


def rules_waiting(preferences_repository):
    """Every turn: that a rule change is waiting, said as NOT active. It is not
    among their preferences. Its wording is still in the conversation's
    history, marked as unapproved: that a model ignores it is not guaranteed."""
    def loader(user_id: UUID, now: datetime) -> str | None:
        waiting = len(preferences_repository.held(user_id))
        if not waiting:
            return None
        return (f"Rules: {waiting} change{'s' if waiting != 1 else ''} you proposed "
                f"{'are' if waiting != 1 else 'is'} waiting for their answer. Not active.")
    return loader


def meta_tools(
    context_service: CurrentContextService,
    preferences_repository,
    brain_changed=None,   # (user_id) -> None: optional hook after a change (none wired today)
    guard: LineGuard | None = None,
) -> list[tuple[dict, callable]]:
    def _refresh(uid):
        if brain_changed is not None:
            try:
                brain_changed(uid)
            except Exception:
                _log.warning("brain page refresh failed", exc_info=True)

    def _context(uid, inp, now):
        out = handle_update_current_context(uid, inp, now, context_service=context_service)
        _refresh(uid)
        return out

    def _prefs(uid, inp, now):
        return handle_save_preferences(
            uid, inp, now, preferences_repository=preferences_repository,
            brain_changed=lambda: _refresh(uid), guard=guard,
        )

    return [
        (UPDATE_CONTEXT_TOOL, _context),
        (SAVE_PREFERENCES_TOOL, _prefs),
    ]
