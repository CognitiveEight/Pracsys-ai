"""SIM-245: the lawyer's comments are carried into the revised file.

Pure file tests on fictional .docx files built from raw XML
(``tests/pending_changes_docx.py``). No network, model or storage.
"""

from lxml import etree

from app.processing.docx_lawyer_comments import (
    CARRY_FAILED,
    CARRY_NONE,
    CARRY_OK,
    carry_lawyer_comments,
)
from app.processing.docx_review_state import scan_review_state
from app.processing.docx_track_changes import _para_text
from tests import pending_changes_docx as F

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
CID = "http://schemas.microsoft.com/office/word/2016/wordml/cid"
CEX = "http://schemas.microsoft.com/office/word/2018/wordml/cex"


def W(tag):
    return f"{{{W_NS}}}{tag}"


INTEREST = "interest at eighteen percent per annum"
DEMAND = "Pay the amount within fifteen days."


def _root(docx, name):
    data = F.part(docx, name)
    return etree.fromstring(data) if data is not None else None


def _comments(docx):
    root = _root(docx, "word/comments.xml")
    return [] if root is None else list(root.iter(W("comment")))


def _by_author(docx, author):
    return [c for c in _comments(docx) if c.get(W("author")) == author]


def _range_paragraph_text(docx, cid):
    """The text of the paragraph holding comment ``cid``'s range start, and
    the visible text inside its range."""
    root = _root(docx, "word/document.xml")
    for p in root.iter(W("p")):
        starts = [el for el in p.iter(W("commentRangeStart")) if el.get(W("id")) == cid]
        if starts:
            inside, on = [], False
            for el in p.iter():
                if el.tag == W("commentRangeStart") and el.get(W("id")) == cid:
                    on = True
                elif el.tag == W("commentRangeEnd") and el.get(W("id")) == cid:
                    on = False
                elif on and el.tag == W("t"):
                    inside.append(el.text or "")
            return _para_text(p), "".join(inside)
    return None, None


def _has_reference(docx, cid):
    root = _root(docx, "word/document.xml")
    return any(el.get(W("id")) == cid for el in root.iter(W("commentReference")))


def _lawyer_base():
    """A base with two lawyer comments, a reply thread, an AI comment and all
    three extended parts."""
    doc = F.document_part(
        F.para(F.run("LEGAL NOTICE")),
        F.para(F.run("The noticee owes "), F.anchored(1, INTEREST), F.run(" on the sum.")),
        F.para(F.anchored(2, DEMAND), F.markers_only(3)),
        F.para(F.anchored(4, "Fictional AI anchor text")),
    )
    return F.build(
        doc,
        comments=F.comments_part(
            F.comment(1, F.LAWYER, "0C000001", "Is this rate in the agreement?"),
            F.comment(2, F.LAWYER, "0C000002", "Shorten to seven days?", initials="FL"),
            F.comment(3, F.COLLEAGUE, "0C000003", "Client prefers fifteen.", initials="FC"),
            F.comment(4, F.AI, "0C000004", "MEDIUM: Fictional AI review comment"),
        ),
        commentsExtended=F.extended_part(
            ("0C000001", None, "0"), ("0C000002", None, "1"),
            ("0C000003", "0C000002", "0"), ("0C000004", None, "0"),
        ),
        commentsIds=F.ids_part(
            ("0C000001", "1A000001"), ("0C000002", "1A000002"),
            ("0C000003", "1A000003"), ("0C000004", "1A000004"),
        ),
        commentsExtensible=F.extensible_part("1A000001", "1A000002", "1A000003", "1A000004"),
    )


def _clean_target(*paragraphs):
    return F.build(F.document_part(*paragraphs))


# ----------------------------------------------------------- clean rebuild


def test_clean_target_gets_every_lawyer_comment_on_its_text():
    target = _clean_target(
        F.para(F.run("LEGAL NOTICE")),
        F.para(F.run("The noticee owes interest at eighteen percent per annum on the sum.")),
        F.para(F.run(DEMAND)),
    )
    res = carry_lawyer_comments(_lawyer_base(), target)
    assert res.outcome == CARRY_OK
    assert (res.comments, res.added, res.replies) == (3, 3, 1)
    assert res.reanchored == 2 and res.with_thread == 1 and res.fallback == 0
    state = scan_review_state(res.docx)
    assert state.comments == 3 and state.ai_comments == 0 and state.tracked_changes == 0

    ids = {c.get(W("author")) + ":" + "".join(t.text for t in c.iter(W("t"))): c.get(W("id"))
           for c in _comments(res.docx)}
    rate = ids[f"{F.LAWYER}:Is this rate in the agreement?"]
    para, inside = _range_paragraph_text(res.docx, rate)
    assert inside == "The noticee owes interest at eighteen percent per annum on the sum."
    shorten = ids[f"{F.LAWYER}:Shorten to seven days?"]
    reply = ids[f"{F.COLLEAGUE}:Client prefers fifteen."]
    assert _range_paragraph_text(res.docx, shorten)[0] == DEMAND
    assert _range_paragraph_text(res.docx, reply)[0] == DEMAND  # the thread stays together
    for cid in (rate, shorten, reply):
        assert _has_reference(res.docx, cid)


def test_author_date_initials_and_text_are_kept():
    target = _clean_target(F.para(F.run(DEMAND)))
    res = carry_lawyer_comments(_lawyer_base(), target)
    reply = _by_author(res.docx, F.COLLEAGUE)[0]
    assert reply.get(W("date")) == F.DATE
    assert reply.get(W("initials")) == "FC"
    assert "".join(t.text for t in reply.iter(W("t"))) == "Client prefers fifteen."
    assert reply.find(W("p")).find(W("r")).find(W("annotationRef")) is not None


def test_reply_threading_and_extended_parts_are_carried():
    target = _clean_target(F.para(F.run(DEMAND)))
    res = carry_lawyer_comments(_lawyer_base(), target)
    ext = _root(res.docx, "word/commentsExtended.xml")
    entries = {e.get(f"{{{W15}}}paraId"): e for e in ext.iter(f"{{{W15}}}commentEx")}
    assert set(entries) == {"0C000001", "0C000002", "0C000003"}  # no AI entry
    assert entries["0C000003"].get(f"{{{W15}}}paraIdParent") == "0C000002"
    assert entries["0C000002"].get(f"{{{W15}}}done") == "1"  # resolved state kept
    ids = _root(res.docx, "word/commentsIds.xml")
    assert {e.get(f"{{{CID}}}durableId") for e in ids.iter(f"{{{CID}}}commentId")} == {
        "1A000001", "1A000002", "1A000003"}
    cex = _root(res.docx, "word/commentsExtensible.xml")
    assert {e.get(f"{{{CEX}}}durableId") for e in cex.iter(f"{{{CEX}}}commentExtensible")} == {
        "1A000001", "1A000002", "1A000003"}
    ct = F.part(res.docx, "[Content_Types].xml").decode()
    rels = F.part(res.docx, "word/_rels/document.xml.rels").decode()
    for name in ("comments", "commentsExtended", "commentsIds", "commentsExtensible"):
        assert f"/word/{name}.xml" in ct
        assert f'Target="{name}.xml"' in rels


def test_ai_comments_are_never_carried():
    target = _clean_target(F.para(F.run("Fictional AI anchor text and more.")))
    res = carry_lawyer_comments(_lawyer_base(), target)
    assert _by_author(res.docx, F.AI) == []
    assert scan_review_state(res.docx).ai_comments == 0


def test_normalised_match_when_the_exact_text_differs():
    # The target has straight quotes and single spaces where the base had
    # curly quotes and a double space.
    base = F.build(
        F.document_part(F.para(F.anchored(1, "the “fictional  goods” were delivered"))),
        comments=F.comments_part(F.comment(1, F.LAWYER, "0C000001", "Which goods?")),
    )
    target = _clean_target(
        F.para(F.run("Heading")),
        F.para(F.run('We say that the "fictional goods" were delivered late.')),
    )
    res = carry_lawyer_comments(base, target)
    assert res.outcome == CARRY_OK and res.reanchored == 1
    cid = _comments(res.docx)[0].get(W("id"))
    assert _range_paragraph_text(res.docx, cid)[0].startswith("We say that")


def test_text_gone_falls_back_to_the_first_non_empty_body_paragraph():
    base = F.build(
        F.document_part(F.para(F.anchored(1, "a sentence the revision removed"))),
        comments=F.comments_part(F.comment(1, F.LAWYER, "0C000001", "Keep this?")),
    )
    target = _clean_target(F.para(), F.para(F.run("REPLY TO NOTICE")), F.para(F.run("Body.")))
    res = carry_lawyer_comments(base, target)
    assert res.outcome == CARRY_OK and res.fallback == 1 and res.reanchored == 0
    cid = _comments(res.docx)[0].get(W("id"))
    assert _range_paragraph_text(res.docx, cid) == ("REPLY TO NOTICE", "REPLY TO NOTICE")


def test_reply_to_a_stripped_ai_comment_becomes_a_thread_root():
    base = F.build(
        F.document_part(F.para(F.anchored(5, DEMAND))),
        comments=F.comments_part(F.comment(5, F.LAWYER, "0C000005", "Agreed with the AI.")),
        commentsExtended=F.extended_part(("0C000005", "0DEAD000", "0")),
    )
    res = carry_lawyer_comments(base, _clean_target(F.para(F.run(DEMAND))))
    assert res.outcome == CARRY_OK and res.replies == 0 and res.reanchored == 1
    entry = next(_root(res.docx, "word/commentsExtended.xml").iter(f"{{{W15}}}commentEx"))
    assert entry.get(f"{{{W15}}}paraIdParent") is None


def test_reply_without_its_own_markers_stays_without_markers():
    doc = F.document_part(F.para(F.anchored(1, DEMAND)))
    base = F.build(
        doc,
        comments=F.comments_part(
            F.comment(1, F.LAWYER, "0C000001", "Root."),
            F.comment(2, F.COLLEAGUE, "0C000002", "Reply."),
        ),
        commentsExtended=F.extended_part(("0C000001", None, "0"), ("0C000002", "0C000001", "0")),
    )
    res = carry_lawyer_comments(base, _clean_target(F.para(F.run(DEMAND))))
    assert res.outcome == CARRY_OK and res.added == 2 and res.replies == 1
    reply = _by_author(res.docx, F.COLLEAGUE)[0].get(W("id"))
    assert not _has_reference(res.docx, reply)
    assert scan_review_state(res.docx).comments == 2


def test_colliding_ids_are_renamed_and_the_thread_follows():
    doc = F.document_part(F.para(F.anchored(1, DEMAND), F.markers_only(2)))
    base = F.build(
        doc,
        comments=F.comments_part(
            F.comment(1, F.LAWYER, "0C000001", "Root."),
            F.comment(2, F.COLLEAGUE, "0C000002", "Reply."),
        ),
        commentsExtended=F.extended_part(("0C000001", None, "0"), ("0C000002", "0C000001", "0")),
        commentsIds=F.ids_part(("0C000001", "1A000001"), ("0C000002", "1A000002")),
    )
    # The target already uses paraId 0C000001 and durableId 1A000002.
    target = F.build(
        F.document_part(
            f'<w:p w14:paraId="0C000001">{F.run(DEMAND)}</w:p>',
        ),
        commentsIds=F.ids_part(("7F000000", "1A000002")),
    )
    res = carry_lawyer_comments(base, target)
    assert res.outcome == CARRY_OK
    root_c = _by_author(res.docx, F.LAWYER)[0]
    new_para = root_c.find(W("p")).get(f"{{{W14}}}paraId")
    assert new_para != "0C000001"
    ext = {e.get(f"{{{W15}}}paraId"): e for e in
           _root(res.docx, "word/commentsExtended.xml").iter(f"{{{W15}}}commentEx")}
    assert ext["0C000002"].get(f"{{{W15}}}paraIdParent") == new_para
    durables = [e.get(f"{{{CID}}}durableId") for e in
                _root(res.docx, "word/commentsIds.xml").iter(f"{{{CID}}}commentId")]
    assert len(durables) == len(set(durables)) == 3
    ids = [c.get(W("id")) for c in _comments(res.docx)]
    assert len(ids) == len(set(ids))


# ----------------------------------------------------------- tracked file


def test_tracked_target_keeps_comments_in_place():
    base = _lawyer_base()
    res = carry_lawyer_comments(base, base)
    assert res.outcome == CARRY_OK
    assert res.kept == 3 and res.added == 0 and res.reanchored == 0 and res.fallback == 0
    assert res.docx == base


def test_tracked_target_reanchors_a_comment_whose_text_the_ai_deleted():
    # SIM-220 output: the commented sentence is deleted, the same words are
    # inserted again in a later paragraph.
    deleted = (
        '<w:commentRangeStart w:id="1"/>'
        + F.dele(F.del_run(INTEREST), cid=50, author=F.AI)
        + '<w:commentRangeEnd w:id="1"/>'
        + F.dele('<w:r><w:commentReference w:id="1"/></w:r>', cid=51, author=F.AI)
    )
    target = F.build(
        F.document_part(
            F.para(F.run("LEGAL NOTICE")),
            F.para(F.run("The noticee owes "), deleted, F.run(" on the sum.")),
            F.para(F.ins(F.run("Separately, " + INTEREST + " applies."), cid=52, author=F.AI)),
        ),
        comments=F.comments_part(F.comment(1, F.LAWYER, "0C000001", "Is this rate in the agreement?")),
    )
    base = F.build(
        F.document_part(F.para(F.anchored(1, INTEREST))),
        comments=F.comments_part(F.comment(1, F.LAWYER, "0C000001", "Is this rate in the agreement?")),
    )
    res = carry_lawyer_comments(base, target)
    assert res.outcome == CARRY_OK and res.reanchored == 1 and res.kept == 0
    para, _inside = _range_paragraph_text(res.docx, "1")
    assert para == "Separately, " + INTEREST + " applies."
    state = scan_review_state(res.docx)
    assert state.comments == 1
    assert state.tracked_changes == scan_review_state(target).tracked_changes


def test_tracked_target_keeps_a_comment_beside_an_ai_edit_of_its_text():
    # Part of the commented text is deleted, part still visible: kept (D1).
    edited = (
        '<w:commentRangeStart w:id="1"/>' + F.run("Pay the amount within ")
        + F.dele(F.del_run("fifteen"), cid=60, author=F.AI)
        + F.ins(F.run("thirty"), cid=61, author=F.AI) + F.run(" days.")
        + '<w:commentRangeEnd w:id="1"/><w:r><w:commentReference w:id="1"/></w:r>'
    )
    comments = F.comments_part(F.comment(1, F.LAWYER, "0C000001", "Shorten?"))
    base = F.build(F.document_part(F.para(F.anchored(1, DEMAND))), comments=comments)
    target = F.build(F.document_part(F.para(edited)), comments=comments)
    res = carry_lawyer_comments(base, target)
    assert res.outcome == CARRY_OK and res.kept == 1
    assert res.docx == target  # nothing to move: the file is not rewritten


def test_comment_in_a_header_is_kept():
    hdr = F.story_part("hdr", F.para(F.anchored(1, "Fictional letterhead")))
    comments = F.comments_part(F.comment(1, F.LAWYER, "0C000001", "Update the address."))
    doc = F.document_part(F.para(F.run(DEMAND)))
    data = F.build(doc, comments=comments, header1=hdr)
    res = carry_lawyer_comments(data, data)
    assert res.outcome == CARRY_OK and res.kept == 1


# ----------------------------------------------------------- outcomes


def test_no_lawyer_comments_returns_the_target_unchanged():
    base = F.build(
        F.document_part(F.para(F.anchored(1, DEMAND))),
        comments=F.comments_part(F.comment(1, F.AI, "0C000001", "AI only.")),
    )
    target = _clean_target(F.para(F.run(DEMAND)))
    res = carry_lawyer_comments(base, target)
    assert res.outcome == CARRY_NONE and res.docx == target


def test_unreadable_target_fails_and_returns_it_unchanged():
    res = carry_lawyer_comments(_lawyer_base(), b"not a word file")
    assert res.outcome == CARRY_FAILED and res.docx == b"not a word file"


def test_self_check_failure_returns_the_target_unchanged(monkeypatch):
    import app.processing.docx_lawyer_comments as M

    real = M.scan_review_state
    calls = []

    def _scan(data):
        calls.append(1)
        state = real(data)
        if len(calls) == 3:  # the output's check
            from dataclasses import replace

            return replace(state, comments=state.comments + 1)
        return state

    monkeypatch.setattr(M, "scan_review_state", _scan)
    target = _clean_target(F.para(F.run(DEMAND)))
    res = carry_lawyer_comments(_lawyer_base(), target)
    assert res.outcome == CARRY_FAILED and res.docx == target


def test_empty_target_body_fails_without_losing_the_file():
    target = F.build(F.document_part())
    res = carry_lawyer_comments(_lawyer_base(), target)
    assert res.outcome == CARRY_FAILED and res.docx == target
