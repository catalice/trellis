-- The coach's understanding of the athlete, one entry per thing it holds.
-- How each is known is on the row, and the model cannot make it up:
--   said        their words. Dated by Python; the conversation of that day
--               can be read back (recall since=).
--   read        read from a record. source names it (activity:<id>,
--               health:<date>, goal:<id>) and Python checks it exists before
--               the entry is kept. No record, no 'read'.
--   hypothesis  the coach's own interpretation. Stays one until THEY confirm
--               it or evidence replaces it. A plan being stored changes nothing here.
--   unknown     kept from before this table; where it came from was not recorded.
-- An entry is never edited in place: a correction is a new entry that
-- supersedes the old one, with why; what no longer applies is retired, with why.
CREATE TABLE IF NOT EXISTS athlete_entries (
    id          UUID PRIMARY KEY,
    user_id     UUID NOT NULL REFERENCES trellis_users(id) ON DELETE CASCADE,
    basis       TEXT NOT NULL CHECK (basis IN ('said', 'read', 'hypothesis', 'unknown')),
    topic       TEXT NOT NULL,
    text        TEXT NOT NULL,
    source      TEXT,                     -- read: the record it was read from
    noted_on    DATE NOT NULL,            -- the day it was entered, on their clock
    status      TEXT NOT NULL DEFAULT 'live' CHECK (status IN ('live', 'superseded', 'retired')),
    supersedes  UUID REFERENCES athlete_entries(id),
    because     TEXT,                     -- why it was superseded or retired
    created_at  TIMESTAMPTZ NOT NULL,
    resolved_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS athlete_entries_live ON athlete_entries (user_id, noted_on DESC) WHERE status = 'live';

-- The baseline text is kept, as an entry. Who wrote it and from what was never
-- recorded, and that is what the row says.
INSERT INTO athlete_entries (id, user_id, basis, topic, text, noted_on, status, created_at)
SELECT gen_random_uuid(), user_id, 'unknown', 'baseline', baseline,
       (updated_at AT TIME ZONE 'UTC')::date, 'live', updated_at
  FROM training_plan
 WHERE COALESCE(TRIM(baseline), '') <> '';

-- What the coach still needs to know, and why it would change a decision.
-- The model decides the questions and reads the answers; this only remembers
-- which were asked, so a gap is not re-opened every time the conversation
-- window closes.
--   open      not asked yet
--   asked     put to them, no answer yet
--   answered  resolution holds the reading of their answer; entry_id the
--             athlete entry it became
--   deferred  they, or the coach, put it off; until says when to raise it again
--   dropped   no longer matters
CREATE TABLE IF NOT EXISTS coach_questions (
    id          UUID PRIMARY KEY,
    user_id     UUID NOT NULL REFERENCES trellis_users(id) ON DELETE CASCADE,
    need        TEXT NOT NULL,
    why         TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'asked', 'answered', 'deferred', 'dropped')),
    asked_on    DATE,
    until       DATE,
    resolution  TEXT,
    entry_id    UUID REFERENCES athlete_entries(id),
    created_at  TIMESTAMPTZ NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS coach_questions_live ON coach_questions (user_id, created_at)
    WHERE status IN ('open', 'asked', 'deferred');

-- A proposed week carries why it is that week. Rendered on the card, so what
-- they press Store under includes the reasoning — and the sessions, not the
-- reasoning, are the prescription.
ALTER TABLE plan_proposals ADD COLUMN IF NOT EXISTS reasoning TEXT;
