# SIM-238: Drafting Assistant — verify every judgment and section cited in a draft

- **Jira:** SIM-238 (Story)
- **Owner:** product owner (drafting)
- **Status:** draft
- **Target branch flow:** feature/SIM-238-draft-citation-check → development → staging → main
- **Depends on:** SIM-230 (draft review, merged). Coordinates with SIM-234
  (review as editor comments, in progress; its specs are read only here).

## Problem
A lawyer files or sends what the Drafting Assistant produced. If the draft
cites a judgment that does not exist, gives a real case the wrong citation,
or cites a section that is not in the act (or an act that has been
superseded), that is the most serious error a draft can carry. It goes before
a court or an opposing party under the lawyer's name.

The service already checks citations in two panels:
- Case Laws sets `citationVerified` by finding the citation string in the
  fetched judgment (`_citation_in_text`, `app/socket/handlers/case_laws.py`);
- Applicable Laws sets `registerStatus` per row (`check_provision` /
  `annotate_law_rows`, `app/statutes/register.py`).

Drafts get neither. The only citation check on a draft today is SIM-230's
`citation` free check, which counts *decorative statutory* citations in
correspondence (`_unsupported_draft_citations`); it never asks whether a
citation is real. The lawyer has to look up every judgment and section by
hand.

## Goal
After every draft or revision, every judgment citation and statute-section
reference in the draft is checked, and each problem appears as a SIM-230
review suggestion (and, once SIM-234 is on, as a comment on that citation in
the Word file). The check never delays the draft beyond a fixed budget and
never makes it fail.

## Scope
- In:
  - runs inside the SIM-230 review of every draft delivered by
    `_render_and_attach` (first draft, suggested/blank draft, every
    revision), behind **new** flag `DRAFT_CITATION_CHECK_ENABLED`;
  - **deterministic extraction** of judgment citations (case name when
    present, plus the citation string) for these forms: `(YYYY) N SCC NNN`
    (including bracketed series such as `SCC (Cri)`), `YYYY SCC OnLine <court> NNN`,
    `AIR YYYY <court> NNN`, `(YYYY) N SCR NNN` / `[YYYY] N SCR NNN`, Supreme
    Court neutral citations `YYYY INSC NNN`, High Court neutral citations
    `YYYY:DHC:NNNN` (and the same `YYYY:<CODE>:NNNN` shape for other High
    Courts);
  - **deterministic extraction** of section references: `Section N`,
    `Sections N and M`, `s. N`, `u/s N`, with the act named in the same
    reference (`of the X Act[, YYYY]`, or an abbreviation the register
    knows such as BNS/BNSS/BSA/CPC/NI Act);
  - **judgment check** against Indian Kanoon through the existing search and
    fetch code (`scrape_indiankanoon`, `fetch_judgment_text`), with Vertex AI
    Search (`search_indiankanoon` in `app/search/vertex_ai_search.py`) as the
    fallback. Statuses: `verified`, `name_mismatch`, `not_found`,
    `could_not_check`;
  - **section check** with `check_provision`, reported with the
    applicable-laws statuses: `invalid` (including omitted sections),
    repealed act, superseded code (IPC/CrPC/Evidence Act);
  - problems become SIM-230 suggestions in the existing `citation` category,
    `source="check"`: **high** for `not_found` and `invalid`; the other
    severities are in the design;
  - never blocking: bounded timeout, a per-citation-string cache, and a
    process-wide rate limit on requests to Indian Kanoon;
  - Vertex AI Search queries metered as `searchQueries` (already recorded at
    the call site);
  - **optional, default off**: a metered model pass that finds citation
    strings the patterns missed (fallback only; **new** flag);
  - when SIM-234 has landed: each problem is anchored on the citation's own
    text in the Word file;
  - docs: drafting feature page, socket contract note (meaning of the
    `citation` category widens), CHANGELOG.
- Out (explicitly not doing):
  - **sending case names to Indian Kanoon or Vertex.** Only the citation
    string leaves the service; a case cited by name alone (no reporter
    citation) is not looked up (see Open questions);
  - checking that a judgment *supports the proposition* it is cited for, or
    is still good law (overruled, stayed);
  - reporters other than the list above (Cri LJ, ILR, JT, SCALE, MANU ids,
    tribunal reporters) — reported in the log as "unrecognised", no item;
  - auto-correcting a citation or a section; suggestions only;
  - checking `Order`/`Rule`/`Article`/`Schedule` references (the register
    deliberately does not: `_NOT_A_SECTION`);
  - a new socket event, a new `draftReview` field, or a new suggestion
    category;
  - changing the Case Laws or Applicable Laws panels, or adding a global
    rate limiter to their Indian Kanoon calls (open question);
  - checking translated drafts, finalize re-exports and
    `draft_file_build_request` builds (as SIM-230);
  - persisting the citation cache across restarts.

## Users and surfaces
- Drafting Assistant chat: `user_message_request` with
  `chat_type = DRAFTING_ASSISTANT` → `_handle_drafting_assistant_message`
  (`app/socket/handlers/chat.py`) → `DraftingAgent._render_and_attach`
  (`app/langgraph/drafting_agent.py`) → `review_draft`
  (`app/langgraph/draft_review.py`).
- Outbound `ai_response.draftReview.suggestions[]` (existing field, existing
  `citation` category; more items, no shape change).
- The Word file behind `draftDocument.downloadUrl`, once SIM-234 is on.

## Constraints
- [x] Changes a socket payload: **no shape change**. `draftReview` gains more
  items of the existing `citation` category, including `high` severity ones
  (SIM-230 only ever emitted `citation` as `low`). The frontend and backend
  must be told that the category's meaning widens.
- [ ] Role-dependent behaviour: no. A citation is real or not whatever the
  role; the check is role-blind and runs after the turn's role is resolved.
- [x] Touches personal data: citation strings taken from the draft are sent to
  third parties (Indian Kanoon, Vertex AI Search). Case names are **not**
  sent. Suggestions quote the citation back to the lawyer; nothing is logged
  but counts.
- [x] Adds a paid call: Vertex AI Search fallback queries (`searchQueries`),
  and, only if its flag is on, one model call for fallback extraction. The
  Indian Kanoon scrape is not billed.
- [x] Indian-law output: superseded codes (IPC/CrPC/Evidence Act) are
  flagged, with the successor section where the register maps it, never
  recommended as current law for facts after the new codes took effect.
- [x] Shared workspaces: a `view` collaborator gets the citation suggestions
  without `applyInstruction` (existing SIM-230 stripping; no new code).

## Success measure
- Every delivered draft with the flag on logs exactly one
  `draft_citation_check …` line (counts and codes only; fields in the design).
- Share of judgment citations ending `could_not_check` (timeout, rate limit,
  source error) below 10 % at p50 per draft, from that line.
- No change to SIM-230's `draft_review … ms=` p95 beyond the AI layer's own
  bound (the check runs alongside it).
- Before enabling in production: on a labelled set of real public citations
  (kept out of the repo) the `not_found` false-positive rate is 0 and the
  `name_mismatch` false-positive rate is below 5 % (manual, see AC).

## Open questions
See the technical design, "Open questions" (name-only citations, severity of
`name_mismatch` and `could_not_check`, global rate limit, Indian Kanoon terms
and API, SIM-234 anchor rule, effect on `status`).
