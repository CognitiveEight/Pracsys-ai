"""SIM-245: every pending tracked change in the revision base is accepted.

Pure file tests on fictional .docx files built from raw XML
(``tests/pending_changes_docx.py``). No network, model or storage.
"""

from lxml import etree

from app.processing.docx_accept_changes import (
    ACCEPT_FAILED,
    ACCEPT_NONE,
    ACCEPT_OK,
    accept_tracked_changes,
)
from app.processing.docx_review_state import scan_review_state
from app.processing.docx_track_changes import _para_text
from tests import pending_changes_docx as F

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def W(tag):
    return f"{{{W_NS}}}{tag}"


def _texts(docx, name="word/document.xml"):
    root = etree.fromstring(F.part(docx, name))
    return [_para_text(p) for p in root.iter(W("p"))]


def _tags(docx, name="word/document.xml"):
    root = etree.fromstring(F.part(docx, name))
    return {etree.QName(el).localname for el in root.iter() if isinstance(el.tag, str)}


def _accept(docx):
    res = accept_tracked_changes(docx)
    assert res.outcome == ACCEPT_OK, res.outcome
    state = scan_review_state(res.docx)
    assert state.readable and state.tracked_changes == 0
    return res


def test_insertion_is_kept_and_unwrapped():
    doc = F.document_part(F.para(F.run("Pay "), F.ins(F.run("the full amount ")), F.run("now.")))
    res = _accept(F.build(doc))
    assert _texts(res.docx) == ["Pay the full amount now."]
    assert "ins" not in _tags(res.docx)
    assert res.accepted == 1


def test_deletion_is_removed():
    doc = F.document_part(F.para(F.run("Pay "), F.dele(F.del_run("only half ")), F.run("now.")))
    res = _accept(F.build(doc))
    assert _texts(res.docx) == ["Pay now."]
    assert not {"del", "delText"} & _tags(res.docx)


def test_move_from_removed_and_move_to_kept():
    doc = F.document_part(
        F.para(
            '<w:moveFromRangeStart w:id="1" w:name="move1"/>',
            '<w:moveFrom w:id="2" w:author="Fictional Lawyer" w:date="2026-12-01T10:00:00Z">',
            F.del_run("Moved clause. "),
            "</w:moveFrom>",
            '<w:moveFromRangeEnd w:id="1"/>',
            F.run("Opening line."),
        ),
        F.para(
            '<w:moveToRangeStart w:id="3" w:name="move1"/>',
            '<w:moveTo w:id="4" w:author="Fictional Lawyer" w:date="2026-12-01T10:00:00Z">',
            F.run("Moved clause."),
            "</w:moveTo>",
            '<w:moveToRangeEnd w:id="3"/>',
        ),
    )
    res = _accept(F.build(doc))
    assert _texts(res.docx) == ["Opening line.", "Moved clause."]
    assert not {"moveFrom", "moveTo", "moveFromRangeStart", "moveToRangeEnd"} & _tags(res.docx)


def test_property_changes_are_dropped_and_current_formatting_stays():
    rpr_change = (
        '<w:r><w:rPr><w:b/><w:rPrChange w:id="5" w:author="Fictional Lawyer" '
        'w:date="2026-12-01T10:00:00Z"><w:rPr/></w:rPrChange></w:rPr>'
        '<w:t>Bold now.</w:t></w:r>'
    )
    ppr = (
        '<w:jc w:val="center"/><w:pPrChange w:id="6" w:author="Fictional Lawyer" '
        'w:date="2026-12-01T10:00:00Z"><w:pPr/></w:pPrChange>'
    )
    doc = F.document_part(F.para(rpr_change, ppr=ppr))
    res = _accept(F.build(doc))
    assert res.accepted == 2
    tags = _tags(res.docx)
    assert "rPrChange" not in tags and "pPrChange" not in tags
    assert "b" in tags and "jc" in tags  # the current formatting stays
    assert _texts(res.docx) == ["Bold now."]


def test_deleted_paragraph_mark_merges_into_the_next_paragraph():
    mark_del = '<w:rPr><w:del w:id="7" w:author="Fictional Lawyer" w:date="2026-12-01T10:00:00Z"/></w:rPr>'
    doc = F.document_part(
        F.para(F.run("First half "), ppr=mark_del),
        F.para(F.run("second half."), ppr='<w:jc w:val="both"/>'),
    )
    res = _accept(F.build(doc))
    assert _texts(res.docx) == ["First half second half."]


def test_fully_deleted_paragraph_disappears():
    mark_del = '<w:rPr><w:del w:id="8" w:author="Fictional Lawyer" w:date="2026-12-01T10:00:00Z"/></w:rPr>'
    doc = F.document_part(
        F.para(F.run("Keep one.")),
        F.para(F.dele(F.del_run("Drop this paragraph.")), ppr=mark_del),
        F.para(F.run("Keep two.")),
    )
    res = _accept(F.build(doc))
    assert _texts(res.docx) == ["Keep one.", "Keep two."]


def test_inserted_paragraph_mark_record_is_dropped():
    mark_ins = '<w:rPr><w:ins w:id="9" w:author="Fictional Lawyer" w:date="2026-12-01T10:00:00Z"/></w:rPr>'
    doc = F.document_part(F.para(F.ins(F.run("A new paragraph.")), ppr=mark_ins))
    res = _accept(F.build(doc))
    assert _texts(res.docx) == ["A new paragraph."]
    assert res.accepted == 2


def test_deleted_table_row_and_cell_records():
    row_del = '<w:trPr><w:del w:id="10" w:author="Fictional Lawyer" w:date="2026-12-01T10:00:00Z"/></w:trPr>'
    row_ins = '<w:trPr><w:ins w:id="11" w:author="Fictional Lawyer" w:date="2026-12-01T10:00:00Z"/></w:trPr>'
    cell = "<w:tc>{}<w:p>{}</w:p></w:tc>"
    table = (
        "<w:tbl><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>"
        f"<w:tr>{cell.format('', F.run('Item'))}{cell.format('', F.run('Amount'))}</w:tr>"
        f"<w:tr>{row_del}{cell.format('', F.dele(F.del_run('Old row')))}"
        f"{cell.format('', F.dele(F.del_run('1,000')))}</w:tr>"
        f"<w:tr>{row_ins}{cell.format('', F.ins(F.run('New row')))}"
        f"{cell.format('', F.ins(F.run('2,000')))}</w:tr>"
        "</w:tbl>"
    )
    res = _accept(F.build(F.document_part(table, F.para(F.run("After.")))))
    root = etree.fromstring(F.part(res.docx, "word/document.xml"))
    rows = root.findall(f".//{W('tr')}")
    assert len(rows) == 2
    assert _texts(res.docx) == ["Item", "Amount", "New row", "2,000", "After."]


def test_headers_footers_footnotes_and_endnotes_are_accepted():
    doc = F.document_part(F.para(F.run("Body text.")))
    pend = F.para(F.run("Kept "), F.ins(F.run("added ")), F.dele(F.del_run("removed ")), F.run("end."))
    res = _accept(F.build(
        doc,
        header1=F.story_part("hdr", pend),
        footer1=F.story_part("ftr", pend),
        footnotes=F.story_part("footnotes", f'<w:footnote w:id="1">{pend}</w:footnote>'),
        endnotes=F.story_part("endnotes", f'<w:endnote w:id="1">{pend}</w:endnote>'),
    ))
    assert res.accepted == 8
    for name in ("word/header1.xml", "word/footer1.xml", "word/footnotes.xml", "word/endnotes.xml"):
        assert _texts(res.docx, name) == ["Kept added end."], name


def test_comment_markers_inside_deleted_text_are_kept():
    inner = (
        '<w:commentRangeStart w:id="1"/>' + F.del_run("struck words") + '<w:commentRangeEnd w:id="1"/>'
        '<w:r><w:commentReference w:id="1"/></w:r>'
    )
    doc = F.document_part(F.para(F.run("Before "), F.dele(inner), F.run("after.")))
    data = F.build(doc, comments=F.comments_part(F.comment(1, F.LAWYER, "0C000001", "Why?")))
    res = _accept(data)
    root = etree.fromstring(F.part(res.docx, "word/document.xml"))
    assert len(list(root.iter(W("commentRangeStart")))) == 1
    assert len(list(root.iter(W("commentReference")))) == 1
    state = scan_review_state(res.docx)
    assert state.comments == 1
    # Comments themselves are byte-identical.
    assert F.part(res.docx, "word/comments.xml") == F.part(data, "word/comments.xml")


def test_other_parts_are_copied_byte_for_byte():
    doc = F.document_part(F.para(F.ins(F.run("Added."))))
    data = F.build(doc, header1=F.story_part("hdr", F.para(F.run("Letterhead"))))
    res = _accept(data)
    assert F.part(res.docx, "word/header1.xml") == F.part(data, "word/header1.xml")
    assert F.part(res.docx, "[Content_Types].xml") == F.part(data, "[Content_Types].xml")


def test_clean_file_is_returned_unchanged():
    data = F.build(F.document_part(F.para(F.run("Nothing pending."))))
    res = accept_tracked_changes(data)
    assert res.outcome == ACCEPT_NONE and res.docx == data and res.accepted == 0


def test_unreadable_file_fails_without_raising():
    res = accept_tracked_changes(b"not a word file")
    assert res.outcome == ACCEPT_FAILED and res.docx is None


def test_self_check_failure_returns_failed(monkeypatch):
    import app.processing.docx_accept_changes as M

    monkeypatch.setattr(M, "_accept_part", lambda root: None)  # accepts nothing
    data = F.build(F.document_part(F.para(F.ins(F.run("Added.")))))
    res = accept_tracked_changes(data)
    assert res.outcome == ACCEPT_FAILED and res.docx is None


def test_ai_tracked_changes_are_accepted_too():
    # The AI's own earlier suggestions (SIM-220) are pending changes like any.
    doc = F.document_part(F.para(F.ins(F.run("AI words."), author=F.AI)))
    res = _accept(F.build(doc))
    assert _texts(res.docx) == ["AI words."]
