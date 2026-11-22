# Coaching — what Move is for, and how little it needs

Agreed 14 Oct 2026, after reading the `move/athlete-and-strategy` branch as coaching.
Built on `move/less-machinery`. The test for every line of it:

> **How little machinery does Trellis need to understand you, coach you, and
> remember what it learns?**

---

## What the coach is for

The user is a person with a life around the running: work, other training they
keep, a body and a mind that run a particular way, goals that are sometimes a
race and sometimes a feeling. The old coach left them driving — why this run,
why these days — until there was no point having it. The coach's job is to
**decide and commit**, with their life as the constraint, so they don't have to
think. Click go and it goes. Like a plan app, but one that knows them.

Four behaviours a person would notice:

1. **The coach drives.** It proposes the week unasked. They press. They speak
   up when they have a view; otherwise they don't have to.
2. **The plan exists ahead of time.** A block to the goal is the skeleton;
   this week is its current slice, filled from what actually happened.
3. **Their life is the constraint, not the interruption.** Fixed sessions,
   work weeks, heat, cycle, energy: planned around by default, moved when life
   moves, never re-asked.
4. **It tells the truth about the trend, kindly.** Going backwards is said
   plainly, and answered with a plan that turns it — the dial is load, the
   goal stays until the arithmetic says otherwise, and then it says so early.

---

## What was learned on the first branch

The coaching judgment became the model's — real. But every shortfall seen in a
real-model run was answered with a Python guard: a reply form, a claim regex,
prerequisite refusals, word caps, prose silenced beside a card. Together they
made the coach speak like a form and end turns in "Not done" clutter — the
robotic feel, reintroduced by the output assembly.

Both big guards were patches over one hole: **the conversation window closes
and the coach's thinking goes with it.** The athlete record is the real fix —
what is known about them, kept outside the window. (The assessment was the
other half, and was retired 22 Nov 2026: written once, never revised, read
every turn as current. The gap in context says the same from the record.)
Once that exists, the question form and the review record are scaffolding
around a hole already filled.

---

## The shape

**Block.** Where the weeks are going, pressed once, revised when life or the
record says. It is the existing *direction*, now a DESTINATION (22 Nov 2026):
the last build week in four numbers (the week's km, an easy run, the hard
session, the long run), the taper, why it fits, the sources it rests on, read
that turn, and the revisit date. Python places the last build week (the race's
week less the taper) and counts the build weeks left. It is NOT a plan of
sessions: the block that scripted thirteen hard sessions and a long-run ladder
was read off week by week, and the easy runs it said nothing about were copied
from the week before for six weeks. Sessions are chosen each week, from the
record and the gap. One thing, one press. Nothing new is stored.

**Week.** Proposed by the coach, unasked, at a time the user sets, from the
block, the record and their life. Pressed. On the press its running sessions
go to the watch. When life moves mid-week — a late night, a trip, a sore
calf — the coach reconsiders the rest of the week, that turn, and proposes
the change; a missed session is not a debt to move. Its "why" carries last
week's reading — *that line is the review*: the stored week beside the watch
record is the data; the why is the coach's reading of it.

**Goal.** A race with a date, or a feeling. A feeling becomes, in
conversation, a milestone the coach proposes with an achievable date, pressed
as the block's end. Behind the arithmetic, the coach proposes a new date on
the next card. A target weeks away is provisional and says what it rests on.
Carrying on after a goal is a maintenance block with a horizon.

**The wake-up.** A check-in reminder in the user's own words: *"Sunday six:
ask what my week holds, then propose."* The coach wakes, asks the one question
worth asking each week, and proposes from the answer. No machinery; the
reminder kind already does this.

**Athlete record.** Kept: one thing per entry, with how it is known (said,
read, hypothesis), superseded never edited. It is the coach's memory of the
runner. The entries that affect the rest of them belong in the brain —
profile and preferences — where every house sees them. Move reads the brain;
it never grows a second one.

**Assessment.** Kept: the coach's standing view — capability, limiter, why the
approach fits, what is unknown. Revised when the record says, not after every
run. "Unknown" entries are where a question lives when it must survive the
window; the coach decides rather than asks whenever it can.

---

## The save rule, every house

Whose idea was it?

- **They said it** — a task, a reminder, a note on a run, a mood, a fact about
  themselves, a change to the week they dictated: **saved at once**. A `✓ …`
  line rendered from the record follows the reply, so the save is visible and
  a wrong one is corrected in the next message.
- **Trellis proposed it** — a week, a block, a date for a goal, a standing
  rule it inferred about them: **their press**. It reaches them as its own
  card, rendered from the record, with buttons. Only the press stores it.

The week is the one exception that always takes a card, even when they
dictated it: it is what goes to the watch, so they see exactly what will land
there before it does.

The model's prose is sent as written beside either. The ✓ line and the card
are Python's; the reply is the coach's.

---

## Kept, gone, added

**Kept:** press-to-store for week and block · athlete record with basis ·
decisions read · capability marks and background · time-to-goal ·
`[activity:<id>]` on history lines · ✓ lines. Retired later (22 Nov 2026): the
assessment, the progression arithmetic and the long-run ladder — replaced by
the destination and the gap (`MoveService.gap`).

**Gone:** the reply contract (`what=reply`) · the held-questions machinery
(`what=question`, `coach_questions`) · the review record and gate
(`what=review`, `coaching_reviews`, `ReviewFirst`) · `AssessFirst` ·
word-cap refusals on coach fields · the claim regex (`unbacked_claims`) ·
prose silenced beside a week (`OnlyVersion` for plans; `Beside` stays).

**Added:** the press on a week pushes its running sessions to the watch.
One line of guidance: the coach proposes the date, the week, the block —
it does not wait to be asked.

---

## What this costs, honestly

Without the guards the coach can again say "saved" when it did not. The
defence that stays is the record itself: ✓ lines beside every reply, the
proposal card rendered from the row, the record in context. A bad turn is a
bad turn, visible as one. Whether that is enough is measured in
`docs/evaluations/`, not assumed.

The memory is a working theory: the stores exist, the continuity tests span a
closed window. Open thread for later: the record's "how is this known" is
something the brain's own memory lacks.

---

## Order of work

1. Write this page. Cut `move/less-machinery`.
2. Subtract: one commit, the "gone" list, with its tests. Scripted suite green.
3. Add the push-on-press and the one guidance line.
4. Measure: `move_update` kinds and fields, schema tokens per turn, Move file
   sizes against `main`.
5. One small real-model run against the four behaviours above. Then decide.

---

## Where it stands (14 Oct 2026, evening)

Steps 1–5 are done on `move/less-machinery`. The first real-model run
(`docs/evaluations/2026-10-14-coaching-less-machinery-run1.md`, ≈ $0.60):
the coach drove, the block fit Python's arithmetic on the second try, their
life shaped every week, the watch got only the runs, nothing was re-asked
across three closed windows. The trend was named one turn late — the
wake-up read seven days and called two runs "solid" — then named in full.
Two things changed after the run: a watch workout's name is now the kind
and its one figure ("Long run 7.7km"), the detail riding as the note; and
the save rule above is now true in every house — each immediate save in
Focus, Sense, Learn and the core sends its ✓ line, not only Move's.

Settled the same evening: how far back the weeks in context reach is
Python's — at least the last eight whole weeks, back to the block's agreed
Monday when that is further, cut at sixteen. The coach cannot read less and
call it the story. Still open, theirs: whether the block should carry a
revisit date by default.

## The first live day (15 Oct 2026) — less is more, one layer down

Three years of Garmin history were imported (a Runalyze export under the
same Garmin ids); the marks went from 9km and 23km weeks to 20km, 45km
weeks and a 178km month, and the coach's first words changed accordingly.
Then the real finding: with fifty-three lines of guidance — each a sensible
fix for one bad run — the coach dove into two cards without a conversation,
asked about a blank week instead of what they wanted, and set every block
soft (three runs, a 16km peak) with the record line showing 20km right
under it. "You drive, don't wait to be asked" beat the intake lines below it.

Cut to two lines — the role, and that figures are Python's — the coach read
the record, said what it saw, asked the four things it could not know (the
gap and health, the aim, real capacity and days, whether strength stays),
noted readiness, and built nothing. What fifty-three lines could not
instruct, two lines and the record produced.

Kept from the day: the record line on the block card as well as the week;
weeks in context reaching back eight or to the block; ✓ lines one per kind;
the "one question, never a menu" preference removed. Open: how turns are
assembled and how the person can see it (before any archive state for
efforts); the "athlete record" wants a plainer name; the profile cannot be
edited after onboarding. A failure seen twice earns one guidance line, as a
principle — never a tactic.

---

## Beyond this page, recorded so it is not lost

**Writes without a turn.** A short, unambiguous save should not cost a model
call: `/task buy milk` saves through the task repo directly; `/reminders`
offers buttons for the time. Brain dumps, anything unprompted and anything
that needs reading stay with the model. Precedent: a button press is already
decided in Python with no turn. Its own small change, after this one, with a
line in CLAUDE.md on when a message gets a model and when it does not.

**Switching the model, and the provider.** The model boundary exists
(`core_model.ModelConnector`; `core_main.build_model` chooses by
`TRELLIS_MODEL_PROVIDER`) and only the Anthropic connector is behind it. To
do: a second connector so the actual provider can be switched, not only the
Claude model id; and a way to change either from the app rather than `.env`.
Model moved to Sonnet 5.5 on 15 Oct 2026 (same price as Sonnet 5).

**Seeing what Trellis holds (pinned 18 Oct 2026).** The coach's memory is a
black box from the phone, and trust needs sight. In order: the vault on the
phone for free (the vault folder in iCloud Drive, the free Obsidian app), then
an audit of what is trash; `/memory` and `/brain` as Python-only Telegram
commands (numbered lists, drop and add) for the person-facing stores; then a
read-only front end scoped by what the audit showed. A view plus a delete is
the control over saving, not a rule about saving less.

**The Learn house, reviewed.** Apps like Deepstash and Kinnu already do the
deliberate-understanding shape well. Two options on the table (14 Oct 2026):
pause Learn, or recycle it toward a news-onto-scaffolding learning thing.
A conversation first, like this one, before anything is built or removed.
