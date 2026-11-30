#!/usr/bin/env python3
"""
verify_draft_compare.py — Offline checks for `draft_compare_request` (SIM-229).

The backend asks the AI to compare two saved versions of a draft. The AI
answers with `draft_compare_response`, always, success or failure.

Exercises the real handler through `event_handler.handle(...)`, the real
diff and the real .docx reader; only the socket, the version download
(`fetch_base_docx`) and the model call (`gemini_client.generate`) are stubbed.
No API key, no backend, no bucket, no billed call. Fictional text only.

Covers:
  1. links          — two link sides → ok, echo, blocks, stats, summary
  2. inline         — Markdown and editor HTML sides → ok
  3. digest         — bytes that do not match sha256 → digest_mismatch + side
  4. unreadable     — download error, not a .docx, empty body → base_unreadable
  5. too_large      — download over the cap, text over the cap, response over the cap
  6. invalid        — bad payloads → invalid_request; no requestId → silent
  7. in_flight      — a re-send while running is swallowed (one run)
  8. cached         — a re-send after the answer is replayed (ok and error),
                      including after an undelivered first emit
  9. summary_fail   — error sentinel / timeout / bad JSON → diff with `failed`
 10. no_model       — summarize=false, summary disabled, no changes: no call
 11. metadata       — the cost block only when a model was called
 12. purge          — pending purge refused (not revoked); purge mid-run; sweep
 13. stop           — a stop neither cancels nor fences the comparison
 14. timeout        — a run past DRAFT_COMPARE_TIMEOUT_SECONDS → timeout
 15. logs           — no draft text, span, summary, link or digest in any line
 16. open_changes   — a version with open tracked changes is compared; counts logged

USAGE
    python tests/offline/verify_draft_compare.py            # run everything
    python tests/offline/verify_draft_compare.py --list     # show the check names
"""

import argparse
import asyncio
import hashlib
import io
import json
import os
import sys
import time
import uuid
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # repo root

from loguru import logger  # noqa: E402

from app.ai.gemini_client import gemini_client  # noqa: E402
from app.ai.usage import record_usage  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.processing import draft_revision_base as B  # noqa: E402
from app.processing.docx_generator import render_markdown_to_docx  # noqa: E402
from app.socket.events import event_handler as H  # noqa: E402
from app.socket.handlers import run_control  # noqa: E402

EVENT = "draft_compare_request"
RESPONSE = "draft_compare_response"

RESULTS = []
EMITS = []
FETCHES = []
MODEL_CALLS = []
LOG_LINES = []

RUN_ID = uuid.uuid4().hex[:10]
OWNER = "68b0e1f8d3a9c4b2e1f0bbbb"
SECRET_WORD = "Quillfeather"  # appears only in the draft text
SUMMARY_WORD = "Marrowdale"  # appears only in the model's summary text
LINK_V2 = "https://storage.example.invalid/drafts/v2.docx?X-Goog-Signature=SIGNATUREVALUE2"
LINK_V5 = "https://storage.example.invalid/drafts/v5.docx?X-Goog-Signature=SIGNATUREVALUE5"

LEFT_MD = f"""# LEGAL NOTICE

My client {SECRET_WORD} Traders states as follows.

1. The fictional goods were supplied in March.
2. The sum of Rs. 1,00,000 remains unpaid.

You are called upon to pay within 15 days.
"""

RIGHT_MD = f"""# LEGAL NOTICE

My client {SECRET_WORD} Traders states as follows.

1. The fictional goods were supplied in March.
2. The sum of Rs. 1,50,000 remains unpaid.
3. Interest at 18% per annum is also due.

You are called upon to pay within 15 days.
"""

RIGHT_HTML = f"""<h1>LEGAL NOTICE</h1>
<p>My client {SECRET_WORD} Traders states as follows.</p>
<ol><li>The fictional goods were supplied in March.</li>
<li>The sum of Rs. 1,50,000 remains unpaid.</li></ol>
<p>You are called upon to pay within 15 days.</p><script>alert(1)</script>"""


def _docx(md, *, tracked=False):
    data = render_markdown_to_docx(md, template_docx_bytes=None, title="Legal Notice")
    if not tracked:
        return data
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    doc = parts["word/document.xml"].decode("utf-8")
    i = doc.index("<w:sectPr")
    parts["word/document.xml"] = (
        doc[:i] + '<w:p><w:del w:id="9" w:author="Fictional" w:date="2026-11-01T00:00:00Z">'
        "<w:r><w:delText>old</w:delText></w:r></w:del></w:p>" + doc[i:]).encode("utf-8")
    parts["word/comments.xml"] = (
        '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:comment w:id="0" w:author="Fictional"><w:p><w:r><w:t>Check</w:t></w:r></w:p>'
        "</w:comment></w:comments>").encode("utf-8")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, b in parts.items():
            zf.writestr(n, b)
    return out.getvalue()


DOCX_V2 = _docx(LEFT_MD)
DOCX_V5 = _docx(RIGHT_MD)
SHA_V2 = hashlib.sha256(DOCX_V2).hexdigest()
SHA_V5 = hashlib.sha256(DOCX_V5).hexdigest()

# What the stubbed download serves, per link; a value may be an exception.
FILES = {LINK_V2: DOCX_V2, LINK_V5: DOCX_V5}
FETCH_MODE = {"sleep": 0.0, "gate": None}


async def _fake_fetch(url, *, timeout_seconds, max_bytes):
    FETCHES.append(url)
    if FETCH_MODE["gate"] is not None:
        await FETCH_MODE["gate"].wait()
    if FETCH_MODE["sleep"]:
        await asyncio.sleep(FETCH_MODE["sleep"])
    value = FILES.get(url)
    if isinstance(value, BaseException):
        raise value
    if value is None:
        raise B.BaseUnreadable("http_404")
    if len(value) > max_bytes:
        raise B.BaseUnreadable("too_large")
    return value


B.fetch_base_docx = _fake_fetch

# Model stub: returns MODEL["reply"] (str or callable), records usage.
MODEL = {"reply": None, "sleep": 0.0, "tokens": (900, 150)}


def _good_summary():
    return json.dumps({
        "overview": f"The {SUMMARY_WORD} overview: the unpaid sum rose and a clause was added.",
        "materialChanges": [
            {"blockIndex": 3, "category": "amounts",
             "description": "The unpaid sum changed from Rs. 1,00,000 to Rs. 1,50,000."},
        ],
    })


async def _fake_generate(prompt, **kwargs):
    MODEL_CALLS.append({"prompt": prompt, **kwargs})
    if MODEL["sleep"]:
        await asyncio.sleep(MODEL["sleep"])
    record_usage(*MODEL["tokens"], model=settings.gemini_model)
    reply = MODEL["reply"]
    return reply() if callable(reply) else (reply if reply is not None else _good_summary())


gemini_client.generate = _fake_generate


class _FakeSocket:
    # Must return True: SocketClient.emit reports DELIVERY.
    def __init__(self):
        self.fail_next = 0

    async def emit(self, event, payload):
        EMITS.append((event, payload))
        if self.fail_next:
            self.fail_next -= 1
            return False
        return True

    async def emit_ai_response(self, payload):
        EMITS.append(("ai_response", payload))
        return True


SOCKET = _FakeSocket()
H.set_socket_client(SOCKET)


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("  PASS  " if ok else "  FAIL  ") + name
          + (f"\n        {detail}" if detail and not ok else ""))


def _ws(name):
    return f"{name}{RUN_ID}"


def _link_side(version, url, sha):
    return {"version": version, "url": url, "sha256": sha}


def _req(ws, rid=None, **over):
    body = {
        "requestId": rid or f"dcr_{uuid.uuid4().hex[:8]}",
        "workspaceId": ws,
        "userId": OWNER,
        "draftId": "user_draft_0001",
        "left": _link_side(2, LINK_V2, SHA_V2),
        "right": _link_side(5, LINK_V5, SHA_V5),
        "summarize": True,
        "timestamp": "2026-11-30T10:00:00.000Z",
    }
    body.update(over)
    return body


def _responses(rid=None):
    return [p for e, p in EMITS if e == RESPONSE and (rid is None or p.get("requestId") == rid)]


async def _settle(timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        pending = [t for t in list(H._background_tasks) if not t.done()]
        if not pending:
            return
        await asyncio.wait(pending, timeout=0.2)


async def _one(body):
    await H.handle(EVENT, body)
    await _settle()
    return (_responses(body["requestId"]) or [{}])[0]


def _reset():
    EMITS.clear()
    FETCHES.clear()
    MODEL_CALLS.clear()
    MODEL.update(reply=None, sleep=0.0, tokens=(900, 150))
    FETCH_MODE.update(sleep=0.0, gate=None)
    FILES.clear()
    FILES.update({LINK_V2: DOCX_V2, LINK_V5: DOCX_V5})
    SOCKET.fail_next = 0


def _side_text(block, side):
    spans = block.get(side + "Spans")
    if spans is not None:
        return "".join(s["text"] for s in spans)
    if block.get("kind") == "equal":
        return block.get("left", "")
    return block.get(side, "")


# ---------------------------------------------------------------------------


async def check_links():
    print("\n[1] Two link sides")
    _reset()
    ws = _ws("dcrlinks")
    body = _req(ws)
    logs_before = len(LOG_LINES)
    r = await _one(body)
    summary_lines = [ln for ln in LOG_LINES[logs_before:] if "draft_compare status=" in ln]
    check("exactly one summary log line", len(summary_lines) == 1, str(len(summary_lines)))
    check("exactly one response", len(_responses(body["requestId"])) == 1)
    check("status ok, no errorCode", r.get("status") == "ok" and "errorCode" not in r, str(r)[:300])
    check("ids echoed",
          all(r.get(k) == body[k] for k in ("requestId", "workspaceId", "draftId")))
    check("versions echoed", r.get("leftVersion") == 2 and r.get("rightVersion") == 5, str(r)[:200])
    blocks = r.get("blocks") or []
    kinds = [b["kind"] for b in blocks]
    check("one changed and one inserted block, rest equal",
          kinds.count("changed") == 1 and kinds.count("inserted") == 1
          and kinds.count("deleted") == 0, str(kinds))
    changed = next((b for b in blocks if b["kind"] == "changed"), {})
    check("changed amount highlighted whole",
          {"text": "1,00,000", "op": "delete"} in changed.get("leftSpans", [])
          and {"text": "1,50,000", "op": "insert"} in changed.get("rightSpans", []), str(changed))
    stats = r.get("stats") or {}
    check("stats match blocks",
          stats.get("changedBlocks") == 1 and stats.get("insertedBlocks") == 1
          and stats.get("unchangedBlocks") == kinds.count("equal"), str(stats))
    check("summaryStatus ok with a summary",
          r.get("summaryStatus") == "ok" and r.get("summary", {}).get("materialChanges"),
          str(r.get("summary")))
    check("both versions fetched once", sorted(FETCHES) == sorted([LINK_V2, LINK_V5]))
    check("one model call, route key draft_compare_summary",
          len(MODEL_CALLS) == 1 and MODEL_CALLS[0].get("task") == "draft_compare_summary")
    prompt = MODEL_CALLS[0]["prompt"] if MODEL_CALLS else ""
    check("equal blocks are not sent to the model",
          "were supplied in March" not in prompt and "1,50,000" in prompt)


async def check_inline():
    print("\n[2] Inline sides (Markdown and editor HTML)")
    _reset()
    ws = _ws("dcrinline")
    body = _req(ws,
                left={"version": 2, "content": LEFT_MD, "format": "markdown"},
                right={"version": 3, "content": RIGHT_HTML, "format": "html"},
                summarize=False)
    r = await _one(body)
    check("status ok", r.get("status") == "ok", str(r)[:300])
    check("no download for inline sides", not FETCHES)
    blocks = r.get("blocks") or []
    rights = " ".join(_side_text(b, "right") for b in blocks)
    check("HTML compared on its Markdown (script dropped)", "alert" not in rights)
    kinds = [b["kind"] for b in blocks]
    check("HTML side: amount changed, interest clause shown deleted",
          kinds.count("changed") == 1 and kinds.count("deleted") == 0
          and kinds.count("inserted") == 0, str(kinds))
    # Mixed: a link side against an inline side.
    _reset()
    body = _req(ws, right={"version": 6, "content": RIGHT_MD}, summarize=False)
    r = await _one(body)
    check("link vs inline: ok", r.get("status") == "ok", str(r)[:300])
    check("link vs inline: only the link fetched", FETCHES == [LINK_V2], str(FETCHES))


async def check_digest():
    print("\n[3] Digest mismatch")
    _reset()
    ws = _ws("dcrdigest")
    body = _req(ws, right=_link_side(5, LINK_V5, "ab" * 32))
    r = await _one(body)
    check("error/digest_mismatch", r.get("status") == "error"
          and r.get("errorCode") == "digest_mismatch", str(r))
    check("errorSide right", r.get("errorSide") == "right", str(r))
    check("no blocks on error", "blocks" not in r and "stats" not in r)
    check("no model call", not MODEL_CALLS)
    # base64 digest accepted.
    import base64
    _reset()
    b64 = base64.b64encode(hashlib.sha256(DOCX_V5).digest()).decode()
    r = await _one(_req(ws, right=_link_side(5, LINK_V5, b64), summarize=False))
    check("base64 sha256 accepted", r.get("status") == "ok", str(r)[:200])


async def check_unreadable():
    print("\n[4] Unreadable")
    ws = _ws("dcrunread")
    cases = {
        "download error": B.BaseUnreadable("download_error"),
        "link expired (403)": B.BaseUnreadable("http_403"),
        "not a docx": b"%PDF-1.4 fictional not a word file",
        "empty body": _docx(""),
    }
    for label, value in cases.items():
        _reset()
        FILES[LINK_V2] = value
        sha = hashlib.sha256(value).hexdigest() if isinstance(value, bytes) else SHA_V2
        r = await _one(_req(ws, left=_link_side(2, LINK_V2, sha)))
        check(f"{label}: error/base_unreadable, errorSide left",
              r.get("errorCode") == "base_unreadable" and r.get("errorSide") == "left", str(r))
        check(f"{label}: no model call", not MODEL_CALLS)
    _reset()
    r = await _one(_req(ws, right={"version": 3, "content": "   \n  "}))
    check("blank inline side: base_unreadable, errorSide right",
          r.get("errorCode") == "base_unreadable" and r.get("errorSide") == "right", str(r))
    _reset()
    FILES[LINK_V2] = B.BaseUnreadable("download_error")
    FILES[LINK_V5] = b"not a docx either"
    r = await _one(_req(ws, right=_link_side(5, LINK_V5, hashlib.sha256(b"not a docx either").hexdigest())))
    check("both fail: the left one is reported", r.get("errorSide") == "left", str(r))


async def check_too_large():
    print("\n[5] Too large")
    _reset()
    ws = _ws("dcrlarge")
    old = settings.draft_base_max_bytes
    settings.draft_base_max_bytes = 1000
    try:
        r = await _one(_req(ws))
    finally:
        settings.draft_base_max_bytes = old
    check("download over the cap: too_large with a side",
          r.get("errorCode") == "too_large" and r.get("errorSide") in ("left", "right"), str(r))

    _reset()
    old = settings.draft_compare_max_chars
    settings.draft_compare_max_chars = 50
    try:
        r = await _one(_req(ws, left={"version": 1, "content": "short text"},
                            right={"version": 2, "content": "x " * 100}))
    finally:
        settings.draft_compare_max_chars = old
    check("side text over the cap: too_large, errorSide right",
          r.get("errorCode") == "too_large" and r.get("errorSide") == "right", str(r))

    _reset()
    old = settings.draft_compare_max_response_bytes
    settings.draft_compare_max_response_bytes = 300
    try:
        r = await _one(_req(ws))
    finally:
        settings.draft_compare_max_response_bytes = old
    check("response over the cap: too_large, no side",
          r.get("errorCode") == "too_large" and "errorSide" not in r and "blocks" not in r, str(r))
    check("response over the cap: spend still reported", bool(r.get("metadata")), str(r))


async def check_invalid():
    print("\n[6] Invalid request")
    _reset()
    ws = _ws("dcrinvalid")
    base = _req(ws)
    cases = {
        "missing draftId": {k: v for k, v in base.items() if k != "draftId"},
        "missing right": {k: v for k, v in _req(ws).items() if k != "right"},
        "both url and content": _req(ws, left={**_link_side(2, LINK_V2, SHA_V2), "content": "x"}),
        "neither url nor content": _req(ws, left={"version": 2}),
        "link without sha256": _req(ws, left={"version": 2, "url": LINK_V2}),
        "inline too long": _req(ws, left={"version": 2, "content": "x" * 2_000_001}),
        "bad format": _req(ws, left={"version": 2, "content": "x", "format": "rtf"}),
        "negative version": _req(ws, left={"version": -1, "content": "x"}),
    }
    for label, body in cases.items():
        EMITS.clear()
        r = await _one(body)
        check(f"{label}: error/invalid_request",
              r.get("status") == "error" and r.get("errorCode") == "invalid_request", str(r))
    r = (_responses(cases["missing draftId"]["requestId"]) or [{}])
    EMITS.clear()
    body = cases["missing draftId"]
    r = await _one(body)
    check("readable ids echoed",
          r.get("requestId") == body["requestId"] and r.get("workspaceId") == ws
          and r.get("leftVersion") == 2 and r.get("rightVersion") == 5, str(r))
    check("nothing fetched, no model call", not FETCHES and not MODEL_CALLS)
    EMITS.clear()
    body = _req(ws)
    body.pop("requestId")
    body.pop("left")
    logs_before = len(LOG_LINES)
    await H.handle(EVENT, body)
    await _settle()
    check("no requestId: nothing emitted", not _responses())
    check("no requestId: one warning logged",
          sum("has no requestId" in ln for ln in LOG_LINES[logs_before:]) == 1)


async def check_in_flight():
    print("\n[7] Re-send while in flight")
    _reset()
    ws = _ws("dcrinflight")
    body = _req(ws)
    gate = asyncio.Event()
    FETCH_MODE["gate"] = gate
    await H.handle(EVENT, body)
    await asyncio.sleep(0.2)
    await H.handle(EVENT, dict(body))
    check("nothing answered yet", not _responses(body["requestId"]))
    gate.set()
    await _settle()
    check("one run, one answer",
          len(FETCHES) == 2 and len(_responses(body["requestId"])) == 1,
          f"fetches={len(FETCHES)} responses={len(_responses(body['requestId']))}")
    # A cancel (shutdown) forgets the request, so the re-send runs again.
    _reset()
    body = _req(ws)
    gate = asyncio.Event()
    FETCH_MODE["gate"] = gate
    await H.handle(EVENT, body)
    await asyncio.sleep(0.2)
    for t in [t for t in list(H._background_tasks) if not t.done()]:
        t.cancel()
    await _settle()
    check("cancelled run: ledger entry dropped",
          body["requestId"] not in (H._draft_compare_requests.get(ws) or {}))
    FETCH_MODE["gate"] = None
    r = await _one(dict(body))
    check("re-send after a cancel runs again", r.get("status") == "ok", str(r)[:200])


async def check_cached():
    print("\n[8] Re-send after the answer")
    _reset()
    ws = _ws("dcrcached")
    body = _req(ws)
    await _one(body)
    await _one(dict(body))
    res = _responses(body["requestId"])
    check("answered twice, same answer", len(res) == 2 and res[0] == res[1])
    check("fetched once, one model call", len(FETCHES) == 2 and len(MODEL_CALLS) == 1,
          f"fetches={len(FETCHES)} calls={len(MODEL_CALLS)}")
    _reset()
    body = _req(ws, right=_link_side(5, LINK_V5, "cd" * 32))
    await _one(body)
    await _one(dict(body))
    res = _responses(body["requestId"])
    check("an error answer is replayed, not re-run",
          len(res) == 2 and all(r.get("errorCode") == "digest_mismatch" for r in res)
          and len(FETCHES) == 2, str(res))
    # Disconnect: the first emit is not delivered; the backend's re-send gets it.
    _reset()
    SOCKET.fail_next = 1
    body = _req(ws, summarize=False)
    logs_before = len(LOG_LINES)
    await _one(body)
    check("undelivered emit logged delivered=no",
          any("draft_compare status=ok" in ln and "delivered=no" in ln
              for ln in LOG_LINES[logs_before:]))
    await _one(dict(body))
    res = _responses(body["requestId"])
    check("re-send after a dropped emit gets the cached answer",
          len(res) == 2 and res[0] == res[1] and len(FETCHES) == 2)


async def check_summary_fail():
    print("\n[9] Summary failures keep the diff")
    ws = _ws("dcrsumfail")
    cases = {
        "error sentinel": "Error generating response: 429 quota exhausted",
        "blocked": "Error generating response: blocked by safety filter",
        "bad JSON": "not json at all",
        "nothing valid": json.dumps({"overview": "", "materialChanges": [
            {"blockIndex": 99, "category": "amounts", "description": "x"}]}),
    }
    for label, reply in cases.items():
        _reset()
        MODEL["reply"] = reply
        r = await _one(_req(ws))
        check(f"{label}: status ok, full blocks, summaryStatus failed, no summary",
              r.get("status") == "ok" and r.get("blocks") and r.get("stats")
              and r.get("summaryStatus") == "failed" and "summary" not in r, str(r)[:300])
        check(f"{label}: one model call, no retry", len(MODEL_CALLS) == 1, str(len(MODEL_CALLS)))
    _reset()
    old = settings.draft_compare_summary_timeout_seconds
    settings.draft_compare_summary_timeout_seconds = 0.2
    MODEL["sleep"] = 1.0
    try:
        started = time.monotonic()
        r = await _one(_req(ws))
        elapsed = time.monotonic() - started
    finally:
        settings.draft_compare_summary_timeout_seconds = old
    check("summary timeout: ok with failed summary",
          r.get("status") == "ok" and r.get("summaryStatus") == "failed"
          and r.get("blocks"), str(r)[:300])
    check("summary timeout: answered at the summary cap", elapsed < 0.9, f"{elapsed:.2f}s")
    # An invented figure is dropped from the summary.
    _reset()
    MODEL["reply"] = json.dumps({"overview": "", "materialChanges": [
        {"blockIndex": 3, "category": "amounts",
         "description": "The unpaid sum changed to Rs. 2,75,000."},
        {"blockIndex": 3, "category": "amounts",
         "description": "The unpaid sum changed from Rs. 1,00,000 to Rs. 1,50,000."},
    ]})
    r = await _one(_req(ws))
    items = (r.get("summary") or {}).get("materialChanges") or []
    check("invented figure dropped, grounded item kept",
          len(items) == 1 and "1,50,000" in items[0]["description"], str(items))


async def check_no_model():
    print("\n[10] No model call when not needed")
    ws = _ws("dcrnomodel")
    _reset()
    r = await _one(_req(ws, summarize=False))
    check("summarize=false: not_requested, no call",
          r.get("summaryStatus") == "not_requested" and not MODEL_CALLS, str(r)[:200])
    _reset()
    old = settings.draft_compare_summary_enabled
    settings.draft_compare_summary_enabled = False
    try:
        r = await _one(_req(ws))
    finally:
        settings.draft_compare_summary_enabled = old
    check("summary disabled: disabled, no call",
          r.get("summaryStatus") == "disabled" and not MODEL_CALLS, str(r)[:200])
    _reset()
    r = await _one(_req(ws, right=_link_side(2, LINK_V2, SHA_V2)))
    check("identical versions: no_changes, no call, all equal",
          r.get("summaryStatus") == "no_changes" and not MODEL_CALLS
          and all(b["kind"] == "equal" for b in r.get("blocks") or [])
          and (r.get("stats") or {}).get("changedBlocks") == 0, str(r)[:300])


async def check_metadata():
    print("\n[11] Metadata only when a model was called")
    ws = _ws("dcrmeta")
    _reset()
    MODEL["tokens"] = (1200, 300)
    r = await _one(_req(ws))
    meta = r.get("metadata") or {}
    check("metadata present after a model call", bool(meta), str(r)[:200])
    check("metadata carries tokens, price and messageId",
          meta.get("inputTokens") == 1200 and meta.get("outputTokens") == 300
          and "price" in meta and meta.get("messageId"), str(meta))
    _reset()
    r = await _one(_req(ws, summarize=False))
    check("no metadata without a model call", "metadata" not in r)
    _reset()
    MODEL["reply"] = "Error generating response: fictional failure"
    MODEL["tokens"] = (500, 0)
    r = await _one(_req(ws))
    check("a failed summary that spent tokens still reports them",
          (r.get("metadata") or {}).get("inputTokens") == 500, str(r.get("metadata")))


async def check_purge():
    print("\n[12] Purge")
    _reset()
    ws = _ws("dcrpurge")
    H._pending_purges[ws] = {"requestId": "wd_x", "purgeAfter": "2099-01-01T00:00:00Z"}
    try:
        body = _req(ws)
        r = await _one(body)
        check("pending purge → invalid_request", r.get("errorCode") == "invalid_request", str(r))
        check("the pending purge is NOT revoked", ws in H._pending_purges)
        check("nothing fetched, nothing cached",
              not FETCHES and body["requestId"] not in (H._draft_compare_requests.get(ws) or {}))
    finally:
        H._pending_purges.pop(ws, None)

    _reset()
    ws_p = _ws("dcrpurged")
    H._purged_workspaces[ws_p] = {"purgedAt": "now"}
    try:
        r = await _one(_req(ws_p))
        check("purged case → invalid_request", r.get("errorCode") == "invalid_request", str(r))
    finally:
        H._purged_workspaces.pop(ws_p, None)

    _reset()
    ws2 = _ws("dcrpurgemid")
    gate = asyncio.Event()
    FETCH_MODE["gate"] = gate
    body = _req(ws2)
    await H.handle(EVENT, body)
    await asyncio.sleep(0.2)
    H._purged_workspaces[ws2] = {"purgedAt": "now"}
    gate.set()
    await _settle()
    try:
        r = (_responses(body["requestId"]) or [{}])[0]
        check("purge mid-run → invalid_request, no blocks",
              r.get("errorCode") == "invalid_request" and "blocks" not in r, str(r)[:200])
        check("no cached answer kept for a purged workspace",
              body["requestId"] not in (H._draft_compare_requests.get(ws2) or {}))
    finally:
        H._purged_workspaces.pop(ws2, None)

    _reset()
    ws3 = _ws("dcrsweep")
    body = _req(ws3)
    await _one(body)
    check("ledger holds the answer", body["requestId"] in (H._draft_compare_requests.get(ws3) or {}))
    H._clear_workspace_memory(ws3)
    check("purge sweep erases the ledger (and its draft text)",
          ws3 not in H._draft_compare_requests)


async def check_stop():
    print("\n[13] Stop does not cancel or fence a comparison")
    _reset()
    ws = _ws("dcrstop")
    check("event runs unscoped", EVENT in run_control._UNSCOPED_EVENTS)
    gate = asyncio.Event()
    FETCH_MODE["gate"] = gate
    body = _req(ws)
    await H.handle(EVENT, body)
    await asyncio.sleep(0.2)
    check("not registered as a run task", not H._workspace_run_tasks.get(ws))
    await H.handle("workspace_stop_request", {
        "requestId": f"stop_{uuid.uuid4().hex[:6]}", "workspaceId": ws, "userId": OWNER,
        "stoppedAt": "2099-01-01T00:00:00.000Z",
    })
    gate.set()
    await _settle()
    r = (_responses(body["requestId"]) or [{}])[0]
    check("still answered ok after a stop", r.get("status") == "ok", str(r)[:200])


async def check_timeout():
    print("\n[14] Timeout")
    _reset()
    ws = _ws("dcrtimeout")
    old = settings.draft_compare_timeout_seconds
    settings.draft_compare_timeout_seconds = 0.3
    FETCH_MODE["sleep"] = 1.0
    try:
        started = time.monotonic()
        r = await _one(_req(ws))
        elapsed = time.monotonic() - started
    finally:
        settings.draft_compare_timeout_seconds = old
    check("answered error/timeout", r.get("errorCode") == "timeout", str(r))
    check("answered at the cap", elapsed < 0.95, f"{elapsed:.2f}s")


async def check_open_changes():
    print("\n[16] Open tracked changes and comments")
    _reset()
    ws = _ws("dcropen")
    data = _docx(RIGHT_MD, tracked=True)
    FILES[LINK_V5] = data
    logs_before = len(LOG_LINES)
    r = await _one(_req(ws, right=_link_side(5, LINK_V5, hashlib.sha256(data).hexdigest()),
                        summarize=False))
    check("compared as stored: ok", r.get("status") == "ok", str(r)[:200])
    lines = [ln for ln in LOG_LINES[logs_before:] if "open_changes" in ln]
    check("counts logged as numbers",
          any("side=right" in ln and "tracked=1" in ln and "comments=1" in ln for ln in lines),
          str(lines))


async def check_logs():
    print("\n[15] Log hygiene")
    joined = "\n".join(LOG_LINES)
    check("summary lines written", "draft_compare status=" in joined)
    check("no draft text in logs", SECRET_WORD not in joined and "1,50,000" not in joined)
    check("no summary text in logs", SUMMARY_WORD not in joined)
    check("no link or signature in logs",
          "SIGNATUREVALUE" not in joined and "storage.example.invalid" not in joined)
    check("no digest in logs", SHA_V2 not in joined and SHA_V5 not in joined)


def _cleanup():
    for ws in list(H._draft_compare_requests):
        if ws.endswith(RUN_ID):
            H._draft_compare_requests.pop(ws, None)


CHECKS = [
    ("links", check_links),
    ("inline", check_inline),
    ("digest", check_digest),
    ("unreadable", check_unreadable),
    ("too_large", check_too_large),
    ("invalid", check_invalid),
    ("in_flight", check_in_flight),
    ("cached", check_cached),
    ("summary_fail", check_summary_fail),
    ("no_model", check_no_model),
    ("metadata", check_metadata),
    ("purge", check_purge),
    ("stop", check_stop),
    ("timeout", check_timeout),
    ("open_changes", check_open_changes),
    ("logs", check_logs),
]


#: Settings the checks depend on, pinned so a local .env cannot change a result.
PINNED = {
    "draft_compare_timeout_seconds": 120,
    "draft_compare_max_chars": 500_000,
    "draft_compare_max_response_bytes": 900_000,
    "draft_compare_summary_enabled": True,
    "draft_compare_summary_max_chars": 60_000,
    "draft_compare_summary_timeout_seconds": 60,
    "draft_base_max_bytes": 25 * 1024 * 1024,
}


async def main():
    saved = {k: getattr(settings, k) for k in PINNED}
    for k, v in PINNED.items():
        setattr(settings, k, v)
    sink = logger.add(lambda m: LOG_LINES.append(str(m)), level="DEBUG")
    try:
        for _, fn in CHECKS:
            await fn()
    finally:
        logger.remove(sink)
        _cleanup()
        for k, v in saved.items():
            setattr(settings, k, v)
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
