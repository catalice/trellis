"""News is a feed, not an archive. Three voices — the outlets' own feeds, the
Guardian by relevance in the window, the provider's news index — each this
week's and dated, merged so none shuts the others out.

Born of a live listing (9 Nov 2026): "Ukraine ceasefire talks" returned NHS pay
talks and a COP31 speech — the Guardian, newest-first, matching any one word,
answering alone.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx

from trellis.domain_focus_tool import handle_web_search
from trellis.infra_search import (
    DEFAULT_NEWS_FEEDS,
    FeedItem,
    NewsFeeds,
    SearchGateway,
    SearchResponse,
    SearchResult,
    merge_listings,
    parse_feed,
    rank_by_meaning,
)

TODAY = date(2026, 11, 9)
NOW = datetime(2026, 11, 9, 9, 0, tzinfo=timezone.utc)


def _reply(json):
    return SimpleNamespace(json=lambda: json, raise_for_status=lambda: None, text="")


def _routes(monkeypatch, *, get=None, post=None):
    calls = []
    def fake_get(url, **kw):
        calls.append(("GET", url, kw.get("params")))
        return get(url, kw.get("params") or {})
    def fake_post(url, **kw):
        calls.append(("POST", url, kw.get("json")))
        return post(url, kw.get("json") or {})
    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)
    return calls


def _r(title, url, published=""):
    return SearchResult(title, url, "", published)


# --- each voice is asked for this week's, and dated -----------------------------

class TestTheGuardianIsAskedForNews:
    def test_relevance_inside_the_window_not_newest_over_everything(self, monkeypatch):
        calls = _routes(monkeypatch, get=lambda url, p: _reply({"response": {"results": [
            {"webTitle": "Ukraine war briefing", "webUrl": "https://www.theguardian.com/a",
             "webPublicationDate": "2026-11-08T17:51:17Z", "sectionName": "World news",
             "fields": {"trailText": "Talks in Abu Dhabi"}}]}}))
        found = SearchGateway("", "gkey", today=lambda: TODAY).search("Ukraine ceasefire talks", source="news")
        params = calls[0][2]
        assert params["order-by"] == "relevance"
        assert params["from-date"] == "2026-11-02"
        (r,) = found.results
        assert r.published == "2026-11-08"
        assert r.snippet.startswith("The Guardian · World news")


class TestTheProviderIsAskedForNews:
    def test_this_week_and_the_date_is_kept(self, monkeypatch):
        calls = _routes(monkeypatch, post=lambda url, body: _reply({"results": [
            {"title": "Peace talks resume", "url": "https://www.cnbc.com/x", "content": "frag",
             "published_date": "Tue, 03 Nov 2026 14:00:00 GMT"}]}))
        found = SearchGateway("tkey", today=lambda: TODAY).search("Ukraine ceasefire talks", source="news")
        body = calls[0][2]
        assert body["topic"] == "news" and body["time_range"] == "week"
        assert body["include_answer"] is False
        assert found.results[0].published == "2026-11-03"

    def test_a_web_search_is_not_windowed(self, monkeypatch):
        calls = _routes(monkeypatch, post=lambda url, body: _reply({"results": [
            {"title": "T", "url": "https://a.org", "content": "c"}]}))
        SearchGateway("tkey").search("how do ports become capitals")
        assert "time_range" not in calls[0][2] and "topic" not in calls[0][2]


# --- the feeds: parsed, windowed, ranked by meaning -----------------------------

_RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>World</title>
<item><title>Russia rations petrol after strikes on refineries</title><link>https://ft.com/1</link>
<description>&lt;p&gt;Fuel shortages spread.&lt;/p&gt;</description><pubDate>Mon, 09 Nov 2026 16:37:52 GMT</pubDate></item>
<item><title>Seven best shows to stream this week</title><link>https://ft.com/2</link>
<description>Television.</description><pubDate>Fri, 06 Nov 2026 10:00:00 GMT</pubDate></item>
<item><title>An old piece</title><link>https://ft.com/3</link><pubDate>Mon, 12 Oct 2026 10:00:00 GMT</pubDate></item>
</channel></rss>"""

_ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>DW</title>
<entry><title>Fake news in Africa</title><link rel="alternate" href="https://dw.com/a"/>
<summary>Who decides what is true.</summary><updated>2026-11-09T15:56:00Z</updated></entry></feed>"""


class TestFeedsAreParsed:
    def test_rss_items_carry_title_link_clean_summary_and_day(self):
        items = parse_feed(_RSS)
        assert items[0] == FeedItem("Russia rations petrol after strikes on refineries", "https://ft.com/1",
                                    "Fuel shortages spread.", date(2026, 11, 9))
        assert items[2].summary == "" and items[2].published == date(2026, 10, 12)

    def test_atom_entries_too(self):
        (item,) = parse_feed(_ATOM)
        assert (item.url, item.published) == ("https://dw.com/a", date(2026, 11, 9))

    def test_a_feed_that_fails_is_skipped_and_the_rest_still_answer(self):
        def fetch(url):
            if "dead" in url:
                raise httpx.ConnectError("no route")
            return _RSS
        feeds = NewsFeeds(["https://dead.example/rss", "https://ft.com/rss"], fetch=fetch, clock=lambda: NOW)
        assert len(feeds.items()) == 3

    def test_fetched_once_within_the_quarter_hour_then_refreshed_behind_the_answer(self):
        import time
        calls = []
        def fetch(url):
            calls.append(url)
            return _RSS
        clock = [NOW]
        feeds = NewsFeeds(["https://ft.com/rss"], fetch=fetch, clock=lambda: clock[0])
        feeds.items(); feeds.items()
        assert len(calls) == 1
        clock[0] = NOW + timedelta(minutes=16)
        assert len(feeds.items()) == 3                           # the aged cache answers at once
        deadline = time.time() + 2
        while len(calls) < 2 and time.time() < deadline:
            time.sleep(0.01)
        assert len(calls) == 2                                   # and a refresh ran behind it


class _Embedder:
    """Query → a direction; each item → a direction; the match is which way it points."""
    def __init__(self, vectors):
        self._vectors = vectors
    def embed(self, texts):
        return [self._vectors.get(t.split(".")[0], [0.0, 1.0]) for t in texts]


class TestFeedItemsAreRankedByMeaning:
    def _items(self):
        return parse_feed(_RSS)

    def test_the_closest_in_meaning_comes_first_and_the_unrelated_is_dropped(self):
        items = self._items()
        embedder = _Embedder({
            "fuel shortages in Russia": [1.0, 0.0],
            "Russia rations petrol after strikes on refineries": [0.9, 0.1],
            "Seven best shows to stream this week": [0.0, 1.0],
            "An old piece": [0.5, 0.5],
        })
        ranked = rank_by_meaning("fuel shortages in Russia", items, embedder)
        assert [i.url for i in ranked] == ["https://ft.com/1", "https://ft.com/3"]

    def test_without_an_embedder_a_shared_word_newest_first(self):
        ranked = rank_by_meaning("petrol strikes", self._items(), None)
        assert [i.url for i in ranked] == ["https://ft.com/1"]

    def test_the_window_cuts_old_items_before_ranking(self):
        feeds = NewsFeeds(["https://ft.com/rss"], fetch=lambda url: _RSS, clock=lambda: NOW)
        found = feeds.search("old piece", since=TODAY - timedelta(days=7), max_results=5)
        assert found == ()                                      # 12 Oct is outside the week

    def test_a_feed_result_is_dated_and_names_its_outlet(self):
        feeds = NewsFeeds(["https://ft.com/rss"], fetch=lambda url: _RSS, clock=lambda: NOW)
        (r,) = feeds.search("petrol", since=TODAY - timedelta(days=7), max_results=5)
        assert (r.published, r.snippet) == ("2026-11-09", "ft.com · Fuel shortages spread.")


# --- the merge: no voice shuts the others out ------------------------------------

class TestTheVoicesAreMerged:
    def test_taken_in_turns_same_link_once_one_outlet_at_most_twice(self):
        feeds = (_r("f1", "https://bbc.co.uk/1"), _r("f2", "https://www.bbc.co.uk/2"), _r("f3", "https://bbc.co.uk/3"))
        guardian = (_r("g1", "https://theguardian.com/1"), _r("g2", "https://theguardian.com/2"))
        tavily = (_r("t1", "https://theguardian.com/1"), _r("t2", "https://cnbc.com/1"))
        merged = merge_listings([feeds, guardian, tavily], max_results=8)
        assert [r.title for r in merged] == ["f1", "g1", "f2", "g2", "t2"]   # t1 = g1's link; f3 = a third bbc

    def test_the_guardian_never_answers_alone_when_others_have_results(self, monkeypatch):
        _routes(monkeypatch,
                get=lambda url, p: _reply({"response": {"results": [
                    {"webTitle": f"g{i}", "webUrl": f"https://www.theguardian.com/{i}",
                     "webPublicationDate": "2026-11-09T00:00:00Z"} for i in range(8)]}}),
                post=lambda url, body: _reply({"results": [
                    {"title": "t1", "url": "https://www.cnbc.com/1", "content": "c", "published_date": "2026-11-09"}]}))
        feeds = NewsFeeds(["https://ft.com/rss"], fetch=lambda url: _RSS, clock=lambda: NOW)
        found = SearchGateway("tkey", "gkey", feeds=feeds, today=lambda: TODAY).search(
            "petrol", source="news", max_results=8)
        outlets = {r.url.split("/")[2] for r in found.results}
        assert "www.cnbc.com" in outlets and "ft.com" in outlets
        assert sum(1 for r in found.results if "theguardian" in r.url) == 2

    def test_no_voice_configured_still_reads_the_wires(self, monkeypatch):
        _routes(monkeypatch)                                    # any network call would raise
        feeds = NewsFeeds(["https://ft.com/rss"], fetch=lambda url: _RSS, clock=lambda: NOW)
        found = SearchGateway("", "", feeds=feeds, today=lambda: TODAY).search("petrol", source="news")
        assert [r.url for r in found.results] == ["https://ft.com/1"]

    def test_nothing_this_week_is_none_not_an_empty_listing(self, monkeypatch):
        _routes(monkeypatch)
        feeds = NewsFeeds(["https://ft.com/rss"], fetch=lambda url: _RSS, clock=lambda: NOW)
        assert SearchGateway("", "", feeds=feeds, today=lambda: TODAY).search("quantum", source="news") is None


# --- what the model is told --------------------------------------------------------

class TestTheListingIsDated:
    def test_each_dated_line_leads_with_its_day_and_news_asks_for_eight(self):
        asked = {}
        class Fake:
            def search(self, q, *, max_results=5, source="web"):
                asked["max_results"] = max_results
                return SearchResponse(q, (_r("Peace talks resume", "https://a.org/1", "2026-11-03"),
                                          _r("Undated page", "https://a.org/2")))
        reply = handle_web_search(uuid4(), {"query": "talks", "source": "news"}, NOW, web_search=Fake())
        assert asked["max_results"] == 8
        assert "- 2026-11-03 · Peace talks resume — https://a.org/1" in reply
        assert "- Undated page — https://a.org/2" in reply


def test_the_default_feeds_are_direct_publisher_feeds():
    """A Google News redirect cannot be read afterwards (the extractor fails on
    it) — so none of the defaults goes through an aggregator."""
    assert DEFAULT_NEWS_FEEDS and all("news.google" not in u for u in DEFAULT_NEWS_FEEDS)


def test_the_default_feeds_are_outlets_whose_articles_can_be_read():
    """A listing that can never be read is noise the model cites and then
    apologises for: the first brief (10 Nov 2026) cited the FT and the NYT
    and reached neither."""
    assert all(not any(p in u for p in ("nytimes", "ft.com")) for u in DEFAULT_NEWS_FEEDS)


# --- a Guardian article is read through the Guardian's own API -------------------

class TestReadingTheGuardian:
    ARTICLE = "https://www.theguardian.com/world/2026/nov/07/strait-of-hormuz-qatar-plan"

    def test_the_whole_body_arrives_as_full_text(self, monkeypatch):
        calls = _routes(monkeypatch, get=lambda url, p: _reply({"response": {"content": {
            "webUrl": self.ARTICLE, "webTitle": "Strait of Hormuz could reopen",
            "fields": {"headline": "Strait of Hormuz could reopen", "bodyText": "The whole article."}}}}))
        found = SearchGateway("tkey", "gkey").read(self.ARTICLE)
        assert found.basis == "full text" and found.text == "The whole article."
        assert found.title == "Strait of Hormuz could reopen"
        (call,) = calls          # the API, not the extractor
        assert call[0] == "GET" and call[1] == (
            "https://content.guardianapis.com/world/2026/nov/07/strait-of-hormuz-qatar-plan")
        assert call[2]["show-fields"] == "headline,bodyText"

    def test_without_a_guardian_key_the_extractor_is_tried(self, monkeypatch):
        calls = _routes(monkeypatch, post=lambda url, body: _reply({"results": [
            {"url": self.ARTICLE, "title": "T", "raw_content": "page"}]}))
        found = SearchGateway("tkey", "").read(self.ARTICLE)
        assert found.basis == "page text" and calls[0][0] == "POST"

    def test_an_api_miss_falls_through_to_the_extractor(self, monkeypatch):
        calls = _routes(monkeypatch,
                        get=lambda url, p: _reply({"response": {"status": "error"}}),
                        post=lambda url, body: _reply({"results": []}))
        assert SearchGateway("tkey", "gkey").read(self.ARTICLE) is None
        assert [c[0] for c in calls] == ["GET", "POST"]
