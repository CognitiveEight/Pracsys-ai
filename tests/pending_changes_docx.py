"""Fictional .docx fixtures with pending tracked changes and comments (SIM-245).

Built from raw XML in memory, the way ``tests/fixtures/ai_review_comments/
build_fixtures.py`` builds the SIM-234 files, so every test states exactly
which elements the file holds. Fictional text, names and dates only.
"""

from __future__ import annotations

import io
import zipfile
from typing import Dict, Optional, Sequence

AI = "SimplerToday AI"
LAWYER = "Fictional Lawyer"
COLLEAGUE = "Fictional Colleague"
DATE = "2026-12-01T10:00:00Z"

NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
    'xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml" '
    'xmlns:w16cid="http://schemas.microsoft.com/office/word/2016/wordml/cid" '
    'xmlns:w16cex="http://schemas.microsoft.com/office/word/2018/wordml/cex"'
)
DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

_CT = {
    "word/document.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    "word/comments.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml",
    "word/commentsExtended.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtended+xml",
    "word/commentsIds.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.commentsIds+xml",
    "word/commentsExtensible.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtensible+xml",
    "word/header1.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml",
    "word/footer1.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml",
    "word/footnotes.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
    "word/endnotes.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml",
}
_REL = {
    "word/comments.xml": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments",
    "word/commentsExtended.xml": "http://schemas.microsoft.com/office/2011/relationships/commentsExtended",
    "word/commentsIds.xml": "http://schemas.microsoft.com/office/2016/09/relationships/commentsIds",
    "word/commentsExtensible.xml": "http://schemas.microsoft.com/office/2018/08/relationships/commentsExtensible",
    "word/header1.xml": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/header",
    "word/footer1.xml": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer",
    "word/footnotes.xml": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes",
    "word/endnotes.xml": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes",
}


def run(text: str, *, bold: bool = False) -> str:
    rpr = "<w:rPr><w:b/></w:rPr>" if bold else ""
    return f'<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r>'


def del_run(text: str) -> str:
    return f'<w:r><w:delText xml:space="preserve">{text}</w:delText></w:r>'


def ins(content: str, cid: int = 101, author: str = LAWYER) -> str:
    return f'<w:ins w:id="{cid}" w:author="{author}" w:date="{DATE}">{content}</w:ins>'


def dele(content: str, cid: int = 102, author: str = LAWYER) -> str:
    return f'<w:del w:id="{cid}" w:author="{author}" w:date="{DATE}">{content}</w:del>'


def para(*content: str, ppr: str = "") -> str:
    return f"<w:p>{('<w:pPr>' + ppr + '</w:pPr>') if ppr else ''}{''.join(content)}</w:p>"


def anchored(cid: int, text: str) -> str:
    return (
        f'<w:commentRangeStart w:id="{cid}"/>{run(text)}<w:commentRangeEnd w:id="{cid}"/>'
        f'<w:r><w:commentReference w:id="{cid}"/></w:r>'
    )


def markers_only(cid: int) -> str:
    """Range end and reference of a reply that shares its parent's start."""
    return f'<w:r><w:commentReference w:id="{cid}"/></w:r>'


def comment(cid: int, author: str, para_id: str, text: str, initials: str = "FL") -> str:
    return (
        f'<w:comment w:id="{cid}" w:author="{author}" w:date="{DATE}" w:initials="{initials}">'
        f'<w:p w14:paraId="{para_id}"><w:r><w:annotationRef/></w:r>{run(text)}</w:p>'
        "</w:comment>"
    )


def comments_part(*comments: str) -> str:
    return DECL + f"<w:comments {NS}>{''.join(comments)}</w:comments>"


def extended_part(*entries: Sequence[Optional[str]]) -> str:
    """``(paraId, parentParaId_or_None, done)`` per entry."""
    body = ""
    for para_id, parent, done in entries:
        p = f' w15:paraIdParent="{parent}"' if parent else ""
        body += f'<w15:commentEx w15:paraId="{para_id}"{p} w15:done="{done}"/>'
    return DECL + f"<w15:commentsEx {NS}>{body}</w15:commentsEx>"


def ids_part(*pairs: Sequence[str]) -> str:
    body = "".join(
        f'<w16cid:commentId w16cid:paraId="{p}" w16cid:durableId="{d}"/>' for p, d in pairs
    )
    return DECL + f"<w16cid:commentsIds {NS}>{body}</w16cid:commentsIds>"


def extensible_part(*durables: str) -> str:
    body = "".join(
        f'<w16cex:commentExtensible w16cex:durableId="{d}" w16cex:dateUtc="{DATE}"/>'
        for d in durables
    )
    return DECL + f"<w16cex:commentsExtensible {NS}>{body}</w16cex:commentsExtensible>"


def document_part(*paragraphs: str, sect: str = "") -> str:
    return DECL + f"<w:document {NS}><w:body>{''.join(paragraphs)}{sect}</w:body></w:document>"


def story_part(root: str, *paragraphs: str) -> str:
    return DECL + f"<w:{root} {NS}>{''.join(paragraphs)}</w:{root}>"


def build(document: str, **parts: str) -> bytes:
    """A .docx from ``document`` (the document.xml text) plus optional parts,
    keyed by file name without ``word/`` and ``.xml`` (``comments``,
    ``commentsExtended``, ``header1``, ``footnotes``...)."""
    files: Dict[str, str] = {"word/document.xml": document}
    for key, xml in parts.items():
        files[f"word/{key}.xml"] = xml
    ct = DECL + (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(
            f'<Override PartName="/{n}" ContentType="{_CT[n]}"/>' for n in files if n in _CT
        )
        + "</Types>"
    )
    root_rels = DECL + (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/officeDocument" Target="word/document.xml"/></Relationships>'
    )
    doc_rels = DECL + (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="rId{i + 1}" Type="{_REL[n]}" Target="{n[len("word/"):]}"/>'
            for i, n in enumerate(n for n in files if n in _REL)
        )
        + "</Relationships>"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/_rels/document.xml.rels", doc_rels)
        for name, xml in files.items():
            zf.writestr(name, xml)
    return out.getvalue()


def part(docx: bytes, name: str) -> Optional[bytes]:
    with zipfile.ZipFile(io.BytesIO(docx)) as zf:
        return zf.read(name) if name in zf.namelist() else None


def inject(docx: bytes, edits: Dict[str, bytes]) -> bytes:
    """``docx`` with parts replaced or added (relationships not touched)."""
    with zipfile.ZipFile(io.BytesIO(docx)) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    parts.update(edits)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in parts.items():
            zf.writestr(name, body)
    return out.getvalue()
