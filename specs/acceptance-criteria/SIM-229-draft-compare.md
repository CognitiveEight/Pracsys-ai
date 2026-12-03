# SIM-229: Compare two draft versions side by side — acceptance criteria

- **Requirements:** `specs/requirements/SIM-229-draft-compare.md`
- **Design:** `specs/technical-design/SIM-229-draft-compare.md`

All fixtures are fictional: invented drafts, invented names and figures. No
real link and no real digest. `P` = `tests/test_draft_compare.py`, `V` =
`tests/offline/verify_draft_compare.py` (group number in brackets). Test
names in `P` are proposed; the tester agent may rename them, keeping one
check per row.

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | two identical Markdown drafts | `compare_markdown` runs | every block is `equal`; all change counts are 0 | `P::test_identical_inputs_all_equal` |
| AC-2 | a paragraph added in the right draft | compared | one `inserted` block with `right` text at the right position; `insertedBlocks=1` | `P::test_inserted_block` |
| AC-3 | a paragraph removed in the right draft | compared | one `deleted` block with `left` text; `deletedBlocks=1` | `P::test_deleted_block` |
| AC-4 | one word changed in a paragraph | compared | one `changed` block; `leftSpans` has that word as `delete`, `rightSpans` has the new word as `insert`, everything else `equal` | `P::test_changed_block_word_spans` |
| AC-5 | a changed amount (e.g. a fictional "1,00,000" → "1,50,000") | compared | the whole figure is one `delete` span and one `insert` span | `P::test_changed_figure_is_one_span` |
| AC-6 | any changed block | compared | joining a side's span texts gives that side's block text exactly | `P::test_spans_rebuild_block_text` |
| AC-7 | a clause inserted in a numbered list, so every later item is renumbered | compared | only the new item is `inserted`; later items are `equal` and carry `leftMarker`/`rightMarker` | `P::test_renumbering_is_not_a_change` |
| AC-8 | a paragraph made bold with no text change | compared | the block is `equal` | `P::test_formatting_only_is_equal` |
| AC-9 | one table cell changed | compared | one `changed` block, `blockType: table`, spans highlight the cell's word | `P::test_table_cell_change` |
| AC-10 | a paragraph moved to another place | compared | `deleted` at the old place and `inserted` at the new place (no move detection) | `P::test_moved_paragraph_is_delete_plus_insert` |
| AC-11 | a mixed set of changes | compared | `stats` match the blocks (`insertedBlocks`, `deletedBlocks`, `changedBlocks`, `unchangedBlocks`, `insertedWords`, `deletedWords`) | `P::test_stats` |
| AC-12 | the helper extraction to `_md_diff.py` | the tracked-changes suite runs | `tests/test_docx_track_changes.py` and `verify_draft_revise_from_base.py` pass with no edits to either | `tests/test_docx_track_changes.py` (unchanged) |
| AC-13 | valid link sides with matching `sha256` | `draft_compare_request` handled | one `draft_compare_response`: `status: ok`, ids and `leftVersion`/`rightVersion` echoed, `blocks`, `stats`, `summaryStatus: ok`, `summary` | V [1] |
| AC-14 | inline sides, one Markdown and one editor HTML | handled | `status: ok`; the HTML side compared on its converted Markdown | V [2] |
| AC-15 | a link side whose bytes do not match `sha256` | handled | `status: error`, `errorCode: digest_mismatch`, `errorSide` names that side; no model call | V [3] |
| AC-16 | a link that fails, a file that is not a .docx, or an empty body | handled | `error` / `base_unreadable` with `errorSide`; no model call | V [4] |
| AC-17 | a file over `DRAFT_BASE_MAX_BYTES`, a side over `DRAFT_COMPARE_MAX_CHARS`, or a response over `DRAFT_COMPARE_MAX_RESPONSE_BYTES` | handled | `error` / `too_large` (with `errorSide` for a side) | V [5] |
| AC-18 | a missing field, both or neither of `url`/`content` on a side, a link side without `sha256`, an over-long inline `content` | handled | `error` / `invalid_request` with the readable ids | V [6] |
| AC-19 | a request with no readable `requestId` | handled | nothing emitted; one warning logged | V [6] |
| AC-20 | duplicate `requestId` while the first run is in flight | re-sent | swallowed: one run, one response | V [7] |
| AC-21 | duplicate `requestId` within 10 minutes of an `ok` or `error` answer | re-sent | the same response again; no fetch, no model call | V [8] |
| AC-22 | the summary model returns the error sentinel, times out, or returns bad JSON | handled | `status: ok` with full `blocks` and `stats`, `summaryStatus: failed`, no `summary` | V [9] |
| AC-23 | `summarize: false`, or `DRAFT_COMPARE_SUMMARY_ENABLED=false`, or identical versions | handled | no model call; `summaryStatus` is `not_requested` / `disabled` / `no_changes` | V [10] |
| AC-24 | a comparison with changes | the summary prompt is built | only non-equal blocks are in it; equal-block text is absent | `P::test_summary_input_excludes_equal_blocks` |
| AC-25 | changed text over `DRAFT_COMPARE_SUMMARY_MAX_CHARS` | summarised | only blocks up to the cap are sent; `summaryStatus: partial`; `blocks` still complete | `P::test_summary_input_cap_partial` |
| AC-26 | model output citing an unknown `blockIndex`, an unknown category, a figure not in the cited block, or a name not in the cited block | validated | those items are dropped; valid items kept | `P::test_validate_summary_drops_invented_content` |
| AC-27 | a run that called the model | answered | `metadata` with tokens, price and `messageId`; absent when no model was called | V [11] |
| AC-28 | a case pending purge, purged, or being purged | handled | `invalid_request`; the pending purge is **not** revoked; nothing cached | V [12] |
| AC-29 | the purge starts while a comparison runs | the run finishes | `invalid_request`; nothing cached | V [12] |
| AC-30 | a completed comparison in the ledger | the workspace is purged | `_draft_compare_requests` for that workspace (with its draft text) is erased | V [12] |
| AC-31 | a comparison in flight | `workspace_stop_request` for the case | the comparison is not cancelled and not fenced; it still answers | V [13] |
| AC-32 | a run longer than `DRAFT_COMPARE_TIMEOUT_SECONDS` | handled | `error` / `timeout`, answered at the cap | V [14] |
| AC-33 | any comparison, ok or error | logged | one `draft_compare status=…` line; no draft text, span text, summary text, link or digest in any log line | V [15] |
| AC-34 | a stored version with open tracked changes or comments | handled | compared as stored (`status: ok`); the counts appear only as numbers in the log | V [16] |
| AC-35 | a real backend | the lawyer compares two saved versions (link sides) and a saved version against inline text | both answers render side by side with highlights and a summary | **manual**: needs a live backend and the frontend view |

## Negative and edge cases
- **Duplicate `requestId`:** AC-20 (in flight), AC-21 (answered). A re-send
  after a shutdown cancel runs again, because the ledger entry is dropped on
  `CancelledError` (V [7]).
- **Stop mid-run:** AC-31. The event is unscoped and never fenced.
- **Disconnect during the run:** the emit's bool is logged as
  `delivered=no`. The answer stays cached and is replayed to the backend's
  re-send after reconnect (V [8], with the fake socket returning `False`
  once). It is not put in `PENDING_FEATURE_DELIVERY`: that buffer is for
  `document_feature_response`.
- **`view` collaborator:** n/a for gating. The event writes no workspace
  state and carries no asker, so it behaves the same for anyone the backend
  lets press "Compare". There is nothing to check beyond AC-13.
- **Model error / timeout / safety block:** AC-22. A `blocked` result is
  treated as `failed` and is not retried on another provider
  (`P::test_summary_blocked_not_retried`, router-level fake).

## Non-functional
- No new log line contains payloads, draft text, names, URLs or digests
  (`tests/offline/verify_logging.py` passes; V [15]).
- The summary's cost appears in the response `metadata` and in the
  workspace's running total (AC-27). An `llm_call` line carries feature
  `draft_compare`.
- No new dependency.
- Diff and parsing run in worker threads; the event loop is not blocked
  (code review).

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
      (AC-35)
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run by a human before deploy (handlers touched). It does
      not drive this event, so AC-35 is also required
- [ ] `CHANGELOG.md` updated; the two new socket events called out
- [ ] Contract section added to `docs/contracts/backend-ai-socket-events.md`
      and signed off by the backend; block shape confirmed by the frontend
- [ ] PR labelled `needs-human-review`
