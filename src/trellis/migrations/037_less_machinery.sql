-- The held-questions and review tables of the Oct 2026 coaching trial are
-- retired (docs/COACHING.md). What a question was for — remembering across
-- the conversation window — lives in the assessment's "unknown"; what a review
-- was for lives in the why on the next week's card, stored with the week.
-- Only trial data ever reached these tables (the user's confirmation, 14 Oct).
DROP TABLE IF EXISTS coach_questions;
DROP TABLE IF EXISTS coaching_reviews;
