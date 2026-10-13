-- The evidence behind an entry, as the record said it at the time: Python's
-- summary of the activity, health day or goal that `source` names. A source
-- existing is not the same as it supporting the text; with the figures beside
-- the text, anyone can see which. A hypothesis may name its evidence too.
ALTER TABLE athlete_entries ADD COLUMN IF NOT EXISTS evidence TEXT;

-- A training review: what a stretch was meant to do, what happened (Python's
-- count of planned beside recorded), how they found it, what that supports,
-- contradicts or leaves open, and what the coach decided — including nothing.
-- The learning record: a later decision can be traced to the review that
-- shaped it.
CREATE TABLE IF NOT EXISTS coaching_reviews (
    id          UUID PRIMARY KEY,
    user_id     UUID NOT NULL REFERENCES trellis_users(id) ON DELETE CASCADE,
    first_day   DATE NOT NULL,
    last_day    DATE NOT NULL,
    intended    TEXT NOT NULL,            -- what the stretch was for, in the coach's words
    record      TEXT NOT NULL,            -- Python: planned beside recorded, every sport, their words
    experienced TEXT,                     -- how they found it and recovered, as they said
    supports    TEXT,
    contradicts TEXT,
    uncertain   TEXT,
    decision    TEXT NOT NULL,            -- what changes: assessment, strategy, next week — or nothing, and why
    created_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS coaching_reviews_user_time ON coaching_reviews (user_id, last_day DESC);
