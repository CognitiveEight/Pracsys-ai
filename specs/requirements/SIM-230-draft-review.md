# SIM-230: Drafting Assistant — AI review suggestions after every draft

- **Jira:** SIM-230 (Story, label `needs-human-review`)
- **Owner:** product owner (drafting)
- **Status:** draft
- **Target branch flow:** feature/SIM-230-draft-review → development → staging → main

## Problem
A lawyer generates a draft (or a revision) from a template in the Drafting
Assistant and receives the text and a Word file. Nothing tells them what is
still missing before the draft can be filed or sent. The service already
detects some gaps, but only writes them to the log:

- unfilled placeholders (`_residual_placeholders` in
  `app/langgraph/drafting_agent.py`, `count_placeholders` in
  `app/processing/draft_markdown.py`; only the count reaches the lawyer, as
  `draftDocument.placeholderCount`);
- decorative statutory citations in correspondence
  (`_unsupported_draft_citations`);
- wrong table totals (`check_table_totals` in
  `app/processing/draft_totals.py`, flagged inline as `<check total: X>`).

Missing template sections, required template fields that never got a value,
missing standard parts (prayer, verification, signature block, date/place,
annexure index) and substantive gaps (legal requisites, facts in the evidence
that the draft does not use, inconsistent names/dates/amounts) are not checked
at all. The lawyer has to find each one by reading the whole draft, and then
type out each fix as a chat message.

## Goal
After every draft or revision, the lawyer sees a short, prioritised list of
what is still needed and a readiness score. Each item can be applied in one
click and produces the next version through the existing revision flow. The
review never delays the draft beyond a fixed budget and never makes it fail.

## Scope
- In:
  - a review after every draft delivered by `_render_and_attach` (first
    draft from a template, suggested or blank draft, and every chat
    revision);
  - **free checks** (no model call): placeholders still unfilled; template
    `structure_outline` sections missing from the draft; required template
    `interactive_variables` with no value; citations flagged by the existing
    correspondence check; wrong table totals; missing standard parts for the
    draft's family (verification, prayer, signature block, date/place,
    annexure index);
  - **AI review** (one billed model call per draft): missing legal
    requisites, facts in the case evidence not used, annexures mentioned but
    not listed, inconsistent names/dates/amounts, formatting. At most 8
    items, deduplicated against the free checks, and every item that asserts a
    case fact must be grounded in the case brief sent to the drafting agent;
  - **new optional field `ai_response.draftReview`** (additive): a readiness
    score and `suggestions[]`, each with `category`, `severity`, `title`,
    `detail` and `applyInstruction`;
  - **one-click apply**: the frontend sends `applyInstruction` back as the
    next `user_message_request` message; the existing revision path applies
    it. No new socket event;
  - **never blocking**: a timeout, model error or safety block falls back to
    the free checks alone;
  - a `view` collaborator sees the suggestions but receives no
    `applyInstruction`;
  - config flags `DRAFT_REVIEW_ENABLED`, `DRAFT_REVIEW_AI_ENABLED`,
    `DRAFT_REVIEW_TIMEOUT_SECONDS`;
  - the last review is kept in the drafting session, so a later turn that
    carries the same draft version carries the same review;
  - docs: socket contract, socket events, drafting feature page; CHANGELOG.
- Out (explicitly not doing):
  - a new apply event or a server-side "apply suggestion" action;
  - automatic application of any suggestion;
  - a review of translated drafts (`translate_draft` turns), re-exports
    (`_handle_finalize_export`), or `draft_file_build_request` builds
    (SIM-216);
  - checking statutory citations against the evidence or the statute
    register (the free check only reuses the existing correspondence check;
    see Open questions);
  - changing the drafting suggestion chips (`_generate_drafting_chips`);
  - adding a `view` gate to drafting itself (SIM-219 Decision: drafting has
    no view gate; unchanged);
  - draft version comparison (separate ticket);
  - tracking which suggestions were applied (frontend/backend concern).

## Users and surfaces
- Drafting Assistant chat: `user_message_request` with
  `chat_type = DRAFTING_ASSISTANT`, handled by
  `_handle_drafting_assistant_message` (`app/socket/handlers/chat.py`).
- Outbound `ai_response` (drafting fields): new `draftReview`.
- The drafting session record (`drafting_session` state cache).

## Constraints
- [x] Changes a socket payload: new optional `ai_response.draftReview`
  (additive). Turns without a delivered draft, and every non-drafting chat,
  are unchanged. Backend and frontend must be told.
- [x] Role-dependent behaviour: the AI review is framed for the workspace role
  already resolved for the drafting turn (`case_context["role"]`, falling back
  to `DEFAULT_WORKSPACE_ROLE`). No role literal, no new role path.
- [x] Touches personal data: the draft and case brief (case content) go to the
  model, as they already do for the render; suggestions quote case content to
  the lawyer. Never logged; the review lives in the drafting session record,
  which the workspace purge already erases.
- [x] Adds a paid call: one model call per delivered draft (route key
  `draft_review`), metered; the cost appears in the same `ai_response`
  `metadata`.
- [x] Indian-law output: legal requisites are framed for Indian procedure and
  law (BNS/BNSS/BSA, CPC, the relevant special acts); never IPC/CrPC as
  current law.
- [x] Shared workspaces: a `view` collaborator gets the review without
  `applyInstruction`.

## Success measure
- Every delivered draft logs exactly one line
  `draft_review suggestions= deterministic= ai= dropped= source= status= ai_status= score= ms=`
  (counts and codes only).
- After release: share of reviews with `status=complete` ≥ 90 % (the rest
  fall back within budget); added turn latency at p95 ≤ the configured
  timeout; rate of `ai_status=invalid` (unparseable output) below 2 %.
- Product signal (frontend analytics, not this service): share of reviews in
  which at least one suggestion is applied.

## Open questions
See the technical design, "Open questions", for the full list (score
semantics, persistence across versions, applied-item marking, latency
tolerance, chips overlap, citation check scope).
