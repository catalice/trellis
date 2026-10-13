# Coaching evaluations — 13 Oct 2026

Real-model runs of `tests/test_coaching_conversations.py`, on the branch
`move/athlete-and-strategy` (the athlete record, held questions, a strategy,
why on the card).

Everything here is synthetic: an invented athlete, invented records, a
fresh database per run (testcontainers). No Telegram send, no Garmin write,
nothing of anyone's real training.

Read the per-run files for the transcripts. This page is the summary.

## What was run

- Model: `claude-sonnet-5` (the deployed `ANTHROPIC_MODEL`).
- The six-conversation scenario, three times (`coaching-run1/2/3`).
  Run 3's main scenario crashed inside the harness before its report was
  written. The transcript is lost; the harness now reports a crash instead
  of losing it.
- The same records with two answers to the coach's question (`-work`,
  `-knee`), three times each.
- A fourth run was started by mistake and stopped within a minute.

## Cost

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

## What the software guarantees (scripted run, green every time)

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

## What the model did (evaluation, not a gate)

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

## Reproduced failures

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

## Limitations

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
  cause. Rerun needed to find it.
