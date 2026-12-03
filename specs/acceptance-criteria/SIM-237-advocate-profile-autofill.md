# SIM-237: Drafting Assistant — fill the advocates on record from the firm's advocate directory — acceptance criteria

- **Requirements:** `specs/requirements/SIM-237-advocate-profile-autofill.md`
- **Design:** `specs/technical-design/SIM-237-advocate-profile-autofill.md`

Each criterion maps to exactly one automated check, or is marked **manual**
with the reason. All data is fictional. Unless a row says otherwise:
- **"List"** means a fictional `advocatesOnRecord` of three entries, all
  fields filled: entry 1 is a Senior Advocate, entry 2 an Advocate-on-Record,
  entry 3 an Advocate.
- **"Junior"** means a fictional `assistingAdvocate`.

## Matching and fill

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | every "Matches" example in design §3 | `classify_label` | each maps to the stated `who` and field | `tests/test_advocate_fill.py::test_classify_matches` |
| AC-2 | every "Does not match" example, plus each exclusion word with a qualifier ("Client Advocate Name", "Sender's Advocate", "Advocate for Petitioner", "Authorised Signatory") | `classify_label` | no match | `tests/test_advocate_fill.py::test_classify_exclusions` |
| AC-3 | bare "Email", "Mobile No.", "Address", "Designation", "Signatory", "Signature of Advocate" | `classify_label` | no match | `tests/test_advocate_fill.py::test_generic_fields_need_qualifier` |
| AC-4 | `<Advocate Name>`, `<Advocate Name 1>`, `<Advocate Name 2>`, `<Co-counsel Name>`, `<Co-counsel Name 2>`, `<Advocate Name 3>`, `<Enrolment No. 2>` | `fill_markdown` with the list | they are filled with on record 1, 1, 2, 2, 3 and 3, plus on record 2's enrolment, respectively | `tests/test_advocate_fill.py::test_numbering_follows_list` |
| AC-5 | `<Senior Advocate>`, `<Advocate-on-Record>`, and a list with no Senior Advocate | `fill_markdown` | AOR is filled from entry 2; `<Senior Advocate>` stays | `tests/test_advocate_fill.py::test_designation_slots` |
| AC-6 | `<Advocate Name 4>`, and entry 3 with no mobile | `fill_markdown` | `<Advocate Name 4>` and `<Advocate Mobile 3>` stay | `tests/test_advocate_fill.py::test_missing_entry_or_field_stays` |
| AC-7 | `<Through>`, `<Assisted by>`, `<Junior Counsel Name>`, once with Junior and once without | `fill_markdown` | filled from Junior when present; placeholders otherwise | `tests/test_advocate_fill.py::test_junior_slots` |
| AC-8 | **no list** and a Junior present | `<Advocate Name>` is filled | it stays a placeholder (never the asker's details) | `tests/test_advocate_fill.py::test_no_fallback_to_asker` |
| AC-9 | `<…>`, `[…]`, `{{…}}`, `Enrolment No.: ____`, a `<check total: …>` marker and fenced code | `fill_markdown` | the four forms are filled; the marker and the code are unchanged | `tests/test_advocate_fill.py::test_fill_forms` |
| AC-10 | `<Advocate Details>` on its own line and inline | `fill_markdown` | the own-line one becomes the §4 block (with designation and Bar Council state); the inline one is unchanged | `tests/test_advocate_fill.py::test_block_only_on_own_line` |
| AC-11 | draft text already naming another advocate, plus one placeholder | `fill_markdown` | only the placeholder changes; running it again changes nothing | `tests/test_advocate_fill.py::test_existing_text_kept_and_idempotent` |
| AC-12 | over-cap values, values with `<`, `>` or `{{`, entries without `advocateId`, duplicates, 11 on record, 51 in the directory, a non-list payload | `context_from_request` | bad values and entries dropped; caps applied; nothing raises | `tests/test_advocate_fill.py::test_context_validation` |

## Ask once

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-13 | no list, a directory of 3, a template with "Advocate Name" and "Enrolment Number" variables | `_handle_kickoff` | exactly one open question `advocates_on_record` listing the 3 names; no separate advocate variable questions; `advocates_question_asked` is true | `tests/test_advocate_fill.py::test_kickoff_asks_once` |
| AC-14 | the same kickoff with stubbed models capturing prompts | prompts are built | no directory name appears in the kickoff, dedup or autofill prompt | `tests/test_advocate_fill.py::test_question_names_never_in_prompts` |
| AC-15 | a list present, or an empty directory, or the question already asked in this session | `_handle_kickoff` | no advocate question | `tests/test_advocate_fill.py::test_no_question_when_not_needed` |
| AC-16 | the question is open; the lawyer answers "1 and 3", then (separately) answers with entry 2's full name | the answer turn | the selection is `[id1, id3]` (then `[id2]`), in that order; the turn returns `advocatesOnRecordSelected`; `_map_answers_to_questions` receives neither the question nor any name | `tests/test_advocate_fill.py::test_answer_parsed_in_code` |
| AC-17 | the lawyer answers "skip", or with an ambiguous surname | the answer turn | no selection; the question is closed and not asked again this session; the reply says the advocate slots are left open | `tests/test_advocate_fill.py::test_skip_or_unclear` |
| AC-18 | a stored session selection, a directory on this turn and no list | a draft renders | slots are filled from the selection, in order; a later turn carrying `advocatesOnRecord` uses that list instead | `tests/test_advocate_fill.py::test_list_precedence` |

## Drafting turn

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-19 | a render returning `<Advocate Name>`, `<Enrolment No.>`, `<Client Name>` | `_render_and_attach` with the list | advocate slots are filled; `<Client Name>` remains; `placeholderCount` is 1 | `tests/test_advocate_fill.py::test_render_fills_advocates_only` |
| AC-20 | a filled previous draft, and a revision that re-blanks a slot | `_render_and_attach` | the fill runs before `_restore_regressed_values`; no unrelated line is restored | `tests/test_advocate_fill.py::test_fill_before_restore` |
| AC-21 | the same turn | `review_draft` is called | it gets the filled text, `mask` and `profile_filled_keys` | `tests/test_advocate_fill.py::test_review_inputs` |
| AC-22 | required variables "Advocate Name" (filled) and "Client Name" | `deterministic_findings` with `profile_filled_keys` | `missing_field` lists only "Client Name" | `tests/test_draft_review.py::test_profile_filled_keys_suppress_missing_field` |
| AC-23 | a template header with `<Advocate Name>` and `<Advocate Details>` | `_export_draft_docx` (`llm_diff`, stubbed) | the header name is filled; the docx block is unchanged | `tests/test_advocate_fill.py::test_docx_header_footer_pass` |
| AC-24 | a SIM-220 tracked revision | export | no docx pass; a newly filled slot appears as a tracked insertion | `tests/test_advocate_fill.py::test_no_docx_pass_on_tracked_revision` |
| AC-25 | the docx pass raises | export | the unfilled file is still uploaded; one count-only warning | `tests/test_advocate_fill.py::test_docx_pass_failure_keeps_file` |
| AC-26 | the flag off, or none of the three fields | any drafting turn | no question; prompts, Markdown, file and review byte-identical to today; no `advocatesOnRecordSelected` | `tests/test_advocate_fill.py::test_flag_off_identity` |

## Personal data

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-27 | a revision with the list, Junior and directory | the render, re-translation, translate, router, review, chips and mapper prompts are built | none contains any value; tokens and the slot-label instruction appear only where design §7 says | `tests/test_advocate_fill.py::test_all_prompt_sites_masked` |
| AC-28 | the stub model echoes the tokens | the turn completes | values are restored; no `{{onrecord`, `{{dir` or `{{junior` token remains in the draft or the session | `tests/test_advocate_fill.py::test_tokens_restored_never_stored` |
| AC-29 | a completed turn | the session is saved and `handle_turn` returns | the session holds only `advocates_on_record_selection` (ids) and `advocates_question_asked`; no entry values; `_TURN_ADVOCATES` is `None` | `tests/test_advocate_fill.py::test_context_not_retained` |
| AC-30 | a full turn with logs captured | the turn completes | no record contains a value, name or id; exactly one `advocate_fill` line with counts and codes only | `tests/test_advocate_fill.py::test_no_values_in_logs` |
| AC-31 | a workspace with a filled draft and a stored selection | `workspace_deleted` | the `drafting_session` record (including the selection), `drafts/<workspaceId>/` and the chat's `_pending_ai_responses` are gone | `tests/offline/verify_draft_revise_from_base.py` group `advocate_purge` |

## Negative and edge cases

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-32 | a shared case: the owner and an `edit` collaborator, each with their own Junior entry | both draft | both drafts carry the same advocates on record; only the junior slots differ | `tests/offline/verify_draft_revise_from_base.py` group `advocate_shared` |
| AC-33 | a `view` collaborator answers the advocate question | the answer turn | their draft is filled from the pick; `ai_response` has **no** `advocatesOnRecordSelected`; the reply says the pick applies to this draft only; the SIM-230 review has no `applyInstruction` | `tests/offline/verify_draft_revise_from_base.py` group `advocate_view` |
| AC-34 | the same `user_message_request` delivered twice (chat has no `requestId` dedupe) | both run | the fill is identical; the advocate question is not asked twice in the session | `tests/test_advocate_fill.py::test_repeat_message` |
| AC-35 | `workspace_stop_request` mid-turn | the turn is fenced or cancelled | no context remains; the `ContextVar` is reset | `tests/offline/verify_draft_revise_from_base.py` group `advocate_stop` |
| AC-36 | the socket emit returns `False` on the answer turn | not delivered | the payload, including `advocatesOnRecordSelected`, is buffered in `_pending_ai_responses` and re-sent | `tests/offline/verify_draft_revise_from_base.py` group `advocate_disconnect` |
| AC-37 | the render model errors, times out or is blocked | `_render_and_attach` | today's failure path is unchanged; nothing is filled or stored | `tests/test_advocate_fill.py::test_render_failure_unchanged` |
| AC-38 | the review model fails (SIM-230 `partial`) | a draft is delivered | the draft is still filled; the free checks run on the filled text | `tests/test_advocate_fill.py::test_review_partial_still_filled` |
| AC-39 | a Hindi draft revision | re-translation | tokens survive and are restored; Hindi labels are not matched | `tests/test_advocate_fill.py::test_translation_tokens` |
| AC-40 | a session selection holding an id missing from this turn's directory | a draft renders | that id is skipped and the order of the rest is kept | `tests/test_advocate_fill.py::test_missing_directory_id_skipped` |

## Manual (needs live apps or human judgement)

| ID | Check | Why manual |
|---|---|---|
| AC-M1 | Backend and frontend live: a chamber member edits the directory (audited, no values in the audit); the owner sets a case list; drafting messages carry `advocatesOnRecord`, or the directory only when no list exists, and `assistingAdvocate` for the sender; a chat pick is saved only when the case has no list | needs both sibling apps |
| AC-M2 | 20 template drafts (notice, plaint, bail application, affidavit, vakalatnama, agreement) with fictional data: zero advocate details in party, client or other-side slots; zero junior details in main-advocate slots; every advocate slot either filled or flagged | human judgement |
| AC-M3 | A draft opened in ONLYOFFICE has the details in body and header; SIM-234 places no comment on filled slots | needs ONLYOFFICE |
| AC-M4 | A junior on a case with no list sees the question once, picks the main lawyer, and the next draft on the case (new session) is filled without a question | needs the backend save |

## Non-functional
- No new log line contains payloads, document text, names, ids, advocate
  values or URLs (`tests/offline/verify_logging.py` passes).
- No new paid call. Emit `metadata` cost changes only by the few tokens of the
  added instruction lines.

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run (chat handler touched) plus AC-M1 to AC-M4
- [ ] `CHANGELOG.md` updated. It calls out:
  - the three inbound fields and the outbound `advocatesOnRecordSelected`;
  - the backend "save only when empty" rule;
  - that drafts now carry advocates' personal data.
- [ ] Contract doc updated; backend and frontend tickets linked
