# Trellis Build Status

**Last updated:** 9 November 2026
**State:** LIVE — in daily use over Telegram since July 2026.

What exists in code now. Working rules: `../CLAUDE.md`. Direction: `DIRECTION.md`. Setup: `SETUP.md`.

## The live system

- **One oracle turn per message** (`core_oracle`): agentic loop, 18 tools always available. A silent turn after tools gets one nudge call.
- **Semantic router** (`infra_router`): local embeddings, houses scored by best-matching room, generic chat goes to the big brain. Routing shapes context only, never tools.
- **Focus** — tasks, seeds, reminders and check-ins, goals, captures, efforts, brain-dump synthesis, web search (web, news, PubMed, scholar, trials). News is this week's and dated: the outlets' own feeds ranked locally by meaning, the Guardian by relevance in the window, and the search provider's news index, merged.
- **Sense** — one tracking log (their words + a facts map; a new kind is data, not schema), cycle maths, Garmin health with loud staleness marking. No computed readiness score.
- **Move** — running coach (`docs/COACHING.md`): the coach drives, a block and its weeks are proposed as cards and stored by the user's press, the press sends the week's runs to the watch, the watch's activity log is the record. The athlete record and the assessment hold what the coach knows and how it knows it.
- **Garmin** (`infra_garmin`) — python-garminconnect 0.3.x, one session holder in the bot process. Log in once with `trellis-garmin-setup`; the bot refreshes the token and never logs in by itself.
- **Learn** — knowledge maps the user draws; sources fetched, never recalled; retrieval tests.
- **The Watcher** (`core_watcher`) — weekly discovery by Claude, verification in Python, verdicts stored.
- **Memory** — semantic index with `recall`; local embedder baked into the image.
- **Life context** — a short dated log, one line per entry, each lapsing on its own.
- **Preferences** — one rule per row. Global rows load every turn, house rows with their house.
- **Shape control** — what the model writes into always-loaded slots is limited to 10 words by Python; near-repeats are named.
- **History** — the last 24 hours verbatim (capped), plus dated past-tense summaries per house.
- **Computed lines** — countdowns, cycle, and what was logged in the last 30 days come from Python, so they cannot go stale.
- **Telegram** (`core_telegram`) — a door: text and voice in, replies, cards and buttons out. Open when `TELEGRAM_BOT_TOKEN` is set.
- **The app's door** (`core_api`) — a second door, for an app: a message runs the same turn and comes back in its parts (what was said, ✓ lines, what did not happen, cards), with each step told as it happens; a card's button; the conversation read back. Open when `TRELLIS_API_TOKEN` is set. It does not deliver reminders or check-ins yet — those go out through Telegram.
- **Start-up** (`core_main.run`) — opens whichever doors are configured, starts the clock, closes everything in turn. No door owns the running.
- **The clock** (`core_clock`) — what runs whichever door is open: reminders and check-ins, background Garmin sync, the Watcher's tick, one turn at a time per person.
- **Commands** (`core_commands`) — what is done directly with no model turn: `/task`, `/remind`, `/prefs`, `/brain` and the rest, and the reading of times.
- **No second output.** The Obsidian vault projection was retired on 2 Dec 2026 (nobody read it). Every house keeps an optional `projection` seam; the database is the one record, and a front end reads it directly.

## Operations

- Deploy: `docker compose up --build` (postgres + bot — two containers).
- Migrations: `src/trellis/migrations/001–037`, applied on start.
- Nightly DB backup: `scripts/backup_db.sh` → `~/trellis-backups/` (or `TRELLIS_BACKUP_DIR`). On the managed server, the server's own snapshots and daily backup do this.
- Tests: `.venv/bin/pytest tests/ -q`.
- Before a push: `scripts/check_public_hygiene.sh` (also the pre-push hook).


## Since September

- `RELIABILITY_PLAN.md` ran to completion (stages 1–6 deployed 20–21 Sep 2026); this queue is live again.
- October went to coaching (`docs/COACHING.md`): less machinery, the block, click-go to the watch, real-model evaluations in `docs/evaluations/`.
- 9 Nov 2026: Garmin moved to python-garminconnect 0.3.x and the health-worker container was folded into the bot; news search rebuilt (see Focus above). Hosting off the laptop was researched and pinned.

Open from live use, ahead of the queue below: a review of what each turn pulls into context (and a way to see it); a plainer name for the athlete record; efforts have no done state; a second model provider behind `core_main.build_model`; whether Learn recycles toward news and the "how we got here" map; the profile cannot be edited after onboarding.

## Queued next (agreed 30 Aug 2026)

Builds, in order:
1. Document ingestion — chunking (heading-aware + sentence boundaries), PDF/text
   extract, chunk identity in the memory index, Telegram file handler; pieces land
   on Learn maps. Needs an awake spec (migration design).
2. News, layer two — the user's own RSS source list (stored as preference, read
   directly — no aggregator service), "brief me" onto map scaffolding, Guardian
   full-text ingest.
3. Two-channel Watcher — imported-from-literature hypotheses, provenance-labeled
   ("discovered" vs "imported"), same Python verification. First: verify the
   planting write-path exists at all.
4. Watcher-proposed trackable kinds — recurring words in their notes become
   proposed tracking kinds; their yes mints the kind. Extend daily frames to
   correlate any kind by name.
5. Global tool fold — at trigger (clean dispatch-write logs); the
   context/preferences meta pair rides the same review.
6. From-scratch setup test — follow SETUP.md LITERALLY on a clean environment
   (the doc is the test script; every divergence fixes the doc or the code),
   ending with onboarding building a Trellis for whoever showed up.

Standing doc rule (4 Sep): the public docs speak to STRANGERS.
README/SETUP/BUILD_STATUS carry no insider shorthand - every release that
changes behaviour updates them in plain words, same discipline as tests.

## Live watch (constitution trim, 20 Sep 2026)

Not faults. Signs to watch for in live use:
- Streaks, clock-time schedules or option menus return → the design laws carry less weight as preference rows.
- A search on every passing health remark → the "fetch a source" line is too broad.
- A tool call made, the question left unanswered → the merged Listening lines.

Small, awaiting a yes: Watcher in-chat evidence labeled as historical examples
(the hallucinated-effort fix); NYT news
source if wanted.
