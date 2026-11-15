-- A fresh start (the user's ask, 15 Nov 2026): /fresh records the moment, and
-- the verbatim conversation window opens there instead of 48 hours back.
-- Nothing is deleted — the turns stay for recall and for the summaries; the
-- model simply stops reading the chat before the cut. One row per user: the
-- latest cut is the one that counts.
CREATE TABLE IF NOT EXISTS conversation_cuts (
    user_id UUID PRIMARY KEY,
    cut_at  TIMESTAMPTZ NOT NULL
);
