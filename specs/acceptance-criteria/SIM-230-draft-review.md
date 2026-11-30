# SIM-230: Drafting Assistant — AI review suggestions after every draft — acceptance criteria

- **Requirements:** `specs/requirements/SIM-230-draft-review.md`
- **Design:** `specs/technical-design/SIM-230-draft-review.md`

Each criterion is testable and maps to exactly one automated check, or is
marked **manual** with the reason. All test data is fictional. Test names are
proposals for the `tester` agent.

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | a draft with two distinct `<Label>` placeholders and one `<check total: …>` marker | the free checks run | one `placeholder` item (high) lists the two labels; the totals marker is not counted as a placeholder | `tests/test_draft_review.py::test_placeholders_exclude_total_markers` |
| AC-2 | a draft with `{{…}}`, `____` and `XXXX` blanks | the free checks run | they are reported in the `placeholder` item | `tests/test_draft_review.py::test_residual_blank_forms` |
| AC-3 | a template variable with `required` true and no filled value in `gathered_facts`, whose label is also an unfilled placeholder | the free checks run | one `missing_field` item uses the variable's `question`; the label is not repeated in the `placeholder` item | `tests/test_draft_review.py::test_missing_required_field_merged` |
| AC-4 | a variable with `required` false and no value | the free checks run | no `missing_field` item for it | `tests/test_draft_review.py::test_optional_field_not_flagged` |
| AC-5 | a template `structure_outline` of four sections, one absent from the draft's headings | the free checks run | one `missing_section` item names the absent section; present ones (incl. bold-only or upper-case headings) are not flagged | `tests/test_draft_review.py::test_missing_outline_section` |
| AC-6 | a blank court-filing draft (no outline) without a prayer or verification | the free checks run | one `standard_part` item names prayer and verification | `tests/test_draft_review.py::test_standard_parts_court_filing` |
| AC-7 | the same draft with a template outline | the free checks run | no `standard_part` item | `tests/test_draft_review.py::test_standard_parts_skipped_with_outline` |
| AC-8 | a notice draft without a date/place line and an affidavit without verification | the free checks run | the notice gets `standard_part` (date/place) and no prayer/verification demand; the affidavit gets verification | `tests/test_draft_review.py::test_standard_parts_by_family` |
| AC-9 | a correspondence draft with more decorative citations than the budget, and a court filing with the same citations | the free checks run | only the correspondence draft gets a `citation` item | `tests/test_draft_review.py::test_citation_scope` |
| AC-10 | a draft with a flagged wrong total, then the same with `DRAFT_TOTALS_FIX=true` (total corrected, no marker) | the free checks run | a `totals` item in the first case, none in the second | `tests/test_draft_review.py::test_totals_items` |
| AC-11 | a fake model returning five valid items | the review runs | `status=complete`, the five items with `source=ai`, free-check items first within each severity | `tests/test_draft_review.py::test_ai_items_merged_and_ordered` |
| AC-12 | a fake model returning a `missing_fact` item whose `evidence` quote is not in the case brief | the review runs | the item is dropped and counted in `dropped` | `tests/test_draft_review.py::test_ungrounded_fact_dropped` |
| AC-13 | a fake model returning an item duplicating a free-check finding, and one with an unknown category | the review runs | both are dropped | `tests/test_draft_review.py::test_ai_dedupe_and_validation` |
| AC-14 | a fake model returning 12 valid items | the review runs | at most 8 AI items are kept | `tests/test_draft_review.py::test_ai_cap` |
| AC-15 | the review's output | it is built | `score` = 100 − (15·high + 7·medium + 3·low), floor 0, 100 when empty; ids are `r<version>-<n>`; `evidence` is not in the output | `tests/test_draft_review.py::test_score_and_ids` |
| AC-16 | the AI prompt for a workspace with role RESPONDENT | it is built | it names the role, carries the Indian-law framing and the free-check findings, and contains no participant/asker data | `tests/test_draft_review.py::test_prompt_role_and_framing` |
| AC-17 | the model call | it is made | `gemini_client.generate` is called once with `task="draft_review"` and JSON mode | `tests/test_draft_review.py::test_single_routed_call` |
| AC-18 | `_render_and_attach` with stubbed render and export | a draft is delivered as version N | the session holds `last_draft_review` with `version` N, and both the export and the review were awaited | `tests/test_draft_review.py::test_render_stores_review` |
| AC-19 | a delivered draft on the real chat handler with a fake socket | the turn completes | `ai_response.draftReview` is present, its `version` equals `draftDocument.version`, and the payload validates against `AIResponsePayload` | `tests/offline/verify_draft_revise_from_base.py` group `review` |
| AC-20 | a session whose stored review is for version N | a later chat turn returns `draftDocument` version N | the same `draftReview` is returned | `tests/test_draft_review.py::test_review_echoed_with_same_version` |
| AC-21 | a session with a stored review | a `translate_draft` or finalize turn bumps the version | `last_draft_review` is cleared and the turn carries no `draftReview` | `tests/test_draft_review.py::test_translate_and_finalize_clear_review` |
| AC-22 | a delivered review | the lawyer sends one suggestion's `applyInstruction` as the next message (router stub returns `revise_draft`) | version N+1 is delivered with its own `draftReview` (version N+1) | `tests/offline/verify_draft_revise_from_base.py` group `apply` |
| AC-23 | the real router (not stubbed) and a connected backend | the lawyer clicks a suggestion in the app | the instruction is routed to a revision and a new version appears | **manual**: the router is a model call and the frontend click needs a live backend; `make e2e` does not drive drafting |
| AC-24 | the backend's latest version has open changes (SIM-219 refusal) | a drafting turn arrives | the reply carries `draftRefusal`, no `draftReview`, and no review model call is made | `tests/offline/verify_draft_revise_from_base.py` group `refusal` |
| AC-25 | a render that fails or returns empty | the turn completes | no new review is computed and no review call is made | `tests/test_draft_review.py::test_failed_render_no_review` |
| AC-26 | `DRAFT_REVIEW_ENABLED=false` | a draft is delivered | no `draftReview` field, no review call, no `last_draft_review` | `tests/test_draft_review.py::test_feature_off` |
| AC-27 | `DRAFT_REVIEW_AI_ENABLED=false` | a draft is delivered | free-check items only, `status=partial`, no model call | `tests/test_draft_review.py::test_ai_layer_off` |
| AC-28 | a draft in a non-English `draft_language` | a draft is delivered | only `placeholder`/`totals` checks run, the AI layer is skipped, `status=partial` | `tests/test_draft_review.py::test_non_english_partial` |
| AC-29 | a draft above `DRAFT_REVIEW_MAX_DRAFT_CHARS` | a draft is delivered | the AI layer is skipped (not truncated), `status=partial` | `tests/test_draft_review.py::test_oversize_skips_ai` |

## Negative and edge cases
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-30 | duplicate `requestId` | — | n/a: `user_message_request` carries no `requestId`; a re-sent message is a new turn, as today. A double-click on apply is two revisions (open question for the frontend) | n/a (documented) |
| AC-31 | a review in progress | `workspace_stop_request` arrives for the workspace | the drafting turn is not cancelled (chat is not in `CANCELLABLE_RUN_EVENTS`); the reply, with its review, is still emitted | `tests/test_draft_review.py::test_stop_does_not_cancel_chat_review` |
| AC-32 | the turn task is cancelled (e.g. shutdown) during the AI call | the cancellation lands | `CancelledError` propagates out of `review_draft` (not swallowed or turned into a fallback) and a log line records it | `tests/test_draft_review.py::test_cancelled_error_propagates` |
| AC-33 | the socket emit returns `False` (disconnected) | the drafting reply is emitted | the payload, with `draftReview`, is kept in `_pending_ai_responses` for the reconnect re-send | `tests/offline/verify_draft_revise_from_base.py` group `disconnect` |
| AC-34 | a shared workspace whose cached roster marks the asker `view` | a draft is delivered to that asker | `draftReview` is present and no suggestion has `applyInstruction`; the stored review still has them | `tests/offline/verify_draft_revise_from_base.py` group `view` |
| AC-35 | the owner, or an `edit` collaborator | a draft is delivered | every suggestion has `applyInstruction` | `tests/test_draft_review.py::test_editor_gets_apply_instruction` |
| AC-36 | the model returns the error sentinel | the review runs | free-check items only, `status=partial`, `ai_status=error`; the draft is delivered unchanged | `tests/offline/verify_draft_revise_from_base.py` group `fallback` |
| AC-37 | the fake model sleeps past a small `DRAFT_REVIEW_TIMEOUT_SECONDS` | the review runs | `ai_status=timeout`, `status=partial`, the turn completes within the timeout plus margin | `tests/test_draft_review.py::test_timeout_falls_back` |
| AC-38 | the model reports a safety block | the review runs | `ai_status=blocked`, `status=partial`, exactly one call (no retry on another provider) | `tests/test_draft_review.py::test_blocked_is_final` |
| AC-39 | the model returns unparseable or non-list JSON | the review runs | `ai_status=invalid`, `status=partial` | `tests/test_draft_review.py::test_invalid_json_falls_back` |

## Non-functional
| ID | Requirement | Verified by |
|---|---|---|
| AC-40 | No new log line contains payloads, draft text, suggestion text, names or URLs; exactly one `draft_review …` summary line per delivered draft | `tests/offline/verify_logging.py` (static scan) + `tests/test_draft_review.py::test_single_summary_log_line` |
| AC-41 | The review call's cost appears in the same `ai_response` `metadata` (`price` includes it) and is not double-counted in the workspace total | `tests/test_draft_review.py::test_review_cost_in_turn_metadata` (pattern of `tests/test_usage_ledger.py`) |
| AC-42 | Added turn latency is bounded by `DRAFT_REVIEW_TIMEOUT_SECONDS`; the review runs concurrently with the export | covered by AC-18 and AC-37; production p95 from the `ms=` field is **manual** (needs live traffic) |
| AC-43 | Workspace purge erases the stored review (it lives in the `drafting_session` record) | `tests/test_draft_review.py::test_review_lives_in_drafting_session` (asserts the key is in the session record; the purge of that cache kind is existing behaviour) |
| AC-44 | No provider SDK imported outside `app/llm/providers/` | `tests/test_llm_router.py` (existing) |

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
  (AC-23, AC-42 production latency)
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run by a human (chat handler touched), plus the manual
  drafting check with `make run` against a connected backend
- [ ] `CHANGELOG.md` updated; the additive `ai_response.draftReview` payload
  change called out; contract and drafting docs updated
- [ ] PR labelled `needs-human-review`
