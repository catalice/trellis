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
- Personal data lives only in the DB, the vault, and `.env` — all outside git.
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
core_assembler.py    # one turn end to end: routing, context tiers, tool binding
core_config.py
core_history.py
core_main.py         # the ONE place houses are registered and wired — wire() builds the app; main() runs it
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
infra_garmin.py      # Garmin API client, sync, push, connection management
infra_memory.py      # the Trellis-wide meaning index (embed-on-write, recall)
infra_obsidian.py    # vault projection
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

**What it owns:**
- Weekly training plans and sessions (`move_update`, `move_get`)
- The athlete record, the questions, the assessment and the reviews (`move_update what=athlete|question|assessment|review`, `move_get athlete|decisions`)
- Garmin activities: push workouts to watch, read recent workouts, on-demand sync
- Coaching judgment: what kind of week, how much load — Claude's, never hardcoded

**The logbook (migration 017):** the watch's record IS the record. There is no
separate runs table — `garmin_activities` holds every sport, and the user's words
live in its `user_note` column (`move_update what='workout'` appends there). Sync's upsert
never names that column, so a resync structurally cannot touch their words. Runs
are a filtered view (`recent_runs`) for baseline math; reviews read every sport
(`recent_workouts`).

**Reading the logbook**
- By date, as far back as the record goes. "The latest N" never reaches a date.
- A stretch is `since` / `until`. One workout is `date`, plus `sport` if the day holds several. Same names in every house.
- One lookup finds a workout by date: `MoveService._workout_on`. Never guessed.
- A field a read doesn't take is refused by name.
- Days are cut on the user's clock, in the repository.

**Figures**
- Python does the sums: per sport, per week, over every workout in the stretch.
- A missing reading is unknown, never zero.
- Part weeks say so. Empty weeks are named.
- Three sets, never blended: whole session, moving, phases.
- Whole session = recorded time. Walks in, paused time out.
- Every recorded type is shown, however short.
- Nothing says which figure to judge by.

**A change to the week is their decision (migration 032).** Nothing is read
from their words — two attempts at that were each broken in review. Every
`move_update what=plan` is HELD as a proposal; the model has no way to store a
week. The proposal goes to them as its own message, rendered from the record,
with Store this / Change it buttons (`PlanDecisions` — the seam any front end
uses: `waiting`, `delivered`, `decide`). Only their press stores it: that record,
that revision, once — the plan write and the proposal's resolution are ONE
transaction — on the action log like any change; when nothing ran, the buttons
stay. In a turn that proposes, the model's prose is NOT sent
(`core_actions.OnlyVersion`): prose beside a proposal can't be checked against
it, so they get a fixed line, what else was done (from the record), and the
proposal. A filter on wording was tried first and ordinary phrasing beat it. An unanswered proposal stays in
Move context and the snapshot. Cost, accepted for the trial: a change they
dictate also takes one press.

**What it reads cross-cutting (never owns):**
- Goals — from Focus's goals table, filtered by training label
- Health/readiness — from Sense, to factor into planning

Garmin sync runs two ways: automatically in the background daily, and via the `sync_garmin` tool when Claude judges data is stale for the question at hand.

**Their words, before the watch catches up (migration 033)**
- A note for a workout not yet synced is kept at once, awaiting it.
- Attached when ONE activity fits: that day, that sport if named, started before they spoke.
- Several fit: it waits, and they are asked. Never guessed.

**What was agreed**
- A `direction`: what, why, when to look again. Sent the turn they settle, unasked.
- Its own record and its own buttons (migration 034). A week waiting is not touched by it.
- Only their press makes it agreed. The day is Python's.
- The reply is sent beside it (`core_actions.Beside`). A week still replaces the reply.
- The card is what is approved. The prose beside it is not checked against it.
- Agreed, proposed and said are told apart in context.
- It rides every turn, not only Move's.
- Not guaranteed: a model can still promise and record nothing. Measured in the evaluations.

**The athlete record (migration 035)**
- One thing per entry. How it is known is on the row: `said` (their words, Python-dated),
  `read` (names a held record — activity / health day / goal — checked, or refused),
  `hypothesis` (the coach's reading; stays one), `unknown` (the old baseline, carried over).
- The model cannot label something `recorded`. A read without a record is refused and named a hypothesis.
- Never edited in place. A correction is a new entry that supersedes, with why. Retired with why.
- A press on a week or a direction changes nothing here. Tested.
- Live entries ride Move context (a cut of 20); `move_get athlete` is the whole record, chain and all.
- Projected to Training/Plan.md under "Athlete".

**What the coach still needs to know**
- `coach_questions`: need, why it would change a decision, open / asked / answered / deferred / dropped.
- The model decides the questions and reads the answers. Python remembers where each stands,
  so a gap is not re-opened once the conversation window closes.
- Answering creates the `said` entry in the same call. Deferred needs a day; due ones resurface.
- Not a questionnaire: coaching does not wait on every gap.

**Why, on the card**
- A week proposal needs its reasoning (under 80 words); refused without. It is rendered on the card
  above the sessions and stored with the week on their press.
- The sessions are the prescription; the reasoning is why. Nothing checks one against the other.
  A reasoning that names a figure the sessions don't carry is the shape of a contradiction —
  measured in the evaluations, not enforced.
- A direction is a strategy: what, why it fits them and the goal, emphasis, reconsider-if, revisit.
- A strategy's numbers are Python's to count (13 Oct): the time left to each dated goal rides Move
  context; a direction may carry a `progression` (from, to, step per week, the goal it is for,
  rebuild weeks before growth, taper weeks at the end). Python counts its weeks against the growth
  window of THAT goal — named, or the only dated one — and refuses one that doesn't fit. Rebuild or
  taper not stated, or the goal unclear: the count rides the card as a count, never as a fit.
- `assessment` is a session type. Whether one is needed, what it would show: the model's call.
- What a press stores is what its card showed: a direction card stores the direction alone.
- Answering a question and resolving it is one transaction; the same answer again is a no-op;
  a different answer supersedes the first, with why.

**The assessment, the review, the decisions (migration 036)**
- The assessment is the coach's current reading: capability, what limits progress, why the approach
  fits, what is unknown. `move_update what=assessment`; lives at `plan["assessment"]`, dated by Python,
  revisable without a press (it is a reading, not an agreement). Its evidence is named and Python keeps
  what each record said beside it — existence is checked, support is for the reader to see.
- An athlete entry's `source` (read: required; hypothesis: welcome) is summarised by Python into `evidence`.
- A review (`move_update what=review`, table `coaching_reviews`): what a stretch was for, how they found
  it, what it supports / contradicts / leaves open, what was decided. What HAPPENED is Python's record —
  planned beside recorded, every sport, their words — attached at write time. Nothing changing is a decision.
- `move_get decisions`: agreed weeks with their reasoning, agreed directions, reviews — newest first.
  Proposed = unanswered, in context. Agreed = their press. Planned = the stored week. Done = history.
- An agreed revisit date is a scheduled review: their press sets a `check_in` reminder that morning
  (09:00 their clock) through the reminder machinery; a new direction cancels the old one. No machinery
  wired, or the date past: nothing is set and the record says so. The card says what the press will do.
- A source cited on a direction was read this turn (`web_search read=`), or it is refused — the action
  log is the witness. Only what was read is cited.
- What was kept, held or scheduled is said by the record: a `done(..., confirm=)` line is sent beside
  the reply as `✓ …` (`core_actions.confirmed_lines`). Beside a decision the record already speaks.
- A claim the record does not hold is DENIED (review of 2ab22d8): `core_actions.unbacked_claims` matches
  the model's own claims of its own actions — a week/direction proposed, a question held, a check-in set,
  something saved — against this turn's succeeded actions, kind for kind (a saved note does not back
  "I proposed the week"). An unbacked claim is treated like a failed action: the draft goes back once to
  be rewritten and "⚠️ Not done: no week or direction was proposed … this turn." is stated last. This is a
  check on the model's words about ITSELF, not a reading of theirs — the law about their words stands.
- A direction's press stores first; the review check-in is cancelled and re-set only after the store
  commits, and the stored direction is then told its id. A failed store leaves the old strategy and its
  review as they were; a failed reschedule leaves the direction knowing no check-in, and the record says so.
- A review's planned sessions come from the approved history: the latest agreed version of each day across
  every approved week (revisions included); a week replaced since is still the week agreed for those days.
- A cited source counts only if `web_search read=` returned its text: the log's own summary says how much
  was reached (full text, abstract only, page text) and that rides the card; NOT READ, a listing, or a
  missing part is not a reached source, whatever the call's status.

**A record is part of the operation (13 Oct, the record-first design)**
- A week beyond a FINISHED stored week is not held until that week is reviewed (`ReviewFirst`): the
  refusal names the exact since/until. A change inside the running week needs none. Missing data and
  uncertainty are honest review entries — a review never requires inventing outcomes.
- A direction is not held until an assessment is kept (`AssessFirst`).
- THE REPLY CONTRACT (14 Oct): a coaching turn's reply comes through the record. When Move is routed
  the turn is not complete until `move_update what=reply` has been called with the explanation and the
  consequential questions (`[]` is valid). The handler holds each question through the question
  service (a standing one is not held twice), and the oracle ships the explanation and the questions
  rendered from their rows ("❓ need / It decides: why"); nothing the model writes before or after is
  sent. A turn that ends in plain text is asked ONCE to come back through the record; if it still
  does not, that text ships with "⚠️ This reply bypassed the record" last — never a silent success.
  `core_actions.ReplyContract`, wired per house in `core_main` (`contracts={"move": …}`). Beside a week
  proposal the explanation is still not sent (the card speaks); the questions are. No phrase detection,
  no forced question, no conversion of assessment unknowns. `what=question asked=true` remains for a
  question asked outside a reply.
- A prerequisite refusal (`refused(..., prerequisite=True)`) is resolved by the same operation
  succeeding later in the turn, whatever else changed in it (the reasoning should change after a
  review); unresolved, it reaches them as "⚠️ Not done" — the coach that does not recover leaves an
  honest turn. Tested through the loop as deployed (`tests/test_continuity_conversations.py`).

**Read from the transcripts as coaching (14 Oct) — what fell short, and what changed**
- The prescription anchored on the latest fortnight, not on what they have done. Python's capability
  marks (longest run, longest lately, biggest week, the last four weeks) now ride the Background, and a
  proposed week carries "Against the record: this week N runs; …" on its card and in the result. A week
  well below the record is visible as one; whether it is right is the coach's to say in the reasoning.
- A review contradicted the assessment and the assessment stood. The review result now names the
  standing reading and asks for it to be revised or defended; context marks an assessment older than the
  latest review. Nothing is revised by Python.
- An answer settled by the record was filed as their words. `move_update what=question status=answered`
  takes `basis=read` + `source`; the entry is `read` with its evidence. Their words stay `said`.
- Evidence could not be cited from a history read: every workout line and run_detail now ends with
  `[activity:<id>]`.
- A refused plan / assessment / review / reply corrected in the same turn no longer reaches them as
  "Not done": one of those per turn, so the later success IS the correction (`core_actions._ONE_PER_TURN`).
  Entries and questions keep the strict rule — a different note saving does not make this one saved.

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

**The tool count must not grow — ideally shrink.** The ceiling is 30; we hold at 18 (13 Oct: the athlete record and held questions rode `move_update what=athlete|question` + `move_get athlete`, zero added, the baseline door closed. move folded 15 Sep — save_training_plan + update_workout → `move_update what=plan|baseline|workout`, the user's call; push_to_watch keeps its name as the act with its own risk. sense_get added 5 Sep — months of cycle history were invisible to the fast mind, which now borrows the Watcher's eyes on demand. Learn born 30 Aug at exactly its funnel-law budget of two. dispatch writes collapsed Focus 30 Aug: create/update x task/goal/reminder/effort folded into focus_add/focus_update. cleanup_session retired 30 Aug — its inbox was focus_get's, its suggestions were the oracle's own judgment wearing a June-era sub-brain, its assign folded into save_to_effort. update_run added 9 Aug, renamed update_workout 30 Aug with the one-logbook restructure — their account of any workout lands on its activity; pattern_response added 9 Aug with the Watcher — the user's verdicts on patterns must persist. Both flagged, both the user's call. complete_task folded into update_task status='done' 12 Aug — the user's call, the shrink direction working). A restructure ADDS ZERO tools — it redistributes. If a change tempts a new tool, flag it and default to NOT adding it. Less is more.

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
- **Move:** training-relevant goals + agreed strategy + why the stored week + the athlete record (a cut) + open questions + what was done lately (weekly sums, marked background)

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

- **One conversational turn per message** (the agentic loop; a button press is decided in Python — no turn at all). Two bounded single-shot guards are the only exceptions, each born from a live failure: the silent-turn NUDGE (empty reply after tools), and the OUTCOME REWRITE (only when an action did not cleanly succeed: the draft goes back once with the record, because a warning appended beside "Done — saved." leaves the person to resolve the contradiction). The rewrite is the model's and is shipped as returned; what is GUARANTEED is the record's own statement, deterministic and last. (The ANSWER CHECK guard was retired 2 Sep 2026 - it began degrading replies; the 29b prevention, the user message re-attached behind every tool round, is the surviving fix.) Never add unbounded extra calls; add tools instead. (Embeddings are not Claude calls — local and cheap.)
- **Minimal pre-loaded context.** The failure mode is loading too much, not too little.
- **Bounded context.** Insights and history enter as summaries. Never pass raw records.
- **Tools as the API surface.** A future UI calls the same tools Telegram does.

---

## Which store is right when they disagree

- **The database is the record.** Everything else is a copy or a view.
- **The search index is rebuilt from it.** One rule per kind decides what is indexed (an open seed, with its current words); `MemoryIndex.reconcile` repairs missing, stale, never-embedded and orphaned rows; `scripts/backfill_embeddings.py` runs it and fails loudly if it can't finish.
- **Trellis's own vault text is rebuilt from it** — tracking pages, tasks, the plan, Brain pages, the marked region of a map. An entry for another day rewrites THAT day and month, not just the current ones.
- **Writing done by hand in the vault is its own authority.** It is never deleted, overwritten or "repaired". Only text that still reads exactly as Trellis wrote it is ever removed.
- **Conversation summaries are narrative, not state.** Each one reads the record it replaces and carries open threads forward; none says what is currently true.
- **Each kind of memory has one home.** Their account of a workout: the activity, or held until it arrives. What was agreed about training: the plan's `direction`, by their press. A circumstance with an end: the life-context log. How to talk to them: preference rows. What was discussed: summaries. What was said, word for word: the turns, read back with `recall since=`.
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
- **max_tokens too low truncates JSON silently.** Always set 16000+ for structured responses (on Sonnet 5, thinking shares the max_tokens cap).
- **Preferences are rows.** One rule, one row, one id (migration 021) — add/list/update/remove individually; a new rule can never touch an old one. They project to Atlas/Brain/Preferences.md, where the user reviews them.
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
- Nightly DB backup: `scripts/backup_db.sh` (launchd, dumps into the vault's `.backups/`)
- Embedding backfill (safe to re-run, bot STOPPED — a write landing mid-run is undone): `docker compose stop trellis`, `uv run python scripts/backfill_embeddings.py`, check exit 0, `docker compose start trellis`
- Tests: `.venv/bin/pytest tests/ -q`
- Whole conversations (`tests/test_planning_conversations.py`): run through `core_main.wire()` — the app as deployed, real database — and judged on what is in the database, not on wording.
- Scenarios (`tests/test_scenarios.py`, `tests/harness.py`): one set, run with a scripted model always, and with the real model when `TRELLIS_EVAL=1` — an evaluation of the model, not a gate on the software. Add a scenario immediately before fixing the fault it shows.
- Coaching conversations (`tests/test_coaching_conversations.py`): six conversations over nine days, the window closing between them, through `wire()`. Scripted always; real model with `TRELLIS_EVAL=1`, report to `TRELLIS_EVAL_REPORT=<path>`. Results and cost in `docs/evaluations/`. Every real run spends money: a small batch, then check.
- The embedding model is baked into the image (Dockerfile) — the bot embeds offline at runtime.
