# SIM-245: Drafting Assistant — revise a draft that has pending tracked changes or comments — acceptance criteria

- **Requirements:** `specs/requirements/SIM-245-revise-with-pending-changes.md`
- **Design:** `specs/technical-design/SIM-245-revise-with-pending-changes.md`

## How to read this
- Each criterion maps to exactly one automated check, or is marked
  **manual** with the reason.
- Fixtures are fictional .docx files built in memory from raw XML
  (`tests/pending_changes_docx.py`) or rendered from fictional Markdown. No
  network, model or storage.
- "Setting on" means `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED=true` (the
  default), pinned in the test.
- "AI author" means `SimplerToday AI` (`AI_AUTHOR`).

## Accepting pending changes (`accept_tracked_changes`)
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | a `w:ins` in a paragraph | accepted | the inserted text stays; no `w:ins` remains; count 1 | `tests/test_docx_accept_changes.py::test_insertion_is_kept_and_unwrapped` |
| AC-2 | a `w:del` | accepted | the deleted text is gone; no `w:del`/`w:delText` remains | `tests/test_docx_accept_changes.py::test_deletion_is_removed` |
| AC-3 | a `w:moveFrom`/`w:moveTo` pair with range markers | accepted | moved-from text gone, moved-to text kept, range markers gone | `tests/test_docx_accept_changes.py::test_move_from_removed_and_move_to_kept` |
| AC-4 | `w:rPrChange` and `w:pPrChange` | accepted | the records are dropped; the current `w:b` and `w:jc` stay | `tests/test_docx_accept_changes.py::test_property_changes_are_dropped_and_current_formatting_stays` |
| AC-5 | a deleted paragraph mark | accepted | the paragraph merges into the next | `tests/test_docx_accept_changes.py::test_deleted_paragraph_mark_merges_into_the_next_paragraph` |
| AC-6 | a fully deleted paragraph (content and mark) | accepted | the paragraph disappears | `tests/test_docx_accept_changes.py::test_fully_deleted_paragraph_disappears` |
| AC-7 | an inserted paragraph mark record | accepted | the record is dropped, the paragraph kept | `tests/test_docx_accept_changes.py::test_inserted_paragraph_mark_record_is_dropped` |
| AC-8 | a deleted table row and an inserted one | accepted | the deleted row is removed, the inserted row kept | `tests/test_docx_accept_changes.py::test_deleted_table_row_and_cell_records` |
| AC-9 | pending changes in a header, footer, footnote and endnote | accepted | each part reads the accepted text | `tests/test_docx_accept_changes.py::test_headers_footers_footnotes_and_endnotes_are_accepted` |
| AC-10 | comment markers inside deleted text | accepted | the markers and reference survive; `comments.xml` byte-identical | `tests/test_docx_accept_changes.py::test_comment_markers_inside_deleted_text_are_kept` |
| AC-11 | parts with nothing pending | accepted | copied byte for byte | `tests/test_docx_accept_changes.py::test_other_parts_are_copied_byte_for_byte` |
| AC-12 | the AI's own earlier tracked changes | accepted | accepted like any author's | `tests/test_docx_accept_changes.py::test_ai_tracked_changes_are_accepted_too` |
| AC-13 | a clean file / an unreadable file / a forced self-check mismatch | accepted | `none` with the same bytes / `failed` / `failed`; never raises | `tests/test_docx_accept_changes.py::test_clean_file_is_returned_unchanged`, `::test_unreadable_file_fails_without_raising`, `::test_self_check_failure_returns_failed` |

## Keeping the lawyer's comments (`carry_lawyer_comments`)
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-14 | a clean rebuild holding the commented texts | carried | every lawyer comment is anchored on its text; the reply goes with its thread; all have a reference | `tests/test_docx_lawyer_comments.py::test_clean_target_gets_every_lawyer_comment_on_its_text` |
| AC-15 | a carried reply | carried | author, date, initials, text and `annotationRef` are kept | `tests/test_docx_lawyer_comments.py::test_author_date_initials_and_text_are_kept` |
| AC-16 | a thread with extended parts | carried | `paraIdParent`, `done`, durable ids and the extensible entries are carried; package parts and relationships exist | `tests/test_docx_lawyer_comments.py::test_reply_threading_and_extended_parts_are_carried` |
| AC-17 | a base with an AI comment | carried | the AI comment is never carried | `tests/test_docx_lawyer_comments.py::test_ai_comments_are_never_carried` |
| AC-18 | curly quotes and double spaces in the base, plain in the target | carried | normalised match | `tests/test_docx_lawyer_comments.py::test_normalised_match_when_the_exact_text_differs` |
| AC-19 | commented text gone from the target | carried | the whole first non-empty body paragraph | `tests/test_docx_lawyer_comments.py::test_text_gone_falls_back_to_the_first_non_empty_body_paragraph` |
| AC-20 | a lawyer reply whose parent (an AI comment) was stripped | carried | it becomes a thread root; the parent link is dropped | `tests/test_docx_lawyer_comments.py::test_reply_to_a_stripped_ai_comment_becomes_a_thread_root` |
| AC-21 | a reply with no markers of its own | carried | it stays without markers, threaded | `tests/test_docx_lawyer_comments.py::test_reply_without_its_own_markers_stays_without_markers` |
| AC-22 | colliding `paraId` / `durableId` in the target | carried | renamed; the reply's parent link follows; ids unique | `tests/test_docx_lawyer_comments.py::test_colliding_ids_are_renamed_and_the_thread_follows` |
| AC-23 | a tracked file that already holds the comments | carried | kept in place, file not rewritten | `tests/test_docx_lawyer_comments.py::test_tracked_target_keeps_comments_in_place` |
| AC-24 | the AI deleted all the commented text, the same words exist elsewhere | carried | re-anchored there; tracked-change count unchanged | `tests/test_docx_lawyer_comments.py::test_tracked_target_reanchors_a_comment_whose_text_the_ai_deleted` |
| AC-25 | the AI edited part of the commented text | carried | kept where it is (design D1) | `tests/test_docx_lawyer_comments.py::test_tracked_target_keeps_a_comment_beside_an_ai_edit_of_its_text` |
| AC-26 | a comment anchored in a header | carried | kept | `tests/test_docx_lawyer_comments.py::test_comment_in_a_header_is_kept` |
| AC-27 | no lawyer comment / unreadable target / self-check mismatch / empty body | carried | `none` / `failed` with the target unchanged | `tests/test_docx_lawyer_comments.py::test_no_lawyer_comments_returns_the_target_unchanged`, `::test_unreadable_target_fails_and_returns_it_unchanged`, `::test_self_check_failure_returns_the_target_unchanged`, `::test_empty_target_body_fails_without_losing_the_file` |

## The revision turn (`drafting_agent.handle_turn`)
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-28 | setting on; a base with an insertion, a deletion and comments | a revision is asked | the prompt holds the inserted text, not the deleted; the tracked file's pending changes are all by the AI author | `tests/test_draft_revise_pending_changes.py::test_pending_changes_are_accepted_and_the_ai_revises_the_result` |
| AC-29 | the same | the reply arrives | `content` ends with "N pending changes were accepted before revising." (N = the scan's count); `draftDocument.content` does not | `tests/test_draft_revise_pending_changes.py::test_reply_states_the_count_only` |
| AC-30 | one pending change | the reply arrives | "1 pending change was accepted before revising." | `tests/test_draft_revise_pending_changes.py::test_one_change_reads_singular` |
| AC-31 | comments, no tracked changes | the reply arrives | no count sentence; both comments in the file | `tests/test_draft_revise_pending_changes.py::test_comments_only_base_has_no_count_sentence` |
| AC-32 | the tracked path | the file is delivered | the root and the reply are kept, anchored on their text, thread intact | `tests/test_draft_revise_pending_changes.py::test_lawyer_comments_and_reply_kept_in_the_tracked_file` |
| AC-33 | the clean rebuild (SIM-220 off) | the file is delivered | both comments carried and anchored on their text | `tests/test_draft_revise_pending_changes.py::test_lawyer_comments_kept_in_the_clean_rebuild` |
| AC-34 | an AI comment in the base | the file is delivered | AI comment stripped, lawyer comments kept | `tests/test_draft_revise_pending_changes.py::test_ai_comments_are_stripped_and_lawyer_comments_kept` |
| AC-35 | SIM-234 comments on | the file is delivered | the new review's AI comments come after the lawyer's | `tests/test_draft_revise_pending_changes.py::test_new_review_comments_are_added_after_the_lawyers` |
| AC-36 | setting on; `latestVersion.openChanges` true | a revision is asked | the file is downloaded and revised | `tests/test_draft_revise_pending_changes.py::test_backend_open_changes_flag_no_longer_refuses` |
| AC-37 | any turn | it returns | the turn state is reset | `tests/test_draft_revise_pending_changes.py::test_turn_state_is_turn_local` |
| AC-38 | a full revision turn | logs are captured | count lines present; no comment text, author, commented text, inserted text or URL | `tests/test_draft_revise_pending_changes.py::test_logs_counts_only` |
| AC-39 | an unreadable base, setting on | a revision is asked | `base_unreadable`, no model call, no upload | `tests/test_draft_revise_pending_changes.py::test_unreadable_base_still_refuses` |
| AC-40 | acceptance fails | a revision is asked | `base_unreadable`, no model call | `tests/test_draft_revise_pending_changes.py::test_failed_accept_refuses_as_unreadable` |
| AC-41 | setting off | a revision is asked | `open_changes` with counts and the SIM-219 message, no model call | `tests/test_draft_revise_pending_changes.py::test_flag_off_restores_the_refusal` |
| AC-42 | setting off; `openChanges` true | a revision is asked | `open_changes` before any download | `tests/test_draft_revise_pending_changes.py::test_flag_off_backend_flag_refuses_before_download` |
| AC-43 | `_inspect` on a base with changes and comments | inspected | accepted count, accepted Markdown, the comment source kept | `tests/test_draft_revise_pending_changes.py::test_inspect_reports_the_accepted_count_and_keeps_the_comment_source` |
| AC-44 | the real chat handler, setting on | a base with a pending deletion and a comment arrives | `draftDocument`, no refusal, count sentence, payload validates; `openChanges: "open"` is not refused | `tests/offline/verify_draft_revise_from_base.py` group 35 `pending_accepted` |
| AC-45 | the real chat handler, setting off | the same base arrives | the SIM-219 refusal (groups 3 and 27 unchanged) | `tests/offline/verify_draft_revise_from_base.py` groups 3, 27 |

## Backend
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-46 | a latest ready version with `openChanges` `open`, `unknown` or missing | `assertCanRevise` | resolves (no refusal) | `src/drafts/draft-revision-guard.service.spec.ts` "open changes no longer refuse (SIM-245)" |
| AC-47 | an open session or a pending save over a version with open changes | `assertCanRevise` | still `DRAFT_EDITOR_OPEN` / `DRAFT_FILE_SAVING` | `src/drafts/draft-revision-guard.service.spec.ts` "still refuses …" |
| AC-48 | the code constant | read | `DRAFT_HAS_OPEN_CHANGES` still in `DRAFT_REVISION_REFUSAL_CODES` | `src/drafts/draft-revision-guard.service.spec.ts` "keeps DRAFT_HAS_OPEN_CHANGES …" |
| AC-49 | the real gateway and MongoDB, newest version `openChanges: open` | the owner sends a draft message | no error; the AI gets `latestVersion {version: 2, openChanges: "open"}`; the message is saved | `test/draft-revision-guard.e2e-spec.ts` "SIM-245: …" |

## Negative and edge cases
- Duplicate `requestId`: n/a (chat turn; unchanged handling).
- Stop mid-run: chat turns are fenced, not cancelled (unchanged); the new work
  is awaited by the turn and re-raises `CancelledError`.
- Disconnect: the `ai_response` buffering is unchanged (AC-44 runs the real
  handler).
- `view` collaborator: cannot send a revision (backend edit-access check,
  unchanged).
- Model error / timeout / block: no new model call.

## Manual (needs ONLYOFFICE)
- M-1: open a delivered tracked file whose base had a lawyer comment and a
  reply: both show in the comments panel, threaded, with the lawyer's name
  and date; resolved state (`done`) shows as resolved. **manual** — needs a
  running ONLYOFFICE server.
- M-2: a comment re-anchored on the first paragraph is visible and
  highlighted there. **manual** — same reason.
- M-3: `make e2e` before deploy (drafting handler path). **manual** — real,
  billed model calls; a human runs it.

## Non-functional
- No new log line contains comment text, authors, anchors, draft text or
  URLs (AC-38; `tests/offline/verify_logging.py` passes).
- No paid call added; cost metadata unchanged.

## Definition of done
- [x] Every automated AC above has a passing check
- [x] `ruff` and the pytest/offline suites pass (except the known
  environment-only `test_ocr.py` / `test_doc_templates.py`)
- [ ] `make e2e` run before deploy (human)
- [x] `CHANGELOG.md` updated (both repos); payload behaviour called out
