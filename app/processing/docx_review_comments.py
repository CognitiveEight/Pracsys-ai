"""The draft review as Word comments in the delivered .docx, and their removal (SIM-234).

``add_review_comments`` writes the SIM-230 review into the draft's Word file:
one comment per suggestion and one per unfilled placeholder occurrence, every
one by :data:`AI_AUTHOR` (the name SIM-220 tracked changes already use).
ONLYOFFICE highlights the commented text and lists the suggestions in its
comments panel.

``strip_ai_review_comments`` removes those comments again. It is the reference
algorithm for two callers: the AI's own revision base (before SIM-220 writes
tracked changes into the lawyer's file) and the backend's clean download. It
removes only comments whose author is exactly :data:`AI_AUTHOR`; a lawyer's
reply in an AI thread is kept (unlinked from its removed parent and still
anchored), lawyer comments are kept, and tracked changes of any author are
never touched.

Works at the zip/lxml level: the pinned python-docx has no comments API. Pure:
bytes in, bytes and counts out. Never raises. Logs counts only, never comment
text, anchors, labels, draft text or the author.
"""

from __future__ import annotations

import copy
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from loguru import logger
from lxml import etree

from app.processing.docx_review_state import (
    AI_AUTHOR,
    AI_INITIALS,
    COMMENTS_PART,
    DOCUMENT_PART,
    is_ai_comment,
    scan_review_state,
)
from app.processing.docx_track_changes import _child_text, _max_id, _owned_runs
from app.processing.draft_markdown import (
    BLANK_FORMS,
    PLACEHOLDER_RE,
    TOTAL_MARKER_RE,
    is_placeholder,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W14_NS = "http://schemas.microsoft.com/office/word/2010/wordml"
W15_NS = "http://schemas.microsoft.com/office/word/2012/wordml"
W16CID_NS = "http://schemas.microsoft.com/office/word/2016/wordml/cid"
W16CEX_NS = "http://schemas.microsoft.com/office/word/2018/wordml/cex"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
COMMENTS_REL_TYPE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments"
)
COMMENTS_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"
)
RELS_PART = "word/_rels/document.xml.rels"
CONTENT_TYPES_PART = "[Content_Types].xml"
COMMENTS_EXTENDED_PART = "word/commentsExtended.xml"
COMMENTS_IDS_PART = "word/commentsIds.xml"
COMMENTS_EXTENSIBLE_PART = "word/commentsExtensible.xml"

# A safety limit against a broken template, not a product cap (Decision 2).
MAX_COMMENTS_PER_FILE = 500
# An anchor shorter than this (normalised) matches too much: fallback instead.
MIN_ANCHOR_CHARS = 4
# A ``location`` heading matched by prefix only in a paragraph this short.
_LOCATION_PREFIX_MAX = 120

PLACEHOLDER_COMMENT_TITLE = "Unfilled placeholder"
PLACEHOLDER_COMMENT_DETAIL = "Fill in this value before the draft is filed or sent."

ANCHOR_QUOTE = "quote"
ANCHOR_LOCATION = "location"
ANCHOR_MARKER = "marker"
ANCHOR_NONE = "none"

REASON_OK = "ok"
REASON_NOTHING = "nothing_to_place"
REASON_VERIFY = "verify_failed"
REASON_ERROR = "error"

STRIP_OK = "ok"
STRIP_NONE = "none"
STRIP_FAILED = "failed"


def W(tag: str) -> str:
    return f"{{{W_NS}}}{tag}"


_P = W("p")
_R = W("r")
_T = W("t")
_ID = W("id")
_TXBX = W("txbxContent")
_MC_FALLBACK = f"{{{MC_NS}}}Fallback"
_W14_PARA_ID = f"{{{W14_NS}}}paraId"
_W15_COMMENT_EX = f"{{{W15_NS}}}commentEx"
_W15_PARA_ID = f"{{{W15_NS}}}paraId"
_W15_PARENT = f"{{{W15_NS}}}paraIdParent"
_CID_COMMENT_ID = f"{{{W16CID_NS}}}commentId"
_CID_PARA_ID = f"{{{W16CID_NS}}}paraId"
_CID_DURABLE = f"{{{W16CID_NS}}}durableId"
_CEX_ENTRY = f"{{{W16CEX_NS}}}commentExtensible"
_CEX_DURABLE = f"{{{W16CEX_NS}}}durableId"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

_MARKER_TAGS = (W("commentRangeStart"), W("commentRangeEnd"))
_REFERENCE = W("commentReference")
_STORY_PART_RE = re.compile(
    r"^word/(?:document|footnotes|endnotes|header[^/]*|footer[^/]*)\.xml$"
)

# Characters XML 1.0 forbids (lxml refuses them).
_ILLEGAL_XML_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_LEAD_MARKER_RE = re.compile(r"^[ \t]*(?:#{1,6}[ \t]+|(?:[-+•]|\d{1,3}[.)])[ \t]+)", re.MULTILINE)
_DROP_CHARS = frozenset("*_`")
_QUOTES = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
    "–": "-", "—": "-", "‒": "-", "―": "-", "−": "-",
}


# ---------------------------------------------------------------- normalising


def normalise_with_map(text: str) -> Tuple[str, List[int]]:
    """The normalised form of ``text`` and, per output char, its raw index.

    Case folded; Markdown emphasis/code markers (``*``, ``_``, backtick),
    leading ``#`` and list markers removed; curly quotes made straight and
    en/em dashes made ``-``; whitespace collapsed to one space and trimmed.
    """
    text = text or ""
    dropped = set()
    for m in _LEAD_MARKER_RE.finditer(text):
        dropped.update(range(m.start(), m.end()))
    out: List[str] = []
    idx: List[int] = []
    for i, ch in enumerate(text):
        if i in dropped or ch in _DROP_CHARS:
            continue
        ch = _QUOTES.get(ch, ch)
        if ch.isspace():
            if out and out[-1] != " ":
                out.append(" ")
                idx.append(i)
            continue
        for c in ch.casefold():
            out.append(c)
            idx.append(i)
    if out and out[-1] == " ":
        out.pop()
        idx.pop()
    return "".join(out), idx


def normalise_anchor(text: str) -> str:
    """The normalised form used to compare an anchor with draft text."""
    return normalise_with_map(text)[0]


def clean_xml_text(text: Any) -> str:
    """``text`` without the characters XML 1.0 forbids."""
    return _ILLEGAL_XML_RE.sub("", str(text or ""))


# ---------------------------------------------------------------- comment list


@dataclass(frozen=True)
class CommentItem:
    """One comment to place. ``anchor`` is internal and never emitted."""

    severity: str
    title: str
    detail: str
    anchor: str = ""
    anchor_kind: str = ANCHOR_NONE  # quote | location | marker | none


@dataclass(frozen=True)
class FactCommentItem:
    """SIM-239: a comment on one fact occurrence of the draft. ``occurrence``
    is the index of this occurrence among identical strings of ``text``;
    ``comment`` is the whole comment text (no severity prefix is added)."""

    text: str
    occurrence: int
    comment: str


@dataclass(frozen=True)
class CommentPlan:
    """What to write: the suggestion comments, and the ``placeholder``
    suggestion's summary comment (placed only when no occurrence comment
    was, or when the safety limit is hit).

    ``facts`` (SIM-239) come last, after the placeholder occurrences, within
    the same safety limit."""

    items: Tuple[CommentItem, ...] = ()
    placeholder_summary: Optional[CommentItem] = None
    facts: Tuple[FactCommentItem, ...] = ()


def review_comment_items(
    review: Optional[Dict[str, Any]],
    anchors: Optional[Dict[str, str]] = None,
    fact_items: Optional[Sequence[Tuple[str, int, str]]] = None,
) -> CommentPlan:
    """The comment plan for a review. ``anchors`` maps a suggestion id to its
    internal anchor text (:func:`app.langgraph.draft_review.pop_comment_anchors`).
    ``fact_items`` (SIM-239) are ``(text, occurrence, comment)`` triples, in
    the order they are to be placed.

    AI items anchor on their quote, then their ``location`` heading; check
    items on their deterministic marker (totals marker, flagged citation,
    first matching placeholder, or for a SIM-238 citation check item the
    citation's own text). Anything else falls back to the first body
    paragraph. ``applyInstruction`` is never written.
    """
    anchors = anchors or {}
    items: List[CommentItem] = []
    summary: Optional[CommentItem] = None
    for s in (review or {}).get("suggestions") or []:
        if not isinstance(s, dict):
            continue
        severity = str(s.get("severity") or "").upper()
        title = str(s.get("title") or "")
        detail = str(s.get("detail") or "")
        anchor = str(anchors.get(str(s.get("id") or "")) or "")
        if s.get("category") == "placeholder":
            summary = CommentItem(severity, title, detail)
            continue
        if anchor:
            kind = ANCHOR_QUOTE if s.get("source") == "ai" else ANCHOR_MARKER
        elif s.get("source") == "ai" and s.get("location"):
            anchor, kind = str(s.get("location")), ANCHOR_LOCATION
        else:
            kind = ANCHOR_NONE
        items.append(CommentItem(severity, title, detail, anchor, kind))
    facts = tuple(
        FactCommentItem(str(text), int(occurrence), str(comment))
        for text, occurrence, comment in (fact_items or ())
        if text and comment and isinstance(occurrence, int) and occurrence >= 0
    )
    return CommentPlan(tuple(items), summary, facts)


# ---------------------------------------------------------------- Word side


@dataclass
class _Para:
    p: Any
    text: str
    # (start, end, run) per text-bearing child, in order.
    spans: List[Tuple[int, int, Any]] = field(default_factory=list)


def _in_skipped(p) -> bool:
    anc = p.getparent()
    while anc is not None:
        if anc.tag in (_MC_FALLBACK, _TXBX):
            return True
        anc = anc.getparent()
    return False


def _paragraphs(root) -> List[_Para]:
    body = root.find(W("body"))
    if body is None:
        return []
    out: List[_Para] = []
    for p in body.iter(_P):
        if _in_skipped(p):
            continue
        text, spans = _para_spans(p)
        out.append(_Para(p, text, spans))
    return out


def _para_spans(p) -> Tuple[str, List[Tuple[int, int, Any]]]:
    """A paragraph's text and ``(start, end, run)`` per text-bearing child."""
    parts: List[str] = []
    spans: List[Tuple[int, int, Any]] = []
    pos = 0
    for r in _owned_runs(p):
        for c in r:
            t = _child_text(c)
            if t:
                parts.append(t)
                spans.append((pos, pos + len(t), r))
                pos += len(t)
    return "".join(parts), spans


def _split_run_at(para: _Para, pos: int) -> None:
    """SIM-239: split the run holding character ``pos`` of ``para`` in two, so
    a comment range can start or end exactly there. Only a plain ``w:t`` is
    split; anything else leaves the run whole (the range widens to it)."""
    for s, e, r in para.spans:
        if not s < pos < e:
            continue
        run_start = min(ss for ss, _ee, rr in para.spans if rr is r)
        at = run_start
        for child in list(r):
            t = _child_text(child)
            if not t:
                continue
            if at < pos < at + len(t):
                if child.tag != _T:
                    return
                cut = pos - at
                twin = etree.Element(_R)
                for key, value in r.attrib.items():
                    twin.set(key, value)
                rpr = r.find(W("rPr"))
                if rpr is not None:
                    twin.append(copy.deepcopy(rpr))
                tail = etree.SubElement(twin, _T)
                tail.set(_XML_SPACE, "preserve")
                tail.text = child.text[cut:]
                child.text = child.text[:cut]
                child.set(_XML_SPACE, "preserve")
                children = list(r)
                for later in children[children.index(child) + 1:]:
                    twin.append(later)
                r.addnext(twin)
                para.text, para.spans = _para_spans(para.p)
                return
            at += len(t)
        return


def _find(paras: List[_Para], anchor: str) -> Optional[Tuple[_Para, int, int]]:
    """First occurrence of ``anchor``: exact, then normalised. Never crosses
    a paragraph. ``None`` for an anchor under :data:`MIN_ANCHOR_CHARS`."""
    want = normalise_anchor(anchor)
    if len(want) < MIN_ANCHOR_CHARS:
        return None
    raw = (anchor or "").strip()
    if raw:
        for para in paras:
            i = para.text.find(raw)
            if i >= 0:
                return para, i, i + len(raw)
    for para in paras:
        norm, idx = normalise_with_map(para.text)
        i = norm.find(want)
        if i >= 0:
            return para, idx[i], idx[i + len(want) - 1] + 1
    return None


def _find_nth(paras: List[_Para], text: str, occurrence: int) -> Optional[Tuple[_Para, int, int]]:
    """The ``occurrence``-th (0-based) occurrence of ``text`` in the body
    paragraphs (SIM-239), counted left to right without overlap: exact, then
    normalised. Never crosses a paragraph; ``None`` when there are fewer."""
    raw = text or ""
    if not raw.strip() or occurrence < 0:
        return None
    seen = 0
    for para in paras:
        i = para.text.find(raw)
        while i >= 0:
            if seen == occurrence:
                return para, i, i + len(raw)
            seen += 1
            i = para.text.find(raw, i + len(raw))
    want = normalise_anchor(raw)
    if not want:
        return None
    seen = 0
    for para in paras:
        norm, idx = normalise_with_map(para.text)
        i = norm.find(want)
        while i >= 0:
            if seen == occurrence:
                return para, idx[i], idx[i + len(want) - 1] + 1
            seen += 1
            i = norm.find(want, i + len(want))
    return None


def _find_location(paras: List[_Para], heading: str) -> Optional[_Para]:
    want = normalise_anchor(heading)
    if len(want) < MIN_ANCHOR_CHARS:
        return None
    for para in paras:
        if normalise_anchor(para.text) == want:
            return para
    for para in paras:
        norm = normalise_anchor(para.text)
        if len(para.text) <= _LOCATION_PREFIX_MAX and norm.startswith(want):
            return para
    return None


def _top_child(p, el):
    while el is not None and el.getparent() is not p:
        el = el.getparent()
    return el


def _whole(para: _Para) -> Tuple[_Para, int, int]:
    return para, 0, len(para.text)


def _first_text_paragraph(paras: List[_Para]) -> Optional[_Para]:
    for para in paras:
        if para.text.strip():
            return para
    return None


def _placeholder_spans(text: str) -> List[Tuple[int, int]]:
    """Unfilled placeholder occurrences in one paragraph, in order: ``<Label>``
    fill-ins (not ``<check total…>`` markers) and the blank forms."""
    found: List[Tuple[int, int]] = []
    for m in PLACEHOLDER_RE.finditer(text):
        label = m.group(1).strip()
        if is_placeholder(label) and not label.lower().startswith("check total"):
            found.append((m.start(), m.end()))
    for _name, pattern in BLANK_FORMS:
        for m in pattern.finditer(text):
            if not any(m.start() < e and s < m.end() for s, e in found):
                found.append((m.start(), m.end()))
    for m in TOTAL_MARKER_RE.finditer(text):
        found = [(s, e) for s, e in found if not (s < m.end() and m.start() < e)]
    return sorted(found)


class _Placer:
    def __init__(self, next_id: int, when: str) -> None:
        self.next_id = next_id
        self.when = when
        self.comments: List[Any] = []

    def _comment(self, item_title: str, item_detail: str) -> Any:
        cid = self.next_id
        self.next_id += 1
        c = etree.Element(W("comment"), nsmap={"w": W_NS})
        c.set(_ID, str(cid))
        c.set(W("author"), AI_AUTHOR)
        c.set(W("date"), self.when)
        c.set(W("initials"), AI_INITIALS)
        for n, text in enumerate((item_title, item_detail)):
            text = clean_xml_text(text)
            if n and not text:
                continue
            p = etree.SubElement(c, _P)
            if n == 0:
                ref = etree.SubElement(p, _R)
                etree.SubElement(ref, W("annotationRef"))
            r = etree.SubElement(p, _R)
            t = etree.SubElement(r, _T)
            t.set(_XML_SPACE, "preserve")
            t.text = text
        self.comments.append(c)
        return cid

    def place(
        self, target: Tuple[_Para, int, int], title: str, detail: str, *, exact: bool = False
    ) -> None:
        para, start, end = target
        if exact and end > start:
            # SIM-239: a fact comment covers the fact, not its whole run.
            _split_run_at(para, start)
            _split_run_at(para, end)
        insert_comment_markers((para, start, end), self._comment(title, detail))


def insert_comment_markers(target: Tuple[_Para, int, int], cid: Any) -> None:
    """Range start/end markers and a reference run for comment ``cid`` around
    ``target`` (whole runs; markers are direct children of the paragraph).
    Also used by SIM-245 to re-anchor a lawyer's comment."""
    para, start, end = target
    rs = etree.Element(W("commentRangeStart"))
    rs.set(_ID, str(cid))
    re_ = etree.Element(W("commentRangeEnd"))
    re_.set(_ID, str(cid))
    ref_run = etree.Element(_R)
    ref = etree.SubElement(ref_run, _REFERENCE)
    ref.set(_ID, str(cid))
    hit = [r for s, e, r in para.spans if s < end and e > start] if end > start else []
    if not hit:
        # Zero-width range at the end of the paragraph.
        para.p.append(rs)
        para.p.append(re_)
        para.p.append(ref_run)
        return
    first = _top_child(para.p, hit[0])
    last = _top_child(para.p, hit[-1])
    first.addprevious(rs)
    last.addnext(re_)
    re_.addnext(ref_run)


@dataclass(frozen=True)
class CommentResult:
    """``docx`` is the file to ship: the commented one when ``applied``,
    otherwise the original bytes unchanged."""

    docx: bytes
    applied: bool
    reason: str
    placed: int = 0
    suggestions: int = 0
    placeholders: int = 0
    anchor_quote: int = 0
    anchor_location: int = 0
    anchor_marker: int = 0
    fallback: int = 0
    limit_hit: bool = False
    skipped: int = 0
    # SIM-239: fact comments placed, and those whose occurrence was not found.
    facts: int = 0
    facts_unplaced: int = 0


def _parser() -> etree.XMLParser:
    return etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
    )


def _tostring(root) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _rezip(zf: zipfile.ZipFile, changed: Dict[str, bytes], removed: Sequence[str] = ()) -> bytes:
    out = io.BytesIO()
    done = set()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zf.infolist():
            if info.filename in removed:
                continue
            data = changed.get(info.filename)
            if data is None:
                data = zf.read(info.filename)
            zout.writestr(info, data)
            done.add(info.filename)
        for name, data in changed.items():
            if name not in done:
                zout.writestr(name, data)
    return out.getvalue()


def _ensure_package(zf: zipfile.ZipFile, changed: Dict[str, bytes]) -> None:
    """Content-type override and document relationship for comments.xml."""
    ct = etree.fromstring(zf.read(CONTENT_TYPES_PART), _parser())
    part_name = "/" + COMMENTS_PART
    if not any(o.get("PartName") == part_name for o in ct.iter(f"{{{CT_NS}}}Override")):
        o = etree.SubElement(ct, f"{{{CT_NS}}}Override")
        o.set("PartName", part_name)
        o.set("ContentType", COMMENTS_CONTENT_TYPE)
        changed[CONTENT_TYPES_PART] = _tostring(ct)
    rels = etree.fromstring(zf.read(RELS_PART), _parser())
    rel_tag = f"{{{REL_NS}}}Relationship"
    if not any(r.get("Type") == COMMENTS_REL_TYPE for r in rels.iter(rel_tag)):
        used = {r.get("Id") for r in rels.iter(rel_tag)}
        n = len(used) + 1
        while f"rId{n}" in used:
            n += 1
        r = etree.SubElement(rels, rel_tag)
        r.set("Id", f"rId{n}")
        r.set("Type", COMMENTS_REL_TYPE)
        r.set("Target", "comments.xml")
        changed[RELS_PART] = _tostring(rels)


def add_review_comments(
    docx_bytes: bytes,
    plan: CommentPlan,
    *,
    mark_placeholders: bool = True,
    max_comments: int = MAX_COMMENTS_PER_FILE,
    date: Optional[datetime] = None,
) -> CommentResult:
    """``docx_bytes`` with the plan's comments, or the original bytes and a
    reason. Never raises."""
    try:
        return _add(docx_bytes, plan, mark_placeholders, max_comments, date)
    except Exception:
        return CommentResult(docx_bytes, False, REASON_ERROR)


def _add(
    docx_bytes: bytes,
    plan: CommentPlan,
    mark_placeholders: bool,
    max_comments: int,
    date: Optional[datetime],
) -> CommentResult:
    before = scan_review_state(docx_bytes)
    if not before.readable:
        return CommentResult(docx_bytes, False, REASON_ERROR)
    zf = zipfile.ZipFile(io.BytesIO(docx_bytes))
    with zf:
        names = set(zf.namelist())
        word_parts = {
            n: zf.read(n) for n in names if n.startswith("word/") and n.endswith(".xml")
        }
        root = etree.fromstring(word_parts[DOCUMENT_PART], _parser())
        paras = _paragraphs(root)
        when = (date or datetime.now(timezone.utc)).astimezone(timezone.utc)
        placer = _Placer(_max_id(word_parts) + 1, when.strftime("%Y-%m-%dT%H:%M:%SZ"))
        fallback_para = _first_text_paragraph(paras) or (paras[0] if paras else None)
        if fallback_para is None:
            return CommentResult(docx_bytes, False, REASON_NOTHING)

        counts = dict(anchor_quote=0, anchor_location=0, anchor_marker=0, fallback=0)
        room = max(0, max_comments - before.comments - before.ai_comments)
        suggestions = 0
        for item in plan.items:
            if room <= 0:
                break
            target = None
            if item.anchor_kind == ANCHOR_LOCATION:
                para = _find_location(paras, item.anchor)
                target = _whole(para) if para is not None else None
            elif item.anchor_kind in (ANCHOR_QUOTE, ANCHOR_MARKER):
                target = _find(paras, item.anchor)
            if target is None:
                counts["fallback"] += 1
                target = _whole(fallback_para)
            else:
                counts["anchor_" + item.anchor_kind] += 1
            placer.place(target, f"{item.severity}: {item.title}", item.detail)
            suggestions += 1
            room -= 1

        occurrences: List[Tuple[_Para, int, int]] = []
        if mark_placeholders:
            for para in paras:
                for s, e in _placeholder_spans(para.text):
                    occurrences.append((para, s, e))
        limit_hit = False
        summary = plan.placeholder_summary
        if len(occurrences) > room:
            limit_hit = True
            if summary is not None and room > 0:
                placer.place(_whole(fallback_para), f"{summary.severity}: {summary.title}",
                             summary.detail)
                counts["fallback"] += 1
                suggestions += 1
                room -= 1
            skipped = len(occurrences) - room
            occurrences = occurrences[:room]
        else:
            skipped = 0
        for occ in occurrences:
            placer.place(occ, f"HIGH: {PLACEHOLDER_COMMENT_TITLE}", PLACEHOLDER_COMMENT_DETAIL)
        if summary is not None and not occurrences and not limit_hit and room > 0:
            placer.place(_whole(fallback_para), f"{summary.severity}: {summary.title}",
                         summary.detail)
            counts["fallback"] += 1
            suggestions += 1
        # SIM-239: fact comments, after everything above, in the room left.
        facts_placed = facts_unplaced = 0
        if plan.facts:
            remaining = max(
                0, max_comments - before.comments - before.ai_comments - len(placer.comments)
            )
            fact_skipped = 0
            for fact in plan.facts:
                if remaining <= 0:
                    fact_skipped += 1
                    continue
                target = _find_nth(paras, fact.text, fact.occurrence)
                if target is None:
                    facts_unplaced += 1
                    continue
                placer.place(target, fact.comment, "", exact=True)
                facts_placed += 1
                remaining -= 1
            if fact_skipped:
                limit_hit = True
                skipped += fact_skipped
        placed = len(placer.comments)
        if limit_hit:
            logger.warning(
                "draft_review_comments limit_hit placed={} skipped={}", placed, skipped
            )
        if not placed:
            return CommentResult(docx_bytes, False, REASON_NOTHING)

        changed: Dict[str, bytes] = {DOCUMENT_PART: _tostring(root)}
        if COMMENTS_PART in names:
            croot = etree.fromstring(word_parts[COMMENTS_PART], _parser())
        else:
            croot = etree.Element(W("comments"), nsmap={"w": W_NS})
        for c in placer.comments:
            croot.append(c)
        changed[COMMENTS_PART] = _tostring(croot)
        _ensure_package(zf, changed)
        out = _rezip(zf, changed)

    after = scan_review_state(out)
    if not (
        after.readable
        and after.ai_comments == before.ai_comments + placed
        and after.comments == before.comments
        and after.tracked_changes == before.tracked_changes
    ):
        return CommentResult(docx_bytes, False, REASON_VERIFY)
    return CommentResult(
        out, True, REASON_OK, placed=placed, suggestions=suggestions,
        placeholders=len(occurrences), limit_hit=limit_hit, skipped=skipped,
        facts=facts_placed, facts_unplaced=facts_unplaced, **counts,
    )


# ---------------------------------------------------------------- removal


@dataclass(frozen=True)
class StripResult:
    """``docx`` is None only when ``outcome`` is ``failed``; then the caller
    must not serve the file as stripped."""

    docx: Optional[bytes]
    outcome: str
    removed: int = 0
    kept_replies: int = 0


def strip_ai_review_comments(docx_bytes: bytes) -> StripResult:
    """Remove every comment by :data:`AI_AUTHOR` and its markers (see the
    contract doc, "Removing AI review comments"). Never raises."""
    try:
        return _strip(docx_bytes)
    except Exception:
        return StripResult(None, STRIP_FAILED)


def _last_para_id(comment) -> Optional[str]:
    paras = comment.findall(_P)
    return paras[-1].get(_W14_PARA_ID) if paras else None


def _strip(docx_bytes: bytes) -> StripResult:
    before = scan_review_state(docx_bytes)
    if not before.readable:
        return StripResult(None, STRIP_FAILED)
    if before.ai_comments == 0:
        return StripResult(docx_bytes, STRIP_NONE)
    zf = zipfile.ZipFile(io.BytesIO(docx_bytes))
    with zf:
        names = set(zf.namelist())
        croot = etree.fromstring(zf.read(COMMENTS_PART), _parser())
        comments = list(croot.iter(W("comment")))
        ai = [c for c in comments if is_ai_comment(c)]
        ai_ids = {c.get(_ID) for c in ai}
        para_to_id = {_last_para_id(c): c.get(_ID) for c in comments if _last_para_id(c)}
        id_to_para = {v: k for k, v in para_to_id.items()}

        ext = (
            etree.fromstring(zf.read(COMMENTS_EXTENDED_PART), _parser())
            if COMMENTS_EXTENDED_PART in names else None
        )
        ext_by_para = {e.get(_W15_PARA_ID): e for e in ext.iter(_W15_COMMENT_EX)} if ext is not None else {}

        story = {
            n: etree.fromstring(zf.read(n), _parser())
            for n in sorted(names) if _STORY_PART_RE.match(n)
        }
        own_markers = set()
        for sroot in story.values():
            for el in sroot.iter(W("commentRangeStart")):
                own_markers.add(el.get(_ID))

        # Lawyer replies to a removed AI comment: the first takes over the
        # thread (parent link removed, the AI markers re-pointed to it when it
        # has none of its own); later replies are re-parented to it.
        repoint: Dict[str, str] = {}
        kept_replies = 0
        for parent in ai:
            ppara = id_to_para.get(parent.get(_ID))
            if not ppara or ext is None:
                continue
            replies = []
            for c in comments:
                if c.get(_ID) in ai_ids:
                    continue
                e = ext_by_para.get(_last_para_id(c))
                if e is not None and e.get(_W15_PARENT) == ppara:
                    replies.append((c, e))
            if not replies:
                continue
            root_c, root_e = replies[0]
            del root_e.attrib[_W15_PARENT]
            for _c, e in replies[1:]:
                e.set(_W15_PARENT, _last_para_id(root_c))
            kept_replies += len(replies)
            if root_c.get(_ID) not in own_markers:
                repoint[parent.get(_ID)] = root_c.get(_ID)

        changed: Dict[str, bytes] = {}
        for name, sroot in story.items():
            touched = False
            for el in list(sroot.iter(*_MARKER_TAGS, _REFERENCE)):
                cid = el.get(_ID)
                if cid not in ai_ids:
                    continue
                touched = True
                if cid in repoint:
                    el.set(_ID, repoint[cid])
                    continue
                if el.tag == _REFERENCE:
                    run = el.getparent()
                    if run is not None and run.tag == _R and all(
                        ch is el or ch.tag == W("rPr") for ch in run
                    ):
                        run.getparent().remove(run)
                        continue
                el.getparent().remove(el)
            if touched:
                changed[name] = _tostring(sroot)

        removed_paras = {_last_para_id(c) for c in ai} - {None}
        for c in ai:
            croot.remove(c)
        changed[COMMENTS_PART] = _tostring(croot)

        if ext is not None:
            for e in list(ext.iter(_W15_COMMENT_EX)):
                if e.get(_W15_PARA_ID) in removed_paras:
                    e.getparent().remove(e)
            changed[COMMENTS_EXTENDED_PART] = _tostring(ext)
        durable: set = set()
        if COMMENTS_IDS_PART in names:
            ids_root = etree.fromstring(zf.read(COMMENTS_IDS_PART), _parser())
            for e in list(ids_root.iter(_CID_COMMENT_ID)):
                if e.get(_CID_PARA_ID) in removed_paras:
                    durable.add(e.get(_CID_DURABLE))
                    e.getparent().remove(e)
            changed[COMMENTS_IDS_PART] = _tostring(ids_root)
        if COMMENTS_EXTENSIBLE_PART in names and durable:
            cex = etree.fromstring(zf.read(COMMENTS_EXTENSIBLE_PART), _parser())
            for e in list(cex.iter(_CEX_ENTRY)):
                if e.get(_CEX_DURABLE) in durable:
                    e.getparent().remove(e)
            changed[COMMENTS_EXTENSIBLE_PART] = _tostring(cex)
        out = _rezip(zf, changed)

    after = scan_review_state(out)
    if not (
        after.readable
        and after.ai_comments == 0
        and after.comments == before.comments
        and after.tracked_changes == before.tracked_changes
    ):
        return StripResult(None, STRIP_FAILED)
    return StripResult(out, STRIP_OK, removed=len(ai), kept_replies=kept_replies)


__all__: List[str] = [
    "AI_AUTHOR",
    "CommentItem",
    "CommentPlan",
    "CommentResult",
    "FactCommentItem",
    "MAX_COMMENTS_PER_FILE",
    "MIN_ANCHOR_CHARS",
    "StripResult",
    "add_review_comments",
    "normalise_anchor",
    "review_comment_items",
    "strip_ai_review_comments",
]
