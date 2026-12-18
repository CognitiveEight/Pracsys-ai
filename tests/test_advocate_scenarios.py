"""SIM-237: the chamber / advocates-on-record flow, scenario by scenario.

Each test drives whole drafting turns (models, session store and export
stubbed by ``Harness``) the way a lawyer meets them: an incompatible template
then "(a)", the advocate question, the reply, the render, a revision, a second
draft in the same session. Every rendered draft is checked for the defects
seen on real drafts: an advocate placeholder left behind, a ``<Through>`` or
``<br>`` shown as text, a profile token, an unpicked advocate, or counsel from
the papers signing for this side. Fictional data only.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

import pytest

from app.ai.gemini_client import gemini_client
from app.processing import advocate_fill as adv
from app.prompts.drafting import (
    ADVOCATE_DIRECTORY_KICKOFF_NOTE,
    ADVOCATE_ON_RECORD_INSTRUCTION,
    ADVOCATE_ON_RECORD_KICKOFF_NOTE,
)
from tests.test_advocate_fill import (  # noqa: F401  (fixture is autouse)
    DIRECTORY,
    DIRECTORY_VALUES,
    ENTRY_1,
    ENTRY_3,
    JUNIOR,
    Harness,
    _leaks,
    _pin_settings,
    _template_kickoff_fields,
    _turn,
)

ONE = [DIRECTORY[0]]  # Leela Directoria, Senior Advocate
SHORT = [{"advocateId": "dir_fx_9", "name": "Ram", "designation": "Advocate",
          "enrolmentNumber": "D/9999/2020", "mobile": "+91 90000 99999",
          "email": "ram@example.invalid", "chamberAddress": "Chamber 99, Fictional Complex"}]
NAME_ONLY = [{"advocateId": "dir_fx_8", "name": "Mohan Barename"}]

# What the real render model wrote on the drafts in the bug reports: the
# signature block with a party placeholder, "<Through>", "<br>" spacers, and
# the other side's counsel by name.
SIGNATURE_RENDER = (
    "# APPLICATION FOR EARLY HEARING\n\n"
    "That notice was accepted by Other Sidecounsel, Advocate, for the respondents.\n\n"
    "<br>\n\n"
    "FILED BY:\n\n"
    "RAVI FICTIONAL  \nApplicant  \n<Through>  \n<Advocate Details>\n\n"
    "Counsel for the Applicant\n\n"
    "<br>\n\n"
    "MEMO OF ACCEPTANCE\n\n"
    "Accepted.\n\n"
    "<Advocate Name>  \nEnrolment No.: <Enrolment No.>  \nMobile: <Advocate Mobile>  \n"
    "Email: <Advocate Email>\n"
)

INCOMPATIBLE = {
    "incompatible": True,
    "message": "The uploaded template is incompatible.\n\na) Draft from a fresh structure\n"
               "b) Upload a different template\nc) Cancel",
    "draftTitle": "Vakalatnama",
    "openQuestions": [],
    "gatheredFacts": {},
}
# The model's own advocate questions, worded as on the real drafts.
MODEL_ADVOCATE_QUESTIONS = [
    {"id": "advocate_enrolment", "label": "Advocate Enrolment Number: What is the enrolment "
     "number and chamber address of the counsel?", "classification": "Critical"},
    {"id": "counsel_contact", "label": "Counsel Contact Details: Phone and email of the "
     "appointed counsel?", "classification": "Important"},
    {"id": "co_counsel", "label": "Additional Advocates on Record: Any co-counsel?",
     "classification": "Optional"},
    {"id": "client_parentage", "label": "Appellant Details: Parentage and address?",
     "classification": "Critical"},
]


# The model's kickoff prose, which lists its own advocate questions.
MODEL_KICKOFF_MESSAGE = (
    "I have initiated the drafting of the Vakalatnama.\n\n"
    "**Information Required to Complete the Draft:**\n"
    "Please provide:\n\n**Critical (required to finalise the draft):**\n"
    "1. **Advocate Enrolment Number:** What is the enrolment number and chamber "
    "address of the counsel?\n2. **Appellant Details:** Parentage and address?\n\n"
    "**Important:**\n3. **Counsel Contact Details:** Phone and email?\n\n"
    "**Optional:**\n4. **Additional Advocates on Record:** Any co-counsel?\n\n"
    "**Strategic Observations:**\n- Fictional observation."
)
MODEL_ADVOCATE_WORDS = ("Enrolment Number", "Counsel Contact", "Additional Advocates",
                        "co-counsel")


def _no_model_advocate_questions(content: str) -> None:
    for words in MODEL_ADVOCATE_WORDS:
        assert words not in content, (words, content)
    assert "Appellant Details" in content and "Fictional observation" in content


class Flow:
    """A Harness plus the classifiers the incompatible-template path calls."""

    def __init__(self, monkeypatch, session: Optional[dict] = None):
        self.h = Harness(monkeypatch, session=session)
        self.h.render = lambda _p: SIGNATURE_RENDER
        self.h.kickoff = {
            "message": MODEL_KICKOFF_MESSAGE,
            "draftTitle": "Vakalatnama",
            "openQuestions": [dict(q) for q in MODEL_ADVOCATE_QUESTIONS],
            "gatheredFacts": {},
        }
        self.choice = {"intent": "proceed_from_scratch", "document_type": "Vakalatnama"}
        inner = gemini_client.generate
        flow = self

        async def _generate(prompt="", *a, **kw):
            si = kw.get("system_instruction") or ""
            if si.startswith("You are a strict classifier"):
                flow.h.prompts.append(("choice", prompt))
                return json.dumps(flow.choice)
            return await inner(prompt, *a, **kw)

        monkeypatch.setattr(gemini_client, "generate", _generate)

    def reply(self, decision: str, picks: List[int] = (), only: bool = True) -> None:
        self.h.advocate_reply = json.dumps(
            {"decision": decision, "picks": list(picks), "only_answer": only})


def _content(turn: Dict[str, Any]) -> str:
    return turn.get("content") or ""


def _draft(turn: Dict[str, Any]) -> str:
    return ((turn.get("draftDocument") or {}).get("content")) or ""


def _clean_draft(md: str, *, filled: bool) -> None:
    """The defects seen on real drafts, none of which may remain."""
    assert "{{" not in md, md
    assert "<br" not in md.lower(), md
    assert "<Through>" not in md, md
    assert "\nThrough" in md, md
    assert "Other Sidecounsel" in md  # the other side's counsel stays as written
    if filled:
        for label in ("<Advocate Details>", "<Advocate Name>"):
            assert label not in md, (label, md)


async def _incompatible_then_a(flow: Flow, **fields) -> Dict[str, Any]:
    """Template judged incompatible, the lawyer replies "a"."""
    flow.h.kickoff, scoping = dict(INCOMPATIBLE), flow.h.kickoff
    turn = await _turn("Draft the vakalatnama", **_template_kickoff_fields(**fields))
    assert "incompatible" in _content(turn)
    flow.h.kickoff = scoping
    return await _turn("a", **fields)


def _questions(turn) -> List[str]:
    return [q["id"] for q in turn.get("openQuestions") or []]


# ---------------------------------------------------------------------------
# Chamber of one advocate (no case list)
# ---------------------------------------------------------------------------


async def test_one_advocate_yes(monkeypatch):
    f = Flow(monkeypatch)
    turn = await _incompatible_then_a(f, advocateDirectory=ONE)
    content = _content(turn)
    # One yes/no question; the model's own advocate questions are gone.
    assert "Should Leela Directoria (Senior Advocate), from your chamber" in content
    assert adv.ADVOCATE_QUESTION_SENTENCE not in content
    assert _questions(turn) == ["client_parentage", adv.ADVOCATE_QUESTION_ID]
    _no_model_advocate_questions(content)
    scoping = f.h.prompts_of("kickoff")[-1]
    assert ADVOCATE_DIRECTORY_KICKOFF_NOTE in scoping
    assert not _leaks(scoping, DIRECTORY_VALUES)

    f.reply("pick", [1], only=True)
    turn = await _turn("yes", advocateDirectory=ONE)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_1"]
    assert _questions(turn) == ["client_parentage"]  # nothing about advocates
    assert f.h.prompts_of("mapper") == []  # a bare yes is not mapped

    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father, Fictional Town"})
    turn = await _turn("S/o Fictional Father, Fictional Town", advocateDirectory=ONE)
    md = _draft(turn)
    _clean_draft(md, filled=True)
    assert "Applicant  \nThrough  \nLeela Directoria  \nSenior Advocate  \n" in md
    assert "Enrolment No.: D/5555/1999" in md and "Mobile: +91 90000 55555" in md
    render = f.h.prompts_of("render")[-1]
    assert ADVOCATE_ON_RECORD_INSTRUCTION in render
    assert not _leaks(render, DIRECTORY_VALUES)


async def test_one_advocate_yes_with_other_answers(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=ONE)
    f.reply("pick", [1], only=False)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("Yes, please include both advocates. S/o Fictional Father.",
                       advocateDirectory=ONE)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_1"]
    assert len(f.h.prompts_of("mapper")) == 1
    _clean_draft(_draft(turn), filled=True)


async def test_one_advocate_no_then_add_on_revision(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=ONE)
    f.reply("skip", only=False)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("No. S/o Fictional Father.", advocateDirectory=ONE)
    assert "advocatesOnRecordSelected" not in turn
    assert adv.ADVOCATE_SKIPPED_NOTICE in _content(turn)
    md = _draft(turn)
    _clean_draft(md, filled=False)
    assert "<Advocate Details>" in md  # left for the lawyer, never another advocate
    assert not _leaks(md, DIRECTORY_VALUES)

    # "Can you add the advocate name" on the draft.
    f.h.router = {"action": "revise_draft",
                  "params": {"revision_instruction": "Add the advocate name."},
                  "assistant_message": "", "reasoning": "edit"}
    f.reply("pick", [1])
    turn = await _turn("Can you add the advocate name", advocateDirectory=ONE)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_1"]
    _clean_draft(_draft(turn), filled=True)
    assert "Leela Directoria" in _draft(turn)


async def test_unclear_twice_then_placeholders(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=ONE)
    f.reply("unclear", only=False)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("S/o Fictional Father", advocateDirectory=ONE)
    assert adv.ADVOCATE_REASK_NOTICE in _content(turn)
    assert "Should Leela Directoria" in _content(turn)
    assert not _draft(turn)
    turn = await _turn("The date is to be confirmed", advocateDirectory=ONE)
    assert adv.ADVOCATE_SKIPPED_NOTICE in _content(turn)
    _clean_draft(_draft(turn), filled=False)


async def test_proceed_renders_without_advocate(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=ONE)
    f.reply("unclear", only=True)
    turn = await _turn("proceed", advocateDirectory=ONE)
    md = _draft(turn)
    assert md and "<Advocate Details>" in md
    _clean_draft(md, filled=False)


# ---------------------------------------------------------------------------
# Chamber of several advocates (no case list)
# ---------------------------------------------------------------------------


async def test_several_advocates_numbers_in_order(monkeypatch):
    f = Flow(monkeypatch)
    turn = await _incompatible_then_a(f, advocateDirectory=DIRECTORY)
    content = _content(turn)
    assert adv.ADVOCATE_QUESTION_SENTENCE in content
    assert "1. Leela Directoria — Senior Advocate" in content
    assert "3. Sunita Listwala — Advocate" in content
    _no_model_advocate_questions(content)

    f.h.render = lambda _p: SIGNATURE_RENDER.replace(
        "<Advocate Details>\n", "<Advocate Details>\n\n<Advocate Details 2>\n")
    f.reply("pick", [3, 1])
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    await _turn("3 and 1", advocateDirectory=DIRECTORY)
    turn = await _turn("S/o Fictional Father", advocateDirectory=DIRECTORY)
    md = _draft(turn)
    _clean_draft(md, filled=True)
    assert md.index("Sunita Listwala") < md.index("Leela Directoria")
    assert "Vikram Listwala" not in md  # not picked


async def test_several_advocates_plain_yes_asks_again(monkeypatch):
    # "yes" does not say which of three; the model is told so ("unclear").
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=DIRECTORY)
    f.reply("unclear", only=True)
    turn = await _turn("yes", advocateDirectory=DIRECTORY)
    assert adv.ADVOCATE_REASK_NOTICE in _content(turn)
    f.reply("pick", [1, 2, 3])
    turn = await _turn("all of them", advocateDirectory=DIRECTORY)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_1", "dir_fx_2", "dir_fx_3"]


async def test_classifier_down_code_reader_decides(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=DIRECTORY)
    f.h.advocate_reply = ""  # the model call failed
    turn = await _turn("2", advocateDirectory=DIRECTORY)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_2"]


# ---------------------------------------------------------------------------
# Case has advocates on record
# ---------------------------------------------------------------------------


async def test_case_list_never_asks_and_fills(monkeypatch):
    f = Flow(monkeypatch)
    turn = await _incompatible_then_a(f, advocatesOnRecord=[ENTRY_3], advocateDirectory=ONE)
    assert adv.ADVOCATE_QUESTION_ID not in _questions(turn)
    assert _questions(turn) == ["client_parentage"]
    assert "Should" not in _content(turn)
    _no_model_advocate_questions(_content(turn))
    assert ADVOCATE_ON_RECORD_KICKOFF_NOTE in f.h.prompts_of("kickoff")[-1]
    assert f.h.prompts_of("advocate_reply") == []

    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("S/o Fictional Father", advocatesOnRecord=[ENTRY_3],
                       advocateDirectory=ONE)
    md = _draft(turn)
    _clean_draft(md, filled=True)
    assert "Applicant  \nThrough  \nKavya Sampleton  \nAdvocate  \n" in md
    assert "Leela Directoria" not in md  # the directory is not the case list


async def test_case_list_with_junior(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocatesOnRecord=[ENTRY_1], assistingAdvocate=JUNIOR)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("S/o Fictional Father", advocatesOnRecord=[ENTRY_1],
                       assistingAdvocate=JUNIOR)
    md = _draft(turn)
    _clean_draft(md, filled=True)
    assert "Through Arjun Juniorly  \nNirmala Testwala" in md


# ---------------------------------------------------------------------------
# Same session: a second draft
# ---------------------------------------------------------------------------


async def test_second_draft_keeps_the_pick(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=ONE)
    f.reply("pick", [1])
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    await _turn("yes", advocateDirectory=ONE)
    await _turn("S/o Fictional Father", advocateDirectory=ONE)

    # A new document in the same drafting session.
    f.h.router = {"action": "kickoff_new_draft", "params": {"document_type": "Affidavit"},
                  "assistant_message": "", "reasoning": "new"}
    turn = await _turn("Now draft an affidavit", advocateDirectory=ONE)
    assert adv.ADVOCATE_QUESTION_ID not in _questions(turn)
    assert "advocate_enrolment" not in _questions(turn)
    assert "Should Leela" not in _content(turn)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("S/o Fictional Father", advocateDirectory=ONE)
    _clean_draft(_draft(turn), filled=True)
    assert "Leela Directoria" in _draft(turn)


async def test_second_draft_after_skip_never_asks_again(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=ONE)
    f.reply("skip")
    await _turn("no", advocateDirectory=ONE)
    f.h.router = {"action": "kickoff_new_draft", "params": {"document_type": "Affidavit"},
                  "assistant_message": "", "reasoning": "new"}
    turn = await _turn("Now draft an affidavit", advocateDirectory=ONE)
    assert adv.ADVOCATE_QUESTION_ID not in _questions(turn)
    # ... and the model's own advocate questions are still dropped.
    assert "advocate_enrolment" not in _questions(turn)
    assert "counsel_contact" not in _questions(turn)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


async def test_view_collaborator_pick_is_not_saved(monkeypatch):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=ONE)
    f.reply("pick", [1], only=False)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("yes. S/o Fictional Father", advocateDirectory=ONE,
                       mutationsAllowed=False)
    assert adv.ADVOCATE_VIEW_ONLY_NOTICE in _content(turn)
    assert "advocates_on_record_selection" not in f.h.session
    assert "Leela Directoria" in _draft(turn)


async def test_short_name_picked_by_name(monkeypatch):
    # A three-letter name is not masked; the model sees only the option token
    # and cannot match it, so the code reader picks it by name.
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, advocateDirectory=SHORT)
    f.reply("unclear", only=True)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("use ram", advocateDirectory=SHORT)
    assert turn["advocatesOnRecordSelected"] == ["dir_fx_9"]
    turn = await _turn("S/o Fictional Father", advocateDirectory=SHORT)
    md = _draft(turn)
    _clean_draft(md, filled=True)
    assert "Through  \nRam  \nAdvocate  \nEnrolment No.: D/9999/2020" in md


async def test_profile_with_name_only(monkeypatch):
    f = Flow(monkeypatch)
    turn = await _incompatible_then_a(f, advocateDirectory=NAME_ONLY)
    assert "Should Mohan Barename, from your chamber" in _content(turn)
    f.reply("pick", [1])
    await _turn("yes", advocateDirectory=NAME_ONLY)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("S/o Fictional Father", advocateDirectory=NAME_ONLY)
    md = _draft(turn)
    assert "Through  \nMohan Barename\n" in md
    # Fields the profile does not have stay visible gaps, never "None"/blank lines.
    assert "Enrolment No.: <Enrolment No.>" in md and "None" not in md


async def test_picked_advocate_removed_from_chamber(monkeypatch):
    # Picked earlier, then deleted from the chamber: never a stale name.
    f = Flow(monkeypatch, session=None)
    await _incompatible_then_a(f, advocateDirectory=ONE)
    f.reply("pick", [1])
    await _turn("yes", advocateDirectory=ONE)
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    turn = await _turn("S/o Fictional Father", advocateDirectory=[DIRECTORY[1]])
    md = _draft(turn)
    assert "Leela Directoria" not in md
    assert not re.search(r"\{\{", md)


async def test_no_advocates_anywhere(monkeypatch):
    # Nothing set up: the model's own questions are asked as before.
    f = Flow(monkeypatch)
    turn = await _incompatible_then_a(f)
    assert "advocate_enrolment" in _questions(turn)
    assert adv.ADVOCATE_QUESTION_ID not in _questions(turn)
    assert f.h.prompts_of("advocate_reply") == []


@pytest.mark.parametrize("fields", [
    {"advocateDirectory": ONE},
    {"advocatesOnRecord": [ENTRY_3]},
])
async def test_translate_keeps_advocate(monkeypatch, fields):
    f = Flow(monkeypatch)
    await _incompatible_then_a(f, **fields)
    f.reply("pick", [1])
    f.h.mapper = json.dumps({"client_parentage": "S/o Fictional Father"})
    if "advocateDirectory" in fields:
        await _turn("yes", **fields)
    turn = await _turn("S/o Fictional Father", **fields)
    name = "Leela Directoria" if "advocateDirectory" in fields else "Kavya Sampleton"
    assert name in _draft(turn)
    f.h.router = {"action": "translate_draft", "params": {"target_language": "Hindi"},
                  "assistant_message": "", "reasoning": "translate"}
    f.h.translate = lambda p: "# अनुवाद\n\n" + "\n\n".join(
        m.group(0) for m in adv.PROFILE_TOKEN_RE.finditer(p))
    turn = await _turn("Translate it to Hindi", **fields)
    assert name in _draft(turn) and "{{" not in _draft(turn)
