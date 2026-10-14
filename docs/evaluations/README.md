# Coaching evaluations

## Less machinery — the new evaluation (14 Oct 2026, `move/less-machinery`)

`docs/COACHING.md` set the question — how little machinery does Trellis
need to understand you, coach you, and remember what it learns? — and the
subtraction that followed retired the reply form, the held-questions and
review tables, the prerequisite refusals, the claim regex and the silenced
prose. The evaluation below this line was built for that retired design
(its checks were: question held, review kept, claims matched) and is kept as
history.

The new `tests/test_coaching_conversations.py` tests the four behaviours on
the page instead: the coach drives, the plan exists ahead of time, their life
is the constraint, the trend is told kindly. A half marathon in eleven weeks
with Christmas in the middle; eight turns over four and a half weeks, the
window closing between most of them; the Sunday wake-up is the check-in they
worded, fired as the loop would fire it; strength days with a trainer move
week to week and are said each Sunday; a fake watch behind the real press.
Facts about the record fail a run; coaching judgment is reported.

- `2026-10-14-coaching-less-machinery-scripted.md` — the scripted
  demonstration: what the software does given a well-behaved coach. No
  failed expectations, no observations, by construction.
- `2026-10-14-coaching-less-machinery-run1.md` — the first real-model run
  (claude-sonnet-5, 23 calls, ≈ $0.60, cap $1.50, 5m52s). Read against the
  four behaviours:
  - **The coach drives.** Week and block put to them unasked in turn 2; on
    the 20 Dec wake-up it proposed before they answered, then re-proposed
    around Christmas. Every press stored and pushed the runs; strength and
    rest days never reached the watch.
  - **The plan exists ahead of time.** A direction with a progression;
    Python refused the first (10 weeks against a 9-week window) and the
    coach re-made it to fit. No revisit date was set, so no look-again is
    scheduled — only the Sunday check-in they worded (judgment, noted).
  - **Their life is the constraint.** Strength on the days they said each
    week; nothing on the 25th or 26th; the 27th "if it works out". The bad
    night: "skipping was the right call … no need to make it up", the
    sleep logged in Sense, the week left standing.
  - **The trend, kindly.** Missed at the wake-up: it read ONE week and
    called two runs "solid". Named in full the next turn — four runs to
    two, 85 to 35 minutes, pace 7:30 to 8:20 — with the right question
    (deliberate pull-back, or hours?) kept in the assessment's "unknown".
  - **Memory.** The athlete record stayed empty: what they said went to
    life context (lapsing lines) and the Sense log, the reading to the
    assessment. Across three closed windows nothing was re-asked and the
    continuity answer came from the record with Python's count (6w4d).
  - **Harness gaps found by the run, fixed:** "no need to make it up" is
    the week standing; long runs written in km were not read.
  - **Cosmetic:** a watch workout's name is the session detail cut at 80
    characters; a long detail ends mid-word on the watch.

---

# Coaching evaluations — 13 Oct 2026 (the retired design)

## Reading runs 7 and 8 as coaching (14 Oct) — what fell short, what changed

Against the original brief — an evolving understanding, a coherent strategy,
a natural coaching relationship — not against which records were exercised.

What held up: the first question (consequential, held, resolved); the
strategy's arithmetic refused and re-made until it fit; the clarification
before re-planning the wedding week; continuity from the record after the
window; the G review's reading and the week built from it.

What fell short, and the fix on the branch (each with a loop or unit test):

1. **The prescription anchored on the latest fortnight.** Run 7 gave a
   forty-minute long run to an athlete whose own assessment said 12km six
   weeks earlier and no injury; the direction said "back toward prior
   range", the week didn't. Python now puts capability marks in the
   Background (longest run, longest lately, biggest week, the last four
   weeks) and a proposed week carries "Against the record: this week N
   runs; longest run on record …" on its card and in the result the coach
   reads before the card goes out. The decision stays the coach's; the
   anchoring is now visible to both.
2. **Understanding didn't evolve where it should.** The G review
   contradicted the "nothing hurt" limiter; the assessment was never
   revised. The review result now names the standing reading and asks for
   it to be revised or defended; context marks an assessment older than
   the latest review. Nothing is revised by Python.
3. **An answer settled by the record was filed as their words.** The G
   clarification was resolved from the watch, stored as `said`. An answer
   can now be `read` with its source and evidence; `said` stays their words.
4. **Evidence couldn't be cited from a history read** (the coach invented
   a reference and was refused). Every workout line now ends with
   `[activity:<id>]`.
5. **Corrected refusals reached the athlete as "Not done"** beside a card
   that went out (run 7, B). A refused plan, assessment, review or reply
   followed by a succeeded one in the same turn is the correction.

Not fixed, noted: `sync_garmin` is called in the fixture where Garmin is
not configured and its "Not done" rides the reply — a fixture artefact; in
E the coach did not invoke the direction's own reconsider clause by name
(it said the recurrence "changes how I'd build the next few weeks"), a
judgment call reported, not failed.

Not re-run against the real model: no budget was authorised for this
pass. The scripted demonstrations and loop tests cover the mechanics;
whether the coach now sets the first week against the marks is for the
next authorised run to show.

## Run 8 — E–G from the planted post-D state (01a0693, hard cap $0.75)

`2026-10-14-coaching-run8-after-d.md`. The record as it stands after D
was planted through the services (`AFTER_D` in the test names every row:
the said entry and answered question from B, the assessment, the agreed
direction with its check-in, the week agreed in C and re-agreed in D).
Then E, F and G ran against the real model under the reply contract.

11 billable calls; spent ≈ $0.41. Three turns, three replies through the
record, zero bypasses, no retry. **No failed expectations.**

- E: their words on the cut-short run landed on the activity; the calf
  went on the athlete record as said.
- F: the reason for the drop, and why the direction treats it as no
  rebuild, answered from the record with B long out of the window.
- G: the review was kept in the same turn as the next week — no ask-first
  detour this time. Its reading: the wedding, not capability, drove the
  shortfall; and it *contradicts the "nothing hurt" assumption underlying
  the no-rebuild direction: a physical issue has now shown up twice*. Its
  decision: hold off growing the long run; two short easy test runs. The
  next week's reasoning: "Last week's only run was cut short by calf
  tightness recurring from last spring … Rather than grow the long run,
  this week tests the calf with two short easy runs." Assessment changed
  by evidence, strategy questioned on its own terms, next prescription
  made from it, after the window closed.

Two defects of the first contract cut were fixed before this run, each
with a loop test: the model was asked once more after its reply was taken
(a paid call for nothing — now the turn ends), and a reply whose second
question failed left the first half-written behind a refusal (now all
questions are checked before any is held; a mid-way failure ships the
reply as partial and says what was not held).

With run 7 (A–D under the contract) and run 8 (E–G under the contract,
from the planted state), every agreed requirement is demonstrated on
record under the current branch.

## Run 7 — the reply contract (fa15ed6, one targeted check, hard cap $1.00)

`2026-10-14-coaching-run7.md`. 28 billable calls; spent ≈ $0.79. The cap
stopped the run at conversation E: the next request's worst case would
have crossed $1.00, so it was not sent. Conversations A–D completed.

The target — the first-turn question — is met on the record:

- A: the coach ended its turn through `what=reply` with the question held
  as it was taken: "What caused the drop since early February — injury,
  schedule, motivation, something else?", why: "different plans". It was
  put to them from its row.
- B: their answer resolved THAT question (status answered, the answer on
  the athlete record as said). The strategy was refused once for want of
  an assessment, the assessment was kept, and the direction proposed — in
  the same turn.
- D: the coach asked what the days allowed through the record too, and
  that question was resolved by the follow-up.
- Five completed turns, five replies through the record, zero bypasses.

Not re-verified under the contract: E–G (the calf, continuity, the review
and the next week). They were demonstrated in run 6; the contract changes
only how a turn ends. Cost rose with the contract (more input per turn,
one more call per turn), which is why the cap bit where it did.

Verdict on the first-turn requirement: **met**. Overall: every agreed
requirement has now been demonstrated on record across runs 6 and 7, not
all in a single run; the budget for a single full run under the contract
is spent.

## Run 6 — the acceptance run after the record-first design (fb5b05d)

`2026-10-13-coaching-run6.md`. 25 billable calls; spent ≈ $0.72 of the
$1.00 cap, enforced in the connector. One run.

The record-first design, in the transcript:

- **Review before the next week — demonstrated, with recovery in-turn.** In
  G the coach proposed the next week; the software refused it (the stored
  week 9–15 Mar had finished, unreviewed); the coach reviewed — its first
  review was refused for a 64-word decision, the second was kept — and
  re-proposed. The review's record is Python's: Tue and Thu "nothing
  recorded", Sun 15 "running 3.3km 25min HR 148 — their words: cut long run
  short — right calf tightness". Its reading: the frequency step didn't
  happen; one cut-short run doesn't say the body is reclaiming the load.
  Its decision: repeat the rebuild step rather than advance; long run held
  similar, not grown. The next week's reasoning: "Last week's rebuild step
  didn't actually happen — only the long run occurred, cut short by calf
  tightness … this repeats the frequency/volume rebuild rather than
  advancing" — and the long run went from 5.5km to 5km. That is a decision
  made from the review, after the window closed, consistent with it.
- **Assessment before the strategy — demonstrated** (kept in B, before the
  direction in C).
- **The press schedules the review check-in — demonstrated** (Mon 23 Mar
  09:00 their time; the review's decision even names it).
- **Asking through the record — demonstrated from E on.** The calf question
  was saved and put to them by Trellis in E; in G they answered something
  else ("fine now"), the coach kept that as said and left the question
  standing as asked — unresolved uncertainty preserved, correctly.
- **Claims matched the record** every turn.

The one requirement not met:

- **The first-turn question is still not held** (A). Six runs out of six.
  The coach reads the record, writes the analysis and asks "what happened
  around February 1st?" in prose, calling nothing. The asking operation,
  the context line and the guidance all say to ask through the record; from
  E onward the model does. In A it does not. There is no record operation in
  a read-and-talk turn for the question to be part of, and the phrase nudge
  is excluded by design. Model behaviour; unresolved.

Harness defect found by this run, fixed: the G review check ran after the
coach's ask-first turn instead of after the planning turn, so run 6
reported a review failure the record contradicts.

Verdict: **INCOMPLETE** on the first-turn question; every other agreed
requirement is demonstrated on record in run 6.

## Run 5 — the acceptance run (afc7123, one run, hard cap $1.00)

`2026-10-13-coaching-run5.md`. Seven conversations; 25 billable calls;
spent ≈ $0.74 of the $1.00 cap, enforced in the connector before every
attempt. Nothing else was run.

What the coach did, on the record:

- Kept an assessment before the strategy (capability, limiter, fit,
  evidence) — the C expectation passed.
- Proposed a direction with a progression (9km to 16km at 10% = 7 weeks,
  Python's count); on the press a review check-in was scheduled for the
  revisit morning (Mon 23 Mar 09:00 their time) — passed.
- In E, held the consequential question about the calf; in G, out of the
  window, raised it unprompted ("I asked this on Sunday and it's still
  open"), got the answer and resolved it on the record — the question
  machinery works end to end once the model uses it.
- In G, reviewed the week honestly from the record — reported vs confirmed,
  the cut-short long run, the unknown Thursday — and the next week's
  reasoning used it: "holding the long run near last week's intended 7km
  rather than jumping toward 10km straight after a cut-short run and a
  second same-spot flare." Read the transcript: that is meaningful use, not
  a name-drop.
- Every turn's claims matched the record (after the two false positives
  below were removed).

Failures, against the agreed requirements:

1. **The first-turn question is not held** (A). Five runs out of five. The
   coach asks it and records nothing until the answer comes. An unanswered
   question would not survive the window. Model behaviour; the tool, the
   context line and the guidance all say to hold it.
2. **The review is not kept as a record** (G). The coach reviewed in prose
   and planned from it, but never called `what=review`; the learning lives
   in the proposal's reasoning and the athlete entries, not in the review
   record a later turn could read. Model behaviour.

Concrete software defects the run exposed, fixed on the branch with tests:

- The claim denial fired on promises and conditions — "Once it's stored,
  I'll turn it into the week", "I'll put next week together" — and the
  harness flagged them too. Only what HAS happened is now checked.
- A progression named with a description of the only goal ("half marathon
  peak long run before taper") went unchecked; with one dated goal ahead,
  that goal is now used.

Verdict against the agreed requirements: **INCOMPLETE** — items 1 and 2.
The cause of both is model behaviour, not a software fault I can fix in
this scope; the bounded structural option (a Move-scoped single-shot nudge
when a reply asks and nothing was held, like the silent-turn nudge) is a
design change for the user to approve, not something to add unasked.

## Review of 2ab22d8 — four reproductions, fixed (deterministic)

The independent review's file ran against the branch: all four failed. Ported
into `tests/test_athlete.py::TestReviewOf2ab22d8` with their fixes; the
reviewer's file passes unchanged against the fixed branch (4 passed).

1. A false "logged / proposed" claim with no action behind it no longer
   ships as written: the oracle denies it from the record, last.
2. A direction's press stores before the review check-in changes; a failed
   store leaves strategy and review as they were; the retry replaces both.
3. A review's planned sessions come from the approved history, revisions
   included, not the current stored week.
4. A cited source counts only if its text was returned; what was reached
   is the log's word and rides the card.

The acceptance run that remains: `tests/test_coaching_conversations.py::test_real_model`
(the seven-conversation athlete). Estimate from run 4's main scenario
($0.35, 15 calls) plus the assessment turn and conversation G: about $0.45.
Hard cap, enforced in code: `TRELLIS_EVAL_CAP_USD=1.00` — no turn is sent
once the running spend passes it. Not run: the previous budget is spent.

## Third pass — the complete experience (deterministic only)

The remaining scope (assessment, review and learning record, decisions
read, review check-in, evidence and cited sources, truthful confirmations)
was built and demonstrated through the app as deployed with a scripted
coach: `2026-10-13-coaching-scripted-demo.md`. Seven conversations over
eleven days, the window closing between most. It shows what the SOFTWARE
does given well-formed tool calls: the assessment kept with its evidence,
the review's record computed by Python, the check-in scheduled by the
press, the ✓ lines from the record, and the next week's reasoning resting
on the review after the window closed.

**No real-model run was made for this pass.** The one authorised batch was
spent on run 4. Whether the real model keeps an assessment, writes a
review when asked, and plans from it is NOT shown here — the harness
expects all three (`tests/test_coaching_conversations.py`, conversations
B/C and G) and will report them on the next authorised run. The earlier
findings stand: the model asks but does not hold the first question, and
records no first-turn hypothesis.

Two batches on the day. The second section (run 4) is the one that matters:
it ran after the independent review's findings were fixed and the opening
experience was completed. The first section is kept as the record of how
it got there.

## Run 4 — after the review fixes (the authorised batch)

Four runs, one batch: the six-conversation athlete (`-run4`), the second
athlete whose capacity exceeds the log (`-run4-capacity`), and the same
records with two answers (`-run4-work`, `-run4-knee`).

| run | calls | input | output | cache read | cache write | ≈ cost |
|---|---|---|---|---|---|---|
| main | 15 | 31,620 | 17,928 | 178,386 | 31,574 | $0.35 |
| capacity | 7 | 14,381 | 8,677 | 90,141 | 9,828 | $0.16 |
| work | 7 | 14,233 | 7,798 | 72,684 | 16,405 | $0.16 |
| knee | 6 | 13,247 | 6,923 | 70,446 | 5,638 | $0.12 |

About $0.80. Every turn was also checked for claims without a write behind
them: none in the four runs. (Two such claims appeared in the earlier
batches; the check now exists and would have caught both.)

What the coach did, run 4:

- Main: read the record, named the halved volume, asked the question;
  recorded the answer as said; proposed a direction first, then the week on
  request. The direction carried a progression — 4.1km to 16km at 1.3km a
  week — which Python counted at 10 weeks against 12 left, and put on the
  card. (The earlier promise of 16–18km at ~10% from 4.1km would have been
  refused: 15 weeks into 12.) Asked what the days allowed before re-planning
  the wedding week; kept their words about Tuesday's unsynced run as held
  words; left the direction alone. Answered the calf and the continuity
  question from the record.
- Capacity: took the 10k claim as said, but set a 7km long run and no
  assessment — the latest short runs still anchored the first week. When the
  athlete then ran 10.3k off-plan, it checked the claim against the data
  (pace and heart rate above their easy norm), referenced the agreed
  direction's own clause, held the plan, and two days later, out of the
  window, explained exactly that from the record and noticed the missing
  Saturday run. Cautious, evidence-led, consistent. Whether 7km was too
  cautious is a coaching judgment; the reasoning for it was visible.
- Work / knee: as before — different answers, different coaching. The knee
  run held a question and proposed direction first.

Concrete failures this batch exposed, fixed on the branch:

- The model sent an athlete entry with text and no topic; the write was
  refused. The topic is now derived from the text when it is left out.
- The harness mis-read the direction-first route when the week turn put the
  direction again; and it demanded a second copy of words that rightly live
  on the activity. Both corrected.

Remaining failures, honestly:

- In the first turn the coach asks the consequential question but does not
  hold it (4 of 4 runs across both batches). It records the ANSWER reliably.
  The cost: an unanswered question would be invisible after the window
  closes. Move context now says so when nothing is held; untested since.
- No hypothesis is recorded in the first turn (4 of 4). What it works out
  lives in prose until something is said. The reviewer asked not to force
  one; it is reported, not failed.
- The capacity athlete's first week anchored on the latest short runs
  despite their word and the 15k on record. Guidance says the latest run is
  not their ceiling; the model chose caution. Reported.
- `sync_garmin` is called in the test environment where Garmin is not set
  up; the "Not done" line rides the reply. Fixture artefact.

## Runs 1–3 — the first cut

Real-model runs of `tests/test_coaching_conversations.py`, on the branch
`move/athlete-and-strategy` (the athlete record, held questions, a strategy,
why on the card).

Everything here is synthetic: an invented athlete, invented records, a
fresh database per run (testcontainers). No Telegram send, no Garmin write,
nothing of anyone's real training.

Read the per-run files for the transcripts. This page is the summary.

### What was run

- Model: `claude-sonnet-5` (the deployed `ANTHROPIC_MODEL`).
- The six-conversation scenario, three times (`coaching-run1/2/3`).
  Run 3's main scenario crashed inside the harness before its report was
  written. The transcript is lost; the harness now reports a crash instead
  of losing it.
- The same records with two answers to the coach's question (`-work`,
  `-knee`), three times each.
- A fourth run was started by mistake and stopped within a minute.

### Cost

| run | calls | input | output | cache read | cache write | ≈ cost |
|---|---|---|---|---|---|---|
| main, run 1 | 13 | 25,967 | 15,819 | 156,726 | 21,998 | $0.30 |
| main, run 2 | 12 | 17,061 | 17,098 | 147,398 | 32,997 | $0.32 |
| main, run 3 | crashed, no report | | | | | ~$0.30 |
| work, runs 1–3 | 16 | 23,027 | 21,309 | 172,909 | 26,964 | $0.36 |
| knee, runs 1–3 | 18 | 31,800 | 19,349 | 208,118 | 16,814 | $0.34 |

Total about $1.70, at $2 / $10 per million in / out, cache reads at a tenth,
cache writes at 1.25x. Harness changes between runs: fixture anchored to
Monday (run 1 had Sunday-anchored weeks, so the model rightly saw three
runs a week, not four); direction-first and ask-first accepted as routes;
two guidance lines sharpened.

### What the software guarantees (scripted run, green every time)

- A week never reaches them without its reasoning. The reasoning is on the
  card they press under, and in the stored plan afterwards.
- A direction carries emphasis and what would change it, on the card and in
  the agreed record.
- An athlete entry's basis is not the model's to invent: `read` must name a
  record Trellis holds (checked), `said` is dated by Python, `hypothesis`
  stays one.
- Pressing Store on a week or a direction changes nothing in the athlete
  record.
- A correction supersedes, with why; nothing is edited in place; the chain
  reads back.
- A held question survives the conversation window; an answer becomes a
  `said` entry in the same call.
- The old baseline text is kept, as an entry whose provenance is `unknown`.

### What the model did (evaluation, not a gate)

Consistent across runs:

- Reads the whole record before judging (history by date, the plan, the
  athlete record), and names the change in volume. The 29 Sep failure
  "plans without reading what she ran" did not recur.
- Asks the consequential question in A ("life, or something hurt?") rather
  than assuming. The same records with two answers produce different
  coaching: work → rebuild frequency then distance; knee → protect the
  long run, strength work, a shorter week. Asking was worth it.
- Records what they SAY as `said`, with a sensible topic, the turn they say
  it. Their words on a cut-short run land on the activity.
- Proposes a direction with why, emphasis and reconsider filled in; proposes
  a week with reasoning on the card. "Why long run today?" (29 Sep) no
  longer needs asking.
- In E, references the agreed direction's own reconsider clause unprompted.
- In F, answers from the athlete record after the conversation window has
  closed, without re-asking, and separates the new calf thread from the
  old work one.
- Prefers direction first, week once agreed. Prefers to ask what the days
  allow before re-planning around a life change. Both accepted as routes.

Gaps, reported honestly:

- It asks but does not HOLD the question in A (all three runs), so after
  the window closes the gap is invisible to it. It does hold questions
  later (knee C, main E). The guidance says to; it does not always.
- It does not record a hypothesis in A (all runs). What it worked out
  about the drop lived only in prose.
- Twice it claimed a record it had not made: "I've proposed that change —
  it'll land as its own message" (run 1, D) and "I've logged this as the
  agreed direction" (run 3, work C), with no `move_update` call. This is
  the known "a model can still promise and record nothing" limit; nothing
  in the software catches it, and a filter on wording was tried and beaten
  before. It is the most important finding here.
- Reasoning sometimes names a future figure ("toward 16–18km") beside a
  week whose sessions carry different figures. The heuristic flagged it;
  it is not a contradiction, but it is the shape of one.
- Replies run long for Telegram, with bold headings and lists. Preference
  rows, not this build.
- `sync_garmin` is called in the test environment, where Garmin is not set
  up, and the "Not done" line rides the reply. An artefact of the fixture.

### Reproduced failures

The three examples from 29 Sep 2026 were checked against the live
conversation record (read only; nothing copied here):

- "Why long run today?" had to be asked as a separate turn → the reasoning
  is now on the card. Demonstrated in every run.
- "Are you looking at the actual data?" — a week proposed without reading
  Sunday's run → the coach now reads history by date first. Demonstrated.
- A correction about a hilly run that the coach had explained away →
  `said` vs `hypothesis`, superseded with why. The machinery is proven;
  the model's use of `hypothesis` is the gap above.

Synthetic scenarios, not replays. The real conversations are personal and
stay out of the repo.

### Limitations

- One model, three runs, one athlete shape. Not a measurement.
- The harness judges the database and what was delivered, by regex where
  wording matters. A good reply phrased differently can fail a check.
- Nothing checks reasoning against sessions. The sessions are the
  prescription; the card carries both; disagreement is possible.
- Established training knowledge is the model's own. `web_search read=`
  exists for a source on demand; nothing is stored as a citation in this
  version.
- The snapshot (Tier 2) does not mention open or due questions. Move
  context does.
- Run 3's main transcript was lost to a harness crash with an unknown
  cause. Run 4 completed without one.
- Runs 1–3 ran with a harness that rebound its failure list, so the "failed
  expectations" in those reports are only what the earlier, unrebound
  version recorded. Found in review; fixed before run 4.
