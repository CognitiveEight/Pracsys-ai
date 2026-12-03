"""Sources of the dates and amounts in a delivered draft (SIM-239).

After every English draft the Drafting Assistant delivers, each date (a full
day, month and year) and each rupee amount it states is matched against the
case's stored evidence passages, deterministically:

1. :func:`extract_facts` reads the facts out of the draft's Markdown, skipping
   the zones that are not facts: placeholders and blank forms, ``<check
   total: …>`` markers and table total rows (code computed those), the
   prayer, the verification and the signature block, ``Date:``/``Place:``
   lines, case-law citation sentences, SIM-237 advocate tokens, and the
   draft's own date (today).
2. :func:`match_facts` looks for each one in the passages the panel
   attribution already holds (:class:`app.rag.attribution.Attributor`): a
   date in every way documents write it, an amount as a whole figure
   (``contains_figure``: digit grouping and trailing zero decimals ignored)
   or in lakh/crore. The best hit is the one whose sentence shares most words
   with the draft's sentence; a paper-book index, list of dates or synopsis
   page is used only when nothing else carries the fact (SIM-192).
3. Each occurrence is ``found`` (with a Citation-shaped source: document,
   annexure, page, or sheet and row, or audio timestamp, and a verbatim
   quote), ``provided`` (the lawyer gave the value in the drafting chat), or
   ``not_found``.

No model, embedding or search call is made. :func:`draft_sources` is the
entry point; it never raises except ``asyncio.CancelledError``, runs the
regex work in a worker thread, and logs one line of counts and codes. Never
values, fact text, file names, quotes, document ids or URLs. No module state.
"""

from __future__ import annotations

import asyncio
import bisect
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from loguru import logger

MAX_FACTS = 200
MIN_AMOUNT = 100
TEXT_MAX = 80

STATUS_FOUND = "found"
STATUS_PROVIDED = "provided"
STATUS_NOT_FOUND = "not_found"

OUTCOME_OK = "ok"
OUTCOME_SKIPPED = "skipped"
OUTCOME_NO_EVIDENCE = "no_evidence"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_ERROR = "error"

UNSOURCED_CATEGORY = "unsourced_fact"
UNSOURCED_APPLY_INSTRUCTION = (
    "Ask me to confirm each date and amount the review marked as not found in the "
    "case documents, and correct the draft with my answers."
)
NOT_FOUND_COMMENT = "MEDIUM: Not found in the case documents"

#: India has no daylight saving: a fixed offset is exact.
_IST = timezone(timedelta(hours=5, minutes=30))

_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_MONTH_NUM = {name: i for i, name in enumerate(_MONTHS, 1)}
_MONTH_NUM.update({name[:3]: i for i, name in enumerate(_MONTHS, 1)})
_MONTH_NUM["sept"] = 9
_MONTH_ALT = (
    r"(?:january|february|march|april|may|june|july|august|september|october|november"
    r"|december|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)"
)
_ORD = r"(?:st|nd|rd|th)?"

# Day-first numeric dates: 12.03.2024, 12/3/24, 12-03-2024 (one separator).
_NUMERIC_DATE_RE = re.compile(
    r"(?<![\w./-])(\d{1,2})([./-])(\d{1,2})\2(\d{4}|\d{2})(?![\w])(?!\.\d)(?!/\d)(?!-\d)"
)
# 12th March 2024, 12 March, 2024, 12th day of March, 2024, 12 Mar. 2024.
_DAY_MONTH_RE = re.compile(
    rf"(?<![\w.])(\d{{1,2}}){_ORD}(?:\s+day\s+of|\s+of)?\s+({_MONTH_ALT})\.?,?\s+(\d{{4}})(?!\d)",
    re.IGNORECASE,
)
# March 12, 2024 / March 12th 2024.
_MONTH_DAY_RE = re.compile(
    rf"(?<![\w])({_MONTH_ALT})\.?\s+(\d{{1,2}}){_ORD}(?!\d),?\s+(\d{{4}})(?!\d)",
    re.IGNORECASE,
)
# 12-Mar-2024, 12-March-24.
_DAY_MON_YEAR_RE = re.compile(
    rf"(?<![\w.])(\d{{1,2}})-({_MONTH_ALT})-(\d{{4}}|\d{{2}})(?!\d)", re.IGNORECASE
)
_ISO_DATE_RE = re.compile(r"(?<![\w./-])(\d{4})-(\d{2})-(\d{2})(?![\w])(?!-\d)")

_FIGURE = r"(\d{1,3}(?:,\d{2,3})+|\d+)(\.\d+)?"
_UNIT = r"(lakhs?|lacs?|crores?|cr\.?)"
# A marker, then a figure, an optional lakh/crore unit and "/-".
_MARKED_AMOUNT_RE = re.compile(
    rf"(?:(?<![A-Za-z])(?:rs\.?|inr|rupees)|₹)\s*{_FIGURE}(?:\s*{_UNIT}(?![A-Za-z]))?(?:\s*/-)?",
    re.IGNORECASE,
)
# A bare figure followed by lakh/crore (never "cr": Cr.P.C.).
_UNIT_AMOUNT_RE = re.compile(
    r"(?<![\d.,])(\d+)(\.\d+)?\s*(lakhs?|lacs?|crores?)(?![A-Za-z])(?:\s*/-)?",
    re.IGNORECASE,
)
# The whole value is a figure: a lawyer's chat answer "5,00,000".
_BARE_FIGURE_RE = re.compile(r"^\s*(?:rs\.?|inr|₹)?\s*" + _FIGURE + r"\s*(?:/-)?\s*$",
                             re.IGNORECASE)

# A case-law citation: a party separator and a reporter token or "(2019) 5 S".
_PARTY_SEP_RE = re.compile(r"(?:\bv\.|\bvs\.?|\bversus\b)\s", re.IGNORECASE)
_REPORTER_RE = re.compile(
    r"\b(?:SCC|AIR|SCR|SCALE|Cri\.?\s?L\.?J|DLT)\b|\(\d{4}\)\s*\d+\s+[A-Z]"
)
_DATE_PLACE_LINE_RE = re.compile(r"^\s*(?:[*_]{1,2})?\s*(?:dated?|place)\b", re.IGNORECASE)


@dataclass(frozen=True)
class DraftFact:
    """One date or amount occurrence in a draft."""

    kind: str  # "date" | "amount"
    text: str  # markdown[start:end]
    start: int
    end: int
    value: str  # ISO date, or a decimal rupee string
    sentence: str = ""  # the draft sentence holding it (context for scoring)


@dataclass
class Extraction:
    facts: List[DraftFact]
    excluded: int = 0
    capped: int = 0


# ---------------------------------------------------------------- extraction


def _year(raw: str, today: date) -> int:
    if len(raw) == 4:
        return int(raw)
    yy = int(raw)
    return 2000 + yy if 2000 + yy <= today.year else 1900 + yy


def _iso(y: int, m: int, d: int) -> Optional[str]:
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None  # 31.02.2024: not a date


def _date_spans(text: str, today: date) -> List[Tuple[int, int, str]]:
    out: List[Tuple[int, int, str]] = []
    for m in _NUMERIC_DATE_RE.finditer(text):
        iso = _iso(_year(m.group(4), today), int(m.group(3)), int(m.group(1)))
        if iso:
            out.append((m.start(), m.end(), iso))
    for m in _DAY_MONTH_RE.finditer(text):
        iso = _iso(int(m.group(3)), _MONTH_NUM[m.group(2).lower()], int(m.group(1)))
        if iso:
            out.append((m.start(), m.end(), iso))
    for m in _MONTH_DAY_RE.finditer(text):
        iso = _iso(int(m.group(3)), _MONTH_NUM[m.group(1).lower()], int(m.group(2)))
        if iso:
            out.append((m.start(), m.end(), iso))
    for m in _DAY_MON_YEAR_RE.finditer(text):
        iso = _iso(_year(m.group(3), today), _MONTH_NUM[m.group(2).lower()], int(m.group(1)))
        if iso:
            out.append((m.start(), m.end(), iso))
    for m in _ISO_DATE_RE.finditer(text):
        iso = _iso(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso:
            out.append((m.start(), m.end(), iso))
    return out


def _unit_multiplier(unit: Optional[str]) -> int:
    u = (unit or "").lower().rstrip(".")
    if u.startswith(("lakh", "lac")):
        return 10 ** 5
    if u.startswith(("crore", "cr")):
        return 10 ** 7
    return 1


def amount_value(figure: str, decimals: Optional[str], unit: Optional[str]) -> Optional[Decimal]:
    try:
        value = Decimal(figure.replace(",", "") + (decimals or ""))
    except InvalidOperation:
        return None
    return value * _unit_multiplier(unit)


def format_amount(value: Decimal) -> str:
    """``"500000"``, ``"1250.50"``: whole rupees, else paise."""
    if value == value.to_integral_value():
        return str(int(value))
    return "{:.2f}".format(value)


def _amount_spans(text: str) -> List[Tuple[int, int, str]]:
    out: List[Tuple[int, int, str]] = []
    for rx in (_MARKED_AMOUNT_RE, _UNIT_AMOUNT_RE):
        for m in rx.finditer(text):
            value = amount_value(m.group(1), m.group(2), m.group(3))
            if value is None or value < MIN_AMOUNT:
                continue
            out.append((m.start(), m.end(), format_amount(value)))
    return out


def _dedupe(spans: List[Tuple[int, int, str, str]]) -> List[Tuple[int, int, str, str]]:
    """Overlapping matches: the earliest, then the longest, wins."""
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    out: List[Tuple[int, int, str, str]] = []
    for span in spans:
        if out and span[0] < out[-1][1]:
            continue
        out.append(span)
    return out


def _line_spans(markdown: str) -> List[Tuple[int, int, str]]:
    out, pos = [], 0
    for line in markdown.split("\n"):
        out.append((pos, pos + len(line), line))
        pos += len(line) + 1
    return out


def excluded_spans(markdown: str) -> List[Tuple[int, int]]:
    """Character ranges of the draft that hold no facts (see the module doc)."""
    from app.langgraph.draft_review import _PART_PATTERNS, heading_of
    from app.processing.advocate_fill import PROFILE_TOKEN_RE
    from app.processing.draft_markdown import (
        BLANK_FORMS,
        PLACEHOLDER_RE,
        TOTAL_MARKER_RE,
        is_placeholder,
    )
    from app.processing.draft_totals import is_total_line
    from app.rag.citations import _sentences

    spans: List[Tuple[int, int]] = []
    for m in PLACEHOLDER_RE.finditer(markdown):
        if is_placeholder(m.group(1)):
            spans.append((m.start(), m.end()))
    for _name, pattern in BLANK_FORMS:
        spans.extend((m.start(), m.end()) for m in pattern.finditer(markdown))
    spans.extend((m.start(), m.end()) for m in TOTAL_MARKER_RE.finditer(markdown))
    spans.extend((m.start(), m.end()) for m in PROFILE_TOKEN_RE.finditer(markdown))

    excluded_parts = (
        _PART_PATTERNS["prayer"], _PART_PATTERNS["verification"],
        _PART_PATTERNS["signature block"],
    )
    section_start: Optional[int] = None
    for start, end, line in _line_spans(markdown):
        heading = heading_of(line)
        if heading is not None:
            if section_start is not None:
                spans.append((section_start, start))
                section_start = None
            if any(p.search(heading) for p in excluded_parts):
                section_start = start
        if is_total_line(line) or _DATE_PLACE_LINE_RE.match(line):
            spans.append((start, end))
    if section_start is not None:
        spans.append((section_start, len(markdown)))

    for start, sentence in _sentences(markdown):
        if _PARTY_SEP_RE.search(sentence) and _REPORTER_RE.search(sentence):
            spans.append((start, start + len(sentence)))
    return spans


def _sentence_index(markdown: str) -> Tuple[List[int], List[str]]:
    from app.rag.citations import _sentences

    starts, texts = [], []
    for start, sentence in _sentences(markdown):
        starts.append(start)
        texts.append(sentence)
    return starts, texts


def extract_facts(
    markdown: str,
    *,
    today: Optional[date] = None,
    exclusions: bool = True,
    max_facts: int = MAX_FACTS,
) -> Extraction:
    """The date and amount occurrences of ``markdown``, in document order.

    ``exclusions=False`` reads every fact (the lawyer's chat answers).
    Pure; never raises on any string input.
    """
    markdown = markdown or ""
    today = today or datetime.now(_IST).date()
    raw = [(s, e, "date", v) for s, e, v in _date_spans(markdown, today)]
    raw += [(s, e, "amount", v) for s, e, v in _amount_spans(markdown)]
    spans = _dedupe(raw)
    if not spans:
        return Extraction([])
    zones = sorted(excluded_spans(markdown)) if exclusions else []
    zone_starts = [z[0] for z in zones]
    sent_starts, sent_texts = _sentence_index(markdown)
    today_iso = today.isoformat()
    facts: List[DraftFact] = []
    excluded = capped = 0
    for start, end, kind, value in spans:
        if exclusions:
            i = bisect.bisect_right(zone_starts, end)
            if any(zs < end and start < ze for zs, ze in zones[:i]):
                excluded += 1
                continue
            if kind == "date" and value == today_iso:
                excluded += 1  # the draft's own date
                continue
        text = markdown[start:end]
        if len(text) > TEXT_MAX:
            excluded += 1
            continue
        if len(facts) >= max_facts:
            capped += 1
            continue
        k = bisect.bisect_right(sent_starts, start) - 1
        sentence = sent_texts[k] if k >= 0 else ""
        facts.append(DraftFact(kind, text, start, end, value, sentence))
    return Extraction(facts, excluded, capped)


def _flatten(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for v in value.values():
            yield from _flatten(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _flatten(v)
    elif value is not None and not isinstance(value, bool):
        yield str(value)


def provided_values(
    gathered_facts: Optional[Dict[str, Any]],
    is_filled: Optional[Callable[[Any], bool]] = None,
    *,
    today: Optional[date] = None,
) -> Set[Tuple[str, str]]:
    """``(kind, value)`` of every date and amount the lawyer gave in chat.

    Parsed by the same extractor with no exclusions; a value that is only a
    figure ("5,00,000") is also an amount, since an answer to "what is the
    cheque amount?" carries no currency marker.
    """
    filled = is_filled or (lambda v: bool(str(v or "").strip()))
    out: Set[Tuple[str, str]] = set()
    for value in (gathered_facts or {}).values():
        try:
            if not filled(value):
                continue
        except Exception:
            continue
        for text in _flatten(value):
            for fact in extract_facts(text, today=today, exclusions=False).facts:
                out.add((fact.kind, fact.value))
            m = _BARE_FIGURE_RE.match(text)
            if m:
                amount = amount_value(m.group(1), m.group(2), None)
                if amount is not None and amount >= MIN_AMOUNT:
                    out.add(("amount", format_amount(amount)))
    return out


# ---------------------------------------------------------------- evidence index

# Every figure of a passage, as ``contains_figure`` reads it: a whole number
# (never inside a longer one or after a decimal point), digit grouping
# ignored, an optional lakh/crore unit.
_EVIDENCE_NUMBER_RE = re.compile(
    r"(?<!\d)(?<!\d\.)(?<!\d,)(\d{1,3}(?:,\d{2,3})+|\d+)(\.\d+)?(?!\d)(?!,\d)(?!\.\d)"
    r"(?:\s*-?\s*(lakhs?|lacs?|crores?|cr\b\.?)(?![a-z]))?",
    re.IGNORECASE,
)
#: Attribute under which an attributor keeps its index (built once per
#: evidence version: the attributor itself is cached per version).
_INDEX_ATTR = "_draft_fact_index"


@dataclass
class _EvidenceIndex:
    """``value -> [(passage number, offset)]`` for dates and amounts."""

    dates: Dict[str, List[Tuple[int, int]]]
    amounts: Dict[str, List[Tuple[int, int]]]


def _index_passage(text: str, today: date) -> Tuple[List[Tuple[str, int]], List[Tuple[str, int]]]:
    """The dates (every form ``page_kinds.date_forms`` writes, plus "12th day
    of March, 2024") and figures of one passage, with their offsets."""
    dates = [(iso, s) for s, _e, iso in _date_spans(text, today)]
    amounts: List[Tuple[str, int]] = []
    for m in _EVIDENCE_NUMBER_RE.finditer(text):
        bare = amount_value(m.group(1), m.group(2), None)
        if bare is None:
            continue
        amounts.append((format_amount(bare), m.start()))
        if m.group(3):
            scaled = amount_value(m.group(1), m.group(2), m.group(3))
            if scaled is not None:
                amounts.append((format_amount(scaled), m.start()))
    return dates, amounts


def evidence_index(attributor: Any, today: date) -> _EvidenceIndex:
    """The attributor's passages read once into an index (cached on it)."""
    cached = getattr(attributor, _INDEX_ATTR, None)
    if isinstance(cached, _EvidenceIndex):
        return cached
    dates: Dict[str, List[Tuple[int, int]]] = {}
    amounts: Dict[str, List[Tuple[int, int]]] = {}
    for n, (item, _norm, _toks) in enumerate(getattr(attributor, "items", []) or []):
        found_dates, found_amounts = _index_passage(item.text, today)
        for iso, offset in found_dates:
            dates.setdefault(iso, []).append((n, offset))
        for value, offset in found_amounts:
            amounts.setdefault(value, []).append((n, offset))
    index = _EvidenceIndex(dates, amounts)
    try:
        setattr(attributor, _INDEX_ATTR, index)
    except Exception:
        pass  # a read-only stand-in: rebuilt next time
    return index


# ---------------------------------------------------------------- matching


def _words(text: str) -> Set[str]:
    from app.rag.sparse import tokens

    return {t for t in tokens(text) if len(t) > 3 and not t.isdigit()}


def _sentence_at(text: str, offset: int) -> str:
    from app.rag.citations import _sentences

    for start, sentence in _sentences(text):
        if start <= offset < start + len(sentence):
            return sentence
    return ""


class _Searcher:
    """Finds one fact's best passage among the attributor's passages."""

    def __init__(self, attributor: Any, today: date):
        self.items = list(getattr(attributor, "items", []) or [])
        self.index_pages_of = getattr(attributor, "index_pages_of", {}) or {}
        self.index = evidence_index(attributor, today)
        self._passage_words: Dict[int, Set[str]] = {}
        self._sentences: Dict[int, List[Tuple[int, str]]] = {}

    def _words_of(self, n: int) -> Set[str]:
        if n not in self._passage_words:
            self._passage_words[n] = _words(self.items[n][0].text)
        return self._passage_words[n]

    def sentence_at(self, n: int, offset: int) -> str:
        from app.rag.citations import _sentences

        if n not in self._sentences:
            self._sentences[n] = list(_sentences(self.items[n][0].text))
        for start, sentence in self._sentences[n]:
            if start <= offset < start + len(sentence):
                return sentence
        return ""

    def best(self, fact: DraftFact) -> Tuple[Optional[Tuple[int, int]], bool]:
        """The chosen ``(passage number, offset)`` and whether it is an
        avoided-page fallback. Highest word overlap with the draft sentence
        (the passage's sentence, then the whole passage) wins; ties go to
        reading order. An index / list of dates / synopsis page only when
        nothing else carries the fact (SIM-192)."""
        table = self.index.dates if fact.kind == "date" else self.index.amounts
        hits = sorted(set(table.get(fact.value, ())))
        if not hits:
            return None, False
        want = _words(fact.sentence)
        best: Optional[Tuple[Tuple[int, int, int, int], Tuple[int, int]]] = None
        fallback: Optional[Tuple[Tuple[int, int, int, int], Tuple[int, int]]] = None
        for n, offset in hits:
            item = self.items[n][0]
            if want:
                key = (-len(want & _words(self.sentence_at(n, offset))),
                       -len(want & self._words_of(n)), n, offset)
            else:
                key = (0, 0, n, offset)
            avoided = item.page_at(offset) in self.index_pages_of.get(item.document_id, ())
            if avoided:
                if fallback is None or key < fallback[0]:
                    fallback = (key, (n, offset))
            elif best is None or key < best[0]:
                best = (key, (n, offset))
        if best is not None:
            return best[1], False
        return (fallback[1], True) if fallback is not None else (None, False)


def _source(item: Any, offset: int, sentence: Optional[str] = None) -> Dict[str, Any]:
    """Citation fields, filled exactly as ``Attributor.locate`` fills them;
    the quote is the passage sentence holding the fact, verbatim."""
    from app.rag.citations import _clip, sheet_location

    if sentence is None:
        sentence = _sentence_at(item.text, offset)
    quote = _clip(sentence) or ""
    cite: Dict[str, Any] = {
        "type": "document",
        "documentId": item.document_id,
        "annexure": item.annexure,
        "fileName": item.file_name,
        "page": item.page_at(offset),
        "timestamp": item.time_at(offset),
        "quote": quote or None,
    }
    if item.sheet:
        cite.update(sheet_location(item, quote, offset))
    return cite


@dataclass
class MatchCounts:
    found: int = 0
    provided: int = 0
    not_found: int = 0
    avoided_fallback: int = 0


def match_facts(
    facts: List[DraftFact],
    attributor: Any,
    *,
    provided: Optional[Set[Tuple[str, str]]] = None,
    counts: Optional[MatchCounts] = None,
    today: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """One entry per fact (without ``id``), in order: ``kind``, ``text``,
    ``start``, ``end``, ``value``, ``status`` and, for ``found``, ``source``.

    A value the lawyer gave (``provided``) wins over the documents. Identical
    ``(kind, value, draft sentence)`` triples are searched once.
    """
    provided = provided or set()
    counts = counts if counts is not None else MatchCounts()
    searcher = _Searcher(attributor, today or datetime.now(_IST).date())
    memo: Dict[Tuple[str, str, str], Tuple[Optional[Tuple[int, int]], bool]] = {}
    out: List[Dict[str, Any]] = []
    for fact in facts:
        entry: Dict[str, Any] = {
            "kind": fact.kind, "text": fact.text, "start": fact.start, "end": fact.end,
            "value": fact.value,
        }
        if (fact.kind, fact.value) in provided:
            entry["status"] = STATUS_PROVIDED
            counts.provided += 1
            out.append(entry)
            continue
        key = (fact.kind, fact.value, fact.sentence)
        if key not in memo:
            memo[key] = searcher.best(fact)
        hit, avoided = memo[key]
        if hit is None:
            entry["status"] = STATUS_NOT_FOUND
            counts.not_found += 1
        else:
            n, offset = hit
            entry["status"] = STATUS_FOUND
            entry["source"] = _source(
                searcher.items[n][0], offset, searcher.sentence_at(n, offset))
            counts.found += 1
            counts.avoided_fallback += int(avoided)
        out.append(entry)
    return out


# ---------------------------------------------------------------- review item


def _plural(n: int, word: str) -> str:
    return "{} {}{}".format(n, word, "" if n == 1 else "s")


def unsourced_finding(entries: Iterable[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The ``unsourced_fact`` free-check item, or None when nothing is
    ``not_found``. Counts only: the values are in ``draftSources``."""
    from app.langgraph.draft_review import _item

    dates = amounts = 0
    for e in entries or ():
        if isinstance(e, dict) and e.get("status") == STATUS_NOT_FOUND:
            if e.get("kind") == "date":
                dates += 1
            else:
                amounts += 1
    if not dates and not amounts:
        return None
    parts = [p for p in (_plural(dates, "date") if dates else "",
                         _plural(amounts, "amount") if amounts else "") if p]
    what = " and ".join(parts)
    return _item(
        UNSOURCED_CATEGORY, "medium",
        "{} not found in the case documents".format(what),
        "The draft states {} that no case document contains. Each may be a typing "
        "error, a value carried over from a template, or one that still needs a "
        "document; the sources list marks each one.".format(what),
        UNSOURCED_APPLY_INSTRUCTION,
    )


# ---------------------------------------------------------------- Word comments


def fact_comment_text(entry: Dict[str, Any]) -> Optional[str]:
    """The Word comment of one entry (SIM-234 file): its source, or the
    not-found flag; None for ``provided``. Never a quote."""
    status = entry.get("status")
    if status == STATUS_NOT_FOUND:
        return NOT_FOUND_COMMENT
    if status != STATUS_FOUND:
        return None
    src = entry.get("source") or {}
    name = " — ".join(p for p in (
        "Annexure {}".format(src["annexure"]) if src.get("annexure") else "",
        str(src.get("fileName") or ""),
    ) if p) or "a case document"
    if src.get("sheet"):
        where = "sheet {}, row {}".format(src["sheet"], src.get("rowStart") or "?")
    elif src.get("timestamp"):
        where = "at {}".format(src["timestamp"])
    elif src.get("page"):
        where = "page {}".format(src["page"])
    else:
        where = ""
    return "Source: {}{}".format(name, ", " + where if where else "")


def fact_comment_items(markdown: str, entries: Iterable[Dict[str, Any]]) -> List[Tuple[str, int, str]]:
    """``(text, occurrence, comment)`` per commented fact: ``not_found`` first,
    then ``found``, each in document order. ``occurrence`` is the index of
    this occurrence among identical strings in the Markdown."""
    markdown = markdown or ""
    flagged: List[Tuple[str, int, str]] = []
    sourced: List[Tuple[str, int, str]] = []
    for e in entries or ():
        if not isinstance(e, dict):
            continue
        comment = fact_comment_text(e)
        text = str(e.get("text") or "")
        start = e.get("start")
        if comment is None or not text or not isinstance(start, int):
            continue
        occurrence, pos = 0, markdown.find(text)
        while 0 <= pos < start:
            occurrence += 1
            pos = markdown.find(text, pos + len(text))
        target = flagged if e.get("status") == STATUS_NOT_FOUND else sourced
        target.append((text, occurrence, comment))
    return flagged + sourced


# ---------------------------------------------------------------- entry point


def log_outcome(
    outcome: str,
    ms: int,
    *,
    facts: int = 0,
    counts: Optional[MatchCounts] = None,
    excluded: int = 0,
    capped: int = 0,
) -> None:
    """The one ``draft_sources`` line: counts and codes only."""
    c = counts or MatchCounts()
    logger.info(
        "draft_sources facts={} found={} provided={} not_found={} excluded={} capped={} "
        "avoided_fallback={} outcome={} ms={}",
        facts, c.found, c.provided, c.not_found, excluded, capped, c.avoided_fallback,
        outcome, ms,
    )


def _run(
    markdown: str,
    attributor: Any,
    gathered_facts: Optional[Dict[str, Any]],
    is_filled: Optional[Callable[[Any], bool]],
    today: date,
) -> Tuple[List[Dict[str, Any]], Extraction, MatchCounts]:
    """Worker-thread body: extraction and matching."""
    extraction = extract_facts(markdown, today=today)
    counts = MatchCounts()
    provided = provided_values(gathered_facts, is_filled, today=today) if extraction.facts else set()
    entries = match_facts(
        extraction.facts, attributor, provided=provided, counts=counts, today=today)
    return entries, extraction, counts


async def draft_sources(
    markdown: str,
    *,
    workspace_id: str,
    version: int,
    gathered_facts: Optional[Dict[str, Any]] = None,
    is_filled: Optional[Callable[[Any], bool]] = None,
    draft_language: Optional[str] = None,
    today: Optional[date] = None,
) -> Optional[Dict[str, Any]]:
    """``{"version", "items", "counts"}`` for a delivered draft, or None.

    None for a non-English draft (``skipped``), a workspace with no stored
    evidence (``no_evidence``) or any failure (``error``). Never raises
    except ``asyncio.CancelledError``. The caller bounds it with
    ``DRAFT_SOURCES_TIMEOUT_SECONDS``.
    """
    from app.langgraph.draft_review import _is_english

    started = time.monotonic()

    def _ms() -> int:
        return int((time.monotonic() - started) * 1000)

    try:
        if not _is_english(draft_language):
            log_outcome(OUTCOME_SKIPPED, _ms())
            return None
        from app.rag.attribution import attributor_for

        attributor = await attributor_for(workspace_id) if workspace_id else None
        if attributor is None:
            log_outcome(OUTCOME_NO_EVIDENCE, _ms())
            return None
        entries, extraction, counts = await asyncio.to_thread(
            _run, markdown or "", attributor, gathered_facts, is_filled,
            today or datetime.now(_IST).date(),
        )
    except asyncio.CancelledError:
        logger.warning("draft_sources cancelled ms={}", _ms())
        raise
    except Exception as exc:
        logger.opt(exception=exc).warning("draft_sources failed outcome=error")
        log_outcome(OUTCOME_ERROR, _ms())
        return None
    items: List[Dict[str, Any]] = []
    for n, entry in enumerate(entries, start=1):
        out = {"id": "f{}-{}".format(int(version), n)}
        out.update(entry)
        if "source" in out:
            out["source"] = dict(out["source"], index=n)
        items.append(out)
    log_outcome(
        OUTCOME_OK, _ms(), facts=len(items), counts=counts,
        excluded=extraction.excluded, capped=extraction.capped,
    )
    return {
        "version": int(version),
        "items": items,
        "counts": {
            "facts": len(items), "found": counts.found, "provided": counts.provided,
            "notFound": counts.not_found, "excluded": extraction.excluded,
            "capped": extraction.capped,
        },
    }


__all__ = [
    "DraftFact",
    "Extraction",
    "MAX_FACTS",
    "MIN_AMOUNT",
    "TEXT_MAX",
    "draft_sources",
    "extract_facts",
    "fact_comment_items",
    "match_facts",
    "provided_values",
    "unsourced_finding",
]
