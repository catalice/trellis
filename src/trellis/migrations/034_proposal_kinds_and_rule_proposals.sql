-- A week and an agreement are different things: each waits for its own answer.
-- One open proposal per person, PER KIND. A new agreement no longer withdraws
-- a week that is waiting, nor a new week an agreement.
ALTER TABLE plan_proposals ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'week'
    CHECK (kind IN ('week', 'direction'));
DROP INDEX IF EXISTS plan_proposals_one_open;
CREATE UNIQUE INDEX IF NOT EXISTS plan_proposals_one_open_per_kind
    ON plan_proposals (user_id, kind) WHERE status = 'open';

-- A change to a standing rule, held until they press. The rule table holds
-- only what they approved: nothing here is read into a conversation.
--   add     rule + domain
--   update  rule_id, rule (new wording), was (the wording it replaces)
--   remove  rule_id, was
CREATE TABLE IF NOT EXISTS preference_proposals (
    id           UUID PRIMARY KEY,
    user_id      UUID NOT NULL REFERENCES trellis_users(id) ON DELETE CASCADE,
    action       TEXT NOT NULL CHECK (action IN ('add', 'update', 'remove')),
    domain       TEXT NOT NULL,
    rule         TEXT,
    rule_id      UUID,
    was          TEXT,
    status       TEXT NOT NULL DEFAULT 'open'
                 CHECK (status IN ('open', 'agreed', 'withdrawn')),
    created_at   TIMESTAMPTZ NOT NULL,
    delivered_at TIMESTAMPTZ,
    resolved_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS preference_proposals_open
    ON preference_proposals (user_id, created_at) WHERE status = 'open';
