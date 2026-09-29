-- A week and an agreement are different things: each waits for its own answer.
-- One open proposal per person, PER KIND. A new agreement no longer withdraws
-- a week that is waiting, nor a new week an agreement.
ALTER TABLE plan_proposals ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'week'
    CHECK (kind IN ('week', 'direction'));
DROP INDEX IF EXISTS plan_proposals_one_open;

-- Proposals made before this. A button authorises what its card showed, so:
--   an agreement alone    is an agreement: same record, same button.
UPDATE plan_proposals SET kind = 'direction'
 WHERE plan ? 'direction' AND jsonb_array_length(COALESCE(plan->'week', '[]'::jsonb)) = 0;
--   a week AND an agreement, still open: one button can no longer stand for
--   both. It is retired, and each part goes out again as its own card.
WITH retired AS (
    UPDATE plan_proposals SET status = 'superseded', resolved_at = NOW()
     WHERE status = 'open' AND plan ? 'direction'
       AND jsonb_array_length(COALESCE(plan->'week', '[]'::jsonb)) > 0
    RETURNING user_id, plan, replace_week, created_at
)
INSERT INTO plan_proposals (id, user_id, plan, replace_week, status, created_at, kind)
SELECT gen_random_uuid(), user_id, plan - 'direction', replace_week, 'open', created_at, 'week' FROM retired
UNION ALL
SELECT gen_random_uuid(), user_id, jsonb_build_object('direction', plan->'direction'), FALSE, 'open',
       created_at, 'direction' FROM retired;
--   a week AND an agreement, already answered: history. Left as it was.

CREATE UNIQUE INDEX IF NOT EXISTS plan_proposals_one_open_per_kind
    ON plan_proposals (user_id, kind) WHERE status = 'open';

-- A change to a standing rule, held until they press. The rule table holds
-- only what they approved: nothing here is loaded as a preference.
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
