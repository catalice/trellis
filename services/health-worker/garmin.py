"""Garmin Connect integration for the Trellis health worker."""

from __future__ import annotations

import logging
import os
import queue
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

_pending: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()

MFA_TIMEOUT_SECS = 310
LOGIN_TIMEOUT_SECS = 60


def authenticate(email: str, password: str) -> dict[str, Any]:
    """Start Garmin authentication."""
    _cleanup_expired()

    session_id = str(uuid.uuid4())
    mfa_q: queue.Queue[str] = queue.Queue()
    result_q: queue.Queue[dict[str, Any]] = queue.Queue()
    mfa_event = threading.Event()

    with _lock:
        _pending[session_id] = {
            "mfa_queue": mfa_q,
            "result_queue": result_q,
            "created_at": datetime.utcnow(),
        }

    thread = threading.Thread(
        target=_login_thread,
        args=(email, password, session_id, mfa_q, result_q, mfa_event),
        daemon=True,
    )
    thread.start()

    deadline = datetime.utcnow() + timedelta(seconds=LOGIN_TIMEOUT_SECS)
    while datetime.utcnow() < deadline:
        if mfa_event.wait(timeout=0.3):
            return {"status": "mfa_required", "session_id": session_id}
        try:
            result = result_q.get_nowait()
            if result["status"] == "success":
                return result
            raise RuntimeError(result["error"])
        except queue.Empty:
            pass

    with _lock:
        _pending.pop(session_id, None)
    raise RuntimeError("Login timeout: Garmin did not respond in 60s")


def complete_mfa(session_id: str, mfa_code: str) -> dict[str, Any]:
    """Submit an MFA code for a pending Garmin authentication."""
    with _lock:
        session = _pending.get(session_id)

    if not session:
        raise RuntimeError("MFA session not found or expired. Please connect again.")

    session["mfa_queue"].put(mfa_code)

    deadline = datetime.utcnow() + timedelta(seconds=LOGIN_TIMEOUT_SECS)
    while datetime.utcnow() < deadline:
        try:
            result = session["result_queue"].get(timeout=0.3)
            if result["status"] == "success":
                return result
            raise RuntimeError(result["error"])
        except queue.Empty:
            pass

    raise RuntimeError("MFA timeout: authentication did not complete in 60s")


def fetch_metrics(session_dump: str, start_date: date, end_date: date) -> list[dict]:
    """Fetch daily health metrics from Garmin for a date range."""
    garmin = _garmin_from_session(session_dump)
    results: list[dict[str, Any]] = []

    current = start_date
    total = (end_date - start_date).days + 1
    day_num = 0

    while current <= end_date:
        day_num += 1
        date_str = current.isoformat()
        logger.info("[%d/%d] Fetching Garmin health metrics for %s", day_num, total, date_str)
        results.append(_fetch_daily_health_from_client(garmin, date_str, include_date=True))
        current += timedelta(days=1)

    return results


def fetch_recent_activities(
    session_dump: str,
    limit: int = 10,
    metric_date: str | None = None,
) -> list[dict]:
    """Fetch recent Garmin activities or activities for a specific ISO date."""
    garmin = _garmin_from_session(session_dump)
    if metric_date:
        logger.info("Fetching Garmin activities for %s", metric_date)
        activities = garmin.get_activities_by_date(metric_date, metric_date)
    else:
        logger.info("Fetching %d recent Garmin activities", limit)
        activities = garmin.get_activities(0, limit)

    if not isinstance(activities, list):
        logger.warning("Garmin activities response was %s, expected list", type(activities).__name__)
        return []

    records: list[dict[str, Any]] = []
    for activity in activities[:limit]:
        if not isinstance(activity, dict):
            continue
        activity_id = activity.get("activityId")
        if not activity_id:
            continue
        try:
            records.append(_normalize_activity(activity))
        except Exception as error:
            logger.warning("Skipping malformed Garmin activity %s: %s", activity_id, error)
    return records


def fetch_activity_detail(session_dump: str, activity_id: str) -> dict[str, Any]:
    """Fetch Garmin activity detail, split and set payloads for one activity."""
    garmin = _garmin_from_session(session_dump)
    result: dict[str, Any] = {"activityId": activity_id}

    for key, method_name in (
        ("activity", "get_activity"),
        ("details", "get_activity_details"),
        ("splits", "get_activity_splits"),
        ("splitSummaries", "get_activity_split_summaries"),
        ("typedSplits", "get_activity_typed_splits"),
        ("exerciseSets", "get_activity_exercise_sets"),
    ):
        try:
            method = getattr(garmin, method_name)
            result[key] = method(activity_id)
        except Exception as error:
            logger.warning("Garmin %s failed for activity %s: %s", method_name, activity_id, error)
            result[f"{key}Error"] = str(error)[:300]

    return result


def _fetch_daily_health_from_client(
    garmin: Any,
    metric_date: str,
    *,
    include_date: bool,
) -> dict[str, Any]:
    row: dict[str, Any] = {"date": metric_date} if include_date else {}
    # A request that fails is named in row["unavailable"]: the caller must be
    # able to tell "Garmin has no reading" from "we couldn't ask".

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
    except Exception as error:
        logger.warning("Garmin activity stats failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("stats")

    try:
        hr = garmin.get_heart_rates(metric_date)
        if hr:
            row["resting_hr"] = hr.get("restingHeartRate")
            row["avg_hr"] = hr.get("averageHeartRate")
            row["max_hr"] = hr.get("maxHeartRate")
    except Exception as error:
        logger.warning("Garmin heart rate failed for %s: %s", metric_date, error)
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
    except Exception as error:
        logger.warning("Garmin sleep failed for %s: %s", metric_date, error)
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
    except Exception as error:
        logger.warning("Garmin body battery failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("body_battery")

    try:
        stress = garmin.get_stress_data(metric_date)
        if stress:
            row["stress_avg"] = stress.get("avgStressLevel")
            row["stress_max"] = stress.get("maxStressLevel")
            row["stress_rest_duration_minutes"] = _seconds_to_minutes(
                stress.get("restStressDuration")
            )
    except Exception as error:
        logger.warning("Garmin stress failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("stress")

    try:
        hrv = garmin.get_hrv_data(metric_date)
        if hrv:
            summary = hrv.get("hrvSummary") or {}
            row["hrv_weekly_avg"] = summary.get("weeklyAvg")
            row["hrv_last_night"] = _first_present(
                summary,
                "lastNight",
                "lastNightAvg",
                "lastNightAverage",
            )
            row["hrv_status"] = summary.get("hrvStatusText")
    except Exception as error:
        logger.warning("Garmin HRV failed for %s: %s", metric_date, error)
        row.setdefault("unavailable", []).append("hrv")

    return row


def _normalize_activity(activity: dict[str, Any]) -> dict[str, Any]:
    activity_type = activity.get("activityType") or {}
    if not isinstance(activity_type, dict):
        activity_type = {}

    return {
        "activityId": activity.get("activityId"),
        "activityName": activity.get("activityName", "Unknown"),
        "activityType": (
            activity_type.get("typeKey")
            or activity_type.get("displayValue")
            or "Unknown"
        ),
        "startTimeInSeconds": _start_time_seconds(
            activity.get("startTimeGMT"), activity.get("startTimeLocal")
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


def _login_thread(
    email: str,
    password: str,
    session_id: str,
    mfa_queue: "queue.Queue[str]",
    result_queue: "queue.Queue[dict[str, Any]]",
    mfa_needed_event: threading.Event,
) -> None:
    from garminconnect import Garmin

    def prompt_mfa() -> str:
        logger.info("Garmin MFA required for pending session")
        mfa_needed_event.set()
        try:
            return mfa_queue.get(timeout=MFA_TIMEOUT_SECS)
        except queue.Empty as error:
            raise RuntimeError("MFA timeout: code not provided in time") from error

    try:
        garmin = Garmin(email=email, password=password)
        _apply_browser_headers(garmin)
        garmin.garth.login(email, password, prompt_mfa=prompt_mfa)
        result_queue.put({"status": "success", "session_dump": garmin.garth.dumps()})
    except Exception as error:
        detail = _redact(str(error), email, password)
        logger.warning("Garmin login failed: %s", detail)
        result_queue.put({"status": "error", "error": detail})
    finally:
        with _lock:
            _pending.pop(session_id, None)


def _garmin_from_session(session_dump: str) -> Any:
    from garminconnect import Garmin

    garmin = Garmin()
    garmin.garth.loads(session_dump)
    _apply_browser_headers(garmin)
    profile = garmin.garth.profile
    garmin.display_name = profile.get("displayName")
    garmin.full_name = profile.get("fullName")
    return garmin


def _apply_browser_headers(garmin: Any) -> None:
    garmin.garth.sess.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            "origin": "https://sso.garmin.com",
            "referer": "https://sso.garmin.com/",
        }
    )


def _cleanup_expired() -> None:
    cutoff = datetime.utcnow() - timedelta(minutes=10)
    with _lock:
        expired = [
            session_id
            for session_id, session in _pending.items()
            if session["created_at"] < cutoff
        ]
        for session_id in expired:
            del _pending[session_id]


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
    shifted late-evening workouts onto the wrong day for any non-UTC user.
    Fractional seconds are stripped properly (".replace('.0','')" once mangled
    millisecond stamps like "…00.000" into unparseable strings)."""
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


def _redact(message: str, *secrets: Any) -> str:
    result = message
    for secret in secrets:
        if isinstance(secret, str) and secret:
            result = result.replace(secret, "[redacted]")
    return result
