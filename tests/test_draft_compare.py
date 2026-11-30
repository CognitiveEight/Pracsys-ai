"""Draft version comparison: the pure diff, the summary input and its checks (SIM-229).

Fictional drafts only. No model, no network: the one router-level test uses a
scripted fake provider.
"""

from __future__ import annotations

import json
from typing import List

import pytest

from app.processing.draft_compare import (
    CompareResult,
    block_side_text,
    compare_markdown,
    summary_input,
    validate_summary,
)

NOTICE = """# LEGAL NOTICE

My client Fictional Traders states as follows.

The goods were supplied on credit in March.

You are called upon to pay within 15 days.
"""


def _kinds(result: CompareResult) -> List[str]:
    return [b["kind"] for b in result.blocks]


def _one(result: CompareResult, kind: str) -> dict:
    found = [b for b in result.blocks if b["kind"] == kind]
    assert len(found) == 1, _kinds(result)
    return found[0]


# ---------------------------------------------------------------- diff


def test_identical_inputs_all_equal():
    r = compare_markdown(NOTICE, NOTICE)
    assert r.blocks and all(k == "equal" for k in _kinds(r))
    assert r.stats["insertedBlocks"] == r.stats["deletedBlocks"] == r.stats["changedBlocks"] == 0
    assert r.stats["insertedWords"] == r.stats["deletedWords"] == 0
    assert r.stats["unchangedBlocks"] == len(r.blocks)
    assert not r.has_changes


def test_inserted_block():
    right = NOTICE.replace(
        "You are called", "Interest is also claimed on the sum.\n\nYou are called"
    )
    r = compare_markdown(NOTICE, right)
    block = _one(r, "inserted")
    assert block["right"] == "Interest is also claimed on the sum."
    assert "left" not in block
    assert r.blocks.index(block) == 3  # after the goods paragraph, before the demand
    assert r.stats["insertedBlocks"] == 1


def test_deleted_block():
    right = NOTICE.replace("The goods were supplied on credit in March.\n\n", "")
    r = compare_markdown(NOTICE, right)
    block = _one(r, "deleted")
    assert block["left"] == "The goods were supplied on credit in March."
    assert "right" not in block
    assert r.stats["deletedBlocks"] == 1


def test_changed_block_word_spans():
    right = NOTICE.replace("supplied on credit", "delivered on credit")
    r = compare_markdown(NOTICE, right)
    block = _one(r, "changed")
    assert "left" not in block and "right" not in block
    assert [s for s in block["leftSpans"] if s["op"] != "equal"] == [
        {"text": "supplied", "op": "delete"}
    ]
    assert [s for s in block["rightSpans"] if s["op"] != "equal"] == [
        {"text": "delivered", "op": "insert"}
    ]
    assert {s["op"] for s in block["leftSpans"]} <= {"equal", "delete"}
    assert {s["op"] for s in block["rightSpans"]} <= {"equal", "insert"}


def test_changed_figure_is_one_span():
    left = "The fictional sum of Rs. 1,00,000 is due.\n"
    right = "The fictional sum of Rs. 1,50,000 is due.\n"
    block = _one(compare_markdown(left, right), "changed")
    assert {"text": "1,00,000", "op": "delete"} in block["leftSpans"]
    assert {"text": "1,50,000", "op": "insert"} in block["rightSpans"]


def test_spans_rebuild_block_text():
    left = "Alpha beta gamma, delta 12/03/2026.  \nSecond line here.\n"
    right = "Alpha BETA gamma; delta 15/03/2026.\nSecond line there.\n"
    block = _one(compare_markdown(left, right), "changed")
    # Spans joined give exactly each side's block text as parsed.
    from app.processing._md_diff import _md_blocks

    for side, md in (("left", left), ("right", right)):
        joined = "".join(s["text"] for s in block[side + "Spans"])
        assert joined == _md_blocks(md)[0].text()
    # Adjacent spans never share an op.
    for spans in (block["leftSpans"], block["rightSpans"]):
        assert all(a["op"] != b["op"] for a, b in zip(spans, spans[1:]))


def test_renumbering_is_not_a_change():
    left = "1. First clause.\n2. Second clause.\n3. Third clause.\n"
    right = "1. First clause.\n2. A new clause.\n3. Second clause.\n4. Third clause.\n"
    r = compare_markdown(left, right)
    assert _kinds(r) == ["equal", "inserted", "equal", "equal"]
    assert r.blocks[1]["right"] == "A new clause."
    assert r.blocks[1]["rightMarker"] == "2."
    assert (r.blocks[2]["leftMarker"], r.blocks[2]["rightMarker"]) == ("2.", "3.")
    assert (r.blocks[3]["leftMarker"], r.blocks[3]["rightMarker"]) == ("3.", "4.")
    assert all(b["blockType"] == "number" and b["level"] == 0 for b in r.blocks)
    assert r.stats["changedBlocks"] == 0 and r.stats["insertedBlocks"] == 1


def test_formatting_only_is_equal():
    left = "The goods were supplied in March.\n"
    right = "The **goods** were supplied in *March*.\n"
    r = compare_markdown(left, right)
    assert _kinds(r) == ["equal"]


def test_heading_change():
    r = compare_markdown("# Facts of the Case\n\nBody.\n", "# Facts of the Matter\n\nBody.\n")
    block = _one(r, "changed")
    assert block["blockType"] == "heading" and block["level"] == 1


def test_table_cell_change():
    left = "| Item | Amount |\n|---|---|\n| Rent | 5,000 |\n| Deposit | 10,000 |\n"
    right = "| Item | Amount |\n|---|---|\n| Rent | 6,000 |\n| Deposit | 10,000 |\n"
    block = _one(compare_markdown(left, right), "changed")
    assert block["blockType"] == "table"
    assert [s for s in block["leftSpans"] if s["op"] == "delete"] == [
        {"text": "5,000", "op": "delete"}
    ]
    assert [s for s in block["rightSpans"] if s["op"] == "insert"] == [
        {"text": "6,000", "op": "insert"}
    ]
    assert block_side_text(block, "left") == "Item | Amount\nRent | 5,000\nDeposit | 10,000"


def test_moved_paragraph_is_delete_plus_insert():
    left = "Alpha paragraph one.\n\nBravo paragraph two.\n\nCharlie paragraph three.\n"
    right = "Bravo paragraph two.\n\nCharlie paragraph three.\n\nAlpha paragraph one.\n"
    r = compare_markdown(left, right)
    assert _one(r, "deleted")["left"] == "Alpha paragraph one."
    assert _one(r, "inserted")["right"] == "Alpha paragraph one."
    assert r.blocks.index(_one(r, "deleted")) < r.blocks.index(_one(r, "inserted"))


def test_stats():
    left = (
        "# Title\n\nKept paragraph.\n\nRemoved paragraph here.\n\n"
        "The sum is 1,00,000 only.\n"
    )
    right = "# Title\n\nKept paragraph.\n\nThe sum is 1,50,000 only.\n\nAdded two words.\n"
    r = compare_markdown(left, right)
    s = r.stats
    assert s == {
        "insertedBlocks": 1,
        "deletedBlocks": 1,
        "changedBlocks": 1,
        "unchangedBlocks": 2,
        "insertedWords": 3 + 1,  # "Added two words" + "1,50,000"
        "deletedWords": 3 + 1,  # "Removed paragraph here" + "1,00,000"
    }
    assert s["insertedBlocks"] + s["deletedBlocks"] + s["changedBlocks"] + s[
        "unchangedBlocks"
    ] == len(r.blocks)


def test_empty_sides():
    r = compare_markdown("", "One new paragraph.\n")
    assert _kinds(r) == ["inserted"]


# ---------------------------------------------------------------- summary input


def _changes_result() -> CompareResult:
    left = NOTICE
    right = NOTICE.replace("in March", "in April").replace(
        "You are called", "A new clause about costs.\n\nYou are called"
    )
    return compare_markdown(left, right)


def test_summary_input_excludes_equal_blocks():
    r = _changes_result()
    si = summary_input(r, 60_000)
    assert not si.partial
    assert si.sent_indexes == [i for i, b in enumerate(r.blocks) if b["kind"] != "equal"]
    assert "Fictional Traders" not in si.text  # equal block text never sent
    assert "pay within 15 days" not in si.text
    assert "April" in si.text and "March" in si.text and "costs" in si.text
    for i in si.sent_indexes:
        assert f"[BLOCK {i}]" in si.text


def test_summary_input_cap_partial():
    left = "\n\n".join(f"Paragraph {n} says alpha." for n in range(40)) + "\n"
    right = "\n\n".join(f"Paragraph {n} says omega." for n in range(40)) + "\n"
    r = compare_markdown(left, right)
    assert r.stats["changedBlocks"] == 40
    si = summary_input(r, 600)
    assert si.partial
    assert 0 < len(si.sent_indexes) < 40
    assert len(si.text) <= 600
    assert len(r.blocks) == 40  # the diff itself stays complete
    one_big = compare_markdown("x " * 2000 + "\n", "y " * 2000 + "\n")
    si = summary_input(one_big, 500)
    assert si.partial and si.sent_indexes and len(si.text) <= 600


# ---------------------------------------------------------------- validation


def _amount_result() -> CompareResult:
    left = "Intro paragraph stays.\n\nThe fictional sum of Rs. 1,00,000 is due to Fictional Traders.\n"
    right = "Intro paragraph stays.\n\nThe fictional sum of Rs. 1,50,000 is due to Fictional Traders.\n"
    return compare_markdown(left, right)


def test_validate_summary_drops_invented_content():
    r = _amount_result()
    sent = summary_input(r, 60_000).sent_indexes
    assert sent == [1]
    raw = json.dumps({
        "overview": "One amount changed.",
        "materialChanges": [
            {"blockIndex": 1, "category": "amounts",
             "description": "The sum changed from Rs. 1,00,000 to Rs. 1,50,000."},
            {"blockIndex": 0, "category": "amounts", "description": "Not sent."},
            {"blockIndex": 7, "category": "amounts", "description": "Unknown block."},
            {"blockIndex": 1, "category": "costs", "description": "Unknown category."},
            {"blockIndex": 1, "category": "amounts",
             "description": "The sum is now Rs. 2,25,000."},
            {"blockIndex": 1, "category": "parties",
             "description": "Payment is now due to Zentara Holdings Group."},
            {"blockIndex": "1", "category": "amounts", "description": "String index."},
        ],
    })
    out = validate_summary(raw, r, sent)
    assert out == {
        "overview": "One amount changed.",
        "materialChanges": [
            {"blockIndex": 1, "category": "amounts",
             "description": "The sum changed from Rs. 1,00,000 to Rs. 1,50,000."},
        ],
    }


def test_validate_summary_overview_checked_and_trimmed():
    r = _amount_result()
    sent = summary_input(r, 60_000).sent_indexes
    raw = "```json\n" + json.dumps({
        "overview": "The sum rose to Rs. 9,99,999.",
        "materialChanges": [
            {"blockIndex": 1, "category": "amounts", "description": "Amount changed. " * 60}
        ] * 30,
    }) + "\n```"
    out = validate_summary(raw, r, sent)
    assert out["overview"] == ""  # invented figure: replaced by ""
    assert len(out["materialChanges"]) == 20
    assert all(len(i["description"]) <= 400 for i in out["materialChanges"])
    long_overview = json.dumps({"overview": "Amount changed. " * 200, "materialChanges": []})
    assert len(validate_summary(long_overview, r, sent)["overview"]) <= 1200


def test_validate_summary_nothing_valid_is_none():
    r = _amount_result()
    assert validate_summary("not json", r, [1]) is None
    assert validate_summary("", r, [1]) is None
    assert validate_summary("[1, 2]", r, [1]) is None
    assert validate_summary(json.dumps({"overview": "", "materialChanges": []}), r, [1]) is None


# ---------------------------------------------------------------- blocked summary


async def test_summary_blocked_not_retried(monkeypatch):
    """A content-filter block is final: one call, no other provider, `failed`."""
    import importlib

    gc_mod = importlib.import_module("app.ai.gemini_client")
    from app.core.config import settings
    from app.socket.handlers.draft_compare import DraftCompareMixin
    from tests.test_llm_router import FakeA, FakeB, FakeProvider, FakeGrounding
    from app.llm import router as router_mod

    saved = {k: getattr(settings, k) for k in (
        "llm_default", "llm_routes", "llm_fallbacks", "llm_selectable_models",
        "gemini_request_timeout_seconds", "draft_compare_summary_max_chars",
    )}
    monkeypatch.setattr(
        router_mod, "provider_classes",
        lambda: {"openai": FakeA, "bedrock": FakeB, "gemini": FakeGrounding},
    )
    settings.llm_default = "openai:model-a"
    settings.llm_routes = None
    settings.llm_fallbacks = '["bedrock:model-b"]'
    settings.llm_selectable_models = None
    settings.gemini_request_timeout_seconds = 300.0
    settings.draft_compare_summary_max_chars = 60_000
    FakeProvider.calls = []
    FakeProvider.script = {
        "model-a": [("", "blocked")],
        "model-b": [(json.dumps({"overview": "leak", "materialChanges": []}), "ok")],
    }
    client = gc_mod.ModelClient()
    client.router.reload()
    monkeypatch.setattr(gc_mod, "gemini_client", client)
    try:
        status, summary = await DraftCompareMixin()._summarise_compare(_amount_result(), 5.0)
    finally:
        for k, v in saved.items():
            setattr(settings, k, v)
        client.router.reload()
    assert (status, summary) == ("failed", None)
    assert [c[1] for c in FakeProvider.calls] == ["model-a"]
    request = FakeProvider.calls[0][2]
    assert "Intro paragraph stays" not in str(request)  # equal block never sent


@pytest.mark.parametrize("text", ["", "   "])
def test_block_side_text_absent_side(text):
    block = {"kind": "inserted", "blockType": "para", "right": text or "x"}
    assert block_side_text(block, "left") == ""
