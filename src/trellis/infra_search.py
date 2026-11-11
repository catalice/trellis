"""
Web search — Trellis's window onto the outside world (read-only).

Swappable by design: everything depends on the WebSearch protocol, so adding
another provider (Brave, Allerac, Claude-native) is one new class here plus a
one-line change in core_main. Nothing else in Trellis knows or cares who searches.

Current implementation: Tavily (https://tavily.com) — an AI-native search API.
Free tier ~1000 searches/month; each basic search is 1 credit.

Two different things come back, and they are never mixed up:
  search — a LISTING: titles, links, fragments. Enough to choose a source, never
           enough to explain from. The provider's synthesised answer is not
           requested: it is another model's recall, not a source.
  read   — the SOURCE'S OWN TEXT, labelled with how much of it was reached
           (full text, abstract only, registry record, page text).

News is a feed, not an archive (9 Nov 2026). Three voices answer a news query
and are merged, each dated and bounded to the last seven days: the outlets'
own feeds (keyless, ranked locally by meaning against the query), the Guardian
by relevance inside the window, and the search provider's news index. No one
voice shuts the others out, and no outlet takes more than two of the slots.
Before this, the Guardian answered alone, newest-first, matching any word of
the query — "Ukraine ceasefire talks" returned NHS pay talks — and the provider
was asked without a window and its dates were dropped.
"""
from __future__ import annotations

import logging
import re
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Protocol, Sequence
from urllib.parse import urlsplit

import httpx

_log = logging.getLogger(__name__)

_TAVILY_URL = "https://api.tavily.com/search"
_TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
_TIMEOUT = 20.0


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    published: str = ""      # YYYY-MM-DD when the source said; "" when it didn't


@dataclass(frozen=True)
class SearchResponse:
    query: str
    results: tuple[SearchResult, ...]


# How much of a source was actually reached. Said out loud with the text, and
# kept with a saved reference: an abstract is not the paper.
FULL_TEXT = "full text"
ABSTRACT = "abstract only"
REGISTRY = "registry record"
PAGE = "page text"


@dataclass(frozen=True)
class SourceText:
    url: str
    title: str
    text: str
    basis: str


class WebSearch(Protocol):
    def search(self, query: str, *, max_results: int = 5, source: str = "web") -> SearchResponse | None: ...
    def read(self, url: str) -> SourceText | None: ...


NEWS_WINDOW_DAYS = 7
_PER_OUTLET = 2          # slots one outlet may take in a merged news listing


class SearchGateway:
    """One door to the outside world, many sources behind it: web (Tavily),
    news (the outlets' feeds + the Guardian + Tavily's news index, merged),
    pubmed (NCBI), scholar (OpenAlex), trials (ClinicalTrials.gov). The keyless
    sources work even with no Tavily key — a fresh install can cite papers and
    read the wires on day one."""

    def __init__(self, api_key: str, guardian_key: str = "", *,
                 feeds: "NewsFeeds | None" = None, today: "callable | None" = None) -> None:
        self._api_key = api_key
        self._guardian_key = guardian_key
        self._feeds = feeds
        self._today = today or (lambda: datetime.now(timezone.utc).date())
        self._read: dict[str, SourceText] = {}     # the last few sources, so paging doesn't re-fetch

    def search(self, query: str, *, max_results: int = 5, source: str = "web") -> SearchResponse | None:
        if source == "pubmed":
            return pubmed_search(query, max_results=max_results)
        if source == "scholar":
            return openalex_search(query, max_results=max_results)
        if source == "trials":
            return clinical_trials_search(query, max_results=max_results)
        if source == "news":
            return self._news(query, max_results=max_results)
        return self._tavily(query, max_results=max_results, source=source)

    def _news(self, query: str, *, max_results: int) -> SearchResponse | None:
        """Three voices, each this week's and dated, merged in turns so none
        shuts the others out; one outlet takes at most two slots."""
        since = self._today() - timedelta(days=NEWS_WINDOW_DAYS)
        asks = []
        if self._feeds is not None:
            asks.append(lambda: self._feeds.search(query, since=since, max_results=max_results))
        if self._guardian_key:
            asks.append(lambda: _results(guardian_search(query, self._guardian_key,
                                                         max_results=max_results, since=since)))
        asks.append(lambda: _results(self._tavily(query, max_results=max_results, source="news")))
        with ThreadPoolExecutor(max_workers=len(asks)) as pool:   # the voices are asked at once
            voices = [v for v in pool.map(lambda ask: ask(), asks)]
        merged = merge_listings(voices, max_results=max_results)
        return SearchResponse(query=query, results=merged) if merged else None

    def read(self, url: str) -> SourceText | None:
        """The source's own text. Papers, trials and DOIs go to their keyless
        registries; any other page goes through the search provider's extractor
        — Trellis itself never opens an arbitrary address. None = not reached."""
        ref = url.strip()
        if ref not in self._read:
            found = self._reach(ref)
            if found is None:
                return None
            if len(self._read) >= 8:
                self._read.pop(next(iter(self._read)))
            self._read[ref] = found
        return self._read[ref]

    def _reach(self, ref: str) -> SourceText | None:
        if m := re.search(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d+)", ref) or re.fullmatch(r"(\d{4,9})", ref):
            return pubmed_read(m.group(1))
        if m := re.search(r"(NCT\d{8})", ref, re.IGNORECASE):
            return clinical_trial_read(m.group(1).upper())
        if "doi.org/" in ref or "openalex.org/" in ref:
            found = openalex_read(ref)
            if found is not None:
                return found
        if not ref.lower().startswith(("http://", "https://")):
            return None
        if self._guardian_key and _GUARDIAN_ARTICLE.search(ref):
            found = guardian_read(ref, self._guardian_key)
            if found is not None:
                return found
        return self._extract(ref)

    def _extract(self, url: str) -> SourceText | None:
        if not self._api_key:
            return None
        try:
            response = httpx.post(
                _TAVILY_EXTRACT_URL,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={"urls": [url]},
                timeout=_TIMEOUT * 2,
            )
            response.raise_for_status()
            found = (response.json().get("results") or [])
        except Exception:
            _log.warning("extract failed for %r", url[:80], exc_info=True)
            return None
        text = str(found[0].get("raw_content") or "").strip() if found else ""
        if not text:
            return None
        return SourceText(url=url, title=str(found[0].get("title") or "").strip(), text=text, basis=PAGE)

    def _tavily(self, query: str, *, max_results: int, source: str) -> SearchResponse | None:
        if not self._api_key:
            return None
        try:
            body = {
                "query": query[:400],
                "max_results": max(1, min(10, max_results)),
                "include_answer": False,        # another model's recall is not a source
                "search_depth": "basic",
            }
            if source == "news":
                # News is a feed, not an archive: this week's, and dated.
                body["topic"] = "news"
                body["time_range"] = "week"
            response = httpx.post(
                _TAVILY_URL,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=body,
                timeout=_TIMEOUT,
            )
            response.raise_for_status()
            data = response.json()
        except Exception:
            _log.warning("TavilySearch failed for %r", query[:60], exc_info=True)
            return None

        results = tuple(
            SearchResult(
                title=str(r.get("title", "")).strip(),
                url=str(r.get("url", "")).strip(),
                snippet=str(r.get("content", "")).strip(),
                published=_day(r.get("published_date")),
            )
            for r in data.get("results", [])
            if r.get("url")
        )
        return SearchResponse(query=query, results=results) if results else None


def _day(raw) -> str:
    """A date as the source gave it ('Tue, 03 Nov 2026 …', ISO, or nothing) → YYYY-MM-DD or ''."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return text[:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text[:10]) else ""


# ---------------------------------------------------------------------------
# PubMed — peer-reviewed citations via NCBI E-utilities (free, no key).
# Source-in-truth's best friend: every result is a real, linkable paper.
# ---------------------------------------------------------------------------

_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


def pubmed_search(query: str, *, max_results: int = 5) -> SearchResponse | None:
    try:
        ids_resp = httpx.get(
            f"{_EUTILS}/esearch.fcgi",
            params={
                "db": "pubmed", "term": query[:300], "retmode": "json",
                "retmax": max(1, min(10, max_results)), "sort": "relevance",
            },
            timeout=_TIMEOUT,
        )
        ids_resp.raise_for_status()
        ids = ids_resp.json().get("esearchresult", {}).get("idlist", [])
        if not ids:
            return None
        summary_resp = httpx.get(
            f"{_EUTILS}/esummary.fcgi",
            params={"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
            timeout=_TIMEOUT,
        )
        summary_resp.raise_for_status()
        docs = summary_resp.json().get("result", {})
    except Exception:
        _log.warning("pubmed_search failed for %r", query[:60], exc_info=True)
        return None

    results = []
    for pmid in ids:
        doc = docs.get(pmid) or {}
        if not doc.get("title"):
            continue
        authors = ", ".join(
            a.get("name", "") for a in (doc.get("authors") or [])[:3] if a.get("name")
        )
        bits = [b for b in (
            doc.get("fulljournalname") or doc.get("source"),
            doc.get("pubdate"), authors,
        ) if b]
        results.append(SearchResult(
            title=str(doc["title"]).strip(),
            url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            snippet=" · ".join(bits),
        ))
    if not results:
        return None
    return SearchResponse(query=query, results=tuple(results))


def _flat(element) -> str:
    return " ".join("".join(element.itertext()).split()) if element is not None else ""


def pubmed_read(pmid: str) -> SourceText | None:
    """The paper itself: the open full text when PubMed Central holds it — the
    qualification that matters is often in the methods or results — otherwise
    the abstract, and the label says which."""
    url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
    try:
        resp = httpx.get(f"{_EUTILS}/efetch.fcgi",
                         params={"db": "pubmed", "id": pmid, "retmode": "xml"}, timeout=_TIMEOUT)
        resp.raise_for_status()
        article = ET.fromstring(resp.text).find(".//PubmedArticle")
    except Exception:
        _log.warning("pubmed_read failed for %s", pmid, exc_info=True)
        return None
    if article is None:
        return None
    title = _flat(article.find(".//ArticleTitle"))
    parts = []
    for block in article.findall(".//Abstract/AbstractText"):
        label = (block.get("Label") or "").strip()
        parts.append(f"{label}: {_flat(block)}" if label else _flat(block))
    abstract = "\n\n".join(p for p in parts if p)

    pmc = next((_flat(i) for i in article.findall(".//ArticleIdList/ArticleId") if i.get("IdType") == "pmc"), "")
    if pmc:
        body = _pmc_body(pmc)
        if body:
            return SourceText(url=url, title=title, basis=FULL_TEXT,
                              text=(f"ABSTRACT\n{abstract}\n\n" if abstract else "") + body)
    if not abstract:
        return None
    return SourceText(url=url, title=title, text=abstract, basis=ABSTRACT)


def _pmc_body(pmcid: str) -> str:
    try:
        resp = httpx.get(f"{_EUTILS}/efetch.fcgi",
                         params={"db": "pmc", "id": pmcid.upper().removeprefix("PMC"), "retmode": "xml"},
                         timeout=_TIMEOUT * 2)
        resp.raise_for_status()
        body = ET.fromstring(resp.text).find(".//body")
    except Exception:
        _log.warning("pmc full text failed for %s", pmcid, exc_info=True)
        return ""
    if body is None:
        return ""
    sections = []
    for sec in body.findall("./sec") or [body]:
        heading = _flat(sec.find("./title")).upper()
        paragraphs = [_flat(p) for p in sec.iter("p")]
        text = "\n".join(p for p in paragraphs if p)
        if text:
            sections.append(f"{heading}\n{text}" if heading else text)
    return "\n\n".join(sections)


def openalex_read(ref: str) -> SourceText | None:
    """A scholarly work by DOI or OpenAlex id — its abstract, when one is held."""
    key = ref.strip()
    if "openalex.org/" in key:
        key = key.rsplit("/", 1)[-1]
    try:
        resp = httpx.get(f"https://api.openalex.org/works/{key}", timeout=_TIMEOUT)
        resp.raise_for_status()
        work = resp.json()
    except Exception:
        _log.warning("openalex_read failed for %r", ref[:80], exc_info=True)
        return None
    index = work.get("abstract_inverted_index") or {}
    words = sorted((pos, word) for word, places in index.items() for pos in places)
    abstract = " ".join(word for _, word in words)
    if not abstract:
        return None
    return SourceText(url=ref, title=str(work.get("display_name") or "").strip(), text=abstract, basis=ABSTRACT)


def clinical_trial_read(nct: str) -> SourceText | None:
    try:
        resp = httpx.get(f"https://clinicaltrials.gov/api/v2/studies/{nct}", timeout=_TIMEOUT)
        resp.raise_for_status()
        proto = resp.json().get("protocolSection") or {}
    except Exception:
        _log.warning("clinical_trial_read failed for %s", nct, exc_info=True)
        return None
    describe = proto.get("descriptionModule") or {}
    design = proto.get("designModule") or {}
    outcomes = (proto.get("outcomesModule") or {}).get("primaryOutcomes") or []
    enrolment = (design.get("enrollmentInfo") or {}).get("count")
    blocks = [
        ("STATUS", (proto.get("statusModule") or {}).get("overallStatus", "")),
        ("DESIGN", " · ".join(str(b) for b in (design.get("studyType"), ", ".join(design.get("phases") or []),
                                                f"{enrolment} enrolled" if enrolment else "") if b)),
        ("SUMMARY", describe.get("briefSummary", "")),
        ("DETAIL", describe.get("detailedDescription", "")),
        ("PRIMARY OUTCOMES", "\n".join(f"- {o.get('measure', '')} ({o.get('timeFrame', '')})" for o in outcomes)),
        ("ELIGIBILITY", (proto.get("eligibilityModule") or {}).get("eligibilityCriteria", "")),
        ("RESULTS", "Posted on the registry page." if resp.json().get("hasResults") else "None posted."),
    ]
    text = "\n\n".join(f"{name}\n{str(body).strip()}" for name, body in blocks if str(body).strip())
    if not text:
        return None
    title = str((proto.get("identificationModule") or {}).get("briefTitle") or "").strip()
    return SourceText(url=f"https://clinicaltrials.gov/study/{nct}", title=title, text=text, basis=REGISTRY)


def guardian_search(query: str, api_key: str, *, max_results: int = 5,
                    since: date | None = None) -> SearchResponse | None:
    """The Guardian Open Platform — quality journalism, structured, citable.
    By RELEVANCE inside a window: relevance over the whole archive is an archive
    search, and newest-first matches any one word of the query (a 'talks' query
    returned NHS pay talks). Relevance within the last week is a news search."""
    params = {"q": query[:300], "api-key": api_key,
              "page-size": max(1, min(10, max_results)),
              "order-by": "relevance",
              "show-fields": "trailText"}
    if since is not None:
        params["from-date"] = since.isoformat()
    try:
        resp = httpx.get("https://content.guardianapis.com/search", params=params, timeout=_TIMEOUT)
        resp.raise_for_status()
        items = (resp.json().get("response") or {}).get("results") or []
    except Exception:
        _log.warning("guardian_search failed for %r", query[:60], exc_info=True)
        return None
    results = tuple(
        SearchResult(
            title=str(i.get("webTitle", "")).strip(),
            url=str(i.get("webUrl", "")).strip(),
            snippet=" · ".join(b for b in (
                "The Guardian",
                i.get("sectionName"),
                str((i.get("fields") or {}).get("trailText", "")).strip()[:160],
            ) if b),
            published=_day(i.get("webPublicationDate")),
        )
        for i in items if i.get("webUrl")
    )
    return SearchResponse(query=query, results=results) if results else None


_GUARDIAN_ARTICLE = re.compile(r"^https?://(www\.)?theguardian\.com/(?P<path>[^?#]+)")


def guardian_read(url: str, api_key: str) -> SourceText | None:
    """A Guardian article's whole body from the Guardian's own API — the page
    itself refuses the extractor, and the API hands over the full text with the
    same key the search uses. None = not an article, or not reached."""
    m = _GUARDIAN_ARTICLE.search(url.strip())
    if not m:
        return None
    path = m.group("path").strip("/")
    params = {"api-key": api_key, "show-fields": "headline,bodyText"}
    try:
        resp = httpx.get(f"https://content.guardianapis.com/{path}", params=params, timeout=_TIMEOUT)
        resp.raise_for_status()
        content = (resp.json().get("response") or {}).get("content") or {}
    except Exception:
        _log.warning("guardian_read failed for %r", url[:80], exc_info=True)
        return None
    fields = content.get("fields") or {}
    body = str(fields.get("bodyText") or "").strip()
    if not body:
        return None
    title = str(fields.get("headline") or content.get("webTitle") or "").strip()
    return SourceText(url=str(content.get("webUrl") or url), title=title, text=body, basis=FULL_TEXT)


def _results(response: SearchResponse | None) -> tuple[SearchResult, ...]:
    return response.results if response else ()


def merge_listings(voices: Sequence[Sequence[SearchResult]], *, max_results: int) -> tuple[SearchResult, ...]:
    """Take from each voice in turn — first of each, then second of each — so no
    voice shuts the others out. The same link once; one outlet at most twice."""
    merged: list[SearchResult] = []
    seen_urls: set[str] = set()
    per_outlet: dict[str, int] = {}
    for rank in range(max(len(v) for v in voices) if voices else 0):
        for voice in voices:
            if rank >= len(voice):
                continue
            r = voice[rank]
            outlet = _outlet(r.url)
            if r.url in seen_urls or per_outlet.get(outlet, 0) >= _PER_OUTLET:
                continue
            seen_urls.add(r.url)
            per_outlet[outlet] = per_outlet.get(outlet, 0) + 1
            merged.append(r)
            if len(merged) >= max_results:
                return tuple(merged)
    return tuple(merged)


def _outlet(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


# ---------------------------------------------------------------------------
# The outlets' own feeds — keyless, dated, newest-first by nature. Ranked
# locally by meaning against the query (the same embedder memory and routing
# use), so a feed of two hundred headlines becomes the few about the question.
# The default list is configuration, not content: TRELLIS_NEWS_FEEDS replaces it.
# Only outlets whose articles can then be READ: a listing that can never be
# read is noise the model cites and then apologises for (the FT and the NYT
# were dropped 11 Nov 2026 — paywalled). The Guardian reads through its API.
# ---------------------------------------------------------------------------

DEFAULT_NEWS_FEEDS: tuple[str, ...] = (
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://www.theguardian.com/world/rss",
    "https://www.aljazeera.com/xml/rss/all.xml",
    "https://feeds.npr.org/1004/rss.xml",
    "https://rss.dw.com/rdf/rss-en-world",
    "https://www.france24.com/en/rss",
)
_FEED_TIMEOUT = 8.0
_FEED_CACHE = timedelta(minutes=15)
_FEED_MIN_SIMILARITY = 0.45      # bge-small cosine below this is "not about the question"
_ATOM = "{http://www.w3.org/2005/Atom}"
_RSS1 = "{http://purl.org/rss/1.0/}"
_DC = "{http://purl.org/dc/elements/1.1/}"


@dataclass(frozen=True)
class FeedItem:
    title: str
    url: str
    summary: str
    published: date | None


class NewsFeeds:
    """The wires, read directly. A fetch is cached for a quarter hour, and the
    items are embedded ONCE at fetch time — a query then costs one embedding,
    not hundreds. A feed that fails is skipped and the rest still answer."""

    def __init__(self, urls: Sequence[str] = DEFAULT_NEWS_FEEDS, embedder=None,
                 fetch=None, clock=None) -> None:
        self._urls = tuple(urls)
        self._embedder = embedder
        self._fetch = fetch or _fetch_feed
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._cached: tuple[datetime, tuple[FeedItem, ...], list | None] | None = None
        self._refreshing = threading.Lock()

    def items(self) -> tuple[FeedItem, ...]:
        return self._loaded()[0]

    def warm(self) -> None:
        """Fetch and embed in the background so the first question doesn't wait."""
        threading.Thread(target=self._refresh, name="news-feeds-warm", daemon=True).start()

    def _loaded(self) -> tuple[tuple[FeedItem, ...], list | None]:
        """What is held. Only the very first call waits for the network; an aged
        cache is answered from and refreshed behind the answer."""
        now = self._clock()
        cached = self._cached
        if cached is None:
            self._refresh()
            cached = self._cached or (now, (), None)
        elif now - cached[0] >= _FEED_CACHE and not self._refreshing.locked():
            threading.Thread(target=self._refresh, name="news-feeds-refresh", daemon=True).start()
        return cached[1], cached[2]

    def _refresh(self) -> None:
        with self._refreshing:
            now = self._clock()
            if self._cached and now - self._cached[0] < _FEED_CACHE:
                return                                   # someone else just did it
            found: list[FeedItem] = []
            with ThreadPoolExecutor(max_workers=min(8, max(1, len(self._urls)))) as pool:
                for items in pool.map(self._one, self._urls):
                    found.extend(items)
            vectors = _embed_items(found, self._embedder)
            self._cached = (now, tuple(found), vectors)

    def _one(self, url: str) -> list[FeedItem]:
        try:
            return parse_feed(self._fetch(url))
        except Exception:
            _log.warning("feed failed: %s", url[:80], exc_info=True)
            return []

    def search(self, query: str, *, since: date, max_results: int) -> tuple[SearchResult, ...]:
        items, vectors = self._loaded()
        keep = [n for n, i in enumerate(items) if i.published is None or i.published >= since]
        recent = [items[n] for n in keep]
        recent_vectors = [vectors[n] for n in keep] if vectors is not None else None
        ranked = rank_by_meaning(query, recent, self._embedder, item_vectors=recent_vectors)
        return tuple(
            SearchResult(
                title=i.title, url=i.url,
                snippet=" · ".join(b for b in (_outlet(i.url), i.summary[:160]) if b),
                published=i.published.isoformat() if i.published else "",
            )
            for i in ranked[:max_results]
        )


def _fetch_feed(url: str) -> bytes:
    resp = httpx.get(url, timeout=_FEED_TIMEOUT, follow_redirects=True,
                     headers={"User-Agent": "Trellis feed reader"})
    resp.raise_for_status()
    return resp.content


def parse_feed(raw: bytes) -> list[FeedItem]:
    """RSS 2.0, RSS 1.0 or Atom → items. Whatever the dialect, the same four facts."""
    root = ET.fromstring(raw)
    entries = root.findall(".//item") or root.findall(f".//{_RSS1}item") or root.findall(f".//{_ATOM}entry")
    items = []
    for e in entries:
        title = _text(e, "title", f"{_ATOM}title")
        url = _text(e, "link", f"{_RSS1}link") or _href(e)
        if not (title and url):
            continue
        summary = re.sub(r"<[^>]+>", "", _text(e, "description", f"{_ATOM}summary", f"{_RSS1}description",
                                                 f"{_ATOM}content")).strip()
        when = _day(_text(e, "pubDate", f"{_ATOM}published", f"{_ATOM}updated", f"{_DC}date"))
        items.append(FeedItem(title=" ".join(title.split()), url=url.strip(), summary=" ".join(summary.split()),
                              published=date.fromisoformat(when) if when else None))
    return items


def _text(element, *tags: str) -> str:
    for tag in tags:
        found = element.find(tag)
        if found is not None and found.text:
            return found.text.strip()
    return ""


def _href(element) -> str:
    for link in element.findall(f"{_ATOM}link"):
        if link.get("rel") in (None, "alternate") and link.get("href"):
            return link.get("href")
    return ""


def _item_text(item: FeedItem) -> str:
    return f"{item.title}. {item.summary}"


def _embed_items(items: Sequence[FeedItem], embedder) -> list | None:
    """Every item's meaning, once. None when there is no embedder or it failed —
    ranking then falls back to words."""
    if embedder is None or not items:
        return None
    try:
        vectors = embedder.embed([_item_text(i) for i in items])
    except Exception:
        _log.warning("feed embedding failed", exc_info=True)
        return None
    return vectors if vectors and len(vectors) == len(items) else None


def rank_by_meaning(query: str, items: Sequence[FeedItem], embedder, *, item_vectors=None) -> list[FeedItem]:
    """Closest in meaning first, below a floor dropped. Without an embedder (or
    when it fails): items sharing a word with the query, newest first."""
    if not items:
        return []
    vectors = None
    if embedder is not None:
        try:
            if item_vectors is None:
                item_vectors = _embed_items(items, embedder)
            q = embedder.embed([query])
            vectors = [q[0]] + list(item_vectors) if q and item_vectors is not None else None
        except Exception:
            _log.warning("feed ranking: embedder failed", exc_info=True)
            vectors = None
    if vectors and len(vectors) == len(items) + 1:
        q = vectors[0]
        scored = [(_cosine(q, v), i) for v, i in zip(vectors[1:], items)]
        kept = [(s, i) for s, i in scored if s >= _FEED_MIN_SIMILARITY]
        kept.sort(key=lambda si: (-si[0], si[1].published or date.min))
        return [i for _, i in kept]
    words = {w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2}
    hits = [i for i in items if words & set(re.findall(r"[a-z0-9]+", f"{i.title} {i.summary}".lower()))]
    hits.sort(key=lambda i: i.published or date.min, reverse=True)
    return hits


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def openalex_search(query: str, *, max_results: int = 5) -> SearchResponse | None:
    """OpenAlex — scholarly works across every field, free, keyless."""
    try:
        resp = httpx.get(
            "https://api.openalex.org/works",
            params={"search": query[:300], "per-page": max(1, min(10, max_results))},
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        works = resp.json().get("results") or []
    except Exception:
        _log.warning("openalex_search failed for %r", query[:60], exc_info=True)
        return None
    results = []
    for w in works:
        title = str(w.get("display_name") or "").strip()
        if not title:
            continue
        url = w.get("doi") or w.get("id") or ""
        venue = ((w.get("primary_location") or {}).get("source") or {}).get("display_name")
        authors = ", ".join(
            (a.get("author") or {}).get("display_name", "")
            for a in (w.get("authorships") or [])[:3]
        ).strip(", ")
        bits = [b for b in (venue, str(w.get("publication_year") or ""), authors) if b]
        results.append(SearchResult(title=title, url=str(url), snippet=" · ".join(bits)))
    return SearchResponse(query=query, results=tuple(results)) if results else None


def clinical_trials_search(query: str, *, max_results: int = 5) -> SearchResponse | None:
    """ClinicalTrials.gov v2 — registered trials, free, keyless."""
    try:
        resp = httpx.get(
            "https://clinicaltrials.gov/api/v2/studies",
            params={"query.term": query[:300], "pageSize": max(1, min(10, max_results))},
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        studies = resp.json().get("studies") or []
    except Exception:
        _log.warning("clinical_trials_search failed for %r", query[:60], exc_info=True)
        return None
    results = []
    for s in studies:
        proto = s.get("protocolSection") or {}
        ident = proto.get("identificationModule") or {}
        nct = ident.get("nctId")
        title = str(ident.get("briefTitle") or "").strip()
        if not (nct and title):
            continue
        status = (proto.get("statusModule") or {}).get("overallStatus", "")
        conditions = ", ".join((proto.get("conditionsModule") or {}).get("conditions") or [])
        results.append(SearchResult(
            title=title,
            url=f"https://clinicaltrials.gov/study/{nct}",
            snippet=" · ".join(b for b in (status, conditions[:120]) if b),
        ))
    return SearchResponse(query=query, results=tuple(results)) if results else None
