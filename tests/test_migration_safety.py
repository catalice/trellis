"""An upgrade must never delete what it didn't carry over. Runs the real
migration files against a real Postgres, stopping part-way to plant legacy rows."""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import psycopg2
import pytest

from trellis.infra_postgres import PostgresDatabase

MIGRATIONS = sorted((Path(__file__).parent.parent / "src" / "trellis" / "migrations").glob("*.sql"))


@pytest.fixture
def old_install(pg_database):
    """A database migrated only up to 016 — the state just before the logbook."""
    name = f"upgrade_{uuid4().hex[:10]}"
    admin = psycopg2.connect(pg_database.database_url)
    admin.autocommit = True
    admin.cursor().execute(f'CREATE DATABASE "{name}"')
    admin.close()
    database = PostgresDatabase(pg_database.database_url.rsplit("/", 1)[0] + f"/{name}")
    _apply(database, [m for m in MIGRATIONS if m.name < "017"])
    return database


def _apply(database, files):
    with database.connect() as conn, conn.cursor() as cur:
        for migration in files:
            cur.execute(migration.read_text(encoding="utf-8"))


def _one(database, sql, *args):
    with database.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchone()


def _user(database):
    return database.ensure_user(int(uuid4().int % 10**9), "UTC")


def _rest(database):
    _apply(database, [m for m in MIGRATIONS if m.name >= "017"])


class TestLogbookMigration:
    def test_a_run_note_with_no_matching_activity_is_not_destroyed(self, old_install):
        uid = _user(old_install)
        with old_install.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO training_runs (user_id, ran_on, note) VALUES (%s, '2026-02-01', %s)",
                        (uid, "Hill reps — knee felt odd on the descents"))
        _rest(old_install)
        kept = _one(old_install, "SELECT note FROM training_runs_legacy WHERE user_id = %s", uid)
        assert kept == ("Hill reps — knee felt odd on the descents",)

    def test_fully_carried_notes_leave_no_legacy_table(self, old_install):
        uid = _user(old_install)
        with old_install.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO garmin_activities (user_id, activity_id, name, activity_type)"
                        " VALUES (%s, 'a1', 'Morning Run', 'running')", (uid,))
            cur.execute("INSERT INTO training_runs (user_id, ran_on, note, garmin_activity_id)"
                        " VALUES (%s, '2026-02-01', 'Morning Run — social run', 'a1')", (uid,))
        _rest(old_install)
        assert _one(old_install, "SELECT user_note FROM garmin_activities WHERE activity_id = 'a1'") == ("social run",)
        assert _one(old_install, "SELECT to_regclass('training_runs_legacy')") == (None,)
        assert _one(old_install, "SELECT to_regclass('training_runs')") == (None,)


class TestSelfReportsMigration:
    def test_a_populated_legacy_table_is_kept(self, old_install):
        uid = _user(old_install)
        with old_install.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'health_self_reports'"
                        " AND is_nullable = 'NO' AND column_default IS NULL")
            required = [r[0] for r in cur.fetchall()]
        values = {"user_id": uid, "observed_on": "2026-02-01"}
        assert set(required) <= set(values), f"test needs values for {required}"
        with old_install.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO health_self_reports (user_id, observed_on) VALUES (%s, %s)",
                        (uid, "2026-02-01"))
        _rest(old_install)
        assert _one(old_install, "SELECT count(*) FROM health_self_reports_legacy") == (1,)

    def test_an_empty_legacy_table_is_dropped(self, old_install):
        _rest(old_install)
        assert _one(old_install, "SELECT to_regclass('health_self_reports')") == (None,)
        assert _one(old_install, "SELECT to_regclass('health_self_reports_legacy')") == (None,)


class TestProposalsMadeBeforeTheyHadKinds:
    """034 gave every existing proposal the kind 'week'. An agreement waiting
    from before it then showed an empty card whose button still stored it, and
    an old week-and-agreement could overwrite an agreement approved since."""

    WEEK = [{"date": "2026-03-11", "type": "easy", "detail": "30min"}]
    OLD = {"what": "easier running", "why": "a cold", "revisit": "2026-03-23"}

    @pytest.fixture
    def before_kinds(self, pg_database):
        name = f"upgrade_{uuid4().hex[:10]}"
        admin = psycopg2.connect(pg_database.database_url)
        admin.autocommit = True
        admin.cursor().execute(f'CREATE DATABASE "{name}"')
        admin.close()
        database = PostgresDatabase(pg_database.database_url.rsplit("/", 1)[0] + f"/{name}")
        _apply(database, [m for m in MIGRATIONS if m.name < "034"])
        return database

    def _plant(self, database, user, plan, status="open"):
        from psycopg2.extras import Json
        ref = uuid4()
        with database.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO plan_proposals (id, user_id, plan, replace_week, status, created_at, delivered_at)"
                        " VALUES (%s, %s, %s, FALSE, %s, NOW(), NOW())", (ref, user, Json(plan), status))
        return ref

    def _upgrade(self, database):
        _apply(database, [m for m in MIGRATIONS if m.name >= "034"])
        from zoneinfo import ZoneInfo
        from trellis.domain_move_repo import PostgresMoveRepository
        from trellis.domain_move_service import MoveService

        class Goals:
            def list_training_goals(self, uid): return []
        return MoveService(PostgresMoveRepository(database, ZoneInfo("UTC")), Goals(), ZoneInfo("UTC"))

    def test_an_agreement_waiting_is_still_an_agreement_under_the_same_button(self, before_kinds):
        from datetime import datetime, timezone
        from trellis.domain_move_tool import render_proposal
        user = _user(before_kinds)
        ref = self._plant(before_kinds, user, {"week": [], "direction": self.OLD})
        move = self._upgrade(before_kinds)
        (waiting,) = move.open_proposals(user)
        assert (waiting.id, waiting.kind) == (ref, "direction")
        assert "Direction: easier running" in render_proposal(waiting)            # the card shows what it stores
        move.approve_proposal(user, ref, goal_id=None, now=datetime(2026, 3, 9, tzinfo=timezone.utc))
        assert move.get_plan(user).plan["direction"]["what"] == "easier running"

    def test_a_week_and_an_agreement_waiting_are_put_again_as_two_and_the_old_button_is_retired(self, before_kinds):
        from datetime import datetime, timezone
        from trellis.domain_move_service import ProposalNotOpen
        from trellis.domain_move_tool import PlanDecisions
        user = _user(before_kinds)
        old = self._plant(before_kinds, user, {"arc": "building", "week": self.WEEK, "direction": self.OLD})
        move = self._upgrade(before_kinds)
        assert move.proposal_status(user, old) == "superseded"
        with pytest.raises(ProposalNotOpen):
            move.approve_proposal(user, old, goal_id=None, now=datetime(2026, 3, 9, tzinfo=timezone.utc))
        week, agreement = sorted(move.open_proposals(user), key=lambda p: p.kind, reverse=True)
        assert (week.kind, week.plan) == ("week", {"arc": "building", "week": self.WEEK})
        assert (agreement.kind, agreement.plan) == ("direction", {"direction": self.OLD})
        assert len(PlanDecisions(move).waiting(user)) == 2                        # each goes out again, as its own card

    def test_an_old_week_cannot_overwrite_an_agreement_approved_since(self, before_kinds):
        from datetime import datetime, timezone
        user = _user(before_kinds)
        self._plant(before_kinds, user, {"week": self.WEEK, "direction": self.OLD})
        move = self._upgrade(before_kinds)
        now = datetime(2026, 3, 9, tzinfo=timezone.utc)
        from harness import assessed
        assessed(move, user, now)
        (newer,) = move.propose_plan(user, plan={"direction": {"what": "back to the full plan"}},
                                     replace_week=False, now=now)
        move.approve_proposal(user, newer.id, goal_id=None, now=now)
        (week,) = [p for p in move.open_proposals(user) if p.kind == "week"]
        move.approve_proposal(user, week.id, goal_id=None, now=now)
        stored = move.get_plan(user).plan
        assert stored["direction"]["what"] == "back to the full plan" and stored["week"] == self.WEEK

    def test_what_was_already_answered_is_left_as_it_was(self, before_kinds):
        user = _user(before_kinds)
        ref = self._plant(before_kinds, user, {"week": self.WEEK, "direction": self.OLD}, status="agreed")
        move = self._upgrade(before_kinds)
        assert move.open_proposals(user) == []
        assert _one(before_kinds, "SELECT status, plan ? 'direction' FROM plan_proposals WHERE id = %s", ref) == ("agreed", True)

    def test_a_record_holding_more_than_its_kind_stores_only_its_kind(self, before_kinds):
        """In code as well as in the upgrade: whatever a record happens to hold."""
        from datetime import datetime, timezone
        from psycopg2.extras import Json
        user = _user(before_kinds)
        move = self._upgrade(before_kinds)
        ref = uuid4()
        with before_kinds.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO plan_proposals (id, user_id, plan, replace_week, status, created_at, kind)"
                        " VALUES (%s, %s, %s, FALSE, 'open', NOW(), 'week')",
                        (ref, user, Json({"week": self.WEEK, "direction": self.OLD})))
        move.approve_proposal(user, ref, goal_id=None, now=datetime(2026, 3, 9, tzinfo=timezone.utc))
        assert "direction" not in move.get_plan(user).plan
