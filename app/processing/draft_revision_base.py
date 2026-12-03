"""Load the lawyer's latest draft version as the base of a revision (SIM-219).

On a drafting revision turn the backend sends ``latestVersion.url``: a
short-lived link to the latest stored .docx of the draft, which includes the
lawyer's own edits from the editor. This module reads that file once and
decides what the turn may do with it:

- ``base_unreadable``: the link failed or expired, the file is too large, its
  SHA-256 differs from ``latestVersion.sha256``, or it is not a valid .docx;
- ``open_changes``: the file still has tracked changes or comments
  (``docx_review_state``) and ``DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED``
  is off (the SIM-219 refusal);
- ``ok``: the body converted to drafting Markdown (``docx_markdown``).

SIM-245: with the setting on (the default), pending tracked changes are
accepted first (``docx_accept_changes``) and the turn revises the accepted
text; the lawyer's comments stay in ``docx_bytes`` and are also kept as
``comments_source`` so every export of the turn can carry them
(``docx_lawyer_comments``). A file whose changes cannot be accepted is
refused as ``base_unreadable`` (reason ``accept_failed``).

No model is called here. The URL is never stored and is logged only through
``safe_url``; the file's text is never logged.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from dataclasses import dataclass, field
from typing import Optional

from loguru import logger

from app.processing.docx_review_state import scan_review_state
from app.utils.redact import safe_url

OUTCOME_OK = "ok"
OUTCOME_OPEN_CHANGES = "open_changes"
OUTCOME_UNREADABLE = "base_unreadable"

OPEN_CHANGES_MESSAGE = (
    "This draft has tracked changes or comments that are still open, "
    "including any changes suggested by the AI. Accept or reject them in the "
    "editor, then ask again."
)
UNREADABLE_MESSAGE = (
    "I could not open the latest version of this draft, so I have not "
    "changed it. Please try again in a moment."
)


class BaseUnreadable(Exception):
    """The base file could not be fetched or is not usable. ``reason`` is a
    fixed code for logs, never content or a URL."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RevisionBase:
    outcome: str
    markdown: str = ""
    tracked_changes: int = 0
    comments: int = 0
    reason: Optional[str] = None  # set when outcome is base_unreadable
    # SIM-220: the file itself, kept for this turn only (the tracked-changes
    # path edits it). Never stored in the session or logged.
    docx_bytes: bytes = field(default=b"", repr=False)
    # SIM-245: pending tracked changes accepted before revising (the scan's
    # element count), and the accepted base the lawyer's comments are carried
    # from (empty when it has none). Turn-only, never stored or logged.
    accepted_changes: int = 0
    comments_source: bytes = field(default=b"", repr=False)

    def refusal(self) -> Optional[dict]:
        """The ``draftRefusal`` object for the ai_response, or None."""
        if self.outcome == OUTCOME_OPEN_CHANGES:
            if self.reason == "backend_flag":
                # The backend's own flag: the file was not read, so no counts.
                return {"code": OUTCOME_OPEN_CHANGES}
            return {
                "code": OUTCOME_OPEN_CHANGES,
                "trackedChanges": self.tracked_changes,
                "comments": self.comments,
            }
        if self.outcome == OUTCOME_UNREADABLE:
            return {"code": OUTCOME_UNREADABLE}
        return None

    def message(self) -> str:
        if self.outcome == OUTCOME_OPEN_CHANGES:
            return OPEN_CHANGES_MESSAGE
        if self.outcome == OUTCOME_UNREADABLE:
            return UNREADABLE_MESSAGE
        return ""


async def fetch_base_docx(
    url: str, *, timeout_seconds: float, max_bytes: int
) -> bytes:
    """Download the base file once, streamed, bounded by time and size."""
    import httpx

    clean = (url or "").strip()
    if not clean.lower().startswith(("https://", "http://")):
        raise BaseUnreadable("bad_url")
    try:
        async with asyncio.timeout(timeout_seconds):
            async with httpx.AsyncClient(
                timeout=timeout_seconds, follow_redirects=True
            ) as client:
                async with client.stream("GET", clean) as response:
                    if response.status_code != 200:
                        logger.warning(
                            "draft base download failed: status={} url={}",
                            response.status_code,
                            safe_url(clean),
                        )
                        raise BaseUnreadable(f"http_{response.status_code}")
                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise BaseUnreadable("too_large")
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise BaseUnreadable("too_large")
                    return bytes(buf)
    except BaseUnreadable:
        raise
    except asyncio.CancelledError:
        raise
    except (TimeoutError, httpx.TimeoutException):
        logger.warning("draft base download timed out: url={}", safe_url(clean))
        raise BaseUnreadable("timeout")
    except Exception as exc:
        logger.warning(
            "draft base download failed: {} url={}", type(exc).__name__, safe_url(clean)
        )
        raise BaseUnreadable("download_error")


def pending_changes_enabled() -> bool:
    """SIM-245 switch: revise with pending changes (accept, keep comments)."""
    from app.core.config import settings

    return bool(getattr(settings, "draft_revise_with_pending_changes_enabled", True))


def _inspect(docx_bytes: bytes, accept_pending: Optional[bool] = None) -> RevisionBase:
    """Scan, then (SIM-245) accept pending changes, then convert. Runs in a
    worker thread (zip + XML parsing). ``accept_pending`` None reads the
    setting."""
    from app.processing.docx_markdown import docx_to_draft_markdown

    if accept_pending is None:
        accept_pending = pending_changes_enabled()
    state = scan_review_state(docx_bytes)
    if not state.readable:
        return RevisionBase(outcome=OUTCOME_UNREADABLE, reason=state.reason)
    if state.has_open_changes and not accept_pending:
        return RevisionBase(
            outcome=OUTCOME_OPEN_CHANGES,
            tracked_changes=state.tracked_changes,
            comments=state.comments,
        )
    accepted = 0
    if state.tracked_changes > 0:
        from app.processing.docx_accept_changes import ACCEPT_OK, accept_tracked_changes

        result = accept_tracked_changes(docx_bytes)
        if result.outcome != ACCEPT_OK or result.docx is None:
            return RevisionBase(outcome=OUTCOME_UNREADABLE, reason="accept_failed")
        docx_bytes = result.docx
        accepted = result.accepted
    try:
        markdown = docx_to_draft_markdown(docx_bytes)
    except Exception:
        return RevisionBase(outcome=OUTCOME_UNREADABLE, reason="convert_failed")
    if not markdown.strip():
        return RevisionBase(outcome=OUTCOME_UNREADABLE, reason="empty_body")
    stripped = _strip_ai_comments(docx_bytes)
    return RevisionBase(
        outcome=OUTCOME_OK,
        markdown=markdown,
        docx_bytes=stripped,
        tracked_changes=state.tracked_changes,
        comments=state.comments,
        accepted_changes=accepted,
        # The AI-stripped file when the strip worked (a lawyer reply in an AI
        # thread is then already unlinked); the carry skips AI comments anyway.
        comments_source=(stripped or docx_bytes) if state.comments else b"",
    )


def _strip_ai_comments(docx_bytes: bytes) -> bytes:
    """SIM-234: the base without the AI's own review comments, so a tracked
    revision (SIM-220) never carries the previous review's comments. Lawyer
    comments are kept (SIM-245). On a failed strip the bytes are dropped and
    the turn builds the clean file."""
    from app.processing.docx_review_comments import (
        STRIP_FAILED,
        strip_ai_review_comments,
    )

    result = strip_ai_review_comments(docx_bytes)
    logger.info(
        "draft_review_comments_strip removed={} kept_replies={} outcome={}",
        result.removed,
        result.kept_replies,
        result.outcome,
    )
    if result.outcome == STRIP_FAILED or result.docx is None:
        return b""
    return result.docx


def digest_matches(data: bytes, expected: Optional[str]) -> bool:
    """True when ``expected`` (hex or base64 SHA-256) is absent or matches."""
    want = (expected or "").strip()
    if not want:
        return True
    digest = hashlib.sha256(data).digest()
    if want.lower() == digest.hex():
        return True
    return want == base64.b64encode(digest).decode("ascii")


async def load_revision_base(
    url: str, *, expected_sha256: Optional[str] = None
) -> RevisionBase:
    """Fetch and inspect the base file. Never raises except on cancellation.

    A file whose digest differs from ``expected_sha256`` (the backend's
    ``latestVersion.sha256``) is not the version the backend means:
    refused as unreadable.
    """
    from app.core.config import settings

    try:
        data = await fetch_base_docx(
            url,
            timeout_seconds=float(settings.draft_base_download_timeout_seconds),
            max_bytes=int(settings.draft_base_max_bytes),
        )
    except BaseUnreadable as exc:
        return RevisionBase(outcome=OUTCOME_UNREADABLE, reason=exc.reason)
    if not digest_matches(data, expected_sha256):
        return RevisionBase(outcome=OUTCOME_UNREADABLE, reason="sha256_mismatch")
    return await asyncio.to_thread(_inspect, data)
