"""SIM-237: fill the advocates on record from the firm's advocate directory.

Pure checks of ``app/processing/advocate_fill.py`` (the label table, the
fill, masking, the pick parser) and drafting-turn checks of the agent with
every model, the session store and the upload stubbed. Fictional data only:
every name, number, address and id below is invented.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
from typing import Any, Dict, List, Optional

import pytest
from docx import Document
from loguru import logger

import app.langgraph.drafting_agent as da_module
from app.ai.gemini_client import gemini_client
from app.core.config import settings
from app.langgraph.drafting_agent import drafting_agent
from app.processing import advocate_fill as adv
from app.prompts.drafting import (
    ADVOCATE_ON_RECORD_INSTRUCTION,
    ADVOCATE_DIRECTORY_KICKOFF_NOTE,
    ADVOCATE_ON_RECORD_KICKOFF_NOTE,
    ADVOCATE_SLOT_LABELS_INSTRUCTION,
    DRAFT_RENDER_INSTRUCTION,
    DRAFT_TRANSLATE_INSTRUCTION,
    DRAFTING_ROUTER_INSTRUCTION,
    PROFILE_TOKEN_INSTRUCTION,
    QUESTION_DEDUP_INSTRUCTION,
    TEMPLATE_KICKOFF_INSTRUCTION,
)
from app.socket.schemas import AIResponsePayload, UserMessageRequestPayload

# ---------------------------------------------------------------------------
# Fictional advocates
# ---------------------------------------------------------------------------

ENTRY_1 = {
    "advocateId": "adv_fx_1", "name": "Nirmala Testwala", "enrolmentNumber": "D/1111/2001",
    "barCouncilState": "Delhi", "designation": "Senior Advocate",
    "mobile": "+91 90000 11111", "email": "nirmala@example.invalid",
    "chamberAddress": "Chamber 11, Fictional Court Complex\nNew Delhi",
}
ENTRY_2 = {
    "advocateId": "adv_fx_2", "name": "Rohan Imaginary", "enrolmentNumber": "D/2222/2010",
    "barCouncilState": "Delhi", "designation": "Advocate-on-Record",
    "mobile": "+91 90000 22222", "email": "rohan@example.invalid",
    "chamberAddress": "Chamber 22, Fictional Court Complex",
}
ENTRY_3 = {
    "advocateId": "adv_fx_3", "name": "Kavya Sampleton", "enrolmentNumber": "D/3333/2018",
    "barCouncilState": "Delhi", "designation": "Advocate",
    "mobile": "+91 90000 33333", "email": "kavya@example.invalid",
    "chamberAddress": "Chamber 33, Fictional Court Complex",
}
LIST = [ENTRY_1, ENTRY_2, ENTRY_3]
JUNIOR = {
    "name": "Arjun Juniorly", "enrolmentNumber": "D/4444/2022", "barCouncilState": "Delhi",
    "designation": "Advocate", "mobile": "+91 90000 44444", "email": "arjun@example.invalid",
    "chamberAddress": "Chamber 44, Fictional Court Complex",
}
DIRECTORY = [
    {"advocateId": "dir_fx_1", "name": "Leela Directoria", "designation": "Senior Advocate",
     "enrolmentNumber": "D/5555/1999", "mobile": "+91 90000 55555"},
    {"advocateId": "dir_fx_2", "name": "Vikram Listwala", "designation": "Advocate",
     "enrolmentNumber": "D/6666/2015", "email": "vikram@example.invalid"},
    {"advocateId": "dir_fx_3", "name": "Sunita Listwala", "designation": "Advocate",
     "enrolmentNumber": "D/7777/2016"},
]

LIST_VALUES = [
    "Nirmala Testwala", "D/1111/2001", "nirmala@example.invalid", "Chamber 11",
    "Rohan Imaginary", "D/2222/2010", "rohan@example.invalid", "Chamber 22",
    "Kavya Sampleton", "D/3333/2018", "kavya@example.invalid", "Chamber 33",
]
JUNIOR_VALUES = ["Arjun Juniorly", "D/4444/2022", "arjun@example.invalid", "Chamber 44"]
DIRECTORY_VALUES = ["Leela Directoria", "Vikram Listwala", "Sunita Listwala", "D/5555/1999",
                    "D/6666/2015", "vikram@example.invalid", "D/7777/2016"]
MOBILE_DIGITS = ["9000011111", "9000022222", "9000033333", "9000044444", "9000055555"]
ALL_VALUES = LIST_VALUES + JUNIOR_VALUES + DIRECTORY_VALUES
IDS = ["adv_fx_1", "adv_fx_2", "adv_fx_3", "dir_fx_1", "dir_fx_2", "dir_fx_3"]


def _ctx(on_record=LIST, directory=None, assisting=None) -> adv.AdvocateContext:
    fields: Dict[str, Any] = {}
    if on_record:
        fields["advocatesOnRecord"] = on_record
    if directory:
        fields["advocateDirectory"] = directory
    if assisting:
        fields["assistingAdvocate"] = assisting
    ctx = adv.context_from_request(fields)
    assert ctx is not None
    return ctx


def _leaks(text: str, values=ALL_VALUES) -> List[str]:
    found = [v for v in values if v in (text or "")]
    digits = re.sub(r"\D", "", text or "")
    found += [d for d in MOBILE_DIGITS if d in digits]
    return found


# ---------------------------------------------------------------------------
# AC-1 .. AC-3: the label table
# ---------------------------------------------------------------------------

MATCHES = [
    ("Enrolment No.", ("onrecord", "enrolment", 1)),
    ("Enrolment No. 2", ("onrecord", "enrolment", 2)),
    ("Bar Council Registration No.", ("onrecord", "enrolment", 1)),
    ("Bar Council", ("onrecord", "bar_council", 1)),
    ("State Bar Council", ("onrecord", "bar_council", 1)),
    ("Advocate Designation", ("onrecord", "designation", 1)),
    ("Advocate Mobile", ("onrecord", "mobile", 1)),
    ("Mobile No. of Counsel 2", ("onrecord", "mobile", 2)),
    ("Advocate Email", ("onrecord", "email", 1)),
    ("Chamber Address", ("onrecord", "chamber_address", 1)),
    ("Advocate Office Address", ("onrecord", "chamber_address", 1)),
    ("Advocate Details", ("onrecord", "block", 1)),
    ("Advocate Signature Block", ("onrecord", "block", 1)),
    ("Advocate Name 1", ("onrecord", "name", 1)),
    ("Name of Counsel", ("onrecord", "name", 1)),
    ("Senior Advocate", ("senior", "name", 0)),
    ("Through", ("junior", "name", 0)),
    ("Assisted by", ("junior", "name", 0)),
    ("Junior Counsel Name", ("junior", "name", 0)),
    ("Advocate-on-Record", ("aor", "name", 0)),
    ("AOR", ("aor", "name", 0)),
    ("Co-counsel Name", ("onrecord", "name", 2)),
    ("Co-counsel Name 2", ("onrecord", "name", 3)),
    ("Enrollment Number", ("onrecord", "enrolment", 1)),
]


@pytest.mark.parametrize("label,expected", MATCHES)
def test_classify_matches(label, expected):
    slot = adv.classify_label(label)
    assert slot is not None, label
    assert (slot.who, slot.field, slot.index) == expected


@pytest.mark.parametrize("label", [
    "Client Enrolment No.", "Advocate for Petitioner", "Client Advocate Name",
    "Sender's Advocate", "Authorised Signatory", "Advocate for the Respondent",
    "Opposite Party's Counsel", "Notary Name", "Firm Name", "Company Director",
    "Witness Advocate Name", "Addressee Advocate",
])
def test_classify_exclusions(label):
    assert adv.classify_label(label) is None, label


@pytest.mark.parametrize("label", [
    "Email", "Mobile No.", "Address", "Designation", "Signatory", "Signature of Advocate",
    "Phone Number", "Name",
])
def test_generic_fields_need_qualifier(label):
    assert adv.classify_label(label) is None, label


# ---------------------------------------------------------------------------
# AC-4 .. AC-11: the Markdown fill
# ---------------------------------------------------------------------------


def test_numbering_follows_list():
    md = "\n".join([
        "<Advocate Name>", "<Advocate Name 1>", "<Advocate Name 2>", "<Co-counsel Name>",
        "<Co-counsel Name 2>", "<Advocate Name 3>", "<Enrolment No. 2>",
    ])
    out, stats = adv.fill_markdown(md, _ctx())
    assert out.split("\n") == [
        "Nirmala Testwala", "Nirmala Testwala", "Rohan Imaginary", "Rohan Imaginary",
        "Kavya Sampleton", "Kavya Sampleton", "D/2222/2010",
    ]
    assert stats.filled == 7


def test_designation_slots():
    no_senior = [dict(ENTRY_1, designation="Advocate"), ENTRY_2, ENTRY_3]
    out, _ = adv.fill_markdown("<Senior Advocate> / <Advocate-on-Record>", _ctx(no_senior))
    assert out == "<Senior Advocate> / Rohan Imaginary"
    out, _ = adv.fill_markdown("<Senior Advocate>", _ctx())
    assert out == "Nirmala Testwala"


def test_missing_entry_or_field_stays():
    entry_3 = {k: v for k, v in ENTRY_3.items() if k != "mobile"}
    out, stats = adv.fill_markdown(
        "<Advocate Name 4> <Advocate Mobile 3> <Advocate Mobile 2>",
        _ctx([ENTRY_1, ENTRY_2, entry_3]),
    )
    assert out == "<Advocate Name 4> <Advocate Mobile 3> +91 90000 22222"
    assert stats.unmatched_advocate == 2


def test_junior_slots():
    md = "<Through> | <Assisted by> | <Junior Counsel Name>"
    with_junior, _ = adv.fill_markdown(md, _ctx(assisting=JUNIOR))
    assert with_junior == "Arjun Juniorly | Arjun Juniorly | Arjun Juniorly"
    without, _ = adv.fill_markdown(md, _ctx())
    assert without == md


def test_no_fallback_to_asker():
    ctx = adv.context_from_request({"assistingAdvocate": JUNIOR})
    out, stats = adv.fill_markdown("Signed: <Advocate Name>", ctx)
    assert out == "Signed: <Advocate Name>"
    assert stats.filled == 0


def test_fill_forms():
    md = "\n".join([
        "Name: <Advocate Name>",
        "Bracket: [Advocate Name]",
        "Handlebar: {{Advocate Name}}",
        "Enrolment No.: ____",
        "| Item | Amount |",
        "| --- | --- |",
        "| Total | <check total: 1,000> |",
        "```",
        "<Advocate Name>",
        "```",
    ])
    out, stats = adv.fill_markdown(md, _ctx())
    lines = out.split("\n")
    assert lines[0] == "Name: Nirmala Testwala"
    assert lines[1] == "Bracket: Nirmala Testwala"
    assert lines[2] == "Handlebar: Nirmala Testwala"
    assert lines[3] == "Enrolment No.: D/1111/2001"
    assert lines[6] == "| Total | <check total: 1,000> |"
    assert lines[8] == "<Advocate Name>"  # fenced code untouched
    assert stats.filled == 4


def test_block_only_on_own_line():
    md = "<Advocate Details>\n\nSee <Advocate Details> above."
    out, _ = adv.fill_markdown(md, _ctx())
    block, _, inline = out.partition("\n\n")
    assert block.split("  \n") == [
        "Nirmala Testwala",
        "Senior Advocate",
        "Enrolment No.: D/1111/2001 (Bar Council of Delhi)",
        "Chamber 11, Fictional Court Complex, New Delhi",
        "Mobile: +91 90000 11111",
        "Email: nirmala@example.invalid",
    ]
    assert inline == "See <Advocate Details> above."


def test_existing_text_kept_and_idempotent():
    md = "Through: Adv. Someone Already-Typed\nEnrolment No.: <Enrolment No.>"
    once, _ = adv.fill_markdown(md, _ctx())
    assert once == "Through: Adv. Someone Already-Typed\nEnrolment No.: D/1111/2001"
    twice, stats = adv.fill_markdown(once, _ctx())
    assert twice == once and stats.filled == 0


# ---------------------------------------------------------------------------
# AC-12: validation and caps
# ---------------------------------------------------------------------------


def test_context_validation():
    bad = [
        {"advocateId": "a1", "name": "x" * 121, "enrolmentNumber": "E-1"},
        {"advocateId": "a2", "name": "Ok Name<script>", "email": "{{bad}}@example.invalid"},
        {"name": "No Id Person"},
        {"advocateId": "a1", "name": "Duplicate Id"},
        "not-a-dict",
        {"advocateId": "a3", "mobile": 9000012345, "chamberAddress": " Line A \n\n Line  B "},
    ]
    ctx = adv.context_from_request({"advocatesOnRecord": bad})
    assert [e.advocate_id for e in ctx.on_record] == ["a1", "a2", "a3"]
    assert ctx.on_record[0].name == "" and ctx.on_record[0].enrolment == "E-1"
    assert ctx.on_record[1].name == "" and ctx.on_record[1].email == ""
    assert ctx.on_record[2].mobile == "9000012345"
    assert ctx.on_record[2].chamber_address == "Line A, Line B"

    eleven = [dict(ENTRY_1, advocateId="id_{}".format(i)) for i in range(11)]
    fifty_one = [{"advocateId": "d{}".format(i), "name": "Person {}".format(i)} for i in range(51)]
    ctx = adv.context_from_request({"advocatesOnRecord": eleven, "advocateDirectory": fifty_one})
    assert len(ctx.on_record) == adv.MAX_ON_RECORD == 10
    assert len(ctx.directory) == adv.MAX_DIRECTORY == 50

    for junk in (None, {}, {"advocatesOnRecord": "nope"}, {"advocatesOnRecord": 5},
                 {"assistingAdvocate": ["x"]}, "string", 7):
        assert adv.context_from_request(junk) is None

    # The schema never fails a whole message on a bad entry.
    p = UserMessageRequestPayload(**{
        "content": "x", "chatType": "DRAFTING_ASSISTANT", "timestamp": "t",
        "advocatesOnRecord": [ENTRY_1, "junk", 3], "advocateDirectory": "nope",
        "assistingAdvocate": ["junk"],
    })
    assert [a.advocateId for a in p.advocatesOnRecord] == ["adv_fx_1"]
    assert p.advocateDirectory is None and p.assistingAdvocate is None


# ---------------------------------------------------------------------------
# Masking and the pick parser (pure)
# ---------------------------------------------------------------------------


def test_mask_unmask_round_trip():
    ctx = _ctx(directory=DIRECTORY, assisting=JUNIOR)
    text = (
        "NIRMALA TESTWALA, Senior Advocate (D/1111/2001), 90000-11111, NIRMALA@example.invalid; "
        "through Arjun Juniorly; offered Leela Directoria; Chamber 22, Fictional Court Complex."
    )
    masked = adv.mask(text, ctx)
    assert not _leaks(masked) and "NIRMALA TESTWALA" not in masked
    assert "Senior Advocate" in masked  # designations are not personal data
    assert "{{ONRECORD1.NAME}}" in masked and "{{junior.name}}" in masked
    restored = adv.unmask(masked, ctx)
    assert "NIRMALA TESTWALA" in restored and "Arjun Juniorly" in restored
    assert "{{" not in restored
    assert adv.mask(masked, ctx) == masked  # idempotent
    assert adv.unmask("{{onrecord9.name}}", ctx) == "{{onrecord9.name}}"  # never invented


def test_draft_unmask_only_used_advocates():
    # Directory only, nobody picked: directory tokens become placeholders in
    # a draft; outside a draft (e.g. the question text) they still restore.
    ctx = adv.resolve_on_record(_ctx(on_record=None, directory=DIRECTORY), [])
    text = "Other Counsel Fictional\n{{dir1.mobile}}\n{{DIR2.EMAIL}}\n{{onrecord1.name}}"
    out, stats = adv.fill_markdown(text, ctx)
    assert not _leaks(out, DIRECTORY_VALUES)
    assert out == "Other Counsel Fictional\n<Advocate Mobile>\n<Advocate Email>\n<Advocate Name>"
    assert stats.tokens_restored == 0
    assert adv.fill_markdown(out, ctx)[0] == out  # idempotent
    assert adv.unmask("{{dir1.name}}", ctx) == "Leela Directoria"

    # Picked: the entry is on record, so its tokens restore in the draft.
    picked = adv.resolve_on_record(_ctx(on_record=None, directory=DIRECTORY), ["dir_fx_1"])
    assert adv.unmask_draft("{{onrecord1.name}}", picked) == "Leela Directoria"
    # The asker's own entry still fills junior tokens.
    ctx = _ctx(on_record=None, directory=DIRECTORY, assisting=JUNIOR)
    assert adv.unmask_draft("{{junior.name}}", ctx) == "Arjun Juniorly"

    class _Hit:
        def __init__(self, raw):
            self.raw, self.label, self.kind = raw, raw.strip("{}"), "handlebar"

    values = adv.docx_values([_Hit("{{dir1.mobile}}"), _Hit("{{junior.email}}")], ctx)
    assert values == {"{{dir1.mobile}}": "<Advocate Mobile>",
                      "{{junior.email}}": "arjun@example.invalid"}


def test_parse_advocate_answer():
    d = adv.context_from_request({"advocateDirectory": DIRECTORY}).directory
    assert adv.parse_advocate_answer("1 and 3", d) == (["dir_fx_1", "dir_fx_3"], "ok")
    assert adv.parse_advocate_answer("3, 1", d) == (["dir_fx_3", "dir_fx_1"], "ok")
    assert adv.parse_advocate_answer("Vikram Listwala please", d) == (["dir_fx_2"], "ok")
    assert adv.parse_advocate_answer("Directoria then Sunita Listwala", d) == (
        ["dir_fx_1", "dir_fx_3"], "ok")
    assert adv.parse_advocate_answer("Listwala", d) == ([], "unclear")  # ambiguous surname
    assert adv.parse_advocate_answer("skip", d) == ([], "skip")
    assert adv.parse_advocate_answer("not now", d) == ([], "skip")
    assert adv.parse_advocate_answer("7", d) == ([], "unclear")
    assert adv.parse_advocate_answer("the client is a fictional trader", d) == ([], "unclear")


def test_missing_directory_id_skipped():
    raw = _ctx(on_record=None, directory=DIRECTORY)
    ctx = adv.resolve_on_record(raw, ["dir_fx_9", "dir_fx_3", "dir_fx_1"])
    assert [e.advocate_id for e in ctx.on_record] == ["dir_fx_3", "dir_fx_1"]
    out, _ = adv.fill_markdown("<Advocate Name> & <Advocate Name 2>", ctx)
    assert out == "Sunita Listwala & Leela Directoria"


# ---------------------------------------------------------------------------
# Drafting-turn harness
# ---------------------------------------------------------------------------

TEMPLATE_ID = "tpl_fx_notice"
TEMPLATE_VARS = [
    {"id": "advocate_name", "label": "Advocate Name", "question": "Who signs?", "required": True},
    {"id": "enrolment_number", "label": "Enrolment Number", "question": "Enrolment?",
     "required": True},
    {"id": "client_name", "label": "Client Name", "question": "Who is the client?",
     "required": True},
]
TEMPLATE = {
    "template_id": TEMPLATE_ID, "name": "Fictional Notice Template",
    "document_type": "Legal Notice",
    "extracted_text": "LEGAL NOTICE\nTo <Client Name>\n<Advocate Name>\n<Enrolment Number>",
    "interactive_variables": TEMPLATE_VARS, "blueprint_approved": True,
    "profile_schema_version": da_module.PROFILE_SCHEMA_VERSION,
}


class Harness:
    """Stubs every model, the session store and the export; records prompts."""

    def __init__(self, monkeypatch, session: Optional[dict] = None):
        self.session = session
        self.saved: List[dict] = []
        self.prompts: List[tuple] = []
        self.exports: List[str] = []
        self.router = {"action": "revise_draft",
                       "params": {"revision_instruction": "Add a demand paragraph."},
                       "assistant_message": "", "reasoning": "edit"}
        self.render = lambda prompt: "# LEGAL NOTICE\n\n<Advocate Name>\n"
        self.translate = lambda prompt: "# सूचना\n"
        self.review = json.dumps({"suggestions": []})
        self.mapper = "{}"
        # The advocate-reply classifier; "" = a failed call (code reader).
        self.advocate_reply = ""
        self.kickoff = {
            "message": "**Information Required to Complete the Draft:**\n1. Client",
            "draftTitle": "Legal Notice",
            "openQuestions": [
                {"id": "advocate_name", "label": "Advocate Name: Who signs?",
                 "classification": "Critical"},
                {"id": "client_name", "label": "Client Name: Who is the client?",
                 "classification": "Critical"},
            ],
            "gatheredFacts": {},
        }
        h = self

        async def _load(**_kw):
            return h.session

        async def _save(*_a, **kw):
            h.session = kw.get("session_state")
            h.saved.append(json.loads(json.dumps(kw.get("session_state"), default=str)))

        async def _generate(prompt="", *_a, **kw):
            si = kw.get("system_instruction") or ""
            if kw.get("task") == "draft_review":
                h.prompts.append(("review", prompt))
                return h.review
            if si == DRAFTING_ROUTER_INSTRUCTION:
                h.prompts.append(("router", prompt))
                return json.dumps(h.router)
            if si == TEMPLATE_KICKOFF_INSTRUCTION:
                h.prompts.append(("kickoff", prompt))
                return json.dumps(h.kickoff)
            if si == QUESTION_DEDUP_INSTRUCTION:
                h.prompts.append(("dedup", prompt))
                return json.dumps({"dropIds": []})
            if si.startswith("You classify a lawyer's chat reply about which advocates"):
                h.prompts.append(("advocate_reply", prompt))
                return h.advocate_reply
            if si.startswith("You normalise a lawyer"):
                h.prompts.append(("mapper", prompt))
                return h.mapper
            h.prompts.append(("other", prompt))
            return json.dumps(["Adjust the Prayer", "Strengthen Grounds"])

        async def _longform(prompt="", *_a, **kw):
            si = kw.get("system_instruction") or ""
            if si == DRAFT_TRANSLATE_INSTRUCTION:
                h.prompts.append(("translate", prompt))
                return h.translate(prompt)
            assert si == DRAFT_RENDER_INSTRUCTION
            h.prompts.append(("render", prompt))
            return h.render(prompt)

        async def _export(**kw):
            h.exports.append(kw.get("markdown"))
            return None

        async def _get_template(**_kw):
            return dict(TEMPLATE)

        async def _autofill(*_a, **_kw):
            return {}

        monkeypatch.setattr(drafting_agent, "_load_session_state", _load)
        monkeypatch.setattr(drafting_agent, "_save_session_state", _save)
        monkeypatch.setattr(drafting_agent, "_export_draft_docx", _export)
        monkeypatch.setattr(drafting_agent, "get_template", _get_template)
        monkeypatch.setattr(drafting_agent, "_autofill_variables_from_context", _autofill)
        monkeypatch.setattr(gemini_client, "generate", _generate)
        monkeypatch.setattr(gemini_client, "generate_longform", _longform)
        monkeypatch.setattr(gemini_client, "initialize", lambda: None)

    def prompts_of(self, kind: str) -> List[str]:
        return [p for k, p in self.prompts if k == kind]


@pytest.fixture(autouse=True)
def _pin_settings(monkeypatch):
    monkeypatch.setattr(settings, "advocate_profile_fill_enabled", True)
    monkeypatch.setattr(settings, "draft_review_enabled", True)
    monkeypatch.setattr(settings, "draft_review_ai_enabled", True)
    monkeypatch.setattr(settings, "draft_review_docx_comments_enabled", False)
    monkeypatch.setattr(settings, "draft_revisions_as_tracked_changes", False)


def _ready_session(markdown: str = "# LEGAL NOTICE\n\nTo the fictional noticee.\n", **extra):
    s = {
        "draft_status": "ready", "draft_title": "Legal Notice", "source": "blank",
        "current_draft_version": 1, "last_draft_markdown": markdown,
        "last_draft_document": {"title": "Legal Notice", "format": "markdown",
                                "content": markdown, "version": 1},
    }
    s.update(extra)
    return s


def _gathering_session(**extra):
    s = {
        "draft_status": "gathering_info", "draft_title": "Legal Notice", "source": "template",
        "template_id": TEMPLATE_ID, "current_draft_version": 0, "gathered_facts": {},
        "last_draft_markdown": "", "last_draft_document": None,
        "open_questions": [
            adv.advocate_question(adv.context_from_request(
                {"advocateDirectory": DIRECTORY}).directory),
            {"id": "client_name", "label": "Client Name: Who is the client?",
             "classification": "Critical"},
        ],
        "advocates_question_asked": True,
    }
    s.update(extra)
    return s


async def _turn(message: str, history=None, **fields):
    request = {"actionableId": "draft_fx_1", "workspaceId": "ws_fx", "userId": "user_fx_owner"}
    request.update(fields)
    return await drafting_agent.handle_turn(
        user_message=message,
        case_context={"role": "PETITIONER", "case_summary": "A fictional dispute over goods."},
        request_fields=request,
        conversation_history=history or [],
    )


def _template_kickoff_fields(**extra):
    out = {"source": "template", "templateId": TEMPLATE_ID}
    out.update(extra)
    return out


def _token_echo(prefix: str = "# NOTICE\n\n", suffix: str = ""):
    """A fake model that copies every token it was given, one per line."""

    def _fn(prompt: str) -> str:
        seen: List[str] = []
        for m in adv.PROFILE_TOKEN_RE.finditer(prompt):
            if m.group(0) not in seen:
                seen.append(m.group(0))
        return prefix + "\n\n".join(seen) + "\n" + suffix

    return _fn


def _ids(turn) -> List[str]:
    return [q["id"] for q in turn.get("openQuestions") or []]


# ---------------------------------------------------------------------------
# AC-13 .. AC-18: ask once
# ---------------------------------------------------------------------------


async def test_kickoff_asks_once(monkeypatch):
    h = Harness(monkeypatch)
    turn = await _turn("Draft the notice from my template",
                       **_template_kickoff_fields(advocateDirectory=DIRECTORY))
    qs = turn["openQuestions"]
    asked = [q for q in qs if q["id"] == adv.ADVOCATE_QUESTION_ID]
    assert len(asked) == 1
    for name in ("Leela Directoria", "Vikram Listwala", "Sunita Listwala"):
        assert name in asked[0]["label"]
    assert asked[0]["classification"] == "Critical"
    assert not any(q["id"] in ("advocate_name", "enrolment_number") for q in qs)
    assert any(q["id"] == "client_name" for q in qs)
    assert h.session["advocates_question_asked"] is True
    assert adv.ADVOCATE_QUESTION_SENTENCE in turn["content"]
    assert "Leela Directoria" in turn["content"]
    AIResponsePayload(chatId="c", workspaceId="w", userId="u", content=turn["content"],
                      openQuestions=qs)


async def test_question_names_never_in_prompts(monkeypatch):
    h = Harness(monkeypatch)
    await _turn("Draft the notice from my template",
                **_template_kickoff_fields(advocateDirectory=DIRECTORY))
    assert h.prompts_of("kickoff")
    for kind, prompt in h.prompts:
        assert not _leaks(prompt, DIRECTORY_VALUES), kind


async def test_no_question_when_not_needed(monkeypatch):
    # A list is present: no question; covered advocate variables not asked.
    h = Harness(monkeypatch)
    turn = await _turn("Draft the notice", **_template_kickoff_fields(
        advocatesOnRecord=LIST, advocateDirectory=DIRECTORY))
    assert adv.ADVOCATE_QUESTION_ID not in _ids(turn)
    assert "advocate_name" not in _ids(turn)
    assert not h.session.get("advocates_question_asked")

    # An empty directory: no question, today's per-variable questions kept.
    Harness(monkeypatch)
    turn = await _turn("Draft the notice", **_template_kickoff_fields(advocateDirectory=[]))
    assert adv.ADVOCATE_QUESTION_ID not in _ids(turn) and "advocate_name" in _ids(turn)

    # Already asked in this session: no second question.
    h = Harness(monkeypatch, session={"advocates_question_asked": True})
    turn = await _turn("Draft the notice", **_template_kickoff_fields(advocateDirectory=DIRECTORY))
    assert adv.ADVOCATE_QUESTION_ID not in _ids(turn)
    assert h.session["advocates_question_asked"] is True


async def test_answer_parsed_in_code(monkeypatch):
    h = Harness(monkeypatch, session=_gathering_session())
    turn = await _turn("1 and 3", advocateDirectory=DIRECTORY, mutationsAllowed=True)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_1", "dir_fx_3"]
    assert h.session["advocates_on_record_selection"] == ["dir_fx_1", "dir_fx_3"]
    assert h.prompts_of("mapper") == []  # a bare pick never reaches the mapper
    assert adv.ADVOCATE_QUESTION_ID not in _ids(turn)

    h = Harness(monkeypatch, session=_gathering_session())
    h.mapper = json.dumps({"client_name": "Fictional Traders Pvt Ltd"})
    turn = await _turn("Vikram Listwala. The client is Fictional Traders Pvt Ltd.",
                       advocateDirectory=DIRECTORY)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_2"]
    mapper = h.prompts_of("mapper")
    assert len(mapper) == 1
    assert not _leaks(mapper[0], DIRECTORY_VALUES)


@pytest.mark.parametrize(
    "answer,session_extra",
    [
        ("skip", {}),
        # Unclear after the one re-ask: closed like a skip.
        ("Listwala", {"advocates_question_reasked": True}),
        # "Proceed" / "leave them as placeholders": closed at once.
        ("proceed", {}),
        ("leave it as placeholders", {}),
    ],
)
async def test_skip_or_unclear(monkeypatch, answer, session_extra):
    h = Harness(monkeypatch, session=_gathering_session(**session_extra))
    turn = await _turn(answer, advocateDirectory=DIRECTORY)
    assert "advocatesOnRecordSelected" not in turn
    assert "advocates_on_record_selection" not in h.session
    assert h.session["advocates_question_asked"] is True
    assert adv.ADVOCATE_SKIPPED_NOTICE in turn["content"]
    assert adv.ADVOCATE_QUESTION_ID not in _ids(turn)
    # A new kickoff in the same session does not ask again.
    h.session = {"advocates_question_asked": True}
    turn = await _turn("Draft it from the other template",
                       **_template_kickoff_fields(advocateDirectory=DIRECTORY))
    assert adv.ADVOCATE_QUESTION_ID not in _ids(turn)


async def test_unclear_reply_reasks_once(monkeypatch):
    # A reply that answers the other questions but picks no advocate gets
    # the advocate question once more instead of a silent skip.
    h = Harness(monkeypatch, session=_gathering_session())
    h.mapper = json.dumps({"client_name": "Fictional Traders Pvt Ltd"})
    turn = await _turn("The client is Fictional Traders Pvt Ltd.", advocateDirectory=DIRECTORY)
    assert "advocatesOnRecordSelected" not in turn
    assert adv.ADVOCATE_SKIPPED_NOTICE not in turn["content"]
    assert adv.ADVOCATE_REASK_NOTICE in turn["content"]
    assert adv.ADVOCATE_QUESTION_SENTENCE in turn["content"]
    assert "Leela Directoria" in turn["content"]
    assert _ids(turn) == [adv.ADVOCATE_QUESTION_ID]
    assert h.session["advocates_question_reasked"] is True
    assert h.session["gathered_facts"]["client_name"] == "Fictional Traders Pvt Ltd"
    assert not h.prompts_of("render")

    # The pick on the re-ask is honoured.
    turn = await _turn("2", advocateDirectory=DIRECTORY)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_2"]

    # A second unclear reply closes the question and renders.
    h = Harness(monkeypatch, session=_gathering_session(advocates_question_reasked=True))
    h.mapper = json.dumps({"client_name": "Fictional Traders Pvt Ltd"})
    turn = await _turn("The client is Fictional Traders Pvt Ltd.", advocateDirectory=DIRECTORY)
    assert adv.ADVOCATE_SKIPPED_NOTICE in turn["content"]
    assert adv.ADVOCATE_QUESTION_ID not in _ids(turn)


async def test_unpicked_directory_never_in_draft(monkeypatch):
    # Regression: nobody picked, yet a model wrote directory tokens into the
    # signature block under another advocate's name. The draft must get
    # placeholders, never the unpicked advocate's details.
    h = Harness(monkeypatch, session=_gathering_session(advocates_question_reasked=True))
    h.mapper = json.dumps({"client_name": "Fictional Traders Pvt Ltd"})
    h.render = lambda p: (
        "# NOTICE\n\nOther Counsel Fictional  \nAdvocate  \n{{dir1.enrolment}}  \n"
        "{{dir1.mobile}}  \n{{dir2.email}}\n"
    )
    turn = await _turn("The client is Fictional Traders Pvt Ltd.", advocateDirectory=DIRECTORY)
    content = turn["draftDocument"]["content"]
    assert not _leaks(content, DIRECTORY_VALUES), content
    assert "{{" not in content
    assert "<Advocate Mobile>" in content and "<Advocate Email>" in content
    assert not _leaks(json.dumps(h.session), DIRECTORY_VALUES)
    for md in h.exports:
        assert not _leaks(md or "", DIRECTORY_VALUES)


async def test_list_precedence(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session(
        advocates_on_record_selection=["dir_fx_9", "dir_fx_3", "dir_fx_1"]))
    h.render = lambda p: "# NOTICE\n\n<Advocate Name>\n\n<Advocate Name 2>\n"
    turn = await _turn("Add a demand paragraph.", advocateDirectory=DIRECTORY)
    content = turn["draftDocument"]["content"]
    assert content.index("Sunita Listwala") < content.index("Leela Directoria")
    # A later turn that carries the case's own list uses it instead.
    turn = await _turn("Add a demand paragraph.", advocatesOnRecord=LIST,
                       advocateDirectory=DIRECTORY)
    content = turn["draftDocument"]["content"]
    assert "Nirmala Testwala" in content and "Rohan Imaginary" in content


# ---------------------------------------------------------------------------
# AC-19 .. AC-26: the drafting turn
# ---------------------------------------------------------------------------


def test_loose_advocate_question_titles():
    def slot(title):
        return adv.question_slot({"id": "q_fx", "label": title + ": details?"})

    for title in ("Additional Advocates on Record", "Chamber Address and Contact",
                  "Appointed Counsel", "Advocate Acceptance Particulars"):
        assert slot(title) == adv.SlotRef("onrecord", "block", 1), title
    for title in ("Authorized Signatory Particulars", "Opposing Counsel Details",
                  "Client Name", "Execution Date and Place", "Respondent's Advocate"):
        assert slot(title) is None, title
    # The strict table still wins where it matches.
    assert slot("Advocate Mobile") == adv.SlotRef("onrecord", "mobile", 1)


OTHER_COUNSEL = "Other Counsel Fictional"


async def test_kickoff_with_list_never_asks_for_its_advocate(monkeypatch):
    # The case has an advocate on record: the kickoff is told so, and the
    # model's own advocate questions are dropped (covered by the list).
    h = Harness(monkeypatch)
    h.kickoff["openQuestions"] = [
        {"id": "additional_advocates", "label": "Additional Advocates on Record: Any more?",
         "classification": "Critical"},
        {"id": "chamber_contact", "label": "Chamber Address and Contact: Where?",
         "classification": "Important"},
        {"id": "client_name", "label": "Client Name: Who is the client?",
         "classification": "Critical"},
    ]
    turn = await _turn("Draft a vakalatnama", **_template_kickoff_fields(
        advocatesOnRecord=[ENTRY_3], advocateDirectory=DIRECTORY))
    assert _ids(turn) == ["client_name"]
    kickoff = h.prompts_of("kickoff")
    assert kickoff and all(ADVOCATE_ON_RECORD_KICKOFF_NOTE in p for p in kickoff)
    assert not any(_leaks(p, LIST_VALUES) for p in kickoff)


async def test_blank_kickoff_gets_on_record_note(monkeypatch):
    h = Harness(monkeypatch, session={"draft_status": "ready"})
    h.router = {"action": "kickoff_new_draft", "params": {"document_type": "Vakalatnama"},
                "assistant_message": "", "reasoning": "new"}
    await _turn("Draft a vakalatnama", advocatesOnRecord=[ENTRY_3])
    kickoff = h.prompts_of("kickoff")
    assert kickoff and all(ADVOCATE_ON_RECORD_KICKOFF_NOTE in p for p in kickoff)


async def test_kickoff_directory_asks_on_loose_advocate_question(monkeypatch):
    # No list: a model question the strict table misses ("Chamber Address
    # and Contact") still brings the one "which advocates" question.
    h = Harness(monkeypatch)
    h.kickoff["openQuestions"] = [
        {"id": "chamber_contact", "label": "Chamber Address and Contact: Where?",
         "classification": "Important"},
        {"id": "client_name", "label": "Client Name: Who is the client?",
         "classification": "Critical"},
    ]
    turn = await _turn("Draft the notice from my template",
                       **_template_kickoff_fields(advocateDirectory=DIRECTORY))
    assert adv.ADVOCATE_QUESTION_ID in _ids(turn)
    assert "chamber_contact" not in _ids(turn)
    assert all(ADVOCATE_DIRECTORY_KICKOFF_NOTE in p for p in h.prompts_of("kickoff"))
    assert all(ADVOCATE_ON_RECORD_KICKOFF_NOTE not in p for p in h.prompts_of("kickoff"))


async def test_render_with_list_uses_only_list_advocates(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session())
    await _turn("Add the signature.", advocatesOnRecord=[ENTRY_3])
    render = h.prompts_of("render")
    assert render and ADVOCATE_ON_RECORD_INSTRUCTION in render[-1]
    assert ADVOCATE_SLOT_LABELS_INSTRUCTION in render[-1]

    # Directory only, nobody picked: still never counsel from the papers;
    # this side's advocate is a placeholder until one is picked.
    h = Harness(monkeypatch, session=_ready_session())
    await _turn("Add the signature.", advocateDirectory=DIRECTORY)
    render = h.prompts_of("render")
    assert render and ADVOCATE_ON_RECORD_INSTRUCTION in render[-1]

    # No advocates at all: no instruction.
    h = Harness(monkeypatch, session=_ready_session())
    await _turn("Add the signature.", advocateDirectory=[])
    render = h.prompts_of("render")
    assert render and ADVOCATE_ON_RECORD_INSTRUCTION not in render[-1]


async def test_render_fills_advocates_only(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session())
    h.render = lambda p: (
        "# NOTICE\n\nTo <Client Name>\n\n<Advocate Name>\n\nEnrolment No.: <Enrolment No.>\n"
    )
    turn = await _turn("Add the signature.", advocatesOnRecord=LIST)
    doc = turn["draftDocument"]
    assert "Nirmala Testwala" in doc["content"] and "D/1111/2001" in doc["content"]
    assert "<Client Name>" in doc["content"]
    assert doc["placeholderCount"] == 1


async def test_fill_before_restore(monkeypatch):
    previous = "# NOTICE\n\nSigned by Advocate: Nirmala Testwala\n"
    h = Harness(monkeypatch, session=_ready_session(previous))
    h.render = lambda p: "# NOTICE\n\nSigned by Advocate: <Advocate Name>\n\nA new paragraph.\n"
    seen: List[str] = []
    real = da_module._restore_regressed_values

    def _spy(prev_md, new_md):
        seen.append(new_md)
        return real(prev_md, new_md)

    monkeypatch.setattr(da_module, "_restore_regressed_values", _spy)
    turn = await _turn("Add a new paragraph.", advocatesOnRecord=LIST)
    assert seen and "<Advocate Name>" not in seen[0] and "Nirmala Testwala" in seen[0]
    assert "A new paragraph." in turn["draftDocument"]["content"]


async def test_review_inputs(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session(
        template_id=TEMPLATE_ID, user_id="user_fx_owner", source="template"))
    h.render = lambda p: "# NOTICE\n\n<Advocate Name>\n\nTo <Client Name>\n"
    captured: Dict[str, Any] = {}
    import app.langgraph.draft_review as review_module

    real = review_module.review_draft

    async def _review(*a, **kw):
        captured.update(kw)
        captured["masked"] = kw["mask"]("Signed Nirmala Testwala")
        captured["unmasked"] = kw["unmask"]("{{onrecord1.name}}")
        return await real(*a, **kw)

    monkeypatch.setattr(review_module, "review_draft", _review)
    await _turn("Add the signature.", advocatesOnRecord=LIST)
    assert captured, "review_draft was not called"
    assert "advocate_name" in captured["profile_filled_keys"]
    assert "client_name" not in captured["profile_filled_keys"]
    assert "Nirmala Testwala" not in captured["masked"]
    assert captured["unmasked"] == "Nirmala Testwala"
    assert "Nirmala Testwala" in captured["markdown"]  # the review sees the filled draft


def _template_with_header() -> bytes:
    doc = Document()
    doc.add_paragraph("Body for <Client Name>")
    section = doc.sections[0]
    section.header.paragraphs[0].text = "Counsel: <Advocate Name>"
    section.footer.paragraphs[0].text = "<Advocate Details>"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


async def _docx_pass(data: bytes, ctx, route: str = "llm_diff"):
    token = da_module._TURN_ADVOCATES.set(adv.TurnAdvocates(raw=ctx, ctx=ctx))
    try:
        return await drafting_agent._advocate_docx_pass(data, route=route)
    finally:
        da_module._TURN_ADVOCATES.reset(token)


async def test_docx_header_footer_pass():
    out = Document(io.BytesIO(await _docx_pass(_template_with_header(), _ctx())))
    section = out.sections[0]
    assert section.header.paragraphs[0].text == "Counsel: Nirmala Testwala"
    assert section.footer.paragraphs[0].text == "<Advocate Details>"  # never a block
    assert out.paragraphs[0].text == "Body for <Client Name>"
    # The defaults route and a turn without advocates are untouched.
    original = _template_with_header()
    assert await _docx_pass(original, _ctx(), route="defaults") == original
    assert await drafting_agent._advocate_docx_pass(original, route="llm_diff") == original


async def test_docx_pass_failure_keeps_file(monkeypatch):
    import app.processing.docx_template_filler as filler

    original = _template_with_header()

    def _boom(_data):
        raise RuntimeError("fictional failure")

    monkeypatch.setattr(filler, "extract_placeholders", _boom)
    lines: List[str] = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="WARNING")
    try:
        out = await _docx_pass(original, _ctx())
    finally:
        logger.remove(sink)
    assert out == original
    assert [m for m in lines if m.startswith("advocate_fill")] == [
        "advocate_fill docx pass failed route=llm_diff error=RuntimeError"]


async def test_docx_pass_before_finalize():
    """The SIM-234 comment step sees the filled file (static order check)."""
    import inspect

    src = inspect.getsource(type(drafting_agent)._export_draft_docx)
    assert src.index("_advocate_docx_pass") < src.index("finalize_docx(")
    tracked = inspect.getsource(type(drafting_agent)._export_tracked_revision)
    assert "_advocate_docx_pass" not in tracked


async def test_no_docx_pass_on_tracked_revision(monkeypatch):
    """AC-24: a SIM-220 tracked revision gets no docx pass; the slot the fill
    completed shows as the AI's tracked insertion in the lawyer's file."""
    import zipfile

    from lxml import etree

    import app.processing.draft_revision_base as base_module
    import app.storage.draft_files as draft_files
    from app.processing.docx_generator import render_markdown_to_docx
    from app.processing.docx_markdown import docx_to_draft_markdown
    from app.processing.draft_markdown import normalize_if_enabled

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    base = render_markdown_to_docx(
        "# LEGAL NOTICE\n\nThe fictional noticee has not paid for the goods.\n\n"
        "Counsel: <Advocate Name>\n\nPay within fifteen days of this notice.\n",
        template_docx_bytes=None, title="Legal Notice")
    base_md = normalize_if_enabled(docx_to_draft_markdown(base)).strip()
    assert "<Advocate Name>" in base_md  # the slot survives the adoption

    h = Harness(monkeypatch, session=_ready_session(
        base_md, current_draft_version=2, workspace_id="ws_fx", actionable_id="draft_fx_1"))
    # The model keeps the slot as it is; only the fill completes it.
    h.render = lambda _p: base_md.replace("fifteen days", "thirty days")
    uploads: List[bytes] = []
    docx_passes: List[str] = []

    async def _fetch(_url, **_kw):
        return base

    def _upload(_workspace_id, data):
        uploads.append(data)
        return "https://files.example.invalid/tracked.docx"

    async def _spy_pass(docx_bytes, *, route):
        docx_passes.append(route)
        return docx_bytes

    monkeypatch.setattr(base_module, "fetch_base_docx", _fetch)
    monkeypatch.setattr(draft_files, "upload_draft_docx", _upload)
    monkeypatch.setattr(draft_files, "draft_bucket", lambda: "bucket-fictional")
    monkeypatch.setattr(drafting_agent, "_advocate_docx_pass", _spy_pass)
    monkeypatch.setattr(settings, "draft_revisions_as_tracked_changes", True)
    monkeypatch.setattr(settings, "draft_tracked_changes_max_changed_ratio", 0.9)

    turn = await _turn(
        "Give thirty days instead of fifteen.", advocatesOnRecord=LIST, draftId="draft_fx",
        baseDocumentUrl="https://storage.example.invalid/drafts/ws_fx/v2.docx?sig=fictional",
        baseVersion=2)

    doc = turn["draftDocument"]
    assert doc.get("trackedChanges") is True and len(uploads) == 1
    assert h.exports == []  # the clean-file export never ran
    assert docx_passes == []  # no docx pass on the tracked path
    assert "Counsel: Nirmala Testwala" in doc["content"]
    with zipfile.ZipFile(io.BytesIO(uploads[0])) as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    inserted = " ".join(
        "".join(t.text or "" for t in el.iter(f"{{{w_ns}}}t"))
        for el in root.iter(f"{{{w_ns}}}ins"))
    deleted = " ".join(
        "".join(t.text or "" for t in el.iter(f"{{{w_ns}}}delText"))
        for el in root.iter(f"{{{w_ns}}}del"))
    assert "Nirmala Testwala" in inserted
    assert "Advocate Name" in deleted


async def _revision_run(monkeypatch, **fields):
    h = Harness(monkeypatch, session=_ready_session("# NOTICE\n\nSigned: someone\n"))
    h.render = lambda p: "# NOTICE\n\n<Advocate Name>\n\n<Through>\n"
    turn = await _turn("Add a demand paragraph.", **fields)
    return h, turn


async def test_flag_off_identity(monkeypatch):
    base_h, base_turn = await _revision_run(monkeypatch)
    monkeypatch.setattr(settings, "advocate_profile_fill_enabled", False)
    off_h, off_turn = await _revision_run(
        monkeypatch, advocatesOnRecord=LIST, advocateDirectory=DIRECTORY,
        assistingAdvocate=JUNIOR)
    assert off_h.prompts == base_h.prompts
    assert off_turn["draftDocument"]["content"] == base_turn["draftDocument"]["content"]
    assert off_h.exports == base_h.exports
    for key in ("advocatesOnRecordSelected", "advocateMask"):
        assert key not in off_turn
    Harness(monkeypatch)
    turn = await _turn("Draft the notice", **_template_kickoff_fields(advocateDirectory=DIRECTORY))
    assert adv.ADVOCATE_QUESTION_ID not in _ids(turn)


# ---------------------------------------------------------------------------
# AC-27 .. AC-30: personal data
# ---------------------------------------------------------------------------

EVERYONE = dict(advocatesOnRecord=LIST, advocateDirectory=DIRECTORY, assistingAdvocate=JUNIOR)
PREVIOUS_WITH_VALUES = (
    "# NOTICE\n\nSigned: Nirmala Testwala, Senior Advocate, D/1111/2001\n\n"
    "Through Arjun Juniorly (arjun@example.invalid, +91 90000 44444)\n\n"
    "Copy to Rohan Imaginary, Kavya Sampleton and Leela Directoria; Vikram Listwala, "
    "Sunita Listwala; Chamber 22, Fictional Court Complex.\n"
)


async def test_all_prompt_sites_masked(monkeypatch):
    from app.socket.events import event_handler as H

    h = Harness(monkeypatch, session=_ready_session(PREVIOUS_WITH_VALUES))
    h.render = _token_echo()
    turn = await _turn(
        "Change the signature to Rohan Imaginary and copy vikram@example.invalid.",
        history=[{"role": "USER", "content": "Through Arjun Juniorly, 90000 44444."}],
        **EVERYONE,
    )
    for kind in ("router", "render", "review"):
        assert h.prompts_of(kind), kind
    for kind, prompt in h.prompts:
        assert not _leaks(prompt), (kind, _leaks(prompt))
    render = h.prompts_of("render")[0]
    assert ADVOCATE_SLOT_LABELS_INSTRUCTION in render and PROFILE_TOKEN_INSTRUCTION in render
    assert PROFILE_TOKEN_INSTRUCTION in h.prompts_of("review")[0]

    # drafting chips
    h.prompts.clear()
    directory = adv.context_from_request({"advocateDirectory": DIRECTORY}).directory
    await H._generate_drafting_chips(
        workspace_id="ws_fx", actionable_id="draft_fx", draft_status="ready",
        draft_title="Legal Notice", open_questions=[adv.advocate_question(directory)],
        last_assistant_message=turn["content"],
        last_draft_markdown=turn["draftDocument"]["content"],
        mask=turn["advocateMask"],
    )
    for _kind, prompt in h.prompts:
        assert not _leaks(prompt)

    # answer mapper
    h2 = Harness(monkeypatch, session=_gathering_session())
    await _turn("Leela Directoria; the client is Fictional Traders.", **EVERYONE)
    for _kind, prompt in h2.prompts:
        assert not _leaks(prompt)


async def test_translate_turn_masked(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session(PREVIOUS_WITH_VALUES))
    h.router = {"action": "translate_draft", "params": {"target_language": "Hindi"},
                "assistant_message": "", "reasoning": "translate"}
    h.translate = _token_echo("# NOTICE-HI\n\n")
    turn = await _turn("Translate it to Hindi.", **EVERYONE)
    prompts = h.prompts_of("translate")
    assert prompts and not _leaks(prompts[0])
    assert PROFILE_TOKEN_INSTRUCTION in prompts[0]
    assert "Nirmala Testwala" in turn["draftDocument"]["content"]


async def test_tokens_restored_never_stored(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session(PREVIOUS_WITH_VALUES))
    h.render = _token_echo()
    turn = await _turn("Keep every advocate and add a demand.", **EVERYONE)
    content = turn["draftDocument"]["content"]
    for value in ("Nirmala Testwala", "Arjun Juniorly", "D/1111/2001"):
        assert value in content
    stored = json.dumps(h.saved[-1], ensure_ascii=False)
    for blob in (content, turn["content"], stored, *h.exports):
        assert not adv.PROFILE_TOKEN_RE.search(blob or "")


async def test_context_not_retained(monkeypatch):
    h = Harness(monkeypatch, session=_gathering_session())
    h.mapper = json.dumps({"client_name": "Fictional Traders"})
    await _turn("2. The client is Fictional Traders.", **EVERYONE)
    assert da_module._TURN_ADVOCATES.get() is None
    saved = dict(h.saved[-1])
    assert saved.get("advocates_question_asked") is True
    for key in ("last_draft_markdown", "last_draft_document", "last_assistant_message",
                "last_draft_review", "open_questions"):
        saved.pop(key, None)
    assert not _leaks(json.dumps(saved, ensure_ascii=False))
    for key in saved:
        assert "advocate" not in key.lower() or key in (
            "advocates_on_record_selection", "advocates_question_asked",
            "advocates_question_reasked"), key


async def test_no_values_in_logs(monkeypatch):
    lines: List[str] = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="DEBUG")
    try:
        h = Harness(monkeypatch, session=_ready_session(PREVIOUS_WITH_VALUES))
        h.render = _token_echo()
        await _turn("Change the signature to Rohan Imaginary.", **EVERYONE)
    finally:
        logger.remove(sink)
    for line in lines:
        assert not _leaks(line), line
        assert not any(i in line for i in IDS), line
    summary = [m for m in lines if m.startswith("advocate_fill ")]
    assert len(summary) == 1
    assert re.fullmatch(
        r"advocate_fill enabled=1 on_record=3 directory=3 assisting=1 asked=0 selected=\w+ "
        r"filled=\d+ tokens_restored=\d+ docx_filled=0 excluded=\d+ unmatched_advocate=\d+ "
        r"masked=\d+ ms=\d+", summary[0]), summary[0]


# ---------------------------------------------------------------------------
# AC-34, AC-37 .. AC-39: edges
# ---------------------------------------------------------------------------


async def test_repeat_message(monkeypatch):
    contents = []
    for _ in range(2):
        h = Harness(monkeypatch, session=_ready_session())
        h.render = lambda p: "# NOTICE\n\n<Advocate Details>\n\n<Through>\n"
        turn = await _turn("Add the signature block.", **EVERYONE)
        contents.append(turn["draftDocument"]["content"])
    assert contents[0] == contents[1] and "Arjun Juniorly" in contents[0]


async def test_render_failure_unchanged(monkeypatch):
    previous = "# NOTICE\n\nSigned: <Advocate Name>\n"
    h = Harness(monkeypatch, session=_ready_session(previous))

    def _fail(_prompt):
        raise RuntimeError("fictional render failure")

    h.render = _fail
    await _turn("Add a demand.", advocatesOnRecord=LIST)
    assert h.session["last_draft_markdown"] == previous
    assert h.exports == []


async def test_review_partial_still_filled(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session())
    h.render = lambda p: "# NOTICE\n\n<Advocate Name>\n\nTo <Client Name>\n"
    h.review = "Error generating response: fictional 503"
    turn = await _turn("Add the signature.", advocatesOnRecord=LIST)
    assert "Nirmala Testwala" in turn["draftDocument"]["content"]
    review = turn.get("draftReview")
    assert review is not None and review["status"] == "partial"


async def test_translation_tokens(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session(draft_language="Hindi"))
    h.render = lambda p: "# NOTICE\n\n<Advocate Name>\n"
    h.translate = _token_echo("# NOTICE-HI\n\n", suffix="<अधिवक्ता का नाम>\n")
    turn = await _turn("Add the signature.", advocatesOnRecord=LIST)
    prompts = h.prompts_of("translate")
    assert prompts and not _leaks(prompts[0]) and PROFILE_TOKEN_INSTRUCTION in prompts[0]
    content = turn["draftDocument"]["content"]
    assert "Nirmala Testwala" in content
    assert "<अधिवक्ता का नाम>" in content  # labels in other scripts are not matched
    assert "{{" not in content


def test_ai_response_field_validates():
    payload = AIResponsePayload(chatId="c", workspaceId="w", userId="u", content="ok",
                                advocatesOnRecordSelected=["dir_fx_1"])
    assert payload.advocatesOnRecordSelected == ["dir_fx_1"]
    assert asyncio.iscoroutinefunction(drafting_agent.handle_turn)


async def test_view_pick_not_kept(monkeypatch):
    h = Harness(monkeypatch, session=_gathering_session())
    turn = await _turn("2", advocateDirectory=DIRECTORY, mutationsAllowed=False)
    assert "advocates_on_record_selection" not in h.session
    assert adv.ADVOCATE_VIEW_ONLY_NOTICE in turn["content"]


# ---------------------------------------------------------------------------
# The advocate question: yes/no for a chamber of one; the reply read by a model
# ---------------------------------------------------------------------------

ONE = [DIRECTORY[0]]


def _one_session(**extra):
    return _gathering_session(open_questions=[
        adv.advocate_question(adv.context_from_request({"advocateDirectory": ONE}).directory),
        {"id": "client_name", "label": "Client Name: Who is the client?",
         "classification": "Critical"},
    ], **extra)


def test_question_block_forms():
    one = adv.context_from_request({"advocateDirectory": ONE}).directory
    block = adv.advocate_question_block(one)
    assert "Leela Directoria (Senior Advocate)" in block
    assert '"yes" or "no"' in block and "1." not in block
    many = adv.context_from_request({"advocateDirectory": DIRECTORY}).directory
    block = adv.advocate_question_block(many)
    assert block.startswith(adv.ADVOCATE_QUESTION_SENTENCE)
    assert "1. Leela Directoria" in block and "3. Sunita Listwala" in block


async def test_kickoff_one_advocate_asks_yes_no(monkeypatch):
    Harness(monkeypatch)
    turn = await _turn("Draft the notice from my template",
                       **_template_kickoff_fields(advocateDirectory=ONE))
    assert "Should Leela Directoria (Senior Advocate), from your chamber" in turn["content"]
    assert adv.ADVOCATE_QUESTION_SENTENCE not in turn["content"]


async def test_model_reads_yes_reply(monkeypatch):
    # "Yes, please include ..." was read as unclear by the old word rules.
    h = Harness(monkeypatch, session=_one_session())
    h.advocate_reply = json.dumps({"decision": "pick", "picks": [1], "only_answer": False})
    h.mapper = json.dumps({"client_name": "Fictional Traders"})
    turn = await _turn("Yes, please include her. The client is Fictional Traders.",
                       advocateDirectory=ONE)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_1"]
    prompt = h.prompts_of("advocate_reply")[0]
    assert "{{dir1.name}}" in prompt and not _leaks(prompt, DIRECTORY_VALUES)
    assert len(h.prompts_of("mapper")) == 1  # not only the answer: the mapper runs


async def test_model_reads_bare_answer_skips_mapper(monkeypatch):
    h = Harness(monkeypatch, session=_gathering_session())
    h.advocate_reply = json.dumps({"decision": "pick", "picks": [3, 1], "only_answer": True})
    turn = await _turn("the last one and then the first", advocateDirectory=DIRECTORY)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_3", "dir_fx_1"]
    assert h.prompts_of("mapper") == []


async def test_model_reads_no_as_skip(monkeypatch):
    h = Harness(monkeypatch, session=_one_session())
    h.advocate_reply = json.dumps({"decision": "skip", "picks": [], "only_answer": True})
    turn = await _turn("Not this time, thanks", advocateDirectory=ONE)
    assert "advocatesOnRecordSelected" not in turn
    assert adv.ADVOCATE_SKIPPED_NOTICE in turn["content"]


@pytest.mark.parametrize("bad", [
    json.dumps({"decision": "pick", "picks": [4], "only_answer": True}),  # not offered
    json.dumps({"decision": "pick", "picks": ["x"], "only_answer": True}),
    json.dumps({"decision": "maybe"}),
    "not json",
])
async def test_model_answer_validated_else_code_reader(monkeypatch, bad):
    # An invalid model answer is never used; the code reader decides.
    h = Harness(monkeypatch, session=_gathering_session())
    h.advocate_reply = bad
    turn = await _turn("2", advocateDirectory=DIRECTORY)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_2"]


async def test_model_unclear_still_reasks(monkeypatch):
    h = Harness(monkeypatch, session=_one_session())
    h.advocate_reply = json.dumps({"decision": "unclear", "picks": [], "only_answer": False})
    h.mapper = json.dumps({"client_name": "Fictional Traders"})
    turn = await _turn("The client is Fictional Traders.", advocateDirectory=ONE)
    assert adv.ADVOCATE_REASK_NOTICE in turn["content"]
    assert "Should Leela Directoria" in turn["content"]


async def test_revision_add_the_advocate_picks(monkeypatch):
    # Skipped earlier; "add the advocate name" on the draft picks the
    # chamber's advocate and fills the signature.
    h = Harness(monkeypatch, session=_ready_session(advocates_question_asked=True))
    h.router = {"action": "revise_draft",
                "params": {"revision_instruction": "Add the advocate name."},
                "assistant_message": "", "reasoning": "edit"}
    h.advocate_reply = json.dumps({"decision": "pick", "picks": [1], "only_answer": True})
    turn = await _turn("Can you add the advocate name", advocateDirectory=ONE)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_1"]
    assert h.session["advocates_on_record_selection"] == ["dir_fx_1"]
    assert "Leela Directoria" in turn["draftDocument"]["content"]
    for _kind, prompt in h.prompts:
        assert not _leaks(prompt, DIRECTORY_VALUES)

    # Any other revision leaves the advocate alone.
    h = Harness(monkeypatch, session=_ready_session(advocates_question_asked=True))
    h.advocate_reply = json.dumps({"decision": "none", "picks": [], "only_answer": False})
    turn = await _turn("Add a demand paragraph", advocateDirectory=ONE)
    assert "advocatesOnRecordSelected" not in turn
    assert "Leela Directoria" not in turn["draftDocument"]["content"]


async def test_revision_with_list_never_classifies(monkeypatch):
    h = Harness(monkeypatch, session=_ready_session())
    await _turn("Add the advocate name", advocatesOnRecord=[ENTRY_3])
    assert h.prompts_of("advocate_reply") == []


@pytest.mark.parametrize("reply,count,expected", [
    ("yes", 1, (["dir_fx_1"], "ok")),
    ("Yes, please include both advocates in the draft", 1, (["dir_fx_1"], "ok")),
    ("yes", 3, ([], "unclear")),  # which one? the question is asked again
    ("all", 3, (["dir_fx_1", "dir_fx_2", "dir_fx_3"], "ok")),
    ("no", 1, ([], "skip")),
    ("No, leave placeholders", 3, ([], "skip")),
    ("No. 2", 3, (["dir_fx_2"], "ok")),
])
def test_code_reader_fallback(reply, count, expected):
    directory = adv.context_from_request({"advocateDirectory": DIRECTORY[:count]}).directory
    assert adv.parse_advocate_answer(reply, directory) == expected


def test_through_line_is_the_connector():
    md = ("FILED BY:\n\nRAVI FICTIONAL  \nApplicant  \n<Through>  \n<Advocate Details>\n\n"
          "Counsel for the Applicant\n")
    out, _stats = adv.fill_markdown(md, _ctx(on_record=[ENTRY_3]))
    assert "<Through>" not in out
    assert "Applicant  \nThrough  \nKavya Sampleton  \nAdvocate" in out
    out, _stats = adv.fill_markdown(md, _ctx(on_record=[ENTRY_3], assisting=JUNIOR))
    assert "\nThrough Arjun Juniorly  \nKavya Sampleton" in out
    # Idempotent; an inline "Through: <Through>" still names the junior.
    assert adv.fill_markdown(out, _ctx(on_record=[ENTRY_3], assisting=JUNIOR))[0] == out
    inline, _s = adv.fill_markdown("Through: <Through>", _ctx(assisting=JUNIOR))
    assert inline == "Through: Arjun Juniorly"


def test_slot_instruction_wording():
    assert "<Through>" not in ADVOCATE_SLOT_LABELS_INSTRUCTION
    assert "never a placeholder" in ADVOCATE_SLOT_LABELS_INSTRUCTION
