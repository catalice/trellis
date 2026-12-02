"""'Erased' means: the record and its search entry are gone — and what is still
held elsewhere is SAID. A projection, when one is wired, is told to remove its
text too; anything written by hand there is never touched, and is named instead.
(No projection is wired since 2 Dec 2026; the seam is exercised with stand-ins.)"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from trellis.core_actions import Status, status_of
from trellis.domain_focus_models import Capture, CaptureType
from trellis.domain_focus_service import CaptureService, Erased, TaskService
from trellis.domain_focus_tool import _erased_message
from trellis.domain_sense_service import SenseService

NOW = datetime(2026, 3, 10, 9, 30, tzinfo=timezone.utc)


def _capture(raw="the secret thing I should not have said", summary="A private thought", effort_id=None,
             synthesis="Cleaned up: a private thought."):
    return Capture(id=uuid4(), user_id=uuid4(), raw=raw, capture_type=CaptureType.IDEA,
                   synthesis=synthesis, summary=summary, effort_id=effort_id, created_at=NOW)


class _Repo:
    def __init__(self, capture): self.capture, self.deleted = capture, []
    def get(self, user_id, capture_id): return self.capture if capture_id == self.capture.id else None
    def delete(self, user_id, capture_id):
        self.deleted.append(capture_id)
        return capture_id == self.capture.id


class _Memory:
    def __init__(self): self.forgot = []
    def forget(self, kind, entity_id):
        self.forgot.append((kind, entity_id))
        return True


class _Projection:
    """A projection stand-in: records what it was told to erase and answers with
    the pages it could NOT clean (text changed by hand)."""
    def __init__(self, left=()): self.erased, self.left = [], list(left)
    def capture_erased(self, capture):
        self.erased.append(capture.id)
        return list(self.left)


class TestEraseSaysWhatItDidAndWhatRemains:
    def test_record_search_entry_and_projected_text_all_go(self):
        capture, memory, projection = _capture(), _Memory(), _Projection()
        result = CaptureService(_Repo(capture), projection=projection, memory=memory).erase(capture.user_id, capture.id)
        assert result.erased and result.left_in_vault == () and result.uncertain == ()
        assert memory.forgot == [("capture", capture.id)] and projection.erased == [capture.id]

    def test_with_no_projection_wired_the_record_and_index_still_go(self):
        capture, memory = _capture(), _Memory()
        result = CaptureService(_Repo(capture), memory=memory).erase(capture.user_id, capture.id)
        assert result.erased and result.left_in_vault == () and result.uncertain == ()
        assert memory.forgot == [("capture", capture.id)]

    def test_a_page_edited_by_hand_is_left_and_named(self):
        capture = _capture()
        result = CaptureService(_Repo(capture), projection=_Projection(left=["Calendar/Captures/2026-03-10.md"]),
                                memory=_Memory()).erase(capture.user_id, capture.id)
        assert result.erased and result.left_in_vault == ("Calendar/Captures/2026-03-10.md",)

    def test_the_reply_discloses_what_trellis_still_holds(self):
        clean = _erased_message(Erased(erased=True))
        assert status_of(clean) is Status.SUCCEEDED
        for still_held in ("conversation", "backup", "action log"):
            assert still_held in clean.lower()
        partial = _erased_message(Erased(erased=True, left_in_vault=("Calendar/Captures/2026-03-10.md",)))
        assert status_of(partial) is Status.PARTIAL and "2026-03-10" in partial


class TestATrackingEntryIsErasedFromTheDayItWasIn:
    def test_the_service_erases_from_the_day_the_entry_was_felt(self):
        january = datetime(2026, 1, 12, 9, 0, tzinfo=timezone.utc)
        entry_id, seen = uuid4(), []

        class Repo:
            def entry_day(self, user_id, eid): return january if eid == entry_id else None
            def delete_state(self, user_id, eid): return eid == entry_id
            def delete_event(self, user_id, eid): return False

        class Projection:
            def tracking_entry_erased(self, user_id, day): seen.append(day)
            def tracking_changed(self, user_id): seen.append("current")

        assert SenseService(Repo(), ZoneInfo("UTC"), projection=Projection()).delete_entry(uuid4(), entry_id)
        assert seen == [january.date()]


class TestEraseNeverClaimsMoreThanItDid:
    """The receipt carries each store's own result. Where removal failed, or
    can't be established, the erase is PARTIAL and says what remains or is
    uncertain — it never reports a clean erase it cannot vouch for."""

    def test_a_search_entry_that_could_not_be_removed_is_said(self):
        class IndexDown:
            def forget(self, kind, entity_id): return False        # the delete failed

        capture = _capture()
        result = CaptureService(_Repo(capture), memory=IndexDown()).erase(capture.user_id, capture.id)
        assert result.erased and result.uncertain == ("the search index",)
        message = _erased_message(result)
        assert status_of(message) is Status.PARTIAL
        assert "search" in message.lower() and "and its search entry" not in message

    def test_a_projection_that_blew_up_makes_the_erase_partial_not_clean(self):
        class Exploding:
            def capture_erased(self, capture): raise OSError(28, "No space left on device")

        capture = _capture()
        result = CaptureService(_Repo(capture), projection=Exploding(), memory=_Memory()).erase(capture.user_id, capture.id)
        assert result.erased and result.uncertain == ("the projected pages",)
        assert status_of(_erased_message(result)) is Status.PARTIAL

    def test_the_real_index_reports_a_failed_delete(self):
        from trellis.infra_memory import MemoryIndex

        class Down:
            def connect(self): raise ConnectionError("database is down")

        assert MemoryIndex(Down(), embedder=None).forget("capture", uuid4()) is False

    def test_a_tracking_page_that_could_not_be_rewritten_makes_the_erase_partial(self):
        january = datetime(2026, 1, 12, 9, 0, tzinfo=timezone.utc)

        class Repo:
            def entry_day(self, user_id, eid): return january
            def delete_state(self, user_id, eid): return True
            def delete_event(self, user_id, eid): return False

        class Projection:
            def tracking_entry_erased(self, user_id, day): return ["Calendar/Tracking/History/2026-01.md"]

        result = SenseService(Repo(), ZoneInfo("UTC"), projection=Projection()).erase_entry(uuid4(), uuid4())
        assert result.erased and any("2026-01" in page for page in result.uncertain)
        message = _erased_message(result)
        assert status_of(message) is Status.PARTIAL and "2026-01" in message

    def test_a_task_whose_search_entry_could_not_be_removed_is_said_too(self):
        class Repo:
            def delete(self, user_id, task_id): return True

        class IndexDown:
            def forget(self, kind, entity_id): return False

        result = TaskService(Repo(), ZoneInfo("UTC"), memory=IndexDown()).erase(uuid4(), uuid4())
        assert result.uncertain == ("the search index",)
        assert status_of(_erased_message(result)) is Status.PARTIAL
