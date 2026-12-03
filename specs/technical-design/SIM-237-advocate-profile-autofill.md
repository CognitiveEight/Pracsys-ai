# SIM-237: Drafting Assistant — fill the advocates on record from the firm's advocate directory — technical design

- **Requirements:** `specs/requirements/SIM-237-advocate-profile-autofill.md`
- **Status:** approved (product owner, 2026-12-03). Reworked 2026-12-03 after
  the product correction: the advocates on record, not the asker. Open
  questions take the recommended option (see Decisions).
- **Approver:** tech lead
- **Risk:** needs-human-review.
  - It adds three inbound socket fields and one outbound socket field.
  - It puts advocates' personal data into drafts.
  - It adds a chat-driven write to the case (the advocate pick). That write is
    gated on `mutations_allowed`.

## Summary
On every `DRAFTING_ASSISTANT` message, the backend sends:
- the case's **advocates on record** (`advocatesOnRecord`), ordered and
  resolved from the firm's directory;
- while the case has no list, the **directory** itself (`advocateDirectory`);
- the asker's own linked entry (`assistingAdvocate`), when it exists.

The AI service holds these for the turn only, in a turn-local `ContextVar`.
A new pure module, `app/processing/advocate_fill.py`:
- classifies placeholder labels with a fixed table;
- fills them in the final Markdown, and in the Word file's headers and
  footers;
- masks the values in every later prompt that carries draft text.

When the case has no list, the kickoff asks one question, "Which advocate(s)
should appear on this draft?", and maps the answer to directory ids **in
code**. It uses the pick for this draft session. When the asker may edit the
case, it returns the ids in the new `ai_response.advocatesOnRecordSelected`,
so the backend can save the list on the case.

There is no model call and no fallback to the asker's own details. The asker
only fills an explicit junior, "through" or "assisted by" slot.

## Facts found in the code
1. **The "docxtpl fill prompt" is dead code.** `build_docxtpl_fill_prompt`,
   `DOCXTPL_FILL_INSTRUCTION` and `build_template_annotation_prompt`
   (`app/prompts/drafting.py`) have no caller. Placeholders reach the lawyer
   from the Markdown render (`build_draft_render_prompt` →
   `_render_and_attach`). The export routes in `_render_draft_docx` take their
   body content from that Markdown:
   - `template_fill` (`_template_map_fill`);
   - `llm_diff` (`_extract_template_diff`);
   - `heuristic_fill` (`_fallback_heuristic_fill` →
     `_extract_template_placeholder_values` → `build_template_fill_prompt` →
     `fill_template`);
   - `skeleton_clone`;
   - `defaults`.

   `llm_diff` and `template_fill` leave template header and footer text
   alone.
2. **The kickoff asks for advocate details today.**
   `CANONICAL_VARIABLE_NAME_REFERENCE` steers the profiler to "Advocate Name"
   and "Enrollment Number" variables. `_handle_kickoff` asks for every
   uncovered registry variable (`_ensure_registry_coverage`).
3. **The backend has no advocate data and no firm.**
   - **User fields.** `User` (`pracsys-be/src/users/schemas/users.schema.ts`)
     has `name`, `organization` (free text), `email` (encrypted) and
     `avatar`. `UpdateProfileDto` (`PUT /users/me`) takes `name`,
     `organization` and `avatar`.
   - **No firm.** There is no firm, chamber or organisation collection and no
     membership. `ssoTenantId` exists for Microsoft accounts only.
   - **No firm-admin role.** `UserRole` is `USER` / `PLATFORM_ADMIN`, and
     only `USER` is assignable.
   - **Case fields.** The workspace (`workspace.schema.ts`) carries `userId`
     (owner), `participants` and case fields, and nothing about advocates.
4. **`askedBy` is always sent, including for the owner.**
   `ChatService.sendMessage` passes `{ userId: <sender>, name }`
   unconditionally. The `ai-service.service.ts` doc comment ("Absent when
   nobody but the owner…") is stale. A platform admin acting in an owner's
   thread is the sender.
5. **No PII redaction to work around.** `scan_text`
   (`app/processing/pii_detector.py`) runs on evidence ingestion, knowledge
   base text and party details, not on drafting prompts or output. Its seven
   masked types do not include names, mobiles, emails, addresses or enrolment
   numbers. Nothing redacts the filled values, and `pii_detector.py` is not
   changed.
6. **Draft text re-enters prompts** through:
   - `last_draft_markdown` (render `previous_draft_markdown`, and the SIM-219
     revision base);
   - backend-replayed `conversation_history`;
   - the router's `last_draft_preview`;
   - `_handle_translate_draft`;
   - the in-render re-translation;
   - the SIM-230 review model layer;
   - `_generate_drafting_chips`.

   Hence the masking (§7).
7. **`_restore_regressed_values` already restores re-blanked lines** from the
   previous draft, so the fill must run before it (§6).
8. **Where drafts are stored.** A filled draft lives where every draft does:
   - the `drafting_session` state record (Qdrant state cache, not evidence);
   - `drafts/<workspaceId>/` in GCS;
   - the backend version;
   - `_pending_ai_responses` while undelivered.

   The purge reaches all of these.
9. **Open questions are `{id, label, classification}`**
   (`_normalize_open_questions`). They have no options field, so the
   directory names go in the label. `_dedup_kickoff_questions` may call a
   model, so the advocate question is added **after** it (§5).

## Affected code
| File | Change |
|---|---|
| `app/processing/advocate_fill.py` | **new**, pure, never logs values:<br>- `AdvocateEntry` dataclass (`advocate_id`, `name`, `enrolment`, `bar_council_state`, `designation`, `mobile`, `email`, `chamber_address`) and `AdvocateContext` (`on_record`, `directory`, `assisting`);<br>- `context_from_request(request_fields) -> Optional[AdvocateContext]`, which validates and caps;<br>- `classify_label(label) -> Optional[SlotRef]` (§3);<br>- `resolve_slot(slot, ctx) -> Optional[str]`;<br>- `fill_markdown(markdown, ctx) -> (str, FillStats)`;<br>- `docx_values(hits, ctx)`;<br>- `mask(text, ctx)` and `unmask(text, ctx)`;<br>- `covered_variable_keys(variables, ctx)`;<br>- `is_advocate_question(q)`;<br>- `advocate_question(directory) -> {id, label, classification}`;<br>- `parse_advocate_answer(text, directory) -> (ids, status)`;<br>- constants `ADVOCATE_QUESTION_ID = "advocates_on_record"`, `MAX_ON_RECORD = 10`, `MAX_DIRECTORY = 50`, `PROFILE_TOKEN_RE` |
| `app/socket/schemas.py` | **new** `AdvocatePayload` (`advocateId?`, `name?`, `enrolmentNumber?`, `barCouncilState?`, `designation?`, `mobile?`, `email?`, `chamberAddress?`; all `Optional[str]`, `extra="ignore"`). **new** optional `UserMessageRequestPayload.advocatesOnRecord: List[AdvocatePayload]`, `advocateDirectory: List[AdvocatePayload]` and `assistingAdvocate: Optional[AdvocatePayload]` (camel and snake aliases). **new** optional `AIResponsePayload.advocatesOnRecordSelected: Optional[List[str]]` |
| `app/socket/handlers/chat.py` | `_handle_drafting_assistant_message`: copy the three fields into `request_fields` (never into `case_context` or a log), and pass `mutations_allowed` into `request_fields["mutationsAllowed"]`. Put `turn["advocatesOnRecordSelected"]` on `ai_response_payload` only when it is present and `mutations_allowed` is true. Pass the turn's mask to `_generate_drafting_chips` |
| `app/langgraph/drafting_agent.py` | **new** `_TURN_ADVOCATES` `ContextVar`, set and reset in `handle_turn` with `_TURN_REVISION_BASE`. **new** session keys `advocates_on_record_selection` (directory ids) and `advocates_question_asked` (bool). `_handle_turn`: mask the history and the lawyer message for prompts, and map the advocate answer before `_map_answers_to_questions` (§5). `_handle_kickoff`: add the advocate question and drop covered advocate variables (§5). `_render_and_attach`: fill points (§6), and masking of render and re-translation inputs. `_export_draft_docx`: docx pass (§8). `_handle_translate_draft` and `_llm_route_turn`: mask and unmask. Return `advocatesOnRecordSelected` from `_handle_turn` on the turn a pick is mapped |
| `app/langgraph/draft_review.py` | `review_draft` / `deterministic_findings`: **new** `profile_filled_keys: Optional[Set[str]] = None`. `review_draft` / `ai_review`: **new** `mask: Optional[Callable[[str], str]] = None`, applied before `build_draft_review_prompt`; review text and any SIM-234 `anchor` are unmasked |
| `app/socket/handlers/suggestion_chips.py` | `_generate_drafting_chips`: **new** optional `mask`, applied to `draft_preview` |
| `app/prompts/drafting.py` | **new** `ADVOCATE_SLOT_LABELS_INSTRUCTION` in `build_draft_render_prompt` (labels only, no values); **new** `PROFILE_TOKEN_INSTRUCTION`, added to the render, translate and review prompts only when a token is present |
| `app/core/config.py` | **new** `advocate_profile_fill_enabled: bool = True` |
| `env.example` | `ADVOCATE_PROFILE_FILL_ENABLED`, commented |
| `tests/test_advocate_fill.py` | **new** |
| `tests/offline/verify_draft_revise_from_base.py` | new groups |
| docs | `docs/contracts/backend-ai-socket-events.md`, `docs/socket-events.md`, `docs/features/drafting-and-templates.md`, `CHANGELOG.md` |

## Event and payload changes
| Where | Change | Additive? |
|---|---|---|
| `user_message_request.advocatesOnRecord` | **new**, optional, `DRAFTING_ASSISTANT` only. An ordered list (at most 10) of `{advocateId, name?, enrolmentNumber?, barCouncilState?, designation?, mobile?, email?, chamberAddress?}`, resolved by the backend from the directory. Entry 1 is the main lawyer. The same list goes to everyone on the case. Absent or empty means the case has no list | Additive. It replaces the earlier draft's `advocateProfile`, which was never shipped |
| `user_message_request.advocateDirectory` | **new**, optional. The same entry shape (at most 50). Sent **only** when `advocatesOnRecord` is absent or empty: the directory of the case **owner's** firm, used to offer and resolve names | Additive |
| `user_message_request.assistingAdvocate` | **new**, optional. One entry: the **sender's** own linked directory entry. Fills junior slots only | Additive |
| `ai_response.advocatesOnRecordSelected` | **new**, optional. A list of `advocateId` strings, in the order the lawyer gave. Present only on the turn a chat pick was mapped and only when `mutations_allowed`. The backend saves it as the case list **only if the case still has none** (never an overwrite) | Additive. The backend must persist it; the frontend need not render it |
| `ai_response.openQuestions` | May contain one entry with `id = "advocates_on_record"` | Content only |
| `ai_response.draftDocument` / `draftReview` | Filled values; fewer placeholder items | Content change |

**Validation (`context_from_request`):**
- Strip each value and collapse whitespace. A chamber address with newlines is
  joined with ", ".
- Drop any value that is empty, contains `<`, `>`, `{{` or `}}`, or is over
  its cap. The caps are: name 120, enrolment 60, state 60, designation 60,
  mobile 25, email 254, address 400.
- Drop entries with no `advocateId`, except `assistingAdvocate`, which needs
  none.
- Drop duplicate ids and keep the caps.
- It never raises. Bad input means no context.

The schema uses `extra="ignore"`.

## Design

### 1. Data flow (one drafting turn)
```
backend → advocatesOnRecord | advocateDirectory (only if no list) | assistingAdvocate
chat.py → request_fields (no log, no case_context) + mutationsAllowed
handle_turn: _TURN_ADVOCATES.set(context_from_request(...))      reset in finally
  on_record := payload list, else session selection resolved against the directory
  ├ kickoff: no list + directory → one advocate question (§5)
  ├ answer turn: parse in code → session selection → advocatesOnRecordSelected
  ├ prompts with draft text → mask() / model output → unmask()   (§7)
  ├ _render_and_attach: fill_markdown() (§6) → review(filled md, mask, filled keys)
  └ _export_draft_docx: docx pass (§8) → upload
```
**Which list is used, in order:**
1. A non-empty `advocatesOnRecord`.
2. Otherwise the session's `advocates_on_record_selection`, resolved against
   this turn's `advocateDirectory`. Ids missing from the directory are
   skipped and the order is kept.
3. Otherwise none, and advocate slots stay placeholders.

There is **never a fallback to `assistingAdvocate`**. With the flag off, or no
fields, every helper is the identity.

### 2. Slots
A **slot** is `(who, field)`:
- `who` is `onrecord[k]` (1-based), `senior`, `aor` or `junior`;
- `field` is `name`, `enrolment`, `bar_council`, `designation`, `mobile`,
  `email`, `chamber_address` or `block`.

| `who` | Resolved to |
|---|---|
| `onrecord[k]` | entry k of the list used (§1) |
| `senior` | the first entry on the list whose normalised designation is Senior Advocate (`senior advocate`, `sr advocate`, `sr adv`) |
| `aor` | the first entry whose designation is Advocate-on-Record (`advocate on record`, `aor`) |
| `junior` | `assistingAdvocate`, only when it exists |

A slot whose entry or field is absent is **not filled**, and SIM-230 flags it.

### 3. Matching table (`classify_label`)
**Normalisation:**
- lower-case;
- `enrollment` → `enrolment`; `e-mail` → `email`; `sr.` → `sr`;
- `'s` dropped;
- each non-alphanumeric run becomes one space.

**Number:** a trailing `(?:no\.?|#|-|_)?\s*(\d{1,2})$` is removed as `n`. A bare
"Enrolment No." is not a number.

**Exclusion (first; any hit means no match).** The label contains any of:
- client, petitioner, respondent, complainant, accused, applicant, appellant,
  plaintiff, defendant, deponent, witness;
- party, parties, opposite, opponent, other side, sender, recipient,
  addressee, noticee;
- amicus, prosecutor, government, state counsel, notary, oath commissioner;
- authorised, authorized, signatory, company, director, firm.

"Senior" is **no longer** excluded. It selects the `senior` slot.

**Who:**
| Label contains | `who` |
|---|---|
| `junior`, `assisted by`, or begins with `through` (with a qualifier or `name`) | `junior` |
| `senior advocate`, `senior counsel`, `sr advocate`, `sr counsel` | `senior` |
| `advocate on record`, `aor` | `aor` |
| `co counsel` / `cocounsel` / `associate advocate` | `onrecord[n+1]` (`n` defaults to 1, so "Co-counsel Name" is entry 2) |
| other qualifier (`advocate`, `adv`, `counsel`, `lawyer`, `pleader`), or a field word that needs no qualifier | `onrecord[n]` (`n` defaults to 1) |

**Field:**
| Field | Matches when | Matches | Does not match |
|---|---|---|---|
| `enrolment` | `enrolment`; or `bar council` + `no`/`number`/`registration`; or qualifier + `roll no` | Enrolment No., Enrolment No. 2, Bar Council Registration No. | Client Enrolment No. |
| `bar_council` | `bar council` without a number word | Bar Council, State Bar Council | (excluded labels) |
| `designation` | qualifier + `designation` | Advocate Designation | Designation (no qualifier) |
| `mobile` | qualifier + `mobile`/`mob`/`phone`/`contact no`/`tel`/`cell` | Advocate Mobile, Mobile No. of Counsel 2 | Mobile No., Phone Number |
| `email` | qualifier + `email`/`mail id` | Advocate Email | Email |
| `chamber_address` | `chamber`, or qualifier + `address`/`office address` | Chamber Address, Advocate Office Address | Address |
| `block` | qualifier + `details`/`signature block`/`particulars` | Advocate Details, Advocate Signature Block | Signature of Advocate (wet-ink line, never filled) |
| `name` | a qualifier or `who` word present, no other field word, rest ⊆ {name, of, the, full} | Advocate Name 1, Name of Counsel, Senior Advocate, Through, Assisted by, Junior Counsel Name | Advocate for Petitioner (excluded) |

**Numbering summary:**
- `<Advocate Name>` and `<Advocate Name 1>` are on record 1 (the main
  lawyer);
- `<Advocate Name 2>` and `<Co-counsel Name>` are on record 2;
- `<Co-counsel Name 2>` and `<Advocate Name 3>` are on record 3;
- `<Enrolment No. 2>` is on record 2's enrolment.

### 4. The composite block
`block` is filled only when the placeholder is the whole Markdown line. Its
lines, one per present field, are:
1. name;
2. designation;
3. `Enrolment No.: … (Bar Council of <state>)`;
4. chamber address;
5. `Mobile: …`;
6. `Email: …`.

The lines are joined with Markdown hard breaks. A block is never filled inline
or in the docx pass.

### 5. Ask once: "Which advocate(s) should appear on this draft?"
**Kickoff (`_handle_kickoff`).**
- **Conditions.** The flag is on, the list used (§1) is empty, the directory
  is not empty, `advocates_question_asked` is false, and either:
  - the template's `interactive_variables` contain a slot classified as
    `onrecord`, `senior` or `aor`; or
  - the draft has no template (blank or suggested), because the render may
    add an advocate block.
- **Placement.** The question is appended **after** `_ensure_registry_coverage`
  and `_dedup_kickoff_questions`, so the names never reach the dedup model.
- **Shape.** `advocate_question(directory)` builds `{id: "advocates_on_record",
  label, classification: "Critical"}`. The label is the question followed by
  numbered lines `N. <name> — <designation>`, in directory order.
- **Message.** One fixed sentence is appended in code to the kickoff
  `message`, pointing to the question. The kickoff model never sees the
  names.
- **Replaces per-variable questions.** Every open question and registry
  variable classified as an `onrecord`, `senior` or `aor` slot is dropped,
  and the one question replaces them. Junior variables are dropped only when
  `assistingAdvocate` has the field.
- Set `advocates_question_asked = True`.

**Answer turn (`_handle_turn`, gathering branch).** This runs before
`_map_answers_to_questions`:
- **Parsing.** When the advocate question is open,
  `parse_advocate_answer(user_message, directory)` runs. It is deterministic:
  - numbers ("1", "1 and 3", "1, 3") index the offered list;
  - otherwise a normalised directory name, or a unique surname, that occurs
    in the message;
  - the order is as written.
- **Outcomes:**
  - `ok`: save the ids to `advocates_on_record_selection` and return
    `advocatesOnRecordSelected`. The chat handler emits it only when
    `mutations_allowed`.
  - `skip` ("skip", "none", "later", "not now"), or `unclear`: no ids are
    stored. The question is closed and **not asked again in this session**.
    Slots stay placeholders, and one fixed sentence in the reply says so.
- **Removed from the mapper.** The advocate question is taken out of the
  `open_qs` passed to `_map_answers_to_questions`. The message reaching that
  mapper is masked (§7), so directory names never reach it.

**Later sessions.** Once the backend has saved the pick, it sends
`advocatesOnRecord`, and no question is asked. If the backend did not save it
(a `view` asker, or the save failed), a new drafting session asks again. It
asks at most once per session.

**Never a fallback.** A skipped question does not use `assistingAdvocate`
for advocate slots.

### 6. Markdown fill (`fill_markdown`) and where it runs
**What is replaced:**
- `PLACEHOLDER_RE` `<Label>` matches passing `is_placeholder`, excluding
  `<check total…>`;
- `[Label]` and `{{label}}` tokens;
- labelled blanks `Label: ____`, with the label being the preceding at most
  40 chars, as in `_label_for_blank`;
- profile tokens (§7).

Fenced code and unlabelled blanks are left alone.

**Where it runs in `_render_and_attach`:**
1. After the first `normalize_if_enabled`, **before**
   `_restore_regressed_values` (fact 7).
2. Again after `_check_totals`. The pass is idempotent.

Everything downstream sees filled text: the review, `_residual_placeholders`,
`placeholderCount`, the export and `last_draft_markdown`.

**Never replaced.** Only placeholders are filled. Text already in the draft,
whether typed by the lawyer or kept from an earlier version, is never
replaced. A directory or list change does not rewrite earlier versions.

**Tracked revisions (SIM-220).** The base Markdown and the revision are both
filled, so a newly filled slot shows as a tracked insertion. There is no docx
pass on this route.

### 7. Masking
- **Token per value:**
  - `{{onrecord1.name}}` … `{{onrecordK.<field>}}`;
  - `{{dir7.<field>}}` for directory entries not on the list;
  - `{{junior.<field>}}`.
- **`mask(text, ctx)`** replaces every exact occurrence of a value of at
  least 4 chars, longest first. The email is matched case-insensitively. The
  mobile is matched on digits, allowing spaces, hyphens and `+91`.
- **`unmask`** restores each token. A token the model dropped or altered is
  not invented.
- **Prompt line.** `PROFILE_TOKEN_INSTRUCTION` is added only when a token is
  present: "Tokens like `{{onrecord1.name}}` stand for advocates' details.
  Copy them exactly. Never expand, translate or remove them."
- **Sites:**
  - render: `previous_draft_markdown`, revision base, `gathered_facts_json`
    values, `lawyer_instructions`;
  - re-translation;
  - `_handle_translate_draft`;
  - router: `last_draft_preview`, history;
  - kickoff and gathering: history, lawyer message;
  - `_map_answers_to_questions` (the message);
  - SIM-230 review model layer;
  - drafting chips.
- **Stored state is never masked.** Model output that is about to be stored
  (for example a mapped answer going into `gathered_facts`) is unmasked first.
- **Residual exposure (not covered).** These carry no advocate fields, so
  their text is not masked:
  - `draft_compare_request` (SIM-229);
  - `draft_file_build_request` (SIM-216);
  - non-drafting chats;
  - a value no longer in the turn's fields, such as an earlier list.

  That text reaches the model as ordinary draft text, as today.

### 8. Word file pass
- **Where.** In `_export_draft_docx`, after `_apply_chosen_format` and before
  upload. When SIM-234's `finalize_docx` hook lands, this pass runs before it.
- **When.** Only when the flag is on, a context exists and the route is not
  `defaults`:
  `extract_placeholders` → `docx_values` (§3, never `block`) → `fill_template`,
  in `asyncio.to_thread`.
- **Failure.** `CancelledError` is re-raised. Any other failure keeps the
  bytes and logs one count-only warning.
- **Not on SIM-220 tracked revisions.**

### 9. Shared cases
- **The list belongs to the case.** Every asker gets the same
  `advocatesOnRecord`, and the AI never keys it by `askedBy`. The earlier
  dependency on the asker is gone for every advocate slot.
- **One per-asker input remains:** `assistingAdvocate` (junior slots). It
  is the **sender's** own entry, so a collaborator's junior slot shows that
  collaborator.
- **`view` collaborator.** Asked like anyone else. Their pick fills their own
  drafting session, but `advocatesOnRecordSelected` is **not emitted**, so it
  is never saved to the case (`mutations_allowed`). The reply sentence says
  the pick applies to this draft only.
- **Platform admin acting.** Gets the case list. Their own entry only reaches
  junior slots.
- **Directory source.** The directory offered is the case **owner's** firm,
  not the asker's, because the advocates belong to the case's firm.

### 10. Logging
One INFO line per turn that delivers a draft or asks the advocate question:

`advocate_fill enabled={} on_record={} directory={} assisting={} asked={} selected={} filled={} tokens_restored={} docx_filled={} excluded={} unmatched_advocate={} masked={} ms={}`

- `selected` is `none|ok|skip|unclear|view`.
- The line holds counts and codes only: no names, ids, labels or values.
- `request_fields` is never logged.

## Checklist against CLAUDE.md
- **Role gate:** n/a. Matching reads labels and designations, never the
  workspace role. No role literal.
- **Long-running work:** none. The fill and parse are pure and run in
  milliseconds. The docx pass runs in `asyncio.to_thread` inside the existing
  export. No detached task and no new cache. Reconnect: the undelivered
  `ai_response`, including `advocatesOnRecordSelected`, is buffered whole in
  `_pending_ai_responses`.
- **Loaders / `CancelledError`:** no loader is armed. The docx pass re-raises
  `CancelledError` first.
- **Emits:** unchanged (`self._socket_client.emit_ai_response`). Chat is not
  in `CANCELLABLE_RUN_EVENTS`.
- **Model calls:** none added. Existing drafting calls keep their route keys,
  `is_generation_error()` handling and gate0 path. Only their inputs are
  masked. The advocate question bypasses the dedup and mapper models.
- **Paid calls metered:** n/a.
- **Purge:** the context is turn-local (reset in `finally`). The new session
  keys `advocates_on_record_selection` (ids only) and
  `advocates_question_asked` live in the `drafting_session` record, which the
  workspace purge already deletes. Filled values exist only in the draft
  (fact 8).
- **Ingestion/deletion:** n/a. Nothing is chunked, embedded or written to the
  evidence, tables or trust collections.
- **`mutations_allowed`:** the pick is saved to the case only through
  `advocatesOnRecordSelected`, emitted only when `mutations_allowed` (§9).
- **Logging:** §10. `tests/offline/verify_logging.py` must pass.

## Risks and rollback
- **Wrong person in a slot.**
  - *Advocate details in a party field.* Mitigated by the exclusion list
    first and qualifiers for generic fields.
  - *Junior in a main slot.* Mitigated because `assistingAdvocate` reaches
    only `junior` slots and is never a fallback.
  - *Wrong advocate.* Mitigated by deterministic numbering against the
    case's ordered list.
  - *Release gate:* manual AC-M2.
- **Stale or edited list.** A directory or list change affects new
  placeholders only, and old versions keep their values (recommended,
  Decision).
- **Unclear pick.** The question is not repeated in the session. Slots stay
  placeholders and are flagged, which is safe.
- **Pick saved by mistake.** The backend saves only when the case has no list
  and never overwrites one. The lawyer can edit the list in case settings.
- **Directory exposure.** Up to 50 entries ride on drafting messages only
  while a case has no list. They are firm contact data, never logged, and
  masked in prompts.
- **Cross-firm collaborators.** A collaborator from another firm sees the
  owner's firm's directory names in the question. Open question (§9).
- **Backend not live.** The fields are absent, so there is no question and
  no fill, which is today's behaviour.
- **Rollback.** `ADVOCATE_PROFILE_FILL_ENABLED=false` makes every helper the
  identity: no question, no fill, no masking and no
  `advocatesOnRecordSelected`. All fields are additive.

## Test plan
- **`tests/test_advocate_fill.py` (new; fictional data only; no network,
  model or GCS):**
  - the `classify_label` table:
    - every match and non-match row in §3;
    - exclusions; senior, AOR and junior;
    - numbering, including co-counsel = n+1;
  - `context_from_request` validation and caps, and no fallback to the asker;
  - `fill_markdown`:
    - all forms; block on its own line only;
    - a missing entry or field stays a placeholder;
    - existing text untouched; idempotent;
  - `mask`/`unmask` round trip;
  - `parse_advocate_answer`: numbers, names, unique surname, ambiguous
    surname (unclear), skip words, order kept;
  - kickoff: the question is added after dedup, with names never in any
    prompt; per-variable advocate questions dropped; asked once per session;
    no question when a list exists or the directory is empty;
  - answer turn:
    - the session selection is stored;
    - `advocatesOnRecordSelected` is returned;
    - the mapper prompt has no names;
  - the list-precedence rules in §1;
  - `_render_and_attach`:
    - fill before restore;
    - the review gets filled text, `mask` and filled keys;
  - docx pass: header and footer; no block; failure keeps the file;
    `CancelledError` propagates; skipped on tracked revisions;
  - the `ContextVar` is reset;
  - flag off is the identity.
- **`tests/test_draft_review.py`:** `profile_filled_keys` and `mask`.
- **`tests/offline/verify_draft_revise_from_base.py`, new groups:**
  - `advocate_fill`: the delivered draft validates against
    `AIResponsePayload`;
  - `advocate_ask`: question, then answer, then
    `advocatesOnRecordSelected`, then the draft is filled;
  - `advocate_shared`: two askers get the same list, and their junior slots
    differ;
  - `advocate_view`: a view asker's pick fills the draft, and the field is
    not emitted;
  - `advocate_revision`: masked previous draft;
  - `advocate_disconnect`: socket `False` buffers the payload with the field;
  - `advocate_stop`: a mid-turn stop leaves no context;
  - `advocate_purge`.
- `tests/offline/verify_logging.py`.
- **Before deploy:** `make lint`, `make test`, **`make e2e`** (the chat
  handler is touched; a human runs it), plus manual AC-M1 to AC-M4.

## Implementation tasks
1. Config flag and `env.example`.
2. `advocate_fill.py`: context validation and `classify_label`, with tests.
3. `fill_markdown`, `mask`/`unmask`, `docx_values`, `covered_variable_keys`,
   with tests.
4. `advocate_question` and `parse_advocate_answer`, with tests.
5. Schemas (three inbound fields, one outbound field). Chat handler
   pass-through, `mutationsAllowed`, the outbound gate.
6. `_TURN_ADVOCATES`, list precedence, session keys.
7. Kickoff question and the answer turn, with tests.
8. `_render_and_attach` fill points and render and re-translation masking,
   with tests.
9. Masking at the router, translate, history, mapper and chips, with tests.
10. Docx pass, with tests.
11. Review `profile_filled_keys` and `mask`; prompt instructions.
12. Offline suite groups.
13. Contract doc (all four fields; the "save only when no list" rule),
    socket events, drafting page, CHANGELOG. Link the backend and frontend
    tickets.

## Backend and frontend (linked tickets; not edited here)
**Backend (`pracsys-be`).**
- **New firm and chamber entity.** A new `chambers` collection with
  membership (fact 3: none exists). **Recommendation:** an explicit Chamber
  with members, invited by an existing member. Do not key by `organization`
  free text, because anyone typing the same name would join. Do not key by
  `ssoTenantId`, which covers Microsoft accounts only.
- **New `advocate_directory` entries per chamber.**
  - Each entry has the seven fields, a stable `advocateId`, and an optional
    `linkedUserId` (the member whose own entry it is, which gives
    `assistingAdvocate`).
  - Values are encrypted with `FieldEncryptionService`, like `email`.
- **Who maintains it.** **Recommendation:** any member of the chamber may
  add, edit or retire entries, and every change writes an audit row (who,
  when, which entry, never values). Platform admins can also edit.
  - Reason: no firm-admin role exists (`UserRole` is `USER` /
    `PLATFORM_ADMIN`), and juniors do this work in practice.
  - An admin-only model would need a new role first.
  - Retiring an entry keeps it resolvable for cases that list it, until it is
    removed from them.
- **New workspace field `advocatesOnRecord`:** an ordered list of
  `advocateId`. The owner or an `edit` collaborator can set and reorder it in
  case settings. It is saved from `ai_response.advocatesOnRecordSelected`
  only when empty.
- **On each `DRAFTING_ASSISTANT` `sendMessage`:**
  - resolve the case list from the owner's chamber directory (decrypted, in
    order, skipping removed entries) and send it as `advocatesOnRecord`;
  - when it is empty, send the owner's chamber directory (at most 50) as
    `advocateDirectory`;
  - send the **sender's** linked entry as `assistingAdvocate`.
- Never log these values or store them with chat messages.
- Fix the stale `askedBy` doc comment (fact 4).

**Frontend (`pracsys-fe`).**
- A chamber "Advocate directory" screen with add, edit and retire, and the
  seven fields.
- A "Link to my account" action on an entry.
- An "Advocates on record" ordered picker in case settings, read-only for
  `view`.
- The chat path needs no change: the advocate question is an ordinary open
  question.

## Open questions
**The user's earlier answers, recorded with recommendations:**
- **Firm name.** Fill "Law Firm" / "Firm Name" from the existing
  `organization` field? **Recommend yes, as a separate label.** It is a
  follow-up: "firm" stays on the exclusion list for advocate fields. Whose
  `organization` to use (the main advocate's linked user, or the chamber's
  own name once chambers exist) needs a decision.
- **Role-aware "Advocate for the Petitioner".** **Recommend later.** It would
  route matching through the role gate, so it stays excluded for now.
- **Bar Council state and designation.** **Now included** (directory fields;
  `bar_council` and `designation` slots; `senior` and `aor` slots).
- **Refresh on profile or directory edit.** **Recommend no.** Old versions
  keep their values, and only new placeholders are filled.

**New questions:**
- **Product, directory maintenance:** any chamber member (recommended,
  audited) or an admin? An admin-only model needs a new firm-admin role.
- **Product, cross-firm collaborators:** a collaborator from another firm
  sees the owner's firm directory names in the question. Acceptable?
- **Product, blank and suggested drafts:** ask the advocate question on every
  such kickoff when no list exists (current design), or only for court
  filings and notices?
- **Product, `view` collaborators:** their pick fills their own draft but is
  never saved to the case (current design). Alternatively, do not ask them
  at all.
- **Product, junior slot labels:** are "Through", "Assisted by" and "Junior
  Counsel" the right triggers? Is a junior ever numbered?
- **Product, removed directory entries:** when an entry on a case list is
  removed, do later numbers shift up (current design: the backend skips it
  and numbering follows position), or does the slot stay empty?
- **Backend:** does a chamber member's own entry double as their profile, or
  is a separate personal profile still wanted?
- **Tech lead, masking breadth:** accept the residual compare and build
  events unmasked, or carry the fields on those events too?

## Decisions
- The list belongs to the case. Numbering follows it, and entry 1 is the main
  lawyer.
- No fallback to the asker. `assistingAdvocate` fills junior slots only.
- The advocate question is asked once per session. It is built and parsed in
  code, and its names never reach a model.
- A chat pick is saved to the case only via `advocatesOnRecordSelected`, only
  when `mutations_allowed`, and only when the case has no list.
- Deterministic label-table fill. Exclusion beats qualifier. Values are never
  added to `gathered_facts`.
- Turn-local `ContextVar`. The only stored items are directory ids and one
  flag in the drafting session.
- Fill before `_restore_regressed_values` and again after `_check_totals`.
  The docx pass runs before SIM-234's `finalize_docx` and not on tracked
  revisions.
- Only placeholders are filled. Earlier versions are never refreshed.

**Open questions, settled at implementation (2026-12-03, recommended option):**
- Firm name: a later follow-up. "firm" stays on the exclusion list.
- Role-aware "Advocate for the Petitioner": later. Stays excluded.
- Refresh on directory edit: no. Earlier versions keep their values.
- Directory maintenance: any chamber member, audited (backend ticket).
- Cross-firm collaborators: they see the owner's firm directory names in the
  question. Accepted.
- Blank and suggested drafts: ask at every kickoff that has no list (once per
  session).
- `view` collaborators: asked; their pick fills their own draft but is not
  sent as `advocatesOnRecordSelected` and not saved for the session. The
  reply says so.
- Junior labels: "Through", "Assisted by", "Junior Counsel …". A numbered
  junior, senior or AOR label is never filled.
- Removed directory entries: skipped, and later numbers shift up.
- Masking breadth: the residual compare and build events stay unmasked.

**Implementation choices and deviations from the sections above:**
- Masking is wider than §7. The user message and the replayed history are
  masked at the start of the turn. The export-route model prompts (template
  diff, heuristic fill, template map fill) are masked too. The Word-file pass
  also restores any token a model left in the file. If that pass fails, a
  token could remain in the file; the failure is logged (count only).
- Designation and Bar Council state are not masked: they are generic words
  ("Advocate", "Delhi"), and masking them would garble ordinary text. An
  all-caps name is masked with an all-caps token and restored in capitals.
- A mobile number is matched on its digits, with an optional `+91`/`0` and
  any separators between digits. Email is matched case-insensitively.
- Directory entries need a name; on-record entries need only an id. An
  assisting entry needs at least one value.
- Labels must contain only the slot words plus filler, or there is no match
  (stricter than "qualifier present").
- `review_draft` / `ai_review` take `mask` and `unmask` as well as
  `profile_filled_keys`. Unmasked review text is clipped again to the schema
  limits, and an anchor that no longer fits is dropped.
- The schema drops a malformed advocate entry instead of failing the whole
  message.
- The question's `label` holds the question plus the numbered names, one per
  line. The reply text gets a fixed sentence plus the list, built in code.
- A reply that is only a pick or a skip does not go to the answer mapper. A
  skip, or an answer that names no one clearly, closes the question for the
  session with a notice.
- The `advocate_fill` log line is written only when a draft is delivered or
  the question was asked on that turn.
- The turn returns an internal `advocateMask` callable, used to mask the
  drafting-chips prompt; it is never emitted.
- Mapper answers are restored (unmasked) before they are stored in
  `gathered_facts`, so a value the lawyer typed for a non-advocate question is
  kept as typed. Directory values are never added there by the fill.
