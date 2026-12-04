"""Verify every judgment and section cited in a delivered draft (SIM-238).

Runs inside the SIM-230 review of every draft (``review_draft``), alongside
the AI layer, when ``DRAFT_CITATION_CHECK_ENABLED``. It:

- extracts judgment citations (SCC, SCC OnLine, AIR, SCR, Supreme Court and
  High Court neutral citations) and statute-section references from the
  draft Markdown with deterministic patterns (:func:`extract_judgment_citations`,
  :func:`extract_section_refs`); an optional, metered model pass only points
  at citations the patterns missed (verbatim text, parsed in code);
- checks sections against the statutory register and section index
  (:func:`check_sections`, pure);
- checks judgments against Indian Kanoon (search, then fetch), with Vertex AI
  Search as the fallback (:func:`verify_judgment`). ``not_found`` is only
  ever concluded from sources that answered; an outage is ``could_not_check``;
- returns SIM-230 review items in the existing ``citation`` category
  (:func:`citation_items`).

Only the citation string (reporter, year, volume, court, page) leaves the
service, never a case name. Indian Kanoon requests go through a process-wide
rate limiter; lookups are cached per citation (``could_not_check`` never is).
The whole check is bounded by ``DRAFT_CITATION_CHECK_TIMEOUT_SECONDS`` and
never raises anything but ``asyncio.CancelledError``. Exactly one
``draft_citation_check`` line is logged per checked draft, counts and codes
only: never a citation, a case name, an act, a title, a query or a URL.
"""

from __future__ import annotations

import asyncio
import bisect
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from loguru import logger

from app.ai.gemini_client import gemini_client
from app.ai.usage import meter_usage
from app.llm.errors import is_generation_error
from app.processing.draft_markdown import PLACEHOLDER_RE, TOTAL_MARKER_RE

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_JUDGMENTS_PER_DRAFT = 15
MAX_CITATION_ITEMS = 8
MAX_FETCHES_PER_CITATION = 2
CACHE_MAX_ENTRIES = 2000
CACHE_TTL_FOUND_SECONDS = 7 * 24 * 3600
CACHE_TTL_NOT_FOUND_SECONDS = 24 * 3600
KANOON_BACKOFF_SECONDS = 60.0
KANOON_SEARCH_LIMIT = 5
# HTTP statuses from Indian Kanoon that mean "slow down".
THROTTLE_STATUSES = frozenset({429, 503})
# How far before a citation its case name may start.
CASE_NAME_WINDOW = 200
# The model fallback's own output budget.
MODEL_EXTRACT_MAX_ITEMS = 20

STATUS_VERIFIED = "verified"
STATUS_NAME_MISMATCH = "name_mismatch"
STATUS_NOT_FOUND = "not_found"
STATUS_COULD_NOT_CHECK = "could_not_check"

REASON_ERROR = "error"
REASON_RATE_LIMITED = "rate_limited"
REASON_TIMEOUT = "timeout"
REASON_CAP = "cap"

SECTION_OK = "verified"
SECTION_INVALID = "invalid"
SECTION_REPEALED = "repealed"
SECTION_SUPERSEDED = "superseded"
SECTION_UNCHECKED = "unchecked"

# Lookup outcomes (name-independent; what the cache holds).
_FOUND = "found"
_NOT_FOUND = "not_found"
_UNCHECKED = "could_not_check"

MODEL_EXTRACT_OFF = "off"
MODEL_EXTRACT_NONE = "none"  # on, but nothing in the draft called for it
MODEL_EXTRACT_OK = "ok"
MODEL_EXTRACT_ERROR = "error"
MODEL_EXTRACT_BLOCKED = "blocked"
MODEL_EXTRACT_TIMEOUT = "timeout"
MODEL_EXTRACT_INVALID = "invalid"

# Severity per problem status (product defaults; see the design).
_SEVERITY = {
    STATUS_NOT_FOUND: "high",
    STATUS_NAME_MISMATCH: "medium",
    SECTION_INVALID: "high",
    SECTION_SUPERSEDED: "medium",
    SECTION_REPEALED: "medium",
}
_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
SEVERITY_BY_RANK = ("high", "medium", "low")

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

_YEAR = r"((?:19|20)\d{2})"
_NUM = r"(\d{1,5})"
_SCC = r"S\.?\s?C\.?\s?C\.?"
_SCR = r"S\.?\s?C\.?\s?R\.?"
_AIR = r"A\.?\s?I\.?\s?R\.?"
_SERIES = r"(?:\s*\(\s*(Cri|L\s?&\s?S|Civ|Tax)\.?\s*\))"
# A court token: 2-6 letters, "&" allowed ("P&H", "J&K"), a trailing dot.
_COURT = r"([A-Za-z]{1,6}(?:\s?&\s?[A-Za-z]{1,6})?)\.?"

_RE_SCC = re.compile(
    r"\(\s*" + _YEAR + r"\s*\)\s*" + _NUM + r"\s+" + _SCC + _SERIES + r"?\s+" + _NUM + r"(?![\d])",
    re.IGNORECASE,
)
_RE_SCC_ONLINE = re.compile(
    r"(?<![\d])" + _YEAR + r"\s+" + _SCC + r"\s+On\s?-?Line\s+" + _COURT + r"\s+(\d{1,6})(?![\d])",
    re.IGNORECASE,
)
_RE_AIR = re.compile(
    r"(?<![A-Za-z])" + _AIR + r"\s+" + _YEAR + r"\s+" + _COURT + r"\s+" + _NUM + r"(?![\d])",
    re.IGNORECASE,
)
_RE_SCR = re.compile(
    r"[\(\[]\s*" + _YEAR + r"\s*[\)\]]\s*" + _NUM + r"\s+" + _SCR + r"\s+" + _NUM + r"(?![\d])",
    re.IGNORECASE,
)
_RE_INSC = re.compile(r"(?<![\d])" + _YEAR + r"\s+INSC\s+" + _NUM + r"(?![\d])", re.IGNORECASE)
# High Court neutral citation: capitals only, so it is not case-insensitive.
_RE_HC_NEUTRAL = re.compile(
    r"(?<![\d:])" + _YEAR + r"\s?:\s?([A-Z]{2,6})(?:-([A-Z]{2,6}))?\s?:\s?(\d{1,6})(?:-DB)?(?![\d])"
)

# Recognised but unsupported reporters: counted, never checked.
_UNRECOGNISED_RES = (
    re.compile(r"\bCri\.?\s?L\.?\s?J\.?\s+\d{1,5}", re.IGNORECASE),
    re.compile(r"\bILR\s+\(?\s*(?:19|20)\d{2}", re.IGNORECASE),
    re.compile(r"\bJT\s+\(?\s*(?:19|20)\d{2}", re.IGNORECASE),
    re.compile(r"\bSCALE\s+\d{1,5}", re.IGNORECASE),
    re.compile(r"\bMANU/[A-Z]{2,4}/\d{1,5}/(?:19|20)\d{2}", re.IGNORECASE),
)

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_EMPHASIS_CHARS = frozenset("*_`")

# Case name separator: "v.", "vs.", "vs", "versus", "v/s".
_PARTY_SEP_RE = re.compile(r"\s(?:v\.|vs\.?|versus|v/s)\s", re.IGNORECASE)
_NAME_CONNECTORS = frozenset({"of", "and", "&", "the", "for", "through", "thr", "in"})
_NAME_MAX_WORDS = 12

# Sections. "s." / "ss." are kept apart from words by the boundary.
_SECTION_NUM = r"\d{1,4}(?:-?[A-Z]{1,3}(?![A-Za-z]))?(?:\s?\(\s?[0-9A-Za-z]{1,4}\s?\))*"
_SECTION_RE = re.compile(
    r"(?<![A-Za-z])(?:u/s\.?|sections?|secs?\.|sec|ss?\.)\s*"
    r"(" + _SECTION_NUM + r"(?:\s*(?:,|and|&|or)\s*" + _SECTION_NUM + r")*)",
    re.IGNORECASE,
)
_SECTION_SPLIT_RE = re.compile(r"\s*(?:,|\band\b|&|\bor\b)\s*", re.IGNORECASE)
# The act named right after the section numbers, in the same clause.
_ACT_NAME = (
    r"((?:[A-Z][\w'()\-]*\.?|of|and|the|&|for)(?:\s+(?:[A-Z][\w'()\-]*\.?|of|and|the|&|for)){0,12}?"
    r"\s+(?:Act|Sanhita|Adhiniyam|Code))(?:\s*,?\s*((?:18|19|20)\d{2}))?"
)
_ACT_OF_RE = re.compile(r"^\s*,?\s*(?:of|under)\s+(?:the\s+)?" + _ACT_NAME)
_ACT_COMMA_RE = re.compile(r"^\s*,\s*(?:the\s+)?" + _ACT_NAME)
_ACT_PROCEDURE_RE = re.compile(
    r"^\s*,?\s*(?:(?:of|under)\s+(?:the\s+)?)?(Code\s+of\s+(?:Civil|Criminal)\s+Procedure)"
    r"(?:\s*,?\s*((?:18|19|20)\d{2}))?"
)
_ACT_ABBR_RE = re.compile(
    r"^\s*,?\s*(?:(?:of|under)\s+(?:the\s+)?)?((?:[A-Z][A-Za-z]?\.?\s?){1,6}(?:\s+Act)?)(?![A-Za-z])"
)
_CLAUSE_END_RE = re.compile(r"[;\n]|(?<!\b[A-Za-z])\.\s+(?=[A-Z])")

# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CitationKey:
    """A judgment citation's fields, normalised. Equality is the citation."""

    reporter: str  # "SCC", "SCC OnLine", "AIR", "SCR", "INSC" or a High Court code
    year: int
    volume: str = ""
    series: str = ""
    court: str = ""
    page: str = ""  # page, or the neutral citation's number

    def cache_key(self) -> str:
        return "|".join(
            [self.reporter.upper(), str(self.year), self.volume, self.series.upper(),
             self.court.upper(), self.page]
        )

    def render(self) -> str:
        """The canonical citation string: the only text ever sent out."""
        if self.reporter == "SCC":
            series = " ({})".format(self.series) if self.series else ""
            return "({}) {} SCC{} {}".format(self.year, self.volume, series, self.page)
        if self.reporter == "SCC OnLine":
            return "{} SCC OnLine {} {}".format(self.year, _court_display(self.court), self.page)
        if self.reporter == "AIR":
            return "AIR {} {} {}".format(self.year, _court_display(self.court), self.page)
        if self.reporter == "SCR":
            return "({}) {} SCR {}".format(self.year, self.volume, self.page)
        if self.reporter == "INSC":
            return "{} INSC {}".format(self.year, self.page)
        bench = "-{}".format(self.court) if self.court else ""
        return "{}:{}{}:{}".format(self.year, self.reporter, bench, self.page)


@dataclass
class JudgmentCitation:
    """One distinct judgment citation of a draft (its first occurrence)."""

    key: CitationKey
    text: str  # as written, emphasis removed, whitespace collapsed
    start: int  # span in the original Markdown
    end: int
    anchor: str  # the exact Markdown text of the span
    case_name: Optional[str] = None
    parties: Tuple[str, ...] = ()
    occurrences: int = 1


@dataclass
class SectionRef:
    """One distinct (act, section) reference of a draft."""

    act: str  # the act as written
    section: str  # the number as written ("13(1)(d)")
    start: int
    end: int
    anchor: str
    statute: str = ""  # register key or index code, when resolved


@dataclass
class Lookup:
    """What the sources said about one citation; name-independent (cached)."""

    outcome: str  # _FOUND | _NOT_FOUND | _UNCHECKED
    reason: str = ""
    titles: Tuple[str, ...] = ()
    doc_id: str = ""


@dataclass
class JudgmentResult:
    citation: JudgmentCitation
    status: str
    reason: str = ""
    title: str = ""


@dataclass
class SectionResult:
    ref: SectionRef
    status: str
    act_name: str = ""
    omitted: bool = False
    repealed_by: str = ""
    successor: str = ""
    successor_act: str = ""


@dataclass
class CheckStats:
    unrecognised: int = 0
    no_act: int = 0
    cache_hits: int = 0
    kanoon_requests: int = 0
    vertex_queries: int = 0
    rate_limited: int = 0
    model_extract: str = MODEL_EXTRACT_OFF
    timeout: bool = False
    skipped: str = "none"


@dataclass
class CitationCheckResult:
    judgments: List[JudgmentResult] = field(default_factory=list)
    sections: List[SectionResult] = field(default_factory=list)
    stats: CheckStats = field(default_factory=CheckStats)
    items: List[Dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def _court_display(court: str) -> str:
    c = court or ""
    if len(c) <= 2 or "&" in c:
        return c.upper()
    return c[:1].upper() + c[1:].lower()


def _norm_court(raw: str) -> str:
    return re.sub(r"[\s.]", "", raw or "").upper()


def _norm_series(raw: str) -> str:
    s = re.sub(r"[\s.]", "", raw or "").lower()
    return {"cri": "Cri", "l&s": "L&S", "civ": "Civ", "tax": "Tax"}.get(s, "")


def _strip_number(n: str) -> str:
    return (n or "").lstrip("0") or "0"


def _clean_with_map(markdown: str) -> Tuple[str, List[int]]:
    """``markdown`` without emphasis characters and with whitespace runs
    collapsed to one space (newlines kept), plus the original index of each
    kept character."""
    out: List[str] = []
    idx: List[int] = []
    prev_space = False
    for i, ch in enumerate(markdown or ""):
        if ch in _EMPHASIS_CHARS:
            continue
        if ch == "\n":
            if out and out[-1] == " ":
                out.pop()
                idx.pop()
            out.append("\n")
            idx.append(i)
            prev_space = True
            continue
        if ch.isspace():
            if prev_space:
                continue
            out.append(" ")
            idx.append(i)
            prev_space = True
            continue
        out.append(ch)
        idx.append(i)
        prev_space = False
    return "".join(out), idx


def _excluded_zones(markdown: str) -> List[Tuple[int, int]]:
    """Spans of the original Markdown no citation may come from: URLs,
    ``<check total: ...>`` markers and ``<Label>`` placeholders."""
    zones = [m.span() for m in _URL_RE.finditer(markdown or "")]
    zones += [m.span() for m in TOTAL_MARKER_RE.finditer(markdown or "")]
    zones += [m.span() for m in PLACEHOLDER_RE.finditer(markdown or "")]
    return sorted(zones)


def _in_zone(zones: List[Tuple[int, int]], start: int, end: int) -> bool:
    return any(s < end and start < e for s, e in zones)


def _orig_span(idx: List[int], start: int, end: int) -> Tuple[int, int]:
    if not idx or end <= start:
        return 0, 0
    return idx[start], idx[min(end, len(idx)) - 1] + 1


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _key_from_match(kind: str, m: re.Match) -> Optional[CitationKey]:
    try:
        if kind == "SCC":
            return CitationKey("SCC", int(m.group(1)), volume=_strip_number(m.group(2)),
                               series=_norm_series(m.group(3) or ""),
                               page=_strip_number(m.group(4)))
        if kind == "SCC OnLine":
            return CitationKey("SCC OnLine", int(m.group(1)), court=_norm_court(m.group(2)),
                               page=_strip_number(m.group(3)))
        if kind == "AIR":
            return CitationKey("AIR", int(m.group(1)), court=_norm_court(m.group(2)),
                               page=_strip_number(m.group(3)))
        if kind == "SCR":
            return CitationKey("SCR", int(m.group(1)), volume=_strip_number(m.group(2)),
                               page=_strip_number(m.group(3)))
        if kind == "INSC":
            return CitationKey("INSC", int(m.group(1)), page=_strip_number(m.group(2)))
        if kind == "HC":
            return CitationKey(m.group(2), int(m.group(1)), court=m.group(3) or "",
                               page=_strip_number(m.group(4)))
    except (TypeError, ValueError):
        return None
    return None


_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("SCC OnLine", _RE_SCC_ONLINE),
    ("SCC", _RE_SCC),
    ("AIR", _RE_AIR),
    ("SCR", _RE_SCR),
    ("INSC", _RE_INSC),
    ("HC", _RE_HC_NEUTRAL),
)


def _scan(text: str) -> List[Tuple[int, int, CitationKey]]:
    """Every citation match in ``text``, in order, without overlaps."""
    hits: List[Tuple[int, int, CitationKey]] = []
    for kind, pattern in _PATTERNS:
        for m in pattern.finditer(text or ""):
            key = _key_from_match(kind, m)
            if key is not None:
                hits.append((m.start(), m.end(), key))
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    out: List[Tuple[int, int, CitationKey]] = []
    last_end = -1
    for start, end, key in hits:
        if start < last_end:
            continue
        out.append((start, end, key))
        last_end = end
    return out


def parse_citation(text: str) -> Optional[CitationKey]:
    """The :class:`CitationKey` of one citation string, or None.

    Emphasis and dots in reporter names do not matter (``S.C.C.`` is
    ``SCC``; ``SCC Online`` is ``SCC OnLine``). The string must be the
    citation and little else: at most a few stray characters around it.
    """
    clean, _ = _clean_with_map(text or "")
    clean = clean.strip()
    # As written first; then with spaces restored between digits, letters
    # and brackets ("(2031)4SCC999"), which the drafting model sometimes emits.
    spaced = re.sub(r"(?<=[0-9])(?=[A-Za-z(\[])|(?<=[A-Za-z)\]])(?=[0-9])", " ", clean)
    for candidate in (clean, spaced):
        hits = _scan(candidate)
        if len(hits) != 1:
            continue
        start, end, key = hits[0]
        rest = (candidate[:start] + candidate[end:]).strip(" ,.;:()[]\"'")
        if len(rest) <= 3:
            return key
    return None


def _case_name_before(clean: str, cite_start: int, floor: int) -> Tuple[Optional[str], Tuple[str, ...]]:
    """The nearest "<A> v. <B>" ending just before a citation, in the same
    sentence and at most :data:`CASE_NAME_WINDOW` chars before it."""
    lo = max(floor, cite_start - CASE_NAME_WINDOW)
    window = clean[lo:cite_start]
    nl = window.rfind("\n")
    if nl >= 0:
        window = window[nl + 1:]
    seps = list(_PARTY_SEP_RE.finditer(window))
    if not seps:
        return None, ()
    sep = seps[-1]
    left_words = window[: sep.start()].split()
    right_text = window[sep.end():]
    # Left side: capitalised words (and connectors) going back from "v.".
    left: List[str] = []
    for word in reversed(left_words):
        bare = word.strip("\"'()[]")
        if word.endswith((",", ";", ":")) or word.endswith(".") and not _is_abbrev(bare):
            if left:
                break
        if not bare:
            break
        if bare[:1].isupper() or bare[:1].isdigit() or bare.lower() in _NAME_CONNECTORS:
            left.insert(0, bare.rstrip(",;:"))
            if len(left) >= _NAME_MAX_WORDS:
                break
            continue
        break
    while left and left[0].lower() in _NAME_CONNECTORS:
        left.pop(0)
    # Right side: up to a comma, a bracket or the citation.
    right: List[str] = []
    consumed = 0
    for word in right_text.split(" "):
        consumed += len(word) + 1
        if not word:
            continue
        bare = word.strip("\"'")
        if bare.startswith(("(", "[")):
            break
        if not (bare[:1].isupper() or bare[:1].isdigit() or bare.lower().rstrip(",") in _NAME_CONNECTORS):
            break
        stop = bare.endswith((",", ";", ":"))
        right.append(bare.rstrip(",;:"))
        if stop or len(right) >= _NAME_MAX_WORDS:
            break
    while right and right[-1].lower() in _NAME_CONNECTORS:
        right.pop()
    if not left or not right:
        return None, ()
    # The case name must lead into the citation: only a short gap between.
    gap = right_text[consumed:] if consumed < len(right_text) else ""
    if len(gap.strip(" ,;:()[]")) > 40 or re.search(r"[.;!?]\s+[A-Z]", gap):
        return None, ()
    a, b = " ".join(left), " ".join(right)
    sep_text = sep.group(0).strip()
    return "{} {} {}".format(a, sep_text, b), (a, b)


_ABBREVIATIONS = frozenset({
    "ltd", "pvt", "co", "corp", "inc", "no", "nos", "m/s", "mr", "mrs", "ms", "dr", "st",
    "bros", "anr", "ors", "v", "vs", "u/s",
})


def _is_abbrev(word: str) -> bool:
    w = (word or "").rstrip(".").lower()
    return w in _ABBREVIATIONS or len(w) == 1


def extract_judgment_citations(markdown: str) -> List[JudgmentCitation]:
    """Distinct judgment citations of a draft, in document order.

    Pure. A candidate inside a URL, a ``<check total: ...>`` marker or a
    ``<Label>`` placeholder is ignored. De-duplicated by :class:`CitationKey`;
    the first span is kept and later ones are counted.
    """
    markdown = markdown or ""
    clean, idx = _clean_with_map(markdown)
    zones = _excluded_zones(markdown)
    out: Dict[CitationKey, JudgmentCitation] = {}
    floor = 0
    for start, end, key in _scan(clean):
        o_start, o_end = _orig_span(idx, start, end)
        if _in_zone(zones, o_start, o_end):
            continue
        if key in out:
            out[key].occurrences += 1
            floor = end
            continue
        case_name, parties = _case_name_before(clean, start, floor)
        out[key] = JudgmentCitation(
            key=key,
            text=clean[start:end],
            start=o_start,
            end=o_end,
            anchor=markdown[o_start:o_end],
            case_name=case_name,
            parties=parties,
        )
        floor = end
    return list(out.values())


def count_unrecognised(markdown: str) -> int:
    """Distinct references in reporters this check does not cover."""
    markdown = markdown or ""
    clean, idx = _clean_with_map(markdown)
    zones = _excluded_zones(markdown)
    seen = set()
    for pattern in _UNRECOGNISED_RES:
        for m in pattern.finditer(clean):
            o_start, o_end = _orig_span(idx, m.start(), m.end())
            if _in_zone(zones, o_start, o_end):
                continue
            seen.add(re.sub(r"[\s.]", "", m.group(0)).lower())
    return len(seen)


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _resolve_act(name: str) -> str:
    """Register key or index code for an act name; "" when unknown."""
    from app.statutes.register import RegisterError, get_register, get_section_index

    try:
        key, _legacy = get_register().lookup_act(name)
    except RegisterError:
        key = None
    if key:
        return key
    index = get_section_index()
    return (index.lookup_act(name) if index else None) or ""


def _act_after(tail: str) -> Tuple[str, int]:
    """The act named at the start of ``tail``: ``(act, length)``; ``("", 0)``."""
    for pattern in (_ACT_PROCEDURE_RE, _ACT_OF_RE, _ACT_COMMA_RE):
        m = pattern.match(tail)
        if m:
            act = m.group(1).strip()
            if m.group(2):
                act = "{}, {}".format(act, m.group(2))
            return act, m.end()
    m = _ACT_ABBR_RE.match(tail)
    if m:
        candidate = m.group(1).strip()
        # Try the longest prefix that resolves: "BNS read with ..." -> "BNS".
        words = candidate.split()
        for n in range(len(words), 0, -1):
            act = " ".join(words[:n])
            if _resolve_act(act):
                length = m.start(1) + len(" ".join(candidate.split()[:n]))
                return act, length
    return "", 0


def extract_section_refs(markdown: str) -> Tuple[List[SectionRef], int]:
    """Distinct (act, section) references of a draft, and the count of
    section references with no act in their clause (not checked).

    Pure. "Sections 3, 4 and 5 of the X Act" yields three references.
    ``Order``/``Rule``/``Article``/``Schedule`` references are not matched.
    """
    from app.statutes.register import section_key

    markdown = markdown or ""
    clean, idx = _clean_with_map(markdown)
    zones = _excluded_zones(markdown)
    refs: List[SectionRef] = []
    seen = set()
    no_act = 0
    for m in _SECTION_RE.finditer(clean):
        o_start, o_end = _orig_span(idx, m.start(), m.end())
        if _in_zone(zones, o_start, o_end):
            continue
        tail = clean[m.end(): m.end() + 200]
        end = _CLAUSE_END_RE.search(tail)
        if end:
            tail = tail[: end.start()]
        nxt = _SECTION_RE.search(tail)
        if nxt:
            tail = tail[: nxt.start()]
        act, act_len = _act_after(tail)
        numbers = [n.strip() for n in _SECTION_SPLIT_RE.split(m.group(1)) if n.strip()]
        if not act:
            no_act += len(numbers)
            continue
        statute = _resolve_act(act)
        a_start, a_end = _orig_span(idx, m.start(), m.end() + act_len)
        anchor = markdown[a_start:a_end]
        for number in numbers:
            dedupe = (statute or act.lower(), section_key(number))
            if not dedupe[1] or dedupe in seen:
                continue
            seen.add(dedupe)
            refs.append(SectionRef(
                act=act, section=number, start=a_start, end=a_end, anchor=anchor,
                statute=statute,
            ))
    return refs, no_act


def check_sections(refs: List[SectionRef]) -> List[SectionResult]:
    """Register status of each reference. Pure (dictionary lookups only)."""
    from app.statutes.register import (
        RegisterError,
        check_provision,
        get_register,
        get_section_index,
    )

    try:
        register = get_register()
    except RegisterError:
        register = None
    index = get_section_index()
    out: List[SectionResult] = []
    for ref in refs:
        key, is_legacy = register.lookup_act(ref.act) if register else (None, False)
        if is_legacy and register is not None and key in register.legacy:
            legacy = register.legacy[key]
            successor_act = ""
            current = register.statutes.get(legacy.succeeded_by)
            if current is not None:
                successor_act = current.canonical_name
            out.append(SectionResult(
                ref, SECTION_SUPERSEDED, act_name=legacy.canonical_name,
                successor=legacy.successor_section(ref.section) or "",
                successor_act=successor_act or legacy.succeeded_by,
            ))
            continue
        result = check_provision(ref.act, ref.section)
        status = result.get("registerStatus")
        code = str(result.get("statute") or "")
        act_name = _official_act_name(code, register, index) or ref.act
        if status == "verified":
            out.append(SectionResult(ref, SECTION_OK, act_name=act_name))
        elif status == "invalid":
            out.append(SectionResult(ref, SECTION_INVALID, act_name=act_name,
                                     omitted=bool(result.get("omitted"))))
        elif result.get("repealed"):
            out.append(SectionResult(ref, SECTION_REPEALED, act_name=act_name,
                                     repealed_by=str(result.get("repealedBy") or "")))
        else:
            out.append(SectionResult(ref, SECTION_UNCHECKED, act_name=act_name))
    return out


def _official_act_name(code: str, register: Any, index: Any) -> str:
    if not code:
        return ""
    if register is not None and code in register.statutes:
        return register.statutes[code].canonical_name
    if index is not None:
        body = index.acts.get(code) or index.repealed.get(code)
        if body and body.get("name"):
            return str(body["name"])
    return ""


# ---------------------------------------------------------------------------
# Matching a fetched judgment
# ---------------------------------------------------------------------------


def _haystack(text: str) -> str:
    t = (text or "").lower().replace(".", "")
    t = re.sub(r"\s*&\s*", "&", t)
    return re.sub(r"\s+", " ", t)


def _token_pattern(tokens: List[str]) -> re.Pattern:
    """Tokens in order, separated by non-alphanumerics (required between two
    digits or two letters), with boundaries at both ends. Numbers may carry
    leading zeros."""
    parts: List[str] = []
    prev = ""
    for tok in tokens:
        if tok.isdigit():
            body = "0*" + re.escape(_strip_number(tok))
        else:
            body = re.escape(tok.lower())
        if prev:
            same = (prev[-1].isdigit() and tok[0].isdigit()) or (prev[-1].isalpha() and tok[0].isalpha())
            parts.append(r"[^a-z0-9&]+" if same else r"[^a-z0-9&]*")
        parts.append(body)
        prev = tok
    return re.compile(r"(?<![a-z0-9&])" + "".join(parts) + r"(?![a-z0-9&])")


def _renderings(key: CitationKey) -> List[List[str]]:
    y, v, p = str(key.year), key.volume, key.page
    series = [key.series.lower()] if key.series else []
    court = key.court.lower()
    if key.reporter == "SCC":
        return [[y, v, "scc"] + series + [p], [y, "scc"] + series + [v, p]]
    if key.reporter == "SCC OnLine":
        return [[y, "scc", "online", court, p], [y, "scconline", court, p]]
    if key.reporter == "AIR":
        out = [["air", y, court, p], [y, "air", court, p]]
        if court == "sc":
            out += [[y, "air", p], ["air", y, "supreme", "court", p]]
        return out
    if key.reporter == "SCR":
        return [[y, v, "scr", p], [y, "scr", v, p]]
    if key.reporter == "INSC":
        return [[y, "insc", p]]
    head = [y, key.reporter.lower()] + ([court] if court else [])
    return [head + [p]]


def citation_matches(key: CitationKey, judgment_text: str) -> bool:
    """Whether ``judgment_text`` carries the citation, in any rendering known
    for its reporter (the draft's order and Indian Kanoon's "equivalent
    citations" orders). Compared on fields; dots and case do not matter."""
    hay = _haystack((judgment_text or "")[:14000])
    if not hay:
        return False
    return any(_token_pattern(tokens).search(hay) for tokens in _renderings(key))


_NAME_STOPWORDS = frozenset({
    "the", "and", "ors", "others", "anr", "another", "ltd", "limited", "pvt", "private",
    "state", "of", "union", "india", "co", "m/s", "ms",
})


def _name_tokens(text: str) -> List[str]:
    t = (text or "").lower().replace("m/s", " ")
    return [w for w in re.findall(r"[a-z0-9]+", t) if w not in _NAME_STOPWORDS]


def name_matches(parties: Tuple[str, ...], title: str) -> Optional[bool]:
    """Whether a judgment title names the draft's parties; None when the
    draft gave no case name.

    A side matches when one of its words of 4+ letters (stop-words such as
    "State", "Union", "India", "Ltd" removed) is in the title. Every side that
    has such a word must match; a side with none ("State of X") is ignored.
    Party order does not matter.
    """
    if not parties:
        return None
    title_tokens = set(_name_tokens(title))
    for side in parties:
        words = [w for w in _name_tokens(side) if len(w) >= 4 and w.isalpha()]
        if not words:
            continue
        if not any(w in title_tokens for w in words):
            return False
    return True


# ---------------------------------------------------------------------------
# Rate limiter and cache (process-wide)
# ---------------------------------------------------------------------------

# Clock and sleep, module-level so tests can drive them.
_now: Callable[[], float] = time.monotonic
_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep


class KanoonLimiter:
    """At most ``max_concurrency`` Indian Kanoon requests in flight, starts at
    least ``min_interval`` apart, and a hold of :data:`KANOON_BACKOFF_SECONDS`
    after a 429/503. Waiting counts against the caller's deadline: a request
    that could only start after it is not made."""

    def __init__(self, *, min_interval: float, max_concurrency: int) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self._sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._next_start = 0.0
        self.backoff_until = 0.0

    def in_backoff(self) -> bool:
        return _now() < self.backoff_until

    def note_throttled(self) -> None:
        self.backoff_until = max(self.backoff_until, _now() + KANOON_BACKOFF_SECONDS)

    async def run(self, deadline: float, request: Callable[[], Awaitable[Any]]) -> Tuple[bool, Any]:
        """``(granted, result)``; ``(False, None)`` when no slot before the
        deadline or during a back-off."""
        async with self._sem:
            now = _now()
            if now < self.backoff_until:
                return False, None
            start = max(now, self._next_start)
            if start > deadline:
                return False, None
            self._next_start = start + self.min_interval
            if start > now:
                await _sleep(start - now)
            return True, await request()


_limiter: Optional[KanoonLimiter] = None
_limiter_sig: Tuple[Any, ...] = ()
_cache: "OrderedDict[str, Tuple[float, Lookup]]" = OrderedDict()
_inflight: Dict[str, "asyncio.Future[Lookup]"] = {}


def _get_limiter() -> KanoonLimiter:
    """The process-wide limiter, rebuilt when its settings or the running
    event loop change (a semaphore is bound to one loop)."""
    global _limiter, _limiter_sig
    from app.core.config import settings

    loop = asyncio.get_running_loop()
    sig = (
        id(loop),
        float(getattr(settings, "draft_citation_kanoon_min_interval_seconds", 1.0) or 0),
        int(getattr(settings, "draft_citation_kanoon_max_concurrency", 2) or 1),
    )
    if _limiter is None or sig != _limiter_sig:
        backoff = _limiter.backoff_until if _limiter is not None else 0.0
        _limiter = KanoonLimiter(min_interval=sig[1], max_concurrency=sig[2])
        _limiter.backoff_until = backoff
        _limiter_sig = sig
    return _limiter


def reset_state() -> None:
    """Forget the cache, in-flight lookups and the limiter (tests)."""
    global _limiter, _limiter_sig
    _cache.clear()
    _inflight.clear()
    _limiter = None
    _limiter_sig = ()


def _cache_get(key: str) -> Optional[Lookup]:
    entry = _cache.get(key)
    if entry is None:
        return None
    expires, lookup = entry
    if _now() >= expires:
        _cache.pop(key, None)
        return None
    _cache.move_to_end(key)
    return lookup


def _cache_put(key: str, lookup: Lookup) -> None:
    if lookup.outcome == _FOUND:
        ttl = CACHE_TTL_FOUND_SECONDS
    elif lookup.outcome == _NOT_FOUND:
        ttl = CACHE_TTL_NOT_FOUND_SECONDS
    else:
        return  # could_not_check is never cached
    _cache[key] = (_now() + ttl, lookup)
    _cache.move_to_end(key)
    while len(_cache) > CACHE_MAX_ENTRIES:
        _cache.popitem(last=False)


# ---------------------------------------------------------------------------
# Verifying one judgment
# ---------------------------------------------------------------------------


def _first_line(text: str) -> str:
    return (text or "").strip().split("\n", 1)[0][:300]


async def _kanoon(stats: CheckStats, deadline: float, request: Callable[[], Awaitable[Any]]) -> Tuple[str, Any]:
    """One rate-limited Indian Kanoon request: ``("ok"|"failed"|"limited", result)``.

    ``result`` is the ``*_with_status`` tuple; a 429/503 starts the back-off.
    """
    limiter = _get_limiter()
    granted, result = await limiter.run(deadline, request)
    if not granted:
        stats.rate_limited += 1
        return "limited", None
    stats.kanoon_requests += 1
    ok, status = result[-2], result[-1]
    if status in THROTTLE_STATUSES:
        limiter.note_throttled()
    return ("ok" if ok else "failed"), result


async def _match_rows(
    key: CitationKey,
    rows: List[Dict[str, str]],
    stats: CheckStats,
    deadline: float,
    *,
    use_snippets: bool = False,
) -> Tuple[Optional[Lookup], bool, bool]:
    """Fetch up to :data:`MAX_FETCHES_PER_CITATION` rows and look for the
    citation: ``(found, all_fetches_answered, limited)``."""
    from app.search import case_law_finder

    answered, limited = True, False
    for row in rows[:MAX_FETCHES_PER_CITATION]:
        url = str(row.get("url") or "")
        title = str(row.get("title") or "")
        if "indiankanoon.org" not in url:
            continue
        snippet = str(row.get("snippet") or "")
        if use_snippets and snippet and citation_matches(key, "{}\n{}".format(title, snippet)):
            return Lookup(_FOUND, titles=(title,), doc_id=_doc_id(url)), answered, limited
        state, result = await _kanoon(
            stats, deadline,
            lambda u=url: case_law_finder.fetch_judgment_text_with_status(u),
        )
        if state == "limited":
            limited = True
            answered = False
            if snippet and citation_matches(key, "{}\n{}".format(title, snippet)):
                return Lookup(_FOUND, titles=(title,), doc_id=_doc_id(url)), answered, limited
            continue
        if state == "failed":
            answered = False
            continue
        text = result[0]
        if citation_matches(key, text):
            titles = tuple(t for t in (title, _first_line(text)) if t)
            return Lookup(_FOUND, titles=titles, doc_id=_doc_id(url)), answered, limited
    return None, answered, limited


def _doc_id(url: str) -> str:
    m = re.search(r"/doc(?:fragment)?/(\d+)", url or "")
    return m.group(1) if m else ""


async def _lookup_sources(key: CitationKey, stats: CheckStats, deadline: float) -> Lookup:
    """Ask the sources about one citation (no cache). Sends the quoted
    citation string only."""
    from app.search import case_law_finder, vertex_ai_search

    query = '"{}"'.format(key.render())
    limiter = _get_limiter()
    kanoon_answered = False
    kanoon_reason = ""
    if limiter.in_backoff():
        kanoon_reason = REASON_RATE_LIMITED
    else:
        state, result = await _kanoon(
            stats, deadline,
            lambda: case_law_finder.search_indiankanoon_with_status(query, limit=KANOON_SEARCH_LIMIT),
        )
        if state == "limited":
            kanoon_reason = REASON_RATE_LIMITED
        elif state == "failed":
            # The source failed: never "not found"; Vertex is a fallback only
            # for a source that answered (or one in back-off).
            return Lookup(_UNCHECKED, reason=REASON_ERROR)
        else:
            rows = result[0]
            found, fetched_ok, limited = await _match_rows(key, rows, stats, deadline)
            if found is not None:
                return found
            kanoon_answered = fetched_ok
            if not fetched_ok:
                kanoon_reason = REASON_RATE_LIMITED if limited else REASON_ERROR

    vertex_configured = vertex_ai_search.is_configured()
    vertex_answered = False
    if vertex_configured:
        stats.vertex_queries += 1
        rows, ok = await vertex_ai_search.search_indiankanoon_checked(query)
        if ok:
            found, fetched_ok, limited = await _match_rows(
                key, rows, stats, deadline, use_snippets=limiter.in_backoff(),
            )
            if found is not None:
                return found
            vertex_answered = fetched_ok
            if not fetched_ok and not kanoon_reason:
                kanoon_reason = REASON_RATE_LIMITED if limited else REASON_ERROR
        elif not kanoon_reason:
            kanoon_reason = REASON_ERROR

    if kanoon_answered and (vertex_answered or not vertex_configured):
        return Lookup(_NOT_FOUND)
    return Lookup(_UNCHECKED, reason=kanoon_reason or REASON_ERROR)


async def verify_judgment(
    key: CitationKey,
    *,
    deadline: Optional[float] = None,
    stats: Optional[CheckStats] = None,
) -> Lookup:
    """What the sources say about one citation, through the cache.

    Concurrent lookups of the same citation share one in-flight lookup; the
    first caller runs it. ``could_not_check`` is never cached. Never raises
    except ``asyncio.CancelledError`` (then nothing is cached).
    """
    stats = stats if stats is not None else CheckStats()
    deadline = deadline if deadline is not None else _now() + 3600.0
    ck = key.cache_key()
    cached = _cache_get(ck)
    if cached is not None:
        stats.cache_hits += 1
        return cached
    pending = _inflight.get(ck)
    if pending is not None and not pending.done():
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            if pending.cancelled():
                return Lookup(_UNCHECKED, reason=REASON_TIMEOUT)
            raise
    loop = asyncio.get_running_loop()
    fut: "asyncio.Future[Lookup]" = loop.create_future()
    _inflight[ck] = fut
    result = Lookup(_UNCHECKED, reason=REASON_TIMEOUT)
    try:
        try:
            result = await _lookup_sources(key, stats, deadline)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("draft_citation_check lookup failed: {}", type(exc).__name__)
            result = Lookup(_UNCHECKED, reason=REASON_ERROR)
        _cache_put(ck, result)
        return result
    finally:
        if _inflight.get(ck) is fut:
            _inflight.pop(ck, None)
        if not fut.done():
            fut.set_result(result)


def _judgment_result(citation: JudgmentCitation, lookup: Lookup) -> JudgmentResult:
    if lookup.outcome == _NOT_FOUND:
        return JudgmentResult(citation, STATUS_NOT_FOUND)
    if lookup.outcome != _FOUND:
        return JudgmentResult(citation, STATUS_COULD_NOT_CHECK, reason=lookup.reason or REASON_ERROR)
    title = lookup.titles[0] if lookup.titles else ""
    if not citation.parties:
        return JudgmentResult(citation, STATUS_VERIFIED, title=title)
    # The name comparison is redone per draft: the same citation can be
    # cited under different names.
    for candidate in lookup.titles:
        if name_matches(citation.parties, candidate):
            return JudgmentResult(citation, STATUS_VERIFIED, title=candidate)
    return JudgmentResult(citation, STATUS_NAME_MISMATCH, title=title)


# ---------------------------------------------------------------------------
# Optional model fallback
# ---------------------------------------------------------------------------

DRAFT_CITATION_EXTRACT_SCHEMA: Dict[str, Any] = {"type": "array", "items": {"type": "string"}}


@meter_usage
async def run_draft_citation_extract(prompt: str) -> str:
    """The optional routed, metered extraction call (route key
    ``draft_citation_extract``)."""
    from app.prompts.drafting import DRAFT_CITATION_EXTRACT_INSTRUCTION

    return await gemini_client.generate(
        prompt,
        system_instruction=DRAFT_CITATION_EXTRACT_INSTRUCTION,
        temperature=0,
        max_tokens=1500,
        thinking_level="LOW",
        task="draft_citation_extract",
        repair_json=False,
        response_mime_type="application/json",
        response_schema=DRAFT_CITATION_EXTRACT_SCHEMA,
    )


def _needs_model_extract(markdown: str, found: List[JudgmentCitation]) -> bool:
    """A "v." case name with no recognised citation within its reach."""
    clean, idx = _clean_with_map(markdown)
    starts = sorted(c.start for c in found)
    for m in _PARTY_SEP_RE.finditer(clean):
        at = idx[m.start()] if m.start() < len(idx) else 0
        i = bisect.bisect_left(starts, at)
        if i < len(starts) and starts[i] - at <= CASE_NAME_WINDOW:
            continue
        return True
    return False


async def _model_extract(
    markdown: str, found: List[JudgmentCitation], stats: CheckStats, timeout: Optional[float]
) -> List[JudgmentCitation]:
    from app.prompts.drafting import build_draft_citation_extract_prompt

    prompt = build_draft_citation_extract_prompt(
        draft_markdown=markdown, already_found=[c.text for c in found],
    )
    try:
        async with asyncio.timeout(timeout):
            raw = await run_draft_citation_extract(prompt)
    except asyncio.CancelledError:
        logger.warning("draft_citation_check cancelled during the model call")
        raise
    except TimeoutError:
        stats.model_extract = MODEL_EXTRACT_TIMEOUT
        return []
    except Exception as exc:
        logger.warning("draft_citation_check model call failed: {}", type(exc).__name__)
        stats.model_extract = MODEL_EXTRACT_ERROR
        return []
    if is_generation_error(raw):
        stats.model_extract = MODEL_EXTRACT_ERROR
        return []
    if not (raw or "").strip():
        # An empty reply is a content-filter block: final, never retried.
        stats.model_extract = MODEL_EXTRACT_BLOCKED
        return []
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```\w*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        stats.model_extract = MODEL_EXTRACT_INVALID
        return []
    if isinstance(data, dict):
        data = data.get("citations")
    if not isinstance(data, list):
        stats.model_extract = MODEL_EXTRACT_INVALID
        return []
    stats.model_extract = MODEL_EXTRACT_OK
    clean, idx = _clean_with_map(markdown)
    known = {c.key for c in found}
    zones = _excluded_zones(markdown)
    out: List[JudgmentCitation] = []
    for value in data[:MODEL_EXTRACT_MAX_ITEMS]:
        if not isinstance(value, str) or not value.strip():
            continue
        s = value.strip()
        # Verbatim only: the model may point at text, never add a citation.
        o_start = markdown.find(s)
        if o_start >= 0:
            o_end = o_start + len(s)
            c_start = bisect.bisect_left(idx, o_start)
        else:
            c_start = clean.find(s)
            if c_start < 0:
                continue
            o_start, o_end = _orig_span(idx, c_start, c_start + len(s))
        key = parse_citation(s)
        if key is None or key in known or _in_zone(zones, o_start, o_end):
            continue
        known.add(key)
        case_name, parties = _case_name_before(clean, c_start, 0)
        cleaned, _ = _clean_with_map(s)
        out.append(JudgmentCitation(
            key=key, text=" ".join(cleaned.split()), start=o_start, end=o_end,
            anchor=markdown[o_start:o_end], case_name=case_name, parties=parties,
        ))
    return out


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _is_english(language: Optional[str]) -> bool:
    return (language or "").strip().lower() in ("", "english", "en")


async def check_draft_citations(
    markdown: str,
    *,
    timeout_seconds: float,
    draft_language: Optional[str] = None,
    model_extract: Optional[bool] = None,
) -> CitationCheckResult:
    """Check every judgment and section cited in ``markdown``.

    Bounded by ``timeout_seconds``: lookups unfinished at the deadline are
    cancelled and reported ``could_not_check`` (``timeout``); finished ones
    keep their status and are cached. Never raises except
    ``asyncio.CancelledError``; an internal failure logs one WARNING (the
    exception type) and returns an empty result. Logs exactly one
    ``draft_citation_check`` line (counts and codes only).
    """
    started = time.monotonic()
    result = CitationCheckResult()
    try:
        result = await _check(markdown, timeout_seconds=timeout_seconds,
                              draft_language=draft_language, model_extract=model_extract)
    except asyncio.CancelledError:
        logger.warning("draft_citation_check cancelled")
        raise
    except Exception as exc:
        logger.warning("draft_citation_check failed: {}", type(exc).__name__)
        result = CitationCheckResult()
    _log_summary(result, int((time.monotonic() - started) * 1000))
    return result


async def _check(
    markdown: str,
    *,
    timeout_seconds: float,
    draft_language: Optional[str],
    model_extract: Optional[bool],
) -> CitationCheckResult:
    from app.core.config import settings

    result = CitationCheckResult()
    stats = result.stats
    if model_extract is None:
        model_extract = bool(getattr(settings, "draft_citation_model_extract_enabled", False))
    if not _is_english(draft_language):
        stats.skipped = "language"
        return result
    markdown = markdown or ""
    loop = asyncio.get_running_loop()
    budget = timeout_seconds if timeout_seconds and timeout_seconds > 0 else None
    loop_deadline = loop.time() + budget if budget is not None else None
    deadline = _now() + (budget if budget is not None else 3600.0)

    citations = extract_judgment_citations(markdown)
    stats.unrecognised = count_unrecognised(markdown)
    refs, stats.no_act = extract_section_refs(markdown)
    result.sections = check_sections(refs)

    if model_extract:
        if _needs_model_extract(markdown, citations):
            remaining = None if loop_deadline is None else max(0.0, loop_deadline - loop.time())
            extra = await _model_extract(markdown, citations, stats, remaining)
            if extra:
                citations = sorted(citations + extra, key=lambda c: c.start)
        else:
            stats.model_extract = MODEL_EXTRACT_NONE

    to_check = citations[:MAX_JUDGMENTS_PER_DRAFT]
    capped = citations[MAX_JUDGMENTS_PER_DRAFT:]
    tasks = [
        asyncio.ensure_future(verify_judgment(c.key, deadline=deadline, stats=stats))
        for c in to_check
    ]
    try:
        if tasks:
            remaining = None if loop_deadline is None else max(0.0, loop_deadline - loop.time())
            done, pending = await asyncio.wait(tasks, timeout=remaining)
            if pending:
                stats.timeout = True
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
    finally:
        # The turn was cancelled: no lookup outlives it.
        left = [t for t in tasks if not t.done()]
        for t in left:
            t.cancel()
        if left:
            await asyncio.wait(left)
    judgments: List[JudgmentResult] = []
    for citation, task in zip(to_check, tasks):
        if task.cancelled() or not task.done():
            judgments.append(JudgmentResult(citation, STATUS_COULD_NOT_CHECK, reason=REASON_TIMEOUT))
            continue
        exc = task.exception()
        if exc is not None:
            judgments.append(JudgmentResult(citation, STATUS_COULD_NOT_CHECK, reason=REASON_ERROR))
            continue
        judgments.append(_judgment_result(citation, task.result()))
    for citation in capped:
        judgments.append(JudgmentResult(citation, STATUS_COULD_NOT_CHECK, reason=REASON_CAP))
    result.judgments = judgments
    result.items = citation_items(result)
    return result


def _log_summary(result: CitationCheckResult, ms: int) -> None:
    j = result.judgments
    s = result.sections
    st = result.stats

    def n_j(status: str) -> int:
        return sum(1 for r in j if r.status == status)

    def n_s(status: str) -> int:
        return sum(1 for r in s if r.status == status)

    logger.info(
        "draft_citation_check judgments={} sections={} verified={} name_mismatch={} "
        "not_found={} unchecked={} invalid={} superseded={} repealed={} unrecognised={} "
        "no_act={} cache_hits={} kanoon_requests={} vertex_queries={} rate_limited={} "
        "model_extract={} items={} timeout={} skipped={} ms={}",
        len(j), len(s), n_j(STATUS_VERIFIED), n_j(STATUS_NAME_MISMATCH), n_j(STATUS_NOT_FOUND),
        n_j(STATUS_COULD_NOT_CHECK), n_s(SECTION_INVALID), n_s(SECTION_SUPERSEDED),
        n_s(SECTION_REPEALED), st.unrecognised, st.no_act, st.cache_hits, st.kanoon_requests,
        st.vertex_queries, st.rate_limited, st.model_extract, len(result.items),
        "yes" if st.timeout else "no", st.skipped, ms,
    )


# ---------------------------------------------------------------------------
# Review items
# ---------------------------------------------------------------------------


def _anchor_of(text: str) -> str:
    from app.langgraph.draft_review import ANCHOR_MAX

    text = (text or "").strip()
    return text if 0 < len(text) <= ANCHOR_MAX else ""


def _section_label(r: SectionResult) -> str:
    return "Section {}".format(" ".join(r.ref.section.split()))


def _problem_item(entry: Any) -> Optional[Tuple[str, int, Dict[str, Any], str]]:
    """``(severity, position, item, label)`` for one problem; None if fine."""
    from app.langgraph.draft_review import _item

    if isinstance(entry, JudgmentResult):
        c = entry.citation
        cite = c.text
        if entry.status == STATUS_NOT_FOUND:
            item = _item(
                "citation", _SEVERITY[STATUS_NOT_FOUND],
                "Citation not found: {}".format(cite),
                "Indian Kanoon{} returned no judgment carrying the citation {}. It was not "
                "found; check it against the report before the draft goes out.".format(
                    " and Vertex AI Search" if _vertex_configured() else "", cite),
                "Ask me for the correct citation of the judgment cited as {}, then correct it "
                "in the draft; remove the reference if I cannot confirm it.".format(cite),
            )
        elif entry.status == STATUS_NAME_MISMATCH:
            item = _item(
                "citation", _SEVERITY[STATUS_NAME_MISMATCH],
                "Case name does not match {}".format(cite),
                "The draft cites {} as {}, but the judgment at this citation is titled "
                "differently: {}.".format(cite, c.case_name or "a different case", entry.title),
                "Ask me to confirm the case name and citation cited as {}, then correct "
                "whichever is wrong.".format(cite),
            )
        else:
            return None
        return item["severity"], c.start, item, cite
    if isinstance(entry, SectionResult):
        r = entry
        label = _section_label(r)
        act = r.act_name or r.ref.act
        if r.status == SECTION_INVALID:
            detail = (
                "The statutory register lists {} of the {} as omitted.".format(label, act)
                if r.omitted else
                "{} is not among the sections of the {} in the statutory register.".format(label, act)
            )
            item = _item(
                "citation", _SEVERITY[SECTION_INVALID],
                "{} is not in the {}".format(label, act), detail,
                "Ask me for the correct provision cited as {} of the {}, then correct it in "
                "the draft.".format(label, act),
            )
        elif r.status == SECTION_SUPERSEDED:
            successor = (
                "Section {} of the {}".format(r.successor, r.successor_act)
                if r.successor else ""
            )
            detail = "The draft cites {} of the {}, which the {} replaced{}.".format(
                label, act, r.successor_act or "new code",
                "; the register maps it to {}".format(successor) if successor else "")
            if successor:
                instruction = (
                    "Ask me whether the facts precede the new code; if not, revise the draft "
                    "to cite {} instead of {} of the {}.".format(successor, label, act))
            else:
                instruction = (
                    "Ask me whether the facts precede the new code; if not, ask me for the "
                    "corresponding provision of the {} and revise {} of the {}.".format(
                        r.successor_act or "new code", label, act))
            item = _item("citation", _SEVERITY[SECTION_SUPERSEDED],
                         "{} is superseded".format(act), detail, instruction)
        elif r.status == SECTION_REPEALED:
            item = _item(
                "citation", _SEVERITY[SECTION_REPEALED],
                "{} has been repealed".format(act),
                "The draft cites {} of the {}, which has been repealed{}.".format(
                    label, act, " by {}".format(r.repealed_by) if r.repealed_by else ""),
                "Ask me whether the repealed {} still governs these facts and revise the "
                "citation if not.".format(act),
            )
        else:
            return None
        return item["severity"], r.ref.start, item, "{} of the {}".format(label, act)
    return None


def _vertex_configured() -> bool:
    try:
        from app.search.vertex_ai_search import is_configured

        return is_configured()
    except Exception:
        return False


def citation_items(result: CitationCheckResult) -> List[Dict[str, Any]]:
    """SIM-230 review items for the problems in ``result`` (category
    ``citation``, ``source="check"``).

    One item per problem citation, ordered high → medium → low then document
    order, at most :data:`MAX_CITATION_ITEMS`; the rest fold into one item of
    the highest remaining severity. Judgments that could not be checked are
    grouped into one low item without ``applyInstruction``. Each item carries
    an internal ``anchor`` (the citation's exact Markdown text, or "" when it
    is too long), popped by ``pop_comment_anchors`` before storage.
    Instructions ask the lawyer; they never propose a replacement citation.
    """
    from app.langgraph.draft_review import APPLY_MAX, DETAIL_MAX, _item, _join_capped

    problems: List[Tuple[int, int, Dict[str, Any], str, str]] = []
    entries: List[Any] = list(result.judgments) + list(result.sections)
    for entry in entries:
        built = _problem_item(entry)
        if built is None:
            continue
        severity, pos, item, label = built
        anchor = entry.citation.anchor if isinstance(entry, JudgmentResult) else entry.ref.anchor
        problems.append((_SEVERITY_RANK[severity], pos, item, label, anchor))
    problems.sort(key=lambda p: (p[0], p[1]))
    items: List[Dict[str, Any]] = []
    for _rank, _pos, item, _label, anchor in problems[:MAX_CITATION_ITEMS]:
        item["anchor"] = _anchor_of(anchor)
        items.append(item)
    rest = problems[MAX_CITATION_ITEMS:]
    if rest:
        severity = SEVERITY_BY_RANK[rest[0][0]]  # highest remaining: rest is sorted
        labels = [p[3] for p in rest]
        item = _item(
            "citation", severity,
            "{} more citation problems".format(len(rest)),
            "These citations also failed the check: {}.".format(
                _join_capped(labels, DETAIL_MAX - 60, sep="; ")),
            "Ask me to confirm each of these citations, then correct the draft: {}.".format(
                _join_capped(labels, APPLY_MAX - 80, sep="; ")),
        )
        item["anchor"] = _anchor_of(rest[0][4])
        items.append(item)
    unchecked = [j for j in result.judgments if j.status == STATUS_COULD_NOT_CHECK]
    if unchecked:
        labels = [j.citation.text for j in unchecked]
        item = _item(
            "citation", "low",
            "{} citation(s) could not be checked".format(len(unchecked)),
            "These judgment citations could not be checked against Indian Kanoon this time "
            "(the source did not answer, the check ran out of time or the draft cites more "
            "than {}); verify them by hand: {}.".format(
                MAX_JUDGMENTS_PER_DRAFT, _join_capped(labels, DETAIL_MAX - 220, sep="; ")),
            "",
        )
        item.pop("applyInstruction", None)
        item["anchor"] = _anchor_of(unchecked[0].citation.anchor)
        items.append(item)
    return items


__all__ = [
    "CitationCheckResult",
    "CitationKey",
    "JudgmentCitation",
    "SectionRef",
    "check_draft_citations",
    "check_sections",
    "citation_items",
    "citation_matches",
    "count_unrecognised",
    "extract_judgment_citations",
    "extract_section_refs",
    "name_matches",
    "parse_citation",
    "reset_state",
    "verify_judgment",
]
