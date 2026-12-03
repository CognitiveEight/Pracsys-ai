#!/usr/bin/env python3
"""Build the SIM-234 reference fixtures for removing AI review comments.

Each ``<name>.docx`` is a small, fictional Word file; ``<name>.expected.json``
(hand-written, NOT generated) is what the "Removing AI review comments"
algorithm must leave in it. The AI service tests them in
``tests/test_docx_review_comments.py::test_reference_fixtures``; the backend's
clean download reuses the same files.

The files are built from raw XML with fixed zip timestamps, so re-running this
script reproduces them byte for byte:

    python tests/fixtures/ai_review_comments/build_fixtures.py
"""

from __future__ import annotations

import os
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
AI = "SimplerToday AI"
LAWYER = "Fictional Lawyer"
DATE = "2026-12-01T10:00:00Z"

NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
    'xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml" '
    'xmlns:w16cid="http://schemas.microsoft.com/office/word/2016/wordml/cid" '
    'xmlns:w16cex="http://schemas.microsoft.com/office/word/2018/wordml/cex"'
)
DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

CONTENT_TYPES = DECL + (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/comments.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>'
    '<Override PartName="/word/commentsExtended.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtended+xml"/>'
    '<Override PartName="/word/commentsIds.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.commentsIds+xml"/>'
    '<Override PartName="/word/commentsExtensible.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtensible+xml"/>'
    "</Types>"
)
ROOT_RELS = DECL + (
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
    "</Relationships>"
)
DOC_RELS = DECL + (
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="comments.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.microsoft.com/office/2011/relationships/commentsExtended" Target="commentsExtended.xml"/>'
    '<Relationship Id="rId3" Type="http://schemas.microsoft.com/office/2016/09/relationships/commentsIds" Target="commentsIds.xml"/>'
    '<Relationship Id="rId4" Type="http://schemas.microsoft.com/office/2018/08/relationships/commentsExtensible" Target="commentsExtensible.xml"/>'
    "</Relationships>"
)


def _run(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def _anchored(cid: int, text: str) -> str:
    return (
        f'<w:commentRangeStart w:id="{cid}"/>{_run(text)}<w:commentRangeEnd w:id="{cid}"/>'
        f'<w:r><w:commentReference w:id="{cid}"/></w:r>'
    )


def _comment(cid: int, author: str, para_id: str, text: str) -> str:
    return (
        f'<w:comment w:id="{cid}" w:author="{author}" w:date="{DATE}" w:initials="FX">'
        f'<w:p w14:paraId="{para_id}"><w:r><w:annotationRef/></w:r>{_run(text)}</w:p>'
        "</w:comment>"
    )


def _document(*paragraphs: str) -> str:
    body = "".join(f"<w:p>{p}</w:p>" for p in paragraphs)
    return DECL + f'<w:document {NS}><w:body>{body}<w:sectPr/></w:body></w:document>'


def _parts(document: str, comments, extended, ids) -> dict:
    """``comments``: (id, author, paraId, text); ``extended``: (paraId,
    parentParaId or None); ``ids``: (paraId, durableId)."""
    c = "".join(_comment(*x) for x in comments)
    e = "".join(
        f'<w15:commentEx w15:paraId="{p}"'
        + (f' w15:paraIdParent="{parent}"' if parent else "")
        + ' w15:done="0"/>'
        for p, parent in extended
    )
    i = "".join(f'<w16cid:commentId w16cid:paraId="{p}" w16cid:durableId="{d}"/>' for p, d in ids)
    x = "".join(
        f'<w16cex:commentExtensible w16cex:durableId="{d}" w16cex:dateUtc="{DATE}"/>'
        for _p, d in ids
    )
    return {
        "[Content_Types].xml": CONTENT_TYPES,
        "_rels/.rels": ROOT_RELS,
        "word/_rels/document.xml.rels": DOC_RELS,
        "word/document.xml": document,
        "word/comments.xml": DECL + f"<w:comments {NS}>{c}</w:comments>",
        "word/commentsExtended.xml": DECL + f"<w15:commentsEx {NS}>{e}</w15:commentsEx>",
        "word/commentsIds.xml": DECL + f"<w16cid:commentsIds {NS}>{i}</w16cid:commentsIds>",
        "word/commentsExtensible.xml": DECL + f"<w16cex:commentsExtensible {NS}>{x}</w16cex:commentsExtensible>",
    }


def fixtures() -> dict:
    out = {}
    # 1. Only AI comments, with every extended part.
    out["ai_only"] = _parts(
        _document(
            _run("LEGAL NOTICE"),
            _anchored(1, "The fictional rent of Rs 10,000 is unpaid."),
            _anchored(3, "Pay within fifteen days."),
        ),
        [(1, AI, "10000001", "HIGH: Fictional gap"), (3, AI, "10000003", "LOW: Fictional polish")],
        [("10000001", None), ("10000003", None)],
        [("10000001", "20000001"), ("10000003", "20000003")],
    )
    # 2. An AI comment with a lawyer reply (no markers of its own), and a
    #    separate lawyer comment.
    out["ai_with_lawyer_reply"] = _parts(
        _document(
            _run("LEGAL NOTICE"),
            _anchored(1, "The fictional rent of Rs 10,000 is unpaid."),
            _anchored(3, "Pay within fifteen days."),
        ),
        [
            (1, AI, "10000001", "HIGH: Fictional gap"),
            (2, LAWYER, "10000002", "Fictional reply by the lawyer."),
            (3, LAWYER, "10000003", "Fictional note by the lawyer."),
        ],
        [("10000001", None), ("10000002", "10000001"), ("10000003", None)],
        [("10000001", "20000001"), ("10000002", "20000002"), ("10000003", "20000003")],
    )
    # 3. An AI comment plus AI tracked changes (SIM-220): the changes stay.
    out["ai_with_tracked_changes"] = _parts(
        _document(
            _run("LEGAL NOTICE"),
            _anchored(1, "The fictional rent is unpaid.")
            + f'<w:ins w:id="5" w:author="{AI}" w:date="{DATE}">{_run(" It is overdue.")}</w:ins>'
            + f'<w:del w:id="6" w:author="{AI}" w:date="{DATE}"><w:r><w:delText> Old.</w:delText></w:r></w:del>',
        ),
        [(1, AI, "10000001", "MEDIUM: Fictional gap")],
        [("10000001", None)],
        [("10000001", "20000001")],
    )
    # 4. Near-miss authors are lawyer comments and stay.
    out["near_miss_author"] = _parts(
        _document(
            _anchored(1, "First fictional clause."),
            _anchored(2, "Second fictional clause."),
            _anchored(3, "Third fictional clause."),
        ),
        [
            (1, AI, "10000001", "HIGH: Fictional gap"),
            (2, "simplertoday ai", "10000002", "Fictional lower-case author."),
            (3, "SimplerToday AI (edited)", "10000003", "Fictional extra text."),
        ],
        [("10000001", None), ("10000002", None), ("10000003", None)],
        [("10000001", "20000001"), ("10000002", "20000002"), ("10000003", "20000003")],
    )
    return out


def build(name: str, parts: dict) -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for part, text in parts.items():
            info = zipfile.ZipInfo(part, date_time=(2026, 12, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, text.encode("utf-8"))
    return buf.getvalue()


def main() -> None:
    for name, parts in fixtures().items():
        with open(os.path.join(HERE, f"{name}.docx"), "wb") as fh:
            fh.write(build(name, parts))
        print("wrote", name)


if __name__ == "__main__":
    main()
