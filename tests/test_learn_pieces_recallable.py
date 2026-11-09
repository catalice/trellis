"""A piece on a Learn map is recallable by meaning (9 Nov 2026): a story today
can find the background learned months ago on another map. One rule — every
piece, with its map and region — shared by embed-on-write and the rebuild."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from trellis.domain_learn_models import EntryKind, LearnEntry
from trellis.domain_learn_service import PIECE, LearnService
from test_learn import FakeRepo

UID = uuid4()
NOW = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)


class FakeMemory:
    def __init__(self):
        self.remembered = []
    def remember(self, user_id, entity_kind, entity_id, text):
        self.remembered.append((user_id, entity_kind, entity_id, text))


def test_a_piece_is_filed_with_its_map_and_region():
    memory = FakeMemory()
    svc = LearnService(FakeRepo(), ZoneInfo("UTC"), memory=memory)
    thread = svc.find_or_create_thread(UID, "The long story", NOW)
    entry = svc.add_entry(UID, thread, kind=EntryKind.MATERIAL, region="the first cities",
                          content="Writing began as accounting: tallies of grain and livestock.", now=NOW)
    assert memory.remembered == [(UID, PIECE, entry.id,
                                  "The long story · the first cities\n"
                                  "Writing began as accounting: tallies of grain and livestock.")]


def test_a_source_carries_its_title_into_the_index():
    memory = FakeMemory()
    svc = LearnService(FakeRepo(), ZoneInfo("UTC"), memory=memory)
    thread = svc.find_or_create_thread(UID, "The world now", NOW)
    svc.add_entry(UID, thread, kind=EntryKind.SOURCE, region="Iran and the Gulf",
                  content="Hormuz carries a fifth of the world's oil.", source_url="https://a.org/x",
                  source_title="Strait of Hormuz explained", now=NOW)
    (_, kind, _, text) = memory.remembered[0]
    assert kind == PIECE
    assert text.endswith("Hormuz carries a fifth of the world's oil.\nStrait of Hormuz explained")


def test_without_a_memory_the_piece_is_still_kept():
    svc = LearnService(FakeRepo(), ZoneInfo("UTC"))
    thread = svc.find_or_create_thread(UID, "A map", NOW)
    assert svc.add_entry(UID, thread, kind=EntryKind.MATERIAL, content="x", now=NOW).content == "x"


def test_the_rebuild_composes_the_same_text_as_the_write():
    """The script and embed-on-write share one function, so they can never drift."""
    assert LearnEntry.compose_embedding_text("Map", None, "piece", None) == "Map\npiece"
    assert LearnEntry.compose_embedding_text(None, None, "piece", "piece") == "piece"
