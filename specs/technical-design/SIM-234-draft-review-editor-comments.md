# SIM-234: Drafting Assistant — draft review suggestions as comments in the editor — technical design

- **Requirements:** `specs/requirements/SIM-234-draft-review-editor-comments.md`
  (product decisions of 2026-12-03 recorded there)
- **Status:** approved (product owner, 2026-12-03: decisions 1–12 in the
  requirements; tech-lead points 7 and 8 approved)
- **Approver:** tech lead
- **Risk:** needs-human-review. The change touches four things:
  - **socket payload:** new optional field `draftReview.inDocument`, and
    `draftRefusal.comments` now counts lawyer comments only;
  - **AI ↔ backend contract:** the "open changes" check changes, and a
    removal rule for the clean download is added;
  - **personal data:** review text, which can quote case content, goes into
    the delivered Word file;
  - **identification:** one author name now covers both AI tracked changes and
    AI comments.

## Summary
A new pure module, `app/processing/docx_review_comments.py`, writes the
SIM-230 review into the draft's .docx as Word comments by `SimplerToday AI`.
That is the author SIM-220 tracked changes already use. The same module also
removes those comments. It works at the lxml/zip level, because the pinned
`python-docx==1.1.0` has no comments API.

`_render_and_attach` still runs the export and the review concurrently. The
export now waits for the review just before upload, through a new
`finalize_docx` hook, so the file is uploaded once with its comments. When the
comments were placed, the stored and emitted review carries a new
`inDocument: true`. The frontend then shows a one-line note instead of the
card.

The contract changes in four places:
- `scan_review_state` stops counting AI comments. AI tracked changes still
  count.
- The backend applies the same rule. That is the user's responsibility; it is
  reported done and must be confirmed live.
- AI comments are stripped from the revision base before SIM-220 writes to
  it.
- The backend's clean download strips them by the same rule.

The flag `DRAFT_REVIEW_DOCX_COMMENTS_ENABLED` defaults to false.

## Facts found in the code
1. **No `where` field.** `DraftReviewSuggestion` (`app/socket/schemas.py`)
   has `id, category, severity, title, detail, location?, applyInstruction?, source`.
   - `location` is an optional heading, and only AI items carry it.
   - Free-check items never do.
   - Anchors therefore come from a new internal `anchor` field (approved,
     §3).
2. **The upload happens before the review is known.** `_render_and_attach`
   runs `asyncio.gather(_export(), review_draft(...))`. Both
   `_export_draft_docx` and `_export_tracked_revision` call
   `upload_draft_docx` as soon as their bytes exist.
3. **The backend copies, then deletes, the AI hand-off file**
   (`DraftFileIngestService.copyIn`). It scans the file with `scanOpenChanges`
   and stores `openChanges` per version. That stored flag is used twice:
   - `DraftRevisionGuardService.assertCanRevise` refuses on it;
   - it is sent as `latestVersion.openChanges`, and the AI refuses on it
     before any download (`backend_flag`).

   The backend scanner treats any `<w:comment` as open. **The backend change
   must be live before the flag is turned on.**
4. **The backend sanitiser drops unknown review fields.**
   `src/chat/utils/draft-review.util.ts` rebuilds `draftReview` from
   `version, status, score, suggestions` only, so `inDocument` would be
   dropped until the backend passes it through.
5. **One author name today.** `DEFAULT_AUTHOR = "SimplerToday AI"` in
   `app/processing/docx_track_changes.py` is the SIM-220 tracked-change
   author. It is also named in comments in `app/core/config.py`
   (`draft_revisions_as_tracked_changes`) and the module docstring. Nothing
   else in `app/` writes a Word author.
6. **The tracked-change rule ignores the author.** It counts elements by tag
   (`TRACKED_CHANGE_ELEMENTS` in `docx_review_state.py`, `TRACKED_CHANGE` in
   the backend scanner). So exempting AI-authored **comments** does not
   exempt AI-authored `w:ins`/`w:del`. Those still block, as
   `OPEN_CHANGES_MESSAGE` says ("including any changes suggested by the AI").
7. **Compare cannot see comments.**
   - `docx_to_draft_markdown` reads only body run text (`w:t`, `w:tab`,
     `w:br`, `w:cr`, `w:noBreakHyphen`) and never opens `word/comments.xml`.
   - Range markers are not runs, and the reference run holds no text.
   - `_inline` merges neighbouring runs with the same formatting.
8. **Placeholders are separate runs** in the default and template-fidelity
   routes (`docx_generator`, `template_fidelity/docx_fill.py`). The
   placeholder-fill route (`docx_template_filler`) keeps a template's own
   comments. That is pre-existing and out of scope.
9. **"Applied" is frontend memory only** (`DraftReviewPanel.tsx`). It is
   unchanged by Decision 5.

## Affected code
| File | Change |
|---|---|
| `app/processing/docx_review_state.py` | **new** `AI_AUTHOR = "SimplerToday AI"`, the single contract constant, and **new** `AI_INITIALS` (written, not part of the rule). `ReviewState` gains **new** `ai_comments: int = 0`. `comments` counts non-AI comments only. `has_open_changes` is unchanged (tracked > 0 or comments > 0). The tracked-change count is unchanged and author-blind. The docstring gives the new contract |
| `app/processing/docx_track_changes.py` | `DEFAULT_AUTHOR = AI_AUTHOR`, imported from `docx_review_state`. The value is unchanged, byte for byte. Nothing else changes |
| `app/processing/docx_review_comments.py` | **new**, pure:<br>- `add_review_comments(docx_bytes, items) -> CommentResult`;<br>- `strip_ai_review_comments(docx_bytes) -> StripResult`, the reference algorithm for the rewrite **and** the backend clean download;<br>- `review_comment_items(review, *, markdown, anchors, extra_anchors)`;<br>- anchor matching;<br>- **new** constants `MAX_COMMENTS_PER_FILE = 500` and `MIN_ANCHOR_CHARS = 4`.<br>Never raises; logs no content |
| `app/langgraph/draft_review.py` | `DRAFT_REVIEW_RESPONSE_SCHEMA`: **new** optional item property `anchor`. `validate_ai_items` gets the draft text (via `ai_review`) and keeps `anchor` only when it is found and at most **new** `ANCHOR_MAX` (160); otherwise the anchor is dropped and the item kept. **New** `pop_comment_anchors(review) -> Dict[str, str]`. `strip_apply_instructions` copies `inDocument` unchanged (it already copies top-level keys) |
| `app/prompts/drafting.py` | `DRAFT_REVIEW_INSTRUCTION` / `build_draft_review_prompt` ask for the optional `anchor`: a short exact phrase from the draft, omitted when the item is about something absent |
| `app/langgraph/drafting_agent.py` | `_export_draft_docx` and `_export_tracked_revision` gain **new** keyword `finalize_docx: Optional[Callable[[bytes], Awaitable[bytes]]] = None`, awaited on the final bytes immediately before `upload_draft_docx`. `_render_and_attach` wires the review future and the hook (§2), and sets `review["inDocument"] = True` per §5. **New** `_review_comments_enabled()` |
| `app/processing/draft_revision_base.py` | `_inspect`: once the scan passes and the body converts, the bytes kept in `RevisionBase.docx_bytes` go through `strip_ai_review_comments`. If the strip fails, `docx_bytes=b""` and the turn falls back to the clean file |
| `app/socket/schemas.py` | `DraftReview`: **new** `inDocument: Optional[bool] = None` |
| `app/core/config.py` | **new** `draft_review_docx_comments_enabled: bool = False`. The SIM-220 comment says the author is the shared contract name |
| `env.example` | `DRAFT_REVIEW_DOCX_COMMENTS_ENABLED`, commented |
| `app/socket/handlers/chat.py`, `app/socket/handlers/draft_compare.py` | No code change. `inDocument` rides on the stored review. The compare log's `comments=` now counts non-AI comments |
| `tests/fixtures/ai_review_comments/` | **new**: a few fictional .docx files (AI comments only; AI plus a lawyer reply; AI comments plus AI tracked changes) with the expected strip result, for the backend's tests to reuse |
| tests | see Test plan |
| docs | `docs/contracts/backend-ai-socket-events.md` (open-changes rule, AI-comment removal rule, `inDocument`), `docs/socket-events.md`, `docs/features/drafting-and-templates.md`, `CHANGELOG.md` |

## Event and payload changes
| Where | Change | Additive? |
|---|---|---|
| `ai_response.draftReview.inDocument` | **new** optional bool. It is `true` only when the uploaded file for this version carries the review's comments (§5), and absent otherwise. It is echoed with the stored review on later turns for the same version | **Additive.** It needs a frontend change (the one-line note) and a **backend pass-through** in `draft-review.util.ts`, which drops unknown fields today |
| File behind `draftDocument.downloadUrl` | Holds comments by `SimplerToday AI` when the flag is on and the turn has a review | Content change |
| `ai_response.draftRefusal.comments` | Counts non-AI comments only | Meaning narrowed; same type |
| Shared "open changes" contract | A `w:comment` with `w:author` exactly `SimplerToday AI` does not count. Tracked-change elements count whatever their author | **Not additive.** The backend change is the user's responsibility, and it must be confirmed live before the flag goes on |
| **New** contract section "Removing AI review comments" | The element list and algorithm of §7, shared by the AI rewrite strip and the backend clean download | New |
| `user_message_request.latestVersion.openChanges` | Computed by the backend with the new rule | Backend |

## Design

### 1. Comment list (`review_comment_items`)
| Source | Comment text | Anchor, in order |
|---|---|---|
| each suggestion except `placeholder` | Paragraph 1: `"<SEVERITY>: <title>"`. Paragraph 2: `"<detail>"` | **AI items:** `anchor` quote, then `location` heading, then first paragraph.<br>**`totals`:** the first `<check total:` marker.<br>**`citation`:** the first entry of `_unsupported_draft_citations`.<br>**`missing_field`:** the first placeholder whose normalised label matches a missing variable.<br>**`missing_section`, `standard_part`:** first paragraph |
| **every** unfilled placeholder occurrence, in document order:<br>- `PLACEHOLDER_RE` matches passing `is_placeholder`, excluding `<check total…>`;<br>- plus `_BLANK_FORMS` matches | `"HIGH: Unfilled placeholder"` / `"Fill in this value before the draft is filed or sent."` | the occurrence |
| the `placeholder` suggestion | as above | Placed only if **no** occurrence comment was placed (Decision 1) |

- **No product cap** (Decision 2). Suggestion comments are placed first
  (SIM-230 yields at most 14). Then occurrences, in document order, until the
  file holds `MAX_COMMENTS_PER_FILE` (500) AI comments, counting any
  existing comments.
- **When the limit is hit:**
  - the remaining occurrences are skipped;
  - the `placeholder` suggestion comment is placed, so the gap is still
    described;
  - one count-only `logger.warning` line is written:
    `draft_review_comments limit_hit placed={} skipped={}`.
- `applyInstruction` is never written. XML-illegal characters are removed.

### 2. Ordering: one upload, after the review
```
review_ready = loop.create_future()
outcome = {}                                      # turn-local
async def _review():
    try:
        r = await review_draft(...)
        anchors = pop_comment_anchors(r) if r else {}
        review_ready.set_result((r, anchors))
        return r
    finally:
        if not review_ready.done():
            review_ready.cancel()
async def _annotate(docx: bytes) -> bytes:
    r, anchors = await review_ready
    res = await asyncio.to_thread(<items + add_review_comments>, docx, ...)
    outcome.update(applied=res.applied, placed=res.placed)  # last call wins
    return res.docx
(download_url, ...), review = await asyncio.gather(_export(finalize_docx=_annotate), _review())
```
- Both coroutines belong to the turn. A cancelled turn cancels both, and the
  hook raises `CancelledError`. `_export_draft_docx` catches only
  `Exception`, and `_export_tracked_revision` re-raises.
- **Cost:** at most one upload time per turn (the upload no longer overlaps
  the review). There are no extra model calls and no extra storage.
- **Rejected alternatives:**
  - a second upload, because the backend deletes the hand-off and would need
    a new contract;
  - running the review first, which adds the whole render time.
- On a tracked-path fallback, the hook runs again on the bytes actually
  uploaded, and does not wait a second time.

### 3. Anchor quote (approved, Decision 7)
- The model may return `anchor` (at most 160 chars).
- `validate_ai_items` keeps it only if its normalised form (§4) occurs in the
  normalised draft. Otherwise the anchor is dropped and the item kept.
- `pop_comment_anchors` removes every `anchor` before `last_draft_review` is
  stored. The chat handler emits that dict as-is, so an anchor never reaches
  the session or the payload.
- It is still the one `draft_review` call: the same route key, the same
  `is_generation_error` and `blocked` handling, and a few more output tokens.

### 4. Anchoring in the Word file (`add_review_comments`)
- **Paragraphs searched:** those of `word/document.xml` (body and table
  cells), in document order. Text is the concatenation of the paragraph's own
  runs, walked as `_owned_runs`/`_child_text` in `docx_track_changes.py`
  walk them: `mc:Fallback` copies and text boxes are skipped, and
  `w:delText` is never read. A character → run map is kept.
- **Match:** an exact substring first. Otherwise a normalised match:
  - case folded;
  - `**`, `__`, `*`, `_`, `` ` ``, leading `#` and list markers removed;
  - curly quotes made straight, en/em dash made `-`;
  - whitespace collapsed;
  - an offset map kept back to the raw text.

  The first occurrence wins. Anchors under `MIN_ANCHOR_CHARS` are ignored.
  A match never crosses a paragraph.
- **`location`:** the first paragraph whose normalised text equals the
  heading, else the first paragraph of at most 120 chars that starts with it.
  The whole paragraph is anchored.
- **Split runs:** runs are never split. The range covers every run that
  touches the match, so text and formatting are unchanged.
- **Placement:** the markers are direct children of `w:p`.
  - `w:commentRangeStart` goes before the top-level child that holds the
    first matched run (`w:r`, `w:ins`, `w:hyperlink`, `w:sdt`, `w:smartTag`).
  - `w:commentRangeEnd` plus a `w:commentReference` run go after the child
    that holds the last matched run.
  - Markers are never put inside `w:ins`/`w:del`.
- **Fallback:** the first body paragraph with text. If there is none, the
  first paragraph, with a zero-width range.
- **Package:**
  - ids above the largest `w:id` in `word/*.xml` (as `_max_id`);
  - the new comments are appended to an existing `word/comments.xml`, or the
    part is created with its content-type override and document
    relationship;
  - `w:author=AI_AUTHOR`, `w:initials=AI_INITIALS`, `w:date` (UTC);
  - no `commentsExtended.xml` (absent means open);
  - every other part is copied byte for byte.
- **Self-check:** `scan_review_state(out)` must be readable, with
  `ai_comments` up by exactly `placed`, and `comments` and `tracked_changes`
  unchanged. Otherwise the original bytes are returned with
  `reason="verify_failed"`.
- **Failure:** any exception returns the original bytes with
  `reason="error"`. The work runs in a worker thread.

### 5. `draftReview.inDocument` and the chat card (Decision 10)
- After the gather, `_render_and_attach` sets `review["inDocument"] = True`
  when all of these hold:
  - the flag is on;
  - a review exists;
  - `download_url` is not `None` (a file was delivered);
  - the last hook call reported `applied` with `placed >= 1`.

  Otherwise the key is absent. It is stored with `last_draft_review`, so
  `_review_for_document` echoes it with the same version.
- If the file has no comments (an upload or verify failure, or nothing to
  place), `inDocument` is absent and the frontend keeps the SIM-230 card. The
  lawyer is never left with neither.
- A `view` collaborator gets the same flag, since everyone opens the same
  file. `strip_apply_instructions` keeps it.
- **Frontend (needed):** when `inDocument` is true, replace the card with one
  line, "N review suggestions are in the document — Open Editor", where N is
  `suggestions.length`.

  The chat's one-click apply is then not shown, because the suggestions are
  handled in the editor. That is the product's choice (Decision 10); it is
  noted for the frontend ticket.
- **Backend (needed):** pass `inDocument` (boolean only) through
  `draft-review.util.ts` and store it with the encrypted review.

### 6. Open review state contract (AI side)
- A `w:comment` counts as an **AI comment** when its `w:author`, trimmed,
  equals `AI_AUTHOR` exactly (case-sensitive). It counts in `ai_comments`.
  All other comments count in `comments`.
- **Replies:** in OOXML a reply is its own `w:comment`. A lawyer's reply in
  an AI thread therefore carries the lawyer's author and counts as open
  (Decision 12).
- **Resolved comments:**
  - A resolved or deleted **AI** comment never counts. Neither does an open
    one: AI comments are never open review state.
  - A resolved **lawyer** comment or reply still counts, as today, until
    ONLYOFFICE's `w15:done` marking is tested and recorded. Until then, "until
    resolved" in Decision 12 means "until deleted" in practice. This is an
    open question.
- **Tracked changes:** counted by element tag, whatever the author. The AI's
  own `w:ins`/`w:del` by `SimplerToday AI` still block. Sharing the name
  therefore does not let tracked changes through, because the comment rule
  never looks at tracked-change elements.
- **Identification:** by author only, with the backend reserving the display
  name (Decision 8; ONLYOFFICE keeps the author on save, Decision 11).
  `w:initials` is written but not part of the rule.
- **Known limitation (Decision 12):** a lawyer who edits an AI comment's
  text, and whose editor keeps the AI author, produces a comment that is
  still treated as AI. It does not block a revision and is removed on a
  tracked rewrite and in the clean download.
- `RevisionBase.refusal()` reports `comments` as non-AI comments.

### 7. Removing AI comments (`strip_ai_review_comments`): rewrite and clean download
One algorithm, used in two places. The contract doc gets a new section,
"Removing AI review comments", so the backend implements the same algorithm.

**What is removed and kept**
- Every AI `w:comment` (§6) is removed from `word/comments.xml`.
- **Replies to a removed AI comment are kept**, because nothing a lawyer
  wrote is dropped:
  - the reply's parent link (`w15:paraIdParent` in
    `word/commentsExtended.xml`) is removed;
  - if the reply has no range markers of its own, the removed parent's
    `w:commentRangeStart`/`End` and reference run are re-pointed to the
    reply's id rather than deleted.
- For every other removed AI comment, the following are removed by id from
  `document.xml`, headers, footers, footnotes and endnotes:
  - `w:commentRangeStart`;
  - `w:commentRangeEnd`;
  - the run holding `w:commentReference`.
- Their entries in `commentsExtended.xml` (`w15:commentEx` by the comment's
  last-paragraph `w14:paraId`), `commentsIds.xml` and
  `commentsExtensible.xml` are removed when those parts exist.
- **Never touched:** tracked-change elements (any author), lawyer comments,
  and every other part (copied byte for byte).
- An empty `comments.xml` is kept.

**Where it is used**
- **Rewrite (AI):** in `draft_revision_base._inspect`, only after the scan
  passed. No lawyer comment or reply exists at that point. On failure,
  `docx_bytes=b""`, so the turn falls back to the clean SIM-219 file. Log:
  `draft_review_comments_strip removed={} kept_replies={} outcome=ok|none|failed`.
- **Clean download (backend, Decision 3):** a download action on a stored
  version.
  - It returns a copy with AI comments removed by this algorithm. The stored
    version, the editor copy and `openChanges` are unchanged, like the
    backend's redline view (`withTrackedChangesAsRedline`, which serves a
    copy).
  - It keeps tracked changes (Scope Out) and lawyer comments.
  - If the strip fails, the backend refuses the clean copy rather than serve
    the commented one as "clean".
  - The AI repo provides the reference implementation and the fixtures in
    `tests/fixtures/ai_review_comments/`. The backend uses the same author
    constant.

### 8. Draft compare
No code change. Comments are invisible to `docx_to_draft_markdown` (fact 7).
A test proves that a commented and an uncommented copy of the same version
compare with no changes.

### 9. Backend (user's responsibility, reported done; not edited here)
Confirm each of these live in staging, then in production, **before**
`DRAFT_REVIEW_DOCX_COMMENTS_ENABLED` is set:
1. `scanOpenChanges` exempts only `w:comment` with author exactly
   `SimplerToday AI`. The tracked-change regex is unchanged.
2. The display name `SimplerToday AI` is reserved for accounts. ONLYOFFICE
   `editorConfig.user.name` comes from `displayName(callerId)`.
3. The clean download uses the §7 algorithm.
4. `draft-review.util.ts` passes `inDocument` through.
5. The contract doc matches this repo's.
6. The clean download passes the reference fixtures in
   `tests/fixtures/ai_review_comments/` (each `<name>.docx` stripped gives
   `<name>.expected.json`).

No backfill is needed if the order holds: before the flag goes on, no stored
file holds AI comments.

### 10. Logging
- One line per delivered draft with a review:
  `draft_review_comments outcome=applied|skipped|verify_failed|error placed={} suggestions={} placeholders={} anchor_quote={} anchor_location={} anchor_marker={} fallback={} limit_hit=yes|no in_document=yes|no ms={}`.
- When the limit is hit, an extra WARNING: `draft_review_comments limit_hit placed={} skipped={}`.
- The strip line is in §7.
- Counts and codes only. Never comment text, anchors, labels, draft text, the
  author or URLs.

## Checklist against CLAUDE.md
- Role gate: n/a. The comments copy the SIM-230 review, which is produced
  after the turn's role is resolved. No role literal.
- Long-running work: no detached task. The future and the hook are awaited
  inside the turn. Zip and XML work runs in `asyncio.to_thread`. `inDocument`
  is cached with `last_draft_review` and echoed. An undelivered reply is
  buffered whole in `_pending_ai_responses`, as today.
- Loaders / `CancelledError`: no loader is armed. The future is cancelled in
  `finally`, and the hook and export helpers let `CancelledError` through
  (§2).
- Emits: unchanged (`self._socket_client.emit_ai_response`). Chat is not in
  `CANCELLABLE_RUN_EVENTS`.
- Model calls: no new call. The existing `draft_review` call (route key
  `draft_review`, through `gemini_client`, works under `GATE0_ENFORCE=true`)
  gains an optional output field. `is_generation_error()` and `blocked`
  handling are unchanged.
- Paid calls metered: unchanged (`@meter_usage` on `run_draft_review`). Still
  one GCS upload per draft.
- New caches and purge: none. Comments live in the draft file under
  `drafts/<workspaceId>/`, which `delete_workspace_draft_files` erases, and
  in the backend's copy. `inDocument` lives in the existing `drafting_session`
  record. Anchors are never stored.
- Ingestion/deletion path: n/a.
- `mutations_allowed`: n/a. No chat-driven write is added, and the file holds
  no `applyInstruction`.
- Logging: §10 (`tests/offline/verify_logging.py`).

## Risks and rollback
- **Flag on before the backend is live:** every revision of an AI draft is
  blocked. Mitigation:
  - the flag defaults to false;
  - the CHANGELOG and PR state the deploy order;
  - manual AC-40 confirms the backend first.
- **Frontend not yet updated:** it ignores `inDocument` and keeps showing the
  card. That is harmless (the suggestions are shown twice).
- **Backend not passing `inDocument` through:** the field is dropped and the
  card stays. That is harmless.
- **Shared author name:** a lawyer account named `SimplerToday AI` could make
  its own comments look like AI comments. Mitigation: the backend reserves
  the name. The effect is limited to that account's own comments. Tracked
  changes are unaffected (fact 6).
- **Edited AI comment:** a known limitation (§6).
- **Broken file:** the self-check ships the uncommented bytes, and
  `inDocument` is then absent.
- **Broken template with thousands of blanks:** the 500-comment limit and its
  warning.
- **Latency:** at most one upload time.
- **Rollback:** `DRAFT_REVIEW_DOCX_COMMENTS_ENABLED=false` means no comments
  and no `inDocument`, so the card comes back. The scan, strip and
  shared-author changes are safe to leave in place. Revert the commit if
  needed.

## Test plan
All fixtures are fictional .docx files built in-test with python-docx. No
network, model or GCS.

**`tests/test_docx_review_comments.py` (new)**
- Anchoring:
  - exact match in one run, and across runs with no split;
  - normalised match;
  - first occurrence only;
  - fallback paragraph, and a too-short anchor;
  - `location` heading;
  - table cell;
  - anchor inside `w:ins`; `w:delText` is never matched.
- Placeholders:
  - every occurrence gets a comment, and `<check total>` is excluded;
  - no summary comment when occurrences were placed;
  - 600 occurrences: exactly 500 AI comments placed, the summary comment
    placed, one warning logged.
- Package:
  - append to an existing `comments.xml` with unique ids;
  - content types and relationships present.
- Output:
  - `scan_review_state` and `docx_to_draft_markdown` unchanged except
    `ai_comments`;
  - `compare_markdown` reports no changes;
  - illegal characters removed;
  - verify-failure and exception paths return the original bytes;
  - author is `DEFAULT_AUTHOR`; no `applyInstruction` text.
- Strip:
  - round trip;
  - a lawyer reply kept, unlinked from its parent, and still anchored;
  - lawyer comments kept;
  - AI tracked changes kept;
  - `commentsExtended`/`commentsIds` entries removed;
  - the checked-in fixtures produce their expected results.

**`tests/test_docx_review_state.py`**
- AI comment not counted;
- lawyer comment counted;
- lawyer reply in an AI thread counted;
- near-miss author (other case, extra text) counted;
- resolved lawyer comment still counted;
- an AI-authored `w:ins` still counted as a tracked change;
- `AI_AUTHOR == DEFAULT_AUTHOR`.

**`tests/test_draft_review.py`**
- `anchor` kept or dropped with the item kept;
- `pop_comment_anchors` leaves no anchor in the stored or emitted review;
- the prompt asks for the anchor;
- `inDocument` set only under the four conditions of §5 (absent on upload
  failure, verify failure, or zero placed);
- `strip_apply_instructions` keeps `inDocument`;
- echo with the same version;
- no review → file unchanged;
- the hook on a tracked fallback;
- translate, finalize and rebuild add no comments and no `inDocument`.

**`tests/test_draft_revise_from_base.py`**
- base with AI comments only → not refused, and stripped;
- base with AI comments plus lawyer comments → refusal counts the lawyer
  comments only;
- base with an AI comment plus a lawyer reply → refused;
- base with AI tracked changes → refused;
- strip failure → clean fallback.

**`tests/offline/verify_draft_revise_from_base.py`, new groups**
- `comments`: the uploaded bytes hold the comments; one upload after the
  review; `draftReview.inDocument` true; no `anchor`; validates against
  `AIResponsePayload`;
- `comments_off`;
- `comments_timeout`;
- `comments_cancel`;
- `comments_disconnect`;
- `comments_stop`;
- `comments_view`.

**Other suites**
- `tests/offline/verify_draft_compare.py`, group `comments`.
- `tests/offline/verify_logging.py`.

**Before deploy:** `make lint`, `make test`, and **`make e2e`** (required; a
human runs it). It does not drive drafting or ONLYOFFICE, so the manual ACs
are also required.

## Implementation tasks
1. Config flag + `env.example`.
2. Contract: `AI_AUTHOR` (and `DEFAULT_AUTHOR = AI_AUTHOR`),
   `ReviewState.ai_comments`, the scan rule, and the contract doc section,
   with tests.
3. `docx_review_comments.py`: matching, `add_review_comments`, the limit, and
   the self-check, with tests.
4. `strip_ai_review_comments` (reply-preserving), the fixtures, the contract
   "Removing AI review comments" section, and the `_inspect` call, with
   tests.
5. `draft_review.py` + prompt: `anchor`, `pop_comment_anchors`, with tests.
6. Schema `DraftReview.inDocument`; the `finalize_docx` hook;
   `_render_and_attach` wiring and `inDocument`, with tests.
7. Offline suite groups.
8. Docs and CHANGELOG. Call out:
   - the payload field;
   - the contract change and the shared author;
   - the narrowed `draftRefusal.comments`;
   - the deploy order;
   - the frontend and backend asks.

## Open questions
- **Resolved lawyer comments (Decision 12 vs today's rule):** "blocks until
  resolved" needs ONLYOFFICE's resolved marking. The user confirmed that the
  author survives a save, but not the `w15:done` format. Until the DR-0018
  section 7 test is recorded, a resolved lawyer comment or reply still blocks
  until it is deleted. Run the test in this ticket's manual checks (AC-43),
  so the rule can then honour `w15:done`? If yes, that is a follow-up change
  to both scanners.
- **ONLYOFFICE:**
  - Does a reply in an AI thread get its own range markers? (§7 handles both
    cases.)
  - Does the read-only viewer show comments?
- **Frontend:** with the card replaced, should the note also offer "show
  list" in chat? The ticket says ONLYOFFICE only. Raised for the frontend
  ticket, not decided here.
- **Backend:** the clean-download entry point and label (frontend/backend
  design). The AI side only fixes the algorithm.

## Decisions
- The product decisions of 2026-12-03 (requirements, "Decisions" 1–12) are
  applied throughout.
- Anchors are internal and never emitted. The only new payload field is
  `draftReview.inDocument`.
- One upload per draft, after the review. No second file.
- Runs are never split.
- Identification is by author only. There is one constant, `AI_AUTHOR`, and
  `DEFAULT_AUTHOR` points to it. The tracked-change rule stays author-blind.
- The strip keeps lawyer replies (unlinked, still anchored) and never touches
  tracked changes.
- The flag defaults to false. The backend must be confirmed live first.

### Implementation notes (2026-12-03, where the code differs from the text above)
- **One anchor mechanism.** `review_comment_items(review, anchors)` takes no
  `markdown` / `extra_anchors`. The free-check anchors (`totals` marker,
  first flagged `citation`, first `<Label>` matching a missing variable for
  `missing_field`) are computed in `review_draft` by the new
  `check_anchors(...)` and carried on the item under the same internal
  `anchor` key as AI anchors, so `pop_comment_anchors` removes all of them in
  one place before the review is stored or emitted. `_missing_variables` was
  factored out of `deterministic_findings` (no behaviour change) so both use
  one rule.
- **Shared patterns.** `BLANK_FORMS` and `TOTAL_MARKER_RE` moved from
  `draft_review.py` to `app/processing/draft_markdown.py` (next to
  `PLACEHOLDER_RE`); `draft_review` keeps its private aliases. The pure
  comments module then needs nothing from `app/langgraph/`.
- **Placeholder occurrences are found in the Word file**, paragraph by
  paragraph, with the same patterns, rather than mapped from the Markdown, so
  each comment sits on the occurrence actually in the file.
- `add_review_comments(docx_bytes, plan)` takes a `CommentPlan` (suggestion
  items plus the `placeholder` summary item). The 500 limit counts every
  comment already in the file, whatever its author (safest reading of
  "counting any existing comments").
- **Strip, several replies.** When an AI comment has more than one lawyer
  reply, the first loses its parent link (and takes over the AI markers when
  it has none); later replies are re-parented to the first, so the thread
  stays together. Recorded in the contract section.
- **Review future.** `_review` cancels the future on `CancelledError` (as
  designed); on any other exit it resolves it with "no review" rather than
  cancelling it, so an unexpected error in the review is never read by the
  export as a cancellation of the turn.
- **Logging.** The `draft_review_comments …` line is written only with the
  flag on (flag off is exactly SIM-230), including `outcome=skipped` when the
  review is `None` (AC-50). The strip line is written for every revision base
  that passed the scan (`outcome=none` when it had no AI comment).
- **Not on this branch:** the SIM-229 draft compare (`compare_markdown`,
  `draft_compare_request`). The compare parts of AC-14 and AC-36 are verified
  on the SIM-229 branch / after merge; this branch proves only that
  `docx_to_draft_markdown` is unchanged by the comments (the compare's input).
