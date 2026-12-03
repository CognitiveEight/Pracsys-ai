"""SIM-219: a drafting revision starts from the backend's latest .docx.

The lawyer edits the draft in the editor; the backend stores that as a new
version and sends it with the next revision turn as ``latestVersion``
{version, url, expiresAt, openChanges, sha256} (``baseDocumentUrl`` /
``baseVersion`` are the earlier names, still read without it).
The agent must revise THAT file, refuse (with no model call) when the file
has open tracked changes / comments or cannot be read, and behave exactly as
before when no link is sent. The download and the model are stubbed; the
scan and the .docx -> Markdown conversion are real. Fictional data only.
"""

import base64
import hashlib
import io
import json
import zipfile

import httpx
import pytest
from docx import Document

import app.processing.draft_revision_base as base_module
from app.ai.gemini_client import gemini_client
from app.langgraph.drafting_agent import drafting_agent
from app.processing.docx_generator import render_markdown_to_docx
from app.processing.docx_markdown import docx_to_draft_markdown
from app.socket.handlers.chat import _revision_base_fields
from app.socket.schemas import UserMessageRequestPayload

LAWYER_SENTENCE = "The sender reserves the right to claim interest at eighteen percent per annum."
AI_ONLY_SENTENCE = "This paragraph was in the assistant's own earlier copy only."
FAKE_URL = "https://storage.example.invalid/drafts/ws_fictional/v3.docx?sig=fictional"

AI_COPY = f"""# LEGAL NOTICE

## Facts

{AI_ONLY_SENTENCE}

| Item | Amount |
| --- | --- |
| Principal | 1,00,000 |
"""

LAWYER_VERSION = f"""# LEGAL NOTICE

## Facts

The noticee bought fictional goods on credit.

{LAWYER_SENTENCE}

| Item | Amount |
| --- | --- |
| Principal | 1,00,000 |
| Interest | 18,000 |
"""


def _lawyer_docx(markdown: str = LAWYER_VERSION) -> bytes:
    return render_markdown_to_docx(markdown, template_docx_bytes=None, title="Legal Notice")


def _with_tracked_change(data: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    doc = parts["word/document.xml"].decode("utf-8")
    idx = doc.index("<w:sectPr")
    change = (
        '<w:p><w:ins w:id="1" w:author="Fictional Editor" w:date="2026-11-01T10:00:00Z">'
        "<w:r><w:t>pending words</w:t></w:r></w:ins></w:p>"
    )
    parts["word/document.xml"] = (doc[:idx] + change + doc[idx:]).encode("utf-8")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in parts.items():
            zf.writestr(name, body)
    return out.getvalue()


def _session():
    return {
        "draft_status": "ready",
        "draft_title": "Legal Notice",
        "source": "blank",
        "current_draft_version": 2,
        "last_draft_markdown": AI_COPY,
        "last_draft_document": {
            "title": "Legal Notice",
            "format": "markdown",
            "content": AI_COPY,
            "version": 2,
        },
    }


class _Fakes:
    def __init__(self):
        self.router_prompts = []
        self.render_prompts = []
        self.downloads = []
        self.saved = []


@pytest.fixture
def fakes(monkeypatch):
    f = _Fakes()
    session = _session()

    async def _load(**_kw):
        return session

    async def _save(*_a, **kw):
        f.saved.append(kw.get("session_state"))

    async def _router(prompt="", *_a, **_kw):
        f.router_prompts.append(prompt)
        return json.dumps(
            {
                "action": "revise_draft",
                "params": {"revision_instruction": "Add a demand paragraph."},
                "assistant_message": "",
                "reasoning": "edit request",
            }
        )

    async def _render(prompt="", *_a, **_kw):
        f.render_prompts.append(prompt)
        # The fake model keeps whatever previous draft it was given.
        kept = LAWYER_SENTENCE if LAWYER_SENTENCE in prompt else AI_ONLY_SENTENCE
        return f"# LEGAL NOTICE\n\n## Facts\n\n{kept}\n\n## Demand\n\nPay within fifteen days.\n"

    async def _no_export(**_kw):
        return None

    monkeypatch.setattr(drafting_agent, "_load_session_state", _load)
    monkeypatch.setattr(drafting_agent, "_save_session_state", _save)
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", _no_export)
    monkeypatch.setattr(gemini_client, "generate", _router)
    monkeypatch.setattr(gemini_client, "generate_longform", _render)
    f.session = session
    return f


def _stub_download(monkeypatch, fakes, *, data=None, error=None):
    async def _fetch(url, **_kw):
        fakes.downloads.append(url)
        if error is not None:
            raise error
        return data

    monkeypatch.setattr(base_module, "fetch_base_docx", _fetch)


async def _turn(**extra):
    request = {
        "actionableId": "draft_session_fictional",
        "workspaceId": "ws_fictional",
        "userId": "user_fictional",
    }
    request.update(extra)
    return await drafting_agent.handle_turn(
        user_message="Add a demand paragraph asking for payment in fifteen days.",
        case_context={"role": "PETITIONER"},
        request_fields=request,
        conversation_history=[],
    )


# --------------------------------------------------------------- conversion


def test_conversion_keeps_headings_tables_and_text():
    md = docx_to_draft_markdown(_lawyer_docx())
    assert "# LEGAL NOTICE" in md
    assert "## Facts" in md
    assert LAWYER_SENTENCE in md
    assert "| Item | Amount |" in md
    assert "| --- | --- |" in md
    assert "| Interest | 18,000 |" in md


def test_conversion_keeps_lists_and_emphasis():
    md = docx_to_draft_markdown(
        _lawyer_docx("# NOTICE\n\nThe **noticee** must pay.\n\n1. First ground.\n2. Second ground.\n\n- one\n- two\n")
    )
    assert "The **noticee** must pay." in md
    assert "1. First ground." in md and "2. Second ground." in md
    assert "- one\n- two" in md


def test_conversion_of_a_word_saved_file():
    doc = Document()
    doc.add_heading("Reply to Notice", level=1)
    para = doc.add_paragraph("Received on ")
    para.add_run("a fictional date").bold = True
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Party", "Role"
    table.cell(1, 0).text, table.cell(1, 1).text = "Fictional Traders | Pvt", "Sender"
    out = io.BytesIO()
    doc.save(out)
    md = docx_to_draft_markdown(out.getvalue())
    assert "# Reply to Notice" in md
    assert "Received on **a fictional date**" in md
    assert "| Party | Role |" in md
    assert "| Fictional Traders \\| Pvt | Sender |" in md


# ------------------------------------------------------------ drafting path


async def test_clean_base_is_revised_from_the_lawyers_version(monkeypatch, fakes):
    _stub_download(monkeypatch, fakes, data=_lawyer_docx())
    turn = await _turn(draftId="draft_fictional_1", baseVersion=3, baseDocumentUrl=FAKE_URL)

    assert fakes.downloads == [FAKE_URL]
    assert len(fakes.render_prompts) == 1
    assert LAWYER_SENTENCE in fakes.render_prompts[0]
    assert AI_ONLY_SENTENCE not in fakes.render_prompts[0]

    doc = turn["draftDocument"]
    assert turn["isDraft"] is True
    assert "draftRefusal" not in turn
    assert LAWYER_SENTENCE in doc["content"]
    assert doc["draftId"] == "draft_fictional_1"
    assert doc["baseVersion"] == 3
    assert doc["version"] == 4  # vN+1 of the backend's version
    # The URL is never kept in the session.
    assert fakes.saved and FAKE_URL not in json.dumps(fakes.saved[-1], default=str)


def _refusal_mode(monkeypatch):
    """SIM-245: these tests cover the SIM-219 refusal, which is what
    DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED=false restores."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "draft_revise_with_pending_changes_enabled", False)


async def test_open_changes_refuse_without_a_model_call(monkeypatch, fakes):
    _refusal_mode(monkeypatch)
    _stub_download(monkeypatch, fakes, data=_with_tracked_change(_lawyer_docx()))
    turn = await _turn(draftId="draft_fictional_1", baseVersion=3, baseDocumentUrl=FAKE_URL)

    assert fakes.router_prompts == [] and fakes.render_prompts == []
    assert turn["draftRefusal"] == {"code": "open_changes", "trackedChanges": 1, "comments": 0}
    assert turn["draftDocument"] is None
    assert turn["draftStatus"] == "ready"
    assert turn["isDraft"] is False
    assert "tracked changes or comments" in turn["content"]
    assert fakes.saved == []
    assert fakes.session["last_draft_markdown"] == AI_COPY


async def test_unreadable_base_refuses_without_a_model_call(monkeypatch, fakes):
    _stub_download(monkeypatch, fakes, data=b"not a word file")
    turn = await _turn(baseVersion=3, baseDocumentUrl=FAKE_URL)

    assert fakes.router_prompts == [] and fakes.render_prompts == []
    assert turn["draftRefusal"] == {"code": "base_unreadable"}
    assert turn["draftDocument"] is None
    assert turn["draftStatus"] == "ready"


async def test_failed_download_refuses_as_unreadable(monkeypatch, fakes):
    _stub_download(monkeypatch, fakes, error=base_module.BaseUnreadable("http_403"))
    turn = await _turn(baseVersion=3, baseDocumentUrl=FAKE_URL)
    assert turn["draftRefusal"] == {"code": "base_unreadable"}
    assert fakes.render_prompts == []


async def test_without_base_url_the_turn_is_unchanged(monkeypatch, fakes):
    _stub_download(monkeypatch, fakes, data=_lawyer_docx())
    turn = await _turn()

    assert fakes.downloads == []
    assert AI_ONLY_SENTENCE in fakes.render_prompts[0]
    doc = turn["draftDocument"]
    assert "draftId" not in doc and "baseVersion" not in doc
    assert doc["version"] == 3
    assert "draftRefusal" not in turn


async def test_draft_id_is_echoed_without_a_base(monkeypatch, fakes):
    _stub_download(monkeypatch, fakes, data=_lawyer_docx())
    turn = await _turn(draftId="draft_fictional_1")
    assert turn["draftDocument"]["draftId"] == "draft_fictional_1"
    assert "baseVersion" not in turn["draftDocument"]
    # The persisted record is the AI's own; the echo is on a copy.
    assert "draftId" not in (fakes.session.get("last_draft_document") or {})


# ------------------------------------------- latestVersion (backend contract)


def _latest_fields(**latest):
    """Request fields exactly as the chat handler builds them from a payload."""
    payload = UserMessageRequestPayload(
        content="Add a demand paragraph.",
        chatType="DRAFTING_ASSISTANT",
        timestamp="2026-11-19T10:00:00.000Z",
        draftId="draft_fictional_1",
        latestVersion=latest,
    )
    return {"draftId": payload.draftId, **_revision_base_fields(payload)}


def test_latest_version_is_parsed_into_the_base_fields():
    data = _lawyer_docx()
    fields = _latest_fields(
        version=3, url=FAKE_URL, expiresAt="2026-11-19T10:15:00.000Z",
        openChanges=False, sha256=hashlib.sha256(data).hexdigest(),
    )
    assert fields["baseDocumentUrl"] == FAKE_URL
    assert fields["baseVersion"] == 3
    assert fields["baseRequired"] is True
    assert fields["baseOpenChanges"] is False
    assert fields["baseSha256"] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("flag", [True, 2, ["word/document.xml"], "true"])
def test_open_changes_flag_is_read_loosely(flag):
    assert _latest_fields(version=3, url=FAKE_URL, openChanges=flag)["baseOpenChanges"] is True


def test_legacy_base_fields_still_read_without_latest_version():
    payload = UserMessageRequestPayload(
        content="x", chatType="DRAFTING_ASSISTANT", timestamp="t",
        baseDocumentUrl=FAKE_URL, baseVersion=2,
    )
    fields = _revision_base_fields(payload)
    assert fields == {"baseDocumentUrl": FAKE_URL, "baseVersion": 2}


async def test_latest_version_is_revised_from_the_lawyers_file(monkeypatch, fakes):
    data = _lawyer_docx()
    _stub_download(monkeypatch, fakes, data=data)
    turn = await _turn(**_latest_fields(
        version=3, url=FAKE_URL, openChanges=False,
        sha256=hashlib.sha256(data).hexdigest(),
    ))
    assert fakes.downloads == [FAKE_URL]
    assert LAWYER_SENTENCE in fakes.render_prompts[0]
    assert AI_ONLY_SENTENCE not in fakes.render_prompts[0]
    assert turn["draftDocument"]["version"] == 4
    assert turn["draftDocument"]["baseVersion"] == 3


async def test_base64_digest_is_accepted(monkeypatch, fakes):
    data = _lawyer_docx()
    _stub_download(monkeypatch, fakes, data=data)
    digest = base64.b64encode(hashlib.sha256(data).digest()).decode()
    turn = await _turn(**_latest_fields(version=3, url=FAKE_URL, sha256=digest))
    assert "draftRefusal" not in turn


async def test_backend_open_changes_flag_refuses_before_download(monkeypatch, fakes):
    _refusal_mode(monkeypatch)
    _stub_download(monkeypatch, fakes, data=_lawyer_docx())
    turn = await _turn(**_latest_fields(version=3, url=FAKE_URL, openChanges=True))
    assert fakes.downloads == []
    assert fakes.router_prompts == [] and fakes.render_prompts == []
    assert turn["draftRefusal"] == {"code": "open_changes"}
    assert turn["draftDocument"] is None
    assert turn["draftStatus"] == "ready"
    assert fakes.saved == []


async def test_latest_version_without_a_link_never_uses_the_ai_copy(monkeypatch, fakes):
    _stub_download(monkeypatch, fakes, data=_lawyer_docx())
    turn = await _turn(**_latest_fields(version=3))
    assert fakes.downloads == []
    assert fakes.render_prompts == []
    assert turn["draftRefusal"] == {"code": "base_unreadable"}
    assert fakes.session["last_draft_markdown"] == AI_COPY


async def test_failed_latest_link_never_uses_the_ai_copy(monkeypatch, fakes):
    _stub_download(monkeypatch, fakes, error=base_module.BaseUnreadable("http_403"))
    turn = await _turn(**_latest_fields(version=3, url=FAKE_URL))
    assert turn["draftRefusal"] == {"code": "base_unreadable"}
    assert fakes.render_prompts == []


async def test_digest_mismatch_refuses_as_unreadable(monkeypatch, fakes):
    _stub_download(monkeypatch, fakes, data=_lawyer_docx())
    turn = await _turn(**_latest_fields(version=3, url=FAKE_URL, sha256="0" * 64))
    assert turn["draftRefusal"] == {"code": "base_unreadable"}
    assert fakes.render_prompts == []
    assert fakes.saved == []


def test_digest_matches_rules():
    data = b"fictional bytes"
    assert base_module.digest_matches(data, None)
    assert base_module.digest_matches(data, "")
    assert base_module.digest_matches(data, hashlib.sha256(data).hexdigest().upper())
    assert not base_module.digest_matches(data, hashlib.sha256(b"other").hexdigest())


# ------------------------------------------------------------------ download


def _mock_client(monkeypatch, handler):
    real = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)


async def test_download_returns_bytes(monkeypatch):
    _mock_client(monkeypatch, lambda req: httpx.Response(200, content=b"PK-fictional"))
    data = await base_module.fetch_base_docx(FAKE_URL, timeout_seconds=5, max_bytes=1024)
    assert data == b"PK-fictional"


async def test_download_error_status_is_unreadable(monkeypatch):
    _mock_client(monkeypatch, lambda req: httpx.Response(403, content=b"expired"))
    with pytest.raises(base_module.BaseUnreadable) as err:
        await base_module.fetch_base_docx(FAKE_URL, timeout_seconds=5, max_bytes=1024)
    assert err.value.reason == "http_403"


async def test_download_over_the_size_cap_is_unreadable(monkeypatch):
    _mock_client(monkeypatch, lambda req: httpx.Response(200, content=b"x" * 5000))
    with pytest.raises(base_module.BaseUnreadable) as err:
        await base_module.fetch_base_docx(FAKE_URL, timeout_seconds=5, max_bytes=1024)
    assert err.value.reason == "too_large"


async def test_download_rejects_a_non_http_link():
    with pytest.raises(base_module.BaseUnreadable) as err:
        await base_module.fetch_base_docx("file:///etc/hosts", timeout_seconds=5, max_bytes=1024)
    assert err.value.reason == "bad_url"


# ------------------------------------------------- SIM-234: AI review comments


def _with_review_comments(data: bytes, n: int = 2) -> bytes:
    from app.processing import docx_review_comments as C

    plan = C.CommentPlan(tuple(
        C.CommentItem("MEDIUM", f"Fictional gap {i}", "Fictional detail.") for i in range(n)))
    res = C.add_review_comments(data, plan, mark_placeholders=False)
    assert res.applied and res.placed == n
    return res.docx


def _with_lawyer_comments(data: bytes, authors, parent_of_first=False) -> bytes:
    """Append comments by ``authors`` to comments.xml (the first optionally a
    reply to the first AI comment, through commentsExtended)."""
    from lxml import etree

    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    w14 = "http://schemas.microsoft.com/office/word/2010/wordml"
    w15 = "http://schemas.microsoft.com/office/word/2012/wordml"
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    root = etree.fromstring(parts["word/comments.xml"])
    first_ai = next(root.iter(f"{{{w}}}comment"))
    ai_para = "0A000001"
    first_ai.findall(f"{{{w}}}p")[-1].set(f"{{{w14}}}paraId", ai_para)
    ext = []
    for i, author in enumerate(authors):
        c = etree.SubElement(root, f"{{{w}}}comment")
        c.set(f"{{{w}}}id", str(900 + i))
        c.set(f"{{{w}}}author", author)
        p = etree.SubElement(c, f"{{{w}}}p")
        p.set(f"{{{w14}}}paraId", f"0B00000{i}")
        etree.SubElement(etree.SubElement(p, f"{{{w}}}r"), f"{{{w}}}t").text = "Fictional note"
        if i == 0 and parent_of_first:
            ext.append(f'<w15:commentEx w15:paraId="0B00000{i}" w15:paraIdParent="{ai_para}" w15:done="0"/>')
    parts["word/comments.xml"] = etree.tostring(root)
    if ext:
        parts["word/commentsExtended.xml"] = (
            f'<w15:commentsEx xmlns:w15="{w15}">{"".join(ext)}</w15:commentsEx>').encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in parts.items():
            zf.writestr(name, body)
    return out.getvalue()


async def test_ai_comments_do_not_block_and_are_stripped(monkeypatch, fakes):  # AC-26
    from app.processing.docx_review_state import scan_review_state

    _stub_download(monkeypatch, fakes, data=_with_review_comments(_lawyer_docx()))
    base = await base_module.load_revision_base(FAKE_URL)
    assert base.outcome == base_module.OUTCOME_OK
    state = scan_review_state(base.docx_bytes)
    assert state.readable and state.ai_comments == 0 and state.comments == 0
    assert LAWYER_SENTENCE in base.markdown


async def test_refusal_counts_lawyer_comments_only(monkeypatch, fakes):  # AC-27
    _refusal_mode(monkeypatch)
    data = _with_lawyer_comments(
        _with_review_comments(_lawyer_docx(), 3), ["Fictional Lawyer", "Fictional Colleague"])
    _stub_download(monkeypatch, fakes, data=data)
    turn = await _turn(draftId="draft_fictional_1", baseVersion=3, baseDocumentUrl=FAKE_URL)
    assert turn["draftRefusal"] == {"code": "open_changes", "trackedChanges": 0, "comments": 2}
    assert fakes.render_prompts == []


async def test_reply_in_ai_thread_blocks(monkeypatch, fakes):  # AC-28
    _refusal_mode(monkeypatch)
    data = _with_lawyer_comments(
        _with_review_comments(_lawyer_docx(), 1), ["Fictional Lawyer"], parent_of_first=True)
    _stub_download(monkeypatch, fakes, data=data)
    base = await base_module.load_revision_base(FAKE_URL)
    assert base.outcome == base_module.OUTCOME_OPEN_CHANGES
    assert base.refusal() == {"code": "open_changes", "trackedChanges": 0, "comments": 1}


async def test_strip_failure_falls_back_to_clean(monkeypatch, fakes):  # AC-29
    from app.core.config import settings
    from app.processing import docx_review_comments as C
    from app.storage import draft_files

    uploads, exports = [], []

    async def _clean_export(**_kw):
        exports.append(1)
        return "https://storage.example.invalid/drafts/clean.docx"

    monkeypatch.setattr(settings, "draft_revisions_as_tracked_changes", True)
    monkeypatch.setattr(draft_files, "draft_bucket", lambda: "bucket-fictional")
    monkeypatch.setattr(draft_files, "upload_draft_docx", lambda ws, d: uploads.append(d) or "x")
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", _clean_export)
    monkeypatch.setattr(C, "strip_ai_review_comments",
                        lambda _b: C.StripResult(None, C.STRIP_FAILED))
    _stub_download(monkeypatch, fakes, data=_with_review_comments(_lawyer_docx()))

    base = await base_module.load_revision_base(FAKE_URL)
    assert base.outcome == base_module.OUTCOME_OK and base.docx_bytes == b""

    turn = await _turn(draftId="draft_fictional_1", baseVersion=3, baseDocumentUrl=FAKE_URL)
    doc = turn["draftDocument"]
    assert doc["downloadUrl"].endswith("clean.docx") and not doc.get("trackedChanges")
    assert exports == [1] and uploads == []
