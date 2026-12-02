"""Stage 4's 'done when': a rename, a delete and a correction each leave the
record, the search index and any projected view saying the same thing.

Authority: the DATABASE is the record. The index and a projection's own text are
rebuilt from it. No projection is wired since 2 Dec 2026 (the Obsidian vault was
retired); the seam is exercised here with a stand-in that records what a view
would have been told."""
from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

TZ = ZoneInfo("UTC")
UID = uuid4()


class _Index:
    def __init__(self): self.cards = {}
    def remember(self, user_id, kind, entity_id, text): self.cards[(kind, entity_id)] = text
    def forget(self, kind, entity_id):
        self.cards.pop((kind, entity_id), None)
        return True


class _EffortRepo:
    def __init__(self): self.rows = {}
    def save(self, e):
        self.rows[e.id] = e
        return e
    def get(self, eid): return self.rows.get(eid)
    def get_by_title(self, uid, title):
        return next((e for e in self.rows.values() if e.title.lower() == title.strip().lower()), None)
    def list_all(self, uid): return list(self.rows.values())
    def delete(self, uid, eid): return self.rows.pop(eid, None) is not None
    def rename(self, uid, eid, title, path):
        from dataclasses import replace
        self.rows[eid] = replace(self.rows[eid], title=title, obsidian_path=path)
        return True


class _Projection:
    """What a view is told, in order. Answers as a clean, empty view would."""
    def __init__(self): self.calls = []
    def _note(self, name, *args):
        self.calls.append((name, args))
    def effort_created(self, effort): self._note("effort_created", effort.title)
    def effort_page_moved(self, old_path, effort, keep_old=False): self._note("effort_page_moved", old_path, effort.title)
    def effort_page_removed(self, path): self._note("effort_page_removed", path); return "removed"
    def page_exists(self, path): return False
    def capture_saved(self, capture, tasks=()): self._note("capture_saved", capture.id)
    def capture_assigned(self, capture): self._note("capture_assigned", capture.id)
    def research_saved(self, capture): self._note("research_saved", capture.id)
    def capture_erased(self, capture): self._note("capture_erased", capture.id); return []
    def tasks_changed(self, user_id): self._note("tasks_changed")
    def state_logged(self, log): self._note("state_logged", log.id)
    def tracking_changed(self, user_id): self._note("tracking_changed"); return True
    def tracking_entry_erased(self, user_id, day): self._note("tracking_entry_erased", day); return []


def test_a_rename_moves_the_record_the_index_and_the_view_together():
    from trellis.domain_focus_service import EffortService
    repo, index, view = _EffortRepo(), _Index(), _Projection()
    svc = EffortService(repo, projection=view, memory=index)
    effort = svc.find_or_create(UID, "Garden", datetime.now(timezone.utc))
    old_path = effort.obsidian_path

    renamed = svc.rename(UID, effort.id, "Orchard")
    assert repo.get(effort.id).title == "Orchard"                               # the record
    assert "Orchard" in index.cards[("effort", effort.id)] and "Garden" not in index.cards[("effort", effort.id)]
    assert ("effort_page_moved", (old_path, "Orchard")) in view.calls              # the view told, old page named
    assert renamed.obsidian_path != old_path                                     # no ghost under the old name


def test_a_delete_removes_the_record_the_index_entry_and_tells_the_view():
    from trellis.domain_focus_models import Capture, CaptureType
    from trellis.domain_focus_service import CaptureService
    capture = Capture(id=uuid4(), user_id=UID, raw="a thing I should not have said", capture_type=CaptureType.IDEA,
                      synthesis="Cleaned: a thing.", summary="A thing", effort_id=None,
                      created_at=datetime(2026, 3, 10, 9, 30, tzinfo=timezone.utc))

    class Repo:
        rows = {capture.id: capture}
        def get(self, uid, cid): return self.rows.get(cid)
        def delete(self, uid, cid): return self.rows.pop(cid, None) is not None

    index, view = _Index(), _Projection()
    index.remember(UID, "capture", capture.id, "a thing")

    result = CaptureService(Repo(), projection=view, memory=index).erase(UID, capture.id)
    assert result.erased and not result.left_in_vault and not result.uncertain
    assert Repo.rows == {} and index.cards == {}
    assert ("capture_erased", (capture.id,)) in view.calls


def test_a_correction_leaves_one_entry_on_the_right_day_everywhere():
    """'Actually, that was yesterday': the wrong entry is erased and the account
    is logged again with its real time. Afterwards the log holds it once — on
    the day it happened — and the view was told to rewrite the day it left."""
    from trellis.domain_sense_service import SenseService
    from trellis.domain_sense_tool import handle_log_state

    class Repo:
        def __init__(self): self.states, self.events = [], []
        def save_state(self, log):
            self.states.append(log)
            return log
        def save_event(self, event):
            self.events.append(event)
            return event
        def list_states_since(self, uid, *, since): return [s for s in self.states if s.felt_at >= since]
        def list_events_since(self, uid, *, since): return [e for e in self.events if e.occurred_at >= since]
        def last_period_start(self, uid): return None
        def entry_day(self, uid, eid): return next((s.felt_at for s in self.states if s.id == eid), None)
        def delete_state(self, uid, eid):
            before = len(self.states)
            self.states = [s for s in self.states if s.id != eid]
            return len(self.states) < before
        def delete_event(self, uid, eid): return False

    repo, view = Repo(), _Projection()
    svc = SenseService(repo, TZ, projection=view)
    now = datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc)                       # the 1st — logged on the wrong day

    handle_log_state(UID, {"note": "wiped out after the long run", "energy": 1}, now, sense_service=svc, tz=TZ)
    wrong = repo.states[0]

    assert svc.erase_entry(UID, wrong.id).erased                                # the correction: erase…
    handle_log_state(UID, {"note": "wiped out after the long run", "energy": 1, "felt_at": "2026-02-28T19:00"},
                     now, sense_service=svc, tz=TZ)                             # …and log it where it belongs

    assert [s.felt_at.date().isoformat() for s in repo.states] == ["2026-02-28"]            # the record
    assert ("tracking_entry_erased", (date(2026, 3, 1),)) in view.calls                      # the day it left, rewritten
