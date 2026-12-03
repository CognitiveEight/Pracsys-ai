"""Review of a delivered draft: what is still needed before it can go out (SIM-230).

Runs once per draft delivered by ``DraftingAgent._render_and_attach`` and
returns ``ai_response.draftReview``: a readiness score and a short,
prioritised list of suggestions, each with an ``applyInstruction`` the
frontend sends back as the next chat message (the existing revision path
applies it).

Two layers:

- **free checks** (``deterministic_findings``, pure, no I/O): unfilled
  placeholders, required template fields with no value, template outline
  sections missing, decorative citations in correspondence, wrong table
  totals and, without a template outline, the standard parts of the draft's
  document family;
- **AI review** (``ai_review``): one routed, metered model call (route key
  ``draft_review``) bounded by ``DRAFT_REVIEW_TIMEOUT_SECONDS``. Every item is
  validated in code; an item that asserts a case fact must quote the case
  brief it was given. Any failure falls back to the free checks;
- **citation check** (SIM-238, ``app.langgraph.draft_citation_check``,
  behind ``DRAFT_CITATION_CHECK_ENABLED``): every judgment citation and
  statute section of the draft verified against Indian Kanoon / Vertex AI
  Search and the statutory register, run alongside the AI layer under its
  own bound; problems are ``citation`` items with ``source="check"``.

``review_draft`` never raises anything but ``asyncio.CancelledError``. The
score is computed here, never by the model. Nothing but counts and codes is
logged: never the draft, labels, titles, instructions or quotes.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from loguru import logger

from app.ai.gemini_client import gemini_client
from app.ai.usage import meter_usage
from app.core.roles import DEFAULT_WORKSPACE_ROLE
from app.llm.errors import is_generation_error
from app.processing.advocate_fill import PROFILE_TOKEN_RE
from app.processing.draft_layouts import (
    LAYOUT_AFFIDAVIT,
    LAYOUT_AGREEMENT,
    LAYOUT_COURT,
    LAYOUT_NOTICE,
    infer_layout,
)
from app.processing.draft_markdown import (
    BLANK_FORMS,
    PLACEHOLDER_RE,
    TOTAL_MARKER_RE,
    is_placeholder,
)
from app.prompts.drafting import (
    DOC_CLASS_CORRESPONDENCE,
    DRAFT_REVIEW_INSTRUCTION,
    PROFILE_TOKEN_INSTRUCTION,
    build_draft_review_prompt,
)
from app.utils.redact import chars

# Above this the AI layer is skipped rather than cut: no conclusion is drawn
# from a partial draft.
DRAFT_REVIEW_MAX_DRAFT_CHARS = 120_000
# At most this many AI items survive validation.
MAX_AI_ITEMS = 8

SEVERITIES = ("high", "medium", "low")
SEVERITY_WEIGHTS = {"high": 15, "medium": 7, "low": 3}

CHECK_CATEGORIES = (
    "placeholder", "missing_section", "missing_field", "citation", "totals", "standard_part",
    # SIM-239: dates/amounts of the draft found in no case document.
    "unsourced_fact",
)
AI_CATEGORIES = ("legal_requisite", "missing_fact", "annexure", "consistency", "formatting")

TITLE_MAX = 120
DETAIL_MAX = 600
LOCATION_MAX = 120
APPLY_MAX = 400
# SIM-234: the optional internal anchor quote of an AI item. Never emitted.
ANCHOR_MAX = 160

AI_STATUS_OK = "ok"
AI_STATUS_DISABLED = "disabled"
AI_STATUS_SKIPPED = "skipped"
AI_STATUS_TIMEOUT = "timeout"
AI_STATUS_ERROR = "error"
AI_STATUS_BLOCKED = "blocked"
AI_STATUS_INVALID = "invalid"

# One definition, shared with the Word comments (SIM-234): draft_markdown.
_TOTAL_MARKER_RE = TOTAL_MARKER_RE
_BLANK_FORMS = BLANK_FORMS

# Standard parts per document family, used only without a template outline
# (a lawyer's template wins over conventional defaults, as in draft_layouts).
_PART_PATTERNS: Dict[str, re.Pattern] = {
    "prayer": re.compile(
        r"\bprayers?\b|\bprays?\b|\bpraying\b|respectfully prayed|\breliefs? (sought|claimed)\b",
        re.IGNORECASE,
    ),
    "verification": re.compile(
        r"\bverification\b|\bverified (at|on|that)\b|\bsolemnly (affirm|declare|state)",
        re.IGNORECASE,
    ),
    "signature block": re.compile(
        r"\bsignature\b|\bsigned\b|\bsd/-|\badvocates? for\b|\bcounsel for\b|"
        r"\byours (faithfully|sincerely|truly)\b|\bauthori[sz]ed signatory\b|\bthrough counsel\b",
        re.IGNORECASE,
    ),
    "deponent signature": re.compile(r"\bdeponent\b", re.IGNORECASE),
    "date": re.compile(r"\bdate[d]?\b\s*[:\-]?", re.IGNORECASE),
    "place": re.compile(r"\bplace\b\s*[:\-]", re.IGNORECASE),
    "annexure index": re.compile(
        r"\b(list|index) of (annexures|documents)\b|\bannexure index\b", re.IGNORECASE
    ),
    "witnesses": re.compile(r"\bwitness(es)?\b", re.IGNORECASE),
    "execution clause": re.compile(
        r"in witness whereof|\bexecuted\b|\bsigned\b|\bsignature\b", re.IGNORECASE
    ),
}
_ANNEXURE_MENTION_RE = re.compile(r"\bannexures?\b", re.IGNORECASE)

# What each family needs. "date/place" is one part made of two lines.
_FAMILY_PARTS: Dict[str, Tuple[str, ...]] = {
    LAYOUT_COURT: ("prayer", "verification", "signature block", "date/place", "annexure index"),
    LAYOUT_AFFIDAVIT: ("verification", "deponent signature", "date/place"),
    LAYOUT_NOTICE: ("signature block", "date/place"),
    LAYOUT_AGREEMENT: ("execution and signature block with witnesses", "date/place"),
}
_DEFAULT_PARTS: Tuple[str, ...] = ("signature block", "date")

_HEADING_MD_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_BOLD_LINE_RE = re.compile(r"^\s*(?:\*\*|__)(.+?)(?:\*\*|__)\s*:?\s*$")
_NUMBERING_RE = re.compile(r"^\s*(?:[ivxlcdm]+|\d+|[a-z])[.)]\s+", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_OUTLINE_STOPWORDS = frozenset({
    "the", "of", "and", "or", "a", "an", "to", "for", "in", "on", "with", "by", "if", "any",
    "section", "part", "clause", "details", "detail",
})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _norm_key(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")


def _norm_text(text: Any) -> str:
    return " ".join(str(text or "").lower().split())


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _join_capped(items: Iterable[str], limit: int, *, sep: str = ", ") -> str:
    """Join ``items`` within ``limit`` chars, ending with "and N more"."""
    items = list(items)
    out: List[str] = []
    for i, item in enumerate(items):
        candidate = sep.join(out + [item])
        rest = len(items) - i - 1
        tail = " and {} more".format(rest) if rest else ""
        if len(candidate) + len(tail) > limit and out:
            return sep.join(out) + " and {} more".format(len(items) - i)
        out.append(item)
    return sep.join(out)


def _tokens(text: str) -> List[str]:
    toks = []
    for t in _TOKEN_RE.findall((text or "").lower()):
        if t in _OUTLINE_STOPWORDS or len(t) < 2:
            continue
        toks.append(t[:-1] if len(t) > 3 and t.endswith("s") else t)
    return toks


def _is_english(language: Optional[str]) -> bool:
    lang = (language or "").strip().lower()
    return lang in ("", "english", "en")


def _item(
    category: str,
    severity: str,
    title: str,
    detail: str,
    apply_instruction: str,
    *,
    source: str = "check",
    location: Optional[str] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "category": category,
        "severity": severity,
        "title": _clip(title, TITLE_MAX),
        "detail": _clip(detail, DETAIL_MAX),
        "applyInstruction": _clip(apply_instruction, APPLY_MAX),
        "source": source,
    }
    if location:
        out["location"] = _clip(location, LOCATION_MAX)
    return out


def heading_of(raw: str) -> Optional[str]:
    """The heading text of one draft line, or None when it is not a heading:
    a Markdown ``#`` line, a bold-only line or a short upper-case line (how a
    draft without Markdown headings marks sections). Table rows never are."""
    line = (raw or "").strip()
    if not line or line.startswith("|"):
        return None
    m = _HEADING_MD_RE.match(line) or _BOLD_LINE_RE.match(line)
    if m:
        return m.group(1).strip("*_ :")
    text = _NUMBERING_RE.sub("", line).strip("*_ :")
    letters = [c for c in text if c.isalpha()]
    if text and len(text) <= 100 and len(letters) >= 3 and (
        sum(c.isupper() for c in letters) >= 0.8 * len(letters)
    ):
        return text
    return None


def draft_headings(markdown: str) -> List[str]:
    """Headings of a draft, in order (see :func:`heading_of`)."""
    out: List[str] = []
    for raw in (markdown or "").splitlines():
        heading = heading_of(raw)
        if heading is not None:
            out.append(heading)
    return out


def _section_present(section: str, heading_tokens: List[set]) -> bool:
    want = set(_tokens(_NUMBERING_RE.sub("", section)))
    if not want:
        return True
    for have in heading_tokens:
        if not have:
            continue
        if have <= want or len(want & have) >= 0.6 * len(want):
            return True
    return False


# ---------------------------------------------------------------------------
# Free checks
# ---------------------------------------------------------------------------


def _missing_variables(
    interactive_variables: Optional[List[Any]],
    gathered_facts: Optional[Dict[str, Any]],
    filled: Callable[[Any], bool],
    profile_filled_keys: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Required template variables with no gathered value.

    SIM-237: ``profile_filled_keys`` are the ids/labels of variables the
    advocates on record filled in the draft; they are not missing.
    """
    filled_keys = {_norm_key(k) for k, v in (gathered_facts or {}).items() if filled(v)}
    filled_keys.update(_norm_key(k) for k in (profile_filled_keys or ()) if _norm_key(k))
    missing: List[Dict[str, Any]] = []
    for var in interactive_variables or []:
        if not isinstance(var, dict) or not var.get("required", True):
            continue
        vid, vlabel = _norm_key(var.get("id")), _norm_key(var.get("label"))
        if not (vid or vlabel):
            continue
        if (vid and vid in filled_keys) or (vlabel and vlabel in filled_keys):
            continue
        missing.append(var)
    return missing


def _variable_keys(variables: List[Dict[str, Any]]) -> set:
    keys = set()
    for var in variables:
        keys.update(k for k in (_norm_key(var.get("id")), _norm_key(var.get("label"))) if k)
    return keys


def check_anchors(
    markdown: str,
    *,
    findings: List[Dict[str, Any]],
    interactive_variables: Optional[List[Any]] = None,
    gathered_facts: Optional[Dict[str, Any]] = None,
    is_filled: Optional[Callable[[Any], bool]] = None,
    unsupported_citations: Optional[List[str]] = None,
    profile_filled_keys: Optional[Set[str]] = None,
) -> Dict[str, str]:
    """SIM-234: the internal anchor text of each free-check item, by category.

    ``totals``: the first ``<check total: ...>`` marker; ``citation``: the
    first flagged citation; ``missing_field``: the first ``<Label>`` whose
    label matches a missing variable. Other categories anchor on the first
    paragraph (no entry). Never emitted or stored.
    """
    markdown = markdown or ""
    present = {f.get("category") for f in findings}
    out: Dict[str, str] = {}
    if "totals" in present:
        m = TOTAL_MARKER_RE.search(markdown)
        if m:
            out["totals"] = m.group(0)
    if "citation" in present and unsupported_citations:
        out["citation"] = str(unsupported_citations[0])
    if "missing_field" in present:
        filled = is_filled or (lambda v: bool(str(v or "").strip()))
        keys = _variable_keys(_missing_variables(
            interactive_variables, gathered_facts, filled, profile_filled_keys))
        for m in PLACEHOLDER_RE.finditer(markdown):
            if is_placeholder(m.group(1)) and _norm_key(m.group(1)) in keys:
                out["missing_field"] = m.group(0)
                break
    return out


def deterministic_findings(
    markdown: str,
    *,
    draft_title: str = "",
    document_type: str = "",
    document_class: str = "",
    structure_outline: Optional[List[Any]] = None,
    interactive_variables: Optional[List[Any]] = None,
    gathered_facts: Optional[Dict[str, Any]] = None,
    is_filled: Optional[Callable[[Any], bool]] = None,
    unsupported_citations: Optional[List[str]] = None,
    citation_budget: int = 3,
    draft_language: Optional[str] = None,
    profile_filled_keys: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """The free-check suggestions for a draft: at most one per check kind.

    Pure. Lists go in ``detail``; values never do (only labels and the
    template's own questions). ``unsupported_citations`` is the agent's
    ``_unsupported_draft_citations`` result; it is reported only for a
    correspondence draft over ``citation_budget``, the same scope as the
    agent's log line.
    """
    markdown = markdown or ""
    english = _is_english(draft_language)
    filled = is_filled or (lambda v: bool(str(v or "").strip()))
    items: List[Dict[str, Any]] = []

    # -- placeholders (labels only; totals markers are counted under totals)
    labels: List[str] = []
    seen_labels: set = set()
    for m in PLACEHOLDER_RE.finditer(markdown):
        label = m.group(1).strip()
        if not is_placeholder(label) or label.lower().startswith("check total"):
            continue
        key = _norm_key(label)
        if key and key not in seen_labels:
            seen_labels.add(key)
            labels.append(label)
    blanks: List[str] = []
    for name, pattern in _BLANK_FORMS:
        found = len(pattern.findall(markdown))
        if found:
            blanks.append("{} {}".format(found, name))

    # -- required template fields with no value (English only: the questions
    #    are the template's English wording)
    missing_vars = (
        _missing_variables(interactive_variables, gathered_facts, filled, profile_filled_keys)
        if english else []
    )
    # A variable whose label is also an unfilled placeholder is reported once,
    # under missing_field.
    var_keys = _variable_keys(missing_vars)
    labels = [lb for lb in labels if _norm_key(lb) not in var_keys]

    if labels or blanks:
        listed = _join_capped(["<{}>".format(lb) for lb in labels] + blanks, 480)
        items.append(_item(
            "placeholder", "high",
            "{} unfilled placeholder(s) in the draft".format(len(labels) + len(blanks)),
            "These blanks are still in the draft: {}.".format(listed),
            "Ask me for the values of the unfilled placeholders in the draft, one by one, "
            "and fill them in.",
        ))

    if missing_vars:
        names = [str(v.get("label") or v.get("id") or "").strip() for v in missing_vars]
        questions = [
            str(v.get("question") or "What is the {}?".format(names[i])).strip()
            for i, v in enumerate(missing_vars)
        ]
        items.append(_item(
            "missing_field", "high",
            "{} required template field(s) have no value".format(len(missing_vars)),
            "The template requires these fields, which have no value yet: {}.".format(
                _join_capped(names, 500)),
            "Ask me for these details and add them to the draft: {}".format(
                _join_capped(questions, 330, sep="; ")),
        ))

    # -- template outline sections missing
    outline = [str(s).strip() for s in (structure_outline or []) if str(s).strip()]
    if english and outline:
        heading_tokens = [set(_tokens(h)) for h in draft_headings(markdown)]
        absent = [s for s in outline if not _section_present(s, heading_tokens)]
        if absent:
            listed = _join_capped(absent, 480, sep="; ")
            items.append(_item(
                "missing_section", "medium",
                "{} template section(s) missing".format(len(absent)),
                "The template's outline has sections the draft does not: {}.".format(listed),
                "Revise the draft to add these sections from the template's outline: {}.".format(
                    _join_capped(absent, 300, sep="; ")),
            ))

    # -- decorative citations in correspondence
    stray = list(unsupported_citations or [])
    if english and document_class == DOC_CLASS_CORRESPONDENCE and len(stray) > citation_budget:
        items.append(_item(
            "citation", "low",
            "{} statutory citation(s) that do not carry the letter".format(len(stray)),
            "This is correspondence, but it cites {} provisions that are not tied to a "
            "registered case, a regulator's direction or the provision that makes the "
            "notice statutory.".format(len(stray)),
            "Revise the draft to remove statutory citations that are not load-bearing, "
            "keeping only those tied to the record or required for the notice.",
        ))

    # -- wrong table totals (none under DRAFT_TOTALS_FIX: already corrected)
    totals = len(_TOTAL_MARKER_RE.findall(markdown))
    if totals:
        items.append(_item(
            "totals", "high",
            "{} table total(s) do not add up".format(totals),
            "{} total(s) in the draft's tables differ from the sum of their rows; each is "
            "marked <check total: …> with the computed figure.".format(totals),
            "Revise the draft to correct every table total marked <check total: …> to the "
            "computed figure and remove the markers.",
        ))

    # -- standard parts per family, only without a template outline
    if english and not outline:
        family = infer_layout(draft_title, document_type).name
        needed = _FAMILY_PARTS.get(family, _DEFAULT_PARTS)
        missing_parts: List[str] = []
        for part in needed:
            if part == "date/place":
                if not (_PART_PATTERNS["date"].search(markdown)
                        and _PART_PATTERNS["place"].search(markdown)):
                    missing_parts.append(part)
            elif part == "annexure index":
                if _ANNEXURE_MENTION_RE.search(markdown) and not (
                    _PART_PATTERNS["annexure index"].search(markdown)
                ):
                    missing_parts.append(part)
            elif part == "execution and signature block with witnesses":
                if not (_PART_PATTERNS["execution clause"].search(markdown)
                        and _PART_PATTERNS["witnesses"].search(markdown)):
                    missing_parts.append(part)
            elif not _PART_PATTERNS[part].search(markdown):
                missing_parts.append(part)
        if missing_parts:
            listed = ", ".join(missing_parts)
            items.append(_item(
                "standard_part", "medium",
                "Standard part(s) missing: {}".format(listed),
                "A draft of this kind usually has these parts, which were not found: "
                "{}.".format(listed),
                "Revise the draft to add the missing standard parts: {}.".format(listed),
            ))
    return items


# ---------------------------------------------------------------------------
# AI layer
# ---------------------------------------------------------------------------

DRAFT_REVIEW_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": list(AI_CATEGORIES)},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "location": {"type": "string"},
                    "applyInstruction": {"type": "string"},
                    "evidence": {"type": "string"},
                    "anchor": {"type": "string"},
                },
                "required": ["category", "severity", "title", "detail", "applyInstruction"],
            },
        },
    },
    "required": ["suggestions"],
}


@meter_usage
async def run_draft_review(prompt: str) -> str:
    """The one routed, metered model call of a review (route key ``draft_review``)."""
    return await gemini_client.generate(
        prompt,
        system_instruction=DRAFT_REVIEW_INSTRUCTION,
        temperature=0.2,
        max_tokens=4000,
        thinking_level="LOW",
        task="draft_review",
        repair_json=False,
        response_mime_type="application/json",
        response_schema=DRAFT_REVIEW_RESPONSE_SCHEMA,
    )


def _parse_ai_items(raw: str) -> Optional[List[Any]]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```\w*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if isinstance(data, dict):
        data = data.get("suggestions")
    return data if isinstance(data, list) else None


def _family(category: str) -> str:
    if category in ("placeholder", "missing_field"):
        return "fill"
    if category in ("missing_section", "standard_part"):
        return "structure"
    return category


def validate_ai_items(
    raw_items: List[Any],
    *,
    findings: List[Dict[str, Any]],
    case_summary: str,
    case_facts_brief: str,
    draft_markdown: str = "",
) -> Tuple[List[Dict[str, Any]], int]:
    """Keep the model items that pass every rule; ``(kept, dropped)``.

    SIM-234: an item's optional ``anchor`` (a short exact phrase of the
    draft) is kept only when it is at most :data:`ANCHOR_MAX` chars and its
    normalised form occurs in the normalised draft; otherwise the anchor is
    dropped and the item kept. It is internal: :func:`pop_comment_anchors`
    removes it before the review is stored or emitted.

    Dropped: not an object; unknown category/severity; empty or over-length
    title/detail/applyInstruction/location; a ``missing_fact`` (or any item
    with ``evidence``) whose quote is not in the case summary or facts brief;
    a duplicate of a free-check item (same category family or location) or of
    an earlier item's title; anything past :data:`MAX_AI_ITEMS`.
    """
    from app.processing.docx_review_comments import normalise_anchor

    grounding = _norm_text("{}\n{}".format(case_summary or "", case_facts_brief or ""))
    draft_norm: Optional[str] = None
    check_families = {_family(f["category"]) for f in findings}
    check_locations = {_norm_text(f.get("location")) for f in findings if f.get("location")}
    seen_titles = {_norm_text(f["title"]) for f in findings}
    kept: List[Dict[str, Any]] = []
    dropped = 0
    for raw in raw_items:
        if not isinstance(raw, dict):
            dropped += 1
            continue
        category = str(raw.get("category") or "").strip().lower()
        severity = str(raw.get("severity") or "").strip().lower()
        title = " ".join(str(raw.get("title") or "").split())
        detail = " ".join(str(raw.get("detail") or "").split())
        apply_instruction = " ".join(str(raw.get("applyInstruction") or "").split())
        location = " ".join(str(raw.get("location") or "").split())
        evidence = _norm_text(raw.get("evidence"))
        if category in CHECK_CATEGORIES and _family(category) in check_families:
            dropped += 1  # repeats a free check
            continue
        if category not in AI_CATEGORIES or severity not in SEVERITIES:
            dropped += 1
            continue
        if not (title and detail and apply_instruction):
            dropped += 1
            continue
        if (len(title) > TITLE_MAX or len(detail) > DETAIL_MAX
                or len(apply_instruction) > APPLY_MAX or len(location) > LOCATION_MAX):
            dropped += 1
            continue
        if (category == "missing_fact" or evidence) and not (evidence and evidence in grounding):
            dropped += 1  # the grounding rule
            continue
        if location and _norm_text(location) in check_locations:
            dropped += 1
            continue
        if _norm_text(title) in seen_titles:
            dropped += 1
            continue
        if len(kept) >= MAX_AI_ITEMS:
            dropped += 1
            continue
        seen_titles.add(_norm_text(title))
        item = _item(
            category, severity, title, detail, apply_instruction,
            source="ai", location=location or None,
        )
        anchor = " ".join(str(raw.get("anchor") or "").split())
        if anchor and len(anchor) <= ANCHOR_MAX:
            if draft_norm is None:
                draft_norm = normalise_anchor(draft_markdown)
            want = normalise_anchor(anchor)
            if want and want in draft_norm:
                item["anchor"] = anchor
        kept.append(item)
    return kept, dropped


async def ai_review(
    *,
    markdown: str,
    findings: List[Dict[str, Any]],
    role: str,
    draft_title: str,
    document_type: str,
    template_tone: str,
    filing_context: str,
    guardrail_level: str,
    case_summary: str,
    case_facts_brief: str,
    applicable_laws_brief: str,
    draft_language: Optional[str],
    timeout_seconds: float,
    enabled: bool = True,
    mask: Optional[Callable[[str], str]] = None,
    unmask: Optional[Callable[[str], str]] = None,
) -> Tuple[List[Dict[str, Any]], str, int]:
    """Run the AI layer: ``(items, ai_status, dropped)``.

    Never raises except ``asyncio.CancelledError`` (the turn being cancelled,
    which is not the timeout).

    SIM-237: ``mask`` replaces the advocates' values in the draft with tokens
    before the prompt is built (with an instruction to copy tokens as they
    are); ``unmask`` restores them in every kept item's text and anchor.
    """
    if not enabled:
        return [], AI_STATUS_DISABLED, 0
    if not _is_english(draft_language) or len(markdown or "") > DRAFT_REVIEW_MAX_DRAFT_CHARS:
        return [], AI_STATUS_SKIPPED, 0
    prompt_markdown = mask(markdown) if mask is not None else markdown
    prompt = build_draft_review_prompt(
        draft_markdown=prompt_markdown,
        role=(role or DEFAULT_WORKSPACE_ROLE).upper(),
        draft_title=draft_title,
        document_type=document_type,
        template_tone=template_tone,
        filing_context=filing_context,
        guardrail_level=guardrail_level,
        case_summary=case_summary,
        case_facts_brief=case_facts_brief,
        applicable_laws_brief=applicable_laws_brief,
        already_reported=[f["title"] for f in findings],
        categories=AI_CATEGORIES,
    )
    if mask is not None and PROFILE_TOKEN_RE.search(prompt_markdown):
        prompt = "{}\n\n{}".format(prompt, PROFILE_TOKEN_INSTRUCTION)
    try:
        async with asyncio.timeout(timeout_seconds if timeout_seconds > 0 else None):
            raw = await run_draft_review(prompt)
    except asyncio.CancelledError:
        logger.warning("draft_review cancelled during the model call prompt_chars={}",
                       chars(prompt))
        raise
    except TimeoutError:
        return [], AI_STATUS_TIMEOUT, 0
    except Exception as exc:
        logger.warning("draft_review model call failed: {}", type(exc).__name__)
        return [], AI_STATUS_ERROR, 0
    if is_generation_error(raw):
        return [], AI_STATUS_ERROR, 0
    if not (raw or "").strip():
        # The facade returns an empty text only for a content-filter block.
        # Final: never retried on another provider.
        return [], AI_STATUS_BLOCKED, 0
    parsed = _parse_ai_items(raw)
    if parsed is None:
        return [], AI_STATUS_INVALID, 0
    kept, dropped = validate_ai_items(
        parsed, findings=findings, case_summary=case_summary, case_facts_brief=case_facts_brief,
        draft_markdown=prompt_markdown,
    )
    if unmask is not None:
        kept = [_unmask_item(item, unmask) for item in kept]
    return kept, AI_STATUS_OK, dropped


_ITEM_LIMITS = {
    "title": TITLE_MAX, "detail": DETAIL_MAX, "location": LOCATION_MAX,
    "applyInstruction": APPLY_MAX, "anchor": ANCHOR_MAX,
}


def _unmask_item(item: Dict[str, Any], unmask: Callable[[str], str]) -> Dict[str, Any]:
    """SIM-237: restore advocate values in an AI item, within the field caps.

    An anchor that no longer fits is dropped (the item keeps its fallback
    placement); other fields are clipped.
    """
    out = dict(item)
    for key, limit in _ITEM_LIMITS.items():
        value = out.get(key)
        if not isinstance(value, str) or "{{" not in value:
            continue
        restored = unmask(value)
        if key == "anchor":
            if len(restored) <= limit:
                out[key] = restored
            else:
                out.pop(key, None)
        else:
            out[key] = _clip(restored, limit)
    return out


# ---------------------------------------------------------------------------
# Merge, score, entry point
# ---------------------------------------------------------------------------


def review_score(suggestions: List[Dict[str, Any]]) -> int:
    """100 minus the severity weights of the final list, floor 0."""
    return max(0, 100 - sum(SEVERITY_WEIGHTS.get(s.get("severity"), 0) for s in suggestions))


def build_review(
    *,
    version: int,
    findings: List[Dict[str, Any]],
    ai_items: List[Dict[str, Any]],
    ai_status: str,
) -> Dict[str, Any]:
    """Merge, order (severity, then free checks first), number and score."""
    merged = list(findings) + list(ai_items)
    rank = {s: i for i, s in enumerate(SEVERITIES)}
    merged.sort(key=lambda s: (rank.get(s.get("severity"), len(SEVERITIES)),
                               0 if s.get("source") == "check" else 1))
    suggestions = []
    for n, item in enumerate(merged, start=1):
        out = {"id": "r{}-{}".format(version, n)}
        out.update(item)
        suggestions.append(out)
    return {
        "version": int(version),
        "status": "complete" if ai_status == AI_STATUS_OK else "partial",
        "score": review_score(suggestions),
        "suggestions": suggestions,
    }


def add_findings(
    review: Optional[Dict[str, Any]], findings: Iterable[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """``review`` with extra free-check ``findings`` merged in (SIM-239).

    Re-orders as :func:`build_review` does (severity, then free checks
    first), renumbers ids ``r<version>-<n>`` and recomputes the score.
    ``status`` and every other top-level key (``inDocument``, ...) are kept;
    internal keys of an item (an ``anchor``) ride along with it.
    """
    extra = [dict(f) for f in findings or () if isinstance(f, dict)]
    if not isinstance(review, dict) or not extra:
        return review
    merged = [
        {k: v for k, v in s.items() if k != "id"}
        for s in (review.get("suggestions") or []) if isinstance(s, dict)
    ] + extra
    rank = {s: i for i, s in enumerate(SEVERITIES)}
    merged.sort(key=lambda s: (rank.get(s.get("severity"), len(SEVERITIES)),
                               0 if s.get("source") == "check" else 1))
    version = _as_version(review.get("version"))
    suggestions = []
    for n, item in enumerate(merged, start=1):
        out = {"id": "r{}-{}".format(version, n)}
        out.update(item)
        suggestions.append(out)
    result = dict(review)
    result["suggestions"] = suggestions
    result["score"] = review_score(suggestions)
    return result


def _as_version(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def pop_comment_anchors(review: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Remove every internal ``anchor`` from ``review`` in place (SIM-234).

    Returns ``{suggestion id: anchor}`` for the Word comments. Called on every
    review before it is stored or emitted, so an anchor never reaches the
    session, the payload or the backend.
    """
    out: Dict[str, str] = {}
    if not isinstance(review, dict):
        return out
    for s in review.get("suggestions") or []:
        if isinstance(s, dict) and "anchor" in s:
            anchor = s.pop("anchor")
            if anchor:
                out[str(s.get("id") or "")] = str(anchor)
    return out


def strip_apply_instructions(review: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A copy of ``review`` without any ``applyInstruction`` (view collaborators).

    The stored review is not changed, so the owner still gets the actions.
    Top-level keys, ``inDocument`` included (SIM-234), are kept.
    """
    if not isinstance(review, dict):
        return review
    out = dict(review)
    out["suggestions"] = [
        {k: v for k, v in s.items() if k != "applyInstruction"}
        for s in (review.get("suggestions") or [])
        if isinstance(s, dict)
    ]
    return out


async def review_draft(
    *,
    markdown: str,
    version: int,
    role: str,
    draft_title: str = "",
    document_type: str = "",
    document_class: str = "",
    structure_outline: Optional[List[Any]] = None,
    interactive_variables: Optional[List[Any]] = None,
    gathered_facts: Optional[Dict[str, Any]] = None,
    is_filled: Optional[Callable[[Any], bool]] = None,
    unsupported_citations: Optional[List[str]] = None,
    citation_budget: int = 3,
    template_tone: str = "",
    filing_context: str = "",
    guardrail_level: str = "",
    case_summary: str = "",
    case_facts_brief: str = "",
    applicable_laws_brief: str = "",
    draft_language: Optional[str] = None,
    profile_filled_keys: Optional[Set[str]] = None,
    mask: Optional[Callable[[str], str]] = None,
    unmask: Optional[Callable[[str], str]] = None,
) -> Optional[Dict[str, Any]]:
    """Review one delivered draft; ``None`` only if the free checks crashed.

    Never raises anything but ``asyncio.CancelledError``. Writes exactly one
    ``draft_review`` summary line (counts and codes only).

    SIM-237: ``profile_filled_keys`` suppresses ``missing_field`` for the
    template variables the advocates on record filled; ``mask``/``unmask``
    keep the advocates' values out of the review prompt.

    SIM-238: with ``draft_citation_check_enabled`` the citation check runs
    concurrently with the AI layer (both awaited here, no detached task); its
    items are merged with :func:`add_findings` and keep their own anchors.
    ``status`` keeps its meaning (whether the AI layer ran).
    """
    from app.core.config import settings

    started = time.monotonic()
    try:
        findings = deterministic_findings(
            markdown,
            draft_title=draft_title,
            document_type=document_type,
            document_class=document_class,
            structure_outline=structure_outline,
            interactive_variables=interactive_variables,
            gathered_facts=gathered_facts,
            is_filled=is_filled,
            unsupported_citations=unsupported_citations,
            citation_budget=citation_budget,
            draft_language=draft_language,
            profile_filled_keys=profile_filled_keys,
        )
    except Exception as exc:
        logger.opt(exception=exc).warning("draft_review free checks failed; no review")
        return None
    async def _ai_part() -> Tuple[List[Dict[str, Any]], str, int]:
        try:
            return await ai_review(
                markdown=markdown,
                findings=findings,
                role=role,
                draft_title=draft_title,
                document_type=document_type,
                template_tone=template_tone,
                filing_context=filing_context,
                guardrail_level=guardrail_level,
                case_summary=case_summary,
                case_facts_brief=case_facts_brief,
                applicable_laws_brief=applicable_laws_brief,
                draft_language=draft_language,
                timeout_seconds=float(getattr(settings, "draft_review_timeout_seconds", 45.0) or 0),
                enabled=bool(getattr(settings, "draft_review_ai_enabled", True)),
                mask=mask,
                unmask=unmask,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.opt(exception=exc).warning("draft_review AI layer failed")
            return [], AI_STATUS_ERROR, 0

    async def _citation_part() -> List[Dict[str, Any]]:
        # SIM-238: judgments and sections checked alongside the AI layer, under
        # their own (lower) bound, so the turn waits for the slower of the two.
        if not bool(getattr(settings, "draft_citation_check_enabled", False)):
            return []
        try:
            from app.langgraph.draft_citation_check import check_draft_citations

            checked = await check_draft_citations(
                markdown,
                timeout_seconds=float(
                    getattr(settings, "draft_citation_check_timeout_seconds", 20.0) or 0),
                draft_language=draft_language,
            )
            return list(checked.items)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("draft_review citation check failed: {}", type(exc).__name__)
            return []

    try:
        (ai_items, ai_status, dropped), citation_findings = await asyncio.gather(
            _ai_part(), _citation_part(),
        )
    except asyncio.CancelledError:
        logger.warning("draft_review cancelled draft_chars={}", chars(markdown))
        raise
    review = build_review(
        version=version, findings=findings, ai_items=ai_items, ai_status=ai_status,
    )
    # SIM-238: merged like any free check (order, ids, score); each carries
    # its internal anchor, the citation's own text.
    review = add_findings(review, citation_findings) or review
    # SIM-234: internal anchors of the free-check items, for the Word
    # comments; popped with the AI anchors before anything stores the review.
    try:
        by_category = check_anchors(
            markdown,
            findings=findings,
            interactive_variables=interactive_variables,
            gathered_facts=gathered_facts,
            is_filled=is_filled,
            unsupported_citations=unsupported_citations,
            profile_filled_keys=profile_filled_keys,
        )
    except Exception as exc:
        logger.warning("draft_review check anchors failed: {}", type(exc).__name__)
        by_category = {}
    # An item that already carries an internal anchor (an AI quote, a SIM-238
    # citation) keeps it, whatever its source; the category anchor is the
    # fallback for the others.
    for s in review["suggestions"]:
        if (s.get("source") == "check" and s.get("category") in by_category
                and "anchor" not in s):
            s["anchor"] = by_category[s["category"]]
    logger.info(
        "draft_review suggestions={} deterministic={} ai={} dropped={} source={} status={} "
        "ai_status={} score={} ms={}",
        len(review["suggestions"]),
        len(findings),
        len(ai_items),
        dropped,
        "ai" if ai_items else "deterministic",
        review["status"],
        ai_status,
        review["score"],
        int((time.monotonic() - started) * 1000),
    )
    return review
