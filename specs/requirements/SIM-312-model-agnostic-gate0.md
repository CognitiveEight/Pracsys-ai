# SIM-312: Model-agnostic gate0 settings and move to Claude Sonnet + Haiku

- **Jira:** SIM-312 (Task)
- **Owner:** tech lead (engineering request)
- **Status:** approved 2026-12-31. Scope widened: see Decisions in the technical design
- **Target branch flow:** feature/SIM-312-model-agnostic-gate0 → development → staging → main
- **Builds on:** SIM-13, SIM-76 (model portability with gate0), SIM-29 (gate0 ledger)

## Problem
The service is moving off Gemini 3.8 Flash. Lawyers must keep getting the same
panels, chat and drafts when the model behind them changes, and the team must
be able to change it again without a code release.

Routing is already configuration. Some behaviour is not:
- the gate0 adapter has fixed rules for Claude, written for older Claude
  models. Current Claude models always think and reject custom temperatures
  and forced tool calls, so JSON calls (most panels) may be rejected or cut off;
- web-search profiles are picked by looking for "gemini" in the model name;
- usage and price fallbacks assume the configured Gemini model;
- the gate0 embedding batch is fixed at 100 texts. Cohere on AWS Bedrock
  accepts at most 96, so moving embeddings there could fail every full batch.

The Claude failures are derived from reading the code and the model
documentation. They have not been reproduced against gate0 yet.

## Goal
Any generation model gate0 serves can be used by changing configuration and
restarting. Claude Sonnet becomes the default and Claude Haiku takes small
tasks, with Sonnet behind it.

## Scope
- In:
  - per-model settings in `LLM_MODEL_OPTIONS` for temperature support, minimum
    output budget, JSON style and embedding batch size;
  - grounding profiles chosen from the `grounding` setting;
  - usage and price fallbacks based on the configured default model;
  - removing the unused `"gpt-4"` literals in `app/agents/`;
  - configuration for Sonnet (default) and Haiku (`rewrite_query`, `rerank`,
    `contextual_suggestion_chips`, `drafting_chips`);
  - making the gate0 adapter **ready** for an AWS Bedrock embedding model;
  - `env.example`, `docs/MODEL_PORTABILITY.md`, `CHANGELOG.md`.
- Out (explicitly not doing):
  - **switching the embedding model in any environment.** It needs a billed
    re-embedding of every case, a retrieval comparison and deletion of the old
    collection, so it gets its own ticket. SIM-312 keeps
    `gemini-embedding-001` through gate0;
  - OCR, Speech-to-Text and Vertex AI Search;
  - adding a provider SDK or a direct Anthropic path;
  - re-tuning prompts beyond what the evaluation shows is needed;
  - changing model settings without a restart.

## Users and surfaces
Every model call: all panels, chat, drafting, audio text passes. No socket
event is added or changed.

## Constraints
- [ ] Changes a socket payload: no. The values in the existing `aiModel` field
  must match `LLM_SELECTABLE_MODELS`, so the frontend's model list changes.
- [ ] Role-dependent behaviour: no.
- [x] Touches personal data: case text goes to a different model vendor. Data
  retention and processing region must be accepted before production use.
- [x] Adds a paid call: no new calls, but different rates. Cost must match gate0.
- [x] Indian-law output: IPC must still never appear in `applicable_laws`; the
  normaliser is unchanged and is re-checked on the new models.
- [ ] Shared workspaces: no change.

## Success measure
- `llm_call` lines show the Sonnet and Haiku profiles with no rise in
  `status=error|truncated` or in `kind=json_repair` against the Gemini baseline.
- `scripts/eval_rag.py`: recall@k, MRR, citation precision and unsupported rate
  no worse than the baseline, within a margin the approver sets.
- `scripts/reconcile_gate0_spend.py` reconciles.

## Open questions
1. Which exact model names does gate0 serve, and does its LiteLLM version know
   Claude Sonnet 5.6 and Haiku 5.5? If a version does not know a model, it may
   send rejected parameters and count the spend as zero, so budgets would not
   apply.
2. Does gate0 reach Claude through Anthropic directly or through AWS Bedrock?
   Claude's web search tool is not available on Bedrock, so grounded case-law
   search would need another model or be accepted as a gap.
3. May case text be processed outside India? This decides the Claude route and
   the later AWS embedding model.
4. Which embedding model for the follow-up ticket? Candidates checked on
   2026-12-30 against the AWS model cards:

   | | Titan Text Embeddings V2 | Cohere Embed v4 |
   |---|---|---|
   | Model id | `amazon.titan-embed-text-v2:0` | `cohere.embed-v4:0` |
   | Mumbai (ap-south-1) | in-region | only through global cross-region inference |
   | Dimensions | 256 / 512 / 1024 | 256 / 512 / 1024 / 1536 |
   | Input limit | 8K tokens | 128K tokens, 96 texts per call |
   | Languages | English; 100+ in preview | not stated on the model card |

   Proposal: evaluate Titan V2 at 1024 first, because it can stay in Mumbai,
   and Cohere v4 if Hindi or mixed-language retrieval is not good enough.
