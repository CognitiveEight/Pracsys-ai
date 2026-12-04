"""Accept every pending tracked change in a .docx (SIM-245).

Before SIM-245 a revision of a file with pending tracked changes was refused
(SIM-219). Now they are accepted first, so the AI works from the text the
lawyer sees and writes its own revision as new tracked changes (SIM-220):

- ``w:ins`` and ``w:moveTo`` content is kept (the wrapper is removed);
- ``w:del`` and ``w:moveFrom`` content is removed;
- a deleted paragraph mark merges the paragraph into the next one;
- a deleted table row or cell is removed;
- every property-change record (``w:rPrChange``, ``w:pPrChange`` and the
  rest of ``TRACKED_CHANGE_ELEMENTS``) is dropped, so the current formatting
  stays; the move-range markers are dropped too.

The parts are exactly those the open-changes check reads (main document,
headers, footers, footnotes, endnotes); every other part is copied byte for
byte. Comment markers inside removed content are moved out first, so a
lawyer's comment never loses its anchor here. Comments themselves are never
touched.

Pure: bytes in, bytes and a count out. Never raises. Logs nothing; the
caller logs counts.
"""

from __future__ import annotations

import copy
import io
import zipfile
from dataclasses import dataclass
from typing import Dict, List, Optional

from lxml import etree

from app.processing.docx_review_state import (
    DOCUMENT_PART,
    TRACKED_CHANGE_ELEMENTS,
    scan_review_state,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

ACCEPT_OK = "ok"
ACCEPT_NONE = "none"
ACCEPT_FAILED = "failed"


def W(tag: str) -> str:
    return f"{{{W_NS}}}{tag}"


_P, _R, _PPR, _RPR = W("p"), W("r"), W("pPr"), W("rPr")
_TR, _TC, _TRPR, _TCPR = W("tr"), W("tc"), W("trPr"), W("tcPr")
_INS, _DEL, _MOVE_FROM, _MOVE_TO = W("ins"), W("del"), W("moveFrom"), W("moveTo")
_CELL_DEL = W("cellDel")
_SECT_PR = W("sectPr")
_PROPERTY_PARENTS = frozenset({_RPR, _TRPR, _TCPR, _PPR})
_MOVE_RANGES = frozenset(
    W(x) for x in ("moveFromRangeStart", "moveFromRangeEnd", "moveToRangeStart", "moveToRangeEnd")
)
_MARKERS = frozenset({W("commentRangeStart"), W("commentRangeEnd")})
_REFERENCE = W("commentReference")

_STORY_FIXED = (DOCUMENT_PART, "word/footnotes.xml", "word/endnotes.xml")


def _is_story_part(name: str) -> bool:
    if name in _STORY_FIXED:
        return True
    if not name.startswith("word/") or not name.endswith(".xml") or name.count("/") != 1:
        return False
    base = name[len("word/"):]
    return base.startswith("header") or base.startswith("footer")


@dataclass(frozen=True)
class AcceptResult:
    """``docx`` is the accepted file (the input unchanged for ``none``);
    None only when ``outcome`` is ``failed``. ``accepted`` is the input's
    tracked-change element count (``ReviewState.tracked_changes``)."""

    docx: Optional[bytes]
    outcome: str
    accepted: int = 0


def _parser() -> etree.XMLParser:
    return etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
    )


def _tostring(root) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _in_properties(el) -> bool:
    parent = el.getparent()
    return parent is not None and parent.tag in _PROPERTY_PARENTS


def _rescue_comment_markers(el) -> None:
    """Move comment range markers and reference runs out of ``el`` (about to
    be removed), placing them just before it, in order."""
    found = [x for x in el.iter() if x.tag in _MARKERS or x.tag == _REFERENCE]
    for x in found:
        if x.tag == _REFERENCE:
            run = x.getparent()
            moved = etree.Element(_R)
            if run is not None and run.tag == _R:
                rpr = run.find(_RPR)
                if rpr is not None:
                    moved.append(copy.deepcopy(rpr))
            x.getparent().remove(x)
            moved.append(x)
            el.addprevious(moved)
        else:
            x.getparent().remove(x)
            el.addprevious(x)


def _remove(el) -> None:
    parent = el.getparent()
    if parent is not None:
        parent.remove(el)


def _unwrap(el) -> None:
    parent = el.getparent()
    if parent is None:
        return
    idx = parent.index(el)
    for child in list(el):
        parent.insert(idx, child)
        idx += 1
    parent.remove(el)


def _mark_deleted(p) -> bool:
    ppr = p.find(_PPR)
    if ppr is None:
        return False
    rpr = ppr.find(_RPR)
    if rpr is None:
        return False
    return any(c.tag in (_DEL, _MOVE_FROM) for c in rpr)


def _merge_into_next(p) -> None:
    """Accept a deleted paragraph mark: this paragraph's content goes to the
    start of the next paragraph (whose properties win, as in Word)."""
    nxt = p.getnext()
    ppr = p.find(_PPR)
    if nxt is None or nxt.tag != _P or (ppr is not None and ppr.find(_SECT_PR) is not None):
        return
    content = [c for c in p if c.tag != _PPR]
    nppr = nxt.find(_PPR)
    at = nxt.index(nppr) + 1 if nppr is not None else 0
    for c in content:
        nxt.insert(at, c)
        at += 1
    _remove(p)


def _accept_part(root) -> None:
    # 1. Deleted rows.
    for d in list(root.iter(_DEL)):
        parent = d.getparent()
        if parent is not None and parent.tag == _TRPR:
            tr = parent.getparent()
            if tr is not None and tr.tag == _TR:
                _remove(tr)
    # 2. Deleted cells (a row left empty goes too).
    for cd in list(root.iter(_CELL_DEL)):
        tcpr = cd.getparent()
        tc = tcpr.getparent() if tcpr is not None else None
        if tc is None or tc.tag != _TC:
            continue
        tr = tc.getparent()
        _remove(tc)
        if tr is not None and tr.tag == _TR and tr.find(_TC) is None:
            _remove(tr)
    # Paragraphs whose mark is deleted, collected before content changes.
    merging = [p for p in root.iter(_P) if _mark_deleted(p)]
    # 3. Removed content.
    for el in list(root.iter(_DEL, _MOVE_FROM)):
        if el.getparent() is None or _in_properties(el):
            continue
        _rescue_comment_markers(el)
        _remove(el)
    # 4. Kept content.
    for el in list(root.iter(_INS, _MOVE_TO)):
        if el.getparent() is None or _in_properties(el):
            continue
        _unwrap(el)
    # 5. Deleted paragraph marks, in document order (a chain merges forward).
    for p in merging:
        if p.getparent() is not None:
            _merge_into_next(p)
    # 6. Every remaining record and the move-range markers.
    for el in list(root.iter()):
        if el.tag in TRACKED_CHANGE_ELEMENTS or el.tag in _MOVE_RANGES:
            _remove(el)


def accept_tracked_changes(docx_bytes: bytes) -> AcceptResult:
    """The file with every pending tracked change accepted. Never raises."""
    try:
        return _accept(docx_bytes)
    except Exception:
        return AcceptResult(None, ACCEPT_FAILED)


def _accept(docx_bytes: bytes) -> AcceptResult:
    before = scan_review_state(docx_bytes)
    if not before.readable:
        return AcceptResult(None, ACCEPT_FAILED)
    if before.tracked_changes == 0:
        return AcceptResult(docx_bytes, ACCEPT_NONE)
    zf = zipfile.ZipFile(io.BytesIO(docx_bytes))
    with zf:
        changed: Dict[str, bytes] = {}
        for info in zf.infolist():
            if not _is_story_part(info.filename):
                continue
            root = etree.fromstring(zf.read(info.filename), _parser())
            if not any(el.tag in TRACKED_CHANGE_ELEMENTS for el in root.iter()):
                continue
            _accept_part(root)
            changed[info.filename] = _tostring(root)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zf.infolist():
                zout.writestr(info, changed.get(info.filename, zf.read(info.filename)))
        result = out.getvalue()

    after = scan_review_state(result)
    if not (
        after.readable
        and after.tracked_changes == 0
        and after.comments == before.comments
        and after.ai_comments == before.ai_comments
    ):
        return AcceptResult(None, ACCEPT_FAILED)
    return AcceptResult(result, ACCEPT_OK, accepted=before.tracked_changes)


__all__: List[str] = [
    "ACCEPT_FAILED",
    "ACCEPT_NONE",
    "ACCEPT_OK",
    "AcceptResult",
    "accept_tracked_changes",
]
