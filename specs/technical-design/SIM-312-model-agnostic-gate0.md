# SIM-312: Model-agnostic gate0 settings and move to Claude Sonnet + Haiku — technical design

- **Requirements:** `specs/requirements/SIM-312-model-agnostic-gate0.md`
- **Status:** approved 2026-12-31, with the additions under Decisions
- **Approver:** tech lead
- **Risk:** needs-human-review (model routing and billing)

## Summary
What a model accepts moves from code into `LLM_MODEL_OPTIONS`. The gate0
adapter reads four **new** keys per model. When a key is absent the adapter
does exactly what it does today, so existing Gemini, GPT and open-source
configurations send the same requests. Grounding and price fallbacks stop
depending on the Gemini model name. Moving to Sonnet and Haiku is then an
environment change.

## Facts found in the code
1. `Gate0Provider.build_params` (`app/llm/providers/gate0.py`) turns thinking
   off for `family: anthropic` in JSON mode. It then keeps `temperature`, sends
   `response_format`, and skips the 8192 output floor. A test locks this in:
   `test_anthropic_family_gets_reasoning_without_gemini_parameters`.
2. `_unsupported_param` in `openai_compat.py` drops a rejected `temperature` or
   `response_format` and retries, but only for certain error wordings, and at
   the cost of a failed request. It is a safety net, not a solution.
3. JSON mode already adds `JSON_ONLY_INSTRUCTION` to the system prompt, and
   `gemini_client.generate` validates and repairs the result. JSON therefore
   works without `response_format`.
4. Only two features send a JSON schema: `draft_review` and
   `draft_citation_extract`. Without `response_format` the schema would be lost.
5. `load_routing` (`app/llm/config.py`) finds grounding profiles by name. With
   `GATE0_ENFORCE` off and no match, it adds direct Gemini, which would call
   Gemini silently after the move.
6. `ModelRouter.embed` splits by `provider.embed_batch_size`: 100 for gate0, 96
   for direct Bedrock. `scripts/reindex_chunks.py` sends 100 texts at a time and
   marks the **whole batch** `embedding_failed` if one call fails.
7. `app/ai/usage.py` uses `settings.gemini_model` in three places when no model
   is given; `_grounding_rate_default` in `app/ai/pricing.py` uses its prefix.
8. `AgentConfig.model` in `app/agents/` is set to `"gpt-4"` and never read.

## Affected code
| File | Change |
|---|---|
| `app/llm/config.py` | Grounding selection from the `grounding` option; **new** `default_model()`; **new** `validate_model_options()` for the new keys |
| `app/llm/providers/gate0.py` | `build_params` reads the new keys |
| `app/llm/router.py` | `embed` uses the model's `embed_batch_size` when set; `problems()` reports invalid options |
| `app/ai/usage.py` | Fallback model is `default_model()` |
| `app/ai/pricing.py` | Grounding default rate uses the head of the grounding chain |
| `app/agents/base.py`, `app/agents/chat_agent.py` | Remove the unused `model` field and literal |
| `tests/test_llm_gate0.py`, `tests/test_llm_router.py` | See Test plan |
| `env.example`, `docs/MODEL_PORTABILITY.md`, `CHANGELOG.md` | New keys, Claude example, embedding guidance |

## Event and payload changes
None. `aiModel` keeps its type; the accepted ids are configuration.

## Design

### 1. New `LLM_MODEL_OPTIONS` keys
| Key | Type | Absent means | Effect |
|---|---|---|---|
| `send_temperature` | bool | today's rule | `false`: `temperature` is never sent |
| `min_output_tokens` | int > 0 | today's family floor | `max_tokens` is raised to this in **every** mode, then capped by `max_output_tokens` |
| `json_mode_style` | `"response_format"` or `"prompt"` | `"response_format"` | `"prompt"`: no `response_format`; the JSON instruction stays in the system prompt and a JSON schema, if any, is appended to it |
| `embed_batch_size` | int > 0 | the provider's value | Upper limit of texts per embedding call |

An invalid value is reported by `problems()`, so an explicit configuration
fails at startup, as a malformed route does today.

### 2. Order of rules in `build_params`
1. Base OpenAI mapping, then today's family rules.
2. The exception "no thinking in JSON mode" for `family: anthropic` applies only
   when `json_mode_style` is `response_format`, because only that can force a
   tool call. With `prompt`, `reasoning_effort` is sent in JSON mode too.
3. `json_mode_style`, `send_temperature` and `min_output_tokens` are applied last,
   so they win over family rules.
4. `extra_body` is unchanged. It is the escape hatch if a LiteLLM version maps
   `reasoning_effort` to a parameter the model rejects: set `thinking: false` and
   pass the backend's own effort setting.

The router still clamps the request to `max_output_tokens` before the adapter
runs. The floor is applied after that, so the adapter caps it again.

### 3. Grounding
When `LLM_GROUNDING_PROFILES` is unset, use the profiles in `default` +
`fallbacks` that are direct Gemini or whose capability resolves to grounding:
`model_options(model).get("grounding", model_family(model) == "gemini")`. The
direct-Gemini last resort is added only when `LLM_DEFAULT` is unset, i.e. a
plain Gemini installation. This is a **behaviour change** for a non-Gemini
default with `GATE0_ENFORCE` off: grounding becomes unavailable instead of
silently calling Gemini. `generate_grounded` already degrades to `("", [])`.

### 4. Name inference that stays
`model_family` keeps treating a name containing "gemini" as the Gemini family
when no `family` is set, and `is_reasoning_model` keeps its OpenAI prefixes.
Existing `.env` files rely on both, and options override both. The ticket says
no name decides behaviour; the precise rule is: **no name decides behaviour
that configuration cannot override, and no new name rule is added.**

### 5. Target configuration
Names are placeholders until the gate0 team confirms them.

```bash
LLM_DEFAULT=gate0:claude-sonnet-5-6
LLM_FALLBACKS=[]
LLM_ROUTES={"rewrite_query":["gate0:claude-haiku-5-5","gate0:claude-sonnet-5-6"],"rerank":["gate0:claude-haiku-5-5","gate0:claude-sonnet-5-6"],"contextual_suggestion_chips":["gate0:claude-haiku-5-5","gate0:claude-sonnet-5-6"],"drafting_chips":["gate0:claude-haiku-5-5","gate0:claude-sonnet-5-6"]}
LLM_MODEL_OPTIONS={"claude-sonnet-5-6":{"family":"anthropic","thinking":true,"send_temperature":false,"min_output_tokens":8192,"json_mode_style":"prompt","max_output_tokens":32000,"supports_documents":true},"claude-haiku-5-5":{"family":"anthropic","thinking":true,"send_temperature":false,"min_output_tokens":8192,"json_mode_style":"prompt","max_output_tokens":32000,"supports_documents":true}}
LLM_PRICING_OVERRIDES={"claude-sonnet-5-6":[2.0,10.0],"claude-haiku-5-5":[0.1,0.5]}
LLM_SELECTABLE_MODELS={"claude-sonnet-5-6":"gate0:claude-sonnet-5-6"}
GATE0_ENFORCE=true
EMBEDDING_PROVIDER=gate0
EMBEDDING_MODEL=gemini-embedding-001
EMBEDDING_DIMENSIONS=768
```

- Haiku's rate is for prompts up to 100K tokens; longer prompts cost more. The
  table holds one rate per model, so gate0's own cost stays authoritative.
- A pinned route ignores the user's model choice. That is existing behaviour.

### 6. Later embedding move (not switched here)
Through gate0, an AWS model needs only configuration once `embed_batch_size`
exists. Example for the follow-up ticket:

```bash
EMBEDDING_PROVIDER=gate0
EMBEDDING_MODEL=<gate0 name for amazon.titan-embed-text-v2:0>
EMBEDDING_DIMENSIONS=1024
```

For Cohere v4 also set `{"cohere_input_type": true, "embed_batch_size": 96}` on
the model. Whether gate0's LiteLLM passes `dimensions` and `input_type` through
is not documented and must be tested. The follow-up must also handle:
- `QDRANT_CHUNKS_COLLECTION` unset, so the new space gets its own collection;
- uploads and deletions during the copy: a document added after its page was
  copied is missing from the new collection, and a deleted one can survive in
  it. Run the copy in a maintenance window;
- deleting the old collection afterwards, because a workspace purge no longer
  reaches it.

Runbook: `docs/runbooks/reindex-evidence.md`.

## Checklist against CLAUDE.md
- Role gate: n/a, no feature flow changes.
- Long-running work: n/a, none added.
- Loaders and `CancelledError`: n/a, router behaviour unchanged.
- Emits: n/a.
- Model calls through the router, `is_generation_error()`: unchanged. Works with
  `GATE0_ENFORCE=true`; no direct provider path is added.
- Paid calls metered: unchanged; gate0's cost header stays authoritative.
- New caches and purge: none.
- Ingestion/deletion paths: none.
- `mutations_allowed`: n/a.
- Logging: option validation logs key names and model ids only.

## Risks and rollback
| Risk | Handling |
|---|---|
| gate0's LiteLLM does not know the model | Smoke test before any environment switches; check that spend is not zero |
| `reasoning_effort` mapped to a rejected thinking budget | `extra_body` escape hatch (§2) or a LiteLLM upgrade |
| JSON without `response_format` is malformed more often | Existing validation and repair; watch `kind=json_repair` |
| Safety refusals on criminal evidence. Gemini runs with BLOCK_NONE; Claude has no equivalent setting here, and a `blocked` result is final | Run a fictional criminal-case set before release; confirm how gate0 reports a refusal |
| Haiku lowers retrieval quality | Move `rewrite_query` and `rerank` only after `scripts/eval_rag.py` |
| Longer generation against the 300 s timeout | Compare `ms=` on `llm_call`; long drafts are the ones to watch |

Rollback: restore the previous `LLM_*` values and restart. gate0 must keep
serving the Gemini model until the move is accepted. No data changes.

## Test plan
- `tests/test_llm_gate0.py`: the new keys alone and together; family defaults
  unchanged; the existing Anthropic test split into "legacy options" and
  "current Claude options".
- `tests/test_llm_router.py`: grounding selection, `default_model()`, embedding
  batch split, invalid options.
- `tests/offline/verify_rag.py` grounding-rate checks stay green.
- `make lint`, `make test`.
- Billed, run by a human: `scripts/smoke_llm_providers.py`, `scripts/eval_rag.py`,
  and `make e2e` (required: every panel changes model).

## Decisions
Made on 2026-12-31 when the design was approved.
1. **One codebase, one switch.** `AI_STACK=google|aws`; the side not chosen is
   never called. New: `app/ai_stacks/*.env`, `app/llm/stack.py`. The stack file
   wins over `.env`, so leftovers cannot mix sides. This replaces §5, and
   brings the embedding switch and OCR/speech
   (`SIM-312-ocr-speech-providers.md`) into this ticket.
2. **Claude is called at Anthropic directly**, through gate0. AWS serves only
   embeddings, OCR and speech.
3. **Both evidence collections are kept, and both are erased.** Deletions,
   purges and re-reads reach every `<name>_evidence_v1*` collection; a case is
   re-embedded on first use after a switch. This replaces the "delete the old
   collection" step of §6.
4. `embed_batch_size` replaces the provider's value; it may be higher or lower.
5. LiteLLM returns Claude's search citations in `provider_specific_fields`, not
   as annotations; the adapter reads both.
6. **Embeddings: Amazon Nova Multimodal Embeddings at 1024**, not Cohere v4.
   Cohere is an AWS Marketplace product: it was refused with
   `INVALID_PAYMENT_INSTRUMENT` and AWS credits normally do not pay for it.
   Live check on 8 fictional facts, right fact first over mixed English and
   Hindi: Nova 8/8 English, 8/8 Hindi, 8/8 Hinglish; Titan V2 8/8, 8/8, 4/8.
   Nova runs in N. Virginia only and takes one text per call, so
   `embed_concurrency` was added.
7. Generated draft files stay on Google Cloud Storage under both stacks.
