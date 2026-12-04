"""SIM-230: AI review suggestions after every delivered draft.

Free checks are pure and tested directly; the AI layer runs against a fake
``gemini_client.generate`` (dispatched on ``task``); ``_render_and_attach``
and the chat handler run for real with the render, the export, the session
store and the socket stubbed. No model, Qdrant, GCS or backend is called.
Fictional data only.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from loguru import logger

from app.ai import usage as usage_mod
from app.ai.gemini_client import gemini_client
from app.ai.usage import begin_usage, record_usage, reset_usage
from app.core.config import settings
from app.langgraph import draft_review as R
from app.langgraph.drafting_agent import (
    DRAFTING_SESSION_CACHE_KIND,
    _check_totals,
    drafting_agent,
)
from app.prompts.drafting import DOC_CLASS_CORRESPONDENCE, DOC_CLASS_FILING
from app.socket.schemas import AIResponsePayload, DraftReview, UserMessageRequestPayload

WS = "ws_fictional_sim230"
OWNER = "user_fictional_owner"
CHAT = "chat_fictional_sim230"

CASE_SUMMARY = (
    "Fictional Widgets Pvt Ltd supplied 40 sample widgets to Imaginary Traders "
    "on 3 March 2026 against invoice FW-0001 for Rs 1,20,000, which remains unpaid."
)
CASE_FACTS = "Delivery challan DC-17 was signed by the buyer's store clerk on 4 March 2026."

NOTICE_MD = """# LEGAL NOTICE

To,
<Noticee Name>
<Noticee Address>

Dear Sir,

1. My client supplied fictional widgets to you under invoice FW-0001.

2. You are called upon to pay the outstanding amount within fifteen days.

Yours faithfully,

Advocate for the Sender

Place: Fictional City
Date: <Issuance Date>
"""

CLEAN_NOTICE_MD = """# LEGAL NOTICE

To,
Imaginary Traders

Dear Sir,

1. My client supplied fictional widgets to you under invoice FW-0001.

Yours faithfully,

Advocate for the Sender

Place: Fictional City
Date: 10 March 2026
"""


def _ai_item(n, *, category="legal_requisite", severity="medium", **extra):
    item = {
        "category": category,
        "severity": severity,
        "title": "Fictional gap number {}".format(n),
        "detail": "The draft does not address fictional point {}.".format(n),
        "applyInstruction": "Revise the draft to address fictional point {}.".format(n),
    }
    item.update(extra)
    return item


def _ai_json(items):
    return json.dumps({"suggestions": items})


class _Model:
    """Fake gemini_client.generate: the review call vs everything else."""

    def __init__(self):
        self.review_response = _ai_json([])
        self.review_calls = []
        self.other_calls = []
        self.review_cost = 0.0
        self.before_review = None  # optional coroutine factory

    async def generate(self, prompt="", *args, **kwargs):
        if kwargs.get("task") == "draft_review":
            self.review_calls.append({"prompt": prompt, **kwargs})
            if self.before_review is not None:
                await self.before_review()
            if self.review_cost:
                record_usage(100, 50, model="fictional-model", cost=self.review_cost)
            resp = self.review_response
            return resp() if callable(resp) else resp
        self.other_calls.append(kwargs.get("task"))
        return json.dumps({"action": "revise_draft",
                           "params": {"revision_instruction": "Add a demand."},
                           "assistant_message": "", "reasoning": "edit"})


@pytest.fixture
def model(monkeypatch):
    m = _Model()
    monkeypatch.setattr(gemini_client, "generate", m.generate)
    monkeypatch.setattr(settings, "draft_review_enabled", True)
    monkeypatch.setattr(settings, "draft_review_ai_enabled", True)
    monkeypatch.setattr(settings, "draft_review_timeout_seconds", 5.0)
    monkeypatch.setattr(settings, "draft_totals_fix", False)
    monkeypatch.setattr(settings, "draft_revisions_as_tracked_changes", False)
    return m


class _Agent:
    """Stubs for running the real _render_and_attach / handle_turn."""

    def __init__(self, monkeypatch, render_md=NOTICE_MD, tpl=None):
        self.render_md = render_md
        self.exports = 0
        self.export_gate = None  # awaited inside the export, if set
        self.session = {}
        self.saved = []

        async def _render(prompt="", *_a, **_kw):
            return self.render_md() if callable(self.render_md) else self.render_md

        async def _export(**_kw):
            self.exports += 1
            if self.export_gate is not None:
                await asyncio.wait_for(self.export_gate.wait(), timeout=2)
            return None

        async def _get_template(**_kw):
            return tpl

        async def _load(**_kw):
            return self.session

        async def _save(**kw):
            self.saved.append({"kind": DRAFTING_SESSION_CACHE_KIND,
                               "state": json.loads(json.dumps(kw.get("session_state")))})

        monkeypatch.setattr(gemini_client, "generate_longform", _render)
        monkeypatch.setattr(drafting_agent, "_export_draft_docx", _export)
        monkeypatch.setattr(drafting_agent, "get_template", _get_template)
        monkeypatch.setattr(drafting_agent, "_load_session_state", _load)
        monkeypatch.setattr(drafting_agent, "_save_session_state", _save)


def _state(**extra):
    state = {
        "draft_title": "Legal Notice for Recovery",
        "source": "blank",
        "draft_status": "ready",
        "current_draft_version": 2,
        "gathered_facts": {},
        "workspace_id": WS,
        "actionable_id": "draft_session_fictional",
        "user_id": OWNER,
        "last_draft_markdown": CLEAN_NOTICE_MD,
        "last_draft_document": {"title": "Legal Notice for Recovery", "format": "markdown",
                                "content": CLEAN_NOTICE_MD, "version": 2},
    }
    state.update(extra)
    return state


def _ctx(role="PETITIONER"):
    return {"role": role, "case_summary": CASE_SUMMARY, "case_facts_brief": CASE_FACTS,
            "applicable_laws_brief": "", "user_id": OWNER}


async def _render(state, *, mode="revision"):
    return await drafting_agent._render_and_attach(
        case_context=_ctx(), session_state=state, lawyer_instructions=None,
        mode_override=mode, revision_instruction="Tighten the demand.",
    )


def _by_category(items):
    return {i["category"]: i for i in items}


# ---------------------------------------------------------------- free checks


def test_placeholders_exclude_total_markers():
    md = "# NOTICE\n\nPay <Amount Due> to <Bank Name>.\n\n| A | B |\n| --- | --- |\n" \
         "| Total | **10** <check total: 12> |\n"
    items = _by_category(R.deterministic_findings(md))
    ph = items["placeholder"]
    assert ph["severity"] == "high"
    assert "<Amount Due>" in ph["detail"] and "<Bank Name>" in ph["detail"]
    assert "check total" not in ph["detail"].lower()
    assert ph["title"].startswith("2 ")
    assert "totals" in items


def test_residual_blank_forms():
    md = "# NOTICE\n\nName: {{client_name}}\n\nAccount: ________\n\nRef: XXXX-XXXX\n"
    ph = _by_category(R.deterministic_findings(md))["placeholder"]
    assert "{{…}}" in ph["detail"] and "____" in ph["detail"] and "XXXX" in ph["detail"]


def test_missing_required_field_merged():
    md = "# NOTICE\n\nThe dues of <Outstanding Amount> remain unpaid by <Noticee Name>.\n"
    variables = [{"id": "outstanding_amount", "label": "Outstanding Amount",
                  "question": "What amount is still unpaid under the invoice?",
                  "required": True}]
    items = _by_category(R.deterministic_findings(
        md, interactive_variables=variables, gathered_facts={},
        is_filled=drafting_agent._is_filled_value, structure_outline=["Notice"]))
    mf = items["missing_field"]
    assert mf["severity"] == "high"
    assert "What amount is still unpaid under the invoice?" in mf["applyInstruction"]
    # The label is reported once, under missing_field.
    assert "Outstanding Amount" not in items["placeholder"]["detail"]
    assert "<Noticee Name>" in items["placeholder"]["detail"]


def test_profile_filled_keys_suppress_missing_field():
    """SIM-237 AC-22: an advocate field the profile fill covered is not a gap."""
    md = "# NOTICE\n\nSigned by the fictional advocate. Dues of <Outstanding Amount>.\n"
    variables = [
        {"id": "advocate_name", "label": "Advocate Name", "question": "Who signs?",
         "required": True},
        {"id": "outstanding_amount", "label": "Outstanding Amount",
         "question": "What amount is unpaid?", "required": True},
    ]
    base = _by_category(R.deterministic_findings(
        md, interactive_variables=variables, gathered_facts={},
        is_filled=drafting_agent._is_filled_value))
    assert "Who signs?" in base["missing_field"]["applyInstruction"]
    items = _by_category(R.deterministic_findings(
        md, interactive_variables=variables, gathered_facts={},
        is_filled=drafting_agent._is_filled_value,
        profile_filled_keys={"advocate_name", "Advocate Name"}))
    mf = items["missing_field"]
    assert "Who signs?" not in mf["applyInstruction"]
    assert "What amount is unpaid?" in mf["applyInstruction"]


def test_optional_field_not_flagged():
    variables = [
        {"id": "reference_no", "label": "Reference No", "question": "Any reference?",
         "required": False},
        {"id": "sender_name", "label": "Sender Name", "question": "Who sends it?"},
    ]
    items = R.deterministic_findings(
        CLEAN_NOTICE_MD, interactive_variables=variables,
        gathered_facts={"sender_name": "Fictional Widgets Pvt Ltd"},
        is_filled=drafting_agent._is_filled_value)
    assert "missing_field" not in _by_category(items)


def test_missing_outline_section():
    md = ("# WRITTEN STATEMENT\n\n**Preliminary Objections**\n\nText.\n\n"
          "PARAWISE REPLY\n\nText.\n\n## Prayer\n\nText.\n")
    outline = ["Preliminary Objections", "Parawise Reply", "Prayer", "Verification"]
    items = _by_category(R.deterministic_findings(md, structure_outline=outline))
    ms = items["missing_section"]
    assert "Verification" in ms["detail"]
    for present in ("Preliminary Objections", "Parawise Reply", "Prayer"):
        assert present not in ms["detail"]
    assert ms["title"].startswith("1 ")


COURT_MD = """# IN THE COURT OF THE CIVIL JUDGE, FICTIONAL CITY

## PLAINT UNDER ORDER VII RULE 1 CPC

1. The plaintiff supplied fictional widgets (Annexure P-1).

Advocate for the Plaintiff

Place: Fictional City
Date: 10 March 2026
"""


def test_standard_parts_court_filing():
    items = _by_category(R.deterministic_findings(COURT_MD, draft_title="Plaint for Recovery"))
    sp = items["standard_part"]
    assert "prayer" in sp["detail"] and "verification" in sp["detail"]
    assert "annexure index" in sp["detail"]  # the draft mentions an annexure


def test_standard_parts_skipped_with_outline():
    items = R.deterministic_findings(
        COURT_MD, draft_title="Plaint for Recovery",
        structure_outline=["In the court of the civil judge", "Plaint under order vii rule 1 cpc"])
    assert "standard_part" not in _by_category(items)


def test_standard_parts_by_family():
    notice = "# LEGAL NOTICE\n\nDear Sir,\n\n1. Pay the dues.\n\nYours faithfully,\n\nAdvocate\n"
    n_items = _by_category(R.deterministic_findings(notice, draft_title="Legal Notice"))
    detail = n_items["standard_part"]["detail"]
    assert "date/place" in detail
    assert "prayer" not in detail and "verification" not in detail

    affidavit = ("# AFFIDAVIT\n\nI, the deponent, state as follows.\n\n1. Facts.\n\n"
                 "DEPONENT\n\nPlace: Fictional City\nDate: 10 March 2026\n")
    a_items = _by_category(R.deterministic_findings(affidavit, draft_title="Affidavit in Support"))
    assert "verification" in a_items["standard_part"]["detail"]


def test_citation_scope():
    stray = ["Section 1 of the Fictional Act", "Section 2 of the Fictional Act",
             "Section 3 of the Fictional Act", "Section 4 of the Fictional Act"]
    corr = R.deterministic_findings(CLEAN_NOTICE_MD, document_class=DOC_CLASS_CORRESPONDENCE,
                                    unsupported_citations=stray, citation_budget=3)
    filing = R.deterministic_findings(CLEAN_NOTICE_MD, document_class=DOC_CLASS_FILING,
                                      unsupported_citations=stray, citation_budget=3)
    within = R.deterministic_findings(CLEAN_NOTICE_MD, document_class=DOC_CLASS_CORRESPONDENCE,
                                      unsupported_citations=stray[:3], citation_budget=3)
    assert _by_category(corr)["citation"]["severity"] == "low"
    assert "citation" not in _by_category(filing)
    assert "citation" not in _by_category(within)


TABLE_MD = ("# STATEMENT OF ACCOUNT\n\n| Item | Amount |\n| --- | --- |\n| Principal | 1,000 |\n"
            "| Interest | 200 |\n| Total | 1,500 |\n")


def test_totals_items(monkeypatch):
    monkeypatch.setattr(settings, "draft_totals_fix", False)
    flagged = _check_totals(TABLE_MD)
    assert "<check total:" in flagged
    assert "totals" in _by_category(R.deterministic_findings(flagged))
    monkeypatch.setattr(settings, "draft_totals_fix", True)
    fixed = _check_totals(TABLE_MD)
    assert "<check total:" not in fixed
    assert "totals" not in _by_category(R.deterministic_findings(fixed))


# ---------------------------------------------------------------- AI layer


async def _review(md=NOTICE_MD, **kw):
    args = dict(markdown=md, version=3, role="PETITIONER", draft_title="Legal Notice",
                case_summary=CASE_SUMMARY, case_facts_brief=CASE_FACTS)
    args.update(kw)
    return await R.review_draft(**args)


async def test_ai_items_merged_and_ordered(model):
    model.review_response = _ai_json(
        [_ai_item(1, severity="high"), _ai_item(2, severity="low"), _ai_item(3),
         _ai_item(4, category="consistency"), _ai_item(5, category="formatting", severity="low")])
    review = await _review()
    assert review["status"] == "complete"
    ai = [s for s in review["suggestions"] if s["source"] == "ai"]
    assert len(ai) == 5
    rank = {"high": 0, "medium": 1, "low": 2}
    keys = [(rank[s["severity"]], 0 if s["source"] == "check" else 1)
            for s in review["suggestions"]]
    assert keys == sorted(keys)
    DraftReview(**review)


async def test_ungrounded_fact_dropped(model):
    model.review_response = _ai_json([
        _ai_item(1, category="missing_fact", evidence="a cheque of Rs 9,99,999 bounced"),
        _ai_item(2, category="missing_fact"),  # no evidence at all
        _ai_item(3, category="missing_fact", evidence="Delivery challan DC-17 was signed"),
    ])
    items, status, dropped = await R.ai_review(
        markdown=CLEAN_NOTICE_MD, findings=[], role="PETITIONER", draft_title="Legal Notice",
        document_type="", template_tone="", filing_context="", guardrail_level="",
        case_summary=CASE_SUMMARY, case_facts_brief=CASE_FACTS, applicable_laws_brief="",
        draft_language=None, timeout_seconds=5)
    assert status == "ok" and dropped == 2
    assert [i["title"] for i in items] == ["Fictional gap number 3"]
    assert "evidence" not in items[0]


async def test_ai_dedupe_and_validation(model):
    model.review_response = _ai_json([
        _ai_item(1, category="placeholder", severity="high"),  # repeats a free check
        _ai_item(2, category="weather"),                       # unknown category
        _ai_item(3, severity="urgent"),                        # unknown severity
        _ai_item(4, title="x" * 200),                          # over the length cap
        _ai_item(5),
        _ai_item(5),                                           # same title again
    ])
    review = await _review()
    ai = [s for s in review["suggestions"] if s["source"] == "ai"]
    assert [s["title"] for s in ai] == ["Fictional gap number 5"]
    assert {s["category"] for s in review["suggestions"] if s["source"] == "check"} >= {
        "placeholder"}


async def test_ai_cap(model):
    model.review_response = _ai_json([_ai_item(n) for n in range(12)])
    review = await _review(md=CLEAN_NOTICE_MD)
    assert len([s for s in review["suggestions"] if s["source"] == "ai"]) == R.MAX_AI_ITEMS


def test_score_and_ids():
    findings = [{"category": "placeholder", "severity": "high", "title": "a", "detail": "a",
                 "applyInstruction": "a", "source": "check"}]
    ai_items = [
        {"category": "consistency", "severity": "medium", "title": "b", "detail": "b",
         "applyInstruction": "b", "source": "ai"},
        {"category": "formatting", "severity": "low", "title": "c", "detail": "c",
         "applyInstruction": "c", "source": "ai"},
    ]
    review = R.build_review(version=7, findings=findings, ai_items=ai_items, ai_status="ok")
    assert review["score"] == 100 - 15 - 7 - 3
    assert [s["id"] for s in review["suggestions"]] == ["r7-1", "r7-2", "r7-3"]
    assert all("evidence" not in s for s in review["suggestions"])
    assert R.build_review(version=1, findings=[], ai_items=[], ai_status="ok")["score"] == 100
    many = findings * 8
    floor = R.build_review(version=1, findings=many, ai_items=[], ai_status="timeout")
    assert floor["score"] == 0 and floor["status"] == "partial"


async def test_prompt_role_and_framing(model):
    await _review(role="RESPONDENT")
    prompt = model.review_calls[0]["prompt"]
    assert "RESPONDENT" in prompt
    assert "BNS/BNSS/BSA" in prompt and "CPC" in prompt
    assert "unfilled placeholder" in prompt  # free-check findings are listed
    assert "Imaginary Traders" in prompt  # the case brief, not the users
    for user_data in ("askedBy", "participant", OWNER, "Nina Fictional"):
        assert user_data not in prompt
    assert "IPC" in R.DRAFT_REVIEW_INSTRUCTION and "superseded" in R.DRAFT_REVIEW_INSTRUCTION


async def test_single_routed_call(model):
    await _review()
    assert len(model.review_calls) == 1
    call = model.review_calls[0]
    assert call["task"] == "draft_review"
    assert call["response_mime_type"] == "application/json"
    assert isinstance(call.get("response_schema"), dict)


async def test_timeout_falls_back(model, monkeypatch):
    monkeypatch.setattr(settings, "draft_review_timeout_seconds", 0.2)

    async def _slow():
        await asyncio.sleep(5)

    model.before_review = _slow
    loop = asyncio.get_running_loop()
    started = loop.time()
    review = await _review()
    assert loop.time() - started < 2.0
    assert review["status"] == "partial"
    assert review["suggestions"] and all(s["source"] == "check" for s in review["suggestions"])


async def test_blocked_is_final(model):
    model.review_response = ""
    findings = R.deterministic_findings(NOTICE_MD)
    items, status, _ = await R.ai_review(
        markdown=NOTICE_MD, findings=findings, role="PETITIONER", draft_title="Legal Notice",
        document_type="", template_tone="", filing_context="", guardrail_level="",
        case_summary=CASE_SUMMARY, case_facts_brief=CASE_FACTS, applicable_laws_brief="",
        draft_language=None, timeout_seconds=5)
    assert status == "blocked" and items == []
    assert len(model.review_calls) == 1
    review = await _review()
    assert review["status"] == "partial"


@pytest.mark.parametrize("raw", ["not json at all", json.dumps({"suggestions": "none"}),
                                 json.dumps(42)])
async def test_invalid_json_falls_back(model, raw):
    model.review_response = raw
    findings = R.deterministic_findings(NOTICE_MD)
    _, status, _ = await R.ai_review(
        markdown=NOTICE_MD, findings=findings, role="PETITIONER", draft_title="Legal Notice",
        document_type="", template_tone="", filing_context="", guardrail_level="",
        case_summary=CASE_SUMMARY, case_facts_brief=CASE_FACTS, applicable_laws_brief="",
        draft_language=None, timeout_seconds=5)
    assert status == "invalid"
    assert (await _review())["status"] == "partial"


async def test_error_sentinel_falls_back(model):
    model.review_response = "Error generating response: 429 fictional quota"
    review = await _review()
    assert review["status"] == "partial"
    assert all(s["source"] == "check" for s in review["suggestions"])


async def test_cancelled_error_propagates(model):
    lines = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="WARNING")
    started = asyncio.Event()

    async def _hang():
        started.set()
        await asyncio.sleep(30)

    model.before_review = _hang
    try:
        task = asyncio.ensure_future(_review())
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        logger.remove(sink)
    assert any("draft_review cancelled" in line for line in lines)


async def test_ai_layer_off(model, monkeypatch):
    monkeypatch.setattr(settings, "draft_review_ai_enabled", False)
    review = await _review()
    assert model.review_calls == []
    assert review["status"] == "partial"
    assert review["suggestions"] and all(s["source"] == "check" for s in review["suggestions"])


async def test_non_english_partial(model):
    md = NOTICE_MD + "\n<check total: 1,000>\n"
    review = await _review(md=md, draft_language="Hindi", structure_outline=["Missing Bit"],
                           interactive_variables=[{"id": "x", "label": "X Field"}])
    assert model.review_calls == []
    assert review["status"] == "partial"
    assert {s["category"] for s in review["suggestions"]} == {"placeholder", "totals"}


async def test_oversize_skips_ai(model):
    md = NOTICE_MD + ("\n\nFictional paragraph." * 7000)
    assert len(md) > R.DRAFT_REVIEW_MAX_DRAFT_CHARS
    review = await _review(md=md)
    assert model.review_calls == []
    assert review["status"] == "partial"


# ---------------------------------------------------------------- the agent


async def test_render_stores_review(model, monkeypatch):
    agent = _Agent(monkeypatch)
    gate = asyncio.Event()
    agent.export_gate = gate  # the export waits until the review has started

    async def _release():
        gate.set()

    model.before_review = _release
    model.review_response = _ai_json([_ai_item(1)])
    state = await _render(_state())
    review = state["last_draft_review"]
    assert state["current_draft_version"] == 3
    assert review["version"] == 3 and review["status"] == "complete"
    assert agent.exports == 1 and len(model.review_calls) == 1


async def test_failed_render_no_review(model, monkeypatch):
    agent = _Agent(monkeypatch, render_md="")
    state = await _render(_state())
    assert "last_draft_review" not in state and model.review_calls == [] and agent.exports == 0

    async def _boom(*_a, **_kw):
        raise RuntimeError("fictional render failure")

    monkeypatch.setattr(gemini_client, "generate_longform", _boom)
    state = await _render(_state())
    assert "last_draft_review" not in state and model.review_calls == []


async def test_feature_off(model, monkeypatch):
    monkeypatch.setattr(settings, "draft_review_enabled", False)
    agent = _Agent(monkeypatch)
    agent.session.update(_state())
    turn = await drafting_agent.handle_turn(
        user_message="Add a demand paragraph.", case_context=_ctx(),
        request_fields={"actionableId": "draft_session_fictional", "workspaceId": WS,
                        "userId": OWNER},
        conversation_history=[])
    assert turn["draftDocument"] and turn["draftReview"] is None
    assert model.review_calls == []
    assert "last_draft_review" not in agent.session


async def _turn(message):
    return await drafting_agent.handle_turn(
        user_message=message, case_context=_ctx(),
        request_fields={"actionableId": "draft_session_fictional", "workspaceId": WS,
                        "userId": OWNER},
        conversation_history=[])


async def test_review_echoed_with_same_version(model, monkeypatch):
    agent = _Agent(monkeypatch)
    agent.session.update(_state())
    first = await _turn("Add a demand paragraph.")
    assert first["draftReview"]["version"] == first["draftDocument"]["version"] == 3

    # A later turn that shows the same version shows the same review.
    async def _chat_router(prompt="", *_a, **kw):
        return json.dumps({"action": "chat_reply", "params": {},
                           "assistant_message": "The notice gives fifteen days.",
                           "reasoning": "question"})

    monkeypatch.setattr(gemini_client, "generate", _chat_router)
    later = await _turn("How many days does the notice give?")
    assert later["draftDocument"]["version"] == 3 and not later["isDraft"]
    assert later["draftReview"] == first["draftReview"]
    # And a review for another version is never attached.
    agent.session["last_draft_review"] = dict(first["draftReview"], version=99)
    again = await _turn("How many days does the notice give?")
    assert again.get("draftReview") is None


async def test_translate_and_finalize_clear_review(model, monkeypatch):
    agent = _Agent(monkeypatch)
    agent.session.update(_state())
    first = await _turn("Add a demand paragraph.")
    assert agent.session.get("last_draft_review")

    finalized = await _turn("finalize the draft")
    assert finalized["draftDocument"]["version"] == first["draftDocument"]["version"] + 1
    assert finalized["draftReview"] is None
    assert "last_draft_review" not in agent.session

    await _turn("Add a demand paragraph.")  # a new review for the next version
    assert agent.session.get("last_draft_review")

    async def _translate_router(prompt="", *_a, **kw):
        if kw.get("task") == "draft_review":
            return _ai_json([])
        return json.dumps({"action": "translate_draft", "params": {"target_language": "Hindi"},
                           "assistant_message": "", "reasoning": "translate"})

    monkeypatch.setattr(gemini_client, "generate", _translate_router)
    translated = await _turn("Translate the draft into Hindi.")
    assert translated["isDraft"] and translated["draftDocument"].get("language") == "Hindi"
    assert translated["draftReview"] is None
    assert "last_draft_review" not in agent.session


async def test_review_lives_in_drafting_session(model, monkeypatch):
    agent = _Agent(monkeypatch)
    agent.session.update(_state())
    await _turn("Add a demand paragraph.")
    saved = agent.saved[-1]
    assert saved["kind"] == "drafting_session"
    assert saved["state"]["last_draft_review"]["version"] == 3


async def test_single_summary_log_line(model, monkeypatch):
    _Agent(monkeypatch)
    model.review_response = _ai_json([_ai_item(1, category="missing_fact",
                                               evidence="Delivery challan DC-17 was signed")])
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="DEBUG")
    try:
        await _render(_state())
    finally:
        logger.remove(sink)
    review_lines = [r["message"] for r in records
                    if r["message"].startswith("draft_review suggestions=")]
    assert len(review_lines) == 1
    assert "status=complete" in review_lines[0] and "ai_status=ok" in review_lines[0]
    ours = [r["message"] for r in records if r["name"] == "app.langgraph.draft_review"]
    for secret in ("Imaginary Traders", "DC-17", "Fictional gap", "Noticee Name",
                   "fictional point", "Revise the draft"):
        assert all(secret not in line for line in ours)


# ---------------------------------------------------------------- the handler


@pytest.fixture
def handler(model, monkeypatch):
    from app.socket.events import event_handler as H

    emits = []

    class _FakeSocket:
        # Must return True: SocketClient.emit reports DELIVERY.
        async def emit(self, event, payload):
            emits.append((event, payload))
            return True

        async def emit_ai_response(self, payload):
            emits.append(("ai_response", payload))
            return True

    async def _no_chips(**_kw):
        return []

    async def _no_role(**_kw):
        return None

    previous = H.__dict__.get("_fenced_socket_client")
    H._socket_client = _FakeSocket()
    monkeypatch.setattr(H, "_generate_drafting_chips", _no_chips)
    monkeypatch.setattr(H, "_restore_workspace_role", _no_role)
    usage_mod._ledger.clear()
    yield H, emits
    H.__dict__["_fenced_socket_client"] = previous
    H._pending_ai_responses.pop(CHAT, None)
    usage_mod._ledger.clear()


def _payload(content="Add a demand paragraph."):
    return UserMessageRequestPayload(
        content=content, chatType="DRAFTING_ASSISTANT", workspaceId=WS, userId=OWNER,
        chatId=CHAT, timestamp="2026-11-30T10:00:00Z", actionableId="draft_session_fictional")


async def _handle(H, emits, *, mutations_allowed=True):
    await H._handle_drafting_assistant_message(
        payload=_payload(), workspace_id=WS, user_id=OWNER, chat_id=CHAT,
        mutations_allowed=mutations_allowed)
    return [p for e, p in emits if e == "ai_response"][-1]


async def test_editor_gets_apply_instruction(handler, model, monkeypatch):
    H, emits = handler
    agent = _Agent(monkeypatch)
    agent.session.update(_state())
    model.review_response = _ai_json([_ai_item(1)])
    resp = await _handle(H, emits, mutations_allowed=True)
    review = resp["draftReview"]
    assert review["suggestions"]
    assert all(s.get("applyInstruction") for s in review["suggestions"])
    AIResponsePayload(**resp)

    # A view collaborator gets the same review without the actions; the
    # stored review keeps them.
    agent.session.update(_state())
    resp = await _handle(H, emits, mutations_allowed=False)
    assert resp["draftReview"]["suggestions"]
    assert all("applyInstruction" not in s for s in resp["draftReview"]["suggestions"])
    assert all(s.get("applyInstruction")
               for s in agent.session["last_draft_review"]["suggestions"])
    stored = agent.session["last_draft_review"]
    assert R.strip_apply_instructions(stored) is not stored


async def test_stop_does_not_cancel_chat_review(handler, model, monkeypatch):
    from app.socket.handlers.run_control import CANCELLABLE_RUN_EVENTS

    assert "user_message_request" not in CANCELLABLE_RUN_EVENTS
    H, emits = handler
    agent = _Agent(monkeypatch)
    agent.session.update(_state())

    async def _stop_arrives():
        # A stop for the workspace lands while the review is running.
        H._run_epochs[WS] = H._run_epochs.get(WS, 0) + 1

    model.before_review = _stop_arrives
    try:
        resp = await _handle(H, emits)
    finally:
        H._run_epochs.pop(WS, None)
    assert resp["draftReview"]["version"] == resp["draftDocument"]["version"]


async def test_review_cost_in_turn_metadata(handler, model, monkeypatch):
    H, emits = handler
    agent = _Agent(monkeypatch)
    agent.session.update(_state())
    model.review_cost = 0.05
    token, _scope = begin_usage()
    try:
        with logger.contextualize(workspace_id=WS):
            resp = await _handle(H, emits)
    finally:
        reset_usage(token)
    assert resp["metadata"]["price"] == pytest.approx(0.05)
    # Reported once: nothing is left for the next emit to report again.
    left = usage_mod.pending_workspace_usage(WS)
    assert left is None or usage_mod.llm_price(left)["price"] == 0


# ---------------------------------------------------------------- SIM-234


FX_URL = "https://storage.example.invalid/drafts/ws_fictional/fx.docx"


class _HookExport:
    """An export that renders the real .docx, runs the SIM-234 hook on it
    and "uploads" (records) the result."""

    def __init__(self, url=FX_URL):
        self.url = url
        self.hooked = []
        self.uploaded = []

    async def __call__(self, **kw):
        from app.processing.docx_generator import render_markdown_to_docx

        hook = kw.get("finalize_docx")
        self.hooked.append(hook is not None)
        data = render_markdown_to_docx(kw["markdown"], template_docx_bytes=None,
                                       title="Fictional Notice")
        if hook is not None:
            data = await hook(data)
        self.uploaded.append(data)
        return self.url


@pytest.fixture
def comments_on(monkeypatch):
    monkeypatch.setattr(settings, "draft_review_docx_comments_enabled", True)


def _ai_comments(data):
    from app.processing.docx_review_state import scan_review_state

    return scan_review_state(data).ai_comments


def _no_anchor_anywhere(obj):
    return "anchor" not in json.dumps(obj)


def test_anchor_validated_item_kept():  # AC-30
    kept, dropped = R.validate_ai_items(
        [_ai_item(1, anchor="called upon to pay the outstanding amount"),
         _ai_item(2, anchor="a phrase that is not in the draft at all")],
        findings=[], case_summary=CASE_SUMMARY, case_facts_brief=CASE_FACTS,
        draft_markdown=NOTICE_MD)
    assert dropped == 0 and len(kept) == 2
    assert kept[0]["anchor"] == "called upon to pay the outstanding amount"
    assert "anchor" not in kept[1]
    too_long = R.validate_ai_items(
        [_ai_item(3, anchor="x" * (R.ANCHOR_MAX + 1))], findings=[],
        case_summary="", case_facts_brief="", draft_markdown="x" * 500)[0]
    assert too_long and "anchor" not in too_long[0]


def test_prompt_and_schema_ask_for_anchor():
    from app.prompts.drafting import DRAFT_REVIEW_INSTRUCTION, build_draft_review_prompt

    item_props = R.DRAFT_REVIEW_RESPONSE_SCHEMA["properties"]["suggestions"]["items"]["properties"]
    assert "anchor" in item_props
    assert "anchor" in DRAFT_REVIEW_INSTRUCTION
    assert "anchor" in build_draft_review_prompt(draft_markdown="x", role="PETITIONER")


async def test_anchors_never_stored_or_emitted(handler, model, monkeypatch, comments_on):  # AC-31
    H, emits = handler
    agent = _Agent(monkeypatch)
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", _HookExport())
    agent.session.update(_state())
    model.review_response = _ai_json([_ai_item(1, anchor="called upon to pay")])
    resp = await _handle(H, emits)
    assert resp["draftReview"]["suggestions"]
    assert _no_anchor_anywhere(resp) and _no_anchor_anywhere(agent.session["last_draft_review"])
    assert all(_no_anchor_anywhere(s["state"]) for s in agent.saved)
    AIResponsePayload(**resp)
    # Flag off: still never stored or emitted.
    monkeypatch.setattr(settings, "draft_review_docx_comments_enabled", False)
    agent.session.update(_state())
    resp = await _handle(H, emits)
    assert _no_anchor_anywhere(resp) and _no_anchor_anywhere(agent.session["last_draft_review"])


async def test_in_document_only_when_placed(model, monkeypatch, comments_on):  # AC-33
    import app.langgraph.drafting_agent as agent_module
    from app.processing import docx_review_comments as C

    _Agent(monkeypatch)
    export = _HookExport()
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", export)
    state = await _render(_state())
    assert state["last_draft_review"]["inDocument"] is True
    assert export.hooked == [True] and _ai_comments(export.uploaded[-1]) >= 1

    # The upload fails: no downloadUrl, so no inDocument.
    export.url = None
    state = await _render(_state())
    assert "inDocument" not in state["last_draft_review"]

    # The self-check fails: the original bytes ship, no inDocument.
    export.url = FX_URL
    monkeypatch.setattr(agent_module, "_annotate_with_review",
                        lambda d, r, a: C.CommentResult(d, False, C.REASON_VERIFY))
    state = await _render(_state())
    assert "inDocument" not in state["last_draft_review"]
    assert _ai_comments(export.uploaded[-1]) == 0


async def test_in_document_nothing_placed(model, monkeypatch, comments_on):  # AC-33 (3rd case)
    _Agent(monkeypatch, render_md=CLEAN_NOTICE_MD)
    export = _HookExport()
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", export)
    state = await _render(_state())
    review = state["last_draft_review"]
    assert review["suggestions"] == []
    assert "inDocument" not in review and _ai_comments(export.uploaded[-1]) == 0


async def test_in_document_echo_and_view(model, monkeypatch, comments_on):  # AC-34
    agent = _Agent(monkeypatch)
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", _HookExport())
    agent.session.update(_state())
    first = await _turn("Add a demand paragraph.")
    assert first["draftReview"]["inDocument"] is True

    async def _chat_router(prompt="", *_a, **kw):
        return json.dumps({"action": "chat_reply", "params": {},
                           "assistant_message": "Fifteen days.", "reasoning": "question"})

    monkeypatch.setattr(gemini_client, "generate", _chat_router)
    later = await _turn("How many days does the notice give?")
    assert later["draftReview"]["inDocument"] is True
    viewer = R.strip_apply_instructions(later["draftReview"])
    assert viewer["inDocument"] is True
    DraftReview(**viewer)


async def test_no_review_no_comments(model, monkeypatch, comments_on):  # AC-50
    async def _none(**_kw):
        return None

    monkeypatch.setattr(R, "review_draft", _none)
    _Agent(monkeypatch)
    export = _HookExport()
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", export)
    records = []
    sink = logger.add(lambda m: records.append(m.record["message"]), level="DEBUG")
    try:
        state = await _render(_state())
    finally:
        logger.remove(sink)
    assert "last_draft_review" not in state
    assert _ai_comments(export.uploaded[-1]) == 0
    lines = [m for m in records if m.startswith("draft_review_comments outcome=")]
    assert len(lines) == 1 and "outcome=skipped" in lines[0] and "in_document=no" in lines[0]


async def test_hook_on_tracked_fallback(model, monkeypatch, comments_on):  # AC-51
    import app.langgraph.drafting_agent as agent_module
    import app.processing.docx_track_changes as track_module
    from app.processing.docx_generator import render_markdown_to_docx
    from app.storage import draft_files

    _Agent(monkeypatch)
    export = _HookExport()
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", export)
    monkeypatch.setattr(settings, "draft_revisions_as_tracked_changes", True)
    base = render_markdown_to_docx(CLEAN_NOTICE_MD, template_docx_bytes=None, title="x")
    monkeypatch.setattr(track_module, "build_tracked_revision",
                        lambda *a, **k: track_module.TrackedResult(base, "ok"))
    monkeypatch.setattr(draft_files, "draft_bucket", lambda: "bucket-fictional")

    def _upload_fails(_ws, _data):
        raise RuntimeError("fictional upload failure")

    monkeypatch.setattr(draft_files, "upload_draft_docx", _upload_fails)
    calls = []
    real = agent_module._annotate_with_review

    def _counting(d, r, a):
        calls.append(1)
        return real(d, r, a)

    monkeypatch.setattr(agent_module, "_annotate_with_review", _counting)
    token = agent_module._TURN_REVISION_BASE.set((base, CLEAN_NOTICE_MD))
    try:
        state = await _render(_state())
    finally:
        agent_module._TURN_REVISION_BASE.reset(token)
    assert len(model.review_calls) == 1  # the review ran, and was awaited, once
    assert len(calls) == 2  # tracked bytes, then the clean bytes actually uploaded
    assert export.hooked == [True] and _ai_comments(export.uploaded[-1]) >= 1
    assert state["last_draft_review"]["inDocument"] is True
    assert state["last_draft_document"]["downloadUrl"] == FX_URL


async def test_no_comments_without_review_paths(model, monkeypatch, comments_on):  # AC-53
    import inspect

    from app.langgraph.drafting_agent import DraftingAgent

    agent = _Agent(monkeypatch)
    export = _HookExport()
    monkeypatch.setattr(drafting_agent, "_export_draft_docx", export)
    agent.session.update(_state())
    await _turn("Add a demand paragraph.")
    assert export.hooked == [True]

    finalized = await _turn("finalize the draft")
    assert finalized["draftReview"] is None and export.hooked[-1] is False
    assert _ai_comments(export.uploaded[-1]) == 0

    async def _translate_router(prompt="", *_a, **kw):
        if kw.get("task") == "draft_review":
            return _ai_json([])
        return json.dumps({"action": "translate_draft", "params": {"target_language": "Hindi"},
                           "assistant_message": "", "reasoning": "translate"})

    monkeypatch.setattr(gemini_client, "generate", _translate_router)
    translated = await _turn("Translate the draft into Hindi.")
    assert translated["draftReview"] is None and export.hooked[-1] is False
    assert _ai_comments(export.uploaded[-1]) == 0
    # The draft_file_build_request rebuild has no review and no hook.
    assert "finalize_docx" not in inspect.getsource(DraftingAgent.build_docx_from_text)


# ---------------------------------------------------------------- SIM-239


def test_add_findings():  # AC-24
    review = R.build_review(
        version=5,
        findings=[R._item("placeholder", "high", "1 unfilled placeholder(s) in the draft",
                          "These blanks are still in the draft: <Noticee Name>.", "Fill them.")],
        ai_items=[_ai_item(1, severity="medium", anchor="called upon to pay", source="ai"),
                  _ai_item(2, severity="low", source="ai")],
        ai_status=R.AI_STATUS_TIMEOUT,
    )
    review["inDocument"] = True
    before = review["score"]
    finding = {"category": "unsourced_fact", "severity": "medium",
               "title": "1 date not found in the case documents",
               "detail": "Counts only.", "applyInstruction": "Ask me.", "source": "check"}
    merged = R.add_findings(review, [finding])
    assert [s["id"] for s in merged["suggestions"]] == ["r5-1", "r5-2", "r5-3", "r5-4"]
    assert [(s["severity"], s["source"]) for s in merged["suggestions"]] == [
        ("high", "check"), ("medium", "check"), ("medium", "ai"), ("low", "ai")]
    assert merged["suggestions"][1]["category"] == "unsourced_fact"
    assert merged["score"] == before - 7
    assert merged["status"] == review["status"] == "partial"
    assert merged["inDocument"] is True and merged["version"] == 5
    # The internal anchor rides along with its item, under its new id.
    assert R.pop_comment_anchors(merged) == {"r5-3": "called upon to pay"}
    DraftReview(**merged)
    assert R.add_findings(review, []) is review and R.add_findings(None, [finding]) is None


def test_heading_of_matches_draft_headings():
    md = "# LEGAL NOTICE\n**Facts**\nPRAYER\n| A | B |\nplain text line\n"
    assert R.draft_headings(md) == ["LEGAL NOTICE", "Facts", "PRAYER"]
    assert R.heading_of("| TOTAL | 5 |") is None and R.heading_of("plain text") is None


# ---------------------------------------------------------------- SIM-238

CITE_MD = """# WRITTEN SUBMISSIONS

1. As held in Fictitia Traders v. Imaginaria Logistics, (2031) 4 SCC 999, the duty applies.

2. The claim lies under Section 999 of the Negotiable Instruments Act, 1881.

Advocate for the Petitioner

Place: Fictional City
Date: 10 March 2026
"""


def _citation_item(text, severity="high"):
    item = R._item("citation", severity, "Citation not found: {}".format(text),
                   "Indian Kanoon returned no judgment carrying the citation {}.".format(text),
                   "Ask me for the correct citation of the judgment cited as {}.".format(text))
    item["anchor"] = text
    return item


class _CaptureLog:
    def __init__(self, level="DEBUG"):
        self.level = level
        self.messages = []

    def __enter__(self):
        self._id = logger.add(lambda m: self.messages.append(m.record["message"]),
                              level=self.level)
        return self

    def __exit__(self, *a):
        logger.remove(self._id)


@pytest.fixture
def cite_check(monkeypatch):
    """A fake citation check: records its timing, returns ``items``."""
    from app.langgraph import draft_citation_check as C

    state = {"items": [_citation_item("(2031) 4 SCC 999")], "delay": 0.0, "calls": [],
             "raise": None}

    async def _fake(markdown, *, timeout_seconds, draft_language=None, model_extract=None):
        loop = asyncio.get_running_loop()
        state["calls"].append({"start": loop.time(), "timeout": timeout_seconds,
                               "language": draft_language})
        if state["raise"] is not None:
            raise state["raise"]
        if state["delay"]:
            await asyncio.sleep(state["delay"])
        state["calls"][-1]["end"] = loop.time()
        return C.CitationCheckResult(items=[dict(i) for i in state["items"]])

    monkeypatch.setattr(C, "check_draft_citations", _fake)
    monkeypatch.setattr(settings, "draft_citation_check_enabled", True)
    monkeypatch.setattr(settings, "draft_citation_check_timeout_seconds", 3.0)
    return state


async def test_citation_check_runs_alongside_ai(model, cite_check):  # AC-31
    loop = asyncio.get_running_loop()
    ai = {}

    async def _ai_sleeps():
        ai["start"] = loop.time()
        await asyncio.sleep(0.2)
        ai["end"] = loop.time()

    model.before_review = _ai_sleeps
    cite_check["delay"] = 0.2
    started = loop.time()
    review = await _review(md=CITE_MD)
    took = loop.time() - started
    cite = cite_check["calls"][0]
    assert cite["start"] < ai["end"] and ai["start"] < cite["end"]
    assert took < 0.35
    citation = [s for s in review["suggestions"] if s["category"] == "citation"]
    assert len(citation) == 1 and citation[0]["source"] == "check"
    assert citation[0]["severity"] == "high"
    assert review["score"] == R.review_score(review["suggestions"])
    assert review["status"] == "complete"
    assert cite["timeout"] == 3.0
    R.pop_comment_anchors(review)
    DraftReview(**review)


async def test_citation_check_off_by_default(model, monkeypatch):  # AC-32
    from app.core.config import Settings
    from app.search import case_law_finder as CLF

    assert Settings.model_fields["draft_citation_check_enabled"].default is False
    assert Settings.model_fields["draft_citation_model_extract_enabled"].default is False
    monkeypatch.setattr(settings, "draft_citation_check_enabled", False)
    calls = []

    async def _no_http(*a, **k):
        calls.append(True)
        return [], True, 200

    monkeypatch.setattr(CLF, "search_indiankanoon_with_status", _no_http)
    monkeypatch.setattr(CLF, "fetch_judgment_text_with_status", _no_http)
    with _CaptureLog() as rec:
        review = await _review(md=CITE_MD)
    assert calls == []
    assert not [m for m in rec.messages if m.startswith("draft_citation_check")]
    assert all(s["category"] != "citation" for s in review["suggestions"])


async def test_citation_check_without_ai_layer(model, cite_check, monkeypatch):  # AC-33
    monkeypatch.setattr(settings, "draft_review_ai_enabled", False)
    review = await _review(md=CITE_MD)
    assert model.review_calls == []
    assert [s["category"] for s in review["suggestions"]].count("citation") == 1
    assert review["status"] == "partial"


async def test_citation_check_skipped_non_english(model, monkeypatch):  # AC-34
    from app.langgraph import draft_citation_check as C
    from app.search import case_law_finder as CLF

    C.reset_state()
    monkeypatch.setattr(settings, "draft_citation_check_enabled", True)
    calls = []

    async def _no_http(*a, **k):
        calls.append(True)
        return [], True, 200

    monkeypatch.setattr(CLF, "search_indiankanoon_with_status", _no_http)
    monkeypatch.setattr(CLF, "fetch_judgment_text_with_status", _no_http)
    with _CaptureLog() as rec:
        review = await _review(md=CITE_MD, draft_language="Hindi")
    assert calls == []
    lines = [m for m in rec.messages if m.startswith("draft_citation_check ")]
    assert len(lines) == 1 and "skipped=language" in lines[0]
    assert all(s["category"] != "citation" for s in review["suggestions"])


async def test_citation_check_crash_isolated(model, cite_check):  # AC-45
    cite_check["raise"] = ValueError("fictional")
    model.review_response = _ai_json([_ai_item(1)])
    with _CaptureLog(level="WARNING") as rec:
        review = await _review(md=CITE_MD)
    assert review is not None and review["status"] == "complete"
    assert any(s["source"] == "ai" for s in review["suggestions"])
    assert rec.messages == ["draft_review citation check failed: ValueError"]


async def test_citation_cancel_propagates(model, cite_check):  # AC-40 (review_draft)
    cite_check["delay"] = 5.0
    task = asyncio.ensure_future(_review(md=CITE_MD))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_citation_items_keep_own_anchor(model, cite_check):
    """SIM-234 anchor rule (SIM-238 design section 8): an item with an internal
    anchor keeps it whatever its source; the correspondence citation item
    still anchors on the first flagged citation."""
    stray = ["Section 1 of the Fictional Act", "Section 2 of the Fictional Act",
             "Section 3 of the Fictional Act", "Section 4 of the Fictional Act"]
    review = await _review(md=CITE_MD, document_class=DOC_CLASS_CORRESPONDENCE,
                           unsupported_citations=stray, citation_budget=3)
    anchors = R.pop_comment_anchors(review)
    by_title = {s["title"]: anchors.get(s["id"]) for s in review["suggestions"]}
    assert by_title["Citation not found: (2031) 4 SCC 999"] == "(2031) 4 SCC 999"
    corr = next(s for s in review["suggestions"]
                if s["category"] == "citation" and s["severity"] == "low")
    assert anchors[corr["id"]] == stray[0]


async def test_citation_comment_on_citation_text(model, cite_check):  # AC-52 (automated part)
    import io
    import zipfile

    from lxml import etree

    from app.processing import docx_review_comments as C
    from app.processing.docx_generator import render_markdown_to_docx

    review = await _review(md=CITE_MD)
    anchors = R.pop_comment_anchors(review)
    data = render_markdown_to_docx(CITE_MD, template_docx_bytes=None, title="Fictional")
    res = C.add_review_comments(data, C.review_comment_items(review, anchors))
    assert res.placed
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(res.docx)) as zf:
        comments = etree.fromstring(zf.read("word/comments.xml"))
        body = etree.fromstring(zf.read("word/document.xml"))
    cid = next(c.get(w + "id") for c in comments.iter(w + "comment")
               if "Citation not found" in "".join(t.text or "" for t in c.iter(w + "t")))
    inside, text = False, []
    for el in body.iter():
        if el.tag == w + "commentRangeStart" and el.get(w + "id") == cid:
            inside = True
        elif el.tag == w + "commentRangeEnd" and el.get(w + "id") == cid:
            break
        elif inside and el.tag == w + "t":
            text.append(el.text or "")
    # SIM-234 places a quote or marker anchor on the run(s) holding it,
    # without splitting runs: the citation's own paragraph, not the fallback.
    covered = "".join(text)
    assert "(2031) 4 SCC 999" in covered and "WRITTEN SUBMISSIONS" not in covered


async def test_citation_cost_in_ai_response_metadata(handler, model, monkeypatch):  # AC-47
    from app.langgraph import draft_citation_check as C
    from app.search import case_law_finder as CLF
    from app.search import vertex_ai_search as V

    H, emits = handler
    C.reset_state()
    agent = _Agent(monkeypatch, render_md=CITE_MD)
    agent.session.update(_state())
    monkeypatch.setattr(settings, "draft_citation_check_enabled", True)
    monkeypatch.setattr(settings, "draft_citation_kanoon_min_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "gcp_project_id", "fictional-project")
    monkeypatch.setattr(settings, "vertex_search_data_store_id", "fictional-store")

    class _Retriever:
        async def ainvoke(self, _query):
            return []

    async def _answered_empty(*a, **k):
        return [], True, 200

    monkeypatch.setattr(V, "_retriever", _Retriever())
    monkeypatch.setattr(CLF, "search_indiankanoon_with_status", _answered_empty)
    token, _scope = begin_usage()
    try:
        with logger.contextualize(workspace_id=WS):
            resp = await _handle(H, emits)
    finally:
        reset_usage(token)
        C.reset_state()
    assert resp["metadata"]["searchQueries"] == 1
    titles = [s["title"] for s in resp["draftReview"]["suggestions"]]
    assert "Citation not found: (2031) 4 SCC 999" in titles
    assert "anchor" not in json.dumps(resp)
    AIResponsePayload(**resp)
