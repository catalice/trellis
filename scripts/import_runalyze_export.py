"""Import a Runalyze activities export (CSV) into the Garmin activity record.

Runalyze's rows are the watch's own activities re-exported: each carries the
Garmin activity id in `externalId`, so the rows land under the same ids the
daily Garmin sync uses and later syncs upsert cleanly. Activities Trellis
already holds are SKIPPED — their raw data and the user's words stay as they
are. One sync run is recorded for the import, like any pull.

Usage (inside the trellis container, or anywhere the app's env is set):
    python scripts/import_runalyze_export.py <export.csv> [--dry-run]
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

from trellis.core_config import Settings
from trellis.infra_postgres import PostgresDatabase
from trellis.infra_tracking import (
    GarminActivityRecord, GarminHealthProvenance, HealthSyncKind, HealthSyncRun, PostgresHealthRepository,
)

# Runalyze sport ids are per-account; the titles in the export say what each is.
# Mapped to Garmin's activity type keys, which is what the record holds and
# what the logbook filters on (runs: anything with "run" in the type).
SPORTS = {
    "1948392": "running", "1948394": "cycling", "1948414": "indoor_cycling", "1948396": "strength_training",
    "1948395": "strength_training", "1948410": "hiit", "1948397": "cardio", "1948407": "walking",
    "1948406": "hiking", "1948411": "yoga", "1948412": "boxing", "1948413": "breathwork",
    "1948393": "lap_swimming", "2020222": "resort_skiing",
}


def _num(value: str) -> float | None:
    try:
        return float(value) if value not in ("", None) else None
    except ValueError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("export", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="count only; write nothing")
    args = parser.parse_args()

    settings = Settings.from_env()
    database = PostgresDatabase(settings.database_url)
    health = PostgresHealthRepository(database)
    with database.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM trellis_users")
        users = [row[0] for row in cur.fetchall()]
        cur.execute("SELECT activity_id FROM garmin_activities")
        held = {row[0] for row in cur.fetchall()}
    if len(users) != 1:
        print(f"expected one user, found {len(users)} — refusing to guess", file=sys.stderr)
        return 2
    user_id = users[0]

    rows = list(csv.DictReader(open(args.export, encoding="utf-8", errors="replace")))
    now = datetime.now(timezone.utc)
    to_write, skipped, unknown_sport = [], 0, Counter()
    for row in rows:
        activity_id = row.get("externalId", "").strip()
        if not activity_id:
            skipped += 1
            continue
        if activity_id in held:
            skipped += 1
            continue
        kind = SPORTS.get(row.get("sportid", ""))
        if kind is None:
            unknown_sport[row.get("sportid", "")] += 1
            kind = "other"
        started = int(row["time"])
        seconds, km = _num(row.get("s", "")), _num(row.get("distance", ""))
        to_write.append(GarminActivityRecord(
            user_id=user_id, activity_id=activity_id,
            name=(row.get("title") or kind.replace("_", " ").title()).strip(),
            activity_type=kind, start_time_epoch_seconds=started,
            duration_milliseconds=seconds * 1000.0 if seconds is not None else None,
            calories=int(_num(row.get("kcal", "")) or 0) or None,
            average_heart_rate=int(_num(row.get("pulseAvg", "")) or 0) or None,
            maximum_heart_rate=int(_num(row.get("pulseMax", "")) or 0) or None,
            distance_meters=km * 1000.0 if km is not None else None,
            elevation_gain_meters=_num(row.get("elevationUp", "")),
            elevation_loss_meters=_num(row.get("elevationDown", "")),
            raw={"source": "runalyze-export", "runalyze_id": row.get("id"), "title": row.get("title"),
                 "sportid": row.get("sportid"), "typeid": row.get("typeid"), "notes": row.get("notes"),
                 "race_name": row.get("race_name"), "race_officialTime": row.get("race_officialTime")},
            provenance=GarminHealthProvenance(fetched_at=now, worker_endpoint="runalyze-export"),
        ))

    days = [datetime.fromtimestamp(r.start_time_epoch_seconds, timezone.utc).date() for r in to_write]
    print(f"rows in export: {len(rows)}; already held or no id: {skipped}; to import: {len(to_write)}"
          + (f" ({min(days)} to {max(days)})" if days else ""))
    print("by type:", dict(Counter(r.activity_type for r in to_write).most_common()))
    if unknown_sport:
        print("unmapped sport ids (imported as 'other'):", dict(unknown_sport))
    if args.dry_run or not to_write:
        return 0

    run = health.start_sync(HealthSyncRun(
        user_id=user_id, kind=HealthSyncKind.ACTIVITIES, start_date=min(days), end_date=max(days), started_at=now))
    written = 0
    try:
        for record in to_write:
            health.upsert_activity(GarminActivityRecord(
                **{**record.__dict__, "provenance": GarminHealthProvenance(
                    sync_run_id=run.id, fetched_at=now, worker_endpoint="runalyze-export")}))
            written += 1
    except Exception as error:
        health.finish_sync(run.failed(completed_at=datetime.now(timezone.utc), error=str(error)[:200]))
        print(f"FAILED after {written} rows: {error}", file=sys.stderr)
        return 1
    health.finish_sync(run.succeeded(completed_at=datetime.now(timezone.utc), records_upserted=written))
    print(f"imported {written} activities")
    return 0


if __name__ == "__main__":
    sys.exit(main())
