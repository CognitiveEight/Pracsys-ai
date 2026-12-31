# SIM-312: Model-agnostic gate0 settings and move to Claude Sonnet + Haiku — acceptance criteria

- **Requirements:** `specs/requirements/SIM-312-model-agnostic-gate0.md`
- **Design:** `specs/technical-design/SIM-312-model-agnostic-gate0.md`

All tests named below are **new** unless marked existing. "Claude options" means
`family: anthropic`, `thinking: true`, `send_temperature: false`,
`min_output_tokens: 8192`, `json_mode_style: "prompt"`.

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | a model with Claude options | a JSON request asking for 120 tokens is built | no `temperature`, no `response_format`, `max_tokens` is 8192, `reasoning_effort` is sent, and the JSON instruction is in the system prompt | `tests/test_llm_gate0.py::test_current_claude_options_in_json_mode` |
| AC-2 | a model with Claude options | a text request is built | no `temperature`, and `max_tokens` is at least 8192 | `tests/test_llm_gate0.py::test_current_claude_options_in_text_mode` |
| AC-3 | `json_mode_style: "prompt"` | a request with a JSON schema is built | the schema is in the system prompt and `response_format` is absent | `tests/test_llm_gate0.py::test_prompt_json_style_keeps_the_schema` |
| AC-4 | `min_output_tokens` above `max_output_tokens` | a request is built | `max_tokens` equals `max_output_tokens` | `tests/test_llm_gate0.py::test_output_floor_never_exceeds_the_ceiling` |
| AC-5 | none of the new keys set | Gemini, GPT, open-source and legacy `anthropic` requests are built | the parameters equal those built before the change | `tests/test_llm_gate0.py::test_requests_without_new_options_are_unchanged` |
| AC-6 | a new key with an invalid value | routing is validated | the model and key are reported as a problem, and an explicit configuration fails startup | `tests/test_llm_router.py::test_invalid_model_options_are_reported` |
| AC-7 | a non-Gemini default with `grounding: true`, no grounding profiles set | routing loads | that profile is the grounding chain | `tests/test_llm_router.py::test_grounding_follows_the_option` |
| AC-8 | a non-Gemini default without grounding, `GATE0_ENFORCE` off | a grounded call is made | it returns empty and Gemini is never called | `tests/test_llm_router.py::test_non_gemini_default_never_grounds_on_gemini` |
| AC-9 | `LLM_DEFAULT` unset | routing loads | generation and grounding use Gemini, as before | `tests/test_llm_router.py::test_default_routing_is_unchanged_gemini` (existing, extended) |
| AC-10 | a non-Gemini default | usage is recorded without a model name | it is labelled and priced as the default model | `tests/test_llm_router.py::test_usage_fallback_is_the_default_model` |
| AC-11 | `embed_batch_size: 96` on the embedding model | 100 texts are embedded | two calls are made, of 96 and 4 texts, and order is kept | `tests/test_llm_router.py::test_embedding_batch_size_option` |
| AC-12 | a route of Haiku then Sonnet | Haiku fails with an error or a timeout | Sonnet answers | `tests/test_llm_router.py::test_small_task_route_falls_back` |
| AC-13 | the service code | `app/agents/` is read | it contains no model name | `tests/test_llm_router.py::test_agents_name_no_model` |
| AC-14 | gate0 serving both Claude models | the smoke script runs on each | text and JSON calls finish `ok` with a non-zero gate0 cost | **manual**: billed, needs gate0 |
| AC-15 | gate0 serving both Claude models | a scanned template page is read by each model | the result is valid JSON | **manual**: billed, needs gate0 |
| AC-16 | a golden set | the evaluation runs on Gemini and on the new configuration | the results are within the agreed margin | **manual**: billed |
| AC-17 | the grounding model chosen for production | a case-law search runs | source links come back, or the gap is accepted in writing on the ticket | **manual**: needs gate0 |
| AC-18 | a fictional criminal case with violent evidence | panels are generated | no panel is lost to a safety refusal, or the gap is accepted | **manual**: billed |
| AC-19 | staging on the new configuration | spend is reconciled | the service and gate0 totals agree | **manual**: `scripts/reconcile_gate0_spend.py` |
| AC-20 | the embedding settings unchanged | the service starts on the new configuration | the evidence collection name is unchanged and nothing is re-indexed | `tests/test_model_selection.py::test_gate0_gemini_embeddings_keep_the_existing_collection` (existing) |
| AC-21 | leftover settings of the other side in the environment | the service starts with `AI_STACK` | the stack's values are used, and each stack is a clean configuration | `tests/test_ai_stack.py::test_the_stack_wins_over_leftover_settings`, `::test_the_stack_wins_over_a_dotenv_file`, `::test_each_stack_is_a_clean_configuration` |
| AC-22 | `AI_STACK=aws` | a Gemini profile is configured, or Vertex AI Search is | startup is refused, Gemini is never called, Vertex is off | `tests/test_ai_stack.py::test_a_gemini_profile_is_never_called_on_aws`, `::test_gemini_embeddings_are_never_called_on_aws`, `::test_mixed_ocr_or_speech_stops_startup`, `::test_vertex_search_is_off_on_aws` |
| AC-23 | `AI_STACK=google` | an AWS or Claude profile is used | it is refused | `tests/test_ai_stack.py::test_the_other_stack_is_refused`, `::test_an_aws_or_claude_profile_is_never_called_on_google` |
| AC-24 | `AI_STACK` unset | settings load | nothing changes | `tests/test_ai_stack.py::test_unset_changes_nothing` |
| AC-25 | a case indexed on one side | the stack is switched and the case is opened | its documents are there, embedded once | `tests/test_ai_stack.py::test_a_case_follows_the_switch_once` |
| AC-26 | a case indexed on both sides | a document or the case is deleted | no chunk is left on either side; a failure is raised | `tests/test_ai_stack.py::test_deletion_reaches_both_sides`, `::test_a_failed_deletion_on_the_other_side_is_not_hidden`, `::test_a_custom_collection_name_is_copied_from_and_erased` |
| AC-27 | a document re-read, or deleted while being copied | the stack is switched back | the old version does not return | `tests/test_ai_stack.py::test_a_reread_document_does_not_return_in_its_old_version`, `::test_deleting_during_the_copy_does_not_bring_the_document_back` |

## Negative and edge cases
- Safety block: `tests/test_llm_router.py::test_blocked_is_final_and_never_routed_around`
  (existing) still passes; Haiku's block is not retried on Sonnet.
- Cancellation: `test_cancellation_propagates` (existing) still passes.
- A case saved with a model id that is no longer selectable uses the default
  after a restart (`hydrate_from_cache`, existing behaviour).
- Duplicate `requestId`, stop, disconnect and `view` collaborator: n/a, no
  handler changes.

## Non-functional
- `tests/offline/verify_logging.py` passes; option errors name keys and model
  ids only.
- `test_no_provider_sdk_is_imported_outside_the_adapters` (existing) passes.

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run by a human (every panel changes model)
- [ ] `CHANGELOG.md`, `env.example` and `docs/MODEL_PORTABILITY.md` updated
- [ ] Nova embeddings compared with Gemini on real cases (`scripts/eval_rag.py`, billed)
