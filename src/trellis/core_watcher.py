"""
The Watcher — the big brain's slow mind (see docs/DIRECTION.md, "The Two Minds").

Watches everything Trellis records — across houses, across time — for patterns
no single day can show. Two-phase by design:

  DISCOVERY (Claude, ~weekly, one background call — the per-TURN one-call rule
  is untouched): reads a compact summary of the garden and proposes hypotheses.
  Nothing is ever planted in code — discovery is the ONLY source of hypotheses
  (their rule: no enumeration; examples become walls).

  VERIFICATION (Python, deterministic): every testable hypothesis is checked
  against the actual data. Only what verifies is ever offered. A hypothesis
  discovery can't express as a computable test stays visibly 'proposed' —
  honest about its own limits.

Their verdict is ADOPTION, not fact-checking: verification proves the numbers,
they rule on the meaning. adopted = may quietly shape decisions; dismissed =
never resurfaces; watching = keep testing. It learns about them; it never
manages them.

Surfacing: verified patterns ride the assembler's intelligence slot into the
oracle's context — offered gently in conversation, in Trellis's one voice,
when a moment fits. A projected Watcher page, when a view is wired, shows EVERYTHING it is thinking,
any time they want to look.
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import UUID, uuid4

from psycopg2.extras import Json, RealDictCursor

from trellis.core_actions import done, refused

_log = logging.getLogger(__name__)

# --- Evidence thresholds (facts are Python's) ------------------------------
# Silent below evidence: thin-data confidence is worse than nothing.
_MIN_PAIRS_CORRELATION = 10
_MIN_SAMPLES_PER_SIDE = 6
_MIN_CORRELATION_R = 0.5
# Minimum mean difference per metric for a condition_compare to count as real.
_EFFECT_THRESHOLDS = {
    "energy": 0.7, "mood": 0.7,                      # 1-5 scales
    "sleep_hours": 0.8,
    "sleep_score": 8.0, "hrv": 6.0, "body_battery": 10.0,
    "resting_hr": 3.0, "stress": 8.0,
    "ran_km": 1.5, "run_avg_hr": 5.0, "tasks_done": 1.0,
}
_THEME_MIN_ITEMS = 5
_THEME_WINDOW_DAYS = 60
_FRAME_DAYS = 120          # how far back the daily frame reaches
_DISCOVERY_EVERY_DAYS = 7  # discovery cadence (verification is cheap, runs each tick)
_MAX_NEW_HYPOTHESES = 3


# --- Repository ------------------------------------------------------------

class PostgresWatcherRepository:
    def __init__(self, database: Any) -> None:
        self._db = database

    def add(self, user_id: UUID, hypothesis: str, test_spec: dict | None,
            wanted_test: str | None = None) -> None:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO watcher_patterns (id, user_id, hypothesis, test_spec, wanted_test)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (uuid4(), user_id, hypothesis,
                     Json(test_spec) if test_spec is not None else None,
                     wanted_test),
                )

    def all_for(self, user_id: UUID) -> list[dict]:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT * FROM watcher_patterns WHERE user_id = %s"
                    " ORDER BY proposed_at DESC",
                    (user_id,),
                )
                return [dict(r) for r in cur.fetchall()]

    def set_verification(self, pattern_id: UUID, *, verified: bool,
                         evidence: str, stats: dict) -> None:
        """Record a verification run. Verifying promotes proposed/watching ->
        verified; failing to verify never demotes an adopted pattern (their
        verdict outranks a noisy week) — it just refreshes the evidence."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                if verified:
                    cur.execute(
                        """
                        UPDATE watcher_patterns
                        SET status = CASE WHEN status IN ('proposed', 'watching')
                                          THEN 'verified' ELSE status END,
                            evidence = %s, stats = %s, verified_at = NOW()
                        WHERE id = %s
                        """,
                        (evidence, Json(stats), pattern_id),
                    )
                else:
                    # A verified-but-undiscussed pattern that stops verifying
                    # goes back to 'proposed' — otherwise the chat could offer
                    # it while its own evidence line says "keep gathering".
                    # Adopted is untouched: their verdict outranks a noisy week.
                    cur.execute(
                        """
                        UPDATE watcher_patterns
                        SET status = CASE WHEN status = 'verified'
                                          THEN 'proposed' ELSE status END,
                            evidence = %s, stats = %s
                        WHERE id = %s
                        """,
                        (evidence, Json(stats), pattern_id),
                    )

    def find_by_words(self, user_id: UUID, words: str) -> list[dict]:
        """Patterns whose hypothesis contains their words (case-insensitive) —
        so 'the meds one' can be dismissed from the page without an id."""
        needle = (words or "").strip().lower()
        if not needle:
            return []
        return [p for p in self.all_for(user_id)
                if needle in p["hypothesis"].lower()]

    def resolve(self, user_id: UUID, pattern_id: UUID, status: str,
                note: str | None) -> dict | None:
        with self._db.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    UPDATE watcher_patterns
                    SET status = %s, resolved_at = NOW(), resolution_note = %s
                    WHERE id = %s AND user_id = %s
                    RETURNING *
                    """,
                    (status, note, pattern_id, user_id),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def last_discovery_at(self, user_id: UUID) -> datetime | None:
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT last_discovery_at FROM watcher_meta WHERE user_id = %s",
                    (user_id,),
                )
                row = cur.fetchone()
        return row[0] if row else None

    def mark_discovery_ran(self, user_id: UUID, at: datetime) -> None:
        """Advance the weekly clock even when discovery proposed nothing —
        'zero is a fine answer' must not turn into daily Claude calls."""
        with self._db.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO watcher_meta (user_id, last_discovery_at)
                    VALUES (%s, %s)
                    ON CONFLICT (user_id) DO UPDATE SET last_discovery_at = EXCLUDED.last_discovery_at
                    """,
                    (user_id, at),
                )


# --- The daily frame (facts are Python's) ----------------------------------

class _StateRepo(Protocol):
    def list_states_since(self, user_id: UUID, *, since: datetime) -> list: ...
    def list_events_since(self, user_id: UUID, *, since: datetime) -> list: ...


class _HealthRepo(Protocol):
    def daily_health_since(self, user_id: UUID, *, since: date) -> list: ...


class _RunRepo(Protocol):
    def recent_runs(self, user_id: UUID, *, limit: int) -> list: ...


# The columns build_daily_frame writes itself. A user-named tracked kind that
# collides with one is stored as tracked_<kind> instead of overwriting it.
_FRAME_COLUMNS = frozenset({
    "body_battery", "cycle_day", "energy", "hrv", "logged", "meds", "meds_names", "mood", "notes",
    "phase", "ran", "ran_km", "resting_hr", "run_avg_hr", "sleep_hours", "sleep_score", "steps", "stress",
    "tasks_done", "watch", "watch_calories",
})


def build_daily_frame(user_id: UUID, *, states, events, health_rows, runs,
                      tz, today: date, activities=(), task_events=()) -> dict[date, dict[str, Any]]:
    """One row per day with everything the verifier can test against. Pure
    function of the data — deterministic, unit-testable."""
    frame: dict[date, dict[str, Any]] = {}

    def row(d: date) -> dict[str, Any]:
        return frame.setdefault(d, {})

    by_day_scores: dict[date, dict[str, list]] = {}
    # Two kinds of day are told apart so that ABSENCE can mean something:
    # `logged` — they reported something that day; `watch` — the device recorded
    # that day. A day with neither is unknown, never "no meds" or "no run".
    for s in states:
        d = s.felt_at.astimezone(tz).date()
        row(d)["logged"] = True
        bucket = by_day_scores.setdefault(d, {"energy": [], "mood": []})
        if s.energy:
            bucket["energy"].append(s.energy)
        if s.mood:
            bucket["mood"].append(s.mood)
    for d, bucket in by_day_scores.items():
        if bucket["energy"]:
            row(d)["energy"] = sum(bucket["energy"]) / len(bucket["energy"])
        if bucket["mood"]:
            row(d)["mood"] = sum(bucket["mood"]) / len(bucket["mood"])

    # EVERY tracked kind reaches the frame — not only energy and mood. The extra
    # dimensions a state carries (anxiety, cramps, …) were stored and then left
    # out, so neither the day view nor verification could see them. Numbers
    # average per day; a flag stays a flag; a day without the kind has no key
    # (absent means not logged, never zero). A kind named like a built-in column
    # is kept apart, never allowed to overwrite it.
    tracked: dict[date, dict[str, list]] = {}
    for s in states:
        d = s.felt_at.astimezone(tz).date()
        for kind, value in (getattr(s, "extra", None) or {}).items():
            tracked.setdefault(d, {}).setdefault(str(kind), []).append(value)
    for d, kinds in tracked.items():
        for kind, values in kinds.items():
            key = f"tracked_{kind}" if kind in _FRAME_COLUMNS else kind
            numbers = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
            row(d)[key] = (sum(numbers) / len(numbers)) if numbers else True

    # Their WORDS reach the garden too (their call, 12 Aug): "anxious" can only
    # cluster into a pattern if discovery can read it. Truncated hard — a few
    # short snippets per day; rambles are brain_dump's job, not the frame's.
    for s_ in states:
        note = (getattr(s_, "note", "") or "").strip()
        if not note:
            continue
        d = s_.felt_at.astimezone(tz).date()
        notes = row(d).setdefault("notes", [])
        if len(notes) < 3:
            notes.append(note[:80])

    period_starts: list[date] = []
    for e in events:
        d = e.occurred_at.astimezone(tz).date()
        etype = str(e.event_type)
        row(d)["logged"] = True
        if etype == "sleep" and e.value is not None:
            row(d)["sleep_hours"] = float(e.value)
        elif etype == "meds":
            row(d)["meds"] = True
            # WHICH medication, in their words — one boolean made every
            # medication the same medication.
            name = _med_name(getattr(e, "detail", ""))
            if name and name != "meds":
                row(d)["meds_names"] = tuple(sorted({*row(d).get("meds_names", ()), name}))
        elif etype == "period_start":
            period_starts.append(d)
    period_starts.sort()

    for h in health_rows:
        d = h.observed_on
        row(d)["watch"] = True
        if h.sleep_score is not None:
            row(d)["sleep_score"] = h.sleep_score
        if h.sleep_duration_minutes is not None and "sleep_hours" not in row(d):
            row(d)["sleep_hours"] = round(h.sleep_duration_minutes / 60, 1)
        if h.hrv_last_night is not None:
            row(d)["hrv"] = float(h.hrv_last_night)
        bb = h.body_battery_end or h.body_battery_maximum
        if bb is not None:
            row(d)["body_battery"] = bb
        if h.resting_heart_rate is not None:
            row(d)["resting_hr"] = h.resting_heart_rate
        if h.average_stress is not None:
            row(d)["stress"] = h.average_stress
        if getattr(h, "steps", None) is not None:
            row(d)["steps"] = h.steps
        if getattr(h, "calories", None) is not None:
            row(d)["watch_calories"] = h.calories     # the watch's own estimate of the whole day

    for r in runs:
        row(r.ran_on)["ran"] = True
        row(r.ran_on)["watch"] = True
        dist = getattr(r, "distance_km", None)
        if dist is not None:
            row(r.ran_on)["ran_km"] = round(row(r.ran_on).get("ran_km", 0.0) + dist, 2)

    # Garmin activities carry what the run log doesn't: HR per session.
    for a in activities:
        epoch = getattr(a, "start_time_epoch_seconds", None)
        if not epoch:
            continue
        d = datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone(tz).date()
        row(d)["watch"] = True
        if "run" in (getattr(a, "activity_type", "") or "").lower():
            if getattr(a, "average_heart_rate", None):
                row(d)["run_avg_hr"] = a.average_heart_rate

    for ev in task_events:
        if ev.event_type == "completed":
            d = ev.occurred_at.astimezone(tz).date()
            row(d)["tasks_done"] = row(d).get("tasks_done", 0) + 1

    # Cycle phase per day, from the most recent period start on or before it.
    for d in list(frame.keys()):
        prior = [p for p in period_starts if p <= d]
        if prior:
            cycle_day = (d - prior[-1]).days + 1
            if cycle_day <= 60:
                row(d)["cycle_day"] = cycle_day
                if cycle_day <= 5:
                    row(d)["phase"] = "menstruation"
                elif cycle_day <= 13:
                    row(d)["phase"] = "follicular"
                elif cycle_day <= 16:
                    row(d)["phase"] = "ovulation"
                else:
                    row(d)["phase"] = "luteal"
    return frame


# --- Verification (deterministic) ------------------------------------------

_METRIC_NAMES = {
    "resting_hr": "resting HR", "run_avg_hr": "run avg HR", "hrv": "HRV",
    "sleep_hours": "sleep hours", "sleep_score": "sleep score",
    "body_battery": "body battery", "tasks_done": "tasks completed",
    "ran_km": "km run",
}

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _human_metric(metric: str) -> str:
    return _METRIC_NAMES.get(metric, metric.replace("_", " "))


def _human_condition(condition: str) -> str:
    if condition.startswith("phase:"):
        phase = condition.split(":", 1)[1]
        return "during menstruation" if phase == "menstruation" else f"in the {phase} phase"
    if condition.startswith("dow:"):
        try:
            return f"on {_WEEKDAYS[int(condition.split(':', 1)[1])]}s"
        except (ValueError, IndexError):
            return condition
    if condition.startswith("meds:"):
        return f"on days {condition.split(':', 1)[1].strip()} was logged"
    return {
        "ran_today": "on run days",
        "ran_yesterday": "the day after a run",
        "meds_logged": "on days meds were logged",
    }.get(condition, condition)


def _human_otherwise(condition: str) -> str:
    """What the comparison side really is. Meds are self-reported: the other
    side is days they logged something else, not days they took nothing."""
    if condition == "meds_logged" or condition.startswith("meds:"):
        return "on other logged days"
    return "otherwise"


def _med_name(raw) -> str:
    """ONE spelling of a medication's name — for the frame, for what discovery
    is shown, and for the condition a test spec names."""
    return " ".join(re.sub(r"[_+;,\[\]]", " ", str(raw or "").lower()).split())


def _ran(row: dict | None) -> bool | None:
    if row is None:
        return None
    if row.get("ran"):
        return True
    return False if row.get("watch") else None    # no device record that day: unknown


def _condition_holds(day_row: dict, prev_row: dict | None, condition: str) -> bool | None:
    """None = the condition can't be evaluated for this day. Missing data is
    UNKNOWN, never false: a day nothing was recorded is not a day without a
    run or without medication, and counting it as one invents the comparison."""
    if condition.startswith("phase:"):
        phase = day_row.get("phase")
        if phase is None:
            return None
        return phase == condition.split(":", 1)[1]
    if condition.startswith("dow:"):
        return None  # weekday is derived by the caller — see verify()
    if condition == "ran_today":
        return _ran(day_row)
    if condition == "ran_yesterday":
        return _ran(prev_row)
    if condition == "meds_logged":
        if day_row.get("meds"):
            return True
        return False if day_row.get("logged") else None
    if condition.startswith("meds:"):
        wanted = set(_med_name(condition.split(":", 1)[1]).split())
        if not wanted:
            return None
        if any(wanted <= set(name.split()) for name in day_row.get("meds_names", ())):
            return True
        return False if day_row.get("logged") else None
    return None


def _against_expectation(expect: str | None, allowed: tuple[str, str], went_first: bool) -> str | None:
    """A hypothesis names a direction and the data can refute it. Returns why
    the result does NOT confirm it, or None when it does. `went_first` is
    whether the data moved the way allowed[0] names. A difference in EITHER
    direction used to verify — 'mood is better on meds days' was confirmed by
    mood being worse."""
    if expect not in allowed:
        return "the hypothesis names no direction, so a difference alone can't confirm it"
    if (expect == allowed[0]) != went_first:
        return f"the OPPOSITE of the proposed '{expect}'"
    return None


def verify(frame: dict[date, dict], test_spec: dict,
           theme_counter: Any = None) -> tuple[bool, str, dict]:
    """Run one test spec against the frame. Returns (verified, evidence, stats).
    Unknown test types / conditions verify nothing — they report themselves.
    theme_counter(phrase, window_days) -> (count, examples) powers the
    theme_recurrence test (semantic counting via the memory index)."""
    ttype = str(test_spec.get("type", ""))
    days = sorted(frame.keys())

    if ttype == "theme_recurrence":
        theme = str(test_spec.get("theme", "")).strip()
        if not theme:
            return False, "theme_recurrence needs a theme", {"error": "no_theme"}
        if theme_counter is None:
            return False, "no semantic index available — can't count this yet", {"error": "no_counter"}
        window = int(test_spec.get("window_days", _THEME_WINDOW_DAYS) or _THEME_WINDOW_DAYS)
        min_items = int(test_spec.get("min_items", _THEME_MIN_ITEMS) or _THEME_MIN_ITEMS)
        count, examples = theme_counter(theme, window)
        stats = {"count": count, "window_days": window, "min_items": min_items,
                 "examples": examples}
        if count < min_items:
            return False, f"'{theme}' has come up {count}x in {window}d (need {min_items}) — keep gathering", stats
        ex = "; ".join(examples)
        return True, f"'{theme}' has returned {count} times in {window} days (e.g. {ex})", stats

    if ttype == "trend":
        metric = str(test_spec.get("metric", ""))
        direction = str(test_spec.get("direction", "")).strip().lower() or None
        samples = [(d, float(frame[d][metric])) for d in days
                   if frame[d].get(metric) is not None]
        n = len(samples)
        if n < _MIN_SAMPLES_PER_SIDE * 2:
            return False, f"only {n} of {_MIN_SAMPLES_PER_SIDE * 2} days with {_human_metric(metric)} so far — keep gathering", {"n": n}
        half = n // 2
        early = [v for _, v in samples[:half]]
        late = [v for _, v in samples[-half:]]
        m_early = sum(early) / len(early)
        m_late = sum(late) / len(late)
        diff = m_late - m_early
        threshold = _EFFECT_THRESHOLDS.get(metric, 0.7)
        moving = "rising" if diff > 0 else "falling"
        stats = {"n": n, "mean_early": round(m_early, 2), "mean_late": round(m_late, 2),
                 "diff": round(diff, 2), "threshold": threshold, "direction": moving}
        evidence = (f"{_human_metric(metric)} {moving}: was averaging {m_early:.1f}, "
                    f"recently {m_late:.1f} ({n} days)")
        if abs(diff) < threshold:
            return False, evidence, stats
        refuted = _against_expectation(direction, ("up", "down"), diff > 0)
        if refuted:
            stats["not_confirmed"] = refuted
            return False, f"{evidence} — {refuted}", stats
        return True, evidence, stats

    if ttype == "correlation":
        a_key = str(test_spec.get("series_a", ""))
        b_key = str(test_spec.get("series_b", ""))
        lag = int(test_spec.get("lag_days", 0) or 0)
        pairs = []
        for d in days:
            b_day = d + timedelta(days=lag)
            a_val = frame.get(d, {}).get(a_key)
            b_val = frame.get(b_day, {}).get(b_key)
            if a_val is not None and b_val is not None:
                pairs.append((float(a_val), float(b_val)))
        n = len(pairs)
        a_h, b_h = _human_metric(a_key), _human_metric(b_key)
        if n < _MIN_PAIRS_CORRELATION:
            return False, f"only {n} of {_MIN_PAIRS_CORRELATION} usable day-pairs so far — keep gathering", {"n": n}
        r = _pearson(pairs)
        stats = {"n": n, "r": round(r, 3), "lag_days": lag}
        direction = "rises with" if r > 0 else "falls as"
        evidence = f"{a_h} {direction} {b_h}{f" {lag} day{'s' if lag != 1 else ''} later" if lag else ''} (r={r:.2f}, {n} days)"
        if abs(r) < _MIN_CORRELATION_R:
            return False, evidence, stats
        refuted = _against_expectation(str(test_spec.get("expect", "")).strip().lower() or None,
                                       ("positive", "negative"), r > 0)
        if refuted:
            stats["not_confirmed"] = refuted
            return False, f"{evidence} — {refuted}", stats
        return True, evidence, stats

    if ttype == "condition_compare":
        metric = str(test_spec.get("metric", ""))
        condition = str(test_spec.get("condition", ""))
        with_c, without_c = [], []
        for i, d in enumerate(days):
            val = frame[d].get(metric)
            if val is None:
                continue
            if condition.startswith("dow:"):
                holds = d.weekday() == int(condition.split(":", 1)[1])
            else:
                prev = frame.get(d - timedelta(days=1))
                holds = _condition_holds(frame[d], prev, condition)
            if holds is None:
                continue
            (with_c if holds else without_c).append(float(val))
        n1, n2 = len(with_c), len(without_c)
        cond_h = _human_condition(condition)
        if n1 < _MIN_SAMPLES_PER_SIDE or n2 < _MIN_SAMPLES_PER_SIDE:
            return False, f"only {n1} days {cond_h} vs {n2} otherwise so far (need {_MIN_SAMPLES_PER_SIDE} each) — keep gathering", {"n_with": n1, "n_without": n2}
        m1 = sum(with_c) / n1
        m2 = sum(without_c) / n2
        diff = m1 - m2
        threshold = _EFFECT_THRESHOLDS.get(metric, 0.7)
        stats = {"n_with": n1, "n_without": n2,
                 "mean_with": round(m1, 2), "mean_without": round(m2, 2),
                 "diff": round(diff, 2), "threshold": threshold}
        evidence = (f"{_human_metric(metric)} averages {m1:.1f} {cond_h} vs {m2:.1f} "
                    f"{_human_otherwise(condition)} ({n1} vs {n2} days)")
        if abs(diff) < threshold:
            return False, evidence, stats
        refuted = _against_expectation(str(test_spec.get("expect", "")).strip().lower() or None,
                                       ("higher", "lower"), diff > 0)
        if refuted:
            stats["not_confirmed"] = refuted
            return False, f"{evidence} — {refuted}", stats
        return True, evidence, stats

    return False, f"unknown test type {ttype!r} — can't verify this yet", {"error": "unknown_test"}


def _pearson(pairs: list[tuple[float, float]]) -> float:
    n = len(pairs)
    ax = sum(p[0] for p in pairs) / n
    bx = sum(p[1] for p in pairs) / n
    cov = sum((a - ax) * (b - bx) for a, b in pairs)
    var_a = math.sqrt(sum((a - ax) ** 2 for a, _ in pairs))
    var_b = math.sqrt(sum((b - bx) ** 2 for _, b in pairs))
    if var_a == 0 or var_b == 0:
        return 0.0
    return cov / (var_a * var_b)


# --- Discovery (Claude — the only source of hypotheses) --------------------

_DISCOVERY_SYSTEM = """\
You are the Watcher — the slow mind of a personal second brain. Below is
everything this person's Trellis has recorded, and the hypotheses you already
track.

You run once a week; this garden will come back to you. Propose at most
{max_new} NEW hypotheses about patterns in the data — anything the data itself
suggests, in any territory, crossing any boundary. Ground each one in what you
actually saw. Fewer is better; zero is a fine answer — a pattern worth
watching will still be there next week. Never duplicate or rephrase a tracked
hypothesis, and never re-propose anything they dismissed, however reworded.
You notice; you never assign.

Return ONLY valid JSON:
{{"hypotheses": [{{"hypothesis": "<one plain sentence>",
  "test": <test-spec or null>,
  "wanted_test": "<only when test is null: the check you would run if it
existed, one plain sentence>"}}]}}

A test-spec lets deterministic code verify the hypothesis. The verbs that
exist:
- {{"type": "correlation", "series_a": "<metric>", "series_b": "<metric>",
   "lag_days": <int, 0-3>, "expect": "positive"|"negative"}} — do two series
   move together, the way you say?
- {{"type": "condition_compare", "metric": "<metric>", "condition": "<cond>",
   "expect": "higher"|"lower"}} — is the metric higher or lower under the
   condition, the way you say?
Every test states the direction you expect: the data must be able to prove you
wrong. A test with no direction verifies nothing.
- {{"type": "trend", "metric": "<metric>", "direction": "up"|"down"}} — is a
   metric drifting over the window?
- {{"type": "theme_recurrence", "theme": "<short phrase>", "window_days": 60,
   "min_items": 5}} — does a meaning keep recurring in what they file?
Metrics: energy, mood, sleep_hours, sleep_score, hrv, body_battery,
resting_hr, stress, ran_km, run_avg_hr, tasks_done. Conditions:
phase:menstruation, phase:follicular, phase:ovulation, phase:luteal,
ran_today, ran_yesterday, meds_logged (any medication), meds:<name exactly as
it appears in the data> (one medication — different medications are different
conditions), dow:0..6 (Monday=0). A day with nothing recorded is unknown, not a
day without.
State what moves together, never why: the data shows association, not cause.
If no verb fits, use null and say what check you would run in wanted_test —
untestable hypotheses are shown honestly, and your wanted tests are how the
vocabulary grows.\
"""


class WatcherDiscovery:
    def __init__(self, model: Any) -> None:     # a core_model.ModelConnector
        self._model = model

    def propose(self, garden_summary: str, existing: list[str],
                dismissed: list[str] | None = None):
        existing_text = "\n".join(f"- {h}" for h in existing) or "(none yet)"
        dismissed_text = "\n".join(f"- {h}" for h in (dismissed or [])) or "(none)"
        try:
            raw = self._model.complete(
                _DISCOVERY_SYSTEM.format(max_new=_MAX_NEW_HYPOTHESES),
                f"THE GARDEN:\n{garden_summary}\n\n"
                f"HYPOTHESES ALREADY TRACKED:\n{existing_text}\n\n"
                f"DISMISSED BY THEM (never re-propose, even reworded):\n{dismissed_text}",
                max_tokens=16000,
            ).strip()
            return _parse_hypotheses(raw)
        except Exception:
            # None = the call FAILED (API down) — distinct from []: a real
            # "nothing new". The caller must not advance the discovery cursor
            # on a failure, or an outage on discovery day silently costs a week.
            _log.warning("watcher discovery failed", exc_info=True)
            return None


def _parse_hypotheses(raw: str) -> list[tuple[str, dict | None, str | None]] | None:
    text = raw.strip()
    if text.startswith("```"):
        first = text.find("\n")
        if first != -1:
            text = text[first + 1:]
        if text.endswith("```"):
            text = text[:-3]
    try:
        data = json.loads(text.strip())
    except json.JSONDecodeError:
        _log.warning("watcher: discovery response was not valid JSON")
        return None
    out: list[tuple[str, dict | None, str | None]] = []
    for h in data.get("hypotheses", [])[:_MAX_NEW_HYPOTHESES]:
        if not isinstance(h, dict):
            continue
        hypothesis = str(h.get("hypothesis", "")).strip()
        if not hypothesis:
            continue
        test = h.get("test")
        test = test if isinstance(test, dict) else None
        wanted = str(h.get("wanted_test", "")).strip() or None
        out.append((hypothesis, test, wanted if test is None else None))
    return out


# --- The Watcher itself -----------------------------------------------------

class Watcher:
    def __init__(
        self,
        repo: PostgresWatcherRepository,
        discovery: WatcherDiscovery,
        *,
        state_repo: _StateRepo,
        health_repo: _HealthRepo,
        run_repo: _RunRepo,
        tz,
        vault=None,        # optional projection with .watcher_page(body); none is wired today
        task_repo=None,    # focus: tasks/seeds + completion events
        capture_repo=None, # focus: recent captures for the garden summary
        effort_repo=None,  # focus: efforts for the garden summary
        memory=None,       # the meaning index — powers theme_recurrence
        history=None,      # conversation summaries join the garden summary
    ) -> None:
        self._repo = repo
        self._discovery = discovery
        self._states = state_repo
        self._health = health_repo
        self._runs = run_repo
        self._tz = tz
        self._vault = vault
        self._tasks = task_repo
        self._captures = capture_repo
        self._efforts = effort_repo
        self._memory = memory
        self._history = history

    # -- the periodic tick (called from the background loop, ~daily) ---------

    def tick(self, user_id: UUID, now: datetime) -> None:
        """Verify everything testable (cheap, deterministic), then let discovery
        propose if it's been quiet for a week. Never raises."""
        try:
            frame = self._frame(user_id, now)
            self._verify_all(user_id, frame, now)
            last = self._repo.last_discovery_at(user_id)
            if last is None or (now - last) >= timedelta(days=_DISCOVERY_EVERY_DAYS):
                # The cursor advances only when discovery genuinely RAN (zero
                # proposals is a fine answer and advances it). A too-young
                # frame or a failed Claude call doesn't — otherwise a new user
                # waits an extra week, and an API outage costs a week.
                if self._discover(user_id, frame):
                    self._repo.mark_discovery_ran(user_id, now)
            self._project(user_id)
        except Exception:
            _log.warning("watcher tick failed", exc_info=True)

    def _frame(self, user_id: UUID, now: datetime) -> dict[date, dict]:
        since_dt = now - timedelta(days=_FRAME_DAYS)
        today = now.astimezone(self._tz).date()
        since_d = today - timedelta(days=_FRAME_DAYS)
        return build_daily_frame(
            user_id,
            states=self._states.list_states_since(user_id, since=since_dt),
            events=self._states.list_events_since(user_id, since=since_dt),
            health_rows=self._health.daily_health_since(user_id, since=since_d),
            runs=self._runs.recent_runs(user_id, limit=400),
            activities=(self._health.activities_since(user_id, since=since_d)
                        if hasattr(self._health, "activities_since") else ()),
            task_events=(self._tasks.events_since(user_id, since=since_dt)
                         if self._tasks is not None else ()),
            tz=self._tz,
            today=today,
        )

    def _theme_counter(self, user_id: UUID, now: datetime):
        if self._memory is None:
            return None
        def count(phrase: str, window_days: int):
            return self._memory.theme_count(
                user_id, phrase, since=now - timedelta(days=window_days))
        return count

    def _verify_all(self, user_id: UUID, frame: dict, now: datetime) -> None:
        counter = self._theme_counter(user_id, now)
        for p in self._repo.all_for(user_id):
            if p["status"] not in ("proposed", "watching", "verified", "adopted"):
                continue
            if not p["test_spec"]:
                continue
            try:
                verified, evidence, stats = verify(frame, p["test_spec"],
                                                   theme_counter=counter)
                if stats.get("error"):
                    # The test COULDN'T RUN (missing index, unknown verb) — that
                    # is not a result. Never overwrite real evidence or demote.
                    _log.warning("watcher: test could not run for %s: %s", p["id"], evidence)
                    continue
                self._repo.set_verification(p["id"], verified=verified,
                                            evidence=evidence, stats=stats)
            except Exception:
                # One bad pattern must not abort everyone else's verification.
                _log.warning("watcher: verification failed for %s", p["id"], exc_info=True)

    def _discover(self, user_id: UUID, frame: dict) -> bool:
        """True when discovery genuinely ran (even proposing zero); False when
        it was skipped (young frame) or the Claude call failed."""
        if len(frame) < 14:
            return False  # a garden this young has nothing to notice yet — stay silent
        existing = [p["hypothesis"] for p in self._repo.all_for(user_id)
                    if p["status"] != "dismissed"]
        dismissed = [p["hypothesis"] for p in self._repo.all_for(user_id)
                     if p["status"] == "dismissed"]
        summary = self._garden_summary(user_id, frame)
        proposals = self._discovery.propose(summary, existing, dismissed)
        if proposals is None:
            return False  # the call failed — try again next tick, not next week
        for hypothesis, test, wanted in proposals:
            # a dismissed pattern is never resurrected, even reworded — the
            # prompt forbids duplicates and this is the deterministic backstop
            if any(hypothesis.lower() == h.lower() for h in existing + dismissed):
                continue
            self._repo.add(user_id, hypothesis, test, wanted)
        return True

    def _garden_summary(self, user_id: UUID, frame: dict[date, dict]) -> str:
        """Everything Trellis knows, compactly — the discovery pass reads ALL of
        it (their call: it sees everything). Numbers in the daily lines; the mind's
        garden (seeds, efforts, captures), the runs as they felt them, and the
        conversation summaries in titles and sentences."""
        sections = [self._daily_lines(frame)]
        for build in (self._focus_lines, self._runs_lines, self._summary_lines):
            try:
                part = build(user_id)
                if part:
                    sections.append(part)
            except Exception:
                _log.warning("watcher garden section failed", exc_info=True)
        return "\n\n".join(sections)

    def _daily_lines(self, frame: dict[date, dict]) -> str:
        lines = ["DAILY (numbers):"]
        for d in sorted(frame.keys()):
            row = frame[d]
            bits = [d.isoformat()]
            for key in ("energy", "mood", "sleep_hours", "sleep_score", "hrv",
                        "body_battery", "resting_hr", "stress", "cycle_day",
                        "ran_km", "run_avg_hr", "tasks_done"):
                if row.get(key) is not None:
                    val = row[key]
                    bits.append(f"{key}={val:.1f}" if isinstance(val, float) else f"{key}={val}")
            if row.get("phase"):
                bits.append(row["phase"])
            if row.get("ran"):
                bits.append("RAN")
            if row.get("meds"):
                # Shown exactly as verification will match it — a name reshaped
                # for display came back in a test spec and matched no day at all.
                names = "; ".join(row.get("meds_names", ()))
                bits.append(f"meds=[{names}]" if names else "meds")
            if len(bits) > 1:
                lines.append(" ".join(bits))
        return "\n".join(lines)

    def _focus_lines(self, user_id: UUID) -> str:
        """The mind's garden: seeds (curiosities), efforts (what they're building),
        recent captures (what's passing through)."""
        parts: list[str] = []
        if self._tasks is not None:
            open_tasks = self._tasks.list_open(user_id)
            seeds = [t for t in open_tasks if str(getattr(t, "kind", "")) == "seed"]
            todos = [t for t in open_tasks if str(getattr(t, "kind", "")) != "seed"]
            if seeds:
                parts.append("SEEDS (curiosities, no obligation): " +
                             "; ".join(t.title for t in seeds[:20]))
            if todos:
                parts.append(f"OPEN TASKS ({len(todos)}): " +
                             "; ".join(t.title for t in todos[:10]))
        if self._efforts is not None:
            efforts = self._efforts.list_all(user_id)
            if efforts:
                parts.append("EFFORTS (active projects): " + "; ".join(
                    f"{e.title} ({e.intensity})" for e in efforts[:15]))
        if self._captures is not None:
            captures = self._captures.list_recent(user_id, limit=30)
            lines = [f"  {c.created_at.date().isoformat()} {c.summary or c.raw[:60]}"
                     for c in captures if (c.summary or c.raw)]
            if lines:
                parts.append("RECENT CAPTURES:\n" + "\n".join(lines))
        return "\n".join(parts)

    def _runs_lines(self, user_id: UUID) -> str:
        """Runs as THEY experienced them — the notes carry their annotations
        ('social run', 'loved the intervals')."""
        runs = self._runs.recent_runs(user_id, limit=30)
        if not runs:
            return ""
        lines = ["RUNS (their words in the notes):"]
        for r in runs:
            dist = f" {r.distance_km}km" if r.distance_km is not None else ""
            lines.append(f"  {r.ran_on.isoformat()}{dist}: {r.note}")
        return "\n".join(lines)

    def _summary_lines(self, user_id: UUID) -> str:
        if self._history is None:
            return ""
        parts = []
        for domain in ("focus", "sense", "move"):
            summary = self._history.domain_summary(user_id, domain)
            if summary:
                text, written = summary
                parts.append(f"CONVERSATION ({domain}, up to {written.date().isoformat()}): {text}")
        return "\n".join(parts)

    # -- surfacing ------------------------------------------------------------

    def intelligence_context(self, user_id: UUID, now: datetime) -> str | None:
        """The assembler's intelligence slot: verified offers + adopted context.
        Nothing below evidence ever appears here — silence is a feature."""
        patterns = self._repo.all_for(user_id)
        verified = [p for p in patterns if p["status"] == "verified"]
        adopted = [p for p in patterns if p["status"] == "adopted"]
        if not verified and not adopted:
            return None
        parts = []
        if verified:
            parts.append(
                "Verified but not yet discussed — offer ONE, gently, only when the "
                "moment fits. You are a guide who helps them grow: an observation "
                "with its evidence, connected to what it could feed — an "
                "invitation, never an assignment, never a verdict. Record their "
                "verdict with pattern_response:"
            )
            for p in verified:
                parts.append(f"  [{p['id']}] {p['hypothesis']} — {p['evidence']}")
        if adopted:
            parts.append("Adopted patterns (they confirmed these — let them quietly shape suggestions). "
                         "Associations in their data, not causes:")
            for p in adopted:
                # Never the sentence alone: what the data says NOW rides with it,
                # including when it has stopped agreeing.
                line = f"  {p['hypothesis']}"
                if p.get("evidence"):
                    line += f" — latest data: {p['evidence']}"
                parts.append(line)
        return "[The Watcher — long-window patterns. INFERRED from their data: associations, never causes]\n" + "\n".join(parts)

    def respond(self, user_id: UUID, pattern_id: UUID, verdict: str,
                note: str | None) -> dict | None:
        """Record their verdict and refresh the projected page, if any."""
        row = self._repo.resolve(user_id, pattern_id, verdict, note)
        if row is not None:
            self._project(user_id)
        return row

    def _project(self, user_id: UUID) -> None:
        if self._vault is None:
            return
        try:
            patterns = self._repo.all_for(user_id)
            sections = [
                ("Wondering", "gathering evidence — it stays quiet about these",
                 [p for p in patterns if p["status"] == "proposed"]),
                ("Watching", "your call: keep testing",
                 [p for p in patterns if p["status"] == "watching"]),
                ("Verified", "the numbers hold — it may bring these up in chat",
                 [p for p in patterns if p["status"] == "verified"]),
                ("Adopted", "you confirmed these — they quietly shape suggestions",
                 [p for p in patterns if p["status"] == "adopted"]),
                ("Dismissed", "your call: never again",
                 [p for p in patterns if p["status"] == "dismissed"]),
            ]
            def dates(row: dict) -> str:
                """One compact date trail per item: proposed -> verified -> ruled."""
                bits = []
                for key, label in (("proposed_at", ""), ("verified_at", "verified "),
                                   ("resolved_at", "ruled ")):
                    if row.get(key):
                        bits.append(label + row[key].astimezone(self._tz).strftime("%-d %b"))
                return " → ".join(bits)

            lines: list[str] = []
            for title, subtitle, group in sections:
                if not group:
                    continue
                lines.append(f"## {title}")
                lines.append(f"*{subtitle}*\n")
                for p in group:
                    lines.append(f"**{p['hypothesis']}**")
                    detail = []
                    if p.get("evidence"):
                        detail.append(p["evidence"])
                    if not p.get("test_spec") and p["status"] == "proposed":
                        detail.append("wishes it could test: " + p["wanted_test"]
                                      if p.get("wanted_test") else "no computable check yet")
                    if p.get("resolution_note"):
                        detail.append(f"your note: {p['resolution_note']}")
                    detail.append(dates(p))
                    lines.append("*" + " · ".join(d for d in detail if d) + "*")
                    lines.append("")
            self._vault.watcher_page("\n".join(lines) if lines else
                                     "Nothing yet. The Watcher is quiet until the data says something.\n")
        except Exception:
            _log.warning("watcher projection failed", exc_info=True)


# --- pattern_response tool ---------------------------------------------------

PATTERN_RESPONSE_TOOL: dict = {
    "name": "pattern_response",
    "description": (
        "Record the user's verdict on a Watcher pattern that was offered to them. "
        "Verification proved the numbers; THEY rule on the meaning. adopted = it "
        "may quietly shape suggestions from now on. dismissed = never mention it "
        "again, ever. watching = interesting, keep testing. Get the pattern id "
        "from the [id] in the Watcher context."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "Which pattern: the [id] from the Watcher context when you have "
                    "one, OR a distinctive phrase from the hypothesis in their words "
                    "('meds', 'body battery on run days') — they may be reacting to "
                    "a pattern you can't see in context yet."
                ),
            },
            "verdict": {"type": "string", "enum": ["adopted", "dismissed", "watching"]},
            "note": {"type": "string", "description": "Their reasoning, briefly, if they gave one."},
        },
        "required": ["pattern", "verdict"],
    },
}


def handle_pattern_response(user_id: UUID, input_dict: dict, now: datetime, *,
                            watcher: Watcher) -> str:
    ref = str(input_dict.get("pattern") or input_dict.get("pattern_id") or "").strip()
    verdict = str(input_dict.get("verdict", "")).strip()
    if verdict not in ("adopted", "dismissed", "watching"):
        return refused("verdict must be adopted, dismissed, or watching.")
    if not ref:
        return refused("pattern is required — an id or a phrase from the hypothesis.")
    note = str(input_dict.get("note", "")).strip() or None
    try:
        pid = UUID(ref)
    except ValueError:
        matches = watcher._repo.find_by_words(user_id, ref)
        if not matches:
            return refused(f"No pattern matches {ref!r} — check the Watcher page wording.")
        if len(matches) > 1:
            options = "; ".join(m["hypothesis"][:60] for m in matches[:4])
            return refused(f"{len(matches)} patterns match {ref!r} — which one? ({options})")
        pid = matches[0]["id"]
    row = watcher.respond(user_id, pid, verdict, note)
    if row is None:
        return refused("No pattern with that id.")
    if verdict == "dismissed":
        return done(f"Dismissed — it will never come up again: {row['hypothesis']}",
                    confirm=f"Pattern dismissed: {row['hypothesis']}")
    if verdict == "watching":
        return done(f"Kept under watch — it will keep testing quietly: {row['hypothesis']}",
                    confirm=f"Pattern kept under watch: {row['hypothesis']}")
    return done(f"Adopted — this now quietly shapes suggestions: {row['hypothesis']}",
                confirm=f"Pattern adopted: {row['hypothesis']}")
