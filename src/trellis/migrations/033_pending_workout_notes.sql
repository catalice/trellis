-- Their account of a workout, said before the watch delivered it.
-- Kept at once. Attached when one activity fits; asked about when several do.
CREATE TABLE IF NOT EXISTS pending_workout_notes (
    id          UUID PRIMARY KEY,
    user_id     UUID NOT NULL REFERENCES trellis_users(id) ON DELETE CASCADE,
    on_date     DATE NOT NULL,
    sport       TEXT,
    words       TEXT NOT NULL,
    said_at     TIMESTAMPTZ NOT NULL,
    activity_id TEXT,                    -- where it was attached
    attached_at TIMESTAMPTZ              -- NULL = still awaiting its activity
);
CREATE INDEX IF NOT EXISTS pending_workout_notes_open
    ON pending_workout_notes (user_id, on_date) WHERE attached_at IS NULL;
