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
  3. refusal     — open changes: draftRefusal with counts, no draftDocument,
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
    print("\n[3] Open changes")
    _install(_docx(tracked=True, comment=True))
    resp = await _run(_payload(draftId="draft_fictional_7", baseVersion=5, baseDocumentUrl=URL))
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
]


async def main():
    H._socket_client = _FakeSocket()
    # Pin the SIM-230 settings so a local .env cannot change the result.
    settings.draft_review_enabled = True
    settings.draft_review_ai_enabled = True
    settings.draft_review_timeout_seconds = 5.0
    # SIM-234: off unless a comments group turns it on (default false).
    settings.draft_review_docx_comments_enabled = False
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
