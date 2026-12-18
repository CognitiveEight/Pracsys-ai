"""Advocates on record: fill advocate placeholders in drafts (SIM-237).

The backend sends, on every ``DRAFTING_ASSISTANT`` message, the case's
ordered advocates on record (entry 1 is the main lawyer), the firm's advocate
directory while the case has no list, and the asker's own linked entry
(``assistingAdvocate``, junior slots only). This module is the pure half of
the feature:

- :func:`context_from_request` validates and caps those fields;
- :func:`classify_label` maps a placeholder label to a slot with a fixed
  table (exclusions first, so a party's slot is never filled);
- :func:`fill_markdown` fills the slots in the delivered Markdown and
  :func:`docx_values` the template's own headers and footers;
- :func:`mask` / :func:`unmask` swap personal values for fixed tokens in any
  text that goes back into a prompt;
- :func:`advocate_question` / :func:`parse_advocate_answer` ask once, in
  code, which advocates appear when the case has no list.

Nothing here logs, calls a model or stores anything. With no context every
helper is the identity.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from app.processing.draft_markdown import PLACEHOLDER_RE, is_placeholder

ADVOCATE_QUESTION_ID = "advocates_on_record"
MAX_ON_RECORD = 10
MAX_DIRECTORY = 50

ADVOCATE_QUESTION_TEXT = "Which advocate(s) should appear on this draft?"
# Appended in code to the kickoff message; the kickoff model never sees names.
# A chamber of several advocates gets this sentence and the numbered list.
ADVOCATE_QUESTION_SENTENCE = (
    "Which of your chamber's advocates should appear on this draft? Reply with "
    "the number(s), for example \"1\" or \"1 and 2\", \"all\", or \"no\" to "
    "leave the advocate details as placeholders:"
)
# A chamber of one advocate gets a yes/no question naming them.
ADVOCATE_YES_NO_TEMPLATE = (
    "Should {who}, from your chamber, appear as the advocate on this draft? "
    "Reply \"yes\" or \"no\"."
)
# Reply sentences (fixed; never carry a name).
ADVOCATE_SKIPPED_NOTICE = (
    "I have left the advocate details in this draft as placeholders. You can "
    "set the case's advocates on record in the case settings."
)
# Said once when a reply to the advocate question picked no one and did not
# skip; the question block follows it.
ADVOCATE_REASK_NOTICE = (
    "I could not tell from your reply which advocate(s) should appear on this "
    "draft, so I am asking once more."
)
ADVOCATE_VIEW_ONLY_NOTICE = (
    "The advocates you picked apply to this draft only; they are not saved to "
    "the case, because you have view access."
)

# The slot fields, and the token field names used by mask/unmask.
SLOT_FIELDS = (
    "name", "enrolment", "bar_council", "designation", "mobile", "email",
    "chamber_address", "block",
)
_TOKEN_FIELDS = (
    "name", "enrolment", "bar_council", "designation", "mobile", "email",
    "chamber_address",
)
# Only personal values are masked. Designation and Bar Council state are
# generic words ("Advocate", "Delhi") that occur all over a draft.
_MASKED_FIELDS = ("name", "enrolment", "chamber_address", "mobile", "email")
_MIN_MASK_CHARS = 4

_TOKEN_BODY = (
    r"\{\{\s*(?:onrecord\d{1,2}|dir\d{1,2}|junior)\.(?:"
    + "|".join(_TOKEN_FIELDS)
    + r")\s*\}\}"
)
PROFILE_TOKEN_RE = re.compile(
    r"\{\{\s*(onrecord(\d{1,2})|dir(\d{1,2})|junior)\.("
    + "|".join(_TOKEN_FIELDS)
    + r")\s*\}\}",
    re.IGNORECASE,
)

# Value caps (characters, after whitespace collapsing).
_CAPS = {
    "advocate_id": 128,
    "name": 120,
    "enrolment": 60,
    "bar_council_state": 60,
    "designation": 60,
    "mobile": 25,
    "email": 254,
    "chamber_address": 400,
}
# Payload keys accepted per field (camelCase from the schema dump, snake_case
# for robustness).
_PAYLOAD_KEYS = {
    "advocate_id": ("advocateId", "advocate_id"),
    "name": ("name",),
    "enrolment": (
        "enrolmentNumber", "enrollmentNumber", "enrolment_number", "enrollment_number",
    ),
    "bar_council_state": ("barCouncilState", "bar_council_state"),
    "designation": ("designation",),
    "mobile": ("mobile",),
    "email": ("email",),
    "chamber_address": ("chamberAddress", "chamber_address"),
}
_FORBIDDEN_VALUE_RE = re.compile(r"[<>]|\{\{|\}\}")


@dataclass(frozen=True)
class AdvocateEntry:
    """One advocate, from the case list, the directory or the asker's entry."""

    advocate_id: str = ""
    name: str = ""
    enrolment: str = ""
    bar_council_state: str = ""
    designation: str = ""
    mobile: str = ""
    email: str = ""
    chamber_address: str = ""


@dataclass(frozen=True)
class AdvocateContext:
    """The advocate data of one drafting turn. Never stored or logged."""

    on_record: Tuple[AdvocateEntry, ...] = ()
    directory: Tuple[AdvocateEntry, ...] = ()
    assisting: Optional[AdvocateEntry] = None


@dataclass(frozen=True)
class SlotRef:
    """A placeholder's slot: ``who`` (``onrecord``/``senior``/``aor``/
    ``junior``), the 1-based ``index`` for ``onrecord``, and the ``field``."""

    who: str
    field: str
    index: int = 0


@dataclass
class FillStats:
    """Counts of one fill pass (never values or labels)."""

    filled: int = 0
    tokens_restored: int = 0
    excluded: int = 0
    unmatched_advocate: int = 0

    def add(self, other: "FillStats") -> None:
        self.filled += other.filled
        self.tokens_restored += other.tokens_restored
        self.excluded += other.excluded
        self.unmatched_advocate += other.unmatched_advocate


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _clean_value(raw: Any, key: str) -> str:
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, (int, float)):
        raw = str(raw)
    if not isinstance(raw, str):
        return ""
    if key == "chamber_address":
        parts = [" ".join(p.split()) for p in re.split(r"[\r\n]+", raw)]
        value = ", ".join(p for p in parts if p)
    else:
        value = " ".join(raw.split())
    if not value or _FORBIDDEN_VALUE_RE.search(value) or len(value) > _CAPS[key]:
        return ""
    return value


def _entry_from(raw: Any) -> Optional[AdvocateEntry]:
    if hasattr(raw, "model_dump"):
        try:
            raw = raw.model_dump()
        except Exception:
            return None
    if not isinstance(raw, Mapping):
        return None
    values: Dict[str, str] = {}
    for key, aliases in _PAYLOAD_KEYS.items():
        value = ""
        for alias in aliases:
            if alias in raw:
                value = _clean_value(raw.get(alias), key)
                if value:
                    break
        values[key] = value
    return AdvocateEntry(**values)


def _has_any_value(entry: AdvocateEntry) -> bool:
    return any(getattr(entry, f) for f in (
        "name", "enrolment", "bar_council_state", "designation", "mobile", "email",
        "chamber_address",
    ))


def _entries(raw: Any, cap: int, *, need_name: bool = False) -> Tuple[AdvocateEntry, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: List[AdvocateEntry] = []
    seen: Set[str] = set()
    for item in raw:
        entry = _entry_from(item)
        if entry is None or not entry.advocate_id or entry.advocate_id in seen:
            continue
        if need_name and not entry.name:
            continue
        seen.add(entry.advocate_id)
        out.append(entry)
        if len(out) >= cap:
            break
    return tuple(out)


def _pick(fields: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in fields and fields.get(key) is not None:
            return fields.get(key)
    return None


def context_from_request(request_fields: Optional[Mapping[str, Any]]) -> Optional[AdvocateContext]:
    """Validate the three request fields; ``None`` when nothing usable.

    Values are stripped and whitespace-collapsed (a chamber address's lines
    are joined with ", "); a value that is empty, over its cap, or contains
    ``<``, ``>``, ``{{`` or ``}}`` is dropped. List entries need an
    ``advocateId`` (the asker's entry does not); duplicate ids are dropped;
    at most :data:`MAX_ON_RECORD` on record and :data:`MAX_DIRECTORY` in the
    directory (directory entries also need a name, to be offered). Never
    raises.
    """
    try:
        if not isinstance(request_fields, Mapping):
            return None
        on_record = _entries(
            _pick(request_fields, "advocatesOnRecord", "advocates_on_record"), MAX_ON_RECORD
        )
        directory = _entries(
            _pick(request_fields, "advocateDirectory", "advocate_directory"),
            MAX_DIRECTORY,
            need_name=True,
        )
        assisting = _entry_from(_pick(request_fields, "assistingAdvocate", "assisting_advocate"))
        if assisting is not None and not _has_any_value(assisting):
            assisting = None
        if not on_record and not directory and assisting is None:
            return None
        return AdvocateContext(on_record=on_record, directory=directory, assisting=assisting)
    except Exception:
        return None


def resolve_on_record(
    ctx: Optional[AdvocateContext], selection: Optional[Sequence[Any]]
) -> Optional[AdvocateContext]:
    """The list used for this turn (design §1).

    A non-empty ``advocatesOnRecord`` wins; otherwise the session's picked
    directory ids, resolved against this turn's directory in the picked order
    (ids not in the directory are skipped); otherwise none.
    """
    if ctx is None or ctx.on_record or not selection or not ctx.directory:
        return ctx
    by_id = {e.advocate_id: e for e in ctx.directory}
    picked: List[AdvocateEntry] = []
    for raw in selection:
        entry = by_id.get(str(raw))
        if entry is not None and entry not in picked:
            picked.append(entry)
    return replace(ctx, on_record=tuple(picked[:MAX_ON_RECORD]))


# ---------------------------------------------------------------------------
# Label classification (design §3)
# ---------------------------------------------------------------------------

_EXCLUDE_RE = re.compile(
    r"\b(?:"
    r"client|petitioner|respondent|complainant|accused|applicant|appellant|"
    r"plaintiff|defendant|deponent|witness|party|parties|opposite|opponent|"
    r"other side|sender|recipient|addressee|noticee|amicus|prosecutor|"
    r"government|state counsel|notary|oath commissioner|authorised|authorized|"
    r"signatory|company|director|firm"
    r")(?:s|es)?\b"
)
_QUALIFIERS = frozenset({"advocate", "advocates", "adv", "counsel", "lawyer", "pleader"})
_NUMBER_RE = re.compile(r"(?:\s*\bno)?\s*(\d{1,2})$")

# Who phrases, checked in this order.
_JUNIOR_RE = re.compile(r"\bjunior\b|\bassisted by\b|^through\b")
_SENIOR_RE = re.compile(r"\b(?:senior|sr) (?:advocate|counsel)\b")
_AOR_RE = re.compile(r"\badvocate on record\b|\baor\b")
_COCOUNSEL_RE = re.compile(r"\bco ?counsel\b|\bassociate advocate\b")
_WHO_TOKENS = {
    "junior": {"junior", "assisted", "by", "through"},
    "senior": {"senior", "sr"},
    "aor": {"on", "record", "aor"},
    "cocounsel": {"co", "cocounsel", "associate"},
}

# Allowed filler per field: tokens that may remain once the who words,
# qualifiers and the field words are removed.
_FILLER = {"of", "the", "full"}
_FIELD_WORDS = {
    "enrolment": {"enrolment", "no", "number", "registration", "bar", "council", "roll", "id"},
    "bar_council": {"bar", "council", "state", "name"},
    "designation": {"designation"},
    "mobile": {"mobile", "mob", "phone", "telephone", "contact", "tel", "cell", "no", "number"},
    "email": {"email", "mail", "id", "address"},
    "chamber_address": {"chamber", "chambers", "address", "office", "postal"},
    "block": {"details", "signature", "block", "particulars"},
    "name": {"name"},
}


def _normalise_label(label: str) -> str:
    s = str(label or "").lower()
    s = s.replace("enrollment", "enrolment").replace("e-mail", "email")
    s = re.sub(r"\bsr\.", "sr", s)
    s = re.sub(r"['’]s\b", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def _detect_field(s: str, toks: Set[str], has_qualifier: bool) -> Optional[str]:
    has_bar_council = "bar council" in s
    number_word = bool(toks & {"no", "number", "registration"})
    if "enrolment" in toks or (has_bar_council and number_word) or (
        has_qualifier and "roll no" in s
    ):
        return "enrolment"
    if has_bar_council:
        return "bar_council"
    if has_qualifier and "designation" in toks:
        return "designation"
    if has_qualifier and (
        toks & {"mobile", "mob", "phone", "telephone", "tel", "cell"} or "contact no" in s
    ):
        return "mobile"
    if has_qualifier and ("email" in toks or "mail id" in s):
        return "email"
    if "chamber" in toks or "chambers" in toks or (has_qualifier and "address" in toks):
        return "chamber_address"
    if has_qualifier and (toks & {"details", "particulars"} or "signature block" in s):
        return "block"
    if has_qualifier:
        return "name"
    return None


def _classify(label: str) -> Tuple[Optional[SlotRef], str]:
    """``(slot, reason)`` with reason ``ok``, ``excluded`` (an advocate label
    on the exclusion list) or ``none``."""
    s = _normalise_label(label)
    if not s:
        return None, "none"
    number: Optional[int] = None
    m = _NUMBER_RE.search(s)
    if m and m.start() > 0:
        number = int(m.group(1))
        s = s[: m.start()].strip()
    if not s:
        return None, "none"
    toks_list = s.split()
    toks = set(toks_list)
    has_qualifier_word = bool(toks & _QUALIFIERS)
    if _EXCLUDE_RE.search(s):
        return None, "excluded" if has_qualifier_word else "none"

    who: Optional[str] = None
    who_tokens: Set[str] = set()
    if _JUNIOR_RE.search(s):
        who, who_tokens = "junior", _WHO_TOKENS["junior"]
    elif _SENIOR_RE.search(s):
        who, who_tokens = "senior", _WHO_TOKENS["senior"]
    elif _AOR_RE.search(s):
        who, who_tokens = "aor", _WHO_TOKENS["aor"]
    elif _COCOUNSEL_RE.search(s):
        who, who_tokens = "cocounsel", _WHO_TOKENS["cocounsel"]

    has_qualifier = has_qualifier_word or who is not None
    field_name = _detect_field(s, toks, has_qualifier)
    if field_name is None:
        return None, "none"
    rest = toks - who_tokens - _QUALIFIERS - _FIELD_WORDS[field_name] - _FILLER
    if field_name == "name":
        rest -= {"name"}
    if rest:
        return None, "none"

    if who == "cocounsel":
        return SlotRef("onrecord", field_name, (number or 1) + 1), "ok"
    if who is None:
        index = number or 1
        if index < 1 or index > MAX_ON_RECORD:
            return None, "none"
        return SlotRef("onrecord", field_name, index), "ok"
    if number is not None:
        # A numbered senior / AOR / junior slot is ambiguous: left alone.
        return None, "none"
    return SlotRef(who, field_name), "ok"


def classify_label(label: str) -> Optional[SlotRef]:
    """The slot a placeholder label names, or ``None`` (design §3)."""
    return _classify(label)[0]


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

_SENIOR_DESIGNATIONS = frozenset({"senior advocate", "sr advocate", "sr adv"})
_AOR_DESIGNATIONS = frozenset({"advocate on record", "aor"})


def _designation_key(designation: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (designation or "").lower()).split())


def _entry_for(slot: SlotRef, ctx: AdvocateContext) -> Optional[AdvocateEntry]:
    if slot.who == "onrecord":
        if 1 <= slot.index <= len(ctx.on_record):
            return ctx.on_record[slot.index - 1]
        return None
    if slot.who == "junior":
        return ctx.assisting
    wanted = _SENIOR_DESIGNATIONS if slot.who == "senior" else _AOR_DESIGNATIONS
    for entry in ctx.on_record:
        if _designation_key(entry.designation) in wanted:
            return entry
    return None


def _bar_council_text(state: str) -> str:
    if not state:
        return ""
    if "bar council" in state.lower():
        return state
    return "Bar Council of {}".format(state)


def _block_text(entry: AdvocateEntry) -> str:
    lines: List[str] = []
    if entry.name:
        lines.append(entry.name)
    if entry.designation:
        lines.append(entry.designation)
    if entry.enrolment and entry.bar_council_state:
        lines.append("Enrolment No.: {} ({})".format(
            entry.enrolment, _bar_council_text(entry.bar_council_state)))
    elif entry.enrolment:
        lines.append("Enrolment No.: {}".format(entry.enrolment))
    elif entry.bar_council_state:
        lines.append(_bar_council_text(entry.bar_council_state))
    if entry.chamber_address:
        lines.append(entry.chamber_address)
    if entry.mobile:
        lines.append("Mobile: {}".format(entry.mobile))
    if entry.email:
        lines.append("Email: {}".format(entry.email))
    # Markdown hard breaks: one Word line per field.
    return "  \n".join(lines)


def resolve_slot(slot: Optional[SlotRef], ctx: Optional[AdvocateContext]) -> Optional[str]:
    """The value for a slot, or ``None`` when the entry or field is absent."""
    if slot is None or ctx is None:
        return None
    entry = _entry_for(slot, ctx)
    if entry is None:
        return None
    if slot.field == "block":
        return _block_text(entry) or None
    if slot.field == "bar_council":
        return _bar_council_text(entry.bar_council_state) or None
    value = getattr(entry, slot.field, "")
    return value or None


# ---------------------------------------------------------------------------
# Masking (design §7)
# ---------------------------------------------------------------------------


def _token_owners(ctx: AdvocateContext) -> List[Tuple[str, AdvocateEntry]]:
    """``(token prefix, entry)`` in priority order: on record, junior, directory."""
    owners: List[Tuple[str, AdvocateEntry]] = [
        ("onrecord{}".format(i), e) for i, e in enumerate(ctx.on_record, start=1)
    ]
    if ctx.assisting is not None:
        owners.append(("junior", ctx.assisting))
    on_ids = {e.advocate_id for e in ctx.on_record}
    owners.extend(
        ("dir{}".format(i), e)
        for i, e in enumerate(ctx.directory, start=1)
        if e.advocate_id not in on_ids
    )
    return owners


def _field_value(entry: AdvocateEntry, token_field: str) -> str:
    if token_field == "bar_council":
        return entry.bar_council_state
    return getattr(entry, token_field, "") or ""


def _token_values(ctx: AdvocateContext) -> Dict[str, str]:
    """Canonical (lower-case) token -> value, for every token of the turn."""
    out: Dict[str, str] = {}
    for prefix, entry in _token_owners(ctx):
        for token_field in _TOKEN_FIELDS:
            value = _field_value(entry, token_field)
            if value:
                out["{{{{{}.{}}}}}".format(prefix, token_field)] = value
    return out


def _mobile_pattern(mobile: str) -> Optional[str]:
    digits = re.sub(r"\D", "", mobile)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) < _MIN_MASK_CHARS:
        return None
    body = r"[\s-]?".join(digits)
    return r"(?<!\d)(?:\+?91[\s-]?|0)?" + body + r"(?!\d)"


def _literal_pattern(value: str) -> str:
    pat = re.escape(value)
    if value[:1].isalnum() or value[:1] == "_":
        pat = r"(?<!\w)" + pat
    if value[-1:].isalnum() or value[-1:] == "_":
        pat = pat + r"(?!\w)"
    return pat


def _mask_rules(ctx: AdvocateContext) -> List[Tuple[str, str, int]]:
    """``(regex, replacement token, priority length)``; longest first."""
    rules: List[Tuple[str, str, int]] = []
    seen: Set[Tuple[str, str]] = set()
    for prefix, entry in _token_owners(ctx):
        for token_field in _MASKED_FIELDS:
            value = _field_value(entry, token_field)
            if len(value) < _MIN_MASK_CHARS:
                continue
            token = "{{{{{}.{}}}}}".format(prefix, token_field)
            if token_field == "mobile":
                pat = _mobile_pattern(value)
                key = ("mobile", re.sub(r"\D", "", value)[-10:])
                if pat and key not in seen:
                    seen.add(key)
                    rules.append((pat, token, len(value)))
                continue
            if token_field == "email":
                key = ("email", value.lower())
                if key not in seen:
                    seen.add(key)
                    rules.append(("(?i:" + _literal_pattern(value) + ")", token, len(value)))
                continue
            key = ("text", value)
            if key not in seen:
                seen.add(key)
                rules.append((_literal_pattern(value), token, len(value)))
            upper = value.upper()
            if upper != value and ("text", upper) not in seen:
                seen.add(("text", upper))
                rules.append((_literal_pattern(upper), token.upper(), len(value)))
    rules.sort(key=lambda r: -r[2])
    return rules


def mask(text: str, ctx: Optional[AdvocateContext]) -> str:
    """Replace every advocate value in ``text`` with its token."""
    return mask_count(text, ctx)[0]


def mask_count(text: str, ctx: Optional[AdvocateContext]) -> Tuple[str, int]:
    """:func:`mask` plus the number of values replaced."""
    if ctx is None or not text:
        return text, 0
    rules = _mask_rules(ctx)
    if not rules:
        return text, 0
    # One pass: existing tokens are matched first (case-insensitively, like
    # PROFILE_TOKEN_RE) and kept, so a value is never replaced inside a
    # token; longest values come first, so they win at the same position.
    parts = ["(?P<keep>(?i:" + _TOKEN_BODY + "))"]
    tokens: Dict[str, str] = {}
    for i, (pat, token, _n) in enumerate(rules):
        name = "v{}".format(i)
        parts.append("(?P<{}>{})".format(name, pat))
        tokens[name] = token
    combined = re.compile("|".join(parts))
    count = 0

    def _sub(m: "re.Match[str]") -> str:
        nonlocal count
        group = m.lastgroup
        if group not in tokens:
            return m.group(0)
        count += 1
        return tokens[group]

    return combined.sub(_sub, text), count


def unmask(text: str, ctx: Optional[AdvocateContext]) -> str:
    """Restore every known token; an unknown or altered token is left as is."""
    return unmask_count(text, ctx)[0]


# The placeholder a draft gets for a token it may not carry (draft mode).
_FIELD_PLACEHOLDERS = {
    "name": "<Advocate Name>",
    "enrolment": "<Advocate Enrolment No.>",
    "bar_council": "<Advocate Bar Council>",
    "designation": "<Advocate Designation>",
    "mobile": "<Advocate Mobile>",
    "email": "<Advocate Email>",
    "chamber_address": "<Advocate Chamber Address>",
}


def unmask_count(
    text: str, ctx: Optional[AdvocateContext], *, draft: bool = False
) -> Tuple[str, int]:
    """:func:`unmask` plus the number of tokens restored.

    ``draft`` is for text that becomes the draft itself. There, only the
    advocates the draft uses (the list used this turn and the asker's own
    entry) are restored. A directory advocate nobody picked, or a token with
    no value, becomes a plain ``<Advocate …>`` placeholder: a draft must never
    carry an unpicked advocate's details, and never a raw token.
    """
    if ctx is None or not text or "{{" not in text:
        return text, 0
    values = _token_values(ctx)
    if not values and not draft:
        return text, 0
    count = 0

    def _sub(m: "re.Match[str]") -> str:
        nonlocal count
        raw = m.group(0)
        owner = m.group(1).lower()
        field_name = m.group(4).lower()
        canonical = "{{{{{}.{}}}}}".format(owner, field_name)
        value = values.get(canonical)
        if draft and (value is None or owner.startswith("dir")):
            return _FIELD_PLACEHOLDERS.get(field_name, "<Advocate Details>")
        if value is None:
            return raw
        count += 1
        inner = raw[2:-2].strip()
        return value.upper() if inner.isupper() else value

    return PROFILE_TOKEN_RE.sub(_sub, text), count


def unmask_draft(text: str, ctx: Optional[AdvocateContext]) -> str:
    """:func:`unmask_count` in draft mode, for stored draft text."""
    return unmask_count(text, ctx, draft=True)[0]


def has_token(text: str) -> bool:
    """True when ``text`` carries a profile token."""
    return bool(text) and bool(PROFILE_TOKEN_RE.search(text))


# ---------------------------------------------------------------------------
# Markdown fill (design §6)
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_BRACKET_RE = re.compile(r"\[([A-Za-z][^\[\]\n]{0,79})\](?![(\[:])")
_HANDLEBAR_RE = re.compile(r"\{\{([^{}\n]{1,80})\}\}")
_BLANK_RE = re.compile(r"_{3,}")
_BLANK_LABEL_RE = re.compile(r"([A-Za-z][A-Za-z0-9 /'.\-]{0,39}?)\s*\*{0,2}\s*:\s*\*{0,2}\s*$")
_OWN_LINE_RE = re.compile(
    r"^(\s*)(?:\*\*|__)?(<([A-Za-z][^<>\n]{0,79})>|\[([A-Za-z][^\[\]\n]{0,79})\]"
    r"|\{\{([^{}\n]{1,80})\}\})(?:\*\*|__)?\s*$"
)


def _value_for_label(
    label: str, ctx: AdvocateContext, stats: FillStats, *, allow_block: bool
) -> Optional[str]:
    slot, reason = _classify(label)
    if slot is None:
        if reason == "excluded":
            stats.excluded += 1
        return None
    if slot.field == "block" and not allow_block:
        return None
    value = resolve_slot(slot, ctx)
    if value is None:
        stats.unmatched_advocate += 1
        return None
    stats.filled += 1
    return value


def _fill_line(line: str, ctx: AdvocateContext, stats: FillStats) -> str:
    line, restored = unmask_count(line, ctx, draft=True)
    stats.tokens_restored += restored

    own = _OWN_LINE_RE.match(line)
    if own:
        label = own.group(3) or own.group(4) or own.group(5) or ""
        slot = classify_label(label)
        if slot is not None and slot.field == "block":
            value = _value_for_label(label, ctx, stats, allow_block=True)
            if value is not None:
                indent = own.group(1)
                return "  \n".join(indent + part for part in value.split("  \n"))
            return line

    def _angle(m: "re.Match[str]") -> str:
        label = m.group(1)
        if not is_placeholder(label) or label.strip().lower().startswith("check total"):
            return m.group(0)
        value = _value_for_label(label, ctx, stats, allow_block=False)
        return m.group(0) if value is None else value

    def _bracket(m: "re.Match[str]") -> str:
        value = _value_for_label(m.group(1), ctx, stats, allow_block=False)
        return m.group(0) if value is None else value

    def _handlebar(m: "re.Match[str]") -> str:
        value = _value_for_label(m.group(1), ctx, stats, allow_block=False)
        return m.group(0) if value is None else value

    source = line

    def _blank(m: "re.Match[str]") -> str:
        window = source[max(0, m.start() - 48): m.start()]
        lm = _BLANK_LABEL_RE.search(window)
        if not lm:
            return m.group(0)
        value = _value_for_label(lm.group(1).strip(), ctx, stats, allow_block=False)
        return m.group(0) if value is None else value

    if "_" in line:
        line = _BLANK_RE.sub(_blank, line)
    if "<" in line:
        line = PLACEHOLDER_RE.sub(_angle, line)
    if "[" in line:
        line = _BRACKET_RE.sub(_bracket, line)
    if "{{" in line:
        line = _HANDLEBAR_RE.sub(_handlebar, line)
    return line


def fill_markdown(markdown: str, ctx: Optional[AdvocateContext]) -> Tuple[str, FillStats]:
    """Fill the advocate slots of a draft; idempotent (design §6).

    Restores profile tokens, then replaces ``<Label>``, ``[Label]``,
    ``{{label}}`` and labelled ``Label: ____`` blanks whose label is an
    advocate slot with a value. A ``block`` slot is filled only when the
    placeholder is the whole line. Fenced code, ``<check total…>`` markers,
    unlabelled blanks and text already in the draft are never changed.
    """
    stats = FillStats()
    if ctx is None or not markdown:
        return markdown, stats
    out: List[str] = []
    in_fence = False
    for line in markdown.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence:
            # A line of only "<Through>": the "Through" line, with the junior's
            # name when there is one; otherwise the bare connector before the
            # counsel's block ("Applicant / Through / <Advocate Details>"),
            # never a placeholder left in the draft.
            m = _THROUGH_LINE_RE.match(line)
            if m:
                junior = ctx.assisting.name if ctx.assisting is not None else ""
                out.append("{}Through{}{}".format(
                    m.group(1), " " + junior if junior else "", m.group(2)))
                stats.filled += 1
                continue
        out.append(line if in_fence else _fill_line(line, ctx, stats))
    return "\n".join(out), stats


_THROUGH_LINE_RE = re.compile(
    r"^(\s*)(?:<\s*through\s*>|\[\s*through\s*\])(\s*\\?)$", re.IGNORECASE
)


# ---------------------------------------------------------------------------
# Word file values (design §8), review keys
# ---------------------------------------------------------------------------


def docx_values(hits: Iterable[Any], ctx: Optional[AdvocateContext]) -> Dict[str, str]:
    """``{placeholder raw text: value}`` for the template's own placeholders.

    ``hits`` are ``docx_template_filler.PlaceholderHit``-like objects. A
    profile token left in the file by a model is restored; a ``block`` slot is
    never filled here.
    """
    out: Dict[str, str] = {}
    if ctx is None:
        return out
    for hit in hits or []:
        raw = getattr(hit, "raw", "") or ""
        label = getattr(hit, "label", "") or ""
        kind = getattr(hit, "kind", "") or ""
        if not raw or raw in out:
            continue
        if PROFILE_TOKEN_RE.fullmatch(raw):
            # Draft mode: an unpicked advocate's token becomes a placeholder.
            restored, _n = unmask_count(raw, ctx, draft=True)
            if restored != raw:
                out[raw] = restored
            continue
        if kind not in ("angle", "bracket", "handlebar", "paren_label"):
            continue
        if label.strip().lower().startswith("check total"):
            continue
        slot = classify_label(label)
        if slot is None or slot.field == "block":
            continue
        value = resolve_slot(slot, ctx)
        if value is not None:
            out[raw] = value
    return out


def _variable_slot(var: Mapping[str, Any]) -> Optional[SlotRef]:
    for key in ("label", "id"):
        text = str(var.get(key) or "").replace("_", " ").strip()
        if text:
            slot = classify_label(text)
            if slot is not None:
                return slot
    return None


def covered_variable_keys(
    variables: Optional[Iterable[Any]], ctx: Optional[AdvocateContext]
) -> Set[str]:
    """Ids and labels of template variables this turn's advocates fill."""
    keys: Set[str] = set()
    if ctx is None:
        return keys
    for var in variables or []:
        if not isinstance(var, Mapping):
            continue
        slot = _variable_slot(var)
        if slot is not None and resolve_slot(slot, ctx) is not None:
            keys.update(str(var.get(k)) for k in ("id", "label") if var.get(k))
    return keys


# Words that make a question title about this side's advocates even when the
# strict label table does not match it ("Additional Advocates on Record",
# "Chamber Address and Contact", "Appointed Counsel").
_QUESTION_ADVOCATE_WORDS = frozenset({
    "advocate", "advocates", "counsel", "lawyer", "lawyers", "pleader", "vakil",
    "chamber", "chambers", "aor",
})
_QUESTION_OTHER_SIDE_RE = re.compile(r"\b(?:opposing|opposite|other side|rival)\b")


def _loose_question_slot(title: str) -> Optional[SlotRef]:
    """A question title about this side's advocates, read loosely: the
    advocate's whole entry (``block``), or ``None``. A party's, the other
    side's or a signatory's question never matches."""
    s = _normalise_label(title)
    if not s or _EXCLUDE_RE.search(s) or _QUESTION_OTHER_SIDE_RE.search(s):
        return None
    toks = set(s.split())
    if toks & _QUESTION_ADVOCATE_WORDS or "on record" in s:
        return SlotRef("onrecord", "block", 1)
    return None


def question_slot(question: Mapping[str, Any]) -> Optional[SlotRef]:
    """The advocate slot an open question asks for (its title, else its id).

    The strict label table first; then a loose read of the title, so a
    model's own wording for an advocate question is still recognised (and
    dropped when the turn's advocates cover it).
    """
    if not isinstance(question, Mapping) or is_advocate_question(question):
        return None
    label = str(question.get("label") or "")
    title = label.split(":", 1)[0].strip().strip("*").strip()
    texts = [t for t in (title, str(question.get("id") or "").replace("_", " ")) if t]
    for text in texts:
        slot = classify_label(text)
        if slot is not None:
            return slot
    for text in texts:
        slot = _loose_question_slot(text)
        if slot is not None:
            return slot
    return None


def variable_slot(var: Any) -> Optional[SlotRef]:
    """The advocate slot of a template registry variable, if any."""
    return _variable_slot(var) if isinstance(var, Mapping) else None


# ---------------------------------------------------------------------------
# Ask once (design §5)
# ---------------------------------------------------------------------------


def is_advocate_question(question: Any) -> bool:
    """True for the one "which advocates" open question."""
    return isinstance(question, Mapping) and question.get("id") == ADVOCATE_QUESTION_ID


def directory_lines(directory: Sequence[AdvocateEntry]) -> List[str]:
    """``N. <name> — <designation>`` per directory entry, in order."""
    lines: List[str] = []
    for i, entry in enumerate(directory, start=1):
        if entry.designation:
            lines.append("{}. {} — {}".format(i, entry.name, entry.designation))
        else:
            lines.append("{}. {}".format(i, entry.name))
    return lines


def advocate_question_block(directory: Sequence[AdvocateEntry]) -> str:
    """The question as the lawyer reads it: yes/no for a chamber of one,
    else the sentence and the numbered list."""
    if len(directory) == 1:
        entry = directory[0]
        who = (
            "{} ({})".format(entry.name, entry.designation)
            if entry.designation else entry.name
        )
        return ADVOCATE_YES_NO_TEMPLATE.format(who=who)
    return "\n".join([ADVOCATE_QUESTION_SENTENCE, ""] + directory_lines(directory))


def advocate_question(directory: Sequence[AdvocateEntry]) -> Dict[str, str]:
    """The open question, built in code from the directory."""
    return {
        "id": ADVOCATE_QUESTION_ID,
        "label": advocate_question_block(directory),
        "classification": "Critical",
    }


_SKIP_RE = re.compile(
    r"^(?:skip|none|no one|nobody|later|not now|leave it|leave them|no|nope|nah"
    r"|no need|not needed|dont|do not)"
    r"(?: (?:it|for now|now|please|thanks|thank you|leave it|skip it|placeholders"
    r"|keep placeholders|leave placeholders))*$"
)
# A reply that opens with a yes. Read as "use them" only when the answer is
# unambiguous: a chamber of one, or "all"/"both" for several.
_YES_RE = re.compile(
    r"^(?:yes|y|yeah|yep|yup|ya|haan|han|ha|ok|okay|sure|correct|right|please do"
    r"|go ahead|of course|definitely|absolutely)(?![a-z0-9])"
)
_ALL_RE = re.compile(r"(?<![a-z0-9])(?:all|both|everyone|all of them)(?![a-z0-9])")
# A reply that opens with a no (and is not "No. 1"): a skip.
_NO_LEAD_RE = re.compile(r"^(?:no|nope|nah|skip)(?![a-z0-9])(?! \d)")
# Bare yes/no replies, with polite filler only (the whole reply is the answer).
_YES_NO_FILLER = frozenset({
    "yes", "y", "yeah", "yep", "yup", "ya", "haan", "han", "ha", "ok", "okay",
    "sure", "please", "thanks", "thank", "you", "do", "go", "ahead", "all",
    "both", "include", "them", "him", "her", "it", "use", "add", "correct",
    "right", "of", "course", "definitely", "absolutely",
})
_NUMBER_FILLER = frozenset({
    "and", "also", "option", "options", "no", "number", "numbers", "advocate",
    "advocates", "pick", "choose", "select", "use", "the", "only", "both", "then",
    "first", "please", "entry", "entries",
})
_HONORIFICS = frozenset({
    "adv", "advocate", "sr", "senior", "mr", "ms", "mrs", "shri", "smt", "dr", "sri",
    "kumari", "km",
})


def _norm_words(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


def _name_key(name: str) -> str:
    words = [w for w in _norm_words(name).split() if w not in _HONORIFICS]
    return " ".join(words)


def _find_word(haystack: str, needle: str) -> int:
    if not needle:
        return -1
    m = re.search(r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])", haystack)
    return m.start() if m else -1


def parse_advocate_answer(
    text: str, directory: Sequence[AdvocateEntry]
) -> Tuple[List[str], str]:
    """Map a reply to directory ids, in code: ``(ids, status)``.

    ``status`` is ``ok``, ``skip`` (no / skip / none / later / not now) or
    ``unclear``. A reply made only of numbers ("1", "1 and 3", "1, 3")
    indexes the offered list. A reply opening with a yes picks the one
    advocate of a chamber of one, or every advocate with "all"/"both";
    "all" alone does too. Otherwise a directory name, or a surname that only
    one entry has, found in the reply. The order is as written.
    """
    norm = _norm_words(text)
    if not norm or not directory:
        return [], "unclear"
    if _SKIP_RE.match(norm) or _NO_LEAD_RE.match(norm):
        return [], "skip"

    words = [
        w for w in norm.split() if w not in _NUMBER_FILLER and w not in _YES_NO_FILLER
    ]
    yes = bool(_YES_RE.match(norm))
    wants_all = bool(_ALL_RE.search(norm)) and (
        yes or all(w in _YES_NO_FILLER for w in norm.split())
    )
    if (yes and len(directory) == 1) or wants_all:
        everyone = [e.advocate_id for e in directory[:MAX_ON_RECORD]]
        return list(dict.fromkeys(everyone)), "ok"

    if words and all(w.isdigit() for w in words):
        ids: List[str] = []
        for w in words:
            n = int(w)
            if not 1 <= n <= len(directory):
                return [], "unclear"
            aid = directory[n - 1].advocate_id
            if aid not in ids:
                ids.append(aid)
        return (ids, "ok") if ids else ([], "unclear")

    surnames: Dict[str, List[int]] = {}
    for i, entry in enumerate(directory):
        parts = _name_key(entry.name).split()
        if parts and len(parts[-1]) >= 3:
            surnames.setdefault(parts[-1], []).append(i)

    found: List[Tuple[int, int]] = []  # (position, directory index)
    claimed: List[Tuple[int, int]] = []  # spans of full-name hits
    for i, entry in enumerate(directory):
        key = _name_key(entry.name)
        pos = _find_word(norm, key)
        if pos >= 0 and len(key) >= 3:
            found.append((pos, i))
            claimed.append((pos, pos + len(key)))
    ambiguous = False
    for surname, owners in surnames.items():
        for m in re.finditer(r"(?<![a-z0-9])" + re.escape(surname) + r"(?![a-z0-9])", norm):
            if any(a <= m.start() < b for a, b in claimed):
                continue
            if len(owners) == 1:
                if all(idx != owners[0] for _p, idx in found):
                    found.append((m.start(), owners[0]))
            else:
                ambiguous = True
    if ambiguous or not found:
        return [], "unclear"
    found.sort()
    ids = []
    for _pos, idx in found:
        aid = directory[idx].advocate_id
        if aid not in ids:
            ids.append(aid)
    return ids, "ok"


def is_bare_yes(text: str) -> bool:
    """True for a reply that is only a yes ("yes", "ok", "yes please")."""
    norm = _norm_words(text)
    return bool(norm) and bool(_YES_RE.match(norm)) and all(
        w in _YES_NO_FILLER for w in norm.split()
    )


def parse_consumes_message(text: str) -> bool:
    """True when the reply is only a pick or a skip (no other answers in it):
    numbers, a bare yes / no / all, or a skip."""
    norm = _norm_words(text)
    if not norm:
        return True
    if _SKIP_RE.match(norm):
        return True
    if all(w in _YES_NO_FILLER for w in norm.split()):
        return True
    words = [
        w for w in norm.split() if w not in _NUMBER_FILLER and w not in _YES_NO_FILLER
    ]
    return bool(words) and all(w.isdigit() for w in words)


@dataclass
class TurnAdvocates:
    """Turn-local advocate state held in the drafting agent's ContextVar.

    ``ctx`` is the validated request context with the list used this turn
    resolved (design §1). ``selection`` (directory ids) and ``asked`` are the
    only items saved to the drafting session.
    """

    raw: Optional[AdvocateContext]
    ctx: Optional[AdvocateContext]
    selection: List[str] = field(default_factory=list)
    asked: bool = False
    mutations_allowed: bool = True
    answer_text: str = ""
    outcome: str = "none"
    selected_ids: Optional[List[str]] = None
    notice: str = ""
    asked_now: bool = False
    masked: int = 0
    docx_filled: int = 0
    ms: float = 0.0
    stats: FillStats = field(default_factory=FillStats)
