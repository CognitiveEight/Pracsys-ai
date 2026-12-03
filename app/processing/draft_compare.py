"""Compare two versions of a draft, block by block and word by word (SIM-229).

The lawyer picks two saved versions of a draft; the backend sends both and
this module lines them up. It reuses the SIM-220 Markdown parser, block
pairing and tokenizer (``app.processing._md_diff``), so a comparison and a
tracked-changes revision see the same blocks the same way:

- keys ignore whitespace runs, bold/italic and list enumerators, so
  renumbering and formatting-only edits are not changes;
- a figure ("1,00,000") is one token, so a changed amount is highlighted
  whole;
- a moved paragraph shows as deleted in one place and inserted in another.

``summary_input`` and ``validate_summary`` frame and check the optional AI
summary: only non-equal blocks are sent, and an item that names a figure or
a proper noun absent from the block it cites is dropped.

Pure: text in, dicts out. No I/O, nothing here logs content.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.processing._md_diff import (
    _diff_view,
    _md_blocks,
    _md_key,
    _md_tokens,
    _MdBlock,
    _pair,
    _words,
)

#: ``CompareSummary.materialChanges[].category`` values.
SUMMARY_CATEGORIES = frozenset(
    {"parties", "amounts", "dates", "reliefs", "clause_added", "clause_removed", "other"}
)
SUMMARY_MAX_ITEMS = 20
SUMMARY_MAX_DESCRIPTION_CHARS = 400
SUMMARY_MAX_OVERVIEW_CHARS = 1200

_CELL_SEP = " | "

Run = Tuple[str, bool, bool]


@dataclass
class CompareResult:
    """The aligned comparison. ``blocks`` and ``stats`` are in the response
    shape (``CompareBlock`` / ``CompareStats``)."""

    blocks: List[Dict[str, Any]] = field(default_factory=list)
    stats: Dict[str, int] = field(default_factory=dict)

    @property
    def has_changes(self) -> bool:
        return any(b.get("kind") != "equal" for b in self.blocks)


@dataclass
class SummaryInput:
    """What the summary prompt is given: the listing, the block indexes in
    it, and whether the cap cut the list (``partial``)."""

    text: str
    sent_indexes: List[int]
    partial: bool


# ---------------------------------------------------------------- blocks


def _block_runs(b: _MdBlock) -> List[Run]:
    """A block's runs; a table becomes one row per line, cells joined by
    ``" | "``, so word spans fall inside cells."""
    if not b.is_table:
        return list(b.runs)
    out: List[Run] = []
    for r, row in enumerate(b.rows or []):
        if r:
            out.append(("\n", False, False))
        for c, cell in enumerate(row):
            if c:
                out.append((_CELL_SEP, False, False))
            out.extend(cell)
    return out


def _block_text(b: _MdBlock) -> str:
    return "".join(t for t, _, _ in _block_runs(b))


def _block_shape(b: _MdBlock, *, side: str, other: Optional[_MdBlock] = None) -> Dict[str, Any]:
    """``blockType``, ``level`` and markers for a block (``b`` gives the type)."""
    shape: Dict[str, Any] = {"blockType": b.kind}
    if b.kind in ("heading", "bullet", "number"):
        shape["level"] = int(b.level)
    sides = {side: b}
    if other is not None:
        sides["left" if side == "right" else "right"] = other
    for name, blk in sides.items():
        if blk.kind == "number" and blk.enumerator:
            shape[name + "Marker"] = blk.enumerator
    return shape


def _spans(left: Sequence[Run], right: Sequence[Run]) -> Tuple[List[dict], List[dict]]:
    """Word-level spans for a changed block. Each side's span texts joined
    give that side's text exactly."""
    ltoks, rtoks = _md_tokens(left), _md_tokens(right)
    lview, rview = _diff_view(ltoks), _diff_view(rtoks)
    lops: List[Optional[str]] = [None] * len(ltoks)
    rops: List[Optional[str]] = [None] * len(rtoks)
    sm = SequenceMatcher(
        None, [ltoks[k].key for k in lview], [rtoks[k].key for k in rview], autojunk=False
    )
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        for k in range(i1, i2):
            lops[lview[k]] = "equal" if tag == "equal" else "delete"
        for k in range(j1, j2):
            rops[rview[k]] = "equal" if tag == "equal" else "insert"

    def merged(toks, ops) -> List[dict]:
        # Tokens outside the diff view (edge whitespace / line breaks) take
        # the op of the token before them, else the one after.
        filled = list(ops)
        last: Optional[str] = None
        for k, op in enumerate(filled):
            if op is None:
                filled[k] = last
            else:
                last = op
        nxt: Optional[str] = None
        for k in range(len(filled) - 1, -1, -1):
            if filled[k] is None:
                filled[k] = nxt or "equal"
            else:
                nxt = filled[k]
        out: List[dict] = []
        for tok, op in zip(toks, filled):
            if out and out[-1]["op"] == op:
                out[-1]["text"] += tok.text
            else:
                out.append({"text": tok.text, "op": op})
        return out

    return merged(ltoks, lops), merged(rtoks, rops)


def _count_words(text: str) -> int:
    return len(_words(text or ""))


def compare_markdown(left_md: str, right_md: str) -> CompareResult:
    """Align two Markdown drafts block by block, with word-level spans."""
    lb, rb = _md_blocks(left_md or ""), _md_blocks(right_md or "")
    pairs = _pair(
        [_md_key(b) for b in lb],
        [_md_key(b) for b in rb],
        [b.is_table for b in lb],
        [b.is_table for b in rb],
    )
    blocks: List[Dict[str, Any]] = []
    stats = {
        "insertedBlocks": 0,
        "deletedBlocks": 0,
        "changedBlocks": 0,
        "unchangedBlocks": 0,
        "insertedWords": 0,
        "deletedWords": 0,
    }
    for x, y, equal in pairs:
        if x is not None and y is not None and equal:
            block = {"kind": "equal", **_block_shape(rb[y], side="right", other=lb[x])}
            block["left"] = _block_text(lb[x])
            stats["unchangedBlocks"] += 1
        elif x is not None and y is not None:
            ls, rs = _spans(_block_runs(lb[x]), _block_runs(rb[y]))
            block = {"kind": "changed", **_block_shape(rb[y], side="right", other=lb[x])}
            block["leftSpans"], block["rightSpans"] = ls, rs
            stats["changedBlocks"] += 1
            stats["deletedWords"] += sum(_count_words(s["text"]) for s in ls if s["op"] == "delete")
            stats["insertedWords"] += sum(_count_words(s["text"]) for s in rs if s["op"] == "insert")
        elif x is not None:
            block = {"kind": "deleted", **_block_shape(lb[x], side="left")}
            block["left"] = _block_text(lb[x])
            stats["deletedBlocks"] += 1
            stats["deletedWords"] += _count_words(block["left"])
        else:
            block = {"kind": "inserted", **_block_shape(rb[y], side="right")}
            block["right"] = _block_text(rb[y])
            stats["insertedBlocks"] += 1
            stats["insertedWords"] += _count_words(block["right"])
        blocks.append(block)
    return CompareResult(blocks=blocks, stats=stats)


def block_side_text(block: Dict[str, Any], side: str) -> str:
    """The text of one side of a response block ("" when that side is absent)."""
    spans = block.get(side + "Spans")
    if spans is not None:
        return "".join(s.get("text", "") for s in spans)
    if block.get("kind") == "equal":
        return block.get("left", "")
    return block.get(side, "") or ""


# ---------------------------------------------------------------- summary


def _summary_entry(index: int, block: Dict[str, Any], limit: Optional[int] = None) -> str:
    left = block_side_text(block, "left")
    right = block_side_text(block, "right")
    if limit is not None:
        left, right = left[:limit], right[:limit]
    lines = [f"[BLOCK {index}] change={block.get('kind')} type={block.get('blockType')}"]
    if left:
        lines.append("BEFORE: " + left)
    if right:
        lines.append("AFTER: " + right)
    return "\n".join(lines)


def summary_input(result: CompareResult, max_chars: int) -> SummaryInput:
    """The non-equal blocks, in order, up to ``max_chars``. Equal blocks are
    never included. When the cap cuts the list, ``partial`` is True."""
    entries: List[str] = []
    sent: List[int] = []
    used = 0
    partial = False
    budget = max(int(max_chars or 0), 1)
    for i, block in enumerate(result.blocks):
        if block.get("kind") == "equal":
            continue
        entry = _summary_entry(i, block)
        cost = len(entry) + 2
        if used + cost > budget:
            partial = True
            if not sent:
                # One block bigger than the whole budget: send it cut.
                entry = _summary_entry(i, block, limit=max(budget // 2 - 80, 1))
                entries.append(entry)
                sent.append(i)
            break
        entries.append(entry)
        sent.append(i)
        used += cost
    return SummaryInput(text="\n\n".join(entries), sent_indexes=sent, partial=partial)


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def _parse_object(raw: str) -> Optional[Dict[str, Any]]:
    text = _FENCE_RE.sub("", raw or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _grounded(text: str, sources: List[str]) -> bool:
    """True when ``text`` adds no figure and no proper noun absent from ``sources``."""
    from app.socket.event_utils import (
        find_dropped_case_figures,
        find_ungrounded_proper_nouns,
    )

    if find_dropped_case_figures(text, "\n".join(sources)):
        return False
    return not find_ungrounded_proper_nouns(text, sources)


def validate_summary(
    raw: str, result: CompareResult, sent_indexes: Sequence[int]
) -> Optional[Dict[str, Any]]:
    """The model's summary, checked; None when nothing valid is left.

    Drops items citing a block that was not sent, an unknown category, or a
    figure / proper noun absent from the cited block. The overview is kept
    only when it passes the same checks against all sent text.
    """
    data = _parse_object(raw)
    if data is None:
        return None
    sent = set(int(i) for i in sent_indexes)
    texts: Dict[int, List[str]] = {
        i: [block_side_text(result.blocks[i], "left"), block_side_text(result.blocks[i], "right")]
        for i in sent
        if 0 <= i < len(result.blocks)
    }
    items: List[Dict[str, Any]] = []
    raw_items = data.get("materialChanges")
    for item in raw_items if isinstance(raw_items, list) else []:
        if len(items) >= SUMMARY_MAX_ITEMS:
            break
        if not isinstance(item, dict):
            continue
        idx = item.get("blockIndex")
        if isinstance(idx, bool) or not isinstance(idx, int) or idx not in texts:
            continue
        category = item.get("category")
        if category not in SUMMARY_CATEGORIES:
            continue
        description = item.get("description")
        if not isinstance(description, str) or not description.strip():
            continue
        description = description.strip()[:SUMMARY_MAX_DESCRIPTION_CHARS]
        if not _grounded(description, texts[idx]):
            continue
        items.append({"blockIndex": idx, "category": category, "description": description})

    overview = data.get("overview")
    overview = overview.strip()[:SUMMARY_MAX_OVERVIEW_CHARS] if isinstance(overview, str) else ""
    if overview and not _grounded(overview, [t for pair in texts.values() for t in pair]):
        overview = ""
    if not items and not overview:
        return None
    return {"overview": overview, "materialChanges": items}
