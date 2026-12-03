# SIM-245: Drafting Assistant — revise a draft that has pending tracked changes or comments — technical design

- **Requirements:** `specs/requirements/SIM-245-revise-with-pending-changes.md`
- **Status:** approved (product owner, 2026-12-03: the behaviour in the
  requirements' "Decisions"; implementation authorised in the SIM-245 brief.
  Tech-lead review happens on the PR.)
- **Approver:** tech lead
- **Risk:** needs-human-review. It changes the AI ↔ backend "open changes"
  contract (neither side refuses any more), and it copies lawyer comments
  (personal data) into the next version of the file.

## Summary
Two new pure modules do the file work, both at the zip/lxml level like
SIM-234:

- `app/processing/docx_accept_changes.py` (**new**) accepts every pending
  tracked change in the base file.
- `app/processing/docx_lawyer_comments.py` (**new**) carries the lawyer's
  comments from the accepted base into whatever file the turn delivers
  (the SIM-220 tracked file or the SIM-219 clean rebuild).

`draft_revision_base._inspect` accepts instead of refusing when
`DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED` is on. The drafting agent keeps
the accepted count and the comment source for the turn only (a `ContextVar`,
like `_TURN_REVISION_BASE`), runs the carry in both export paths before the
SIM-234 review comments, and appends the count sentence to the reply. The
backend guard stops throwing `DRAFT_HAS_OPEN_CHANGES`.

## Affected code
| File | Change |
|---|---|
| `app/processing/docx_accept_changes.py` | **new**: `accept_tracked_changes(docx) -> AcceptResult` |
| `app/processing/docx_lawyer_comments.py` | **new**: `carry_lawyer_comments(source, target) -> CarryResult` |
| `app/processing/docx_review_comments.py` | `_Placer.place` marker insertion split out as `insert_comment_markers` (reused) |
| `app/processing/draft_revision_base.py` | `_inspect(docx, accept_pending=None)`: accept on the flag; `RevisionBase` gains `accepted_changes`, `lawyer_comments`, `comments_source` |
| `app/langgraph/drafting_agent.py` | `_TURN_PENDING_BASE` ContextVar (**new**); `_adopt_revision_base` ignores the backend's `openChanges` flag when the setting is on; carry in `_export_tracked_revision` and `_export_draft_docx`; reply sentence in `_handle_turn` |
| `app/core/config.py`, `env.example` | `draft_revise_with_pending_changes_enabled: bool = True` |
| `docs/contracts/backend-ai-socket-events.md`, `docs/features/drafting-and-templates.md`, `CHANGELOG.md` | contract, feature page, deploy order |
| backend `src/drafts/draft-revision-guard.service.ts` (+ spec, gateway spec, contract doc, changelog) | no refusal on `openChanges` |

## Event and payload changes
- `user_message_request.latestVersion.openChanges`: still sent by the backend
  and still parsed (`baseOpenChanges`). With the setting on it no longer
  refuses the turn: the file itself is read and its changes accepted.
  Additive (behaviour only).
- `ai_response.draftRefusal.code = "open_changes"`: no longer produced while
  the setting is on; still produced with the setting off. The schema is
  unchanged.
- `ai_response.content`: on a revision turn that accepted changes, one more
  sentence after the draft. No new field.
- Backend `error.code = "DRAFT_HAS_OPEN_CHANGES"`: no longer thrown. Kept in
  `SocketErrorCode` and `DRAFT_REVISION_REFUSAL_CODES` so old clients still
  type-check.

No non-additive change; no frontend ticket needed (the frontend already
renders `content` and handles a missing refusal).

## Design

### 1. Accepting pending changes (`accept_tracked_changes`)
Parts: exactly those `scan_review_state` reads (`word/document.xml`,
`word/header*.xml`, `word/footer*.xml`, `word/footnotes.xml`,
`word/endnotes.xml`). Every other part is copied byte for byte. Per part, in
this order:

1. **Deleted table rows** (`w:trPr/w:del`): the row is removed.
2. **Deleted cells** (`w:tcPr/w:cellDel`): the cell is removed (a row left
   with no cell is removed).
3. **Removed content** (`w:del`, `w:moveFrom` outside a properties element):
   removed with its content. Comment markers inside it
   (`commentRangeStart/End`, a `commentReference` run) are moved out first,
   so a lawyer comment never loses its anchor here.
4. **Kept content** (`w:ins`, `w:moveTo` outside a properties element):
   unwrapped (children moved to the parent in place).
5. **Deleted paragraph marks** (`w:pPr/w:rPr/w:del` or `w:moveFrom`): the
   paragraph's content is moved to the start of the next paragraph and the
   paragraph is removed, as Word does when the mark is accepted. A paragraph
   with no following sibling paragraph, or one that carries a `w:sectPr`,
   keeps its mark.
6. **Everything else in `TRACKED_CHANGE_ELEMENTS`** (property-change records
   `w:rPrChange w:pPrChange w:sectPrChange w:tblPrChange w:trPrChange
   w:tcPrChange w:tblGridChange`, inserted-mark records under `w:rPr`/
   `w:trPr`, `w:cellIns`) is removed; the current properties stay. The
   move-range markers (`w:moveFromRange*`, `w:moveToRange*`) are removed.

The accepted count is `scan_review_state(...).tracked_changes` of the input
(the same element count the refusal used to report). Self-check: the output
must scan readable with `tracked_changes == 0` and the same `comments` and
`ai_comments`; otherwise `AcceptResult(outcome="failed")`. Never raises; logs
nothing (the caller logs counts).

### 2. The revision base (`_inspect`)
```
state = scan_review_state(docx)
unreadable            -> refuse base_unreadable (unchanged)
open changes, flag off -> refuse open_changes (unchanged)
tracked > 0, flag on   -> accept; failed -> refuse base_unreadable(reason=accept_failed)
markdown  = docx_to_draft_markdown(accepted)
docx      = strip_ai_review_comments(accepted)   # SIM-234, unchanged
RevisionBase(ok, markdown, docx, accepted_changes=n,
             lawyer_comments=state.comments,
             comments_source=docx or accepted if state.comments else b"")
```
A failed accept is refused as unreadable: there is no safe base, and the
refusal message already says "try again". `_adopt_revision_base` skips the
backend-flag refusal when the setting is on (the file decides) and stores
`PendingBase(accepted, lawyer_comments, source)` in `_TURN_PENDING_BASE`
for the turn only. The bytes are never stored in the session or logged.

### 3. Carrying the lawyer's comments (`carry_lawyer_comments`)
Source: the accepted, AI-stripped base. Target: the file about to be uploaded.
Runs in a worker thread inside both export paths, after the SIM-237 advocate
pass and before the SIM-234 `finalize_docx` hook, so the new review's AI
comments are added after the lawyer's.

For each non-AI `w:comment` of the source, in file order (thread roots before
replies):

- **Already in the target** (same `w:id`, author and text: the SIM-220
  tracked file, which keeps the base's XML):
  - its markers are in a part other than `document.xml` (header, footnote):
    kept, those parts are byte-identical in a tracked file;
  - its range in `document.xml` still covers visible text (text outside
    `w:del`): **kept** where it is;
  - otherwise (the AI deleted all of the commented text, or the markers were
    lost): its markers are removed and it is **placed** as below.
- **Not in the target** (the clean rebuild): appended to `comments.xml` with a
  new `w:id` above every existing `w:id`, and **placed**. Its
  `commentsExtended` / `commentsIds` / `commentsExtensible` entries are copied
  with it; a `w14:paraId` or `durableId` that collides in the target is
  renamed, and `paraIdParent` follows the rename. A parent link to a comment
  not carried (an AI comment) is dropped, as SIM-234's strip does.

Placing (`insert_comment_markers`, the SIM-234 marker code): the source
range's text (first non-empty line of a multi-paragraph range) is looked up
in the target's body paragraphs with SIM-234's `_find` (exact, then
normalised; never inside deleted text; at least `MIN_ANCHOR_CHARS`). Found:
the range covers it (`reanchored`). Not found, or an empty anchor: the whole
first non-empty body paragraph (`fallback`).

Replies: a reply placed in the same pass as its thread root goes on the root's
target, so a thread stays together. A reply that had no markers of its own in
the source stays without markers (threading is by `commentsExtended`), as
SIM-234 already allows. A thread root with no markers is always placed: a
comment with no anchor is not shown by the editor.

Package: content-type overrides and document relationships for
`comments.xml` and each extended part created. Self-check: the output scans
readable with `comments` = target's + added, `ai_comments` and
`tracked_changes` unchanged, and every placed comment has a
`commentReference`. On any failure the target bytes are returned unchanged
with `outcome="failed"`, and the reply adds one sentence saying how many
comments could not be carried and that they are still in the previous
version.

### 4. The reply
In `_handle_turn`, on a delivery turn (`is_draft_delivery`) whose
`_TURN_PENDING_BASE` accepted at least one change, `content` gets
`"1 pending change was accepted before revising."` or
`"N pending changes were accepted before revising."` appended after the
draft (and after `TRACKED_FALLBACK_NOTICE` when present). Counts only.

### 5. Backend
`DraftRevisionGuardService.assertCanRevise` keeps: edit access first, then the
open editor session (`DRAFT_EDITOR_OPEN`), then a pending save
(`DRAFT_FILE_SAVING`). The `openChanges` branch is deleted. The constant and
its place in `DRAFT_REVISION_REFUSAL_CODES` stay.

## Checklist against CLAUDE.md
- Role gate: n/a, no role-dependent logic; the drafting turn is unchanged.
- Long-running work: n/a, no detached task. Accept and carry run in worker
  threads (`asyncio.to_thread`) awaited by the turn; a cancelled turn cancels
  them.
- Armed loaders: n/a (chat path, no `workspace:refresh`). `CancelledError` is
  re-raised before `except Exception` in the new export step.
- Emits: unchanged, through the chat handler's `self._socket_client`.
- Model calls: none added. Router, `GATE0_ENFORCE`, `is_generation_error()`:
  n/a.
- Paid calls metered: n/a (no paid call).
- New caches reached by the purge: none. The ContextVar is reset when
  `handle_turn` returns; no bytes reach the session or Qdrant. The delivered
  file is filed under `drafts/<workspaceId>/` as today.
- Ingestion/deletion path: n/a.
- Chat path that writes state gated on `mutations_allowed`: the revision turn
  itself is already gated upstream (backend edit access; a `view`
  collaborator cannot send it). No new write.
- Logging: counts and fixed codes only (`accepted=`, `kept=`, `reanchored=`,
  `fallback=`, `outcome=`). Never comment text, authors, anchors or draft text.

## Risks and rollback
- **A wrong accept** (text the lawyer meant to reject is kept): the decision
  is the product owner's; the previous version stays in the history, and the
  reply says how many changes were accepted. Rollback:
  `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED=false` restores the AI refusal.
- **A comment on the wrong text**: a fallback is always the first body
  paragraph, never silent loss. Counts are logged.
- **Deploy order:** backend first, then AI. A backend without the change
  still refuses (`DRAFT_HAS_OPEN_CHANGES`) before the AI is asked, which is
  safe. An AI with the flag off behind a new backend refuses with
  `draftRefusal.open_changes` exactly as before SIM-245, also safe.
- Rolling back only the backend guard is a code revert (no backend flag, by
  decision 7).

## Test plan
- `tests/test_docx_accept_changes.py` (**new**): each tracked-change kind in
  each part; markers rescued; counts; self-check failure; unreadable input.
- `tests/test_docx_lawyer_comments.py` (**new**): kept in place, re-anchored
  exact and normalised, fallback, replies and extended parts, AI comments not
  carried, id/paraId collisions, failure returns the target unchanged.
- `tests/test_draft_revise_pending_changes.py` (**new**): through
  `drafting_agent.handle_turn`: accepted text reaches the prompt, count in the
  reply, comments in the delivered tracked and clean files, AI comments
  stripped, unreadable still refuses, flag off restores the refusal, the
  backend flag is ignored when on.
- Existing tests that asserted the refusal pin the flag off:
  `tests/test_draft_revise_from_base.py`, `tests/test_draft_tracked_revision.py`,
  `tests/test_docx_track_changes.py`.
- `tests/offline/verify_draft_revise_from_base.py`: groups 3 and 27 pin the
  flag off; new group 35 `pending_accepted` through the real handler.
- `make e2e`: required before deploy (drafting handler path); run by a human.
- Manual: ONLYOFFICE shows carried comments, replies and resolved state.

## Implementation tasks
1. `docx_accept_changes.py` + tests.
2. `docx_lawyer_comments.py` (+ marker helper split) + tests.
3. Setting, `_inspect`, `_adopt_revision_base`, export hooks, reply sentence +
   turn tests; update the refusal tests to pin the flag off.
4. Offline verify group.
5. Backend guard + specs + e2e.
6. Docs and changelogs (both repos).

## Decisions
- D1. **A comment whose range survives in the tracked file stays where it is,
  even if the AI edited part of the commented text.** The lawyer then sees
  their note beside the AI's suggested edit of that text, which is what they
  need to decide on it. Only a range with no visible text left (the AI
  deleted all of it) is re-anchored.
- D2. **A failed accept refuses as `base_unreadable`** (reason
  `accept_failed`), not `open_changes`: the file cannot be made into a safe
  base, and the lawyer's remedy (try again, or settle changes in the editor)
  is the same.
- D3. **The count is the tracked-change element count** of the open-changes
  check (`ReviewState.tracked_changes`), the number the refusal used to
  report. A deleted paragraph counts its run deletion and its mark deletion.
- D4. **Comment markers inside removed content are moved out** before the
  content goes, so accepting a deletion never orphans a comment. A deleted
  table row or cell takes its markers with it; the comment is then placed by
  the carry step (fallback paragraph).
- D5. `people.xml` is not copied: the `w:author` attribute carries the name
  the editor shows.
