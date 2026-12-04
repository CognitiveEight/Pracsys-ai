# SIM-239: Drafting Assistant — link each fact in a draft to its source document — technical design

- **Requirements:** `specs/requirements/SIM-239-draft-fact-sources.md`
- **Status:** approved (product owner, 2026-12-03)
- **Approver:** tech lead
- **Risk:** needs-human-review. The design touches:
  - **socket payload:** new `ai_response.draftSources`, and a new
    `draftReview` category value;
  - **PII:** evidence quotes and file names in the payload, and with SIM-234
    in the Word file;
  - **workspace purge:** a module-level attribution cache must now be
    cleared.

## Summary
A new pure module, `app/rag/draft_sources.py`, works in three steps:
1. It extracts the dates and amounts of a final draft (Markdown), skipping
   the zones that are not facts.
2. It matches each one against the workspace's stored evidence passages. It
   reuses the `Attributor` that panel citations already build
   (`attributor_for`, cached per evidence version), the figure normalisation
   of `app/rag/citations.py`, and the date forms and avoided pages of
   `app/rag/page_kinds.py`.
3. It returns one entry per fact occurrence: `found` with a Citation-shaped
   source, `provided` (the lawyer gave the value in chat), or `not_found`.

`_render_and_attach` runs the matching concurrently with the export and the
SIM-230 review, bounded by `DRAFT_SOURCES_TIMEOUT_SECONDS`, inside the review
coroutine. Not-found facts become one free-check suggestion before the review
is stored (and, with SIM-234, before the comments are written). The result is
stored in the drafting session and returned as `ai_response.draftSources`.

No model, embedding or search call is made.

## Facts found in the code
1. **`Attributor.locate` cannot be used as-is for draft facts.**
   - It takes its figures from `_figures` (`citations._FIGURE_RE`), which
     reads only numeric dates. For a claim "12th March 2024" it extracts just
     `2024`, so any passage from 2024 would "support" it.
   - It only finds passages that use the numeric forms of `_date_forms`. A
     passage that writes the date out in words is missed, which would give a
     false `not_found`.
   - It also accepts a passage when *any one* of the claim's figures matches.

   Draft matching therefore uses the Attributor's passages
   (`Attributor.items`, `index_pages_of`) and the low-level helpers, but its
   own per-fact search (§3). Panel attribution is not changed.
2. **`resolve_entry_page` is not needed here.**
   - It checks a page that a *model claimed*, against whole-document text.
     A draft fact has no claimed page.
   - Its fallback, `anchor_page`, means "the first page carrying the anchor
     outside avoided pages". §3 applies the same rule at passage level:
     `EvidenceItem.page_at(match offset)`, with `index_pages_of` as the
     avoid set. That also works for spreadsheet and audio passages, which
     have no page markers.

   `date_forms` and `avoid_pages` (through `attributor_for`) are reused
   directly.
3. **Amounts in lakh/crore are not matched by today's figure check.**
   - `_figures` drops numbers under 3 digits, so "Rs. 5 lakh" yields nothing.
   - `_normalised` strips commas, so `5,00,000` and `500000` already match
     through `contains_figure`.
   - Lakh and crore forms are new (§2).
4. **Redaction does not hide dates or amounts.**
   - `app/processing/pii_detector.py` masks seven identifier types (Aadhaar,
     PAN, Udyam, passport, voter id, driving licence, bank account). It keeps
     dates, mobile numbers, names and addresses in clear.
   - The draft's dates and amounts are therefore compared with clear evidence
     text.
   - Edge case: an amount written as 9–18 bare digits next to a bank cue can
     be masked by `_BANK_ACCT_RE`, and then shows as `not_found` (a false
     alarm, never a false `found`). Grouped amounts (`1,05,47,271`) never
     match those patterns.
   - Identifiers are not facts in this design, so masking never has to be
     reversed. Nothing unmasked is written to the store, the log or the
     payload by this change.
5. **The drafting model already sees the same redacted evidence.**
   - `_evidence_brief_for_drafting` reads `get_all_documents`. Draft values
     come from that evidence, from the lawyer's answers
     (`session_state["gathered_facts"]`), from the template, or from the
     model.
   - Only the first can be `found`. The second is reported as `provided`
     rather than flagged.
6. **`case_context["workspace_id"]` is set** by
   `_handle_drafting_assistant_message`, and
   `session_state["workspace_id"]` by the agent. `attributor_for(workspace_id)`
   can be called from the agent without a new parameter.
7. **The attribution cache escapes the purge (pre-existing).**
   - `app/rag/attribution._cache` maps a workspace to its `Attributor`, which
     holds evidence text.
   - Entries are dropped only when re-read after the 120 s TTL. A workspace
     never read again keeps its entry for the life of the process.
   - `_clear_workspace_memory` sweeps only `self.__dict__` and the named
     module-level stores.
   - This ticket adds a second reader, so the gap is closed here (§8).
8. **The list of dates is not reachable from the agent.**
   - `_workspace_list_of_dates_payload` lives on the socket handler.
   - Only six `"date — title"` strings reach the agent, inside
     `case_facts_brief` (`_build_case_brief_for_drafting`).
   - Linking named events through the panel would need a new `case_context`
     key. That is left out (Open questions).
9. **SIM-234 is a draft spec, not code.**
   - `app/processing/docx_review_comments.py` does not exist.
   - Its anchoring uses the **first occurrence** of a quote. A fact that
     occurs twice needs the n-th occurrence, so §7 needs an occurrence-aware
     item in SIM-234's comment list.
10. **The SIM-230 free-check text never carries values** ("labels listed,
    values never"). The new review item follows that rule and reports counts
    only. The values are in `draftSources`.

## Affected code
| File | Change |
|---|---|
| `app/rag/draft_sources.py` | **new**, pure apart from one awaited read:<br>- `extract_facts(markdown, *, today) -> List[DraftFact]`;<br>- `match_facts(facts, attributor, *, provided) -> List[Dict]`;<br>- `unsourced_finding(entries) -> Optional[Dict]` (the review item);<br>- `async draft_sources(markdown, *, workspace_id, version, gathered_facts, is_filled, draft_language) -> Optional[Dict]` (never raises except `CancelledError`; matching runs in `asyncio.to_thread`);<br>- constants `MAX_FACTS = 200`, `MIN_AMOUNT = 100`, `TEXT_MAX = 80`.<br>Logs one count-only line |
| `app/rag/attribution.py` | **new** `forget_workspace(workspace_id)`, which pops `_cache[workspace_id]`. Nothing else changes; `locate`, `_attribute_dated` and `attach_panel_citations` are untouched |
| `app/rag/page_kinds.py` | **new** public `anchor_regex(anchor)`, the same compiled pattern `_anchor_re` already builds (whole token, case-insensitive, whitespace-flexible). `_anchor_re` stays as an alias. No behaviour change |
| `app/langgraph/draft_review.py` | `CHECK_CATEGORIES` gains `unsourced_fact`. **New** `add_findings(review, findings) -> Dict`: re-merges with `build_review`'s order, renumbers ids `r<version>-<n>` and recomputes the score. It keeps `status` and every other top-level key. `strip_apply_instructions` is unchanged (it already strips every item) |
| `app/langgraph/drafting_agent.py` | `_render_and_attach`: a turn-local `_review_and_sources()` runs `draft_sources(...)` as a task, awaits `review_draft(...)` and then the task, merges with `add_findings`, and stores **new** session key `last_draft_sources = {version, items}`. **New** `_draft_sources_enabled()`. **New** `_sources_for_document(session_state, draft_document)`, the echo rule of `_review_for_document`. `_handle_turn` returns **new** turn key `draftSources`. `_handle_translate_draft` and `_handle_finalize_export` pop `last_draft_sources`, next to their existing `last_draft_review` pop |
| `app/socket/handlers/chat.py` | `_handle_drafting_assistant_message`: set `ai_response_payload["draftSources"]` only next to `draftDocument`. Drop it with `draftDocument` and on `draftRefusal`. It is the same for a `view` collaborator |
| `app/socket/schemas.py` | **new** `DraftFactSource`. `DraftReviewSuggestion.category` Literal gains `"unsourced_fact"`. **New** optional `AIResponsePayload.draftSources: Optional[List[DraftFactSource]]` |
| `app/socket/handlers/workspace_purge.py` | `_clear_workspace_memory`: call `app.rag.attribution.forget_workspace(workspace_id)` in the "Module-level per-workspace state" block, best-effort like its neighbours |
| `app/core/config.py` | **new** `draft_sources_enabled: bool = False`, `draft_sources_timeout_seconds: float = 8.0`, `draft_sources_docx_comments_enabled: bool = False` |
| `env.example` | the three variables, commented |
| SIM-234 module (`app/processing/docx_review_comments.py`, **new in SIM-234**) | Only after SIM-234 merges: `review_comment_items` accepts **new** `fact_items` (text, occurrence, comment text) placed after placeholder occurrences (§7). Owned by SIM-234; implementation task 8 is blocked on it |
| tests, docs | see Test plan; `docs/contracts/backend-ai-socket-events.md`, `docs/socket-events.md`, `docs/features/drafting-and-templates.md`, `CHANGELOG.md` |

## Event and payload changes
**Inbound:** none.

**Outbound `ai_response` (DRAFTING_ASSISTANT only)**

**New optional `draftSources`. Additive.** It is absent:
- when the flag is off;
- without a `draftDocument`;
- on a `draftRefusal`;
- for a non-English draft;
- when the workspace has no evidence;
- on a timeout or error;
- when the stored result belongs to another version.

`[]` means the draft states no date or amount outside the excluded zones.

`DraftFactSource`, one per fact **occurrence**, in document order:

| Field | Type | Always | Meaning |
|---|---|---|---|
| `id` | str | yes | `f<version>-<n>` |
| `kind` | `"date"` \| `"amount"` | yes | |
| `text` | str ≤ 80 | yes | The fact exactly as written: `draftDocument.content[start:end]` |
| `start`, `end` | int | yes | Offsets in `draftDocument.content`, in Unicode code points. They equal JS UTF-16 offsets for English drafts (all BMP, `₹` included) |
| `value` | str | yes | Normalised: ISO `YYYY-MM-DD` for a date, a decimal rupee string for an amount (`"500000"`, `"1250.50"`) |
| `status` | `"found"` \| `"provided"` \| `"not_found"` | yes | |
| `source` | `Citation` | only when `found` | `type="document"`, `index` = this entry's 1-based number. It carries `documentId`, `annexure`, `fileName`, `page`, `timestamp` (audio), `sheet`/`rowStart`/`rowEnd` (spreadsheet) and `quote` (verbatim from the stored passage, ≤ 240 chars). The fields are filled exactly as `Attributor.locate` fills them |

**`draftReview.suggestions[].category`: new value `unsourced_fact`. Not
additive for a consumer that validates the enum.**
- The backend's `draft-review.util.ts` rebuilds `draftReview` (SIM-234 fact
  4). Whether it checks `category` must be confirmed before the flag goes on.
- The frontend needs a label for the category.
- Linked backend and frontend tickets are required.

**With SIM-234:** the Word file gains AI comments on facts (a content change
only).

## Design

### 1. Fact extraction (`extract_facts`, pure)
1. **Excluded spans** are computed first, over the raw Markdown:
   - placeholders: `PLACEHOLDER_RE` matches passing `is_placeholder`
     (`app/processing/draft_markdown.py`), and draft_review's `_BLANK_FORMS`;
   - `<check total: …>` markers (`_TOTAL_MARKER_RE`);
   - table total rows: lines matching `draft_totals._TOTAL_RE`. It is used
     through a **new** public alias `is_total_line(line)` in
     `app/processing/draft_totals.py`, because code computes those totals;
   - **sections:** a heading is a line matching draft_review's
     `_HEADING_MD_RE`, `_BOLD_LINE_RE` or the short upper-case rule of
     `draft_headings`. A section runs to the next heading. A section is
     excluded when its heading matches `_PART_PATTERNS["prayer"]`,
     `["verification"]` or `["signature block"]`. A line starting
     `Date`/`Dated`/`Place` is excluded on its own. These patterns are reused
     by import;
   - case-law citation sentences: **new** `_CASE_CITE_RE`, a party separator
     (`v.`, `vs.`, `versus`) together with a reporter token (`SCC`, `AIR`,
     `SCR`, `SCALE`, `Cri LJ`, `DLT`) or `(\d{4}) \d+ [A-Z]`. Sentences are
     split with `citations._sentences`.
2. **Dates** (**new** `_DATE_PATTERNS`). Numeric dates are day-first:
   `d[./-]m[./-]yyyy` and `yy` (`yy` becomes `20yy` when at most the current
   year, else `19yy`). Named months:
   - `d(st|nd|rd|th)? [day of ]Month[,] yyyy`;
   - `Month d(st|nd|rd|th)?, yyyy`;
   - `d-Mon-yyyy`;
   - ISO.

   An invalid calendar date (31.02.2024) is skipped. Today's date in
   Asia/Kolkata (passed in as `today`) is excluded.
3. **Amounts** (**new** `_AMOUNT_RE`):
   - a marker (`Rs.?`, `₹`, `INR`, `Rupees`) followed by a figure with Indian
     or Western grouping and an optional decimal, optionally followed by
     `lakh(s)`/`lac(s)`/`crore(s)`/`cr.` and `/-`;
   - or a bare figure followed by `lakh`/`crore`.

   The value is computed with `Decimal` (lakh ×10^5, crore ×10^7). Values
   under `MIN_AMOUNT` are skipped.
4. Overlaps: a span inside an excluded span is counted in `excluded` and
   dropped. The first `MAX_FACTS` occurrences are kept; the rest are counted
   in `capped`. Nothing beyond the cap is listed or flagged.

### 2. Evidence forms per fact
- **Date:** `page_kinds.date_forms(iso)` (numeric and written forms), plus
  **new** local forms `"{ord} day of {Month}, {y}"` and
  `"{ord} day of {Month} {y}"`. That style is common in Indian deeds and is
  missing from `date_forms`. Changing `date_forms` would change panel page
  placement, so it is left alone. Each form is compiled with `anchor_regex`.
- **Amount:**
  - the plain figure string, checked with `contains_figure(norm, fig)` over
    `_normalised` passage text (commas removed, whole number only, trailing
    zero decimals equal);
  - plus **new** lakh/crore forms, when the value is a whole multiple of
    0.01 lakh or crore: `5 lakh`, `5.5 lakhs`, `5.50 lac`, `1.25 crore`,
    `1.25 cr`. Each is matched with a digit-boundary regex.

### 3. Matching (`match_facts`, worker thread)
For each fact, in order:
1. **`provided`.** The value equals a value parsed (by the same extractor,
   with no exclusions) from the filled entries of `gathered_facts`
   (`is_filled`). This is checked first: the lawyer's own answer wins,
   whether or not the documents also hold it.
2. **Search.** Every `(item, norm, toks)` in `Attributor.items` is searched
   with the fact's forms. A hit is `(item, offset)`.
3. **Score** each hit by word overlap between the draft sentence holding the
   fact and the passage sentence holding the hit (`app.rag.sparse.tokens`,
   words over 3 chars, as `locate` does). The best non-avoided hit wins; ties
   go to reading order. A hit whose `item.page_at(offset)` is in
   `index_pages_of[item.document_id]` is kept only as the fallback (SIM-192).
4. **Source.** `page = item.page_at(offset)`; `timestamp = item.time_at(offset)`.
   For a spreadsheet passage, `sheet_location(item, quote, offset)`. The
   quote is the passage sentence containing the offset (`_sentences`),
   clipped with `citations._clip`. The dict has the same keys as `locate`'s.
5. **No hit:** `not_found`.

Identical `(kind, value, draft sentence)` triples are matched once and the
result is reused, so a value repeated in a table costs one search.

### 4. Entry point (`draft_sources`)
- It returns `None`, with an `outcome` code, when:
  - the draft is not English (`draft_review._is_english`) → `skipped`;
  - `attributor_for` returns `None` → `no_evidence`. A case with no
    documents flags nothing.
- Otherwise it returns
  `{"version", "items", "counts"}`.
- `CancelledError` is caught before `except Exception`, logged and
  re-raised. Any other exception gives `None` with `outcome=error`.
- The caller applies the timeout (§5). `asyncio.to_thread` keeps the regex
  work off the event loop, so the socket heartbeat survives.
- **Known pre-existing cost:** `Attributor.__init__` tokenises on the loop
  when the cache is cold. It is the same as the panel path today.

### 5. Hook and timing in `_render_and_attach`
```
async def _review_and_sources():
    task = asyncio.ensure_future(_bounded_sources()) if sources_on else None   # turn-local, awaited below
    try:
        review = await review_draft(...) if review_on else None
        sources = await task if task else None
    finally:
        if task and not task.done(): task.cancel()
    if review is not None and sources:
        finding = unsourced_finding(sources["items"])
        if finding: review = add_findings(review, [finding])
    return review, sources
(download_url, ...), (review, sources) = await asyncio.gather(_export(), _review_and_sources())
```
- `_bounded_sources` wraps `draft_sources(...)` in
  `asyncio.timeout(settings.draft_sources_timeout_seconds)`. On `TimeoutError`
  it returns `None` and logs `outcome=timeout`.
- The task is turn-local and always awaited or cancelled in `finally`. It is
  not detached, so `_track_background_task` does not apply. A cancelled turn
  cancels it.
- Matching overlaps the SIM-230 model call. Added latency is
  `max(0, sources − review)`, normally zero.
- **When the review is off and sources are on:** `draftSources` is still
  produced, and there is no suggestion.
- **With SIM-234:** its `_review()` coroutine becomes this one. The SIM-234
  `review_ready` future is resolved with the merged review and the sources,
  so the single upload carries both.
- The session gets `last_draft_sources`. A `None` result pops it, as
  `last_draft_review` is popped.

### 6. The review item (`unsourced_finding`)
- One item when at least one entry is `not_found`:
  - `category="unsourced_fact"`, `source="check"`, `severity="medium"` (weight
    7, so the score moves);
  - `title`: "N dates and amounts not found in the case documents" (count
    phrasing by kind);
  - `detail`: what to do, with counts only. Values never appear, under the
    SIM-230 rule;
  - `applyInstruction`: "Ask me to confirm each date and amount the review
    marked as not found in the case documents, and correct the draft with my
    answers." The router's gathering path handles that phrasing (the same
    pattern as SIM-230 `missing_fact`).
- An AI item that repeats it is not deduplicated by code, because the AI
  prompt is built before matching finishes. That is accepted; noted in Open
  questions.

### 7. Editor comments (with SIM-234; flag `DRAFT_SOURCES_DOCX_COMMENTS_ENABLED`)
- This runs only when `draft_review_docx_comments_enabled` (SIM-234) and this
  flag are both on, and SIM-234 code is merged.
- Items are handed to SIM-234's `review_comment_items` as `fact_items`:
  `(text, occurrence index of text among identical strings in the
  Markdown, comment text)`.
- **Comment text:**
  - `found`: `"Source: Annexure <n> — <fileName>, page <p>"`, or
    `sheet <s>, row <r>`, or `at <mm:ss>`;
  - `not_found`: `"MEDIUM: Not found in the case documents"`;
  - `provided`: no comment.

  No quote goes into the file (open question).
- **Order and limit:**
  - `not_found` items come before `found` items, and both come **after**
    SIM-234's suggestion and placeholder-occurrence comments;
  - the SIM-234 limit (`MAX_COMMENTS_PER_FILE` = 500, counting existing
    comments) applies to the total;
  - items past the limit are skipped and counted in SIM-234's `limit_hit`
    warning. Placeholders are therefore never crowded out by sources.
- **Anchoring** needs the n-th occurrence of `text` in the body paragraphs.
  SIM-234 matches the first occurrence only, so this is an extension of
  SIM-234's matcher. It is raised with the SIM-234 owner and not designed
  here.
- `inDocument` stays SIM-234's flag. `draftSources` is always emitted, with
  or without comments.

### 8. Purge
- `last_draft_sources` lives in the `drafting_session` record. The cache-kind
  filter of `delete_workspace` already deletes it, as for
  `last_draft_review`.
- **New:** `_clear_workspace_memory` calls
  `attribution.forget_workspace(workspace_id)` (fact 7). This closes a
  pre-existing gap and does not weaken the purge.
- `draft_sources.py` keeps no module state.

### 9. Logging
- One line per English delivered draft with the flag on:
  `draft_sources facts={} found={} provided={} not_found={} excluded={} capped={} avoided_fallback={} outcome=ok|skipped|no_evidence|timeout|error ms={}`.
- Never values, fact text, file names, quotes, document ids or URLs.
- Exceptions: one `logger.opt(exception=e).warning(...)`.

## Checklist against CLAUDE.md
- **Role gate:** n/a for matching (role-free). It runs inside a drafting turn
  after the role is resolved (`case_context["role"]`, default
  `DEFAULT_WORKSPACE_ROLE`). No role literal.
- **Long-running work:**
  - turn-local, bounded by `DRAFT_SOURCES_TIMEOUT_SECONDS`;
  - regex work in `asyncio.to_thread`;
  - no detached task, so `_track_background_task` does not apply;
  - cached in the drafting session and echoed by version (§5);
  - an undelivered reply is buffered whole in `_pending_ai_responses`, as
    today.
- **Loaders / `CancelledError`:** no `workspace:refresh` loader is armed.
  `CancelledError` is caught before `except Exception` in `draft_sources` and
  `_review_and_sources`, logged and re-raised. `TimeoutError` is handled
  separately.
- **Emits:** unchanged, through `self._socket_client.emit_ai_response`. Chat
  is not in `CANCELLABLE_RUN_EVENTS`.
- **Model calls:** none. No router, gate0 or `is_generation_error` path is
  involved.
- **Paid calls metered:** none added. The Qdrant scroll is not a metered
  service. `ensure_workspace_indexed` may migrate a legacy workspace on first
  use; that is metered at its own call site, as today.
- **New caches and purge:**
  - `last_draft_sources` is in the existing `drafting_session` record;
  - the module-level `attribution._cache` is now cleared by
    `_clear_workspace_memory` (§8).
- **Ingestion/deletion path:** n/a. This is a read-only reader of
  `get_document_chunks` / `get_all_documents`.
- **`mutations_allowed`:** n/a for `draftSources`, which is read-only. The
  review item's `applyInstruction` is stripped for a viewer by the existing
  `strip_apply_instructions`.
- **Logging:** §9. `tests/offline/verify_logging.py` must pass.

## Risks and rollback
- **False alarms.** A legitimate value is marked `not_found`. This covers:
  - template boilerplate;
  - limitation arithmetic ("30 days from 12.03.2024" is fine, but a computed
    end date is not in the evidence);
  - amounts derived by the lawyer;
  - values masked by redaction (fact 4).

  Mitigations: `provided` status, conservative exclusions, one grouped
  medium item, and the flag defaults to **false**. Measure on staging matters
  before enabling.
- **False `found`.** The value occurs in an unrelated passage. Only presence
  is claimed (Scope Out). Scoring by context overlap prefers the right
  passage.
- **Payload consumers rejecting `unsourced_fact`:** confirm with the backend
  before enabling. Fallback: emit the item under the existing `missing_fact`
  category (a one-line change), at the cost of semantics.
- **Latency:** bounded by the timeout (8 s); usually hidden behind the review
  call.
- **Large workspaces:** `MAX_FACTS`, per-triple caching, and the worker
  thread.
- **Rollback:** `DRAFT_SOURCES_ENABLED=false` removes `draftSources`, the
  review item and the comments. `DRAFT_SOURCES_DOCX_COMMENTS_ENABLED=false`
  removes the comments only. The purge fix stays.

## Test plan
All data fictional; no network, model, Qdrant or GCS unless stated.

- **`tests/test_draft_sources.py` (new):**
  - Extraction:
    - each date form, including day-first numeric, two-digit year, "12th day
      of March, 2024", and an invalid date;
    - each amount form: `Rs.`, `₹`, `INR`, `/-`, Indian and Western grouping,
      lakh/crore with decimals, under 100 skipped;
    - exclusions: placeholder, blank form, `<check total>`, table total row,
      prayer, verification, signature, `Date:`/`Place:` line, case-law
      citation sentence, today's date;
    - bare year and section number ignored;
    - `MAX_FACTS` cap and `capped`.
  - Matching, against a fake `Attributor` built from fictional chunk dicts as
    in `tests/test_index_pages.py`:
    - numeric date in the draft, written-out date in the evidence → `found`
      with the right page;
    - amount `5,00,000` against `Rs. 5 lakh` → found;
    - an index or list-of-dates page is used only as a fallback;
    - spreadsheet passage → `sheet`/`rowStart`/`rowEnd`;
    - audio passage → `timestamp`;
    - value in `gathered_facts` → `provided`;
    - absent → `not_found`;
    - the context overlap picks the right document of two;
    - the quote is verbatim from the passage.
  - `unsourced_finding`: counts only, no values; none when everything is
    found.
  - `draft_sources`: non-English → `None`/`skipped`; no evidence → `None`;
    exception → `None`/`error`; `CancelledError` propagates.
- **`tests/test_draft_review.py`:**
  - `add_findings` re-orders, renumbers and re-scores, and keeps
    `inDocument`;
  - `unsourced_fact` validates in `DraftReviewSuggestion`.
- **`tests/test_draft_sources_hook.py` (new)**, with a stubbed render, export
  and review in the style of `tests/test_draft_review.py`:
  - `last_draft_sources` stored with the version;
  - timeout → no sources, and the draft and review are delivered;
  - flag off → no read and no key;
  - review off, sources on;
  - translate and finalize pop the key;
  - echo by version through `_sources_for_document`.
- **`tests/offline/verify_draft_revise_from_base.py`**, new groups:
  - `sources`: `ai_response.draftSources` validates against
    `AIResponsePayload`, and the review carries `unsourced_fact`;
  - `sources_refusal`;
  - `sources_view`: same `draftSources`, and no `applyInstruction` on the
    item;
  - `sources_disconnect`: the buffered payload keeps `draftSources`;
  - `sources_stop`: a stop during the turn does not cancel it, and the reply
    still carries the sources.
- **`tests/offline/verify_rag.py`**, new group `draft sources`. It needs a
  local Qdrant: a real `attributor_for` over fictional chunks, end to end.
- **Purge:** `tests/offline/verify_workspace_lifecycle.py`, new check:
  after `_clear_workspace_memory`, `attribution._cache` has no entry for the
  workspace.
- **With SIM-234 (task 8):** `tests/test_docx_review_comments.py` covers
  fact comments after placeholders, the n-th occurrence, and the 500 limit
  shared with sources.
- **`tests/offline/verify_logging.py`.**
- **Before deploy:** `make lint`, `make test` and **`make e2e`** (the chat
  handler and the purge are touched; a human runs it). e2e does not drive
  drafting, so a manual drafting check with `make run` is also required.

## Implementation tasks
1. Config flags + `env.example`.
2. `attribution.forget_workspace` + the purge call + test.
3. `page_kinds.anchor_regex` and `draft_totals.is_total_line` public aliases
   (no behaviour change).
4. `draft_sources.py` extraction + tests.
5. `draft_sources.py` forms and matching + entry point + tests.
6. `draft_review` category and `add_findings`; schemas (`DraftFactSource`,
   `draftSources`, category) + tests.
7. `_render_and_attach` hook, session key, echo, translate/finalize pops,
   chat handler wiring + offline groups.
8. *(Blocked on SIM-234 merge)* fact comments through SIM-234's comment list,
   with the n-th-occurrence anchor, + tests.
9. Docs (contract, socket events, drafting page) and CHANGELOG. Call out
   `draftSources`, the new category, the purge fix, and the backend and
   frontend asks.

## Open questions
- **Product — named events.** The ticket asks for "key events". Here an event
  is linked only through its date or amount.
  - Linking undated event phrases would need either word-overlap matching
    (noisy on drafted prose) or the List of Dates panel entries. Those
    already carry a verified `citation`, but they are on the socket handler,
    not in the agent (fact 8).
  - Should a follow-up pass the cached `listOfDates` entries into
    `case_context` and link a draft sentence that shares an entry's date and
    title words to that entry's citation?
- **Product — `provided`.** Is a value the lawyer typed in the drafting chat
  acceptable without a document source, or should it be flagged too?
- **Product — severity.** One grouped `medium` item (−7). Should it be `high`
  for court filings (`LAYOUT_COURT`), since the ticket's concern is a
  filing?
- **Product — what counts as not-a-fact.**
  - Are prayer amounts out (the ticket says yes), even though a claimed
    amount usually restates a document figure?
  - Should dates in the facts section of a legal-argument paragraph be
    checked?
- **Backend.** Does `draft-review.util.ts` validate `category` values?
  Will it pass `draftSources` through and store it with the version record?
- **Frontend.**
  - Offsets are into the Markdown. Is `text` plus `start`/`end` enough to
    place a marker in the rendered view, or is an `occurrence` index wanted
    instead?
  - How is a `not_found` fact shown?
- **SIM-234 owner.** The comment anchoring needs an n-th-occurrence item.
  Should the order sources-after-placeholders under the shared 500 limit be
  accepted as is?
- **Privacy/product.** Should a found fact's comment in the Word file include
  the evidence quote? It is left out here, to keep case text out of the file
  beyond the file name and page.
- **Engineering — `date_forms`.** The "12th day of March, 2024" form is added
  only locally. Should `page_kinds.date_forms` gain it for panels too? That
  is a separate change with its own eval.
- **Engineering — AI dedupe.** The SIM-230 AI layer may raise a
  `consistency`/`missing_fact` item about the same value. Accept, or feed the
  not-found count into the prompt (it would make matching serial before the
  model call)?

## Decisions
- No model call, embedding or search. Matching is presence-only and
  deterministic.
- `Attributor.locate`, `_attribute_dated` and `attach_panel_citations` are
  unchanged. Draft matching has its own search over the same passages
  (fact 1).
- The page is the match's own page, with avoided pages as the last resort.
  `resolve_entry_page` is not used, because there is no claimed page
  (fact 2).
- Values never go into review text, only into `draftSources`.
- Every flag defaults to false.
- **Approved by the product owner on 2026-12-03.** Every open question takes
  the default this design recommends:
  - named events: dates and amounts only; linking undated events is a
    follow-up;
  - `provided`: a value the lawyer gave in the drafting chat is not flagged;
  - severity: one `medium` item for every layout (no `high` for
    `LAYOUT_COURT`);
  - prayer amounts stay out, and facts in argument paragraphs stay in (no
    extra exclusion);
  - backend and frontend: questions stay open (linked tickets); the flag
    stays off until the backend accepts `unsourced_fact`;
  - offsets: `text` plus `start`/`end` (no `occurrence` field in the payload);
  - SIM-234: fact comments after placeholders under the shared 500 limit;
  - no quote in a Word comment;
  - `page_kinds.date_forms` unchanged (the deed form is local);
  - no AI dedupe: the review prompt is not fed the not-found count.
- **Implementation decisions (2026-12-03, developer):**
  - **Matching uses a one-pass index, not a per-fact search.** Each passage
    is read once (cached on the attributor instance, so once per evidence
    version) into `value -> [(passage, offset)]` maps: dates by the same
    extractor that reads the draft (a superset of `date_forms`, plus the
    deed form), figures with `contains_figure`'s rules (whole number, digit
    grouping and trailing zero decimals ignored) plus lakh/crore. The per-fact
    union regex of §2/§3 cost about 0.1 s per fact on 2 000 chunks, which
    could not meet the 1 500 ms p95. Behaviour is the same except: a figure
    list such as `5,6,7` is not read as 567 (stricter than `_normalised`).
    `page_kinds.anchor_regex` was therefore not added (it would be unused).
  - **Table total rows** are Markdown table rows only (`is_total_line`);
    a prose line starting "Total" is not excluded.
  - **`provided`** also accepts a chat answer that is only a figure
    (`5,00,000`), since an answer to "what is the cheque amount?" carries no
    currency marker.
  - **Fact Word comments cover the fact itself.** SIM-234 ranges whole runs;
    for fact items only, the run is split at the fact's boundaries
    (`_split_run_at`, `place(..., exact=True)`). SIM-234's own comments are
    unchanged. An occurrence that cannot be found in the file is skipped
    (`facts_unplaced`), never placed on a fallback paragraph. The
    `draft_review_comments` line gains `facts=` and `facts_unplaced=` at its
    end.
  - **`forget_workspace(workspace_id) -> bool`** matches SIM-244's function
    (same name, signature and purge block), so the two branches merge
    cleanly.
  - The timeout leaves the worker thread running to completion (threads
    cannot be cancelled); its result is discarded.
  - **Timing check measures a warm attributor.** On the 2 010-chunk,
    200-fact fixture: warm p95 340 ms; the first (cold) read, which includes
    the Qdrant scroll and the pre-existing `Attributor.__init__` cost (§4),
    took 1 716 ms. Both are inside the 8 s timeout.
