# SIM-239: Drafting Assistant — link each fact in a draft to its source document — acceptance criteria

- **Requirements:** `specs/requirements/SIM-239-draft-fact-sources.md`
- **Design:** `specs/technical-design/SIM-239-draft-fact-sources.md`

Each criterion is testable and maps to exactly one automated check, or is
marked **manual** with the reason. All fixtures are fictional: invented
parties, documents, dates and amounts.

## Fact extraction
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | a draft stating a date as `12.03.2024`, `12/3/24`, `12th March 2024`, `12th day of March, 2024`, `March 12, 2024` and `12-Mar-2024` | `extract_facts` runs | six `date` facts, each with `value` `2024-03-12`, and `text` equal to `content[start:end]` | `tests/test_draft_sources.py::test_date_forms` |
| AC-2 | a draft with `31.02.2024` and a bare year `2024` | `extract_facts` runs | neither is a fact | `tests/test_draft_sources.py::test_invalid_date_and_bare_year` |
| AC-3 | a draft with `Rs. 5,00,000/-`, `₹500,000`, `INR 500000.00`, `Rs. 5 lakh` and `Rs 1.25 crore` | `extract_facts` runs | `amount` facts with values `500000` (four times) and `12500000` | `tests/test_draft_sources.py::test_amount_forms` |
| AC-4 | a draft with `Rs. 50`, `Section 138` and `para 12` | `extract_facts` runs | no fact | `tests/test_draft_sources.py::test_small_and_legal_numbers_ignored` |
| AC-5 | a draft whose only dates and amounts sit in a `<Date of notice>` placeholder, a `____` blank, a `<check total: …>` marker and a table Total row | `extract_facts` runs | no fact; `excluded` counts them | `tests/test_draft_sources.py::test_placeholder_and_totals_excluded` |
| AC-6 | a draft with an amount under a "PRAYER" heading, a date in the verification, a `Date:` line, a `Place:` line, and today's date in the signature block | `extract_facts` runs | none of them is a fact | `tests/test_draft_sources.py::test_prayer_verification_signature_excluded` |
| AC-7 | a sentence citing a judgment (`X v. Y, (2019) 5 SCC 1, decided on 01.02.2019`) | `extract_facts` runs | its date is not a fact | `tests/test_draft_sources.py::test_case_law_sentence_excluded` |
| AC-8 | a draft with `MAX_FACTS + 10` dates | `extract_facts` runs | exactly `MAX_FACTS` facts in document order; `capped=10` | `tests/test_draft_sources.py::test_fact_cap` |

## Matching
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-9 | an evidence passage on page 4 writes the date as `12th March, 2024`; the draft writes `12.03.2024` | `match_facts` runs | `found`; `source.page == 4`; `source.documentId` and `fileName` are the passage's; `source.quote` is a verbatim sentence of that passage containing the date | `tests/test_draft_sources.py::test_numeric_draft_date_matches_written_evidence` |
| AC-10 | the evidence states `Rs. 5 lakh` and the draft `Rs. 5,00,000/-` | `match_facts` runs | `found` | `tests/test_draft_sources.py::test_lakh_matches_grouped_figure` |
| AC-11 | evidence `1,05,47,271.00` and draft `Rs. 10547271` | `match_facts` runs | `found` (grouping and trailing zero decimals equal, as `contains_figure`) | `tests/test_draft_sources.py::test_figure_normalisation_reused` |
| AC-12 | the draft amount `15.5` lakh and the evidence holds only `115.5` lakh | `match_facts` runs | `not_found` (whole numbers only) | `tests/test_draft_sources.py::test_no_partial_number_match` |
| AC-13 | the date appears on a paper-book INDEX page (page 1) and on a body page (page 9) of the same document | `match_facts` runs | `source.page == 9` | `tests/test_draft_sources.py::test_index_page_avoided` |
| AC-14 | the date appears only on a LIST OF DATES page | `match_facts` runs | `found` on that page (last-resort fallback) | `tests/test_draft_sources.py::test_avoided_page_last_resort` |
| AC-15 | the amount appears in a spreadsheet passage | `match_facts` runs | `source.sheet`, `rowStart`, `rowEnd` are the exact row; no `page` | `tests/test_draft_sources.py::test_spreadsheet_row` |
| AC-16 | the date appears in an audio transcript passage | `match_facts` runs | `source.timestamp` is the `[MM:SS]` of the line holding it | `tests/test_draft_sources.py::test_audio_timestamp` |
| AC-17 | the same date appears in two documents; the draft sentence shares its words with document B's sentence | `match_facts` runs | `source.documentId` is document B | `tests/test_draft_sources.py::test_context_picks_document` |
| AC-18 | a value the lawyer gave in the drafting chat (`gathered_facts`) that is in no document | `match_facts` runs | `status == "provided"`, no `source`, not counted as not found | `tests/test_draft_sources.py::test_provided_by_lawyer` |
| AC-19 | a date that is in no passage | `match_facts` runs | `status == "not_found"`, no `source` | `tests/test_draft_sources.py::test_not_found` |
| AC-20 | the evidence holds a masked account number and the draft an identifier-like 12-digit figure without a currency marker | `extract_facts` / `match_facts` run | no fact is produced (identifiers are not facts) | `tests/test_draft_sources.py::test_identifiers_not_facts` |
| AC-21 | a real local Qdrant with fictional chunks stored through `add_document_chunks` | `draft_sources` runs end to end | the planted facts are found on their pages | `tests/offline/verify_rag.py` group `draft sources` (needs local Qdrant) |

## Review item and payload
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-22 | two dates and one amount `not_found` | `unsourced_finding` runs | one suggestion: `category="unsourced_fact"`, `source="check"`, `severity="medium"`; the title gives the counts; neither `title` nor `detail` contains any of the values | `tests/test_draft_sources.py::test_unsourced_finding_counts_only` |
| AC-23 | every fact `found` or `provided` | `unsourced_finding` runs | `None` | `tests/test_draft_sources.py::test_no_finding_when_all_sourced` |
| AC-24 | a review with three suggestions and an `inDocument` key | `add_findings` adds the item | order by severity then check-first; ids renumbered `r<v>-<n>`; score reduced by 7; `status` and `inDocument` kept | `tests/test_draft_review.py::test_add_findings` |
| AC-25 | flags on and an English draft delivered by `_render_and_attach` | the turn completes | `ai_response.draftSources` is present, validates as `List[DraftFactSource]` in `AIResponsePayload`, and `draftReview` carries the `unsourced_fact` item | `tests/offline/verify_draft_revise_from_base.py` group `sources` |
| AC-26 | the draft states no date or amount outside excluded zones | the turn completes | `draftSources == []`, no review item | `tests/test_draft_sources_hook.py::test_empty_list` |
| AC-27 | `last_draft_sources` stored for version 3 | a later turn echoes `draftDocument` version 3 | the same `draftSources` is returned with no evidence read | `tests/test_draft_sources_hook.py::test_echo_same_version` |
| AC-28 | a stored result for version 3 | a turn returns version 4 without a new result (translate or finalize) | no `draftSources`; `last_draft_sources` popped | `tests/test_draft_sources_hook.py::test_translate_finalize_clear` |
| AC-29 | `DRAFT_REVIEW_ENABLED=false`, `DRAFT_SOURCES_ENABLED=true` | a draft is delivered | `draftSources` present, no `draftReview` | `tests/test_draft_sources_hook.py::test_sources_without_review` |
| AC-30 | `DRAFT_SOURCES_ENABLED=false` (default) | a draft is delivered | no evidence read, no `draftSources`, no `unsourced_fact` item, no `last_draft_sources` | `tests/test_draft_sources_hook.py::test_flag_off` |
| AC-31 | a non-English draft (`draft_language` set) | a draft is delivered | no `draftSources`; log `outcome=skipped` | `tests/test_draft_sources.py::test_non_english_skipped` |
| AC-32 | a workspace with no stored evidence | a draft is delivered | no `draftSources`, no review item; log `outcome=no_evidence` | `tests/test_draft_sources.py::test_no_evidence` |

## Negative and edge cases
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-33 | **duplicate re-send.** The chat path has no `requestId`; the same message is sent twice | both turns run | each turn returns its own version's `draftSources`; neither turn errors (same as SIM-230; no idempotency added) | `tests/offline/verify_draft_revise_from_base.py` group `sources` (second send) |
| AC-34 | **stop mid-run.** `workspace_stop_request` arrives while matching runs | the turn continues (chat is fenced, not cancelled) | the `ai_response` still carries `draftSources`; `user_message_request` is not in `CANCELLABLE_RUN_EVENTS` | `tests/offline/verify_draft_revise_from_base.py` group `sources_stop` |
| AC-35 | **disconnect.** The socket double returns `False` for the emit | the turn ends | the payload, `draftSources` included, is in `_pending_ai_responses` and is re-sent on reconnect | `tests/offline/verify_draft_revise_from_base.py` group `sources_disconnect` |
| AC-36 | **`view` collaborator** on a shared workspace (cached roster) | they receive a delivered draft | `draftSources` is identical to the owner's; the `unsourced_fact` item has no `applyInstruction` | `tests/offline/verify_draft_revise_from_base.py` group `sources_view` |
| AC-37 | **timeout.** Matching sleeps past `DRAFT_SOURCES_TIMEOUT_SECONDS` (small test value) | the turn completes | draft and review delivered, no `draftSources`, no item; log `outcome=timeout` | `tests/test_draft_sources_hook.py::test_timeout_never_blocks` |
| AC-38 | matching raises an exception | the turn completes | draft and review delivered, no `draftSources`; one WARNING; `outcome=error` | `tests/test_draft_sources_hook.py::test_error_never_blocks` |
| AC-39 | the turn is cancelled during matching | `CancelledError` reaches `draft_sources` | it is logged and re-raised; the sources task is cancelled, not left running | `tests/test_draft_sources.py::test_cancel_propagates` |
| AC-40 | **model error / timeout / block in the SIM-230 review** | a draft is delivered | `draftSources` and the `unsourced_fact` item are still present (review `status=partial`) | `tests/test_draft_sources_hook.py::test_review_ai_failure_keeps_sources` |
| AC-41 | a `draftRefusal` turn (SIM-219) | the turn ends | no `draftSources`, no matching run | `tests/offline/verify_draft_revise_from_base.py` group `sources_refusal` |
| AC-42 | a workspace purge (`_clear_workspace_memory`) after a draft turn filled `attribution._cache` | the purge runs | `attribution._cache` has no entry for the workspace; `last_draft_sources` is gone with the `drafting_session` record | `tests/offline/verify_workspace_lifecycle.py` (new check) |
| AC-43 | panel citation behaviour | `attach_panel_citations` runs on existing fixtures | identical results to before (no regression from the `anchor_regex` alias) | `tests/test_index_pages.py` and `tests/test_tables.py` (existing, unchanged) |

## With SIM-234 (blocked until SIM-234 merges)
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-44 | both comment flags on; a draft with one `found` and one `not_found` fact, the `not_found` value occurring twice | the file is built | the `not_found` comment is on the correct (second) occurrence, the `found` comment names annexure, file and page; no quote is in the file; author is the SIM-234 AI author | `tests/test_docx_review_comments.py::test_fact_comments` |
| AC-45 | 498 SIM-234 comments already planned and 5 fact comments | the file is built | 2 fact comments placed (`not_found` first), 3 skipped; the SIM-234 limit warning counts them | `tests/test_docx_review_comments.py::test_fact_comments_share_limit` |
| AC-46 | `DRAFT_SOURCES_DOCX_COMMENTS_ENABLED=false`, SIM-234 on | the file is built | no fact comments; `draftSources` still emitted | `tests/test_docx_review_comments.py::test_fact_comments_flag_off` |
| AC-47 | a delivered draft with fact comments | opened in ONLYOFFICE | each source comment sits on its fact | **manual**: needs ONLYOFFICE and a connected backend |

## Manual
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-48 | a staging workspace with fictional evidence (PDF with index, spreadsheet, audio) | a template draft is generated via `make run` against a connected backend | the frontend shows a source per date/amount, opens the right page/row/timestamp, and lists the not-found facts in the review | **manual**: e2e does not drive drafting; needs the frontend change |
| AC-49 | backend with the new category | the review with `unsourced_fact` is stored and re-read | the item survives the backend sanitiser; `draftSources` is passed through | **manual**: backend code is outside this repo |

## Non-functional
- No new log line contains payloads, draft or document text, fact values,
  file names, quotes, document ids or URLs (`tests/offline/verify_logging.py`
  passes; `test_log_line_counts_only` in `tests/test_draft_sources.py` asserts
  the `draft_sources` line holds only `key=<int|code>` pairs).
- No model, embedding, search, OCR or STT call is made by matching
  (`tests/test_draft_sources.py::test_no_paid_calls`: `gemini_client` and
  `record_*` are patched to fail if called). The emit `metadata` is therefore
  unchanged by this feature.
- p95 `ms` ≤ 1 500 on the offline Qdrant fixture with 2 000 chunks and 200
  facts (`tests/offline/verify_rag.py` group `draft sources`, timing
  assertion).

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run (chat handler and purge touched) plus the manual drafting check
- [ ] `CHANGELOG.md` updated; `draftSources`, the `unsourced_fact` category and the purge fix called out
- [ ] Backend confirms the category and pass-through before `DRAFT_SOURCES_ENABLED` is turned on
