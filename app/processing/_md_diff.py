"""Markdown block diff helpers shared by tracked changes and draft compare.

Moved verbatim from ``docx_track_changes`` (SIM-229) so that the SIM-220
tracked-changes writer and the SIM-229 version comparison parse, key, pair and
tokenize Markdown the same way. Behaviour is unchanged; ``docx_track_changes``
re-imports every name here under the same private name.

Pure: text in, blocks and tokens out. Nothing here logs content.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import List, Optional, Sequence, Tuple

# Paired blocks / rows must share at least this much of their words.
_PAIR_SIMILARITY = 0.5
# Cap on the pairing work inside one replaced region (n * m similarity checks).
_PAIR_CELLS_CAP = 40_000
# A figure ("1,00,000", "18.5", "12/03/2026") is one word: a changed amount
# is shown replaced whole, not digit group by digit group.
_TOKEN_RE = re.compile(r"\n|[^\S\n]+|\d+(?:[.,/:-]\d+)*|\w+|[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------- tokens


@dataclass
class _Tok:
    text: str
    key: str
    bold: bool = False
    italic: bool = False
    runs: Optional[list] = None  # A side: the w:r elements holding it
    para: int = 0  # A side: index of its paragraph in the sequence
    boundary: bool = False  # A side: a paragraph break inside a cell


def _key(text: str) -> str:
    if text == "\n":
        return "\n"
    if text.isspace():
        return " "
    return text


def _tokenize(text: str) -> List[Tuple[int, int, str]]:
    return [(m.start(), m.end(), m.group(0)) for m in _TOKEN_RE.finditer(text)]


def _md_tokens(runs: Sequence[Tuple[str, bool, bool]]) -> List[_Tok]:
    """Tokens of a Markdown block's runs ``(text, bold, italic)``; ``"\\n"``
    is a line break."""
    text = "".join(t for t, _, _ in runs)
    fmt: List[Tuple[bool, bool]] = []
    for t, b, i in runs:
        fmt.extend([(b, i)] * len(t))
    out = []
    for s, _e, tok in _tokenize(text):
        b, i = fmt[s] if s < len(fmt) else (False, False)
        out.append(_Tok(tok, _key(tok), bold=b, italic=i))
    return out


def _diff_view(toks: List[_Tok]) -> List[int]:
    """Indexes of the tokens that take part in a diff: whitespace at either
    end of a line, and line breaks at either end, are layout, not text."""
    idx = [k for k, t in enumerate(toks) if not t.boundary]
    keep: List[int] = []
    n = len(idx)
    for pos, k in enumerate(idx):
        t = toks[k]
        if t.key == " ":
            prev = toks[idx[pos - 1]].key if pos > 0 else None
            nxt = toks[idx[pos + 1]].key if pos + 1 < n else None
            if prev in (None, "\n") or nxt in (None, "\n"):
                continue
        keep.append(k)
    while keep and toks[keep[0]].key == "\n":
        keep.pop(0)
    while keep and toks[keep[-1]].key == "\n":
        keep.pop()
    # Boundaries are kept so that a cell's paragraphs still line up.
    with_bounds = sorted(set(keep) | {k for k, t in enumerate(toks) if t.boundary})
    return with_bounds


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


# ---------------------------------------------------------------- Markdown side


@dataclass
class _MdBlock:
    kind: str  # heading | para | bullet | number | table
    runs: List[Tuple[str, bool, bool]]
    level: int = 0
    enumerator: str = ""
    rows: Optional[List[List[List[Tuple[str, bool, bool]]]]] = None
    ncols: int = 0

    @property
    def is_table(self) -> bool:
        return self.kind == "table"

    def text(self) -> str:
        return "".join(t for t, _, _ in self.runs)


def _plain_runs(runs) -> List[Tuple[str, bool, bool]]:
    out = []
    for r in runs or []:
        if getattr(r, "br", False):
            out.append(("\n", False, False))
        elif r.text:
            out.append((r.text, bool(r.bold), bool(r.italic)))
    return out


def _md_blocks(markdown: str) -> List[_MdBlock]:
    """The Markdown as the renderer reads it, one block per Word paragraph
    (list items each their own) or table."""
    from app.processing import docx_generator as g

    out: List[_MdBlock] = []

    def add_list(block, depth: int) -> None:
        ordered = isinstance(block, g.OrderedList)
        for k, item in enumerate(block.items):
            runs = _plain_runs(item.runs)
            if _norm("".join(t for t, _, _ in runs)):
                if ordered:
                    out.append(_MdBlock("number", runs, level=depth,
                                        enumerator=f"{block.start + k}{block.delimiter}"))
                else:
                    out.append(_MdBlock("bullet", runs, level=depth))
            for child in item.children:
                add_list(child, depth + 1)

    for block in g.parse_markdown_blocks(markdown or ""):
        if isinstance(block, g.Heading):
            runs = _plain_runs(block.runs)
            if _norm("".join(t for t, _, _ in runs)):
                out.append(_MdBlock("heading", runs, level=block.level))
        elif isinstance(block, g.Paragraph):
            runs = _plain_runs(block.runs)
            if _norm("".join(t for t, _, _ in runs)):
                out.append(_MdBlock("para", runs))
        elif isinstance(block, (g.BulletList, g.OrderedList)):
            add_list(block, 0)
        elif isinstance(block, g.Table):
            rows = [[_plain_runs(c) for c in row] for row in block.rows]
            rows = [r for r in rows if any(_norm("".join(t for t, _, _ in c)) for c in r)]
            if rows:
                ncols = max(len(r) for r in rows)
                rows = [r + [[]] * (ncols - len(r)) for r in rows]
                out.append(_MdBlock("table", [], rows=rows, ncols=ncols))
    return out


def _cell_key(cell_runs) -> str:
    return _norm("".join(t for t, _, _ in cell_runs))


def _md_key(b: _MdBlock) -> str:
    if b.is_table:
        return "T:" + "||".join("|".join(_cell_key(c) for c in row) for row in b.rows)
    return "P:" + _norm(b.text())



# ---------------------------------------------------------------- pairing


# Words for similarity: figures whole, punctuation ignored.
_WORD_RE = re.compile(r"\d+(?:[.,/:-]\d+)*|\w+", re.UNICODE)


def _words(key: str) -> List[str]:
    return _WORD_RE.findall(key)


def _pair(
    xkeys: List[str], ykeys: List[str], xtab: List[bool], ytab: List[bool]
) -> List[Tuple[Optional[int], Optional[int], bool]]:
    """Order-preserving pairing of two block (or row) sequences.

    Equal keys pair first (difflib); inside a replaced region, blocks of the
    same type pair when their words are at least half the same (a small DP,
    so the pairing stays in order). Returns ``(x, y, equal)`` triples; an
    unpaired side is None.
    """
    out: List[Tuple[Optional[int], Optional[int], bool]] = []
    sm = SequenceMatcher(None, xkeys, ykeys, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            out.extend((i1 + k, j1 + k, True) for k in range(i2 - i1))
            continue
        xs, ys = list(range(i1, i2)), list(range(j1, j2))
        if not xs or not ys or len(xs) * len(ys) > _PAIR_CELLS_CAP:
            out.extend((i, None, False) for i in xs)
            out.extend((None, j, False) for j in ys)
            continue
        n, m = len(xs), len(ys)
        sim = [[0.0] * m for _ in range(n)]
        for a in range(n):
            wa = _words(xkeys[xs[a]])
            for b in range(m):
                if xtab[xs[a]] != ytab[ys[b]]:
                    continue
                s = SequenceMatcher(None, wa, _words(ykeys[ys[b]]), autojunk=False)
                if s.real_quick_ratio() < _PAIR_SIMILARITY or s.quick_ratio() < _PAIR_SIMILARITY:
                    continue
                r = s.ratio()
                if r >= _PAIR_SIMILARITY:
                    sim[a][b] = r
        score = [[0.0] * (m + 1) for _ in range(n + 1)]
        for a in range(1, n + 1):
            for b in range(1, m + 1):
                best = max(score[a - 1][b], score[a][b - 1])
                if sim[a - 1][b - 1]:
                    best = max(best, score[a - 1][b - 1] + sim[a - 1][b - 1])
                score[a][b] = best
        pairs: List[Tuple[int, int]] = []
        a, b = n, m
        while a > 0 and b > 0:
            if sim[a - 1][b - 1] and score[a][b] == score[a - 1][b - 1] + sim[a - 1][b - 1]:
                pairs.append((a - 1, b - 1))
                a, b = a - 1, b - 1
            elif score[a][b] == score[a - 1][b]:
                a -= 1
            else:
                b -= 1
        pairs.reverse()
        pa = pb = 0
        for a, b in pairs:
            out.extend((xs[k], None, False) for k in range(pa, a))
            out.extend((None, ys[k], False) for k in range(pb, b))
            out.append((xs[a], ys[b], False))
            pa, pb = a + 1, b + 1
        out.extend((xs[k], None, False) for k in range(pa, n))
        out.extend((None, ys[k], False) for k in range(pb, m))
    return out
