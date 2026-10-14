"""
Action outcomes — what happened when a tool ran, independent of any model.

A tool handler returns text for the model to read. That text carries HOW the
action went: `done("…")`, `failed("…")`, `refused("…")`, `partial("…")`,
`unknown("…")`. A tool that CHANGES something must say it succeeded: a plain
string from one is a refusal or a validation message until proven otherwise, and
is recorded as not done. (It used to read as success — and "Removed that
preference." shipped after "That rule_id isn't a valid id.") A read-only tool may
answer in plain text. An exception is never "failed": the action may have taken
effect before it raised, so its outcome is UNKNOWN.

The record of what was attempted is written before the handler runs and closed
after. It belongs to the turn, not to the model's account of the turn: a model
response that is interrupted, wrong or silent cannot erase it.
"""
from __future__ import annotations

import re

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

_log = logging.getLogger(__name__)


class Status(StrEnum):
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"       # some of it happened; the text says what didn't
    FAILED = "failed"         # nothing changed
    UNKNOWN = "unknown"       # it may or may not have happened — never retried blind


class ActionResult(str):
    """The text a handler returns, carrying its status. A str, so everything
    that treats tool results as text keeps working."""
    status: Status
    correctable: bool
    only_version: "OnlyVersion | None"      # see done()
    beside: "Beside | None"                 # see done()
    confirm: str | None                     # see done(): a line the PERSON gets, from the record
    prerequisite: bool                      # see refused(): refused until another record exists
    reply: "Reply | None"                   # see done(): THE reply, taken at the boundary

    def __new__(cls, text: str, status: Status = Status.SUCCEEDED, correctable: bool = False,
                only_version: "OnlyVersion | None" = None, beside: "Beside | None" = None,
                confirm: str | None = None, prerequisite: bool = False,
                reply: "Reply | None" = None) -> "ActionResult":
        result = super().__new__(cls, text)
        result.status = status
        result.correctable = correctable
        result.only_version = only_version
        result.beside = beside
        result.confirm = confirm
        result.prerequisite = prerequisite
        result.reply = reply
        return result


@dataclass(frozen=True)
class OnlyVersion:
    """The person is about to DECIDE on something that reaches them separately,
    rendered from its record. Free prose beside it cannot be checked for a
    competing version — "thirty minutes", "half an hour", "take Friday off" — so
    in that turn the model's prose is not sent at all. They get `introduction`,
    then what else was done this turn, from the record. Structure, not a list of
    phrasings: a filter on wording was tried and ordinary variations walked past it."""
    introduction: str


@dataclass(frozen=True)
class Decision:
    """Something waiting for their press: the text they are shown and the
    buttons under it — (label, data). `data` comes back to `decide`."""
    ref: UUID
    text: str
    buttons: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Pressed:
    """What a press came to. `buttons_stay`: nothing ran and the proposal is
    still open, so the same buttons are the way to try again — a front end must
    not take them away. False: it is settled (or can't be offered again safely)."""
    text: str
    buttons_stay: bool = False


class Decisions:
    """Every kind of approval behind one seam. A front end asks what is
    `waiting`, says it was `delivered`, and brings a press to `decide`; each
    kind answers for its own, told apart by the prefix of its button data."""

    def __init__(self, *kinds) -> None:
        self._kinds = kinds

    def waiting(self, user_id: UUID) -> list[Decision]:
        return [d for kind in self._kinds for d in kind.waiting(user_id)]

    def delivered(self, user_id: UUID, decision: Decision, now: datetime) -> None:
        self._for(decision.buttons[0][1] if decision.buttons else "").delivered(user_id, decision, now)

    def decide(self, user_id: UUID, data: str, now: datetime) -> Pressed:
        kind = self._for(data)
        if kind is None:
            return Pressed("That button isn't one I recognise. Nothing was changed.")
        return kind.decide(user_id, data, now)

    def _for(self, data: str):
        return next((k for k in self._kinds if data.split(":", 1)[0] == k.PREFIX), None)


def press_on_record(log, tool: str, sent: dict, run, after_error) -> "tuple[ActionResult | None, bool]":
    """One press, on the record BEFORE it runs, like any action that changes
    something. Returns (what it came to, whether the buttons stay).
    (None, True): it could not be recorded, so it did not run."""
    handle = None
    if log is not None:
        try:
            handle = log.begin(tool, sent)
        except Exception:
            _log.warning("action log begin failed", exc_info=True)
        if handle is None:
            return None, True
    try:
        result, stay = run(), False
    except Exception:
        _log.warning("%s failed", tool, exc_info=True)
        result, stay = after_error()
    if log is not None:
        try:
            log.finish(handle, result.status, result.splitlines()[0][:200])
        except Exception:
            _log.warning("action log finish failed", exc_info=True)
    return result, stay


NOT_ON_RECORD = Pressed("I couldn't put that on record, so I haven't done it. Nothing was changed — "
                        "the buttons are still there; press again in a moment.", buttons_stay=True)


@dataclass(frozen=True)
class Reply:
    """The reply itself, taken through a tool at the boundary of the turn:
    what the model wrote to them (`text`) and what Python rendered from the
    records that same call (`closing` — the questions held, from their rows).
    What the model writes AFTER this is not sent."""
    text: str
    closing: str = ""


@dataclass(frozen=True)
class ReplyContract:
    """A house whose replies go through the record: the turn is not complete
    until a succeeded action carries a Reply. One bounded retry asks for it;
    a turn that still ends in plain text ships that text, flagged by the
    record — never as a silent success."""
    tool: str
    what: str
    instruction: str          # the one retry
    bypassed: str             # the record's line when the retry did not help

    def satisfied_by(self, action: "ActionRecord") -> bool:
        return (action.status in (Status.SUCCEEDED, Status.PARTIAL) and action.reply is not None
                and action.tool == self.tool and action.input.get("what") == self.what)


@dataclass(frozen=True)
class Beside:
    """Something for them to decide reaches them separately, and the reply is
    sent WITH it. `closing` follows the reply, word for word. What they press
    under is the record. The prose beside it is NOT checked against it: it can
    say something else, and nothing here stops that."""
    closing: str


def done(text: str, only_version: OnlyVersion | None = None, beside: Beside | None = None,
         confirm: str | None = None, reply: "Reply | None" = None) -> ActionResult:
    """It happened. A tool that changes something must say so explicitly.
    `confirm`: one short line the person is sent beside the reply, from the
    record — so what was kept, held or scheduled is stated by Python, whatever
    the model wrote, and a claim with no such line beside it is visible as one."""
    return ActionResult(text, Status.SUCCEEDED, only_version=only_version, beside=beside, confirm=confirm, reply=reply)


def confirmed_lines(actions: list["ActionRecord"]) -> str:
    """What was done this turn, stated by the record: one line per succeeded
    action that carries a confirmation. Not every write confirms — the ones
    that do are the ones a reply is likely to claim (kept, held, scheduled)."""
    lines: list[str] = []
    for a in actions:
        if a.status is Status.SUCCEEDED and a.confirm and a.confirm not in lines:
            lines.append(a.confirm)
    return "\n".join(f"✓ {line}" for line in lines)


# A reply that says something was done, and the action that must stand behind
# it this turn. Not a filter on agreement from THEIR words (tried, beaten) — a
# check on the model's own claims of its own actions, against the record. A
# claim with nothing behind it is not shipped as written: the draft goes back
# once to be rewritten, and the record's denial is stated, last.
# Only a claim that it HAS happened: "I've put the week to you", "that's logged".
# A promise or a condition — "I'll put a week together", "once it's stored" —
# is not a claim and is left alone.
_NOT_YET = r"(?<!\bonce )(?<!\bwhen )(?<!\bif )(?<!\buntil )(?<!\bafter )(?<!\bbefore )(?<!\bsoon as )"
_HAS = r"\b(I've|I have|that's|that is|it's|it is|this is|now|both|all)\s+(been\s+)?"
_CLAIMS = (
    ("no week or direction was proposed — nothing is waiting for your press",
     re.compile(_NOT_YET + _HAS + r"(proposed|put (the|a|this|that|your|it)? ?(week|change|direction|plan)( together)?)\b"
                r"|\bit('ll| will)? land(s|ing)? as its own message|\bwith (the usual|its) buttons\b"
                r"|\b(logged|saved|recorded|proposed) (this|that|it)? ?as (the|an?) (agreed )?direction\b", re.I),
     lambda a: a.tool == "move_update" and a.input.get("what") == "plan"),
    ("no question was held",
     re.compile(r"\b(I've|I have) held (that|the|this|a|your)? ?question\b|\bquestion (is )?held\b", re.I),
     lambda a: a.tool == "move_update" and a.input.get("what") == "question"),
    ("no check-in or reminder was set",
     re.compile(_NOT_YET + _HAS + r"(set|scheduled|booked) (a |the |your )?(check-in|review|reminder)\b|\bcheck-in (is )?set\b", re.I),
     lambda a: a.tool == "focus_add" and a.input.get("what") == "reminder"),
    ("nothing was saved, logged or recorded",
     re.compile(_NOT_YET + _HAS + r"(logged|saved|stored|recorded|noted|kept|on (the|your) record)\b"
                r"|\b(logged|noted|saved) (that|it|this)\b", re.I),
     lambda a: a.changes_things),
)


def unbacked_claims(text: str, actions: list["ActionRecord"]) -> list[str]:
    """Every kind of claim in the text that has no succeeded action of its
    kind behind it this turn, as the record's denial. Specific kinds first;
    a backed claim is spent before the general one is looked for."""
    succeeded = [a for a in actions if a.status is Status.SUCCEEDED]
    rest, denials = text or "", []
    for denial, pattern, backs in _CLAIMS:
        claim = pattern.search(rest)
        if not claim:
            continue
        if any(backs(a) for a in succeeded):
            rest = rest[:claim.start()] + rest[claim.end():]
        else:
            denials.append(denial)
    return denials


def closing_lines(actions: list["ActionRecord"]) -> str:
    """The fixed lines that follow a reply sent beside a decision, each once."""
    lines: list[str] = []
    for a in actions:
        rule = a.beside if a.status is Status.SUCCEEDED else None
        if rule is not None and rule.closing not in lines:
            lines.append(rule.closing)
    return "\n".join(lines)


def in_place_of_the_reply(rule: OnlyVersion, actions: list["ActionRecord"]) -> str:
    """What is sent when the model's prose is not: the fixed introduction, and
    every OTHER change made this turn, in the record's own words."""
    also = [a.summary for a in actions
            if a.only_version is None and a.reply is None and a.changes_things and a.status is Status.SUCCEEDED and a.summary]
    return rule.introduction + ("\n\nAlso done:\n" + "\n".join(f"- {line}" for line in also) if also else "")


def failed(text: str) -> ActionResult:
    """Nothing changed."""
    return ActionResult(text, Status.FAILED)


def refused(text: str, *, prerequisite: bool = False) -> ActionResult:
    """Nothing changed because the REQUEST wasn't acceptable as sent (too long,
    a missing field). The same request, corrected, may follow and resolve it.
    `prerequisite`: refused because another record must exist first (a review
    before the next week, an assessment before a strategy) — resolved by the
    same operation succeeding later this turn, whatever else changed in it."""
    return ActionResult(text, Status.FAILED, correctable=True, prerequisite=prerequisite)


def partial(text: str, reply: "Reply | None" = None) -> ActionResult:
    """Some of it happened — say what didn't. A reply taken partly (its
    questions not all held) still carries the reply: the record says the rest."""
    return ActionResult(text, Status.PARTIAL, reply=reply)


def unknown(text: str) -> ActionResult:
    """It may or may not have taken effect (a timeout, a lost acknowledgement)."""
    return ActionResult(text, Status.UNKNOWN)


def status_of(result: object, *, changes_things: bool = True) -> Status:
    """A declared status wins. Undeclared: a read-only tool succeeded (it
    answered); a tool that changes things did NOT — silence is not success."""
    declared = getattr(result, "status", None)
    if declared is not None:
        return declared
    return Status.FAILED if changes_things else Status.SUCCEEDED


@dataclass
class ActionRecord:
    tool: str
    input: dict
    status: Status = Status.UNKNOWN          # until closed: an attempt nobody finished is unknown
    correctable: bool = False                 # a refusal of the request as sent (see refused())
    summary: str = ""                         # first line of what the handler said
    only_version: "OnlyVersion | None" = None   # this turn only; not stored
    beside: "Beside | None" = None              # this turn only; not stored
    confirm: str | None = None                  # this turn only; not stored
    prerequisite: bool = False                  # a refusal awaiting another record (this turn only)
    reply: "Reply | None" = None                # this turn only; not stored
    changes_things: bool = True                 # False for a read-only tool (this turn only; not stored)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    id: UUID = field(default_factory=uuid4)


class ActionLog(Protocol):
    """Where a turn's attempts are recorded. `begin` is called BEFORE the
    handler runs and returns a handle — or None when the attempt could NOT be
    put on record, in which case a changing action does not run. `finish`
    closes it. Neither raises."""
    def begin(self, tool: str, input: dict) -> object | None: ...
    def finish(self, handle: object, status: Status, summary: str) -> None: ...


class InMemoryActionLog:
    def __init__(self) -> None:
        self.entries: list[ActionRecord] = []

    def begin(self, tool: str, input: dict) -> ActionRecord:
        record = ActionRecord(tool=tool, input=dict(input))
        self.entries.append(record)
        return record

    def finish(self, handle: ActionRecord, status: Status, summary: str) -> None:
        handle.status, handle.summary = status, summary
        handle.finished_at = datetime.now(timezone.utc)


@dataclass(frozen=True)
class Erased:
    """An erase, store by store. `left_in_vault`: pages where the text was edited
    by hand, so it was left on purpose. `uncertain`: stores whose clean-up FAILED
    or can't be established — the thing may still be there."""
    erased: bool
    left_in_vault: tuple[str, ...] = ()
    uncertain: tuple[str, ...] = ()


# Operations of which a turn holds one: a refused plan proposal, assessment,
# review or reply, followed by a succeeded one, was corrected — whatever changed.
_ONE_PER_TURN = frozenset({"plan", "assessment", "review", "reply"})


def _resolves(refusal: ActionRecord, later: ActionRecord) -> bool:
    """Is `later` the refused request, corrected? Same tool, succeeded, and the
    two inputs differ in exactly ONE field whose wording still overlaps — a rule
    reworded shorter, not a different rule. When in doubt: not resolved, and the
    person is told."""
    if later.tool != refusal.tool or later.status is not Status.SUCCEEDED:
        return False
    if refusal.prerequisite:
        return later.input.get("what") == refusal.input.get("what")   # the operation went through once its record existed
    if refusal.input.get("what") in _ONE_PER_TURN and later.input.get("what") == refusal.input.get("what"):
        return True                       # there is only one of these a turn: the retry IS the corrected request
    keys = set(refusal.input) | set(later.input)
    differing = [k for k in keys if refusal.input.get(k) != later.input.get(k)]
    if not differing:
        return True                       # the same request, which went through once its prerequisite was met
    if len(differing) != 1:
        return False
    if refusal.input.get(differing[0]) in (None, "", [], {}):
        return True                       # the refusal was for a missing field; the retry supplied it
    before, after = (str(x.input.get(differing[0], "")) for x in (refusal, later))
    words = lambda s: {w.strip(".,;:!?—-'\"()").lower() for w in s.split()} - {""}   # noqa: E731
    a, b = words(before), words(after)
    return bool(a and b) and len(a & b) / len(a | b) >= 0.25


def receipt(actions: list[ActionRecord] | tuple[ActionRecord, ...]) -> str:
    """What the person must be told whatever the model wrote: every action that
    did not cleanly succeed, from the record. Empty when all went well."""
    lines = []
    for position, action in enumerate(actions):
        if action.status is Status.FAILED:
            # A refusal of the request AS SENT, resolved by that same request
            # corrected, got the person what they asked for — not worth a
            # warning. It stays on the record. Matching the tool is not enough:
            # a different note saving does not make this one saved. A plain
            # failure, and UNKNOWN, are never cleared.
            if action.correctable and any(_resolves(action, later) for later in actions[position + 1:]):
                continue
            lines.append(f"⚠️ Not done: {action.summary or action.tool}")
        elif action.status is Status.PARTIAL:
            lines.append(f"⚠️ Partly done: {action.summary or action.tool}")
        elif action.status is Status.UNKNOWN:
            lines.append(
                f"⚠️ Not confirmed: {action.tool} hit an error part-way. It may or may not "
                "have gone through — I haven't retried it."
            )
    return "\n".join(lines)


class PostgresActionLog:
    """The durable record, bound to one person for one turn. `begin` returns
    None when the attempt could not be written — a changing action then does not
    start, because a crash afterwards would leave a change nobody can account
    for. The turn's entries are also kept in memory, so a turn that dies can say
    what it had done without another read."""

    def __init__(self, database, user_id) -> None:
        self._database = database
        self._user_id = user_id
        self.entries: list[ActionRecord] = []

    def begin(self, tool: str, input: dict) -> ActionRecord:
        record = ActionRecord(tool=tool, input=dict(input))
        try:
            with self._database.connect() as conn, conn.cursor() as cur:
                # The log holds what was asked of each tool — their words. It is
                # there to account for recent turns, not to keep them: 30 days.
                cur.execute(
                    "DELETE FROM action_log WHERE user_id = %s AND started_at < NOW() - INTERVAL '30 days'",
                    (self._user_id,),
                )
                cur.execute(
                    "INSERT INTO action_log (id, user_id, tool, input) VALUES (%s, %s, %s, %s::jsonb)",
                    (record.id, self._user_id, tool, json.dumps(input, default=str)),
                )
        except Exception:
            # Not on record: the caller must not start a changing action.
            _log.warning("action log: the attempt could not be recorded", exc_info=True)
            return None
        self.entries.append(record)
        return record

    def finish(self, handle: ActionRecord, status: Status, summary: str) -> None:
        handle.status, handle.summary = status, summary
        handle.finished_at = datetime.now(timezone.utc)
        try:
            with self._database.connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE action_log SET status = %s, summary = %s, finished_at = %s WHERE id = %s",
                    (str(status), summary, handle.finished_at, handle.id),
                )
        except Exception:
            _log.warning("action log: finish not written", exc_info=True)


def describe(actions: list[ActionRecord]) -> str:
    """The record in one line, for conversation history."""
    return "; ".join(
        f"{a.tool} → {a.status.upper()}" + (f": {a.summary}" if a.summary else "") for a in actions)
