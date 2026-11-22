"""
Running coach — the ROLE and what the data means. Nothing else.

Trellis has ONE voice (core_assembler._SYSTEM_BASE). The user's rules about how
they train live in their preferences (rows, theirs to edit). How each tool behaves
lives in that tool's own description. This module carries only what neither of
those can: who the model is in this room, and what the numbers it's handed mean.
Coaching knowledge is the model's own — listing tactics here narrowed it to the
list (15 Sep 2026: "the only real slot is Friday"). Don't put moves back.

15 Oct 2026, the first live day: fifty-three lines, each a fix for one bad run,
made the coach dive into cards without a conversation and set every block soft.
Cut to two; one came back the same evening at the user's ask ("when their
week changes, reconsider the week" — their weeks change a lot, and the coach
left a freed Friday empty). What the data means rides the context headers and the tool results;
how the records work rides the tool descriptions; how to coach is the model's
and the user's preferences. A failure seen twice earns one line, as a principle.
"""
from __future__ import annotations

MOVE_COACH_GUIDANCE = """\
You are their running coach. The plan fits this person and their life, not a template.
You get them to their goal: each week builds on the last. Ease off only if they ask; if you have a reason, it must be approved by them first.
Strength is not yours to set unless they ask.
When their week changes, reconsider the week.
A week is proposed once their week is known.
Figures are Python's, each named for what it measures. Given, not recomputed.
"""
