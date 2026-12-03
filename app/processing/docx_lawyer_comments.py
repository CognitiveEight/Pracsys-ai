"""Carry the lawyer's comments into a revised .docx (SIM-245).

A revision of a draft whose latest version has comments no longer refuses
(SIM-219); every comment a person wrote is kept instead. "A person" means any
``w:comment`` whose author is not exactly :data:`AI_AUTHOR`, replies included
(the SIM-234 rule). The AI's own review comments are stripped from the base
earlier (``strip_ai_review_comments``) and the new review's comments are added
after this step.

``carry_lawyer_comments(source, target)``: ``source`` is the revision base
after its pending changes were accepted; ``target`` is the file about to be
delivered, either the SIM-220 tracked file (which already holds the base's
XML, comments included) or a clean rebuild (which holds none). For each
lawyer comment of the source:

- already in the target with its range still covering visible text (or
  anchored in a header, footer or note part, which a tracked file keeps byte
  for byte): kept where it is;
- otherwise placed: on the commented text where it still exists in the
  target's body (exact, then normalised; never in deleted text), else on the
  whole first non-empty body paragraph, so nothing is lost.

Author, date, initials, text and reply threading are kept: a comment copied
into the target brings its ``commentsExtended`` / ``commentsIds`` /
``commentsExtensible`` entries, with ids renamed only on a collision. A reply
placed with its thread goes where the thread root went.

Pure: bytes in, bytes and counts out. Never raises. Logs nothing; the caller
logs counts. Comment text, authors and anchors are never logged.
"""

from __future__ import annotations

import copy
import io
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from lxml import etree

from app.processing.docx_review_comments import (
    COMMENTS_CONTENT_TYPE,
    COMMENTS_EXTENDED_PART,
    COMMENTS_EXTENSIBLE_PART,
    COMMENTS_IDS_PART,
    COMMENTS_REL_TYPE,
    CONTENT_TYPES_PART,
    CT_NS,
    MIN_ANCHOR_CHARS,
    REL_NS,
    RELS_PART,
    W14_NS,
    W15_NS,
    W16CEX_NS,
    W16CID_NS,
    W_NS,
    _find,
    _first_text_paragraph,
    _paragraphs,
    _parser,
    _rezip,
    _tostring,
    _whole,
    insert_comment_markers,
    normalise_anchor,
)
from app.processing.docx_review_state import (
    COMMENTS_PART,
    DOCUMENT_PART,
    is_ai_comment,
    scan_review_state,
)
from app.processing.docx_track_changes import _child_text, _max_id

CARRY_OK = "ok"
CARRY_NONE = "none"
CARRY_FAILED = "failed"

_EXTENDED_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtended+xml"
_IDS_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.commentsIds+xml"
_EXTENSIBLE_CT = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtensible+xml"
)
_EXTENDED_REL = "http://schemas.microsoft.com/office/2011/relationships/commentsExtended"
_IDS_REL = "http://schemas.microsoft.com/office/2016/09/relationships/commentsIds"
_EXTENSIBLE_REL = "http://schemas.microsoft.com/office/2018/08/relationships/commentsExtensible"


def W(tag: str) -> str:
    return f"{{{W_NS}}}{tag}"


_P, _R, _T, _ID = W("p"), W("r"), W("t"), W("id")
_COMMENT = W("comment")
_RANGE_START, _RANGE_END = W("commentRangeStart"), W("commentRangeEnd")
_REFERENCE = W("commentReference")
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_W14_PARA_ID = f"{{{W14_NS}}}paraId"
_W15_COMMENT_EX = f"{{{W15_NS}}}commentEx"
_W15_PARA_ID = f"{{{W15_NS}}}paraId"
_W15_PARENT = f"{{{W15_NS}}}paraIdParent"
_CID_COMMENT_ID = f"{{{W16CID_NS}}}commentId"
_CID_PARA_ID = f"{{{W16CID_NS}}}paraId"
_CID_DURABLE = f"{{{W16CID_NS}}}durableId"
_CEX_ENTRY = f"{{{W16CEX_NS}}}commentExtensible"
_CEX_DURABLE = f"{{{W16CEX_NS}}}durableId"
_STORY_PART_RE = re.compile(
    r"^word/(?:document|footnotes|endnotes|header[^/]*|footer[^/]*)\.xml$"
)
_PARA_ID_RE = re.compile(rb'paraId="([0-9A-Fa-f]{1,8})"')
_DURABLE_RE = re.compile(rb'durableId="([0-9A-Fa-f]{1,8})"')


@dataclass(frozen=True)
class CarryResult:
    """``docx`` is the file to deliver: the target with the lawyer's comments,
    or the target unchanged (``none``, ``failed``). Counts only."""

    docx: bytes
    outcome: str
    comments: int = 0  # lawyer comments in the source
    kept: int = 0  # already in the target, left where they were
    reanchored: int = 0  # placed on their text in the target
    fallback: int = 0  # placed on the first body paragraph
    with_thread: int = 0  # replies placed with their thread root
    added: int = 0  # copied into the target (not already there)
    replies: int = 0  # how many of ``comments`` are replies


@dataclass
class _Src:
    el: Any
    cid: str
    paras: List[str]
    last_para: Optional[str]
    parent_para: Optional[str] = None
    anchor: str = ""
    marked: bool = False
    reply: bool = False


@dataclass
class _Ranges:
    texts: Dict[str, str] = field(default_factory=dict)  # range id -> visible text
    marked: Set[str] = field(default_factory=set)  # ids with a range or a reference


def _signature(comment) -> Tuple[str, str]:
    author = (comment.get(W("author")) or "").strip()
    return author, "".join(t.text or "" for t in comment.iter(_T))


def _ranges(root) -> _Ranges:
    """Visible text (``w:delText`` excluded) inside each comment range, and
    every id with a range start or a reference, in one document-order walk."""
    out = _Ranges()
    parts: Dict[str, List[str]] = {}
    open_ids: List[str] = []
    skip = 0
    for event, el in etree.iterwalk(root, events=("start", "end")):
        tag = el.tag
        if event == "end":
            if tag == _MC_FALLBACK:
                skip -= 1
            elif tag == _P and open_ids and not skip:
                for cid in open_ids:
                    parts[cid].append("\n")
            continue
        if tag == _MC_FALLBACK:
            skip += 1
            continue
        if skip:
            continue
        if tag == _RANGE_START:
            cid = el.get(_ID)
            out.marked.add(cid)
            parts.setdefault(cid, [])
            if cid not in open_ids:
                open_ids.append(cid)
        elif tag == _RANGE_END:
            cid = el.get(_ID)
            if cid in open_ids:
                open_ids.remove(cid)
        elif tag == _REFERENCE:
            out.marked.add(el.get(_ID))
        elif open_ids:
            parent = el.getparent()
            text = _child_text(el) if parent is not None and parent.tag == _R else None
            if text:
                for cid in open_ids:
                    parts[cid].append(text)
    out.texts = {k: "".join(v) for k, v in parts.items()}
    return out


def _anchor_line(anchor: str) -> str:
    """The text to look for: the whole anchor, or for a range across
    paragraphs its first line long enough to match safely."""
    lines = [x.strip() for x in (anchor or "").split("\n")]
    for line in lines:
        if len(normalise_anchor(line)) >= MIN_ANCHOR_CHARS:
            return line
    return ""


def _remove_markers(root, cid: str) -> None:
    for el in list(root.iter(_RANGE_START, _RANGE_END, _REFERENCE)):
        if el.get(_ID) != cid:
            continue
        if el.tag == _REFERENCE:
            run = el.getparent()
            if run is not None and run.tag == _R and all(
                ch is el or ch.tag == W("rPr") for ch in run
            ):
                run.getparent().remove(run)
                continue
        el.getparent().remove(el)


class _Ids:
    """Fresh hex ids (paraId / durableId) that collide with nothing used.
    Deterministic, and below 0x80000000 as Word requires."""

    def __init__(self, used: Set[str]) -> None:
        self.used = {u.upper() for u in used}
        self.next = 0x10000000

    def fresh(self) -> str:
        while True:
            value = f"{self.next:08X}"
            self.next += 1
            if value not in self.used:
                self.used.add(value)
                return value

    def keep_or_fresh(self, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if value.upper() in self.used:
            return self.fresh()
        self.used.add(value.upper())
        return value


def _read(zf: zipfile.ZipFile, names: Set[str], part: str):
    return etree.fromstring(zf.read(part), _parser()) if part in names else None


def _ensure_part(
    zf: zipfile.ZipFile, changed: Dict[str, bytes], part: str, content_type: str,
    rel_type: str,
) -> None:
    """Content-type override and document relationship for ``part``, applied
    on top of anything already changed in this pass."""
    ct = etree.fromstring(changed.get(CONTENT_TYPES_PART) or zf.read(CONTENT_TYPES_PART), _parser())
    part_name = "/" + part
    if not any(o.get("PartName") == part_name for o in ct.iter(f"{{{CT_NS}}}Override")):
        o = etree.SubElement(ct, f"{{{CT_NS}}}Override")
        o.set("PartName", part_name)
        o.set("ContentType", content_type)
        changed[CONTENT_TYPES_PART] = _tostring(ct)
    rels = etree.fromstring(changed.get(RELS_PART) or zf.read(RELS_PART), _parser())
    rel_tag = f"{{{REL_NS}}}Relationship"
    if not any(r.get("Type") == rel_type for r in rels.iter(rel_tag)):
        used = {r.get("Id") for r in rels.iter(rel_tag)}
        n = len(used) + 1
        while f"rId{n}" in used:
            n += 1
        r = etree.SubElement(rels, rel_tag)
        r.set("Id", f"rId{n}")
        r.set("Type", rel_type)
        r.set("Target", part.split("/", 1)[1])
        changed[RELS_PART] = _tostring(rels)


def carry_lawyer_comments(source_docx: bytes, target_docx: bytes) -> CarryResult:
    """``target_docx`` with every lawyer comment of ``source_docx``. Never
    raises: on any failure the target comes back unchanged (``failed``)."""
    try:
        return _carry(source_docx, target_docx)
    except Exception:
        return CarryResult(target_docx, CARRY_FAILED)


def _source_comments(source_docx: bytes) -> List[_Src]:
    zf = zipfile.ZipFile(io.BytesIO(source_docx))
    with zf:
        names = set(zf.namelist())
        croot = _read(zf, names, COMMENTS_PART)
        if croot is None:
            return []
        ext = _read(zf, names, COMMENTS_EXTENDED_PART)
        parent_of: Dict[str, str] = {}
        if ext is not None:
            for e in ext.iter(_W15_COMMENT_EX):
                if e.get(_W15_PARENT):
                    parent_of[e.get(_W15_PARA_ID)] = e.get(_W15_PARENT)
        texts: Dict[str, str] = {}
        marked: Set[str] = set()
        for name in sorted(n for n in names if _STORY_PART_RE.match(n)):
            r = _ranges(etree.fromstring(zf.read(name), _parser()))
            for k, v in r.texts.items():
                texts.setdefault(k, v)
            marked |= r.marked

    out: List[_Src] = []
    for c in croot.iter(_COMMENT):
        if is_ai_comment(c):
            continue
        cid = c.get(_ID)
        paras = [p.get(_W14_PARA_ID) for p in c.findall(_P) if p.get(_W14_PARA_ID)]
        last = c.findall(_P)[-1].get(_W14_PARA_ID) if c.findall(_P) else None
        out.append(_Src(
            el=c, cid=cid, paras=paras, last_para=last,
            parent_para=parent_of.get(last) if last else None,
            anchor=texts.get(cid, ""), marked=cid in marked,
        ))
    lawyer_paras = {s.last_para for s in out if s.last_para}
    for s in out:
        s.reply = bool(s.parent_para and s.parent_para in lawyer_paras)
    # Thread roots first, so a reply can follow where its root went.
    return [s for s in out if not s.reply] + [s for s in out if s.reply]


def _carry(source_docx: bytes, target_docx: bytes) -> CarryResult:
    src_state = scan_review_state(source_docx)
    if not src_state.readable:
        return CarryResult(target_docx, CARRY_FAILED)
    if src_state.comments == 0:
        return CarryResult(target_docx, CARRY_NONE)
    tgt_state = scan_review_state(target_docx)
    if not tgt_state.readable:
        return CarryResult(target_docx, CARRY_FAILED)

    sources = _source_comments(source_docx)
    if not sources:
        return CarryResult(target_docx, CARRY_NONE)
    with zipfile.ZipFile(io.BytesIO(source_docx)) as zs:
        snames = set(zs.namelist())
        s_ext = _read(zs, snames, COMMENTS_EXTENDED_PART)
        s_ids = _read(zs, snames, COMMENTS_IDS_PART)
        s_cex = _read(zs, snames, COMMENTS_EXTENSIBLE_PART)

    zf = zipfile.ZipFile(io.BytesIO(target_docx))
    with zf:
        names = set(zf.namelist())
        word_parts = {
            n: zf.read(n) for n in names if n.startswith("word/") and n.endswith(".xml")
        }
        doc = etree.fromstring(word_parts[DOCUMENT_PART], _parser())
        croot = (
            etree.fromstring(word_parts[COMMENTS_PART], _parser())
            if COMMENTS_PART in word_parts else etree.Element(W("comments"), nsmap={"w": W_NS})
        )
        t_by_id = {c.get(_ID): c for c in croot.iter(_COMMENT)}
        doc_ranges = _ranges(doc)
        other_marked: Set[str] = set()
        for name in sorted(n for n in word_parts if _STORY_PART_RE.match(n)):
            if name != DOCUMENT_PART:
                other_marked |= _ranges(etree.fromstring(word_parts[name], _parser())).marked

        used_para: Set[str] = set()
        used_durable: Set[str] = set()
        for data in word_parts.values():
            used_para.update(m.decode() for m in _PARA_ID_RE.findall(data))
            used_durable.update(m.decode() for m in _DURABLE_RE.findall(data))
        para_ids = _Ids(used_para)
        durable_ids = _Ids(used_durable)

        next_id = _max_id(word_parts) + 1
        para_map: Dict[str, str] = {}  # source paraId -> target paraId
        to_place: List[Tuple[str, _Src]] = []
        added: List[Tuple[str, _Src]] = []
        kept = 0
        for s in sources:
            t = t_by_id.get(s.cid)
            if t is not None and _signature(t) == _signature(s.el):
                for p in s.paras:
                    para_map[p] = p
                if s.cid in other_marked:
                    kept += 1
                elif s.cid in doc_ranges.marked:
                    visible = doc_ranges.texts.get(s.cid)
                    if visible is None or visible.strip():
                        kept += 1  # a point comment, or text still there
                    else:
                        _remove_markers(doc, s.cid)
                        to_place.append((s.cid, s))
                elif s.reply and not s.marked:
                    kept += 1  # a reply without markers of its own stays so
                else:
                    to_place.append((s.cid, s))
                continue
            tid = str(next_id)
            next_id += 1
            el = copy.deepcopy(s.el)
            el.set(_ID, tid)
            for p in el.findall(_P):
                old = p.get(_W14_PARA_ID)
                if old:
                    new = para_ids.keep_or_fresh(old)
                    para_map[old] = new
                    p.set(_W14_PARA_ID, new)
            croot.append(el)
            added.append((tid, s))
            if s.marked or not s.reply:
                to_place.append((tid, s))

        reanchored = fallback = with_thread = 0
        if not to_place and not added:
            # Everything is already where it belongs (a tracked file).
            return CarryResult(
                target_docx, CARRY_OK, comments=len(sources), kept=kept,
                replies=sum(1 for s in sources if s.reply),
            )
        if to_place:
            paras = _paragraphs(doc)
            fallback_para = _first_text_paragraph(paras) or (paras[0] if paras else None)
            if fallback_para is None:
                return CarryResult(target_docx, CARRY_FAILED)
            placed_at: Dict[str, Any] = {}
            for tid, s in to_place:
                target = placed_at.get(s.parent_para) if s.reply else None
                if target is not None:
                    with_thread += 1
                else:
                    line = _anchor_line(s.anchor)
                    target = _find(paras, line) if line else None
                    if target is not None:
                        reanchored += 1
                    else:
                        fallback += 1
                        target = _whole(fallback_para)
                insert_comment_markers(target, tid)
                if s.last_para:
                    placed_at[s.last_para] = target

        changed: Dict[str, bytes] = {DOCUMENT_PART: _tostring(doc)}
        if added:
            changed[COMMENTS_PART] = _tostring(croot)
            _ensure_part(zf, changed, COMMENTS_PART, COMMENTS_CONTENT_TYPE, COMMENTS_REL_TYPE)
            _copy_extended(
                zf, word_parts, changed, added, para_map, durable_ids, s_ext, s_ids, s_cex,
            )
        out = _rezip(zf, changed)

    after = scan_review_state(out)
    if not (
        after.readable
        and after.comments == tgt_state.comments + len(added)
        and after.ai_comments == tgt_state.ai_comments
        and after.tracked_changes == tgt_state.tracked_changes
    ):
        return CarryResult(target_docx, CARRY_FAILED)
    return CarryResult(
        out, CARRY_OK, comments=len(sources), kept=kept, reanchored=reanchored,
        fallback=fallback, with_thread=with_thread, added=len(added),
        replies=sum(1 for s in sources if s.reply),
    )


def _copy_extended(
    zf: zipfile.ZipFile,
    word_parts: Dict[str, bytes],
    changed: Dict[str, bytes],
    added: List[Tuple[str, _Src]],
    para_map: Dict[str, str],
    durable_ids: _Ids,
    s_ext,
    s_ids,
    s_cex,
) -> None:
    """The added comments' threading and durable-id entries, renamed to the
    target's ids. A parent link to a comment not carried is dropped."""
    wanted = {p for _tid, s in added for p in s.paras}
    if s_ext is not None:
        entries = [e for e in s_ext.iter(_W15_COMMENT_EX) if e.get(_W15_PARA_ID) in wanted]
        if entries:
            root = (
                etree.fromstring(word_parts[COMMENTS_EXTENDED_PART], _parser())
                if COMMENTS_EXTENDED_PART in word_parts
                else etree.Element(f"{{{W15_NS}}}commentsEx", nsmap={"w15": W15_NS})
            )
            for e in entries:
                c = copy.deepcopy(e)
                c.set(_W15_PARA_ID, para_map.get(e.get(_W15_PARA_ID), e.get(_W15_PARA_ID)))
                parent = c.get(_W15_PARENT)
                if parent is not None:
                    if parent in para_map:
                        c.set(_W15_PARENT, para_map[parent])
                    else:
                        del c.attrib[_W15_PARENT]
                root.append(c)
            changed[COMMENTS_EXTENDED_PART] = _tostring(root)
            _ensure_part(zf, changed, COMMENTS_EXTENDED_PART, _EXTENDED_CT, _EXTENDED_REL)
    durable_map: Dict[str, str] = {}
    if s_ids is not None:
        entries = [e for e in s_ids.iter(_CID_COMMENT_ID) if e.get(_CID_PARA_ID) in wanted]
        if entries:
            root = (
                etree.fromstring(word_parts[COMMENTS_IDS_PART], _parser())
                if COMMENTS_IDS_PART in word_parts
                else etree.Element(f"{{{W16CID_NS}}}commentsIds", nsmap={"w16cid": W16CID_NS})
            )
            for e in entries:
                c = copy.deepcopy(e)
                c.set(_CID_PARA_ID, para_map.get(e.get(_CID_PARA_ID), e.get(_CID_PARA_ID)))
                old = e.get(_CID_DURABLE)
                if old:
                    durable_map[old] = durable_ids.keep_or_fresh(old)
                    c.set(_CID_DURABLE, durable_map[old])
                root.append(c)
            changed[COMMENTS_IDS_PART] = _tostring(root)
            _ensure_part(zf, changed, COMMENTS_IDS_PART, _IDS_CT, _IDS_REL)
    if s_cex is not None and durable_map:
        entries = [e for e in s_cex.iter(_CEX_ENTRY) if e.get(_CEX_DURABLE) in durable_map]
        if entries:
            root = (
                etree.fromstring(word_parts[COMMENTS_EXTENSIBLE_PART], _parser())
                if COMMENTS_EXTENSIBLE_PART in word_parts
                else etree.Element(
                    f"{{{W16CEX_NS}}}commentsExtensible", nsmap={"w16cex": W16CEX_NS}
                )
            )
            for e in entries:
                c = copy.deepcopy(e)
                c.set(_CEX_DURABLE, durable_map[e.get(_CEX_DURABLE)])
                root.append(c)
            changed[COMMENTS_EXTENSIBLE_PART] = _tostring(root)
            _ensure_part(zf, changed, COMMENTS_EXTENSIBLE_PART, _EXTENSIBLE_CT, _EXTENSIBLE_REL)


__all__: List[str] = [
    "CARRY_FAILED",
    "CARRY_NONE",
    "CARRY_OK",
    "CarryResult",
    "carry_lawyer_comments",
]
