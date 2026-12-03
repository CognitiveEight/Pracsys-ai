# SIM-234: Drafting Assistant — draft review suggestions as comments in the editor — acceptance criteria

- **Requirements:** `specs/requirements/SIM-234-draft-review-editor-comments.md`
- **Design:** `specs/technical-design/SIM-234-draft-review-editor-comments.md`

## How to read this
- Each criterion is testable and maps to exactly one automated check, or is
  marked **manual** with the reason.
- All fixtures are fictional .docx files built in-test (or checked in under
  `tests/fixtures/ai_review_comments/`). No network, model or GCS.
- Test names are proposals for the `tester` agent.
- "Flag on" means `DRAFT_REVIEW_DOCX_COMMENTS_ENABLED=true` and
  `DRAFT_REVIEW_ENABLED=true`, pinned in the test.
- "AI author" means `SimplerToday AI`, i.e. `DEFAULT_AUTHOR` in
  `docx_track_changes.py`.

## Writing comments into the file
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | a review with one AI suggestion (medium) whose anchor sits in one run | `add_review_comments` runs | <ul><li>exactly one `w:comment` is written, with the AI author;</li><li>paragraph 1 is `MEDIUM: ` + the title, paragraph 2 is the detail;</li><li>the range covers that run</li></ul> | `tests/test_docx_review_comments.py::test_exact_anchor_single_run` |
| AC-2 | an anchor split across a bold and a plain run | comments are added | <ul><li>the range spans both runs;</li><li>no run is split;</li><li>text and formatting are unchanged</li></ul> | `tests/test_docx_review_comments.py::test_anchor_across_runs_no_split` |
| AC-3 | an anchor with `**`, curly quotes, an en dash and double spaces, where the file has the plain form | comments are added | the normalised match finds it | `tests/test_docx_review_comments.py::test_normalised_anchor` |
| AC-4 | an anchor that occurs in three paragraphs | comments are added | only the first occurrence is anchored | `tests/test_docx_review_comments.py::test_first_occurrence_only` |
| AC-5 | three suggestions: one with an anchor absent from the file, one with no anchor, one with a 2-char anchor | comments are added | <ul><li>all three are on the first non-empty body paragraph;</li><li>the result counts `fallback=3`</li></ul> | `tests/test_docx_review_comments.py::test_fallback_first_paragraph` |
| AC-6 | an AI suggestion with a `location` heading and no anchor | comments are added | the comment covers the heading paragraph | `tests/test_docx_review_comments.py::test_location_heading_anchor` |
| AC-7 | an anchor inside a table cell | comments are added | <ul><li>the comment is in that cell's paragraph;</li><li>the file opens with python-docx</li></ul> | `tests/test_docx_review_comments.py::test_table_cell_anchor` |
| AC-8 | a draft with:<ul><li>three `<Label>` occurrences, two of them the same label;</li><li>one `____` blank;</li><li>one `<check total: …>` marker</li></ul> | comments are added | <ul><li>four `HIGH: Unfilled placeholder` comments, one per occurrence (Decision 1);</li><li>the `placeholder` suggestion gets no summary comment;</li><li>the totals marker gets only the `totals` suggestion comment</li></ul> | `tests/test_docx_review_comments.py::test_placeholder_every_occurrence` |
| AC-9 | a broken template draft with 600 placeholder occurrences and 3 other suggestions | comments are added | <ul><li>exactly 500 AI comments are in the file: the 3 suggestions, the `placeholder` summary comment and the first 496 occurrences;</li><li>one WARNING `draft_review_comments limit_hit placed= skipped=` with counts only (Decision 2)</li></ul> | `tests/test_docx_review_comments.py::test_safety_limit_500` |
| AC-10 | a `missing_field` and a `citation` suggestion | comments are added | <ul><li>`missing_field` is on the first placeholder whose label matches the variable;</li><li>`citation` is on the first flagged citation</li></ul> | `tests/test_docx_review_comments.py::test_deterministic_anchors` |
| AC-11 | a SIM-220 tracked file:<ul><li>the anchor text is inside a `w:ins`;</li><li>other text exists only in `w:del`</li></ul> | comments are added | <ul><li>the markers are direct children of `w:p`;</li><li>deleted text is never matched;</li><li>`tracked_changes` is unchanged</li></ul> | `tests/test_docx_review_comments.py::test_tracked_file_markers` |
| AC-12 | a file whose `comments.xml` already has one template comment | comments are added | <ul><li>the template comment is kept;</li><li>the new ids are unique and above every existing `w:id`</li></ul> | `tests/test_docx_review_comments.py::test_appends_to_existing_comments` |
| AC-13 | a file with no comments part | comments are added | <ul><li>the part, its content-type override and its relationship exist;</li><li>every other part is byte-identical</li></ul> | `tests/test_docx_review_comments.py::test_package_parts` |
| AC-14 | any commented output | it is scanned, converted and compared with the input | <ul><li>`ai_comments` = placed, `comments` = 0;</li><li>`docx_to_draft_markdown` is unchanged;</li><li>`compare_markdown` reports no changes</li></ul> | `tests/test_docx_review_comments.py::test_output_valid_and_text_unchanged` |
| AC-15 | suggestion text with XML-illegal characters | comments are added | the characters are removed and the file is valid | `tests/test_docx_review_comments.py::test_illegal_chars_removed` |
| AC-16 | a forced self-check mismatch, or an exception | comments are added | <ul><li>the original bytes are returned with `verify_failed` / `error`;</li><li>nothing raises</li></ul> | `tests/test_docx_review_comments.py::test_failure_returns_original` |
| AC-17 | any commented output | its parts are read | <ul><li>every AI comment's author equals `DEFAULT_AUTHOR`;</li><li>no part contains `applyInstruction` text</li></ul> | `tests/test_docx_review_comments.py::test_shared_author_no_apply_text` |

## The open-changes check (shared rule)
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-18 | a file with only AI comments (open, resolved or a mix) | `scan_review_state` runs | <ul><li>`ai_comments` > 0, `comments` = 0;</li><li>`has_open_changes` false</li></ul> | `tests/test_docx_review_state.py::test_ai_comments_not_open` |
| AC-19 | an AI comment and a lawyer comment | `scan_review_state` runs | <ul><li>`comments` = 1;</li><li>`has_open_changes` true</li></ul> | `tests/test_docx_review_state.py::test_lawyer_comment_still_open` |
| AC-20 | one lawyer reply in an AI comment thread, and one comment by an author that differs only in case or has extra text | `scan_review_state` runs | both count as non-AI comments, i.e. open (Decision 12) | `tests/test_docx_review_state.py::test_reply_and_near_miss_author_open` |
| AC-21 | a resolved lawyer comment (`w15:done="1"`) | `scan_review_state` runs | it still counts (rule unchanged until the resolved test, AC-43) | `tests/test_docx_review_state.py::test_resolved_lawyer_comment_still_open` |
| AC-22 | a file whose only review state is `w:ins`/`w:del` by the AI author (SIM-220) | `scan_review_state` runs | <ul><li>`tracked_changes` > 0 and `has_open_changes` true;</li><li>`AI_AUTHOR == DEFAULT_AUTHOR`</li></ul> | `tests/test_docx_review_state.py::test_ai_tracked_changes_still_open` |

## Removing AI comments (rewrite and clean download)
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-23 | a file with AI comments, their markers, and `commentsExtended` / `commentsIds` entries | `strip_ai_review_comments` runs | <ul><li>no AI comment, marker, reference run or extended entry is left;</li><li>`docx_to_draft_markdown` is unchanged</li></ul> | `tests/test_docx_review_comments.py::test_strip_round_trip` |
| AC-24 | a file with:<ul><li>an AI comment that has a lawyer reply;</li><li>a lawyer comment;</li><li>AI tracked changes</li></ul> | the strip runs | <ul><li>the lawyer reply is kept, unlinked from its parent and still anchored;</li><li>the lawyer comment is kept;</li><li>the tracked changes are kept;</li><li>the file is valid</li></ul> | `tests/test_docx_review_comments.py::test_strip_keeps_lawyer_text_and_tracked_changes` |
| AC-25 | the checked-in fixtures in `tests/fixtures/ai_review_comments/` | the strip runs on each | each result matches its expected file (the reference for the backend's clean download) | `tests/test_docx_review_comments.py::test_reference_fixtures` |
| AC-26 | a revision base whose only comments are AI comments | `load_revision_base` runs (download stubbed) | <ul><li>outcome is `ok`;</li><li>`RevisionBase.docx_bytes` has no AI comment</li></ul> | `tests/test_draft_revise_from_base.py::test_ai_comments_do_not_block_and_are_stripped` |
| AC-27 | a base with AI comments and two lawyer comments | the base is loaded | the refusal is `{code: open_changes, comments: 2}` | `tests/test_draft_revise_from_base.py::test_refusal_counts_lawyer_comments_only` |
| AC-28 | a base with an AI comment carrying a lawyer reply | the base is loaded | the base is refused as `open_changes` (`comments: 1`) | `tests/test_draft_revise_from_base.py::test_reply_in_ai_thread_blocks` |
| AC-29 | a base whose strip fails | a tracked revision is attempted | <ul><li>`docx_bytes` is empty;</li><li>the clean file is delivered</li></ul> | `tests/test_draft_revise_from_base.py::test_strip_failure_falls_back_to_clean` |

## Anchors and `draftReview.inDocument`
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-30 | two AI items: one with an `anchor` found in the draft, one with an `anchor` not found | `validate_ai_items` runs | <ul><li>the first keeps its anchor;</li><li>the second is kept without one</li></ul> | `tests/test_draft_review.py::test_anchor_validated_item_kept` |
| AC-31 | a review whose AI items carry anchors | the session is saved and the reply emitted | no `anchor` key appears in `last_draft_review` or in `ai_response.draftReview` | `tests/test_draft_review.py::test_anchors_never_stored_or_emitted` |
| AC-32 | flag on; the real chat handler with the upload stubbed to capture bytes | a draft is delivered | <ul><li>the uploaded file holds the review's comments;</li><li>the upload ran once, after the review;</li><li>`draftReview.inDocument` is `true`;</li><li>the payload validates against `AIResponsePayload`</li></ul> | `tests/offline/verify_draft_revise_from_base.py` group `comments` |
| AC-33 | flag on; one of three failures:<ul><li>the upload fails (no `downloadUrl`);</li><li>the self-check fails;</li><li>nothing is placed (empty review, no placeholders)</li></ul> | a draft is delivered | `inDocument` is absent, so the frontend keeps the card | `tests/test_draft_review.py::test_in_document_only_when_placed` |
| AC-34 | a stored review with `inDocument` true | a later turn echoes the same version, and a `view` asker receives it | <ul><li>`inDocument` is echoed;</li><li>`strip_apply_instructions` keeps it</li></ul> | `tests/test_draft_review.py::test_in_document_echo_and_view` |
| AC-35 | flag off (default) | a draft is delivered | <ul><li>no comments in the file;</li><li>no `inDocument`;</li><li>the behaviour is exactly SIM-230</li></ul> | `tests/offline/verify_draft_revise_from_base.py` group `comments_off` |
| AC-36 | two saved versions of the same text, one with AI comments | `draft_compare_request` runs | `status: ok`, zero changed, inserted or deleted blocks | `tests/offline/verify_draft_compare.py` group `comments` |

## Manual checks (deployed editor, backend and frontend)
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-37 | flag on in staging and the frontend change deployed | a draft is delivered and opened in ONLYOFFICE | <ul><li>each suggestion and each placeholder is a comment on the right text, listed in the comments panel;</li><li>the chat shows "N review suggestions are in the document — Open Editor" instead of the card</li></ul> | **manual**: needs the editor and the frontend |
| AC-38 | a commented draft | it is saved in ONLYOFFICE without touching the comments, and the file is inspected | every AI comment's author is still `SimplerToday AI` (re-verifies Decision 11) | **manual**: ONLYOFFICE cannot be simulated offline |
| AC-39 | a commented draft | <ol><li>the lawyer replies in one AI thread, saves and asks for a revision;</li><li>then deletes the reply and asks again</li></ol> | <ol><li>the backend and the AI refuse with open changes;</li><li>the revision is delivered with only the new review's comments</li></ol> | **manual**: needs the editor and the backend |
| AC-40 | before the flag is set in each environment | the user's backend change is checked live:<ul><li>scanner rule;</li><li>reserved name `SimplerToday AI`;</li><li>`inDocument` pass-through;</li><li>clean download</li></ul> | each is confirmed and recorded on the ticket (Decision 9) | **manual**: backend is outside this repo |
| AC-41 | a stored version with AI comments, a lawyer comment and AI tracked changes | the lawyer uses the clean download | <ul><li>the copy has no AI comment;</li><li>the lawyer comment and the tracked changes are kept;</li><li>the stored version and its open-changes flag are unchanged</li></ul> | **manual**: backend endpoint; the algorithm itself is covered by AC-23 to AC-25 |
| AC-42 | a commented draft | the lawyer resolves some AI comments, deletes others, saves and asks for a revision | <ul><li>nothing blocks;</li><li>the new file has only the new review's comments</li></ul> | **manual**: needs the editor and the backend |
| AC-43 | ONLYOFFICE | one lawyer comment is resolved and one left open, then the file is saved | the `w15:done` result is recorded in the contract doc (the input to the resolved-comment open question) | **manual**: ONLYOFFICE behaviour |

## Negative and edge cases
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-44 | duplicate `requestId` | — | n/a: `user_message_request` has no `requestId` (as SIM-230 AC-30); a re-sent message is a new turn with its own file | n/a (documented) |
| AC-45 | a turn waiting on the review | `workspace_stop_request` arrives | <ul><li>the turn is not cancelled;</li><li>the file (with comments) and the reply go out</li></ul> | `tests/offline/verify_draft_revise_from_base.py` group `comments_stop` |
| AC-46 | the turn is cancelled during the review | the cancellation lands | <ul><li>`CancelledError` propagates;</li><li>no upload is made;</li><li>the future is cancelled</li></ul> | `tests/offline/verify_draft_revise_from_base.py` group `comments_cancel` |
| AC-47 | emit returns `False` | the reply is emitted | <ul><li>it is buffered in `_pending_ai_responses`, with `inDocument`;</li><li>the file was uploaded once</li></ul> | `tests/offline/verify_draft_revise_from_base.py` group `comments_disconnect` |
| AC-48 | a `view` collaborator | a draft is delivered | <ul><li>the same file as the owner gets;</li><li>no `applyInstruction` text in any part;</li><li>`inDocument` present</li></ul> | `tests/offline/verify_draft_revise_from_base.py` group `comments_view` |
| AC-49 | the AI review layer times out, errors or is blocked | a draft is delivered | <ul><li>free-check comments only;</li><li>the upload is still made;</li><li>`inDocument` is true if any comment was placed</li></ul> | `tests/offline/verify_draft_revise_from_base.py` group `comments_timeout` |
| AC-50 | `review_draft` returns `None` | a draft is delivered | <ul><li>the file is unchanged;</li><li>`outcome=skipped`;</li><li>no `draftReview`</li></ul> | `tests/test_draft_review.py::test_no_review_no_comments` |
| AC-51 | a tracked revision that falls back to the clean file | the export runs | <ul><li>the hook is applied to the bytes actually uploaded;</li><li>the review is awaited once</li></ul> | `tests/test_draft_review.py::test_hook_on_tracked_fallback` |
| AC-52 | a non-English draft | a draft is delivered | placeholder and totals comments only, with no anchor quotes | `tests/test_docx_review_comments.py::test_non_english_review_items` |
| AC-53 | translate, finalize and a `draft_file_build_request` rebuild | the file is built | no comments and no `inDocument` (Decision 6) | `tests/test_draft_review.py::test_no_comments_without_review_paths` |

## Non-functional
| ID | Requirement | Verified by |
|---|---|---|
| AC-54 | No new log line contains comment text, anchors, labels, draft text, the author, names or URLs. Exactly one `draft_review_comments …` line per delivered draft with a review; the limit WARNING and the strip line hold counts only | `tests/offline/verify_logging.py` (static scan) + `tests/test_docx_review_comments.py::test_log_lines_counts_only` |
| AC-55 | No new paid call; the review's cost still appears once in the turn's `metadata` | `tests/test_draft_review.py::test_review_cost_in_turn_metadata` (existing; must still pass) |
| AC-56 | Added turn latency is at most one upload; review and render still run concurrently | offline group `comments` asserts the ordering; production timing is **manual** (live traffic, `ms=`) |
| AC-57 | No new storage. Comments live only in the file under `drafts/<workspaceId>/` (purged by prefix); `inDocument` lives in the `drafting_session` record; anchors are never stored | `tests/test_draft_review.py::test_anchors_never_stored_or_emitted` + existing purge coverage |
| AC-58 | No provider SDK imported outside `app/llm/providers/` | `tests/test_llm_router.py` (existing) |

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
  (AC-37 to AC-43, AC-56 production timing)
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run by a human, plus the manual checks against the deployed
  editor
- [ ] The backend side (user's responsibility) confirmed live per AC-40
  **before** the flag is turned on; the flag stays default false
- [ ] Frontend ticket for the `inDocument` note and the clean-download
  action linked
- [ ] `CHANGELOG.md` and contract docs updated. They call out:
  - `draftReview.inDocument`;
  - the shared author and contract change;
  - the narrowed `draftRefusal.comments`;
  - the removal algorithm;
  - the deploy order
- [ ] PR labelled `needs-human-review`
