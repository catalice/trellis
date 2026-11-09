"""The Garmin session holder: one token, kept refreshed, never re-logged-in.

A rejected token is a stop. A failed request is named, not silently dropped.
"""
from __future__ import annotations

import json
import sys
import types
from datetime import date
from uuid import uuid4

import pytest

from trellis import infra_garmin
from trellis.infra_garmin import (
    DirectGarminSyncClient,
    GarminDirectService,
    GarminSession,
    GarminSessionFormatError,
    GarminSessionRejected,
    _daily_health_row,
    is_di_dump,
)


DI_DUMP = json.dumps({"di_token": "t1", "di_refresh_token": "r1", "di_client_id": "c"})
DI_DUMP_ROTATED = json.dumps({"di_token": "t2", "di_refresh_token": "r2", "di_client_id": "c"})
# What the 0.2.x era stored: base64 of a garth token list.
GARTH_DUMP = "W3sib2F1dGhfdG9rZW4iOiAieCJ9LCB7ImFjY2Vzc190b2tlbiI6ICJ5In1d"


class _Repo:
    def __init__(self, dump):
        self.dump = dump
        self.updated: list[str] = []
        self.disconnected: list[str] = []
        self.failures: list[str] = []

    def get_session_dump(self, user_id):
        return self.dump

    def update_session_dump(self, user_id, session_dump):
        self.updated.append(session_dump)

    def mark_disconnected(self, user_id, error):
        self.disconnected.append(error)

    def mark_sync_failure(self, user_id, error):
        self.failures.append(error)


class _Exceptions:
    """Stand-ins with the library's names, so the holder's except clauses bind."""
    class GarminConnectAuthenticationError(Exception): ...
    class GarminConnectTooManyRequestsError(Exception): ...
    class GarminConnectConnectionError(Exception): ...
    class GarminConnectNotFoundError(GarminConnectConnectionError): ...


class _Tokens:
    def __init__(self, dump):
        self.dump = dump

    def dumps(self):
        return self.dump


class _FakeGarmin:
    """A library client as the holder sees it. `script` decides what happens:
    login -> raise, rotate -> a refreshed dump after login."""
    constructed: list[dict] = []
    script: dict = {}

    def __init__(self, email=None, password=None, **kwargs):
        _FakeGarmin.constructed.append({"email": email, "password": password, **kwargs})
        self.client = _Tokens(None)
        self.logins: list[str] = []
        self.deleted: list[str] = []

    def login(self, tokenstore=None):
        self.logins.append(tokenstore)
        if "login_raises" in _FakeGarmin.script:
            raise _FakeGarmin.script["login_raises"]
        self.client.dump = _FakeGarmin.script.get("after_login", tokenstore)
        return None, None

    def get_workouts(self, start, limit):
        if "call_raises" in _FakeGarmin.script:
            raise _FakeGarmin.script["call_raises"]
        return [{"workoutId": 1}]

    def delete_workout(self, workout_id):
        self.deleted.append(workout_id)
        if "delete_raises" in _FakeGarmin.script:
            raise _FakeGarmin.script["delete_raises"]


@pytest.fixture
def fake_library(monkeypatch):
    """Install a fake `garminconnect` for the duration of one test."""
    _FakeGarmin.constructed = []
    _FakeGarmin.script = {}
    module = types.ModuleType("garminconnect")
    module.Garmin = _FakeGarmin
    exceptions = types.ModuleType("garminconnect.exceptions")
    for name in (
        "GarminConnectAuthenticationError", "GarminConnectTooManyRequestsError",
        "GarminConnectConnectionError", "GarminConnectNotFoundError",
    ):
        setattr(exceptions, name, getattr(_Exceptions, name))
    module.exceptions = exceptions
    monkeypatch.setitem(sys.modules, "garminconnect", module)
    monkeypatch.setitem(sys.modules, "garminconnect.exceptions", exceptions)
    return _FakeGarmin


# --- format -----------------------------------------------------------------

def test_di_dump_is_recognised_and_garth_dump_is_not():
    assert is_di_dump(DI_DUMP)
    assert not is_di_dump(GARTH_DUMP)
    assert not is_di_dump("")
    assert not is_di_dump(json.dumps({"di_token": ""}))


def test_an_old_format_session_is_refused_before_any_login(fake_library):
    repo = _Repo(GARTH_DUMP)
    with pytest.raises(GarminSessionFormatError) as refused:
        with GarminSession(repo).open(uuid4()):
            pass
    assert "trellis-garmin-setup" in str(refused.value)
    assert fake_library.constructed == []          # the library was never even built
    assert repo.disconnected == []                 # a format refusal is not a rejection


# --- credentials never reach the runtime client -------------------------------

def test_the_runtime_client_is_built_without_credentials(fake_library):
    repo = _Repo(DI_DUMP)
    with GarminSession(repo).open(uuid4()) as client:
        assert client.logins == [DI_DUMP]
    (built,) = fake_library.constructed
    assert built["email"] is None and built["password"] is None


# --- save-back ----------------------------------------------------------------

def test_a_rotated_token_is_saved_back_once(fake_library):
    fake_library.script["after_login"] = DI_DUMP_ROTATED
    repo = _Repo(DI_DUMP)
    with GarminSession(repo).open(uuid4()):
        pass
    assert repo.updated == [DI_DUMP_ROTATED]


def test_an_unchanged_token_is_not_rewritten(fake_library):
    repo = _Repo(DI_DUMP)
    with GarminSession(repo).open(uuid4()):
        pass
    assert repo.updated == []


# --- fail-stop ------------------------------------------------------------------

def test_a_rejected_token_disconnects_and_never_logs_in_again(fake_library):
    fake_library.script["login_raises"] = _Exceptions.GarminConnectAuthenticationError("401")
    repo = _Repo(DI_DUMP)
    with pytest.raises(GarminSessionRejected):
        with GarminSession(repo).open(uuid4()):
            pass
    assert len(repo.disconnected) == 1 and "rejected" in repo.disconnected[0]
    assert len(fake_library.constructed) == 1          # one attempt, no second login
    assert fake_library.constructed[0]["password"] is None


def test_a_rejection_mid_call_also_disconnects(fake_library):
    fake_library.script["call_raises"] = _Exceptions.GarminConnectAuthenticationError("401")
    repo = _Repo(DI_DUMP)
    service = GarminDirectService(GarminSession(repo))
    with pytest.raises(GarminSessionRejected):
        service.list_workouts(uuid4())
    assert len(repo.disconnected) == 1


def test_rate_limiting_is_recorded_and_not_retried(fake_library):
    fake_library.script["login_raises"] = _Exceptions.GarminConnectTooManyRequestsError("429")
    repo = _Repo(DI_DUMP)
    with pytest.raises(infra_garmin.GarminError):
        with GarminSession(repo).open(uuid4()):
            pass
    assert repo.failures and repo.disconnected == []   # a 429 is not a rejection
    assert len(fake_library.constructed) == 1


# --- writes ---------------------------------------------------------------------

def test_deleting_a_workout_that_is_already_gone_is_done(fake_library):
    fake_library.script["delete_raises"] = _Exceptions.GarminConnectNotFoundError("404")
    service = GarminDirectService(GarminSession(_Repo(DI_DUMP)))
    service.delete_workout(uuid4(), "123")             # no raise


# --- reads: a failed request is named ------------------------------------------

class _Readings:
    """Every request works except the ones named in `failing`."""
    def __init__(self, failing=()):
        self._failing = set(failing)

    def _call(self, name, value):
        if name in self._failing:
            raise RuntimeError("upstream timeout")
        return value

    def get_stats(self, d): return self._call("stats", {"totalSteps": 9000})
    def get_heart_rates(self, d): return self._call("heart_rate", {"restingHeartRate": 52})
    def get_sleep_data(self, d): return self._call("sleep", {"dailySleepDTO": {"sleepTimeSeconds": 25200}})
    def get_body_battery(self, a, b): return self._call("body_battery", [{"bodyBatteryValuesArray": [[0, 40], [1, 71]]}])
    def get_stress_data(self, d): return self._call("stress", {"avgStressLevel": 30})
    def get_hrv_data(self, d): return self._call("hrv", {"hrvSummary": {"lastNight": 55}})


def test_failed_requests_are_named_and_their_fields_left_out():
    row = _daily_health_row(_Readings(failing={"sleep", "hrv"}), "2026-03-10")
    assert row["unavailable"] == ["sleep", "hrv"]
    assert row["steps"] == 9000 and "sleep_duration_minutes" not in row and "hrv_last_night" not in row


def test_a_clean_fetch_carries_no_mark():
    row = _daily_health_row(_Readings(), "2026-03-10")
    assert "unavailable" not in row and row["sleep_duration_minutes"] == 420


def test_the_sync_client_refuses_a_stretch_longer_than_it_will_fetch(fake_library):
    client = DirectGarminSyncClient(GarminSession(_Repo(DI_DUMP)))
    with pytest.raises(ValueError):
        client.sync(uuid4(), date(2026, 1, 1), date(2026, 6, 1))
