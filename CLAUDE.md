# CLAUDE.md — Working rules for Trellis

Read this before touching anything. These rules exist because we learned them the hard way.

---

## What Trellis is

Trellis is a second brain. Not a coaching bot. Not a task manager. A persistent external mind that holds what the user's brain can't — ideas, tasks, goals, things worth remembering — and synthesises it into something useful.

**The shape: a big brain with houses.**

- **The big brain** is the orchestrator plus the core — always on, every turn. It holds who the user is (profile), what's live in their life (current context), and the snapshots. Generic chat and anything that isn't clearly about a specialist area lands here, by design. There is never a "routing failure" — worst case you're home in the big brain.
- **Houses** are specialist domains that light up only when a message means them:
  - **Move** — the running coach. The DOING side of the body: plans, workouts, races, Garmin push.
  - **Sense** — health and wellbeing tracking. The MONITORING side: mood, energy, meds, cycle, sleep, HRV, readiness. Owns the Garmin health data.
  - **Focus** — executive function. The recording side: tasks, reminders, ideas, brain dumps, goals, efforts.
  - **Learn** — deliberate understanding. Knowledge maps the user draws, built bottom-up; sources fetched, never recalled.
- **Rooms** are the phrases inside each house that describe what it handles ("shopping lists", "recovery and readiness", "intervals and long runs"). The router matches messages against rooms, not house names. Growing a house = adding a room to its list.

The axis between Move and Sense is doing vs monitoring, NOT physical vs mental — that's why aches live in Sense.

Full direction: `docs/DIRECTION.md`.

---

## The one rule that matters most

**Ask before building.** If the user didn't explicitly ask for a feature, don't build it.
Explaining a problem is not a request to solve it. Confirming something works is not a request to extend it.
When in doubt: say what you'd do and ask first.

---

## Build public — the repo is machinery, the person lives in the brain

This repo is public. Everything in it must be buildable, readable, and usable by a
stranger — which is only possible because of a hard line (the user's design, Aug 2026):

**Anything we build should be public. Nothing personal is ever hardcoded.**
Medication names, employers, cities, friends' names, gendered pronouns for the user,
life events — none of it belongs in code, prompts, tool descriptions, tests, or docs.
The person is not in the repo: the person lives in the Trellis brain — profile,
preferences, memory, tracking, vault — **built by the user, with use.** Onboarding
exists so Trellis meets a stranger fresh; preferences exist so it learns how to talk
to them; the memory index exists so it learns what matters to them. If a feature
seems to need personal knowledge, it must LEARN it at runtime, never ship it.

Corollaries:
- Prompts and tool text say "the user / they / their" — never a name, never a gender.
- Examples in prompts and tests are generic ("confirm the electrician is coming"),
  never real people, meds, or places from anyone's life.
- Personal data lives only in the DB and `.env` — both outside git.
- `scripts/check_public_hygiene.sh` is the mechanical backstop: it greps the tree
  for a personal-marker denylist and the pre-push hook blocks the push if it hits.
  The denylist itself lives in `.hygiene-denylist` (gitignored — the markers ARE
  personal data).
- Before any push that adds prompts, tools, tests, or docs: re-read this section
  and check the change against it. The scrub of Aug 2026 exists because this rule
  didn't — never again.

---

## Source in truth — nothing asserted without one

The user's law (30 Aug 2026): **everything Trellis asserts must trace to a
source** — their data (tracking rows, activity records, stored plans), their
words (captures, notes, annotations), or a citation fetched live and saved.
Never model recall dressed as fact. This is why retrieve-before-assert exists
(read the stored thing before describing it), why the Watcher verifies in
Python before speaking, and why any future knowledge feature (Learn) must
fetch and store its citations — a reference that can't be followed back to
its source doesn't get kept.

**A listing is not a source** (stage 5, Sep 2026). `web_search query=` finds —
titles, links, fragments; `web_search read=` reads the source's own text and
says how much was reached (full text, abstract only, registry record, page
text). The search provider's synthesised answer is never requested. A kept
Learn reference records what was reached (`source_basis`). Context blocks say
what they are — OBSERVED (device), REPORTED (their words), INFERRED (Watcher) —
so a reply can. The Watcher's tests state a direction and can be refuted; a day
with nothing recorded is unknown; medications keep their names.

---

## Routing — how a message reaches a house

Routing is SEMANTIC (meaning, not keywords) and shapes CONTEXT ONLY. Tools are always available regardless of routing — Claude decides what to call from tool descriptions. This is non-negotiable: gating tools by routing caused the model to deny real capabilities.

The mechanism (`infra_router.SemanticRouter`):
1. Each house declares its rooms (`FOCUS_ROOMS` / `SENSE_ROOMS` / `MOVE_ROOMS` in its `*_tool.py`). Rooms are embedded once at startup (local fastembed/bge-small — no network, no key, baked into the Docker image).
2. Per message: one cheap local embedding, then each house scores by its BEST-matching room (max cosine). Best-room, never a blended description — a single door-label vector dilutes sharp signals.
3. The clearly-best house is routed; a second house joins only if within the close margin (ambiguous → load both — Claude self-resolves mid-turn, agentic loop). Below the floor → route EMPTY: the big brain carries the turn.
4. Embedder down → keyword fallback (`core_router.Router`, with focus as default in that degraded mode only). Routing must never take the bot down.

**Guess, don't ask.** When ambiguous, load both candidate houses and proceed. Asking "A or B?" costs 2 turns every time; guessing costs 2 only on a miss. Ask only when genuinely ~50/50 AND a wrong guess is costly/hard to undo (pushing the wrong workout to the watch, deleting something).

**Writing rooms — learned the hard way:**
- Short, concrete, 2+ word phrases. Single words are noise magnets.
- NO time words ("today", "daily", "morning") — they drag in scheduling and greeting messages.
- NO conversational phrasing ("how am I doing") — it attracts all everyday chat.
- NO catch-all claims ("anything else lands here") — the big brain is the catch-all, not a house.
- One question shape can get its own room ('recovery and readiness' AND 'readiness score' both exist — max-over-rooms means each message finds its best magnet).
- Tuning is ADDITIVE: diagnose with the per-room score dump, fix by adding a room, not rewording a sentence.

**The proof harness is the build gate**: `tests/test_semantic_router.py` prints the real score table (`-q -s`) and locks clear cases + generic-chat-routes-empty as permanent regressions. Any room or threshold change must keep it green. A live misroute becomes a one-line room addition plus a battery case.

The router logs the winning room per turn (debug) — misroutes are self-explaining.

---

## Python / Claude boundary

**Python owns:**
- Data persistence (all DB writes)
- Garmin sync and health data
- Structural validation
- Tool execution and side effects
- Anything that must produce the same result every time

**Claude owns:**
- Brain dump synthesis — triage, clean up, surface actions and project seeds
- All running session content (easy run, long run, hard run, social run, mobility)
- Coaching decisions (what kind of week, how much load, what to adjust)
- Interpreting what the user actually needs from a message
- Anything requiring judgment, nuance, or knowledge

**The test:** is this a fact or a judgment? Facts live in Python. Judgments go to Claude.

**Never:** hardcode content in Python. No fixed coaching rules, no templated session blocks, no if/else synthesis logic. Claude generates all of that.

---

## File naming — non-negotiable

Every file in `src/trellis/` must be exactly one of these categories. Flat structure, no nested folders, no exceptions.

```
# Core — runtime infrastructure (the big brain's plumbing)
core_api.py          # the app's door: the same turn and presses as Telegram, handed over as information (a reply in its parts, cards, the conversation) — no logic of its own
core_assembler.py    # one turn end to end: routing, context tiers, tool binding
core_clock.py        # what runs on the clock, whichever door is open: reminders + check-ins, Garmin refresh, Watcher tick, one turn at a time
core_commands.py     # what is done directly, no model turn: the commands (QuickWrites) and the reading of times — any door passes the words in
core_config.py
core_history.py
core_main.py         # the ONE place houses are registered and wired — wire() builds the app; main() runs it: run() opens whichever doors are configured, starts the clock, closes all in turn
core_meta_tool.py    # always-on tools: update_current_context, save_preferences
core_model.py        # the model boundary: what Trellis needs from a model, in its own terms — no provider
core_onboarding.py
core_oracle.py       # the conversation engine: one turn, tools until the model is done — speaks core_model only
core_profile.py      # UserProfile, CurrentContext — global services
core_registry.py     # houses register here: context loader + tools + rooms + signals
core_router.py       # keyword fallback router (degraded mode only)
core_summariser.py
core_telegram.py
core_watcher.py      # the slow mind: discovery (Claude, weekly) + verification (Python) + patterns table

# Infrastructure — data sources and engines, not houses
infra_anthropic.py   # the Anthropic connector — the ONLY module that imports the provider (retries, caching, message shapes)
infra_embeddings.py  # local embedder (fastembed/bge-small) — memory + routing share it
infra_garmin.py      # Garmin (python-garminconnect): one session holder, sync, push, connection management
infra_memory.py      # the Trellis-wide meaning index (embed-on-write, recall)
infra_postgres.py    # DB connection + migrate() only — no repo classes here
infra_router.py      # SemanticRouter — houses scored by best-matching room
infra_search.py      # web search (Tavily)
infra_tracking.py    # synced Garmin health records + sync-run bookkeeping

# Houses — exactly 5 files each
domain_{move|sense|focus|learn}_models.py
domain_{move|sense|focus|learn}_service.py
domain_{move|sense|focus|learn}_claude.py
domain_{move|sense|focus|learn}_repo.py
domain_{move|sense|focus|learn}_tool.py

# Migrations
migrations/001_schema.sql   # base schema (fresh installs)
migrations/00N_*.sql        # numbered additive migrations — never wipe live data to avoid one
```

**If a file doesn't fit one of these patterns, it cannot be created.** Stop, explain why it doesn't fit, and get explicit agreement before writing anything. This rule exists because the codebase grew to 58 files by ignoring it.

---

## House file pattern

Every house follows this structure exactly:

| File | Contents | Rule |
|------|----------|------|
| `*_models.py` | Frozen dataclasses only | No I/O, no imports from other trellis modules |
| `*_service.py` | Business logic | Never talks to Claude or DB directly — delegates |
| `*_claude.py` | All Claude calls | Prompts as module-level constants; methods return typed data or None on failure |
| `*_repo.py` | Storage | Protocol at top, Postgres impl below |
| `*_tool.py` | Tool wiring + context loader + rooms | Schema dict + handler `(user_id, input_dict, now) → str`; context loader factory; `*_ROOMS` + `*_SIGNALS` at the bottom |

---

## The Focus house

Executive function — the recording house.

**What it owns:**
- Brain dumps (raw text in, synthesised + triaged out)
- Ideas (wild, half-formed, philosophical — all valid)
- Tasks and reminders. A reminder has a `kind` (migration 025, the user's design 15 Sep 2026):
  `remind` posts the label back verbatim, no model; `check_in` wakes the oracle at that
  time — the label is Trellis's own instruction, it runs an ordinary turn and speaks
  first. What a check-in covers and when is NEVER coded; the user words the reminder.
- Goals (a goal is just a goal — the user's call, 10 Sep 2026. `label` is an optional free-text tag they invent; 'race'/'aerobic'/'strength' labels feed the coach by convention, not constraint)
- Captures (links, quotes, references) and Efforts (project pages built up over time)
- Periodic cleanup sessions ("what have I got, let's organise it") — the inbox
  via `focus_get`, effort suggestions from the oracle's own judgment in-turn, and
  filing via `focus_add what='effort_note'` with `capture_id`. No dedicated tool; ignored captures
  age out of the inbox by themselves after 30 days.

**The synthesis pipeline** — the feature that makes this a second brain, not a notes dump:

```
user sends brain dump
       ↓
Claude triages + synthesises (domain_focus_claude.py)
       ↓
Returns: BrainDumpResult
  - type: idea | task | goal | project_seed | question | reference | mixed
  - cleaned_text: coherent version, not garbled
  - action_items: list[str] — anything that implies a to-do
  - effort_hints: list[str] — anything that suggests a larger effort
  - raw preserved alongside
       ↓
Stored in DB. Claude responds with the cleaned version + any actions surfaced.
```

The original dump is always preserved. The synthesis sits alongside it.

**Goals live here.** Move reads training-labelled goals (label: race|aerobic|strength — a naming convention on the free-text label, not an enum) cross-cutting when planning. Focus shows all goals.

---

## The Sense house

Health and wellbeing tracking — the monitoring house (Mind).

**What it owns:**
- Self-reported state: mood, energy, meds, sleep, period/cycle (`log_state`)
- **The ONE tracking log** (migration 020, the user's design): a row = when + their words +
  a FACTS map. A new trackable kind (anxiety, cramps, restless_legs...) is a new key
  — data, never schema. The old state/event shapes are repo-composed VIEWS over the
  log (the logbook pattern); tracked kinds ride Sense context so the model reuses
  names instead of minting synonyms. The Watcher can correlate any kind by name.
- Garmin health data: sleep score, HRV, body battery, resting heart rate — Sense OWNS this; Move borrows it
- Body battery: on demand only (`sense_get days`). Never in context — it is never current.
- The wellbeing snapshot: raw signals with loud staleness marking — there is NO computed readiness score or band; Claude reads the numbers and judges

**Why health lives here and not in Move:** the axis is doing (Move) vs monitoring (Sense). Health data was once mis-filed in the coach — that's why "what's my readiness" mis-routed. Re-homed; don't move it back.

---

## The Move house

The running coach — a lean module (Claude + tools; coaching happens in the turn).
What the coach is FOR, and the test for every line of machinery here, is
`docs/COACHING.md` (14 Oct 2026): the coach drives, the plan exists ahead of
time, their life is the constraint, the trend is told kindly. *How little
machinery does Trellis need to understand you, coach you, and remember what it
learns?*

**What it owns:**
- Weekly training plans and sessions (`move_update`, `move_get`)
- The athlete record (`move_update what=athlete`, `move_get athlete`)
- Garmin activities: push workouts to watch, read recent workouts, on-demand sync
- Coaching judgment: what kind of week, how much load — Claude's, never hardcoded

**The logbook (migration 017):** the watch's record IS the record. There is no
separate runs table — `garmin_activities` holds every sport, and the user's words
live in its `user_note` column (`move_update what='workout'` appends there). Sync's upsert
never names that column, so a resync structurally cannot touch their words. Runs
are a filtered view (`recent_runs`) for baseline math; every sport is read for
the background (`recent_workouts`).

**Reading the logbook**
- By date, as far back as the record goes. "The latest N" never reaches a date.
- A stretch is `since` / `until`. One workout is `date`, plus `sport` if the day holds several. Same names in every house.
- One lookup finds a workout by date: `MoveService._workout_on`. Never guessed.
- A field a read doesn't take is refused by name.
- Days are cut on the user's clock, in the repository.
- Every workout line and run_detail ends with `[activity:<id>]`, so evidence can be cited from a read.

**Figures**
- Python does the sums: per sport, per week, over every workout in the stretch.
- A missing reading is unknown, never zero.
- Part weeks say so. Empty weeks are named.
- Three sets, never blended: whole session, moving, phases.
- Whole session = recorded time. Walks in, paused time out.
- Every recorded type is shown, however short.
- Nothing says which figure to judge by.
- Capability marks (longest run, longest lately, biggest week, the last four weeks) ride the Background,
  and a proposed week carries "Against the record: …" on its card. A week well below the record is
  visible as one; whether it is right is the coach's to say in the reasoning.
- How far back the weeks in context reach is Python's (`MoveService._weeks_window`): the last 8 whole
  weeks. Born of run 1 of the less-machinery evaluation: the wake-up read seven days and called two
  runs "solid". The days, the kind planned beside what was done, reach 14 days (`_days_window`) — a
  week is built from SESSIONS, not totals (15 Nov 2026: the coach saw three weeks of kilometres and a
  fortnight of sessions and proposed intervals blind to the last four). The gap carries the last four
  weeks per kind of run, and the build to their last race.

**A change to the week is their decision (migration 032).** Nothing is read
from their words — two attempts at that were each broken in review. Every
`move_update what=plan` is HELD as a proposal; the model has no way to store a
week. The proposal goes to them as its own message, rendered from the record,
with Store this / Change it buttons (`PlanDecisions` — the seam any front end
uses: `waiting`, `delivered`, `decide`). Only their press stores it: that record,
that revision, once — the plan write and the proposal's resolution are ONE
transaction — on the action log like any change; when nothing ran, the buttons
stay. The reply is sent beside the card, as written, with a fixed line saying
where the record is (`core_actions.Beside`). The card is what is approved; the
prose beside it is not checked against it (a filter on wording was tried and
ordinary phrasing beat it; silencing the prose was tried and read as a form —
`docs/COACHING.md`). An unanswered proposal stays in Move context and the
snapshot. Cost, accepted: a change they dictate also takes one press — the week
is what lands on the watch, so they see it first. **Click go:** the press sends
the week's RUNS to the watch in the same press (`MoveService.push_week_to_watch`)
— runs only (strength is their trainer's), days from today on, each the simplest
run Python can stand behind (`run_spec`: timed or measured when the detail names
exactly one figure, open otherwise; the detail rides as the note). Structure is
the coach's, through `push_to_watch`. The week is stored whatever the watch says;
a day that could not go is named and the press is recorded as partial.

**What it reads cross-cutting (never owns):**
- Goals — from Focus's goals table, filtered by training label
- Health/readiness — from Sense, to factor into planning
- Who they are and how their life runs — the brain (profile, life context, preferences). Move reads
  the brain; it never grows a second one. An athlete entry that affects the rest of them belongs there.

Garmin sync runs two ways: automatically in the background daily, and via the `sync_garmin` tool when Claude judges data is stale for the question at hand.

**Their words, before the watch catches up (migration 033)**
- A note for a workout not yet synced is kept at once, awaiting it.
- Attached when ONE activity fits: that day, that sport if named, started before they spoke.
- Several fit: it waits, and they are asked. Never guessed.

**There is no block to agree (22 Nov 2026)**
- The week is the only thing they press. Where it is heading, how the weeks build to the race, the
  taper: the coach's to judge every Sunday from the goal and the record, said in the week's reasoning,
  in words. A `direction` of any shape on `move_update what=plan` is refused by name ("there is no block
  to agree"), a week sent beside one with it.
- Why: three blocks were built here in six weeks — a strategy (`what`/`why`, migration 034), then slots
  with a quality list and a long-run ladder (18 Oct – 15 Nov), then a destination in four numbers
  (22 Nov, for an afternoon). Each was the coach's own writing, pressed by the user, and read back every
  turn; each became the thing it copied. The user: a taper pressed because the coach put it on the card
  is not her decision — "it should COACH". The machinery (progression arithmetic, the ladder, the
  revisit check-in, the cited-source check) went with it.
- A `direction`-kind proposal still open from before renders as "blocks are no longer agreed"; either
  button retires it, nothing is stored. A `direction` in the plan row is left there, read by nothing.
- **The gap** (`MoveService.gap`, `_fmt_gap`) rides every Move turn, recomputed, never stored: weeks to
  the race; where they are now (the last 4 whole weeks — on a Sunday the week just run counts — per
  kind of run: easy / hard / long, told by the watch's name first, then their own words on it, then
  the kind set for that day, else "of no named kind" — never by size: an easy run and intervals can be
  the same length); and their last race on record (a past `race` goal, `FocusService.list_past_races`)
  — the same weeks out from it, and its peak week. The coach was always told WHEN the race was; it had
  never been shown its last build. The gap ends: where they need to be, and the step this week, are
  the coach's to say.
- The weeks in context reach back 8 whole weeks, the days 14: `_weeks_window`, `_days_window`.
- A goal without a date gets one from the coach: achievable, provisional, re-proposed when the record
  says. Guidance, not machinery.
- Not guaranteed: a model can still promise and record nothing. Measured in the evaluations.

**Each week builds on the last (22 Nov 2026, late — `MoveService.build_check`)**
- Every proposed week is set against LAST WEEK'S RUNG, per kind of run, by Python, before the card: the
  week's total (km, each session added up from its steps; a timed step without a pace borrows last week's
  pace for its kind and the figure is marked ≈), the long run, and the hard session (minutes at effort,
  both sides, when the agreed week names them or the laps are held; else the whole session). The line rides
  the card and the tool result.
- **The rung is the week they agreed, or what they ran where that was more** (`_rung`, 23 Nov 2026, the
  user's: "why not on proposed, and if I didn't run it, it asks why?"). A week lost to a full diary is not a
  lower rung: the card says "(16 – 22 Nov, agreed; ran 20 of 30.2km — Tue easy, Thu tempo not run)" and the
  coach asks before it proposes; coming back smaller is an ease, written and pressed. Ran more than agreed:
  the run counts. No agreed week for those dates: the record alone, "(…, done)". The cap and the built
  weeks behind a deload read the record only.
- Passes: **builds** (week +8% AND the long run +1 km or the hard work +3 min, nothing dropping — "any one" at
  5% was the rule for one card, 23 Nov 2026: +3%, +1 km, the same tempo; a floor alone is a target, and the
  coach lands just over it, so the floor is the step), **at the cap** (a 50 km
  week done and a 21 km long run on record: holding counts), **taper** (under 3 weeks to a dated race).
  Nothing run last week: nothing to build on, passes.
- Everything else asks: a hold or an ease is refused unless `eases` says why, to them; a `deload` needs
  three built weeks behind it on the record and a reason saying what it is around. The card says
  HOLDS / EASES OFF / DELOAD, because: …, and Store this is their yes. A refusal goes back to the coach
  in the same turn: it looks again.
- The numbers are the user's (constants at the top of the service, from the goal's arithmetic — not
  from an old block): `BUILD_WEEK_PCT`, `BUILD_LONG_KM`, `BUILD_HARD_MIN`, `CAP_WEEK_KM`, `CAP_LONG_KM`,
  `TAPER_WEEKS`, `DELOAD_AFTER_BUILDS`. Born of three cards in one evening that eased off on the coach's
  own judgement with nothing left of its own to copy; "push and build" in the guidance did not outweigh
  the model's caution. Checks size, not quality.

**The athlete record (migration 035)**
- One thing per entry. How it is known is on the row: `said` (their words, Python-dated),
  `read` (names a held record — activity / health day / goal — checked, or refused),
  `hypothesis` (the coach's reading; stays one), `unknown` (the old baseline, carried over).
- The model cannot label something `recorded`. A read without a record is refused and named a hypothesis.
- An entry's `source` (read: required; hypothesis: welcome) is summarised by Python into `evidence` —
  what the record said at the time, beside the text. Existence is checked; support is for the reader.
- Never edited in place. A correction is a new entry that supersedes, with why. Retired with why.
- A press on a week changes nothing here. Tested.
- Live entries ride Move context (a cut of 20); `move_get athlete` is the whole record, chain and all.
- No word caps: what the coach writes here is the coach's. Only always-loaded slots are shaped by Python.

**The coach's own notes do not ride the planning turn (22 Nov 2026)**
- Retired: the assessment (`what=assessment`, migration 036 — written 15 Oct, never revised, read every
  turn as current; a stored one is left in the row, unread), "why the stored week" in context, the
  bodies of its own unanswered proposals (one line each now: what kind, when, not answered), the
  `move_get decisions` read, and the prescription's wording in the day lines (the kind only — `move_get
  week` has the words for the days still to come). Everything the coach copied, it had copied from itself; everything it
  reasoned, it reasoned from the record. The question that must outlive the window is an athlete
  hypothesis, or asked in prose.

**Why, on the card**
- A week proposal needs its reasoning; refused without. It is rendered on the card above the sessions
  and stored with the week on their press.
- The sessions are the prescription; the reasoning is why. Nothing checks one against the other.
- Last week's reading belongs in the why. The stored week beside the watch record is the data; the why
  is the coach's reading of it. There is no review table.
- `assessment` is a session type. Whether one is needed, what it would show: the model's call.
- What a press stores is what its card showed. Proposed = unanswered, in context. Agreed = their press.
  Planned = the stored week. Done = history.
- `move_get week` (and `plan`, the same) shows days to come in full and days gone by as their kind only;
  `decisions` is gone (22 Nov 2026, the evening: with every note out of context the coach read its last
  six weeks back through these two doors and proposed last week again, pace for pace).

**What the record says, beside the reply**
- What was kept or scheduled is said by the record: a `done(..., confirm=)` line is sent beside the
  reply as `✓ …` (`core_actions.confirmed_lines`). Every immediate save confirms this way.
- A refused plan corrected in the same turn does not reach them as "Not done": one of
  those per turn, so the later success IS the correction (`core_actions._ONE_PER_TURN`). Entries keep
  the strict rule — a different note saving does not make this one saved.
- Retired on this branch, each born from one bad run and together the robotic feel: the reply form
  (`what=reply`), the held-questions table, the review table and the review-before-next-week and
  assess-before-direction refusals, the claim regex, prose silenced beside a week, word-cap refusals;
  and on 22 Nov 2026 the block itself, in every shape it had.
  The record in context and the ✓ lines are the defence that stays. Measured, not assumed.

**Garmin detail**
- Asked for only when Trellis doesn't hold it. Decided in `infra_tracking.detail_is_due`.
- Never fetched: ask. Incomplete: ask again after 30 minutes. Whole: never again.
- The coach is told which state it is reading.
- Cost: later edits in Garmin aren't picked up.

---

## The Learn house

Deliberate understanding — a different cognitive mode from Focus (registered 30 Aug 2026).

**The distinction:** Focus is retrieval and action (closing tabs, not losing things). Learn is synthesis and understanding (building something deliberately). Test: does it need to be *done* or *understood*? Done → Focus. Understood → Learn.

**The shape: a MAP the user draws.** They are the cartographer — they name regions and place pieces; Trellis is the surveyor: checks the map against fetched sources, keeps "you are here" current, and runs retrieval-practice tests FROM their map (conversation, no tools — outcomes land as kind='test' entries). Rooms cover threads/maps, bottom-up explanation, news-onto-scaffolding, cited research, and quizzes — news and research are tempos of understanding, not separate houses. Source-in-truth is enforced in the service: a kind='source' entry without a fetched URL is refused. Collecting isn't climbing: thread health is when they last climbed, never how much is saved. The Watcher never reads map content; learning ACTIVITY is garden-visible like any behavior. Maps project to `Atlas/Maps/<thread>.md`.

---

## Claude call rules

- Prompts are **module-level constants**, never inline strings inside methods
- Every Claude call has a **typed return** — parse the response, return a dataclass or None
- Parse failures **log a warning and return None** — callers handle gracefully, never crash
- `max_tokens` must be set generously for calls that return full JSON (8192+)
- **Guidance lines are short.** One rule, one or two sentences, plain. Long lines burn tokens and blur — if a rule needs a paragraph, it's two rules or it's unclear.
- **The prompt register (applied everywhere 16 Sep 2026).** House guidance = the ROLE in that room + what the data means, nothing else. Tool description = what it does, when to reach for it, the one behaviour that would surprise you — each mechanic stated ONCE, only there. Anything about the person → a preference row (theirs to edit). Tactics and worked examples in a prompt became the ceiling (15 Sep: "the only real slot is Friday") — don't put them back.
- Never call Claude for something Python can calculate deterministically
- **Nothing above the model boundary names a provider** (one exception: summaries try Groq first, directly — kept from before the boundary; its fallback is the connector). Conversation, synthesis, discovery and the summary fallback receive a `core_model.ModelConnector` from `core_main.build_model` — the one place a provider is chosen (`TRELLIS_MODEL_PROVIDER`). A new provider is a connector module plus a branch there.

---

## Service rules

- Services are **thin** — validate input, call repo/claude, return typed data
- No 500-line if/elif chains — one method per action
- Services never talk to Claude directly — that goes through the `*_claude.py` module
- Fallback on Claude failure: **raise**, don't silently return a degraded result

**Services never return strings.** String formatting belongs exclusively in the tool handler.

```python
# Wrong
def get_week_plan(self, user_id) -> str:
    return "No plan found." if not plan else f"This week: ..."

# Right
def get_week_plan(self, user_id) -> WeekPlan | None:
    return self.repo.latest_active(user_id)
```

The tool handler is the only place strings are assembled.

---

## Tool design rules

Two patterns, chosen by risk profile:

| Pattern | When to use | Why |
|---|---|---|
| **Dispatch read** `{house}_get(what: ...)` | All reads | Low-stakes. One tool, clear enum. |
| **Dispatch write** `{house}_add` / `{house}_update` | Create/change verbs repeated across a house's entities | One door per verb (the user's call, 30 Aug — "we can always regress"). Detail lives in PER-FIELD descriptions tagged by entity, never one prose wall. The proven per-entity handlers stay behind the dispatch. log_state was the precedent: a union write that works. |
| **Specific named write** `push_to_watch`, `delete_entry` | Distinct acts and destructive acts | An act with its own risk profile keeps its own name — deletion must never be reachable by enum typo. |

**A tool that changes something declares how it went** (`core_actions`: `done` / `refused` / `failed` / `partial` / `unknown`). A plain string from one is recorded as NOT done — silence is not success. An exception is `unknown`, never `failed`, and never says "try again". Read-only tools (`READ_ONLY_TOOLS` in `core_assembler`) may answer in plain text. `tests/test_truthful_outcomes.py` fails if a write handler returns a bare string.

**All tools are always available** — routing never gates them. The current 18:

- **Always-on / big brain:** `brain_dump`, `recall`, `update_current_context`, `save_preferences`, `pattern_response`
- **Focus:** `focus_get`, `focus_add`, `focus_update`, `delete_entry`, `web_search`
- **Sense:** `log_state`, `sense_get` (reads-are-context was the law until 9 months of data made history invisible — sense_get is the seeing-all door, reusing the Watcher's day-frame view)
- **Learn:** `learn_get`, `learn_add` (dispatch pair; retrieval tests are conversation + one write)
- **Move:** `move_get`, `move_update`, `push_to_watch`, `sync_garmin`

(Onboarding mode additionally wires `save_identity`.)

**The fold ladder (decision recorded 30 Aug 2026, the user's call):** per-entity tools →
per-house verbs (`focus_add`, `learn_add` — where we are) → one global `add`/`get`/
`update`. The last rung is NOT taken yet, deliberately: a global verb unions every
house's fields in one schema, and we fold only on evidence. **Trigger: after ~2
weeks of live dispatch-write use with no wrong-field/wrong-entity errors in the
logs, propose the global fold.** If the middle rung misbehaves instead, fix or
regress it first. Candidate riding the same review: `update_current_context` +
`save_preferences` → one meta pair.

**The tool count must not grow — ideally shrink.** The ceiling is 30; we hold at 18 (13 Oct: the athlete record and the assessment rode `move_update what=athlete|assessment` + `move_get athlete`, zero added, the baseline door closed. move folded 15 Sep — save_training_plan + update_workout → `move_update what=plan|baseline|workout`, the user's call; push_to_watch keeps its name as the act with its own risk. sense_get added 5 Sep — months of cycle history were invisible to the fast mind, which now borrows the Watcher's eyes on demand. Learn born 30 Aug at exactly its funnel-law budget of two. dispatch writes collapsed Focus 30 Aug: create/update x task/goal/reminder/effort folded into focus_add/focus_update. cleanup_session retired 30 Aug — its inbox was focus_get's, its suggestions were the oracle's own judgment wearing a June-era sub-brain, its assign folded into save_to_effort. update_run added 9 Aug, renamed update_workout 30 Aug with the one-logbook restructure — their account of any workout lands on its activity; pattern_response added 9 Aug with the Watcher — the user's verdicts on patterns must persist. Both flagged, both the user's call. complete_task folded into update_task status='done' 12 Aug — the user's call, the shrink direction working). A restructure ADDS ZERO tools — it redistributes. If a change tempts a new tool, flag it and default to NOT adding it. Less is more.

---

## Context strategy

Three tiers. Every piece of data belongs in exactly one.

**The test:**
- Does Claude need the *content* to reason well? → Tier 1
- Does Claude just need to know something exists or how urgent it is? → Tier 2
- Is it detail Claude might need but often won't? → Tier 3

**Tier 1a — The core (big brain, always loaded, every turn):**
- **Profile** — who the user is, physiology, background
- **Life context** — a short dated log (migration 026): one line per entry, their words, Python-dated, each lapsing on its own. Decisions and facts no store holds — never interpretation, never anything a store can compute. `update_current_context` add/remove.
- The core is deliberately minimal. The test for core membership: *needed on EVERY call?* If not → it's a house.

**Tier 1b — House-routed** (loaded when the house lights up):
- **Focus:** active task count + recent ideas summary + active goals
- **Sense:** recent state logs + latest health/readiness detail
- **Move:** training-relevant goals + time left + the gap (where they are, their last build) + the athlete record (a cut) + what was done lately (days by kind, weekly sums, marks) + a week waiting, named

**Tier 2 — Snapshot** (always loaded, existence and urgency only):
```
Today: Monday 2 July
Tasks: 3 overdue, 2 due today
Readiness: sleep 82 (7.4h), HRV 55, RHR 49
Reminders: 1 due at 18:00
```

**Tier 3 — Tool-on-demand:** task content, session details, plan detail, activity history, recall.

The snapshot does not grow. Any new line must pass: *does this tell Claude something exists or how urgent it is?* Cost scales with complexity (the green property): chat = big brain only (cheapest); one house = big brain + that house; multi-house = rare. **Know cheaply, fetch precisely.**

---

## Lean constraints (non-negotiable)

- **One conversational turn per message** (the agentic loop; a button press is decided in Python — no turn at all). Two bounded single-shot guards are the only exceptions, each born from a live failure: the silent-turn NUDGE (empty reply after tools), and the OUTCOME REWRITE (only when an action did not cleanly succeed: the draft goes back once with the record, because a warning appended beside "Done — saved." leaves the person to resolve the contradiction). The rewrite is the model's and is shipped as returned; what is GUARANTEED is the record's own statement, deterministic and last. (The ANSWER CHECK guard was retired 2 Sep 2026 - it began degrading replies; the 29b prevention, the user message re-attached behind every tool round, is the surviving fix.) Never add unbounded extra calls; add tools instead. (Embeddings are not Claude calls — local and cheap.) The tool loop is capped at 8 rounds for a message; a scheduled check-in turn gets `core_clock.CHECK_IN_TOOL_ROUNDS` (16) because a brief reads several sources and files them — only scheduled turns, and the oracle logs how much of the budget each used so the number is set from evidence.
- **A command is a save, not a conversation** (9 Nov 2026, `core_commands.QuickWrites`). `/task <what>` lands on the task repo at once. `/remind [when] <what>` and `/checkin [when] <instruction>` set at once when a time is written (`18:30`, `tomorrow 9`, `in 45m`, `fri 10:00`, `daily`/`weekly` to repeat — a small fixed grammar read by Python, never guessed; anything else offers times as buttons). `/tasks` and `/reminders` show the list with one button a row: Done, Cancel. No model turn — decided in Python like a press on a card; the record then shows in context like any save. `/clear` (15 Nov 2026 as `/fresh`, renamed 23 Nov; the old name still answers) cuts the verbatim window at that moment: the stores are the truth, so a tangled chat is simply no longer read; nothing is deleted and recall still reaches it. `/prefs` and `/pref [house] <rule>` (17 Nov 2026) list and add preference rows: a rule the MODEL proposes needs their press; a rule THEY type is the press — saved at once, ten words like the model's. `/brain [life|move]` (23 Nov 2026) lists what Trellis holds about them and reads back — life lines (every turn) and the coach's memory (every Move turn) — a ✕ each: a life line is removed, a memory is RETIRED with "removed by you, from /brain" (never edited; the chain keeps it). Born of a card whose intervals traced to a 28 Oct entry — half her words, half one week's coaching advice — read back as a standing instruction; trust needs sight. Everything else — brain dumps, anything unprompted, anything that needs reading — gets a turn.
- **Minimal pre-loaded context.** The failure mode is loading too much, not too little.
- **Bounded context.** Insights and history enter as summaries. Never pass raw records.
- **Tools as the API surface.** A future UI calls the same tools Telegram does.

---

## Which store is right when they disagree

- **The database is the record.** Everything else is a copy or a view.
- **The search index is rebuilt from it.** One rule per kind decides what is indexed (an open seed, with its current words); `MemoryIndex.reconcile` repairs missing, stale, never-embedded and orphaned rows; `scripts/backfill_embeddings.py` runs it and fails loudly if it can't finish.
- **There is no second output** (2 Dec 2026). The Obsidian vault projection was retired — nobody read it. Every house keeps its optional `projection` seam (`VaultProjection`, `MapProjection`, the Watcher's page, the Move plan hook); nothing is wired into it. A future view — a web front end, a vault again — plugs in there and is REBUILT from the database, never the other way round. Writing done by hand in any such view is its own authority: never deleted, overwritten or "repaired".
- **Conversation summaries are narrative, not state.** Each one reads the record it replaces and carries open threads forward; none says what is currently true.
- **Each kind of memory has one home.** Their account of a workout: the activity, or held until it arrives. What was agreed about training: the stored week, by their press. A circumstance with an end: the life-context log. How to talk to them: preference rows. What was discussed: summaries. What was said, word for word: the turns, read back with `recall since=`.
- **When one store can't be updated, the result says so** (`core_actions.Erased.uncertain`, a `partial` outcome) — never a clean success the stores can't vouch for.
- **A listing shows fragments and says so; the whole record is read by id** (`focus_get what='capture'`, `learn_get what='entry'`). "Nothing there" is only said about the window that was looked at.

---

## Future UI compatibility

1. **Services return typed data, not strings.** Tool handler converts to string for Claude, REST endpoint converts to JSON. Service is indifferent to both.
2. **Everything through the repo layer.** No ad-hoc SQL in handlers.
3. **Tools have two consumers.** Claude now, UI later. Keep the seam clean.

---

## Things we keep re-learning (don't repeat)

- **Don't build what wasn't asked for.**
- **Content belongs to Claude.** Never hardcode session content, coaching rules, or synthesis logic in Python.
- **The coach copies its own notes.** Every "same" thing in the card of 22 Nov 2026 traced to the
  coach's own earlier writing in context — last week's prescription, a stale assessment, a session list
  it had agreed — never to the record. Three real-model runs: notes out of context, it fetched them by
  tool and copied anyway; notes unreachable, the hard session changed shape; the gap stated in numbers,
  it set an aim and reasoned toward it. The planning turn gets the record and the gap, not the coach's
  memos — and nothing the coach writes ahead is pressed and read back. A fix of the shape "give the
  coach one more of its own notes" is the box — don't.
- **No literal session anywhere the model reads.** A named workout or rep scheme in a prompt, a tool
  description or a schema example becomes the ceiling: "the only real slot is Friday" (15 Sep 2026),
  then three weeks of the 4-minute family after the one worked example was "6x400m" (15 Nov 2026).
  Tool text teaches the GRAMMAR (step kinds, durations, repeats) with placeholders, never a session.
- **max_tokens too low truncates JSON silently.** Always set 16000+ for structured responses (on Sonnet 5, thinking shares the max_tokens cap).
- **Preferences are rows.** One rule, one row, one id (migration 021) — add/list/update/remove individually; a new rule can never touch an old one. The user reviews them with `/prefs`.
- **A rule is theirs to approve (migration 034).** add, update and remove are held. The card shows the wording, where it applies, what it replaces. Only their press makes it a rule. A rule changed since it was proposed is not overwritten. A pending rule is not loaded as a preference; its wording is still in the conversation history, marked unapproved.
- **What decides whether a save needs their press is what the record will DO.** Kept because they said it: saved at once. A standing rule, or an agreement: their press. Every approval goes through one seam (`core_actions.Decisions`).
- **Python shapes what the model writes into always-loaded slots.** Context lines and preference rules: 10 words, refused if longer, never trimmed; a near-repeat is saved and named (`LineGuard`). Narrative memory never states what is currently true — stores and computed lines do; summaries are dated and past-tense.
- **Exactness ≠ permanence.** One exact prescription per session (their preference row, not prompt text — given options they'll overreach or always take the easy one), but every prescription is re-chosen in the weekly review — never carried forward by default. When the review happens is theirs too (the check-in reminder), not the coach's.
- **Don't revert a commit by amending.** Create a new commit.
- **Goals table must be in the reset script.** Causes duplicate goals on re-onboarding.
- **Never gate tools by routing.** Routing shapes context only.
- **Room phrases: no single words, no time words, no chat phrasing, no catch-alls.** See Routing.
- **Design for the actual brain.** Anchors not schedules, dials not switches, experiments not streaks, one-action protocols, they-are-the-study — at runtime these are the user's preference rows, not constitution text (moved 20 Sep 2026: they describe a person, and the person lives in the brain); every feature must be designed so those laws are followable.
- **A piped pytest lies.** `pytest | tail` masks the exit code - twice now a red suite rode a green-looking pipe to deploy. `set -o pipefail` or check the code separately, every time.
- **Clean-audit every stage of a restructure**, not just the end: 0 non-conforming filenames, 0 dead modules, 0 duplicated logic, tests green + entrypoints import, tool count flat.

---

## Deployment

- Runs via Docker Compose: `docker compose up --build`
- `.env` is gitignored — contains live bot token, API key, secrets. Never log or expose.
- DB reset (full wipe): `docker compose down -v && docker compose up --build -d`
- Nightly DB backup: `scripts/backup_db.sh` (cron/launchd, dumps into `~/trellis-backups/` or `TRELLIS_BACKUP_DIR`). On the managed server the server's own snapshots and daily backup do this.
- Embedding backfill (safe to re-run, bot STOPPED — a write landing mid-run is undone): `docker compose stop trellis`, `uv run python scripts/backfill_embeddings.py`, check exit 0, `docker compose start trellis`
- Tests: `.venv/bin/pytest tests/ -q`
- Whole conversations (`tests/test_planning_conversations.py`): run through `core_main.wire()` — the app as deployed, real database — and judged on what is in the database, not on wording.
- Scenarios (`tests/test_scenarios.py`, `tests/harness.py`): one set, run with a scripted model always, and with the real model when `TRELLIS_EVAL=1` — an evaluation of the model, not a gate on the software. Add a scenario immediately before fixing the fault it shows.
- Coaching conversations (`tests/test_coaching_conversations.py`): six conversations over nine days, the window closing between them, through `wire()`. Scripted always; real model with `TRELLIS_EVAL=1`, report to `TRELLIS_EVAL_REPORT=<path>`. Results and cost in `docs/evaluations/`. Every real run spends money: a small batch, then check.
- The embedding model is baked into the image (Dockerfile) — the bot embeds offline at runtime.
