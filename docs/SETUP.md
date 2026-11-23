# Setting up your own Trellis

Trellis is a personal second brain you run yourself: a Telegram bot backed by
Postgres, projected into an Obsidian vault, with optional Garmin integration.
One person per instance — it learns *you*, with use.

Nothing personal ships in this repo. Who you are — profile, preferences,
tracking, patterns — is built at runtime, starting with onboarding. See
"Build public" in [CLAUDE.md](../CLAUDE.md) for the principle.

## What you need

- Docker (Compose v2) — on macOS, [colima](https://github.com/abiosoft/colima) works well
- A Telegram bot token — talk to [@BotFather](https://t.me/BotFather), `/newbot`, copy the token
- Your numeric Telegram user id — ask [@userinfobot](https://t.me/userinfobot)
- An Anthropic API key — [console.anthropic.com](https://console.anthropic.com)
- An Obsidian vault folder (any empty folder works; Obsidian itself is optional —
  the vault is plain Markdown)
- Optional: a [Groq](https://console.groq.com) key for voice-note transcription
- Optional: a Garmin account for health/workout integration
- Optional: a [Tavily](https://tavily.com) key for web search

## First run

```bash
cp .env.example .env
```

Fill in `.env`:

| Variable | What it is |
|---|---|
| `TELEGRAM_BOT_TOKEN` | from BotFather |
| `TELEGRAM_ALLOWED_USERS` | your numeric Telegram id. Empty admits nobody — start the bot and send it `/start` to learn your id. Trellis answers in private chats only, never in groups |
| `ANTHROPIC_API_KEY` | your API key |
| `ANTHROPIC_MODEL` | leave the default unless you know why |
| `OBSIDIAN_VAULT` | absolute path to your vault folder on the host |
| `TRELLIS_TIMEZONE` | your IANA timezone, e.g. `Europe/London` |
| `POSTGRES_PASSWORD` | **required** — your own database password, any characters, set **before** the first start. There is no default. The database is only reachable from this machine |
| `TRELLIS_SECRET_KEY` | any long random string — encrypts the stored Garmin token |
| `GROQ_API_KEY` | optional, voice notes |
| `TRELLIS_CHAT_TTL_HOURS` | optional: >0 sweeps Telegram messages older than N hours (the chat matches the bot's verbatim window); 0 keeps chat forever |
| `TAVILY_API_KEY` | optional, web search |
| `GUARDIAN_API_KEY` | optional, one more voice in news searches, and Guardian articles are read in full through it (their pages refuse the extractor) |
| `TRELLIS_NEWS_FEEDS` | optional, your own news feeds (RSS/Atom URLs, comma-separated). Empty uses a default set of world-news feeds from major outlets, read directly with no key |

Generate each secret with `openssl rand -hex 32`. Two values trip people up:
`OBSIDIAN_VAULT` must be an existing folder (the bot refuses to start without
it), and `POSTGRES_PASSWORD` is fixed when the database volume is first created —
changing it later in `.env` does not change the database.

Then:

```bash
docker compose up --build -d
```

The first build takes a few minutes (it bakes the ~130MB embedding model into
the image). Two containers start: `postgres` and `trellis` (the bot).
Migrations apply themselves. Check with `docker compose ps` and
`docker compose logs -f trellis`.

**Don't know your Telegram id yet?** Leave `TELEGRAM_ALLOWED_USERS` empty and
start the stack (the log warns nobody can use the bot). Send the bot `/start`;
it replies with your id. Put it in `.env` and run `docker compose up -d`.
Run that after any `.env` change.

Message your bot on Telegram — it onboards you: who you are, how you talk, what
you want held. Everything it learns lands in the DB and your vault, not in this
repo.

A few commands work without a conversation, instantly and at no model cost:

| Command | What it does |
|---|---|
| `/task buy milk` | stores a task at once |
| `/tasks` | your open tasks, a Done button under each |
| `/remind 18:30 call the dentist` | sets a reminder. Times Trellis reads: `18:30`, `9am`, `tomorrow 9`, `tonight`, `fri 10:00`, `in 45m`, `in 2h`; add `daily` or `weekly` to repeat. No time written: it offers times as buttons |
| `/checkin 07:30 daily brief me on my map` | the same, but when it fires Trellis wakes up and runs the instruction as a conversation turn |
| `/reminders` | everything scheduled, Cancel and Edit under each |
| `/checkins` | the same, check-ins only |
| `/clear` | clear the chat: Trellis stops reading what was said before this point. Nothing is deleted; what's saved stays and recall still reaches it (`/fresh` still works as the old name) |
| `/prefs` | your standing rules for how Trellis talks and works, a ✕ under each; `/prefs move` shows one house's |
| `/pref A good run gets said so first.` | adds a rule, ten words at most; start with `move`, `sense`, `focus` or `learn` to scope it to one house. To change a rule: ✕ the old one, `/pref` the new |
| `/help` | this list, in the chat |

To change a reminder or check-in, send it again with the same first sentence:
the new one replaces the old. Edit hands you the current command to copy.
Everything else you send is a conversation.
## If it doesn't start

| Symptom | Cause |
|---|---|
| `Set POSTGRES_PASSWORD in .env` | it is empty |
| `.env` "required" error | `.env.example` was never copied to `.env` |
| `TELEGRAM_BOT_TOKEN is required` / `ANTHROPIC_API_KEY is required` | empty in `.env` |
| `Obsidian vault does not exist` | `OBSIDIAN_VAULT` points at a missing folder |
| `names more than one person` | more than one id in `TELEGRAM_ALLOWED_USERS` — one person per instance |
| Bot is silent | your id isn't in `TELEGRAM_ALLOWED_USERS`, or you messaged it in a group (private chats only) |
| Password auth failed for `trellis` | `POSTGRES_PASSWORD` changed after the volume existed. Revert it |

## Running outside Docker (development)

Postgres still comes from compose; the bot runs on your machine (needs [uv](https://docs.astral.sh/uv/)).
Stop the `trellis` container first — two bots polling one token fight.

```bash
docker compose up -d postgres
uv sync
uv run trellis
```

## Garmin (optional)

Health data (sleep, HRV, body battery) and workout push need a Garmin
connection. Needs `TRELLIS_SECRET_KEY` set in `.env`. With the stack running:

```bash
docker compose exec trellis trellis-garmin-setup
```

It asks for your Garmin email and password, and an MFA code if your account has
one. You log in **once**: the token is stored encrypted with `TRELLIS_SECRET_KEY`
and the bot keeps it refreshed. The bot never logs in by itself — if Garmin ever
rejects the token, syncing stops and the bot tells you to run this command again.

Run it from home. Garmin's login checks are strictest from datacentre addresses.
If Trellis runs on a server, run the command on your own machine with
`DATABASE_URL` pointing at the server's database (an SSH tunnel does it); the
token lands in the server's database and the server uses it from there.

Upgrading from a version with a `health-worker` container: the old session format
cannot be converted. Run `trellis-garmin-setup` once after the upgrade; until you
do, Garmin reads and pushes refuse with that message and nothing else is affected.
Remove `HEALTH_WORKER_URL` and `HEALTH_WORKER_SECRET` from `.env` — they are unused.

Sync runs automatically every 6 hours; the bot can also sync on demand.

## Day-to-day operations

```bash
docker compose logs -f trellis          # watch the bot
docker compose up --build -d            # deploy after a code change
scripts/backup_db.sh                    # dump the DB into <vault>/.backups/
scripts/restore_db.sh <dump>            # rehearse a restore (scratch DB, nothing live)
docker compose exec trellis python scripts/watcher_tick.py   # force a Watcher tick
docker compose exec trellis python scripts/backfill_vault.py # re-project the vault
.venv/bin/pytest tests/ -q              # run tests (uv sync first)
```

Some tests run against a real Postgres (the deployed pgvector image) and are
skipped when Docker isn't reachable. With Colima, point them at its socket:

```bash
export DOCKER_HOST=unix://$HOME/.colima/default/docker.sock
export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock TESTCONTAINERS_RYUK_DISABLED=true
```

The DB volume is your life data — never `docker compose down -v` casually.

## Backup and restore

`scripts/backup_db.sh` is designed to run nightly (cron/launchd). It reads
`OBSIDIAN_VAULT` from its environment, else from `.env`. A run that fails leaves
every earlier dump untouched; the newest 14 are kept.

The dump lands **inside the vault**, so three things together are a complete
backup, and all three must reach somewhere off this machine:

| What | Why it can't be rebuilt |
|---|---|
| The vault (including `.backups/`) | the database dumps, and anything you wrote in the vault by hand |
| `.env` | `TRELLIS_SECRET_KEY` — without it, stored Garmin sessions can't be decrypted |
| Nothing else | code is in git; generated vault pages are re-projected from the database |

Rehearse a restore now and then — it touches nothing live:

```bash
scripts/restore_db.sh <vault>/.backups/trellis-YYYY-MM-DD.sql.gz
```

It restores into a scratch database, prints what it found, and drops it. To
replace the live database:

```bash
scripts/restore_db.sh <vault>/.backups/trellis-YYYY-MM-DD.sql.gz --live
```

A live restore checks the dump in a staging database first — if it doesn't
import cleanly, nothing live is touched. It then asks you to type `restore`,
stops the bot, swaps the two databases by rename, and starts the bot. The
database it replaced is kept as `trellis_before_restore_<time>` until you drop
it yourself. Afterwards, run `scripts/backfill_vault.py` to re-project the vault.

Only one backup runs at a time: a second one started meanwhile steps aside.

## Contributing / forking

Read [CLAUDE.md](../CLAUDE.md) first — it is the working law of this codebase:
architecture (big brain + houses + rooms), file naming, tool design rules, and
the "Build public" principle. In short: the repo is generic machinery; the
person lives in the data. Nothing personal — names, meds, employers, pronouns —
is ever hardcoded, in code or prompts or tests. `scripts/check_public_hygiene.sh`
enforces a personal-marker denylist as a pre-push hook (see that script's header
to set up your own denylist).
