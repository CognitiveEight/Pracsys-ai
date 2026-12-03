# SIM-239: Drafting Assistant — link each fact in a draft to its source document

- **Jira:** SIM-239 (Story, label `needs-human-review`; builds on SIM-230, and on SIM-234 for the editor comments)
- **Owner:** product owner (drafting)
- **Status:** approved (product owner, 2026-12-03)
- **Target branch flow:** feature/SIM-239-draft-fact-sources → development → staging → main

## Problem
A lawyer generates a draft (or a revision) in the Drafting Assistant. The
draft states dates and amounts: when a notice was served, the amount of a
cheque, the date of an agreement. Nothing tells the lawyer where each one came
from. To check a figure they have to search the case documents by hand. A
date or amount that is not in any case document can pass into a filing
unnoticed. It may have been mistyped by the model, carried over from a
template, or remembered wrongly.

The service already matches panel items to evidence without a model:
- `app/rag/attribution.py` matches List of Dates, Procedural Timeline,
  analysis and case-summary items;
- `app/rag/citations.py` checks chat figures.

Nothing does this for a draft.

## Goal
After every draft or revision, the lawyer can see the source of each date and
amount in the draft: the document and its page, or the spreadsheet sheet and
row, or the audio timestamp. Each date or amount that is in none of the case
documents is flagged in the draft review as "not found in the case
documents". Matching makes no model call. It never delays the draft beyond a
small fixed budget, and it never makes the draft fail.

## Scope
- In:
  - **What counts as a fact.** These are decided in code, with no model:
    - **dates**: a full day, month and year, in the forms Indian documents
      use:
      - `12.03.2024`, `12/03/2024`, `12-03-2024`, `12.3.24`;
      - `12th March 2024`, `12 March, 2024`, `12th day of March, 2024`;
      - `March 12, 2024`, `12-Mar-2024`;
      - ISO.

      Numeric dates are read day-first.
    - **amounts**: a value of at least 100 rupees, with a currency marker
      (`Rs.`, `Rs`, `₹`, `INR`, `Rupees`) or a `lakh`/`crore` unit, in Indian
      or Western grouping (`5,00,000`, `500,000`), with or without `/-`.
  - **What is not a fact:**
    - placeholders and blank forms;
    - `<check total: …>` markers and table total rows, which code computes;
    - the prayer;
    - the verification;
    - the signature, date and place block;
    - the draft's own date (today);
    - dates inside a case-law citation sentence;
    - bare years, section and paragraph numbers;
    - amounts written only in words;
    - anything in a non-English draft.
  - **Matching.** Each fact is matched against the case's stored evidence
    passages, reusing the deterministic panel attribution:
    - `Attributor` / `attributor_for` in `app/rag/attribution.py`;
    - the figure rules of `app/rag/citations.py` (`contains_figure`,
      `_normalised`);
    - the date forms and avoided pages of `app/rag/page_kinds.py`
      (`date_forms`, `avoid_pages`): a paper-book index, list of dates or
      synopsis page is cited only when nothing else carries the fact.

    The location is the page the match is on (`EvidenceItem.page_at`), the
    sheet and row for a spreadsheet (`sheet_location`), or the timestamp for
    audio (`EvidenceItem.time_at`). A verbatim quote is copied from the stored
    passage.
  - **Three outcomes per fact:**
    - `found`, with its source;
    - `provided`: the lawyer gave this value in the drafting chat (it is in
      the session's gathered facts), so it is not flagged;
    - `not_found`.
  - **New optional field `ai_response.draftSources`** (additive). It is a list
    with one entry per fact occurrence. Each entry has the fact's kind, its
    text and position in `draftDocument.content`, its status, and for `found`
    a source in the shape of the chat `Citation`.
  - **Review item.** When at least one fact is `not_found`, `draftReview`
    gets one free-check suggestion: "N dates/amounts not found in the case
    documents". It is counted in the score like any other free check. Values
    are never put in the suggestion. The list is `draftSources`.
  - **Echo.** The result is kept in the drafting session for the version it
    describes and re-sent on later turns that show the same version, as with
    `draftReview`.
  - **Editor comments (with SIM-234).** When SIM-234 is live and both flags
    are on, each fact in the delivered Word file gets an AI comment:
    - the source, for a `found` fact;
    - "Not found in the case documents", for a `not_found` fact.

    These comments come after SIM-234's suggestion and placeholder comments,
    within its 500-comment limit.
  - **Never blocking.** The matching runs concurrently with the export and the
    review, bounded by a timeout. On a timeout or error the draft and the
    review are delivered without `draftSources`.
  - **Flags** `DRAFT_SOURCES_ENABLED`, `DRAFT_SOURCES_TIMEOUT_SECONDS`,
    `DRAFT_SOURCES_DOCX_COMMENTS_ENABLED`.
  - **Logs:** counts and codes only.
  - **Docs:** the socket contract, socket events, the drafting feature page
    and the CHANGELOG.
- Out (explicitly not doing):
  - **named events without a date or amount** ("the termination", "the
    meeting"). Matching free prose by word overlap (`_MIN_OVERLAP` 0.45) is too
    noisy on drafted text. A dated event is covered through its date. See
    Open questions;
  - names, addresses, identifiers (PAN, Aadhaar, account numbers), phone
    numbers, percentages, durations ("30 days") and amounts in words;
  - month-only dates ("March 2024") and bare years;
  - checking that the fact is *used correctly*. For example, a date found in
    the documents but attached to the wrong event is still `found`. Only
    presence in the evidence is checked;
  - statutory and case-law citations (statute-register checking is a separate
    follow-up named in SIM-230);
  - translated drafts (`translate_draft`), finalize re-exports
    (`_handle_finalize_export`) and `draft_file_build_request` rebuilds
    (SIM-216);
  - any model call, embedding or search for matching;
  - changes to how panel citations are attached (`attach_panel_citations`
    stays exactly as it is);
  - the SIM-234 comment machinery itself (its anchoring, its limit, the
    open-changes rule). This ticket only supplies extra comment items.

## Users and surfaces
- Drafting Assistant chat: `user_message_request` with
  `chat_type = DRAFTING_ASSISTANT`. It is handled by
  `_handle_drafting_assistant_message` (`app/socket/handlers/chat.py`), which
  calls `DraftingAgent._render_and_attach`
  (`app/langgraph/drafting_agent.py`).
- Outbound `ai_response`:
  - new `draftSources`;
  - a new free-check category in `draftReview.suggestions`.
- The drafting session record (the `drafting_session` state cache).
- With SIM-234: the Word file behind `draftDocument.downloadUrl`.
- **Frontend (needed):** mark each fact in the draft view and show its source
  on hover or click. Open the source document at the page when possible.
- **Backend (needed):**
  - pass `draftSources` through;
  - accept the new review category. Its review sanitiser rebuilds
    `draftReview` from known fields (SIM-234 fact 4). Whether it also checks
    `category` values is unknown.

## Constraints
- [x] **Changes a socket payload.** There are two changes:
  - new optional `ai_response.draftSources` (additive);
  - a new value `unsourced_fact` in `draftReview.suggestions[].category`. The
    field is a closed enum, so this widens it. A consumer that validates the
    enum would reject it.

  The backend and frontend must be told.
- [ ] Role-dependent behaviour: n/a. Matching is the same for every role. It
  runs inside a drafting turn whose role is already resolved.
- [x] **Touches personal data.**
  - `draftSources` carries draft text (the fact as written), document file
    names and verbatim quotes from the evidence. Chat `citations` already
    carry these.
  - With SIM-234, the Word file carries file names and pages in comments.
  - Nothing is logged except counts.
  - The result lives in the `drafting_session` record, which the workspace
    purge already erases.
  - The attribution cache that matching reuses (`_cache` in
    `app/rag/attribution.py`) is module-level. The `self.__dict__` purge
    sweep does not reach it today, so it must be cleared by the workspace
    purge.
- [ ] Adds a paid call: no. There is no model, OCR, STT, search or embedding
  call. The evidence is read from Qdrant, which is not billed per call.
- [ ] Indian-law output: n/a. No legal text is produced. Indian date and
  amount forms (lakh/crore) are recognised.
- [x] **Shared workspaces.** A `view` collaborator gets the same
  `draftSources`, since it is read-only information. The review item's
  `applyInstruction` is withheld from a viewer by the existing SIM-230 strip.

## Success measure
- Every delivered English draft logs exactly one line, with counts and codes
  only:
  `draft_sources facts= found= provided= not_found= excluded= capped= outcome= ms=`
- Offline: on the fictional fixture case in the test plan, every planted
  supported fact is `found` on the right page, sheet/row or timestamp. Every
  planted unsupported fact is `not_found`. No prayer, verification or
  placeholder value is listed.
- After release:
  - `outcome=ok` on at least 98 % of delivered English drafts;
  - p95 `ms` at most 1 500;
  - the share of `not_found` per draft is tracked. A sustained high share
    means false alarms; review the exclusions before widening anything.
- Product signal (frontend analytics): the share of drafts in which a source
  link is opened.

## Open questions
See the technical design, "Open questions".
