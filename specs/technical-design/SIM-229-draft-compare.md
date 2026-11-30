# SIM-229: Compare two draft versions side by side — technical design

- **Requirements:** `specs/requirements/SIM-229-draft-compare.md`
- **Status:** approved (tech lead, 2026-11-30)
- **Approver:** tech lead
- **Risk:** **needs-human-review**. It adds two socket events (a payload
  change) and a billed model call, and it handles case text that must stay
  out of logs and be reached by the workspace purge.

## Summary
A new handler mixin answers `draft_compare_request`. It runs the same steps
as `draft_file_build_request` (SIM-216): validate, de-dupe on `requestId`,
refuse deleted cases, then schedule a tracked background task. The task
reads each side, from a signed link through `fetch_base_docx` +
`digest_matches` + `scan_review_state` + `docx_to_draft_markdown`, or from
inline text. It then runs a new pure `compare_markdown`, which reuses the
SIM-220 Markdown block parser, block pairing and tokenizer. Those helpers are
lifted into a shared private module, with no behaviour change. When asked,
one metered model call summarises the changed blocks only. Its output is
validated so it cannot add figures or names. One `draft_compare_response` is
always emitted. The diff never depends on the model.

## Affected code
| File | Change |
|---|---|
| `app/processing/_md_diff.py` | **new**. Markdown-only helpers moved verbatim from `docx_track_changes.py`: `_TOKEN_RE`, `_WS_RE`, `_Tok`, `_key`, `_tokenize`, `_md_tokens`, `_diff_view`, `_norm`, `_MdBlock`, `_plain_runs`, `_md_blocks`, `_cell_key`, `_md_key`, `_WORD_RE`, `_words`, `_pair`, `_PAIR_SIMILARITY`, `_PAIR_CELLS_CAP` |
| `app/processing/docx_track_changes.py` | imports the names above from `_md_diff` under the same names. No logic change. Word-side code (`_TokenSeq`, `_Planner`, `_a_blocks`, XML edits) stays |
| `app/processing/draft_compare.py` | **new**, pure, no I/O: `CompareResult`, `compare_markdown(left_md, right_md)`, `summary_input(result, max_chars)`, `validate_summary(raw, result, sent_indexes)` |
| `app/socket/handlers/draft_compare.py` | **new** `DraftCompareMixin`: `on_draft_compare_request`, `_run_draft_compare`, `_read_compare_side`, `_summarise_compare`, ledger helpers |
| `app/prompts/drafting.py` | **new** `DRAFT_COMPARE_SUMMARY_INSTRUCTION`, `build_draft_compare_summary_prompt(changes)` |
| `app/socket/schemas.py` | **new** `DraftCompareSide`, `DraftCompareRequestPayload`, `DraftCompareResponsePayload`, `DRAFT_COMPARE_MAX_INLINE_CHARS` |
| `app/socket/backend_events.py` | **new** `DRAFT_COMPARE_REQUEST = "draft_compare_request"`, `DRAFT_COMPARE_RESPONSE = "draft_compare_response"` |
| `app/socket/events.py` | mixin composed into `SocketEventHandler`. **New** `_draft_compare_requests` ledger in `__init__`, handler registered next to `draft_file_build_request` |
| `app/socket/handlers/__init__.py` | export `DraftCompareMixin` |
| `app/socket/client.py` | `@self.sio.on(DRAFT_COMPARE_REQUEST)` shim next to the `DRAFT_DOCX_BUILD_REQUEST` one |
| `app/socket/handlers/run_control.py` | `"draft_compare_request"` added to `_UNSCOPED_EVENTS` |
| `app/core/config.py`, `env.example` | **new** settings (see "Configuration") |
| `tests/test_draft_compare.py` | **new** (pure) |
| `tests/offline/verify_draft_compare.py` | **new** (handler) |
| docs | `docs/contracts/backend-ai-socket-events.md` (new "Comparing draft versions" section), `docs/socket-events.md`, `docs/SOCKET_EVENTS_ARCHITECTURE.md`, `docs/features/drafting-and-templates.md`, `CHANGELOG.md` |

Not changed: `draft_revision_base.load_revision_base` (it refuses open
changes, which a comparison does not need; see Design 3),
`docx_markdown.docx_to_draft_markdown`, the drafting agent and the drafting
session state.

## Event and payload changes
Both events are **new**. No existing payload changes, so the change is
additive to the contract. It still needs backend and frontend sign-off
before release (requirements, open questions). PR label:
`needs-human-review`.

### `draft_compare_request` (backend → AI)
Pydantic, `extra="ignore"`. Ids are stripped and must be non-empty, as in
`DraftDocxBuildRequestPayload`.

| Field | Type | Required | Meaning |
|---|---|---|---|
| `requestId` | string | yes | Idempotency key |
| `workspaceId` | string | yes | Bills the summary to the case; ledger key |
| `userId` | string | yes | Case owner (never changes on a shared case) |
| `draftId` | string | yes | Echoed |
| `left` | `DraftCompareSide` | yes | The older/base version (shown in the left column) |
| `right` | `DraftCompareSide` | yes | The newer version (right column) |
| `summarize` | bool | no, default `true` | Ask for the AI summary |
| `timestamp` | string | no | Ignored except for logs (not logged raw) |

`DraftCompareSide` (**new**; `url`/`sha256`/`version` match the
`LatestDraftVersion` shape, `content`/`format` match
`DraftDocxBuildRequestPayload`):

| Field | Type | Required | Meaning |
|---|---|---|---|
| `version` | int ≥ 0 | yes | Echoed as `leftVersion` / `rightVersion` |
| `url` | string | one of `url` / `content` | Short-lived signed link to the stored .docx. Read once, never stored, logged only via `safe_url` |
| `sha256` | string (hex or base64) | yes when `url` is given | Checked with `digest_matches` against the downloaded bytes |
| `content` | string, ≤ `DRAFT_COMPARE_MAX_INLINE_CHARS` | one of `url` / `content` | Inline draft text |
| `format` | `"markdown"` \| `"html"` | with `content`, default `markdown` | `html` from the in-app editor goes through `html_to_markdown` |

Exactly one of `url` and `content` per side. Both or neither gives
`invalid_request`.

### `draft_compare_response` (AI → backend)
`model_dump(exclude_none=True)`, as `DraftDocxBuildResponsePayload`.

| Field | Type | When | Meaning |
|---|---|---|---|
| `requestId`, `workspaceId`, `draftId` | string | always (readable ones) | Echoed |
| `status` | `"ok"` \| `"error"` | always | |
| `errorCode` | see below | `error` only | Short fixed code, never text or a URL |
| `errorSide` | `"left"` \| `"right"` | `error`, when one side caused it | Which version failed |
| `leftVersion`, `rightVersion` | int | when the request was readable | Echoed |
| `blocks` | list of `CompareBlock` | `ok` only | In reading order, aligned |
| `stats` | `CompareStats` | `ok` only | Counts |
| `summaryStatus` | `"ok"` \| `"partial"` \| `"failed"` \| `"no_changes"` \| `"not_requested"` \| `"disabled"` | `ok` only | Why `summary` is present or absent |
| `summary` | `CompareSummary` | `summaryStatus` `ok` / `partial` | AI summary |
| `metadata` | object | only when a model was called | The usual cost block (`_ingest_usage_metadata`) |

`errorCode` values:

| Code | Cause |
|---|---|
| `invalid_request` | Payload fails validation, or the case is purged / pending purge / being purged (same rule as SIM-216) |
| `base_unreadable` | Download failed or link expired (`BaseUnreadable` other than `too_large`), not a .docx, corrupt, or no text (`scan_review_state` not readable, conversion raised, empty body). Name kept from SIM-219 at the ticket's request |
| `digest_mismatch` | Downloaded bytes do not match `sha256` |
| `too_large` | File over `DRAFT_BASE_MAX_BYTES` (fetch or `scan_review_state` reason `too_large`), side text over `DRAFT_COMPARE_MAX_CHARS`, or the response over `DRAFT_COMPARE_MAX_RESPONSE_BYTES` |
| `timeout` | The run passed `DRAFT_COMPARE_TIMEOUT_SECONDS` |
| `compare_failed` | An unexpected exception in the diff (logged by type name) |

`CompareBlock`:

| Field | Type | When | Meaning |
|---|---|---|---|
| `kind` | `"equal"` \| `"changed"` \| `"inserted"` \| `"deleted"` | always | |
| `blockType` | `"heading"` \| `"para"` \| `"bullet"` \| `"number"` \| `"table"` | always | From `_MdBlock.kind` (the right side's for `changed`) |
| `level` | int | heading / list blocks | Heading level or list depth |
| `leftMarker`, `rightMarker` | string | numbered list blocks | Enumerator (`"3."`) on that side. Display only: renumbering alone is not a change |
| `left` | string | `equal`, `deleted` | Block text. For `equal` the right side is identical and is not repeated |
| `right` | string | `inserted` | Block text |
| `leftSpans`, `rightSpans` | list of `{text, op}` | `changed` only | Word-level highlight. `op` is `equal`/`delete` on the left and `equal`/`insert` on the right. The span texts joined give the side's block text |

Table blocks carry their text one row per line, cells joined by ` | `, so
spans highlight words inside cells.

`CompareStats`: `{insertedBlocks, deletedBlocks, changedBlocks,
unchangedBlocks, insertedWords, deletedWords}`. Word counts use `_words`
and cover inserted/deleted blocks and the insert/delete spans of changed
blocks.

`CompareSummary`: `{overview, materialChanges: [{blockIndex, category,
description}]}`. `blockIndex` indexes `blocks`. `category` is one of
`parties`, `amounts`, `dates`, `reliefs`, `clause_added`, `clause_removed`,
`other`.

## Design

### 1. Shared diff helpers (no behaviour change)
- Move the Markdown-only helpers listed under "Affected code" into
  `app/processing/_md_diff.py`, verbatim, with their constants.
- `docx_track_changes.py` imports them under the same private names, so
  every internal reference and `tests/test_docx_track_changes.py` keep
  working unchanged.
- `_TokenSeq` stays where it is: it is bound to `w:r` elements. Only its
  token type `_Tok` and the tokenizer move.
- `_md_blocks` keeps its lazy import of `app.processing.docx_generator`.

### 2. `compare_markdown(left_md, right_md) -> CompareResult` (pure)
1. Parse each side with `_md_blocks` and key each block with `_md_key`.
   Keys ignore whitespace runs, bold/italic and list enumerators.
2. Pair the two sequences with `_pair(lkeys, rkeys, ltab, rtab)`:
   - equal keys pair first;
   - inside a replaced region, blocks of the same type pair when at least
     half their words match;
   - the pairing keeps document order.
3. Map each pair to a block kind:
   - `(x, y, True)` gives `equal`;
   - `(x, y, False)` gives `changed`;
   - `(x, None)` gives `deleted`;
   - `(None, y)` gives `inserted`.
4. For a `changed` block:
   - tokenize each side with `_md_tokens` over its runs (tables: the
     row/cell text built above);
   - take the diff view (`_diff_view`) of each side;
   - run `SequenceMatcher(None, lkeys, rkeys, autojunk=False).get_opcodes()`;
   - mark tokens `equal` / `delete` (left) and `equal` / `insert` (right);
   - tokens outside the diff view (edge whitespace, edge line breaks) take
     the op of their neighbour;
   - merge adjacent tokens with the same op into one span, so a side's span
     texts joined give its text exactly. A figure such as "1,00,000" is one
     token (`_TOKEN_RE`), so a changed amount is highlighted whole.
5. Compute the stats. Identical inputs give only `equal` blocks and zero
   counts.
6. Bounds: `_pair` already falls back to unpaired blocks past
   `_PAIR_CELLS_CAP`, and side size is capped before this runs
   (`DRAFT_COMPARE_MAX_CHARS`). The function runs in `asyncio.to_thread`.

### 3. Reading a side (`_read_compare_side`, in the handler)
- **Link:**
  1. `fetch_base_docx(url, timeout_seconds=settings.draft_base_download_timeout_seconds, max_bytes=settings.draft_base_max_bytes)`.
     A `BaseUnreadable` with reason `too_large` gives `too_large`; any other
     reason gives `base_unreadable`.
  2. `digest_matches(data, sha256)`. False gives `digest_mismatch`.
  3. In a worker thread, `scan_review_state(data)`. Not readable gives
     `base_unreadable`, or `too_large` for its `too_large` reason (the
     zip-bomb guard).
  4. `docx_to_draft_markdown(data)`. Raises or empty gives
     `base_unreadable`.
  5. The scan's tracked-change and comment counts are only logged as
     counts. A file with open changes is **compared as stored, not
     refused**: unlike a revision, a comparison writes nothing that could
     drop them (open question 4).
- **Inline:** `html_to_markdown` for `html`, else the text as is. Blank
  text gives `base_unreadable` for that side.
- Neither path runs `normalize_if_enabled`. The normaliser repairs text,
  which would hide or invent differences. Both sides are compared as
  written.
- After conversion, a side over `DRAFT_COMPARE_MAX_CHARS` gives
  `too_large`.
- The two sides are read concurrently (`asyncio.gather`). On failure, the
  first error in left-then-right order is reported with its `errorSide`.
- Bytes and URLs live only in local variables for the run. They are never
  cached, stored or logged.

### 4. Summary (one model call, optional)
- Skipped with `summaryStatus` and no model call when:
  - `summarize` is false: `not_requested`;
  - `DRAFT_COMPARE_SUMMARY_ENABLED=false`: `disabled`;
  - there are no non-equal blocks: `no_changes`.
- `summary_input(result, max_chars)` lists only the non-equal blocks in
  order, with their index, kind, type, and left/right text, up to
  `DRAFT_COMPARE_SUMMARY_MAX_CHARS` (**new**, 60,000).
  - Equal blocks never go to the model.
  - When the cap cuts the list, the blocks not sent are not summarised and
    `summaryStatus` is `partial`. The diff itself is always complete.
- `build_draft_compare_summary_prompt(changes)` and
  `DRAFT_COMPARE_SUMMARY_INSTRUCTION` in `app/prompts/drafting.py`. The
  model is told to:
  - describe the changes neutrally;
  - flag changes to parties, amounts, dates and reliefs, and clauses added
    or removed;
  - use only text present in the changes, and add no fact, figure, name or
    legal opinion;
  - return JSON `{overview, materialChanges[]}`.

  No role, case summary or participant goes into the prompt.
- Call: `gemini_client.generate(prompt, system_instruction=…, temperature=0.1, max_tokens=4000, task="draft_compare_summary")`.
  - The call is inside `asyncio.timeout(DRAFT_COMPARE_SUMMARY_TIMEOUT_SECONDS)`
    (**new**, 60), on top of the router's `gemini_request_timeout_seconds`.
  - The result is checked with `is_generation_error()` before parsing. A
    `blocked` result is final and is not retried.
- `validate_summary(raw, result, sent_indexes)` (pure):
  - parse the JSON;
  - drop items whose `blockIndex` was not sent or whose `category` is not
    in the enum;
  - trim descriptions to 400 characters and the overview to 1,200;
  - keep at most 20 items;
  - drop an item that adds a figure:
    `find_dropped_case_figures(description, cited_left + "\n" + cited_right)`
    returns figures in the description that are absent from the cited
    block;
  - drop an item that adds a name:
    `find_ungrounded_proper_nouns(description, [cited_left, cited_right])`;
  - apply the same two checks to the overview against all sent text. A
    failing overview is replaced by "" (it is kept only when it passes).

  Both helpers live in `app/socket/event_utils.py`.
- Any failure (error sentinel, timeout, bad JSON, nothing valid left) gives
  `summaryStatus: failed` and no `summary`. The diff is still sent with
  `status: ok`.
- Cost: the whole runner `_run_draft_compare` is decorated `@meter_usage`,
  so the `llm_call` line's feature is `draft_compare`. The route key is the
  explicit `task="draft_compare_summary"`. The runner reads
  `current_usage()`. When tokens were recorded, the response carries
  `metadata = self._ingest_usage_metadata(workspace_id, usage)`, which
  drains the workspace ledger (`drain_for_emit`). The event runs in the
  handler's logging context, which carries `workspace_id`, so the ledger
  bills the case. This is the SIM-216 pattern.

### 5. Handler flow (`on_draft_compare_request`)
Mirrors `on_draft_docx_build_request` line for line where it can:
1. Build `echo` from readable raw ids. Validate. On failure, answer
   `invalid_request` with the echo, or answer nothing (logged) when there is
   no readable `requestId`.
2. De-dupe in `_draft_compare_requests[workspaceId][requestId] = {status, ts, response}`:
   - `in_flight` and younger than timeout + 60 s: swallow;
   - `done` and younger than **new** `DRAFT_COMPARE_REPLAY_SECONDS` (600):
     re-emit the cached response. Every answer is replayed, `error`
     included, as in SIM-216.
3. Refuse a purged / pending-purge / persistence-blocked workspace
   (`is_workspace_purged`, `_pending_purges`,
   `is_workspace_persistence_blocked`) with `invalid_request`, not cached.
   **No `cancel_pending_purge`** (see Decisions).
4. Prune the ledger, mark `in_flight`, and
   `self._track_background_task(asyncio.create_task(self._run_draft_compare(req, echo)), label="draft_compare")`.
5. `_run_draft_compare`, under `asyncio.timeout(DRAFT_COMPARE_TIMEOUT_SECONDS)`
   (**new**, 120): read both sides, compare in a thread, summarise.
   - `asyncio.CancelledError` is caught **before** `except Exception`: log,
     drop the ledger entry so a re-send runs again, re-raise. Shutdown only:
     the event is unscoped.
   - `TimeoutError` gives `timeout`. Any other exception gives
     `compare_failed`, logged by exception type name only.
6. Re-check the purge. If it started meanwhile, answer `invalid_request` and
   do not cache. There is no file to delete: the comparison creates none.
7. Serialise the response. If it is over `DRAFT_COMPARE_MAX_RESPONSE_BYTES`,
   replace it with `error` / `too_large`, keeping any `metadata` so the
   spend is still reported.
8. Cache it as `done`, emit through `self._socket_client.emit(DRAFT_COMPARE_RESPONSE, …)`,
   and log the summary line.

### 6. Configuration (`app/core/config.py`, all **new** except the reused two)
| Setting | Default | Use |
|---|---|---|
| `draft_compare_timeout_seconds` | 120 | Cap on one run |
| `draft_compare_max_chars` | 500,000 | Text cap per side after conversion |
| `draft_compare_max_response_bytes` | 900,000 | Serialised response cap |
| `draft_compare_summary_enabled` | `true` | Kill switch for the model call |
| `draft_compare_summary_max_chars` | 60,000 | Changed-block text sent to the model |
| `draft_compare_summary_timeout_seconds` | 60 | Cap on the summary call |
| `draft_base_download_timeout_seconds`, `draft_base_max_bytes` | 30 s, 25 MB | **Reused** (SIM-219) for each side's download |

`DRAFT_COMPARE_MAX_INLINE_CHARS` in `schemas.py` equals
`DRAFT_DOCX_BUILD_MAX_CONTENT_CHARS` (2,000,000). It is the validation cap
on raw inline input. `draft_compare_max_chars` is the compare cap after
conversion. `DRAFT_COMPARE_REPLAY_SECONDS` (600) is a module constant like
`DOCX_BUILD_REPLAY_SECONDS`.

### 7. Logging
- One summary line per comparison:
  `draft_compare status= error= side= left_src=url|inline right_src= left_chars= right_chars= blocks= changed= inserted= deleted= summary=<summaryStatus> model_called= bytes= delivered= duration=`.
- Sizes are logged via `chars()`. A download failure is logged inside
  `fetch_base_docx` with `safe_url`. Open-change counts are logged as
  numbers.
- Never logged: draft text, spans, summary text, version links, or the
  `sha256` value.
- Re-send swallow and replay lines are the same as SIM-216.

## Checklist against CLAUDE.md
- **Role gate:** n/a. The comparison is deterministic text diffing, and the
  summary is a neutral description of changes, like chat. Neither is
  role-framed nor produces a panel. The prompt carries no role, and nothing
  role-dependent is computed. Flagged for the reviewer to confirm.
- **Long-running work:** `_track_background_task`; the handler returns at
  once. Nothing is cached for reconnect replay of panels (this is not a
  panel). The answer is kept in the `requestId` ledger for 10 minutes, so
  the backend's re-send after a reconnect gets it.
- **Loaders / `CancelledError`:** no `workspace:refresh`, so no loader is
  armed. `CancelledError` is caught before `except Exception`, logged, the
  ledger entry is dropped, and the error is re-raised. The summary call's
  own `CancelledError` is not swallowed.
- **Emits / stop fence:** `self._socket_client.emit` only; the bool is
  logged as `delivered=`. The event is added to `_UNSCOPED_EVENTS`, so a
  `workspace_stop_request` neither fences nor cancels it (a stop must not
  eat the backend's answer, as for `draft_file_build_request`).
- **Model calls:** through `gemini_client.generate` (router) with
  `task="draft_compare_summary"`. Works with `GATE0_ENFORCE=true`: there is
  no direct provider path and no provider SDK import. `is_generation_error()`
  is checked, and a `blocked` result is final. The user's `aiModel` choice
  is not read on this event (the request carries none). The router default
  for the task applies.
- **Paid calls metered:** the model call is recorded by the router (lowest
  call site). `@meter_usage` on the runner provides the scope; the workspace
  ledger bills the case. `metadata` is present only when a model was called.
  No other paid API is used: downloads are free, and there is no OCR on a
  .docx.
- **New caches and purge:** one ledger, `_draft_compare_requests`, keyed by
  workspace id at the top level, so the `_clear_workspace_memory`
  `self.__dict__` sweep erases it, including cached responses that hold
  draft text. No module-level state, no Qdrant write, no file, no GCS
  object. The comparison holds no other workspace state, so the purge needs
  no new step.
- **Ingestion/deletion helpers:** n/a. No evidence is ingested or deleted;
  the manifest, the removed-evidence ledger and the vector store are not
  touched.
- **`mutations_allowed`:** n/a. Not a chat path, and it writes no workspace
  state. A `view` collaborator may compare.
- **Logging:** as in Design 7. No payloads, draft text, names or URLs.
  `tests/offline/verify_logging.py` must pass.
- **PII:** the summary prompt sends draft text (changed blocks only) to the
  model unredacted, as the drafting chat's render and translate calls do
  today. No evidence, case summary or participant is added. Flagged for
  human review.

## Risks and rollback
- **Response too large for the backend.** A long draft with many changes
  can exceed the Socket.IO message limit. Mitigations: equal blocks carry
  text once, changed blocks carry spans only, and the `too_large` cap
  applies. Open question 2 must be answered before release.
- **Helper extraction changes tracked changes.** The move is verbatim, and
  `tests/test_docx_track_changes.py` plus
  `tests/offline/verify_draft_revise_from_base.py` must pass unchanged.
  Reverting the commit restores the old module.
- **Summary states a fact not in the drafts.** Mitigated by the prompt, the
  figure and proper-noun checks, and `blockIndex` validation. A paraphrase
  that misreads a change (without a new figure or name) can still get
  through. The UI should label the summary as AI-generated (frontend note).
- **Cost.** At most one call per comparison, bounded input (60,000
  characters) and output (4,000 tokens). A replay never calls the model
  again.
- **Rollback:**
  - `DRAFT_COMPARE_SUMMARY_ENABLED=false` stops all model calls; the diff
    still works;
  - removing the event registration (revert) makes the backend's request go
    unanswered. The backend owns the timeout and the UI fallback (open
    question for the backend).

## Test plan
- `tests/test_draft_compare.py` (**new**, pure, fictional text):
  - identical inputs are all `equal`;
  - insert / delete / changed paragraph;
  - a changed amount is one span;
  - a heading change;
  - a list renumbered by an insertion is not counted as a change and the
    markers are kept;
  - bold-only change is `equal`;
  - a table cell change;
  - a reordered paragraph gives deleted + inserted;
  - span texts join to the block text;
  - stats;
  - `summary_input` excludes equal blocks and honours the cap (`partial`);
  - `validate_summary` drops unknown indexes and categories, an invented
    figure and an invented name, and over-long text.
- `tests/test_docx_track_changes.py`: unchanged, must pass.
- `tests/offline/verify_draft_compare.py` (**new**). It runs the real
  handler through `event_handler.handle`, with a `_FakeSocket` whose `emit`
  returns `True`, a stubbed `fetch_base_docx` serving fictional .docx bytes
  built with `docx_generator`, and a stubbed `gemini_client.generate`.
  Groups:
  1. ok via links;
  2. ok inline (Markdown and HTML);
  3. digest mismatch;
  4. unreadable (download error, not a docx, empty);
  5. too large (download, text, response);
  6. invalid payloads, no `requestId`;
  7. re-send in flight;
  8. cached re-send (ok and error);
  9. summary error sentinel / timeout / bad JSON gives the diff with
     `failed`;
  10. `summarize=false` and no changes make no model call;
  11. `metadata` only with a model call;
  12. purge: pending refused and not revoked, purge mid-run, ledger swept;
  13. stop does not cancel or fence it;
  14. timeout;
  15. log hygiene (no draft text, link or digest in any line);
  16. open-changes file compared, counts logged.
- `tests/offline/verify_draft_revise_from_base.py`: unchanged, must pass
  (shares the fetch and the moved helpers).
- `make lint`, `make test`.
- **`make e2e` is required before deploy** (handlers touched; ticket note).
  A human runs it: it makes billed calls. `make e2e` does not drive this
  event, so also do a **manual** check with `make run` against a connected
  backend: compare two saved versions with link sides, and one with an
  inline side.

## Implementation tasks
1. Move the Markdown helpers to `app/processing/_md_diff.py`; re-import
   them in `docx_track_changes.py`. Run `tests/test_docx_track_changes.py`.
   (`refactor`, no behaviour change.)
2. `app/processing/draft_compare.py`: `compare_markdown` + stats +
   `tests/test_draft_compare.py` diff cases.
3. `summary_input` / `validate_summary` + the prompt in
   `app/prompts/drafting.py` + their tests.
4. Settings in `config.py` / `env.example`; schemas; event constants.
5. `DraftCompareMixin` handler + registration (`events.py`,
   `handlers/__init__.py`, `client.py`, `_UNSCOPED_EVENTS`).
6. `tests/offline/verify_draft_compare.py`.
7. Contract section, `docs/socket-events.md`,
   `docs/SOCKET_EVENTS_ARCHITECTURE.md`,
   `docs/features/drafting-and-templates.md`, `CHANGELOG.md` (call out the
   new events).

## Open questions (backend / frontend)
1. **Size limits (backend):** largest stored .docx per version, and the
   largest inline text. The defaults are 25 MB / 500,000 characters.
2. **Response size (backend):** the server's `maxHttpBufferSize`. Is a
   900 KB answer acceptable, or should large comparisons be paged or sent
   compressed? Paging is out of scope for this story.
3. **Moved paragraphs (product/frontend):** shown as deleted + inserted
   today. Is move detection needed in a follow-up?
4. **Open changes (backend):** can a stored version carry open tracked
   changes or comments? Today such a file is compared on the text
   `docx_to_draft_markdown` reads, and python-docx's treatment of
   `w:ins` / `w:del` runs has not been tested for this. Should it instead be
   refused (new code `open_changes`) or flagged?
5. **Error codes (backend):** confirm `invalid_request`, `timeout`,
   `compare_failed` and `errorSide` in addition to the ticket's three.
6. **Block shape (frontend):** confirm that an equal block carries `left`
   only, a changed block carries spans only (no plain `left`/`right`),
   numbered items carry `leftMarker`/`rightMarker`, and tables come as
   ` | `-joined rows. Confirm the stats names (`insertedBlocks`, …,
   `insertedWords`, `deletedWords`).
7. **Backend timeout:** how long the backend waits before it shows the
   comparison failed. The AI's cap is 120 s.
8. **`sha256` required:** the design requires it for a link side, as the
   ticket implies. The backend should confirm it always has the digest.
9. ~~**Purge rule.**~~ Resolved 2026-11-30: the tech lead confirmed
   refuse-and-do-not-revoke (see Decisions).

## Decisions
- **No `cancel_pending_purge`; a deleted case is refused.**
  - A comparison reads versions the backend already stores. It is not the
    lawyer adding to the case, and the backend's own deletion would already
    have removed the version links.
  - Letting it revoke a purge could keep a deleted case's AI-held data
    alive, so it follows the SIM-216 decision.
  - This deviates from the general rule in `.claude/rules/socket-handlers.md`.
    Confirmed by the tech lead on 2026-11-30 (Risk & Backlogs R-28).
- **Unredacted text to the model is accepted** (tech lead, 2026-11-30),
  the same as the drafting render and translate calls. Only changed blocks
  are sent, and nothing but sizes is logged (Risk & Backlogs R-27).
- **Unscoped event.** A stop cancels a running update. A comparison is not
  part of one.
- **`load_revision_base` is not reused as a whole.** It refuses open
  changes (a revision rule) and folds the digest failure into
  `base_unreadable`. The ticket wants a distinct `digest_mismatch`. Its
  parts (`fetch_base_docx`, `digest_matches`, `scan_review_state`,
  `docx_to_draft_markdown`) are reused instead.
- **No normaliser.** Both sides are compared as written (Design 3).
- **`@meter_usage` on the runner, not on the summary helper.** A nested
  scope on the helper would hide its tokens from the runner's
  `current_usage()`, and the `model_called` check reads that. The explicit
  `task=` keeps the route key stable.
- **Renumbering and formatting are not changes.** `_md_key` ignores
  enumerators and bold/italic. Otherwise one inserted clause would mark
  every following numbered paragraph as changed.

### Recorded during implementation (developer, 2026-11-30)
- **The run cap wraps reading and diffing; the summary gets what is left.**
  Design 5 put the whole run under `asyncio.timeout(DRAFT_COMPARE_TIMEOUT_SECONDS)`.
  A summary still running at that cap would then have turned a finished diff
  into `timeout`, against "the summary failing never loses the diff". The
  runner instead takes one deadline: reading both sides and `compare_markdown`
  run under it (`timeout` past it), and the summary runs under
  `min(DRAFT_COMPARE_SUMMARY_TIMEOUT_SECONDS, time left)`; a summary past that
  is `summaryStatus: failed` with the diff intact. The answer still lands
  within the run cap.
- **A blocked summary.** The router returns `""` for a content-filter block
  (not an error sentinel), so it reaches `validate_summary`, finds nothing
  valid and becomes `failed`. Nothing is retried. Covered by
  `tests/test_draft_compare.py::test_summary_blocked_not_retried` with the
  router's scripted fake providers.
- **One changed block bigger than the summary budget** is sent cut to fit,
  marked `partial`, rather than leaving the summary with nothing to send.
- **`blockType` of an `equal` block** is the right side's, as for `changed`
  (the key ignores type, so a paragraph restyled as a heading with the same
  text is `equal`).
- **Open-change counts** are logged on their own line per side
  (`draft_compare side= open_changes tracked= comments=`), not on the summary
  line, which stays one per comparison.
- **`html_to_markdown` runs in a worker thread** for an inline HTML side, like
  every other parse in the run.
