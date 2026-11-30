# SIM-229: Drafting Assistant: compare two draft versions side by side

- **Jira:** SIM-229 (Story, label `needs-human-review`)
- **Owner:** product owner (drafting)
- **Status:** draft
- **Target branch flow:** feature/SIM-229-draft-compare → development → staging → main
- **Note:** `specs/*/SIM-229-template-page-numbers.md` belong to an earlier,
  unrelated change that reused this number. They are not part of this story.
- **Depends on:** SIM-219 (signed link to a stored draft version,
  `fetch_base_docx`, `digest_matches`), SIM-220 (word-level diff engine in
  `app/processing/docx_track_changes.py`), SIM-216 (event pattern of
  `draft_file_build_request`).

## Problem
The backend keeps every saved version of a draft, but a lawyer cannot see
what changed between two of them. To check what a colleague, the client or
the AI changed between, say, v2 and v5, the lawyer has to read both versions
in full. A changed amount, date, party name or relief is easy to miss, and
missing one in a court filing or notice is costly.

## Goal
The lawyer picks any two saved versions of a draft and sees them side by
side, aligned section by section, with each change highlighted at word
level. A short AI summary lists the changes that matter legally. The
comparison itself is deterministic. It still arrives when the summary fails.

## Scope
- In:
  - **new** inbound event `draft_compare_request` (backend → AI) and **new**
    outbound event `draft_compare_response` (AI → backend);
  - each side is a stored version given by signed link (`version`, `url`,
    `sha256`), or as inline text with a size cap;
  - a two-column comparison: blocks aligned section by section, word-level
    highlight spans per side, and counts (inserted, deleted, changed,
    unchanged);
  - an optional AI summary: one billed model call over the changed blocks
    only. It flags changes to parties, amounts, dates and reliefs, and
    clauses added or removed. It adds no facts;
  - always answers, including on errors (`base_unreadable`,
    `digest_mismatch`, `too_large`, plus the codes the design adds);
  - a re-sent `requestId` gets the same answer and is not run again;
  - reuse of the existing diff engine and revision-base fetch, with no
    change in tracked-changes behaviour (SIM-220).
- Out (explicitly not doing):
  - storing draft versions on the AI side. The backend owns version history,
    and the AI keeps nothing after the replay window;
  - the frontend side-by-side view;
  - detecting moved paragraphs. A moved block shows as deleted in one place
    and inserted in another (open question);
  - comparing formatting (bold, italic, styles, layout). Only text is
    compared;
  - comparing headers, footers, footnotes, comments or tracked-change marks
    inside a version;
  - comparing more than two versions at once, or a version against the
    chat's unsaved draft;
  - writing anything to the workspace (panels, caches, drafting session).

## Users and surfaces
- Backend → AI: `draft_compare_request`.
- AI → backend: `draft_compare_response`.
- Lawyer: a "Compare versions" view in the Drafting Assistant (frontend,
  out of scope).
- No `document_feature_response`, no `workspace:refresh`, no `ai_response`.

## Constraints
- [x] Changes a socket payload: two **new** events. No existing payload
  changes. The backend and frontend must agree on the contract before
  release.
- [ ] Role-dependent behaviour. The comparison and summary are neutral
  descriptions of text changes, like chat. They do not depend on the
  workspace role (see design, "Role gate").
- [x] Touches personal data and the workspace purge: draft text is case
  content. It is never logged. The cached answer (which holds draft text) is
  keyed by workspace so the purge sweep erases it. A deleted case is refused.
- [x] Adds a paid call: one model call per comparison when the summary is
  requested and there are changes. It is metered, billed to the workspace
  and reported in `metadata`.
- [ ] Indian-law output. The summary describes changes and does not cite
  law.
- [ ] Shared workspaces. The event is read-only and writes no workspace
  state, so a `view` collaborator may compare. The backend gates who sees
  the view.

## Success measure
- Every `draft_compare_request` with a readable `requestId` gets exactly
  one `draft_compare_response`. A re-send gets a replay of that answer.
- One `draft_compare status= error= … summary= delivered= duration=` log
  line per comparison, so error codes, summary failure rate and latency can
  be counted after release.
- An `llm_call` line with feature `draft_compare` and route key
  `draft_compare_summary` for each summary. Its cost appears in the
  response `metadata` and in the workspace's running total.
- `tests/test_docx_track_changes.py` passes unchanged after the helper
  extraction.

## Open questions
1. Backend: the largest .docx and the largest inline text per side the
   backend will send. The design caps each side at
   `DRAFT_BASE_MAX_BYTES` (25 MB file) and **new**
   `DRAFT_COMPARE_MAX_CHARS` (500,000 characters of text).
2. Backend: the largest Socket.IO message it accepts from the AI
   (`maxHttpBufferSize`, 1 MB by default in Socket.IO servers). The design
   refuses a response over **new** `DRAFT_COMPARE_MAX_RESPONSE_BYTES`
   (900,000) with `too_large`.
3. Product/frontend: must moved paragraphs be shown as moves? Not in this
   story; today they show as a deletion plus an insertion.
4. Backend: is a stored version ever saved with open tracked changes or
   comments? The design compares the visible body text as stored and does
   not refuse such a file (see design, open questions).
5. Backend: does the backend need error codes beyond the three in the
   ticket? The design adds `invalid_request` (bad payload, deleted case) and
   `timeout`.
6. Product: should the summary be on by default (`summarize` default
   `true`, as in the plan)?
