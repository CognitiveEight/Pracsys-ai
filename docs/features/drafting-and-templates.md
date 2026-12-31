---
title: Drafting and templates
type: feature
repo: Pracsys-ai
owner: AI team
status: current
audience: everyone; engineers below "For engineers"
last_verified: 2026-10-21
jira: SIM-113
related_flows:
  - Evidence to analysis panels
  - Transfer a workspace to another owner
other_side:
  backend: https://simplertoday.atlassian.net/wiki/spaces/PRACENG/pages/5242901
  lawyer app: https://simplertoday.atlassian.net/wiki/spaces/PRACENG/pages/4391021
related_specs: []
---

# Drafting and templates

## In plain words

Administrators keep one Global Template Library for the whole platform:
notices, applications, petitions, letterheads and court formats (SIM-58 /
SIM-173). Lawyers no longer have templates of their own. The AI service reads
each template when an admin uploads it and works out its structure, tone and
the blanks it needs filled; the admin can approve or adjust that reading before
publishing. For each case, the Drafting Assistant suggests four to six
documents the lawyer is likely to need next, and says which published templates
fit each one, with a match percentage. The lawyer can start a draft
from a suggestion, from a template, or as a fully custom AI draft with no
template. The assistant then works through a conversation: it asks for what is
missing, fills what it can from the case evidence, and produces the draft. When
a template is available, the draft also comes back as a Word file in the
template's own formatting.

## Who uses it

- Lawyers building drafts for a case, from the published global templates.
- Administrators publishing, versioning and retiring templates in the admin
  panel.

## What the user sees

A Drafting Assistant panel with suggested drafts, each with its matching
templates. A blueprint approval screen in the admin panel for each new global
template. A drafting chat
that asks questions, then shows the draft with a download link and, under it,
a readiness score and a short list of what is still needed (SIM-230; with
SIM-234 on, the same list is in the Word file as editor comments and the chat
shows a one-line pointer to the editor instead), each
with a one-click apply that produces the next version. The advocates on
record (name, enrolment number, chamber address and so on) are filled in
from the firm's advocate directory; when the case has no list yet, the chat
asks once which advocates should appear (SIM-237). See the lawyer
app page in `other_side`.

## How it works

1. **Global template library sync.** Admins publish versioned templates; the
   backend sends `global_template_sync` once for the platform (no `userId`):
   - `published`: the template becomes the current version. A new file is
     downloaded, its text extracted (scanned templates are OCR'd), its type
     classified and profiled; the same file hash reuses the earlier extraction,
     and the same version and hash again is a no-op. An approved blueprint in
     `formatting.blueprint` is stored as authoritative. A preset (no file) is
     stored for use at Word export.
   - `retired`: never suggested again; a draft already started from it keeps
     working.
   - `deleted`: a never-published draft is erased.
   The per-lawyer `template_sync` / `template_sync_response` /
   `request_template_sync` events are no longer handled.
2. **Template profiling.** `request_blueprint_proposal` (on admin upload or
   "Re-profile"; `scope: "global"`, no `userId`) profiles the draft template,
   which is never suggested before it is published. The service replies
   `template_blueprint_proposal` with `scope: "global"`, the request's
   `fileHash` and no `userId`: the variables it found, tone, filing context
   and outline, or `status: "failed"`.
3. **Warm library.** Templates live in process memory only. On every connect
   the service emits `request_global_template_sync` and applies the
   `global_template_sync_response` snapshot as a full replace: anything held
   that it omits is retired. `ensure_templates_synced` waits (bounded) for that
   snapshot before matching.
4. **Suggested drafts.** After a run, the agent builds 4-6 suggestions from the
   case summary, laws, strategy, analysis and dates, and pre-matches each
   against the published global templates. The panel goes out as
   `document_feature_response` with `featureType: drafting_assistant`. Each
   card carries `{title, relevance, description, matches[]}`; each match is
   `{templateId, templateName, category, matchPercent}`; `matches` is `[]`
   when nothing fits.
5. **Library changes heal the panel.** When the template count changes, cards
   that already have a live match stay frozen. Unmatched cards are re-matched,
   and cards matched to a retired or deleted template are demoted and
   re-matched.
6. **Drafting chat.** A `user_message_request` with
   `chat_type: DRAFTING_ASSISTANT` goes to the drafting agent, not the general
   chat. The session is keyed by `actionableId`. A kickoff needs an explicit
   `templateId` or `suggestedDraftId`; a greeting alone never starts a draft.
   A draft keeps the `templateVersion` it started from, fetched from
   `templateUrl` when that version is not held.
   `draftMode: custom` ("Custom AI Draft") skips all template lookup and drafts
   from the case alone. Each reply carries `draftStatus` (analyzing,
   gathering_info, ready, revising), `openQuestions` and, when ready,
   `draftDocument` (Markdown).

   **Revising the lawyer's latest version (SIM-219).** The backend stores
   every version as a .docx, including the lawyer's edits made in the editor.
   When a drafting turn carries `latestVersion` `{version, url, expiresAt,
   openChanges, sha256}` (or the earlier `baseDocumentUrl` / `baseVersion`),
   the agent reads that file once, before any model call
   (`app/processing/draft_revision_base.py`):
   - tracked changes or comments still open (`docx_review_state.py`, the
     contract's list) → **SIM-245: revised anyway.** The pending changes are
     accepted first (`docx_accept_changes.py`: insertions kept, deletions
     removed, formatting-change records dropped; main text, headers,
     footers, footnotes and endnotes), every lawyer comment and reply is
     kept in the delivered file (`docx_lawyer_comments.py`: on its text when
     that still exists, else on the first body paragraph), and the reply ends
     with "N pending changes were accepted before revising." A file whose
     changes cannot be accepted is refused as `base_unreadable`. With
     `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED=false` the SIM-219 refusal
     comes back: `latestVersion.openChanges` true refuses with `open_changes`
     before any download (no counts), and open changes in the file refuse
     with `draftRefusal.code: "open_changes"` and the counts;
   - no link, link failed or expired, file too large, SHA-256 different from
     `latestVersion.sha256`, or not a .docx → refused with `base_unreadable`.
     The AI's own copy is never used instead;
   - otherwise the body is read back into the drafting Markdown
     (`docx_markdown.py`: headings, GFM tables, lists, bold/italic, line
     breaks) and replaces the session's draft, so the revision is vN+1 of the
     lawyer's vN. `draftDocument` echoes `draftId` and `baseVersion`.

   A refusal makes no model call, sends no `draftDocument`, and keeps
   `draftStatus: ready`. Turns without `latestVersion` or `baseDocumentUrl` behave as before.
   One `draft_revise_from_base outcome= tracked= comments= chars=` line is
   logged per turn that carries a base (counts only; the link is never
   stored, and logged only without its query string).

   **Revisions as tracked changes (SIM-220, `DRAFT_REVISIONS_AS_TRACKED_CHANGES`,
   default off).** On a revision built from the lawyer's file, the AI returns
   that same file with its edits as Word tracked changes (author
   "SimplerToday AI"), so the lawyer accepts or rejects them in the editor.
   `app/processing/docx_track_changes.py` lines up the file's paragraphs and
   tables with the Markdown the model saw and with its revision (difflib on
   blocks, then words) and writes only the differences: changed words as
   `w:del`/`w:ins` with the neighbouring run's formatting, new and removed
   paragraphs and table rows with their marks. Everything else keeps its XML;
   other parts of the file are copied byte for byte. No model call is added;
   the revision prompt gains one instruction to copy untouched text verbatim.
   The file falls back to the clean rebuild (and `trackedChanges` is absent)
   when the revision changed more than `DRAFT_TRACKED_CHANGES_MAX_CHANGED_RATIO`
   (0.4) of the blocks (the reply then says so), when a table's columns
   changed, or when a changed paragraph holds a field, drawing or content
   control. One `draft_tracked_changes outcome= inserted= deleted=
   changed_blocks= unmatched= reason=` line per revision.
7. **Word export.** First, the draft Markdown is normalised
   (`app/processing/draft_markdown.py`, SIM-202). Table rows are joined and
   given a separator. `\<Label\>` becomes `<Label>`. Headings deeper than
   `###` are lowered and `---` rules are dropped. The draft is then rendered
   to DOCX:
   - **With a template:** it is filled in place in the original file. If the
     filled file lost tables or sections the draft has, the full draft is
     rendered in the template's styles instead.
   - **With no template:** default styles are used.

   The renderer emits:
   - real Word tables (bold repeating header row, columns sized to fit the
     page);
   - nested lists;
   - styled headings 1–6;
   - a page break before schedules, annexures and the execution page;
   - yellow-highlighted `<Label>` placeholders;
   - line breaks inside signature blocks.

   **The lawyer's chosen format is applied last (SIM-217).** The
   `formatLayout` sent with every drafting message (court or letterhead) is
   applied to the rendered file by `app/processing/draft_format.py`
   (`apply_format_layout`), on every route: template fill, `llm_diff`,
   heuristic fill, skeleton clone and defaults. Its page settings override
   the template's and the SIM-208 standard layout; a letterhead replaces the
   header and footer; a court block is inserted at the top unless the draft
   already starts with it. Letterhead images are fetched once by
   `app/processing/format_images.py`; a failed image is skipped. A formatter
   failure uploads the unformatted file. One `draft_format applied type= …`
   line (counts and enum values only) is logged per export. The function
   works on any .docx, so it can later re-apply a format to a lawyer-edited
   file.

   The file is uploaded to cloud storage and its link is returned as
   `draftDocument.downloadUrl`, with `docxStatus` and `placeholderCount`.
   One `docx_export route= tables= placeholders= leftover_markup=` line is
   logged per export. `DRAFT_MARKDOWN_NORMALIZE=false` turns off the
   normaliser and the template structure check.
8. **Template fidelity (SIM-203, off by default).** Package
   `app/processing/template_fidelity/`.
   - **`TEMPLATE_FIDELITY_INGEST`.** A PDF, scanned PDF or photo template is
     rebuilt as a clean, editable .docx from its measured format. That
     covers fonts, sizes, emphasis, alignment, indents, numbering labels,
     spacing, tables, letterhead and logo, header/footer, page numbers and
     margins.
     - A text PDF is read from its own spans.
     - A scan is read from Vision OCR word positions plus pixel
       measurements.
     - `TEMPLATE_SCAN_VISION` adds one Gemini vision call per page, for
       tables and the font family.
     - On any failure, pdf2docx runs as before.
   - **`TEMPLATE_FILL_V2`.** At export the draft is written *into* the
     template.
     - The model sees an ID for every paragraph, row and cell, and returns
       operations (`replace`, `insert_after` with `like`, `add_row`,
       `delete`).
     - The operations are applied in place, so each edit keeps that
       paragraph's own format, new clauses copy their sibling's format, and
       the header and footer are never touched.
     - On any failure, the `llm_diff` chain runs.
   - Logs: `template fidelity built …` and `template_fill ops= applied= …`
     (counts only).
9. **Rebuild Word file (SIM-216).** `draft_file_build_request` builds a
   .docx from a draft the backend already stores ("Rebuild Word file", and
   the first Word file of an older draft) with the request's `formatLayout`
   applied, and always answers `draft_file_build_response` (`status: ok`
   with `downloadUrl`, or `status: error` with `errorCode`).
   - `format: "markdown"` goes through the normaliser; `format: "html"` (the
     in-app editor) is first converted to the same Markdown
     (`app/processing/draft_html.py`: headings, bold/italic, nested lists,
     tables, line breaks; scripts, styles and unknown tags dropped, no
     attributes kept).
   - Same renderer as the chat (`DraftingAgent.build_docx_from_text` →
     `_render_draft_docx`): the template when `templateId` is given and
     held, else the standard layout for the title. Uploaded through
     `upload_draft_docx`, so the purge reaches it.
   - Idempotent on `requestId` (in flight: swallowed; answered: replayed
     for 10 minutes). Capped by `DRAFT_DOCX_BUILD_TIMEOUT_SECONDS` (120).
     A deleted case is refused and its pending purge is not revoked. Stop
     does not cancel it.
   - One `draft_docx_build status= reason= format= route= template= chars=
     placeholders=` line per build; never the title, text or link.

### Review suggestions after every draft (SIM-230)

Every draft delivered by `_render_and_attach` (first draft, suggested or
blank draft, every chat revision) is reviewed by
`app/langgraph/draft_review.py`, and the result goes out as
`ai_response.draftReview` next to `draftDocument`:

1. **Free checks** (no model call, at most one item each): unfilled
   placeholders (labels only; `<check total>` markers are counted under
   totals), required template fields with no value (asked with the
   template's own question), template outline sections missing, decorative
   citations in correspondence (the existing check, now shown), wrong table
   totals, and, only without a template outline, the standard parts of the
   draft's family (prayer, verification, signature block, date/place,
   annexure index for a court filing; verification, deponent, date/place for
   an affidavit; signature and date/place for a notice; execution with
   witnesses for an agreement).
2. **AI review**: one routed, metered call (`task="draft_review"`) that runs
   alongside the Word export, bounded by `DRAFT_REVIEW_TIMEOUT_SECONDS`
   (45 s). It lists missing legal requisites, facts in the case brief the
   draft does not use, annexure gaps, inconsistencies and formatting, framed
   for the workspace role under Indian law. Code drops unknown categories,
   over-long text, repeats of a free check, a `missing_fact` whose quote is
   not in the case brief, and anything past 8 items.
3. **Score** = 100 minus 15 per high, 7 per medium, 3 per low item (code,
   not the model). `status` is `complete` when the AI review returned,
   `partial` otherwise (off, non-English draft, over 120,000 chars, timeout,
   error, block, unparseable).

Apply: the frontend sends a suggestion's `applyInstruction` back as the next
message and the normal revision path makes version N+1 (with its own
review). Translations and finalize re-exports get no review. Switches:
`DRAFT_REVIEW_ENABLED` (field off), `DRAFT_REVIEW_AI_ENABLED` (free checks
only, no model call). Log: one `draft_review suggestions= deterministic= ai=
dropped= source= status= ai_status= score= ms=` line per delivered draft;
never the draft or suggestion text.

### Review suggestions as comments in the editor (SIM-234)

Behind `DRAFT_REVIEW_DOCX_COMMENTS_ENABLED` (default **false**; turn it on in
an environment only after the backend side below is live there), the review
is also written into the delivered Word file as comments by
`SimplerToday AI`, so ONLYOFFICE highlights the text each suggestion is about
and lists them in its comments panel
(`app/processing/docx_review_comments.py`, pure, lxml/zip level):

- one comment per suggestion (`HIGH: <title>` then the detail; never the
  `applyInstruction`), and one `HIGH: Unfilled placeholder` comment per
  unfilled placeholder occurrence (`<Label>` and the blank forms, not
  `<check total>` markers). The `placeholder` suggestion gets its own comment
  only when no occurrence comment was placed. A safety limit of 500 comments
  per file guards against a broken template (one count-only WARNING);
- anchoring: AI items on an internal `anchor` quote the review model may
  return (validated against the draft, popped before the review is stored or
  emitted), then their `location` heading; `totals`, `citation` and
  `missing_field` on their marker (a SIM-238 citation item on its own
  citation text: an item carrying an internal anchor keeps it, whatever its
  source); anything else, or an anchor not found, on
  the first body paragraph. Exact match first, then a normalised one; runs
  are never split for these (SIM-239 fact comments split a run so the
  comment covers only the fact); markers never go inside `w:ins`/`w:del`;
- ordering: the export waits for the review just before its upload
  (`finalize_docx` hook), so the file is uploaded once, with its comments. A
  self-check, or any failure, ships the file without comments;
- `draftReview.inDocument: true` when the delivered file carries them; the
  frontend then shows one line pointing to the editor instead of the card;
- the AI's own comments are not open review state (tracked changes still
  are, whatever their author), and they are stripped from the lawyer's file
  before a tracked revision is written into it (`draft_revision_base`). The
  same algorithm (`strip_ai_review_comments`) is the reference for the
  backend's clean download; fictional fixtures in
  `tests/fixtures/ai_review_comments/`.

Translations, finalize re-exports and `draft_file_build_request` rebuilds get
no comments. Logs: one `draft_review_comments outcome= placed= suggestions=
placeholders= anchor_quote= anchor_location= anchor_marker= fallback=
limit_hit= in_document= ms=` line per delivered draft with the flag on, and
`draft_review_comments_strip removed= kept_replies= outcome=` per revision
base; counts only.

Backend (needed before the flag goes on): the open-changes scanner exempts
only `w:comment` by exactly `SimplerToday AI`; that display name is reserved;
a clean download built with the contract's "Removing AI review comments";
`draftReview.inDocument` passed through its review sanitiser. Frontend: the
one-line note and the clean-download action.

### The source of every date and amount (SIM-239)

Behind `DRAFT_SOURCES_ENABLED` (default **false**), every English draft or
revision lists where each of its dates and amounts comes from
(`app/rag/draft_sources.py`, deterministic, no model call):

- **Facts.** A date with day, month and year (`12.03.2024`, `12/3/24`,
  `12th March 2024`, `12th day of March, 2024`, `March 12, 2024`,
  `12-Mar-2024`, ISO; numeric dates day-first; `31.02.2024` is no date) and a
  rupee amount of at least 100 with a marker (`Rs.`, `₹`, `INR`, `Rupees`)
  or a lakh/crore unit. Not facts: placeholders and blanks, `<check total>`
  markers and table total rows, the sections under a prayer, verification or
  signature heading, `Date:`/`Place:` lines, a sentence citing a judgment,
  SIM-237 advocate tokens, today's date (Asia/Kolkata), bare years, section
  and paragraph numbers, amounts in words. At most 200 per draft.
- **Matching.** Against the passages the panel attribution already holds
  (`attributor_for`, cached per evidence version): every date and figure of
  each passage is read once into an index (dates in every form
  `page_kinds.date_forms` writes, plus "12th day of March, 2024"; figures as
  `contains_figure` reads them, plus lakh/crore). The passage whose sentence
  shares most words with the draft's sentence wins; an index, list of dates
  or synopsis page only when nothing else has the fact. Statuses: `found`
  (a `Citation`-shaped `source` with page, sheet/row or audio timestamp and
  a verbatim quote), `provided` (the value is in the lawyer's chat answers),
  `not_found`. Presence only: a date found but attached to the wrong event
  is still `found`.
- **Delivery.** `ai_response.draftSources`, stored as `last_draft_sources`
  in the drafting session and echoed for the same version. Any `not_found`
  adds one `unsourced_fact` review item (medium, counts only). Runs
  alongside the export and the review, in a worker thread, bounded by
  `DRAFT_SOURCES_TIMEOUT_SECONDS` (8 s); a timeout or error ships the draft
  without sources. With SIM-234 on and `DRAFT_SOURCES_DOCX_COMMENTS_ENABLED`,
  each fact also gets a Word comment (`Source: Annexure n — file, page p` or
  `MEDIUM: Not found in the case documents`; never a quote), placed on its
  n-th occurrence after the suggestion and placeholder comments, within the
  500 limit.
- **Logs.** One `draft_sources facts= found= provided= not_found= excluded=
  capped= avoided_fallback= outcome= ms=` line per delivered draft with the
  flag on; counts and codes only.

Backend: accept the `unsourced_fact` category in `draft-review.util.ts`,
pass `draftSources` through and store it with the version. Frontend: mark
each fact in the draft view, show its source on hover or click and open the
document at the page, row or timestamp.

### Every judgment and section cited in a draft, checked (SIM-238)

Behind `DRAFT_CITATION_CHECK_ENABLED` (default **false**; leave it off until
the labelled live check in the acceptance criteria is signed off), every
English draft or revision has its citations checked inside the SIM-230
review (`app/langgraph/draft_citation_check.py`):

- **Extraction** (deterministic): judgment citations in the forms
  `(YYYY) N SCC NNN` (with an optional series such as `(Cri)` or `(L&S)`),
  `YYYY SCC OnLine <court> NNN`, `AIR YYYY <court> NNN`, `(YYYY) N SCR NNN` /
  `[YYYY] N SCR NNN`, `YYYY INSC NNN` and High Court neutral citations
  `YYYY:<CODE>[-BENCH]:NNNN`; dots and Markdown emphasis do not matter, each
  citation is checked once, with the nearest `A v. B` before it as its case
  name. Nothing inside a URL, a placeholder or a `<check total>` marker.
  Other reporters (Cri LJ, ILR, JT, SCALE, MANU) are only counted. Section
  references (`Section N`, `Sections N, M and P`, `s. N`, `Sec. N`, `u/s N`)
  are checked only when their clause names the act (`of the X Act, YYYY`,
  `, X Act`, or an abbreviation the register knows: BNS, IPC, CPC, NI Act, …).
- **Sections** against the statutory register and the India Code section
  index (`check_provision`): not in the act or omitted is `invalid` (high);
  a repealed act (medium, names what repealed it); IPC, CrPC or the Evidence
  Act is superseded (medium, names the mapped BNS/BNSS/BSA section and asks
  whether the facts precede the new codes). Unknown acts and verified
  sections give no item.
- **Judgments** against Indian Kanoon: a search for the quoted citation
  string, then up to two judgment pages fetched and compared on the
  citation's fields in every rendering known for the reporter (Indian
  Kanoon prints `AIR 2034 SC 812` as `2034 AIR 812`), then the case name
  against the judgment's title. Vertex AI Search is the fallback when Indian
  Kanoon answered without a match. `verified` (no item), `name_mismatch`
  (medium), `not_found` (high; only when every source answered) and
  `could_not_check` (source failed, rate limit, timeout, or past the cap of
  15 judgments; one grouped low item without `applyInstruction`). **Only
  the citation string leaves the service**, never a case name or draft text.
- **Bounds.** Runs concurrently with the AI review, under its own
  `DRAFT_CITATION_CHECK_TIMEOUT_SECONDS` (20 s); unfinished lookups are
  `could_not_check` and the draft is never held further. Indian Kanoon
  requests are rate limited process-wide
  (`DRAFT_CITATION_KANOON_MIN_INTERVAL_SECONDS`, 1 s;
  `DRAFT_CITATION_KANOON_MAX_CONCURRENCY`, 2) and paused for 60 s after a
  429/503, when lookups go to Vertex only. Results are cached per citation
  in memory (found 7 days, not found 1 day, at most 2,000; never
  `could_not_check`); the name is re-compared per draft.
- **Items.** Category `citation`, `source: check`, at most 8 per draft plus
  one folded item; instructions ask the lawyer for the right citation and
  never propose one. With SIM-234 on, each becomes a Word comment anchored
  on the citation's own text.
- **Optional model pass** (`DRAFT_CITATION_MODEL_EXTRACT_ENABLED`, default
  false): one metered call (`task="draft_citation_extract"`) when a case name
  has no recognised citation; it may only point at verbatim draft text that
  parses as a citation.
- **Cost and logs.** Vertex queries are billed as `searchQueries` in the
  turn's `metadata`; the Indian Kanoon scrape is free. One
  `draft_citation_check judgments= sections= verified= name_mismatch=
  not_found= unchecked= invalid= superseded= repealed= unrecognised= no_act=
  cache_hits= kanoon_requests= vertex_queries= rate_limited= model_extract=
  items= timeout= skipped= ms=` line per checked draft; counts and codes only.

Backend: the `citation` category now also carries high and medium items;
`draft-review.util.ts` must not filter severities per category. Frontend: no
change needed (no new category or field).

### Advocates on record from the firm's directory (SIM-237)

Behind `ADVOCATE_PROFILE_FILL_ENABLED` (default **true**; nothing changes
until the backend sends the fields), each drafting message may carry the
case's ordered `advocatesOnRecord`, the owner's chamber `advocateDirectory`
(only when there is no list) and the sender's own `assistingAdvocate`
(`app/processing/advocate_fill.py`, pure):

- **Fill in code, by a label table.** `<Advocate Name>`, `<Enrolment No.>`,
  `<Bar Council>`, `<Advocate Mobile>`, `<Advocate Email>`, `<Chamber
  Address>`, `<Advocate Designation>`; a number picks the entry
  (`<Advocate Name 2>`, `<Co-counsel Name>` = entry 2); `<Senior Advocate>`
  and `<Advocate-on-Record>` pick by designation; `<Through>`, `<Assisted
  by>`, `<Junior Counsel Name>` take `assistingAdvocate`; `<Advocate
  Details>` on its own line becomes the whole block. Also `[..]`, `{{..}}`
  and labelled blanks (`Enrolment No.: ____`). Labels for the parties'
  advocates, clients, signatories, notaries, firms and witnesses are never
  filled, nor are bare `Name`/`Email`/`Mobile`. A slot with no matching
  entry or value stays a placeholder, so the review still lists it. No
  fallback to the person asking.
- **Where it runs.** After the render and before the previous version's
  values are restored, again after the totals check, on a translated draft,
  and on the Word file's own placeholders (headers and footers included)
  before SIM-234's comment step. Never on a tracked revision (the Markdown is
  already filled, so the name arrives as an AI tracked insertion) and never
  over text the lawyer typed. Earlier versions are not refreshed.
- **Ask once.** With no list and a non-empty directory, a template kickoff
  that needs an advocate, or any blank/suggested kickoff, adds one Critical
  open question, `id: "advocates_on_record"`, listing the numbered names,
  once per drafting session. The answer ("1 and 3", a full name or a unique
  surname, or "skip") is read in code; a reply that is only a pick never
  reaches the answer mapper. The pick goes back as
  `ai_response.advocatesOnRecordSelected` (not for a `view` collaborator,
  whose pick fills only that turn's draft); the backend saves it only if the
  case still has no list. A skip or an unclear answer closes the question
  with a notice and leaves the slots as placeholders.
- **The review** (SIM-230) gets `profile_filled_keys`, so a template
  variable the fill covered is not a "missing field".
- **No value reaches a model.** Every prompt carrying draft or chat text
  (router, render, re-translation, translate turn, review, answer mapper,
  chips, the export-route prompts) has the values replaced by tokens such as
  `{{onrecord1.name}}` / `{{dir2.email}}` / `{{junior.name}}`, with an
  instruction to copy them exactly; code restores them. Designation and Bar
  Council state are not masked (generic words).
- **Storage and logs.** The values live in the turn only (`_TURN_ADVOCATES`,
  a `ContextVar`). The drafting session keeps the picked directory ids
  (`advocates_on_record_selection`) and one flag
  (`advocates_question_asked`). One `advocate_fill enabled= on_record=
  directory= assisting= asked= selected= filled= tokens_restored=
  docx_filled= excluded= unmatched_advocate= masked= ms=` line per delivered
  draft or asked question; counts only.

Backend (linked ticket): a chamber entity, an encrypted advocate directory,
the workspace `advocatesOnRecord` list, the three fields on `sendMessage`,
saving `advocatesOnRecordSelected` only when the case has no list. Frontend:
a directory screen, "Link to my account", and an "Advocates on record"
picker in case settings.
10. **Compare two versions (SIM-229).** `draft_compare_request` compares
    two saved versions of a draft and always answers
    `draft_compare_response`: the versions aligned block by block, each
    change highlighted word by word, counts, and an optional AI summary.
    - Each side is a stored version by signed link (downloaded once, checked
      against its `sha256`, read with `docx_to_draft_markdown`) or inline
      Markdown / editor HTML. The normaliser is not run: both sides are
      compared as written.
    - The diff (`app/processing/draft_compare.py`) reuses the tracked-changes
      parser, pairing and tokenizer (`app/processing/_md_diff.py`), so
      renumbering and bold/italic are not changes, a figure is one word, and
      a moved paragraph shows as deleted plus inserted.
    - The summary is one metered model call over the changed blocks only
      (route key `draft_compare_summary`, capped at
      `DRAFT_COMPARE_SUMMARY_MAX_CHARS` and
      `DRAFT_COMPARE_SUMMARY_TIMEOUT_SECONDS`). An item naming a figure or a
      name absent from the block it cites is dropped. A failed summary never
      loses the diff (`summaryStatus: failed`).
      `DRAFT_COMPARE_SUMMARY_ENABLED=false` turns the call off.
    - Idempotent on `requestId` (10-minute replay), capped by
      `DRAFT_COMPARE_TIMEOUT_SECONDS` (120). A deleted case is refused and its
      pending purge is not revoked. Stop does not cancel it.
    - One `draft_compare status= error= side= … summary= model_called=
      bytes= delivered= duration=` line per comparison; never draft text,
      spans, summary text, links or digests.

## Rules and limits

- The backend owns the template library. This service only caches it.
- Template work is user-scoped, not case-scoped, so its cost is priced and
  logged but not billed to any case.
- Matches come only from the published Global Template Library (SIM-173),
  the same for every lawyer and firm. A transfer changes nothing about it.
- A retired global template is never suggested, but a draft already started
  from it keeps working, at the version it started from.
- A retired or deleted template must never drive a new draft. Cards matched
  to it are demoted.
- If Word export fails, the Markdown draft still ships without `downloadUrl`.
- The Analysis report download (`analysis_docx_generate_request`) is a
  separate, deterministic export and is not part of drafting.

## What can go wrong

| Situation | What the user sees | What the system does |
|---|---|---|
| AI restarted, template store empty | Suggestions arrive a little later | Requests a full snapshot and waits for it before matching |
| Template OCR finishes after suggestions were built | A card gains a template match later | Library count change triggers a re-match of unmatched cards |
| Matched template deleted | The card shows other matches or none | Card demoted and re-matched against the current library |
| Draft storage bucket not configured (`GCS_DOCX_BUCKET_NAME`, or `AWS_AUDIO_BUCKET` on AWS) | Draft shows, no Word download | Export returns nothing; Markdown still returned |
| Word export fails | Draft shows, no Word download | Returns `draftDocument` without `downloadUrl`; the backend can ask again with `draft_file_build_request` |
| Rebuild requested for a deleted case | Rebuild fails | `draft_file_build_response` `error` / `invalid_request`; the purge stays armed |
| Latest version has pending tracked changes (including the AI's own suggested edits) and/or comments (SIM-245) | The revision, then "N pending changes were accepted before revising."; every comment still in the file | Changes accepted, comments carried; `draft_revise_from_base accepted=` and `draft_lawyer_comments outcome=ok kept= reanchored= fallback=` |
| The same, with `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED=false` | "…including any changes suggested by the AI. Accept or reject them in the editor, then ask again." | `draftRefusal: open_changes` with counts; no model call |
| Pending changes cannot be accepted (SIM-245) | "I could not open the latest version…" | `draftRefusal: base_unreadable` (reason `accept_failed`); no model call |
| Lawyer comments cannot be written into the revised file (SIM-245) | The revision, and a sentence that N comments are still only in the previous version | File delivered without them; `draft_lawyer_comments outcome=failed` |
| Comparison of a deleted case | Compare fails | `draft_compare_response` `error` / `invalid_request`; the purge stays armed |
| Comparison summary fails or times out | Side-by-side view without a summary | `status: ok`, `summaryStatus: failed`; the diff is complete |
| A version's link expired or its digest does not match | Compare fails for that version | `error` / `base_unreadable` or `digest_mismatch`, with `errorSide` |
| Latest version has open tracked changes or comments (including the AI's own suggested edits) | "…including any changes suggested by the AI. Accept or reject them in the editor, then ask again." | `draftRefusal: open_changes` with counts; no model call |
| A tracked-changes revision rewrote most of the draft (SIM-220) | A clean new version, and one sentence saying why | Clean rebuild; `trackedChanges` absent; `reason=too_many_changes` |
| Latest version's link expired or file unreadable | "I could not open the latest version…" | `draftRefusal: base_unreadable`; no model call |
| Draft review times out, fails or is blocked (SIM-230) | The free-check suggestions only | `draftReview.status: partial`; the draft is delivered as usual |
| Review comments cannot be written into the file (SIM-234) | The file without comments, and the review card in chat | Original bytes uploaded; `inDocument` absent; `draft_review_comments outcome=verify_failed\|error` |
| Lawyer replies in an AI comment thread, then asks for a revision (SIM-234) | The revision; the reply is kept as its own thread (SIM-245) | AI comments stripped, the reply carried; with the SIM-245 setting off, `draftRefusal: open_changes` counting the lawyer's comments |
| Case has no advocate list and no directory is sent (SIM-237) | Advocate slots stay placeholders, listed by the review | No question; `advocate_fill on_record=0 directory=0` |
| Lawyer skips the advocate question, or names no one clearly (SIM-237) | A note that the advocate details are left blank | Question closed for the session; slots stay placeholders |
| Word-file advocate pass fails (SIM-237) | The file with the template's advocate placeholders | Bytes kept; `advocate_fill docx pass failed route= error=` |
| Suggestion generation fails | Empty Drafting Assistant panel | Returns an empty list; never blocks case creation |
| Blueprint profiling fails | No approval screen for that template | Per-template failure is logged and skipped |

## For engineers

### Where the code is

- `app/socket/handlers/template_sync.py` — `on_global_template_sync`,
  `on_global_template_sync_response`, `request_global_template_sync`,
  `on_request_blueprint_proposal`, `ensure_templates_synced`.
- `app/socket/handlers/drafting.py` — suggestions panel, re-match on library
  change.
- `app/socket/handlers/chat.py` — `_handle_drafting_assistant_message`.
- `app/socket/handlers/draft_docx_build.py` — `on_draft_docx_build_request`
  (SIM-216); `app/processing/draft_html.py` — editor HTML to draft Markdown.
- `app/socket/handlers/draft_compare.py` — `on_draft_compare_request`
  (SIM-229); `app/processing/draft_compare.py` — the version diff and the
  summary checks; `app/processing/_md_diff.py` — Markdown diff helpers
  shared with tracked changes.
- `app/langgraph/drafting_agent.py` — suggest, ingest, profile, match,
  `handle_turn`, `_export_draft_docx`.
- `app/langgraph/draft_review.py` — review after every draft (SIM-230);
  prompt `DRAFT_REVIEW_INSTRUCTION` / `build_draft_review_prompt` in
  `app/prompts/drafting.py`.
- `app/langgraph/template_store.py` — in-memory template cache: lawyers' own
  libraries plus the Global Template Library (current version, admin drafts,
  older versions pinned by drafts).
- `app/processing/draft_format.py` (chosen court/letterhead format, SIM-217)
  and `app/processing/format_images.py` (its image fetcher).
- `app/processing/docx_template_filler.py`, `app/processing/docx_generator.py`,
  `app/processing/pdf_to_docx.py`.
- `app/prompts/drafting.py`; wire transform `drafting_payload_to_wire` in
  `app/socket/event_utils.py`.

### Events

Inbound: `global_template_sync`, `global_template_sync_response`,
`request_blueprint_proposal` (`scope: "global"`), `user_message_request`
(drafting chat), `workspace_transferred`, `draft_file_build_request`,
`draft_compare_request`.
Outbound:
`request_global_template_sync` (every connect),
`template_blueprint_proposal`, `document_feature_response`
(`drafting_assistant`), `ai_response` (with draft fields),
`draft_file_build_response`, `draft_compare_response`. See
[the socket contract](../contracts/backend-ai-socket-events.md).

### Data

- Templates: process memory only, keyed by `(userId, templateId)`; global
  templates under a reserved owner, keyed by template id and version.
- Draft sessions: the Qdrant workspace state cache (`drafting_session`),
  including the last review (`last_draft_review`, SIM-230) and the last
  draft sources (`last_draft_sources`, SIM-239), erased with the workspace.
  The panel-attribution cache the sources read is cleared by the purge
  (`attribution.forget_workspace`).
- Template DOCX skeletons and generated drafts: cloud storage
  (`GCS_DOCX_BUCKET_NAME`, the same bucket the backend uses for
  `templates/`, `letterheads/`, `avatars/` and `audio/`). AI skeletons under
  `ai-templates/`; on AWS (`STORAGE_PROVIDER=aws`, SIM-319) both are in
  `AWS_AUDIO_BUCKET` (older ones stay under `templates/` and remain readable
  through their stored gs:// URI); generated drafts under
  `drafts/<workspaceId>/<uuid>.docx` (SIM-211), written only through
  `app/storage/draft_files.upload_draft_docx`. The old
  `draft/<userId>/<uuid>-<title>.docx` layout is removed by
  `scripts/cleanup_legacy_draft_files.py`.
- Suggestions: `_workspace_drafting_payload`, re-emitted on reconnect.

### Security

- Download links for generated drafts are short-lived signed URLs
  (`DRAFT_DOCX_LINK_TTL_SECONDS`, default 15 minutes): a hand-off the backend
  copies at once. No draft title in object names. Only `safe_url()` forms are
  logged.
- Drafting chat is not gated by sharing permission: a view-only collaborator
  can run a drafting session. Drafting does not change case panels. A
  view-only collaborator gets `draftReview` without any `applyInstruction`
  (SIM-230).
- The draft review sends the draft and the case brief to the model
  unredacted, as the render does (tech lead decision, SIM-230); only counts
  are logged.
- Advocates' details (SIM-237) are personal data. They appear in drafts but
  never in a model prompt (tokens), a log line or the stored session (ids
  only). A `draft_file_build_request` rebuild works from the stored draft,
  which may hold filled values, without masking (accepted residual).

### Tests that guard it

- `tests/test_global_templates.py` covers the Global Template Library feed,
  global profiling and version pinning.
- `tests/test_draft_html.py` (HTML to Markdown) and
  `tests/offline/verify_docx_build.py` (`draft_file_build_request`) cover
  the Word-file rebuild (SIM-216).
- `tests/test_draft_review.py` and the SIM-230 groups of
  `tests/offline/verify_draft_revise_from_base.py` cover the draft review:
  each free check, the AI layer's validation and fallbacks, storage and
  echo, the handler payload, view collaborators, apply and disconnect.
- `tests/test_docx_review_comments.py`, the SIM-234 tests in
  `tests/test_docx_review_state.py`, `tests/test_draft_review.py`,
  `tests/test_draft_revise_from_base.py`, and the `comments*` groups of
  `tests/offline/verify_draft_revise_from_base.py` cover the review comments:
  anchoring, placeholders, the 500 limit, package parts, the self-check, the
  open-changes rule, the strip and its reference fixtures, `inDocument`, the
  single upload after the review, cancel, stop, disconnect and view.
- `tests/test_advocate_fill.py`, `test_profile_filled_keys_suppress_missing_field`
  in `tests/test_draft_review.py`, and the `advocate_*` groups of
  `tests/offline/verify_draft_revise_from_base.py` cover SIM-237: the label
  table and exclusions, numbering, the block, validation, masking at every
  prompt site, the question and its answer, the Word-file pass, flag-off
  identity, logs, view, disconnect, stop and the purge sweep.
- `tests/test_draft_sources.py`, `tests/test_draft_sources_hook.py`, the
  SIM-239 tests in `tests/test_docx_review_comments.py` and
  `tests/test_draft_review.py`, the `sources*` groups of
  `tests/offline/verify_draft_revise_from_base.py`, the `draft sources` group
  of `tests/offline/verify_rag.py` (local Qdrant, with a timing check) and
  the attribution-cache check in `tests/offline/verify_workspace_lifecycle.py`
  cover SIM-239.
- `tests/test_draft_citation_check.py` (fake Indian Kanoon and Vertex, no
  HTTP; fictional pages in `tests/fixtures/kanoon/`), the SIM-238 tests in
  `tests/test_draft_review.py` and the `citations*` groups of
  `tests/offline/verify_draft_revise_from_base.py` cover SIM-238.
- `tests/test_draft_compare.py` (the diff, summary input and checks) and
  `tests/offline/verify_draft_compare.py` (`draft_compare_request`) cover
  version comparison (SIM-229).
- `tests/test_draft_format.py` covers the chosen format (SIM-217): page,
  letterhead, court block, images, bad input, the export path and the
  session copy.
- No other dedicated drafting or template test suite exists. `drafting_assistant`
  appears only as one of the resumed panels in
  `tests/offline/verify_run_control.py` and in
  `tests/offline/verify_objective_change.py`.

### Known gaps

- No automated tests for matching quality or the drafting conversation.
  Word export rendering is covered by `tests/test_docx_generator.py` and
  `tests/test_draft_markdown.py` (SIM-202), but the template-diff path
  (`llm_diff`) is not.
- Template tables are not read at ingestion, so the model never sees a
  template's tables (`extract_text_from_docx` without `mark_pages`).
- Template skeletons in cloud storage are not deleted on template delete.
  Generated draft files are deleted by the workspace purge (SIM-211).
- Approved blueprints and presets live in memory and rely on the backend
  re-sending them in the snapshot after a restart; this was not verified.

## History

| Date | Change | Spec / commit |
|---|---|---|
| 2026-10-21 | First version, written from the code | SIM-113 |
| 2026-10-29 | Global Template Library feed, versions, global profiling; per-lawyer template events removed | SIM-173 |
| 2026-11-17 | `draft_docx_build_request`: Word file from stored draft text (Markdown or editor HTML) | SIM-216 |
| 2026-11-17 | The lawyer's chosen court/letterhead format is applied to the draft's Word file | SIM-217 |
| 2026-11-30 | Review suggestions and a readiness score after every draft (`ai_response.draftReview`) | SIM-230 |
| 2026-12-03 | Review suggestions as Word comments in the delivered file (flag, default off); `draftReview.inDocument`; AI comments exempt from open changes and stripped on rewrite | SIM-234 |
| 2026-12-03 | Advocates on record filled from the firm's directory; one "which advocates" question; `advocatesOnRecordSelected`; values masked from every prompt | SIM-237 |
| 2026-12-03 | Revise a draft with pending tracked changes or comments: changes accepted first, lawyer comments kept, count in the reply (`DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED`, default on; backend deploys first) | SIM-245 |
| 2026-12-03 | The source of every date and amount of a draft (`ai_response.draftSources`, flag, default off); `unsourced_fact` review item; optional Word comments per fact | SIM-239 |
| 2026-12-03 | Every judgment and section cited in a draft checked (Indian Kanoon, Vertex AI Search, statutory register; flag, default off); problems as `citation` review items | SIM-238 |
