# SIM-230: Drafting Assistant — AI review suggestions after every draft — technical design

- **Requirements:** `specs/requirements/SIM-230-draft-review.md`
- **Status:** approved (tech lead, 2026-11-30)
- **Approver:** tech lead
- **Risk:** needs-human-review (changes the `ai_response` socket payload; adds
  a billed model call; sends case content to a model; uses the sharing gate)

## Summary
At the end of `DraftingAgent._render_and_attach`, once the final Markdown is
known, a new module `app/langgraph/draft_review.py` reviews the draft in two
layers: free deterministic checks, then one metered model call (route key
`draft_review`) that runs **concurrently with the .docx export** and is
bounded by `DRAFT_REVIEW_TIMEOUT_SECONDS`. The merged, capped result is stored
in the drafting session and returned on the turn as a new optional
`ai_response.draftReview`. "Apply" is the frontend sending a suggestion's
`applyInstruction` back as the next chat message, which the existing
`_llm_route_turn` → `revise_draft` → `_render_and_attach(mode_override="revision")`
path handles. A `view` collaborator receives the review with every
`applyInstruction` removed.

## Affected code
| File | Change |
|---|---|
| `app/langgraph/draft_review.py` | **new**. Pure deterministic layer `deterministic_findings(...)`; AI layer `ai_review(...)` (async); merge/dedupe/cap/score `build_review(...)`; entry point `review_draft(...)` (async, never raises except `CancelledError`); constants for the standard-part patterns per layout family; `strip_apply_instructions(review)` for view collaborators |
| `app/prompts/drafting.py` | **new** `DRAFT_REVIEW_INSTRUCTION` and `build_draft_review_prompt(...)` |
| `app/langgraph/drafting_agent.py` | `_render_and_attach`: run `review_draft` alongside the export via `asyncio.gather`; store **new** session key `last_draft_review`. `_handle_turn`: return **new** turn key `draftReview` when `draftDocument` is returned and the stored review's `version` equals `draftDocument.version`. `_handle_translate_draft` and `_handle_finalize_export`: clear `last_draft_review` (the new version has no review) |
| `app/socket/handlers/chat.py` | `on_user_message_request`: pass `mutations_allowed` to `_handle_drafting_assistant_message` (**new** keyword). `_handle_drafting_assistant_message`: put `draftReview` on `ai_response_payload` next to `draftDocument`; drop it on a `draftRefusal` and whenever `draftDocument` is dropped; strip `applyInstruction` when `mutations_allowed` is false |
| `app/socket/schemas.py` | **new** `DraftReviewSuggestion`, `DraftReview`; **new** optional `AIResponsePayload.draftReview` |
| `app/core/config.py` | **new** `draft_review_enabled: bool = True`, `draft_review_ai_enabled: bool = True`, `draft_review_timeout_seconds: float = 45.0` |
| `env.example` | the three new variables, commented |
| `tests/test_draft_review.py` | **new** (see Test plan) |
| `tests/offline/verify_draft_revise_from_base.py` | new check groups (see Test plan) |
| docs | `docs/contracts/backend-ai-socket-events.md`, `docs/socket-events.md`, `docs/features/drafting-and-templates.md`; `CHANGELOG.md` |

## Event and payload changes
**Inbound:** none. `user_message_request` is unchanged; an applied suggestion
is an ordinary `content` string.

**Outbound `ai_response` (DRAFTING_ASSISTANT only): new optional field
`draftReview` — additive.** Absent when the feature is off, when the turn
returns no `draftDocument`, on a `draftRefusal` turn, and when the stored
review does not belong to the returned draft version. Consumers that ignore
unknown fields are unaffected. This must be called out in the PR and the
contract doc; frontend and backend need a linked ticket to render and store
it (no existing behaviour breaks without one).

`draftReview`:

| Field | Type | Always present | Meaning |
|---|---|---|---|
| `version` | int | yes | The `draftDocument.version` this review describes |
| `status` | `"complete"` \| `"partial"` | yes | `complete`: both layers ran. `partial`: only the free checks (AI layer off, skipped, timed out, failed, blocked or unparseable) |
| `score` | int 0–100 | yes | Readiness, computed in code from the final suggestion list (see Design §5) |
| `suggestions` | list of `DraftReviewSuggestion` | yes (may be `[]`) | Ordered high → medium → low, free-check items first within a severity |

`DraftReviewSuggestion`:

| Field | Type | Always present | Meaning |
|---|---|---|---|
| `id` | str | yes | Stable within one review: `r<version>-<n>` |
| `category` | enum (below) | yes | What kind of gap |
| `severity` | `"high"` \| `"medium"` \| `"low"` | yes | |
| `title` | str ≤ 120 chars | yes | One line for the list |
| `detail` | str ≤ 600 chars | yes | What is missing and where |
| `location` | str ≤ 120 chars | no | Heading the item refers to, when known |
| `applyInstruction` | str ≤ 400 chars | no | Text to send back as the next chat message. **Absent for a `view` collaborator** |
| `source` | `"check"` \| `"ai"` | yes | Which layer produced it |

`category` values: `placeholder`, `missing_section`, `missing_field`,
`citation`, `totals`, `standard_part` (free checks); `legal_requisite`,
`missing_fact`, `annexure`, `consistency`, `formatting` (AI layer).

`id`, `location` and `source` go beyond the ticket's list; they are needed
for the frontend to mark an applied item and to explain an item, and are
optional to consume.

## Design

### 1. Where it hooks
`_render_and_attach` today runs: render → `normalize_if_enabled` →
`_restore_regressed_values` → optional re-translation → `_renumber_draft_markdown`
→ `normalize_if_enabled` → `_check_totals` → export (`_export_tracked_revision`
or `_export_draft_docx`) → `draft_document` → log-only checks → session save.

After `_check_totals` the Markdown is final. The export block becomes an inner
coroutine and is awaited together with the review:

```
download_url…, review = await asyncio.gather(_export(), review_draft(...))
```

Both coroutines belong to the turn (no detached task), so a cancellation of
the turn cancels both. `review_draft` never raises anything but
`asyncio.CancelledError`; the export helpers already swallow their own
failures. When `settings.draft_review_enabled` is false, `review_draft` is not
called and no `last_draft_review` is written.

Turns that **do not** reach this point get no new review: a `draftRefusal`
(SIM-219, returns before any model call), a failed or empty render, a
gathering/chat turn, `translate_draft` (`_handle_translate_draft`) and a
finalize re-export (`_handle_finalize_export`). The last two bump
`current_draft_version` and clear `last_draft_review`, because the stored
review describes the previous version.

### 2. Inputs (all already in scope in `_render_and_attach`)
- `markdown` (final), `draft_title`, `new_version`, `role`;
- `session_state["structure_outline"]` (copied at template kickoff);
- `(tpl or {}).get("interactive_variables")` — **not** in the session: the
  kickoff return does not copy it, so it is read from the template that
  `_render_and_attach` already reloads via `get_template`; absent for blank
  and suggested drafts;
- `session_state["gathered_facts"]` and `DraftingAgent._is_filled_value`;
- template blueprint: `template_tone`, `filing_context`, `guardrail_level`,
  document type (`tpl.document_type` or `session_state["template_document_type"]`);
- `case_context["case_summary"]`, `case_context["case_facts_brief"]` (which on
  kickoff turns already includes `evidence_brief`), `applicable_laws_brief`
  — built by `_build_case_brief_for_drafting` / `_evidence_brief_for_drafting`
  in `app/socket/handlers/drafting.py`. No new retrieval.
- `session_state["draft_language"]`.

### 3. Deterministic layer (`deterministic_findings`, pure, no I/O)
One suggestion per check kind (lists go in `detail`), so the layer yields at
most six items:

| Check | Source | Severity | Notes |
|---|---|---|---|
| `placeholder` | `PLACEHOLDER_RE`/`is_placeholder` (`draft_markdown.py`), plus `_residual_placeholders` for `{{…}}`, `____`, `XXXX` | high | Excludes `<check total: …>` markers (counted under `totals`). Labels listed, values never |
| `missing_field` | required `interactive_variables` (`required` defaults to true, as in `_ensure_registry_coverage`) with no filled value in `gathered_facts` by normalised id or label | high | A variable whose label is also an unfilled placeholder is reported once, here, using the variable's own `question` in `applyInstruction` |
| `missing_section` | `structure_outline` entries with no matching heading (Markdown `#` heading, bold-only line, or short upper-case line), normalised token match | medium | Only when a template outline exists |
| `citation` | `_unsupported_draft_citations`, same scope as today: correspondence class (`infer_document_class`) and more than `_CORRESPONDENCE_CITATION_BUDGET` | low | Moves from log-only to user-visible; the log line stays |
| `totals` | count of `<check total: …>` markers left by `_check_totals` | high | None under `DRAFT_TOTALS_FIX=true` (totals already corrected) |
| `standard_part` | per `infer_layout(draft_title, document_type)` family: court filing → prayer, verification, signature block, date/place, annexure index (only if the draft mentions an annexure); affidavit → verification, deponent signature, date/place; notice → signature block, date/place; agreement → execution/signature block with witnesses, date/place; vakalatnama/default → signature, date | medium | **Only when there is no template `structure_outline`**: a lawyer's template wins over conventional defaults, as in `draft_layouts.py`. Patterns are new constants in `draft_review.py` |

`_unsupported_draft_citations` and `_residual_placeholders` stay in
`drafting_agent.py`; `draft_review.py` receives their results as arguments
(the agent computes them anyway), so no import cycle is created.

**Non-English drafts** (`draft_language` set and not English): only the
`placeholder` and `totals` checks run (the others match English headings and
words), the AI layer is skipped, `status=partial`, `ai_status=skipped`.

### 4. AI layer (`ai_review`)
- Runs only when `draft_review_ai_enabled`, the draft is English, and the
  draft is at most `DRAFT_REVIEW_MAX_DRAFT_CHARS` (**new** module constant,
  120 000 chars; above it the layer is skipped rather than cut, so no
  conclusion is drawn from a partial draft).
- One call: `gemini_client.generate(prompt, system_instruction=DRAFT_REVIEW_INSTRUCTION,
  temperature=0.2, max_tokens=4000, thinking_level="LOW",
  response_mime_type="application/json", response_schema=<schema>, task="draft_review")`,
  inside a function decorated `@meter_usage` (so the `llm_call` line's
  feature is the review). Through the router, so gate0 and the user's model
  choice apply; `LLM_ROUTES={"draft_review": …}` can pin it.
- Bounded by `asyncio.timeout(settings.draft_review_timeout_seconds)`.
  `TimeoutError` → `ai_status=timeout`. `asyncio.CancelledError` is caught
  first, logged and re-raised (it is the turn being cancelled, not the
  timeout).
- `is_generation_error(raw)` → `ai_status=error`; a `blocked` result is final
  (`ai_status=blocked`), never retried elsewhere.
- Prompt (`build_draft_review_prompt`): the draft; the blueprint fields; the
  case summary and facts brief; the free-check findings ("already reported —
  do not repeat"); the workspace role ("review as counsel for <role>");
  Indian-law framing (BNS/BNSS/BSA, CPC, special acts; IPC/CrPC/Evidence Act
  only as superseded law for earlier facts); the category list; "suggest only
  what is missing or inconsistent, never rewrite the draft, never invent a
  fact". Participants (app users) are never in the prompt.
- Model output per item: `category`, `severity`, `title`, `detail`,
  `location?`, `applyInstruction`, `evidence?` (a short verbatim quote from
  the case brief).
- Validation in code (item dropped, counted in `dropped=`):
  - unknown category/severity, empty title/detail/applyInstruction, over the
    length caps;
  - category `missing_fact` (or any item with `evidence`) whose `evidence` is
    not found, whitespace- and case-normalised, in the case summary or facts
    brief — the grounding rule;
  - category or `location` that duplicates a free-check item (same category
    family, or same normalised location), or a normalised title already seen;
  - beyond the first 8 valid items.
- `evidence` is used only for the check; it is not emitted.
- `applyInstruction` is required to be an instruction to the assistant
  ("Revise the draft to …"). For a missing fact the assistant cannot know,
  it asks the assistant to request the value ("Ask me for … and add it to …"),
  which the router's existing gathering path answers.

### 5. Merge, score, status
- Order: severity, then free checks before AI items. Ids `r<version>-<n>`.
- `score = max(0, 100 − Σ weight)`, weights high 15, medium 7, low 3, over the
  final list; 100 when the list is empty. Computed in code, never by the model,
  so it is reproducible and moves when items are fixed.
- `status = complete` only when the AI layer returned (`ai_status=ok`, even
  with zero valid items); otherwise `partial`.

### 6. Storage and replay
- `session_state["last_draft_review"]` (**new** key, the full review with
  `applyInstruction`) is saved with the rest of the session by
  `_save_session_state` (`DRAFTING_SESSION_CACHE_KIND = "drafting_session"`).
  No new cache, no new `CacheKinds`.
- `_handle_turn` returns `draftReview` whenever it returns a `draftDocument`
  whose `version` equals `last_draft_review["version"]` — the same echo rule
  `draftDocument` already follows on later turns, so a reconnect, restart
  (session restored from Qdrant) or chat turn keeps showing the review for the
  version on screen.
- An undelivered drafting `ai_response` is already buffered whole in
  `_pending_ai_responses` and re-sent on reconnect; `draftReview` rides along.

### 7. Sharing
`on_user_message_request` already resolves `asker = resolve_asker(...)` and
`mutations_allowed = asker.can_edit` **before** the DRAFTING_ASSISTANT branch,
but does not pass it in. It is passed as a new keyword; when false, the
handler copies the review and removes every `applyInstruction`
(`strip_apply_instructions`). The stored review is not changed, so the owner
still gets the apply actions. Drafting itself remains open to viewers
(SIM-219 Decision); a viewer who types the instruction by hand is treated as
today.

### 8. Relation to the drafting suggestion chips
`_generate_drafting_chips` (`app/socket/handlers/suggestion_chips.py`, prompt
`generate_drafting_chips_prompt`) produces 2–6-word generic prompts from the
first 1 200 chars of the draft, of which 4 random ones are shown; they are not
grounded, prioritised or checked. `draftReview` is a full-draft,
evidence-checked gap list with severity and a score. They can overlap in
spirit ("Adjust the Prayer" vs "Prayer missing"). This ticket leaves chips
unchanged; whether to drop the chips call on a turn that carries
`draftReview` (saves one billed call) or to seed chips from review titles is an
open question.

### 9. Latency budget
The review starts when the export starts. The free checks take milliseconds.
Added turn latency is `max(0, review − export)`, capped at
`DRAFT_REVIEW_TIMEOUT_SECONDS` (default 45 s; the router's own
`gemini_request_timeout_seconds` is a looser outer bound). With the skeleton
or template-fill export (which may make its own model call) much of the
review is hidden; on a plain default export most of it is added. Target:
p95 added ≤ 15 s, measured by the `ms=` field of the log line; the default
timeout is a ceiling, not a target.

### 10. Logging
One line per delivered draft, counts and codes only:
`draft_review suggestions={} deterministic={} ai={} dropped={} source={} status={} ai_status={} score={} ms={}`
where `source` is `deterministic` or `ai` (whether any AI item survived) and
`ai_status` is `ok|disabled|skipped|timeout|error|blocked|invalid`. Never the
draft, titles, details, instructions, labels' values or evidence quotes;
sizes via `chars()`.

## Checklist against CLAUDE.md
- Role gate: the review runs only inside a drafting turn, after the role was
  resolved for that turn (`case_context["role"]`, default
  `DEFAULT_WORKSPACE_ROLE` constant). No role literal. No new role path.
- Long-running work: awaited inside the turn, concurrently with the export,
  bounded by `DRAFT_REVIEW_TIMEOUT_SECONDS`; no detached task, so
  `_track_background_task` is not needed. Cached in the drafting session and
  re-sent with the draft (§6).
- Loaders / `CancelledError`: no `workspace:refresh` loader is armed.
  `CancelledError` is caught before `except Exception` in `review_draft` and
  `ai_review`, logged, re-raised; `TimeoutError` from `asyncio.timeout` is
  handled separately.
- Emits: unchanged path, `self._socket_client.emit_ai_response` in the chat
  handler. Chat turns are fenced, not cancelled; `user_message_request` stays
  out of `CANCELLABLE_RUN_EVENTS`.
- Model calls: through `gemini_client.generate` with `task="draft_review"`;
  works under `GATE0_ENFORCE=true`; `is_generation_error()` checked; `blocked`
  final.
- Paid calls metered: recorded by the router at the single call site; the
  function is `@meter_usage`. The cost is charged to the workspace ledger in
  the turn's logging context and reported in the same `ai_response` by
  `_token_usage_metadata` (`drain_for_emit`). No direct writes to
  `token_usage`.
- Purge: no new cache. `last_draft_review` lives in the `drafting_session`
  record, which `delete_workspace`'s cache-kind filter
  (`app/vectorstore/qdrant.py`) already deletes, and in session dicts already
  reached today.
- Ingestion/deletion: n/a.
- `mutations_allowed`: the review writes only the drafting session, as every
  drafting turn already does; the apply action is withheld from a `view`
  collaborator (§7).
- Logging: §10. No payloads, draft text, names, URLs.

## Risks and rollback
- **Latency:** worst case adds the timeout to a turn. Lower
  `DRAFT_REVIEW_TIMEOUT_SECONDS` or set `DRAFT_REVIEW_AI_ENABLED=false`
  (free checks only, no model call).
- **Cost:** one extra billed call per draft and revision. Same switch.
- **Noise / false positives** (e.g. a standard part present under an unusual
  heading): free checks are conservative and grouped; switch everything off
  with `DRAFT_REVIEW_ENABLED=false` (no `draftReview` field at all).
- **Instruction injection:** `applyInstruction` is model text derived partly
  from evidence, and it becomes the lawyer's next message on click. It only
  ever produces a new version through the normal revision path (versions are
  kept by the backend), and the grounding/length checks limit it; the frontend
  should show the instruction before or as it is sent (open question).
- **Router mis-routing:** the apply path depends on `_llm_route_turn`
  classifying the instruction as `revise_draft`. Instructions are phrased as
  explicit revision commands; verified manually (the offline suite stubs the
  router).
- **Rollback:** the three flags; revert the commit. The payload field is
  additive, so rollback needs no backend/frontend change.

## Test plan
- `tests/test_draft_review.py` (**new**, fictional data, `_Fakes`-style
  monkeypatch of `gemini_client.generate` as in
  `tests/test_draft_revise_from_base.py` / `tests/test_draft_tracked_revision.py`):
  - each free check: placeholders (and `<check total>` excluded), missing
    required field (merged with its placeholder), missing outline section,
    standard parts per family, skipped when an outline exists, citation scope,
    totals markers, nothing under `DRAFT_TOTALS_FIX`;
  - non-English draft: only placeholder/totals, AI not called;
  - AI layer: valid JSON → items; ungrounded `missing_fact` dropped;
    duplicate of a free check dropped; cap 8; bad category dropped; error
    sentinel, timeout (fake sleeps past a small timeout), blocked, unparseable
    → `partial` with free checks; `CancelledError` propagates;
    `DRAFT_REVIEW_AI_ENABLED=false` → no call;
  - score and ordering; ids;
  - `strip_apply_instructions` leaves the stored review intact;
  - `_render_and_attach` with stubbed render/export: `last_draft_review`
    stored with the new version; export and review both awaited; flag off →
    nothing stored;
  - translate and finalize clear `last_draft_review`;
  - prompt contains the role and Indian-law framing, not participant names.
- `tests/offline/verify_draft_revise_from_base.py`, new groups:
  - `review`: a delivered draft's `ai_response` carries `draftReview` and
    validates against `AIResponsePayload`;
  - `refusal`: a `draftRefusal` turn carries no `draftReview` and makes no
    review call;
  - `view`: with a cached roster marking the asker `view`, the review has no
    `applyInstruction`;
  - `apply`: sending a suggestion's `applyInstruction` back (router stub
    returning `revise_draft`) produces version N+1 with its own review;
  - `fallback`: model error → `status=partial`, draft still delivered;
  - `disconnect`: socket returning `False` → payload with `draftReview` lands
    in `_pending_ai_responses`.
- `tests/offline/verify_logging.py` must pass (static scan of the new log
  line).
- `make lint`, `make test`. **`make e2e` is required** (chat handler touched;
  a human runs it). It does not exercise drafting, so a manual check with
  `make run` against a connected backend is also required: template draft →
  review shown → apply one suggestion → next version with a new review.

## Implementation tasks
1. Config flags + `env.example`.
2. `draft_review.py` deterministic layer + tests.
3. Prompt + AI layer + merge/score + tests.
4. Hook in `_render_and_attach` (gather with export), session key, turn key,
   clear on translate/finalize + tests.
5. Schemas, chat handler wiring (`draftReview`, refusal, `mutations_allowed`).
6. Offline suite groups.
7. Docs (contract, socket events, drafting page), CHANGELOG with the payload
   call-out.

## Open questions
- **Product — score semantics:** is a code-computed penalty score (100 minus
  severity weights) acceptable, or should "ready" mean "no high-severity
  items"? Should the score be hidden when `status=partial`?
- **Product/frontend — persistence across versions:** each version gets a
  fresh review; suggestions are not carried forward or marked "resolved"
  against the previous version. Is that enough, or should a resolved item be
  shown as such?
- **Frontend — applied items:** how does the UI mark an applied suggestion
  (by `id` until the next version arrives)? Is the button disabled after one
  click to avoid a double revision (the chat path has no `requestId`, so a
  double click is two revisions)?
- **Frontend — echo rule:** `draftReview` is re-sent on every later turn that
  echoes the same `draftDocument` version. Does the frontend prefer it only on
  `isDraft=true` delivery turns?
- **Product — latency tolerance:** is a 45 s ceiling acceptable, or should the
  default be lower (e.g. 20 s) at the cost of more `partial` reviews?
- **Product — chips overlap:** keep the drafting chips unchanged, drop the
  chips call when `draftReview` is present, or seed chips from the review?
- **Product — citation check:** the ticket's "citations the evidence does not
  support" is met today only by the correspondence decorative-citation check.
  A real check against the evidence or `check_provision`
  (`app/statutes/register.py`) would be a follow-up ticket.
- **Product — viewers:** viewers get no apply action but can still type a
  revision (drafting has no view gate). Should drafting gain a view gate
  (separate ticket)?
- **Backend:** does it store `draftReview` with the version record, or treat
  it as transient UI data?
- **Product — translated drafts:** non-English drafts get a partial review;
  is a translated-language AI review wanted later?

## Decisions
- **Unredacted text to the model is accepted** (tech lead, 2026-11-30),
  the same as the drafting render call. Nothing but counts and sizes is
  logged (Risk & Backlogs R-27).
- Review only from `_render_and_attach`; translate and finalize clear the
  stored review rather than carrying a review of different text.
- Standard-part checks run only without a template outline.
- `interactive_variables` read from the reloaded template, not the session.
- Score computed in code, not by the model.
- No new event, no new cache, no change to the chips.
- Implementation notes (developer, 2026-11-30):
  - **Blocked detection.** `gemini_client.generate` returns an empty string
    for a content-filter block (`finish="blocked"` carries no text and no
    sentinel), so an empty reply is recorded as `ai_status=blocked`. It is
    never retried.
  - **One call, no JSON repair.** The review calls `generate` with
    `repair_json=False`: the facade's repair rounds are extra billed calls.
    Unparseable output is `ai_status=invalid`.
  - **Citation scope inside the review module.** `deterministic_findings`
    receives the agent's `_unsupported_draft_citations` result, the document
    class and `_CORRESPONDENCE_CITATION_BUDGET`, and applies the same scope
    as the log line. The agent computes the list once and keeps its log line.
  - **Non-English drafts** run only `placeholder` and `totals`
    (`missing_field` included in the skip: its questions are the template's
    English wording), as §3 says.
  - **A free-check category returned by the model** (e.g. `placeholder`) is
    dropped as a duplicate of the free check, counted in `dropped=`.
  - **Failed or empty render** keeps the previous `last_draft_review`: the
    session keeps the previous `draftDocument` too, and the echo rule pairs
    them by version.
  - `review_draft` returns no review (and nothing is stored) only if the
    free checks themselves raise; logged at WARNING.
