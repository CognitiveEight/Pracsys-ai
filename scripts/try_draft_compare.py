#!/usr/bin/env python3
"""
Manual check of SIM-229 draft compare, with no backend or frontend changes.

Plays the backend over Socket.IO on 127.0.0.1 (the stand-in from
``e2e_local_backend.py``: real v1 HMAC handshake with a throwaway secret),
starts the real service (``python -m app.socket.ai_service``) against it, and
sends ``draft_compare_request`` events built from two fictional .docx
versions served over local HTTP:

1. link vs link (``{version, url, sha256}``), with the AI summary
2. inline Markdown vs inline editor HTML
3. a link whose bytes do not match ``sha256``      -> error / digest_mismatch
4. a re-send of request 1's ``requestId``           -> the same answer, replayed
5. an inline side and a link side on both fields    -> error / invalid_request

Each answer is printed as a two-column view and all of them are saved to
``<log-dir>/draft_compare_events.json`` (fictional data only).

The service still reads .env for the model settings, so the summary in
scenario 1 is one real, billed model call (a fraction of a cent). Use
``--no-summary`` to make no model call at all. Uses a throwaway Qdrant
collection and no knowledge graph; never touches the real backend.

USAGE
    python scripts/try_draft_compare.py
    python scripts/try_draft_compare.py --no-summary
"""

import argparse
import asyncio
import hashlib
import io
import json
import os
import secrets
import signal
import sys
import textwrap
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from e2e_local_backend import Report, StandInBackend, _free_port, _now  # noqa: E402

WORKSPACE = "ws_" + secrets.token_hex(8)
USER = "user_" + secrets.token_hex(6)
DRAFT = "draft_" + secrets.token_hex(6)

# Two versions of a fictional legal notice: a changed amount, a changed date,
# one clause added, one removed, a renumbered list and a changed table cell.
V1 = {
    "title": "LEGAL NOTICE",
    "paras": [
        "Date: 05/03/2026",
        "To: Northwind Test Supplies LLP, Nashik.",
        "Under instructions from my client, you are hereby called upon to pay "
        "Rs. 1,00,000 due under invoice no. 7781.",
        "The goods were delivered on 12/01/2026 and accepted without objection.",
        "My client reserves the right to claim interest at 12% per annum.",
    ],
    "list": ["Pay the amount within fifteen days.", "Confirm payment in writing."],
    "table": [["Item", "Amount"], ["Invoice 7781", "1,00,000"], ["Total", "1,00,000"]],
}
V2 = {
    "title": "LEGAL NOTICE",
    "paras": [
        "Date: 09/03/2026",
        "To: Northwind Test Supplies LLP, Nashik.",
        "Under instructions from my client, you are hereby called upon to pay "
        "Rs. 1,50,000 due under invoice no. 7781.",
        "The goods were delivered on 12/01/2026 and accepted without objection.",
        "A copy of the delivery challan is annexed as Annexure A.",
    ],
    "list": [
        "Pay the amount within fifteen days.",
        "Pay interest at 18% per annum from the due date.",
        "Confirm payment in writing.",
    ],
    "table": [["Item", "Amount"], ["Invoice 7781", "1,50,000"], ["Total", "1,50,000"]],
}


def make_docx(v: Dict[str, Any]) -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading(v["title"], level=1)
    for p in v["paras"]:
        doc.add_paragraph(p)
    for item in v["list"]:
        doc.add_paragraph(item, style="List Number")
    rows = v["table"]
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            table.cell(r, c).text = cell
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def make_markdown(v: Dict[str, Any]) -> str:
    out = [f"# {v['title']}", ""]
    out += [p + "\n" for p in v["paras"]]
    out += [f"{i}. {item}" for i, item in enumerate(v["list"], 1)] + [""]
    head, *body = v["table"]
    out += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(r) + " |" for r in body]
    return "\n".join(out)


def make_html(v: Dict[str, Any]) -> str:
    rows = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in v["table"])
    return (
        f"<h1>{v['title']}</h1>" + "".join(f"<p>{p}</p>" for p in v["paras"])
        + "<ol>" + "".join(f"<li>{i}</li>" for i in v["list"]) + "</ol>"
        + f"<table>{rows}</table>"
    )


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------

def _spans(spans: List[Dict[str, str]]) -> str:
    out = []
    for s in spans or []:
        t = s.get("text", "")
        out.append({"delete": f"[-{t}-]", "insert": f"{{+{t}+}}"}.get(s.get("op"), t))
    return "".join(out)


def show(resp: Dict[str, Any], width: int = 58) -> None:
    if resp.get("status") != "ok":
        print(f"    status=error errorCode={resp.get('errorCode')} errorSide={resp.get('errorSide')}")
        return
    print(f"    v{resp.get('leftVersion')} -> v{resp.get('rightVersion')}  stats={resp.get('stats')}")
    print(f"    summaryStatus={resp.get('summaryStatus')}")
    tag = {"equal": " ", "changed": "~", "inserted": "+", "deleted": "-"}
    print("    " + "-" * (2 * width + 5))
    for i, b in enumerate(resp.get("blocks") or []):
        kind = b.get("kind")
        left = right = ""
        if kind == "equal":
            left = right = b.get("left", "")
        elif kind == "deleted":
            left = b.get("left", "")
        elif kind == "inserted":
            right = b.get("right", "")
        else:
            left, right = _spans(b.get("leftSpans")), _spans(b.get("rightSpans"))
        lw = textwrap.wrap(left, width) or [""]
        rw = textwrap.wrap(right, width) or [""]
        for j in range(max(len(lw), len(rw))):
            lt = lw[j] if j < len(lw) else ""
            rt = rw[j] if j < len(rw) else ""
            prefix = f"{tag.get(kind, '?')}{i:>2}" if j == 0 else "   "
            print(f"  {prefix} {lt:<{width}} | {rt}")
    summary = resp.get("summary")
    if summary:
        print("    AI summary (AI-generated):")
        print(textwrap.indent(textwrap.fill(summary.get("overview", ""), 100), "      "))
        for m in summary.get("materialChanges", []):
            print(f"      - block {m.get('blockIndex')} [{m.get('category')}] {m.get('description')}")
    md = resp.get("metadata")
    if md:
        print(f"    metadata: price={md.get('price')} totalPrice={md.get('totalPrice')}")


# ---------------------------------------------------------------------------
# Scenario
# ---------------------------------------------------------------------------

async def ask(backend: StandInBackend, payload: Dict[str, Any], timeout: float,
              nth: int = 1) -> Optional[Dict[str, Any]]:
    """Emit one request and wait for the ``nth`` answer carrying its requestId."""
    rid = payload["requestId"]

    def answers() -> List[Dict[str, Any]]:
        return [d for d in backend.events.get("draft_compare_response", [])
                if isinstance(d, dict) and d.get("requestId") == rid]

    await backend.emit("draft_compare_request", payload)
    await backend.wait_for(lambda: len(answers()) >= nth, timeout)
    got = answers()
    return got[nth - 1] if len(got) >= nth else None


def req(left: Dict[str, Any], right: Dict[str, Any], summarize: bool) -> Dict[str, Any]:
    return {
        "requestId": "cmp_" + secrets.token_hex(6), "workspaceId": WORKSPACE, "userId": USER,
        "draftId": DRAFT, "left": left, "right": right, "summarize": summarize,
        "timestamp": _now(),
    }


async def scenario(backend: StandInBackend, rep: Report, args) -> None:
    d1, d2 = make_docx(V1), make_docx(V2)
    backend.files["v1.docx"], backend.files["v2.docx"] = d1, d2
    base = f"http://127.0.0.1:{backend.port}/files"
    link1 = {"version": 1, "url": f"{base}/v1.docx", "sha256": hashlib.sha256(d1).hexdigest()}
    link2 = {"version": 2, "url": f"{base}/v2.docx", "sha256": hashlib.sha256(d2).hexdigest()}

    print("\n0. Handshake", flush=True)
    ok = await asyncio.wait_for(backend.connected.wait(), args.connect_timeout)
    rep.check("service connected with a valid v1 signature", bool(ok))

    print("\n1. Two stored versions (signed links), with the AI summary", flush=True)
    p1 = req(link1, link2, summarize=not args.no_summary)
    r1 = await ask(backend, p1, args.timeout)
    if rep.check("answered", r1 is not None):
        show(r1)
        rep.check("status ok with blocks and stats",
                  r1.get("status") == "ok" and bool(r1.get("blocks")) and bool(r1.get("stats")))
        want = "not_requested" if args.no_summary else "ok"
        rep.check(f"summaryStatus {want}", r1.get("summaryStatus") in
                  ({want} if args.no_summary else {"ok", "partial"}),
                  str(r1.get("summaryStatus")))

    print("\n2. Inline Markdown (v1) vs inline editor HTML (v2), no summary", flush=True)
    r2 = await ask(backend, req({"version": 1, "content": make_markdown(V1), "format": "markdown"},
                                {"version": 2, "content": make_html(V2), "format": "html"},
                                summarize=False), args.timeout)
    if rep.check("answered", r2 is not None):
        show(r2)
        rep.check("status ok", r2.get("status") == "ok")

    print("\n3. Wrong sha256 on the right side", flush=True)
    bad = dict(link2, sha256="0" * 64)
    r3 = await ask(backend, req(link1, bad, summarize=True), args.timeout)
    if rep.check("answered", r3 is not None):
        show(r3)
        rep.check("error digest_mismatch on the right",
                  r3.get("errorCode") == "digest_mismatch" and r3.get("errorSide") == "right")

    print("\n4. Re-send of request 1 (same requestId)", flush=True)
    r4 = await ask(backend, p1, args.timeout, nth=2)
    if rep.check("answered again", r4 is not None) and r1 is not None:
        rep.check("same answer replayed", r4.get("blocks") == r1.get("blocks")
                  and r4.get("summary") == r1.get("summary"))

    print("\n5. A side with both url and content", flush=True)
    r5 = await ask(backend, req(dict(link1, content="x"), link2, summarize=False), args.timeout)
    if rep.check("answered", r5 is not None):
        show(r5)
        rep.check("error invalid_request", r5.get("errorCode") == "invalid_request")


async def main_async(args) -> int:
    secret, port = secrets.token_urlsafe(32), _free_port()
    collection = f"cmp_{secrets.token_hex(4)}"
    backend = StandInBackend(secret, port)
    runner = await backend.start()
    os.makedirs(args.log_dir, exist_ok=True)
    log_path = os.path.join(args.log_dir, "draft_compare_service.log")
    env = dict(os.environ)
    env.update({
        "SOCKET_URL": f"http://127.0.0.1:{port}", "SOCKET_SECRET_KEY": secret,
        "SOCKET_AUTH_SCHEME": "v1", "SOCKET_PATH": "/socket.io", "SOCKET_NAMESPACE": "/",
        "SOCKET_TRANSPORTS": "websocket",
        "QDRANT_URL": os.environ.get("QDRANT_URL", "http://localhost:6333"), "QDRANT_API_KEY": "",
        "QDRANT_COLLECTION_NAME": collection,
        "NEO4J_URL": "", "ONTOLOGY_INGEST_ENABLED": "false",
        # -P keeps the working directory (only used to find .env) off sys.path,
        # so the service code is always this checkout's.
        "PYTHONPATH": ROOT,
    })
    print(f"stand-in backend on 127.0.0.1:{port}, service log {log_path}")
    rep = Report()
    with open(log_path, "w", encoding="utf-8") as log:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-P", "-m", "app.socket.ai_service", cwd=args.env_dir, env=env,
            stdout=log, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            await scenario(backend, rep, args)
        except Exception as exc:  # noqa: BLE001 - reported as a failure, then torn down
            rep.check("scenario ran to the end", False, f"{type(exc).__name__}: {exc}")
        finally:
            if proc.returncode is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), 60)
                except asyncio.TimeoutError:
                    proc.kill()
            await runner.cleanup()
            out = os.path.join(args.log_dir, "draft_compare_events.json")
            with open(out, "w", encoding="utf-8") as fh:
                json.dump(backend.events, fh, ensure_ascii=False, indent=1, default=str)
            print(f"\nall events saved to {out}")
    try:
        from qdrant_client import QdrantClient

        qc = QdrantClient(url=env["QDRANT_URL"])
        for c in qc.get_collections().collections:
            if c.name.startswith(collection):
                qc.delete_collection(c.name)
    except Exception as exc:  # noqa: BLE001 - cleanup is best effort
        print(f"(could not delete the throwaway Qdrant collection {collection}: {exc})")
    lines = open(log_path, encoding="utf-8", errors="replace").read().splitlines()
    cmp_lines = [ln for ln in lines if "draft_compare status=" in ln]
    rep.check("one draft_compare log line per answer", len(cmp_lines) >= 4, f"{len(cmp_lines)} lines")
    leaked = [ln for ln in lines if "Northwind" in ln or "7781" in ln]
    rep.check("draft text never reaches the log", not leaked, f"{len(leaked)} line(s)")
    print(f"\n{len(rep.rows) - rep.failed}/{len(rep.rows)} checks passed")
    return 1 if rep.failed else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-summary", action="store_true", help="make no model call at all")
    ap.add_argument("--timeout", type=float, default=150, help="seconds to wait for each answer")
    ap.add_argument("--connect-timeout", type=float, default=120)
    ap.add_argument("--log-dir", default=os.path.join(ROOT, "logs"))
    ap.add_argument("--env-dir", default=ROOT,
                    help="directory holding the .env to run the service with (the service "
                         "code always comes from this checkout)")
    sys.exit(asyncio.run(main_async(ap.parse_args())))


if __name__ == "__main__":
    main()
