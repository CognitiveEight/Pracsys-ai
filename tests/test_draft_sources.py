"""SIM-239: the source of each date and amount in a delivered draft.

Extraction and matching are pure and run against a real ``Attributor`` built
from fictional chunk dicts (no Qdrant). The entry point runs with
``attributor_for`` stubbed. No model, embedding, search or network call is
made. Fictional data only.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date

import pytest
from loguru import logger

from app.langgraph.draft_review import CHECK_CATEGORIES
from app.rag import draft_sources as DS
from app.rag.attribution import Attributor
from app.socket.schemas import DraftFactSource, DraftReviewSuggestion

TODAY = date(2026, 12, 3)


def _facts(md, **kw):
    return DS.extract_facts(md, today=TODAY, **kw)


def _chunk(doc, text, *, page=None, **meta):
    m = dict(meta)
    if page is not None:
        m.update(page_start=page, page_end=page)
    return {"content": text, "original_document_id": doc, "document_id": f"{doc}_c{page}",
            "metadata": m}


def _attributor(chunks, names=None, index_pages=None):
    names = names or {}
    docs = sorted({c["original_document_id"] for c in chunks})
    return Attributor(chunks, {d: i for i, d in enumerate(docs, 1)},
                      {d: names.get(d, f"{d}.pdf") for d in docs}, index_pages or {})


def _match(md, attributor, provided=None):
    ex = _facts(md)
    return DS.match_facts(ex.facts, attributor, provided=provided or set())


# ---------------------------------------------------------------- extraction


def test_date_forms():  # AC-1
    md = ("Served on 12.03.2024; received 12/3/24; signed 12th March 2024; "
          "executed this 12th day of March, 2024; paid March 12, 2024; filed 12-Mar-2024.")
    facts = _facts(md).facts
    assert [f.kind for f in facts] == ["date"] * 6
    assert {f.value for f in facts} == {"2024-03-12"}
    assert all(md[f.start:f.end] == f.text for f in facts)
    assert [f.text for f in facts] == ["12.03.2024", "12/3/24", "12th March 2024",
                                       "12th day of March, 2024", "March 12, 2024",
                                       "12-Mar-2024"]


def test_iso_and_two_digit_years():
    facts = _facts("Logged 2024-03-12 and 01.01.99.").facts
    assert [f.value for f in facts] == ["2024-03-12", "1999-01-01"]


def test_invalid_date_and_bare_year():  # AC-2
    assert _facts("The notice of 31.02.2024 was sent in 2024.").facts == []


def test_amount_forms():  # AC-3
    md = ("Cheque of Rs. 5,00,000/- and ₹500,000 and INR 500000.00 and Rs. 5 lakh; "
          "a loan of Rs 1.25 crore.")
    facts = _facts(md).facts
    assert [f.kind for f in facts] == ["amount"] * 5
    assert [f.value for f in facts] == ["500000"] * 4 + ["12500000"]
    assert all(md[f.start:f.end] == f.text for f in facts)
    assert facts[0].text == "Rs. 5,00,000/-"


def test_amount_decimals_and_bare_lakh():
    facts = _facts("Fee Rs. 1,250.50 and 15.5 lakhs due.").facts
    assert [f.value for f in facts] == ["1250.50", "1550000"]


def test_small_and_legal_numbers_ignored():  # AC-4
    assert _facts("A fee of Rs. 50 under Section 138, see para 12.").facts == []


def test_placeholder_and_totals_excluded():  # AC-5
    md = """Notice dated <Date of notice: 12.03.2024> for Rs. ____ only.

The table: <check total: Rs. 3,000>

| Item | Amount |
|---|---|
| Fee | Rs. 1,000 |
| Cost | Rs. 2,000 |
| Total | Rs. 3,000 |
"""
    ex = _facts(md)
    assert [f.text for f in ex.facts] == ["Rs. 1,000", "Rs. 2,000"]  # rows are facts
    assert ex.excluded == 3


def test_only_excluded_values_give_no_fact():  # AC-5
    md = "Dated <Date of notice: 12.03.2024>.\n<check total: Rs. 3,000>\n"
    ex = _facts(md)
    assert ex.facts == [] and ex.excluded == 2


def test_prayer_verification_signature_excluded():  # AC-6
    md = """## FACTS

1. The agreement was signed on 05.01.2025.

## PRAYER

(a) Direct the respondent to pay Rs. 9,00,000 with interest.

## VERIFICATION

Verified at Fictional City on 10.10.2025 that the above is true.

**SIGNATURE**

Advocate for the Petitioner, 03.12.2026

Date: 11.11.2025
Place: Fictional City
"""
    facts = _facts(md).facts
    assert [f.text for f in facts] == ["05.01.2025"]


def test_today_and_date_lines_excluded():
    md = "This notice is issued on 03.12.2026.\nDated: 01.06.2025\nPlace: Fictional City\n"
    ex = _facts(md)
    assert ex.facts == [] and ex.excluded == 2


def test_case_law_sentence_excluded():  # AC-7
    md = ("In X v. Y, (2019) 5 SCC 1, decided on 01.02.2019, the court held so. "
          "The notice was served on 04.05.2025.")
    assert [f.text for f in _facts(md).facts] == ["04.05.2025"]


def test_advocate_tokens_excluded():
    md = "Enrolment {{onrecord1.enrolment}} and notice of 04.05.2025."
    assert [f.text for f in _facts(md).facts] == ["04.05.2025"]


def test_fact_cap():  # AC-8
    md = "\n".join("Event on {:02d}.01.2020.".format(1 + i % 28) + " " * i
                   for i in range(DS.MAX_FACTS + 10))
    ex = _facts(md)
    assert len(ex.facts) == DS.MAX_FACTS and ex.capped == 10
    assert [f.start for f in ex.facts] == sorted(f.start for f in ex.facts)


def test_identifiers_not_facts():  # AC-20
    md = "Account 123456789012 and Aadhaar 2345 6789 0123 were given; ref 45/2024."
    assert _facts(md).facts == []
    attributor = _attributor([_chunk("bank", "Account no. [BANK_ACCOUNT] holder.", page=1)])
    assert _match(md, attributor) == []


# ---------------------------------------------------------------- matching


def test_numeric_draft_date_matches_written_evidence():  # AC-9
    attributor = _attributor([
        _chunk("agreement", "--- Page 3 ---\nRecitals of the fictional deal.", page=3),
        _chunk("agreement", "--- Page 4 ---\nThe parties met in Fictional City. "
                            "The agreement was executed on 12th March, 2024 by both parties.",
               page=4),
    ], names={"agreement": "fictional-agreement.pdf"})
    [entry] = _match("The agreement was executed on 12.03.2024.", attributor)
    src = entry["source"]
    assert entry["status"] == "found"
    assert src["page"] == 4 and src["documentId"] == "agreement"
    assert src["fileName"] == "fictional-agreement.pdf"
    assert src["quote"] == "The agreement was executed on 12th March, 2024 by both parties."
    item = attributor.items[1][0]
    assert src["quote"] in item.text


def test_lakh_matches_grouped_figure():  # AC-10
    attributor = _attributor([_chunk("loan", "A loan of Rs. 5 lakh was advanced.", page=1)])
    [entry] = _match("The loan of Rs. 5,00,000/- is due.", attributor)
    assert entry["status"] == "found" and entry["source"]["page"] == 1


def test_crore_matches_figure():
    attributor = _attributor([_chunk("deal", "Consideration of Rs. 1,25,00,000 paid.", page=2)])
    [entry] = _match("Consideration of Rs 1.25 crore.", attributor)
    assert entry["status"] == "found"


def test_figure_normalisation_reused():  # AC-11
    attributor = _attributor([_chunk("ledger", "Closing balance 1,05,47,271.00 only.", page=7)])
    [entry] = _match("A balance of Rs. 10547271 remains.", attributor)
    assert entry["status"] == "found" and entry["source"]["page"] == 7


def test_no_partial_number_match():  # AC-12
    attributor = _attributor([_chunk("deal", "The price was 115.5 lakh in total.", page=1)])
    [entry] = _match("A price of 15.5 lakh was agreed.", attributor)
    assert entry["status"] == "not_found" and "source" not in entry


def _paper_book():
    index = ("--- Page 1 ---\nINDEX\n1. Agreement dated 12.03.2024 ... 5-9\n"
             "2. Notice ... 10-12\n3. Reply ... 13-15\n")
    body = "--- Page 9 ---\nThis agreement is made on 12.03.2024 between fictional parties."
    text = index + body
    from app.rag.page_kinds import avoid_pages

    return text, avoid_pages(text)


def test_index_page_avoided():  # AC-13
    text, pages = _paper_book()
    assert 1 in pages
    attributor = _attributor([
        _chunk("book", text.split("--- Page 9 ---")[0], page=1),
        _chunk("book", "--- Page 9 ---" + text.split("--- Page 9 ---")[1], page=9),
    ], index_pages={"book": set(pages)})
    [entry] = _match("The agreement dated 12.03.2024 binds the parties.", attributor)
    assert entry["status"] == "found" and entry["source"]["page"] == 9


def test_avoided_page_last_resort():  # AC-14
    attributor = _attributor([
        _chunk("book", "--- Page 2 ---\nLIST OF DATES\n12.03.2024 Agreement executed.", page=2),
        _chunk("book", "--- Page 9 ---\nThe petition body has no dates at all.", page=9),
    ], index_pages={"book": {2}})
    counts = DS.MatchCounts()
    [entry] = DS.match_facts(_facts("Agreement of 12.03.2024.").facts, attributor, counts=counts)
    assert entry["status"] == "found" and entry["source"]["page"] == 2
    assert counts.avoided_fallback == 1


def test_spreadsheet_row():  # AC-15
    text = ("Sheet: Payments (rows 2-4)\nDate | Payee | Amount\n"
            "2026-03-01 | Vendor A | 1000\n2026-03-05 | Vendor B | 7,250\n"
            "2026-03-09 | Vendor C | 300")
    rows = []
    for row, line in zip((2, 3, 4), text.split("\n")[2:]):
        rows.append([text.index(line), row, "Payments"])
    chunk = {"content": text, "original_document_id": "ledger", "document_id": "ledger_c0",
             "metadata": {"sheet": "Payments", "row_start": 2, "row_end": 4, "row_offsets": rows}}
    attributor = _attributor([chunk], names={"ledger": "fictional-ledger.xlsx"})
    [entry] = _match("Vendor B was paid Rs. 7,250 on time.", attributor)
    src = entry["source"]
    assert entry["status"] == "found"
    assert src["sheet"] == "Payments" and src["rowStart"] == 3 and src["rowEnd"] == 3
    assert src["page"] is None


def test_audio_timestamp():  # AC-16
    text = ("[00:05] Speaker A: Hello there.\n"
            "[01:42] Speaker B: The goods were delivered on 04.05.2025 at noon.\n"
            "[02:10] Speaker A: Understood.")
    chunk = {"content": text, "original_document_id": "call", "document_id": "call_c0",
             "metadata": {"time_start": "00:05"}}
    attributor = _attributor([chunk], names={"call": "fictional-call.m4a"})
    [entry] = _match("Delivery took place on 04.05.2025.", attributor)
    assert entry["status"] == "found" and entry["source"]["timestamp"] == "01:42"


def test_context_picks_document():  # AC-17
    attributor = _attributor([
        _chunk("a_doc", "The warehouse inventory was counted on 04.05.2025.", page=1),
        _chunk("b_doc", "The legal notice demanding payment was served on 04.05.2025.", page=3),
    ])
    [entry] = _match("The legal notice demanding payment was served on 04.05.2025.", attributor)
    assert entry["source"]["documentId"] == "b_doc"
    [entry] = _match("The inventory of the warehouse was counted on 04.05.2025.", attributor)
    assert entry["source"]["documentId"] == "a_doc"


def test_provided_by_lawyer():  # AC-18
    attributor = _attributor([_chunk("x", "Nothing relevant is stated here.", page=1)])
    provided = DS.provided_values({"cheque_amount": "5,00,000", "notice_date": "4th May 2025",
                                   "blank": ""})
    assert ("amount", "500000") in provided and ("date", "2025-05-04") in provided
    counts = DS.MatchCounts()
    entries = DS.match_facts(
        _facts("Cheque of Rs. 5,00,000 dated 04.05.2025.").facts, attributor,
        provided=provided, counts=counts)
    assert [e["status"] for e in entries] == ["provided", "provided"]
    assert all("source" not in e for e in entries)
    assert counts.not_found == 0 and counts.provided == 2


def test_not_found():  # AC-19
    attributor = _attributor([_chunk("x", "The agreement is dated 01.01.2023.", page=1)])
    [entry] = _match("The agreement is dated 02.01.2023.", attributor)
    assert entry["status"] == "not_found" and "source" not in entry


def test_repeated_triple_searched_once(monkeypatch):
    attributor = _attributor([_chunk("x", "Paid Rs. 4,000 on delivery.", page=1)])
    calls = []
    original = DS._Searcher.best

    def _spy(self, fact):
        calls.append(fact.value)
        return original(self, fact)

    monkeypatch.setattr(DS._Searcher, "best", _spy)
    md = "| Item | Amount |\n|---|---|\n| A | Rs. 4,000 |\n"
    md = md + md.splitlines()[2] + "\n"
    entries = _match(md, attributor)
    assert len(entries) == 2 and calls == ["4000"]


# ---------------------------------------------------------------- review item


def test_unsourced_finding_counts_only():  # AC-22
    entries = [
        {"kind": "date", "text": "02.01.2023", "value": "2023-01-02", "status": "not_found"},
        {"kind": "date", "text": "03.01.2023", "value": "2023-01-03", "status": "not_found"},
        {"kind": "amount", "text": "Rs. 7,777", "value": "7777", "status": "not_found"},
        {"kind": "amount", "text": "Rs. 8,888", "value": "8888", "status": "found"},
    ]
    item = DS.unsourced_finding(entries)
    assert item["category"] == "unsourced_fact" and item["source"] == "check"
    assert item["severity"] == "medium"
    assert item["title"] == "2 dates and 1 amount not found in the case documents"
    for e in entries:
        for value in (e["text"], e["value"], "7777", "7,777"):
            assert value not in item["title"] and value not in item["detail"]
    assert "unsourced_fact" in CHECK_CATEGORIES
    DraftReviewSuggestion(id="r1-1", **item)


def test_no_finding_when_all_sourced():  # AC-23
    assert DS.unsourced_finding([{"kind": "date", "status": "found"},
                                 {"kind": "amount", "status": "provided"}]) is None
    assert DS.unsourced_finding([]) is None


# ---------------------------------------------------------------- entry point


def _stub_attributor(monkeypatch, attributor):
    import app.rag.attribution as A

    async def _for(_ws):
        return attributor

    monkeypatch.setattr(A, "attributor_for", _for)


def _records():
    records = []
    sink = logger.add(lambda m: records.append(m.record), level="DEBUG")
    return records, sink


async def test_entry_point_items(monkeypatch):
    _stub_attributor(monkeypatch, _attributor(
        [_chunk("n", "The notice was served on 04.05.2025 by post.", page=2)]))
    md = "The notice was served on 04.05.2025. A sum of Rs. 7,777 is due."
    out = await DS.draft_sources(md, workspace_id="ws_fictional", version=4, today=TODAY)
    assert out["version"] == 4
    ids = [i["id"] for i in out["items"]]
    assert ids == ["f4-1", "f4-2"]
    found, missing = out["items"]
    assert found["source"]["index"] == 1 and found["source"]["type"] == "document"
    assert missing["status"] == "not_found"
    for item in out["items"]:
        DraftFactSource(**item)
        assert md[item["start"]:item["end"]] == item["text"]


async def test_non_english_skipped(monkeypatch):  # AC-31
    _stub_attributor(monkeypatch, _attributor([_chunk("n", "Served 04.05.2025.", page=1)]))
    records, sink = _records()
    try:
        out = await DS.draft_sources("Served 04.05.2025.", workspace_id="ws_fictional",
                                     version=2, draft_language="Hindi", today=TODAY)
    finally:
        logger.remove(sink)
    assert out is None
    assert any("outcome=skipped" in r["message"] for r in records)


async def test_no_evidence(monkeypatch):  # AC-32
    _stub_attributor(monkeypatch, None)
    records, sink = _records()
    try:
        out = await DS.draft_sources("Served 04.05.2025.", workspace_id="ws_fictional",
                                     version=2, today=TODAY)
    finally:
        logger.remove(sink)
    assert out is None
    assert any("outcome=no_evidence" in r["message"] for r in records)


async def test_error_gives_none(monkeypatch):
    import app.rag.attribution as A

    async def _boom(_ws):
        raise RuntimeError("fictional store failure")

    monkeypatch.setattr(A, "attributor_for", _boom)
    records, sink = _records()
    try:
        out = await DS.draft_sources("Served 04.05.2025.", workspace_id="ws_fictional",
                                     version=2, today=TODAY)
    finally:
        logger.remove(sink)
    assert out is None
    assert [r for r in records if r["level"].name == "WARNING"]
    assert any("outcome=error" in r["message"] for r in records)


async def test_cancel_propagates(monkeypatch):  # AC-39
    import app.rag.attribution as A

    started = asyncio.Event()

    async def _slow(_ws):
        started.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(A, "attributor_for", _slow)
    records, sink = _records()
    try:
        task = asyncio.ensure_future(DS.draft_sources(
            "Served 04.05.2025.", workspace_id="ws_fictional", version=2, today=TODAY))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        logger.remove(sink)
    assert any(r["message"].startswith("draft_sources cancelled") for r in records)


async def test_log_line_counts_only(monkeypatch):
    _stub_attributor(monkeypatch, _attributor(
        [_chunk("n", "Fictional Traders were served on 04.05.2025.", page=2)],
        names={"n": "fictional-notice.pdf"}))
    records, sink = _records()
    try:
        await DS.draft_sources("Fictional Traders were served on 04.05.2025; pay Rs. 7,777.",
                               workspace_id="ws_fictional", version=2, today=TODAY)
    finally:
        logger.remove(sink)
    lines = [r["message"] for r in records if r["message"].startswith("draft_sources ")]
    assert len(lines) == 1
    pairs = lines[0].split()[1:]
    assert all(re.fullmatch(r"[a-z_]+=(\d+|[a-z_]+)", p) for p in pairs), lines[0]
    assert "facts=2" in lines[0] and "found=1" in lines[0] and "not_found=1" in lines[0]
    ours = [r["message"] for r in records if r["name"] == "app.rag.draft_sources"]
    for secret in ("04.05.2025", "7,777", "Fictional Traders", "fictional-notice", "ws_fictional"):
        assert all(secret not in line for line in ours)


async def test_no_paid_calls(monkeypatch):
    from app.ai import usage
    from app.ai.gemini_client import gemini_client

    def _fail(*_a, **_kw):
        raise AssertionError("no paid call may be made")

    for name in ("generate", "generate_longform", "generate_sync"):
        if hasattr(gemini_client, name):
            monkeypatch.setattr(gemini_client, name, _fail)
    for name in dir(usage):
        if name.startswith("record_"):
            monkeypatch.setattr(usage, name, _fail)
    _stub_attributor(monkeypatch, _attributor(
        [_chunk("n", "Served on 04.05.2025.", page=1)]))
    out = await DS.draft_sources("Served on 04.05.2025.", workspace_id="ws_fictional",
                                 version=1, today=TODAY)
    assert out["items"][0]["status"] == "found"


# ---------------------------------------------------------------- Word comment items


def test_fact_comment_items_order_and_occurrence():
    md = "Paid Rs. 7,777 and later Rs. 7,777 again; served 04.05.2025."
    entries = [
        {"kind": "amount", "text": "Rs. 7,777", "start": md.index("Rs. 7,777"),
         "status": "found",
         "source": {"annexure": 2, "fileName": "fictional-notice.pdf", "page": 4,
                    "quote": "a quote that must never be written"}},
        {"kind": "amount", "text": "Rs. 7,777", "start": md.rindex("Rs. 7,777"),
         "status": "not_found"},
        {"kind": "date", "text": "04.05.2025", "start": md.index("04.05.2025"),
         "status": "provided"},
    ]
    items = DS.fact_comment_items(md, entries)
    assert items == [
        ("Rs. 7,777", 1, "MEDIUM: Not found in the case documents"),
        ("Rs. 7,777", 0, "Source: Annexure 2 — fictional-notice.pdf, page 4"),
    ]
    assert DS.fact_comment_text({"status": "found", "source": {
        "annexure": 1, "fileName": "ledger.xlsx", "sheet": "Payments", "rowStart": 3}}) == (
        "Source: Annexure 1 — ledger.xlsx, sheet Payments, row 3")
    assert DS.fact_comment_text({"status": "found", "source": {
        "fileName": "call.m4a", "timestamp": "01:42"}}) == "Source: call.m4a, at 01:42"
