# Trellis app: structure and first build

30 Nov 2026

Trellis becomes one app with four houses, two layers and one notebook. The first build is chat, capture and the Learn screen, on a thin API over the backend as it stands today.

This page records the shape agreed in conversation on 30 Nov 2026. Nothing on it is built yet. Where it describes current code, that was read from `catalice/trellis` at commit `1d41aa1`.

## The shape

A house owns its own records and is a distinct way of thinking. A layer reads across the houses.

&#91;embedded content: app structure · 2 cross-house parts, 4 houses, 1 notebook\]

Today reads from every house and stores nothing. Growth is a house the others read. Every note belongs to one house or to none.

| Part | Kind | What it holds | What you do there without chat |
| --- | --- | --- | --- |
| Today | Layer, owns nothing | What is due now from every house: a task, tonight's run, a Learn review | Tick off, snooze, open the item in its house |
| Focus | House | Tasks and reminders | Add, complete, reschedule |
| Health | House (Move and Sense underneath) | Training week and logbook; the tracking log and device readings | Read the week, press a proposed week, log a state |
| Learn | House | Maps, pieces, sources, tests | Place a piece, move "you are here", start a test |
| Growth | House that every other house reads | Goals, seeds, ideas, the Watcher's patterns | Add a goal or seed, answer a pattern |
| Notebook | One store | Notes, each tagged with one house or none | Filter by house, see all, place a general note |
| Brain | Settings | Profile, preferences, what Trellis holds | Edit or remove a line |

- **Today and Growth do the same job at two time scales.** Today looks across the houses at this day; Growth looks across them at direction.
- **Brain dump and check-ins are tools of the whole system,** not of Focus. A brain dump lands in the notebook; a check-in can wake any house.
- **A note has one house or none.** "General" is the notes with no house. A note that touches two houses links to a note in the other.
- **A seed can grow** into a goal (Growth), a task (Focus) or a thread (Learn).
- **Navigation:** Today is the home screen; Focus, Health, Learn and Growth are the four sections; Brain sits behind a profile icon; chat and capture are reachable from every screen.

## Rules that carry over

These already hold in Trellis. The app follows them; it adds none.

- **The save rule.** They said it: saved at once, with a ✓ line from the record. Trellis proposed it: a card, stored only by their press.
- **A tap is a save, not a conversation.** Anything done directly in a view is decided in Python with no model turn, like `/task` and a button press today.
- **Views read the record.** A screen shows what the stores hold, never what the chat said.
- **Source in truth.** A kept reference carries its fetched source and how much of it was read.
- **One home per kind of memory.** This is why there is one notebook, not one per house.
- **Navigation does not have to mirror the code.** The app can show Health as one section and Growth as a section before the backend is reorganised.
- **One piece, used for a week, then the next.** Machinery is added when use shows the lack, and judged by the question in `docs/COACHING.md`: how little does it need?

## First two builds: chat, then Learn

Chat and capture are built first, in plain form, and replace Telegram for daily conversation. The Learn screen follows once how Learn works has been designed; the Learn list below is a starting point for that design, not its final shape.

**Chat**

- The same turn Telegram runs today, sent and received through the app.
- At first the reply arrives as one block of text with its ✓ lines inside, as on Telegram. Later the ✓ lines become chips, which needs the turn to return its parts separately. A card renders with its buttons from the start.
- A waiting card stays visible until it is pressed.

**Capture**

- One button on every screen. Text or voice in, saved at once.
- In the first build it does what a brain dump does today. The house tag comes with the notebook change below.

**Learn**

- A list of threads, each with its "you are here".
- One thread opened as a map: regions as groups, pieces inside them, unplaced pieces set apart.
- A piece opened in full, with its source link and how much of the source was read.
- Test history for the thread.
- Direct actions: place an unplaced piece in a region, move "you are here", add a note of your own, start a test (which opens a chat turn on that thread).

**Not in the first build**

- Links between pieces, concepts shared across threads, review scheduling, claim checking. Each is a later piece, chosen after the map has been used.
- Today, Focus, Health, Growth and Brain screens.
- Accounts for other people. One user, the backend on the Mac, reached through a tunnel.

## The API module

The API is a second front door beside Telegram: it carries the same turns, presses and saves, and adds reads for the screens. It holds no logic of its own.

It is a new file in `src/trellis/`, so under the naming law it needs explicit agreement before it exists. Proposed name: `core_api.py`, the same category as `core_telegram.py`.

| The app needs | What exists today | Gap to close |
| --- | --- | --- |
| Send a message, get the turn back | `Assembler.handle_turn` returns one string | Return the reply, the ✓ lines and the card pointer separately. `Oracle._finish` joins them now; the records are on `OracleResult.actions` |
| Show waiting cards and press a button | `core_actions.Decisions`: `waiting`, `delivered`, `decide`. Built as the seam for any front end | None in the logic. The API exposes the three calls |
| Add a task, set a reminder, list and tick them, with no model turn | `QuickWrites`, inside `core_telegram.py`, with offers held in that process | Make it reachable from both front doors. Where it lives is a naming-law question |
| One turn at a time per person | A per-user lock inside the Telegram class | The lock must cover both front doors, or an app message and a Telegram message can interleave |
| Read Learn for the screen | `LearnService.list_threads`, `entries`; `add_entry`, `set_position` | A piece cannot change region after it is placed. One small service and repository method |
| Receive a check-in or reminder | The delivery loop sends through Telegram only | First build: leave delivery on Telegram. Later: the app polls for what is waiting, or push |
| Keep strangers out | `TELEGRAM_ALLOWED_USERS`; empty admits nobody | The same rule for the API: one secret token, none set means nobody gets in |

- **Two of these touch the core:** the separated turn result and the shared lock. Both are small, both need a yes, and both get a test before the app depends on them.
- **Streaming is not needed first.** A turn runs to completion today. The app shows that Trellis is working and renders the finished turn.
- **The app lives in its own repository.** It talks to this API and nothing else. Nothing is extracted from Trellis.

## Backend changes, and what triggers each

No backend reorganisation happens ahead of a screen. Each change below waits for the screen that needs it.

| Change | Waits for | What moves |
| --- | --- | --- |
| The API module, separated turn result, shared lock | Chat in the app | New front door; two small core changes |
| A piece can change region | The Learn screen | One method in the Learn service and repository |
| Links between pieces | A week of using the map | New table; AI-proposed links go through a card and a press |
| Review scheduling | Tests being taken from the map | A due date per piece or concept, set by each test's result |
| One notebook with a house tag | The notebook screen | Captures gain a house; Learn notes and captures read through one store |
| Growth as a house | The Growth screen | Goals, seeds and ideas move out of Focus; the Watcher's patterns surface there |
| Today | The Today screen | A read across houses. Nothing new is stored |
| The app delivers check-ins | Telegram being switched off | Polling or push in place of the Telegram send |

Two small changes run alongside and do not wait for a screen:

- **Tone.** Add "recalled" as a stated basis for a claim, so general knowledge is labelled and a source is fetched when asked, when something is kept, or when it will be acted on.
- **`CLAUDE.md`.** Move the dated history into `docs/` so a coding session reads the rules alone.

## Decisions that are yours

Nothing below is settled. Each one blocks only the step named beside it.

- [ ] Agree the API file by name (`core_api.py` proposed). Blocks: any backend work.
- [ ] Agree the two core changes: the turn returns its parts separately; one turn lock for both front doors. Blocks: chat in the app.
- [ ] Where the quick saves live once two front doors use them. Blocks: capture and direct task actions.
- [ ] How the map is drawn: regions as columns, as clusters on a canvas, or as a tree. Blocks: the Learn screen.
- [ ] Whether the notebook has its own place in the navigation or appears only inside each house. Blocks: the notebook screen.
- [ ] How a general note fades: the 30-day rule captures have now, or something else. Blocks: the notebook screen.
- [ ] Installable web app or native app. A web app is one codebase and no app store. Blocks: starting the app repository.
- [ ] Whether the tone change goes ahead, and its wording. Blocks nothing.

## Order of work

Two tracks run side by side: chat is built while Learn is designed. Learn is built once its design is settled.

1. **Agree the API file by name and one turn lock for both front doors,** then build the small API: send a message, list waiting cards, press a button. A message sent through it must behave exactly as the same message sent through Telegram.
2. **Chat and capture in the app,** in plain form. Use it in place of Telegram for a week. Check-ins still arrive on Telegram.
3. **Design how Learn works,** alongside steps 1 and 2. Flows first, drawn from how Learn is used now; then the screen; then the smallest data change those flows need.
4. **The Learn screen,** with the reads and direct actions its design calls for.
5. **A week of use, then the next Learn piece,** chosen from what you reached for that was not there.
6. **Chat polish:** ✓ lines as chips, check-ins delivered in the app.
7. **Today,** read-only, then with direct ticks.
8. **Focus, Health, Growth, Brain and the notebook,** one at a time, each bringing its backend change with it.
