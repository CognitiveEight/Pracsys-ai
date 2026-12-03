# SIM-238: Drafting Assistant — verify every judgment and section cited in a draft — technical design

- **Requirements:** `specs/requirements/SIM-238-draft-citation-check.md`
- **Status:** approved (product owner, 2026-12-03)
- **Approver:** tech lead
- **Risk:** needs-human-review. It sends draft-derived text (citation strings)
  to third parties (PII handling), adds outbound scraping of Indian Kanoon
  (Confluence risk R-20), widens the meaning of an existing `draftReview`
  category (socket payload semantics), and adds a metered fallback search and
  an optional model call (billing).

## Summary
A new module, `app/langgraph/draft_citation_check.py`, extracts judgment
citations and section references from the final draft Markdown with
deterministic patterns, checks sections with `check_provision` (pure, no
I/O) and judgments against Indian Kanoon (scrape, then Vertex AI Search
fallback), and returns SIM-230 suggestion items in the existing `citation`
category. `review_draft` runs it **concurrently with the AI layer**, under its
own **new** timeout `DRAFT_CITATION_CHECK_TIMEOUT_SECONDS` (default 20 s, below
SIM-230's 45 s), so the turn's added latency is unchanged whenever the AI layer
runs. Lookups go through a process-wide rate limiter and a per-citation cache;
only the citation string, never a case name, leaves the service. The flag
`DRAFT_CITATION_CHECK_ENABLED` defaults to false.

## Facts found in the code (some contradict the ticket)
1. **The existing fetch path cannot tell "not found" from "failed".**
   `scrape_indiankanoon` returns `[]` on an HTTP error, a parse miss and a
   genuine empty result alike; `fetch_judgment_text` returns `""` on any
   error; Vertex `search_indiankanoon` returns `[]` when unconfigured, on
   error and on no hits. Used as-is, every outage would become `not_found`
   (high severity). Status-returning variants are needed (§4).
2. **`_citation_in_text` is order-sensitive and private to the Case Laws
   handler** (`app/socket/handlers/case_laws.py`). It joins the citation's
   tokens in their written order, so `(YYYY) N SCC NNN` only matches text
   that prints year, volume, `SCC`, page in that order. Indian Kanoon's
   "equivalent citations" header is believed to print some reporters in a
   different order (e.g. year, reporter, volume, page) — to be confirmed with
   saved pages in tests. The draft check needs a structured comparison (§3);
   whether Case Laws should adopt it is an open question.
3. **`fetch_judgment_text` truncates at 14 000 chars** by default. The
   citation header is at the top of an Indian Kanoon page, so this is enough
   for the citation; it is also all the name comparison reads.
4. **`check_provision` does not say "superseded".** For IPC/CrPC/Evidence Act
   it returns `{"registerStatus": "unverified", "statute": <legacy key>}`
   because `StatuteRegister.lookup_act` returned `is_legacy=True`. The draft
   check calls `get_register().lookup_act(act)` itself to recognise that case
   and `LegacyStatute.successor_section(...)` for the mapped section. No
   change to `register.py`.
5. **No rate limiting or caching exists** for Indian Kanoon anywhere in
   `app/`: the Case Laws, Applicable Laws (`_search_indiankanoon`) and law
   relevance (`law_relevance.py`) paths call it directly. R-20 is not in the
   repo; it is referenced from Confluence only.
6. **Only Vertex is metered.** `search_indiankanoon` (Vertex) calls
   `record_search_queries(1)` before each query — the lowest call site, so
   the draft check's fallback queries are already billed to the turn. The
   Indian Kanoon scrape is free HTTP and has no meter kind. Nothing new to
   instrument.
7. **Existing log lines on this path break the logging rules**:
   `fetch_judgment_text` and `scrape_indiankanoon` log `url[:80]` on failure,
   and Vertex `search_indiankanoon` logs a preview of titles and URLs at INFO.
   The new status-returning variants log counts only; the old wrappers keep
   their lines (fixing them is out of scope, listed as a follow-up).
   `_render_and_attach` also logs `draft_title` and the stray citation texts
   in its correspondence warning (pre-existing, not touched).
8. **SIM-230's free-check layer is "one item per check kind"** (at most six
   items). Per-citation items break that rule on purpose (one item per
   problem citation, so each can be applied and anchored); they are capped
   (§6).
9. **`DraftReviewSuggestion.category` is a `Literal`** in
   `app/socket/schemas.py`. A new category would be a schema and contract
   change; reusing `citation` is not.
10. **SIM-234 (in progress) anchors a `citation` item on "the first entry of
    `_unsupported_draft_citations`"** and reads an internal `anchor` only from
    AI items. With this ticket, `citation` items have their own exact text;
    SIM-234 needs a one-line rule change (§8).
11. **SIM-234 makes the upload wait for the review** (`finalize_docx` hook).
    Anything added to `review_draft` therefore adds to the turn, which is why
    the check runs alongside the AI layer with a lower bound.

## Affected code
| File | Change |
|---|---|
| `app/langgraph/draft_citation_check.py` | **new**. Pure extraction `extract_judgment_citations(markdown)`, `extract_section_refs(markdown)`; pure `parse_citation(text) -> CitationKey` and `citation_matches(key, judgment_text)`; pure `name_matches(case_name, title)`; pure `check_sections(refs)`; async `verify_judgment(key)`; async entry point `check_draft_citations(markdown, *, timeout_seconds, draft_language) -> CitationCheckResult` (never raises except `CancelledError`); `citation_items(result)` building SIM-230 items; the cache and the rate limiter (§5); constants `MAX_JUDGMENTS_PER_DRAFT = 15`, `MAX_CITATION_ITEMS = 8`, `MAX_FETCHES_PER_CITATION = 2`, `CACHE_MAX_ENTRIES = 2000`, `CACHE_TTL_FOUND_SECONDS = 7 days`, `CACHE_TTL_NOT_FOUND_SECONDS = 1 day` |
| `app/langgraph/draft_review.py` | `review_draft`: when `draft_citation_check_enabled`, run `check_draft_citations` and `ai_review` with `asyncio.gather`; append `citation_items(...)` to the findings before `build_review`. The AI prompt's `already_reported` list is unchanged (citation results are not known when the prompt is built; the AI layer has no `citation` category). Docstring updated |
| `app/search/case_law_finder.py` | **new** `search_indiankanoon_checked(query, *, limit) -> Tuple[List[Dict[str, str]], bool]` and `fetch_judgment_text_checked(url, *, max_chars) -> Tuple[str, bool]` (the bool is "the source answered"). `scrape_indiankanoon` and `fetch_judgment_text` become thin wrappers over them with **unchanged** behaviour and log lines. New variants log no URL and no query text. **New** public `citation_in_text`, moved from `case_laws.py` (`_citation_in_text` there becomes an import alias, behaviour unchanged) |
| `app/search/vertex_ai_search.py` | **new** `search_indiankanoon_checked(query) -> Tuple[List[Dict[str, str]], bool]` (`False` when unconfigured or on error); `search_indiankanoon` wraps it unchanged, preview log kept there only. `record_search_queries(1)` stays in the shared body, before the call |
| `app/prompts/drafting.py` | **new** `DRAFT_CITATION_EXTRACT_INSTRUCTION` and `build_draft_citation_extract_prompt(...)`, used only by the optional model fallback (§2.3) |
| `app/core/config.py` | **new** `draft_citation_check_enabled: bool = False`, `draft_citation_check_timeout_seconds: float = 20.0`, `draft_citation_kanoon_min_interval_seconds: float = 1.0`, `draft_citation_kanoon_max_concurrency: int = 2`, `draft_citation_model_extract_enabled: bool = False` |
| `env.example` | the five new variables, commented |
| `app/socket/schemas.py` | **no code change**; the `DraftReviewSuggestion` docstring notes the wider `citation` meaning |
| `app/socket/handlers/chat.py` | no change (items ride `draftReview`; `strip_apply_instructions` already handles viewers) |
| tests | `tests/test_draft_citation_check.py` (**new**), `tests/test_draft_review.py`, `tests/offline/verify_draft_revise_from_base.py` (new groups), saved fictional HTML fixtures under `tests/fixtures/kanoon/` (**new**) |
| docs | `docs/features/drafting-and-templates.md`, `docs/contracts/backend-ai-socket-events.md` (the `citation` category now also carries high-severity verification items), `docs/socket-events.md`, `CHANGELOG.md` |

## Event and payload changes
| Where | Change | Additive? |
|---|---|---|
| `ai_response.draftReview.suggestions[]` | More items with `category="citation"`, `source="check"`, severity `high`/`medium`/`low` | **Shape unchanged.** Meaning widened: before, `citation` was only the low-severity correspondence item. Frontend/backend to be told; no ticket needed for the payload to keep validating. If the backend sanitiser (`draft-review.util.ts`) filters on severity per category, confirm (open question) |
| `draftReview.score` / `status` | Score falls with each citation item (SIM-230 weights). `status` keeps its SIM-230 meaning (AI layer ran) | Unchanged |
| Word file (SIM-234 on) | Citation items become comments anchored on the citation text | Content change, owned by SIM-234 |

No inbound change. No new event.

## Design

### 1. Where it hooks
In `review_draft`, after `deterministic_findings` and only when
`settings.draft_citation_check_enabled` (and `draft_review_enabled`, since the
review itself is off otherwise):

```
ai_part, cite_part = await asyncio.gather(
    ai_review(...),                                        # unchanged, bounded by 45 s
    check_draft_citations(markdown, timeout_seconds=..., draft_language=...),
)
findings += citation_items(cite_part)
review = build_review(version=..., findings=findings, ai_items=..., ai_status=...)
```

- Both coroutines belong to the turn, as SIM-230 requires; no detached task.
  `CancelledError` from either propagates out of `review_draft` (the existing
  `except asyncio.CancelledError` in `review_draft` covers the gather).
- `check_draft_citations` never raises anything but `CancelledError`; an
  internal crash is logged at WARNING (type only) and returns an empty result.
- Added latency: `max(ai_review, citation_check)`. With defaults (20 s vs
  45 s) the check never extends a turn whose AI layer runs. When the AI layer
  is off, skipped or fast, the check adds up to 20 s.
- `DRAFT_REVIEW_ENABLED=false` → nothing runs. `DRAFT_REVIEW_AI_ENABLED=false`
  → the check still runs (it is a check, not the AI layer).
- **Non-English drafts:** the check is skipped (`skipped=language` in the log),
  as SIM-230 skips its English-pattern checks. Open question.

### 2. Extraction (pure)
#### 2.1 Judgments (`extract_judgment_citations`)
Markdown emphasis (`*`, `_`, `**`) is stripped and whitespace collapsed on a
copy with an offset map, so each hit keeps its exact span in the original
Markdown (needed for the SIM-234 anchor and for de-duplication).

Patterns (all **new** module constants; case-insensitive on reporter names,
dots in reporter abbreviations optional, e.g. `S.C.C.`):

| Form | Shape | `CitationKey` fields |
|---|---|---|
| SCC | `(YYYY) N SCC NNN`, with an optional bracketed series `(Cri)`, `(L&S)`, `(Civ)`, `(Tax)` after `SCC` | reporter=`SCC`, series, year, volume, page |
| SCC OnLine | `YYYY SCC OnLine <Court> NNN` (`SC`, `Del`, `Bom`, `Mad`, `Cal`, `All`, `Kar`, `Ker`, `P&H`, `Guj`, … any 2–6 letter court token, `&` allowed) | reporter=`SCC OnLine`, court, year, page |
| AIR | `AIR YYYY <Court> NNN` | reporter=`AIR`, court, year, page |
| SCR | `(YYYY) N SCR NNN` or `[YYYY] N SCR NNN` | reporter=`SCR`, year, volume, page |
| SC neutral | `YYYY INSC NNN` | reporter=`INSC`, year, number |
| HC neutral | `YYYY:<CODE>:NNNN` with an optional `-<BENCH>` after the code and an optional `-DB` suffix; `<CODE>` 2–6 capitals (`DHC` is the ticket's example) | reporter=`<CODE>`, year, number |

Year 1900–2099; volume and page 1–5 digits. A candidate inside a URL,
inside a `<check total:…>` marker or inside a placeholder (`PLACEHOLDER_RE`)
is ignored.

**Case name.** Within the same sentence and at most 200 chars before the
citation, the nearest `<A> v. <B>` / `vs.` / `versus` / `v/s` match (each side
1–12 words, stopping at a comma, a sentence end or the citation). Absent →
`case_name=None` (the citation is still checked; only `name_mismatch`
cannot be decided).

De-duplicated by `CitationKey`; first span kept, later spans counted.
At most `MAX_JUDGMENTS_PER_DRAFT` (15) distinct citations are checked, in
document order; the rest are `could_not_check` with reason `cap`.

Recognised-but-unsupported reporters (e.g. `Cri LJ`, `ILR`, `JT`, `SCALE`,
`MANU/`) are counted as `unrecognised=` in the log and produce no item.

#### 2.2 Sections (`extract_section_refs`)
Forms: `Section N`, `Sections N, M and P`, `S. N`, `s. N`, `Sec. N`, `u/s N`,
`under Section N`, where `N` is `normalize_section_number`-compatible
(`302`, `138`, `45IA`, `45-IA`, `498A`, `13(1)(d)`), followed within the same
clause by an act: `of the <Name> Act[, YYYY]` / `Sanhita` / `Adhiniyam` /
`Code`, a comma form (`Section 138, Negotiable Instruments Act, 1881`), or a
bare abbreviation the register or index resolves (`BNS`, `BNSS`, `BSA`,
`IPC`, `CrPC`, `CPC`, `NI Act`, …). A section with no act in its clause is not
checked (`no_act=` in the log). `Order`/`Rule`/`Article`/`Schedule` references
are left to `check_provision`, which already returns `unverified` for them.

De-duplicated by `(statute key or normalised act, section_key(N))`.

#### 2.3 Optional model fallback (default off)
Only when `draft_citation_model_extract_enabled` is true **and** the draft
has a `v.`/`vs.`/`versus` case-name pattern in a sentence with no recognised
citation. One call:

- function `run_draft_citation_extract(prompt)` decorated `@meter_usage`,
  calling `gemini_client.generate(..., task="draft_citation_extract",
  response_mime_type="application/json", response_schema=<list of strings>,
  temperature=0, repair_json=False)`;
- bounded by the same check timeout; `CancelledError` caught first, logged,
  re-raised; `is_generation_error(raw)` checked; an empty reply is a block
  and final;
- output: citation strings only. Each must be a **verbatim substring** of the
  draft and must parse with `parse_citation`; anything else is dropped. So
  the model can only point at text, never add a citation.

### 3. Matching a fetched judgment
- `parse_citation(text) -> CitationKey` normalises reporter names (dots and
  case removed, `S.C.C.` → `SCC`, `SCC Online` → `SCC OnLine`).
- `citation_matches(key, judgment_text)` looks for the key's **fields**
  (year, volume, reporter, series, court, page/number) in each of the
  renderings known for that reporter: the draft's own order, and the
  orders used in Indian Kanoon's citation header (to be fixed from saved
  pages; fact 2). It searches the first 14 000 chars returned by the fetch.
  `citation_in_text` (moved, unchanged) is one of the renderings tried.
- `name_matches(case_name, title)`: both normalised (case-folded,
  punctuation dropped, `vs`/`versus`/`v` unified). Stop-words removed:
  `the`, `and`, `ors`, `others`, `anr`, `another`, `ltd`, `limited`, `pvt`,
  `private`, `state`, `of`, `union`, `india`, `co`, `m/s`. A side matches when
  at least one of its remaining tokens of 4+ letters is in the title. Match =
  every side with a remaining token matches; a side with none ("State of X")
  is ignored. No case name → `verified` on the citation alone.

### 4. Verifying one judgment (`verify_judgment`)
For a `CitationKey` not in the cache:

1. **Indian Kanoon search:** `search_indiankanoon_checked('"<citation>"', limit=5)`
   — the citation string in quotes, nothing else (no case name, see §9).
2. For the first `MAX_FETCHES_PER_CITATION` (2) rows:
   `fetch_judgment_text_checked(url)`. If `citation_matches` → found;
   then `name_matches(case_name, row title)` (title from the search row; the
   fetched text's first line as a second chance) → `verified` or
   `name_mismatch`.
3. **Vertex fallback** only if Indian Kanoon *answered* with no matching row:
   `vertex_ai_search.search_indiankanoon_checked(<citation>)` (one billed
   query, recorded inside), then step 2 over its rows.
4. Outcome:

| Condition | Status |
|---|---|
| a fetched judgment contains the citation, names match (or no name) | `verified` |
| a fetched judgment contains the citation, names do not match | `name_mismatch` |
| Indian Kanoon **and** Vertex answered (searches and every attempted fetch returned `ok=True`) and no row contained the citation | `not_found` |
| Vertex not configured and Indian Kanoon answered with nothing matching | `not_found` |
| any search or fetch that mattered returned `ok=False`, the rate limiter could not grant a slot before the deadline, the timeout fired, or the cap was hit | `could_not_check` (reason `error` / `rate_limited` / `timeout` / `cap`) |

`not_found` is only ever concluded from sources that answered. Vertex rows
are used only when their `url` is on `indiankanoon.org` (as the wrapper
already filters).

### 5. Rate limit, cache, timeout
- **Rate limiter (new, module-level in `draft_citation_check.py`):** an
  `asyncio.Semaphore(draft_citation_kanoon_max_concurrency)` (default 2) plus
  a minimum spacing of `draft_citation_kanoon_min_interval_seconds` (default
  1.0 s) between request starts, process-wide, covering every Indian Kanoon
  search **and** fetch made by this check. Waiting for a slot counts against
  the deadline; a request that would start after it is not made
  (`rate_limited`). It does **not** cover the panels' calls (open question).
  Vertex is not limited here (Google quota applies).
- **HTTP 429 / 503 from Indian Kanoon:** `ok=False` → `could_not_check`;
  the limiter then holds new Indian Kanoon requests for 60 s (**new** constant
  `KANOON_BACKOFF_SECONDS`), during which lookups go straight to Vertex.
- **Cache (new, module-level):** an LRU of at most `CACHE_MAX_ENTRIES`
  (2 000), keyed by the normalised `CitationKey` string. Value: status,
  matched Indian Kanoon document title, matched doc id. TTL 7 days for
  `verified`/found entries, 1 day for `not_found`; `could_not_check` is never
  cached. The name comparison is redone per draft from the cached title (the
  same citation can be cited under different names). Concurrent lookups of
  the same key in one process share one in-flight future.
- **Timeout:** `asyncio.timeout(draft_citation_check_timeout_seconds)` around
  the whole check. Lookups run concurrently (bounded by the limiter); each
  writes to the cache as it completes, so a lookup that finished before the
  deadline is reused by the next revision even if the draft's check timed out.
  At the deadline, unfinished lookups are cancelled and reported
  `could_not_check` (`timeout`). `TimeoutError` is handled separately from
  `CancelledError`, which is re-raised.
- **Budget arithmetic (defaults):** an uncached citation costs 1 search + up
  to 2 fetches = 3 Indian Kanoon requests, so 20 s at 1 req/s covers about 6
  uncached citations; the rest are `could_not_check` on the first draft and
  usually cached by the next revision. Hence the open question on defaults.

### 6. Sections (`check_sections`, pure)
For each reference: `check_provision(act, section)` plus
`get_register().lookup_act(act)` for the superseded case.

| Result | Status | Severity |
|---|---|---|
| `registerStatus=verified` | ok, no item | — |
| `registerStatus=invalid` (not in the act's full list, or over a seed act's `total_sections`) | `invalid` | **high** |
| `registerStatus=invalid`, `omitted=True` | `invalid` (omitted) | **high** |
| `unverified`, `repealed=True` | `repealed` (names `repealedBy` when present) | medium |
| `lookup_act` → `is_legacy=True` (IPC/CrPC/Evidence Act) | `superseded`, with `successor_section(...)` when mapped | medium |
| any other `unverified` (unknown act, not a section, no number) | not checked, no item | — |

### 7. Suggestion items (`citation_items`)
Built with SIM-230's `_item` (category `citation`, `source="check"`), one item
per problem, ordered high → medium → low then document order:

| Status | Severity | Title (≤120) | `applyInstruction` (≤400) |
|---|---|---|---|
| judgment `not_found` | high | "Citation not found: <citation>" | "Ask me for the correct citation of the judgment cited as <citation>, then correct it in the draft; remove the reference if I cannot confirm it." |
| judgment `name_mismatch` | medium | "Case name does not match <citation>" | "Ask me to confirm the case name and citation cited as <citation>, then correct whichever is wrong." |
| section `invalid` | high | "Section <N> is not in the <Act>" | "Ask me for the correct provision cited as Section <N> of the <Act>, then correct it in the draft." |
| `superseded` | medium | "<Act> is superseded" | "Ask me whether the facts precede the new code; if not, revise the draft to cite <successor> instead of Section <N> of the <Act>." (successor clause only when mapped) |
| `repealed` | medium | "<Act> has been repealed" | "Ask me whether the repealed <Act> still governs these facts and revise the citation if not." |
| `could_not_check` (all judgments, grouped) | low | "<n> citation(s) could not be checked" | none (informational; `applyInstruction` omitted) |

- `detail` (≤600) says what was checked and against what ("Indian Kanoon and
  Vertex AI Search returned no judgment carrying this citation", "the
  judgment at this citation is titled differently: <IK title>"). It never
  says the citation is fabricated, only that it was not found.
- Instructions ask the lawyer rather than letting the revision model choose
  a citation or section: a model asked to "fix" a citation would invent one.
- **Cap:** at most `MAX_CITATION_ITEMS` (8) per-citation items; the rest are
  folded into one extra item of the highest remaining severity ("<n> more
  citation problems") listing the citations in `detail` (capped by
  `_join_capped`).
- The existing SIM-230 correspondence `citation` item is unchanged and
  separate.
- **Internal `anchor`** (SIM-234 only): when SIM-234's `pop_comment_anchors`
  exists, each per-citation item also carries `anchor` = the citation's exact
  text in the Markdown. It is popped before storage, as SIM-234 does for AI
  items, so it never reaches the payload. Until SIM-234 lands, no anchor is
  set.

### 8. SIM-234 interaction (read only; change requested there)
SIM-234 §1 anchors a `citation` item on the first `_unsupported_draft_citations`
entry and reads `anchor` only from AI items. Requested change to SIM-234 (its
owner decides): "any item with an internal `anchor` is anchored on it first,
whatever its `source`". Without it, SIM-238 items still appear as comments,
anchored on the first decorative citation or the first paragraph. Whichever
lands second carries the wiring task (§Implementation tasks, 7).

### 9. Personal data
- Sent to Indian Kanoon and Vertex: the quoted citation string only
  (reporter, year, volume, court, page). Case names are never sent, because a
  draft can cite the client's own earlier proceedings by name.
- Not sent: draft text, case brief, party names, workspace ids.
- The cache holds public-record data only (citation key, Indian Kanoon title
  and doc id) and is keyed by citation, not workspace, so the workspace purge
  cannot and need not reach it. **Decision for the human reviewer:** accept a
  process-wide, unpersisted, TTL-bounded cache of public citations (§Open
  questions).
- The suggestions (stored in `last_draft_review`, `drafting_session` record)
  quote the citation and the Indian Kanoon title; the purge already erases
  that record.

### 10. Logging
One line per check, counts and codes only:
`draft_citation_check judgments={} sections={} verified={} name_mismatch={} not_found={} unchecked={} invalid={} superseded={} repealed={} unrecognised={} no_act={} cache_hits={} kanoon_requests={} vertex_queries={} rate_limited={} model_extract={} items={} timeout=yes|no skipped=none|language|disabled ms={}`.
Never the citation, the case name, the act, titles, URLs or queries.
`search_indiankanoon_checked`, `fetch_judgment_text_checked` and the Vertex
variant log at most a DEBUG status code, never a URL (`safe_url` if a URL is
ever needed).

## Checklist against CLAUDE.md
- Role gate: n/a for the check (role-blind); it runs inside a drafting turn
  whose role is already resolved. No role literal.
- Long-running work: awaited inside the turn, concurrently with the AI layer,
  bounded by `DRAFT_CITATION_CHECK_TIMEOUT_SECONDS`; no detached task, so
  `_track_background_task` is not needed. Results ride `last_draft_review`
  and are echoed and re-sent like SIM-230.
- Loaders / `CancelledError`: no loader is armed. `CancelledError` is caught
  before `except Exception` in `check_draft_citations`, `verify_judgment` and
  the model fallback, logged, re-raised; `TimeoutError` handled separately.
- Emits: unchanged (`self._socket_client.emit_ai_response`). Chat is not in
  `CANCELLABLE_RUN_EVENTS`.
- Model calls: only the optional fallback, through `gemini_client.generate`
  with `task="draft_citation_extract"`; works under `GATE0_ENFORCE=true`;
  `is_generation_error()` checked; a block is final.
- Paid calls metered: Vertex already records `record_search_queries(1)` at
  its single call site (fact 6); the fallback model call is `@meter_usage`.
  Both land on the turn's workspace and appear in the same `ai_response`
  `metadata`. Indian Kanoon scraping is unbilled.
- Purge: no workspace-keyed cache is added. The citation cache holds public
  data keyed by citation (§9); the items live in the `drafting_session`
  record, which `delete_workspace` already erases.
- Ingestion/deletion path: n/a.
- `mutations_allowed`: n/a; no chat-driven write is added. Viewers lose
  `applyInstruction` through the existing `strip_apply_instructions`.
- Logging: §10. No payloads, draft text, names or URLs.

## Risks and rollback
- **False `not_found` (high severity on a real judgment)**: the worst outcome,
  it teaches lawyers to ignore the check. Mitigations: `not_found` only from
  sources that answered; structured matching across renderings; quoted search;
  a labelled check on real public citations before enabling (manual AC).
- **Indian Kanoon blocks or throttles the service (R-20)**: limiter, backoff,
  cache; falls back to Vertex; worst case all `could_not_check`. Scraping is
  subject to Indian Kanoon's terms (open question on its paid API).
- **Latency**: bounded by 20 s, hidden behind the AI layer when it runs.
- **Cost**: at most one Vertex query per uncached citation (≤15 per draft);
  the optional model call is off by default.
- **Noise from superseded-code items** in drafts about pre-2024 facts: medium
  severity and an instruction that asks the lawyer first.
- **Rollback:** `DRAFT_CITATION_CHECK_ENABLED=false` (default) removes every
  citation-check item and all outbound traffic from the draft path;
  `DRAFT_CITATION_MODEL_EXTRACT_ENABLED=false` (default) removes the model
  call. No payload shape changed, so rollback needs no backend/frontend change.

## Test plan
- `tests/test_draft_citation_check.py` (**new**, fictional data only, HTTP
  functions monkeypatched; saved fictional Indian Kanoon-shaped HTML in
  `tests/fixtures/kanoon/`):
  - extraction per reporter form, with dots and emphasis, in a URL /
    placeholder / `<check total>` (ignored), case name found and absent,
    de-duplication, the 15 cap, unrecognised reporters counted;
  - section extraction: each form, multi-section lists, act abbreviations,
    no act (skipped), `Order 39 Rule 1` not a section;
  - `citation_matches` across renderings; `name_matches` with stop-words,
    "State of …", reversed party order;
  - verification table of §4 (each row), including "source failed" never
    giving `not_found`, Vertex unconfigured, Vertex rows off-site ignored;
  - cache: hit skips HTTP; `could_not_check` not cached; TTLs; shared
    in-flight future; name re-compared per draft;
  - limiter: spacing and concurrency (fake clock), 429 backoff → Vertex,
    deadline → `rate_limited`;
  - timeout keeps finished lookups cached; `CancelledError` propagates;
  - sections: each row of §6 against the real register/index files;
  - items: severities, titles, instructions, cap and fold-in, no
    `applyInstruction` on the grouped unchecked item;
  - model fallback: off by default; when on, non-verbatim or unparseable
    strings dropped, error/blocked/timeout → regex results only, one call
    with `task="draft_citation_extract"`;
  - queries sent contain the citation and never the case name.
- `tests/test_draft_review.py`: check runs alongside the AI layer (both
  started before either finishes); flag off → no HTTP; non-English skipped;
  items merged and scored; `status` unchanged by the check.
- `tests/offline/verify_draft_revise_from_base.py`, new groups:
  `citations` (delivered draft carries citation items, validates against
  `AIResponsePayload`), `citations_view` (no `applyInstruction`),
  `citations_disconnect` (buffered in `_pending_ai_responses`),
  `citations_stop` (stop does not cancel the turn).
- `tests/offline/verify_logging.py` must pass.
- `make lint`, `make test`. **`make e2e` is required** before deploy (a human
  runs it); it does not drive drafting, so the manual drafting check and the
  labelled live check (AC) are also required.

## Implementation tasks
1. Config flags + `env.example`.
2. Status-returning search/fetch variants in `case_law_finder.py` and
   `vertex_ai_search.py` (wrappers unchanged); move `citation_in_text`; tests.
3. Extraction and parsing (pure) + tests.
4. Section check + items + tests.
5. Judgment verification: matching, cache, limiter, timeout + tests.
6. Hook in `review_draft` (gather with the AI layer) + tests; offline groups.
7. SIM-234 anchor wiring (whichever ticket lands second).
8. Optional model fallback (prompt, metered call) + tests. Droppable without
   affecting 1–7.
9. Docs, CHANGELOG (widened `citation` meaning called out).

## Open questions
- **Product — name-only citations:** a case cited by name with no reporter
  citation is not checked (names are not sent out). Acceptable, or should
  such references get a low "add a citation" item?
- **Product — severities:** ticket names high for `not_found`/`invalid`.
  Is `name_mismatch` medium right? Should `could_not_check` produce an item at
  all (it lowers the score for an infrastructure problem)?
- **Product — `status`:** should a timed-out citation check make the review
  `partial`, or keep `partial` meaning "AI layer did not run" only?
- **Product — non-English drafts:** skip (as designed) or run on Latin-script
  citations?
- **Tech lead / security — R-20 and Indian Kanoon terms:** is scraping
  acceptable at this volume, or should the check use Indian Kanoon's paid API
  if the company holds access? Should one limiter cover the panels too (a
  behaviour change for Case Laws/Applicable Laws, separate ticket)?
- **Tech lead — defaults:** 20 s, 1 req/s, concurrency 2, 15 citations per
  draft cover about 6 uncached citations on a first draft. Acceptable?
- **Tech lead — cache:** accept a process-wide public-citation cache outside
  the workspace purge (§9)?
- **Case Laws — `citationVerified`:** adopt the structured matcher there too
  (fact 2)? Separate ticket.
- **SIM-234 owner:** accept the anchor rule change in §8?
- **Backend:** does `draft-review.util.ts` constrain severity per category?
- **Follow-up:** remove URLs and titles from the existing Indian Kanoon and
  Vertex log lines (fact 7).

## Decisions
- Reuse the `citation` category; no schema or contract shape change.
- Only citation strings leave the service.
- `not_found` only from sources that answered.
- Run alongside the AI layer with a lower bound, not after it.
- Model extraction optional, default off, verbatim-only.

### Open questions: defaults taken at implementation (product owner said proceed, 2026-12-03)
- **Name-only citations:** not checked and no item (names are never sent out).
- **Severities:** `not_found` and `invalid` high; `name_mismatch`, `repealed`
  and `superseded` medium; `could_not_check` produces one grouped **low**
  item without `applyInstruction` (it lowers the score by 3).
- **`status`:** unchanged meaning; a timed-out citation check does not make
  the review `partial`.
- **Non-English drafts:** skipped (`skipped=language`).
- **R-20 / Indian Kanoon terms:** scraping, behind the limiter, as designed.
  The limiter covers this check only; Case Laws and Applicable Laws are
  unchanged (separate ticket if wanted).
- **Defaults:** 20 s, 1 request/s, concurrency 2, 15 judgments per draft,
  8 items.
- **Cache:** process-wide, in memory, unpersisted, TTL-bounded, public
  citation data only, outside the workspace purge (§9).
- **Case Laws `citationVerified`:** not changed; `_citation_in_text` is now an
  alias of the moved `citation_in_text`.
- **SIM-234 anchor rule (§8):** applied here (this ticket landed second): in
  `review_draft`, a check item that already carries an internal `anchor`
  keeps it; the category anchor only fills items without one. No existing
  input changes behaviour (before SIM-238 no check item carried an anchor).
- **Backend sanitiser:** unknown from this repo; listed as a backend task in
  the contract.
- **Follow-up (fact 7):** the pre-existing URL/title log lines are not touched.

### Deviations from the design, as implemented
1. **Status codes.** The search and fetch need the HTTP status to start the
   429/503 back-off, so `case_law_finder` also has
   `search_indiankanoon_with_status` / `fetch_judgment_text_with_status`
   (`(result, answered, http_status)`); the designed `*_checked` functions
   return `(result, answered)` over them, and the old functions are thin
   wrappers with unchanged results and log lines. Vertex gains
   `is_configured()` to tell "unconfigured" (may conclude `not_found` from
   Indian Kanoon alone) from "configured but failed" (`could_not_check`).
2. **`citation_in_text` is moved but not used as a rendering.** It joins
   tokens with `\W*` and has no end boundary, so `(2031) 4 SCC 99` matches a
   page carrying `(2031) 4 SCC 999`: a false `verified`. `citation_matches`
   uses its own field renderings with boundaries (and leading zeros allowed
   in numbers); the Indian Kanoon order `year AIR page` for SC is one of them.
3. **Back-off path.** An Indian Kanoon failure on a lookup ends it
   `could_not_check` without Vertex (§4.3). During the back-off, lookups go
   to Vertex only; Vertex rows are Indian Kanoon pages that cannot be fetched
   then, so the row's title and snippet are matched instead, and a lookup
   Vertex cannot confirm is `could_not_check` (`rate_limited`), never
   `not_found`.
4. **Timeout mechanics.** One task per citation, awaited with
   `asyncio.wait(..., timeout=remaining)`; unfinished ones are cancelled and
   awaited, so a finished lookup keeps its status and its cache entry. Shared
   in-flight lookups are a future the first caller completes; a waiter gets
   `could_not_check` if the owner is cancelled.
5. **Anchors on every citation item.** The folded and the grouped items
   anchor on their first citation; an over-long span carries an empty anchor
   (popped, so the item falls back to the first paragraph). SIM-234 places a
   quote or marker anchor on the whole run(s) holding it without splitting
   runs, so the comment covers the citation's run, not only its characters.
6. **Model fallback parsing.** `parse_citation` also accepts a citation with
   its spaces missing (`(2031)4SCC999`): otherwise the verbatim-only model
   pass could never add a citation the patterns missed.
7. **"Answered" search page.** An HTTP 200 search page with no parsable
   result row counts as answered and empty. If Indian Kanoon changes its
   markup this would turn into `not_found`; AC-50 (live labelled check)
   must pass before the flag is enabled, and is the guard.
8. **`review_draft` concurrency.** The AI layer is wrapped so it never
   raises (its existing WARNING kept), so the `gather` never leaves the
   citation check running on its own.
