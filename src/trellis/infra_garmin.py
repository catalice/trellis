"""Garmin integration — python-garminconnect client, one session holder, sync,
push, connection management.

One process holds the Garmin session. `GarminSession` opens it for a read or a
write, and puts the refreshed token back when it changes. The library is given
no credentials at runtime, so it can never log in with a password on its own:
a rejected token is a stop — the connection is marked disconnected and the
person is told to run `trellis-garmin-setup` from home.
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Protocol
from uuid import UUID

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Garmin models (what the sync hands the storage layer)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class GarminDailyHealth:
    date: date
    steps: int | None = None
    calories: int | None = None
    distance_meters: float | None = None
    active_minutes: int | None = None
    floors_climbed: float | None = None
    resting_heart_rate: int | None = None
    average_heart_rate: int | None = None
    maximum_heart_rate: int | None = None
    sleep_duration_minutes: int | None = None
    sleep_deep_minutes: int | None = None
    sleep_light_minutes: int | None = None
    sleep_rem_minutes: int | None = None
    sleep_awake_minutes: int | None = None
    sleep_score: int | None = None
    body_battery_maximum: int | None = None
    body_battery_minimum: int | None = None
    body_battery_end: int | None = None
    body_battery_charged: int | None = None
    body_battery_drained: int | None = None
    average_stress: int | None = None
    maximum_stress: int | None = None
    stress_rest_minutes: int | None = None
    hrv_weekly_average: float | None = None
    hrv_last_night: float | None = None
    hrv_status: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class GarminActivity:
    activity_id: str
    name: str
    activity_type: str
    start_time_epoch_seconds: int | None = None
    duration_milliseconds: float | None = None
    calories: int | None = None
    average_heart_rate: int | None = None
    maximum_heart_rate: int | None = None
    distance_meters: float | None = None
    elevation_gain_meters: float | None = None
    elevation_loss_meters: float | None = None
    active_sets: int | None = None
    total_exercise_repetitions: int | None = None
    summarized_exercise_sets: Any = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class GarminActivityDetail:
    activity_id: str
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def splits(self) -> Any:
        return self.raw.get("splits")

    @property
    def split_summaries(self) -> Any:
        return self.raw.get("splitSummaries")

    @property
    def typed_splits(self) -> Any:
        return self.raw.get("typedSplits")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

RECONNECT = "Garmin isn't connected. Run `trellis-garmin-setup` (from home) to connect."


class GarminError(RuntimeError):
    """Base error for the Garmin boundary. A RuntimeError, so callers that
    already treat RuntimeError as 'Garmin said no' keep working."""


class GarminNotConnected(GarminError):
    """No usable session is stored for this user."""


class GarminSessionFormatError(GarminError):
    """The stored session is not in the current (DI token) format."""


class GarminSessionRejected(GarminError):
    """Garmin refused the stored token. The connection has been marked
    disconnected; only a fresh login from home can restore it."""


class GarminResponseError(GarminError):
    """A Garmin payload did not satisfy its expected shape."""


# ---------------------------------------------------------------------------
# The session holder
# ---------------------------------------------------------------------------

class GarminSessionRepository(Protocol):
    def get_session_dump(self, user_id: UUID) -> str | None: ...
    def update_session_dump(self, user_id: UUID, session_dump: str) -> None: ...
    def mark_disconnected(self, user_id: UUID, error: str) -> None: ...
    def mark_sync_failure(self, user_id: UUID, error: str) -> None: ...


# One holder per process. A refreshed token is written back when the session
# closes; two sessions open at once could each refresh and one copy would go
# stale, so a session waits for the one before it.
_SESSION_LOCK = threading.Lock()


def is_di_dump(dump: str) -> bool:
    """True when `dump` is a python-garminconnect 0.3.x token dump."""
    try:
        data = json.loads(dump)
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and bool(data.get("di_token"))


class GarminSession:
    """Opens the stored Garmin session for one piece of work."""

    def __init__(self, repository: GarminSessionRepository):
        self._repo = repository

    @contextmanager
    def open(self, user_id: UUID) -> Iterator[Any]:
        from garminconnect import Garmin
        from garminconnect.exceptions import (
            GarminConnectAuthenticationError,
            GarminConnectTooManyRequestsError,
        )

        with _SESSION_LOCK:
            stored = self._repo.get_session_dump(user_id)
            if not stored:
                raise GarminNotConnected(RECONNECT)
            if not is_di_dump(stored):
                raise GarminSessionFormatError(
                    "The stored Garmin session is in an old format that can no "
                    "longer be used. " + RECONNECT
                )
            # No email, no password: the library cannot fall back to a
            # credential login when the token is rejected. It raises instead.
            client = Garmin()
            try:
                client.login(stored)
            except GarminConnectAuthenticationError as error:
                self._repo.mark_disconnected(
                    user_id, f"Garmin rejected the stored session: {_safe_error(error)}",
                )
                raise GarminSessionRejected(RECONNECT) from error
            except GarminConnectTooManyRequestsError as error:
                self._repo.mark_sync_failure(user_id, _safe_error(error))
                raise GarminError(
                    "Garmin is rate limiting requests. Nothing was retried."
                ) from error

            try:
                yield client
            except GarminConnectAuthenticationError as error:
                self._repo.mark_disconnected(
                    user_id, f"Garmin rejected the session mid-call: {_safe_error(error)}",
                )
                raise GarminSessionRejected(RECONNECT) from error
            except GarminConnectTooManyRequestsError as error:
                self._repo.mark_sync_failure(user_id, _safe_error(error))
                raise GarminError(
                    "Garmin is rate limiting requests. Nothing was retried."
                ) from error
            finally:
                self._save_back(user_id, stored, client)

    def _save_back(self, user_id: UUID, stored: str, client: Any) -> None:
        try:
            current = client.client.dumps()
        except Exception:  # noqa: BLE001 — a dump that can't be read is not saved
            return
        if current and current != stored and is_di_dump(current):
            try:
                self._repo.update_session_dump(user_id, current)
            except Exception:  # noqa: BLE001
                _log.warning("Garmin: refreshed token could not be saved for %s", user_id, exc_info=True)


# ---------------------------------------------------------------------------
# Reads: daily health, activities, activity detail
# ---------------------------------------------------------------------------

class GarminSyncClient(Protocol):
    def sync(self, user_id: UUID, start_date: date, end_date: date) -> tuple[GarminDailyHealth, ...]: ...
    def activities(self, user_id: UUID, *, limit: int = 10, on_date: date | None = None) -> tuple[GarminActivity, ...]: ...
    def activity_detail(self, user_id: UUID, activity_id: str) -> GarminActivityDetail: ...


MAX_SYNC_DAYS = 90


class DirectGarminSyncClient:
    """Reads Garmin through the stored session, in this process."""

    def __init__(self, session: GarminSession):
        self._session = session

    def sync(self, user_id: UUID, start_date: date, end_date: date) -> tuple[GarminDailyHealth, ...]:
        if end_date < start_date:
            raise ValueError("end_date must be on or after start_date")
        if (end_date - start_date).days + 1 > MAX_SYNC_DAYS:
            raise ValueError(f"Daily health sync covers at most {MAX_SYNC_DAYS} days per call")
        rows: list[dict[str, Any]] = []
        with self._session.open(user_id) as garmin:
            current = start_date
            total = (end_date - start_date).days + 1
            while current <= end_date:
                _log.info("[%d/%d] Garmin daily health for %s", len(rows) + 1, total, current.isoformat())
                rows.append(_daily_health_row(garmin, current.isoformat()))
                current += timedelta(days=1)
        return tuple(
            _normalize_health(row, fallback_date=None, location=f"daily_health[{i}]")
            for i, row in enumerate(rows)
        )

    def activities(
        self, user_id: UUID, *, limit: int = 10, on_date: date | None = None,
    ) -> tuple[GarminActivity, ...]:
        if limit < 1:
            raise ValueError("Activity limit must be at least 1")
        with self._session.open(user_id) as garmin:
            if on_date is not None:
                listed = garmin.get_activities_by_date(on_date.isoformat(), on_date.isoformat())
            else:
                listed = garmin.get_activities(0, limit)
        if not isinstance(listed, list):
            _log.warning("Garmin activities response was %s, expected list", type(listed).__name__)
            return ()
        rows: list[dict[str, Any]] = []
        for activity in listed[:limit]:
            if not isinstance(activity, dict) or not activity.get("activityId"):
                continue
            rows.append(_activity_row(activity))
        return tuple(
            _normalize_activity(row, location=f"activities[{i}]") for i, row in enumerate(rows)
        )

    def activity_detail(self, user_id: UUID, activity_id: str) -> GarminActivityDetail:
        if not activity_id.strip():
            raise ValueError("Activity ID is required")
        result: dict[str, Any] = {"activityId": activity_id}
        with self._session.open(user_id) as garmin:
            for key, method_name in (
                ("activity", "get_activity"),
                ("details", "get_activity_details"),
                ("splits", "get_activity_splits"),
                ("splitSummaries", "get_activity_split_summaries"),
                ("typedSplits", "get_activity_typed_splits"),
                ("exerciseSets", "get_activity_exercise_sets"),
            ):
                try:
                    result[key] = getattr(garmin, method_name)(activity_id)
                except Exception as error:  # noqa: BLE001 — one missing section is named, not fatal
                    _log.warning("Garmin %s failed for activity %s: %s", method_name, activity_id, error)
                    result[f"{key}Error"] = str(error)[:300]
        return _normalize_activity_detail(result, location="activity_detail")


def _daily_health_row(garmin: Any, metric_date: str) -> dict[str, Any]:
    """One day's readings as the storage layer expects them. A request that
    fails is named in row["unavailable"]: the caller must be able to tell
    "Garmin has no reading" from "we couldn't ask"."""
    row: dict[str, Any] = {"date": metric_date}

    try:
        stats = garmin.get_stats(metric_date)
        if stats:
            row["steps"] = stats.get("totalSteps")
            row["calories"] = stats.get("totalKilocalories")
            row["distance_meters"] = stats.get("totalDistanceMeters")
            row["active_minutes"] = (
                (stats.get("moderateIntensityMinutes") or 0)
                + (stats.get("vigorousIntensityMinutes") or 0)
            )
            row["floors_climbed"] = stats.get("floorsAscended")
    except Exception as error:  # noqa: BLE001
        _log.warning("Garmin activity stats failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("stats")

    try:
        hr = garmin.get_heart_rates(metric_date)
        if hr:
            row["resting_hr"] = hr.get("restingHeartRate")
            row["avg_hr"] = hr.get("averageHeartRate")
            row["max_hr"] = hr.get("maxHeartRate")
    except Exception as error:  # noqa: BLE001
        _log.warning("Garmin heart rate failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("heart_rate")

    try:
        sleep = garmin.get_sleep_data(metric_date)
        if sleep and sleep.get("dailySleepDTO"):
            sleep_dto = sleep["dailySleepDTO"]
            row["sleep_duration_minutes"] = _seconds_to_minutes(sleep_dto.get("sleepTimeSeconds"))
            row["sleep_deep_minutes"] = _seconds_to_minutes(sleep_dto.get("deepSleepSeconds"))
            row["sleep_light_minutes"] = _seconds_to_minutes(sleep_dto.get("lightSleepSeconds"))
            row["sleep_rem_minutes"] = _seconds_to_minutes(sleep_dto.get("remSleepSeconds"))
            row["sleep_awake_minutes"] = _seconds_to_minutes(sleep_dto.get("awakeSleepSeconds"))
            scores = sleep_dto.get("sleepScores") or {}
            row["sleep_score"] = (scores.get("overall") or {}).get("value")
    except Exception as error:  # noqa: BLE001
        _log.warning("Garmin sleep failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("sleep")

    try:
        body_battery = garmin.get_body_battery(metric_date, metric_date)
        if body_battery and isinstance(body_battery[0], dict):
            day_data = body_battery[0]
            levels = [
                value[1]
                for value in (day_data.get("bodyBatteryValuesArray") or [])
                if value and len(value) > 1 and value[1] is not None
            ]
            row["body_battery_max"] = max(levels) if levels else None
            row["body_battery_min"] = min(levels) if levels else None
            row["body_battery_end"] = levels[-1] if levels else None
            row["body_battery_charged"] = day_data.get("charged")
            row["body_battery_drained"] = day_data.get("drained")
    except Exception as error:  # noqa: BLE001
        _log.warning("Garmin body battery failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("body_battery")

    try:
        stress = garmin.get_stress_data(metric_date)
        if stress:
            row["stress_avg"] = stress.get("avgStressLevel")
            row["stress_max"] = stress.get("maxStressLevel")
            row["stress_rest_duration_minutes"] = _seconds_to_minutes(stress.get("restStressDuration"))
    except Exception as error:  # noqa: BLE001
        _log.warning("Garmin stress failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("stress")

    try:
        hrv = garmin.get_hrv_data(metric_date)
        if hrv:
            summary = hrv.get("hrvSummary") or {}
            row["hrv_weekly_avg"] = summary.get("weeklyAvg")
            row["hrv_last_night"] = _first_present(summary, "lastNight", "lastNightAvg", "lastNightAverage")
            row["hrv_status"] = summary.get("hrvStatusText")
    except Exception as error:  # noqa: BLE001
        _log.warning("Garmin HRV failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("hrv")

    return row


def _activity_row(activity: dict[str, Any]) -> dict[str, Any]:
    """One listed activity, in the shape `_normalize_activity` reads."""
    activity_type = activity.get("activityType") or {}
    if not isinstance(activity_type, dict):
        activity_type = {}
    return {
        "activityId": activity.get("activityId"),
        "activityName": activity.get("activityName", "Unknown"),
        "activityType": (
            activity_type.get("typeKey") or activity_type.get("displayValue") or "Unknown"
        ),
        "startTimeInSeconds": _start_time_seconds(
            activity.get("startTimeGMT"), activity.get("startTimeLocal"),
        ),
        "duration": activity.get("duration"),
        "calories": activity.get("calories"),
        # Garmin's activity list names these averageHR / maxHR, and sends floats.
        "avgHeartRate": _whole(activity.get("averageHR")),
        "maxHeartRate": _whole(activity.get("maxHR")),
        "distance": activity.get("distance"),
        "elevationGain": activity.get("elevationGain"),
        "elevationLoss": activity.get("elevationLoss"),
        "activeSets": activity.get("activeSets"),
        "totalExerciseReps": activity.get("totalExerciseReps"),
        "summarizedExerciseSets": activity.get("summarizedExerciseSets"),
    }


def _whole(value: Any) -> int | None:
    """Beats per minute as a whole number. Trellis refuses a fraction where it
    expects an integer, and one refused field fails the whole sync."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(value)


def _seconds_to_minutes(value: Any) -> int | None:
    if value is None:
        return None
    return int(value / 60)


def _first_present(payload: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = payload.get(key)
        if value is not None:
            return value
    return None


def _start_time_seconds(gmt_value: Any, local_value: Any = None) -> int | None:
    """Epoch seconds for an activity start. Garmin sends startTimeGMT (UTC wall
    clock) and startTimeLocal (user-local wall clock). Prefer GMT attached to
    UTC — parsing the LOCAL string naive applied the CONTAINER's timezone and
    shifted late-evening workouts onto the wrong day for any non-UTC user."""
    for value, is_utc in ((gmt_value, True), (local_value, False)):
        if not isinstance(value, str) or not value:
            continue
        clean = value.split(".")[0]
        try:
            parsed = datetime.fromisoformat(clean)
        except ValueError:
            continue
        if is_utc and parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    return None


# ---------------------------------------------------------------------------
# Writes: workouts to the watch
# ---------------------------------------------------------------------------

class GarminDirectService:
    """Write operations to Garmin Connect through the stored session."""

    def __init__(self, session: GarminSession):
        self._session = session

    def push_workout(self, user_id: UUID, workout_json: Any) -> str:
        try:
            with self._session.open(user_id) as client:
                # upload_workout takes the workout JSON dict our builder produces
                # and returns the created workout (with its id).
                result = client.upload_workout(workout_json)
        except GarminError:
            raise
        except Exception as exc:
            raise GarminError(f"Failed to push workout to Garmin: {exc}") from exc
        if isinstance(result, dict):
            return str(result.get("workoutId") or result.get("workoutIdStr") or result)
        return str(result)

    def schedule_workout(self, user_id: UUID, workout_id: str, on_date: date) -> None:
        try:
            with self._session.open(user_id) as client:
                client.schedule_workout(workout_id, on_date.isoformat())
        except GarminError:
            raise
        except Exception as exc:
            raise GarminError(f"Failed to schedule workout {workout_id}: {exc}") from exc

    def list_workouts(self, user_id: UUID, *, limit: int = 30) -> list[dict]:
        try:
            with self._session.open(user_id) as client:
                result = client.get_workouts(0, limit)
        except GarminError:
            raise
        except Exception as exc:
            raise GarminError(f"Failed to list Garmin workouts: {exc}") from exc
        return result if isinstance(result, list) else []

    def delete_workout(self, user_id: UUID, workout_id: str) -> None:
        from garminconnect.exceptions import GarminConnectNotFoundError
        try:
            with self._session.open(user_id) as client:
                try:
                    client.delete_workout(workout_id)
                except GarminConnectNotFoundError:
                    return  # already gone — the outcome asked for
        except GarminError:
            raise
        except Exception as exc:
            raise GarminError(f"Failed to delete workout {workout_id}: {exc}") from exc


class GarminActivityReader:
    """Recent activities for the coach's run log — recent + small. NOT bulk
    history (that's the CSV baseline path)."""

    def __init__(self, client: GarminSyncClient):
        self._client = client

    def recent_activities(self, user_id: UUID, *, limit: int = 20) -> list[GarminActivity]:
        """All recent activities, ANY type (runs, strength, ...). No type filter
        here — the coach must be able to SEE everything to plan around it;
        callers that genuinely need runs only (the run log) filter themselves."""
        return list(self._client.activities(user_id, limit=max(1, min(limit, 50))))

    def activity_detail(self, user_id: UUID, activity_id: str) -> GarminActivityDetail:
        """Full detail (splits/laps) for one activity — so the coach can review how
        the intervals/pacing/HR actually went."""
        return self._client.activity_detail(user_id, activity_id)


# ---------------------------------------------------------------------------
# Connection management (setup + status)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GarminConnectionStatus:
    is_connected: bool
    sync_enabled: bool
    last_sync_at: object | None = None
    last_error: str | None = None


class PostgresGarminConnectionRepository:
    def __init__(self, database, secret_key: str):
        if not secret_key.strip():
            raise ValueError("Trellis secret key is required")
        self.database = database
        self.secret_key = secret_key

    def save_connected(self, user_id: UUID, *, email: str, session_dump: str) -> None:
        if not email.strip():
            raise ValueError("Garmin email is required")
        if not session_dump.strip():
            raise ValueError("Garmin session dump is required")
        with self.database.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO garmin_connections (
                        user_id, email_encrypted, session_dump_encrypted,
                        is_connected, last_error
                    ) VALUES (
                        %s,
                        encode(pgp_sym_encrypt(%s, %s), 'base64'),
                        encode(pgp_sym_encrypt(%s, %s), 'base64'),
                        true,
                        NULL
                    )
                    ON CONFLICT (user_id) DO UPDATE SET
                        email_encrypted = EXCLUDED.email_encrypted,
                        session_dump_encrypted = EXCLUDED.session_dump_encrypted,
                        is_connected = true,
                        last_error = NULL,
                        updated_at = NOW()
                    """,
                    (user_id, email, self.secret_key, session_dump, self.secret_key),
                )

    def update_session_dump(self, user_id: UUID, session_dump: str) -> None:
        """The refreshed token, nothing else — connection state is untouched."""
        if not session_dump.strip():
            raise ValueError("Garmin session dump is required")
        with self.database.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE garmin_connections
                       SET session_dump_encrypted = encode(pgp_sym_encrypt(%s, %s), 'base64'),
                           updated_at = NOW()
                     WHERE user_id = %s
                    """,
                    (session_dump, self.secret_key, user_id),
                )

    def mark_disconnected(self, user_id: UUID, error: str) -> None:
        """Garmin refused the stored session. Nothing reads it again until a
        fresh login replaces it."""
        with self.database.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE garmin_connections SET is_connected = false, last_error = %s,"
                    " updated_at = NOW() WHERE user_id = %s",
                    (error[:2000], user_id),
                )

    def get_session_dump(self, user_id: UUID) -> str | None:
        with self.database.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT pgp_sym_decrypt(
                        decode(session_dump_encrypted, 'base64'), %s
                    )
                    FROM garmin_connections
                    WHERE user_id = %s
                      AND is_connected = true
                      AND session_dump_encrypted IS NOT NULL
                    """,
                    (self.secret_key, user_id),
                )
                row = cursor.fetchone()
                return row[0] if row else None

    def status(self, user_id: UUID) -> GarminConnectionStatus:
        with self.database.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT is_connected, sync_enabled, last_sync_at, last_error"
                    " FROM garmin_connections WHERE user_id = %s",
                    (user_id,),
                )
                row = cursor.fetchone()
        if row is None:
            return GarminConnectionStatus(is_connected=False, sync_enabled=False)
        return GarminConnectionStatus(
            is_connected=row[0], sync_enabled=row[1],
            last_sync_at=row[2], last_error=row[3],
        )

    def mark_sync_success(self, user_id: UUID, synced_at: datetime) -> None:
        with self.database.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE garmin_connections SET last_sync_at = %s, last_error = NULL,"
                    " updated_at = NOW() WHERE user_id = %s",
                    (synced_at, user_id),
                )

    def mark_sync_failure(self, user_id: UUID, error: str) -> None:
        with self.database.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE garmin_connections SET last_error = %s,"
                    " updated_at = NOW() WHERE user_id = %s",
                    (error[:2000], user_id),
                )

    def get_last_sync_at(self, user_id: UUID) -> datetime | None:
        with self.database.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT last_sync_at FROM garmin_connections WHERE user_id = %s",
                    (user_id,),
                )
                row = cursor.fetchone()
        return row[0] if row else None


# ---------------------------------------------------------------------------
# Sync service
# ---------------------------------------------------------------------------

class GarminConnectionRepository(Protocol):
    def get_session_dump(self, user_id: UUID) -> str | None: ...
    def get_last_sync_at(self, user_id: UUID) -> datetime | None: ...
    def mark_sync_success(self, user_id: UUID, synced_at: datetime) -> None: ...
    def mark_sync_failure(self, user_id: UUID, error: str) -> None: ...


# Keys of a day-row that are bookkeeping, not readings.
_NOT_READINGS = frozenset({"date", "unavailable", "refreshed_at"})


@dataclass(frozen=True)
class GarminSyncSummary:
    daily_health_records: int
    activity_records: int
    activity_detail_records: int
    start_date: date
    end_date: date
    # Days where a Garmin request failed: ISO date -> the groups not fetched.
    # Stored readings for those groups were kept, not refreshed.
    unavailable: dict[str, tuple[str, ...]] = field(default_factory=dict)


class GarminSyncService:
    def __init__(
        self,
        *,
        connection_repository: GarminConnectionRepository,
        health_repository,
        client: GarminSyncClient,
    ):
        self.connection_repository = connection_repository
        self.health_repository = health_repository
        self.client = client

    def sync_recent(
        self,
        user_id: UUID,
        *,
        days: int,
        today: date | None = None,
        now: datetime | None = None,
        activity_limit_per_day: int = 50,
        activity_details_limit: int = 5,
        daily_health_chunk_days: int = 90,
    ) -> GarminSyncSummary:
        if days < 1:
            raise ValueError("days must be at least 1")
        today = today or date.today()
        now = now or datetime.now(timezone.utc)
        start_date = today - timedelta(days=days - 1)
        # Not connected is answered before any sync run is recorded.
        if not self.connection_repository.get_session_dump(user_id):
            raise GarminNotConnected(RECONNECT)

        try:
            daily_count, unavailable = self._sync_daily_health(
                user_id,
                start_date=start_date, end_date=today, now=now,
                chunk_days=daily_health_chunk_days,
            )
            activity_count = self._sync_activities(
                user_id,
                start_date=start_date, end_date=today, now=now,
                limit=activity_limit_per_day,
            )
            detail_count, detail_unavailable = self._sync_activity_details(
                user_id, now=now, limit=activity_details_limit,
            )
            unavailable = {**unavailable, **detail_unavailable}
        except Exception as error:
            self.connection_repository.mark_sync_failure(user_id, _safe_error(error))
            raise

        self.connection_repository.mark_sync_success(user_id, now)
        return GarminSyncSummary(
            daily_health_records=daily_count,
            activity_records=activity_count,
            activity_detail_records=detail_count,
            start_date=start_date,
            end_date=today,
            unavailable=unavailable,
        )

    def _sync_daily_health(
        self, user_id: UUID, *,
        start_date: date, end_date: date, now: datetime, chunk_days: int,
    ) -> tuple[int, dict[str, tuple[str, ...]]]:
        from trellis.infra_tracking import (
            GarminDailyHealthRecord, GarminHealthProvenance, HealthSyncKind, HealthSyncRun,
        )
        total = 0
        unavailable: dict[str, tuple[str, ...]] = {}
        chunk_start = start_date
        while chunk_start <= end_date:
            chunk_end = min(chunk_start + timedelta(days=chunk_days - 1), end_date)
            run = self.health_repository.start_sync(
                HealthSyncRun(
                    user_id=user_id, kind=HealthSyncKind.DAILY_HEALTH,
                    start_date=chunk_start, end_date=chunk_end, started_at=now,
                )
            )
            try:
                metrics = self.client.sync(user_id, chunk_start, chunk_end)
                for metric in metrics:
                    missed = tuple(str(g) for g in (metric.raw.get("unavailable") or ()))
                    if missed:
                        unavailable[metric.date.isoformat()] = missed
                    record = GarminDailyHealthRecord.from_garmin(
                        user_id, metric,
                        provenance=GarminHealthProvenance(
                            sync_run_id=run.id, fetched_at=now, worker_endpoint="/sync",
                        ),
                    )
                    # Only a reading this sync actually SUPPLIED is stamped. A
                    # request that failed, or answered with nothing, supplies
                    # none — the stored reading keeps its older stamp through
                    # the storage merge, and so keeps being said to be old.
                    arrived = {key: now.isoformat() for key, value in metric.raw.items()
                               if value is not None and key not in _NOT_READINGS}
                    record = replace(record, raw={**record.raw, "refreshed_at": arrived})
                    self.health_repository.upsert_daily_health(record)
            except Exception as error:
                self.health_repository.finish_sync(
                    run.failed(completed_at=now, error=_safe_error(error))
                )
                raise
            self.health_repository.finish_sync(
                run.succeeded(completed_at=now, records_upserted=len(metrics))
            )
            total += len(metrics)
            chunk_start = chunk_end + timedelta(days=1)
        return total, unavailable

    def _sync_activities(
        self, user_id: UUID, *,
        start_date: date, end_date: date, now: datetime, limit: int,
    ) -> int:
        from trellis.infra_tracking import (
            GarminActivityRecord, GarminHealthProvenance, HealthSyncKind, HealthSyncRun,
        )
        run = self.health_repository.start_sync(
            HealthSyncRun(
                user_id=user_id, kind=HealthSyncKind.ACTIVITIES,
                start_date=start_date, end_date=end_date, started_at=now,
            )
        )
        seen: set[str] = set()
        try:
            day = start_date
            while day <= end_date:
                for activity in self.client.activities(user_id, limit=limit, on_date=day):
                    self.health_repository.upsert_activity(
                        GarminActivityRecord.from_garmin(
                            user_id, activity,
                            provenance=GarminHealthProvenance(
                                sync_run_id=run.id, fetched_at=now,
                                worker_endpoint="/activities",
                            ),
                        )
                    )
                    seen.add(activity.activity_id)
                day += timedelta(days=1)
        except Exception as error:
            self.health_repository.finish_sync(
                run.failed(completed_at=now, error=_safe_error(error))
            )
            raise
        self.health_repository.finish_sync(
            run.succeeded(completed_at=now, records_upserted=len(seen))
        )
        return len(seen)

    def _sync_activity_details(
        self, user_id: UUID, *, now: datetime, limit: int,
    ) -> tuple[int, dict[str, tuple[str, ...]]]:
        """Returns (activities fetched, {label: sections not refreshed})."""
        from trellis.infra_tracking import HealthSyncKind, HealthSyncRun, WHOLE_FETCH_FAILED, detail_is_due
        if limit == 0 or not hasattr(self.health_repository, "latest_activities"):
            return 0, {}
        run = self.health_repository.start_sync(
            HealthSyncRun(
                user_id=user_id, kind=HealthSyncKind.ACTIVITY_DETAILS,
                started_at=now, metadata={"limit": limit},
            )
        )
        count = 0
        unavailable: dict[str, tuple[str, ...]] = {}
        try:
            activities = self.health_repository.latest_activities(
                user_id, limit=limit, activity_type=None,
            )
            for activity in activities:
                # Only what Trellis does not hold whole. A finished activity
                # does not change, and every request here is one Garmin counts.
                if not detail_is_due(
                    self.health_repository.get_activity_detail(user_id, activity.activity_id), now,
                ):
                    continue
                try:
                    detail = self.client.activity_detail(user_id, activity.activity_id)
                except Exception:
                    # The attempt is remembered, so nothing asks again at once.
                    self.health_repository.upsert_activity_detail(
                        user_id=user_id, activity_id=activity.activity_id,
                        raw_data=dict(WHOLE_FETCH_FAILED), sync_run_id=run.id,
                    )
                    raise
                missed = self.health_repository.upsert_activity_detail(
                    user_id=user_id,
                    activity_id=activity.activity_id,
                    raw_data=dict(detail.raw),
                    sync_run_id=run.id,
                )
                if missed:
                    unavailable[f"activity {activity.name or activity.activity_id}"] = tuple(missed)
                count += 1
        except Exception as error:
            self.health_repository.finish_sync(
                run.failed(completed_at=now, error=_safe_error(error))
            )
            raise
        self.health_repository.finish_sync(
            run.succeeded(completed_at=now, records_upserted=count)
        )
        return count, unavailable


# ---------------------------------------------------------------------------
# CLI entry points
# ---------------------------------------------------------------------------

def _select_telegram_user(settings) -> int:
    allowed = sorted(settings.telegram_allowed_users)
    if len(allowed) == 1:
        return allowed[0]
    if allowed:
        print("Known Telegram user IDs:")
        for value in allowed:
            print(f"- {value}")
    raw = input("Telegram user ID to attach Garmin to: ").strip()
    try:
        return int(raw)
    except ValueError as error:
        raise SystemExit("Telegram user ID must be an integer.") from error


def main_setup() -> None:
    """Log in to Garmin once and store the token, encrypted, in Postgres.

    Run this where you are at home: Garmin's login checks are strictest from
    datacentre addresses, and a login is only needed once. When Trellis lives
    on a server, run it on your own machine with DATABASE_URL pointing at the
    server's database (an SSH tunnel does it). The bot never logs in by
    itself: a rejected token stops it and asks for this command again."""
    from garminconnect import Garmin
    from garminconnect.exceptions import (
        GarminConnectAuthenticationError,
        GarminConnectTooManyRequestsError,
    )
    from trellis.core_config import Settings
    from trellis.infra_postgres import PostgresDatabase

    settings = Settings.from_env()
    settings.validate_health()

    database = PostgresDatabase(settings.database_url)
    database.migrate(Path(__file__).with_name("migrations"))

    telegram_user_id = _select_telegram_user(settings)
    user_id = database.ensure_user(telegram_user_id, str(settings.timezone))

    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password: ")
    if not email or not password:
        raise SystemExit("Garmin email and password are required.")

    client = Garmin(
        email, password,
        prompt_mfa=lambda: input("Garmin MFA code: ").strip(),
    )
    try:
        client.login()
    except GarminConnectTooManyRequestsError as error:
        raise SystemExit(
            "Garmin is rate limiting logins. Wait at least an hour before trying "
            f"again — each retry extends the block. ({_safe_error(error)})"
        ) from error
    except GarminConnectAuthenticationError as error:
        raise SystemExit(f"Garmin rejected the login: {_safe_error(error)}") from error
    except Exception as error:  # noqa: BLE001 — the CLI reports and stops
        raise SystemExit(f"Garmin login failed: {_safe_error(error)}") from error
    finally:
        password = ""

    session_dump = client.client.dumps()
    if not is_di_dump(session_dump):
        raise SystemExit("Garmin did not return a usable token.")

    PostgresGarminConnectionRepository(database, settings.trellis_secret_key).save_connected(
        user_id, email=email, session_dump=session_dump,
    )
    print("Garmin connected. Token stored encrypted in PostgreSQL; the bot keeps it refreshed.")


def main_sync() -> None:
    from trellis.core_config import Settings
    from trellis.infra_postgres import PostgresDatabase
    from trellis.infra_tracking import PostgresHealthRepository

    parser = argparse.ArgumentParser(description="Sync Garmin health data into Trellis.")
    parser.add_argument("--days", type=int, default=2)
    parser.add_argument("--activity-details-limit", type=int, default=5)
    parser.add_argument("--daily-health-chunk-days", type=int, default=90)
    args = parser.parse_args()

    settings = Settings.from_env()
    settings.validate_health()
    database = PostgresDatabase(settings.database_url)
    database.migrate(Path(__file__).with_name("migrations"))

    telegram_user_id = _select_telegram_user(settings)
    user_id = database.ensure_user(telegram_user_id, str(settings.timezone))

    connection_repository = PostgresGarminConnectionRepository(
        database, settings.trellis_secret_key,
    )
    service = GarminSyncService(
        connection_repository=connection_repository,
        health_repository=PostgresHealthRepository(database),
        client=DirectGarminSyncClient(GarminSession(connection_repository)),
    )

    try:
        summary = service.sync_recent(
            user_id,
            days=args.days,
            activity_details_limit=args.activity_details_limit,
            daily_health_chunk_days=args.daily_health_chunk_days,
        )
    except Exception as error:
        raise SystemExit(f"Garmin sync failed: {_safe_error(error)}") from error

    print(
        f"Garmin sync complete: {summary.daily_health_records} daily health records, "
        f"{summary.activity_records} activities, {summary.activity_detail_records} activity details "
        f"({summary.start_date.isoformat()} to {summary.end_date.isoformat()})."
    )


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def _normalize_health(value: Any, *, fallback_date: date | None, location: str) -> GarminDailyHealth:
    payload = dict(_mapping(value, location))
    raw_date = payload.get("date")
    metric_date = _date(raw_date, f"{location}.date") if raw_date is not None else fallback_date
    if metric_date is None:
        raise GarminResponseError(f"{location}.date is required")
    return GarminDailyHealth(
        date=metric_date,
        steps=_integer(payload.get("steps"), f"{location}.steps"),
        calories=_integer(payload.get("calories"), f"{location}.calories"),
        distance_meters=_number(payload.get("distance_meters"), f"{location}.distance_meters"),
        active_minutes=_integer(payload.get("active_minutes"), f"{location}.active_minutes"),
        floors_climbed=_number(payload.get("floors_climbed"), f"{location}.floors_climbed"),
        resting_heart_rate=_integer(payload.get("resting_hr"), f"{location}.resting_hr"),
        average_heart_rate=_integer(payload.get("avg_hr"), f"{location}.avg_hr"),
        maximum_heart_rate=_integer(payload.get("max_hr"), f"{location}.max_hr"),
        sleep_duration_minutes=_integer(payload.get("sleep_duration_minutes"), f"{location}.sleep_duration_minutes"),
        sleep_deep_minutes=_integer(payload.get("sleep_deep_minutes"), f"{location}.sleep_deep_minutes"),
        sleep_light_minutes=_integer(payload.get("sleep_light_minutes"), f"{location}.sleep_light_minutes"),
        sleep_rem_minutes=_integer(payload.get("sleep_rem_minutes"), f"{location}.sleep_rem_minutes"),
        sleep_awake_minutes=_integer(payload.get("sleep_awake_minutes"), f"{location}.sleep_awake_minutes"),
        sleep_score=_integer(payload.get("sleep_score"), f"{location}.sleep_score"),
        body_battery_maximum=_integer(payload.get("body_battery_max"), f"{location}.body_battery_max"),
        body_battery_minimum=_integer(payload.get("body_battery_min"), f"{location}.body_battery_min"),
        body_battery_end=_integer(payload.get("body_battery_end"), f"{location}.body_battery_end"),
        body_battery_charged=_integer(payload.get("body_battery_charged"), f"{location}.body_battery_charged"),
        body_battery_drained=_integer(payload.get("body_battery_drained"), f"{location}.body_battery_drained"),
        average_stress=_integer(payload.get("stress_avg"), f"{location}.stress_avg"),
        maximum_stress=_integer(payload.get("stress_max"), f"{location}.stress_max"),
        stress_rest_minutes=_integer(payload.get("stress_rest_duration_minutes"), f"{location}.stress_rest_duration_minutes"),
        hrv_weekly_average=_number(payload.get("hrv_weekly_avg"), f"{location}.hrv_weekly_avg"),
        hrv_last_night=_number(payload.get("hrv_last_night"), f"{location}.hrv_last_night"),
        hrv_status=_optional_string(payload.get("hrv_status"), f"{location}.hrv_status"),
        raw=payload,
    )


def _normalize_activity(value: Any, *, location: str) -> GarminActivity:
    payload = dict(_mapping(value, location))
    return GarminActivity(
        activity_id=_identifier(payload.get("activityId"), f"{location}.activityId"),
        name=_required_string(payload.get("activityName"), f"{location}.activityName"),
        activity_type=_required_string(payload.get("activityType"), f"{location}.activityType"),
        start_time_epoch_seconds=_integer(payload.get("startTimeInSeconds"), f"{location}.startTimeInSeconds"),
        duration_milliseconds=_duration_milliseconds(payload.get("duration"), f"{location}.duration"),
        calories=_integer(payload.get("calories"), f"{location}.calories"),
        average_heart_rate=_integer(payload.get("avgHeartRate"), f"{location}.avgHeartRate"),
        maximum_heart_rate=_integer(payload.get("maxHeartRate"), f"{location}.maxHeartRate"),
        distance_meters=_number(payload.get("distance"), f"{location}.distance"),
        elevation_gain_meters=_number(payload.get("elevationGain"), f"{location}.elevationGain"),
        elevation_loss_meters=_number(payload.get("elevationLoss"), f"{location}.elevationLoss"),
        active_sets=_integer(payload.get("activeSets"), f"{location}.activeSets"),
        total_exercise_repetitions=_integer(payload.get("totalExerciseReps"), f"{location}.totalExerciseReps"),
        summarized_exercise_sets=payload.get("summarizedExerciseSets"),
        raw=payload,
    )


def _normalize_activity_detail(value: Any, *, location: str) -> GarminActivityDetail:
    payload = dict(_mapping(value, location))
    return GarminActivityDetail(
        activity_id=_identifier(payload.get("activityId"), f"{location}.activityId"),
        raw=payload,
    )


def _mapping(value: Any, location: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise GarminResponseError(f"{location} must be a JSON object")
    return value


def _required_string(value: Any, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GarminResponseError(f"{location} must be a non-empty string")
    return value


def _optional_string(value: Any, location: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise GarminResponseError(f"{location} must be a string or null")
    return value


def _identifier(value: Any, location: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise GarminResponseError(f"{location} must be a string or integer")
    result = str(value).strip()
    if not result:
        raise GarminResponseError(f"{location} must not be empty")
    return result


def _integer(value: Any, location: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise GarminResponseError(f"{location} must be an integer or null")
    return int(value)


def _number(value: Any, location: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GarminResponseError(f"{location} must be numeric or null")
    return float(value)


def _date(value: Any, location: str) -> date:
    if not isinstance(value, str):
        raise GarminResponseError(f"{location} must be an ISO date")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise GarminResponseError(f"{location} must be an ISO date") from error


def _duration_milliseconds(value: Any, location: str) -> float | None:
    duration = _number(value, location)
    if duration is None:
        return None
    if duration <= 24 * 60 * 60:
        return duration * 1000
    return duration


def _safe_error(error: Exception) -> str:
    message = str(error).strip() or error.__class__.__name__
    return message[:2000]
