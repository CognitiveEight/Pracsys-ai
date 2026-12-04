"""Compare two saved draft versions side by side (`draft_compare_request`, SIM-229).

The lawyer picks two saved versions of a draft; the backend sends both and the
AI answers ``draft_compare_response``: the two versions aligned block by
block, each change highlighted at word level, counts, and an optional AI
summary of the changes that matter legally. The answer is ALWAYS sent,
success or failure, whenever the request carries a readable ``requestId``.

How it works
------------
- Each side is a stored version given by short-lived signed link
  (``url`` + ``sha256``: ``fetch_base_docx`` → ``digest_matches`` →
  ``scan_review_state`` → ``docx_to_draft_markdown``), or inline text
  (Markdown, or editor HTML through ``html_to_markdown``). The normaliser is
  NOT run: both sides are compared as written. A stored version with open
  tracked changes or comments is compared as stored; only the counts are
  logged.
- ``app.processing.draft_compare.compare_markdown`` aligns the two (in a
  worker thread). The diff never depends on the model.
- When asked (``summarize``, default true) and enabled, ONE metered model
  call (route key ``draft_compare_summary``) summarises the changed blocks
  only; its output is validated so it cannot add figures or names. Any
  summary failure gives ``summaryStatus: failed`` and the diff still goes out
  as ``status: ok``.
- Idempotent on ``requestId``: a re-send while the run is in flight is
  swallowed; a re-send within ``DRAFT_COMPARE_REPLAY_SECONDS`` of the answer
  gets the same answer again. The ledger is keyed by workspace id, so the
  purge sweep erases it, cached draft text included.

Purge and stop
--------------
- A request for a workspace that is purged, pending purge, or being purged is
  refused as ``invalid_request``. It does NOT call ``cancel_pending_purge``
  (as SIM-216): a comparison is the backend reading stored versions, not the
  lawyer working on the case, and must never keep a deleted case's data
  alive. A run that finishes after the purge started answers
  ``invalid_request`` and caches nothing.
- The event runs unscoped (``_UNSCOPED_EVENTS`` in ``run_control``): a
  ``workspace_stop_request`` stops a running update and must not eat the
  backend's answer here.

Nothing here logs draft text, spans, summary text, links or digests: sizes,
counts and fixed codes only.
"""

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from app.ai.usage import current_usage, meter_usage
from app.core.config import settings
from app.processing.draft_compare import (
    CompareResult,
    compare_markdown,
    summary_input,
    validate_summary,
)
from app.processing.draft_html import html_to_markdown
from app.socket.backend_events import DRAFT_COMPARE_RESPONSE
from app.socket.schemas import (
    DraftCompareRequestPayload,
    DraftCompareResponsePayload,
    DraftCompareSide,
)
from app.utils.redact import chars, validation_fields
from app.workspace.persistence import is_workspace_persistence_blocked

#: How long a completed comparison's answer is replayed to a re-send of its
#: requestId (10 minutes, as SIM-216).
DRAFT_COMPARE_REPLAY_SECONDS = 600.0

#: Slack on top of the run timeout before an ``in_flight`` entry stops
#: swallowing re-sends (only a hung task can outlive the timeout).
_INFLIGHT_SLACK_SECONDS = 60.0

#: Model call bounds for the summary.
_SUMMARY_TEMPERATURE = 0.1
_SUMMARY_MAX_TOKENS = 4000
SUMMARY_TASK = "draft_compare_summary"


def _run_timeout_seconds() -> float:
    return float(getattr(settings, "draft_compare_timeout_seconds", 120) or 120)


def _id(value: Any) -> Optional[str]:
    """An echo-safe id: a short string, or None."""
    if isinstance(value, str) and value.strip():
        return value.strip()[:128]
    return None


def _version(value: Any) -> Optional[int]:
    """An echo-safe version number from a raw side, or None."""
    if isinstance(value, dict):
        v = value.get("version")
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    return None


class _SideError(Exception):
    """A side could not be read. ``code`` is a response ``errorCode``."""

    def __init__(self, code: str, side: str) -> None:
        super().__init__(code)
        self.code = code
        self.side = side


@dataclass
class _Side:
    markdown: str
    tracked_changes: int = 0
    comments: int = 0


def _inspect_docx(data: bytes, side: str) -> _Side:
    """Scan, then convert a stored version (blocking; run in a thread)."""
    from app.processing.docx_markdown import docx_to_draft_markdown
    from app.processing.docx_review_state import scan_review_state

    state = scan_review_state(data)
    if not state.readable:
        raise _SideError("too_large" if state.reason == "too_large" else "base_unreadable", side)
    try:
        markdown = docx_to_draft_markdown(data)
    except Exception:
        raise _SideError("base_unreadable", side) from None
    if not (markdown or "").strip():
        raise _SideError("base_unreadable", side)
    return _Side(markdown, state.tracked_changes, state.comments)


class DraftCompareMixin:
    """Handles ``draft_compare_request``; emits ``draft_compare_response``."""

    # ------------------------------------------------------------------ ledger

    def _draft_compare_ledger(self, workspace_id: str) -> Dict[str, Dict[str, Any]]:
        """``requestId -> {status, ts, response}`` for one workspace.

        Top-level key is the workspace id so the purge sweep erases it.
        """
        return self._draft_compare_requests.setdefault(workspace_id, {})

    def _draft_compare_forget(self, workspace_id: str, request_id: str) -> None:
        ledger = self._draft_compare_requests.get(workspace_id)
        if ledger is not None:
            ledger.pop(request_id, None)

    def _draft_compare_prune(self, workspace_id: str) -> None:
        ledger = self._draft_compare_requests.get(workspace_id)
        if not ledger:
            return
        horizon = 2 * max(
            DRAFT_COMPARE_REPLAY_SECONDS, _run_timeout_seconds() + _INFLIGHT_SLACK_SECONDS
        )
        now = time.time()
        for rid in [r for r, e in ledger.items() if now - float(e.get("ts") or 0) > horizon]:
            ledger.pop(rid, None)

    def _draft_compare_refused(self, workspace_id: str) -> bool:
        """True for a workspace that is purged, pending purge or being purged."""
        return bool(
            self.is_workspace_purged(workspace_id)
            or workspace_id in self._pending_purges
            or is_workspace_persistence_blocked(workspace_id)
        )

    # --------------------------------------------------------------- responses

    @staticmethod
    def _draft_compare_error(
        echo: Dict[str, Any],
        code: str,
        *,
        side: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        body = DraftCompareResponsePayload(
            **echo,
            status="error",
            errorCode=code,
            errorSide=side,
            metadata=metadata or None,
        )
        return body.model_dump(exclude_none=True)

    async def _emit_draft_compare_response(self, payload: Dict[str, Any]) -> bool:
        client = self._socket_client
        if client is None:
            logger.warning("draft_compare_response not sent: no socket client")
            return False
        return bool(await client.emit(DRAFT_COMPARE_RESPONSE, payload))

    # ----------------------------------------------------------------- handler

    async def on_draft_compare_request(self, data: Dict[str, Any]) -> None:
        """Handle draft_compare_request (Server -> AI_Maverick).

        Validates, de-dupes on ``requestId``, refuses purged workspaces, then
        schedules the comparison. Every exit that has a ``requestId`` answers.
        """
        raw = data if isinstance(data, dict) else {}
        echo: Dict[str, Any] = {
            "requestId": _id(raw.get("requestId")),
            "workspaceId": _id(raw.get("workspaceId")),
            "draftId": _id(raw.get("draftId")),
            "leftVersion": _version(raw.get("left")),
            "rightVersion": _version(raw.get("right")),
        }
        try:
            req = DraftCompareRequestPayload(**raw)
        except Exception as exc:
            logger.warning(
                "draft_compare status=error error=invalid_request fields={}",
                validation_fields(exc),
            )
            if echo["requestId"]:
                await self._emit_draft_compare_response(
                    self._draft_compare_error(echo, "invalid_request")
                )
            else:
                logger.warning("draft_compare_request has no requestId; cannot answer")
            return

        echo = {
            "requestId": req.requestId,
            "workspaceId": req.workspaceId,
            "draftId": req.draftId,
            "leftVersion": req.left.version,
            "rightVersion": req.right.version,
        }
        workspace_id = req.workspaceId
        request_id = req.requestId

        entry = (self._draft_compare_requests.get(workspace_id) or {}).get(request_id)
        if entry:
            age = time.time() - float(entry.get("ts") or 0.0)
            status = entry.get("status")
            if status == "in_flight" and age < (
                _run_timeout_seconds() + _INFLIGHT_SLACK_SECONDS
            ):
                logger.info("draft_compare re-send swallowed (in flight {:.0f}s)", age)
                return
            if status == "done" and age < DRAFT_COMPARE_REPLAY_SECONDS:
                delivered = await self._emit_draft_compare_response(entry["response"])
                logger.info(
                    "draft_compare re-send answered from cache (age {:.0f}s) "
                    "status={} delivered={}",
                    age,
                    entry["response"].get("status"),
                    "yes" if delivered else "no",
                )
                return

        if self._draft_compare_refused(workspace_id):
            logger.warning(
                "draft_compare status=error error=invalid_request "
                "(workspace purged or pending purge)"
            )
            await self._emit_draft_compare_response(
                self._draft_compare_error(echo, "invalid_request")
            )
            return

        self._draft_compare_prune(workspace_id)
        self._draft_compare_ledger(workspace_id)[request_id] = {
            "status": "in_flight",
            "ts": time.time(),
        }
        self._track_background_task(
            asyncio.create_task(self._run_draft_compare(req, echo)),
            label="draft_compare",
        )

    # ------------------------------------------------------------------- sides

    async def _read_compare_side(self, side: DraftCompareSide, name: str) -> _Side:
        """One version as Markdown. Raises ``_SideError`` with a response code."""
        from app.processing.draft_revision_base import (
            BaseUnreadable,
            digest_matches,
            fetch_base_docx,
        )

        if side.url:
            try:
                data = await fetch_base_docx(
                    side.url,
                    timeout_seconds=float(settings.draft_base_download_timeout_seconds),
                    max_bytes=int(settings.draft_base_max_bytes),
                )
            except BaseUnreadable as exc:
                code = "too_large" if exc.reason == "too_large" else "base_unreadable"
                raise _SideError(code, name) from None
            if not digest_matches(data, side.sha256):
                raise _SideError("digest_mismatch", name)
            result = await asyncio.to_thread(_inspect_docx, data, name)
            if result.tracked_changes or result.comments:
                logger.info(
                    "draft_compare side={} open_changes tracked={} comments={} "
                    "(compared as stored)",
                    name,
                    result.tracked_changes,
                    result.comments,
                )
        else:
            content = side.content or ""
            markdown = (
                await asyncio.to_thread(html_to_markdown, content)
                if side.format == "html"
                else content
            )
            if not (markdown or "").strip():
                raise _SideError("base_unreadable", name)
            result = _Side(markdown)
        if len(result.markdown) > int(settings.draft_compare_max_chars):
            raise _SideError("too_large", name)
        return result

    async def _read_compare_sides(
        self, req: DraftCompareRequestPayload
    ) -> Tuple[_Side, _Side]:
        """Both sides, read concurrently. The first failure in left-then-right
        order is raised."""
        results = await asyncio.gather(
            self._read_compare_side(req.left, "left"),
            self._read_compare_side(req.right, "right"),
            return_exceptions=True,
        )
        for res in results:
            if isinstance(res, asyncio.CancelledError):
                raise res
        for res in results:
            if isinstance(res, BaseException):
                raise res
        return results[0], results[1]

    # ----------------------------------------------------------------- summary

    async def _summarise_compare(
        self, result: CompareResult, timeout_seconds: float
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """``(summaryStatus, summary)``. Never raises except on cancellation."""
        from app.ai.gemini_client import gemini_client
        from app.llm.errors import is_generation_error
        from app.prompts.drafting import (
            DRAFT_COMPARE_SUMMARY_INSTRUCTION,
            build_draft_compare_summary_prompt,
        )

        listing = summary_input(result, int(settings.draft_compare_summary_max_chars))
        if not listing.sent_indexes:
            return "failed", None
        prompt = build_draft_compare_summary_prompt(listing.text)
        try:
            async with asyncio.timeout(max(timeout_seconds, 0.0)):
                raw = await gemini_client.generate(
                    prompt,
                    system_instruction=DRAFT_COMPARE_SUMMARY_INSTRUCTION,
                    temperature=_SUMMARY_TEMPERATURE,
                    max_tokens=_SUMMARY_MAX_TOKENS,
                    task=SUMMARY_TASK,
                    response_mime_type="application/json",
                )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            logger.warning("draft_compare summary timed out")
            return "failed", None
        except Exception as exc:
            logger.warning("draft_compare summary failed ({})", type(exc).__name__)
            return "failed", None
        if not isinstance(raw, str) or is_generation_error(raw):
            # A blocked or failed call is final: no retry, no other provider.
            logger.warning("draft_compare summary failed (generation error)")
            return "failed", None
        summary = validate_summary(raw, result, listing.sent_indexes)
        if summary is None:
            logger.warning("draft_compare summary failed (no valid content, {})", chars(raw))
            return "failed", None
        return ("partial" if listing.partial else "ok"), summary

    # ------------------------------------------------------------------- run

    @meter_usage
    async def _run_draft_compare(
        self, req: DraftCompareRequestPayload, echo: Dict[str, Any]
    ) -> None:
        """Read both sides, compare, summarise, answer, log one summary line."""
        workspace_id = req.workspaceId
        request_id = req.requestId
        started = time.monotonic()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _run_timeout_seconds()
        error: Optional[str] = None
        error_side: Optional[str] = None
        sides: Optional[Tuple[_Side, _Side]] = None
        result: Optional[CompareResult] = None
        summary_status = "-"
        summary: Optional[Dict[str, Any]] = None

        try:
            async with asyncio.timeout_at(deadline):
                sides = await self._read_compare_sides(req)
                result = await asyncio.to_thread(
                    compare_markdown, sides[0].markdown, sides[1].markdown
                )
            if not req.summarize:
                summary_status = "not_requested"
            elif not settings.draft_compare_summary_enabled:
                summary_status = "disabled"
            elif not result.has_changes:
                summary_status = "no_changes"
            else:
                # The summary is bounded by its own cap AND what is left of the
                # run's: a slow model must never cost the lawyer the diff.
                budget = min(
                    float(settings.draft_compare_summary_timeout_seconds),
                    deadline - loop.time(),
                )
                summary_status, summary = await self._summarise_compare(result, budget)
        except asyncio.CancelledError:
            # Shutdown (the event is unscoped, so a stop never lands here).
            # Forget the request so the backend's re-send runs it again.
            logger.warning(
                "draft_compare cancelled left_src={} right_src={}",
                req.left.source,
                req.right.source,
            )
            self._draft_compare_forget(workspace_id, request_id)
            raise
        except _SideError as exc:
            error, error_side = exc.code, exc.side
        except TimeoutError:
            error = "timeout"
        except Exception as exc:
            logger.warning("draft_compare failed ({})", type(exc).__name__)
            error = "compare_failed"

        usage = current_usage()
        model_called = bool(
            getattr(usage, "input_tokens", 0) or getattr(usage, "output_tokens", 0)
        )
        metadata = self._ingest_usage_metadata(workspace_id, usage) if model_called else None

        refused = self._draft_compare_refused(workspace_id)
        if refused:
            # The purge started while this ran: answer, cache nothing.
            error, error_side = "invalid_request", None

        if error is None and result is not None:
            payload = DraftCompareResponsePayload(
                **echo,
                status="ok",
                blocks=result.blocks,
                stats=result.stats,
                summaryStatus=summary_status,
                summary=summary,
                metadata=metadata or None,
            ).model_dump(exclude_none=True)
        else:
            payload = self._draft_compare_error(
                echo, error or "compare_failed", side=error_side, metadata=metadata
            )

        size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        if size > int(settings.draft_compare_max_response_bytes):
            # Keep the metadata so the spend is still reported.
            payload = self._draft_compare_error(echo, "too_large", metadata=metadata)
            size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

        if refused:
            self._draft_compare_forget(workspace_id, request_id)
        else:
            self._draft_compare_ledger(workspace_id)[request_id] = {
                "status": "done",
                "ts": time.time(),
                "response": payload,
            }
        delivered = await self._emit_draft_compare_response(payload)
        stats: Dict[str, Any] = (result.stats if result is not None else {}) or {}
        blocks: List[Any] = result.blocks if result is not None else []
        logger.info(
            "draft_compare status={} error={} side={} left_src={} right_src={} "
            "left_chars={} right_chars={} blocks={} changed={} inserted={} deleted={} "
            "summary={} model_called={} bytes={} delivered={} duration={:.1f}s",
            payload["status"],
            payload.get("errorCode", "-"),
            payload.get("errorSide", "-"),
            req.left.source,
            req.right.source,
            chars(sides[0].markdown) if sides else "-",
            chars(sides[1].markdown) if sides else "-",
            len(blocks),
            stats.get("changedBlocks", 0),
            stats.get("insertedBlocks", 0),
            stats.get("deletedBlocks", 0),
            payload.get("summaryStatus", "-"),
            "yes" if model_called else "no",
            size,
            "yes" if delivered else "no",
            time.monotonic() - started,
        )
