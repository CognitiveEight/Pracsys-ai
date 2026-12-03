"""SIM-234: the draft review as Word comments, and their removal.

Fictional drafts only, built in-test with the real renderer, plus the
checked-in reference fixtures in ``tests/fixtures/ai_review_comments/``. No
network, model or GCS.
"""

from __future__ import annotations

import io
import json
import os
import zipfile

import pytest
from docx import Document
from loguru import logger
from lxml import etree

from app.processing import docx_review_comments as C
from app.processing.docx_generator import render_markdown_to_docx
from app.processing.docx_markdown import docx_to_draft_markdown
from app.processing.docx_review_state import AI_AUTHOR, scan_review_state
from app.processing.docx_track_changes import DEFAULT_AUTHOR, build_tracked_revision

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W15_NS = "http://schemas.microsoft.com/office/word/2012/wordml"
W16CID_NS = "http://schemas.microsoft.com/office/word/2016/wordml/cid"
W16CEX_NS = "http://schemas.microsoft.com/office/word/2018/wordml/cex"
FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ai_review_comments")


def W(tag):
    return f"{{{W_NS}}}{tag}"


def _docx(md):
    return render_markdown_to_docx(md, template_docx_bytes=None, title="Fictional Notice")


def _parts(data):
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return {n: zf.read(n) for n in zf.namelist()}


def _root(data, part="word/document.xml"):
    return etree.fromstring(_parts(data)[part])


def _comments(data):
    parts = _parts(data)
    if "word/comments.xml" not in parts:
        return []
    out = []
    for c in etree.fromstring(parts["word/comments.xml"]).iter(W("comment")):
        paras = ["".join(t.text or "" for t in p.iter(W("t"))) for p in c.iter(W("p"))]
        out.append({"id": c.get(W("id")), "author": c.get(W("author")), "paras": paras})
    return out


def _range_text(data, cid):
    """The body text between commentRangeStart and End of ``cid``."""
    root = _root(data)
    inside, text = False, []
    for el in root.iter():
        if el.tag == W("commentRangeStart") and el.get(W("id")) == cid:
            inside = True
        elif el.tag == W("commentRangeEnd") and el.get(W("id")) == cid:
            return "".join(text)
        elif inside and el.tag == W("t"):
            text.append(el.text or "")
    return None


def _item(title="Fictional gap", detail="Fictional detail.", *, severity="MEDIUM",
          anchor="", kind=C.ANCHOR_NONE):
    return C.CommentItem(severity, title, detail, anchor, kind)


def _plan(*items, summary=None):
    return C.CommentPlan(tuple(items), summary)


NOTICE_MD = """# LEGAL NOTICE

## Facts

1. My client supplied fictional widgets to you under invoice FW-0001.

2. You are called upon to pay the outstanding amount within fifteen days.

## Demand

The fictional rent of Rs 10,000 remains unpaid.
"""


# ---------------------------------------------------------------- anchoring


def test_exact_anchor_single_run():  # AC-1
    data = _docx(NOTICE_MD)
    res = C.add_review_comments(data, _plan(
        _item(anchor="fictional rent of Rs 10,000", kind=C.ANCHOR_QUOTE)), mark_placeholders=False)
    assert res.applied and res.placed == 1 and res.anchor_quote == 1
    (c,) = _comments(res.docx)
    assert c["author"] == AI_AUTHOR
    assert c["paras"] == ["MEDIUM: Fictional gap", "Fictional detail."]
    assert "fictional rent of Rs 10,000" in _range_text(res.docx, c["id"])


def test_anchor_across_runs_no_split():  # AC-2
    data = _docx("# NOTICE\n\nThe **fictional** amount is due today.\n")
    before_runs = [(r.text, r.bold) for p in Document(io.BytesIO(data)).paragraphs for r in p.runs]
    res = C.add_review_comments(data, _plan(
        _item(anchor="fictional amount", kind=C.ANCHOR_QUOTE)), mark_placeholders=False)
    assert res.applied and res.anchor_quote == 1
    cid = _comments(res.docx)[0]["id"]
    covered = _range_text(res.docx, cid)
    assert "fictional" in covered and "amount" in covered
    after_runs = [(r.text, r.bold) for p in Document(io.BytesIO(res.docx)).paragraphs
                  for r in p.runs if r.text]
    assert after_runs == [x for x in before_runs if x[0]]
    assert docx_to_draft_markdown(res.docx) == docx_to_draft_markdown(data)


def test_normalised_anchor():  # AC-3
    data = _docx("# NOTICE\n\nThe tenant's rent - for March  2026 is due.\n")
    res = C.add_review_comments(data, _plan(_item(
        anchor="**The tenant’s rent – for march  2026**", kind=C.ANCHOR_QUOTE)),
        mark_placeholders=False)
    assert res.anchor_quote == 1 and res.fallback == 0
    assert "rent" in _range_text(res.docx, _comments(res.docx)[0]["id"])


def test_first_occurrence_only():  # AC-4
    data = _docx("# NOTICE\n\nAlpha fictional clause one.\n\nBeta fictional clause.\n\n"
                 "Gamma fictional clause.\n")
    res = C.add_review_comments(data, _plan(
        _item(anchor="fictional clause", kind=C.ANCHOR_QUOTE)), mark_placeholders=False)
    root = _root(res.docx)
    starts = [p for p in root.iter(W("p")) if p.find(W("commentRangeStart")) is not None]
    assert len(starts) == 1
    assert "Alpha" in "".join(t.text for t in starts[0].iter(W("t")))


def test_fallback_first_paragraph():  # AC-5
    data = _docx(NOTICE_MD)
    res = C.add_review_comments(data, _plan(
        _item("A", anchor="text that is nowhere in the draft", kind=C.ANCHOR_QUOTE),
        _item("B"),
        _item("C", anchor="My", kind=C.ANCHOR_QUOTE),
    ), mark_placeholders=False)
    assert res.placed == 3 and res.fallback == 3
    first = next(p for p in _root(res.docx).iter(W("p"))
                 if "".join(t.text or "" for t in p.iter(W("t"))).strip())
    assert len(first.findall(W("commentRangeStart"))) == 3


def test_location_heading_anchor():  # AC-6
    data = _docx(NOTICE_MD)
    res = C.add_review_comments(data, _plan(
        _item(anchor="Demand", kind=C.ANCHOR_LOCATION)), mark_placeholders=False)
    assert res.anchor_location == 1
    assert _range_text(res.docx, _comments(res.docx)[0]["id"]).strip() == "Demand"


def test_table_cell_anchor():  # AC-7
    md = "# NOTICE\n\n| Item | Amount |\n| --- | --- |\n| Fictional principal | 50,000 |\n"
    data = _docx(md)
    res = C.add_review_comments(data, _plan(
        _item(anchor="Fictional principal", kind=C.ANCHOR_QUOTE)), mark_placeholders=False)
    assert res.anchor_quote == 1
    rs = next(_root(res.docx).iter(W("commentRangeStart")))
    anc = rs.getparent()
    assert anc.tag == W("p")
    while anc is not None and anc.tag != W("tc"):
        anc = anc.getparent()
    assert anc is not None
    Document(io.BytesIO(res.docx))  # opens


def test_placeholder_every_occurrence():  # AC-8
    md = ("# NOTICE\n\nTo <Noticee Name>, at <Noticee Address>.\n\nDear <Noticee Name>,\n\n"
          "Signed ____ on the day.\n\n| Item | Amount |\n| --- | --- |\n| Rent | 100 |\n"
          "| Total | <check total: 100> |\n")
    data = _docx(md)
    summary = _item("4 unfilled placeholder(s) in the draft", severity="HIGH")
    totals = _item("1 table total(s) do not add up", severity="HIGH",
                   anchor="<check total: 100>", kind=C.ANCHOR_MARKER)
    res = C.add_review_comments(data, _plan(totals, summary=summary))
    texts = [c["paras"][0] for c in _comments(res.docx)]
    assert texts.count("HIGH: Unfilled placeholder") == 4
    assert res.placeholders == 4
    assert "HIGH: 4 unfilled placeholder(s) in the draft" not in texts
    totals_c = next(c for c in _comments(res.docx) if "table total" in c["paras"][0])
    assert "check total" in _range_text(res.docx, totals_c["id"])
    assert res.anchor_marker == 1


def test_safety_limit_500():  # AC-9
    lines = [" ".join("<Field {}>".format(i * 6 + j) for j in range(6)) for i in range(100)]
    data = _docx("# NOTICE\n\n" + "\n\n".join(lines) + "\n")
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="WARNING")
    try:
        res = C.add_review_comments(data, _plan(
            _item("One"), _item("Two"), _item("Three"),
            summary=_item("600 unfilled placeholder(s)", severity="HIGH")))
    finally:
        logger.remove(sink)
    comments = _comments(res.docx)
    assert len(comments) == 500 and res.limit_hit
    texts = [c["paras"][0] for c in comments]
    assert texts.count("HIGH: Unfilled placeholder") == 496
    assert "HIGH: 600 unfilled placeholder(s)" in texts
    warn = [r["message"] for r in records if "limit_hit" in r["message"]]
    assert warn == ["draft_review_comments limit_hit placed=500 skipped=104"]


def test_deterministic_anchors():  # AC-10
    from app.langgraph import draft_review as R

    md = ("# LEGAL NOTICE\n\nTo <Noticee Name>.\n\nThe amount is due under Section 138 of the "
          "Negotiable Instruments Act, 1881.\n\nDated <Issuance Date>.\n")
    findings = [{"category": "missing_field"}, {"category": "citation"}]
    anchors = R.check_anchors(
        md, findings=findings,
        interactive_variables=[{"id": "issuance_date", "label": "Issuance Date", "required": True}],
        gathered_facts={}, unsupported_citations=["Section 138 of the Negotiable Instruments Act"])
    assert anchors == {"missing_field": "<Issuance Date>",
                       "citation": "Section 138 of the Negotiable Instruments Act"}
    review = {"suggestions": [
        {"id": "r1-1", "category": "missing_field", "severity": "high", "title": "Field",
         "detail": "d", "source": "check"},
        {"id": "r1-2", "category": "citation", "severity": "low", "title": "Cite",
         "detail": "d", "source": "check"},
    ]}
    plan = C.review_comment_items(review, {"r1-1": anchors["missing_field"],
                                           "r1-2": anchors["citation"]})
    res = C.add_review_comments(_docx(md), plan, mark_placeholders=False)
    by_title = {c["paras"][0]: c["id"] for c in _comments(res.docx)}
    assert _range_text(res.docx, by_title["HIGH: Field"]) == "<Issuance Date>"
    assert "Section 138" in _range_text(res.docx, by_title["LOW: Cite"])
    assert res.anchor_marker == 2


def test_tracked_file_markers():  # AC-11
    base_md = "# NOTICE\n\nThe old fictional sentence stays here.\n\nPay within ten days.\n"
    revised = "# NOTICE\n\nThe old fictional sentence stays here.\n\nPay within fifteen days.\n"
    tracked = build_tracked_revision(_docx(base_md), base_md, revised)
    assert tracked.docx is not None and tracked.has_changes
    before = scan_review_state(tracked.docx)
    res = C.add_review_comments(tracked.docx, _plan(
        _item("Ins", anchor="fifteen", kind=C.ANCHOR_QUOTE),
        _item("Del", anchor="ten days", kind=C.ANCHOR_QUOTE),
    ), mark_placeholders=False)
    root = _root(res.docx)
    for tag in ("commentRangeStart", "commentRangeEnd"):
        for el in root.iter(W(tag)):
            assert el.getparent().tag == W("p")
    for ref in root.iter(W("commentReference")):
        assert ref.getparent().getparent().tag == W("p")
    after = scan_review_state(res.docx)
    assert after.tracked_changes == before.tracked_changes
    # "ten days" only exists as deleted text: never matched.
    assert res.anchor_quote == 1 and res.fallback == 1


def test_appends_to_existing_comments():  # AC-12
    data = _docx(NOTICE_MD)
    parts = _parts(data)
    doc = parts["word/document.xml"].decode()
    doc = doc.replace("<w:body>", '<w:body><w:p><w:commentRangeStart w:id="40"/>'
                      '<w:r><w:t>Template line.</w:t></w:r><w:commentRangeEnd w:id="40"/>'
                      '<w:r><w:commentReference w:id="40"/></w:r></w:p>', 1)
    parts["word/document.xml"] = doc.encode()
    parts["word/comments.xml"] = (
        f'<w:comments xmlns:w="{W_NS}"><w:comment w:id="40" w:author="Fictional Template">'
        "<w:p><w:r><w:t>Template note</w:t></w:r></w:p></w:comment></w:comments>").encode()
    data = _rebuild(parts, with_comment_part=True)
    res = C.add_review_comments(data, _plan(_item()), mark_placeholders=False)
    comments = _comments(res.docx)
    assert comments[0]["author"] == "Fictional Template"
    assert [int(c["id"]) for c in comments[1:]] == [41]
    assert scan_review_state(res.docx).comments == 1


def _rebuild(parts, *, with_comment_part=False):
    if with_comment_part:
        ct = parts["[Content_Types].xml"].decode()
        if "/word/comments.xml" not in ct:
            ct = ct.replace("</Types>", '<Override PartName="/word/comments.xml" ContentType="'
                            + C.COMMENTS_CONTENT_TYPE + '"/></Types>')
        parts["[Content_Types].xml"] = ct.encode()
        rels = parts["word/_rels/document.xml.rels"].decode()
        if C.COMMENTS_REL_TYPE not in rels:
            rels = rels.replace("</Relationships>", '<Relationship Id="rIdFx1" Type="'
                                + C.COMMENTS_REL_TYPE + '" Target="comments.xml"/></Relationships>')
        parts["word/_rels/document.xml.rels"] = rels.encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, b in parts.items():
            zf.writestr(n, b)
    return out.getvalue()


def test_package_parts():  # AC-13
    data = _docx(NOTICE_MD)
    before = _parts(data)
    assert "word/comments.xml" not in before
    res = C.add_review_comments(data, _plan(_item()), mark_placeholders=False)
    after = _parts(res.docx)
    assert "word/comments.xml" in after
    assert b"/word/comments.xml" in after["[Content_Types].xml"]
    assert C.COMMENTS_REL_TYPE.encode() in after["word/_rels/document.xml.rels"]
    changed = {"word/document.xml", "word/comments.xml", "[Content_Types].xml",
               "word/_rels/document.xml.rels"}
    for name, blob in before.items():
        if name not in changed:
            assert after[name] == blob, name


def test_output_valid_and_text_unchanged():  # AC-14 (compare_markdown: SIM-229 branch)
    md = NOTICE_MD + "\nTo <Noticee Name>.\n"
    data = _docx(md)
    res = C.add_review_comments(data, _plan(
        _item(anchor="fictional widgets", kind=C.ANCHOR_QUOTE), _item("Other")))
    state = scan_review_state(res.docx)
    assert state.ai_comments == res.placed == 3 and state.comments == 0
    assert state.tracked_changes == 0 and not state.has_open_changes
    assert docx_to_draft_markdown(res.docx) == docx_to_draft_markdown(data)
    Document(io.BytesIO(res.docx))


def test_illegal_chars_removed():  # AC-15
    data = _docx(NOTICE_MD)
    res = C.add_review_comments(data, _plan(
        _item("Bad\x00title\x0b", "Detail\x1f with ￾ chars")), mark_placeholders=False)
    assert res.applied
    (c,) = _comments(res.docx)
    assert c["paras"] == ["MEDIUM: Badtitle", "Detail with  chars"]
    Document(io.BytesIO(res.docx))


def test_failure_returns_original(monkeypatch):  # AC-16
    data = _docx(NOTICE_MD)

    real = C.scan_review_state
    calls = []

    def _lying_scan(b, **kw):
        calls.append(1)
        state = real(b, **kw)
        if len(calls) == 2:  # the self-check
            from dataclasses import replace
            return replace(state, ai_comments=0)
        return state

    monkeypatch.setattr(C, "scan_review_state", _lying_scan)
    res = C.add_review_comments(data, _plan(_item()), mark_placeholders=False)
    assert res.docx == data and not res.applied and res.reason == C.REASON_VERIFY

    def _boom(*_a, **_kw):
        raise RuntimeError("fictional failure")

    monkeypatch.setattr(C, "_paragraphs", _boom)
    res = C.add_review_comments(data, _plan(_item()), mark_placeholders=False)
    assert res.docx == data and not res.applied and res.reason == C.REASON_ERROR
    assert C.add_review_comments(b"not a docx", _plan(_item())).reason == C.REASON_ERROR


def test_shared_author_no_apply_text():  # AC-17
    review = {"suggestions": [{
        "id": "r3-1", "category": "legal_requisite", "severity": "high", "title": "Fictional",
        "detail": "Fictional detail.", "source": "ai",
        "applyInstruction": "Revise the draft to FICTIONAL-APPLY-TEXT.",
    }]}
    res = C.add_review_comments(_docx(NOTICE_MD), C.review_comment_items(review, {}))
    assert all(c["author"] == DEFAULT_AUTHOR == AI_AUTHOR for c in _comments(res.docx))
    for blob in _parts(res.docx).values():
        assert b"FICTIONAL-APPLY-TEXT" not in blob


def test_non_english_review_items():  # AC-52
    md = "# नोटिस\n\nप्रिय <Noticee Name>,\n"
    review = {"suggestions": [{
        "id": "r1-1", "category": "placeholder", "severity": "high",
        "title": "1 unfilled placeholder(s) in the draft", "detail": "d", "source": "check",
    }]}
    res = C.add_review_comments(_docx(md), C.review_comment_items(review, {}))
    texts = [c["paras"][0] for c in _comments(res.docx)]
    assert texts == ["HIGH: Unfilled placeholder"]
    assert res.anchor_quote == 0


def test_log_lines_counts_only():  # AC-54 (module part)
    lines = " ".join("<Fictional Secret {}>".format(i) for i in range(30))
    records = []
    sink = logger.add(lambda m: records.append(m.record["message"]), level="DEBUG")
    try:
        C.add_review_comments(_docx("# N\n\n" + lines + "\n"), _plan(
            _item("SecretTitleFx", "SecretDetailFx"), summary=_item("SumFx")), max_comments=5)
        C.strip_ai_review_comments(_docx(NOTICE_MD))
    finally:
        logger.remove(sink)
    for msg in records:
        for secret in ("Fictional Secret", "SecretTitleFx", "SecretDetailFx", "SumFx", AI_AUTHOR):
            assert secret not in msg


# ---------------------------------------------------------------- strip


def test_strip_round_trip():  # AC-23
    data = _docx(NOTICE_MD + "\nTo <Noticee Name>.\n")
    added = C.add_review_comments(data, _plan(
        _item(anchor="fictional widgets", kind=C.ANCHOR_QUOTE), _item("Other")))
    assert added.placed == 3
    res = C.strip_ai_review_comments(added.docx)
    assert res.outcome == C.STRIP_OK and res.removed == 3
    root = _root(res.docx)
    for tag in ("commentRangeStart", "commentRangeEnd", "commentReference"):
        assert next(root.iter(W(tag)), None) is None
    assert _comments(res.docx) == []
    assert docx_to_draft_markdown(res.docx) == docx_to_draft_markdown(data)
    # The fixture with every extended part: entries gone too.
    with open(os.path.join(FIXTURES, "ai_only.docx"), "rb") as fh:
        fx = C.strip_ai_review_comments(fh.read())
    summary = _describe(fx.docx)
    assert summary["commentsExtended"] == [] and summary["commentsIds"] == []
    assert summary["commentsExtensible"] == []


def test_strip_keeps_lawyer_text_and_tracked_changes():  # AC-24
    with open(os.path.join(FIXTURES, "ai_with_lawyer_reply.docx"), "rb") as fh:
        data = fh.read()
    res = C.strip_ai_review_comments(data)
    assert res.outcome == C.STRIP_OK and res.kept_replies == 1
    s = _describe(res.docx)
    assert ["2", "Fictional Lawyer"] in s["comments"] and ["3", "Fictional Lawyer"] in s["comments"]
    assert ["10000002", None] in s["commentsExtended"]  # unlinked
    assert "2" in s["rangeStart"]  # still anchored (re-pointed)
    assert _range_text(res.docx, "2") == "The fictional rent of Rs 10,000 is unpaid."
    with open(os.path.join(FIXTURES, "ai_with_tracked_changes.docx"), "rb") as fh:
        tracked = fh.read()
    res = C.strip_ai_review_comments(tracked)
    assert scan_review_state(res.docx).tracked_changes == 2
    Document(io.BytesIO(res.docx))


def _describe(data):
    parts = _parts(data)
    doc = etree.fromstring(parts["word/document.xml"])

    def ids(tag):
        return [el.get(W("id")) for el in doc.iter(W(tag))]

    def opt(name):
        return etree.fromstring(parts[name]) if name in parts else None

    ext, cid, cex = (opt("word/commentsExtended.xml"), opt("word/commentsIds.xml"),
                     opt("word/commentsExtensible.xml"))
    return {
        "comments": [[c["id"], c["author"]] for c in _comments(data)],
        "rangeStart": ids("commentRangeStart"),
        "rangeEnd": ids("commentRangeEnd"),
        "reference": ids("commentReference"),
        "commentsExtended": [
            [e.get(f"{{{W15_NS}}}paraId"), e.get(f"{{{W15_NS}}}paraIdParent")]
            for e in (ext.iter(f"{{{W15_NS}}}commentEx") if ext is not None else [])],
        "commentsIds": [e.get(f"{{{W16CID_NS}}}paraId")
                        for e in (cid.iter(f"{{{W16CID_NS}}}commentId") if cid is not None else [])],
        "commentsExtensible": [
            e.get(f"{{{W16CEX_NS}}}durableId")
            for e in (cex.iter(f"{{{W16CEX_NS}}}commentExtensible") if cex is not None else [])],
        "tracked_changes": scan_review_state(data).tracked_changes,
    }


@pytest.mark.parametrize("name", [
    "ai_only", "ai_with_lawyer_reply", "ai_with_tracked_changes", "near_miss_author"])
def test_reference_fixtures(name):  # AC-25
    with open(os.path.join(FIXTURES, f"{name}.docx"), "rb") as fh:
        data = fh.read()
    with open(os.path.join(FIXTURES, f"{name}.expected.json"), encoding="utf-8") as fh:
        expected = json.load(fh)
    res = C.strip_ai_review_comments(data)
    assert res.outcome == C.STRIP_OK
    assert res.removed == expected["removed"] and res.kept_replies == expected["kept_replies"]
    got = _describe(res.docx)
    for key in ("comments", "rangeStart", "rangeEnd", "reference", "commentsExtended",
                "commentsIds", "commentsExtensible", "tracked_changes"):
        assert got[key] == expected[key], key
    assert docx_to_draft_markdown(res.docx) == docx_to_draft_markdown(data)


def test_fixtures_are_current():
    """The checked-in files are what the builder makes (no silent drift)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "build_fixtures", os.path.join(FIXTURES, "build_fixtures.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for name, parts in mod.fixtures().items():
        with open(os.path.join(FIXTURES, f"{name}.docx"), "rb") as fh:
            assert fh.read() == mod.build(name, parts), name


def test_strip_none_and_failure():
    data = _docx(NOTICE_MD)
    res = C.strip_ai_review_comments(data)
    assert res.outcome == C.STRIP_NONE and res.docx == data and res.removed == 0
    bad = C.strip_ai_review_comments(b"not a docx")
    assert bad.outcome == C.STRIP_FAILED and bad.docx is None


def test_review_comment_items_mapping():
    review = {"suggestions": [
        {"id": "r1-1", "category": "placeholder", "severity": "high", "title": "P",
         "detail": "d", "source": "check"},
        {"id": "r1-2", "category": "legal_requisite", "severity": "medium", "title": "Q",
         "detail": "d", "source": "ai"},
        {"id": "r1-3", "category": "formatting", "severity": "low", "title": "L",
         "detail": "d", "source": "ai", "location": "Demand"},
        {"id": "r1-4", "category": "standard_part", "severity": "medium", "title": "S",
         "detail": "d", "source": "check"},
    ]}
    plan = C.review_comment_items(review, {"r1-2": "fictional widgets"})
    assert plan.placeholder_summary.title == "P"
    assert [(i.title, i.anchor_kind) for i in plan.items] == [
        ("Q", C.ANCHOR_QUOTE), ("L", C.ANCHOR_LOCATION), ("S", C.ANCHOR_NONE)]


# ---------------------------------------------------------------- SIM-239 fact comments


FACT_MD = """# LEGAL NOTICE

1. The goods were delivered on 04.05.2025 against Rs. 7,777 promised earlier.

2. Rs. 7,777 is demanded again in this notice.
"""


def _para_text_of_comment(data, cid):
    root = _root(data)
    for p in root.iter(W("p")):
        if any(el.get(W("id")) == cid for el in p.iter(W("commentRangeStart"))):
            return "".join(t.text or "" for t in p.iter(W("t")))
    return None


def test_fact_comments():  # AC-44
    from app.rag.draft_sources import fact_comment_items

    md = FACT_MD
    second = md.rindex("Rs. 7,777")
    entries = [
        {"kind": "date", "text": "04.05.2025", "start": md.index("04.05.2025"),
         "status": "found",
         "source": {"annexure": 2, "fileName": "fictional-challan.pdf", "page": 4,
                    "quote": "Fictional verbatim quote that stays out of the file."}},
        {"kind": "amount", "text": "Rs. 7,777", "start": second, "status": "not_found"},
    ]
    facts = fact_comment_items(md, entries)
    assert [f[1] for f in facts] == [1, 0]  # the flagged one is the second occurrence
    plan = C.review_comment_items({"suggestions": []}, {}, facts)
    res = C.add_review_comments(_docx(md), plan)
    assert res.applied and res.facts == 2 and res.facts_unplaced == 0
    comments = {c["paras"][0]: c for c in _comments(res.docx)}
    flagged = comments["MEDIUM: Not found in the case documents"]
    sourced = comments["Source: Annexure 2 — fictional-challan.pdf, page 4"]
    assert flagged["author"] == sourced["author"] == AI_AUTHOR
    assert _range_text(res.docx, flagged["id"]) == "Rs. 7,777"
    assert "demanded again" in _para_text_of_comment(res.docx, flagged["id"])
    assert _range_text(res.docx, sourced["id"]) == "04.05.2025"
    blob = b"".join(_parts(res.docx).values())
    assert b"Fictional verbatim quote" not in blob


def test_fact_occurrence_missing_is_not_placed():
    plan = C.review_comment_items(None, None, [("Rs. 7,777", 5, "MEDIUM: Not found")])
    res = C.add_review_comments(_docx(FACT_MD), plan)
    assert not res.applied and res.reason == C.REASON_NOTHING


def test_fact_comments_share_limit():  # AC-45
    fields = " ".join("<Field {}>".format(i) for i in range(498))
    md = "# NOTICE\n\n{}\n\nOn 01.02.2025, 02.02.2025, 03.02.2025, 04.02.2025 and 05.02.2025.\n".format(
        fields)
    facts = [("04.02.2025", 0, "MEDIUM: Not found in the case documents"),
             ("05.02.2025", 0, "MEDIUM: Not found in the case documents"),
             ("01.02.2025", 0, "Source: Annexure 1 — fictional.pdf, page 1"),
             ("02.02.2025", 0, "Source: Annexure 1 — fictional.pdf, page 2"),
             ("03.02.2025", 0, "Source: Annexure 1 — fictional.pdf, page 3")]
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="WARNING")
    try:
        res = C.add_review_comments(_docx(md), C.review_comment_items(None, None, facts))
    finally:
        logger.remove(sink)
    texts = [c["paras"][0] for c in _comments(res.docx)]
    assert len(texts) == 500 and res.placeholders == 498
    assert texts.count("HIGH: Unfilled placeholder") == 498
    assert texts.count("MEDIUM: Not found in the case documents") == 2
    assert not any(t.startswith("Source:") for t in texts)
    assert res.facts == 2 and res.limit_hit and res.skipped == 3
    warn = [r["message"] for r in records if "limit_hit" in r["message"]]
    assert warn == ["draft_review_comments limit_hit placed=500 skipped=3"]


def test_no_facts_plan_unchanged():
    """SIM-234 behaviour is untouched when no fact items are given."""
    data = _docx(NOTICE_MD)
    plan = _plan(_item("One"))
    assert C.review_comment_items({"suggestions": []}).facts == ()
    a = C.add_review_comments(data, plan)
    b = C.add_review_comments(data, C.CommentPlan(plan.items, plan.placeholder_summary, ()))
    assert (a.placed, a.suggestions, a.placeholders, a.fallback) == (
        b.placed, b.suggestions, b.placeholders, b.fallback)
    assert a.facts == 0 and a.facts_unplaced == 0


async def _hook_turn(monkeypatch, *, fact_comments: bool):
    from app.core.config import settings
    from app.rag.attribution import Attributor
    from tests.test_draft_review import _HookExport, _render, _state
    from tests.test_draft_sources_hook import EVIDENCE, FACT_MD as HOOK_MD, _Agent

    import app.rag.attribution as A
    from app.ai.gemini_client import gemini_client

    async def _review_model(prompt="", *_a, **kw):
        return json.dumps({"suggestions": []})

    async def _for(_ws):
        return Attributor(EVIDENCE, {"invoice_doc": 1}, {"invoice_doc": "invoice.pdf"})

    for name, value in (("draft_review_enabled", True), ("draft_review_ai_enabled", True),
                        ("draft_review_docx_comments_enabled", True),
                        ("draft_sources_enabled", True), ("draft_sources_timeout_seconds", 5.0),
                        ("draft_sources_docx_comments_enabled", fact_comments),
                        ("draft_totals_fix", False),
                        ("draft_revisions_as_tracked_changes", False)):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(gemini_client, "generate", _review_model)
    monkeypatch.setattr(A, "attributor_for", _for)
    _Agent(monkeypatch, render_md=HOOK_MD)
    export = _HookExport()
    from app.langgraph.drafting_agent import drafting_agent

    monkeypatch.setattr(drafting_agent, "_export_draft_docx", export)
    state = await _render(_state())
    return state, _comments(export.uploaded[-1])


async def test_fact_comments_in_delivered_file(monkeypatch):
    state, comments = await _hook_turn(monkeypatch, fact_comments=True)
    texts = [c["paras"][0] for c in comments]
    assert texts.count("MEDIUM: Not found in the case documents") == 2
    assert sum(t.startswith("Source: Annexure 1 — invoice.pdf, page 2") for t in texts) == 2
    assert state["last_draft_review"].get("inDocument") is True


async def test_fact_comments_flag_off(monkeypatch):  # AC-46
    state, comments = await _hook_turn(monkeypatch, fact_comments=False)
    texts = [c["paras"][0] for c in comments]
    assert not any("Not found in the case documents" in t or t.startswith("Source:")
                   for t in texts)
    assert len(state["last_draft_sources"]["items"]) == 4
