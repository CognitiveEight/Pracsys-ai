# SIM-238: Drafting Assistant — verify every judgment and section cited in a draft — acceptance criteria

- **Requirements:** `specs/requirements/SIM-238-draft-citation-check.md`
- **Design:** `specs/technical-design/SIM-238-draft-citation-check.md`

Each criterion maps to exactly one automated check, or is marked **manual**
with the reason. All test data is fictional: case names such as
"Fictitia Traders v. Imaginaria Logistics" and citations with years after
2030 (e.g. a `(2031) 4 SCC 999`-shaped string), fed only to fakes. Test names
are proposals for the `tester` agent. HTTP is never called in automated
tests.

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | a draft citing one judgment in each supported form (SCC with and without a series, SCC OnLine, AIR, SCR in round and square brackets, INSC, `YYYY:DHC:NNNN`) | citations are extracted | each yields one `CitationKey` with the right reporter, year, volume/court and page/number | `tests/test_draft_citation_check.py::test_extract_each_reporter_form` |
| AC-2 | the same citations written with dots (`S.C.C.`), inside `**bold**`/`_italic_`, and repeated twice | citations are extracted | dots and emphasis do not matter; each distinct citation appears once with its first span | `tests/test_draft_citation_check.py::test_extract_normalises_and_dedupes` |
| AC-3 | citation-shaped text inside a URL, a `<Label>` placeholder and a `<check total: …>` marker | citations are extracted | none of them is extracted | `tests/test_draft_citation_check.py::test_extract_ignores_urls_placeholders_markers` |
| AC-4 | "Fictitia Traders v. Imaginaria Logistics, (2031) 4 SCC 999" and the same citation without a case name | citations are extracted | the first carries both party names, the second `case_name=None` | `tests/test_draft_citation_check.py::test_case_name_extraction` |
| AC-5 | a draft with 20 distinct citations | the check runs | the first 15 are looked up; 5 are `could_not_check` with reason `cap` and no HTTP is attempted for them | `tests/test_draft_citation_check.py::test_judgment_cap` |
| AC-6 | a `Cri LJ`-style and a `MANU/` reference | the check runs | no item; `unrecognised=2` in the log line | `tests/test_draft_citation_check.py::test_unrecognised_reporters_counted` |
| AC-7 | `Section N`, `Sections N and M`, `s. N`, `u/s N`, `Section N, <Name> Act, YYYY`, `Section N BNS` | sections are extracted | each yields (act, section) pairs, multi-section lists expanded | `tests/test_draft_citation_check.py::test_extract_section_forms` |
| AC-8 | `Section 12` with no act in its clause, and `Order 39 Rule 1 of the CPC` | the check runs | neither produces an item; `no_act=1` counted | `tests/test_draft_citation_check.py::test_sections_without_act_or_not_sections` |
| AC-9 | a fake Indian Kanoon search returning a row whose fetched page contains the citation and a title matching both party names | a judgment is verified | status `verified`; no suggestion item | `tests/test_draft_citation_check.py::test_verified` |
| AC-10 | the same, but the fetched page's title names two different parties | a judgment is verified | status `name_mismatch`; one `citation` item, severity medium, title names the citation | `tests/test_draft_citation_check.py::test_name_mismatch` |
| AC-11 | a page that prints the citation in a different field order (fixture in `tests/fixtures/kanoon/`) | a judgment is verified | the citation is still matched (no false `not_found`) | `tests/test_draft_citation_check.py::test_matches_alternate_rendering` |
| AC-12 | Indian Kanoon answers with no matching row, and Vertex answers with no matching row | a judgment is verified | status `not_found`; one `citation` item, severity **high**; exactly one Vertex query recorded (`searchQueries=1`) | `tests/test_draft_citation_check.py::test_not_found_both_sources_answered` |
| AC-13 | Indian Kanoon returns HTTP 503 (or the fetch fails) and Vertex is unconfigured | a judgment is verified | status `could_not_check` (reason `error`), never `not_found` | `tests/test_draft_citation_check.py::test_source_failure_is_not_not_found` |
| AC-14 | Indian Kanoon answers with nothing and Vertex is unconfigured | a judgment is verified | status `not_found` | `tests/test_draft_citation_check.py::test_not_found_without_vertex` |
| AC-15 | Indian Kanoon answers with nothing, Vertex returns a matching `indiankanoon.org` row and one off-site row | a judgment is verified | the on-site row is fetched and verified; the off-site row is ignored | `tests/test_draft_citation_check.py::test_vertex_fallback` |
| AC-16 | a draft citing "Fictitia Traders v. Imaginaria Logistics, (2031) 4 SCC 999" | the check queries Indian Kanoon and Vertex | the queries contain the citation string and contain neither party name | `tests/test_draft_citation_check.py::test_queries_never_carry_case_names` |
| AC-17 | a citation verified once | a second draft cites it (under a different case name) | no HTTP call is made; the name comparison is redone against the cached title | `tests/test_draft_citation_check.py::test_cache_hit_rechecks_name` |
| AC-18 | a lookup that ended `could_not_check` | the same citation is cited again | it is looked up again (not cached) | `tests/test_draft_citation_check.py::test_unchecked_not_cached` |
| AC-19 | cached `verified` and `not_found` entries, fake clock | 2 days pass | the `not_found` entry expired, the `verified` one did not | `tests/test_draft_citation_check.py::test_cache_ttls` |
| AC-20 | two concurrent drafts citing the same uncached citation | both checks run | one search is made; both get the same result | `tests/test_draft_citation_check.py::test_inflight_lookup_shared` |
| AC-21 | 6 uncached citations, fake clock, min interval 1 s, concurrency 2 | the check runs | request starts are at least 1 s apart and never more than 2 are in flight | `tests/test_draft_citation_check.py::test_rate_limiter_spacing_and_concurrency` |
| AC-22 | Indian Kanoon returns 429 | further lookups run within 60 s | no Indian Kanoon request is made; lookups go to Vertex; the first is `could_not_check` | `tests/test_draft_citation_check.py::test_429_backoff_to_vertex` |
| AC-23 | a slot cannot be granted before the deadline | the check runs | the request is not made; status `could_not_check` (reason `rate_limited`) | `tests/test_draft_citation_check.py::test_rate_limited_at_deadline` |
| AC-24 | `Section 999` of an act whose full section list is in `sections.json` | sections are checked | `invalid`; one `citation` item, severity **high** | `tests/test_draft_citation_check.py::test_section_invalid_high` |
| AC-25 | a section the index marks omitted | sections are checked | `invalid` (omitted), severity high | `tests/test_draft_citation_check.py::test_section_omitted_high` |
| AC-26 | a section of an act the index lists as repealed | sections are checked | `repealed`, severity medium, detail names `repealedBy` when present | `tests/test_draft_citation_check.py::test_section_repealed_medium` |
| AC-27 | a section of the IPC whose successor the seed register maps | sections are checked | `superseded`, severity medium; `applyInstruction` names the mapped successor and asks whether the facts precede the new code | `tests/test_draft_citation_check.py::test_section_superseded_with_successor` |
| AC-28 | a verified section, an unknown act and an `Article` reference | sections are checked | no items | `tests/test_draft_citation_check.py::test_section_no_item_cases` |
| AC-29 | 12 problem citations | items are built | at most 8 per-citation items plus one folded item; order high → medium → low then document order; the grouped `could_not_check` item has no `applyInstruction` | `tests/test_draft_citation_check.py::test_items_cap_order_and_grouping` |
| AC-30 | any citation item | it is built | category `citation`, `source="check"`, title ≤120, detail ≤600, instruction ≤400; the instruction asks the lawyer and never proposes a replacement citation | `tests/test_draft_citation_check.py::test_item_shape_and_wording` |
| AC-31 | `DRAFT_CITATION_CHECK_ENABLED=true`, a fake AI layer and a fake check that each sleep 0.2 s | `review_draft` runs | both started before either finished (total ≈ 0.2 s, not 0.4 s); citation items are merged and scored with SIM-230 weights | `tests/test_draft_review.py::test_citation_check_runs_alongside_ai` |
| AC-32 | `DRAFT_CITATION_CHECK_ENABLED=false` (default) | a draft is delivered | no citation-check items, no HTTP call, no `draft_citation_check` log line | `tests/test_draft_review.py::test_citation_check_off_by_default` |
| AC-33 | `DRAFT_REVIEW_AI_ENABLED=false`, check on | a draft is delivered | citation items are present; `status=partial` (unchanged meaning) | `tests/test_draft_review.py::test_citation_check_without_ai_layer` |
| AC-34 | a non-English `draft_language` | a draft is delivered | the check is skipped (`skipped=language`), no HTTP call | `tests/test_draft_review.py::test_citation_check_skipped_non_english` |
| AC-35 | a delivered draft with citation items on the real chat handler and a fake socket | the turn completes | `ai_response.draftReview` carries them and validates against `AIResponsePayload` | `tests/offline/verify_draft_revise_from_base.py` group `citations` |
| AC-36 | `DRAFT_CITATION_MODEL_EXTRACT_ENABLED=false` (default) | a draft with a `v.` pattern and no recognised citation is checked | no model call | `tests/test_draft_citation_check.py::test_model_extract_off_by_default` |
| AC-37 | model extraction on; the fake model returns one verbatim citation string, one not in the draft, one unparseable | the check runs | only the verbatim, parseable one is looked up; one `generate` call with `task="draft_citation_extract"` | `tests/test_draft_citation_check.py::test_model_extract_verbatim_only` |

## Negative and edge cases
| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-38 | duplicate `requestId` | — | n/a: `user_message_request` carries no `requestId`; a re-sent message is a new turn, and the cache makes its lookups free | n/a (documented) |
| AC-39 | a citation check in progress | `workspace_stop_request` arrives | the drafting turn is not cancelled (chat is not in `CANCELLABLE_RUN_EVENTS`); the reply with its citation items is emitted | `tests/offline/verify_draft_revise_from_base.py` group `citations_stop` |
| AC-40 | the turn is cancelled during a lookup | the cancellation lands | `CancelledError` propagates out of `check_draft_citations` and `review_draft`; nothing is cached for the cancelled lookup | `tests/test_draft_citation_check.py::test_cancelled_error_propagates` |
| AC-41 | the socket emit returns `False` | the reply is emitted | the payload, with its citation items, is kept in `_pending_ai_responses` | `tests/offline/verify_draft_revise_from_base.py` group `citations_disconnect` |
| AC-42 | a shared workspace whose roster marks the asker `view` | a draft with citation problems is delivered | the citation items are present without `applyInstruction`; the stored review keeps them | `tests/offline/verify_draft_revise_from_base.py` group `citations_view` |
| AC-43 | fake lookups that sleep past a small `DRAFT_CITATION_CHECK_TIMEOUT_SECONDS`, one finishing before it | the check runs | the finished one has its status and is cached; the rest are `could_not_check` (`timeout`); the draft is delivered; `timeout=yes` logged | `tests/test_draft_citation_check.py::test_timeout_keeps_finished_lookups` |
| AC-44 | model extraction on; the model returns the error sentinel, a block (empty reply), or sleeps past the timeout | the check runs | regex results only; the block is not retried; the draft is delivered | `tests/test_draft_citation_check.py::test_model_extract_failures` |
| AC-45 | the check crashes internally (fake raises `ValueError`) | `review_draft` runs | the review is still returned with the other items; one WARNING with the exception type only | `tests/test_draft_review.py::test_citation_check_crash_isolated` |

## Non-functional
| ID | Requirement | Verified by |
|---|---|---|
| AC-46 | No new log line contains a citation, case name, act, title, query or URL; exactly one `draft_citation_check …` line per checked draft | `tests/offline/verify_logging.py` (static scan) + `tests/test_draft_citation_check.py::test_single_count_only_log_line` |
| AC-47 | Vertex fallback queries (and the optional model call) appear in the same `ai_response` `metadata` (`searchQueries`, `price`) and are counted once | `tests/test_draft_citation_check.py::test_cost_in_turn_metadata` (pattern of `tests/test_usage_ledger.py`) |
| AC-48 | Existing callers unchanged: `scrape_indiankanoon`, `fetch_judgment_text`, Vertex `search_indiankanoon` and Case Laws `citationVerified` behave as before | `tests/test_draft_citation_check.py::test_wrappers_unchanged` |
| AC-49 | No provider SDK imported outside `app/llm/providers/` | `tests/test_llm_router.py` (existing) |
| AC-50 | On a labelled set of real, public judgment citations and sections (kept outside the repo), with the flag on against live Indian Kanoon/Vertex: 0 false `not_found`, < 5 % false `name_mismatch`, `could_not_check` below 10 % per draft | **manual**: needs live third-party sources and real citations, which the repo must not hold; run before enabling in staging |
| AC-51 | Template draft with citations → review shows the citation items → apply one ("ask me") → the assistant asks for the citation → next version re-checked | **manual**: needs a connected backend and the live router; `make e2e` does not drive drafting |
| AC-52 | Once SIM-234 is on: each per-citation item is a Word comment anchored on the citation text | **manual** (ONLYOFFICE) plus a SIM-234 test once its anchor rule is changed (design §8) |

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
  (AC-50, AC-51, AC-52)
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run by a human (drafting review path touched), plus the
  manual drafting check with `make run` against a connected backend
- [ ] `CHANGELOG.md` updated; the widened meaning of the `citation` category
  called out; contract and drafting docs updated
- [ ] PR labelled `needs-human-review`
- [ ] Flag left at `false` until AC-50 is signed off
