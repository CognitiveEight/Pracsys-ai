"""
Drafting Assistant agent.

Two responsibilities:

1) Proactive *suggested drafts* — generated alongside `analysis_report` /
   `procedural_timeline` when a workspace is created or synced. Output is a
   list of 4–6 `{title, relevance, description}` items shown in the Drafting
   Assistant panel.

2) Multi-turn drafting *conversation*, keyed by `actionable_id` (one draft
   session per lawyer click on "Start New Draft"). The lawyer picks a
   template / suggested-draft / blank; the agent analyzes the template
   against the case, asks for missing slots in chat, then renders the final
   draft as a Markdown string in `draftDocument.content`.

The agent reuses:
  - `app.processing.file_handlers.FileProcessor.process_file_by_extension`
    for template text extraction.
  - `app.processing.document_processor.document_processor._download_file`
    for fetching template URLs (signed GCS links).
  - `app.vectorstore.qdrant.vector_store` user/workspace state caches for
    template storage and draft-session persistence.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import re
import time
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import replace as dc_replace
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from loguru import logger

from app.utils.redact import chars, safe_url

from app.ai.gemini_client import gemini_client
from app.prompts.drafting import (
    DOC_CLASS_CORRESPONDENCE,
    DRAFT_RENDER_INSTRUCTION,
    DRAFT_TRANSLATE_INSTRUCTION,
    DRAFTING_CHAT_INSTRUCTION,
    DRAFTING_ROUTER_INSTRUCTION,
    ADVOCATE_DIRECTORY_KICKOFF_NOTE,
    ADVOCATE_ON_RECORD_KICKOFF_NOTE,
    PROFILE_TOKEN_INSTRUCTION,
    QUESTION_DEDUP_INSTRUCTION,
    SUGGESTED_DRAFTS_INSTRUCTION,
    TEMPLATE_APPLICABILITY_INSTRUCTION,
    TEMPLATE_CLEANUP_INSTRUCTION,
    TEMPLATE_CLASSIFY_INSTRUCTION,
    TEMPLATE_DIFF_INSTRUCTION,
    TEMPLATE_DOCUMENT_TYPE_LABELS,
    TEMPLATE_FILL_INSTRUCTION,
    TEMPLATE_KICKOFF_INSTRUCTION,
    TEMPLATE_MATCH_INSTRUCTION,
    TEMPLATE_MATCH_SCORE_INSTRUCTION,
    TEMPLATE_PROFILE_INSTRUCTION,
    TEMPLATE_VARIABLE_KINDS,
    build_chat_reply_prompt,
    build_draft_render_prompt,
    build_draft_translate_prompt,
    build_router_prompt,
    build_question_dedup_prompt,
    build_suggested_drafts_prompt,
    build_template_applicability_prompt,
    build_template_match_score_prompt,
    build_template_cleanup_prompt,
    build_template_classify_prompt,
    build_template_diff_prompt,
    build_template_fill_prompt,
    build_template_kickoff_prompt,
    build_template_match_prompt,
    build_template_profile_prompt,
    infer_document_class,
)
from app.core.roles import DEFAULT_WORKSPACE_ROLE
from app.processing import advocate_fill as adv
from app.processing.draft_format import select_format_layout, without_image_links
from app.processing.draft_markdown import (
    count_placeholders,
    normalization_enabled,
    normalize_if_enabled,
)
from app.langgraph.template_store import GLOBAL_SCOPE, pin_template_version, version_pins


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Templates are no longer persisted in Qdrant — they live in the in-memory
# `app.langgraph.template_store.template_store`, fed in real time by the
# inbound `global_template_sync` socket event (the full published set is
# requested on every connect). Only drafting-session state still uses the
# Qdrant cache.
DRAFTING_SESSION_CACHE_KIND = "drafting_session"

# SIM-217: the lawyer's chosen court / letterhead format for the turn being
# handled — the request's own, else the one stored in the drafting session.
# Read by `_export_draft_docx`, so every render route (first draft, revision,
# translation, finalize) applies it without each caller passing it through.
_TURN_FORMAT_LAYOUT: contextvars.ContextVar[Optional[Dict[str, Any]]] = (
    contextvars.ContextVar("drafting_turn_format_layout", default=None)
)

# How many characters of the extracted template body to read when
# classifying the document type. Indian legal documents often spend the
# first 1-2k chars on court header, addressee block, "REGISTERED A.D."
# preambles, and party arrays — the document-type heading ("LEGAL
# NOTICE", "BAIL APPLICATION", "MOST RESPECTFULLY SHOWETH") commonly
# appears AFTER that boiler-plate, so a generous window matters.
_CLASSIFY_CONTENT_CHARS = 4000

# SIM-220: the lawyer's base .docx and the Markdown adopted from it, for the
# current turn only (set by _adopt_revision_base, cleared when handle_turn
# returns). Never stored in the session or Qdrant.
_TURN_REVISION_BASE: ContextVar[Optional[Tuple[bytes, str]]] = ContextVar(
    "drafting_turn_revision_base", default=None
)


class _PendingBase:
    """SIM-245: what the turn's base needed before revising. ``source`` is the
    accepted base the lawyer's comments are carried from (empty when it has
    none); ``not_carried`` counts comments a failed carry left out. Turn-only
    (``_TURN_PENDING_BASE``); never stored in the session or logged."""

    __slots__ = ("accepted", "comments", "source", "not_carried")

    def __init__(self, accepted: int, comments: int, source: bytes) -> None:
        self.accepted = accepted
        self.comments = comments
        self.source = source
        self.not_carried = 0


_TURN_PENDING_BASE: ContextVar[Optional[_PendingBase]] = ContextVar(
    "drafting_turn_pending_base", default=None
)


def pending_accepted_notice(count: int) -> str:
    """SIM-245: the reply's count sentence (a count only, never content)."""
    if count == 1:
        return "1 pending change was accepted before revising."
    return f"{count} pending changes were accepted before revising."


def comments_not_carried_notice(count: int) -> str:
    """SIM-245: said only when a comment could not be carried over."""
    noun = "comment" if count == 1 else "comments"
    return (
        f"{count} {noun} from the previous version could not be added to this "
        "file; the previous version in the history still has them."
    )


def _carry_comments_sync(source: bytes, data: bytes):
    from app.processing.docx_lawyer_comments import carry_lawyer_comments

    return carry_lawyer_comments(source, data)


async def _with_lawyer_comments(data: bytes) -> bytes:
    """SIM-245: ``data`` (the file about to be uploaded) with the lawyer's
    comments of the turn's base, before SIM-234 adds the review's comments.
    The identity when the base had none. One summary line, counts only."""
    pending = _TURN_PENDING_BASE.get()
    if pending is None or not pending.source or not data:
        return data
    from app.processing.docx_lawyer_comments import CARRY_FAILED

    try:
        res = await asyncio.to_thread(_carry_comments_sync, pending.source, data)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("draft_lawyer_comments failed: {}", type(exc).__name__)
        pending.not_carried = pending.comments
        return data
    pending.not_carried = pending.comments if res.outcome == CARRY_FAILED else 0
    logger.info(
        "draft_lawyer_comments outcome={} comments={} kept={} reanchored={} fallback={} "
        "with_thread={} added={} replies={}",
        res.outcome,
        res.comments or pending.comments,
        res.kept,
        res.reanchored,
        res.fallback,
        res.with_thread,
        res.added,
        res.replies,
    )
    return res.docx
# SIM-237: the advocates of the current turn (validated request fields, the
# list used, the session's pick). Set and reset in handle_turn; never stored.
# Only the picked directory ids and one flag go into the drafting session.
_TURN_ADVOCATES: ContextVar[Optional[adv.TurnAdvocates]] = ContextVar(
    "drafting_turn_advocates", default=None
)
ADVOCATE_SELECTION_KEY = "advocates_on_record_selection"
ADVOCATE_ASKED_KEY = "advocates_question_asked"
ADVOCATE_REASKED_KEY = "advocates_question_reasked"


def _advocate_fill_enabled() -> bool:
    from app.core.config import settings

    return bool(getattr(settings, "advocate_profile_fill_enabled", True))


def _turn_advocate_ctx() -> Optional[adv.AdvocateContext]:
    turn = _TURN_ADVOCATES.get()
    return turn.ctx if turn is not None else None


def _mask_turn(text: Optional[str]) -> Optional[str]:
    """SIM-237: the turn's advocate values in ``text`` become fixed tokens."""
    turn = _TURN_ADVOCATES.get()
    if turn is None or turn.ctx is None or not text:
        return text
    started = time.perf_counter()
    out, count = adv.mask_count(text, turn.ctx)
    turn.masked += count
    turn.ms += (time.perf_counter() - started) * 1000
    return out


def _unmask_turn(text: Optional[str], *, draft: bool = False) -> Optional[str]:
    """SIM-237: restore the turn's tokens in model output before it is kept.

    ``draft`` for the draft's own text: an unpicked directory advocate's token
    becomes a placeholder there, never that advocate's details."""
    turn = _TURN_ADVOCATES.get()
    if turn is None or turn.ctx is None or not text or "{{" not in text:
        return text
    out, count = adv.unmask_count(text, turn.ctx, draft=draft)
    turn.stats.tokens_restored += count
    return out


def _mask_values(values: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A copy of ``values`` with every string value masked (gathered facts)."""
    if not isinstance(values, dict):
        return {}
    if _turn_advocate_ctx() is None:
        return values
    return {k: _mask_turn(v) if isinstance(v, str) else v for k, v in values.items()}


def _with_on_record_note(prompt: str) -> str:
    """SIM-237: add the kickoff's advocates note when this turn has a list
    (the case's own, or a pick) or a chamber directory to ask from; identity
    otherwise."""
    ctx = _turn_advocate_ctx()
    if ctx is None:
        return prompt
    if ctx.on_record:
        return "{}\n\n{}".format(prompt, ADVOCATE_ON_RECORD_KICKOFF_NOTE)
    if ctx.directory:
        return "{}\n\n{}".format(prompt, ADVOCATE_DIRECTORY_KICKOFF_NOTE)
    return prompt


def _with_token_instruction(prompt: str) -> str:
    """Add PROFILE_TOKEN_INSTRUCTION only when the prompt carries a token."""
    if _turn_advocate_ctx() is None or not adv.has_token(prompt):
        return prompt
    return "{}\n\n{}".format(prompt, PROFILE_TOKEN_INSTRUCTION)


def _advocate_review_kwargs(variables: Any) -> Dict[str, Any]:
    """SIM-237: the review's ``profile_filled_keys``/``mask``/``unmask``, or
    nothing (so the review call is unchanged without advocates)."""
    ctx = _turn_advocate_ctx()
    if ctx is None:
        return {}
    return {
        "profile_filled_keys": adv.covered_variable_keys(variables or [], ctx),
        "mask": lambda text: _mask_turn(text) or "",
        "unmask": lambda text: _unmask_turn(text) or "",
    }


def _fill_advocates(markdown: str) -> str:
    """SIM-237: restore tokens and fill advocate slots (identity without
    advocates). Idempotent, so it runs again after every model pass."""
    turn = _TURN_ADVOCATES.get()
    if turn is None or turn.ctx is None or not markdown:
        return markdown
    started = time.perf_counter()
    out, stats = adv.fill_markdown(markdown, turn.ctx)
    turn.stats.add(stats)
    turn.ms += (time.perf_counter() - started) * 1000
    return out


# Added to the revision prompt only when the result is delivered as tracked
# changes: every character the model rewrites becomes a suggested change.
TRACKED_REVISION_VERBATIM_INSTRUCTION = (
    "TRACKED-CHANGES REVISION: your output is compared word by word with the "
    "previous draft and every difference is shown to the lawyer as a "
    "suggested change. Copy every paragraph, table cell and heading you are "
    "not asked to change exactly, character for character (same wording, "
    "punctuation, numbering and order). Change only what the request needs."
)
# Appended to the reply when a revision rewrote too much to be shown as
# suggested changes (an intent change, a full redraft, a translation).
TRACKED_FALLBACK_NOTICE = (
    "This change rewrote most of the draft, so it comes as a new clean version "
    "instead of suggested changes. The previous version is still in the history."
)

# DOCX export. Generated drafts are stored by app.storage.draft_files
# (drafts/<workspaceId>/, SIM-211); this prefix holds the original template
# skeletons we retain so future drafts can reuse the lawyer's formatting.
_DOCX_MIME = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
# The drafts bucket is shared with the backend, which owns `templates/`,
# `letterheads/`, `avatars/` and `audio/`. The AI's template skeletons live
# under their own prefix so the two can never overwrite each other. Skeletons
# saved earlier under `templates/` stay readable: each template stores its full
# gs:// URI (`template_docx_gcs_uri`).
_TEMPLATE_GCS_PREFIX = "ai-templates"
# Photo/scan template uploads that the SIM-206 reader can rebuild as .docx.
_TEMPLATE_IMAGE_EXTENSIONS = ("jpg", "jpeg", "png", "webp", "tif", "tiff", "bmp")


def _is_missing_object_error(exc: Exception) -> bool:
    """True when a download error means the file is GONE (not transient).

    Detects a definitive "object does not exist" from GCS / HTTP:
    ``404 NoSuchKey`` / ``No such object`` / ``The specified key does not
    exist``. Deliberately does NOT match ``403`` (expired signed URL) or
    network/timeout errors — we only treat a confirmed-missing object as
    an orphan worth purging from the template cache.
    """
    msg = str(exc).lower()
    if "nosuchkey" in msg:
        return True
    if "no such object" in msg:
        return True
    if "specified key does not exist" in msg:
        return True
    if "404" in msg and "not found" in msg:
        return True
    return False

_RELEVANCE_VALUES = {"High", "Medium", "Low"}
_VALID_SOURCES = {"template", "suggestedDraft", "blank"}
_MAX_SUGGESTIONS = 6
# When the lawyer has reusable templates, the panel may carry a few extra
# cards so every applicable template is guaranteed a slot without crowding
# out the LLM's free case-driven suggestions. See _ensure_template_coverage.
_MAX_SUGGESTIONS_WITH_TEMPLATES = 8

# Retained for reference / potential reuse. Template-backed cards are no longer
# hidden by a score gate: every matching draft is surfaced (with its % score)
# so the lawyer picks one from the selection modal. See _threshold_and_rank.
_MIN_TEMPLATE_MATCH_SCORE = 50

# Version of the template "drafting blueprint" profiling schema. Bump this
# whenever the profiler's variable-capture rules change so already-cached
# templates (profiled under an older schema) are re-profiled on next use rather
# than serving a stale registry. v2 adds capture of content/substantiation
# clauses (grounds, claims/defences, heads of loss/relief, representations …).
# v3 adds: email in sender block always captured; hardcoded demand/compensation
# amounts always captured as per-matter variables (fill_from_case: false).
# v4 adds: domain-neutral variable wording (labels/questions must not name the
# template's original subject-matter or parties, e.g. "the watch") + no
# overlapping/umbrella variables — forces re-profiling so reused templates ask
# matter-agnostic questions.
PROFILE_SCHEMA_VERSION = 4

# Defaults for the drafting-blueprint controls the lawyer can override in the
# dashboard. Used when we PROPOSE a fresh blueprint (the user then edits these
# on the "AI Drafting Blueprint & Variables Approval" screen).
_DEFAULT_DRAFT_DEPTH = "Detailed & Comprehensive"
_DEFAULT_STRUCTURE_STYLE = "Sectioned Clauses"
_DEFAULT_GUARDRAIL_LEVEL = "Comprehensive"

# Strip IPC / CrPC / Indian Evidence Act mentions defensively in case the
# model slips. The existing applicable-laws normaliser already does this for
# its own payload, but the drafting outputs are independent.
_FORBIDDEN_ACT_PATTERNS = (
    re.compile(r"\bindian penal code\b", re.IGNORECASE),
    re.compile(r"\bI\.?P\.?C\.?\b"),
    re.compile(r"\bcode of criminal procedure\s*,?\s*1973\b", re.IGNORECASE),
    re.compile(r"\bCr\.?P\.?C\.?\s*,?\s*1973\b"),
    re.compile(r"\bindian evidence act\s*,?\s*1872\b", re.IGNORECASE),
)


def _strip_code_fences(text: str) -> str:
    """Remove ```json``` fences and stray markdown if the model added them."""
    if not text:
        return ""
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```\w*\s*", "", raw)
        raw = re.sub(r"\s*```\s*$", "", raw).strip()
    return raw


# High-signal markers of a slot that was left UNFILLED in a rendered draft.
# These are the placeholder shapes the render prompt is told to fall back to
# when neither the case context nor the lawyer supplied a value — we scan the
# finished draft for them so a draft with holes is never shipped as "complete"
# without flagging exactly what is still missing.
_RESIDUAL_PLACEHOLDER_PATTERNS = (
    re.compile(r"<[^<>\n]{1,80}>"),            # <Client Address>, <Issuance Date>
    re.compile(r"\{\{[^{}\n]{1,80}\}\}"),      # {{handlebars}}
    re.compile(r"_{3,}"),                       # ____ underscore blanks
    re.compile(r"X{4,}", re.IGNORECASE),        # XXXX
    re.compile(r"\(\s*to be filled[^)]*\)", re.IGNORECASE),
    re.compile(r"\[(?:[^\[\]\n]*?(?:address|name|number|date|amount|insert|"
               r"to be filled|tbd|xxxx|placeholder)[^\[\]\n]*?)\]", re.IGNORECASE),
)


# Statutory citations in a rendered draft. Deliberately NARROW — the broad
# `agent.has_potential_law_citation` prefilter matches "pursuant to" and any
# capitalised "...Act", so it fires on every notice that mentions an Agreement.
_DRAFT_CITATION_RE = re.compile(
    r"(?:\bSections?\s+\d+[A-Za-z()\d/\s,and]*?\s+of\s+the\s+[A-Z][\w.,'\- ]{3,60}?"
    r"(?:Act|Sanhita|Adhiniyam|Code|Rules|Regulations)"
    r"(?:,\s*\d{4})?"
    r"|\bunder\s+(?:the\s+)?(?:BNS|BNSS|BSA|IPC|CrPC|CPC)\b[\s\w.,()/]{0,40}"
    r"|\bSections?\s+\d+[A-Za-z()\d/]*\s+(?:of\s+)?(?:the\s+)?(?:BNS|BNSS|BSA|IPC|CrPC|CPC)\b)",
    re.IGNORECASE,
)

# A citation is load-bearing when it is a fact of the record (an FIR that was
# actually registered), a regulator's direction actually breached, or the
# provision that makes the notice itself statutory. Those are expected in
# correspondence and must not be counted against the draft.
_LOAD_BEARING_CITATION_RE = re.compile(
    r"(?:F\.?I\.?R\.?|Crime\s+No|Charge\s*-?sheet|First\s+Information\s+Report"
    r"|Negotiable\s+Instruments|Section\s+138|Section\s+142"
    r"|Arbitration\s+and\s+Conciliation|Section\s+21\b|Section\s+80\b"
    r"|Reserve\s+Bank|RBI|TRAI|SEBI|IRDAI)",
    re.IGNORECASE,
)

_CORRESPONDENCE_CITATION_BUDGET = 3


def _unsupported_draft_citations(markdown: str) -> List[str]:
    """Statutory citations in a correspondence draft that look decorative.

    Diagnostic only — nothing is stripped. A citation is ignored when a
    load-bearing marker (FIR / regulator / statutory-notice provision) sits
    within 200 characters of it, which is where the reference notices put
    theirs ("FIR No. 150/2025 ... under Sections 318(4) ... BNS").
    """
    if not markdown:
        return []
    flagged: List[str] = []
    for m in _DRAFT_CITATION_RE.finditer(markdown):
        window = markdown[max(0, m.start() - 200): m.end() + 200]
        if _LOAD_BEARING_CITATION_RE.search(window):
            continue
        text = " ".join(m.group(0).split())
        if text not in flagged:
            flagged.append(text)
    return flagged


def _residual_placeholders(markdown: str) -> List[str]:
    """Return the distinct unfilled-placeholder tokens left in a rendered draft.

    Used as a post-render safety net: if the kickoff failed to ask for a slot
    and neither the case nor the lawyer supplied it, the render leaves a marked
    placeholder. We surface those so the draft is never silently shipped with
    holes. Conservative by design — only high-signal markers (angle/handlebar
    tokens, underscore blanks, XXXX, "to be filled", and bracket tokens whose
    text names a slot) are matched, to avoid flagging ordinary legal prose."""
    if not markdown:
        return []
    found: List[str] = []
    seen: set = set()
    for pat in _RESIDUAL_PLACEHOLDER_PATTERNS:
        for m in pat.finditer(markdown):
            tok = m.group(0).strip()
            key = tok.lower()
            if tok and key not in seen:
                seen.add(key)
                found.append(tok)
    return found


_PLACEHOLDER_TOKEN_RE = re.compile(r"<[^<>\n]{1,60}>")


def _restore_regressed_values(
    previous_md: str, new_md: str
) -> "tuple[str, List[str]]":
    """Repair a re-render that re-blanked an already-filled field — for ANY
    field in ANY template, by aligning whole lines (layout-independent, no
    field names or value patterns hard-coded).

    A revision changes very little, so the new draft is nearly line-for-line
    identical to the previous one. For each NEW-draft line that still contains a
    `<placeholder>`, find the most similar PREVIOUS-draft line that is itself
    placeholder-FREE (i.e. was filled). If they match closely enough, the field
    regressed — restore the whole previous line. Lines that were empty in both
    drafts have no placeholder-free counterpart, so they are left untouched.
    Restoring the entire line (rather than a regex-extracted value) means it
    works regardless of layout — `Survey No. 262/4`, `(GSTIN: …)`,
    `Enrollment No.: …`, inline prose, etc. Deterministic safety net behind the
    prompt-level preservation rule. Returns ``(repaired_md, restored_labels)``."""
    if not previous_md or not new_md:
        return new_md, []
    import difflib

    prev_lines = previous_md.splitlines()
    # Candidate sources: previous lines that are filled (no placeholder) and
    # carry enough text to match on.
    prev_candidates = [
        p for p in prev_lines
        if p.strip() and not _PLACEHOLDER_TOKEN_RE.search(p)
    ]
    if not prev_candidates:
        return new_md, []

    def _tokens(s: str) -> List[str]:
        return [t for t in re.split(r"\s+", s) if t]

    new_lines = new_md.splitlines()
    out_lines = list(new_lines)
    restored: List[str] = []
    for i, line in enumerate(new_lines):
        if not _PLACEHOLDER_TOKEN_RE.search(line):
            continue  # this line is fine — nothing re-blanked here
        # The "scaffolding" around the placeholder (label / prose), minus the
        # empty slot itself. The filled previous line must contain this text.
        new_stable = _PLACEHOLDER_TOKEN_RE.sub("", line).strip()
        nt = _tokens(new_stable)
        if not nt or len(new_stable) < 3:
            continue  # too little context to match safely
        best = None
        best_contained = 0.0
        best_ratio = 0.0
        for pline in prev_candidates:
            pt = set(_tokens(pline))
            # Fraction of the regressed line's scaffolding tokens present in the
            # candidate — length-insensitive, so a long value doesn't lower it.
            contained = sum(1 for t in nt if t in pt) / len(nt)
            if contained < best_contained:
                continue
            ratio = difflib.SequenceMatcher(None, new_stable, pline.strip()).ratio()
            if contained > best_contained or ratio > best_ratio:
                best_contained = contained
                best_ratio = ratio
                best = pline
        # The scaffolding fully matches a filled previous line ⇒ the field was
        # filled before and got re-blanked. Restore the whole previous line.
        # Single-token scaffolds need a stronger overall-similarity floor to
        # avoid spurious matches.
        if (
            best is not None
            and best_contained >= 0.8
            and (len(nt) >= 2 or best_ratio >= 0.6)
        ):
            out_lines[i] = best
            restored.append(new_stable[:48])
    return "\n".join(out_lines), restored


# Matches a literal decimal enumerator at the start of a line:
#   "8. That due to..."      -> num="8"
#   "**8.** That due to..."  -> num="8" (bold-wrapped)
#   "9) Whereas..."          -> num="9" (paren style)
#   "  8. Indented item"     -> num="8" (up to 3 leading spaces)
# Must NOT match:
#   "22.07.2026"   — no whitespace boundary after the punctuation
#   "1.1 Sub-para" — same reason
_ENUM_RE = re.compile(
    r"^(?P<indent>[ \t]{0,3})"
    r"(?P<bopen>\*\*)?"
    r"(?P<num>\d{1,3})"
    r"(?P<punct>[.)])"
    r"(?P<bclose>\*\*)?"
    r"(?P<sp>[ \t]+)"
    r"(?!\d)"
)


def _renumber_draft_markdown(markdown: str) -> "tuple[str, int]":
    """Deterministically repair a numbered sequence that resets mid-document
    to stale source-boilerplate numbers (e.g. '...20., 21., 8., 9....').

    Tracks one running "active sequence" over literal decimal enumerators at
    the start of a markdown line (plain-paragraph numbering — real Markdown
    ordered-list blocks are auto-renumbered by Word on export regardless, so
    touching them here is a harmless no-op):

      - N == 1        -> always starts a NEW sequence. This alone covers
                          every legitimate restart (PRAYER/RELIEF list,
                          AFFIDAVIT, VAKALATNAMA, LIST OF ASSETS) with no
                          heading/section detection needed.
      - N == last + 1 -> continues the active sequence untouched.
      - anything else -> gap, repeat, or backslide (the exact defect).
                          Rewritten to last + 1, sequence continues from there.

    Fenced code blocks are passed through untouched. Only the enumerator's
    digits are replaced — indentation, bold wrapper, punctuation style, and
    all following text are preserved. Idempotent.

    Returns (fixed_markdown, count_of_rewritten_enumerators).
    """
    lines = markdown.split("\n")
    out: List[str] = []
    in_fence = False
    active = False
    last = 0
    rewritten = 0

    for line in lines:
        if line.strip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue

        m = _ENUM_RE.match(line)
        if not m:
            # Blank lines, prose, roman/letter sub-items, ALL-CAPS structural
            # lines (VERSUS, VERIFICATION), and markdown headings fall through
            # here and neither reset nor break the active sequence.
            out.append(line)
            continue

        n = int(m.group("num"))
        if n == 1:
            active, last = True, 1
            out.append(line)
            continue
        if active and n == last + 1:
            last = n
            out.append(line)
            continue
        if active:
            new_n = last + 1
            start, end = m.span("num")
            out.append(line[:start] + str(new_n) + line[end:])
            last = new_n
            rewritten += 1
            continue
        # First enumerator in the whole doc and it isn't "1" — start
        # tracking from whatever it is rather than force a baseless rewrite.
        active, last = True, n
        out.append(line)

    return "\n".join(out), rewritten


def _parse_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Parse text expected to be a JSON object; return None on failure."""
    raw = _strip_code_fences(text)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        # Try to locate the first {...} block
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _parse_json_array(text: str) -> List[Any]:
    """Parse text expected to be a JSON array; return [] on failure."""
    raw = _strip_code_fences(text)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        m = re.search(r"\[[\s\S]*\]", raw)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except Exception:
            return []
    return data if isinstance(data, list) else []


def _looks_like_forbidden_act(text: str) -> bool:
    if not text:
        return False
    return any(p.search(text) for p in _FORBIDDEN_ACT_PATTERNS)


def _filename_for_extraction(name: Optional[str], extension: Optional[str]) -> str:
    """Produce a filename with extension so FileProcessor can route extraction."""
    from app.processing.file_handlers import filename_for_extraction

    return filename_for_extraction((name or "").strip() or "template", extension)


def needs_doc_conversion(payload: Optional[Dict[str, Any]]) -> bool:
    """SIM-228: a cached .doc template that has never been through conversion.

    True only when a converter is installed, so a host without LibreOffice
    does not re-ingest (and re-profile) the template on every sync.
    """
    return bool(
        payload
        and (payload.get("extension") or "").lower() == "doc"
        and not payload.get("doc_conversion")
        and _doc_converter_available()
    )


def _doc_converter_available() -> bool:
    """SIM-228: .doc templates can be converted (enabled and soffice on PATH)."""
    from app.core.config import settings as _s
    from app.processing.doc_to_docx import is_available

    return bool(getattr(_s, "template_doc_convert_enabled", True)) and is_available()


async def _convert_doc_template(data: bytes) -> Optional[bytes]:
    """SIM-228: .doc → .docx off the event loop; None on any failure."""
    from app.processing.doc_to_docx import convert_doc_to_docx

    try:
        return await asyncio.to_thread(convert_doc_to_docx, data)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.opt(exception=exc).warning("doc template conversion raised")
        return None


def _template_skeleton_blob(
    user_id: str, template_id: str, scope: Optional[str], version: Any
) -> str:
    """GCS object name for a template's DOCX skeleton.

    A global template's skeleton is shared by every lawyer and frozen per
    version, so it is keyed by template and version, never by a lawyer.
    """
    if scope == GLOBAL_SCOPE:
        return f"{_TEMPLATE_GCS_PREFIX}/global/{template_id}/v{version or 0}.docx"
    return f"{_TEMPLATE_GCS_PREFIX}/{user_id}/{template_id}.docx"


def _as_int(value: Any) -> Optional[int]:
    """A backend version number, or None when absent or not a whole number."""
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None


def _first_heading(markdown: str) -> str:
    """The text of a Markdown draft's first heading (title fallback)."""
    for line in (markdown or "").splitlines():
        m = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if m:
            return m.group(1).replace("**", "").strip()[:120]
    return ""


def _word_count(text: str) -> int:
    return len([t for t in re.split(r"\s+", text or "") if t])


def _check_totals(markdown: str) -> str:
    """Flag (or fix) wrong table totals; one count-only log line (SIM-209)."""
    from app.processing.draft_totals import check_table_totals, totals_fix_enabled

    try:
        fix = totals_fix_enabled()
        out, issues = check_table_totals(markdown, fix=fix)
    except Exception as exc:
        logger.opt(exception=exc).warning("draft totals check failed; draft unchanged")
        return markdown
    if issues:
        logger.info("draft_totals wrong={} tables={} action={}", len(issues),
                    len({i.table for i in issues}), "fixed" if fix else "flagged")
    return out


@dataclass(frozen=True)
class DocxBuildResult:
    """Outcome of :meth:`DraftingAgent.build_docx_from_text` (SIM-216).

    ``reason`` is None on success, else ``render_failed`` / ``upload_failed``.
    ``route`` is the render route taken (``defaults``, ``skeleton_clone``,
    ``llm_diff``, ``template_fill``, ``heuristic_fill``) or ``none``.
    ``template`` is ``none`` (no template asked for), ``found`` or ``missing``
    (asked for but not held; the standard layout was used instead).
    """

    url: Optional[str]
    route: str
    reason: Optional[str]
    template: str


TRACKED_REASON_TOO_MANY = "too_many_changes"


def _tracked_revisions_enabled() -> bool:
    """SIM-220 switch: revisions as tracked changes in the lawyer's file."""
    from app.core.config import settings as _settings

    return bool(getattr(_settings, "draft_revisions_as_tracked_changes", False))


def _draft_review_enabled() -> bool:
    """SIM-230 switch: a review after every delivered draft."""
    from app.core.config import settings as _settings

    return bool(getattr(_settings, "draft_review_enabled", True))


def _review_comments_enabled() -> bool:
    """SIM-234 switch: the review as Word comments in the delivered file."""
    from app.core.config import settings as _settings

    return bool(getattr(_settings, "draft_review_docx_comments_enabled", False))


def _draft_sources_enabled() -> bool:
    """SIM-239 switch: the source of each date and amount of a draft."""
    from app.core.config import settings as _settings

    return bool(getattr(_settings, "draft_sources_enabled", False))


def _draft_sources_comments_enabled() -> bool:
    """SIM-239 switch: the sources as Word comments too (needs SIM-234 on)."""
    from app.core.config import settings as _settings

    return bool(getattr(_settings, "draft_sources_docx_comments_enabled", False))


def _annotate_with_review(
    docx_bytes: bytes,
    review: Dict[str, Any],
    anchors: Dict[str, str],
    fact_items: Optional[List[Tuple[str, int, str]]] = None,
):
    """Worker-thread body of the SIM-234 hook: the review's comment plan
    written into ``docx_bytes``. ``fact_items`` (SIM-239) are the fact
    comments, placed last. Returns a ``CommentResult``; never raises."""
    from app.processing.docx_review_comments import add_review_comments, review_comment_items

    return add_review_comments(docx_bytes, review_comment_items(review, anchors, fact_items))


def _comments_outcome_code(result: Any) -> str:
    """``applied|skipped|verify_failed|error`` for the summary line."""
    from app.processing.docx_review_comments import REASON_ERROR, REASON_VERIFY

    if result is None:
        return "skipped"
    if result.applied:
        return "applied"
    if result.reason == REASON_VERIFY:
        return "verify_failed"
    if result.reason == REASON_ERROR:
        return "error"
    return "skipped"


def _review_for_document(
    session_state: Dict[str, Any], draft_document: Any
) -> Optional[Dict[str, Any]]:
    """The stored review when it describes ``draft_document``'s version (SIM-230).

    The same echo rule ``draftDocument`` follows: a later turn that shows the
    same version shows the same review; any other version shows none.
    """
    if not _draft_review_enabled() or not isinstance(draft_document, dict):
        return None
    review = session_state.get("last_draft_review")
    if not isinstance(review, dict):
        return None
    if _as_int(review.get("version")) != _as_int(draft_document.get("version")):
        return None
    return review


def _sources_for_document(
    session_state: Dict[str, Any], draft_document: Any
) -> Optional[List[Dict[str, Any]]]:
    """The stored ``draftSources`` when they describe ``draft_document``'s
    version (SIM-239); the echo rule of :func:`_review_for_document`."""
    if not _draft_sources_enabled() or not isinstance(draft_document, dict):
        return None
    stored = session_state.get("last_draft_sources")
    if not isinstance(stored, dict) or not isinstance(stored.get("items"), list):
        return None
    if _as_int(stored.get("version")) != _as_int(draft_document.get("version")):
        return None
    return stored["items"]


def _docx_delivery_fields(markdown: str, download_url: Optional[str]) -> Dict[str, Any]:
    """Additive ``draftDocument`` fields (SIM-202).

    ``docxStatus`` tells the backend whether ``downloadUrl`` carries the AI's
    Word file; ``placeholderCount`` is how many distinct ``<Label>`` fill-ins
    the lawyer still has to complete.
    """
    return {
        "docxStatus": "ready" if download_url else "failed",
        "placeholderCount": count_placeholders(markdown),
    }


# ---------------------------------------------------------------------------
# Suggested-drafts pipeline
# ---------------------------------------------------------------------------

def _normalize_relevance(value: Any) -> str:
    s = (str(value or "").strip()).title()
    return s if s in _RELEVANCE_VALUES else "Medium"


def _normalize_match_score(value: Any) -> Optional[int]:
    """Coerce a model-supplied match score to an int in [0, 100].

    Accepts ints, floats, and numeric strings (the model occasionally returns
    "82" or "82%"). Returns None for anything unparseable so the card simply
    carries no score rather than a bogus one.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().rstrip("%").strip()
        if not value:
            return None
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, n))


def _dedupe_suggestions(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop near-duplicates by lowercased, whitespace-collapsed title."""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for item in items:
        title = (item.get("title") or "").strip()
        if not title:
            continue
        key = re.sub(r"\s+", " ", title.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _filter_forbidden_acts(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Remove any suggestion that mentions IPC / CrPC / Indian Evidence Act."""
    out: List[Dict[str, Any]] = []
    for item in items:
        combined = " ".join(
            str(item.get(k) or "") for k in ("title", "description")
        )
        if _looks_like_forbidden_act(combined):
            logger.debug(
                "Drafting suggestions: dropped item referencing IPC/CrPC/IEA: {}",
                item.get("title"),
            )
            continue
        out.append(item)
    return out


def _normalize_suggestions(raw: List[Any]) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        title = (item.get("title") or "").strip()
        if not title:
            continue
        _desc = (item.get("description") or "").strip()
        if len(_desc) > 220:
            # Trim at a word boundary (never mid-word) so the card never shows a
            # broken sentence fragment.
            _desc = _desc[:220].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
        cleaned.append(
            {
                "title": title,
                "relevance": _normalize_relevance(item.get("relevance")),
                "description": _desc or None,
                # Template pre-match fields always present so the backend
                # reliably receives both id and name (populated later by
                # _attach_template_matches when user_id is supplied; left
                # None on the legacy no-user_id path).
                "templateId": None,
                "templateName": None,
                "matchMode": None,
                # Template ↔ case match score + rationale. Populated later by
                # _attach_match_scores once a template is bound; None for
                # AI-only cards. See DraftingSuggestionItem in schemas.py.
                "matchScore": _normalize_match_score(item.get("matchScore")),
                "matchReason": (
                    (str(item.get("matchReason")).strip() or None)
                    if item.get("matchReason") is not None
                    else None
                ),
            }
        )
    cleaned = _filter_forbidden_acts(_dedupe_suggestions(cleaned))
    return cleaned[:_MAX_SUGGESTIONS]


def _incoming_format_layout(request_fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The request's chosen format: top-level ``formatLayout``, else
    ``draftOrigin.formatLayout``; None when neither carries formatting."""
    origin = (request_fields or {}).get("draftOrigin")
    nested = None
    if isinstance(origin, dict):
        nested = origin.get("formatLayout", origin.get("format_layout"))
    return select_format_layout((request_fields or {}).get("formatLayout"), nested)


class DraftingAgent:
    """High-level entrypoint for the Drafting Assistant feature."""

    # Bound the suggested-draft pre-match cache so it cannot grow without
    # limit across a long-lived session (one entry per distinct
    # user+suggestion-title; oldest evicted first).
    _PREMATCH_CACHE_MAX = 256

    def __init__(self) -> None:
        # Bridge the suggested-drafts pre-match decision to the kickoff
        # click. The frontend/backend does not always forward the
        # pre-matched ``templateId`` when the lawyer clicks a suggestion
        # card, and a fresh click-time re-match can disagree with the
        # pre-match (the LLM applicability check is non-deterministic) —
        # leaving the lawyer with a "matched" badge but a draft produced
        # from scratch. We remember the pre-match ``templateId`` keyed by
        # (user_id, normalized title) so the kickoff reuses the SAME
        # template the panel advertised.
        self._suggestion_prematch: "OrderedDict[str, str]" = OrderedDict()
        # Template ↔ case match scores keyed by (user_id, templateId, title) so
        # a reconnect re-emit (or a rematch pass) reuses the score the panel
        # already advertised instead of re-calling the LLM. Mirrors the
        # _suggestion_prematch LRU discipline.
        self._match_score_cache: "OrderedDict[str, Tuple[Optional[int], Optional[str]]]" = (
            OrderedDict()
        )

    @staticmethod
    def _prematch_key(user_id: str, title: str) -> str:
        return f"{(user_id or '').strip()}::{(title or '').strip().lower()}"

    def _remember_prematch(
        self, user_id: str, title: str, template_id: str
    ) -> None:
        """Record a suggestion's pre-matched templateId for later reuse on
        click. No-op when any part is missing.

        First-match-wins LOCK: once a suggestion title is bound to a
        template, a later re-match (e.g. triggered by the lawyer uploading
        a *different* template) must NOT silently re-point the same card to
        the new template. We keep the original binding and only refresh its
        LRU position so it isn't evicted. A binding is only released
        explicitly via `_forget_prematch` (used when the locked template is
        confirmed deleted). This is what makes a matched card "frozen" — the
        template it advertised is the template the click will use.
        """
        if not (user_id and title and template_id):
            return
        key = self._prematch_key(user_id, title)
        cache = self._suggestion_prematch
        existing = cache.get(key)
        if existing and existing != template_id:
            # Locked to a different template already — keep the original
            # binding, just touch it so it survives LRU eviction.
            cache.move_to_end(key)
            logger.debug(
                "Prematch lock held: title={!r} stays bound to {} "
                "(ignored re-point to {})",
                chars(title),
                existing,
                template_id,
            )
            return
        cache[key] = template_id
        cache.move_to_end(key)
        while len(cache) > self._PREMATCH_CACHE_MAX:
            cache.popitem(last=False)

    def _forget_prematch(self, user_id: str, title: str) -> None:
        """Release a suggestion's pre-matched binding. Used when the locked
        template is confirmed gone so the card can be re-matched cleanly.
        No-op when nothing is bound."""
        if not (user_id and title):
            return
        self._suggestion_prematch.pop(self._prematch_key(user_id, title), None)

    def _forget_prematch_by_template_id(
        self, user_id: str, template_id: str
    ) -> int:
        """Release EVERY pre-match lock (for this user) pointing at a given
        template_id — used when that template is deleted so a later suggestion
        click can never recall the dead id. Returns how many bindings were
        dropped."""
        if not (user_id and template_id):
            return 0
        prefix = f"{(user_id or '').strip()}::"
        tid = template_id.strip()
        stale_keys = [
            k for k, v in self._suggestion_prematch.items()
            if k.startswith(prefix) and v == tid
        ]
        for k in stale_keys:
            self._suggestion_prematch.pop(k, None)
        return len(stale_keys)

    def _recall_prematch(self, user_id: str, title: str) -> Optional[str]:
        """Return the pre-matched templateId for this suggestion title, or
        None if we never matched one."""
        if not (user_id and title):
            return None
        return self._suggestion_prematch.get(self._prematch_key(user_id, title))

    @staticmethod
    def _recover_suggestion_title(user_message: str) -> Optional[str]:
        """Recover the clicked card's title from the kickoff message when the
        backend omits the ``suggestionTitle`` field.

        The frontend embeds the title in ``content`` even when it drops the
        explicit field, e.g.::

            Please draft a complete "Legal Notice for Rescission of Contract
            under Section 16 of the Sale of Goods Act, 1930" for this case ...

        Returns the first reasonably-long double-quoted span, or None.
        """
        if not user_message:
            return None
        m = re.search(r'"([^"]{4,200})"', user_message)
        return m.group(1).strip() if m else None

    @staticmethod
    def _recover_template_name(user_message: str) -> Optional[str]:
        """Recover an explicit template name from the kickoff message when
        the frontend phrases the click as ``using the template "<NAME>"``.
        Returns the quoted name, or None."""
        if not user_message:
            return None
        m = re.search(
            r'using the template\s+"([^"]{2,200})"',
            user_message,
            re.IGNORECASE,
        )
        return m.group(1).strip() if m else None

    async def _resolve_template_id_by_name(
        self, *, user_id: str, name: str
    ) -> Optional[str]:
        """Look up a ready template's id by (normalized) name. Used to bridge
        a click whose content names a template but carries no templateId."""
        if not (user_id and name):
            return None
        try:
            ready, _ = await self._tm_gather(user_id=user_id, suggestion_text="")
        except Exception:
            return None
        # Exact (normalised) equality only. The previous loose substring
        # test (`norm in tname or tname in norm`) let a newer, longer-named
        # template win by partial overlap and return the WRONG template —
        # exactly the bug where uploading another template hijacked a card's
        # advertised template. Normalise both sides so filename punctuation
        # / casing differences don't block a genuine exact match.
        norm = self._normalise_for_match(name)
        if not norm:
            return None
        for t in ready:
            tname = self._normalise_for_match(t.get("name") or "")
            if tname and tname == norm:
                return t.get("templateId")
        return None

    # ------------------------------------------------------------------
    # 1) Suggested drafts panel
    # ------------------------------------------------------------------

    async def suggest(
        self,
        *,
        role: str,
        case_summary: str,
        applicable_laws_brief: str = "",
        strategy_brief: str = "",
        analysis_brief: str = "",
        list_of_dates_brief: str = "",
        user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return 4–6 proactive draft suggestions for the workspace.

        When ``user_id`` is supplied, each suggestion is also pre-matched
        against the lawyer's template library so the response carries
        ``templateId`` / ``templateName`` / ``matchMode`` for the
        frontend to render — and so the click path can skip a second
        matcher round-trip and pass ``templateId`` straight to the
        kickoff handler. Legacy callers that omit ``user_id`` get the
        original shape (no template fields).

        Falls back to an empty list on any failure — callers should not
        block workspace creation on this feature.
        """
        # Gather the lawyer's ready templates up front (when we know the
        # user) so the suggestion LLM can surface drafts that reuse an
        # existing template. Template-blind otherwise — see the empty
        # default in build_suggested_drafts_prompt.
        template_library_brief = ""
        ready_templates: List[Dict[str, Any]] = []
        if user_id:
            try:
                ready_templates, _ = await self._tm_gather(
                    user_id=user_id, suggestion_text=""
                )
                template_library_brief = self._format_template_library_brief(
                    ready_templates
                )
            except Exception as exc:
                logger.warning(
                    "Suggested-drafts template-library gather failed "
                    "(non-fatal): {}",
                    exc,
                )

        prompt = build_suggested_drafts_prompt(
            role=role,
            case_summary=case_summary,
            applicable_laws_brief=applicable_laws_brief,
            strategy_brief=strategy_brief,
            analysis_brief=analysis_brief,
            list_of_dates_brief=list_of_dates_brief,
            template_library_brief=template_library_brief,
        )
        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=SUGGESTED_DRAFTS_INSTRUCTION,
                temperature=0.4,
                max_tokens=12000,
                response_mime_type="application/json",
            )
        except Exception as e:
            logger.warning("Drafting suggestions LLM call failed: {}", e)
            return []

        parsed = _parse_json_array(raw)
        suggestions = _normalize_suggestions(parsed)
        if not suggestions:
            logger.info(
                "Drafting suggestions produced no items (raw preview: {})",
                chars(raw),
            )
            return suggestions

        # Pre-match templates per suggestion so the lawyer sees which
        # template (if any) will be used before clicking. Runs in
        # parallel; per-item failures degrade gracefully (item just
        # lacks the template fields, click path will re-match).
        if user_id:
            try:
                suggestions = await self._attach_template_matches(
                    user_id=user_id, suggestions=suggestions
                )
                # Remember each matched suggestion's templateId keyed by
                # title so the kickoff click reuses the SAME template the
                # panel showed — even if the backend doesn't forward
                # templateId on click. See _recall_prematch in _handle_kickoff.
                for s in suggestions:
                    if (
                        isinstance(s, dict)
                        and s.get("matchMode") == "matched"
                        and s.get("templateId")
                    ):
                        self._remember_prematch(
                            user_id, s.get("title") or "", s["templateId"]
                        )
            except Exception as exc:
                logger.warning(
                    "Pre-match for suggestions failed (non-fatal): {}", exc
                )

            # Guarantee that every reusable template whose LEGAL PURPOSE fits
            # this case surfaces as a card — independent of whether the LLM
            # happened to propose a draft of that type this round (the LLM
            # step is non-deterministic and can silently drop an applicable
            # template when case details change). See _ensure_template_coverage.
            try:
                suggestions = await self._ensure_template_coverage(
                    user_id=user_id,
                    role=role,
                    suggestions=suggestions,
                    ready_templates=ready_templates,
                    case_summary=case_summary,
                    applicable_laws_brief=applicable_laws_brief,
                    strategy_brief=strategy_brief,
                    analysis_brief=analysis_brief,
                    list_of_dates_brief=list_of_dates_brief,
                )
            except Exception as exc:
                logger.warning(
                    "Template coverage pass failed (non-fatal): {}", exc
                )

            # Score every template-backed card on template ↔ case fit (0-100),
            # then hide weak fits and rank survivors by score. This is what
            # collapses "10 uploaded notices" down to the ones that genuinely
            # fit this matter, each carrying a "% match" badge. Non-fatal: a
            # failure here leaves the cards unscored but still shown.
            try:
                suggestions = await self._attach_match_scores(
                    user_id=user_id,
                    role=role,
                    suggestions=suggestions,
                    ready_templates=ready_templates,
                    case_summary=case_summary,
                    applicable_laws_brief=applicable_laws_brief,
                    strategy_brief=strategy_brief,
                    analysis_brief=analysis_brief,
                    list_of_dates_brief=list_of_dates_brief,
                )
                suggestions = self._threshold_and_rank(suggestions)
            except Exception as exc:
                logger.warning(
                    "Match-score / ranking pass failed (non-fatal): {}", exc
                )

        logger.success(
            "Drafting suggestions: {} item(s) ready (pre-matched={})",
            len(suggestions),
            bool(user_id),
        )
        return suggestions

    @staticmethod
    def _format_template_library_brief(
        ready: List[Dict[str, Any]], *, cap: int = 15
    ) -> str:
        """Render the ready-template list as compact one-line-per-template
        hints for the suggestion prompt.

        Carries only the document TYPE and PURPOSE — never the template's
        original party names / facts — so the suggester cannot leak the
        source matter's details into unrelated suggestions. Returns an empty
        string when there is nothing reusable (prompt then behaves exactly
        as the template-blind form).
        """
        if not ready:
            return ""
        lines: List[str] = []
        for t in ready[:cap]:
            payload = t.get("payload") or {}
            doc_type = (payload.get("document_type") or t.get("category") or "").strip()
            # Prefer the fuller legal purpose (filing_context) over the coarse
            # one-line document_purpose so the suggester understands what each
            # template is actually for. Still TYPE/PURPOSE only — never the
            # template's original party names or facts.
            purpose = (
                t.get("filing_context")
                or payload.get("filing_context")
                or t.get("purpose")
                or ""
            ).strip()
            label = doc_type or "Unclassified template"
            if purpose:
                lines.append(f"- {label} (purpose: {purpose[:240]})")
            else:
                lines.append(f"- {label}")
        return "\n".join(lines)

    async def _attach_template_matches(
        self,
        *,
        user_id: str,
        suggestions: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Run ``_find_matching_template_for_suggestion`` per suggestion
        in parallel and attach ``templateId`` / ``templateName`` /
        ``matchMode`` to each item.

        Per-item failures are isolated — a single matcher failure does
        not poison the whole panel; the item just comes back without
        the template fields (frontend behaves as if no match was
        attempted).
        """

        async def _match_one(item: Dict[str, Any]) -> Dict[str, Any]:
            title = (item.get("title") or "").strip()
            description = (item.get("description") or "").strip()
            try:
                payload, library_size, candidates = (
                    await self._find_matching_template_for_suggestion(
                        user_id=user_id,
                        suggestion_title=title,
                        suggestion_description=description,
                        fallback_text="",
                    )
                )
            except Exception as exc:
                logger.warning(
                    "Pre-match for suggestion {!r} failed: {}", title[:60], exc
                )
                return item  # leave fields unset; click-time matcher will retry

            enriched = dict(item)
            # Every matching library draft becomes an entry in matchedDrafts
            # (scores filled in by the later _attach_match_scores pass). Dedupe
            # by templateId, preserving order.
            matched_drafts: List[Dict[str, Any]] = []
            seen_tids: set = set()
            for c in candidates or []:
                tid = (c.get("templateId") or "").strip()
                if not tid or tid in seen_tids:
                    continue
                seen_tids.add(tid)
                matched_drafts.append(
                    {
                        "templateId": tid,
                        "templateName": c.get("name") or None,
                        "category": c.get("category") or None,
                        "matchScore": None,
                        "matchReason": None,
                    }
                )
            enriched["matchedDrafts"] = matched_drafts

            if matched_drafts:
                # Primary mirrors the LLM-chosen winner when present, else the
                # first candidate; _attach_match_scores re-sets it to the
                # top-scored draft once every entry is scored.
                primary_id = None
                primary_name = None
                if payload and isinstance(payload, dict):
                    primary_id = payload.get("template_id") or None
                    primary_name = payload.get("name") or None
                if not primary_id:
                    primary_id = matched_drafts[0]["templateId"]
                    primary_name = matched_drafts[0]["templateName"]
                enriched["templateId"] = primary_id
                enriched["templateName"] = primary_name
                enriched["matchMode"] = "matched"
            elif library_size > 0:
                enriched["templateId"] = None
                enriched["templateName"] = None
                enriched["matchMode"] = "no-match"
            else:
                # Empty library: no point asserting "no match" — the
                # lawyer hasn't given us anything to match against.
                enriched["templateId"] = None
                enriched["templateName"] = None
                enriched["matchMode"] = None
            return enriched

        return await asyncio.gather(*(_match_one(s) for s in suggestions))

    async def _ensure_template_coverage(
        self,
        *,
        user_id: str,
        role: str,
        suggestions: List[Dict[str, Any]],
        ready_templates: List[Dict[str, Any]],
        case_summary: str,
        applicable_laws_brief: str = "",
        strategy_brief: str = "",
        analysis_brief: str = "",
        list_of_dates_brief: str = "",
    ) -> List[Dict[str, Any]]:
        """Guarantee every reusable template whose LEGAL PURPOSE fits this
        case surfaces as a suggested-draft card.

        The LLM suggestion step is non-deterministic and judges by case
        posture, so it can silently drop a perfectly applicable template when
        case details change (different client / brand / matter). This pass
        closes that gap: for every ready template NOT already bound to a
        matched card, it runs a focused applicability check keyed on the
        template's legal purpose + document type (never its original parties).
        Applicable templates get a guaranteed, case-framed card with the
        template pre-bound.

        Template-backed cards take priority over AI-only suggestions so an
        applicable template is never crowded out; the merged panel is capped
        at ``_MAX_SUGGESTIONS_WITH_TEMPLATES``. Returns the input unchanged
        when there is nothing to add.
        """
        if not user_id or not ready_templates:
            return suggestions

        # Templates already surfaced on a card need no separate coverage — this
        # includes every draft listed in a card's matchedDrafts (not just the
        # primary), so same-type drafts grouped under one card never also spawn
        # a duplicate standalone card.
        covered_ids: set = set()
        for s in suggestions:
            if not isinstance(s, dict):
                continue
            tid = (s.get("templateId") or "").strip()
            if tid:
                covered_ids.add(tid)
            for md in s.get("matchedDrafts") or []:
                mid = (md.get("templateId") or "").strip() if isinstance(md, dict) else ""
                if mid:
                    covered_ids.add(mid)
        uncovered = [
            t
            for t in ready_templates
            if (t.get("templateId") or "").strip()
            and (t.get("templateId") or "").strip() not in covered_ids
        ]
        if not uncovered:
            return suggestions

        # Group uncovered templates by document type so same-type drafts share
        # ONE guaranteed card (all of them in matchedDrafts) rather than each
        # spawning a duplicate card. Unclassified templates (no type) key by id
        # so they remain individual cards.
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for t in uncovered:
            payload = t.get("payload") or {}
            gkey = (
                payload.get("document_type")
                or t.get("document_type")
                or t.get("category")
                or ""
            ).strip().lower()
            if not gkey:
                gkey = "id::" + (t.get("templateId") or "").strip()
            groups.setdefault(gkey, []).append(t)

        async def _check_group(members: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            rep = members[0]
            tid = (rep.get("templateId") or "").strip()
            tname = (rep.get("name") or "").strip()
            payload = rep.get("payload") or {}
            doc_type = (
                payload.get("document_type")
                or rep.get("document_type")
                or rep.get("category")
                or ""
            ).strip()
            legal_purpose = (
                rep.get("filing_context")
                or payload.get("filing_context")
                or rep.get("purpose")
                or ""
            ).strip()
            prompt = build_template_applicability_prompt(
                role=role,
                case_summary=case_summary,
                applicable_laws_brief=applicable_laws_brief,
                strategy_brief=strategy_brief,
                analysis_brief=analysis_brief,
                list_of_dates_brief=list_of_dates_brief,
                template_document_type=doc_type,
                template_legal_purpose=legal_purpose,
            )
            try:
                raw = await gemini_client.generate(
                    prompt,
                    system_instruction=TEMPLATE_APPLICABILITY_INSTRUCTION,
                    temperature=0.1,
                    max_tokens=2000,
                    response_mime_type="application/json",
                )
            except Exception as exc:
                logger.warning(
                    "Template applicability check failed for {!r} "
                    "(non-fatal): {}",
                    tname[:60],
                    exc,
                )
                return None
            obj = _parse_json_object(raw)
            if not isinstance(obj, dict):
                return None
            # Coerce defensively: the model occasionally returns the string
            # "false" (truthy in Python) instead of a JSON boolean.
            applicable = obj.get("applicable")
            if isinstance(applicable, str):
                applicable = applicable.strip().lower() in {"true", "yes", "1"}
            if not applicable:
                return None
            title = (obj.get("title") or "").strip() or doc_type or tname
            if not title:
                return None
            desc = (obj.get("description") or "").strip()
            if len(desc) > 220:
                desc = desc[:220].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
            # Every member of the type group is a matched draft (scores filled
            # in by the _attach_match_scores pass), so the modal lists them all.
            matched_drafts: List[Dict[str, Any]] = []
            seen_tids: set = set()
            for m in members:
                mid = (m.get("templateId") or "").strip()
                if not mid or mid in seen_tids:
                    continue
                seen_tids.add(mid)
                matched_drafts.append(
                    {
                        "templateId": mid,
                        "templateName": m.get("name") or None,
                        "category": m.get("category") or None,
                        "matchScore": None,
                        "matchReason": None,
                    }
                )
            logger.info(
                "Template coverage: type group {!r} ({} draft(s)) deemed "
                "applicable — guaranteeing card {!r}",
                doc_type or tname[:50],
                len(matched_drafts),
                title[:80],
            )
            return {
                "title": title,
                "relevance": _normalize_relevance(obj.get("relevance")),
                "description": desc or None,
                "templateId": tid,
                "templateName": tname or None,
                "matchMode": "matched",
                # Filled by the _attach_match_scores pass that runs after
                # coverage; present here so the key shape is uniform.
                "matchScore": None,
                "matchReason": None,
                "matchedDrafts": matched_drafts,
            }

        results = await asyncio.gather(*(_check_group(m) for m in groups.values()))
        guaranteed = _filter_forbidden_acts(
            [r for r in results if isinstance(r, dict)]
        )
        if not guaranteed:
            return suggestions

        # Lock each guaranteed card's template so the kickoff click reuses
        # the SAME template the panel advertised (mirrors suggest()).
        for g in guaranteed:
            self._remember_prematch(user_id, g.get("title") or "", g["templateId"])

        # Merge in priority order so no template-backed card is crowded out
        # by an AI-only suggestion: new guaranteed cards, then existing
        # template-backed (matched) cards, then AI-only cards. Dedupe by
        # templateId first, then by normalized title; cap the result.
        existing_matched = [
            s
            for s in suggestions
            if isinstance(s, dict)
            and s.get("matchMode") == "matched"
            and (s.get("templateId") or "").strip()
        ]
        existing_other = [
            s
            for s in suggestions
            if not (
                isinstance(s, dict)
                and s.get("matchMode") == "matched"
                and (s.get("templateId") or "").strip()
            )
        ]

        merged: List[Dict[str, Any]] = []
        seen_ids: set = set()
        seen_titles: set = set()

        def _push(item: Dict[str, Any]) -> None:
            if not isinstance(item, dict):
                return
            tid = (item.get("templateId") or "").strip()
            tkey = re.sub(r"\s+", " ", (item.get("title") or "").strip().lower())
            if tid and tid in seen_ids:
                return
            if tkey and tkey in seen_titles:
                return
            if tid:
                seen_ids.add(tid)
            if tkey:
                seen_titles.add(tkey)
            merged.append(item)

        for item in (*guaranteed, *existing_matched, *existing_other):
            _push(item)

        capped = merged[:_MAX_SUGGESTIONS_WITH_TEMPLATES]
        logger.info(
            "Template coverage: {} guaranteed template card(s) added; "
            "panel {} -> {} card(s)",
            len(guaranteed),
            len(suggestions),
            len(capped),
        )
        return capped

    # ------------------------------------------------------------------
    # Template ↔ case match scoring (the "% match" badge)
    # ------------------------------------------------------------------

    @staticmethod
    def _score_cache_key(user_id: str, template_id: str, title: str) -> str:
        norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
        return (
            f"{(user_id or '').strip()}::{(template_id or '').strip()}::{norm_title}"
        )

    def _remember_match_score(
        self,
        user_id: str,
        template_id: str,
        title: str,
        score: Optional[int],
        reason: Optional[str],
    ) -> None:
        """Cache a (score, reason) for a (user, template, title) card, LRU-bounded.
        No-op when the key parts or the score are missing."""
        if not (user_id and template_id) or score is None:
            return
        key = self._score_cache_key(user_id, template_id, title)
        cache = self._match_score_cache
        cache[key] = (score, reason)
        cache.move_to_end(key)
        while len(cache) > self._PREMATCH_CACHE_MAX:
            cache.popitem(last=False)

    def _recall_match_score(
        self, user_id: str, template_id: str, title: str
    ) -> Optional[Tuple[Optional[int], Optional[str]]]:
        if not (user_id and template_id):
            return None
        return self._match_score_cache.get(
            self._score_cache_key(user_id, template_id, title)
        )

    async def _score_one_card(
        self,
        *,
        role: str,
        case_summary: str,
        applicable_laws_brief: str,
        strategy_brief: str,
        analysis_brief: str,
        list_of_dates_brief: str,
        suggestion_title: str,
        suggestion_description: str,
        template_document_type: str,
        template_legal_purpose: str,
    ) -> Tuple[Optional[int], Optional[str]]:
        """Single LLM call returning (match_score 0-100, match_reason) for one
        template-backed card. Non-fatal: returns (None, None) on any failure so
        the card simply shows no badge rather than blocking the panel."""
        prompt = build_template_match_score_prompt(
            role=role,
            case_summary=case_summary,
            applicable_laws_brief=applicable_laws_brief,
            strategy_brief=strategy_brief,
            analysis_brief=analysis_brief,
            list_of_dates_brief=list_of_dates_brief,
            suggestion_title=suggestion_title,
            suggestion_description=suggestion_description,
            template_document_type=template_document_type,
            template_legal_purpose=template_legal_purpose,
        )
        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=TEMPLATE_MATCH_SCORE_INSTRUCTION,
                temperature=0.1,
                max_tokens=600,
                response_mime_type="application/json",
            )
        except Exception as exc:
            logger.warning(
                "Template match-score call failed for {!r} (non-fatal): {}",
                chars(suggestion_title),
                exc,
            )
            return None, None
        obj = _parse_json_object(raw)
        if not isinstance(obj, dict):
            return None, None
        score = _normalize_match_score(obj.get("match_score"))
        reason = " ".join(str(obj.get("match_reason") or "").split())[:120] or None
        return score, reason

    async def _attach_match_scores(
        self,
        *,
        user_id: str,
        role: str,
        suggestions: List[Dict[str, Any]],
        ready_templates: List[Dict[str, Any]],
        case_summary: str,
        applicable_laws_brief: str = "",
        strategy_brief: str = "",
        analysis_brief: str = "",
        list_of_dates_brief: str = "",
    ) -> List[Dict[str, Any]]:
        """Attach ``matchScore`` / ``matchReason`` to every template-backed card.

        Scores how well each bound template fits THIS case (0-100). Runs in
        parallel; per-item failures degrade gracefully (the card keeps a None
        score). Cards with no ``templateId`` are left untouched. Reuses cached
        scores keyed by (user, template, title) so reconnect re-emits don't
        re-call the LLM. Template document-type / legal-purpose come from the
        gathered ``ready_templates`` (see _tm_gather)."""
        if not suggestions:
            return suggestions

        # Index the gathered templates by id so we can recover document_type /
        # legal_purpose for each bound card without re-listing the store.
        by_id: Dict[str, Dict[str, Any]] = {}
        for t in ready_templates or []:
            tid = (t.get("templateId") or "").strip()
            if tid:
                by_id[tid] = t

        def _template_dims(tid: str) -> Tuple[str, str]:
            t = by_id.get(tid) or {}
            payload = t.get("payload") or {}
            doc_type = (
                payload.get("document_type")
                or t.get("document_type")
                or t.get("category")
                or ""
            ).strip()
            legal_purpose = (
                t.get("filing_context")
                or payload.get("filing_context")
                or t.get("purpose")
                or ""
            ).strip()
            return doc_type, legal_purpose

        async def _score_pair(title: str, description: str, tid: str) -> Tuple[Optional[int], Optional[str]]:
            """Score one (card title, template) pair, served from cache when warm."""
            cached = self._recall_match_score(user_id, tid, title)
            if cached is not None and cached[0] is not None:
                return cached
            doc_type, legal_purpose = _template_dims(tid)
            score, reason = await self._score_one_card(
                role=role,
                case_summary=case_summary,
                applicable_laws_brief=applicable_laws_brief,
                strategy_brief=strategy_brief,
                analysis_brief=analysis_brief,
                list_of_dates_brief=list_of_dates_brief,
                suggestion_title=title,
                suggestion_description=description,
                template_document_type=doc_type,
                template_legal_purpose=legal_purpose,
            )
            self._remember_match_score(user_id, tid, title, score, reason)
            return score, reason

        async def _score(item: Dict[str, Any]) -> Dict[str, Any]:
            if not isinstance(item, dict):
                return item
            title = (item.get("title") or "").strip()
            description = (item.get("description") or "").strip()
            drafts = item.get("matchedDrafts")

            if isinstance(drafts, list) and drafts:
                # Score every matching draft, then sort by % match (None last)
                # and mirror the top one into the card's primary fields.
                async def _score_draft(md: Dict[str, Any]) -> Dict[str, Any]:
                    if not isinstance(md, dict):
                        return md
                    tid = (md.get("templateId") or "").strip()
                    if not tid:
                        return md
                    try:
                        score, reason = await _score_pair(title, description, tid)
                    except Exception as exc:
                        logger.warning(
                            "Match-score for draft {!r} of card {!r} failed "
                            "(non-fatal): {}",
                            tid,
                            title[:60],
                            exc,
                        )
                        return md
                    out = dict(md)
                    out["matchScore"] = score
                    out["matchReason"] = reason
                    return out

                scored_drafts = list(
                    await asyncio.gather(*(_score_draft(d) for d in drafts))
                )
                scored_drafts.sort(
                    key=lambda d: d.get("matchScore")
                    if isinstance(d.get("matchScore"), int)
                    else -1,
                    reverse=True,
                )
                enriched = dict(item)
                enriched["matchedDrafts"] = scored_drafts
                top = scored_drafts[0]
                enriched["templateId"] = top.get("templateId") or enriched.get("templateId")
                enriched["templateName"] = top.get("templateName") or enriched.get("templateName")
                enriched["matchScore"] = top.get("matchScore")
                enriched["matchReason"] = top.get("matchReason")
                return enriched

            # Legacy single-template card (no matchedDrafts list).
            tid = (item.get("templateId") or "").strip()
            if not tid:
                # AI-only card — no template, no score.
                return item
            try:
                score, reason = await _score_pair(title, description, tid)
            except Exception as exc:
                logger.warning(
                    "Match-score for card {!r} failed (non-fatal): {}",
                    title[:60],
                    exc,
                )
                return item
            enriched = dict(item)
            enriched["matchScore"] = score
            enriched["matchReason"] = reason
            return enriched

        return list(await asyncio.gather(*(_score(s) for s in suggestions)))

    def _threshold_and_rank(
        self, suggestions: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Rank template-backed cards ahead of AI-only ones, by match score.

        Cards that match one or more library drafts are NEVER hidden: every
        matching draft (and its % score) is surfaced so the lawyer can pick one
        from the selection modal — including weak fits (e.g. 34% / 25%). What
        used to collapse "10 uploaded notices" to a single card is now the
        per-card ``matchedDrafts`` list + modal, not a hard score gate.

        - A card is "template-backed" if it has any ``matchedDrafts`` or a
          ``templateId``; these sort by ``matchScore`` desc (None last) ahead of
          AI-only cards (which keep their relative order).
        - The panel is re-capped at ``_MAX_SUGGESTIONS_WITH_TEMPLATES``.
        """
        templated: List[Dict[str, Any]] = []
        ai_only: List[Dict[str, Any]] = []
        for s in suggestions:
            if not isinstance(s, dict):
                continue
            has_drafts = bool(s.get("matchedDrafts"))
            tid = (s.get("templateId") or "").strip()
            if has_drafts or tid:
                templated.append(s)
            else:
                ai_only.append(s)

        # Highest match first; cards with no score (None) sort last among
        # template-backed cards but still ahead of AI-only suggestions.
        templated.sort(
            key=lambda s: s.get("matchScore") if isinstance(s.get("matchScore"), int) else -1,
            reverse=True,
        )

        return (templated + ai_only)[:_MAX_SUGGESTIONS_WITH_TEMPLATES]

    async def rematch_unmatched_suggestions(
        self,
        *,
        user_id: str,
        suggestions: List[Dict[str, Any]],
        role: str = DEFAULT_WORKSPACE_ROLE,
        case_summary: str = "",
        applicable_laws_brief: str = "",
        strategy_brief: str = "",
        analysis_brief: str = "",
        list_of_dates_brief: str = "",
    ) -> List[Dict[str, Any]]:
        """Refresh an *already-emitted* suggestions panel after the lawyer's
        template library grew, WITHOUT disturbing matched cards.

        Freeze semantics (the lawyer's requested behaviour):
          - A card with ``matchMode == "matched"`` whose ``templateId`` still
            exists in the library is kept verbatim — the template it
            advertised stays its template (and its existing ``matchScore``),
            even though a new template was just uploaded.
          - A matched card whose ``templateId`` was deleted is demoted to
            unmatched (its stale prematch lock is released) so it can pick up
            a current template.
          - Only the unmatched cards are re-run through
            ``_attach_template_matches`` against the now-larger library, so a
            freshly-uploaded template can fill in a card that previously had
            no match. Any card that newly acquires a template is then scored on
            template ↔ case fit (when case context is supplied) so it carries a
            "% match" badge like the cards from the initial generation.

        Order is preserved (no re-ranking — frozen cards must not move). Used by
        the socket re-emit path instead of a full LLM regeneration, which would
        re-roll the cards and lose their bindings. Falls back to returning the
        input unchanged on any error.
        """
        if not suggestions:
            return suggestions

        frozen_idx: Dict[int, Dict[str, Any]] = {}
        to_match: List[Tuple[int, Dict[str, Any]]] = []
        for idx, item in enumerate(suggestions):
            if not isinstance(item, dict):
                frozen_idx[idx] = item
                continue
            tid = (item.get("templateId") or "").strip()
            is_matched = (item.get("matchMode") == "matched") and bool(tid)
            if is_matched:
                from app.langgraph.template_store import template_store

                # A retired global template still resolves for drafts already
                # started from it, but it must never stay on a suggestion card.
                exists = None
                if await template_store.is_suggestable(user_id=user_id, template_id=tid):
                    exists = await self.get_template(user_id=user_id, template_id=tid)
                if exists and (exists.get("extracted_text") or "").strip():
                    frozen_idx[idx] = item  # keep the advertised binding
                    # Re-assert the lock from the payload so a click without a
                    # forwarded templateId still recalls THIS template — even
                    # if the in-memory lock was lost across an AI restart.
                    self._remember_prematch(user_id, item.get("title") or "", tid)
                    continue
                # Locked template gone — release the lock and re-match.
                self._forget_prematch(user_id, item.get("title") or "")
                demoted = dict(item)
                demoted["templateId"] = None
                demoted["templateName"] = None
                demoted["matchMode"] = None
                to_match.append((idx, demoted))
            else:
                to_match.append((idx, item))

        rematched: Dict[int, Dict[str, Any]] = {}
        if to_match:
            try:
                results = await self._attach_template_matches(
                    user_id=user_id,
                    suggestions=[item for _, item in to_match],
                )
            except Exception as exc:
                logger.warning(
                    "rematch_unmatched_suggestions: _attach_template_matches "
                    "failed (non-fatal, keeping prior cards): {}",
                    exc,
                )
                results = [item for _, item in to_match]
            for (idx, _orig), enriched in zip(to_match, results):
                rematched[idx] = enriched
                # Lock any newly-acquired binding so the click reuses it.
                if (
                    isinstance(enriched, dict)
                    and enriched.get("matchMode") == "matched"
                    and enriched.get("templateId")
                ):
                    self._remember_prematch(
                        user_id, enriched.get("title") or "", enriched["templateId"]
                    )

            # Score the cards that newly acquired a template so they carry a
            # match badge like the initial-generation cards. Frozen cards keep
            # their prior score untouched; we never re-rank here (freeze
            # semantics). Non-fatal — a failure just leaves the new card
            # unscored. Skipped when no case context was supplied (legacy call).
            if case_summary or applicable_laws_brief or analysis_brief:
                try:
                    ready_templates, _ = await self._tm_gather(
                        user_id=user_id, suggestion_text=""
                    )
                    ordered_idx = [idx for idx, _ in to_match]
                    scored = await self._attach_match_scores(
                        user_id=user_id,
                        role=role,
                        suggestions=[rematched[i] for i in ordered_idx],
                        ready_templates=ready_templates,
                        case_summary=case_summary,
                        applicable_laws_brief=applicable_laws_brief,
                        strategy_brief=strategy_brief,
                        analysis_brief=analysis_brief,
                        list_of_dates_brief=list_of_dates_brief,
                    )
                    for i, card in zip(ordered_idx, scored):
                        rematched[i] = card
                except Exception as exc:
                    logger.warning(
                        "rematch_unmatched_suggestions: match-score pass failed "
                        "(non-fatal): {}",
                        exc,
                    )

        merged: List[Dict[str, Any]] = []
        for idx in range(len(suggestions)):
            if idx in frozen_idx:
                merged.append(frozen_idx[idx])
            else:
                merged.append(rematched.get(idx, suggestions[idx]))
        logger.info(
            "rematch_unmatched_suggestions: {} card(s) — {} frozen, {} re-matched",
            len(suggestions),
            len(frozen_idx),
            len(to_match),
        )
        return merged

    # ------------------------------------------------------------------
    # 2) Template ingestion (called from the global template sync handler)
    # ------------------------------------------------------------------

    async def ingest_template(
        self,
        *,
        user_id: str,
        template_id: str,
        name: str,
        category: str,
        extension: str,
        mime_type: Optional[str],
        file_url: Optional[str],
        path: Optional[str],
        file_hash: Optional[str],
        previous_payload: Optional[Dict[str, Any]] = None,
        kind: Optional[str] = None,
        formatting: Optional[Dict[str, Any]] = None,
        scope: Optional[str] = None,
        version: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Download a template, extract text, and persist under the user cache.

        Returns the cache payload on success, None on failure. If
        `previous_payload` has a matching `file_hash`, the existing
        extracted text is preserved (no re-download).

        When `formatting.blueprint` is supplied (a re-upload of an
        already-approved template), that lawyer-approved blueprint is stored as
        authoritative and the AI profiler is NOT re-run.

        `scope="global"` with its `version` marks a Global Template Library
        entry; the template store routes it (see ``template_store``).
        """
        if not file_url:
            logger.warning(
                "Template ingest skipped — missing fileUrl (user={}, template={})",
                user_id,
                template_id,
            )
            return None

        # Skip re-extraction when content hash is stable.
        downloaded_bytes: Optional[bytes] = None
        ext_lower = (extension or "").lstrip(".").lower()
        # SIM-228: the uploaded file's own type. A .doc is converted to .docx
        # below and then handled as one (ext_lower becomes "docx"); the stored
        # payload keeps the source type so a later re-download is converted too.
        source_ext = ext_lower
        doc_conversion: Optional[str] = (
            previous_payload.get("doc_conversion") if previous_payload else None
        )
        # A .doc cached before SIM-228 has text but no skeleton: re-ingest it
        # once (only when a converter is installed, so a host without one does
        # not re-profile it on every sync).
        reingest_doc = source_ext == "doc" and needs_doc_conversion(previous_payload)
        # True only when we just downloaded + extracted (vs. reused cached
        # text); gates the one-time LLM OCR cleanup pass below.
        fresh_extract = False
        if (
            previous_payload
            and file_hash
            and previous_payload.get("file_hash") == file_hash
            and previous_payload.get("extracted_text")
            and not reingest_doc
        ):
            logger.debug(
                "Template {} content unchanged (hash match) — reusing cached extract",
                template_id,
            )
            extracted_text = previous_payload.get("extracted_text") or ""
            extraction_status = previous_payload.get("extraction_status") or "ready"
        else:
            try:
                # Reuse the document_processor download helper for retry/size validation.
                from app.processing.document_processor import document_processor

                if not document_processor.http_client:
                    await document_processor.initialize()
                filename = _filename_for_extraction(name, extension)
                content, _size = await document_processor._download_file(
                    file_url, filename
                )
                downloaded_bytes = content
                if source_ext == "doc" and content:
                    # SIM-228: give a .doc the .docx path end to end
                    # (structured text, stored skeleton, template routes).
                    converted = await _convert_doc_template(content)
                    doc_conversion = "ok" if converted else "failed"
                    if converted:
                        content = downloaded_bytes = converted
                        ext_lower = "docx"
            except Exception as e:
                logger.error(
                    "Template download failed (user={}, template={}, url={}): {}",
                    user_id,
                    template_id,
                    chars(file_url),
                    e,
                )
                return None

            try:
                from app.processing.file_handlers import file_processor

                extracted_text = await asyncio.to_thread(
                    file_processor.process_file_by_extension,
                    content,
                    _filename_for_extraction(name, ext_lower or extension),
                )
            except Exception as e:
                logger.error(
                    "Template extraction failed (user={}, template={}): {}",
                    user_id,
                    template_id,
                    e,
                )
                return None
            extracted_text = (extracted_text or "").strip()
            extraction_status = "ready" if extracted_text else "failed"
            fresh_extract = True

        # Strip OCR per-page artifacts (`--- Page N ---` markers and the
        # letterhead/header that repeats at the top of every page) before the
        # text drives profiling, type classification, matching, and the render
        # "structural contract" — otherwise the running header is reproduced on
        # every page of the generated draft. No-op for DOCX / single-page text.
        if extracted_text:
            extracted_text = self._normalize_template_text(extracted_text)
            # LLM cleanup pass — removes scanned-document noise the
            # deterministic normaliser cannot (garbled rubber-stamp/seal text,
            # page-number footers, editorial margin notes). Only on a fresh
            # extraction; cached text was already cleaned at its first ingest.
            if fresh_extract:
                extracted_text = await self._clean_template_ocr_text(
                    name=name, extracted_text=extracted_text
                )

        # Persist a DOCX skeleton to GCS so future drafts can reproduce
        # the lawyer's formatting under the llm_diff path. Native DOCX
        # templates are stored as-is. PDF templates are converted to a
        # DOCX skeleton at ingest (pdf2docx → OCR fallback) so the same
        # editing pipeline applies. Reuse the previously stored URI
        # when the file hash hasn't changed.
        template_docx_gcs_uri: Optional[str] = None
        if (
            previous_payload
            and file_hash
            and previous_payload.get("file_hash") == file_hash
            and previous_payload.get("template_docx_gcs_uri")
        ):
            template_docx_gcs_uri = previous_payload.get("template_docx_gcs_uri")
        else:
            from app.core.config import settings as _fid_settings

            if ext_lower in ("pdf",) + _TEMPLATE_IMAGE_EXTENSIONS and downloaded_bytes \
                    and getattr(_fid_settings, "template_fidelity_ingest", False):
                # SIM-205/206: rebuild a PDF, scan or photo template as a
                # clean, editable .docx from its measured format. None (or an
                # error) leaves the previous converter below to run.
                try:
                    from app.processing.template_fidelity.ingest import build_template_docx

                    rebuilt = await build_template_docx(downloaded_bytes, ext_lower)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.opt(exception=exc).warning(
                        "Template fidelity rebuild failed (template={}); falling back",
                        template_id,
                    )
                    rebuilt = None
                if rebuilt:
                    downloaded_bytes = rebuilt
                    ext_lower = "docx"
            if ext_lower == "pdf" and downloaded_bytes:
                # Convert PDF → DOCX so the existing upload-as-DOCX block
                # below can handle it. On failure we log and continue
                # without a skeleton — the draft path will fall through
                # to skeleton_clone with defaults styling, which still
                # produces a usable DOCX.
                try:
                    from app.processing.pdf_to_docx import convert_pdf_to_docx

                    pdf_bytes_len = len(downloaded_bytes)
                    converted = await asyncio.to_thread(
                        convert_pdf_to_docx, downloaded_bytes, name,
                    )
                    if converted:
                        downloaded_bytes = converted
                        ext_lower = "docx"
                        logger.info(
                            "Template PDFDOCX conversion succeeded "
                            "(user={}, template={}, in_bytes={}, out_bytes={})",
                            user_id, template_id,
                            pdf_bytes_len, len(converted),
                        )
                    else:
                        logger.warning(
                            "Template PDFDOCX conversion produced no usable "
                            "output (user={}, template={}) — llm_diff path will "
                            "fall back to skeleton_clone for this template",
                            user_id, template_id,
                        )
                except Exception as exc:
                    logger.warning(
                        "Template PDFDOCX conversion raised (user={}, "
                        "template={}): {} — continuing without skeleton",
                        user_id, template_id, exc,
                    )

        if (
            template_docx_gcs_uri is None
            and ext_lower == "docx"
            and downloaded_bytes
        ):
            try:
                from app.core.config import settings as _settings
                from app.storage import gcs as _gcs

                bucket = getattr(_settings, "gcs_docx_bucket_name", None)
                if bucket:
                    blob_name = _template_skeleton_blob(
                        user_id, template_id, scope, version
                    )
                    await asyncio.to_thread(
                        _gcs.upload_bytes,
                        bucket,
                        blob_name,
                        downloaded_bytes,
                        _DOCX_MIME,
                        public=False,  # skeleton stays internal
                    )
                    template_docx_gcs_uri = f"gs://{bucket}/{blob_name}"
                else:
                    logger.warning(
                        "Template skeleton upload skipped — "
                        "GCS_DOCX_BUCKET_NAME not set"
                    )
            except Exception as e:
                # Non-fatal: text extraction already succeeded; only the
                # formatted-DOCX export path will degrade for this template.
                logger.warning(
                    "Template skeleton upload failed (user={}, template={}): {}",
                    user_id,
                    template_id,
                    e,
                )

        now_iso = datetime.utcnow().isoformat()
        name_history: List[str] = []
        if previous_payload:
            name_history = list(previous_payload.get("name_history") or [])

        # Document-type classification. Reuse the cached classification when
        # the file hash is unchanged AND a previous label exists, otherwise
        # run the classifier on the freshly-extracted body head. Never block
        # ingest on classifier failure — leave the field empty and the
        # matcher's anchor-overlap fallback path will still operate.
        document_type = ""
        document_type_aliases: List[str] = []
        document_type_confidence = ""
        document_purpose = ""
        classified_at = ""
        hash_stable = bool(
            previous_payload
            and file_hash
            and previous_payload.get("file_hash") == file_hash
            # SIM-228: a .doc re-ingested for conversion is profiled again
            # from its structured text (its cached profile came from a scrape).
            and not reingest_doc
        )
        if (
            hash_stable
            and previous_payload
            and previous_payload.get("document_type")
        ):
            document_type = (previous_payload.get("document_type") or "").strip()
            prev_aliases = previous_payload.get("document_type_aliases") or []
            if isinstance(prev_aliases, list):
                document_type_aliases = [
                    str(a).strip() for a in prev_aliases if str(a).strip()
                ]
            document_type_confidence = (
                previous_payload.get("document_type_confidence") or ""
            )
            document_purpose = (previous_payload.get("document_purpose") or "").strip()
            classified_at = previous_payload.get("classified_at") or ""
        elif extraction_status == "ready" and extracted_text:
            classified = await self._classify_document_type(
                name=name,
                content_head=extracted_text[:_CLASSIFY_CONTENT_CHARS],
                is_suggestion=False,
            )
            if classified:
                document_type = classified.get("documentType", "") or ""
                document_type_aliases = classified.get("aliases", []) or []
                document_type_confidence = classified.get("confidence", "") or ""
                document_purpose = classified.get("purpose", "") or ""
                classified_at = now_iso

        # Drafting blueprint profile — tone / filing_context / structure_outline
        # / interactive_variables. Reuse the cached profile when the file hash
        # is unchanged AND a previous profile exists; otherwise extract it from
        # the freshly-extracted body. Never block ingest on profiler failure —
        # the kickoff falls back to its freeform placeholder scan when absent.
        interactive_variables: List[Dict[str, Any]] = []
        template_tone = ""
        filing_context = ""
        structure_outline: List[str] = []
        profiled_at = ""
        profile_schema_version = 0
        # "AI Suggested Fields" (quick-add chips) — carried forward, refreshed
        # on a fresh profile. Approved-blueprint re-uploads keep the prior set.
        quick_add: List[str] = list((previous_payload or {}).get("quick_add") or [])
        # Lawyer-approved blueprint controls (override the AI's defaults). Carried
        # forward from a previous payload, or set when an approved blueprint is
        # supplied on this event.
        draft_structure = (previous_payload or {}).get("draft_structure") or ""
        draft_depth = (previous_payload or {}).get("draft_depth") or ""
        guardrail_level = (previous_payload or {}).get("guardrail_level") or ""
        blueprint_approved = bool((previous_payload or {}).get("blueprint_approved"))

        supplied_blueprint = (formatting or {}).get("blueprint") if formatting else None
        if supplied_blueprint:
            # Scenario B: a re-upload that already carries the approved blueprint
            # — store it authoritative, do NOT re-profile.
            resolved = await self._resolve_approved_blueprint(
                blueprint=supplied_blueprint,
                existing_variables=(previous_payload or {}).get("interactive_variables") or [],
                document_type=document_type,
            )
            interactive_variables = resolved["interactive_variables"]
            template_tone = resolved["template_tone"]
            filing_context = resolved["filing_context"]
            structure_outline = resolved["structure_outline"]
            draft_structure = resolved["draft_structure"]
            draft_depth = resolved["draft_depth"]
            guardrail_level = resolved["guardrail_level"]
            blueprint_approved = True
            profiled_at = now_iso
            profile_schema_version = PROFILE_SCHEMA_VERSION
        elif (
            hash_stable
            and previous_payload
            and previous_payload.get("interactive_variables")
            and previous_payload.get("profile_schema_version") == PROFILE_SCHEMA_VERSION
        ):
            interactive_variables = (
                previous_payload.get("interactive_variables") or []
            )
            template_tone = (previous_payload.get("template_tone") or "").strip()
            filing_context = (previous_payload.get("filing_context") or "").strip()
            prev_outline = previous_payload.get("structure_outline") or []
            if isinstance(prev_outline, list):
                structure_outline = [str(s).strip() for s in prev_outline if str(s).strip()]
            profiled_at = previous_payload.get("profiled_at") or ""
            profile_schema_version = previous_payload.get("profile_schema_version") or 0
        elif extraction_status == "ready" and extracted_text:
            profile = await self._extract_template_profile(
                name=name,
                document_type=document_type,
                extracted_text=extracted_text,
                docx_bytes=downloaded_bytes if ext_lower == "docx" else None,
            )
            if profile:
                interactive_variables = profile.get("interactive_variables") or []
                template_tone = profile.get("tone") or ""
                filing_context = profile.get("filing_context") or ""
                structure_outline = profile.get("structure_outline") or []
                quick_add = profile.get("quick_add") or []
                profiled_at = now_iso
                profile_schema_version = profile.get(
                    "profile_schema_version", PROFILE_SCHEMA_VERSION
                )

        payload: Dict[str, Any] = {
            "template_id": template_id,
            "user_id": user_id,
            "category": category,
            "name": name,
            "extension": source_ext,
            "doc_conversion": doc_conversion,
            "mime_type": mime_type or "",
            "file_hash": file_hash or "",
            "source_path": path or "",
            "source_url": file_url,
            "extracted_text": extracted_text,
            "extraction_status": extraction_status,
            "ingested_at": now_iso,
            "name_history": name_history,
            "template_docx_gcs_uri": template_docx_gcs_uri,
            "document_type": document_type,
            "document_type_aliases": document_type_aliases,
            "document_type_confidence": document_type_confidence,
            "document_purpose": document_purpose,
            "classified_at": classified_at,
            # Drafting blueprint (used by the kickoff to ask the right
            # fill-questions and to render in the template's tone).
            "interactive_variables": interactive_variables,
            "template_tone": template_tone,
            "filing_context": filing_context,
            "structure_outline": structure_outline,
            "quick_add": quick_add,
            "profiled_at": profiled_at,
            "profile_schema_version": profile_schema_version,
            # Lawyer-approved blueprint controls (empty until approved).
            "draft_structure": draft_structure,
            "draft_depth": draft_depth,
            "guardrail_level": guardrail_level,
            "blueprint_approved": blueprint_approved,
            "kind": (kind or "file"),
        }
        if scope == GLOBAL_SCOPE:
            payload["scope"] = GLOBAL_SCOPE
            payload["version"] = version

        try:
            from app.langgraph.template_store import template_store

            ok = await template_store.put(
                user_id=user_id,
                template_id=template_id,
                payload=payload,
            )
            if not ok:
                logger.warning(
                    "Template cache put returned False (user={}, template={})",
                    user_id,
                    template_id,
                )
                return None
        except Exception as e:
            logger.warning(
                "Template cache put raised (user={}, template={}): {}",
                user_id,
                template_id,
                e,
            )
            return None

        logger.success(
            "Template ingested (user={}, template={}, status={}, chars={}, "
            "document_type={!r}, confidence={!r}, purpose={!r}, "
            "variables={}, tone={!r}, filing_context={})",
            user_id,
            template_id,
            extraction_status,
            len(extracted_text),
            document_type or "(unclassified)",
            document_type_confidence or "(n/a)",
            document_purpose or "(none)",
            len(interactive_variables),
            template_tone or "(none)",
            "yes" if filing_context else "no",
        )
        return payload

    # ------------------------------------------------------------------
    # Drafting-blueprint approval loop (dashboard ↔ AI)
    # ------------------------------------------------------------------
    @staticmethod
    def _norm_label(text: Any) -> str:
        return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()

    @staticmethod
    def _slug(text: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")

    _EXECUTION_HINTS = (
        "advocate", "enrol", "enroll", "designation", "issuance", "place of",
        "witness", "signature", "signatory", "law firm", "letterhead",
        "authority letter", "notice period", "compliance period",
    )
    _KIND_HINTS = (
        ("date", "date"), ("dob", "date"), ("amount", "amount"),
        ("rate", "amount"), ("salary", "amount"), ("rent", "amount"),
        ("emi", "amount"), ("deposit", "amount"), ("compensation", "amount"),
        ("damages", "amount"), ("balance", "amount"),
        ("section", "statute"), ("act", "statute"), ("statute", "statute"),
        ("relief", "relief"), ("prayer", "relief"), ("demand", "relief"),
        ("name", "party"), ("client", "party"), ("recipient", "party"),
        ("advocate", "party"), ("address", "party"), ("email", "party"),
        ("phone", "party"), ("father", "party"), ("mother", "party"),
        ("ground", "substantiation"), ("breach", "substantiation"),
        ("misconduct", "substantiation"), ("cruelty", "substantiation"),
        ("infringement", "substantiation"), ("defamatory", "substantiation"),
        ("warranty", "substantiation"), ("representation", "substantiation"),
        ("facts", "substantiation"), ("statement", "substantiation"),
    )

    def _heuristic_enrich_variable(self, label: str) -> Dict[str, Any]:
        """Best-effort metadata for a name-only variable when LLM enrichment is
        unavailable. Aligns to the canonical variable vocabulary by keyword."""
        norm = self._norm_label(label)
        kind = "fact"
        for needle, k in self._KIND_HINTS:
            if needle in norm:
                kind = k
                break
        fill_from_case = not any(h in norm for h in self._EXECUTION_HINTS)
        return {
            "id": self._slug(label) or "var",
            "label": (label or "").strip()[:80],
            "question": f"What is the {(label or 'value').strip()}?"[:240],
            "kind": kind,
            "fill_from_case": fill_from_case,
            "required": True,
        }

    async def _enrich_variables(
        self, rows: List[Dict[str, Any]], document_type: str
    ) -> Dict[str, Dict[str, Any]]:
        """LLM-enrich name-only variables (one batched call) → {id: enriched}.

        Falls back to heuristics per row on any failure. `rows` carry at least a
        `label` (and an `id`)."""
        labels = [(r.get("id"), (r.get("label") or "").strip()) for r in rows if (r.get("label") or "").strip()]
        out: Dict[str, Dict[str, Any]] = {}
        if not labels:
            return out
        listing = "\n".join(f"- {lid}: {lab}" for lid, lab in labels)
        prompt = (
            f"DOCUMENT TYPE: {document_type or '(unclassified)'}\n"
            "For each interactive-variable label below (a fill-in field a lawyer "
            "added to an Indian legal-document template), return JSON. Keep ids "
            "EXACTLY as given.\n\n"
            f"VARIABLES:\n{listing}\n\n"
            "Output strict JSON only: {\"variables\":[{\"id\":\"<same id>\","
            "\"question\":\"<one focused question asking for this value>\","
            "\"kind\":\"<party|date|amount|statute|fact|relief|execution|"
            "substantiation|other>\",\"fillFromCase\":<true if normally in the "
            "case file, false if only the lawyer knows it at drafting time>,"
            "\"required\":<true|false>}]}"
        )
        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=(
                    "You map legal-document template variable names to their "
                    "drafting metadata. Indian-law grounding (BNS/BNSS/BSA). "
                    "JSON only, no commentary."
                ),
                temperature=0.1,
                max_tokens=4000,
                response_mime_type="application/json",
            )
            parsed = _parse_json_object(raw) or {}
            for item in parsed.get("variables") or []:
                if not isinstance(item, dict):
                    continue
                vid = (item.get("id") or "").strip().lower()
                if not vid:
                    continue
                fill = item.get("fillFromCase")
                if fill is None:
                    fill = item.get("fill_from_case")
                out[vid] = {
                    "question": (item.get("question") or "").strip(),
                    "kind": (item.get("kind") or "").strip().lower(),
                    "fill_from_case": bool(fill) if fill is not None else None,
                    "required": item.get("required"),
                }
        except Exception as e:
            logger.warning("Variable enrichment LLM call failed: {}", e)
        return out

    async def _autofill_variables_from_context(
        self,
        variables: List[Dict[str, Any]],
        case_context: Dict[str, Any],
        document_class: str = "",
    ) -> Dict[str, str]:
        """Extract a value for every registry variable the CASE CONTEXT clearly
        supports → ``{variable_id: value}``. One focused Gemini call so auto-fill
        is reliable (the kickoff LLM recites facts in prose but under-populates
        gatheredFacts). Omits variables the context does not clearly provide;
        never guesses/fabricates. Returns ``{}`` on failure.

        For pre-litigation correspondence, statute-kind variables are left for
        the lawyer: pre-seeding them from the applicable-laws panel is how the
        panel's "Act §Section" rows end up cited in a notice that should be
        argued from the contract and the record."""
        vars_ = [v for v in (variables or []) if isinstance(v, dict) and v.get("id")]
        is_correspondence = document_class == DOC_CLASS_CORRESPONDENCE
        if is_correspondence:
            vars_ = [
                v for v in vars_
                if (v.get("kind") or "").strip().lower() != "statute"
            ]
        if not vars_:
            return {}
        listing = "\n".join(
            f"- {v.get('id')}: {(v.get('label') or '').strip()}"
            f" — {(v.get('question') or '').strip()}"
            for v in vars_
        )
        ctx_parts = [
            ("CASE SUMMARY", case_context.get("case_summary")),
            ("CASE FACTS / EVIDENCE", case_context.get("case_facts_brief")),
            ("APPLICABLE LAWS", None if is_correspondence
             else case_context.get("applicable_laws_brief")),
            ("STRATEGY", case_context.get("strategy_brief")),
        ]
        context_block = "\n\n".join(
            f"{label}:\n{(val or '').strip()}"
            for label, val in ctx_parts
            if (val or "").strip()
        ) or "(no case context available)"
        prompt = (
            "From the CASE CONTEXT, extract the value for each VARIABLE below "
            "that the context CLEARLY and COMPLETELY supports. Return strict "
            "JSON only: {\"values\": {\"<variable id>\": \"<value exactly as "
            "the case states it>\"}}. OMIT any variable the context does not "
            "clearly provide — do NOT guess, infer loosely, or fabricate. Keep "
            "ids EXACTLY as given.\n\n"
            "QUALITY GATE — a value is only valid when it is COMPLETE and PROPER "
            "for a legal document. Reject and OMIT any variable whose extracted "
            "value fails any of these checks:\n"
            "• Names: must be a full legal name (first + last, or title + name). "
            "OMIT if the context only has an informal label such as 'the client', "
            "'the petitioner', 'the complainant', 'the respondent', 'the sister', "
            "'the husband', 'the opposite party', or any other role-reference "
            "without an actual name.\n"
            "• Dates: must be an explicit calendar date in DD/MM/YYYY or "
            "equivalent written form. OMIT if the context only says 'recently', "
            "'shortly after', 'last month', or any relative/vague time reference.\n"
            "• Amounts: must include both a currency symbol/code and a specific "
            "figure. OMIT if the context only says 'a large sum', 'significant "
            "amount', or any other non-specific monetary reference.\n"
            "• Contact identifiers (phone numbers, WhatsApp numbers, email "
            "addresses) are NEVER valid values for name, address, or "
            "client-detail variables — OMIT those variables entirely when the "
            "only identifier in context is a contact number or email.\n"
            "• When in doubt about whether a value is complete, OMIT it — a "
            "missing value triggers a question; a wrong value silently corrupts "
            "the document.\n\n"
            f"VARIABLES:\n{listing}\n\n"
            f"CASE CONTEXT:\n\"\"\"\n{context_block}\n\"\"\""
        )
        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=(
                    "You extract case-variable values from an Indian legal "
                    "matter's context for document drafting. Extract only what "
                    "is clearly present; never fabricate. JSON only."
                ),
                temperature=0.1,
                max_tokens=8000,
                response_mime_type="application/json",
            )
        except Exception as e:
            logger.warning("Auto-fill extraction LLM call failed: {}", e)
            return {}
        parsed = _parse_json_object(raw) or {}
        values = parsed.get("values")
        if not isinstance(values, dict):
            # Tolerate a flat {id: value} object.
            values = parsed if isinstance(parsed, dict) else {}
        valid_ids = {(v.get("id") or "").strip().lower() for v in vars_}
        out: Dict[str, str] = {}
        for k, val in (values or {}).items():
            kid = str(k).strip().lower()
            if kid not in valid_ids:
                continue
            if isinstance(val, (str, int, float)):
                sval = str(val).strip()
                if sval and self._is_filled_value(sval):
                    out[kid] = sval
        return out

    async def _reconcile_variables(
        self,
        approved: Any,
        existing: List[Dict[str, Any]],
        document_type: str,
    ) -> List[Dict[str, Any]]:
        """Merge the lawyer-approved variable set with our existing registry.

        The approved list is the authoritative SET (added vars included,
        removed vars dropped). Matched vars reuse our AI metadata; name-only
        added vars are enriched. Returns normalized variable dicts."""
        existing_by_id: Dict[str, Dict[str, Any]] = {}
        existing_by_label: Dict[str, Dict[str, Any]] = {}
        for v in existing or []:
            if not isinstance(v, dict):
                continue
            vid = (v.get("id") or "").strip().lower()
            lab = self._norm_label(v.get("label"))
            if vid:
                existing_by_id[vid] = v
            if lab:
                existing_by_label[lab] = v

        rows: List[Dict[str, Any]] = []
        incomplete: List[Dict[str, Any]] = []
        for item in approved or []:
            if isinstance(item, str):
                item = {"label": item}
            if not isinstance(item, dict):
                continue
            label = (item.get("label") or "").strip()
            vid = (item.get("id") or "").strip().lower()
            if not (label or vid):
                continue
            match = None
            if vid and vid in existing_by_id:
                match = existing_by_id[vid]
            elif label and self._norm_label(label) in existing_by_label:
                match = existing_by_label[self._norm_label(label)]
            m = match or {}
            fill = item.get("fillFromCase")
            if fill is None:
                fill = item.get("fill_from_case")
            if fill is None:
                fill = m.get("fill_from_case")
            required = item.get("required")
            if required is None:
                required = m.get("required")
            row = {
                "id": vid or (m.get("id") or "").strip().lower() or self._slug(label) or f"var_{len(rows)+1}",
                "label": label or m.get("label") or "",
                "question": (item.get("question") or "").strip() or (m.get("question") or "").strip(),
                "kind": (item.get("kind") or "").strip().lower() or (m.get("kind") or "").strip().lower(),
                "fill_from_case": fill,
                "required": required,
            }
            rows.append(row)
            if not row["question"] or not row["kind"] or row["fill_from_case"] is None or row["required"] is None:
                incomplete.append(row)

        if incomplete:
            enriched = await self._enrich_variables(incomplete, document_type)
            for row in incomplete:
                e = enriched.get(row["id"])
                fallback = self._heuristic_enrich_variable(row["label"])
                src = e or {}
                if not row["question"]:
                    row["question"] = src.get("question") or fallback["question"]
                if not row["kind"]:
                    row["kind"] = src.get("kind") or fallback["kind"]
                if row["fill_from_case"] is None:
                    fv = src.get("fill_from_case")
                    row["fill_from_case"] = fv if fv is not None else fallback["fill_from_case"]
                if row["required"] is None:
                    rv = src.get("required")
                    row["required"] = rv if rv is not None else fallback["required"]

        # Final normalization (validates kind, caps count, de-dupes).
        return self._normalize_interactive_variables(rows)

    async def _resolve_approved_blueprint(
        self,
        *,
        blueprint: Dict[str, Any],
        existing_variables: List[Dict[str, Any]],
        document_type: str,
        existing_tone: str = "",
        existing_context: str = "",
        existing_outline: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Turn an approved blueprint dict into the internal stored fields."""
        bp = blueprint or {}
        variables = await self._reconcile_variables(
            bp.get("variables"), existing_variables, document_type
        )
        tone = (bp.get("tone") or "").strip() or (existing_tone or "")
        context = (bp.get("context") or "").strip() or (existing_context or "")
        outline = existing_outline if existing_outline is not None else []
        return {
            "interactive_variables": variables,
            "template_tone": tone[:160],
            "filing_context": context[:800],
            "structure_outline": [str(s).strip() for s in (outline or []) if str(s).strip()],
            "draft_structure": (bp.get("structure") or "").strip(),
            "draft_depth": (bp.get("depth") or "").strip(),
            "guardrail_level": (bp.get("legalGuardrails") or bp.get("legal_guardrails") or "").strip(),
        }

    async def build_blueprint_proposal(
        self, *, user_id: str, template_id: str, force_reprofile: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Build the AI's blueprint proposal for the dashboard approval screen.

        Profiles the template on demand if it was not profiled at ingest.
        When ``force_reprofile`` is True (the "Regenerate Extra Info" action),
        the profiler is re-run from the cached text even if a profile already
        exists, and any prior approval is reset (a fresh proposal supersedes it
        until the lawyer re-approves). Returns the `template_blueprint_proposal`
        payload, or None when the template is unknown."""
        tpl = await self.get_template(user_id=user_id, template_id=template_id)
        if not tpl:
            logger.warning(
                "build_blueprint_proposal: template not in store (user={}, template={})",
                str(user_id)[:12],
                template_id,
            )
            return None

        variables = tpl.get("interactive_variables") or []
        tone = (tpl.get("template_tone") or "").strip()
        context = (tpl.get("filing_context") or "").strip()
        outline = tpl.get("structure_outline") or []
        # Profile now if ingest did not (profiler failed / older path), OR when a
        # regenerate was explicitly requested (force a fresh profile).
        if (force_reprofile or not variables) and (tpl.get("extracted_text") or "").strip():
            profile = await self._extract_template_profile(
                name=tpl.get("name") or "",
                document_type=tpl.get("document_type") or "",
                extracted_text=tpl.get("extracted_text") or "",
                docx_bytes=None,
            )
            if profile:
                variables = profile.get("interactive_variables") or []
                tone = (profile.get("tone") or "").strip() or tone
                context = (profile.get("filing_context") or "").strip() or context
                outline = profile.get("structure_outline") or outline
                updated = {
                    **tpl,
                    "interactive_variables": variables,
                    "template_tone": tone,
                    "filing_context": context,
                    "structure_outline": outline,
                    "quick_add": profile.get("quick_add") or [],
                    "profiled_at": datetime.utcnow().isoformat(),
                    "profile_schema_version": PROFILE_SCHEMA_VERSION,
                }
                # A regenerated proposal is no longer the previously-approved
                # blueprint — reset the flag so it awaits fresh approval.
                if force_reprofile:
                    updated["blueprint_approved"] = False
                try:
                    from app.langgraph.template_store import template_store

                    await template_store.put(
                        user_id=user_id, template_id=template_id, payload=updated
                    )
                    tpl = updated
                except Exception as e:
                    logger.warning("build_blueprint_proposal: persist failed: {}", e)

        proposal_vars = [
            {
                "id": v.get("id"),
                "label": v.get("label"),
                "question": v.get("question"),
                "kind": v.get("kind"),
                "fillFromCase": bool(v.get("fill_from_case", True)),
                "required": bool(v.get("required", True)),
            }
            for v in variables
            if isinstance(v, dict)
        ]
        quick_add = [
            str(q).strip() for q in (tpl.get("quick_add") or []) if str(q).strip()
        ]
        status = "ready" if (proposal_vars or tone or context) else "failed"
        return {
            "userId": user_id,
            "templateId": template_id,
            "fileHash": tpl.get("file_hash") or "",
            "status": status,
            # Library pill grouping, derived from the classified document type.
            "draftCategory": self._draft_category_for(tpl.get("document_type") or ""),
            "blueprint": {
                "context": context,
                "tone": tone,
                "structure": tpl.get("draft_structure") or _DEFAULT_STRUCTURE_STYLE,
                "depth": tpl.get("draft_depth") or _DEFAULT_DRAFT_DEPTH,
                "legalGuardrails": tpl.get("guardrail_level") or _DEFAULT_GUARDRAIL_LEVEL,
                "variables": proposal_vars,
                # Optional one-click "AI Suggested Fields" chips.
                "quickAdd": quick_add,
            },
            "timestamp": datetime.utcnow().isoformat(),
        }

    @staticmethod
    def _draft_category_for(document_type: str) -> str:
        """Map a classified document type to a library-pill category
        (Notice | Affidavit | Petition | Other). Keyword-based, order matters
        (notice wins over petition for 'Reply Notice', etc.)."""
        t = (document_type or "").strip().lower()
        if not t:
            return "Other"
        if "notice" in t:
            return "Notice"
        if "affidavit" in t:
            return "Affidavit"
        if any(
            w in t for w in (
                "petition", "plaint", "written statement", "application",
                "complaint", "appeal", "suit", "bail", "writ",
            )
        ):
            return "Petition"
        return "Other"

    async def store_preset(
        self,
        *,
        user_id: str,
        template_id: str,
        name: str,
        category: str,
        formatting: Optional[Dict[str, Any]],
    ) -> bool:
        """Cache a court/letterhead PRESET (no file body) — its page/court/
        letterhead layout is applied at DOCX export, not used as draft content."""
        now_iso = datetime.utcnow().isoformat()
        payload = {
            "template_id": template_id,
            "user_id": user_id,
            "name": name or template_id,
            "category": category or "Custom",
            "kind": "preset",
            "extension": "",
            "extracted_text": "",
            "extraction_status": "n/a",
            "formatting": formatting or {},
            "ingested_at": now_iso,
        }
        try:
            from app.langgraph.template_store import template_store

            await template_store.put(
                user_id=user_id, template_id=template_id, payload=payload
            )
        except Exception as e:
            logger.warning("store_preset: persist failed (template={}): {}", template_id, e)
            return False
        logger.success(
            "Stored preset (template={}, category={!r})", template_id, category or "(none)"
        )
        return True

    async def delete_template(self, *, user_id: str, template_id: str) -> bool:
        from app.langgraph.template_store import template_store

        ok = await template_store.delete(
            user_id=user_id,
            template_id=template_id,
        )
        # Always release any suggestion pre-match locks pointing at this
        # template — even if the store had already evicted it — so a later
        # suggested-draft click can never recall the deleted id.
        released = self._forget_prematch_by_template_id(user_id, template_id)
        if ok:
            logger.info(
                "Template deleted from cache (user={}, template={}, "
                "prematch_locks_released={})",
                user_id,
                template_id,
                released,
            )
        return ok

    async def get_template(
        self, *, user_id: str, template_id: str
    ) -> Optional[Dict[str, Any]]:
        from app.langgraph.template_store import template_store

        data = await template_store.get(
            user_id=user_id,
            template_id=template_id,
        )
        return data if isinstance(data, dict) else None

    async def _purge_orphan_template(
        self, *, user_id: str, template_id: str
    ) -> None:
        """Delete a template whose backing file was confirmed gone (404).

        Self-heal helper called when a download returns a definitive
        object-missing error. Best-effort and non-fatal — never raises
        into the render path.
        """
        try:
            ok = await self.delete_template(
                user_id=user_id, template_id=template_id
            )
            if ok:
                logger.info(
                    "Self-heal: purged orphan template {} for user {} "
                    "(backing file 404/NoSuchKey)",
                    template_id,
                    (user_id or "")[:12],
                )
        except Exception as exc:
            logger.warning(
                "Self-heal: failed to purge orphan template {}: {}",
                template_id,
                exc,
            )

    # ------------------------------------------------------------------
    # 2a) Document-type classification (shared by ingest + click-time match)
    # ------------------------------------------------------------------

    # Pre-compute a case-folded lookup of the canonical vocabulary so we can
    # snap LLM responses back to their canonical spelling regardless of how
    # the model casing/spacing comes back.
    _DOC_TYPE_CANONICAL = {
        label.lower(): label for label in TEMPLATE_DOCUMENT_TYPE_LABELS
    }

    async def _classify_document_type(
        self,
        *,
        name: str,
        content_head: str,
        is_suggestion: bool,
    ) -> Optional[Dict[str, Any]]:
        """Classify a template or a clicked suggestion into a canonical
        document type. Returns a dict with keys `documentType`, `aliases`,
        `confidence` on success; returns None on failure (the caller should
        treat that as "unclassified" — never block on it).
        """
        try:
            prompt = build_template_classify_prompt(
                name=name or "",
                content_head=content_head or "",
                is_suggestion=is_suggestion,
            )
            raw = await gemini_client.generate(
                prompt,
                system_instruction=TEMPLATE_CLASSIFY_INSTRUCTION,
                temperature=0.1,
                max_tokens=2000,
                response_mime_type="application/json",
            )
        except Exception as e:
            logger.warning(
                "Template document-type classification LLM call failed "
                "(is_suggestion={}): {}",
                is_suggestion,
                e,
            )
            return None

        parsed = _parse_json_object(raw) or {}
        raw_type = (parsed.get("documentType") or "").strip()
        # Snap to canonical spelling. Anything unrecognised collapses to "Other"
        # so the matcher never has to deal with free-form labels.
        canonical = self._DOC_TYPE_CANONICAL.get(raw_type.lower(), "")
        if not canonical:
            canonical = "Other"
        raw_aliases = parsed.get("aliases") or []
        aliases: List[str] = []
        if isinstance(raw_aliases, list):
            for a in raw_aliases:
                s = str(a or "").strip().lower()
                if s and s != canonical.lower() and s not in aliases:
                    aliases.append(s)
                if len(aliases) >= 6:
                    break
        confidence = (parsed.get("confidence") or "").strip().lower()
        if confidence not in {"high", "medium", "low"}:
            confidence = "low"
        # One-line "what this document is for / when to use it" — gives the
        # matcher an explicit purpose signal beyond the coarse type label.
        purpose = " ".join(str(parsed.get("purpose") or "").split())[:280]
        return {
            "documentType": canonical,
            "aliases": aliases,
            "confidence": confidence,
            "purpose": purpose,
        }

    # How much of the template body to feed the profiler. Larger than the
    # classifier window because placeholders / execution fields (signing
    # date, witness, enrolment no.) commonly live at the very end of the
    # document, and the variable registry must catch those too.
    _PROFILE_CONTENT_CHARS = 16000
    _MAX_INTERACTIVE_VARIABLES = 40

    # Matches the per-page markers the PDF OCR extractor inserts
    # (`--- Page 1 ---`). See app/processing/file_handlers.py.
    _PAGE_MARKER_RE = re.compile(
        r"^[ \t]*-{2,}[ \t]*Page[ \t]+\d+[ \t]*-{2,}[ \t]*$",
        re.IGNORECASE | re.MULTILINE,
    )

    @staticmethod
    def _normalize_template_text(text: str) -> str:
        """Strip OCR per-page artifacts from a template's extracted text.

        PDF OCR (``file_handlers._extract_text_from_pdf_with_ocr``) concatenates
        pages with ``--- Page N ---`` markers, and a letterhead/header that is a
        *running header* in the source PDF is OCR'd into the body of EVERY page.
        Fed verbatim to the render LLM as the structural contract, that makes the
        firm letterhead repeat at the top of every page of the generated draft.

        This collapses the artifact: it removes the page markers and the header
        block that repeats at the start of the majority of pages, keeping a
        single copy at the top. No-op for text without page markers (DOCX /
        single-page extracts), so it is safe to call unconditionally.
        """
        if not text:
            return text
        marker = DraftingAgent._PAGE_MARKER_RE
        if not marker.search(text):
            # No page markers: either a DOCX / single-page extract (nothing to
            # do) or a TEXT-LAYER PDF whose running header was extracted into
            # every page's text without markers — handle the latter generically.
            return DraftingAgent._dedupe_leading_repeated_block(text)
        pages = [seg.strip("\n") for seg in marker.split(text)]
        pages = [p for p in pages if p.strip()]
        if len(pages) < 2:
            # Only markers to strip (e.g. one real page) — drop them and return.
            return marker.sub("", text).strip()

        def _norm_line(s: str) -> str:
            return re.sub(r"\s+", " ", s.strip()).lower()

        page_lines = [p.split("\n") for p in pages]
        first = page_lines[0]
        # The running header = the longest leading run of (non-blank) lines from
        # the first page that also opens the majority of the later pages.
        need = max(1, (len(page_lines) - 1) // 2)
        common = 0
        for n in range(1, min(len(first), 15) + 1):
            head = [_norm_line(l) for l in first[:n] if _norm_line(l)]
            if not head:
                continue
            matches = 0
            for lines in page_lines[1:]:
                cand = [_norm_line(l) for l in lines if _norm_line(l)][: len(head)]
                if cand == head:
                    matches += 1
            if matches >= need:
                common = n
            else:
                break
        if common == 0:
            # No per-page header detected via the markers — drop the markers
            # and still try the marker-independent block dedup as a backstop.
            return DraftingAgent._dedupe_leading_repeated_block(
                "\n\n".join(pages)
            )

        header_norm = [_norm_line(l) for l in first[:common] if _norm_line(l)]
        cleaned = [pages[0]]
        for lines in page_lines[1:]:
            idx = 0
            hi = 0
            # Consume the leading header run (tolerating interleaved blanks).
            while idx < len(lines) and hi < len(header_norm):
                if not _norm_line(lines[idx]):
                    idx += 1
                    continue
                if _norm_line(lines[idx]) == header_norm[hi]:
                    idx += 1
                    hi += 1
                else:
                    break
            body = "\n".join(lines[idx:]).strip("\n")
            if body.strip():
                cleaned.append(body)
        return "\n\n".join(cleaned).strip()

    @staticmethod
    def _dedupe_leading_repeated_block(text: str) -> str:
        """Collapse a running-header block that repeats from the top of the
        text, WITHOUT relying on page markers.

        This is the text-layer-PDF counterpart of the marker-based dedup in
        :meth:`_normalize_template_text`: a Word-exported PDF read via the
        PyPDF2 text layer (``file_handlers.extract_text_from_pdf``) has no
        ``--- Page N ---`` markers, but its running letterhead is still
        extracted into each page's text, so the firm header recurs through the
        body. We find the LONGEST leading run of lines that recurs as a
        consecutive block later in the document and remove every occurrence
        after the first. Conservative by construction: only the *leading*
        block is a removal candidate (a genuine running header), and it must
        recur verbatim — so ordinary body prose is never touched. No-op when no
        such repetition exists (the normal DOCX / single-page case)."""
        if not text:
            return text
        lines = text.split("\n")

        def _norm_line(s: str) -> str:
            return re.sub(r"\s+", " ", s.strip()).lower()

        # Work over non-blank lines (keep a map back to original indices).
        nb_idx = [i for i, l in enumerate(lines) if _norm_line(l)]
        seq = [_norm_line(lines[i]) for i in nb_idx]
        if len(seq) < 4:
            return text

        def _count_occurrences(head_len: int) -> int:
            head = seq[:head_len]
            count = 0
            j = 0
            while j + head_len <= len(seq):
                if seq[j : j + head_len] == head:
                    count += 1
                    j += head_len
                else:
                    j += 1
            return count

        # Longest leading block (2..12 non-blank lines) that appears 2+ times.
        best_len = 0
        for head_len in range(min(12, len(seq) // 2), 1, -1):
            if _count_occurrences(head_len) >= 2:
                best_len = head_len
                break
        if best_len == 0:
            return text

        head = seq[:best_len]
        remove: set = set()
        j = 0
        occ = 0
        while j + best_len <= len(seq):
            if seq[j : j + best_len] == head:
                occ += 1
                if occ >= 2:  # keep the first occurrence, drop the rest
                    start_orig = nb_idx[j]
                    end_orig = nb_idx[j + best_len - 1]
                    for k in range(start_orig, end_orig + 1):
                        remove.add(k)
                j += best_len
            else:
                j += 1
        if not remove:
            return text
        kept = [l for i, l in enumerate(lines) if i not in remove]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()

    # Target size of one OCR-cleanup chunk. Templates larger than this are
    # split on line boundaries and cleaned chunk-by-chunk (in bounded parallel)
    # so a long document is fully cleaned rather than skipped — output ≈ input,
    # so this stays well under the model's output budget. Most templates fit a
    # single chunk.
    _OCR_CLEANUP_CHUNK_CHARS = 40000
    # Max chunks cleaned concurrently, to bound LLM fan-out on a huge template.
    _OCR_CLEANUP_CONCURRENCY = 4

    def _accept_cleaned_template_text(
        self, original: str, cleaned: str
    ) -> bool:
        """Guard the LLM cleanup output: accept only when it plausibly removed
        just noise and kept the body intact.

        Rejects (→ caller keeps the original) when the cleaned text is empty,
        drastically shorter than the original (the model likely dropped real
        paragraphs — cleanup only strips small artifacts), materially longer
        (it added content), or dropped any literal placeholder. Conservative by
        design: a wrong clean silently corrupts the template, a rejected clean
        merely forgoes noise removal."""
        orig = (original or "").strip()
        clean = (cleaned or "").strip()
        if not clean:
            return False
        o_words = _word_count(orig)
        c_words = _word_count(clean)
        if o_words and c_words < int(o_words * 0.65):
            logger.warning(
                "Template cleanup rejected: too short ({} -> {} words)",
                o_words,
                c_words,
            )
            return False
        if o_words and c_words > int(o_words * 1.15) + 20:
            logger.warning(
                "Template cleanup rejected: longer than source ({} -> {} words)",
                o_words,
                c_words,
            )
            return False
        # Every literal fill-in slot present before cleaning must survive.
        orig_slots = {raw for raw, _l, _k in self._literal_placeholders_in_text(orig)}
        if orig_slots:
            missing = [s for s in orig_slots if s not in clean]
            if missing:
                logger.warning(
                    "Template cleanup rejected: dropped placeholder(s) {}",
                    missing[:8],
                )
                return False
        return True

    @staticmethod
    def _chunk_text_for_cleanup(text: str, max_chars: int) -> List[str]:
        """Split text into <= max_chars chunks on LINE boundaries (never
        mid-line), packing greedily. Prefers to break at blank-line
        (paragraph) boundaries so a chunk rarely splits a paragraph. Returns
        ``[text]`` when it already fits."""
        if len(text) <= max_chars:
            return [text]
        lines = text.split("\n")
        chunks: List[str] = []
        cur: List[str] = []
        cur_len = 0
        last_blank_idx = -1  # index in `cur` of the most recent blank line
        for ln in lines:
            add = len(ln) + 1
            if cur and cur_len + add > max_chars:
                # Prefer to cut at the last paragraph break inside `cur` so we
                # don't split a paragraph; fall back to the hard line boundary.
                if 0 <= last_blank_idx < len(cur) - 1:
                    head = cur[: last_blank_idx + 1]
                    tail = cur[last_blank_idx + 1 :]
                    chunks.append("\n".join(head).strip("\n"))
                    cur = tail + [ln]
                else:
                    chunks.append("\n".join(cur).strip("\n"))
                    cur = [ln]
                cur_len = sum(len(x) + 1 for x in cur)
                last_blank_idx = -1
            else:
                cur.append(ln)
                cur_len += add
                if not ln.strip():
                    last_blank_idx = len(cur) - 1
        if cur:
            chunks.append("\n".join(cur).strip("\n"))
        return [c for c in chunks if c.strip()]

    async def _clean_template_chunk(
        self, *, name: str, chunk: str, is_fragment: bool
    ) -> Optional[str]:
        """Clean one chunk via the LLM. Returns the cleaned text, or ``None``
        when the call fails or the result fails the safety gate (caller then
        keeps the original chunk so content is never lost)."""
        body = (chunk or "").strip()
        if not body:
            return chunk
        try:
            prompt = build_template_cleanup_prompt(
                name=name, content=body, is_fragment=is_fragment
            )
            raw = await gemini_client.generate_longform(
                prompt,
                system_instruction=TEMPLATE_CLEANUP_INSTRUCTION,
                temperature=0.0,
                max_tokens=65536,
                thinking_level="LOW",
            )
        except Exception as exc:
            logger.warning(
                "Template cleanup chunk LLM call failed (non-fatal): {}", exc
            )
            return None
        cleaned = _strip_code_fences(raw or "").strip()
        if not self._accept_cleaned_template_text(body, cleaned):
            return None
        return cleaned

    async def _clean_template_ocr_text(
        self, *, name: str, extracted_text: str
    ) -> str:
        """LLM cleanup pass for OCR-extracted template text.

        Removes scanned-document noise the deterministic normaliser cannot —
        rubber-stamp / seal text (garbled differently on every page), page-
        number footers, and editorial margin notes — while preserving every
        paragraph, heading and literal placeholder verbatim.

        Long templates are split on line boundaries and cleaned chunk-by-chunk
        in bounded parallel (no size cap, nothing skipped). Each chunk that
        fails its safety gate falls back to its own original text, and a final
        whole-document gate falls back to the normalised text — so ingest never
        breaks and never loses content."""
        body = (extracted_text or "").strip()
        if not body:
            return extracted_text

        chunks = self._chunk_text_for_cleanup(body, self._OCR_CLEANUP_CHUNK_CHARS)

        if len(chunks) == 1:
            cleaned = await self._clean_template_chunk(
                name=name, chunk=body, is_fragment=False
            )
            result = cleaned if cleaned is not None else body
            logger.info(
                "Template cleanup ({} chunk) (template={!r}): {} -> {} chars",
                "1",
                chars(name),
                len(body),
                len(result),
            )
            return result

        # Multiple chunks — clean concurrently with bounded fan-out. Chunk 0 is
        # the document head (may keep one letterhead); the rest are mid-document
        # fragments (strip all header/stamp/footer noise).
        sem = asyncio.Semaphore(self._OCR_CLEANUP_CONCURRENCY)

        async def _clean_idx(i: int, ch: str) -> str:
            async with sem:
                out = await self._clean_template_chunk(
                    name=name, chunk=ch, is_fragment=(i > 0)
                )
            return out if out is not None else ch  # fall back to original chunk

        results = await asyncio.gather(
            *(_clean_idx(i, ch) for i, ch in enumerate(chunks))
        )
        merged = "\n".join(r.strip("\n") for r in results).strip()
        # Whole-document safety gate: if the reassembly somehow lost too much or
        # dropped a placeholder, fall back to the deterministically-normalised
        # text rather than ship a damaged template.
        if not self._accept_cleaned_template_text(body, merged):
            logger.warning(
                "Chunked template cleanup rejected at merge ({} chunks, "
                "template={!r}); keeping normalised text",
                len(chunks),
                chars(name),
            )
            return body
        logger.info(
            "Template cleanup ({} chunks) (template={!r}): {} -> {} chars",
            len(chunks),
            chars(name),
            len(body),
            len(merged),
        )
        return merged

    @staticmethod
    def _literal_placeholders_in_text(
        text: str,
    ) -> List["tuple[str, str, str]"]:
        """Detect literal fill-in slots in PLAIN extracted text — the PDF / text
        counterpart of the DOCX-only :meth:`_deterministic_placeholders`.

        Reuses the same delimiter patterns the DOCX placeholder extractor uses
        (``<...>``, ``[label]``, ``{{...}}``, ``(Pascal_Case)``) so a template
        uploaded as a PDF still seeds the profiler with its literal slots.
        Returns deduped ``(raw, inner_label, kind)`` tuples."""
        if not text:
            return []
        try:
            from app.processing.docx_template_filler import PLACEHOLDER_PATTERNS
        except Exception:
            return []
        out: List["tuple[str, str, str]"] = []
        seen: set = set()
        for pattern, kind in PLACEHOLDER_PATTERNS:
            for m in pattern.finditer(text):
                raw = (m.group(0) or "").strip()
                label = (m.group(1) or "").strip()
                if not raw or not label or raw in seen:
                    continue
                seen.add(raw)
                out.append((raw, label, kind))
        return out

    def _ensure_placeholder_variables(
        self, variables: List[Dict[str, Any]], extracted_text: str
    ) -> List[Dict[str, Any]]:
        """Deterministic safety net: guarantee every literal fill-in slot the
        template carries reaches the interactive-variable registry.

        The profiler LLM occasionally misses a literal placeholder stated in
        prose (e.g. ``resident of <Client Address>``), especially for PDF
        templates where the DOCX placeholder seed is unavailable. A missed slot
        is never asked at kickoff and ships as a literal hole in the draft.
        For every high-signal slot (``<...>`` / ``{{...}}`` / ``(Pascal_Case)``)
        not already represented in the registry, synthesise a variable so
        ``_ensure_registry_coverage`` surfaces it as a question.

        Conservative: bracket ``[...]`` slots are intentionally excluded here
        (they are too common in ordinary legal prose to synthesise blindly) —
        they still reach the profiler via the seed."""
        placeholders = self._literal_placeholders_in_text(extracted_text)
        if not placeholders:
            return variables

        def norm(s: Any) -> str:
            return re.sub(r"[^a-z0-9]+", "_", str(s or "").lower()).strip("_")

        covered: set = set()
        for v in variables:
            covered.add(norm(v.get("id")))
            covered.add(norm(v.get("label")))
        covered.discard("")

        def _infer_kind(label_l: str) -> str:
            if any(w in label_l for w in ("date", "deadline", "dated")):
                return "date"
            if any(w in label_l for w in ("amount", "price", "rs", "rupees", "fee", "cost", "sum")):
                return "amount"
            if any(w in label_l for w in ("name", "address", "advocate", "client", "firm", "party")):
                return "party"
            return "other"

        out = list(variables)
        for raw, label, kind in placeholders:
            if kind not in ("angle", "handlebar", "paren_label"):
                continue
            # Humanise Pascal/snake labels (ClientAddress / Client_Address).
            clean = re.sub(r"[_]+", " ", label)
            clean = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", clean).strip()
            nlabel = norm(clean)
            if not nlabel or nlabel in covered:
                continue
            # Skip if an existing variable already covers these words.
            words = set(nlabel.split("_"))
            if any(words and words <= set(c.split("_")) for c in covered if c):
                continue
            covered.add(nlabel)
            out.append(
                {
                    "id": nlabel,
                    "label": clean[:80] or label[:80],
                    "question": f"What is the {clean or label}?"[:240],
                    "kind": _infer_kind(nlabel.replace("_", " ")),
                    # The profiler did not even recognise this slot, so do NOT
                    # risk a wrong auto-fill — always ask the lawyer.
                    "fill_from_case": False,
                    "required": True,
                }
            )
            if len(out) >= self._MAX_INTERACTIVE_VARIABLES:
                break
        if len(out) > len(variables):
            logger.info(
                "Template profile: synthesised {} literal-placeholder "
                "variable(s) the profiler missed: {}",
                len(out) - len(variables),
                [v["label"] for v in out[len(variables):]],
            )
        return out

    @staticmethod
    def _deterministic_placeholders(docx_bytes: Optional[bytes]) -> List[str]:
        """Best-effort literal-placeholder seed for the profiler.

        Reuses the DOCX placeholder regex (`extract_placeholders`) so every
        literal slot ([...], <...>, {{...}}, (Pascal_Case)) is guaranteed to
        reach the profiler. Returns the raw slot strings, de-duplicated and
        order-preserving. Never raises — returns [] when bytes are absent or
        unparseable (PDF-only templates, etc.)."""
        if not docx_bytes:
            return []
        try:
            from app.processing.docx_template_filler import extract_placeholders

            hits = extract_placeholders(docx_bytes)
        except Exception as exc:
            logger.debug("Profiler placeholder seed skipped: {}", exc)
            return []
        out: List[str] = []
        seen: set = set()
        for h in hits:
            raw = (getattr(h, "raw", "") or "").strip()
            if raw and raw not in seen:
                seen.add(raw)
                out.append(raw)
        return out

    def _normalize_interactive_variables(
        self, raw: Any
    ) -> List[Dict[str, Any]]:
        """Coerce the profiler's `interactive_variables` into a clean list of
        `{id, label, question, kind, fill_from_case, required}`. Drops empties,
        de-dupes by id, caps the count."""
        out: List[Dict[str, Any]] = []
        seen_ids: set = set()
        valid_kinds = set(TEMPLATE_VARIABLE_KINDS)
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            label = (item.get("label") or "").strip()
            question = (item.get("question") or "").strip()
            if not (label or question):
                continue
            vid = (item.get("id") or "").strip().lower()
            if not vid:
                vid = re.sub(r"[^a-z0-9]+", "_", (label or question).lower()).strip("_")
            vid = vid or f"var_{len(out) + 1}"
            if vid in seen_ids:
                continue
            seen_ids.add(vid)
            kind = (item.get("kind") or "").strip().lower()
            if kind not in valid_kinds:
                kind = "other"
            out.append(
                {
                    "id": vid,
                    "label": (label or question)[:80],
                    "question": (question or label)[:240],
                    "kind": kind,
                    # Default to True so an ambiguous field is auto-filled from
                    # the case rather than needlessly asked.
                    "fill_from_case": bool(item.get("fill_from_case", True)),
                    "required": bool(item.get("required", True)),
                }
            )
            if len(out) >= self._MAX_INTERACTIVE_VARIABLES:
                break
        return out

    async def _extract_template_profile(
        self,
        *,
        name: str,
        document_type: str,
        extracted_text: str,
        docx_bytes: Optional[bytes] = None,
    ) -> Optional[Dict[str, Any]]:
        """Extract the reusable "drafting blueprint" for a template: tone,
        filing_context, structure_outline, and the interactive-variable
        registry. Returns a dict on success, None on failure (callers treat
        None as "no profile" and fall back to the freeform kickoff scan —
        never block ingest on this)."""
        body = (extracted_text or "").strip()
        if not body:
            return None
        # Seed the profiler with every literal slot we can detect
        # deterministically — from the DOCX body when available AND from the
        # plain extracted text (the only source for PDF-only templates, where
        # `_deterministic_placeholders` returns []). Order-preserving union.
        seed: List[str] = list(self._deterministic_placeholders(docx_bytes))
        _seen_seed = set(seed)
        for raw, _label, _kind in self._literal_placeholders_in_text(body):
            if raw not in _seen_seed:
                _seen_seed.add(raw)
                seed.append(raw)
        try:
            prompt = build_template_profile_prompt(
                name=name or "",
                document_type=document_type or "",
                content=body[: self._PROFILE_CONTENT_CHARS],
                deterministic_placeholders=seed,
            )
            raw = await gemini_client.generate(
                prompt,
                system_instruction=TEMPLATE_PROFILE_INSTRUCTION,
                temperature=0.1,
                max_tokens=6000,
                response_mime_type="application/json",
            )
        except Exception as e:
            logger.warning("Template profile extraction LLM call failed: {}", e)
            return None

        parsed = _parse_json_object(raw) or {}
        tone = " ".join(str(parsed.get("tone") or "").split())[:160]
        filing_context = " ".join(
            str(parsed.get("filing_context") or "").split()
        )[:800]
        raw_outline = parsed.get("structure_outline") or []
        structure_outline: List[str] = []
        if isinstance(raw_outline, list):
            for s in raw_outline:
                section = " ".join(str(s or "").split())[:120]
                if section:
                    structure_outline.append(section)
                if len(structure_outline) >= 15:
                    break
        variables = self._normalize_interactive_variables(
            parsed.get("interactive_variables")
        )
        # Safety net: guarantee every literal fill-in slot in the body reaches
        # the registry even if the profiler LLM missed it, so the kickoff asks
        # for it rather than shipping a literal hole (e.g. `<Client Address>`).
        variables = self._ensure_placeholder_variables(variables, body)
        # Optional "AI Suggested Fields" — extra field NAMES the lawyer can
        # one-click add; de-duped against the registry labels, capped.
        quick_add: List[str] = []
        existing_labels = {
            (v.get("label") or "").strip().lower() for v in variables
        }
        raw_quick = parsed.get("quick_add") or []
        if isinstance(raw_quick, list):
            seen_q: set = set()
            for q in raw_quick:
                name = " ".join(str(q or "").split())[:60]
                key = name.lower()
                if name and key not in existing_labels and key not in seen_q:
                    seen_q.add(key)
                    quick_add.append(name)
                if len(quick_add) >= 8:
                    break
        if not (tone or filing_context or structure_outline or variables):
            return None
        return {
            "tone": tone,
            "filing_context": filing_context,
            "structure_outline": structure_outline,
            "interactive_variables": variables,
            "quick_add": quick_add,
            "profile_schema_version": PROFILE_SCHEMA_VERSION,
        }

    # ------------------------------------------------------------------
    # 2b) Suggested-draft → lawyer's-library template matching
    # ------------------------------------------------------------------

    # Legally-meaningful tokens. Overlap on these counts toward a match;
    # everything else (stop words, dates, numbers) is ignored. Keep the list
    # focused on Indian-legal document-type signals — these reliably appear
    # in both AI-generated suggestion titles and lawyer-named template files.
    _MATCH_ANCHOR_TOKENS = frozenset(
        {
            # Document-type tokens (high discrimination — name a specific kind
            # of pleading / instrument).
            "bail", "anticipatory", "regular", "interim",
            "divorce", "maintenance", "matrimonial", "dowry",
            "domestic", "violence", "restitution", "custody",
            # Pleading types.
            "petition", "plaint", "writ", "appeal", "revision", "rejoinder",
            "synopsis", "argument", "arguments",
            # Notice / correspondence types.
            "notice", "reply", "demand", "recovery", "termination",
            # Instruments.
            "affidavit", "undertaking", "vakalatnama", "vakalatname",
            "mou", "agreement", "deed", "letterhead",
            # Criminal-process tokens.
            "complaint", "fir", "police",
            "cheque", "bounce", "138", "ndps", "narcotic", "psychotropic",
            # Regulatory / consumer.
            "rti", "consumer", "deficiency",
            # Procedural tokens.
            "miscellaneous", "arbitration",
            "summary", "interlocutory", "stay", "injunction",
            # BNS / BNSS / BSA abbreviations (specific enough to keep).
            "bns", "bnss", "bsa",
            # NOTE: generic single-word tokens like "application", "section",
            # "act", "legal", "service", "information", "statement", "letter",
            # "it" are deliberately NOT here — they appear in nearly every
            # Indian legal document body, so once we score on content (not
            # just names), they would generate noise that drowns out the
            # signal from discriminating tokens. The multi-word phrases below
            # still catch combinations like "bail application", "legal
            # notice", "written statement", "section 138" etc.
        }
    )

    # Multi-word phrases that, if present in BOTH the suggestion text AND a
    # template name, are strong evidence of a match even when single-token
    # overlap is weak.
    _MATCH_ANCHOR_PHRASES = (
        "bail application",
        "anticipatory bail",
        "legal notice",
        "reply notice",
        "section 138",
        "cheque bounce",
        "consumer complaint",
        "divorce petition",
        "domestic violence",
        "rti application",
        "demand notice",
        "recovery notice",
        "criminal complaint",
        "police complaint",
        "written statement",
        "miscellaneous application",
        "anticipatory bail application",
    )

    # Common English stop words to drop from token scoring.
    _MATCH_STOP_WORDS = frozenset(
        {
            "a", "an", "the", "of", "in", "on", "at", "for", "to", "by",
            "and", "or", "with", "without", "under", "before", "this",
            "that", "these", "those", "is", "are", "was", "were", "be",
            "as", "from", "into", "upon", "no", "any", "all", "such",
        }
    )

    @classmethod
    def _normalise_for_match(cls, text: str) -> str:
        """Lowercase, replace any non-letter/digit with whitespace, collapse runs.

        IMPORTANT: explicitly include "_", "-", "." in the strip set so that
        filename-style template names like "General_Bail_Application_Template_India"
        tokenise into individual words. The previous regex used ``[^\\w\\s]``,
        which preserves underscores (``\\w`` matches ``[A-Za-z0-9_]``) — that
        kept multi-word names as a single token and silently broke matching
        for every underscore- or dash-named template.
        """
        if not text:
            return ""
        # Replace anything that isn't an ASCII letter, digit, or whitespace
        # with a space. This catches "_", "-", ".", "'", etc.
        cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", text).lower()
        # Drop standalone numbers (years / section numbers) — they create
        # spurious matches across unrelated documents.
        cleaned = re.sub(r"\b\d+\b", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return cleaned

    @classmethod
    def _anchor_tokens(cls, text: str) -> set:
        """Tokens from `text` that intersect with the anchor vocabulary."""
        toks = [
            t for t in cls._normalise_for_match(text).split()
            if t and t not in cls._MATCH_STOP_WORDS
        ]
        return {t for t in toks if t in cls._MATCH_ANCHOR_TOKENS}

    @classmethod
    def _anchor_phrases_in(cls, text: str) -> set:
        """Anchor phrases present (substring) in normalised text."""
        n = " " + cls._normalise_for_match(text) + " "
        out = set()
        for phrase in cls._MATCH_ANCHOR_PHRASES:
            if f" {phrase} " in n:
                out.add(phrase)
        return out

    @staticmethod
    def _dedupe_template_entries(
        ready: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Collapse duplicate template entries — both backend-pushed
        duplicate ids AND the same document re-uploaded under a
        different filename.

        Dedupe key, in priority order:
          1. ``file_hash`` — identical bytes are an unambiguous duplicate
             regardless of name.
          2. Hash of the full normalised ``extracted_text`` — catches the
             same document saved under two names (e.g. "123.docx" and
             "General_Bail_Application_Template_India.docx" are the same
             bail template). Only applied when the body is substantial
             (>= 100 chars) so two short/empty stubs don't collide.
          3. Fallback: the template_id itself (never collapse — too
             little signal to be safe).

        When two entries collapse, the survivor is chosen for the BEST
        future match quality, not arbitrarily: the entry with the more
        informative name wins (more non-numeric word characters after
        normalisation — so "General Bail Application Template India"
        beats "123"), because the surviving name feeds anchor-token
        scoring on later turns. Ties break to the most-recently-ingested
        entry. Order is otherwise preserved so scoring stays stable.
        """
        if len(ready) <= 1:
            return ready

        def _key(entry: Dict[str, Any]) -> Any:
            data = entry.get("payload") or {}
            fhash = (data.get("file_hash") or "").strip()
            if fhash:
                return ("hash", fhash)
            body = (data.get("extracted_text") or "").strip()
            if len(body) >= 100:
                normalized = re.sub(r"\s+", " ", body).lower()
                digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()
                return ("content", digest)
            # Too little signal to dedupe safely — keep unique.
            return ("unique", entry.get("templateId") or id(entry))

        def _name_informativeness(entry: Dict[str, Any]) -> int:
            # Count alphabetic word characters after normalisation
            # (numbers are dropped by _normalise_for_match), so a junk
            # name like "123" scores 0 and a descriptive name scores high.
            return len(DraftingAgent._normalise_for_match(entry.get("name") or ""))

        def _is_better_survivor(
            candidate: Dict[str, Any], current: Dict[str, Any]
        ) -> bool:
            cand_info = _name_informativeness(candidate)
            cur_info = _name_informativeness(current)
            if cand_info != cur_info:
                return cand_info > cur_info
            cand_ts = (candidate.get("payload") or {}).get("ingested_at") or ""
            cur_ts = (current.get("payload") or {}).get("ingested_at") or ""
            return cand_ts > cur_ts

        deduped: Dict[Any, Dict[str, Any]] = {}
        order: List[Any] = []
        for entry in ready:
            key = _key(entry)
            existing = deduped.get(key)
            if existing is None:
                deduped[key] = entry
                order.append(key)
                continue
            if _is_better_survivor(entry, existing):
                deduped[key] = entry

        result = [deduped[k] for k in order]
        if len(result) < len(ready):
            logger.info(
                "Template matcher deduped {}  {} entries "
                "(collapsed {} duplicate/same-content template(s))",
                len(ready),
                len(result),
                len(ready) - len(result),
            )
        return result

    async def _find_matching_template_for_suggestion(
        self,
        *,
        user_id: str,
        suggestion_title: str,
        suggestion_description: str,
        fallback_text: str = "",
    ) -> Tuple[Optional[Dict[str, Any]], int, List[Dict[str, Any]]]:
        """Pick a template from the lawyer's library that matches a clicked
        suggestion. Returns ``(payload, ready_library_size, candidates)``.

        ``candidates`` is the full set of matching library entries (same
        document type, or the single anchor winner) for the "matched drafts"
        modal; kickoff callers that only need the primary can ignore it.

        Match strategy (in order):
          1. **Type-first**: classify the suggestion into a canonical
             document type (e.g. "Legal Notice") and filter the library to
             templates carrying the same `document_type`. If the candidate
             set is unique, return it deterministically; if multiple share
             the type, run an LLM tiebreaker on that filtered shortlist.
          2. **Anchor-overlap fallback**: if type-first found nothing
             (suggestion classified as "Other", or no template shares the
             type), fall through to the legacy anchor-token / anchor-phrase
             overlap path so this change is backward-compatible with
             previously-ingested template caches that lack `document_type`.

        Lazy backfill: when a template payload is missing `document_type`,
        we classify it on the fly (in parallel with siblings) and persist
        the result so subsequent clicks are fast.

        `fallback_text` is folded into the suggestion blob so the matcher
        can still find a template when BE has not yet shipped the
        suggestion fields on `user_message_request` — the kickoff message
        body is passed in as a fallback signal.

        The second tuple element (ready library size — templates with
        usable extracted text) lets the kickoff path decide whether to
        surface a "no close template found" note to the lawyer.
        """
        from app.langgraph.template_match_graph import run_template_match

        return await run_template_match(
            self,
            user_id=user_id,
            suggestion_title=suggestion_title,
            suggestion_description=suggestion_description,
            fallback_text=fallback_text,
        )

    # ------------------------------------------------------------------
    # Template-match graph phases — orchestrated by `template_match_graph`
    # (gather → understand → decide). Kept as methods on the agent so the
    # graph nodes reuse the existing classifier / type-select / anchor /
    # LLM-tiebreak helpers; the graph adds the parallel "deep-agent"
    # understanding step and the conditional skip when the library is empty.
    # ------------------------------------------------------------------

    async def _tm_gather(
        self, *, user_id: str, suggestion_text: str
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Phase 1 — list the lawyer's templates from the in-memory store,
        keep the ready (text-bearing) ones, project scoring fields, and
        dedupe phantom duplicates. Returns ``(ready, ready_size)``."""
        try:
            from app.langgraph.template_store import template_store

            entries = await template_store.list_for_user(user_id=user_id)
        except Exception as e:
            logger.warning("Template matcher: template_store.list_for_user failed: {}", e)
            return [], 0
        library_size = len(entries) if entries else 0
        logger.info(
            "Template matcher invoked (user={}, library_size={}, suggestion_text={!r})",
            user_id[:12],
            library_size,
            suggestion_text[:160],
        )
        if not entries:
            return [], 0  # Empty library — fast-out, no LLM call.

        # Filter to ready, text-bearing templates and project the bits we
        # need for scoring. The **match blob** combines the template name
        # (+ history) with the first ~1500 chars of the extracted body —
        # opening lines are where document-type signal is densest (court
        # headers, party blocks, "BAIL APPLICATION", "MOST RESPECTFULLY
        # SHOWETH"), so this works even when filenames are uninformative
        # like `document.docx` or `Format_A.pdf`.
        ready: List[Dict[str, Any]] = []
        for ent in entries:
            # template_store.list_for_user returns payloads directly (not
            # {scope_id, data} wrappers), so each entry IS the payload.
            data = ent if isinstance(ent, dict) else None
            if not isinstance(data, dict):
                continue
            if (data.get("extraction_status") or "").lower() != "ready":
                continue
            extracted = (data.get("extracted_text") or "").strip()
            if not extracted:
                continue
            tid = (data.get("template_id") or "").strip()
            if not tid:
                continue
            name = (data.get("name") or "").strip()
            history = [str(x).strip() for x in (data.get("name_history") or []) if x]
            # Use a generous window so both the classifier (lazy backfill
            # of un-classified templates) and the anchor-overlap fallback
            # have enough body text to pick up document-type markers that
            # appear after court headers / addressee blocks. The LLM
            # tiebreaker explicitly trims this down via `snippet_chars`.
            content_head = extracted[:_CLASSIFY_CONTENT_CHARS]
            match_blob = " | ".join(
                s for s in [name, *history, content_head] if s
            )
            ready.append(
                {
                    "templateId": tid,
                    "name": name,
                    "category": data.get("category") or "",
                    "purpose": (data.get("document_purpose") or "").strip(),
                    # Fuller legal purpose captured during template profiling
                    # (2-4 sentences: purpose, governing statute, addressee,
                    # filing posture). Richer than document_purpose; used to
                    # inform suggestion generation and the applicability gate.
                    "filing_context": (data.get("filing_context") or "").strip(),
                    "document_type": (data.get("document_type") or "").strip(),
                    "match_blob": match_blob,
                    "content_head": content_head,
                    "payload": data,
                }
            )

        # Dedupe defensively. The backend has been observed pushing the
        # SAME logical template under two different template_ids (e.g.
        # "23 09 11 Affidavits EG Ezy.docx" + "23 09 11 Affidavits EG
        # Ezy", and the same legal-notice name twice with sequential
        # ids). Those phantom duplicates inflate the candidate set and
        # waste an LLM tiebreaker. Collapse them here so the matcher
        # sees each real template once. NOTE: the root cause is upstream
        # — the backend should assign one template_id per upload and
        # emit `deleted` events for removed/test files; this is a
        # client-side workaround, not the real fix.
        ready = self._dedupe_template_entries(ready)
        ready_size = len(ready)
        if not ready:
            return [], 0
        return ready, ready_size

    async def _tm_understand(
        self,
        *,
        user_id: str,
        suggestion_title: str,
        suggestion_description: str,
        fallback_text: str,
        ready: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Phase 2 — the "deep agents" understanding step.

        Runs focused sub-agents in parallel via ``asyncio.gather``: one
        classifies the suggestion's intent into a canonical document type,
        the others lazily classify any candidate template missing a
        ``document_type``. Backfilled classifications are persisted to the
        in-memory store so the next click is fast. Returns the suggestion's
        classification dict (or None)."""
        from app.langgraph.template_store import template_store

        # ---- 1) Type-first match -----------------------------------------
        # Classify the suggestion in parallel with any lazy backfill of
        # un-classified templates in the library. Bound concurrent calls so
        # large libraries do not blow up the LLM quota on a single click.
        suggestion_payload = {
            "name": suggestion_title or "",
            "content_head": " ".join(
                s for s in (
                    suggestion_title,
                    suggestion_description,
                    fallback_text,
                ) if s
            )[:2000],
        }
        backfill_targets = [
            t for t in ready
            if not (t["payload"].get("document_type") or "").strip()
        ]
        classify_jobs: List[Any] = [
            self._classify_document_type(
                name=suggestion_payload["name"],
                content_head=suggestion_payload["content_head"],
                is_suggestion=True,
            )
        ]
        for t in backfill_targets:
            classify_jobs.append(
                self._classify_document_type(
                    name=t["name"],
                    content_head=t["content_head"],
                    is_suggestion=False,
                )
            )
        try:
            results = await asyncio.gather(*classify_jobs, return_exceptions=True)
        except Exception as e:
            # asyncio.gather with return_exceptions=True shouldn't normally
            # raise, but guard against unexpected runtime errors.
            logger.warning("Template matcher: classification batch raised: {}", e)
            results = [None] * len(classify_jobs)

        suggestion_class = results[0] if results else None
        if isinstance(suggestion_class, BaseException):
            suggestion_class = None
        backfill_results = results[1:] if len(results) > 1 else []

        # Persist any lazy backfill so the next click is fast.
        for t, res in zip(backfill_targets, backfill_results):
            if isinstance(res, BaseException) or not res:
                continue
            doc_type = res.get("documentType") or ""
            if not doc_type:
                continue
            updated = dict(t["payload"])
            updated["document_type"] = doc_type
            updated["document_type_aliases"] = res.get("aliases") or []
            updated["document_type_confidence"] = res.get("confidence") or ""
            updated["document_purpose"] = res.get("purpose") or ""
            updated["classified_at"] = datetime.utcnow().isoformat()
            t["payload"] = updated
            try:
                await template_store.put(
                    user_id=user_id,
                    template_id=t["templateId"],
                    payload=updated,
                )
            except Exception as e:
                logger.warning(
                    "Template matcher: lazy classification backfill put "
                    "failed (template={}): {}",
                    t["templateId"],
                    e,
                )

        # Log a one-line summary of the classification round.
        sugg_type = (
            (suggestion_class or {}).get("documentType") or ""
        ) if suggestion_class else ""
        sugg_conf = (
            (suggestion_class or {}).get("confidence") or ""
        ) if suggestion_class else ""
        logger.info(
            "Template matcher classification (suggestion_type={!r}, "
            "confidence={!r}, library_types=[{}])",
            sugg_type or "(unclassified)",
            sugg_conf or "(n/a)",
            ", ".join(
                f"{t['payload'].get('document_type') or '?'}"
                for t in ready[:10]
            ),
        )
        return suggestion_class

    async def _tm_decide(
        self,
        *,
        user_id: str,
        suggestion_title: str,
        suggestion_description: str,
        suggestion_text: str,
        ready: List[Dict[str, Any]],
        ready_size: int,
        suggestion_class: Optional[Dict[str, Any]],
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """Phase 3 — pick the matching template: type-first (with LLM
        applicability verification) then anchor-overlap fallback, with an
        LLM tiebreaker on ambiguous shortlists.

        Returns ``(chosen_payload, candidates)`` where ``chosen_payload`` is
        the primary template payload (or None when nothing applicable was
        verified) and ``candidates`` is the full set of matching ``ready``
        entries to surface in the "matched drafts" modal (the same-document-
        type group, or the single anchor winner). Each entry carries
        ``templateId`` / ``name`` / ``category`` / ``payload``."""
        sugg_type = (
            (suggestion_class or {}).get("documentType") or ""
        ) if suggestion_class else ""

        type_match_payload = self._select_by_type(
            ready=ready,
            suggestion_class=suggestion_class,
        )
        if type_match_payload:
            # Every template sharing the suggestion's document type is a
            # candidate for the "matched drafts" modal — we surface them ALL
            # (scored later, sorted by % match), not just one winner. The LLM
            # still picks a `chosen` primary for the badge / kickoff pre-match;
            # when it declines, the primary is set from the top-scored draft.
            candidates = list(type_match_payload)
            if len(type_match_payload) == 1:
                # A shared document_type is NOT sufficient proof of a match —
                # the type buckets are coarse. Verify applicability so the
                # primary badge is honest; the draft still appears in the
                # modal regardless, carrying its own (possibly low) score.
                verified = await self._llm_tiebreak_template(
                    user_id=user_id,
                    suggestion_title=suggestion_title,
                    suggestion_description=suggestion_description,
                    candidates=type_match_payload,
                    snippet_chars=1500,
                    mode_label="type-verify",
                )
                chosen = verified["payload"] if verified is not None else None
            else:
                # Multiple templates share the type — tiebreak for the primary.
                tb = await self._llm_tiebreak_template(
                    user_id=user_id,
                    suggestion_title=suggestion_title,
                    suggestion_description=suggestion_description,
                    candidates=type_match_payload,
                    snippet_chars=1500,
                    mode_label="type-tiebreak",
                )
                chosen = tb["payload"] if tb is not None else None
            return chosen, candidates

        # ---- 2) Anchor-overlap fallback (no same-type template) ----------
        suggestion_anchors = self._anchor_tokens(suggestion_text)
        suggestion_phrases = self._anchor_phrases_in(suggestion_text)

        scored: List[Tuple[Dict[str, Any], int, int]] = []
        for t in ready:
            tpl_anchors = self._anchor_tokens(t["match_blob"])
            tpl_phrases = self._anchor_phrases_in(t["match_blob"])
            token_overlap = len(suggestion_anchors & tpl_anchors)
            phrase_overlap = len(suggestion_phrases & tpl_phrases)
            scored.append((t, token_overlap, phrase_overlap))

        # Sort by phrase overlap then token overlap, both descending.
        scored.sort(key=lambda r: (r[2], r[1]), reverse=True)

        logger.info(
            "Template matcher anchor-fallback candidates (ready={}, "
            "suggestion_anchors={}, suggestion_phrases={}):",
            ready_size,
            sorted(suggestion_anchors),
            sorted(suggestion_phrases),
        )
        for entry, tok, phr in scored[:10]:
            logger.info(
                "  template={} name={!r} token_overlap={} phrase_overlap={}",
                entry["templateId"],
                (entry.get("name") or "")[:80],
                tok,
                phr,
            )

        with_signal = [(t, tok, phr) for t, tok, phr in scored if (tok + phr) > 0]
        if not with_signal:
            logger.warning(
                "Drafting suggestion matcher: no template selected from "
                "non-empty library (size={}, suggestion_type={!r}) — "
                "falling back to AI generation",
                ready_size,
                sugg_type or "(unclassified)",
            )
            return None, []

        if len(with_signal) == 1:
            entry, tok, phr = with_signal[0]
            # A single weak anchor overlap (e.g. just "application" or a
            # shared section number) is not proof the template fits.
            # Verify applicability with the LLM; reject → no match so the
            # draft is produced from scratch rather than forced into an
            # unrelated template.
            verified = await self._llm_tiebreak_template(
                user_id=user_id,
                suggestion_title=suggestion_title,
                suggestion_description=suggestion_description,
                candidates=[entry],
                snippet_chars=1500,
                mode_label="anchor-verify",
            )
            if verified is not None:
                logger.info(
                    "Drafting suggestion matched to template (user={}, "
                    "template={}, mode=anchor-verify, phrase_overlap={}, "
                    "token_overlap={})",
                    user_id[:12],
                    verified["templateId"],
                    phr,
                    tok,
                )
                # Anchor matches are single-document by nature (different types
                # share only stray tokens) — the modal lists just this one.
                return verified["payload"], [verified]
            logger.warning(
                "Drafting suggestion matcher: single anchor candidate "
                "(template={}, tok={}, phr={}) failed LLM applicability "
                "check — falling back to AI generation",
                entry["templateId"],
                tok,
                phr,
            )
            return None, []

        # Multiple candidates with anchor signal — tiebreak via LLM.
        anchor_candidates = [t for t, _tok, _phr in with_signal]
        chosen = await self._llm_tiebreak_template(
            user_id=user_id,
            suggestion_title=suggestion_title,
            suggestion_description=suggestion_description,
            candidates=anchor_candidates,
            snippet_chars=1500,
            mode_label="anchor-tiebreak",
        )
        if chosen is None:
            logger.warning(
                "Drafting suggestion matcher: LLM tiebreaker returned no "
                "match from {} anchor-overlapping candidate(s); falling "
                "back to AI generation",
                len(anchor_candidates),
            )
            return None, []
        # Anchor candidates may be of mixed document types; surface only the
        # chosen one so the modal never mixes unrelated draft types.
        return chosen["payload"], [chosen]

    def _select_by_type(
        self,
        *,
        ready: List[Dict[str, Any]],
        suggestion_class: Optional[Dict[str, Any]],
    ) -> Optional[List[Dict[str, Any]]]:
        """Filter `ready` templates to those whose `document_type` matches
        the suggestion's classification. Returns the matched list (possibly
        size 1) or None when type-first matching does not apply (suggestion
        unclassified, classified as "Other", or no template carries the
        same type)."""
        if not suggestion_class:
            return None
        sugg_type = (suggestion_class.get("documentType") or "").strip()
        if not sugg_type or sugg_type.lower() == "other":
            return None
        # Aliases the model returned for the suggestion give us extra
        # vocabulary to match against template aliases (lawyer phrasings
        # captured at template-ingest time).
        sugg_aliases = {
            str(a).strip().lower()
            for a in (suggestion_class.get("aliases") or [])
            if str(a).strip()
        }
        sugg_type_lower = sugg_type.lower()
        matched: List[Dict[str, Any]] = []
        for t in ready:
            tpl_type = (t["payload"].get("document_type") or "").strip().lower()
            if not tpl_type:
                continue
            if tpl_type == sugg_type_lower:
                matched.append(t)
                continue
            tpl_aliases = {
                str(a).strip().lower()
                for a in (t["payload"].get("document_type_aliases") or [])
                if str(a).strip()
            }
            if sugg_aliases and (sugg_aliases & {tpl_type, *tpl_aliases}):
                matched.append(t)
                continue
            if sugg_type_lower in tpl_aliases:
                matched.append(t)
        return matched or None

    async def _llm_tiebreak_template(
        self,
        *,
        user_id: str,
        suggestion_title: str,
        suggestion_description: str,
        candidates: List[Dict[str, Any]],
        snippet_chars: int,
        mode_label: str,
    ) -> Optional[Dict[str, Any]]:
        """Send a candidate shortlist to the LLM tiebreaker and return the
        chosen candidate (or None if the LLM declined / returned an unknown
        id). Honours only ids that appear in `candidates`.
        """
        if not candidates:
            return None
        shortlist: List[Dict[str, Any]] = []
        for entry in candidates[:15]:
            shortlist.append(
                {
                    "templateId": entry["templateId"],
                    "name": entry["name"],
                    "category": entry["category"],
                    # Stored at ingest: a one-line "what this template is for".
                    # Gives the LLM an explicit purpose signal beyond the raw
                    # body excerpt so applicability judgments are sharper.
                    "purpose": entry.get("purpose") or "",
                    "contentSnippet": (entry.get("content_head") or "")[:snippet_chars],
                }
            )
        prompt = build_template_match_prompt(
            suggestion_title=suggestion_title,
            suggestion_description=suggestion_description,
            templates=shortlist,
        )
        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=TEMPLATE_MATCH_INSTRUCTION,
                temperature=0.1,
                max_tokens=12000,
                response_mime_type="application/json",
            )
        except Exception as e:
            logger.warning(
                "Template matcher LLM tiebreaker failed (mode={}): {}",
                mode_label,
                e,
            )
            return None
        parsed = _parse_json_object(raw) or {}
        chosen_id = (parsed.get("templateId") or "").strip()
        if not chosen_id or chosen_id.lower() == "null":
            logger.info(
                "Template matcher LLM returned no match (mode={}, reason={!r})",
                mode_label,
                (parsed.get("reason") or "")[:120],
            )
            return None
        chosen = next(
            (c for c in candidates if c["templateId"] == chosen_id), None
        )
        if chosen is None:
            logger.warning(
                "Template matcher LLM returned unknown templateId={!r} "
                "(mode={}) — ignoring",
                chosen_id,
                mode_label,
            )
            return None
        logger.info(
            "Drafting suggestion matched to template (user={}, template={}, "
            "mode={}, reason={!r})",
            user_id[:12],
            chosen_id,
            mode_label,
            (parsed.get("reason") or "")[:120],
        )
        return chosen

    # ------------------------------------------------------------------
    # 3) Multi-turn drafting conversation
    # ------------------------------------------------------------------

    async def handle_turn(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        request_fields: Dict[str, Any],
        conversation_history: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Drive one turn of the drafting conversation (see :meth:`_handle_turn`).

        The turn runs under a fresh template version-pin table, so a draft
        started from a global template keeps reading the version it began on.
        """
        base_token = _TURN_REVISION_BASE.set(None)
        pending_token = _TURN_PENDING_BASE.set(None)
        advocates_token = _TURN_ADVOCATES.set(None)
        token = _TURN_FORMAT_LAYOUT.set(None)
        try:
            with version_pins():
                return await self._handle_turn(
                    user_message=user_message,
                    case_context=case_context,
                    request_fields=request_fields,
                    conversation_history=conversation_history,
                )
        finally:
            _TURN_FORMAT_LAYOUT.reset(token)
            # SIM-237: the advocates never outlive the turn (stop, error or not).
            _TURN_ADVOCATES.reset(advocates_token)
            _TURN_PENDING_BASE.reset(pending_token)
            _TURN_REVISION_BASE.reset(base_token)

    async def _handle_turn(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        request_fields: Dict[str, Any],
        conversation_history: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Drive one turn of the drafting conversation.

        Returns a dict with:
            content:        conversational reply (markdown / plain text)
            draftStatus:    analyzing | gathering_info | ready | revising
            openQuestions:  list of {id, label} (possibly empty)
            draftDocument:  None or {title, format, content, version, ...}
            session_state:  updated session state to persist
        """
        actionable_id = (request_fields.get("actionableId") or "").strip()
        user_id = (request_fields.get("userId") or "").strip()
        workspace_id = (request_fields.get("workspaceId") or "").strip()
        source = (request_fields.get("source") or "").strip()
        if source and source not in _VALID_SOURCES:
            source = ""

        # ----- 3a. Load or initialize the session state -----
        session_state = await self._load_session_state(
            workspace_id=workspace_id, actionable_id=actionable_id
        )

        # SIM-237: this turn's advocates (validated, turn-local). From here on
        # the lawyer's message and the replayed history reach every prompt
        # masked; the raw message is kept only to read an advocate pick.
        turn_advocates = self._begin_turn_advocates(request_fields, session_state)
        _TURN_ADVOCATES.set(turn_advocates)
        if turn_advocates is not None and turn_advocates.ctx is not None:
            turn_advocates.answer_text = user_message or ""
            user_message = _mask_turn(user_message or "") or ""
            conversation_history = [
                {**h, "content": _mask_turn(h.get("content"))}
                if isinstance(h, dict) and isinstance(h.get("content"), str)
                else h
                for h in (conversation_history or [])
            ]

        # SIM-217: the chosen format rides on every drafting message (top
        # level or inside draftOrigin). A turn that omits it keeps the
        # session's, so revisions, translations and finalize stay formatted.
        incoming_format = _incoming_format_layout(request_fields)
        stored_format = (session_state or {}).get("format_layout")
        _TURN_FORMAT_LAYOUT.set(
            incoming_format
            or (stored_format if isinstance(stored_format, dict) else None)
        )

        # A global template is read at the version the draft started from: the
        # request's own when it names a template, else the session's.
        if (request_fields.get("templateId") or "").strip():
            pin_template_version(
                request_fields.get("templateId"), request_fields.get("templateVersion")
            )
        else:
            # A draft never saved has no session (None): a blank draft's first
            # message, and every retry after it, crashed here (SIM-191).
            pin_template_version(
                (session_state or {}).get("template_id"),
                (session_state or {}).get("template_version"),
            )

        # SIM-219: the backend sends its latest stored .docx of the draft
        # (with the lawyer's own editor changes). Revise THAT, not our copy.
        # Checked before any model call: a refusal returns here, unsaved.
        # With `latestVersion` the base is required (`baseRequired`): no link,
        # a failed link or the backend's own open-changes flag refuses the
        # turn; the AI's copy is never used instead.
        draft_id = (request_fields.get("draftId") or "").strip() or None
        base_url = (request_fields.get("baseDocumentUrl") or "").strip()
        base_version = request_fields.get("baseVersion")
        adopted_base_chars: Optional[int] = None
        if base_url or request_fields.get("baseRequired"):
            refusal, session_state, adopted_base_chars = await self._adopt_revision_base(
                base_url=base_url,
                base_version=base_version,
                session_state=session_state,
                open_changes_flag=bool(request_fields.get("baseOpenChanges")),
                expected_sha256=request_fields.get("baseSha256"),
            )
            if refusal is not None:
                return refusal

        # Greeting fast-path — runs BEFORE any drafting-state branch.
        # A bare "hi" / "hello" / "good morning" must always route to
        # chat, regardless of session state, `source` signals, or
        # workspace case context. The frontend has been observed
        # auto-sending `source="blank"` whenever the drafting panel
        # opens; without this guard a greeting would silently fire a
        # full kickoff and the model would auto-infer a document type
        # from case context (e.g. an NDPS-bail case would always
        # produce a Bail Application scoping prompt for "hi"). The
        # only exception is when the lawyer explicitly clicked a
        # template or a suggested draft — `templateId` /
        # `suggestedDraftId` is unambiguous drafting intent and is
        # honoured even if the typed message looks like a greeting.
        has_explicit_template = bool(
            request_fields.get("templateId")
            or request_fields.get("suggestedDraftId")
        )
        # Read the menu (if any) the assistant offered on the previous
        # turn. When set, short user replies are interpreted against this
        # menu BEFORE generic ack / classifier paths run — this is the
        # fix for the "yes / no / bare-doc-name after a menu" loop where
        # the post-draft-ack fast-path was eating context-sensitive
        # replies and emitting "Glad the draft looks good".
        last_offered_options: List[str] = list(
            (session_state or {}).get("last_offered_options") or []
        )

        if self._is_greeting(user_message) and not has_explicit_template:
            # Greeting clears any pending menu — a "hi" is not an
            # option-pick.
            (session_state or {}).pop("last_offered_options", None)
            session_state = await self._handle_chat_question(
                user_message=user_message,
                case_context=case_context,
                session_state=session_state or {},
                conversation_history=conversation_history,
            )
        else:
            # Explicit-action kickoff is triggered by an unambiguous signal:
            # a template upload (`templateId`) or a suggested-draft click
            # (`suggestedDraftId`). `source="blank"` alone is too weak.
            # Also re-kick when the incoming id differs from the session's
            # current draft — handles clicking a different card after a
            # previous draft was already rendered for the same actionable_id.
            _incoming_suggestion = (
                request_fields.get("suggestedDraftId") or ""
            ).strip()
            _incoming_template = (
                request_fields.get("templateId") or ""
            ).strip()
            _session_suggestion = (session_state or {}).get(
                "suggested_draft_id"
            ) or ""
            _session_template = (session_state or {}).get("template_id") or ""
            # The frontend re-sends the thread's templateId on every message.
            # A template the lawyer set aside (incompatible-template option
            # a/b/c) is therefore not a new pick: re-kicking on it re-flagged
            # the same template and re-asked a/b/c on every reply.
            _set_aside_template = (session_state or {}).get("set_aside_template_id") or ""
            _session_id_changed = (
                _incoming_suggestion
                and _incoming_suggestion != _session_suggestion
            ) or (
                _incoming_template
                and _incoming_template != _session_template
                and _incoming_template != _set_aside_template
            )
            explicit_kickoff = has_explicit_template and (
                not session_state or _session_id_changed
            )

            if explicit_kickoff:
                session_state = await self._handle_kickoff(
                    user_message=user_message,
                    case_context=case_context,
                    request_fields=request_fields,
                )
            elif (session_state or {}).get("awaiting_template_choice"):
                # The matched template was deleted; we offered (use similar /
                # upload / draft from case file) and are now routing the
                # lawyer's choice. Explicit branch so the generic intent
                # classifier never overrides it.
                session_state = await self._handle_template_choice_reply(
                    user_message=user_message,
                    case_context=case_context,
                    session_state=session_state or {},
                    request_fields=request_fields,
                    conversation_history=conversation_history,
                )
            elif (session_state or {}).get("incompatible"):
                # Incompatible-template flow — _handle_followup routes to
                # _handle_incompatible_reply at its top, where the
                # deterministic option-letter pre-check runs first and the
                # LLM intent classifier is the backstop. Keeping this
                # branch explicit so the generic intent classifier below
                # never overrides the incompatibility flow.
                session_state = await self._handle_followup(
                    user_message=user_message,
                    case_context=case_context,
                    session_state=session_state or {},
                    request_fields=request_fields,
                    conversation_history=conversation_history,
                )
            elif (session_state or {}).get("draft_status") == "gathering_info":
                # Strict gathering_info short-circuit: route the turn
                # directly to `_handle_followup`, bypassing the LLM
                # intent classifier entirely. The classifier was
                # observed mis-classifying structured scoping-answer
                # replies as `chat_question` (because of formal text
                # style), which then routed to `_handle_chat_question`
                # and emitted a misleading "I have everything I need
                # to finalize" reply without ever rendering the draft.
                # In this state the followup handler is the single
                # source of truth: it maps answers, renders when slots
                # are filled, honours the render-now ack shortcut, and
                # otherwise re-emits the structured remaining questions.
                session_state = await self._handle_followup(
                    user_message=user_message,
                    case_context=case_context,
                    session_state=session_state or {},
                    request_fields=request_fields,
                    conversation_history=conversation_history,
                )
            elif (
                (session_state or {}).get("draft_status") == "ready"
                and (session_state or {}).get("last_draft_markdown")
                and self._is_finalize_request(user_message)
            ):
                # Finalize fast-path — "Generate Final Draft" / "export
                # draft" / "finalise the draft". Re-renders the cached
                # markdown into a fresh DOCX, uploads, and returns a new
                # signed URL. No Gemini round-trip, no follow-up menu.
                session_state = await self._handle_finalize_export(
                    case_context=case_context,
                    session_state=session_state or {},
                    request_fields=request_fields,
                )
            elif last_offered_options and (
                _picked := self._match_offered_option(
                    user_message, last_offered_options
                )
            ):
                # Option-pick fast-path: the lawyer's reply names (or
                # numerically references) one of the documents the
                # assistant just offered. Treat as a fresh kickoff for
                # that document type and clear the menu.
                logger.info(
                    "Drafting menu pick: '{}'  '{}'",
                    chars(user_message),
                    _picked,
                )
                (session_state or {}).pop("last_offered_options", None)
                session_state = (session_state or {})
                session_state["draft_title"] = _picked
                session_state["source"] = "blank"
                # Reset draft-in-progress fields so the new kickoff
                # scoping does not inherit slots from the previous draft.
                for stale_key in (
                    "open_questions",
                    "gathered_facts",
                    "incompatible",
                    "_draft_just_delivered",
                    "unproductive_question_turns",
                ):
                    session_state.pop(stale_key, None)
                session_state["draft_status"] = "analyzing"
                session_state = await self._handle_kickoff(
                    user_message=f"Draft a {_picked}",
                    case_context=case_context,
                    request_fields={
                        **(request_fields or {}),
                        "source": "blank",
                        "suggestionTitle": _picked,
                    },
                )
            elif last_offered_options and self._is_pure_affirmation(user_message):
                # Ambiguous "yes" / "ok" with a pending menu — the lawyer
                # didn't say which one. Ask explicitly instead of
                # auto-picking or falling into the canned ack.
                opts_listing = "\n".join(
                    f"{i + 1}. **{opt}**"
                    for i, opt in enumerate(last_offered_options[:6])
                )
                session_state["last_assistant_message"] = (
                    "Which of these would you like me to draft? Reply "
                    "with the document name or the number:\n\n"
                    + opts_listing
                )
                # Keep last_offered_options set so the next-turn pick can
                # still resolve. open_questions stays as-is.
            elif last_offered_options and self._is_pure_negation(user_message):
                # "no" / "no thanks" to the menu — clear the offer and
                # route to chat for alternatives. The chat handler will
                # see the negation and either propose different options
                # or stay quiet, depending on context.
                (session_state or {}).pop("last_offered_options", None)
                session_state = await self._handle_chat_question(
                    user_message=user_message,
                    case_context=case_context,
                    session_state=session_state or {},
                    conversation_history=conversation_history,
                )
            else:
                # ---- LLM router (single Gemini call) ----
                # All remaining turns flow through one router decision so
                # the model — not phrase-based heuristics — picks the
                # next action. The router emits the assistant reply
                # inline for chat-shaped actions, or supplies structured
                # params for handler-shaped actions (kickoff / revise /
                # translate). This replaces the old post-draft-ack
                # canned response, the translate fast-path, and the
                # `_dispatch_classified_turn` → `_classify_drafting_turn_intent`
                # two-step.
                #
                # Fresh sessions reach this branch with `session_state ==
                # None`. The action-dispatcher below writes directly to
                # `session_state[...]`, so we materialise a mutable dict
                # here. Existing branches above use `(session_state or {})`
                # defensively; the router path needs the same safety but
                # in dict form because handlers below mutate it.
                if session_state is None:
                    session_state = {}

                # If a menu was pending but the lawyer's reply did not
                # fit any deterministic menu-aware branch above, clear
                # it before routing so the router does not double-count.
                if last_offered_options:
                    session_state.pop("last_offered_options", None)

                decision = await self._llm_route_turn(
                    user_message=user_message,
                    case_context=case_context,
                    session_state=session_state,
                    conversation_history=conversation_history,
                )
                action = decision.get("action") or "chat_reply"
                params = decision.get("params") or {}
                assistant_message = (decision.get("assistant_message") or "").strip()

                if action == "chat_reply":
                    # Plain Q&A / fallback. Use the router-emitted reply
                    # directly — no second Gemini call. Mirror the prior
                    # `_handle_chat_question` behaviour around active
                    # draft states: when a draft is in progress, do NOT
                    # clobber draft_status / open_questions / gathered
                    # facts; only swap the assistant message.
                    safe_reply = assistant_message or (
                        "I am not sure how to respond to that. Could "
                        "you rephrase?"
                    )
                    session_state["last_assistant_message"] = safe_reply
                    prior_status = (
                        (session_state.get("draft_status") or "").strip()
                    )
                    if prior_status not in self._ACTIVE_DRAFT_STATUSES:
                        session_state["draft_status"] = "chatting"
                        session_state["open_questions"] = []

                elif action == "post_draft_ack":
                    # Lawyer acknowledged the delivered draft. No state
                    # change beyond the assistant message.
                    safe_reply = assistant_message or (
                        "Glad the draft works. Let me know any time if "
                        "you would like edits."
                    )
                    session_state["last_assistant_message"] = safe_reply
                    session_state["open_questions"] = []

                elif action == "propose_alternatives":
                    # Router has produced a numbered list of alternative
                    # documents/actions. Persist the message; the
                    # end-of-turn `_extract_offered_options` call below
                    # will pick the menu up and populate
                    # `last_offered_options` so next turn's pick / yes /
                    # no resolves correctly. Preserve active draft state.
                    safe_reply = assistant_message or (
                        "Could you tell me more about what you would "
                        "like to draft next?"
                    )
                    session_state["last_assistant_message"] = safe_reply
                    prior_status = (
                        (session_state.get("draft_status") or "").strip()
                    )
                    if prior_status not in self._ACTIVE_DRAFT_STATUSES:
                        session_state["draft_status"] = "chatting"

                elif action == "kickoff_new_draft":
                    # Router identified a new-draft request. Reset stale
                    # draft-in-progress fields so the new kickoff does
                    # not inherit slots from the previous draft, then
                    # call `_handle_kickoff` exactly the same way the
                    # deterministic option-pick branch does.
                    doc_type = (
                        params.get("document_type")
                        if isinstance(params, dict)
                        else ""
                    ) or "New Draft"
                    doc_type = str(doc_type).strip() or "New Draft"
                    session_state["draft_title"] = doc_type
                    session_state["source"] = "blank"
                    for stale_key in (
                        "open_questions",
                        "gathered_facts",
                        "incompatible",
                        "_draft_just_delivered",
                        "last_offered_options",
                        "unproductive_question_turns",
                    ):
                        session_state.pop(stale_key, None)
                    session_state["draft_status"] = "analyzing"
                    session_state = await self._handle_kickoff(
                        user_message=f"Draft a {doc_type}",
                        case_context=case_context,
                        request_fields={
                            **(request_fields or {}),
                            "source": "blank",
                            "suggestionTitle": doc_type,
                        },
                    )

                elif action == "revise_draft":
                    # Router identified an edit-to-existing-draft
                    # request. Route to the same render-with-revision
                    # path the old classifier used.
                    revision_instruction = (
                        params.get("revision_instruction")
                        if isinstance(params, dict)
                        else None
                    )
                    revision_instruction = (
                        revision_instruction or user_message or ""
                    ).strip()
                    if not (session_state or {}).get("last_draft_markdown"):
                        # No draft yet — degrade to chat instead of
                        # mis-routing a revision against an empty draft.
                        session_state["last_assistant_message"] = (
                            "I do not yet have a draft to revise. Tell "
                            "me which document you would like me to "
                            "draft and I will get started."
                        )
                        prior_status = (
                            (session_state.get("draft_status") or "").strip()
                        )
                        if prior_status not in self._ACTIVE_DRAFT_STATUSES:
                            session_state["draft_status"] = "chatting"
                    else:
                        # SIM-237: "add the advocate" after a skipped pick.
                        revision_instruction = await self._apply_revision_advocate_pick(
                            user_message or "", revision_instruction
                        )
                        session_state = await self._render_and_attach(
                            case_context=case_context,
                            session_state=session_state or {},
                            lawyer_instructions=None,
                            mode_override="revision",
                            revision_instruction=revision_instruction,
                        )

                elif action == "translate_draft":
                    # Router identified a translation request. Pull the
                    # target language from params with a Hindi default
                    # so the handler always has something to work with.
                    target_language = (
                        params.get("target_language")
                        if isinstance(params, dict)
                        else None
                    )
                    target_language = (
                        str(target_language or "Hindi").strip() or "Hindi"
                    )
                    if not (session_state or {}).get("last_draft_markdown"):
                        session_state["last_assistant_message"] = (
                            "I do not yet have a draft to translate. "
                            "Tell me which document you would like me "
                            "to draft and I will get started."
                        )
                        prior_status = (
                            (session_state.get("draft_status") or "").strip()
                        )
                        if prior_status not in self._ACTIVE_DRAFT_STATUSES:
                            session_state["draft_status"] = "chatting"
                    else:
                        session_state = await self._handle_translate_draft(
                            target_language=target_language,
                            case_context=case_context,
                            session_state=session_state or {},
                        )

                else:
                    # Should be unreachable — router action vocab is
                    # validated inside `_llm_route_turn`. Defensive
                    # fallback to chat with the router's message.
                    safe_reply = assistant_message or (
                        "I am not sure how to respond to that. Could "
                        "you rephrase?"
                    )
                    session_state["last_assistant_message"] = safe_reply

        # Consume the per-turn delivery flag so it does NOT persist into the
        # next turn (BE only wants isDraft=true on the actual delivery turn).
        is_draft_delivery = bool(session_state.pop("_draft_just_delivered", False))

        # SIM-237: no token is ever stored; the pick and the asked flag carry
        # over even when a kickoff rebuilt the session; one summary line.
        self._finish_turn_advocates(
            session_state, turn_advocates, delivered=is_draft_delivery
        )

        # Pick up any numbered menu the assistant just emitted so the
        # NEXT turn can interpret short replies in context. We always
        # refresh this field from the new assistant message — when the
        # message has no menu, the value is cleared. Skipping this on
        # delivery turns is intentional: a delivered draft also ends
        # with markdown that may contain incidental numbered lists, but
        # those are part of the draft itself, not a menu of options the
        # lawyer is being asked to choose from.
        if not is_draft_delivery:
            new_assistant_msg = session_state.get("last_assistant_message") or ""
            extracted = self._extract_offered_options(new_assistant_msg)
            if extracted:
                session_state["last_offered_options"] = extracted
            else:
                session_state.pop("last_offered_options", None)
        else:
            # On a delivery turn, do not let a numbered list inside the
            # draft body be mistaken for an offered menu. Clear any stale
            # value so the next turn starts clean.
            session_state.pop("last_offered_options", None)

        # SIM-217: keep the latest format (without its short-lived image
        # links) so a later turn that omits it still applies it.
        if incoming_format:
            session_state["format_layout"] = without_image_links(incoming_format)
        elif isinstance(stored_format, dict) and not session_state.get("format_layout"):
            session_state["format_layout"] = stored_format

        # Persist the updated session state (best-effort).
        await self._save_session_state(
            workspace_id=workspace_id,
            actionable_id=actionable_id,
            user_id=user_id,
            session_state=session_state,
        )

        draft_document = session_state.get("last_draft_document")
        pending = _TURN_PENDING_BASE.get()
        if adopted_base_chars is not None:
            logger.info(
                "draft_revise_from_base outcome={} tracked=0 comments=0 chars={} "
                "accepted={} kept_comments={}",
                "revised" if is_draft_delivery else "adopted",
                adopted_base_chars,
                pending.accepted if pending is not None else 0,
                pending.comments if pending is not None else 0,
            )
        content = session_state.get("last_assistant_message") or ""
        if is_draft_delivery and pending is not None:
            # SIM-245: counts only, after the draft (and any fallback notice).
            notes = []
            if pending.accepted:
                notes.append(pending_accepted_notice(pending.accepted))
            if pending.not_carried:
                notes.append(comments_not_carried_notice(pending.not_carried))
            if notes:
                joined = " ".join(notes)
                content = f"{content}\n\n{joined}" if content else joined
        if isinstance(draft_document, dict) and (draft_id or adopted_base_chars is not None):
            # Echo the backend's ids on a copy: the persisted session keeps
            # the AI's own record unchanged.
            draft_document = dict(draft_document)
            if draft_id:
                draft_document["draftId"] = draft_id
            if adopted_base_chars is not None and is_draft_delivery:
                draft_document["baseVersion"] = _as_int(base_version)

        result = {
            "content": content,
            "draftStatus": session_state.get("draft_status") or "gathering_info",
            "openQuestions": list(session_state.get("open_questions") or []),
            "draftDocument": draft_document,
            # SIM-230: the review of the version returned, when there is one.
            "draftReview": _review_for_document(session_state, draft_document),
            # SIM-239: the sources of its dates and amounts, same echo rule.
            "draftSources": _sources_for_document(session_state, draft_document),
            "isDraft": is_draft_delivery,
            "session_state": session_state,
        }
        if turn_advocates is not None:
            # SIM-237: the chat pick, for the backend to save to the case
            # (the handler sends it only when the asker may edit the case).
            if turn_advocates.selected_ids:
                result["advocatesOnRecordSelected"] = list(turn_advocates.selected_ids)
            # Internal (never emitted): masks the drafting chips' prompt.
            ctx = turn_advocates.ctx
            if ctx is not None:
                result["advocateMask"] = lambda text, _ctx=ctx: adv.mask(text, _ctx)
        return result

    async def _adopt_revision_base(
        self,
        *,
        base_url: str,
        base_version: Any,
        session_state: Optional[Dict[str, Any]],
        open_changes_flag: bool = False,
        expected_sha256: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[int]]:
        """Read the backend's latest .docx and make it the session's draft.

        Returns ``(refusal_turn, session_state, adopted_chars)``. A refusal
        turn (``open_changes`` / ``base_unreadable``) is the whole reply for
        this turn: no model call, no ``draftDocument``, ``draftStatus`` stays
        ``ready`` and the session is left as it was. Otherwise the base text
        replaces ``last_draft_markdown`` so every later step of the turn
        (router preview, revision prompt, regressed-value restore, finalize,
        translate) works from the lawyer's version.

        ``open_changes_flag`` (the backend's ``latestVersion.openChanges``)
        refuses before any download, unless SIM-245's
        ``DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED`` is on: then the file
        itself decides, its pending changes are accepted and its comments
        kept. An empty ``base_url`` refuses as unreadable;
        ``expected_sha256`` must match the downloaded bytes.
        """
        from app.processing.draft_revision_base import (
            OUTCOME_OK,
            OUTCOME_OPEN_CHANGES,
            OUTCOME_UNREADABLE,
            RevisionBase,
            load_revision_base,
            pending_changes_enabled,
        )

        try:
            if open_changes_flag and not pending_changes_enabled():
                base = RevisionBase(outcome=OUTCOME_OPEN_CHANGES, reason="backend_flag")
            elif not base_url:
                base = RevisionBase(outcome=OUTCOME_UNREADABLE, reason="no_url")
            else:
                base = await load_revision_base(base_url, expected_sha256=expected_sha256)
        except asyncio.CancelledError:
            logger.warning("draft_revise_from_base cancelled while reading the base file")
            raise

        if base.outcome != OUTCOME_OK:
            logger.info(
                "draft_revise_from_base outcome={} tracked={} comments={} chars=0 reason={}",
                base.outcome,
                base.tracked_changes,
                base.comments,
                base.reason or "-",
            )
            return (
                {
                    "content": base.message(),
                    "draftStatus": "ready",
                    "openQuestions": [],
                    "draftDocument": None,
                    "draftRefusal": base.refusal(),
                    "isDraft": False,
                    "session_state": session_state,
                },
                session_state,
                None,
            )

        state: Dict[str, Any] = session_state if session_state is not None else {}
        markdown = normalize_if_enabled(base.markdown).strip()
        state["last_draft_markdown"] = markdown
        version = _as_int(base_version)
        if version is not None:
            # The backend's version is the only one that counts; aligning ours
            # makes the next AI version vN+1 of the lawyer's vN.
            state["current_draft_version"] = version
            state["base_version"] = version
        if not (state.get("draft_title") or "").strip():
            state["draft_title"] = _first_heading(markdown) or "Draft"
        if (state.get("draft_status") or "").strip() not in self._ACTIVE_DRAFT_STATUSES:
            # A stored version exists, so the draft is ready to revise.
            state["draft_status"] = "ready"
        if base.docx_bytes:
            # SIM-220: kept for this turn only, for the tracked-changes path.
            _TURN_REVISION_BASE.set((base.docx_bytes, markdown))
        if base.accepted_changes or base.comments_source:
            # SIM-245: the count for the reply and the comments to carry.
            _TURN_PENDING_BASE.set(
                _PendingBase(base.accepted_changes, base.comments, base.comments_source)
            )
        return None, state, len(markdown)

    async def _dispatch_classified_turn(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        request_fields: Dict[str, Any],
        conversation_history: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Route a non-kickoff, non-incompatible, non-ack turn by intent.

        Calls the per-turn intent classifier and dispatches to: the
        kickoff helper (free-form draft request or mid-flow switch),
        the revision/followup handlers (when the state matches), or the
        soft chat-reply handler (default — never fires a draft).
        """
        # Deterministic greeting fast-path — runs BEFORE the LLM. A bare
        # "hi" / "hello" / "good morning" should never trigger drafting,
        # but the LLM was observed inferring `draft_request` from case
        # context (workspace already had bail-application data, so it
        # decided the lawyer must want a bail application). This regex
        # check is free and instant; greetings always route to chat.
        if self._is_greeting(user_message):
            return await self._handle_chat_question(
                user_message=user_message,
                case_context=case_context,
                session_state=session_state,
                conversation_history=conversation_history,
            )

        # Deterministic ordinal-reference resolver — when the assistant's
        # last list-bearing message offered a numbered/bulleted list of
        # documents and the lawyer's reply is "do the third one" /
        # "option 2" / "3rd please", short-circuit straight to the
        # `draft_request` route with the resolved document type. The LLM
        # classifier mis-routes these as `chat_question` because the
        # message names no document explicitly.
        resolved_doc_type = self._resolve_ordinal_reference(
            user_message, conversation_history
        )
        if resolved_doc_type:
            req = dict(request_fields)
            req["source"] = "blank"
            req["templateId"] = None
            req["suggestedDraftId"] = None
            req["suggestionTitle"] = resolved_doc_type
            return await self._handle_kickoff(
                user_message=user_message,
                case_context=case_context,
                request_fields=req,
            )

        # Affirmation-after-list auto-pick — when the assistant's most
        # recent message listed draft options and the lawyer replies
        # with a bare "yes" / "ok" / "sure" / "go ahead" (no ordinal,
        # no doc name), default to picking option #1. This handles the
        # observed flow where the AI lists 3 options, the lawyer says
        # "ok", and we want drafting to actually start instead of
        # falling through to chat. The lawyer can always correct with
        # "the third one" on a later turn — the ordinal resolver
        # catches that. `_is_render_now_reply` already covers the exact
        # affirmation vocabulary we want ("ok" / "yes" / "sure" /
        # "proceed" / "go ahead" / "do it" / "let's go" / …) so we
        # reuse it rather than duplicating the phrase set.
        if self._is_render_now_reply(user_message):
            list_items = self._extract_list_items_from_history(
                conversation_history
            )
            if list_items:
                first_doc_type = self._clean_list_item_to_doc_type(
                    list_items[0]
                )
                if first_doc_type:
                    req = dict(request_fields)
                    req["source"] = "blank"
                    req["templateId"] = None
                    req["suggestedDraftId"] = None
                    req["suggestionTitle"] = first_doc_type
                    return await self._handle_kickoff(
                        user_message=user_message,
                        case_context=case_context,
                        request_fields=req,
                    )

        intent_info = await self._classify_drafting_turn_intent(
            user_message=user_message,
            session_state=session_state,
            conversation_history=conversation_history,
        )
        label = intent_info.get("intent") or "chat_question"
        doc_type = (intent_info.get("document_type") or "").strip()
        current_status = (session_state.get("draft_status") or "").strip()

        if label == "draft_request":
            # Free-form drafting trigger (or mid-flow switch). Route via
            # the existing kickoff path with `source="blank"` and the
            # inferred document type as the suggestion title — this
            # drives `_handle_kickoff` into the no-template branch which
            # delegates to `_scope_blank_draft`. The lawyer's full
            # message is passed as `lawyer_instructions` so the scoping
            # call sees the raw intent verbatim.
            req = dict(request_fields)
            req["source"] = "blank"
            req["templateId"] = None
            req["suggestedDraftId"] = None
            if doc_type:
                req["suggestionTitle"] = doc_type
            return await self._handle_kickoff(
                user_message=user_message,
                case_context=case_context,
                request_fields=req,
            )

        if label == "revision_request" and current_status == "ready":
            return await self._handle_revision(
                user_message=user_message,
                case_context=case_context,
                session_state=session_state,
            )

        if label == "scoping_answer" and current_status == "gathering_info":
            return await self._handle_followup(
                user_message=user_message,
                case_context=case_context,
                session_state=session_state,
                request_fields=request_fields,
                conversation_history=conversation_history,
            )

        # Default — chat / Q&A / greeting / out-of-state intent / safe
        # fallback when the classifier returned a label that does not
        # match the current draft_status (e.g. "revision_request" while
        # status is still "gathering_info"). Replying conversationally
        # never costs the lawyer progress; a wrongly-fired draft would.
        return await self._handle_chat_question(
            user_message=user_message,
            case_context=case_context,
            session_state=session_state,
            conversation_history=conversation_history,
        )

    # ------------------------------------------------------------------ helpers

    # ------------------------------------------------------------- advocates

    @staticmethod
    def _begin_turn_advocates(
        request_fields: Dict[str, Any], session_state: Optional[Dict[str, Any]]
    ) -> Optional[adv.TurnAdvocates]:
        """SIM-237: the turn's advocate state, or None (flag off / nothing).

        The list used (design §1): a non-empty ``advocatesOnRecord``, else
        the session's picked directory ids resolved against this turn's
        directory, else none. Never a fallback to ``assistingAdvocate``.
        """
        if not _advocate_fill_enabled():
            return None
        raw = adv.context_from_request(request_fields)
        session = session_state or {}
        stored = session.get(ADVOCATE_SELECTION_KEY)
        selection = [
            str(x) for x in (stored if isinstance(stored, list) else [])
            if isinstance(x, (str, int)) and not isinstance(x, bool)
        ]
        asked = bool(session.get(ADVOCATE_ASKED_KEY))
        if raw is None and not selection and not asked:
            return None
        return adv.TurnAdvocates(
            raw=raw,
            ctx=adv.resolve_on_record(raw, selection),
            selection=selection,
            asked=asked,
            mutations_allowed=bool((request_fields or {}).get("mutationsAllowed", True)),
        )

    @staticmethod
    def _finish_turn_advocates(
        session_state: Dict[str, Any],
        turn: Optional[adv.TurnAdvocates],
        *,
        delivered: bool,
    ) -> None:
        """Unmask what the turn stores, carry the two session keys, add the
        reply notice and write the one ``advocate_fill`` line (counts only)."""
        if turn is not None and turn.ctx is not None:
            for key in ("last_assistant_message", "draft_title", "suggestion_title"):
                if isinstance(session_state.get(key), str):
                    session_state[key] = _unmask_turn(session_state[key])
            if isinstance(session_state.get("last_draft_markdown"), str):
                session_state["last_draft_markdown"] = _unmask_turn(
                    session_state["last_draft_markdown"], draft=True
                )
            gathered = session_state.get("gathered_facts")
            if isinstance(gathered, dict):
                session_state["gathered_facts"] = {
                    k: _unmask_turn(v) if isinstance(v, str) else v
                    for k, v in gathered.items()
                }
            questions = session_state.get("open_questions")
            if isinstance(questions, list):
                session_state["open_questions"] = [
                    {**q, "label": _unmask_turn(q.get("label"))}
                    if isinstance(q, dict) and isinstance(q.get("label"), str) else q
                    for q in questions
                ]
            doc = session_state.get("last_draft_document")
            if isinstance(doc, dict):
                for key in ("title", "content"):
                    if isinstance(doc.get(key), str):
                        doc[key] = _unmask_turn(doc[key], draft=key == "content")
        if turn is not None:
            if turn.selection:
                session_state[ADVOCATE_SELECTION_KEY] = list(turn.selection)
            if turn.asked:
                session_state[ADVOCATE_ASKED_KEY] = True
            if turn.notice:
                message = (session_state.get("last_assistant_message") or "").rstrip()
                session_state["last_assistant_message"] = (
                    "{}\n\n{}".format(message, turn.notice) if message else turn.notice
                )
        asked_now = bool(turn is not None and turn.asked_now)
        if not (delivered or asked_now):
            return
        ctx = turn.ctx if turn is not None else None
        stats = turn.stats if turn is not None else adv.FillStats()
        logger.info(
            "advocate_fill enabled={} on_record={} directory={} assisting={} asked={} "
            "selected={} filled={} tokens_restored={} docx_filled={} excluded={} "
            "unmatched_advocate={} masked={} ms={}",
            1 if _advocate_fill_enabled() else 0,
            len(ctx.on_record) if ctx is not None else 0,
            len(ctx.directory) if ctx is not None else 0,
            1 if ctx is not None and ctx.assisting is not None else 0,
            1 if asked_now else 0,
            turn.outcome if turn is not None else "none",
            stats.filled,
            stats.tokens_restored,
            turn.docx_filled if turn is not None else 0,
            stats.excluded,
            stats.unmatched_advocate,
            turn.masked if turn is not None else 0,
            int(turn.ms) if turn is not None else 0,
        )

    @staticmethod
    def _advocate_kickoff_questions(
        open_qs: List[Dict[str, Any]],
        variables: Any,
        *,
        has_template: bool,
    ) -> "tuple[List[Dict[str, Any]], bool]":
        """SIM-237 kickoff (design §5): drop the per-variable advocate
        questions and, once per session, add the one "which advocates"
        question. Runs after the question de-dup, so no name reaches a model.

        Returns ``(open_qs, asked_now)``. Identity without advocates.
        """
        turn = _TURN_ADVOCATES.get()
        if turn is None or turn.ctx is None:
            return open_qs, False
        ctx = turn.ctx
        directory_route = not ctx.on_record and bool(ctx.directory)
        main_slots = ("onrecord", "senior", "aor")
        kept: List[Dict[str, Any]] = []
        has_main_slot = False
        for q in open_qs or []:
            if adv.is_advocate_question(q):
                continue
            slot = adv.question_slot(q)
            if slot is None:
                kept.append(q)
                continue
            if slot.who in main_slots:
                has_main_slot = True
            if adv.resolve_slot(slot, ctx) is not None:
                continue  # covered by the list or the asker's own entry
            if ctx.on_record or directory_route:
                # The case list decides this side's advocates (co-counsel,
                # senior and AOR included), or the one chamber question does.
                continue
            kept.append(q)
        for var in variables or []:
            slot = adv.variable_slot(var)
            if slot is not None and slot.who in main_slots:
                has_main_slot = True
        asked_now = False
        if directory_route and not turn.asked and (has_main_slot or not has_template):
            kept.append(adv.advocate_question(ctx.directory))
            turn.asked = True
            turn.asked_now = True
            asked_now = True
        return kept, asked_now

    @staticmethod
    def _append_advocate_question(message: str) -> str:
        """The fixed question (yes/no for a chamber of one, else the numbered
        directory), in code."""
        ctx = _turn_advocate_ctx()
        if ctx is None:
            return message
        block = adv.advocate_question_block(ctx.directory)
        if (message or "").strip():
            return "{}\n\n{}".format(message.rstrip(), block)
        return block

    async def _classify_advocate_reply(
        self, masked_reply: str, *, revision: bool = False
    ) -> Optional[Tuple[List[str], str, bool]]:
        """SIM-237: a model reads the lawyer's reply about the chamber's
        advocates: ``(ids, status, only_answer)`` or None when the call fails.

        The model sees the reply masked and the options as tokens with their
        designation, never a name. Its answer is validated in code: a
        decision from a fixed set and option numbers inside the offered list.
        ``revision`` reads a revision instruction instead of an answer: only
        a request to put chamber advocate(s) on the draft counts as a pick.
        """
        turn = _TURN_ADVOCATES.get()
        directory = turn.raw.directory if turn is not None and turn.raw is not None else ()
        if not directory or not (masked_reply or "").strip():
            return None
        options = "\n".join(
            "{}. {{{{dir{}.name}}}}{}".format(
                i, i, " ({})".format(e.designation) if e.designation else ""
            )
            for i, e in enumerate(directory, start=1)
        )
        if revision:
            task = (
                "The lawyer is revising a draft. Decide whether this instruction asks "
                "to put one or more of the OPTIONS on the draft as the advocate(s) for "
                "the lawyer's own client (for example \"add the advocate name\", "
                "\"use my chamber's advocate\", \"add option 2\"). With a single "
                "option, a request to add or use \"the advocate\" for the client is a "
                "pick of option 1.\n"
                '- "pick": it asks for that; "picks" lists the option numbers in order.\n'
                '- "none": anything else, including an advocate that is not in the '
                "OPTIONS or the other side's advocate."
            )
            question = "(no question; this is a revision instruction)"
        else:
            task = (
                "The lawyer was asked which of these OPTIONS (advocates from their own "
                "chamber) should appear on the draft as the advocate(s) for their "
                "client.\n"
                '- "pick": the reply agrees or chooses. With a single option, any yes '
                "or agreement picks option 1; \"all\" / \"both\" / \"everyone\" picks "
                'every option; "picks" lists the option numbers in the order given.\n'
                '- "skip": the reply declines (no, skip, none, not now, leave as '
                "placeholders), says to go ahead and draft now without choosing "
                "(\"proceed\", \"draft it\"), or wants only an advocate who is not in "
                "the OPTIONS.\n"
                "With several options, a bare yes does not say which: that is "
                '"unclear".\n'
                '- "unclear": the reply does not address this question at all (for '
                "example it only answers other questions)."
            )
            question = adv.advocate_question_block(
                [dc_replace(e, name="{{{{dir{}.name}}}}".format(i))
                 for i, e in enumerate(directory, start=1)]
            )
        prompt = (
            "Advocates' details appear as tokens like {{dir1.name}}.\n\n"
            "QUESTION ASKED:\n" + question + "\n\nOPTIONS:\n" + options
            + "\n\nLAWYER'S REPLY:\n\"\"\"\n" + masked_reply + "\n\"\"\"\n\n"
            + task
            + "\n\nAlso set \"only_answer\" to true when the reply contains nothing but "
            "this decision (no answers to other questions, no other instructions).\n\n"
            'OUTPUT (strict JSON): {"decision": "pick" | "skip" | "unclear" | "none", '
            '"picks": [<option numbers>], "only_answer": true | false}'
        )
        from app.llm.errors import is_generation_error

        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=(
                    "You classify a lawyer's chat reply about which advocates to put "
                    "on a legal draft. Output strict JSON only."
                ),
                temperature=0.0,
                max_tokens=2000,
                response_mime_type="application/json",
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.opt(exception=e).warning("advocate reply classification call failed")
            return None
        if not raw or is_generation_error(raw):
            logger.warning("advocate reply classification returned no usable result")
            return None
        parsed = _parse_json_object(raw)
        if not isinstance(parsed, dict):
            return None
        decision = str(parsed.get("decision") or "").strip().lower()
        only_answer = parsed.get("only_answer") is True
        if decision in ("skip", "unclear", "none"):
            status = "unclear" if decision == "none" else decision
            return [], status, only_answer
        if decision != "pick":
            return None
        picks = parsed.get("picks")
        if not isinstance(picks, list) or not picks:
            return None
        ids: List[str] = []
        for p in picks:
            if isinstance(p, bool):
                return None
            try:
                n = int(p)
            except (TypeError, ValueError):
                return None
            if not 1 <= n <= len(directory):
                return None  # out of the offered list: never guess
            aid = directory[n - 1].advocate_id
            if aid not in ids:
                ids.append(aid)
        return ids[: adv.MAX_ON_RECORD], "ok", only_answer

    async def _apply_revision_advocate_pick(
        self, user_message: str, instruction: Optional[str] = None
    ) -> str:
        """SIM-237: on a revision with a chamber directory and nobody picked,
        a request to add the chamber's advocate picks them for the session.

        ``user_message`` (masked) is what the model reads; ``instruction`` the
        revision text to return (default: the message), re-masked against the
        new list when a pick is made."""
        text = user_message if instruction is None else instruction
        turn = _TURN_ADVOCATES.get()
        if (
            turn is None or turn.raw is None or turn.raw.on_record
            or not turn.raw.directory or turn.selection
        ):
            return text
        result = await self._classify_advocate_reply(user_message, revision=True)
        if result is None or result[1] != "ok" or not result[0]:
            return text
        ids = result[0]
        plain = _unmask_turn(text) or ""  # tokens of the old list, restored
        turn.selected_ids = list(ids)
        turn.ctx = adv.resolve_on_record(turn.raw, ids)
        turn.asked = True
        if turn.mutations_allowed:
            turn.selection = list(ids)
            turn.outcome = "ok"
        else:
            turn.outcome = "view"
            turn.notice = adv.ADVOCATE_VIEW_ONLY_NOTICE
        return _mask_turn(plain) or text

    @staticmethod
    def _apply_advocate_answer(
        *,
        allow_reask: bool = False,
        classified: Optional[Tuple[List[str], str, bool]] = None,
    ) -> "tuple[bool, bool, bool]":
        """SIM-237 answer turn: read the pick in code.
        ``(picked, consumed, reask)``.

        ``consumed`` is true when the reply was only a pick or a skip, so the
        answer mapper (a model) is not called for it. A skip closes the
        question for the session; slots stay placeholders. An unclear reply
        (one that neither picks nor skips, e.g. answers to the other
        questions only) asks once more when ``allow_reask``; otherwise it
        closes the question like a skip.
        """
        turn = _TURN_ADVOCATES.get()
        if turn is None:
            return False, False, False
        text = turn.answer_text or ""
        directory = turn.raw.directory if turn.raw is not None else ()
        if classified is not None:
            # The model's reading (validated). An "unclear" one still gets the
            # code reader, which sees names a mask may leave out (short names).
            ids, status, consumed = classified
            if status == "unclear":
                code_ids, code_status = adv.parse_advocate_answer(text, directory)
                if code_status == "ok" and code_ids:
                    ids, status = code_ids, code_status
        else:
            # The model call failed: the code reader alone.
            ids, status = adv.parse_advocate_answer(text, directory)
            consumed = adv.parse_consumes_message(text)
        turn.asked = True
        if status == "ok" and ids:
            turn.selected_ids = list(ids)
            turn.ctx = adv.resolve_on_record(turn.raw, ids)
            if turn.mutations_allowed:
                turn.selection = list(ids)  # kept for the session
                turn.outcome = "ok"
            else:
                # A view collaborator's pick fills this turn's draft only.
                turn.outcome = "view"
                turn.notice = adv.ADVOCATE_VIEW_ONLY_NOTICE
            return True, consumed, False
        if status != "skip" and allow_reask and directory:
            turn.outcome = "reask"
            return False, consumed, True
        turn.outcome = status if status in ("skip", "unclear") else "unclear"
        turn.notice = adv.ADVOCATE_SKIPPED_NOTICE
        return False, consumed, False

    async def _advocate_docx_pass(
        self, docx_bytes: Optional[bytes], *, route: str
    ) -> Optional[bytes]:
        """SIM-237 (design §8): fill the template's own advocate placeholders
        (headers and footers included) and restore any token a model left in
        the file. Never a ``block``; never on ``defaults`` or tracked
        revisions. A failure keeps the bytes and logs one count-only line."""
        turn = _TURN_ADVOCATES.get()
        if (
            turn is None or turn.ctx is None or not docx_bytes or route == "defaults"
            or not _advocate_fill_enabled()
        ):
            return docx_bytes
        ctx = turn.ctx

        def _run(data: bytes) -> "tuple[bytes, int]":
            from app.processing.docx_template_filler import extract_placeholders, fill_template

            values = adv.docx_values(extract_placeholders(data), ctx)
            if not values:
                return data, 0
            return fill_template(data, values), len(values)

        try:
            out, filled = await asyncio.to_thread(_run, docx_bytes)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "advocate_fill docx pass failed route={} error={}", route, type(exc).__name__
            )
            return docx_bytes
        turn.docx_filled += filled
        return out

    async def _load_session_state(
        self, *, workspace_id: str, actionable_id: str
    ) -> Optional[Dict[str, Any]]:
        if not workspace_id or not actionable_id:
            return None
        try:
            from app.workspace.persistence import restore_state

            data = await restore_state(
                workspace_id=workspace_id,
                kind=DRAFTING_SESSION_CACHE_KIND,
                chat_id=actionable_id,
            )
            return data if isinstance(data, dict) else None
        except Exception as e:
            logger.debug("Drafting session restore failed: {}", e)
            return None

    async def _save_session_state(
        self,
        *,
        workspace_id: str,
        actionable_id: str,
        user_id: str,
        session_state: Dict[str, Any],
    ) -> None:
        if not workspace_id or not actionable_id:
            return
        session_state["actionable_id"] = actionable_id
        session_state["user_id"] = user_id
        session_state["workspace_id"] = workspace_id
        session_state["updated_at"] = datetime.utcnow().isoformat()
        try:
            from app.workspace.persistence import persist_state

            persist_state(
                workspace_id=workspace_id,
                kind=DRAFTING_SESSION_CACHE_KIND,
                data=session_state,
                chat_id=actionable_id,
            )
        except Exception as e:
            logger.debug("Drafting session persist failed: {}", e)

    async def _resolve_template(
        self,
        *,
        user_id: str,
        request_fields: Dict[str, Any],
        allow_lazy_fetch: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Return the cached template payload, lazy-fetching if missing.

        ``allow_lazy_fetch=False`` disables the ``templateUrl`` fallback — used
        for suggested-draft clicks, where the store is already synced to the
        backend's CURRENT library, so a templateId absent from the store means
        the template was DELETED. Lazy-fetching it from the (stale) click URL
        would resurrect a deleted template, so we must not."""
        template_id = (request_fields.get("templateId") or "").strip()
        if not template_id:
            return None
        cached = await self.get_template(user_id=user_id, template_id=template_id)
        if cached and (cached.get("extracted_text") or "").strip():
            return cached
        is_global = request_fields.get("templateScope") == GLOBAL_SCOPE
        # A global template we do not hold at the requested version (older,
        # retired, or the snapshot not in yet) is not a deleted one: the backend
        # builds templateUrl for exactly that version, so fetch it.
        if not allow_lazy_fetch and not is_global:
            # Deleted (absent from the synced store) — do NOT resurrect it.
            return None
        # Cold cache: lazy-fetch using fields on the request.
        file_url = request_fields.get("templateUrl")
        if not file_url:
            logger.warning(
                "Template {} not cached and no templateUrl on request — cannot lazy-fetch",
                template_id,
            )
            return cached
        name = request_fields.get("templateOriginalName") or template_id
        mime_type = request_fields.get("templateMimeType")
        ext = ""
        if isinstance(name, str) and "." in name:
            ext = name.rsplit(".", 1)[-1].lower()
        return await self.ingest_template(
            user_id=user_id,
            template_id=template_id,
            name=name,
            category=cached.get("category") if cached else "Document Draft",
            extension=ext,
            mime_type=mime_type,
            file_url=file_url,
            path=request_fields.get("templatePath") or "",
            file_hash=request_fields.get("templateFileHash"),
            previous_payload=cached,
            scope=GLOBAL_SCOPE if is_global else None,
            version=request_fields.get("templateVersion") if is_global else None,
        )

    # ------------------------------------------------------------------ kickoff

    async def _handle_kickoff(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        request_fields: Dict[str, Any],
    ) -> Dict[str, Any]:
        source = (request_fields.get("source") or "").strip()
        user_id = (request_fields.get("userId") or "").strip()
        role = (case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper()
        case_summary = case_context.get("case_summary") or ""
        case_facts = case_context.get("case_facts_brief") or ""
        lawyer_instructions = (user_message or "").strip() or None
        suggestion_title = (request_fields.get("suggestionTitle") or "").strip() or None
        suggestion_description = (
            request_fields.get("suggestionDescription") or ""
        ).strip()

        # Recover the clicked card's title from the message when the backend
        # omits `suggestionTitle` (observed: the frontend embeds the title in
        # `content` as `Please draft a complete "<TITLE>" for this case`).
        # Without this the kickoff has no card identity — the pre-match recall
        # below can't fire and the lawyer sees "...for *this draft*...".
        if not suggestion_title and source == "suggestedDraft":
            recovered_title = self._recover_suggestion_title(user_message)
            # Don't mistake the `using the template "X"` phrasing (X is a
            # template NAME, handled separately below) for a suggestion title.
            if recovered_title and not self._recover_template_name(user_message):
                suggestion_title = recovered_title
                logger.info(
                    "Recovered suggestion title from kickoff content: {!r}",
                    recovered_title[:80],
                )

        # Bridge the suggestion-panel pre-match to this click. When the
        # panel advertised a matched template but the click request did not
        # carry `templateId` (backend/frontend dropped it), recall the
        # pre-matched id by title so the kickoff uses the SAME template the
        # lawyer saw on the card — instead of re-matching from scratch (a
        # non-deterministic LLM check that can disagree with the badge and
        # silently draft from scratch).
        if (
            source == "suggestedDraft"
            and not (request_fields.get("templateId") or "").strip()
        ):
            recalled_template_id = self._recall_prematch(user_id, suggestion_title or "")
            # Secondary bridge: the click names a template explicitly
            # (`using the template "<NAME>"`) but carries no templateId —
            # resolve the id from the store by name.
            if not recalled_template_id:
                named = self._recover_template_name(user_message)
                if named:
                    recalled_template_id = await self._resolve_template_id_by_name(
                        user_id=user_id, name=named
                    )
            if recalled_template_id:
                logger.info(
                    "Suggested-draft click without templateId — reusing "
                    "pre-matched template {} (title={!r}, user={})",
                    recalled_template_id,
                    chars(suggestion_title),
                    (user_id or "")[:12],
                )
                request_fields = {
                    **request_fields,
                    "templateId": recalled_template_id,
                }

        # Resolve template — three paths:
        #  - explicit template pick OR an *advertised* suggestion (the card
        #    already carries / recalls a templateId): honour that template
        #    STRICTLY. Never re-match it to a different one — a card that
        #    advertised template X must draft from X, even after the lawyer
        #    uploads another template. If X was deleted, draft from scratch
        #    with a note rather than silently substituting a new template.
        #  - suggested-draft click with NO advertised template (a genuinely
        #    unmatched card): scan the lawyer's library for a match so a
        #    freshly-uploaded template can still be picked up.
        #  - blank: no template lookup.
        template_payload: Optional[Dict[str, Any]] = None
        template_match_note: Optional[str] = None
        # Reserved for the no-template fallback kickoff below; the 0-match
        # suggested-draft path now early-returns to _scope_blank_draft.
        no_match_prefix: Optional[str] = None

        # draftMode="custom": lawyer chose "No, Custom AI Draft" — skip ALL
        # template resolution (clearing templateId is not enough because
        # `source == "template"` would still enter the template block below).
        # Early-return directly to _scope_blank_draft so the draft is built
        # purely from case context with no template structure imposed.
        _draft_mode = (request_fields.get("draftMode") or "").strip().lower()
        if _draft_mode == "custom":
            return await self._scope_blank_draft(
                role=role,
                case_summary=case_summary,
                case_facts=case_facts,
                source="blank",
                lawyer_instructions=lawyer_instructions,
                suggestion_title=suggestion_title,
                suggested_draft_id=request_fields.get("suggestedDraftId"),
                no_match_prefix=None,
            )

        advertised_template_id = (request_fields.get("templateId") or "").strip()
        if source == "template" or advertised_template_id:
            # Suggested-draft clicks must NOT resurrect a deleted template from
            # the (stale) click URL — the store is already synced to the
            # backend's current library, so absence = deleted. Explicit library
            # opens (source="template") keep lazy-fetch.
            template_payload = await self._resolve_template(
                user_id=user_id,
                request_fields=request_fields,
                allow_lazy_fetch=(source != "suggestedDraft"),
            )
            # Advertised template is GONE (deleted) on a suggested-draft click:
            # do not silently draft from scratch — inform the lawyer it was
            # removed and offer to use a similar template, upload one, or draft
            # from the case file. Wait for their choice.
            if (
                template_payload is None
                and source == "suggestedDraft"
                and advertised_template_id
            ):
                logger.info(
                    "Advertised template {} no longer in library for user {} "
                    "— offering missing-template choice",
                    advertised_template_id,
                    (user_id or "")[:12],
                )
                self._forget_prematch(user_id, suggestion_title or "")
                return await self._build_missing_template_choice(
                    user_id=user_id,
                    request_fields=request_fields,
                    suggestion_title=suggestion_title,
                    suggestion_description=suggestion_description,
                    user_message=user_message,
                )
        elif source == "suggestedDraft":
            # 0-match suggested-draft click. If the panel had advertised a
            # matching library draft, the pre-match recall bridge above would
            # already have populated `templateId` (routing us into the template
            # block). Reaching here means the card genuinely had `matches: []`
            # — there is nothing to follow. The frontend's match list is
            # authoritative, so do NOT re-scan the library (which could
            # spuriously bind a template or prepend a "no close match" note);
            # produce a clean generic AI draft from the case context, exactly
            # like the `draftMode == "custom"` path.
            return await self._scope_blank_draft(
                role=role,
                case_summary=case_summary,
                case_facts=case_facts,
                source="blank",
                lawyer_instructions=lawyer_instructions,
                suggestion_title=suggestion_title,
                suggested_draft_id=request_fields.get("suggestedDraftId"),
                no_match_prefix=None,
            )

        # Without a template / suggestion / instruction, we still kick off
        # but ask a broader scoping question.
        template_name = (template_payload or {}).get("name") if template_payload else ""
        template_text = (
            (template_payload or {}).get("extracted_text") if template_payload else ""
        ) or ""

        # ---------- Template kick-off (analyze + open questions) ----------
        if template_payload and template_text:
            # Lazy backfill: templates ingested before the blueprint feature
            # (or whose profiling failed) carry no interactive_variables; and
            # templates profiled under an OLDER schema version carry a stale
            # registry. In both cases, run the profiler once now and persist it
            # so this and future clicks use the up-to-date variable registry.
            # Non-blocking — on failure the kickoff falls back to the freeform
            # placeholder scan.
            if not template_payload.get("blueprint_approved") and (
                not template_payload.get("interactive_variables")
                or template_payload.get("profile_schema_version") != PROFILE_SCHEMA_VERSION
            ):
                try:
                    profile = await self._extract_template_profile(
                        name=template_name or "",
                        document_type=template_payload.get("document_type") or "",
                        extracted_text=template_text,
                        docx_bytes=None,
                    )
                except Exception as exc:
                    logger.warning("Kickoff profile backfill raised: {}", exc)
                    profile = None
                if profile:
                    template_payload = {
                        **template_payload,
                        "interactive_variables": profile.get("interactive_variables") or [],
                        "template_tone": profile.get("tone") or "",
                        "filing_context": profile.get("filing_context") or "",
                        "structure_outline": profile.get("structure_outline") or [],
                        "profiled_at": datetime.utcnow().isoformat(),
                        "profile_schema_version": profile.get(
                            "profile_schema_version", PROFILE_SCHEMA_VERSION
                        ),
                    }
                    try:
                        from app.langgraph.template_store import template_store

                        await template_store.put(
                            user_id=user_id,
                            template_id=template_payload.get("template_id"),
                            payload=template_payload,
                        )
                        logger.info(
                            "Kickoff lazy-backfilled template blueprint "
                            "(template={}, variables={})",
                            template_payload.get("template_id"),
                            len(template_payload.get("interactive_variables") or []),
                        )
                    except Exception as exc:
                        logger.warning(
                            "Kickoff profile backfill persist failed: {}", exc
                        )

            template_tone = template_payload.get("template_tone") or ""
            filing_context = template_payload.get("filing_context") or ""
            structure_outline = template_payload.get("structure_outline") or []
            draft_depth = template_payload.get("draft_depth") or ""
            draft_structure = template_payload.get("draft_structure") or ""
            guardrail_level = template_payload.get("guardrail_level") or ""
            registry_vars = template_payload.get("interactive_variables") or []

            # Deterministic auto-fill FIRST: mine the full case context (incl.
            # raw evidence) for every variable's value, so the kickoff treats
            # those as known and asks the lawyer ONLY for what's genuinely
            # absent — never for facts the case already supplies.
            prefilled_facts: Dict[str, Any] = {}
            if registry_vars:
                try:
                    prefilled_facts = await self._autofill_variables_from_context(
                        registry_vars,
                        case_context,
                        document_class=infer_document_class(
                            suggestion_title or template_payload.get("name"),
                            template_payload.get("document_type"),
                        ),
                    )
                except Exception as exc:
                    logger.warning("Kickoff auto-fill pass raised: {}", exc)
                    prefilled_facts = {}
                if prefilled_facts:
                    logger.info(
                        "Kickoff auto-filled {}/{} variable(s) from case context: {}",
                        len(prefilled_facts),
                        len(registry_vars),
                        list(prefilled_facts.keys()),
                    )

            prompt = build_template_kickoff_prompt(
                role=role,
                case_summary=case_summary,
                case_facts_brief=case_facts,
                template_name=template_name or "",
                template_text=template_text,
                lawyer_instructions=lawyer_instructions,
                draft_title_hint=suggestion_title,
                template_match_note=template_match_note,
                interactive_variables=registry_vars,
                template_tone=template_tone,
                filing_context=filing_context,
                structure_outline=structure_outline,
                prefilled_facts=prefilled_facts,
            )
            raw = await self._safe_llm_json(
                prompt=_with_on_record_note(prompt),
                system_instruction=TEMPLATE_KICKOFF_INSTRUCTION,
                temperature=0.35,
                max_tokens=12000,
            )
            parsed = _parse_json_object(raw) or {}
            message = (parsed.get("message") or "").strip()
            draft_title = (parsed.get("draftTitle") or "").strip() or (
                suggestion_title or template_name or "Untitled Draft"
            )
            open_qs = self._normalize_open_questions(
                parsed.get("openQuestions"), limit=self._MAX_INTERACTIVE_VARIABLES
            )
            gathered = parsed.get("gatheredFacts")
            if not isinstance(gathered, dict):
                gathered = {}
            # Merge the deterministic auto-fill UNDER the LLM's gatheredFacts:
            # start from the auto-filled values, then let the kickoff LLM add or
            # override with its own REAL values (never overwrite an auto-filled
            # value with an empty/placeholder one).
            if prefilled_facts:
                merged = dict(prefilled_facts)
                for k, v in gathered.items():
                    if self._is_filled_value(v):
                        merged[k] = v
                gathered = merged
            stripped_context = parsed.get("strippedContext") or []
            if not isinstance(stripped_context, list):
                stripped_context = []
            incompatible = bool(parsed.get("incompatible"))

            # Drop any open question the auto-fill/LLM already satisfied — never
            # ask for a value the case context supplied.
            if not incompatible and open_qs:
                open_qs = [
                    q for q in open_qs
                    if not self._is_filled_value(gathered.get(q.get("id")))
                ]

            # Deterministic coverage guarantee: every registry variable must be
            # auto-filled (real value in gathered) or asked. Catch any the LLM
            # silently skipped and surface them as questions so nothing is left
            # to render as a placeholder. Skipped when incompatible (no Qs then).
            if not incompatible:
                open_qs, _added_cov = self._ensure_registry_coverage(
                    template_payload.get("interactive_variables") or [],
                    gathered,
                    open_qs,
                )
                if _added_cov:
                    logger.info(
                        "Kickoff coverage added {} unaddressed registry "
                        "variable(s): {}",
                        len(_added_cov),
                        [q["id"] for q in _added_cov],
                    )
                # Collapse semantically-equivalent questions so the lawyer is
                # never asked the same thing twice (the LLM's own openQuestions
                # and the registry-coverage additions can overlap — e.g. an
                # umbrella 'Compensation Heads' vs separate heads, or 'Notice
                # Reference & Date' vs separate 'Reference Number' + 'Date').
                if open_qs:
                    open_qs = await self._dedup_kickoff_questions(open_qs)
                # SIM-237: after the de-dup (a model), so the directory's
                # names never reach it. Covered advocate variables are not
                # asked; without a case list, one question replaces them.
                open_qs, advocate_asked = self._advocate_kickoff_questions(
                    open_qs, registry_vars, has_template=True
                )
                # Present the COMPLETE question set as ONE grouped, numbered
                # Critical/Important/Optional list — so the lawyer answers
                # everything in a single round. The deterministic block (built
                # from open_qs, the source of truth) replaces the model's prose
                # question list, guaranteeing the chat matches the structured
                # inputs and that coverage-added fields are never relegated to a
                # confusing trailing addendum.
                listed_qs = [q for q in open_qs if not adv.is_advocate_question(q)]
                message = self._merge_full_questions_into_message(
                    message, listed_qs, draft_title
                )
                if advocate_asked:
                    message = self._append_advocate_question(
                        message
                        or "I have initiated the drafting of {} based on the present "
                        "case context.".format(draft_title)
                    )

            if not message:
                message = self._compose_questions_message(open_qs, draft_title)

            return {
                "source": "template",
                "template_id": template_payload.get("template_id"),
                # The global version this draft started from; later turns read
                # it again even after a newer version is published.
                "template_version": template_payload.get("version"),
                "template_name": template_payload.get("name"),
                "template_document_type": template_payload.get("document_type") or "",
                # Carry the template's tone / filing context + approved drafting
                # controls forward so the later render turn drafts in the
                # template's voice, depth, and structure.
                "template_tone": template_tone,
                "filing_context": filing_context,
                "structure_outline": structure_outline,
                "draft_depth": draft_depth,
                "draft_structure": draft_structure,
                "guardrail_level": guardrail_level,
                "suggested_draft_id": request_fields.get("suggestedDraftId"),
                "suggestion_title": suggestion_title,
                "draft_title": draft_title,
                "gathered_facts": gathered,
                "open_questions": open_qs,
                "stripped_context": stripped_context,
                "draft_status": (
                    "gathering_info" if not incompatible and open_qs else (
                        "analyzing" if incompatible else "gathering_info"
                    )
                ),
                "incompatible": incompatible,
                "current_draft_version": 0,
                "last_draft_document": None,
                "last_draft_markdown": "",
                "last_assistant_message": message,
                "created_at": datetime.utcnow().isoformat(),
            }

        # ---------- Suggested / blank kick-off (no template) ----------
        return await self._scope_blank_draft(
            role=role,
            case_summary=case_summary,
            case_facts=case_facts,
            source=source,
            lawyer_instructions=lawyer_instructions,
            suggestion_title=suggestion_title,
            suggested_draft_id=request_fields.get("suggestedDraftId"),
            no_match_prefix=no_match_prefix,
        )

    async def _scope_blank_draft(
        self,
        *,
        role: str,
        case_summary: str,
        case_facts: str,
        source: str,
        lawyer_instructions: Optional[str],
        suggestion_title: Optional[str],
        suggested_draft_id: Optional[str],
        no_match_prefix: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Produce a fresh, template-less scoping session_state.

        Used by the kickoff path when no template is in play AND by the
        incompatible-template `proceed_from_scratch` recovery — the lawyer
        chose to drop the incompatible template and draft from the case
        context, so we generate scoping questions for the document type.
        """
        draft_title = suggestion_title or "New Draft"
        if source == "blank" and lawyer_instructions:
            draft_title = lawyer_instructions[:80]
        scoping_prompt = build_template_kickoff_prompt(
            role=role,
            case_summary=case_summary,
            case_facts_brief=case_facts,
            template_name="(no template — start from scratch)",
            template_text=(
                "(no template was provided. You MUST still produce the "
                "structured kickoff layout — the `message` field must "
                "contain BOTH `**Key Case Details Automatically "
                "Integrated:**` and `**Information Required to Complete "
                "the Draft:**` headers verbatim, with the auto-filled "
                "facts under the first header and AT LEAST THREE numbered "
                "titled scoping questions under the second header. The "
                "document type to draft is the DRAFT TITLE HINT above; "
                "infer the standard Indian-advocate skeleton for THAT "
                "document type from the DOCUMENT-TYPE REGISTRY — for a "
                "court filing that means court heading, party array, "
                "grounds, prayer and verification; for an advocate's "
                "letter (legal notice, reply notice, demand notice, "
                "cease-and-desist, employer letter) it means letterhead, "
                "reference and date, WITHOUT PREJUDICE, addressee block, "
                "SUBJECT line, numbered factual narrative, quoted "
                "contract clauses, itemised demand, deadline, "
                "consequences, reservation of rights and signature, and "
                "NEVER a court heading, prayer or verification — and "
                "produce the open questions "
                "needed to fill its case-variable slots. Do NOT reply "
                "with a single open-ended question or a chat-style "
                "paragraph; the structured layout is mandatory even "
                "when the requested document type is unusual.)"
            ),
            lawyer_instructions=lawyer_instructions,
            draft_title_hint=suggestion_title,
        )
        raw = await self._safe_llm_json(
            prompt=_with_on_record_note(scoping_prompt),
            system_instruction=TEMPLATE_KICKOFF_INSTRUCTION,
            temperature=0.4,
            max_tokens=12000,
        )
        parsed = _parse_json_object(raw) or {}
        message = (parsed.get("message") or "").strip()
        open_qs = self._normalize_open_questions(parsed.get("openQuestions"))
        gathered = parsed.get("gatheredFacts")
        if not isinstance(gathered, dict):
            gathered = {}
        # Malformed-output guard: the prompt mandates the
        # `**Information Required to Complete the Draft:**` header. If
        # the LLM returned a non-empty `message` that does NOT contain
        # that header (e.g. drifted to a single-question chat reply for
        # an unusual doc type), fall back to the deterministic
        # structured composer so the lawyer always sees a numbered
        # question block.
        if not message or "Information Required to Complete the Draft" not in message:
            message = self._compose_questions_message(open_qs, draft_title)
        # Prepend the "no template matched" note when the kickoff
        # decided the lawyer should be told their library was searched
        # but nothing fit.
        if no_match_prefix:
            message = f"{no_match_prefix}\n\n{message}"
        # SIM-237: a draft without a template may get an advocate block, so
        # with no case list the one advocate question is asked here too.
        listed_before = len(open_qs)
        open_qs, advocate_asked = self._advocate_kickoff_questions(
            open_qs, [], has_template=False
        )
        listed_qs = [q for q in open_qs if not adv.is_advocate_question(q)]
        if len(listed_qs) != listed_before:
            # Advocate questions were dropped: the message must not still
            # list them (it is the model's prose until rebuilt here).
            message = self._merge_full_questions_into_message(
                message, listed_qs, draft_title
            )
        if advocate_asked:
            message = self._append_advocate_question(message)

        return {
            "source": source or "blank",
            "template_id": None,
            "template_name": None,
            "suggested_draft_id": suggested_draft_id,
            "suggestion_title": suggestion_title,
            "draft_title": (parsed.get("draftTitle") or "").strip() or draft_title,
            "gathered_facts": gathered,
            "open_questions": open_qs,
            "stripped_context": [],
            "draft_status": "gathering_info" if open_qs else "ready",
            "incompatible": False,
            "current_draft_version": 0,
            "last_draft_document": None,
            "last_draft_markdown": "",
            "last_assistant_message": message,
            "created_at": datetime.utcnow().isoformat(),
        }

    # ------------------------------------------------------------------ followup

    async def _handle_followup(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        request_fields: Dict[str, Any],
        conversation_history: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Update gathered facts from the user's message; ask remaining questions or render."""
        # Incompatibility guard — when the kickoff flagged the chosen template
        # as fundamentally incompatible with the case, the lawyer's next reply
        # is a routing choice (proceed from scratch / change template /
        # cancel) OR a clarifying question about the options. Either way it
        # is NOT an answer to scoping questions, and falling through to the
        # render path here would silently produce a draft on a bare "ok".
        if session_state.get("incompatible"):
            return await self._handle_incompatible_reply(
                user_message=user_message,
                case_context=case_context,
                session_state=session_state,
                request_fields=request_fields,
                conversation_history=conversation_history,
            )

        open_qs = list(session_state.get("open_questions") or [])
        gathered = dict(session_state.get("gathered_facts") or {})
        gathered_before = dict(gathered)
        draft_title = session_state.get("draft_title") or "New Draft"

        # Map user's free-text response onto remaining open questions.
        # An answer the lawyer defers ("to be confirmed", "pending") comes
        # back as DEFERRED_ANSWER and is stored as a `<Title>` placeholder:
        # the question is settled, and the render keeps the gap visible.
        # SIM-237: the "which advocates" answer is read in code first and the
        # question is taken out of the mapper's list (the mapper is a model;
        # the message it gets is masked). A skip closes it; a reply that picks
        # no one is asked once more, then closes it too.
        advocate_answered = False
        advocate_consumed = False
        advocate_reask = False
        advocate_q: Optional[Dict[str, Any]] = None
        if any(adv.is_advocate_question(q) for q in open_qs):
            advocate_q = next(q for q in open_qs if adv.is_advocate_question(q))
            open_qs = [q for q in open_qs if not adv.is_advocate_question(q)]
            classified = await self._classify_advocate_reply(user_message)
            # "Draft now" ("proceed", "to be confirmed") closes the question;
            # a bare "yes" / "ok" is an answer to it, never "draft now".
            render_now = self._is_deferral_reply(user_message) or (
                self._is_render_now_reply(user_message)
                and not adv.is_bare_yes(user_message)
            )
            allow_reask = not session_state.get(ADVOCATE_REASKED_KEY) and not render_now
            advocate_answered, advocate_consumed, advocate_reask = (
                self._apply_advocate_answer(allow_reask=allow_reask, classified=classified)
            )
            # A "proceed" that closed the question is not new information: it
            # must still reach the render-now shortcut below.
            advocate_answered = (advocate_answered or advocate_consumed) and not (
                render_now and not advocate_answered
            )
            if advocate_reask:
                session_state[ADVOCATE_REASKED_KEY] = True

        deferred_count = 0
        if open_qs and (user_message or "").strip() and not advocate_consumed:
            mapping = await self._map_answers_to_questions(
                user_message=user_message,
                open_questions=open_qs,
            )
            labels = {q.get("id"): q.get("label") for q in open_qs}
            for qid, value in (mapping or {}).items():
                if not value or qid not in labels:
                    continue
                if value == self.DEFERRED_ANSWER:
                    gathered[qid] = self._deferred_placeholder(labels[qid], qid)
                    deferred_count += 1
                else:
                    # Stored state is never masked.
                    gathered[qid] = _unmask_turn(value)
        # Remaining open questions are those not in `gathered`.
        remaining = [q for q in open_qs if not gathered.get(q.get("id"))]
        gathered_anything_new = gathered != gathered_before or advocate_answered
        session_state["gathered_facts"] = gathered
        session_state["open_questions"] = remaining

        if advocate_reask and advocate_q is not None:
            # SIM-237: the reply picked no advocate and did not skip: ask the
            # one advocate question again (once), with whatever else is open.
            # Rendering now would sign the draft with nobody's details.
            session_state["open_questions"] = remaining + [advocate_q]
            parts = []
            if remaining:
                parts.append(self._compose_questions_message(remaining, draft_title))
            parts.append(adv.ADVOCATE_REASK_NOTICE)
            message = self._append_advocate_question("\n\n".join(parts))
            session_state["draft_status"] = "gathering_info"
            session_state["last_assistant_message"] = message
            return session_state

        if remaining:
            # Render-now shortcut: a turn that captured nothing new is the
            # lawyer telling us to finalise with what we have when it is
            #   - an ack / forward-action ("ok", "proceed", "draft it");
            #   - a deferral ("to be confirmed", "pending", "will share
            #     later") the mapper could not pin to individual questions;
            #   - or ANY non-question reply to a list already re-asked once.
            # The render prompt emits `<placeholder>` labels for unanswered
            # slots (CONSTRAINTS in `build_draft_render_prompt`). Without
            # the last two the bot re-asked the same list on every reply to
            # a lawyer who had said, item by item, that the values were not
            # yet available.
            unproductive_turns = int(session_state.get("unproductive_question_turns") or 0)
            if not gathered_anything_new:
                reason = None
                if self._is_render_now_reply(user_message):
                    reason = "render_now"
                elif self._is_deferral_reply(user_message):
                    reason = "deferral"
                elif unproductive_turns >= 1 and not self._is_question_reply(user_message):
                    reason = "repeat_ask"
                if reason:
                    logger.info(
                        "drafting rendering with placeholders reason={} open_questions={}",
                        reason,
                        len(remaining),
                    )
                    session_state["unproductive_question_turns"] = 0
                    return await self._render_and_attach(
                        case_context=case_context,
                        session_state=session_state,
                        lawyer_instructions=(user_message or "").strip() or None,
                        mode_override=None,
                    )
                session_state["unproductive_question_turns"] = unproductive_turns + 1
            else:
                session_state["unproductive_question_turns"] = 0
            message = self._compose_questions_message(remaining, draft_title)
            session_state["draft_status"] = "gathering_info"
            session_state["last_assistant_message"] = message
            return session_state

        session_state["unproductive_question_turns"] = 0
        if deferred_count:
            logger.info(
                "drafting rendering with placeholders reason=deferred_answers deferred={}",
                deferred_count,
            )

        # All slots filled — render the final draft.
        return await self._render_and_attach(
            case_context=case_context,
            session_state=session_state,
            lawyer_instructions=(user_message or "").strip() or None,
            mode_override=None,
        )

    # Vocabulary used to detect "render now / proceed with what you
    # have" intent mid-scoping. Reused inside `_handle_followup` so a
    # bare "ok" / "proceed" / "go ahead" breaks the question-loop and
    # emits the draft with `<placeholder>` labels for missing slots.
    # The post-draft `_is_post_draft_acknowledgement` is also accepted
    # so any of "ok", "thanks", "looks good" trigger the shortcut.
    _RENDER_NOW_PHRASES = frozenset(
        {
            "proceed", "go ahead", "draft it", "draft it now",
            "render it", "render now", "just do it", "do it",
            "make it", "make the draft", "create the draft",
            "finish", "finalize", "finalise", "wrap it up",
            "go for it", "let's go", "lets go",
        }
    )

    # Sentinel the answer mapper returns for a question the lawyer deferred.
    DEFERRED_ANSWER = "__DEFERRED__"

    # "Not available yet" wording. Matched only on a turn whose answers
    # mapped to nothing, so a real answer that happens to contain "pending"
    # ("a suit is pending in Delhi") is never mistaken for a deferral.
    _DEFERRAL_RE = re.compile(
        r"\b("
        r"to be (?:confirmed|verified|provided|obtained|calculated|determined|shared|"
        r"supplied|added|filled|decided|finali[sz]ed|ascertained)"
        r"|tbc|tbd|tba|pending|not (?:yet )?(?:available|known|confirmed|ready)"
        r"|(?:will|shall|would) (?:share|provide|confirm|send|update|give|add)\b.{0,30}\blater"
        r"|(?:don'?t|do not|doesn'?t|does not) have (?:it|them|these|this|those)"
        r"|leave (?:it |them |these |those )?(?:blank|empty|as placeholders?)"
        r"|(?:use|keep|with) placeholders?"
        r")\b",
        re.IGNORECASE,
    )

    @classmethod
    def _is_deferral_reply(cls, text: str) -> bool:
        """True iff the reply says the asked-for values are not available yet."""
        return bool(cls._DEFERRAL_RE.search(text or ""))

    @staticmethod
    def _is_question_reply(text: str) -> bool:
        """True iff the reply is a clarifying question rather than an answer.

        A question ("what do you mean by GMV?") must get the list again, not
        a draft, so it never counts toward the repeat-ask render.
        """
        return (text or "").strip().endswith("?")

    @staticmethod
    def _deferred_placeholder(label: Any, qid: Any) -> str:
        """`<Title>` for a deferred question, from its "Title: question" label."""
        title = str(label or "").split(":", 1)[0].strip().strip("*").strip()
        if not title:
            title = str(qid or "").replace("_", " ").strip() or "to be confirmed"
        return f"<{title}>"

    @classmethod
    def _is_render_now_reply(cls, text: str) -> bool:
        """True iff the message is "render now / proceed" intent.

        Accepts:
          - Any reply caught by `_is_post_draft_acknowledgement`
            ("ok" / "thanks" / "looks good" / "yes" / ...).
          - Any tight render-now phrase from `_RENDER_NOW_PHRASES`.
        """
        raw = (text or "").strip()
        if not raw:
            return False
        if cls._is_post_draft_acknowledgement(raw):
            return True
        normalised = cls._normalize_ack_text(raw)
        return normalised in cls._RENDER_NOW_PHRASES

    @staticmethod
    def _set_template_aside(
        target: Dict[str, Any],
        session_state: Dict[str, Any],
        request_fields: Optional[Dict[str, Any]],
    ) -> None:
        """Remember the template the lawyer set aside, so the frontend's
        re-sent templateId on the next message does not restart the session."""
        template_id = (
            session_state.get("template_id")
            or (request_fields or {}).get("templateId")
            or session_state.get("set_aside_template_id")
            or ""
        ).strip()
        if template_id:
            target["set_aside_template_id"] = template_id

    async def _handle_incompatible_reply(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        request_fields: Dict[str, Any],
        conversation_history: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Route the lawyer's reply after the kickoff flagged the template as incompatible.

        The kickoff asked: (a) draft from a fresh structure, (b) upload a
        different template, or (c) cancel. This handler classifies the reply
        and dispatches. Drafting never renders from here — it only resumes
        once the lawyer has chosen (a) AND answered the fresh scoping
        questions on a subsequent turn.

        When the lawyer asks a clarifying question or pushes back on a
        suggestion ("what are the other options?", "no, not criminal
        complaint"), the handler delegates to a contextual chat reply
        instead of re-emitting the canned options block — robotic
        repetition is what was making the bot feel like a static FAQ
        rather than a real assistant.
        """
        history = conversation_history or []
        text = (user_message or "").strip()
        draft_title = session_state.get("draft_title") or "New Draft"

        # Deterministic option-letter pre-check — runs FIRST. A bare "a" /
        # "(a)" / "option a" reply is unambiguously a routing choice; the
        # LLM classifier was observed mis-reading single-letter "a" as the
        # English article and defaulting to acknowledge_only. This regex
        # check is free, instant, and reliable for the common path.
        inferred_doc_type = ""
        option_intent = self._classify_option_letter_reply(text)
        if option_intent is not None:
            intent = option_intent
        elif not text or self._is_post_draft_acknowledgement(text):
            # Fast-path: pure acknowledgement (empty / "ok" / "thanks" / ...).
            # Reuse the existing detector so the vocabulary stays consistent
            # with the post-draft acknowledgement path and saves an LLM
            # round-trip on the most common reply.
            intent = "acknowledge_only"
        else:
            classifier_result = await self._classify_incompatible_intent(text)
            intent = classifier_result.get("intent") or "clarifying_question"
            inferred_doc_type = (classifier_result.get("document_type") or "").strip()

        if intent == "proceed_from_scratch":
            role = (case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper()
            case_summary = case_context.get("case_summary") or ""
            case_facts = case_context.get("case_facts_brief") or ""
            # If the lawyer named a specific document type (e.g. "draft
            # the legal notice"), use that as the new suggestion title so
            # the scoping flow produces questions for the right document.
            # Otherwise fall back to the existing draft title (which came
            # from the original kickoff suggestion / option-(a) path).
            suggestion_title = (
                inferred_doc_type
                or session_state.get("suggestion_title")
                or draft_title
            )
            # Pass the lawyer's free-text reply as `lawyer_instructions`
            # only when they explicitly named the document — that way the
            # scoping prompt sees the verbatim intent and tailors the
            # questions to it. For option-letter / bare-affirmative paths,
            # there is no useful free-text instruction to forward.
            lawyer_instructions = text if inferred_doc_type else None
            new_state = await self._scope_blank_draft(
                role=role,
                case_summary=case_summary,
                case_facts=case_facts,
                source="blank",
                lawyer_instructions=lawyer_instructions,
                suggestion_title=suggestion_title,
                suggested_draft_id=session_state.get("suggested_draft_id"),
            )
            # Preserve session identity so persistence updates the same row.
            for k in ("actionable_id", "user_id", "workspace_id", "created_at"):
                if session_state.get(k):
                    new_state[k] = session_state[k]
            self._set_template_aside(new_state, session_state, request_fields)
            return new_state

        if intent == "change_template":
            self._set_template_aside(session_state, session_state, request_fields)
            session_state["template_id"] = None
            session_state["template_name"] = None
            session_state["incompatible"] = False
            session_state["draft_status"] = "analyzing"
            session_state["open_questions"] = []
            session_state["last_assistant_message"] = (
                "Understood. Please upload a template that fits this "
                "matter (for example, a Bail Application format from your "
                "library) and I will analyse it against the case context."
            )
            return session_state

        if intent == "cancel":
            self._set_template_aside(session_state, session_state, request_fields)
            session_state["template_id"] = None
            session_state["template_name"] = None
            session_state["incompatible"] = False
            session_state["draft_status"] = "gathering_info"
            session_state["open_questions"] = []
            session_state["last_assistant_message"] = (
                "Drafting session cancelled. Let me know any time when "
                "you would like to start a new draft."
            )
            return session_state

        if intent == "clarifying_question":
            # The lawyer is engaging with the choice — asking what an
            # option means, pushing back on a suggestion, exploring
            # alternatives. Route to a contextual chat reply that
            # actually responds to what they said and ends with a soft
            # re-offer of (a)/(b)/(c). The deterministic letter pre-check
            # still fires on their NEXT turn so picking an option remains
            # instant.
            return await self._handle_incompatible_clarification(
                user_message=text,
                case_context=case_context,
                session_state=session_state,
                conversation_history=history,
            )

        # acknowledge_only (fast-path only — pure "ok" / "thanks" etc.).
        # The LLM no longer returns this label; the deterministic ack
        # check is the sole route into this branch, so a one-line
        # restatement is appropriate.
        session_state["draft_status"] = "analyzing"
        session_state["open_questions"] = []
        session_state["last_assistant_message"] = (
            self._build_incompatible_options_message(draft_title)
        )
        return session_state

    # ------------------------------------------------------------- missing template

    def _compose_missing_template_message(
        self, deleted_name: str, similar_name: Optional[str]
    ) -> str:
        """Inform the lawyer their matched template was removed and offer the
        recovery options (use similar / upload / draft from case file)."""
        name = (deleted_name or "the matched template").strip()
        lines = [
            f"The template **'{name}'** matched to this draft has been removed "
            f"from your workspace.",
            "",
            "**How would you like to proceed?**",
            "",
        ]
        opts: List[str] = []
        if similar_name:
            opts.append(
                f"**Use '{similar_name}'** from your library — I'll draft using it."
            )
        opts.append("**Upload a template** that fits this matter.")
        opts.append("**Draft from your case file** without a template.")
        for letter, opt in zip("abc", opts):
            lines.append(f"{letter}) {opt}")
        lines.append("")
        lines.append(
            "Reply with **(a)**, **(b)**, or **(c)** — or tell me in your own words."
        )
        return "\n".join(lines)

    async def _build_missing_template_choice(
        self,
        *,
        user_id: str,
        request_fields: Dict[str, Any],
        suggestion_title: Optional[str],
        suggestion_description: str,
        user_message: str,
    ) -> Dict[str, Any]:
        """Build the routing turn shown when a suggested-draft click points at a
        deleted template: find a similar template, offer the choices, and wait
        for the lawyer's reply (handled by `_handle_template_choice_reply`)."""
        deleted_name = (
            (request_fields.get("templateOriginalName") or "").strip()
            or (suggestion_title or "").strip()
            or "the matched template"
        )
        similar_id: Optional[str] = None
        similar_name: Optional[str] = None
        try:
            similar, _size, _candidates = await self._find_matching_template_for_suggestion(
                user_id=user_id,
                suggestion_title=suggestion_title or "",
                suggestion_description=suggestion_description or "",
                fallback_text=(user_message or "").strip(),
            )
        except Exception as exc:
            logger.warning("missing-template similar search failed: {}", exc)
            similar = None
        if similar:
            similar_id = (similar.get("template_id") or "").strip() or None
            similar_name = (similar.get("name") or "").strip() or None

        options: List[str] = []
        if similar_name:
            options.append(f"Use '{similar_name}'")
        options.append("Upload a template")
        options.append("Draft from the case file")

        logger.info(
            "Missing-template choice offered (deleted={!r}, similar={!r}, user={})",
            deleted_name,
            similar_name or "(none)",
            (user_id or "")[:12],
        )
        return {
            "source": "suggestedDraft",
            "template_id": None,
            "template_name": None,
            "suggested_draft_id": request_fields.get("suggestedDraftId"),
            "suggestion_title": suggestion_title,
            "suggestion_description": suggestion_description,
            "draft_title": suggestion_title or "New Draft",
            "gathered_facts": {},
            "open_questions": [],
            "draft_status": "analyzing",
            "incompatible": False,
            "awaiting_template_choice": True,
            "missing_template_name": deleted_name,
            "similar_template_id": similar_id,
            "similar_template_name": similar_name,
            "last_offered_options": options,
            "current_draft_version": 0,
            "last_draft_document": None,
            "last_draft_markdown": "",
            "last_assistant_message": self._compose_missing_template_message(
                deleted_name, similar_name
            ),
            "created_at": datetime.utcnow().isoformat(),
        }

    def _classify_template_choice(self, text: str, has_similar: bool) -> str:
        """Classify the lawyer's reply to the missing-template offer →
        use_similar | upload | from_scratch | clarify. Deterministic; the
        letter map shifts when there is no 'similar' option."""
        t = (text or "").strip().lower()
        if not t:
            return "clarify"
        m = re.match(r"^\(?\s*([abc])\s*\)?$", t) or re.match(r"^option\s+([abc])\b", t)
        letter = m.group(1) if m else None
        if has_similar:
            letter_map = {"a": "use_similar", "b": "upload", "c": "from_scratch"}
        else:
            letter_map = {"a": "upload", "b": "from_scratch"}
        if letter and letter in letter_map:
            return letter_map[letter]
        if "upload" in t:
            return "upload"
        if any(
            w in t for w in (
                "scratch", "case file", "from the case", "without", "blank", "fresh",
            )
        ):
            return "from_scratch"
        if has_similar and any(
            w in t for w in ("use", "similar", "that one", "use it", "go with")
        ):
            return "use_similar"
        if has_similar and self._is_pure_affirmation(t):
            return "use_similar"
        if self._is_pure_negation(t):
            return "from_scratch"
        return "clarify"

    async def _handle_template_choice_reply(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        request_fields: Dict[str, Any],
        conversation_history: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Route the lawyer's reply to the missing-template offer."""
        text = (user_message or "").strip()
        similar_id = (session_state.get("similar_template_id") or "").strip()
        similar_name = session_state.get("similar_template_name") or ""
        suggestion_title = (
            session_state.get("suggestion_title")
            or session_state.get("draft_title")
            or ""
        )
        user_id = (
            (request_fields.get("userId") or "").strip()
            or (session_state.get("user_id") or "").strip()
        )
        intent = self._classify_template_choice(text, has_similar=bool(similar_id))

        def _clear_choice(state: Dict[str, Any]) -> None:
            for k in (
                "awaiting_template_choice", "missing_template_name",
                "similar_template_id", "similar_template_name",
                "last_offered_options",
            ):
                state.pop(k, None)

        if intent == "use_similar" and similar_id:
            _clear_choice(session_state)
            if suggestion_title:
                self._remember_prematch(user_id, suggestion_title, similar_id)
            new_state = await self._handle_kickoff(
                user_message=user_message,
                case_context=case_context,
                request_fields={
                    **(request_fields or {}),
                    "source": "template",
                    "templateId": similar_id,
                    "suggestionTitle": suggestion_title,
                    "suggestedDraftId": session_state.get("suggested_draft_id"),
                },
            )
            for k in ("actionable_id", "user_id", "workspace_id", "created_at"):
                if session_state.get(k):
                    new_state[k] = session_state[k]
            return new_state

        if intent == "upload":
            _clear_choice(session_state)
            session_state["draft_status"] = "analyzing"
            session_state["open_questions"] = []
            session_state["last_assistant_message"] = (
                "Understood. Please upload a template that fits this matter and "
                "I will analyse it against the case context. You can also open a "
                "template directly from your library."
            )
            return session_state

        if intent == "from_scratch":
            _clear_choice(session_state)
            role = (case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper()
            new_state = await self._scope_blank_draft(
                role=role,
                case_summary=case_context.get("case_summary") or "",
                case_facts=case_context.get("case_facts_brief") or "",
                source="blank",
                lawyer_instructions=None,
                suggestion_title=suggestion_title or None,
                suggested_draft_id=session_state.get("suggested_draft_id"),
            )
            for k in ("actionable_id", "user_id", "workspace_id", "created_at"):
                if session_state.get(k):
                    new_state[k] = session_state[k]
            return new_state

        # clarify / unknown — re-offer the same options.
        session_state["draft_status"] = "analyzing"
        session_state["last_assistant_message"] = self._compose_missing_template_message(
            session_state.get("missing_template_name") or "the matched template",
            similar_name or None,
        )
        return session_state

    async def _handle_incompatible_clarification(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        conversation_history: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Conversational reply when the lawyer asks about the options.

        Uses `DRAFTING_CHAT_INSTRUCTION` so the reply is chat-shaped (no
        court scaffolding) and uses `build_chat_reply_prompt` for the
        case context + recent transcript. A task-block addendum tells
        the model about the incompatible state, the three options, and
        the template name, and asks it to engage with the lawyer's
        message and close with a brief re-offer of choices — without
        copy-pasting the canned options block.

        State stays `incompatible=True` and `draft_status="analyzing"`
        — drafting still requires the lawyer to pick (a)/(b)/(c) on a
        later turn.
        """
        role = (case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper()
        case_summary = case_context.get("case_summary") or ""
        case_facts = case_context.get("case_facts_brief") or ""
        template_name = (session_state.get("template_name") or "(uploaded template)").strip()
        draft_title = session_state.get("draft_title") or "this matter"

        base_prompt = build_chat_reply_prompt(
            role=role,
            case_summary=case_summary,
            case_facts_brief=case_facts,
            conversation_history=conversation_history,
            user_message=user_message,
        )
        addendum = (
            "\n\nADDITIONAL CONTEXT FOR THIS REPLY:\n"
            f"You previously diagnosed the uploaded template "
            f"'{template_name}' as fundamentally incompatible with this "
            f"matter (intended draft: {draft_title}) and offered three "
            "options:\n"
            "  (a) Draft from a fresh structure using the case context — "
            "the uploaded template is set aside.\n"
            "  (b) Upload a different template that fits this matter.\n"
            "  (c) Cancel this drafting session.\n\n"
            "The lawyer has now sent the message shown above. They have "
            "NOT yet picked an option — they are asking a question, "
            "exploring alternatives, pushing back on a suggestion, or "
            "expressing some other concern.\n\n"
            "Reply naturally, like a real assistant: \n"
            "  - Address what they actually said. If they asked what an "
            "option means, explain it. If they rejected a document type "
            "(e.g. \"not a criminal complaint\"), suggest 2–3 concrete "
            "document alternatives that fit the case (legal/demand "
            "notice, civil plaint, affidavit, written statement, "
            "anticipatory bail application, etc.).\n"
            "  - Do NOT copy-paste the original options block verbatim. "
            "Vary the wording. Keep it short and human.\n"
            "  - END the reply with a brief, single-paragraph re-offer "
            "of the choice — phrase it differently each time. For "
            "example: \"Just tell me which of these you'd like and I'll "
            "start — or upload a fitting template, or say 'cancel' if "
            "you'd rather stop here.\"\n"
            "  - Do NOT produce any court-filing scaffolding (no court "
            "heading, no \"MOST RESPECTFULLY SHOWETH\", no signature "
            "block). This is a chat turn, not a draft."
        )
        prompt = base_prompt + addendum

        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=DRAFTING_CHAT_INSTRUCTION,
                temperature=0.5,
                max_tokens=12000,
            )
        except Exception as e:
            logger.error("Incompatible-clarification LLM call failed: {}", e)
            session_state["draft_status"] = "analyzing"
            session_state["open_questions"] = []
            session_state["last_assistant_message"] = (
                self._build_incompatible_options_message(draft_title)
            )
            return session_state

        reply = _strip_code_fences(raw).strip()
        if not reply:
            session_state["draft_status"] = "analyzing"
            session_state["open_questions"] = []
            session_state["last_assistant_message"] = (
                self._build_incompatible_options_message(draft_title)
            )
            return session_state

        # Stay in the incompatible/analyzing state — the lawyer has not
        # yet chosen (a)/(b)/(c). The deterministic letter pre-check
        # will fire instantly on their next turn if they pick one.
        session_state["draft_status"] = "analyzing"
        session_state["open_questions"] = []
        session_state["last_assistant_message"] = reply
        return session_state

    _OPTION_INTENT_BY_LETTER = {
        "a": "proceed_from_scratch",
        "b": "change_template",
        "c": "cancel",
    }

    @classmethod
    def _classify_option_letter_reply(cls, text: str) -> Optional[str]:
        """Deterministic match for the lawyer picking option (a) / (b) / (c).

        Returns the corresponding intent, or None if the reply does not
        look like an option-letter selection. Runs BEFORE the LLM
        classifier in `_handle_incompatible_reply` because the LLM has
        been observed to mis-read a bare "a" as the English article and
        default to `acknowledge_only`. Matches:
            "a"  "A"  "(a)"  "a)"  "a."  "a:"
            "option a"  "choice a"  "select a"
            "a - draft from scratch"  "a, draft from scratch"
            "go with a"  "let's go with a"  "pick a"
        Anything more complex is left to the LLM.
        """
        raw = (text or "").strip()
        if not raw or len(raw) > 80:
            return None
        # Lowercase and strip surrounding punctuation / quotes / brackets.
        t = re.sub(r"^[\s\"'`(\[{]+", "", raw.lower())
        t = re.sub(r"[\s\"'`)\]}.,!?:;]+$", "", t)
        if not t:
            return None
        # Pure single letter — most common path.
        if t in cls._OPTION_INTENT_BY_LETTER:
            return cls._OPTION_INTENT_BY_LETTER[t]
        # "option a" / "choice a" / "select a" / "pick a" / "go with a" /
        # "let's go with a" / "i pick a" — match a single trailing letter.
        m = re.match(
            r"^(?:option|choice|select|pick|go with|let's go with|i pick|"
            r"i choose|i'll go with|go for)\s+\(?([abc])\)?$",
            t,
        )
        if m:
            return cls._OPTION_INTENT_BY_LETTER[m.group(1)]
        # "a - draft from scratch" / "a) draft from scratch" / "a, draft" —
        # the letter is the first token followed by a separator (`)`, `-`,
        # `—`, `,`, or `:`) and then an explanatory phrase. The `)` is
        # included in the separator class itself so the optional opening
        # `(` (already stripped by the lead-strip above for the "(a) …"
        # variant) does not need a matching closing `)`.
        m = re.match(r"^\(?([abc])\s*[-—,:)]\s*\S", t)
        if m:
            return cls._OPTION_INTENT_BY_LETTER[m.group(1)]
        return None

    # Greeting vocabulary used to short-circuit the per-turn intent
    # classifier. The LLM was observed mis-classifying a bare "hi" as a
    # draft_request because the workspace case context contained
    # drafting-relevant data — it inferred "they probably want to draft
    # the case I see in context". A bare greeting must NEVER infer
    # drafting intent; it routes straight to the chat handler.
    _GREETING_TOKENS = frozenset(
        {
            "hi", "hii", "hiii", "hello", "hellow", "hey", "heyy", "hola",
            "yo", "sup", "howdy", "namaste", "namaskar", "salaam",
            "good", "morning", "afternoon", "evening", "night",
            "greetings", "gm", "ga", "gn",
        }
    )

    # Tokens that may legitimately appear alongside a greeting without
    # turning it into a drafting request: "hi there", "hello team",
    # "good morning ji", "hey assistant", etc. We do NOT include any
    # verbs here — "hi draft" would NOT match.
    _GREETING_ATTENDANTS = frozenset(
        {
            "there", "ji", "sir", "madam", "team", "assistant", "ai",
            "bot", "all", "everyone", "folks", "buddy", "friend",
        }
    )

    @classmethod
    def _is_greeting(cls, text: str) -> bool:
        """True iff the message is a bare greeting / salutation.

        Matches "hi", "hello", "hey", "good morning", "namaste",
        "hi there", "good evening ji", etc. Anything longer than a short
        salutation, or containing tokens outside the greeting vocabulary,
        is left to the LLM. This is intentionally narrow — when in doubt
        return False; the LLM still has the safe default of
        chat_question.
        """
        raw = (text or "").strip()
        if not raw or len(raw) > 40:
            return False
        # Drop emoji and punctuation, keep letters / digits / whitespace.
        cleaned = re.sub(r"[^\w\s']", " ", raw.lower(), flags=re.UNICODE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            return False
        tokens = [t for t in cleaned.split() if t]
        if not tokens:
            return False
        # All tokens must be greetings or attendants. Anything else
        # ("draft", "fir", "complaint", a question word) makes this not
        # a pure greeting and falls through to the LLM.
        return all(
            tok in cls._GREETING_TOKENS or tok in cls._GREETING_ATTENDANTS
            for tok in tokens
        )

    # ------------------------------------------------------------------
    # Translate-intent detector — handles "translate in hindi" / "in
    # marathi please" / "hindi" replies. Runs after a draft has been
    # delivered (draft_status == "ready") so we can route them to the
    # dedicated translation handler rather than a chat or revision turn.
    # ------------------------------------------------------------------

    _TRANSLATABLE_LANGUAGES: Dict[str, str] = {
        # Indian languages (lowercase trigger -> canonical English name)
        "hindi": "Hindi",
        "marathi": "Marathi",
        "bengali": "Bengali",
        "bangla": "Bengali",
        "tamil": "Tamil",
        "telugu": "Telugu",
        "gujarati": "Gujarati",
        "punjabi": "Punjabi",
        "kannada": "Kannada",
        "malayalam": "Malayalam",
        "urdu": "Urdu",
        "odia": "Odia",
        "oriya": "Odia",
        "assamese": "Assamese",
        "sanskrit": "Sanskrit",
        "english": "English",
        # Common international languages (kept small intentionally)
        "french": "French",
        "spanish": "Spanish",
        "german": "German",
        "arabic": "Arabic",
        "mandarin": "Mandarin Chinese",
        "chinese": "Mandarin Chinese",
        "portuguese": "Portuguese",
        "russian": "Russian",
        "japanese": "Japanese",
    }

    # Verbs and nouns that signal a translation request.
    _TRANSLATE_VERBS = frozenset(
        {"translate", "translation", "convert", "render", "rewrite"}
    )

    @classmethod
    def _extract_translate_target(cls, text: str) -> Optional[str]:
        """Return canonical target-language name for a translate request.

        Returns None when the message is not a translate request, or when
        no language in `_TRANSLATABLE_LANGUAGES` is mentioned. Conservative
        on length: longer messages without an explicit translate-verb are
        rejected so phrases like "the hindi name of the accused is …"
        do NOT trigger translation.

        Matches:
            "translate in hindi"           "translate to marathi"
            "translate this to tamil"      "translate it into bengali"
            "convert to hindi"             "rewrite in tamil"
            "in hindi please"              "hindi translation"
            "hindi version"                "hindi"  (short standalone)
            "translate back to english"    "back to english"
        """
        raw = (text or "").strip()
        if not raw or len(raw) > 120:
            return None
        # Lowercase + drop punctuation; keep letters/digits/whitespace.
        cleaned = re.sub(r"[^\w\s'-]", " ", raw.lower(), flags=re.UNICODE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            return None
        tokens = [t for t in cleaned.split() if t]
        if not tokens:
            return None

        # Find the first language mention.
        lang_tokens = [t for t in tokens if t in cls._TRANSLATABLE_LANGUAGES]
        if not lang_tokens:
            return None
        target = cls._TRANSLATABLE_LANGUAGES[lang_tokens[0]]

        # Strict path: any explicit translate-verb anywhere → accept.
        if any(t in cls._TRANSLATE_VERBS for t in tokens):
            return target

        # Short-message path: ≤ 4 tokens, all of them either the
        # language, "in"/"to"/"into", "please"/"please"/"version"/
        # "back"/"now". Catches "hindi", "in hindi", "hindi please",
        # "back to english".
        if len(tokens) <= 4:
            allowed = (
                set(cls._TRANSLATABLE_LANGUAGES.keys())
                | {
                    "in", "to", "into", "as", "please", "version",
                    "back", "now", "the", "language", "translation",
                }
            )
            if all(t in allowed for t in tokens):
                return target

        # Otherwise the language token appears inside a longer message
        # without a translate verb — reject (e.g. "the hindi name of
        # the accused is Ravi").
        return None

    # ------------------------------------------------------------------
    # Ordinal-reference resolver — handles replies like "do the third
    # one" / "option 2" / "3rd please" that pick an item from a numbered
    # or bulleted list the assistant just produced. Runs BEFORE the LLM
    # classifier so the common case never costs a round-trip and never
    # mis-routes to chat_question.
    # ------------------------------------------------------------------

    # Only true ordinal forms here. Cardinals ("one", "two", ...) are
    # deliberately omitted because they collide with positional uses of
    # "one" ("the third one", "first one", "do the 2nd one") and
    # generic uses ("any of them is fine, do one"). Cardinal-only
    # picks like "ok 3" still route via the digit-only fallback below.
    _ORDINAL_WORD_TO_INDEX = {
        "first": 1, "1st": 1,
        "second": 2, "2nd": 2,
        "third": 3, "3rd": 3,
        "fourth": 4, "4th": 4,
        "fifth": 5, "5th": 5,
        "sixth": 6, "6th": 6,
        "seventh": 7, "7th": 7,
        "eighth": 8, "8th": 8,
        "ninth": 9, "9th": 9,
        "tenth": 10, "10th": 10,
    }

    @classmethod
    def _extract_ordinal_index(cls, text: str) -> Optional[int]:
        """Return the 1-based list position the user is picking, or None.

        Matches single-list-item picks like:
            "do the third one"     "the 3rd one"      "3rd please"
            "option 2"             "number 2"         "#3"
            "let's do the third"   "go with #3"       "pick option 4"
            "ok the second"        "yes, option 1"    "last one"
        Anything more complex (multiple ordinals, or a sentence with
        unrelated drafting verbs) is left to the LLM.
        """
        raw = (text or "").strip()
        if not raw or len(raw) > 120:
            return None
        # Lowercase, strip outer quotes/brackets, collapse whitespace.
        t = re.sub(r"^[\s\"'`(\[{]+", "", raw.lower())
        t = re.sub(r"[\s\"'`)\]}.,!?:;]+$", "", t)
        if not t:
            return None
        # Strip leading filler acknowledgements so "ok do the third one"
        # reduces to "do the third one".
        t = re.sub(
            r"^(?:ok(?:ay)?|sure|yes|yeah|yep|alright|right)[\s,]+",
            "",
            t,
        )

        # "last" → the last item in the list. We resolve that against
        # the actual list length at the call site (return a sentinel
        # negative number that the caller maps to len(items)).
        if re.fullmatch(r"(?:the\s+)?last(?:\s+one)?", t):
            return -1  # sentinel: last
        if re.fullmatch(r"(?:do|pick|select|take|use|go\s+with)?\s*(?:the\s+)?last(?:\s+one)?", t):
            return -1

        # "#3" / "no. 3" / "no 3" / "number 3" / "option 3" / "choice 3"
        # Allow the keyword to appear anywhere — `#` does not produce a
        # `\b` after whitespace, so use `(?:^|\s|\b)` instead.
        m = re.search(
            r"(?:^|\s|\b)(?:#|no\.?|number|option|choice|pick|item)\s*(\d{1,2})\b",
            t,
        )
        if m:
            n = int(m.group(1))
            if 1 <= n <= 10:
                return n

        # Word/ordinal form anywhere in a short message:
        # "third", "the third one", "let's do the third", "go for fifth".
        for word, idx in cls._ORDINAL_WORD_TO_INDEX.items():
            # Word-boundary match so "first" does not match inside
            # "firstly". Already lowercase by this point.
            if re.search(rf"\b{re.escape(word)}\b", t):
                # Reject if the message also mentions an explicit
                # alternative number — ambiguous.
                if sum(
                    1 for w in cls._ORDINAL_WORD_TO_INDEX
                    if re.search(rf"\b{re.escape(w)}\b", t)
                ) > 1:
                    return None
                return idx

        # Bare standalone digit like "3" or "ok 3".
        m = re.fullmatch(r"(?:do\s+|pick\s+|select\s+|take\s+)?(\d{1,2})", t)
        if m:
            n = int(m.group(1))
            if 1 <= n <= 10:
                return n
        return None

    # Numbered-list line patterns we recognise in assistant history:
    #   "1. Item title — desc"   "1) Item title"   "*   **Title:** desc"
    #   "- Title: desc"          "**1. Title:** desc"
    _LIST_LINE_PATTERNS = [
        # "**1. Title:** ..." (Markdown bold-numbered titles)
        re.compile(r"^\s*\*\*(\d{1,2})\.\s+([^*]+?)\*\*\s*(.*)$"),
        # "1. Title — ..."  "1. Title: ..."  "1) Title …"
        re.compile(r"^\s*(\d{1,2})[.)]\s+(.+)$"),
        # "* Title — ..." or "- Title — ..." (bulleted lists)
        re.compile(r"^\s*[*\-]\s+(.+)$"),
    ]

    @classmethod
    def _extract_list_items_from_history(
        cls,
        conversation_history: List[Dict[str, Any]],
    ) -> List[str]:
        """Return the bulleted / numbered items from the assistant's
        most recent message that contains a list, in order.

        Each item is the raw text after the list marker. Returns [] if
        no recent assistant message contains a list.
        """
        if not conversation_history:
            return []
        # Walk backwards through history; the most recent assistant turn
        # that contains a list wins.
        for turn in reversed(conversation_history):
            if not isinstance(turn, dict):
                continue
            who = (turn.get("role") or "").strip().lower()
            if who not in {"assistant", "ai", "bot", "model"}:
                continue
            content = (turn.get("content") or "").strip()
            if not content:
                continue

            numbered_items: List[Tuple[int, str]] = []
            bulleted_items: List[str] = []
            for raw_line in content.splitlines():
                line = raw_line.rstrip()
                if not line:
                    continue

                m_bold = cls._LIST_LINE_PATTERNS[0].match(line)
                if m_bold:
                    n = int(m_bold.group(1))
                    title = m_bold.group(2).strip()
                    rest = (m_bold.group(3) or "").strip()
                    item = title if not rest else f"{title} {rest}"
                    numbered_items.append((n, item))
                    continue

                m_num = cls._LIST_LINE_PATTERNS[1].match(line)
                if m_num:
                    n = int(m_num.group(1))
                    numbered_items.append((n, m_num.group(2).strip()))
                    continue

                m_bul = cls._LIST_LINE_PATTERNS[2].match(line)
                if m_bul:
                    bulleted_items.append(m_bul.group(1).strip())
                    continue

            if numbered_items:
                # Sort by the number the assistant emitted, in case the
                # list is interleaved with prose. De-dupe positions.
                seen: Dict[int, str] = {}
                for n, item in numbered_items:
                    seen.setdefault(n, item)
                return [seen[k] for k in sorted(seen.keys())]
            if bulleted_items and len(bulleted_items) >= 2:
                return bulleted_items
        return []

    @staticmethod
    def _clean_list_item_to_doc_type(item: str) -> str:
        """Strip a leading bold/colon title prefix from a list item to a
        canonical document-type label.

        Examples:
            "**Regular Bail Application:** A petition under …"
                -> "Regular Bail Application"
            "Regular Bail Application — A petition …"
                -> "Regular Bail Application"
            "Application for Production of Documents under Section 94"
                -> "Application for Production of Documents under Section 94"
        """
        text = (item or "").strip()
        if not text:
            return ""
        # Markdown bold prefix: "**Title:** rest" or "**Title** rest"
        m = re.match(r"^\*\*([^*]+?)\*\*\s*[:—\-]?\s*(.*)$", text)
        if m:
            title = m.group(1).strip().rstrip(":").strip()
            if title:
                return title
        # Plain "Title: rest" or "Title — rest" / "Title - rest"
        m = re.match(r"^([^:—\-]{3,80})\s*[:—\-]\s+\S", text)
        if m:
            return m.group(1).strip()
        # Otherwise return the first ~80 chars trimmed at a sentence
        # boundary so the doc type is at least short.
        sentence = re.split(r"[.!?]", text, maxsplit=1)[0]
        return sentence.strip()[:80].rstrip()

    @classmethod
    def _resolve_ordinal_reference(
        cls,
        user_message: str,
        conversation_history: List[Dict[str, Any]],
    ) -> Optional[str]:
        """Detect "do the third one"-style picks; return resolved doc type.

        Returns the canonical document-type string when the message is
        an ordinal reference AND the recent assistant history contains a
        list at that position. Returns None otherwise — the LLM
        classifier is the backstop in that case.
        """
        idx = cls._extract_ordinal_index(user_message)
        if idx is None:
            return None
        items = cls._extract_list_items_from_history(conversation_history)
        if not items:
            return None
        if idx == -1:
            chosen = items[-1]
        elif 1 <= idx <= len(items):
            chosen = items[idx - 1]
        else:
            return None
        doc_type = cls._clean_list_item_to_doc_type(chosen)
        return doc_type or None

    _DRAFTING_TURN_INTENTS = {
        "draft_request",
        "revision_request",
        "scoping_answer",
        "acknowledgement",
        "chat_question",
    }

    async def _classify_drafting_turn_intent(
        self,
        *,
        user_message: str,
        session_state: Dict[str, Any],
        conversation_history: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Classify a per-turn message inside the drafting assistant.

        Returns {"intent": <label>, "document_type": <short name or "">}.
        On any failure / unrecognised value, returns
        `{"intent": "chat_question", "document_type": ""}` — the safe
        default never fires a draft unexpectedly.
        """
        snippet = (user_message or "")[:600]
        current_status = (session_state.get("draft_status") or "").strip() or "(none)"
        is_incompatible = bool(session_state.get("incompatible"))

        # Compact transcript: last 4 turns is enough state for the classifier.
        history_lines: List[str] = []
        for turn in (conversation_history or [])[-4:]:
            if not isinstance(turn, dict):
                continue
            who = (turn.get("role") or "").strip().lower()
            content = (turn.get("content") or "").strip()
            if not content:
                continue
            if who in {"user", "human", "lawyer"}:
                history_lines.append(f"LAWYER: {content[:300]}")
            elif who in {"assistant", "ai", "bot", "model"}:
                history_lines.append(f"ASSISTANT: {content[:300]}")
        history_block = "\n".join(history_lines) if history_lines else "(no prior turns)"

        prompt = (
            "You are a one-shot intent classifier for messages sent inside "
            "an Indian legal drafting assistant chat. The assistant can "
            "draft documents (FIR complaints, bail applications, legal "
            "notices, affidavits, plaints, written statements, ...), "
            "answer legal questions, and have conversational chat.\n\n"
            "CRITICAL RULE — intent is determined SOLELY by what the "
            "LAWYER MESSAGE says. The workspace's case context may "
            "contain a fully developed matter (parties, FIR numbers, "
            "applicable statutes, custody details), but THAT IS NOT "
            "EVIDENCE OF DRAFTING INTENT. The lawyer can have a loaded "
            "workspace and still be greeting, asking a question, or "
            "just chatting. NEVER infer draft_request from the case "
            "context — only from the actual message.\n\n"
            "Classify the lawyer's CURRENT MESSAGE into exactly one label:\n"
            "  - draft_request: the LAWYER MESSAGE must explicitly ask "
            "the assistant to produce a draft. The message must contain "
            "EITHER (a) a drafting verb directed at the assistant — "
            "\"draft\", \"create\", \"make\", \"write\", \"prepare\", "
            "\"generate\", \"give me\", \"start\", \"begin\" — OR (b) "
            "the lawyer naming a document type as the subject of a "
            "request — \"I need a bail application\", \"a legal notice "
            "would help\". Pure topic mentions like \"bail\" or \"the "
            "NDPS case\" are NOT draft_requests on their own.\n"
            "    Positive examples: \"draft an FIR\", \"I want a legal "
            "notice for recovery\", \"give me a bail application\", "
            "\"prepare an anticipatory bail application\", \"actually "
            "start an affidavit instead\".\n"
            "    ORDINAL PICKS: when the assistant's RECENT CONVERSATION "
            "contains a numbered or bulleted list of document types, a "
            "reply that selects one by position is ALSO a draft_request. "
            "Resolve the position against the assistant's list and put "
            "the chosen item in document_type. Examples (assume the "
            "assistant just listed \"1. Bail Application 2. Section 94 "
            "Application 3. CCTV Preservation Application\"):\n"
            "        \"ok do the third one\" → draft_request, document_type "
            "= \"CCTV Preservation Application\".\n"
            "        \"let's go with option 2\" → draft_request, "
            "document_type = \"Section 94 Application\".\n"
            "        \"3rd please\" / \"the third\" / \"#3\" → same as the "
            "first example.\n"
            "    Negative examples (NOT draft_request — these are "
            "chat_question or acknowledgement): \"hi\", \"hello\", "
            "\"good morning\", \"what can you do?\", \"explain section "
            "483 BNSS\", \"what are my options here?\".\n"
            "  - revision_request: the lawyer is asking for edits to a "
            "draft that has already been delivered. ONLY valid when the "
            "current draft_status is \"ready\". Examples: \"tighten the "
            "prayer\", \"add a clause about ...\", \"remove paragraph 5\", "
            "\"make the tone stronger\".\n"
            "  - scoping_answer: the lawyer is answering open scoping "
            "questions the assistant just asked. ONLY valid when "
            "draft_status is \"gathering_info\". Examples: \"FIR 142 of 12 "
            "May 2026, at PS Sec 14\", short factual replies matching the "
            "questions in the recent conversation.\n"
            "  - acknowledgement: bare acknowledgement of the assistant's "
            "last message — \"ok\", \"thanks\", \"got it\", \"looks "
            "good\". No actionable content.\n"
            "  - chat_question: anything else — legal Q&A (\"what is "
            "Section 318 BNS?\"), greeting (\"hi\", \"hello\", \"good "
            "morning\", \"what can you do?\"), clarification about a "
            "draft (\"why this clause?\"), free-form discussion. When "
            "in doubt, choose THIS label — it is the safe default and "
            "never fires a draft.\n\n"
            "For `draft_request`, also produce `document_type`: the short "
            "canonical name of the requested document (e.g. \"FIR "
            "Complaint\", \"Bail Application\", \"Anticipatory Bail "
            "Application\", \"Legal Notice\", \"Affidavit\", \"Plaint\", "
            "\"Written Statement\", \"Reply Notice\"). Extract ONLY from "
            "the lawyer's message or from a document type the assistant "
            "recently offered in the visible conversation history. DO "
            "NOT invent a document type from case-context details (e.g. "
            "do not output \"Bail Application\" just because the case "
            "context mentions an arrest). If the message does not name "
            "or unambiguously imply a document, leave document_type as "
            "an empty string. For every non-draft_request intent, leave "
            "document_type empty.\n\n"
            f"CURRENT draft_status: {current_status}\n"
            f"INCOMPATIBLE-TEMPLATE flag: {is_incompatible}\n\n"
            f"RECENT CONVERSATION (most recent last):\n{history_block}\n\n"
            f"LAWYER MESSAGE:\n\"\"\"{snippet}\"\"\"\n\n"
            "Output STRICT JSON only: "
            "{\"intent\": \"<label>\", \"document_type\": \"<short name "
            "or empty>\"} — no prose, no markdown fences."
        )
        try:
            raw = await self._safe_llm_json(
                prompt=prompt,
                system_instruction=(
                    "You are a strict single-label intent classifier. "
                    "Output a JSON object with two fields: `intent` "
                    "(one of: draft_request, revision_request, "
                    "scoping_answer, acknowledgement, chat_question) and "
                    "`document_type` (a short string, empty when the "
                    "intent is not draft_request). Never invent any "
                    "other intent label."
                ),
                temperature=0.0,
                max_tokens=120,
            )
        except Exception as e:
            logger.debug("Drafting-turn intent classifier failed: {}", e)
            return {"intent": "chat_question", "document_type": ""}
        parsed = _parse_json_object(raw) or {}
        label = (parsed.get("intent") or "").strip().lower()
        if label not in self._DRAFTING_TURN_INTENTS:
            label = "chat_question"
        doc_type = (parsed.get("document_type") or "").strip()
        if label != "draft_request":
            doc_type = ""
        return {"intent": label, "document_type": doc_type}

    # LLM-driven turn router. Replaces the post-draft-ack canned response,
    # the translate fast-path, and the older `_dispatch_classified_turn`
    # → `_classify_drafting_turn_intent` two-step. Runs AFTER the cheap
    # deterministic shortcuts in `handle_turn` have missed.
    _ROUTER_ACTIONS = {
        "chat_reply",
        "post_draft_ack",
        "propose_alternatives",
        "kickoff_new_draft",
        "revise_draft",
        "translate_draft",
    }

    async def _llm_route_turn(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        conversation_history: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """One Gemini call that decides the next action for the turn.

        Returns ``{action, params, assistant_message, reasoning}``. For
        chat-shaped actions (chat_reply / post_draft_ack /
        propose_alternatives) the router emits ``assistant_message``
        directly, so the caller does not need a second Gemini round-trip
        to compose the reply. For action-shaped actions
        (kickoff_new_draft / revise_draft / translate_draft) the caller
        dispatches to the existing handler with the structured params.

        Failure mode: any LLM / JSON error returns a safe ``chat_reply``
        fallback so the turn never crashes the caller.
        """
        role = (case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper()
        case_summary = (case_context.get("case_summary") or "")
        case_facts = (case_context.get("case_facts_brief") or "")

        draft_status = (session_state.get("draft_status") or "").strip()
        draft_title = (session_state.get("draft_title") or "").strip()
        last_draft_md = (session_state.get("last_draft_markdown") or "")
        # SIM-237: masked before the cut, so no advocate value (or half of
        # one) reaches the router; the message and history are masked already.
        last_draft_preview = (
            (_mask_turn(last_draft_md) or "").strip()[:400] if last_draft_md else ""
        )
        pending_menu = list(session_state.get("last_offered_options") or [])
        gathered_keys = list((session_state.get("gathered_facts") or {}).keys())
        template_id = session_state.get("template_id")
        template_name = session_state.get("template_name")

        prompt = build_router_prompt(
            user_message=user_message,
            role=role,
            case_summary=case_summary,
            case_facts_brief=case_facts,
            draft_status=draft_status,
            draft_title=draft_title,
            last_draft_preview=last_draft_preview,
            has_pending_menu=bool(pending_menu),
            pending_menu_options=pending_menu,
            gathered_facts_keys=gathered_keys,
            template_id=template_id,
            template_name=template_name,
            conversation_history=conversation_history or [],
        )

        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=DRAFTING_ROUTER_INSTRUCTION,
                temperature=0.2,
                max_tokens=6000,
                response_mime_type="application/json",
            )
        except Exception as exc:
            logger.error("Drafting router LLM call failed: {}", exc)
            return {
                "action": "chat_reply",
                "params": {},
                "assistant_message": (
                    "I ran into an issue replying just now. Could you "
                    "re-send your message, or rephrase it?"
                ),
                "reasoning": "llm_failure",
            }

        cleaned = _strip_code_fences(raw or "").strip()
        if not cleaned:
            return {
                "action": "chat_reply",
                "params": {},
                "assistant_message": (
                    "I am not sure how to respond to that. Could you "
                    "rephrase, or tell me which document you would like "
                    "me to help draft?"
                ),
                "reasoning": "empty_response",
            }

        try:
            data = json.loads(cleaned)
        except Exception as exc:
            logger.warning(
                "Drafting router JSON parse failed: {} (raw first 300 chars: {!r})",
                exc,
                chars(cleaned),
            )
            return {
                "action": "chat_reply",
                "params": {},
                "assistant_message": (
                    "I am not sure how to respond to that. Could you "
                    "rephrase?"
                ),
                "reasoning": "json_parse_failure",
            }

        if not isinstance(data, dict):
            return {
                "action": "chat_reply",
                "params": {},
                "assistant_message": (
                    "I am not sure how to respond to that. Could you "
                    "rephrase?"
                ),
                "reasoning": "non_object_response",
            }

        action = str(data.get("action") or "").strip().lower()
        if action not in self._ROUTER_ACTIONS:
            logger.warning(
                "Drafting router returned unknown action {!r}; "
                "falling back to chat_reply",
                action,
            )
            action = "chat_reply"

        params = data.get("params") if isinstance(data.get("params"), dict) else {}
        assistant_message = (data.get("assistant_message") or "").strip()
        reasoning = (data.get("reasoning") or "").strip()

        logger.info(
            "Drafting router: action={}, reasoning={!r}",
            action,
            reasoning[:160],
        )
        return {
            "action": action,
            "params": params,
            "assistant_message": assistant_message,
            "reasoning": reasoning,
        }

    # Drafting-state values that mean "there is active drafting work
    # in progress on this session" — when one of these is set, a chat
    # turn must NOT clobber draft_status or open_questions, or the
    # lawyer loses scoping progress / draft context on every chat turn.
    _ACTIVE_DRAFT_STATUSES = {
        "analyzing",
        "gathering_info",
        "ready",
        "revising",
    }

    async def _handle_chat_question(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        conversation_history: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Reply to a non-drafting message using the soft chat prompt.

        Behaviour depends on whether a draft is in progress:
          - When draft_status is "analyzing" / "gathering_info" /
            "ready" / "revising", **preserve** all drafting fields and
            only update `last_assistant_message`. The next scoping
            answer / revision / ack still finds the session intact.
          - Otherwise (no active draft / draft_status=="chatting" /
            empty state), set draft_status="chatting" and clear
            open_questions as before — there is no scoping progress to
            preserve.
        """
        role = (case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper()
        case_summary = case_context.get("case_summary") or ""
        case_facts = case_context.get("case_facts_brief") or ""
        prior_status = (session_state.get("draft_status") or "").strip()
        preserve_draft_state = prior_status in self._ACTIVE_DRAFT_STATUSES

        prompt = build_chat_reply_prompt(
            role=role,
            case_summary=case_summary,
            case_facts_brief=case_facts,
            conversation_history=conversation_history,
            user_message=user_message,
        )
        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=DRAFTING_CHAT_INSTRUCTION,
                temperature=0.4,
                max_tokens=12000,
            )
        except Exception as e:
            logger.error("Drafting chat reply LLM call failed: {}", e)
            session_state["last_assistant_message"] = (
                "I ran into an issue replying just now. Could you re-send "
                "your message, or rephrase it?"
            )
            if not preserve_draft_state:
                session_state["draft_status"] = "chatting"
            return session_state
        reply = _strip_code_fences(raw).strip() or (
            "I am not sure how to respond to that. Could you rephrase, "
            "or tell me which document you would like me to help draft?"
        )
        session_state["last_assistant_message"] = reply
        if not preserve_draft_state:
            session_state["draft_status"] = "chatting"
            # No active draft → no scoping questions to keep.
            session_state["open_questions"] = []
        # When preserving, we deliberately leave draft_status,
        # open_questions, gathered_facts, draft_title, last_draft_* etc.
        # untouched so the next scoping / revision turn picks up where
        # the lawyer left off.
        return session_state

    async def _classify_incompatible_intent(
        self, user_message: str
    ) -> Dict[str, str]:
        """Classify the reply to the incompatibility warning.

        Returns a dict:
            {"intent": <label>, "document_type": <short name or "">}

        `intent` is one of: proceed_from_scratch, change_template,
        cancel, clarifying_question. On any failure / unrecognised
        value, returns
        `{"intent": "clarifying_question", "document_type": ""}` — that
        label routes to a contextual chat reply that engages with the
        message and re-offers the options without robotically repeating
        the canned block.

        `document_type` is populated when the intent is
        `proceed_from_scratch` AND the lawyer explicitly named the
        document type to draft (e.g. "draft the legal notice" →
        "Legal Notice"). Empty string otherwise — the caller falls
        back to the existing draft title.

        Note: pure acknowledgements ("ok", "thanks") never reach this
        method — they are caught earlier by
        `_is_post_draft_acknowledgement`. So any input here is a
        non-trivial reply that deserves a real classification.
        """
        snippet = (user_message or "")[:400]
        prompt = (
            "You are classifying a single user reply in a legal-drafting "
            "chat. The assistant previously told the lawyer that the "
            "uploaded template is fundamentally incompatible with the case "
            "and asked them to choose one of three options:\n"
            "  (a) Draft from a fresh structure (drop the template, draft "
            "from the case context).\n"
            "  (b) Upload a different template.\n"
            "  (c) Cancel the drafting session.\n\n"
            f"USER REPLY:\n\"\"\"{snippet}\"\"\"\n\n"
            "IMPORTANT: a single-letter reply like \"a\", \"A\", \"(a)\", "
            "\"a)\", or \"option a\" is the lawyer SELECTING that option — "
            "it is NOT the English article. Map a/A/(a) → proceed_from_scratch, "
            "b/B/(b) → change_template, c/C/(c) → cancel. Do this even if "
            "the reply is just one character.\n\n"
            "Classify the reply into exactly one label:\n"
            "  - proceed_from_scratch — the lawyer chose (a), OR explicitly "
            "asks the assistant to draft a specific document the assistant "
            "has previously mentioned in this conversation (legal notice, "
            "civil plaint, demand notice, police complaint, affidavit, "
            "criminal complaint, etc.), OR generically says to proceed / "
            "draft / go ahead / use a fresh structure.\n"
            "    Examples that MUST classify as proceed_from_scratch:\n"
            "      \"draft the legal notice\"     → document_type: \"Legal Notice\"\n"
            "      \"go ahead with the civil plaint\" → \"Civil Plaint\"\n"
            "      \"yes, the demand notice please\"  → \"Demand Notice\"\n"
            "      \"let's do the police complaint\"  → \"Police Complaint\"\n"
            "      \"start the affidavit\"            → \"Affidavit\"\n"
            "      \"draft it\" / \"yes proceed\" / \"go ahead\" → document_type: \"\"\n"
            "  - change_template — the lawyer chose (b), or asks to upload "
            "/ use / try a different template.\n"
            "  - cancel — the lawyer chose (c), or asks to cancel / stop / "
            "abandon / abort / nevermind / scrap this.\n"
            "  - clarifying_question — the lawyer is asking ABOUT the "
            "options without picking one (\"what are the other options?\", "
            "\"what does (b) mean?\", \"any alternatives?\"), pushing back "
            "on a suggestion without naming a replacement (\"i don't want "
            "a criminal complaint\"), expressing confusion, or otherwise "
            "engaging with the choice but NOT instructing the assistant "
            "to draft something. This is the catch-all for non-empty "
            "replies that do not unambiguously select (a)/(b)/(c), cancel, "
            "or instruct drafting.\n\n"
            "For proceed_from_scratch, also produce `document_type`: the "
            "short canonical name of the document the lawyer named (e.g. "
            "\"Legal Notice\", \"Civil Plaint\", \"Demand Notice\", \"FIR "
            "Complaint\", \"Police Complaint\", \"Affidavit\", "
            "\"Anticipatory Bail Application\", \"Written Statement\"). "
            "Use the lawyer's wording when clear; otherwise leave it as "
            "an empty string. For every other intent, leave it empty.\n\n"
            "Output STRICT JSON only: "
            "{\"intent\": \"<label>\", \"document_type\": \"<short name "
            "or empty>\"} — no prose, no markdown fences."
        )
        try:
            raw = await self._safe_llm_json(
                prompt=prompt,
                system_instruction=(
                    "You are a strict classifier. Output a JSON object "
                    "with two fields: `intent` (one of: "
                    "proceed_from_scratch, change_template, cancel, "
                    "clarifying_question) and `document_type` (a short "
                    "string, empty unless the intent is "
                    "proceed_from_scratch AND the user explicitly named "
                    "a document to draft). Never invent any other intent "
                    "label. When the user is not clearly selecting (a)/"
                    "(b)/(c), choose clarifying_question — unless they "
                    "are explicitly asking you to draft a specific "
                    "document, in which case proceed_from_scratch."
                ),
                temperature=0.0,
                max_tokens=120,
            )
        except Exception as e:
            logger.debug("Incompatible-intent classifier failed: {}", e)
            return {"intent": "clarifying_question", "document_type": ""}
        parsed = _parse_json_object(raw) or {}
        intent = (parsed.get("intent") or "").strip().lower()
        if intent not in {
            "proceed_from_scratch",
            "change_template",
            "cancel",
            "clarifying_question",
        }:
            intent = "clarifying_question"
        doc_type = (parsed.get("document_type") or "").strip()
        if intent != "proceed_from_scratch":
            doc_type = ""
        return {"intent": intent, "document_type": doc_type}

    def _build_incompatible_options_message(self, draft_title: str) -> str:
        """Static restatement of the (a)/(b)/(c) options.

        Used when the lawyer's reply is bare acknowledgement — we keep
        the state as `incompatible=True` and re-emit the choice prompt
        rather than guessing intent.
        """
        title = (draft_title or "this draft").strip() or "this draft"
        return (
            "The uploaded template does not fit the present matter, so I "
            "have not started drafting yet. Please choose how you would "
            "like to proceed:\n\n"
            "**How would you like to proceed?**\n\n"
            f"a) **Draft from a fresh structure** for {title}, using the "
            "case context — the uploaded template will be set aside.\n"
            "b) **Upload a different template** that fits this matter.\n"
            "c) **Cancel** this drafting session.\n\n"
            "Please reply with **(a)**, **(b)**, or **(c)** — or tell me "
            "in your own words."
        )

    async def _map_answers_to_questions(
        self,
        *,
        user_message: str,
        open_questions: List[Dict[str, Any]],
    ) -> Dict[str, str]:
        """Use Gemini to parse the lawyer's free-text reply into slot values."""
        questions_block = "\n".join(
            f"- id={q.get('id')}: {q.get('label')}" for q in open_questions if q.get("id")
        )
        prompt = f"""You are parsing one chat reply from a lawyer answering numbered questions.

OPEN QUESTIONS (each has an id):
{questions_block}

LAWYER'S REPLY:
\"\"\"
{user_message}
\"\"\"

TASK: Return a JSON object mapping each question id the lawyer answered to a
short string capturing the answer. If the lawyer did not answer a particular
question, omit that id. Do not invent answers. Do not include any other text.

DEFERRED ANSWERS: when the lawyer's reply to a question says the value is not
available yet — e.g. "to be confirmed", "to be verified", "pending", "TBC",
"will provide later", "[AMOUNT TO BE CONFIRMED]", "leave blank" — map that id
to exactly "{self.DEFERRED_ANSWER}". Never copy that wording as the answer
itself, and never use "{self.DEFERRED_ANSWER}" for a question the reply does
not address.

OUTPUT FORMAT:
{{"<id>": "<answer>", "...": "..."}}
"""
        from app.llm.errors import is_generation_error

        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=(
                    "You normalise a lawyer's free-text reply into a JSON map "
                    "keyed by open-question id. Output strict JSON only."
                ),
                temperature=0.1,
                max_tokens=12000,
                response_mime_type="application/json",
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.opt(exception=e).warning("drafting answer mapping call failed")
            return {}
        if not raw or is_generation_error(raw):
            logger.warning("drafting answer mapping returned no usable result")
            return {}
        parsed = _parse_json_object(raw)
        if not parsed:
            return {}
        # Coerce values to strings.
        out: Dict[str, str] = {}
        for k, v in parsed.items():
            if isinstance(v, (str, int, float)):
                val = str(v).strip()
                if val:
                    out[str(k)] = val
        return out

    # ------------------------------------------------------------------ revision

    async def _handle_revision(
        self,
        *,
        user_message: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
    ) -> Dict[str, Any]:
        # SIM-237: "add the advocate" on a draft whose advocate was skipped.
        user_message = await self._apply_revision_advocate_pick(user_message)
        return await self._render_and_attach(
            case_context=case_context,
            session_state=session_state,
            lawyer_instructions=None,
            mode_override="revision",
            revision_instruction=(user_message or "").strip(),
        )

    async def _handle_translate_draft(
        self,
        *,
        target_language: str,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Translate the most-recent draft into the requested language.

        Reads `last_draft_markdown`, calls Gemini with the strict
        `DRAFT_TRANSLATE_INSTRUCTION`, emits the translated draft as a
        version-bumped `last_draft_document`. Frontend receives this as
        a fresh draft delivery (`isDraft=true`) and replaces the rendered
        body in the document panel. The previous English version remains
        in the chat transcript for reference.
        """
        target = (target_language or "").strip() or "Hindi"
        # Persist the active language so revision renders can re-apply it.
        # Cleared when the user explicitly switches back to English so that
        # subsequent revisions stay in English rather than re-translating.
        if target.lower() == "english":
            session_state.pop("draft_language", None)
        else:
            session_state["draft_language"] = target
        source_markdown = (session_state.get("last_draft_markdown") or "").strip()
        if not source_markdown:
            # Safety net — the dispatcher should already have ensured a
            # draft exists before invoking this handler. If state got
            # corrupted, reply gently rather than blowing up.
            session_state["last_assistant_message"] = (
                "I don't have a draft to translate yet. Once we finalise "
                "a draft I can produce a "
                f"{target} version of it."
            )
            return session_state

        role = (case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper()
        case_summary = case_context.get("case_summary") or ""
        prompt = build_draft_translate_prompt(
            role=role,
            case_summary=case_summary,
            # SIM-237: advocate values travel as tokens; restored below.
            draft_markdown=_mask_turn(source_markdown) or "",
            target_language=target,
        )
        prompt = _with_token_instruction(prompt)
        try:
            # Same long-form path as draft render (64k ceiling, thinking_level
            # LOW, auto-continuation) — a translated long rejoinder needs the
            # same room as the English original, and the same budget bias toward
            # full-length output rather than an expensive reasoning pass.
            raw = await gemini_client.generate_longform(
                prompt,
                system_instruction=DRAFT_TRANSLATE_INSTRUCTION,
                temperature=0.2,
                max_tokens=65536,
                thinking_level="LOW",
            )
        except Exception as e:
            logger.error("Draft translate LLM call failed: {}", e)
            session_state["last_assistant_message"] = (
                "I ran into an issue translating the draft just now. "
                "The original draft is still on file — please retry, "
                "or let me know if you'd like to revise it instead."
            )
            return session_state

        translated = _strip_code_fences(raw).strip()
        if not translated:
            session_state["last_assistant_message"] = (
                "The translation came back empty. The original draft is "
                "still on file — please retry."
            )
            return session_state

        # Deterministic numbering repair — translation is its own LLM pass
        # over the full draft and can reintroduce a broken numbered sequence
        # the same way the original render can (see _render_and_attach).
        translated, _renumbered = _renumber_draft_markdown(translated)
        if _renumbered:
            logger.info(
                "Renumbered {} paragraph enumerator(s) in the translated "
                "draft to repair a broken sequence",
                _renumbered,
            )

        prev_version = int(session_state.get("current_draft_version") or 0)
        new_version = prev_version + 1
        prev_doc = session_state.get("last_draft_document") or {}
        base_title = (prev_doc.get("title") or session_state.get("draft_title")
                      or "Draft")
        # Title gets a language suffix so the frontend can show both
        # versions in a draft history if it tracks them. Avoid double-
        # suffixing on round-trips like English → Hindi → English.
        base_title_clean = re.sub(r"\s*\[[^\]]+\]\s*$", "", base_title).strip()
        new_title = f"{base_title_clean} [{target}]"

        translated = normalize_if_enabled(translated)
        # SIM-237: restore the tokens and fill any advocate slot (English
        # labels only; a translated label is left for the lawyer).
        translated = _fill_advocates(translated)
        # Translated drafts get their own DOCX export too.
        translate_user_id = (
            session_state.get("user_id") or case_context.get("user_id") or ""
        )
        translate_template_id = session_state.get("template_id")
        translate_tpl: Optional[Dict[str, Any]] = None
        if translate_template_id and translate_user_id:
            translate_tpl = await self.get_template(
                user_id=translate_user_id, template_id=translate_template_id
            )
        translated_download_url = await self._export_draft_docx(
            markdown=translated,
            draft_title=new_title,
            tpl=translate_tpl,
            user_id=translate_user_id,
            template_id=translate_template_id,
            workspace_id=session_state.get("workspace_id") or "",
            actionable_id=session_state.get("actionable_id") or "",
            version=new_version,
            role=role,
            case_summary=case_summary,
            case_facts_brief=(case_context.get("case_facts_brief") or ""),
            gathered_facts=(session_state.get("gathered_facts") or {}),
            lawyer_instructions=None,
        )

        translated_doc = {
            "title": new_title,
            "format": "markdown",
            "content": translated,
            "version": new_version,
            "sourceTemplateId": prev_doc.get("sourceTemplateId"),
            "sourceTemplateName": prev_doc.get("sourceTemplateName"),
            "sourceType": prev_doc.get("sourceType")
                or session_state.get("source") or "blank",
            "wordCount": _word_count(translated),
            "language": target,
            "translatedFromVersion": prev_version or 1,
            "downloadUrl": translated_download_url,
            **_docx_delivery_fields(translated, translated_download_url),
        }

        session_state["draft_status"] = "ready"
        session_state["current_draft_version"] = new_version
        session_state["last_draft_markdown"] = translated
        session_state["last_draft_document"] = translated_doc
        # SIM-230: the stored review describes the previous (untranslated)
        # version; a translation gets no review (SIM-239: and no sources).
        session_state.pop("last_draft_review", None)
        session_state.pop("last_draft_sources", None)
        session_state["last_assistant_message"] = translated
        session_state["open_questions"] = []
        # Per-turn delivery flag — consumed in handle_turn so BE marks
        # this turn as a draft delivery (frontend re-renders the
        # document panel).
        session_state["_draft_just_delivered"] = True
        return session_state

    # ------------------------------------------------------------------ docx export

    # ------------------------- DOCX path dispatcher -------------------------
    #
    # The dispatcher works for ANY template the lawyer can upload — it
    # never assumes a specific placeholder convention or layout. The
    # decision is principled, observable (every branch is logged), and
    # defaults safely: when in doubt we use skeleton-clone, which
    # *always* produces a coherent DOCX because the AI's markdown is
    # the source of truth for content and the template only contributes
    # styling.
    #
    # Strong placeholders ([bracket] / <angle>) are the signal that a
    # template is *explicitly designed* for AI fill (the lawyer marked
    # slots). Without them we don't risk in-place edit. With them we
    # still bail to skeleton-clone if the AI's markdown is shorter than
    # the template — that's the catalog-subset pattern.

    _SUBSET_RATIO = 0.7         # md/tpl below this → treat as subset
    _SUBSET_MIN_TPL_LEN = 500   # templates shorter than this skip the check

    @staticmethod
    def _template_text_length(template_docx_bytes: bytes) -> int:
        """Total visible text length across body, tables, headers, footers."""
        try:
            from io import BytesIO
            from docx import Document

            doc = Document(BytesIO(template_docx_bytes))
            total = 0
            for p in doc.paragraphs:
                total += len(p.text or "")
            for t in doc.tables:
                for row in t.rows:
                    for cell in row.cells:
                        for p in cell.paragraphs:
                            total += len(p.text or "")
            for section in doc.sections:
                for part in (section.header, section.footer):
                    try:
                        for p in part.paragraphs:
                            total += len(p.text or "")
                    except Exception:
                        continue
            return total
        except Exception:
            return 0

    @classmethod
    def _decide_render_path(
        cls,
        markdown: str,
        template_docx_bytes: Optional[bytes],
    ) -> Tuple[str, Dict[str, Any]]:
        """Choose the DOCX render path. Returns (path, debug_info).

        Possible paths: ``llm_diff`` | ``skeleton_clone`` | ``defaults``.

        ``llm_diff`` (the primary path when a template is present): clone
        the lawyer's template, ask Gemini for ``{keep_sections,
        text_edits}`` that describe how to transform the template into
        the lawyer's drafted content. Drops unrequested sections in
        catalog templates; replaces only the exact text the model
        identifies as fill content (placeholders, choice markers,
        labelled blanks). Every other byte of the template is preserved
        — same fonts, headings, numbering, tables, headers/footers,
        theme. This works for ANY template format because the matching
        is done by the LLM rather than fixed regex patterns.

        ``skeleton_clone`` runs if ``llm_diff`` fails (LLM error, bad
        JSON, zero applicable edits) — uses AI markdown as content with
        the template's fonts and styles inherited.

        ``defaults`` runs when there is no template at all — standard
        legal styling.
        """
        info: Dict[str, Any] = {
            "has_template": bool(template_docx_bytes),
            "tpl_text_len": 0,
            "md_len": len(markdown or ""),
        }

        if not template_docx_bytes:
            return "defaults", info

        info["tpl_text_len"] = cls._template_text_length(template_docx_bytes)
        return "llm_diff", info

    async def _fallback_heuristic_fill(
        self,
        *,
        markdown: str,
        template_docx_bytes: bytes,
        template_id: Optional[str],
        role: Optional[str],
        case_summary: Optional[str],
        case_facts_brief: Optional[str],
        gathered_facts: Optional[Dict[str, Any]],
        lawyer_instructions: Optional[str],
    ) -> Optional[bytes]:
        """Heuristic template-fill fallback used when LLM diff returns nothing.

        Order of attempts:
        1. **Catalog detection** — if the template looks like a catalog
           (≥2 detected top-level sections) AND the markdown selects a
           subset of them, run :func:`fill_template_sectional` and
           apply known placeholder values inside the survivors.
        2. **Placeholder fill** — if the template has lawyer-marked
           slots ([bracket]/<angle>/{{handle}}/(Foo_Bar)), call Gemini
           for values and apply :func:`fill_template`.

        Returns DOCX bytes on success, ``None`` on failure (caller then
        falls all the way back to skeleton-clone).
        """
        try:
            from app.processing.docx_template_filler import (
                detect_template_sections,
                extract_markdown_section_selections,
                extract_placeholders,
                fill_template,
                fill_template_sectional,
                select_template_sections,
            )
        except Exception as exc:
            logger.warning("Heuristic fill imports failed: {}", exc)
            return None

        # --- Catalog path ---
        try:
            tpl_sections = await asyncio.to_thread(
                detect_template_sections, template_docx_bytes
            )
        except Exception as exc:
            logger.warning("Section detection raised: {}", exc)
            tpl_sections = []

        if tpl_sections and len(tpl_sections) >= 2:
            md_nums, md_titles = extract_markdown_section_selections(markdown or "")
            kept = select_template_sections(
                tpl_sections,
                requested_titles=md_titles,
                requested_numbers=md_nums,
            )
            if kept:
                logger.info(
                    "Heuristic catalog fill: keeping {} of {} sections "
                    "(numbers={})",
                    len(kept), len(tpl_sections),
                    [s.number for s in kept],
                )
                try:
                    placeholders = await asyncio.to_thread(
                        extract_placeholders, template_docx_bytes
                    )
                    values = await self._extract_template_placeholder_values(
                        placeholders=placeholders,
                        role=role or DEFAULT_WORKSPACE_ROLE,
                        case_summary=case_summary or "",
                        case_facts_brief=case_facts_brief or "",
                        gathered_facts=gathered_facts or {},
                        lawyer_instructions=lawyer_instructions,
                        draft_markdown=markdown,
                    ) or {}
                    return await asyncio.to_thread(
                        fill_template_sectional,
                        template_docx_bytes,
                        kept,
                        values,
                    )
                except Exception as exc:
                    logger.warning("Heuristic catalog fill failed: {}", exc)

        # --- Placeholder fill path ---
        try:
            placeholders = await asyncio.to_thread(
                extract_placeholders, template_docx_bytes
            )
            if not placeholders:
                return None
            strong = sum(
                1 for ph in placeholders
                if ph.kind in ("bracket", "angle", "handlebar", "paren_label")
            )
            if strong == 0:
                return None
            values = await self._extract_template_placeholder_values(
                placeholders=placeholders,
                role=role or DEFAULT_WORKSPACE_ROLE,
                case_summary=case_summary or "",
                case_facts_brief=case_facts_brief or "",
                gathered_facts=gathered_facts or {},
                lawyer_instructions=lawyer_instructions,
                draft_markdown=markdown,
            )
            if not values:
                return None
            logger.info(
                "Heuristic placeholder fill: applying {} values to "
                "template {}",
                len(values), template_id,
            )
            return await asyncio.to_thread(
                fill_template, template_docx_bytes, values,
            )
        except Exception as exc:
            logger.warning("Heuristic placeholder fill failed: {}", exc)
            return None

    async def _extract_template_diff(
        self,
        *,
        template_docx_bytes: bytes,
        markdown: str,
        role: str,
        case_summary: str,
        case_facts_brief: str,
        gathered_facts: Dict[str, Any],
        lawyer_instructions: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """Ask Gemini for ``{keep_sections, text_edits}`` for a template.

        This is the heart of the LLM-guided render path. The model sees
        the template's plain text + the AI's markdown, and returns the
        minimal set of edits required to make the template carry the
        markdown's content.

        Returns the parsed dict on success, ``None`` on any failure so
        the caller can fall back to skeleton-clone.
        """
        try:
            from app.processing.docx_template_filler import extract_template_text

            template_text = extract_template_text(template_docx_bytes)
        except Exception as exc:
            logger.warning("Failed to extract template text for diff: {}", exc)
            return None

        if not template_text.strip():
            return None

        prompt = build_template_diff_prompt(
            role=role,
            case_summary=case_summary,
            case_facts_brief=case_facts_brief,
            gathered_facts_json=json.dumps(gathered_facts, ensure_ascii=False),
            draft_markdown=markdown,
            template_text=template_text,
            lawyer_instructions=lawyer_instructions,
        )
        prompt = _with_token_instruction(prompt)
        logger.info(
            "Template diff LLM call — template_text={} chars, markdown={} chars",
            len(template_text), len(markdown or ""),
        )
        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=TEMPLATE_DIFF_INSTRUCTION,
                temperature=0.15,
                # Headroom for 50–100 edits across a multi-section catalog.
                # Each edit is ~100 chars so 16k tokens is comfortable.
                max_tokens=16000,
            )
        except Exception as exc:
            logger.warning("Template diff LLM call failed: {}", exc)
            return None

        if not raw:
            logger.warning("Template diff LLM returned empty response")
            return None

        # Log a short preview so we can debug post-hoc if parsing fails.
        preview = raw.strip()[:200].replace("\n", " ")
        logger.debug("Template diff raw response (preview): {}", preview)

        parsed = _parse_json_object(raw)
        if not parsed:
            logger.warning(
                "Template diff LLM returned non-JSON output. Preview: {}",
                preview,
            )
            return None

        # Normalise the shape.
        raw_keep = parsed.get("keep_sections") or []
        keep_sections: List[int] = []
        if isinstance(raw_keep, list):
            for n in raw_keep:
                try:
                    keep_sections.append(int(n))
                except (TypeError, ValueError):
                    continue

        raw_edits = parsed.get("text_edits") or []
        text_edits: List[Dict[str, str]] = []
        skipped_no_match = 0
        skipped_recursive = 0
        skipped_too_short = 0
        skipped_too_many = 0
        skipped_other = 0
        if isinstance(raw_edits, list):
            for e in raw_edits:
                if not isinstance(e, dict):
                    skipped_other += 1
                    continue
                find = e.get("find")
                replace = e.get("replace")
                if not isinstance(find, str) or not find:
                    skipped_other += 1
                    continue
                if replace is None:
                    skipped_other += 1
                    continue
                rep = str(replace)
                if find == rep:
                    continue  # no-op

                # --- Defensive validation ---
                # Edits that would cause a runaway replacement, match
                # in too many places, or are too short to be specific
                # are all rejected here so they never reach the DOCX
                # editor.
                if len(find) < 4:
                    skipped_too_short += 1
                    logger.debug(
                        "Diff edit too short — skipping. find={!r}",
                        find,
                    )
                    continue
                if find in rep:
                    # Recursive replacement (find substring of replace)
                    # would cause infinite/runaway expansion at apply
                    # time. Reject.
                    skipped_recursive += 1
                    logger.warning(
                        "Diff edit is recursive (find is substring of "
                        "replace) — skipping. find={!r} replace={!r}",
                        find[:60],
                        rep[:60],
                    )
                    continue

                # Validate the find string is locatable in the template
                # (exact or whitespace-normalised) AND that it doesn't
                # match an unreasonable number of times — that's a sign
                # the find string is too generic.
                located_find: Optional[str] = None
                if find in template_text:
                    located_find = find
                else:
                    find_norm = " ".join(find.split())
                    tpl_norm = " ".join(template_text.split())
                    if find_norm and find_norm in tpl_norm:
                        located_find = find_norm

                if not located_find:
                    skipped_no_match += 1
                    logger.debug(
                        "Diff edit find not in template — skipping. find={!r}",
                        find[:80],
                    )
                    continue

                match_count = template_text.count(located_find)
                if match_count == 0:
                    # Fallback for whitespace-normalised match.
                    match_count = " ".join(template_text.split()).count(located_find)
                if match_count > 20:
                    skipped_too_many += 1
                    logger.warning(
                        "Diff edit too generic — skipping. find={!r} "
                        "matches {} times in template.",
                        located_find[:60],
                        match_count,
                    )
                    continue

                text_edits.append({"find": located_find, "replace": rep})

        logger.info(
            "Template diff result: keep_sections={} | applicable_edits={} "
            "(returned={}, no_match={}, recursive={}, too_short={}, "
            "too_many={}, other={})",
            keep_sections,
            len(text_edits),
            len(raw_edits) if isinstance(raw_edits, list) else 0,
            skipped_no_match,
            skipped_recursive,
            skipped_too_short,
            skipped_too_many,
            skipped_other,
        )
        return {"keep_sections": keep_sections, "text_edits": text_edits}

    async def _extract_template_placeholder_values(
        self,
        *,
        placeholders: List[Any],
        role: str,
        case_summary: str,
        case_facts_brief: str,
        gathered_facts: Dict[str, Any],
        lawyer_instructions: Optional[str],
        draft_markdown: str,
    ) -> Optional[Dict[str, str]]:
        """Ask Gemini to map each detected placeholder to a filled value.

        Returns ``{raw_placeholder_text -> replacement}`` on success, or
        ``None`` if the call/parse fails. Placeholders the model couldn't
        confidently fill are returned with their raw text unchanged so
        the lawyer can complete them manually.
        """
        if not placeholders:
            return None

        prompt_placeholders: List[Dict[str, str]] = []
        for ph in placeholders:
            raw = getattr(ph, "raw", None) or (ph.get("raw") if isinstance(ph, dict) else None)
            label = getattr(ph, "label", None) or (ph.get("label") if isinstance(ph, dict) else "")
            kind = getattr(ph, "kind", None) or (ph.get("kind") if isinstance(ph, dict) else "")
            if not raw:
                continue
            prompt_placeholders.append({
                "raw": raw,
                "label": label or "",
                "kind": kind or "",
            })

        if not prompt_placeholders:
            return None

        prompt = build_template_fill_prompt(
            role=role,
            case_summary=case_summary,
            case_facts_brief=case_facts_brief,
            gathered_facts_json=json.dumps(gathered_facts, ensure_ascii=False),
            draft_markdown=draft_markdown,
            placeholders=prompt_placeholders,
            lawyer_instructions=lawyer_instructions,
        )
        prompt = _with_token_instruction(prompt)
        try:
            raw = await gemini_client.generate(
                prompt,
                system_instruction=TEMPLATE_FILL_INSTRUCTION,
                temperature=0.2,
                max_tokens=4000,
            )
        except Exception as e:
            logger.warning("Template fill LLM call failed: {}", e)
            return None

        parsed = _parse_json_object(raw or "")
        if not parsed:
            logger.warning("Template fill LLM returned non-JSON output")
            return None

        # Coerce keys/values to clean strings and drop entries that don't
        # match a detected placeholder (model may hallucinate extras).
        valid_raws = {ph["raw"] for ph in prompt_placeholders}
        values: Dict[str, str] = {}
        for k, v in parsed.items():
            if not isinstance(k, str) or k not in valid_raws:
                continue
            if v is None:
                continue
            sval = str(v).strip()
            if not sval:
                continue
            # If the model returned the placeholder text unchanged, skip —
            # the run already has that text, no need to overwrite.
            if sval == k:
                continue
            values[k] = sval

        logger.info(
            "Template fill mapped {}/{} placeholders",
            len(values),
            len(prompt_placeholders),
        )
        return values or None

    @staticmethod
    async def _template_map_fill(markdown: str, template_docx_bytes: bytes) -> Optional[bytes]:
        """SIM-204: place the draft into the template; None to fall back.

        The model sees the template as a map of ids (every paragraph, table
        row and cell) and returns one operation per line; the operations are
        applied inside the template bytes. A result that dropped the draft's
        tables or sections is rejected so the fallback chain runs.
        """
        from app.llm.errors import is_generation_error
        from app.prompts.drafting import (
            TEMPLATE_MAP_FILL_INSTRUCTION,
            build_template_map_fill_prompt,
        )
        from app.processing.docx_generator import template_fill_lost_structure
        from app.processing.template_fidelity.docx_fill import apply_ops, parse_ops
        from app.processing.template_fidelity.docx_map import build_map, load, map_text

        try:
            tmap_text = await asyncio.to_thread(
                lambda: map_text(build_map(load(template_docx_bytes))))
        except Exception as exc:
            logger.opt(exception=exc).warning("template_fill could not read the template")
            return None
        prompt = _with_token_instruction(
            build_template_map_fill_prompt(template_map=tmap_text, draft_markdown=markdown)
        )
        raw = await gemini_client.generate_longform(
            prompt,
            system_instruction=TEMPLATE_MAP_FILL_INSTRUCTION,
            temperature=0.1,
            max_tokens=65536,
            thinking_level="LOW",
            task="template_fill",
        )
        if not raw or is_generation_error(raw):
            logger.warning("template_fill model call failed; falling back")
            return None
        ops = parse_ops(raw)
        if not ops:
            logger.warning("template_fill returned no operations; falling back")
            return None
        try:
            out, stats = await asyncio.to_thread(apply_ops, template_docx_bytes, ops)
        except Exception as exc:
            logger.opt(exception=exc).warning("template_fill could not apply operations")
            return None
        logger.info(
            "template_fill ops={} applied={} inserted={} rows_added={} deleted={} "
            "unknown={} invalid={}",
            len(ops), stats.applied, stats.inserted, stats.rows_added, stats.deleted,
            stats.unknown, stats.invalid,
        )
        if stats.applied + stats.inserted + stats.rows_added == 0:
            return None
        try:
            lost = await asyncio.to_thread(template_fill_lost_structure, markdown, out)
        except Exception:
            lost = False
        if lost:
            logger.info("template_fill dropped draft tables or sections; falling back")
            return None
        return out

    @staticmethod
    async def _fill_lost_structure(markdown: str, docx_bytes: bytes, *, route: str) -> bool:
        """True when a template fill dropped tables/sections the draft has."""
        from app.processing.docx_generator import template_fill_lost_structure

        try:
            lost = await asyncio.to_thread(template_fill_lost_structure, markdown, docx_bytes)
        except Exception as exc:
            logger.opt(exception=exc).warning("docx_export structure check failed route={}", route)
            return False
        if lost:
            logger.info(
                "docx_export route={} dropped draft tables or sections; "
                "rendering the full draft in the template's styles",
                route,
            )
        return lost

    @staticmethod
    async def _log_docx_structure(route: str, markdown: str, docx_bytes: Optional[bytes]) -> None:
        """One count-only line per export (SIM-202). Never logs text."""
        if not docx_bytes:
            return
        from app.processing.docx_generator import docx_structure

        try:
            s = await asyncio.to_thread(docx_structure, docx_bytes)
        except Exception as exc:
            logger.opt(exception=exc).warning("docx_export structure scan failed route={}", route)
            return
        logger.info(
            "docx_export route={} tables={} placeholders={} leftover_markup={}",
            route,
            s["tables"],
            count_placeholders(markdown),
            s["leftover_markup"],
        )

    async def build_docx_from_text(
        self,
        *,
        markdown: str,
        title: str,
        user_id: str,
        workspace_id: str,
        template_id: Optional[str] = None,
        template_version: Optional[int] = None,
        template_scope: Optional[str] = None,
        role: Optional[str] = None,
        format_layout: Optional[Dict[str, Any]] = None,
    ) -> DocxBuildResult:
        """Build and upload a Word file from existing draft Markdown (SIM-216).

        ``format_layout`` is the request's chosen court/letterhead format
        (SIM-217); it is applied exactly as on a drafting turn, through
        :meth:`_apply_chosen_format`, so a rebuild and the chat produce the
        same file.

        Same renderer as the drafting chat (:meth:`_render_draft_docx`) and the
        same template lookup (:meth:`_resolve_template`, version-pinned like a
        drafting turn). Without a template, or when the template is no longer
        held, the defaults path applies the SIM-208 standard layout inferred
        from ``title``. Never raises except ``asyncio.CancelledError``; logs
        exception types only, never the draft text, title or link.
        """
        from app.storage.draft_files import draft_bucket, upload_draft_docx

        template_id = (template_id or "").strip() or None
        template_state = "none"
        bucket = draft_bucket()
        if not bucket:
            logger.warning("draft_docx_build: GCS_DOCX_BUCKET_NAME not configured")
            return DocxBuildResult(None, "none", "upload_failed", template_state)

        with version_pins():
            tpl: Optional[Dict[str, Any]] = None
            if template_id:
                pin_template_version(template_id, template_version)
                try:
                    tpl = await self._resolve_template(
                        user_id=user_id,
                        request_fields={
                            "templateId": template_id,
                            "templateVersion": template_version,
                            "templateScope": template_scope,
                        },
                        # No templateUrl on this event; a template absent from
                        # the synced store was deleted and is not resurrected.
                        allow_lazy_fetch=False,
                    )
                except Exception as exc:
                    logger.warning(
                        "draft_docx_build: template lookup failed ({})",
                        type(exc).__name__,
                    )
                    tpl = None
                template_state = "found" if tpl else "missing"
            layout_token = _TURN_FORMAT_LAYOUT.set(format_layout or None)
            try:
                docx_bytes, route = await self._render_draft_docx(
                    markdown=markdown,
                    draft_title=title,
                    tpl=tpl,
                    user_id=user_id,
                    template_id=template_id if tpl else None,
                    bucket=bucket,
                    role=(role or DEFAULT_WORKSPACE_ROLE).upper(),
                )
                docx_bytes = await self._apply_chosen_format(docx_bytes, route=route)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "draft_docx_build: render failed ({})", type(exc).__name__
                )
                return DocxBuildResult(None, "none", "render_failed", template_state)
            finally:
                _TURN_FORMAT_LAYOUT.reset(layout_token)
        if not docx_bytes:
            return DocxBuildResult(None, route, "render_failed", template_state)

        try:
            url = await asyncio.to_thread(upload_draft_docx, workspace_id, docx_bytes)
        except Exception as exc:
            logger.warning(
                "draft_docx_build: upload failed ({})", type(exc).__name__
            )
            return DocxBuildResult(None, route, "upload_failed", template_state)
        return DocxBuildResult(url, route, None, template_state)

    async def _export_draft_docx(
        self,
        *,
        markdown: str,
        draft_title: str,
        tpl: Optional[Dict[str, Any]],
        user_id: str,
        template_id: Optional[str],
        workspace_id: str,
        actionable_id: str,
        version: int,
        # Context used by the placeholder-fill path. All optional so the
        # method stays callable from translate / revision paths that may
        # not have every field handy.
        role: Optional[str] = None,
        case_summary: Optional[str] = None,
        case_facts_brief: Optional[str] = None,
        gathered_facts: Optional[Dict[str, Any]] = None,
        lawyer_instructions: Optional[str] = None,
        finalize_docx: Optional[Callable[[bytes], Awaitable[bytes]]] = None,
    ) -> Optional[str]:
        """Render the draft Markdown into a .docx, upload to GCS, return public URL.

        SIM-234: ``finalize_docx`` (the review comments) is awaited on the
        final bytes immediately before the upload, so the file is uploaded
        once. It returns the bytes to upload and raises nothing but
        ``asyncio.CancelledError``, which passes through.

        Two paths produce the DOCX, in priority order:

        1. **Placeholder-fill path** — when the template has detectable
           placeholders (``[bracket]``, ``<angle>``, ``{{handlebar}}``,
           ``___underscore``), we ask Gemini for a value per placeholder
           and replace them **in-place** in the original template bytes.
           Output is byte-for-byte identical to the template except in
           the filled slots (full fidelity).
        2. **Skeleton-clone path** — when the template has no
           placeholders (or the filler fails), we clone the template,
           clear the fill area, and re-render the AI's markdown using
           the template's heading / body styles. Lower fidelity but
           still inherits fonts and section structure.

        Returns None on any failure — markdown content still ships in
        ``draftDocument.content`` and the caller omits ``downloadUrl``.
        """
        try:
            from app.core.config import settings as _settings

            bucket = getattr(_settings, "gcs_docx_bucket_name", None)
            if not bucket:
                logger.warning(
                    "DOCX export skipped — GCS_DOCX_BUCKET_NAME not configured"
                )
                return None

            docx_bytes, path_used = await self._render_draft_docx(
                markdown=markdown,
                draft_title=draft_title,
                tpl=tpl,
                user_id=user_id,
                template_id=template_id,
                bucket=bucket,
                role=role,
                case_summary=case_summary,
                case_facts_brief=case_facts_brief,
                gathered_facts=gathered_facts,
                lawyer_instructions=lawyer_instructions,
            )

            # SIM-217: the lawyer's chosen format is applied last: its
            # letterhead replaces the header/footer and its court block sits at
            # the top. Its page settings win over the standard layout only;
            # a template draft keeps the template's page layout (SIM-226).
            # A failure ships the unformatted file.
            docx_bytes = await self._apply_chosen_format(docx_bytes, route=path_used)
            # SIM-237: the advocates on record in the template's own headers
            # and footers (and any token a template model left), before
            # SIM-234's comments so a filled slot never gets a comment.
            docx_bytes = await self._advocate_docx_pass(docx_bytes, route=path_used)
            # SIM-245: a revision of a commented base keeps the lawyer's
            # comments in the rebuilt file too, before the review's.
            docx_bytes = await _with_lawyer_comments(docx_bytes)
            if finalize_docx is not None and docx_bytes:
                docx_bytes = await finalize_docx(docx_bytes)

            # SIM-211: filed under drafts/<workspaceId>/ (the workspace purge
            # deletes that prefix), no title in the object name, short link.
            from app.storage.draft_files import upload_draft_docx

            url = await asyncio.to_thread(
                upload_draft_docx, workspace_id, docx_bytes
            )
            logger.success(
                "DOCX exported (user={}, workspace={}, session={}, "
                "version={}, path={}): {}",
                user_id or "-",
                workspace_id or "-",
                actionable_id or "-",
                version,
                path_used,
                safe_url(url),
            )
            return url
        except Exception as e:
            logger.warning(
                "DOCX export failed (workspace={}, session={}, version={}): {}",
                workspace_id,
                actionable_id,
                version,
                e,
            )
            return None

    async def _render_draft_docx(
        self,
        *,
        markdown: str,
        draft_title: str,
        tpl: Optional[Dict[str, Any]],
        user_id: str,
        template_id: Optional[str],
        bucket: str,
        role: Optional[str] = None,
        case_summary: Optional[str] = None,
        case_facts_brief: Optional[str] = None,
        gathered_facts: Optional[Dict[str, Any]] = None,
        lawyer_instructions: Optional[str] = None,
    ) -> Tuple[Optional[bytes], str]:
        """Render the draft Markdown into .docx bytes; return ``(bytes, route)``.

        The render half of :meth:`_export_draft_docx` (see there for the
        routes). Raises on a render failure, so callers that must tell a
        render failure from an upload failure (``draft_file_build_request``,
        SIM-216) can; ``_export_draft_docx`` still swallows both.
        """
        from app.core.config import settings as _settings
        from app.processing.docx_generator import render_markdown_to_docx
        from app.storage import gcs as _gcs


        template_docx_bytes: Optional[bytes] = None
        if tpl and tpl.get("template_docx_gcs_uri"):
            try:
                b, n = _gcs.parse_gs_uri(tpl["template_docx_gcs_uri"])
                template_docx_bytes = await asyncio.to_thread(
                    _gcs.download_bytes, b, n
                )
            except Exception as exc:
                logger.warning(
                    "Failed to fetch template skeleton from GCS "
                    "(template={}, uri={}): {}",
                    template_id,
                    tpl.get("template_docx_gcs_uri"),
                    exc,
                )
                template_docx_bytes = None
                # Self-heal: a 404/NoSuchKey means the skeleton file was
                # deleted on the backend — this cached template is an
                # orphan. Purge it so it stops polluting future matches.
                if template_id and _is_missing_object_error(exc):
                    await self._purge_orphan_template(
                        user_id=user_id, template_id=template_id
                    )

        # Lazy backfill: legacy templates ingested before this feature
        # have no `template_docx_gcs_uri`. Try one re-download via the
        # cached `source_url`; if it works, convert (PDF→DOCX) when
        # needed and upload to GCS, then persist the URI to the
        # template cache for next time.
        if (
            template_docx_bytes is None
            and tpl
            and (tpl.get("extension") or "").lower() in ("docx", "pdf", "doc")
            and tpl.get("source_url")
        ):
            template_docx_bytes = await self._lazy_backfill_template_skeleton(
                tpl=tpl,
                user_id=user_id,
                template_id=template_id or "",
                bucket=bucket,
            )

        # ----- Choose the DOCX render path -----
        chosen_path, dispatch_info = self._decide_render_path(
            markdown, template_docx_bytes
        )
        logger.info(
            "DOCX dispatch: path={} | template={} | tpl_len={} | md_len={}",
            chosen_path,
            dispatch_info["has_template"],
            dispatch_info["tpl_text_len"],
            dispatch_info["md_len"],
        )

        docx_bytes: Optional[bytes] = None
        path_used = chosen_path

        # SIM-237: the template routes send the draft to a model. It goes
        # masked; a token the model writes into the file is restored by the
        # advocate pass in _export_draft_docx. Identity without advocates
        # (always, for draft_file_build_request).
        model_markdown = _mask_turn(markdown) or ""
        model_facts = _mask_values(gathered_facts or {})
        model_instructions = _mask_turn(lawyer_instructions)

        # SIM-204: write the draft into the template paragraph by
        # paragraph (every edit keeps that paragraph's own format). Any
        # failure falls through to the llm_diff chain below.
        if chosen_path == "llm_diff" and getattr(_settings, "template_fill_v2", False):
            docx_bytes = await self._template_map_fill(model_markdown, template_docx_bytes)
            if docx_bytes is not None:
                path_used = "template_fill"

        if chosen_path == "llm_diff" and docx_bytes is None:
            # LLM-guided template edit. Gemini sees the template's
            # text plus the AI's markdown and returns
            # {keep_sections, text_edits}. We clone the template,
            # drop unrequested catalog sections, and apply the
            # edits in place. Template formatting (fonts, headings,
            # alignment, numbering, tables, headers/footers, theme)
            # is preserved byte-for-byte; only the slot text is
            # replaced.
            try:
                from app.processing.docx_template_filler import (
                    apply_template_diff as _apply_diff,
                )

                diff = await self._extract_template_diff(
                    template_docx_bytes=template_docx_bytes,
                    markdown=model_markdown,
                    role=role or DEFAULT_WORKSPACE_ROLE,
                    case_summary=case_summary or "",
                    case_facts_brief=case_facts_brief or "",
                    gathered_facts=model_facts,
                    lawyer_instructions=model_instructions,
                )
                if diff and (diff.get("text_edits")
                             or diff.get("keep_sections")):
                    keep = diff.get("keep_sections") or []
                    edits = diff.get("text_edits") or []
                    docx_bytes = await asyncio.to_thread(
                        _apply_diff,
                        template_docx_bytes,
                        keep,
                        edits,
                    )
                else:
                    logger.warning(
                        "LLM diff returned no usable output — "
                        "falling back to sectional/placeholder fill"
                    )
            except Exception as exc:
                logger.warning(
                    "LLM diff failed: {} — falling back to "
                    "sectional/placeholder fill",
                    exc,
                )

            # SIM-202: the diff only edits the template's own text, so a
            # table or section the draft added never reaches the file.
            # When the filled template lost structure the draft has,
            # render the full draft in the template's styles instead.
            lost_structure = False
            if docx_bytes is not None and normalization_enabled():
                lost_structure = await self._fill_lost_structure(
                    markdown, docx_bytes, route="llm_diff"
                )
                if lost_structure:
                    docx_bytes = None

            # Heuristic fallback chain — try sectional_fill /
            # placeholder_fill before skeleton-clone so we still
            # preserve template formatting when the LLM diff path
            # didn't produce a result.
            if docx_bytes is None and not lost_structure:
                docx_bytes = await self._fallback_heuristic_fill(
                    markdown=model_markdown,
                    template_docx_bytes=template_docx_bytes,
                    template_id=template_id,
                    role=role,
                    case_summary=case_summary,
                    case_facts_brief=case_facts_brief,
                    gathered_facts=model_facts,
                    lawyer_instructions=model_instructions,
                )
                if docx_bytes is not None:
                    path_used = "heuristic_fill"
                    if normalization_enabled() and await self._fill_lost_structure(
                        markdown, docx_bytes, route="heuristic_fill"
                    ):
                        docx_bytes = None

            if docx_bytes is None:
                path_used = "skeleton_clone"

        if path_used == "skeleton_clone":
            # AI markdown drives content; template provides fonts,
            # styles, theme, and (when detectable) preamble. Works
            # for ANY template — prose, catalog, form, mixed.
            docx_bytes = await asyncio.to_thread(
                render_markdown_to_docx,
                markdown,
                template_docx_bytes=template_docx_bytes,
                title=draft_title,
            )
        elif path_used == "defaults":
            # No template — standard legal styling for AI-only drafts.
            docx_bytes = await asyncio.to_thread(
                render_markdown_to_docx,
                markdown,
                template_docx_bytes=None,
                title=draft_title,
            )

        await self._log_docx_structure(path_used, markdown, docx_bytes)
        return docx_bytes, path_used

    async def _apply_chosen_format(
        self, docx_bytes: Optional[bytes], *, route: str
    ) -> Optional[bytes]:
        """Apply the turn's chosen court/letterhead format (SIM-217).

        Never loses the draft: any failure logs and returns the file as it
        was. Logs one summary line of counts and enum values only.

        SIM-226: every route except ``defaults`` built the file from an
        uploaded template, so the template's own page layout is kept and the
        format adds only its letterhead/court block, watermark and page number.
        """
        format_layout = _TURN_FORMAT_LAYOUT.get()
        if not docx_bytes:
            return docx_bytes
        if not format_layout:
            if route != "defaults":
                docx_bytes = await self._repair_template_page_numbers(docx_bytes, route=route)
            return docx_bytes
        try:
            from app.processing.draft_format import apply_format_layout, summary_fields
            from app.processing.format_images import fetch_format_image

            result = await asyncio.to_thread(
                apply_format_layout,
                docx_bytes,
                format_layout,
                fetch_image=fetch_format_image,
                keep_body_layout=route != "defaults",
            )
        except asyncio.CancelledError:
            logger.warning("draft_format cancelled route={}", route)
            raise
        except Exception as exc:
            logger.opt(exception=exc).error(
                "draft_format failed route={}; uploading the unformatted file", route
            )
            return docx_bytes
        f = summary_fields(result)
        logger.info(
            "draft_format applied route={} type={} page={} watermark={} page_number={} "
            "letterhead_blocks={} court_blocks={} court_duplicates={} images_ok={} "
            "images_failed={} unknown_keys={} [{}] invalid={} body_layout={} "
            "body_skipped={} page_numbers_repaired={}",
            route,
            f["type"],
            f["page"],
            f["watermark"],
            f["page_number"],
            f["letterhead_blocks"],
            f["court_blocks"],
            f["court_duplicates"],
            f["images_ok"],
            f["images_failed"],
            f["unknown_keys"],
            f["unknown_names"],
            f["invalid"],
            f["body_layout"],
            f["body_skipped"],
            f["page_numbers_repaired"],
        )
        return result.docx_bytes

    async def _repair_template_page_numbers(self, docx_bytes: bytes, *, route: str) -> bytes:
        """SIM-229: a template draft with no format chosen still gets its
        flattened "Page X of Y" footer re-linked. Never loses the draft."""
        try:
            from app.processing.draft_format import repair_frozen_page_numbers_bytes

            fixed_bytes, fixed = await asyncio.to_thread(
                repair_frozen_page_numbers_bytes, docx_bytes
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.opt(exception=exc).warning(
                "page number repair failed route={}; keeping the file as built", route
            )
            return docx_bytes
        if fixed:
            logger.info("page number repair route={} paragraphs={}", route, fixed)
        return fixed_bytes

    async def _lazy_backfill_template_skeleton(
        self,
        *,
        tpl: Dict[str, Any],
        user_id: str,
        template_id: str,
        bucket: str,
    ) -> Optional[bytes]:
        """Re-download a legacy template's bytes and persist them to GCS.

        Best-effort: returns the bytes on success so the current render
        can use them; the cache is updated in the background so subsequent
        renders skip the round-trip.
        """
        source_url = tpl.get("source_url")
        if not source_url:
            return None
        ext = (tpl.get("extension") or "").lower()
        try:
            from app.processing.document_processor import document_processor

            if not document_processor.http_client:
                await document_processor.initialize()
            content, _size = await document_processor._download_file(
                source_url,
                _filename_for_extraction(
                    tpl.get("name") or "template",
                    ext or "docx",
                ),
            )
        except Exception as exc:
            logger.warning(
                "Lazy template re-download failed (template={}, url expired?): {}",
                template_id,
                exc,
            )
            # Self-heal: 404/NoSuchKey on the source means the file is
            # gone on the backend — purge this orphan from the cache so
            # it stops being matched. Transient/403 errors are left alone.
            if template_id and _is_missing_object_error(exc):
                await self._purge_orphan_template(
                    user_id=user_id, template_id=template_id
                )
            return None

        # SIM-228: a .doc becomes its .docx before it is stored.
        if ext == "doc":
            converted = await _convert_doc_template(content)
            if not converted:
                return None
            content = converted

        # PDFs need conversion before we can store them as an editable
        # DOCX skeleton. Conversion is best-effort; on failure we abort
        # the backfill and the dispatcher falls through to skeleton_clone.
        if ext == "pdf":
            try:
                from app.processing.pdf_to_docx import convert_pdf_to_docx

                converted = await asyncio.to_thread(
                    convert_pdf_to_docx, content, tpl.get("name") or "template",
                )
                if not converted:
                    logger.warning(
                        "Lazy PDFDOCX conversion produced no usable output "
                        "(template={}) — skipping backfill",
                        template_id,
                    )
                    return None
                content = converted
            except Exception as exc:
                logger.warning(
                    "Lazy PDFDOCX conversion raised (template={}): {}",
                    template_id, exc,
                )
                return None

        try:
            from app.storage import gcs as _gcs

            blob_name = _template_skeleton_blob(
                user_id, template_id, tpl.get("scope"), tpl.get("version")
            )
            await asyncio.to_thread(
                _gcs.upload_bytes,
                bucket,
                blob_name,
                content,
                _DOCX_MIME,
                public=False,
            )
            new_uri = f"gs://{bucket}/{blob_name}"
        except Exception as exc:
            logger.warning(
                "Lazy template upload to GCS failed (template={}): {}",
                template_id,
                exc,
            )
            return content  # still usable for this render

        try:
            from app.langgraph.template_store import template_store

            updated_payload = dict(tpl)
            updated_payload["template_docx_gcs_uri"] = new_uri
            await template_store.put(
                user_id=user_id,
                template_id=template_id,
                payload=updated_payload,
            )
            logger.info(
                "Lazy backfill complete — template={} now has skeleton at {}",
                template_id,
                new_uri,
            )
        except Exception as exc:
            logger.debug(
                "Lazy template cache update failed (template={}): {}",
                template_id,
                exc,
            )

        return content

    # ------------------------------------------------------------------ render

    async def _export_tracked_revision(
        self,
        *,
        base_docx: bytes,
        base_markdown: str,
        revised_markdown: str,
        workspace_id: str,
        finalize_docx: Optional[Callable[[bytes], Awaitable[bytes]]] = None,
    ) -> Tuple[Optional[str], bool, str]:
        """Upload the lawyer's file with the revision as tracked changes.

        SIM-234: ``finalize_docx`` runs on the tracked bytes just before the
        upload (see :meth:`_export_draft_docx`).

        Returns ``(download_url, tracked_changes, reason)``. ``download_url``
        is None on every fallback (the caller then builds the clean file);
        ``reason`` is a fixed code. One ``draft_tracked_changes`` line.
        """
        from app.core.config import settings as _settings
        from app.processing.docx_track_changes import build_tracked_revision
        from app.storage.draft_files import draft_bucket, upload_draft_docx

        ratio = float(getattr(_settings, "draft_tracked_changes_max_changed_ratio", 0.4))
        # Compare like with like: the base goes through the same
        # post-processing as the delivered revision, so the normaliser's
        # repairs or a totals marker are never shown as the AI's edits.
        base_for_diff = _check_totals(normalize_if_enabled(base_markdown))
        result = None
        reason = "error"
        url: Optional[str] = None
        try:
            if not draft_bucket():
                reason = "no_bucket"
            else:
                result = await asyncio.to_thread(
                    build_tracked_revision,
                    base_docx,
                    base_for_diff,
                    revised_markdown,
                    max_changed_ratio=ratio,
                )
                reason = result.reason
                if result.docx is not None:
                    data = result.docx
                    # SIM-245: the lawyer's comments, before the review's.
                    data = await _with_lawyer_comments(data)
                    if finalize_docx is not None:
                        data = await finalize_docx(data)
                    url = await asyncio.to_thread(upload_draft_docx, workspace_id, data)
        except asyncio.CancelledError:
            logger.warning("draft_tracked_changes cancelled")
            raise
        except Exception as exc:
            logger.warning("draft_tracked_changes failed: {}", type(exc).__name__)
            reason = "upload_failed" if result is not None and result.docx is not None else "error"
            url = None
        tracked = bool(url) and result is not None and result.has_changes
        logger.info(
            "draft_tracked_changes outcome={} inserted={} deleted={} changed_blocks={} "
            "unmatched={} reason={}",
            "applied" if url else "fallback",
            result.inserted if result else 0,
            result.deleted if result else 0,
            result.changed_blocks if result else 0,
            result.unmatched if result else 0,
            reason,
        )
        return url, tracked, reason

    async def _render_and_attach(
        self,
        *,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        lawyer_instructions: Optional[str],
        mode_override: Optional[str],
        revision_instruction: Optional[str] = None,
    ) -> Dict[str, Any]:
        role = (case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper()
        case_summary = case_context.get("case_summary") or ""
        case_facts = case_context.get("case_facts_brief") or ""
        draft_title = session_state.get("draft_title") or "New Draft"
        gathered = session_state.get("gathered_facts") or {}
        user_id = session_state.get("user_id") or case_context.get("user_id") or ""

        # Resolve template text on render (cache may have been hydrated since kickoff).
        template_text: Optional[str] = None
        template_name: Optional[str] = session_state.get("template_name")
        template_id: Optional[str] = session_state.get("template_id")
        tpl: Optional[Dict[str, Any]] = None
        if template_id and user_id:
            tpl = await self.get_template(user_id=user_id, template_id=template_id)
            if tpl:
                template_text = (tpl.get("extracted_text") or "").strip()
                template_name = template_name or tpl.get("name")

        source_value = session_state.get("source") or (
            "template" if template_id else "blank"
        )
        mode = mode_override or source_value or "blank"
        # SIM-220: a revision of the lawyer's own file (base adopted this
        # turn) is delivered as tracked changes when the setting is on.
        revision_base = (
            _TURN_REVISION_BASE.get()
            if mode == "revision" and _tracked_revisions_enabled()
            else None
        )

        # Template tone / filing context — drives the draft's voice (template
        # tone wins over the default register). Prefer the values carried in
        # session_state from kickoff; fall back to the freshly-loaded template
        # payload (e.g. after a reconnect rebuilt the session).
        template_tone = (session_state.get("template_tone") or "").strip()
        filing_context = (session_state.get("filing_context") or "").strip()
        if tpl and not template_tone:
            template_tone = (tpl.get("template_tone") or "").strip()
        if tpl and not filing_context:
            filing_context = (tpl.get("filing_context") or "").strip()

        # Lawyer-approved drafting controls (depth / structure / guardrails).
        # Prefer the values carried in session_state from kickoff; fall back to
        # the freshly-loaded template payload. Empty → render keeps its default.
        draft_depth = (session_state.get("draft_depth") or "").strip()
        draft_structure = (session_state.get("draft_structure") or "").strip()
        guardrail_level = (session_state.get("guardrail_level") or "").strip()
        if tpl:
            draft_depth = draft_depth or (tpl.get("draft_depth") or "").strip()
            draft_structure = draft_structure or (tpl.get("draft_structure") or "").strip()
            guardrail_level = guardrail_level or (tpl.get("guardrail_level") or "").strip()

        # Diagnostic: make it unambiguous whether this render is driven by a
        # template (and which one) or is a from-scratch generation. If
        # template_chars=0 here, the draft CANNOT mirror any template — the
        # issue is upstream (no templateId on the click / template not in the
        # store), not the render prompt.
        logger.info(
            "Draft render: mode={} template_id={} template_name={!r} "
            "template_chars={} gathered_facts={}",
            mode,
            template_id or "(none)",
            template_name or "(none)",
            len(template_text or ""),
            len(gathered) if isinstance(gathered, dict) else 0,
        )

        prev_version = int(session_state.get("current_draft_version") or 0)
        new_version = prev_version + 1
        session_state["draft_status"] = "revising" if mode == "revision" else "ready"

        # SIM-237: advocates' values reach the render only as tokens (the
        # previous draft or revision base, gathered values, the lawyer's
        # words); the slot-label instruction carries labels, never values.
        advocate_ctx = _turn_advocate_ctx()
        prompt = build_draft_render_prompt(
            role=role,
            case_summary=case_summary,
            case_facts_brief=case_facts,
            template_name=template_name,
            template_text=template_text,
            gathered_facts_json=json.dumps(_mask_values(gathered), ensure_ascii=False),
            draft_title=draft_title,
            lawyer_instructions=_mask_turn(lawyer_instructions),
            mode=mode,
            previous_draft_markdown=_mask_turn(session_state.get("last_draft_markdown")) or None,
            revision_instruction=_mask_turn(revision_instruction),
            template_tone=template_tone or None,
            filing_context=filing_context or None,
            draft_depth=draft_depth or None,
            structure_style=draft_structure or None,
            guardrail_level=guardrail_level or None,
            # Decides the document CLASS (correspondence vs court filing).
            # session_state is the fallback: after a reconnect the template
            # fetch above can come back empty, and the class must not flip.
            template_document_type=(
                (tpl or {}).get("document_type")
                or session_state.get("template_document_type")
                or ""
            ),
            advocate_slot_labels=advocate_ctx is not None,
            # A chamber directory counts too: this side's advocate is the
            # lawyer's pick or a placeholder, never counsel from the papers.
            advocate_on_record=bool(
                advocate_ctx is not None
                and (advocate_ctx.on_record or advocate_ctx.directory)
            ),
        )
        prompt = _with_token_instruction(prompt)
        if revision_base is not None:
            # Untouched text must come back verbatim, or every rewording the
            # model allows itself shows up as a suggested change.
            prompt = f"{prompt}\n\n{TRACKED_REVISION_VERBATIM_INSTRUCTION}"
        try:
            # LOW thinking preserves the full 64k output budget for draft text;
            # MEDIUM/HIGH consumes ~60k on reasoning leaving only ~2-3k visible,
            # causing truncation. Matches the profile/kickoff long-form paths.
            # Falls back to legacy generate() if SDK absent.
            # Stable route key: LLM_ROUTES={"draft_render": [...]} can send the
            # draft itself to a stronger model without moving chat or panels.
            raw = await gemini_client.generate_longform(
                prompt,
                system_instruction=DRAFT_RENDER_INSTRUCTION,
                temperature=0.35,
                max_tokens=65536,
                thinking_level="LOW",
                task="draft_render",
            )
        except Exception as e:
            logger.error("Draft render LLM call failed: {}", e)
            session_state["draft_status"] = "gathering_info"
            session_state["last_assistant_message"] = (
                "I ran into an issue while preparing the draft. "
                "Please retry, or share any additional details that may help."
            )
            return session_state

        markdown = _strip_code_fences(raw).strip()
        if not markdown:
            session_state["draft_status"] = "gathering_info"
            session_state["last_assistant_message"] = (
                "The draft could not be generated. Please confirm the details "
                "you have provided and try again."
            )
            return session_state
        # SIM-202: repair tables, escaped placeholders, deep headings and
        # rules before anything compares, stores or renders the draft — the
        # regressed-value restore below matches on clean ``<Label>`` tokens.
        markdown = normalize_if_enabled(markdown)
        # SIM-237: restore tokens and fill the advocate slots BEFORE the
        # regressed-value restore, so a filled slot is never "restored" from
        # an older line and the restore sees the same values as the draft.
        markdown = _fill_advocates(markdown)

        # Re-render safety net: a revision/re-render must never re-blank a field
        # that was already filled (e.g. fill the execution date and lose the
        # enrolment number). Restore any value the new draft turned back into a
        # placeholder, using the previous draft as the source of truth.
        prior_markdown = (session_state.get("last_draft_markdown") or "").strip()
        if prior_markdown:
            markdown, _restored = _restore_regressed_values(prior_markdown, markdown)
            if _restored:
                logger.info(
                    "Re-render restored {} re-blanked field(s) from the prior "
                    "draft: {}",
                    len(_restored),
                    _restored,
                )

        # If the draft was previously translated, re-apply the same language so
        # the revised draft is delivered in the user's chosen language rather than
        # reverting to English. Non-fatal: on failure the English revision ships.
        _active_lang = (session_state.get("draft_language") or "").strip()
        if _active_lang and _active_lang.lower() not in ("", "english"):
            _tr_prompt = _with_token_instruction(build_draft_translate_prompt(
                role=role,
                case_summary=case_summary,
                draft_markdown=_mask_turn(markdown) or "",
                target_language=_active_lang,
            ))
            try:
                _tr_raw = await gemini_client.generate_longform(
                    _tr_prompt,
                    system_instruction=DRAFT_TRANSLATE_INSTRUCTION,
                    temperature=0.2,
                    max_tokens=65536,
                    thinking_level="LOW",
                )
                _tr_text = _strip_code_fences(_tr_raw).strip()
                if _tr_text:
                    markdown = _tr_text
                    logger.info(
                        "Post-revision re-translation applied (lang={})",
                        _active_lang,
                    )
                else:
                    logger.warning(
                        "Post-revision re-translation returned empty for lang={}; "
                        "keeping English revision",
                        _active_lang,
                    )
            except Exception as _tr_err:
                logger.warning(
                    "Post-revision re-translation failed (lang={}): {} — "
                    "keeping English revision",
                    _active_lang,
                    _tr_err,
                )

        # Deterministic numbering repair — runs LAST, after any
        # re-translation, because translation is itself another LLM pass
        # that can reintroduce the same reset-to-stale-boilerplate-numbers
        # defect it would be fixing. This is the single point all
        # render/revision/re-translation branches converge on before the
        # markdown is shipped to draftDocument.content, exported to .docx,
        # and cached as last_draft_markdown for the next revision's
        # "previous draft" input.
        markdown, _renumbered = _renumber_draft_markdown(markdown)
        if _renumbered:
            logger.info(
                "Renumbered {} paragraph enumerator(s) to repair a broken "
                "sequence in the rendered draft",
                _renumbered,
            )
        # Re-translation is another model pass; normalise once more (idempotent).
        markdown = normalize_if_enabled(markdown)
        # SIM-209: the model never does arithmetic — re-add every table total.
        markdown = _check_totals(markdown)
        # SIM-237: again after the last model pass (re-translation); idempotent.
        markdown = _fill_advocates(markdown)

        # Generate the .docx artifact, upload to GCS, and collect the
        # download URL. Any failure here is non-fatal — markdown still
        # ships in `draftDocument.content` and the URL is simply
        # omitted. Case context is forwarded so the placeholder-fill
        # path (when the template uses [bracket]-style slots) can map
        # each slot to a value from the lawyer's gathered facts.
        # SIM-220: on a revision of the lawyer's own file, the file comes back
        # with the AI's edits as tracked changes. Any fallback builds the
        # clean file below, exactly as SIM-219 does.
        async def _export(
            finalize: Optional[Callable[[bytes], Awaitable[bytes]]] = None,
        ) -> Tuple[Optional[str], bool, Optional[str]]:
            url: Optional[str] = None
            tracked = False
            reason: Optional[str] = None
            # SIM-234: the review-comments hook, only when the flag is on.
            hook = {"finalize_docx": finalize} if finalize is not None else {}
            if revision_base is not None:
                url, tracked, reason = await self._export_tracked_revision(
                    base_docx=revision_base[0],
                    base_markdown=revision_base[1],
                    revised_markdown=markdown,
                    workspace_id=session_state.get("workspace_id") or "",
                    **hook,
                )
            elif mode == "revision" and _TURN_REVISION_BASE.get() is not None:
                logger.info(
                    "draft_tracked_changes outcome=off inserted=0 deleted=0 "
                    "changed_blocks=0 unmatched=0 reason=setting_off"
                )
            if url is None:
                url = await self._export_draft_docx(
                    markdown=markdown,
                    draft_title=draft_title,
                    tpl=tpl,
                    user_id=user_id,
                    template_id=template_id,
                    workspace_id=session_state.get("workspace_id") or "",
                    actionable_id=session_state.get("actionable_id") or "",
                    version=new_version,
                    role=role,
                    case_summary=case_summary,
                    case_facts_brief=case_facts,
                    gathered_facts=gathered,
                    lawyer_instructions=lawyer_instructions,
                    **hook,
                )
            return url, tracked, reason

        template_document_type = (
            (tpl or {}).get("document_type")
            or session_state.get("template_document_type")
            or ""
        )
        document_class = infer_document_class(draft_title, template_document_type)
        stray = (
            _unsupported_draft_citations(markdown)
            if document_class == DOC_CLASS_CORRESPONDENCE
            else []
        )

        # SIM-230: the review runs alongside the export, both awaited by this
        # turn (no detached task), so a cancelled turn cancels both.
        # SIM-234: with the comments flag on, the export waits for the review
        # just before its upload (``_annotate``), so the file is uploaded once,
        # with the review's comments in it.
        review: Optional[Dict[str, Any]] = None
        comments_on = False
        comments_state: Dict[str, Any] = {}
        # SIM-239: the sources of the draft's dates and amounts, matched in
        # code against the stored evidence, alongside the review and bounded
        # by DRAFT_SOURCES_TIMEOUT_SECONDS. Turn-local, never detached.
        sources_on = _draft_sources_enabled()
        sources: Optional[Dict[str, Any]] = None
        sources_state: Dict[str, Any] = {}

        async def _bounded_sources() -> Optional[Dict[str, Any]]:
            from app.core.config import settings as _settings
            from app.rag.draft_sources import OUTCOME_TIMEOUT, draft_sources, log_outcome

            timeout = float(getattr(_settings, "draft_sources_timeout_seconds", 8.0) or 0)
            started = time.monotonic()
            try:
                async with asyncio.timeout(timeout if timeout > 0 else None):
                    return await draft_sources(
                        markdown,
                        workspace_id=(
                            session_state.get("workspace_id")
                            or case_context.get("workspace_id") or ""
                        ),
                        version=new_version,
                        gathered_facts=gathered if isinstance(gathered, dict) else {},
                        is_filled=self._is_filled_value,
                        draft_language=session_state.get("draft_language"),
                    )
            except TimeoutError:
                log_outcome(OUTCOME_TIMEOUT, int((time.monotonic() - started) * 1000))
                return None

        if _draft_review_enabled():
            from app.langgraph.draft_review import pop_comment_anchors, review_draft

            comments_on = _review_comments_enabled()
            loop = asyncio.get_running_loop()
            review_ready: asyncio.Future = loop.create_future()

            async def _review() -> Optional[Dict[str, Any]]:
                ready: Tuple[Optional[Dict[str, Any]], Dict[str, str]] = (None, {})
                sources_task = asyncio.ensure_future(_bounded_sources()) if sources_on else None
                try:
                    r = await review_draft(
                        markdown=markdown,
                        version=new_version,
                        role=role,
                        draft_title=draft_title,
                        document_type=template_document_type,
                        document_class=document_class,
                        structure_outline=session_state.get("structure_outline") or [],
                        interactive_variables=(tpl or {}).get("interactive_variables") or [],
                        gathered_facts=gathered if isinstance(gathered, dict) else {},
                        is_filled=self._is_filled_value,
                        unsupported_citations=stray,
                        citation_budget=_CORRESPONDENCE_CITATION_BUDGET,
                        template_tone=template_tone,
                        filing_context=filing_context,
                        guardrail_level=guardrail_level,
                        case_summary=case_summary,
                        case_facts_brief=case_facts,
                        applicable_laws_brief=case_context.get("applicable_laws_brief") or "",
                        draft_language=session_state.get("draft_language"),
                        **_advocate_review_kwargs((tpl or {}).get("interactive_variables")),
                    )
                    if sources_task is not None:
                        # SIM-239: merged before the anchors are popped (ids
                        # are renumbered) and before the comments are written.
                        found = await sources_task
                        sources_state["result"] = found
                        if r is not None and found:
                            from app.langgraph.draft_review import add_findings
                            from app.rag.draft_sources import unsourced_finding

                            finding = unsourced_finding(found.get("items") or [])
                            if finding:
                                r = add_findings(r, [finding])
                    # Anchors are internal: removed before anything stores
                    # or emits the review, whether or not the flag is on.
                    ready = (r, pop_comment_anchors(r) if r else {})
                    return r
                except asyncio.CancelledError:
                    if not review_ready.done():
                        review_ready.cancel()
                    raise
                finally:
                    if sources_task is not None and not sources_task.done():
                        sources_task.cancel()
                    if not review_ready.done():
                        review_ready.set_result(ready)

            async def _annotate(docx: bytes) -> bytes:
                # Awaited once; a tracked-path fallback calls the hook again
                # on the bytes actually uploaded and does not wait again.
                r, anchors = await review_ready
                if not r:
                    comments_state.update(result=None, ms=0)
                    return docx
                started = loop.time()
                fact_args: List[Any] = []
                found = sources_state.get("result")
                if found and _draft_sources_comments_enabled():
                    from app.rag.draft_sources import fact_comment_items

                    facts = fact_comment_items(markdown, found.get("items") or [])
                    if facts:
                        fact_args.append(facts)
                try:
                    res = await asyncio.to_thread(
                        _annotate_with_review, docx, r, anchors, *fact_args
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("draft_review_comments hook failed: {}", type(exc).__name__)
                    res = None
                # Last call wins: it describes the file that was uploaded.
                comments_state.update(
                    result=res, ms=int((loop.time() - started) * 1000), failed=res is None,
                )
                return res.docx if res is not None else docx

            (download_url, tracked_changes, tracked_reason), review = await asyncio.gather(
                _export(_annotate if comments_on else None),
                _review(),
            )
            sources = sources_state.get("result")
        elif sources_on:
            # SIM-239: sources without a review: no review item, no comments.
            (download_url, tracked_changes, tracked_reason), sources = await asyncio.gather(
                _export(), _bounded_sources(),
            )
        else:
            download_url, tracked_changes, tracked_reason = await _export()
        if comments_on:
            res = comments_state.get("result")
            in_document = bool(
                review is not None and download_url and res is not None
                and res.applied and res.placed >= 1
            )
            if in_document:
                review["inDocument"] = True
            logger.info(
                "draft_review_comments outcome={} placed={} suggestions={} placeholders={} "
                "anchor_quote={} anchor_location={} anchor_marker={} fallback={} "
                "limit_hit={} in_document={} ms={} facts={} facts_unplaced={}",
                "error" if comments_state.get("failed") else _comments_outcome_code(res),
                res.placed if res is not None else 0,
                res.suggestions if res is not None else 0,
                res.placeholders if res is not None else 0,
                res.anchor_quote if res is not None else 0,
                res.anchor_location if res is not None else 0,
                res.anchor_marker if res is not None else 0,
                res.fallback if res is not None else 0,
                "yes" if res is not None and res.limit_hit else "no",
                "yes" if in_document else "no",
                comments_state.get("ms", 0),
                getattr(res, "facts", 0) if res is not None else 0,
                getattr(res, "facts_unplaced", 0) if res is not None else 0,
            )

        draft_document = {
            "title": draft_title,
            "format": "markdown",
            "content": markdown,
            "version": new_version,
            "sourceTemplateId": template_id,
            "sourceTemplateName": template_name,
            "sourceType": source_value,
            "wordCount": _word_count(markdown),
            "downloadUrl": download_url,
            **_docx_delivery_fields(markdown, download_url),
        }
        if tracked_changes:
            draft_document["trackedChanges"] = True
        # Log any slots that survived as unfilled placeholders — diagnostic
        # only; the draft ships regardless and the lawyer can fill gaps in a
        # follow-up turn. Not surfaced in the user-facing message.
        residual = _residual_placeholders(markdown)
        if residual:
            logger.info(
                "Render left {} residual placeholder(s) (template={}): {}",
                len(residual),
                template_id or "(none)",
                residual[:12],
            )

        # Correspondence should be argued from the instrument and the record;
        # a notice stacked with sections is the regression this class exists to
        # prevent. Log-only — the draft ships either way and the lawyer stays
        # in control of the document's content.
        if document_class == DOC_CLASS_CORRESPONDENCE:
            if len(stray) > _CORRESPONDENCE_CITATION_BUDGET:
                logger.warning(
                    "Correspondence draft carries {} non-load-bearing "
                    "citation(s) (title={!r}, template={}): {}",
                    len(stray),
                    draft_title,
                    template_id or "(none)",
                    stray[:8],
                )

        session_state["draft_status"] = "ready"
        session_state["current_draft_version"] = new_version
        session_state["last_draft_markdown"] = markdown
        session_state["last_draft_document"] = draft_document
        if review is not None:
            # Saved with the session (drafting_session cache kind, erased by
            # the workspace purge); echoed while this version is on screen.
            session_state["last_draft_review"] = review
        else:
            session_state.pop("last_draft_review", None)
        if sources is not None:
            # SIM-239: same record and echo rule as the review.
            session_state["last_draft_sources"] = {
                "version": new_version, "items": sources.get("items") or [],
            }
        else:
            session_state.pop("last_draft_sources", None)
        session_state["last_assistant_message"] = markdown
        if tracked_reason == TRACKED_REASON_TOO_MANY:
            # Tell the lawyer why this revision is a clean file, not
            # suggested changes. Technical fallbacks are only logged.
            session_state["last_assistant_message"] = (
                f"{markdown}\n\n{TRACKED_FALLBACK_NOTICE}"
            )
        session_state["open_questions"] = []
        # Transient flag — true ONLY on the turn that just produced a draft
        # body, so BE can distinguish draft delivery from acknowledgements /
        # follow-up question turns. Consumed (popped) in handle_turn.
        session_state["_draft_just_delivered"] = True
        return session_state

    async def _handle_finalize_export(
        self,
        *,
        case_context: Dict[str, Any],
        session_state: Dict[str, Any],
        request_fields: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Re-export the already-approved draft as a fresh DOCX (no AI call).

        Triggered when the lawyer types "Generate Final Draft", "finalize
        the draft", "export draft", etc. AFTER a draft has been rendered
        and is sitting at ``draft_status == "ready"``. We re-run the DOCX
        renderer on the cached ``last_draft_markdown``, upload the result
        to GCS, and surface a new signed URL — content is unchanged, only
        the file is regenerated. No Gemini round-trip, no follow-up menu.
        """
        markdown = (session_state.get("last_draft_markdown") or "").strip()
        if not markdown:
            session_state["last_assistant_message"] = (
                "I do not yet have a draft to finalise. Tell me which "
                "document you would like me to draft and I will get started."
            )
            return session_state
        # Drafts stored before SIM-202 are repaired on their next export.
        markdown = normalize_if_enabled(markdown)
        session_state["last_draft_markdown"] = markdown

        draft_title = session_state.get("draft_title") or "Final Draft"
        template_id: Optional[str] = session_state.get("template_id")
        template_name: Optional[str] = session_state.get("template_name")
        user_id = (
            (request_fields or {}).get("userId")
            or session_state.get("user_id")
            or (case_context or {}).get("user_id")
            or ""
        )
        workspace_id = (
            (request_fields or {}).get("workspaceId")
            or session_state.get("workspace_id")
            or ""
        )
        actionable_id = (
            (request_fields or {}).get("actionableId")
            or session_state.get("actionable_id")
            or ""
        )

        tpl: Optional[Dict[str, Any]] = None
        if template_id and user_id:
            try:
                tpl = await self.get_template(
                    user_id=user_id, template_id=template_id
                )
            except Exception as exc:
                logger.warning(
                    "Finalize: could not fetch template {} for user {}: {}",
                    template_id,
                    user_id,
                    exc,
                )
                tpl = None
            if tpl:
                template_name = template_name or tpl.get("name")

        prev_version = int(session_state.get("current_draft_version") or 0)
        new_version = prev_version + 1

        download_url: Optional[str] = await self._export_draft_docx(
            markdown=markdown,
            draft_title=draft_title,
            tpl=tpl,
            user_id=user_id,
            template_id=template_id,
            workspace_id=workspace_id,
            actionable_id=actionable_id,
            version=new_version,
            role=(case_context.get("role") or DEFAULT_WORKSPACE_ROLE).upper(),
            case_summary=case_context.get("case_summary") or "",
            case_facts_brief=case_context.get("case_facts_brief") or "",
            gathered_facts=session_state.get("gathered_facts") or {},
        )

        source_value = session_state.get("source") or (
            "template" if template_id else "blank"
        )
        draft_document = {
            "title": draft_title,
            "format": "markdown",
            "content": markdown,
            "version": new_version,
            "sourceTemplateId": template_id,
            "sourceTemplateName": template_name,
            "sourceType": source_value,
            "wordCount": _word_count(markdown),
            "downloadUrl": download_url,
            **_docx_delivery_fields(markdown, download_url),
        }
        session_state["draft_status"] = "ready"
        session_state["current_draft_version"] = new_version
        session_state["last_draft_document"] = draft_document
        # SIM-230: a re-export is a new version with no review of its own
        # (SIM-239: and no sources).
        session_state.pop("last_draft_review", None)
        session_state.pop("last_draft_sources", None)
        session_state["last_assistant_message"] = markdown
        session_state["open_questions"] = []
        session_state["_draft_just_delivered"] = True
        # Any pending menu is moot now — the lawyer chose the finalise
        # path, not one of the offered alternatives.
        session_state.pop("last_offered_options", None)
        return session_state

    # ------------------------------------------------------------------ utils

    # Missing-Information Matrix priorities (engine analysis phase). Anything
    # the model doesn't classify defaults to "Important" — askable but not a
    # hard blocker.
    _QUESTION_CLASSES = {"Critical", "Important", "Optional"}

    @staticmethod
    def _is_filled_value(v: Any) -> bool:
        """True iff a gathered value is a real, usable answer (not blank / a
        placeholder / a 'to be determined' stub)."""
        if v is None:
            return False
        s = str(v).strip()
        if not s:
            return False
        low = s.lower()
        if low in ("tbd", "to be determined", "n/a", "na", "none", "null", "-", "—"):
            return False
        if s.startswith("<") and s.endswith(">"):
            return False
        return True

    def _ensure_registry_coverage(
        self,
        interactive_variables: Any,
        gathered: Dict[str, Any],
        open_qs: List[Dict[str, str]],
    ) -> "tuple[List[Dict[str, str]], List[Dict[str, str]]]":
        """Deterministic guarantee that EVERY registry variable is either
        auto-filled (a real value in `gathered`) or surfaced as an open
        question. For any variable addressed by neither, append a question
        built from the variable's stored `question` / `label`.

        Returns ``(open_qs_complete, added)`` where ``added`` are the
        coverage-injected questions (empty when the kickoff already covered
        everything). Pure / deterministic — no LLM call."""
        variables = [v for v in (interactive_variables or []) if isinstance(v, dict)]
        if not variables:
            return open_qs, []

        def norm(s: Any) -> str:
            return re.sub(r"[^a-z0-9]+", "_", str(s or "").lower()).strip("_")

        addressed: set = set()
        for k, val in (gathered or {}).items():
            if self._is_filled_value(val):
                addressed.add(norm(k))
        existing_ids: set = set()
        for q in open_qs or []:
            if not isinstance(q, dict):
                continue
            qid = norm(q.get("id"))
            addressed.add(qid)
            existing_ids.add(qid)
            head = (q.get("label") or "").split(":", 1)[0]
            if head:
                addressed.add(norm(head))

        out = list(open_qs or [])
        added: List[Dict[str, str]] = []
        for var in variables:
            vid = norm(var.get("id"))
            vlabel = norm(var.get("label"))
            if not (vid or vlabel):
                continue
            if (vid and vid in addressed) or (vlabel and vlabel in addressed):
                continue
            label = (var.get("label") or var.get("id") or "Detail").strip()
            question = (var.get("question") or f"What is the {label}?").strip()
            qid = (var.get("id") or "").strip() or norm(label) or f"var_{len(out) + 1}"
            if norm(qid) in existing_ids:
                continue
            classification = "Critical" if var.get("required", True) else "Important"
            entry = {
                "id": qid,
                "label": f"{label}: {question}",
                "classification": classification,
            }
            out.append(entry)
            added.append(entry)
            existing_ids.add(norm(qid))
            addressed.add(norm(qid))
            if vlabel:
                addressed.add(vlabel)

        return out[: self._MAX_INTERACTIVE_VARIABLES], added

    # Words ignored when comparing question labels for duplication — generic
    # connectors and slot-noise that don't carry the question's meaning.
    _QUESTION_STOPWORDS = frozenset({
        "the", "of", "for", "a", "an", "and", "or", "to", "is", "are", "what",
        "this", "that", "details", "detail", "number", "no", "please",
        "provide", "specific", "full", "client", "clients", "mr", "mrs", "ms",
        "their", "his", "her", "name", "value", "amount",
    })

    @classmethod
    def _question_tokens(cls, label: str) -> "set[str]":
        """Significant token set of a question label (the part before ':'),
        with stopwords and short noise removed — used to detect duplicates."""
        head = (label or "").split(":", 1)[0]
        toks = re.findall(r"[a-z0-9]+", head.lower())
        return {t for t in toks if t not in cls._QUESTION_STOPWORDS and len(t) > 2}

    def _dedup_questions_by_tokens(
        self, qs: List[Dict[str, str]]
    ) -> List[Dict[str, str]]:
        """Deterministic safe de-dup: collapse questions whose significant
        token sets are IDENTICAL (pure rephrasings, e.g. 'Client Professional
        Background' vs 'Professional Background'). Keeps the most-critical of
        each duplicate group (then the longest label), preserving order.
        Equal-set only — subset/umbrella/synonym cases are left to the LLM
        pass, which avoids dropping a genuinely-distinct value here."""
        if len(qs) < 2:
            return qs
        rank = {"Critical": 0, "Important": 1, "Optional": 2}
        best_by_key: "dict[frozenset, int]" = {}
        order: List[int] = []
        for i, q in enumerate(qs):
            toks = self._question_tokens(q.get("label", ""))
            if not toks:
                order.append(i)  # keep label-less / tokenless questions as-is
                continue
            key = frozenset(toks)
            cur = best_by_key.get(key)
            if cur is None:
                best_by_key[key] = i
                order.append(i)
            else:
                # Duplicate token set — keep the better of the two.
                cq, nq = qs[cur], q
                better_new = (
                    rank.get(nq.get("classification"), 1)
                    < rank.get(cq.get("classification"), 1)
                ) or (
                    rank.get(nq.get("classification"), 1)
                    == rank.get(cq.get("classification"), 1)
                    and len(nq.get("label", "")) > len(cq.get("label", ""))
                )
                if better_new:
                    best_by_key[key] = i
                    order[order.index(cur)] = i
        return [qs[i] for i in order]

    async def _consolidate_questions_llm(
        self, qs: List[Dict[str, str]]
    ) -> List[Dict[str, str]]:
        """LLM pass: drop semantically-redundant questions that share no words
        (synonyms, and umbrellas that group more specific questions in the
        list). Returns the list with the model-identified `dropIds` removed.

        Safe by construction: it only ever DROPS ids that exist in the input;
        ignores a suspicious result that would remove half or more of the
        questions; and falls back to the input unchanged on any failure."""
        if len(qs) < 2:
            return qs
        valid_ids = {(q.get("id") or "").strip() for q in qs if q.get("id")}
        try:
            raw = await gemini_client.generate(
                build_question_dedup_prompt(qs),
                system_instruction=QUESTION_DEDUP_INSTRUCTION,
                temperature=0.0,
                max_tokens=2000,
                response_mime_type="application/json",
            )
        except Exception as exc:
            logger.warning("Question de-dup LLM call failed (non-fatal): {}", exc)
            return qs
        parsed = _parse_json_object(raw) or {}
        raw_drop = parsed.get("dropIds")
        if not isinstance(raw_drop, list):
            return qs
        drop = {
            str(d).strip()
            for d in raw_drop
            if str(d).strip() in valid_ids
        }
        if not drop:
            return qs
        if len(drop) >= len(qs):  # never drop everything
            logger.warning(
                "Question de-dup: model asked to drop all/most ({}/{}) — "
                "ignoring",
                len(drop),
                len(qs),
            )
            return qs
        kept = [q for q in qs if (q.get("id") or "").strip() not in drop]
        logger.info(
            "Question de-dup: removed {} redundant question(s): {}",
            len(drop),
            sorted(drop),
        )
        return kept or qs

    async def _dedup_kickoff_questions(
        self, qs: List[Dict[str, str]]
    ) -> List[Dict[str, str]]:
        """Hybrid de-dup of the final kickoff question set: a deterministic
        identical-token pass (cheap, always safe) followed by an LLM pass for
        synonym / umbrella-vs-parts duplicates that share no words. Never
        raises and never returns an empty list when given input."""
        if len(qs) < 2:
            return qs
        deduped = self._dedup_questions_by_tokens(qs)
        try:
            deduped = await self._consolidate_questions_llm(deduped)
        except Exception as exc:
            logger.warning("Kickoff question de-dup (LLM) failed: {}", exc)
        return deduped or qs

    def _normalize_open_questions(
        self, raw: Any, limit: int = 10
    ) -> List[Dict[str, str]]:
        if not isinstance(raw, list):
            return []
        seen_ids: set = set()
        out: List[Dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            qid = (item.get("id") or "").strip()
            label = (item.get("label") or "").strip()
            if not qid:
                # Derive a stable id from the label if the model forgot.
                slug = re.sub(r"[^a-z0-9]+", "_", (label or "").lower()).strip("_")
                qid = slug[:48] or f"q_{len(out) + 1}"
            if qid in seen_ids or not label:
                continue
            seen_ids.add(qid)
            # Carry the Missing-Information Matrix priority through (optional,
            # additive — frontend may ignore it). Default to "Important".
            classification = (item.get("classification") or "").strip().title()
            if classification not in self._QUESTION_CLASSES:
                classification = "Important"
            out.append(
                {"id": qid, "label": label, "classification": classification}
            )
        return out[: max(1, limit)]

    # Acknowledgement vocabulary used to detect "ok" / "thanks" replies after
    # a delivered draft so we do not spuriously re-render. Drafting-local on
    # purpose; intelligence chat keeps its own `is_user_affirmation_to_continue`
    # in `app/langgraph/chat_nodes.py` because that helper triggers continuation,
    # not the opposite (no-op acknowledgement) behaviour we need here.
    _ACK_PHRASES = frozenset(
        {
            # Pure affirmations
            "ok", "okay", "k", "kk", "yes", "yeah", "yep", "yup", "sure",
            "fine", "done", "right", "alright", "all right",
            # Positive feedback
            "thanks", "thank you", "thx", "ty", "tysm", "tq",
            "great", "perfect", "nice", "cool", "awesome", "super",
            "good", "good one", "well done",
            "looks good", "looks fine", "looks great", "looks ok",
            "all good", "that works", "works for me", "sounds good",
            "this is good", "this looks good",
            # Closing-out phrases
            "no thanks", "no thank you", "nothing else", "thats it", "that's it",
            "no changes", "no edits", "no more", "done thanks",
        }
    )

    _ACK_TOKENS = frozenset(
        {
            "ok", "okay", "k", "kk", "yes", "yeah", "yep", "yup", "sure",
            "fine", "done", "right", "alright",
            "thanks", "thank", "you", "thx", "ty", "tysm", "tq",
            "great", "perfect", "nice", "cool", "awesome", "super",
            "good", "well",
            "looks", "all", "that", "this", "is", "no", "more",
            "works", "for", "me", "sounds", "changes", "edits",
            "nothing", "else", "thats", "it",
        }
    )

    @staticmethod
    def _normalize_ack_text(text: str) -> str:
        """Lowercase, collapse whitespace, strip surrounding punctuation/emoji."""
        if not text:
            return ""
        # Drop emoji and most punctuation; keep letters, digits, apostrophes,
        # and whitespace so phrases like "thank you" / "that's it" survive.
        cleaned = re.sub(r"[^\w\s']", " ", text, flags=re.UNICODE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
        # Strip leading/trailing punctuation residue.
        return cleaned.strip(" \t.!?,;:")

    @classmethod
    def _is_post_draft_acknowledgement(cls, text: str) -> bool:
        """Return True when the lawyer's reply is acknowledgement-only.

        Used after `draft_status == "ready"` to short-circuit the revision
        re-render when the user merely confirmed the draft looks good.
        """
        raw = (text or "").strip()
        if not raw:
            return True  # empty payloads are not edit instructions
        normalised = cls._normalize_ack_text(raw)
        if not normalised:
            return True  # only punctuation / emoji
        # Hard cap on length: anything substantive a lawyer would write to
        # request a real edit will exceed this comfortably.
        if len(normalised) > 60:
            return False
        # Exact-phrase match (covers multi-word fixed expressions).
        if normalised in cls._ACK_PHRASES:
            return True
        # Token-by-token check: every word must belong to the ack vocab.
        tokens = [t for t in normalised.split() if t]
        if not tokens:
            return True
        return all(tok in cls._ACK_TOKENS for tok in tokens)

    # Tight affirmation / negation sets used only when interpreting a
    # short reply against a previously-offered numbered menu. Narrower
    # than `_ACK_PHRASES` on purpose — we want only unambiguous yes/no
    # surface forms here, not "thanks" / "looks good" / etc.
    _AFFIRM_PHRASES = frozenset(
        {
            "yes", "yeah", "yep", "yup", "y",
            "ok", "okay", "k", "kk", "sure",
            "yes please", "yes pls", "ok please",
            "alright", "all right", "fine",
            "go ahead", "proceed", "do it", "do that",
        }
    )
    _NEGATE_PHRASES = frozenset(
        {
            "no", "nope", "nah", "n", "naa",
            "no thanks", "no thank you", "not really",
            "i dont want", "i don't want",
            "no i dont want", "no i don't want",
            "no i dont want it", "no i don't want it",
            "not interested", "skip", "skip it",
        }
    )

    @classmethod
    def _is_pure_affirmation(cls, text: str) -> bool:
        """Strict: True only for unambiguous bare-affirmation messages."""
        if not text:
            return False
        normalised = cls._normalize_ack_text(text)
        return bool(normalised) and normalised in cls._AFFIRM_PHRASES

    @classmethod
    def _is_pure_negation(cls, text: str) -> bool:
        """Strict: True only for unambiguous bare-negation messages."""
        if not text:
            return False
        normalised = cls._normalize_ack_text(text)
        return bool(normalised) and normalised in cls._NEGATE_PHRASES

    # ``Generate Final Draft`` / ``finalize the draft`` and friends — these
    # signal "produce a downloadable file from the draft I already
    # approved", NOT "regenerate the content". Routed to a no-AI export
    # path that re-renders the cached markdown into a fresh DOCX.
    _FINALIZE_NEEDLES = (
        "generate final draft",
        "generate the final draft",
        "generate final",
        "final draft",
        "finalize draft",
        "finalize the draft",
        "finalise draft",
        "finalise the draft",
        "finalize this",
        "finalise this",
        "give me the final",
        "give me final",
        "the final version",
        "export draft",
        "export the draft",
        "download draft",
        "download the draft",
        "produce final",
        "produce the final",
        "i want the final",
    )

    @classmethod
    def _is_finalize_request(cls, text: str) -> bool:
        """True when the user is asking to export the already-approved draft."""
        if not text:
            return False
        normalised = cls._normalize_ack_text(text)
        if not normalised:
            return False
        if len(normalised) > 80:
            return False
        return any(needle in normalised for needle in cls._FINALIZE_NEEDLES)

    # Regex used to extract a numbered menu from the assistant's reply.
    # Matches lines that look like ``1. **Title** — description`` or
    # ``2. **Title**``. The capture group is the bolded title only.
    _OFFERED_OPTION_RE = re.compile(
        r"^\s*\d+\.\s*\*\*([^*\n]+?)\*\*",
        flags=re.MULTILINE,
    )

    @classmethod
    def _extract_offered_options(cls, message: str) -> List[str]:
        """Pull bolded option titles from a numbered list in the AI's reply.

        Used to populate ``session_state['last_offered_options']`` so the
        next turn can interpret short replies (``yes`` / ``no`` / a bare
        document name / a number) against the menu the assistant just
        offered. Returns at most 6 unique titles in order; ``[]`` when
        the message does not contain a recognised menu.
        """
        if not message:
            return []
        options: List[str] = []
        seen: set = set()
        for match in cls._OFFERED_OPTION_RE.finditer(message):
            title = (match.group(1) or "").strip()
            # Strip trailing punctuation that sometimes leaks in
            # (``Title:`` / ``Title —`` etc.).
            title = title.rstrip(":—–-").strip()
            if not title:
                continue
            key = title.lower()
            if key in seen:
                continue
            seen.add(key)
            options.append(title)
            if len(options) >= 6:
                break
        return options

    # Numeric / ordinal aliases for picking an offered option by index.
    _OPTION_NUMERIC_ALIASES = {
        "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5,
        "first": 0, "the first": 0, "first one": 0, "the first one": 0,
        "second": 1, "the second": 1, "second one": 1, "the second one": 1,
        "third": 2, "the third": 2, "third one": 2, "the third one": 2,
        "fourth": 3, "fifth": 4, "sixth": 5,
        "option 1": 0, "option 2": 1, "option 3": 2,
        "option 4": 3, "option 5": 4, "option 6": 5,
    }

    @classmethod
    def _match_offered_option(
        cls,
        user_message: str,
        offered_options: List[str],
    ) -> Optional[str]:
        """Match a short user reply against the previously-offered options.

        Returns the matched option title or ``None``. Matching priority:
          1. Numeric / ordinal alias (``"1"`` / ``"first"`` / ``"option 2"``).
          2. Exact (case-insensitive) match of the option title.
          3. Substring containment in either direction (e.g. user types
             ``"Supporting Affidavit"`` and the option title is
             ``"Supporting Affidavit"`` — works; also matches when the
             user prefixes with ``"I want ..."`` or ``"draft ..."``).
        """
        if not user_message or not offered_options:
            return None
        msg_norm = cls._normalize_ack_text(user_message)
        if not msg_norm:
            return None

        # 1. Numeric / ordinal alias.
        idx = cls._OPTION_NUMERIC_ALIASES.get(msg_norm)
        if idx is not None and 0 <= idx < len(offered_options):
            return offered_options[idx]

        # 2 & 3. Title match (exact or substring).
        for option in offered_options:
            opt_norm = cls._normalize_ack_text(option)
            if not opt_norm:
                continue
            if msg_norm == opt_norm:
                return option
            # Substring: works for "i want criminal complaint" → "criminal complaint".
            if opt_norm in msg_norm or msg_norm in opt_norm:
                # Require the substring to be a non-trivial fraction of one
                # of the strings, so a 2-char user message can't snag a
                # long option title by accident.
                if len(opt_norm) >= 4 and len(msg_norm) >= 4:
                    return option
        return None

    def _compose_questions_message(
        self, open_questions: List[Dict[str, Any]], draft_title: str
    ) -> str:
        """Fallback message used only when the model fails to emit `message`.

        Mirrors the sectioned layout enforced by TEMPLATE_KICKOFF_INSTRUCTION
        so the lawyer's chat stays consistent if the structured-output call
        degrades. Each numbered question reuses the model-supplied label
        (which already carries "Title: question").
        """
        if not open_questions:
            return (
                f"I have initiated the drafting of {draft_title} based on the "
                f"present case context.\n\n"
                f"**Information Required to Complete the Draft:**\n"
                f"All required details have been captured from the case file. "
                f"Generating the draft now."
            )

        questions_block = self._questions_block(open_questions)
        return (
            f"I have initiated the drafting of {draft_title} based on the "
            f"present case context.\n\n"
            f"**Information Required to Complete the Draft:**\n"
            f"To finalise the draft, please provide the following details so "
            f"the document is complete and legally accurate:\n\n"
            f"{questions_block}"
        )

    def _questions_block(self, open_questions: List[Dict[str, Any]]) -> str:
        """Render open questions as ONE grouped, continuously-numbered list
        (Critical → Important → Optional), mirroring the layout enforced by
        TEMPLATE_KICKOFF_INSTRUCTION. Each label is "Title: question"; the
        title is bolded inline. Shared by the fallback composer and the
        full-question merge so every surface shows the same complete list."""
        def _fmt(n: int, q: Dict[str, Any]) -> str:
            label = (q.get("label") or "").strip()
            if ":" in label:
                title_part, question_part = label.split(":", 1)
                return f"{n}. **{title_part.strip()}:** {question_part.strip()}"
            return f"{n}. {label}"

        group_labels = [
            ("Critical", "**Critical (required to finalise the draft):**"),
            ("Important", "**Important (would materially strengthen the draft):**"),
            ("Optional", "**Optional (useful but not essential):**"),
        ]
        blocks: List[str] = []
        counter = 1
        for key, header in group_labels:
            items = [
                q for q in open_questions
                if (q.get("classification") or "Important").title() == key
            ]
            if not items:
                continue
            lines = [header]
            for q in items:
                lines.append(_fmt(counter, q))
                counter += 1
            blocks.append("\n".join(lines))
        if blocks:
            blocks.append(self._PLACEHOLDER_HINT)
        return "\n\n".join(blocks)

    # Tells the lawyer how to get the draft without every answer, so an
    # unanswerable list is never a dead end.
    _PLACEHOLDER_HINT = (
        "_Don't have some of these yet? Answer what you can and say \"to be "
        "confirmed\" for the rest, or reply **proceed**, and I will draft now "
        "with clearly marked placeholders._"
    )

    def _merge_full_questions_into_message(
        self,
        message: str,
        open_questions: List[Dict[str, Any]],
        draft_title: str,
    ) -> str:
        """Splice the COMPLETE grouped question list (from open_questions, the
        source of truth) into the model's kickoff message, so the chat shows
        every unfilled variable in ONE numbered Critical/Important/Optional list
        — never a separate round or a trailing run-on addendum.

        Preserves the model's DOCUMENT UNDERSTANDING + Key Case Details head and
        its Strategic Observations tail; replaces only the question list in
        between. Falls back to the deterministic composer when the message is
        empty or lacks the expected section header."""
        info = "**Information Required to Complete the Draft:**"
        strat = "**Strategic Observations:**"
        if not open_questions:
            # Nothing left to ask: drop the model's own question section
            # (it may list questions removed in code), keep head and tail.
            if not message or info not in message:
                return message
            head, rest = message.split(info, 1)
            tail = strat + rest.split(strat, 1)[1] if strat in rest else ""
            return "{}\n\n{}".format(head.rstrip(), tail).strip()
        if not (message or "").strip():
            return self._compose_questions_message(open_questions, draft_title)

        block = self._questions_block(open_questions)
        intro_default = (
            "To finalise the draft, please provide the following details so "
            "the document is complete and legally accurate:"
        )

        if info not in message:
            # Model didn't emit the section header — insert a clean one before
            # any Strategic Observations, else append at the end.
            if strat in message:
                head, strat_part = message.split(strat, 1)
                return (
                    f"{head.rstrip()}\n\n{info}\n{intro_default}\n\n{block}\n\n"
                    f"{strat}{strat_part}"
                ).strip()
            return f"{message.rstrip()}\n\n{info}\n{intro_default}\n\n{block}"

        head, rest = message.split(info, 1)
        strat_tail = ""
        if strat in rest:
            body, strat_part = rest.split(strat, 1)
            strat_tail = f"{strat}{strat_part}"
        else:
            body = rest
        # Keep the model's intro paragraph (what is preserved / stripped), which
        # sits between the header and the first priority sub-label.
        intro = body
        for sub in ("**Critical", "**Important", "**Optional"):
            if sub in intro:
                intro = intro.split(sub, 1)[0]
                break
        intro = intro.strip() or intro_default

        out = f"{head.rstrip()}\n\n{info}\n{intro}\n\n{block}"
        if strat_tail.strip():
            out = f"{out}\n\n{strat_tail.strip()}"
        return out.strip()

    async def _safe_llm_json(
        self,
        *,
        prompt: str,
        system_instruction: str,
        temperature: float,
        max_tokens: int,
    ) -> str:
        try:
            return await gemini_client.generate(
                prompt,
                system_instruction=system_instruction,
                temperature=temperature,
                max_tokens=max_tokens,
                response_mime_type="application/json",
            )
        except Exception as e:
            logger.warning("Drafting LLM call failed: {}", e)
            return ""


# Singleton — mirrors `procedural_timeline_agent` etc.
drafting_agent = DraftingAgent()
