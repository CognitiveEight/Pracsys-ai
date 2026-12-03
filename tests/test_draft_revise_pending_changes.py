"""SIM-245: a revision of a draft with pending tracked changes or comments.

Through ``drafting_agent.handle_turn``: the download, the storage upload and
the model are stubbed; the scan, the acceptance, the conversion, the
tracked-change writer, the clean rebuild and the comment carry are real.
Fictional data only.
"""

import io
import json
import zipfile

import pytest
from loguru import logger
from lxml import etree

import app.processing.draft_revision_base as base_module
import app.storage.draft_files as draft_files
from app.ai.gemini_client import gemini_client
from app.core.config import settings
from app.langgraph import drafting_agent as agent_module
from app.langgraph.drafting_agent import drafting_agent
from app.processing.docx_generator import render_markdown_to_docx
from app.processing.docx_lawyer_comments import _ensure_part
from app.processing.docx_review_state import AI_AUTHOR, scan_review_state
from app.processing.draft_markdown import normalize_if_enabled
from tests import pending_changes_docx as F

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
FAKE_URL = "https://storage.example.invalid/drafts/ws_fictional/v3.docx?sig=fictional"
TRACKED_LINK = "https://files.example.invalid/tracked.docx"
CLEAN_LINK = "https://files.example.invalid/clean.docx"

LAWYER_VERSION = """# LEGAL NOTICE

## Facts

The noticee bought fictional goods on credit from the sender.

The noticee has not paid the amount due despite reminders.

## Demand

Pay the amount within fifteen days of this notice.

Any further delay will be met with fictional proceedings.
"""
INSERTED = "The lawyer added this fictional sentence."
DELETED = "The lawyer struck this fictional sentence."
COMMENTED = "The sender kept every fictional delivery receipt."
ROOT_NOTE = "Fictional note: attach the receipts."
REPLY_NOTE = "Fictional reply: done."
AI_NOTE = "MEDIUM: Fictional earlier AI review"


def W(tag):
    return f"{{{W_NS}}}{tag}"


def _with_pending(*, tracked=True, comments=True, ai_comment=False, single=False):
    """The rendered lawyer version with pending changes and comments added
    the way an editor writes them (parts, relationships, content types)."""
    data = render_markdown_to_docx(LAWYER_VERSION, template_docx_bytes=None, title="Legal Notice")
    doc = F.part(data, "word/document.xml").decode("utf-8")
    extra = ""
    if tracked:
        extra += F.para(F.ins(F.run(INSERTED), cid=901))
        if not single:
            mark = ('<w:rPr><w:del w:id="903" w:author="Fictional Lawyer" '
                    'w:date="2026-12-01T10:00:00Z"/></w:rPr>')
            extra += F.para(F.dele(F.del_run(DELETED), cid=902), ppr=mark)
    if comments:
        extra += F.para(F.anchored(801, COMMENTED), F.markers_only(802))
        if ai_comment:
            extra += F.para(F.anchored(803, "A fictional sentence the AI commented on."))
    i = doc.index("<w:sectPr")
    edits = {"word/document.xml": (doc[:i] + extra + doc[i:]).encode("utf-8")}
    if not comments:
        return F.inject(data, edits)
    comment_xml = [
        F.comment(801, F.LAWYER, "0C000801", ROOT_NOTE),
        F.comment(802, F.COLLEAGUE, "0C000802", REPLY_NOTE, initials="FC"),
    ]
    ext = [("0C000801", None, "0"), ("0C000802", "0C000801", "0")]
    if ai_comment:
        comment_xml.append(F.comment(803, AI_AUTHOR, "0C000803", AI_NOTE, initials="AI"))
        ext.append(("0C000803", None, "0"))
    edits["word/comments.xml"] = F.comments_part(*comment_xml).encode("utf-8")
    edits["word/commentsExtended.xml"] = F.extended_part(*ext).encode("utf-8")
    out = F.inject(data, edits)
    with zipfile.ZipFile(io.BytesIO(out)) as zf:
        changed = {}
        _ensure_part(zf, changed, "word/comments.xml",
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml",
                     "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments")
        _ensure_part(zf, changed, "word/commentsExtended.xml",
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.commentsExtended+xml",
                     "http://schemas.microsoft.com/office/2011/relationships/commentsExtended")
    return F.inject(out, changed)


def _session():
    return {
        "draft_status": "ready",
        "draft_title": "Legal Notice",
        "source": "blank",
        "current_draft_version": 2,
        "last_draft_markdown": "An older AI copy.",
        "last_draft_document": {"title": "Legal Notice", "format": "markdown",
                                "content": "An older AI copy.", "version": 2},
        "workspace_id": "ws_fictional",
        "actionable_id": "draft_session_fictional",
    }


class _Fakes:
    def __init__(self):
        self.render_prompts = []
        self.uploads = []
        self.downloads = []
        self.base = b""
        self.extra_revision = ""


@pytest.fixture
def fakes(monkeypatch):
    f = _Fakes()
    f.base = _with_pending()
    session = _session()

    async def _load(**_kw):
        return session

    async def _save(*_a, **_kw):
        return None

    async def _router(prompt="", *_a, **kw):
        if kw.get("task") == "draft_review":
            return json.dumps({"suggestions": []})
        return json.dumps({"action": "revise_draft",
                           "params": {"revision_instruction": "Give thirty days."},
                           "assistant_message": "", "reasoning": "edit request"})

    async def _render(prompt="", *_a, **_kw):
        f.render_prompts.append(prompt)
        # The fake model copies the accepted base and changes one word.
        adopted = normalize_if_enabled(
            base_module._inspect(f.base, accept_pending=True).markdown).strip()
        return adopted.replace("fifteen days", "thirty days") + f.extra_revision + "\n"

    def _upload(workspace_id, data):
        f.uploads.append(data)
        return TRACKED_LINK if settings.draft_revisions_as_tracked_changes else CLEAN_LINK

    async def _fetch(url, **_kw):
        f.downloads.append(url)
        return f.base

    async def _render_docx(self, *, markdown, draft_title, **_kw):
        return render_markdown_to_docx(markdown, template_docx_bytes=None, title=draft_title), "fresh"

    async def _identity(self, docx_bytes, **_kw):
        return docx_bytes

    monkeypatch.setattr(gemini_client, "generate", _router)
    monkeypatch.setattr(gemini_client, "generate_longform", _render)
    monkeypatch.setattr(drafting_agent, "_load_session_state", _load)
    monkeypatch.setattr(drafting_agent, "_save_session_state", _save)
    monkeypatch.setattr(type(drafting_agent), "_render_draft_docx", _render_docx)
    monkeypatch.setattr(type(drafting_agent), "_apply_chosen_format", _identity)
    monkeypatch.setattr(type(drafting_agent), "_advocate_docx_pass", _identity)
    monkeypatch.setattr(draft_files, "upload_draft_docx", _upload)
    monkeypatch.setattr(draft_files, "draft_bucket", lambda: "bucket-fictional")
    monkeypatch.setattr(base_module, "fetch_base_docx", _fetch)
    monkeypatch.setattr(settings, "gcs_docx_bucket_name", "bucket-fictional")
    monkeypatch.setattr(settings, "draft_revise_with_pending_changes_enabled", True)
    monkeypatch.setattr(settings, "draft_revisions_as_tracked_changes", True)
    monkeypatch.setattr(settings, "draft_tracked_changes_max_changed_ratio", 0.4)
    monkeypatch.setattr(settings, "draft_review_ai_enabled", False)
    monkeypatch.setattr(settings, "draft_review_docx_comments_enabled", False)
    monkeypatch.setattr(settings, "draft_sources_enabled", False)
    monkeypatch.setattr(settings, "draft_citation_check_enabled", False)
    return f


async def _turn(**extra):
    request = {"actionableId": "draft_session_fictional", "workspaceId": "ws_fictional",
               "userId": "user_fictional", "draftId": "draft_fictional",
               "baseDocumentUrl": FAKE_URL, "baseVersion": 3}
    request.update(extra)
    return await drafting_agent.handle_turn(
        user_message="Give thirty days instead of fifteen.",
        case_context={"role": "PETITIONER"},
        request_fields=request,
        conversation_history=[],
    )


def _comments(data):
    raw = F.part(data, "word/comments.xml")
    return [] if raw is None else list(etree.fromstring(raw).iter(W("comment")))


def _comment_by_text(data, text):
    for c in _comments(data):
        if "".join(t.text or "" for t in c.iter(W("t"))) == text:
            return c
    return None


def _anchored_paragraph(data, cid):
    root = etree.fromstring(F.part(data, "word/document.xml"))
    for p in root.iter(W("p")):
        if any(el.get(W("id")) == cid for el in p.iter(W("commentRangeStart"))):
            return "".join(t.text or "" for t in p.iter(W("t")))
    return None


def _change_authors(data):
    root = etree.fromstring(F.part(data, "word/document.xml"))
    return {el.get(W("author")) for el in root.iter(W("ins"), W("del"))}


# ------------------------------------------------------------ the revision


async def test_pending_changes_are_accepted_and_the_ai_revises_the_result(fakes):
    result = await _turn()
    assert "draftRefusal" not in result
    prompt = fakes.render_prompts[0]
    assert INSERTED in prompt and DELETED not in prompt
    doc = result["draftDocument"]
    assert doc["downloadUrl"] == TRACKED_LINK and doc["trackedChanges"] is True
    out = fakes.uploads[-1]
    state = scan_review_state(out)
    assert state.readable and state.tracked_changes > 0
    assert _change_authors(out) == {AI_AUTHOR}  # only the AI's new changes are pending
    assert DELETED not in F.part(out, "word/document.xml").decode("utf-8")


async def test_reply_states_the_count_only(fakes):
    before = scan_review_state(fakes.base).tracked_changes
    result = await _turn()
    assert result["content"].rstrip().endswith(
        f"{before} pending changes were accepted before revising.")
    assert result["draftDocument"]["content"].find("accepted before revising") == -1


async def test_one_change_reads_singular(fakes):
    fakes.base = _with_pending(single=True, comments=False)
    result = await _turn()
    assert result["content"].rstrip().endswith("1 pending change was accepted before revising.")


async def test_comments_only_base_has_no_count_sentence(fakes):
    fakes.base = _with_pending(tracked=False)
    result = await _turn()
    assert "accepted before revising" not in result["content"]
    assert scan_review_state(fakes.uploads[-1]).comments == 2


async def test_lawyer_comments_and_reply_kept_in_the_tracked_file(fakes):
    await _turn()
    out = fakes.uploads[-1]
    root_c = _comment_by_text(out, ROOT_NOTE)
    reply = _comment_by_text(out, REPLY_NOTE)
    assert root_c is not None and reply is not None
    assert root_c.get(W("author")) == F.LAWYER and reply.get(W("initials")) == "FC"
    assert _anchored_paragraph(out, root_c.get(W("id"))) == COMMENTED
    ext = etree.fromstring(F.part(out, "word/commentsExtended.xml"))
    parents = {e.get("{http://schemas.microsoft.com/office/word/2012/wordml}paraId"):
               e.get("{http://schemas.microsoft.com/office/word/2012/wordml}paraIdParent")
               for e in ext}
    assert parents["0C000802"] == "0C000801"


async def test_lawyer_comments_kept_in_the_clean_rebuild(fakes, monkeypatch):
    monkeypatch.setattr(settings, "draft_revisions_as_tracked_changes", False)
    result = await _turn()
    assert result["draftDocument"]["downloadUrl"] == CLEAN_LINK
    out = fakes.uploads[-1]
    state = scan_review_state(out)
    assert state.comments == 2 and state.tracked_changes == 0
    root_c = _comment_by_text(out, ROOT_NOTE)
    assert _anchored_paragraph(out, root_c.get(W("id"))) == COMMENTED
    reply = _comment_by_text(out, REPLY_NOTE)
    assert _anchored_paragraph(out, reply.get(W("id"))) == COMMENTED  # with its thread


async def test_ai_comments_are_stripped_and_lawyer_comments_kept(fakes):
    fakes.base = _with_pending(ai_comment=True)
    await _turn()
    out = fakes.uploads[-1]
    state = scan_review_state(out)
    assert state.ai_comments == 0 and state.comments == 2
    assert _comment_by_text(out, AI_NOTE) is None


async def test_new_review_comments_are_added_after_the_lawyers(fakes, monkeypatch):
    # SIM-234 on: the revision leaves an unfilled placeholder, which the free
    # checks comment on; the lawyer's comments come first and stay.
    monkeypatch.setattr(settings, "draft_review_docx_comments_enabled", True)
    fakes.extra_revision = "\n\nDated <Date of Notice>."
    await _turn()
    out = fakes.uploads[-1]
    state = scan_review_state(out)
    assert state.comments == 2 and state.ai_comments >= 1
    ids = [(c.get(W("author")), int(c.get(W("id")))) for c in _comments(out)]
    lawyer_ids = [i for a, i in ids if a != AI_AUTHOR]
    ai_ids = [i for a, i in ids if a == AI_AUTHOR]
    assert max(lawyer_ids) < min(ai_ids)


async def test_backend_open_changes_flag_no_longer_refuses(fakes):
    result = await _turn(baseOpenChanges=True)
    assert fakes.downloads == [FAKE_URL]
    assert "draftRefusal" not in result and result["isDraft"] is True


async def test_turn_state_is_turn_local(fakes):
    await _turn()
    assert agent_module._TURN_PENDING_BASE.get() is None


async def test_logs_counts_only(fakes):
    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        await _turn()
    finally:
        logger.remove(sink)
    text = "\n".join(lines)
    assert "draft_lawyer_comments outcome=" in text
    assert "accepted=" in text
    for secret in (ROOT_NOTE, REPLY_NOTE, F.LAWYER, F.COLLEAGUE, COMMENTED, INSERTED, FAKE_URL):
        assert secret not in text, secret


# ------------------------------------------------------------ unchanged refusals


async def test_unreadable_base_still_refuses(fakes):
    fakes.base = b"not a word file"
    result = await _turn()
    assert result["draftRefusal"] == {"code": "base_unreadable"}
    assert fakes.render_prompts == [] and fakes.uploads == []


async def test_failed_accept_refuses_as_unreadable(fakes, monkeypatch):
    import app.processing.docx_accept_changes as accept_module

    monkeypatch.setattr(
        accept_module, "accept_tracked_changes",
        lambda data: accept_module.AcceptResult(None, accept_module.ACCEPT_FAILED),
    )
    result = await _turn()
    assert result["draftRefusal"] == {"code": "base_unreadable"}
    assert fakes.render_prompts == []


async def test_flag_off_restores_the_refusal(fakes, monkeypatch):
    monkeypatch.setattr(settings, "draft_revise_with_pending_changes_enabled", False)
    expected = scan_review_state(fakes.base)
    result = await _turn()
    assert result["draftRefusal"] == {
        "code": "open_changes", "trackedChanges": expected.tracked_changes, "comments": 2}
    assert result["content"] == base_module.OPEN_CHANGES_MESSAGE
    assert fakes.render_prompts == [] and fakes.uploads == []


async def test_flag_off_backend_flag_refuses_before_download(fakes, monkeypatch):
    monkeypatch.setattr(settings, "draft_revise_with_pending_changes_enabled", False)
    result = await _turn(baseOpenChanges=True)
    assert result["draftRefusal"] == {"code": "open_changes"}
    assert fakes.downloads == []


def test_inspect_reports_the_accepted_count_and_keeps_the_comment_source():
    data = _with_pending()
    base = base_module._inspect(data, accept_pending=True)
    assert base.outcome == base_module.OUTCOME_OK
    assert base.accepted_changes == scan_review_state(data).tracked_changes
    assert scan_review_state(base.docx_bytes).tracked_changes == 0
    assert scan_review_state(base.comments_source).comments == 2
    assert INSERTED in base.markdown and DELETED not in base.markdown
