"""SIM-238: verify every judgment and section cited in a draft.

Extraction, section checks and items are pure and tested directly. Judgment
lookups run against fake Indian Kanoon search/fetch functions and a fake
Vertex retriever; HTTP is never called (the wrappers' tests replace
``httpx.AsyncClient``). The statutory register and section index are the
real checked-in files. Fictional data only: invented names and citations
with years after 2030.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import json
import os
import types

import pytest
from loguru import logger

from app.ai import usage as usage_mod
from app.ai.gemini_client import gemini_client
from app.ai.usage import capture_usage, drain_for_emit, llm_price, record_usage
from app.core.config import settings
from app.langgraph import draft_citation_check as M
from app.search import case_law_finder as CLF
from app.search import vertex_ai_search as V

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "kanoon")

PARTY_A = "Fictitia Traders"
PARTY_B = "Imaginaria Logistics"
CITE = "(2031) 4 SCC 999"
NAMED = "As held in {} v. {}, {}, the duty applies.".format(PARTY_A, PARTY_B, CITE)


def _fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------- fakes


class FakeKanoon:
    """Fake ``search_indiankanoon_with_status`` / ``fetch_judgment_text_with_status``.

    ``add(citation, title, text)`` registers one judgment: a search for the
    quoted citation returns its row, and its page is ``text``.
    """

    def __init__(self):
        self.searches = []
        self.fetches = []
        self.rows = {}
        self.pages = {}
        self.search_status = 200
        self.fetch_status = 200
        self.search_hook = None  # optional async callable(query)
        self._ids = itertools.count(900000100)

    def add(self, citation, title, text=None):
        url = "https://indiankanoon.org/doc/{}/".format(next(self._ids))
        self.rows.setdefault('"{}"'.format(citation), []).append(
            {"title": title, "url": url, "snippet": ""})
        self.pages[url] = text if text is not None else "{}\n{} fictional judgment text.".format(
            title, citation)
        return url

    async def search(self, query, *, limit=8):
        self.searches.append(query)
        if self.search_hook is not None:
            await self.search_hook(query)
        if self.search_status != 200:
            return [], False, self.search_status
        return list(self.rows.get(query, []))[:limit], True, 200

    async def fetch(self, url, *, max_chars=14000):
        self.fetches.append(url)
        if self.fetch_status != 200:
            return "", False, self.fetch_status
        return self.pages.get(url, "")[:max_chars], True, 200


class _Doc:
    def __init__(self, link, title, content=""):
        self.metadata = {"link": link, "title": title}
        self.page_content = content


class FakeRetriever:
    def __init__(self, docs=None, error=None):
        self.docs = docs or []
        self.error = error
        self.queries = []

    async def ainvoke(self, query):
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        return list(self.docs)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    M.reset_state()
    monkeypatch.setattr(settings, "draft_citation_kanoon_min_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "draft_citation_kanoon_max_concurrency", 2)
    monkeypatch.setattr(settings, "draft_citation_model_extract_enabled", False)
    monkeypatch.setattr(settings, "gcp_project_id", "")
    monkeypatch.setattr(settings, "vertex_search_data_store_id", "")
    monkeypatch.setattr(V, "_retriever", None)
    yield
    M.reset_state()


@pytest.fixture
def kanoon(monkeypatch):
    k = FakeKanoon()
    monkeypatch.setattr(CLF, "search_indiankanoon_with_status", k.search)
    monkeypatch.setattr(CLF, "fetch_judgment_text_with_status", k.fetch)
    return k


@pytest.fixture
def vertex(monkeypatch):
    """Vertex configured, with a fake retriever (the real filter and meter run)."""
    r = FakeRetriever()
    monkeypatch.setattr(settings, "gcp_project_id", "fictional-project")
    monkeypatch.setattr(settings, "vertex_search_data_store_id", "fictional-store")
    monkeypatch.setattr(V, "_retriever", r)
    return r


@pytest.fixture
def no_network(monkeypatch):
    """Any real HTTP client use fails the test."""

    class _Refuse:
        def __init__(self, *a, **k):
            raise AssertionError("HTTP attempted in an offline test")

    monkeypatch.setattr(CLF.httpx, "AsyncClient", _Refuse)


async def _check(md, timeout=5.0, **kw):
    return await M.check_draft_citations(md, timeout_seconds=timeout, **kw)


def _status(result, citation_text=None):
    out = {j.citation.key.render(): j for j in result.judgments}
    return out if citation_text is None else out[citation_text]


class _Records:
    def __init__(self):
        self.records = []

    def __enter__(self):
        self._id = logger.add(lambda m: self.records.append(m.record), level="DEBUG")
        return self

    def __exit__(self, *a):
        logger.remove(self._id)

    def lines(self, prefix):
        return [r["message"] for r in self.records if r["message"].startswith(prefix)]


# ---------------------------------------------------------------- extraction


def test_extract_each_reporter_form():  # AC-1
    md = ("See (2031) 4 SCC 999; (2032) 2 SCC (Cri) 101; 2033 SCC OnLine Del 4567; "
          "AIR 2034 SC 812; (2035) 3 SCR 77; [2036] 1 SCR 55; 2037 INSC 321; 2038:DHC:1234.")
    keys = [c.key for c in M.extract_judgment_citations(md)]
    assert keys == [
        M.CitationKey("SCC", 2031, volume="4", page="999"),
        M.CitationKey("SCC", 2032, volume="2", series="Cri", page="101"),
        M.CitationKey("SCC OnLine", 2033, court="DEL", page="4567"),
        M.CitationKey("AIR", 2034, court="SC", page="812"),
        M.CitationKey("SCR", 2035, volume="3", page="77"),
        M.CitationKey("SCR", 2036, volume="1", page="55"),
        M.CitationKey("INSC", 2037, page="321"),
        M.CitationKey("DHC", 2038, page="1234"),
    ]
    assert [k.render() for k in keys][:3] == [
        "(2031) 4 SCC 999", "(2032) 2 SCC (Cri) 101", "2033 SCC OnLine Del 4567"]
    # Other High Court codes and a bench suffix take the same shape.
    other = M.extract_judgment_citations("Reported as 2039:BHC-AS:4321-DB.")
    assert other[0].key == M.CitationKey("BHC", 2039, court="AS", page="4321")


def test_extract_normalises_and_dedupes():  # AC-2
    md = ("First **(2031) 4 S.C.C. 999** and _AIR 2034 SC 812_.\n\n"
          "Again (2031) 4 SCC 999 and A.I.R. 2034 SC 812, and 2033 SCC Online Del 4567.")
    found = M.extract_judgment_citations(md)
    assert [c.key.render() for c in found] == [
        "(2031) 4 SCC 999", "AIR 2034 SC 812", "2033 SCC OnLine Del 4567"]
    first = found[0]
    assert first.occurrences == 2 and found[1].occurrences == 2
    assert md[first.start:first.end] == first.anchor == "(2031) 4 S.C.C. 999"
    assert first.text == "(2031) 4 S.C.C. 999"
    assert md[found[1].start:found[1].end] == "AIR 2034 SC 812"


def test_extract_ignores_urls_placeholders_markers():  # AC-3
    md = ("See https://example.invalid/cases/(2031)%204%20SCC%20999 and "
          "www.example.invalid/2037 INSC 321, <Judgment (2032) 1 SCC 5> and "
          "| Total | 10 <check total: (2033) 2 SCC 7> |.")
    assert M.extract_judgment_citations(md) == []


def test_case_name_extraction():  # AC-4
    md = NAMED + "\n\nA bare citation follows: (2032) 5 SCC 111."
    named, bare = M.extract_judgment_citations(md)
    assert named.case_name == "{} v. {}".format(PARTY_A, PARTY_B)
    assert named.parties == (PARTY_A, PARTY_B)
    assert bare.case_name is None and bare.parties == ()
    # "vs." / "versus" forms; a case name in an earlier sentence is not taken.
    vs = M.extract_judgment_citations("In Quillon Exports vs. Marrowby Shipping, AIR 2034 SC 812.")
    assert vs[0].parties == ("Quillon Exports", "Marrowby Shipping")
    far = M.extract_judgment_citations(
        "Quillon Exports v. Marrowby Shipping was argued. Much later the court said so in "
        "a separate fictional passage of many words, see AIR 2034 SC 812.")
    assert far[0].case_name is None


def test_parse_citation():
    assert M.parse_citation("(2031) 4 S.C.C. 999") == M.CitationKey("SCC", 2031, "4", page="999")
    assert M.parse_citation("2033 SCC Online Del 4567").reporter == "SCC OnLine"
    assert M.parse_citation("not a citation") is None
    assert M.parse_citation("{} v. {}, {}".format(PARTY_A, PARTY_B, CITE)) is None


async def test_judgment_cap(kanoon):  # AC-5
    cites = ["(2031) 4 SCC {}".format(100 + i) for i in range(20)]
    for c in cites:
        kanoon.add(c, "Fictional party {} vs Another".format(c))
    result = await _check("Cited: " + "; ".join(cites) + ".")
    assert len(kanoon.searches) == M.MAX_JUDGMENTS_PER_DRAFT == 15
    statuses = [(j.status, j.reason) for j in result.judgments]
    assert statuses[:15] == [(M.STATUS_VERIFIED, "")] * 15
    assert statuses[15:] == [(M.STATUS_COULD_NOT_CHECK, M.REASON_CAP)] * 5
    capped = {j.citation.key.render() for j in result.judgments[15:]}
    assert not capped & {q.strip('"') for q in kanoon.searches}


async def test_unrecognised_reporters_counted(kanoon):  # AC-6
    md = "Relied on 2031 Cri LJ 999 and MANU/SC/9999/2031 only."
    with _Records() as rec:
        result = await _check(md)
    assert result.items == [] and result.judgments == []
    assert kanoon.searches == []
    line = rec.lines("draft_citation_check ")
    assert len(line) == 1 and "unrecognised=2" in line[0]


def test_extract_section_forms():  # AC-7
    md = ("Under Section 138 of the Negotiable Instruments Act, 1881; Sections 3, 4 and 5 of the "
          "Information Technology Act, 2000; s. 141 of the Negotiable Instruments Act; "
          "u/s 66 of the Information Technology Act; Section 25, Arbitration and Conciliation "
          "Act, 1996; Section 103 BNS; Section 498A IPC.")
    refs, no_act = M.extract_section_refs(md)
    pairs = [(r.statute, r.section) for r in refs]
    assert pairs == [
        ("NIA", "138"), ("IT_ACT", "3"), ("IT_ACT", "4"), ("IT_ACT", "5"), ("NIA", "141"),
        ("IT_ACT", "66"), ("ACA", "25"), ("BNS", "103"), ("IPC", "498A"),
    ]
    assert no_act == 0
    assert refs[0].anchor == "Section 138 of the Negotiable Instruments Act, 1881"


async def test_sections_without_act_or_not_sections(kanoon):  # AC-8
    md = "As stated in Section 12 above. Relief under Order 39 Rule 1 of the CPC."
    with _Records() as rec:
        result = await _check(md)
    assert result.items == []
    refs, no_act = M.extract_section_refs(md)
    assert refs == [] and no_act == 1
    assert "no_act=1" in rec.lines("draft_citation_check ")[0]


# ---------------------------------------------------------------- judgments


async def test_verified(kanoon):  # AC-9
    kanoon.add(CITE, "{} vs {} on 3 March, 2031".format(PARTY_A, PARTY_B))
    result = await _check(NAMED)
    assert _status(result, CITE).status == M.STATUS_VERIFIED
    assert result.items == []
    assert kanoon.searches == ['"{}"'.format(CITE)]


async def test_name_mismatch(kanoon):  # AC-10
    kanoon.add(CITE, "Nowhere Mills vs Placeholder Board on 9 April, 2031",
               "Nowhere Mills vs Placeholder Board\nCitation {}".format(CITE))
    result = await _check(NAMED)
    assert _status(result, CITE).status == M.STATUS_NAME_MISMATCH
    (item,) = result.items
    assert item["category"] == "citation" and item["severity"] == "medium"
    assert CITE in item["title"] and "Nowhere Mills" in item["detail"]


async def test_matches_alternate_rendering(kanoon):  # AC-11
    text = CLF._clean_judgment_html(_fixture("judgment_equivalent_citations.html"), 14000)
    assert "(2034) 9 SCC 1" not in text  # scripts are stripped
    kanoon.add("AIR 2034 SC 812", "Quillon Exports vs Marrowby Shipping on 12 January, 2034", text)
    kanoon.add("2034 SCC OnLine SC 77", "Quillon Exports vs Marrowby Shipping", text)
    md = ("Quillon Exports v. Marrowby Shipping, AIR 2034 SC 812; see also "
          "2034 SCC OnLine SC 77.")
    result = await _check(md)
    assert [j.status for j in result.judgments] == [M.STATUS_VERIFIED, M.STATUS_VERIFIED]
    # Field matching is exact: a different page is not a match.
    assert not M.citation_matches(M.parse_citation("AIR 2034 SC 81"), text)
    assert not M.citation_matches(M.parse_citation("(2034) 7 SCC 34"), text)
    assert M.citation_matches(M.parse_citation("(2034) 7 S.C.C. 345"), text)


async def test_not_found_both_sources_answered(kanoon, vertex):  # AC-12
    vertex.docs = [_Doc("https://indiankanoon.org/doc/900000555/", "Unrelated vs Other",
                        "nothing relevant")]
    kanoon.pages["https://indiankanoon.org/doc/900000555/"] = "Unrelated vs Other\nno citation"
    with capture_usage() as scope:
        result = await _check(NAMED)
    assert _status(result, CITE).status == M.STATUS_NOT_FOUND
    (item,) = result.items
    assert item["severity"] == "high" and item["title"] == "Citation not found: {}".format(CITE)
    assert "Vertex AI Search" in item["detail"] and "fabricat" not in item["detail"].lower()
    assert scope.search_queries == 1 and len(vertex.queries) == 1


async def test_source_failure_is_not_not_found(kanoon):  # AC-13
    kanoon.search_status = 503
    result = await _check(NAMED)
    j = _status(result, CITE)
    assert (j.status, j.reason) == (M.STATUS_COULD_NOT_CHECK, M.REASON_ERROR)
    # A failed fetch is no "not found" either.
    M.reset_state()
    kanoon.search_status = 200
    kanoon.add(CITE, "{} vs {}".format(PARTY_A, PARTY_B))
    kanoon.fetch_status = 500
    result = await _check(NAMED)
    assert _status(result, CITE).status == M.STATUS_COULD_NOT_CHECK
    assert [i["severity"] for i in result.items] == ["low"]


async def test_not_found_without_vertex(kanoon):  # AC-14
    result = await _check(NAMED)
    assert _status(result, CITE).status == M.STATUS_NOT_FOUND
    assert "Vertex" not in result.items[0]["detail"]


async def test_vertex_fallback(kanoon, vertex):  # AC-15
    onsite = "https://indiankanoon.org/doc/900000777/"
    vertex.docs = [
        _Doc("https://elsewhere.example.invalid/judgment/1", "{} vs {}".format(PARTY_A, PARTY_B),
             CITE),
        _Doc(onsite, "{} vs {} on 3 March, 2031".format(PARTY_A, PARTY_B), "a snippet"),
    ]
    kanoon.pages[onsite] = "{} vs {}\nEquivalent citations: {}".format(PARTY_A, PARTY_B, CITE)
    result = await _check(NAMED)
    assert _status(result, CITE).status == M.STATUS_VERIFIED
    assert kanoon.fetches == [onsite]


async def test_queries_never_carry_case_names(kanoon, vertex):  # AC-16
    await _check(NAMED)
    sent = kanoon.searches + vertex.queries
    assert sent and all(CITE in q for q in sent)
    for q in sent:
        for name in (PARTY_A, PARTY_B, "Fictitia", "Imaginaria"):
            assert name not in q


async def test_cache_hit_rechecks_name(kanoon):  # AC-17
    kanoon.add(CITE, "{} vs {} on 3 March, 2031".format(PARTY_A, PARTY_B))
    first = await _check(NAMED)
    assert _status(first, CITE).status == M.STATUS_VERIFIED
    calls = (len(kanoon.searches), len(kanoon.fetches))
    other = "In Nowhere Mills v. Placeholder Board, {}, it was held.".format(CITE)
    with _Records() as rec:
        second = await _check(other)
    assert (len(kanoon.searches), len(kanoon.fetches)) == calls
    assert _status(second, CITE).status == M.STATUS_NAME_MISMATCH
    assert "cache_hits=1" in rec.lines("draft_citation_check ")[0]


async def test_unchecked_not_cached(kanoon):  # AC-18
    kanoon.search_status = 500  # an error, not a throttle (no back-off)
    await _check(NAMED)
    kanoon.search_status = 200
    kanoon.add(CITE, "{} vs {}".format(PARTY_A, PARTY_B))
    result = await _check(NAMED)
    assert len(kanoon.searches) == 2
    assert _status(result, CITE).status == M.STATUS_VERIFIED


async def test_cache_ttls(kanoon, monkeypatch):  # AC-19
    clock = types.SimpleNamespace(now=1000.0)
    monkeypatch.setattr(M, "_now", lambda: clock.now)
    kanoon.add(CITE, "{} vs {}".format(PARTY_A, PARTY_B))
    await _check(NAMED + " Also (2032) 5 SCC 111.")
    assert len(M._cache) == 2
    clock.now += 2 * 24 * 3600
    found_key = M.CitationKey("SCC", 2031, "4", page="999").cache_key()
    missing_key = M.CitationKey("SCC", 2032, "5", page="111").cache_key()
    assert M._cache_get(found_key) is not None
    assert M._cache_get(missing_key) is None


async def test_inflight_lookup_shared(kanoon):  # AC-20
    kanoon.add(CITE, "{} vs {}".format(PARTY_A, PARTY_B))
    gate = asyncio.Event()

    async def _hold(_query):
        await gate.wait()

    kanoon.search_hook = _hold
    first = asyncio.ensure_future(_check(NAMED))
    second = asyncio.ensure_future(_check("Bare citation {}.".format(CITE)))
    for _ in range(20):
        await asyncio.sleep(0)
    gate.set()
    a, b = await asyncio.gather(first, second)
    assert len(kanoon.searches) == 1
    assert _status(a, CITE).status == _status(b, CITE).status == M.STATUS_VERIFIED


class VirtualClock:
    """A clock that only moves when every task is waiting on it."""

    def __init__(self):
        self.now = 0.0
        self._waiters = []
        self._seq = itertools.count()

    def time(self):
        return self.now

    async def sleep(self, delay):
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (self.now + max(0.0, delay), next(self._seq), fut))
        await fut

    async def run(self, coro):
        task = asyncio.ensure_future(coro)
        while not task.done():
            for _ in range(30):
                await asyncio.sleep(0)
            if task.done() or not self._waiters:
                continue
            at, _n, fut = heapq.heappop(self._waiters)
            self.now = max(self.now, at)
            if not fut.done():
                fut.set_result(None)
        return task.result()


async def test_rate_limiter_spacing_and_concurrency(kanoon, monkeypatch):  # AC-21
    clock = VirtualClock()
    monkeypatch.setattr(M, "_now", clock.time)
    monkeypatch.setattr(M, "_sleep", clock.sleep)
    monkeypatch.setattr(settings, "draft_citation_kanoon_min_interval_seconds", 1.0)
    monkeypatch.setattr(settings, "draft_citation_kanoon_max_concurrency", 2)
    starts, in_flight, peak = [], [0], [0]
    cites = ["(2031) 4 SCC {}".format(200 + i) for i in range(6)]
    for c in cites:
        kanoon.add(c, "Fictional row {}".format(c))
    real_search, real_fetch = kanoon.search, kanoon.fetch

    def _timed(fn):
        async def _call(*a, **k):
            starts.append(clock.now)
            in_flight[0] += 1
            peak[0] = max(peak[0], in_flight[0])
            try:
                await clock.sleep(2.5)  # a slow source
                return await fn(*a, **k)
            finally:
                in_flight[0] -= 1
        return _call

    monkeypatch.setattr(CLF, "search_indiankanoon_with_status", _timed(real_search))
    monkeypatch.setattr(CLF, "fetch_judgment_text_with_status", _timed(real_fetch))
    result = await clock.run(_check("Cited: " + "; ".join(cites) + ".", timeout=600))
    assert [j.status for j in result.judgments] == [M.STATUS_VERIFIED] * 6
    assert len(starts) == 12
    gaps = [b - a for a, b in zip(sorted(starts), sorted(starts)[1:])]
    assert min(gaps) >= 1.0 - 1e-9
    assert peak[0] == 2


async def test_429_backoff_to_vertex(kanoon, vertex, monkeypatch):  # AC-22
    clock = types.SimpleNamespace(now=50.0)
    monkeypatch.setattr(M, "_now", lambda: clock.now)
    kanoon.search_status = 429
    first = await _check(NAMED)
    assert _status(first, CITE).status == M.STATUS_COULD_NOT_CHECK
    assert len(kanoon.searches) == 1
    # Within 60 s: Indian Kanoon is not asked; Vertex is, and its row's
    # snippet carries the citation (the page cannot be fetched in back-off).
    other = "(2032) 6 SCC 222"
    vertex.docs = [_Doc("https://indiankanoon.org/doc/900000888/", "Quillon Exports vs Marrowby",
                        "Equivalent citations: {}".format(other))]
    clock.now += 30
    second = await _check("Cited as {}.".format(other))
    assert len(kanoon.searches) == 1 and kanoon.fetches == []
    assert _status(second, other).status == M.STATUS_VERIFIED
    assert len(vertex.queries) == 1
    # After the back-off Indian Kanoon is asked again.
    clock.now += 61
    kanoon.search_status = 200
    await _check("Again (2033) 7 SCC 333.")
    assert len(kanoon.searches) == 2


async def test_rate_limited_at_deadline(kanoon, monkeypatch):  # AC-23
    monkeypatch.setattr(settings, "draft_citation_kanoon_min_interval_seconds", 1.0)
    limiter = M._get_limiter()
    limiter._next_start = M._now() + 1000.0
    with _Records() as rec:
        result = await _check(NAMED, timeout=5.0)
    j = _status(result, CITE)
    assert (j.status, j.reason) == (M.STATUS_COULD_NOT_CHECK, M.REASON_RATE_LIMITED)
    assert kanoon.searches == []
    assert "rate_limited=1" in rec.lines("draft_citation_check ")[0]


# ---------------------------------------------------------------- sections


async def test_section_invalid_high():  # AC-24
    result = await _check("Under Section 999 of the Negotiable Instruments Act, 1881.")
    (item,) = result.items
    assert result.sections[0].status == M.SECTION_INVALID
    assert item["severity"] == "high"
    assert item["title"] == "Section 999 is not in the Negotiable Instruments Act, 1881"


async def test_section_omitted_high():  # AC-25
    result = await _check("Under Section 2 of the Negotiable Instruments Act, 1881.")
    assert result.sections[0].status == M.SECTION_INVALID and result.sections[0].omitted
    (item,) = result.items
    assert item["severity"] == "high" and "omitted" in item["detail"]


async def test_section_repealed_medium():  # AC-26
    result = await _check("Under Section 5 of the Aircraft Act, 1934.")
    assert result.sections[0].status == M.SECTION_REPEALED
    (item,) = result.items
    assert item["severity"] == "medium"
    assert item["title"] == "Aircraft Act, 1934 has been repealed"
    assert "Bharatiya Vayuyan Adhiniyam" in item["detail"]


async def test_section_superseded_with_successor():  # AC-27
    result = await _check("The accused acted under Section 34 of the Indian Penal Code.")
    r = result.sections[0]
    assert r.status == M.SECTION_SUPERSEDED and r.successor == "3"
    (item,) = result.items
    assert item["severity"] == "medium"
    assert item["title"] == "Indian Penal Code, 1860 is superseded"
    instruction = item["applyInstruction"]
    assert "Section 3 of the Bharatiya Nyaya Sanhita, 2023" in instruction
    assert "facts precede the new code" in instruction


async def test_section_no_item_cases():  # AC-28
    md = ("Under Section 138 of the Negotiable Instruments Act, 1881; Section 4 of the "
          "Fictional Widgets Act, 2031; and Article 21 of the Constitution.")
    result = await _check(md)
    assert result.items == []
    assert [r.status for r in result.sections] == [M.SECTION_OK, M.SECTION_UNCHECKED]


# ---------------------------------------------------------------- items


def _jr(n, status, reason=""):
    key = M.CitationKey("SCC", 2031, "4", page=str(100 + n))
    cite = M.JudgmentCitation(key=key, text=key.render(), start=n * 100, end=n * 100 + 16,
                              anchor=key.render())
    return M.JudgmentResult(cite, status, reason=reason, title="Fictional title")


def test_items_cap_order_and_grouping():  # AC-29
    judgments = ([_jr(n, M.STATUS_NAME_MISMATCH) for n in range(6)]
                 + [_jr(n, M.STATUS_NOT_FOUND) for n in range(6, 12)]
                 + [_jr(n, M.STATUS_COULD_NOT_CHECK, M.REASON_ERROR) for n in range(12, 14)])
    items = M.citation_items(M.CitationCheckResult(judgments=judgments))
    per_citation, folded, grouped = items[:8], items[8], items[9]
    assert len(items) == 10
    assert [i["severity"] for i in per_citation] == ["high"] * 6 + ["medium"] * 2
    assert [i["title"] for i in per_citation[:6]] == [
        "Citation not found: (2031) 4 SCC {}".format(100 + n) for n in range(6, 12)]
    assert folded["title"] == "4 more citation problems" and folded["severity"] == "medium"
    assert grouped["severity"] == "low" and "applyInstruction" not in grouped
    assert grouped["title"] == "2 citation(s) could not be checked"
    assert all(i["anchor"] for i in items)


def test_item_shape_and_wording():  # AC-30
    long_cite = "(2031) 4 SCC 999 " + "x" * 300
    j = _jr(1, M.STATUS_NOT_FOUND)
    j.citation.text = long_cite
    sections = [
        M.SectionResult(M.SectionRef("Fictional Act", "9", 0, 10, "Section 9"), M.SECTION_INVALID,
                        act_name="Fictional Act, 2031"),
        M.SectionResult(M.SectionRef("IPC", "34", 20, 30, "Section 34 IPC"),
                        M.SECTION_SUPERSEDED, act_name="Indian Penal Code, 1860",
                        successor="3", successor_act="Bharatiya Nyaya Sanhita, 2023"),
    ]
    items = M.citation_items(M.CitationCheckResult(
        judgments=[j, _jr(2, M.STATUS_NAME_MISMATCH)], sections=sections))
    for item in items:
        assert item["category"] == "citation" and item["source"] == "check"
        assert len(item["title"]) <= 120 and len(item["detail"]) <= 600
        instruction = item.get("applyInstruction", "")
        assert len(instruction) <= 400
        assert instruction.startswith("Ask me")
    # Never proposes a replacement citation: only the cited one appears.
    for item in items[:2]:
        assert "(2031) 4 SCC" in item["applyInstruction"] or "Section" in item["applyInstruction"]
    nf = next(i for i in items if i["title"].startswith("Citation not found"))
    assert "fabricat" not in (nf["detail"] + nf["applyInstruction"]).lower()


# ---------------------------------------------------------------- model fallback


class _Model:
    def __init__(self, reply="[]", cost=0.0, delay=0.0):
        self.reply = reply
        self.cost = cost
        self.delay = delay
        self.calls = []

    async def generate(self, prompt="", *a, **kw):
        self.calls.append(kw.get("task"))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.cost:
            record_usage(100, 20, model="fictional-model", cost=self.cost)
        return self.reply


async def test_model_extract_off_by_default(kanoon, monkeypatch):  # AC-36
    model = _Model()
    monkeypatch.setattr(gemini_client, "generate", model.generate)
    md = "As held in {} v. {}, reported somewhere, the duty applies.".format(PARTY_A, PARTY_B)
    with _Records() as rec:
        await _check(md)
    assert model.calls == []
    assert "model_extract=off" in rec.lines("draft_citation_check ")[0]


async def test_model_extract_verbatim_only(kanoon, monkeypatch):  # AC-37
    md = ("As held in {} v. {}, reported at (2031)4SCC999 in the fictional reports, the "
          "duty applies.".format(PARTY_A, PARTY_B))
    assert M.extract_judgment_citations(md) == []
    model = _Model(json.dumps(["(2031)4SCC999", "(2035) 1 SCC 1", "fictional words"]))
    monkeypatch.setattr(gemini_client, "generate", model.generate)
    kanoon.add(CITE, "{} vs {}".format(PARTY_A, PARTY_B))
    result = await _check(md, model_extract=True)
    assert model.calls == ["draft_citation_extract"]
    assert kanoon.searches == ['"{}"'.format(CITE)]
    (j,) = result.judgments
    assert j.status == M.STATUS_VERIFIED and j.citation.anchor == "(2031)4SCC999"
    assert j.citation.parties == (PARTY_A, PARTY_B)


@pytest.mark.parametrize("reply,delay,code", [
    ("Error generating response: fictional 503", 0.0, "error"),
    ("", 0.0, "blocked"),
    ("[]", 2.0, "timeout"),
])
async def test_model_extract_failures(kanoon, monkeypatch, reply, delay, code):  # AC-44
    model = _Model(reply, delay=delay)
    monkeypatch.setattr(gemini_client, "generate", model.generate)
    md = "In {} v. {}, (2031) 4 SCC 999. Also Quillon Exports v. Marrowby Shipping.".format(
        PARTY_A, PARTY_B)
    kanoon.add(CITE, "{} vs {}".format(PARTY_A, PARTY_B))
    with _Records() as rec:
        result = await _check(md, timeout=0.5, model_extract=True)
    assert len(model.calls) == 1  # a block is final: never retried
    assert "model_extract={}".format(code) in rec.lines("draft_citation_check ")[0]
    if code != "timeout":
        assert _status(result, CITE).status == M.STATUS_VERIFIED


# ---------------------------------------------------------------- bounds and failures


async def test_cancelled_error_propagates(kanoon):  # AC-40
    gate = asyncio.Event()

    async def _hold(_query):
        await gate.wait()

    kanoon.search_hook = _hold
    task = asyncio.ensure_future(_check(NAMED))
    for _ in range(20):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert M._cache == {} and M._inflight == {}


async def test_timeout_keeps_finished_lookups(kanoon):  # AC-43
    slow = "(2032) 5 SCC 111"
    kanoon.add(CITE, "{} vs {}".format(PARTY_A, PARTY_B))
    kanoon.add(slow, "Slow vs Slower")

    async def _slow(query):
        if slow in query:
            await asyncio.sleep(5)

    kanoon.search_hook = _slow
    with _Records() as rec:
        result = await _check("{} and {}.".format(NAMED, slow), timeout=0.3)
    assert _status(result, CITE).status == M.STATUS_VERIFIED
    j = _status(result, slow)
    assert (j.status, j.reason) == (M.STATUS_COULD_NOT_CHECK, M.REASON_TIMEOUT)
    assert M._cache_get(M.CitationKey("SCC", 2031, "4", page="999").cache_key()) is not None
    assert M._inflight == {}
    assert "timeout=yes" in rec.lines("draft_citation_check ")[0]


async def test_internal_crash_returns_empty(monkeypatch):
    def _boom(_md):
        raise ValueError("fictional")

    monkeypatch.setattr(M, "extract_judgment_citations", _boom)
    with _Records() as rec:
        result = await _check(NAMED)
    assert result.items == [] and result.judgments == []
    warnings = [r for r in rec.records if r["level"].name == "WARNING"]
    assert [r["message"] for r in warnings] == ["draft_citation_check failed: ValueError"]


async def test_single_count_only_log_line(kanoon, vertex):  # AC-46
    kanoon.add(CITE, "Nowhere Mills vs Placeholder Board on 9 April, 2031")
    md = NAMED + " Section 34 of the Indian Penal Code. Also (2032) 5 SCC 111."
    with _Records() as rec:
        await _check(md)
    assert len(rec.lines("draft_citation_check ")) == 1
    ours = [r["message"] for r in rec.records
            if r["name"] in ("app.langgraph.draft_citation_check", "app.search.case_law_finder",
                             "app.search.vertex_ai_search")]
    for secret in (PARTY_A, PARTY_B, "Fictitia", "(2031)", "SCC", "Indian Penal Code",
                   "Nowhere Mills", "indiankanoon", "http"):
        assert all(secret not in line for line in ours), secret


async def test_cost_in_turn_metadata(kanoon, vertex, monkeypatch):  # AC-47
    usage_mod._ledger.clear()
    model = _Model(json.dumps([]), cost=0.02)
    monkeypatch.setattr(gemini_client, "generate", model.generate)
    md = "In {} v. {}, {}. Also Quillon Exports v. Marrowby Shipping.".format(
        PARTY_A, PARTY_B, CITE)
    try:
        with logger.contextualize(workspace_id="ws_fictional_sim238"):
            with capture_usage() as scope:
                await _check(md, model_extract=True)
                report = drain_for_emit("ws_fictional_sim238", scope)
                again = drain_for_emit("ws_fictional_sim238", scope)
    finally:
        usage_mod._ledger.clear()
    assert report.search_queries == 1
    assert llm_price(report)["price"] == pytest.approx(0.02)
    assert again.search_queries == 0 and llm_price(again)["price"] == 0


async def test_non_english_skipped(kanoon):
    with _Records() as rec:
        result = await _check(NAMED, draft_language="Hindi")
    assert result.items == [] and kanoon.searches == []
    assert "skipped=language" in rec.lines("draft_citation_check ")[0]


# ---------------------------------------------------------------- wrappers (AC-48)


class _Resp:
    def __init__(self, status, text=""):
        self.status_code = status
        self.text = text


def _fake_http(monkeypatch, responder):
    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return responder(url)

    monkeypatch.setattr(CLF.httpx, "AsyncClient", _Client)


async def test_wrappers_unchanged(monkeypatch):  # AC-48
    page = _fixture("judgment_equivalent_citations.html")
    _fake_http(monkeypatch, lambda url: _Resp(200, _fixture("search_results.html"))
               if "/search/" in url else _Resp(200, page))
    rows = await CLF.scrape_indiankanoon("fictional query", limit=8)
    assert rows == [
        {"title": "Fictitia Traders vs Imaginaria Logistics on 3 March, 2031",
         "url": "https://indiankanoon.org/doc/900000001/", "snippet": ""},
        {"title": "Nowhere Mills vs Placeholder Board on 9 April, 2031",
         "url": "https://indiankanoon.org/doc/900000002/", "snippet": ""},
    ]
    assert await CLF.search_indiankanoon_checked("fictional query") == (rows, True)
    text = await CLF.fetch_judgment_text("https://indiankanoon.org/doc/900000001/")
    assert "Equivalent citations: 2034 AIR 812" in text and "fictional =" not in text
    assert await CLF.fetch_judgment_text_checked("https://indiankanoon.org/doc/1/") == (text, True)
    assert await CLF.scrape_indiankanoon("   ") == []
    assert await CLF.fetch_judgment_text("") == ""

    _fake_http(monkeypatch, lambda url: _Resp(200, _fixture("search_empty.html")))
    assert await CLF.search_indiankanoon_checked("fictional") == ([], True)

    with _Records() as rec:
        _fake_http(monkeypatch, lambda url: _Resp(503))
        assert await CLF.scrape_indiankanoon("fictional") == []
        assert await CLF.search_indiankanoon_checked("fictional") == ([], False)
        assert await CLF.fetch_judgment_text("https://indiankanoon.org/doc/1/") == ""
        assert await CLF.fetch_judgment_text_checked("https://indiankanoon.org/doc/1/") == ("", False)
    old_lines = [r["message"] for r in rec.records if r["level"].name == "WARNING"]
    assert old_lines == ["Case-law search: Indian Kanoon status 503",
                         "Case-law fetch: https://indiankanoon.org/doc/1/ returned 503"]
    checked_lines = [r["message"] for r in rec.records if "(checked)" in r["message"]]
    assert checked_lines and all("indiankanoon" not in m and "fictional" not in m
                                 for m in checked_lines)

    def _raise(url):
        raise OSError("fictional network down")

    _fake_http(monkeypatch, _raise)
    assert await CLF.scrape_indiankanoon("fictional") == []
    assert await CLF.search_indiankanoon_with_status("fictional") == ([], False, 0)
    assert await CLF.fetch_judgment_text("https://indiankanoon.org/doc/1/") == ""

    # Vertex: unconfigured, configured, failing.
    assert await V.search_indiankanoon("fictional") == []
    assert await V.search_indiankanoon_checked("fictional") == ([], False)
    monkeypatch.setattr(settings, "gcp_project_id", "fictional-project")
    monkeypatch.setattr(settings, "vertex_search_data_store_id", "fictional-store")
    r = FakeRetriever([_Doc("https://indiankanoon.org/doc/5/", "A vs B", "snippet"),
                       _Doc("https://elsewhere.example.invalid/x", "C vs D")])
    monkeypatch.setattr(V, "_retriever", r)
    expected = [{"title": "A vs B", "url": "https://indiankanoon.org/doc/5/", "snippet": "snippet"}]
    assert await V.search_indiankanoon("fictional") == expected
    assert await V.search_indiankanoon_checked("fictional") == (expected, True)
    assert r.queries == ["site:indiankanoon.org fictional"] * 2
    monkeypatch.setattr(V, "_retriever", FakeRetriever(error=RuntimeError("fictional")))
    assert await V.search_indiankanoon("fictional") == []
    assert await V.search_indiankanoon_checked("fictional") == ([], False)

    # Case Laws keeps its matcher, unchanged.
    from app.socket.handlers import case_laws

    assert case_laws._citation_in_text is CLF.citation_in_text
    assert case_laws._citation_in_text("(2034) 7 SCC 345", text) is True
    assert case_laws._citation_in_text("(2034) 8 SCC 345", text) is False
    assert case_laws._citation_in_text("", text) is None


async def test_no_http_in_offline_check(no_network, kanoon):
    # The fakes stand in for the source functions; the real client is never built.
    await _check(NAMED)
