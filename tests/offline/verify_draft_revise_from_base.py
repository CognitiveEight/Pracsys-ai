#!/usr/bin/env python3
"""
verify_draft_revise_from_base.py — Offline checks for SIM-219 at the handler.

A DRAFTING_ASSISTANT `user_message_request` that carries `baseDocumentUrl`
must revise the backend's latest .docx (the lawyer's edited version), or
refuse with `draftRefusal` and make no model call at all, chips included.
Exercises the real `_handle_drafting_assistant_message` and the real drafting
agent; only the download, the model, the session store, the .docx export and
the socket are stubbed. No API key, no backend, no network.

Covers:
  1. schema      — the new request fields parse (camelCase and snake_case)
  2. revised     — ai_response carries draftDocument with draftId/baseVersion,
                   built from the lawyer's text; no draftRefusal
  3. refusal     — open changes with DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED
                   off (SIM-245): draftRefusal with counts, no draftDocument,
                   draftStatus ready, no model call, no chips call
  4. unreadable  — base_unreadable refusal, no model call
  5. legacy      — no baseDocumentUrl: nothing downloaded, no new fields
  6. ai_response — every emitted payload validates against AIResponsePayload

SIM-230 (AI review suggestions after every draft):
  7. review     — a delivered draft's ai_response carries draftReview for its
                  version and validates against AIResponsePayload
  8. refusal    — (in group 3) no draftReview and no review model call
  9. view       — a `view` collaborator (cached roster) gets the review with no
                  applyInstruction; the stored review keeps them
 10. apply      — sending a suggestion's applyInstruction back produces version
                  N+1 with its own review
 11. fallback   — the model returns the error sentinel: status partial, free
                  checks only, the draft still delivered
 12. disconnect — the socket reports not delivered: the payload, draftReview
                  included, waits in _pending_ai_responses

SIM-234 (the review as Word comments in the delivered file; flag pinned per group):
 13. comments            — one upload, after the review; the file holds the
                           comments; draftReview.inDocument true; no anchor
 14. comments_off        — flag off (default): exactly SIM-230, no inDocument
 15. comments_timeout    — AI review times out: free-check comments only
 16. comments_cancel     — turn cancelled during the review: no upload
 17. comments_disconnect — undelivered reply buffered with inDocument
 18. comments_stop       — a stop does not cancel the turn; file and reply go out
 19. comments_view       — a view collaborator: same file, no applyInstruction

SIM-237 (advocates on record filled from the firm's directory):
 20. advocate_fill       — advocatesOnRecord fills the slots; no value reaches a
                           model prompt; no token in the reply
 21. advocate_ask        — a pick answers the one question; ai_response carries
                           advocatesOnRecordSelected
 22. advocate_view       — a view collaborator's pick is not sent or saved
 23. advocate_disconnect — the buffered reply keeps advocatesOnRecordSelected
 24. advocate_stop       — a stop does not cancel the drafting turn
 25. advocate_purge      — after the purge sweep no advocate value is held; the
                           session keeps ids and a flag only
 25a. advocate_shared    — owner and an edit collaborator, each with their own
                           junior: same advocates on record, junior slots differ

SIM-239 (sources of the draft's dates and amounts; flag pinned per group):
 26. sources             — ai_response.draftSources validates, found/not_found
                           per fact, draftReview carries unsourced_fact; a
                           second send gets its own version's sources
 27. sources_refusal     — a draftRefusal turn: no draftSources, no evidence read
 28. sources_view        — a view collaborator gets the owner's draftSources; the
                           unsourced_fact item has no applyInstruction
 29. sources_disconnect  — the buffered reply keeps draftSources
 30. sources_stop        — a stop during matching does not cancel the turn

SIM-238 (judgments and sections cited in the draft checked; flag pinned per group;
fake Indian Kanoon functions, Vertex unconfigured, no HTTP):
 31. citations            — draftReview carries a high "not found" judgment item
                            and a medium superseded-code item; only the quoted
                            citation string was searched; no anchor emitted
 32. citations_view       — a view collaborator gets them without applyInstruction
 33. citations_disconnect — the buffered reply keeps the citation items
 34. citations_stop       — a stop during a lookup does not cancel the turn

SIM-245 (revise with pending changes: accept, keep comments; flag on by default):
 35. pending_accepted     — a base with a pending deletion and a lawyer comment
                            (and, separately, the backend's openChanges flag)
                            is revised: draftDocument, no draftRefusal, the
                            count sentence in content, the payload validates

USAGE
    python tests/offline/verify_draft_revise_from_base.py
    python tests/offline/verify_draft_revise_from_base.py --list
"""

import argparse
import asyncio
import importlib
import io
import json
import os
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # repo root

from app.socket.events import event_handler as H  # noqa: E402
from app.socket.schemas import AIResponsePayload, UserMessageRequestPayload  # noqa: E402
from app.processing.docx_generator import render_markdown_to_docx  # noqa: E402
import app.processing.draft_revision_base as B  # noqa: E402
from app.langgraph.drafting_agent import drafting_agent as DA  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.workspace import participants as P  # noqa: E402

_gc = importlib.import_module("app.ai.gemini_client")

RESULTS = []
EMITS = []
MODEL_CALLS = []
CHIP_CALLS = []
DOWNLOADS = []
REVIEW_CALLS = []
# What the fake model returns for the review call (task="draft_review").
REVIEW_RESPONSE = [json.dumps({"suggestions": [{
    "category": "legal_requisite", "severity": "medium",
    "title": "Fictional notice period not stated",
    "detail": "The notice does not state the fictional statutory notice period.",
    "applyInstruction": "Revise the draft to state the notice period in the demand.",
}]})]

WS = "ws_fictional_sim219"
OWNER = "user_fictional_owner"
URL = "https://storage.example.invalid/drafts/ws_fictional/v5.docx?sig=fictional"
LAWYER_SENTENCE = "The sender also demands the return of the fictional delivery challans."
AI_SENTENCE = "Only the assistant's own copy has this sentence."
LAWYER_MD = f"# LEGAL NOTICE\n\n## Facts\n\n{LAWYER_SENTENCE}\n\n| Item | Amount |\n| --- | --- |\n| Principal | 50,000 |\n"
AI_MD = f"# LEGAL NOTICE\n\n## Facts\n\n{AI_SENTENCE}\n"

SESSION = {}


class _FakeSocket:
    # Must return True: SocketClient.emit reports DELIVERY.
    async def emit(self, event, payload):
        EMITS.append((event, payload))
        return True

    async def emit_ai_response(self, payload):
        EMITS.append(("ai_response", payload))
        return True


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("  PASS  " if ok else "  FAIL  ") + name
          + (f"\n        {detail}" if detail and not ok else ""))


def _docx(md=LAWYER_MD, *, tracked=False, comment=False):
    data = render_markdown_to_docx(md, template_docx_bytes=None, title="Legal Notice")
    if not (tracked or comment):
        return data
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    if tracked:
        doc = parts["word/document.xml"].decode("utf-8")
        i = doc.index("<w:sectPr")
        parts["word/document.xml"] = (
            doc[:i] + '<w:p><w:del w:id="9" w:author="Fictional" w:date="2026-11-01T00:00:00Z">'
            "<w:r><w:delText>old</w:delText></w:r></w:del></w:p>" + doc[i:]).encode("utf-8")
    if comment:
        parts["word/comments.xml"] = (
            '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:comment w:id="0" w:author="Fictional"><w:p><w:r><w:t>Check</w:t></w:r></w:p></w:comment>'
            "</w:comments>").encode("utf-8")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, b in parts.items():
            zf.writestr(n, b)
    return out.getvalue()


def _install(base_bytes):
    SESSION.clear()
    SESSION.update({
        "draft_status": "ready", "draft_title": "Legal Notice", "source": "blank",
        "current_draft_version": 4, "last_draft_markdown": AI_MD,
        "last_draft_document": {"title": "Legal Notice", "format": "markdown",
                                "content": AI_MD, "version": 4},
    })

    async def _load(**_kw):
        return SESSION

    async def _save(**_kw):
        return None

    async def _export(**_kw):
        return None

    async def _router(prompt="", *_a, **_kw):
        if _kw.get("task") == "draft_review":
            MODEL_CALLS.append("review")
            REVIEW_CALLS.append(prompt)
            return REVIEW_RESPONSE[0]
        MODEL_CALLS.append("router")
        return json.dumps({"action": "revise_draft",
                           "params": {"revision_instruction": "Add a demand."},
                           "assistant_message": "", "reasoning": "edit"})

    async def _render(prompt="", *_a, **_kw):
        MODEL_CALLS.append("render")
        kept = LAWYER_SENTENCE if LAWYER_SENTENCE in prompt else AI_SENTENCE
        return f"# LEGAL NOTICE\n\n## Facts\n\n{kept}\n\n## Demand\n\nPay in fifteen days.\n"

    async def _fetch(url, **_kw):
        DOWNLOADS.append(url)
        return base_bytes

    async def _chips(**_kw):
        CHIP_CALLS.append(True)
        return []

    DA._load_session_state = _load
    DA._save_session_state = _save
    DA._export_draft_docx = _export
    _gc.gemini_client.generate = _router
    _gc.gemini_client.generate_longform = _render
    B.fetch_base_docx = _fetch
    H._generate_drafting_chips = _chips
    EMITS.clear()
    MODEL_CALLS.clear()
    CHIP_CALLS.clear()
    DOWNLOADS.clear()
    REVIEW_CALLS.clear()


def _payload(**extra):
    body = {
        "content": "Add a demand paragraph.",
        "chatType": "DRAFTING_ASSISTANT",
        "workspaceId": WS,
        "userId": OWNER,
        "chatId": "chat_fictional_sim219",
        "timestamp": "2026-11-17T10:00:00Z",
        "actionableId": "draft_session_fictional",
    }
    body.update(extra)
    return UserMessageRequestPayload(**body)


async def _run(payload):
    await H._handle_drafting_assistant_message(
        payload=payload, workspace_id=WS, user_id=OWNER, chat_id=payload.chatId)
    out = [p for e, p in EMITS if e == "ai_response"]
    return out[-1] if out else None


def check_schema():
    print("\n[1] Schema")
    p = _payload(draftId="d1", baseVersion=5, baseDocumentUrl=URL)
    check("camelCase fields parse", (p.draftId, p.baseVersion, p.baseDocumentUrl) == ("d1", 5, URL))
    s = UserMessageRequestPayload(**{
        "content": "x", "chat_type": "DRAFTING_ASSISTANT", "timestamp": "t",
        "draft_id": "d2", "base_version": 6, "base_document_url": URL})
    check("snake_case aliases parse", (s.draftId, s.baseVersion, s.baseDocumentUrl) == ("d2", 6, URL))
    legacy = _payload()
    check("fields optional", legacy.draftId is None and legacy.baseDocumentUrl is None)
    check("absent fields are None (all three)",
          (legacy.draftId, legacy.baseVersion, legacy.baseDocumentUrl) == (None, None, None))


async def check_revised():
    print("\n[2] Revised from the lawyer's version")
    _install(_docx())
    resp = await _run(_payload(draftId="draft_fictional_7", baseVersion=5, baseDocumentUrl=URL))
    doc = (resp or {}).get("draftDocument") or {}
    check("downloaded once", DOWNLOADS == [URL])
    check("draftDocument built from the lawyer's text", LAWYER_SENTENCE in (doc.get("content") or ""))
    check("draftId echoed", doc.get("draftId") == "draft_fictional_7")
    check("baseVersion echoed", doc.get("baseVersion") == 5)
    check("version is base + 1", doc.get("version") == 6, str(doc.get("version")))
    check("no draftRefusal", "draftRefusal" not in (resp or {}))
    check("payload validates", _validates(resp))


async def check_refusal():
    print("\n[3] Open changes (SIM-245 setting off)")
    settings.draft_revise_with_pending_changes_enabled = False
    try:
        _install(_docx(tracked=True, comment=True))
        resp = await _run(_payload(draftId="draft_fictional_7", baseVersion=5, baseDocumentUrl=URL))
    finally:
        settings.draft_revise_with_pending_changes_enabled = True
    check("draftRefusal open_changes with counts",
          (resp or {}).get("draftRefusal") == {"code": "open_changes", "trackedChanges": 1, "comments": 1},
          json.dumps((resp or {}).get("draftRefusal")))
    check("no draftDocument", "draftDocument" not in (resp or {}))
    check("draftStatus ready", (resp or {}).get("draftStatus") == "ready")
    check("lawyer-facing message", "tracked changes or comments" in ((resp or {}).get("content") or ""))
    check("no model call", MODEL_CALLS == [], str(MODEL_CALLS))
    check("no chips call", CHIP_CALLS == [])
    check("no draftReview (SIM-230)", "draftReview" not in (resp or {}))
    check("no review model call (SIM-230)", REVIEW_CALLS == [])
    check("session draft untouched", SESSION.get("last_draft_markdown") == AI_MD)
    check("payload validates", _validates(resp))


async def check_unreadable():
    print("\n[4] Unreadable base")
    _install(b"<html>expired link</html>")
    resp = await _run(_payload(baseVersion=5, baseDocumentUrl=URL))
    check("draftRefusal base_unreadable", (resp or {}).get("draftRefusal") == {"code": "base_unreadable"})
    check("no draftDocument", "draftDocument" not in (resp or {}))
    check("no model call", MODEL_CALLS == [] and CHIP_CALLS == [])
    check("payload validates", _validates(resp))


async def check_legacy():
    print("\n[5] No baseDocumentUrl")
    _install(_docx())
    resp = await _run(_payload())
    doc = (resp or {}).get("draftDocument") or {}
    check("nothing downloaded", DOWNLOADS == [])
    check("revised from the AI's own copy", AI_SENTENCE in (doc.get("content") or ""))
    check("no new fields", "draftId" not in doc and "baseVersion" not in doc
          and "draftRefusal" not in (resp or {}))
    check("model and chips called as before", "render" in MODEL_CALLS and CHIP_CALLS)
    check("payload validates", _validates(resp))


async def check_review():
    print("\n[7] SIM-230 review on a delivered draft")
    _install(_docx())
    resp = await _run(_payload())
    doc = (resp or {}).get("draftDocument") or {}
    review = (resp or {}).get("draftReview") or {}
    check("draftReview present", bool(review))
    check("review version is the draft's", review.get("version") == doc.get("version") == 5,
          "{} {}".format(review.get("version"), doc.get("version")))
    check("status complete", review.get("status") == "complete")
    check("one review call", len(REVIEW_CALLS) == 1)
    check("AI item carried with its action",
          any(s.get("source") == "ai" and s.get("applyInstruction")
              for s in review.get("suggestions") or []))
    check("stored in the session", (SESSION.get("last_draft_review") or {}).get("version") == 5)
    check("payload validates", _validates(resp))


async def check_view():
    print("\n[9] SIM-230 view collaborator")
    _install(_docx())
    viewer = "user_fictional_viewer"
    hydrate = H.__dict__.get("_hydrate_workspace_caches")

    async def _no_hydrate(*_a, **_kw):
        return None

    H._hydrate_workspace_caches = _no_hydrate
    # The cached roster, set directly so this suite persists nothing.
    P._participants[WS] = {viewer: {"userId": viewer, "name": "", "permission": "view"}}
    try:
        await H.on_user_message_request({
            "content": "Add a demand paragraph.", "chatType": "DRAFTING_ASSISTANT",
            "workspaceId": WS, "userId": OWNER, "chatId": "chat_fictional_sim230_view",
            "timestamp": "2026-11-30T10:00:00Z", "actionableId": "draft_session_fictional",
            "askedBy": {"userId": viewer, "name": ""},
        })
    finally:
        P.clear_participants(WS)
        if hydrate is None:
            H.__dict__.pop("_hydrate_workspace_caches", None)
        else:
            H._hydrate_workspace_caches = hydrate
    out = [p for e, p in EMITS if e == "ai_response"]
    resp = out[-1] if out else {}
    suggestions = (resp.get("draftReview") or {}).get("suggestions") or []
    check("review present for the viewer", bool(suggestions))
    check("no applyInstruction for the viewer",
          all("applyInstruction" not in s for s in suggestions))
    stored = (SESSION.get("last_draft_review") or {}).get("suggestions") or []
    check("stored review keeps its actions",
          bool(stored) and all(s.get("applyInstruction") for s in stored))
    check("payload validates", _validates(resp))


async def check_apply():
    print("\n[10] SIM-230 apply a suggestion")
    _install(_docx())
    first = await _run(_payload())
    suggestion = next(s for s in first["draftReview"]["suggestions"] if s.get("applyInstruction"))
    EMITS.clear()
    second = await _run(_payload(content=suggestion["applyInstruction"]))
    version = first["draftDocument"]["version"]
    check("router routed it to a revision", MODEL_CALLS.count("router") == 2)
    check("version N+1 delivered",
          ((second or {}).get("draftDocument") or {}).get("version") == version + 1)
    check("with its own review",
          ((second or {}).get("draftReview") or {}).get("version") == version + 1)
    check("payload validates", _validates(second))


async def check_fallback():
    print("\n[11] SIM-230 review model error")
    _install(_docx())
    saved = REVIEW_RESPONSE[0]
    REVIEW_RESPONSE[0] = "Error generating response: fictional 503"
    try:
        resp = await _run(_payload())
    finally:
        REVIEW_RESPONSE[0] = saved
    review = (resp or {}).get("draftReview") or {}
    check("draft still delivered", bool((resp or {}).get("draftDocument")))
    check("status partial", review.get("status") == "partial")
    check("free checks only",
          all(s.get("source") == "check" for s in review.get("suggestions") or []))
    check("payload validates", _validates(resp))


async def check_disconnect():
    print("\n[12] SIM-230 undelivered reply")
    _install(_docx())

    class _DroppingSocket(_FakeSocket):
        # Reports NOT delivered, as SocketClient does while disconnected.
        async def emit_ai_response(self, payload):
            EMITS.append(("ai_response", payload))
            return False

    H._socket_client = _DroppingSocket()
    try:
        await _run(_payload())
    finally:
        H._socket_client = _FakeSocket()
    pending = H._pending_ai_responses.pop("chat_fictional_sim219", None) or {}
    check("payload buffered for the reconnect", bool(pending))
    check("buffered payload carries draftReview",
          (pending.get("draftReview") or {}).get("version") == 5)


def _validates(resp):
    if not resp:
        return False
    try:
        AIResponsePayload(**resp)
        return True
    except Exception as e:  # noqa: BLE001
        print("        validation:", type(e).__name__)
        return False


# ---------------------------------------------------------------- SIM-234

UPLOADS = []
TIMELINE = []
FX_DOWNLOAD = "https://storage.example.invalid/drafts/ws_fictional/fx-commented.docx"
# The review's AI item, with the internal anchor quote (never emitted).
ANCHORED_RESPONSE = json.dumps({"suggestions": [{
    "category": "legal_requisite", "severity": "medium",
    "title": "Fictional notice period not stated",
    "detail": "The notice does not state the fictional statutory notice period.",
    "applyInstruction": "Revise the draft to state the notice period in the demand.",
    "anchor": "Pay in fifteen days",
}]})


def _install_comments(base_bytes, *, review_response=ANCHORED_RESPONSE, review_gate=None):
    """_install, plus: the real render of the .docx with the SIM-234 hook,
    and an upload that records the bytes. ``review_gate`` (an awaitable
    factory) runs inside the review call."""
    _install(base_bytes)
    UPLOADS.clear()
    TIMELINE.clear()
    plain_router = _gc.gemini_client.generate

    async def _router(prompt="", *_a, **kw):
        if kw.get("task") == "draft_review":
            MODEL_CALLS.append("review")
            REVIEW_CALLS.append(prompt)
            if review_gate is not None:
                await review_gate()
            TIMELINE.append("review_done")
            return review_response
        return await plain_router(prompt, *_a, **kw)

    async def _export(**kw):
        hook = kw.get("finalize_docx")
        data = render_markdown_to_docx(kw["markdown"], template_docx_bytes=None,
                                       title="Legal Notice")
        if hook is not None:
            data = await hook(data)
        TIMELINE.append("upload")
        UPLOADS.append(data)
        return FX_DOWNLOAD

    _gc.gemini_client.generate = _router
    DA._export_draft_docx = _export


def _ai_comment_count(data):
    from app.processing.docx_review_state import scan_review_state

    return scan_review_state(data).ai_comments


def _no_anchor(obj):
    return "anchor" not in json.dumps(obj, default=str)


async def check_comments():
    print("\n[13] SIM-234 review comments in the delivered file")
    settings.draft_review_docx_comments_enabled = True
    try:
        _install_comments(_docx())
        resp = await _run(_payload())
    finally:
        settings.draft_review_docx_comments_enabled = False
    review = (resp or {}).get("draftReview") or {}
    check("one upload", len(UPLOADS) == 1, str(len(UPLOADS)))
    check("uploaded after the review", TIMELINE == ["review_done", "upload"], str(TIMELINE))
    check("uploaded file holds the review's comments",
          bool(UPLOADS) and _ai_comment_count(UPLOADS[0]) >= len(review.get("suggestions") or []) > 0)
    check("draftReview.inDocument true", review.get("inDocument") is True)
    check("no anchor in the payload", _no_anchor(resp))
    check("no anchor in the session", _no_anchor(SESSION.get("last_draft_review")))
    check("payload validates", _validates(resp))


async def check_comments_off():
    print("\n[14] SIM-234 flag off (default)")
    check("flag defaults to false",
          type(settings).model_fields["draft_review_docx_comments_enabled"].default is False)
    settings.draft_review_docx_comments_enabled = False
    _install_comments(_docx())
    resp = await _run(_payload())
    review = (resp or {}).get("draftReview") or {}
    check("review still delivered (SIM-230)", bool(review.get("suggestions")))
    check("no comments in the file", bool(UPLOADS) and _ai_comment_count(UPLOADS[0]) == 0)
    check("no inDocument", "inDocument" not in review)
    check("no anchor in the payload", _no_anchor(resp))
    check("payload validates", _validates(resp))


async def check_comments_timeout():
    print("\n[15] SIM-234 AI review times out")

    async def _slow():
        await asyncio.sleep(1.0)

    settings.draft_review_docx_comments_enabled = True
    settings.draft_review_timeout_seconds = 0.2
    try:
        _install_comments(_docx(), review_gate=_slow)
        resp = await _run(_payload())
    finally:
        settings.draft_review_docx_comments_enabled = False
        settings.draft_review_timeout_seconds = 5.0
    review = (resp or {}).get("draftReview") or {}
    suggestions = review.get("suggestions") or []
    check("status partial", review.get("status") == "partial")
    check("free checks only", all(s.get("source") == "check" for s in suggestions))
    check("upload still made", len(UPLOADS) == 1)
    placed = _ai_comment_count(UPLOADS[0]) if UPLOADS else 0
    check("inDocument true iff a comment was placed",
          (review.get("inDocument") is True) == (placed > 0), f"placed={placed}")
    check("payload validates", _validates(resp))


async def check_comments_cancel():
    print("\n[16] SIM-234 turn cancelled during the review")
    started = asyncio.Event()

    async def _block():
        started.set()
        await asyncio.sleep(30)

    settings.draft_review_docx_comments_enabled = True
    try:
        _install_comments(_docx(), review_gate=_block)
        task = asyncio.create_task(_run(_payload()))
        await asyncio.wait_for(started.wait(), timeout=10)
        await asyncio.sleep(0.05)  # the export is now waiting on the review
        task.cancel()
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
    finally:
        settings.draft_review_docx_comments_enabled = False
    check("CancelledError propagates", cancelled)
    check("no upload made", UPLOADS == [])
    check("no reply emitted", not [p for e, p in EMITS if e == "ai_response"])


async def check_comments_disconnect():
    print("\n[17] SIM-234 undelivered reply")

    class _DroppingSocket(_FakeSocket):
        async def emit_ai_response(self, payload):
            EMITS.append(("ai_response", payload))
            return False

    settings.draft_review_docx_comments_enabled = True
    H._socket_client = _DroppingSocket()
    try:
        _install_comments(_docx())
        await _run(_payload())
    finally:
        H._socket_client = _FakeSocket()
        settings.draft_review_docx_comments_enabled = False
    pending = H._pending_ai_responses.pop("chat_fictional_sim219", None) or {}
    check("payload buffered for the reconnect", bool(pending))
    check("buffered review carries inDocument",
          (pending.get("draftReview") or {}).get("inDocument") is True)
    check("file uploaded once", len(UPLOADS) == 1)


async def check_comments_stop():
    print("\n[18] SIM-234 stop arrives while the turn waits on the review")

    async def _stop_arrives():
        H._run_epochs[WS] = H._run_epochs.get(WS, 0) + 1

    settings.draft_review_docx_comments_enabled = True
    try:
        _install_comments(_docx(), review_gate=_stop_arrives)
        resp = await _run(_payload())
    finally:
        settings.draft_review_docx_comments_enabled = False
        H._run_epochs.pop(WS, None)
    review = (resp or {}).get("draftReview") or {}
    check("the turn was not cancelled: reply sent", bool(resp))
    check("the file went out with comments",
          len(UPLOADS) == 1 and _ai_comment_count(UPLOADS[0]) > 0)
    check("inDocument true", review.get("inDocument") is True)


async def check_comments_view():
    print("\n[19] SIM-234 view collaborator")
    viewer = "user_fictional_viewer"
    hydrate = H.__dict__.get("_hydrate_workspace_caches")

    async def _no_hydrate(*_a, **_kw):
        return None

    settings.draft_review_docx_comments_enabled = True
    H._hydrate_workspace_caches = _no_hydrate
    P._participants[WS] = {viewer: {"userId": viewer, "name": "", "permission": "view"}}
    try:
        _install_comments(_docx())
        await H.on_user_message_request({
            "content": "Add a demand paragraph.", "chatType": "DRAFTING_ASSISTANT",
            "workspaceId": WS, "userId": OWNER, "chatId": "chat_fictional_sim234_view",
            "timestamp": "2026-12-03T10:00:00Z", "actionableId": "draft_session_fictional",
            "askedBy": {"userId": viewer, "name": ""},
        })
    finally:
        settings.draft_review_docx_comments_enabled = False
        P.clear_participants(WS)
        if hydrate is None:
            H.__dict__.pop("_hydrate_workspace_caches", None)
        else:
            H._hydrate_workspace_caches = hydrate
    out = [p for e, p in EMITS if e == "ai_response"]
    resp = out[-1] if out else {}
    review = resp.get("draftReview") or {}
    check("the same file as the owner gets (one upload)",
          len(UPLOADS) == 1 and (resp.get("draftDocument") or {}).get("downloadUrl") == FX_DOWNLOAD)
    apply_text = b"state the notice period in the demand"
    with zipfile.ZipFile(io.BytesIO(UPLOADS[0] if UPLOADS else b"")) as zf:
        leaked = any(apply_text in zf.read(n) for n in zf.namelist())
    check("no applyInstruction text in any part", not leaked)
    check("inDocument present for the viewer", review.get("inDocument") is True)
    check("no applyInstruction for the viewer",
          all("applyInstruction" not in s for s in review.get("suggestions") or []))
    check("payload validates", _validates(resp))


# ---------------------------------------------------------------- SIM-237

# Fictional advocates; every value is invented.
ADV_LIST = [
    {"advocateId": "adv_fictional_1", "name": "Nirmala Testwala",
     "enrolmentNumber": "D/1111/2001", "barCouncilState": "Delhi",
     "designation": "Senior Advocate", "mobile": "+91 90000 11111",
     "email": "nirmala@example.invalid"},
    {"advocateId": "adv_fictional_2", "name": "Rohan Imaginary",
     "enrolmentNumber": "D/2222/2010", "designation": "Advocate"},
]
ADV_DIRECTORY = [
    {"advocateId": "dir_fictional_1", "name": "Leela Directoria", "designation": "Advocate"},
    {"advocateId": "dir_fictional_2", "name": "Vikram Listwala", "designation": "Advocate"},
]
ADV_VALUES = ["Nirmala Testwala", "D/1111/2001", "nirmala@example.invalid", "9000011111",
              "Rohan Imaginary", "D/2222/2010", "Leela Directoria", "Vikram Listwala"]
ADV_PROMPTS = []
ADV_RENDER_MD = "# LEGAL NOTICE\n\n## Demand\n\nPay in fifteen days.\n\n<Advocate Name>\n\n<Advocate Name 2>\n"


def _adv_leaks(text):
    digits = "".join(ch for ch in (text or "") if ch.isdigit())
    return [v for v in ADV_VALUES if v in (text or "") or (v.isdigit() and v in digits)]


def _install_advocates(*, gathering=False, render_gate=None):
    """_install, plus a render that returns advocate slots and a record of
    every prompt. ``gathering`` puts the session at the open advocate question."""
    from app.processing import advocate_fill as adv

    _install(_docx())
    ADV_PROMPTS.clear()
    generate = _gc.gemini_client.generate

    async def _router(prompt="", *a, **kw):
        ADV_PROMPTS.append(prompt)
        return await generate(prompt, *a, **kw)

    async def _render(prompt="", *_a, **_kw):
        MODEL_CALLS.append("render")
        ADV_PROMPTS.append(prompt)
        if render_gate is not None:
            await render_gate()
        return ADV_RENDER_MD

    _gc.gemini_client.generate = _router
    _gc.gemini_client.generate_longform = _render
    if gathering:
        directory = adv.context_from_request({"advocateDirectory": ADV_DIRECTORY}).directory
        SESSION.update({
            "draft_status": "gathering_info", "current_draft_version": 0,
            "last_draft_markdown": "", "last_draft_document": None, "gathered_facts": {},
            "open_questions": [
                adv.advocate_question(directory),
                {"id": "client_name", "label": "Client Name: Who is the client?",
                 "classification": "Critical"},
            ],
            "advocates_question_asked": True,
        })


async def _run_as(payload_body, viewer=None):
    """The real on_user_message_request; ``viewer`` adds a cached view roster."""
    hydrate = H.__dict__.get("_hydrate_workspace_caches")

    async def _no_hydrate(*_a, **_kw):
        return None

    H._hydrate_workspace_caches = _no_hydrate
    if viewer:
        P._participants[WS] = {viewer: {"userId": viewer, "name": "", "permission": "view"}}
        payload_body = dict(payload_body, askedBy={"userId": viewer, "name": ""})
    try:
        await H.on_user_message_request(payload_body)
    finally:
        P.clear_participants(WS)
        if hydrate is None:
            H.__dict__.pop("_hydrate_workspace_caches", None)
        else:
            H._hydrate_workspace_caches = hydrate
    out = [p for e, p in EMITS if e == "ai_response"]
    return out[-1] if out else {}


def _adv_body(content, chat_id, **extra):
    body = {"content": content, "chatType": "DRAFTING_ASSISTANT", "workspaceId": WS,
            "userId": OWNER, "chatId": chat_id, "timestamp": "2026-12-03T10:00:00Z",
            "actionableId": "draft_session_fictional"}
    body.update(extra)
    return body


async def check_advocate_fill():
    print("\n[20] SIM-237 advocates on record filled in the draft")
    _install_advocates()
    resp = await _run_as(_adv_body("Add a demand paragraph.", "chat_fictional_sim237_fill",
                                   advocatesOnRecord=ADV_LIST))
    content = (resp.get("draftDocument") or {}).get("content") or ""
    check("first and second advocate filled",
          "Nirmala Testwala" in content and "Rohan Imaginary" in content)
    check("no token left in the reply", "{{" not in content and "{{" not in resp.get("content", ""))
    check("no advocate value in any model prompt",
          not any(_adv_leaks(p) for p in ADV_PROMPTS), str([_adv_leaks(p) for p in ADV_PROMPTS]))
    check("no advocatesOnRecordSelected without a pick", "advocatesOnRecordSelected" not in resp)
    check("payload validates", _validates(resp))


async def check_advocate_ask():
    print("\n[21] SIM-237 the pick from the directory")
    _install_advocates(gathering=True)
    resp = await _run_as(_adv_body("2", "chat_fictional_sim237_ask",
                                   advocateDirectory=ADV_DIRECTORY))
    check("advocatesOnRecordSelected carries the picked id",
          resp.get("advocatesOnRecordSelected") == ["dir_fictional_2"],
          str(resp.get("advocatesOnRecordSelected")))
    check("the pick is kept for the session",
          SESSION.get("advocates_on_record_selection") == ["dir_fictional_2"])
    check("the question is closed",
          all(q.get("id") != "advocates_on_record" for q in resp.get("openQuestions") or []))
    check("no directory name in any model prompt", not any(_adv_leaks(p) for p in ADV_PROMPTS))
    check("payload validates", _validates(resp))


async def check_advocate_view():
    print("\n[22] SIM-237 a view collaborator picks")
    from app.processing import advocate_fill as adv

    _install_advocates(gathering=True)
    resp = await _run_as(_adv_body("2", "chat_fictional_sim237_view",
                                   advocateDirectory=ADV_DIRECTORY),
                         viewer="user_fictional_viewer")
    check("no advocatesOnRecordSelected for a viewer", "advocatesOnRecordSelected" not in resp)
    check("the reply says the pick was not saved",
          adv.ADVOCATE_VIEW_ONLY_NOTICE in (resp.get("content") or ""))
    check("the pick is not kept for the session",
          "advocates_on_record_selection" not in SESSION)
    check("payload validates", _validates(resp))


async def check_advocate_disconnect():
    print("\n[23] SIM-237 undelivered reply keeps the pick")
    _install_advocates(gathering=True)

    class _DroppingSocket(_FakeSocket):
        async def emit_ai_response(self, payload):
            EMITS.append(("ai_response", payload))
            return False

    H._socket_client = _DroppingSocket()
    try:
        await _run_as(_adv_body("1", "chat_fictional_sim237_drop",
                                advocateDirectory=ADV_DIRECTORY))
    finally:
        H._socket_client = _FakeSocket()
    pending = H._pending_ai_responses.pop("chat_fictional_sim237_drop", None) or {}
    check("payload buffered for the reconnect", bool(pending))
    check("buffered payload carries advocatesOnRecordSelected",
          pending.get("advocatesOnRecordSelected") == ["dir_fictional_1"])


async def check_advocate_stop():
    print("\n[24] SIM-237 a stop does not cancel the drafting turn")

    async def _stop_arrives():
        H._run_epochs[WS] = H._run_epochs.get(WS, 0) + 1

    _install_advocates(render_gate=_stop_arrives)
    try:
        resp = await _run_as(_adv_body("Add a demand paragraph.", "chat_fictional_sim237_stop",
                                       advocatesOnRecord=ADV_LIST))
    finally:
        H._run_epochs.pop(WS, None)
    content = (resp.get("draftDocument") or {}).get("content") or ""
    check("reply sent with the filled draft", "Nirmala Testwala" in content)


async def check_advocate_purge():
    print("\n[25] SIM-237 nothing to purge: no advocate value outside the session")
    from app.langgraph import drafting_agent as da_module

    _install_advocates()
    await _run_as(_adv_body("Add a demand paragraph.", "chat_fictional_sim237_purge",
                            advocatesOnRecord=ADV_LIST, advocateDirectory=ADV_DIRECTORY))
    check("turn context cleared", da_module._TURN_ADVOCATES.get() is None)
    # The delivered reply (which holds the filled draft) sits in the chat
    # caches like any draft text; the workspace purge's sweep must reach it.
    H._clear_workspace_memory(WS)
    held = repr({k: v for k, v in vars(H).items() if k != "_socket_client"})
    check("no advocate value in the handler's caches after the purge sweep",
          not _adv_leaks(held), str(_adv_leaks(held)))
    stored = {k: v for k, v in SESSION.items() if "advocate" in k.lower()}
    check("the session keeps ids and a flag only",
          not _adv_leaks(repr(stored)) and set(stored) <= {
              "advocates_on_record_selection", "advocates_question_asked"})


# AC-32: two fictional juniors, one per user on the shared case.
ADV_JUNIOR_OWNER = {"name": "Arjun Juniorly", "enrolmentNumber": "D/4444/2022",
                    "designation": "Advocate"}
ADV_JUNIOR_EDITOR = {"name": "Meera Assistwala", "enrolmentNumber": "D/8888/2023",
                     "designation": "Advocate"}
ADV_SHARED_MD = ("# LEGAL NOTICE\n\n## Demand\n\nPay in fifteen days.\n\n<Advocate Name>\n\n"
                 "<Advocate Name 2>\n\nThrough <Through>\n")


async def check_advocate_shared():
    print("\n[25a] SIM-237 owner and edit collaborator draft on a shared case")
    editor = "user_fictional_editor"
    drafts = {}
    for who, junior in ((OWNER, ADV_JUNIOR_OWNER), (editor, ADV_JUNIOR_EDITOR)):
        _install_advocates()

        async def _render(prompt="", *_a, **_kw):
            MODEL_CALLS.append("render")
            ADV_PROMPTS.append(prompt)
            return ADV_SHARED_MD

        _gc.gemini_client.generate_longform = _render
        body = _adv_body("Add a demand paragraph.", "chat_fictional_sim237_shared",
                         advocatesOnRecord=ADV_LIST, assistingAdvocate=junior)
        hydrate = H.__dict__.get("_hydrate_workspace_caches")

        async def _no_hydrate(*_a, **_kw):
            return None

        H._hydrate_workspace_caches = _no_hydrate
        P._participants[WS] = {editor: {"userId": editor, "name": "", "permission": "edit"}}
        if who != OWNER:
            body["askedBy"] = {"userId": editor, "name": ""}
        try:
            await H.on_user_message_request(body)
        finally:
            P.clear_participants(WS)
            if hydrate is None:
                H.__dict__.pop("_hydrate_workspace_caches", None)
            else:
                H._hydrate_workspace_caches = hydrate
        out = [p for e, p in EMITS if e == "ai_response"]
        resp = out[-1] if out else {}
        drafts[who] = (resp.get("draftDocument") or {}).get("content") or ""
        check(f"{'owner' if who == OWNER else 'editor'}: payload validates", _validates(resp))
    owner_md, editor_md = drafts[OWNER], drafts[editor]
    check("both drafts carry the same advocates on record",
          all("Nirmala Testwala" in d and "Rohan Imaginary" in d for d in (owner_md, editor_md)))
    check("each junior slot holds that user's own junior",
          "Through Arjun Juniorly" in owner_md and "Through Meera Assistwala" in editor_md
          and "Meera Assistwala" not in owner_md and "Arjun Juniorly" not in editor_md)
    check("only the junior slots differ",
          bool(owner_md) and owner_md.replace("Arjun Juniorly", "J")
          == editor_md.replace("Meera Assistwala", "J"))
    check("no junior value in any model prompt",
          not any(j in p for p in ADV_PROMPTS for j in ("Arjun Juniorly", "Meera Assistwala")))

# ---------------------------------------------------------------- SIM-239

SOURCES_MD = (
    "# LEGAL NOTICE\n\n## Facts\n\nThe fictional goods were delivered on 03.03.2026 against "
    "invoice FW-0001 for Rs. 1,20,000/-.\n\nA further Rs. 7,777 was promised on 15.04.2026."
    "\n\n## Demand\n\nPay in fifteen days.\n"
)
SOURCES_EVIDENCE = [{
    "content": "--- Page 2 ---\nFictional Widgets delivered the goods on 03.03.2026 against "
               "invoice FW-0001 for Rs 1,20,000.",
    "original_document_id": "invoice_doc", "document_id": "invoice_doc_chunk_0",
    "metadata": {"page_start": 2, "page_end": 2},
}]
EVIDENCE_READS = []


def _install_sources(base_bytes, *, before_read=None):
    """_install, plus a render with dates and amounts and a stubbed evidence
    read (``attributor_for``) over one fictional passage."""
    import app.rag.attribution as A
    from app.rag.attribution import Attributor

    _install(base_bytes)
    EVIDENCE_READS.clear()

    async def _render(prompt="", *_a, **_kw):
        MODEL_CALLS.append("render")
        return SOURCES_MD

    async def _for(_ws):
        EVIDENCE_READS.append(True)
        if before_read is not None:
            await before_read()
        return Attributor(SOURCES_EVIDENCE, {"invoice_doc": 1}, {"invoice_doc": "invoice.pdf"})

    _gc.gemini_client.generate_longform = _render
    A.attributor_for = _for


def _sources_on(on=True):
    settings.draft_sources_enabled = on
    settings.draft_sources_timeout_seconds = 5.0


def _unsourced(resp):
    return [s for s in ((resp or {}).get("draftReview") or {}).get("suggestions") or []
            if s.get("category") == "unsourced_fact"]


async def check_sources():
    print("\n[26] SIM-239 draftSources on a delivered draft (and a second send)")
    _sources_on()
    try:
        _install_sources(_docx())
        first = await _run(_payload())
        EMITS.clear()
        second = await _run(_payload())
    finally:
        _sources_on(False)
    doc = (first or {}).get("draftDocument") or {}
    items = (first or {}).get("draftSources") or []
    check("draftSources present", len(items) == 4, str(len(items)))
    check("statuses per fact",
          [(i["kind"], i["status"]) for i in items] == [
              ("date", "found"), ("amount", "found"), ("amount", "not_found"),
              ("date", "not_found")])
    check("text is content[start:end]",
          all(doc.get("content", "")[i["start"]:i["end"]] == i["text"] for i in items))
    src = (items[0] if items else {}).get("source") or {}
    check("found source carries page and file",
          src.get("page") == 2 and src.get("fileName") == "invoice.pdf")
    check("ids follow the version", [i["id"] for i in items][:1] == ["f5-1"])
    check("draftReview carries unsourced_fact", len(_unsourced(first)) == 1)
    check("payload validates", _validates(first))
    ids2 = [i["id"] for i in (second or {}).get("draftSources") or []]
    check("second send: its own version's sources",
          ((second or {}).get("draftDocument") or {}).get("version") == 6 and ids2[:1] == ["f6-1"],
          str(ids2[:1]))
    check("second send validates", _validates(second))


async def check_sources_refusal():
    print("\n[27] SIM-239 refusal turn")
    _sources_on()
    settings.draft_revise_with_pending_changes_enabled = False
    try:
        _install_sources(_docx(tracked=True, comment=True))
        resp = await _run(_payload(draftId="draft_fictional_7", baseVersion=5, baseDocumentUrl=URL))
    finally:
        _sources_on(False)
        settings.draft_revise_with_pending_changes_enabled = True
    check("draftRefusal sent", bool((resp or {}).get("draftRefusal")))
    check("no draftSources", "draftSources" not in (resp or {}))
    check("no evidence read", EVIDENCE_READS == [])
    check("payload validates", _validates(resp))


async def check_sources_view():
    print("\n[28] SIM-239 view collaborator")
    viewer = "user_fictional_viewer"
    hydrate = H.__dict__.get("_hydrate_workspace_caches")

    async def _no_hydrate(*_a, **_kw):
        return None

    _sources_on()
    try:
        _install_sources(_docx())
        owner = await _run(_payload())
        _install_sources(_docx())
        H._hydrate_workspace_caches = _no_hydrate
        P._participants[WS] = {viewer: {"userId": viewer, "name": "", "permission": "view"}}
        await H.on_user_message_request({
            "content": "Add a demand paragraph.", "chatType": "DRAFTING_ASSISTANT",
            "workspaceId": WS, "userId": OWNER, "chatId": "chat_fictional_sim239_view",
            "timestamp": "2026-12-03T10:00:00Z", "actionableId": "draft_session_fictional",
            "askedBy": {"userId": viewer, "name": ""},
        })
    finally:
        _sources_on(False)
        P.clear_participants(WS)
        if hydrate is None:
            H.__dict__.pop("_hydrate_workspace_caches", None)
        else:
            H._hydrate_workspace_caches = hydrate
    out = [p for e, p in EMITS if e == "ai_response"]
    resp = out[-1] if out else {}
    check("viewer gets the owner's draftSources",
          bool(resp.get("draftSources"))
          and resp.get("draftSources") == (owner or {}).get("draftSources"))
    check("unsourced_fact item without applyInstruction",
          bool(_unsourced(resp)) and all("applyInstruction" not in s for s in _unsourced(resp)))
    check("owner's item keeps its applyInstruction",
          bool(_unsourced(owner)) and all(s.get("applyInstruction") for s in _unsourced(owner)))
    check("payload validates", _validates(resp))


async def check_sources_disconnect():
    print("\n[29] SIM-239 undelivered reply")

    class _DroppingSocket(_FakeSocket):
        async def emit_ai_response(self, payload):
            EMITS.append(("ai_response", payload))
            return False

    _sources_on()
    H._socket_client = _DroppingSocket()
    try:
        _install_sources(_docx())
        await _run(_payload())
    finally:
        H._socket_client = _FakeSocket()
        _sources_on(False)
    pending = H._pending_ai_responses.pop("chat_fictional_sim219", None) or {}
    check("payload buffered for the reconnect", bool(pending))
    check("buffered payload carries draftSources", len(pending.get("draftSources") or []) == 4)


async def check_sources_stop():
    print("\n[30] SIM-239 stop arrives during matching")
    from app.socket.handlers.run_control import CANCELLABLE_RUN_EVENTS

    async def _stop_arrives():
        H._run_epochs[WS] = H._run_epochs.get(WS, 0) + 1

    _sources_on()
    try:
        _install_sources(_docx(), before_read=_stop_arrives)
        resp = await _run(_payload())
    finally:
        _sources_on(False)
        H._run_epochs.pop(WS, None)
    check("user_message_request is not cancellable",
          "user_message_request" not in CANCELLABLE_RUN_EVENTS)
    check("the turn was not cancelled: reply sent", bool(resp))
    check("the reply carries draftSources", len((resp or {}).get("draftSources") or []) == 4)


# ---------------------------------------------------------------- SIM-238

CITE_MD = (
    "# WRITTEN SUBMISSIONS\n\n## Facts\n\n"
    "As held in Fictitia Traders v. Imaginaria Logistics, (2031) 4 SCC 999, the duty applies.\n\n"
    "The accused acted under Section 34 of the Indian Penal Code.\n\n"
    "## Demand\n\nPay in fifteen days.\n"
)
KANOON_QUERIES = []


def _install_citations(base_bytes, *, before_search=None):
    """_install, plus a render that cites a judgment and an IPC section, and
    fake Indian Kanoon search/fetch functions (the source answers, nothing
    matches). Vertex is left unconfigured; no HTTP is made."""
    import app.langgraph.draft_citation_check as C
    import app.search.case_law_finder as CLF

    _install(base_bytes)
    C.reset_state()
    KANOON_QUERIES.clear()

    async def _render(prompt="", *_a, **_kw):
        MODEL_CALLS.append("render")
        return CITE_MD

    async def _search(query, *, limit=8):
        KANOON_QUERIES.append(query)
        if before_search is not None:
            await before_search()
        return [], True, 200

    async def _fetch(url, *, max_chars=14000):
        return "", True, 200

    _gc.gemini_client.generate_longform = _render
    CLF.search_indiankanoon_with_status = _search
    CLF.fetch_judgment_text_with_status = _fetch


def _citations_on(on=True):
    settings.draft_citation_check_enabled = on
    settings.draft_citation_check_timeout_seconds = 5.0
    settings.draft_citation_kanoon_min_interval_seconds = 0.0
    settings.draft_citation_model_extract_enabled = False
    settings.gcp_project_id = ""
    settings.vertex_search_data_store_id = ""


def _citation_items(resp):
    return [s for s in ((resp or {}).get("draftReview") or {}).get("suggestions") or []
            if s.get("category") == "citation"]


async def check_citations():
    print("\n[31] SIM-238 citation items on a delivered draft")
    _citations_on()
    try:
        _install_citations(_docx())
        resp = await _run(_payload())
    finally:
        _citations_on(False)
    items = _citation_items(resp)
    titles = [s.get("title") for s in items]
    check("judgment not found: high item",
          any(s.get("severity") == "high" and s.get("title") == "Citation not found: (2031) 4 SCC 999"
              for s in items), str(titles))
    check("superseded IPC: medium item",
          any(s.get("severity") == "medium" and "Indian Penal Code" in s.get("title", "")
              for s in items), str(titles))
    check("all source=check", bool(items) and all(s.get("source") == "check" for s in items))
    check("only the citation string was sent",
          KANOON_QUERIES == ['"(2031) 4 SCC 999"'], str(KANOON_QUERIES))
    check("no anchor emitted", "anchor" not in json.dumps(resp or {}))
    check("stored with the session review",
          len(_citation_items({"draftReview": SESSION.get("last_draft_review")})) == len(items))
    check("payload validates", _validates(resp))


async def check_citations_view():
    print("\n[32] SIM-238 view collaborator")
    viewer = "user_fictional_viewer"
    hydrate = H.__dict__.get("_hydrate_workspace_caches")

    async def _no_hydrate(*_a, **_kw):
        return None

    _citations_on()
    try:
        _install_citations(_docx())
        H._hydrate_workspace_caches = _no_hydrate
        P._participants[WS] = {viewer: {"userId": viewer, "name": "", "permission": "view"}}
        await H.on_user_message_request({
            "content": "Add a demand paragraph.", "chatType": "DRAFTING_ASSISTANT",
            "workspaceId": WS, "userId": OWNER, "chatId": "chat_fictional_sim238_view",
            "timestamp": "2026-12-03T10:00:00Z", "actionableId": "draft_session_fictional",
            "askedBy": {"userId": viewer, "name": ""},
        })
    finally:
        _citations_on(False)
        P.clear_participants(WS)
        if hydrate is None:
            H.__dict__.pop("_hydrate_workspace_caches", None)
        else:
            H._hydrate_workspace_caches = hydrate
    out = [p for e, p in EMITS if e == "ai_response"]
    resp = out[-1] if out else {}
    items = _citation_items(resp)
    check("citation items present for the viewer", bool(items))
    check("no applyInstruction for the viewer", all("applyInstruction" not in s for s in items))
    stored = _citation_items({"draftReview": SESSION.get("last_draft_review")})
    check("stored review keeps the actions",
          bool(stored) and all(s.get("applyInstruction") for s in stored))
    check("payload validates", _validates(resp))


async def check_citations_disconnect():
    print("\n[33] SIM-238 undelivered reply")

    class _DroppingSocket(_FakeSocket):
        async def emit_ai_response(self, payload):
            EMITS.append(("ai_response", payload))
            return False

    _citations_on()
    H._socket_client = _DroppingSocket()
    try:
        _install_citations(_docx())
        await _run(_payload())
    finally:
        H._socket_client = _FakeSocket()
        _citations_on(False)
    pending = H._pending_ai_responses.pop("chat_fictional_sim219", None) or {}
    check("payload buffered for the reconnect", bool(pending))
    check("buffered payload carries the citation items", bool(_citation_items(pending)))


async def check_citations_stop():
    print("\n[34] SIM-238 stop arrives during a lookup")
    from app.socket.handlers.run_control import CANCELLABLE_RUN_EVENTS

    async def _stop_arrives():
        H._run_epochs[WS] = H._run_epochs.get(WS, 0) + 1

    _citations_on()
    try:
        _install_citations(_docx(), before_search=_stop_arrives)
        resp = await _run(_payload())
    finally:
        _citations_on(False)
        H._run_epochs.pop(WS, None)
    check("user_message_request is not cancellable",
          "user_message_request" not in CANCELLABLE_RUN_EVENTS)
    check("the turn was not cancelled: reply sent", bool(resp))
    check("the reply carries the citation items", bool(_citation_items(resp)))

async def check_pending_accepted():
    print("\n[35] SIM-245 pending changes accepted, comments kept")
    _install(_docx(tracked=True, comment=True))
    resp = await _run(_payload(draftId="draft_fictional_7", baseVersion=5, baseDocumentUrl=URL))
    content = (resp or {}).get("content") or ""
    doc = (resp or {}).get("draftDocument") or {}
    check("downloaded once", DOWNLOADS == [URL])
    check("no draftRefusal", "draftRefusal" not in (resp or {}))
    check("draftDocument from the lawyer's text", LAWYER_SENTENCE in (doc.get("content") or ""))
    check("count sentence in content",
          content.rstrip().endswith("1 pending change was accepted before revising."),
          content[-80:])
    check("count sentence not in the draft body",
          "accepted before revising" not in (doc.get("content") or ""))
    check("render model called", "render" in MODEL_CALLS, str(MODEL_CALLS))
    check("payload validates", _validates(resp))

    # The backend's own openChanges flag no longer refuses before download.
    _install(_docx(tracked=True, comment=True))
    resp = await _run(_payload(draftId="draft_fictional_7", latestVersion={
        "version": 5, "url": URL, "openChanges": "open"}))
    check("backend openChanges flag: downloaded, not refused",
          DOWNLOADS == [URL] and "draftRefusal" not in (resp or {}),
          json.dumps((resp or {}).get("draftRefusal")))
    check("backend openChanges flag: payload validates", _validates(resp))


CHECKS = [
    ("schema", check_schema),
    ("revised", check_revised),
    ("refusal", check_refusal),
    ("unreadable", check_unreadable),
    ("legacy", check_legacy),
    ("review", check_review),
    ("view", check_view),
    ("apply", check_apply),
    ("fallback", check_fallback),
    ("disconnect", check_disconnect),
    ("comments", check_comments),
    ("comments_off", check_comments_off),
    ("comments_timeout", check_comments_timeout),
    ("comments_cancel", check_comments_cancel),
    ("comments_disconnect", check_comments_disconnect),
    ("comments_stop", check_comments_stop),
    ("comments_view", check_comments_view),
    ("advocate_fill", check_advocate_fill),
    ("advocate_ask", check_advocate_ask),
    ("advocate_view", check_advocate_view),
    ("advocate_disconnect", check_advocate_disconnect),
    ("advocate_stop", check_advocate_stop),
    ("advocate_purge", check_advocate_purge),
    ("advocate_shared", check_advocate_shared),
    ("sources", check_sources),
    ("sources_refusal", check_sources_refusal),
    ("sources_view", check_sources_view),
    ("sources_disconnect", check_sources_disconnect),
    ("sources_stop", check_sources_stop),
    ("citations", check_citations),
    ("citations_view", check_citations_view),
    ("citations_disconnect", check_citations_disconnect),
    ("citations_stop", check_citations_stop),
    ("pending_accepted", check_pending_accepted),
]


async def main():
    H._socket_client = _FakeSocket()
    # Pin the SIM-230 settings so a local .env cannot change the result.
    settings.draft_review_enabled = True
    settings.draft_review_ai_enabled = True
    settings.draft_review_timeout_seconds = 5.0
    # SIM-234: off unless a comments group turns it on (default false).
    settings.draft_review_docx_comments_enabled = False
    # SIM-237: on (its default), so the advocate groups run whatever .env says.
    settings.advocate_profile_fill_enabled = True
    # SIM-239: off unless a sources group turns it on (default false).
    settings.draft_sources_enabled = False
    settings.draft_sources_docx_comments_enabled = False
    # SIM-238: off unless a citations group turns it on (default false).
    settings.draft_citation_check_enabled = False
    # SIM-245: on (its default); the refusal groups turn it off.
    settings.draft_revise_with_pending_changes_enabled = True
    for _, fn in CHECKS:
        if asyncio.iscoroutinefunction(fn):
            await fn()
        else:
            fn()
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:")
        for n in failed:
            print(f"  - {n}")
        return 1
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list the check groups and exit")
    args = ap.parse_args()
    if args.list:
        for name, _ in CHECKS:
            print(name)
        sys.exit(0)
    sys.exit(asyncio.run(main()))
