"""SIM-239: draft sources inside ``DraftingAgent._render_and_attach``.

The render, the export, the session store and the evidence read
(``attributor_for``) are stubbed, as in ``tests/test_draft_review.py``; the
agent, the review and the matching run for real. No model, Qdrant, GCS or
backend is called. Fictional data only.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from loguru import logger

from app.ai.gemini_client import gemini_client
from app.core.config import settings
from app.rag.attribution import Attributor
from tests.test_draft_review import (
    CLEAN_NOTICE_MD,
    _Agent,
    _ai_json,
    _render,
    _state,
    _Model,
    _turn,
)

FACT_MD = """# LEGAL NOTICE

To,
Imaginary Traders

Dear Sir,

1. My client supplied fictional widgets to you on 03.03.2026 under invoice FW-0001 for Rs. 1,20,000/-.

2. A further sum of Rs. 7,777 was promised to my client on 15.04.2026.

Yours faithfully,

Advocate for the Sender

Place: Fictional City
Date: 10 March 2026
"""

EVIDENCE = [{
    "content": "--- Page 2 ---\nFictional Widgets Pvt Ltd supplied 40 sample widgets on "
               "03.03.2026 against invoice FW-0001 for Rs 1,20,000.",
    "original_document_id": "invoice_doc", "document_id": "invoice_doc_chunk_0",
    "metadata": {"page_start": 2, "page_end": 2},
}]


class _Evidence:
    def __init__(self, monkeypatch, *, behaviour=None):
        import app.rag.attribution as A

        self.calls = 0
        self.behaviour = behaviour

        async def _for(_ws):
            self.calls += 1
            if self.behaviour is not None:
                return await self.behaviour()
            return Attributor(EVIDENCE, {"invoice_doc": 1}, {"invoice_doc": "invoice.pdf"})

        monkeypatch.setattr(A, "attributor_for", _for)


@pytest.fixture
def model(monkeypatch):
    """The SIM-230 fake model and settings (tests/test_draft_review.py)."""
    m = _Model()
    monkeypatch.setattr(gemini_client, "generate", m.generate)
    for name, value in (("draft_review_enabled", True), ("draft_review_ai_enabled", True),
                        ("draft_review_timeout_seconds", 5.0), ("draft_totals_fix", False),
                        ("draft_revisions_as_tracked_changes", False)):
        monkeypatch.setattr(settings, name, value)
    return m


@pytest.fixture
def sources_on(monkeypatch):
    monkeypatch.setattr(settings, "draft_sources_enabled", True)
    monkeypatch.setattr(settings, "draft_sources_timeout_seconds", 5.0)


def _records():
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="DEBUG")
    return records, sink


def _unsourced(review):
    return [s for s in (review or {}).get("suggestions", []) if s["category"] == "unsourced_fact"]


async def test_sources_stored_with_version(model, monkeypatch, sources_on):
    _Agent(monkeypatch, render_md=FACT_MD)
    ev = _Evidence(monkeypatch)
    state = await _render(_state())
    stored = state["last_draft_sources"]
    assert stored["version"] == 3 == state["current_draft_version"] and ev.calls == 1
    assert [(i["kind"], i["status"]) for i in stored["items"]] == [
        ("date", "found"), ("amount", "found"), ("amount", "not_found"), ("date", "not_found")]
    content = state["last_draft_document"]["content"]
    assert all(content[i["start"]:i["end"]] == i["text"] for i in stored["items"])
    [item] = _unsourced(state["last_draft_review"])
    assert item["title"] == "1 date and 1 amount not found in the case documents"
    ids = [s["id"] for s in state["last_draft_review"]["suggestions"]]
    assert ids == ["r3-{}".format(n) for n in range(1, len(ids) + 1)]


async def test_empty_list(model, monkeypatch, sources_on):  # AC-26
    agent = _Agent(monkeypatch, render_md=CLEAN_NOTICE_MD)
    _Evidence(monkeypatch)
    agent.session.update(_state())
    turn = await _turn("Add a demand paragraph.")
    assert turn["draftSources"] == []
    assert agent.session["last_draft_sources"] == {"version": 3, "items": []}
    assert not _unsourced(turn["draftReview"])


async def test_echo_same_version(model, monkeypatch, sources_on):  # AC-27
    agent = _Agent(monkeypatch, render_md=FACT_MD)
    ev = _Evidence(monkeypatch)
    agent.session.update(_state())
    first = await _turn("Add a demand paragraph.")
    assert first["draftSources"] and ev.calls == 1

    async def _chat_router(prompt="", *_a, **kw):
        return json.dumps({"action": "chat_reply", "params": {},
                           "assistant_message": "The notice gives fifteen days.",
                           "reasoning": "question"})

    monkeypatch.setattr(gemini_client, "generate", _chat_router)
    later = await _turn("How many days does the notice give?")
    assert later["draftDocument"]["version"] == 3 and not later["isDraft"]
    assert later["draftSources"] == first["draftSources"] and ev.calls == 1
    agent.session["last_draft_sources"] = dict(agent.session["last_draft_sources"], version=99)
    again = await _turn("How many days does the notice give?")
    assert again["draftSources"] is None


async def test_translate_finalize_clear(model, monkeypatch, sources_on):  # AC-28
    agent = _Agent(monkeypatch, render_md=FACT_MD)
    _Evidence(monkeypatch)
    agent.session.update(_state())
    first = await _turn("Add a demand paragraph.")
    assert agent.session.get("last_draft_sources")

    finalized = await _turn("finalize the draft")
    assert finalized["draftDocument"]["version"] == first["draftDocument"]["version"] + 1
    assert finalized["draftSources"] is None and "last_draft_sources" not in agent.session

    await _turn("Add a demand paragraph.")
    assert agent.session.get("last_draft_sources")

    async def _translate_router(prompt="", *_a, **kw):
        if kw.get("task") == "draft_review":
            return _ai_json([])
        return json.dumps({"action": "translate_draft", "params": {"target_language": "Hindi"},
                           "assistant_message": "", "reasoning": "translate"})

    monkeypatch.setattr(gemini_client, "generate", _translate_router)
    translated = await _turn("Translate the draft into Hindi.")
    assert translated["isDraft"] and translated["draftSources"] is None
    assert "last_draft_sources" not in agent.session


async def test_sources_without_review(model, monkeypatch, sources_on):  # AC-29
    monkeypatch.setattr(settings, "draft_review_enabled", False)
    agent = _Agent(monkeypatch, render_md=FACT_MD)
    _Evidence(monkeypatch)
    agent.session.update(_state())
    turn = await _turn("Add a demand paragraph.")
    assert turn["draftReview"] is None and model.review_calls == []
    assert len(turn["draftSources"]) == 4
    assert agent.session["last_draft_sources"]["version"] == 3


async def test_flag_off(model, monkeypatch):  # AC-30
    assert settings.draft_sources_enabled is False  # the default
    agent = _Agent(monkeypatch, render_md=FACT_MD)
    ev = _Evidence(monkeypatch)
    agent.session.update(_state())
    turn = await _turn("Add a demand paragraph.")
    assert ev.calls == 0 and turn["draftSources"] is None
    assert "last_draft_sources" not in agent.session
    assert not _unsourced(turn["draftReview"])


async def test_timeout_never_blocks(model, monkeypatch, sources_on):  # AC-37
    monkeypatch.setattr(settings, "draft_sources_timeout_seconds", 0.2)
    agent = _Agent(monkeypatch, render_md=FACT_MD)

    async def _slow():
        await asyncio.sleep(5)

    _Evidence(monkeypatch, behaviour=_slow)
    records, sink = _records()
    try:
        state = await _render(_state())
    finally:
        logger.remove(sink)
    assert agent.exports == 1 and state["last_draft_review"]["version"] == 3
    assert "last_draft_sources" not in state and not _unsourced(state["last_draft_review"])
    assert any(r["message"].startswith("draft_sources ") and "outcome=timeout" in r["message"]
               for r in records)


async def test_error_never_blocks(model, monkeypatch, sources_on):  # AC-38
    agent = _Agent(monkeypatch, render_md=FACT_MD)

    async def _boom():
        raise RuntimeError("fictional evidence failure")

    _Evidence(monkeypatch, behaviour=_boom)
    records, sink = _records()
    try:
        state = await _render(_state())
    finally:
        logger.remove(sink)
    assert agent.exports == 1 and state["last_draft_review"]["version"] == 3
    assert "last_draft_sources" not in state
    warnings = [r for r in records
                if r["name"] == "app.rag.draft_sources" and r["level"].name == "WARNING"]
    assert len(warnings) == 1
    assert any("outcome=error" in r["message"] for r in records)


async def test_review_ai_failure_keeps_sources(model, monkeypatch, sources_on):  # AC-40
    _Agent(monkeypatch, render_md=FACT_MD)
    _Evidence(monkeypatch)
    model.review_response = "this is not json"
    state = await _render(_state())
    assert state["last_draft_review"]["status"] == "partial"
    assert _unsourced(state["last_draft_review"])
    assert len(state["last_draft_sources"]["items"]) == 4


async def test_turn_cancel_cancels_sources(model, monkeypatch, sources_on):  # AC-39 (hook side)
    _Agent(monkeypatch, render_md=FACT_MD)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _slow():
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    _Evidence(monkeypatch, behaviour=_slow)
    task = asyncio.ensure_future(_render(_state()))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled.wait(), timeout=2)


async def test_view_and_owner_same_sources(model, monkeypatch, sources_on):
    """The sources do not depend on who asks; the review strip is SIM-230's."""
    from app.langgraph.draft_review import strip_apply_instructions

    _Agent(monkeypatch, render_md=FACT_MD)
    _Evidence(monkeypatch)
    state = await _render(_state())
    stripped = strip_apply_instructions(state["last_draft_review"])
    assert all("applyInstruction" not in s for s in _unsourced(stripped))
    assert _unsourced(state["last_draft_review"])[0]["applyInstruction"]
