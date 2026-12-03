---
title: Backend ↔ AI service — socket events
type: contract
repo: Pracsys-ai
owner: AI team
status: current
audience: everyone; engineers below "Messages"
last_verified: 2026-11-17
jira: SIM-113
between: "backend, ai-service"
owner_ours: AI team
owner_theirs: Backend team
version: "handshake scheme v1; event payloads are not versioned"
source_of_truth: app/socket/schemas.py
---

# Backend ↔ AI service — socket events

## In plain words

The AI service and the backend talk over one live connection that the AI
service opens. The backend sends events when something happens in a case: a
case is created, documents change, a lawyer asks a question, presses Stop, or
deletes the case. The AI service does the work and sends results back, one
panel at a time, plus chat answers. Each result carries what it cost. The
connection is protected by a signature that changes on every connection
attempt, so a captured login cannot be replayed. If the connection drops, the
AI service keeps results it could not deliver and sends them again when it
reconnects. Many backend messages may arrive twice. The AI service is built to
ignore the repeat rather than do the work again.

## How we connect

- **Who connects.** The AI service is a Socket.IO client. It connects out to
  the backend's socket server (`SOCKET_URL`, `SOCKET_PATH`,
  `SOCKET_NAMESPACE`) as the client type `AI_Maverick`. The backend sends to
  it in the `ai_service` room.
- **Handshake (scheme v1).** Every connection attempt sends four headers:
  - `x-client-type`: `AI_Maverick`;
  - `x-signature-timestamp`: UTC Unix seconds, digits only;
  - `x-signature-nonce`: 32 lowercase hex characters (16 random bytes);
  - `x-signature`: HMAC-SHA256 with `SOCKET_SECRET_KEY` over
    `v1:AI_Maverick:<timestamp>:<nonce>`, encoded as unpadded base64url
    (43 characters).
- **Headers are single-use.** The backend refuses a nonce it has seen and a
  timestamp more than 300 s from its clock. `SocketClient.connect` passes the
  header builder as a callable, so python-socketio re-signs on every attempt,
  including automatic reconnects. Passing a dict would make every reconnect
  fail with `replayed_nonce`.
- **Rollback only.** `SOCKET_AUTH_SCHEME=legacy` sends the old fixed
  signature. It works only while the backend's legacy window is open.
- **Startup checks.** The service refuses to start without `SOCKET_URL` or
  `SOCKET_SECRET_KEY`, or with an unknown `SOCKET_AUTH_SCHEME`.
- **Reference.** Spec and refusal codes: `docs/AI_SERVICE_AUTH_MIGRATION.md`.
  Backend side of this contract:
  https://simplertoday.atlassian.net/wiki/spaces/PRACENG/pages/4456553.
  Decision: DR-0009 AI handshake HMAC v1,
  https://simplertoday.atlassian.net/wiki/spaces/PRACENG/pages/4161659.

## Messages

Every inbound event is routed by `SocketEventHandler.handle`
(`app/socket/events.py`). Two exceptions are handled in `app/socket/client.py`
before the router: `ai_heartbeat_ping`, and `unauthorized`, which is logged
only. `userId` is always the case **owner**, also on shared cases. Unless a row
says otherwise, `aiModel` is not used.

### Backend → AI service

| Event | Direction | When | Key fields | What the receiver must do |
|---|---|---|---|---|
| `connected` | backend → AI | After a handshake is accepted | `message`, `userId`, `clientType` | Run recovery: re-send buffered panels, then replay cached panels and any unsent chat reply. |
| `unauthorized` | backend → AI | Authentication refused | refusal data | Log an error pointing at `SOCKET_SECRET_KEY`. A refused connect attempt is also logged with its timestamp and nonce, never the signature. |
| `workspace_created` | backend → AI | New case with evidence | `workspaceId`, `userId`, `title`, `workspaceRole`, `evidenceFiles[]`, `createdAt`, `structure`, `tone`, `description`, `aiModel` (optional) | Revoke any pending purge. Set the role and the case model. Process the evidence. Generate the full panel suite. Cancellable by Stop. |
| `workspace_sync` | backend → AI | Documents, role, instructions or sharing changed | `workspaceId`, `userId`, `evidenceFiles[]`, `deletedDocumentIds[]`, `workspaceRole`, `updatedAt`, `currentState`, `participants` (absent = not shared), `aiModel` | Revoke any pending purge. Apply the roster authoritatively. Skip a duplicate with the same fingerprint within 180 s. Reconcile documents and re-run the suite. |
| `workspace_version_restore` | backend → AI | Case rolled back to an earlier document version | as `workspace_sync`, plus `versionId` (required), `restoredDocumentIds[]` | Treat `evidenceFiles` as authoritative and reconcile the vector store to it. Dedupe on `versionId`. Apply the roster non-authoritatively. |
| `workspace_transferred` | backend → AI | Case moved to a new owner | `workspaceId`, `previousUserId`, `newUserId`, `reEmitFeatures[]`, `evidenceFiles[]` | Re-key owner state. Re-emit the listed features (today `drafting_assistant`). Revoke any pending purge. |
| `document_reload_request` | backend → AI | Lawyer reloads one document, or it scored poorly | `requestId`, `workspaceId`, `userId`, `targetFile`, `evidenceFiles[]`, `currentState` (mandatory), `reason` | Resolve the document id from the payload, never invent one. Purge, re-read and re-run the suite. Swallow a re-send while in flight or just completed (180 s). Re-run after a failure. |
| `workspace_stop_request` | backend → AI | Lawyer clicks Stop | `requestId`, `workspaceId`, `stoppedBy`, `receivedFeatures[]`, `pendingFeatures[]`, `stoppedAt` | **Never reply.** Bump the run epoch. Cancel the run's tasks. Drop buffered panels in memory and on disk. Ignore a stop older than newer work. Dedupe on `requestId` for 24 h. |
| `workspace_resume_request` | backend → AI | Lawyer clicks "Finish update" | `requestId`, `workspaceId`, `userId`, `reEmitFeatures[]`, `evidenceFiles[]`, `currentState` | Emit `workspace:refresh` naming exactly `reEmitFeatures`. Then emit one panel per declared feature, in product order, and nothing else. Dedupe on `requestId` like a reload. |
| `user_message_request` | backend → AI | Lawyer sends a chat message | `content`, `chatType`, `conversation_history[]`, `workspaceId`, `userId`, `chatId`, `timestamp`, `attachment`, `askedBy` (non-owner only), drafting fields (`actionableId`, `templateId`, `templateScope`, `templateVersion`, `templateUrl`, `draftId`, `latestVersion`, `formatLayout` or `draftOrigin.formatLayout`, …), advocate fields (`advocatesOnRecord`, `advocateDirectory`, `assistingAdvocate`; SIM-237, see "Advocates on record" below), `aiModel` | Answer with one `ai_response`. A draft from a global template reads the `templateVersion` it started from. With `latestVersion` `{version, url, expiresAt, openChanges, sha256}` (SIM-219: a 15-minute link to the latest stored .docx) the AI revises that file, never its own copy: `openChanges` true refuses with `open_changes` before any download only when `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED` is off (SIM-245: by default the file is read, its pending changes accepted and its comments kept); a missing or failing link, or a file whose SHA-256 differs from `sha256`, refuses with `base_unreadable`. The link is read once and never kept. `baseDocumentUrl` / `baseVersion` (the earlier proposed names) are still read when `latestVersion` is absent. A draft's Word file applies the chosen `formatLayout.formatting` (see "Chosen draft format" below). A `view` collaborator gets the answer but no case change. `aiModel` applies to this turn only. Chat is never cancelled by Stop. |
| `probing_prompts_request` | backend → AI | Frontend polls for suggestion chips | `workspaceId`, `userId`, `chatId`, `chatType`, `actionableId`, `viewType`, last messages (optional) | Reply with `probing_prompts_response`. Logged at DEBUG. |
| `analysis_report_feedback` | backend → AI | Lawyer rejects a Missing Information or Risk item | `workspaceId`, `userId`, `workspaceRole`, `section`, `rejectedValue`, `isRejected`, `timestamp` | Remember the rejection. Recalculate the score. Re-emit `analysis_report`. |
| `added_missing_information` | backend → AI | Lawyer supplies missing information | `workspaceId`, `userId`, `title`, `description`, `workspaceRole`, `timestamp` | Assess relevance. If related, adjust the score and its explanation. Re-emit `analysis_report`. |
| `missing_information_edited` | backend → AI | Lawyer rewords one Missing Information item | `requestId`, `workspaceId`, `userId`, `editedBy`, `itemId`, `newText`, `editedAt` | Store the edit (no model call). Re-emit the report. Swallow a re-sent `requestId`. Ignore an older `editedAt`. Gate on `editedBy`. |
| `applicable_law_relevance_request` | backend → AI | Lawyer asks whether a chosen law applies | `workspaceId`, `userId`, `requestId`, `law{act, section, …}` | Emit `document_feature_response` (`applicable_law_relevance`), then `applicable_law_relevance_response`. |
| `add_case_law` | backend → AI | Lawyer adds a precedent | `workspaceId`, `userId`, `citation` / `url` / `text` | Add only a source-verified case. Re-emit `case_laws`, unchanged if nothing verifies. |
| `case_law_document_request` | backend → AI | Lawyer uploads a judgment | `requestId`, `workspaceId`, `userId`, `documentUrl`, `documentName`, `mimeType` | Always reply `case_law_document_response` echoing `requestId`. On acceptance, also re-emit `case_laws`. |
| `add_relevant_party` / `edit_relevant_party` / `delete_relevant_party` | backend → AI | Lawyer edits the Relevant Parties panel | `workspaceId`, `userId`, `partyId` (edit, delete), party fields | Apply the change. Re-emit `relevant_parties`. |
| `analysis_docx_generate_request` | backend → AI | Export of the analysis to DOCX | `requestId`, `workspaceId`, `documentSource`, `contentHash`, `trigger` | Normalise the text. Reply `analysis_docx_generate_response`. |
| `draft_file_build_request` | backend → AI | "Rebuild Word file", or the first Word file of an older draft | `requestId`, `purpose`, `workspaceId`, `userId`, `draftId`, `content`, `format` (`markdown` / `html`), `formatLayout` (or null), `timestamp` | Build the .docx from `content` with `formatLayout` applied and always reply `draft_file_build_response`. Swallow a re-send while in flight; answer a re-send from cache for 10 minutes. A purged or pending-purge case is refused (`invalid_request`) and the purge is **not** revoked. Not cancelled by Stop. See "Drafting Word file" below (SIM-216). |
| `draft_compare_request` | backend → AI | Lawyer compares two saved versions of a draft | `requestId`, `workspaceId`, `userId`, `draftId`, `left`, `right` (each `{version, url, sha256}` or `{version, content, format}`), `summarize` (default true), `timestamp` | Compare the two versions and always reply `draft_compare_response`. Swallow a re-send while in flight; answer a re-send from cache for 10 minutes. A purged or pending-purge case is refused (`invalid_request`) and the purge is **not** revoked. Not cancelled by Stop. See "Comparing draft versions" below (SIM-229). |
| `request_blueprint_proposal` | backend → AI | Admin uploads or re-profiles a Global Template Library draft | `scope`, `templateId`, `fileHash`, `fileUrl`, `originalName`, `mimeType` (no `userId`) | Profile it as a draft (never suggested); a request without `scope` is treated as global. Reply `template_blueprint_proposal` with `scope: "global"`, no `userId`, the same `fileHash`; `status: "failed"` with a short `error` on failure. |
| `global_template_sync` | backend → AI | Admin publishes, retires or deletes a global template (once for the platform) | `action` (`published`, `retired`, `deleted`), `templates[]` (`id`, `version`, `name`, `originalName`, `category`, `kind`, `extension`, `mimeType`, `size`, `fileHash`, `fileUrl`, `formatting`, `draftCategory`) | `published`: add or replace the current version; the same version and hash is a no-op. `retired`: stop suggesting it; drafts already started keep working. `deleted`: erase what is held. |
| `global_template_sync_response` | backend → AI | Reply to `request_global_template_sync` | `requestId` (always echoed), `count`, `templates[]` | Full replace: hold every listed template as published; retire every held id not listed. An empty list is valid. |
| `kb_document_added` | backend → AI | An admin adds a knowledge-base document | `documentId` (24-hex, the only key), `title`, `category`, `description` (absent if none), `fileUrl` (signed, ~15 min), `mimeType`, `sizeBytes`, `uploadedAt`, `requestId` | Fetch at once, read, redact, index under `documentId` in the platform-wide shelf (never a case). Same id again replaces. A re-sent `requestId` is ignored. Never store the URL. No reply. |
| `kb_document_deleted` | backend → AI | An admin deletes a knowledge-base document | `documentId`, `deletedAt`, `requestId` | Erase every copy on receipt, cancelling any fetch in flight. Unknown id: no-op. No reply. |
| `kb_sync` | backend → AI | Every AI connect (and on demand) | `documents[]` (as above, fresh links), `syncedAt`, `requestId` | Full replace: erase held ids not listed, ingest listed ids not held. `documents: []` erases everything. An invalid item is skipped, and a held copy of it is kept. |
| `workspace_deleted` | backend → AI | Case deleted (compliance erasure) | `workspaceId`, `userId`, `deletedAt`, `purgeAfter` (absolute), `purgeAfterDays` (informational), `reason`, `requestId` | Schedule the purge at `purgeAfter`. Expect re-sends with the same `requestId` on every reconnect. Cancel the purge on any live traffic for the case. Retry a failed purge with backoff, then escalate. |
| `workspace_updated` | backend → AI | Legacy | `workspaceId` | Log and audit only. |
| `ai_heartbeat_ping` | backend → AI | Periodic keep-alive | `requestId`, `serverSentAt` | Reply `ai_heartbeat_pong` at once. |

### AI service → backend

| Event | Direction | When | Key fields | What the receiver must do |
|---|---|---|---|---|
| `document_feature_response` | AI → backend | One panel is ready, re-sent, or released | `featureType`, `workspaceId`, `userId`, `payload`, `metadata` (cost block, `messageId`, `aiModel`) | Store the panel. Clear that panel's loader. Record the cost under `metadata.messageId`. `featureType` is one of: `document_assessments`, `workspace_metadata`, `strategy_objective`, `analysis_report`, `list_of_dates`, `applicable_laws`, `procedural_timeline`, `relevant_parties`, `case_laws`, `drafting_assistant`, `applicable_law_relevance`. |
| `document_feature_response` (`analysis_report`, after a reject) | AI → backend | Reply to `analysis_report_feedback` | the usual report, plus `rejectionFeedback`: `scoreChange` (applied) and `items[]` of `section`, `rejectedValue` (echoed), `isValidRejection`, `scoreIncrease`, `reason` (`RejectionFeedback` in `app/socket/schemas.py`) | Pass the field through to the frontend unchanged. Show `reason` beside the score so the lawyer sees why it did or did not move. An applied reject always raises the score by its section weight (missing info 5, weakness 5, risk 3; capped at 95% while items remain), so `isValidRejection` is `true` and `scoreIncrease` is that weight; a reject of an item already removed has `isValidRejection` `false` and `scoreIncrease` 0. It is present on this emit only; never store it on the report. |
| `workspace:refresh` | AI → backend | Before a regeneration starts (objective change, resume, …) | `workspaceId`, `featureTypes[]`, `reason`, `refreshId`, `timestamp`, `userId` | Arm one loader per listed `featureType`. Only a matching `document_feature_response` clears it. |
| `ai_response` | AI → backend | Chat answer | `chatId`, `workspaceId`, `userId`, `content`, `metadata`, `citations[]`, `suggestionChips[]`, drafting fields (`draftStatus`, `openQuestions`, `draftDocument` incl. `draftId` / `baseVersion`, `draftRefusal`, `draftReview`, `draftSources` (SIM-239), `advocatesOnRecordSelected` (SIM-237), `actionableId`) | Store and show the answer. Keep only citations whose `[n]` marker is in `content`. A citation with `type: "knowledge_base"` is a shared-shelf document: show its `title` (and `page`), never as a case annexure. Record the cost. Drafts: when `docxStatus` is `"ready"`, copy the file at `draftDocument.downloadUrl` into the backend's own private, encrypted storage at once and serve download and "Generate final draft" from that copy. The link is a short-lived hand-off (`DRAFT_DOCX_LINK_TTL_SECONDS`), not a store, and the AI's file is deleted with the workspace (SIM-202, SIM-211). When the copy fails or no file came, ask for one with `draft_file_build_request`. `draftDocument.draftId` echoes the request's `draftId`; `draftDocument.baseVersion` is the version the draft was built from. `draftDocument.trackedChanges: true` (SIM-220, additive, behind `DRAFT_REVISIONS_AS_TRACKED_CHANGES`, default off) means `downloadUrl` is the lawyer's own file with the AI's edits as Word tracked changes (author "SimplerToday AI"): store it as the new version as usual; the lawyer accepts or rejects them in the editor; a revision asked for before that accepts them first (SIM-245), or with `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED` off is refused with `open_changes`. Absent: a clean AI-built file. `draftRefusal` (SIM-219) comes instead of `draftDocument` when the AI would not revise the latest version: `code: "open_changes"` (only with `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED` off, SIM-245: the file has tracked changes or comments; `trackedChanges` and `comments` give the counts, absent when the refusal came from `latestVersion.openChanges` without reading the file) or `code: "base_unreadable"` (link failed or expired, or not a valid .docx). Show `content` and leave the stored versions untouched; `draftStatus` stays `ready`. `draftReview` (SIM-230, additive, optional) comes next to `draftDocument` and describes that version: `version` (= `draftDocument.version`), `status` (`complete`: free checks and the AI review ran; `partial`: free checks only, because the AI review was off, skipped, timed out, failed, was blocked or unparseable), `score` (0-100, computed in code: 100 minus 15 per high, 7 per medium, 3 per low item) and `suggestions[]`, each `{id, category, severity, title, detail, location?, applyInstruction?, source}` (`id` is `r<version>-<n>`; `source` is `check` or `ai`; `category` is one of `placeholder`, `missing_section`, `missing_field`, `citation`, `totals`, `standard_part`, `unsourced_fact` (SIM-239), `legal_requisite`, `missing_fact`, `annexure`, `consistency`, `formatting`). Apply a suggestion by sending its `applyInstruction` back as the next drafting `user_message_request` `content`; there is no new event. `applyInstruction` is absent for a `view` collaborator. Absent field: feature off (`DRAFT_REVIEW_ENABLED=false`), no `draftDocument`, a `draftRefusal` turn, or a translated / re-exported version (they get no review). The same review is re-sent on every later turn that echoes the same `draftDocument.version`. `draftReview.inDocument` (SIM-234, additive, optional, boolean): `true` only when the file behind `draftDocument.downloadUrl` carries this review as Word comments by "SimplerToday AI" (one per suggestion, one per unfilled placeholder); absent otherwise (flag off, nothing placed, or the comments could not be written, in which case the file ships without them). Pass it through and store it with the review; the frontend then shows one line, "N review suggestions are in the document — Open Editor", instead of the card. `draftRefusal.comments` counts non-AI comments only (SIM-234). `draftSources` (SIM-239, additive, optional, behind `DRAFT_SOURCES_ENABLED`, default off) comes next to `draftDocument` and lists every date and rupee amount of that version, in order: `{id, kind, text, start, end, value, status, source?}`. `id` is `f<version>-<n>`; `kind` is `date` or `amount`; `text` is `draftDocument.content[start:end]` (code-point offsets; equal to JS UTF-16 offsets for English drafts); `value` is ISO `YYYY-MM-DD` or a decimal rupee string (`"500000"`, `"1250.50"`); `status` is `found` (`source` has the `Citation` shape: `documentId`, `annexure`, `fileName`, `page`, or `sheet`/`rowStart`/`rowEnd`, or `timestamp`, and a verbatim `quote`), `provided` (the lawyer gave it in the drafting chat) or `not_found`. `[]`: the draft states none outside the excluded zones. Absent: flag off, no `draftDocument`, a `draftRefusal`, a non-English, translated or re-exported version, a case with no stored evidence, or a matching timeout/error. Pass it through and store it with the version; it is the same for a `view` collaborator and is re-sent on later turns that echo the same version. When any fact is `not_found`, `draftReview.suggestions` gains one item with the **new `category` value `unsourced_fact`** (`source: check`, `severity: medium`; counts only, never values). **SIM-238 widens the meaning of the existing `citation` category** (no shape change): behind `DRAFT_CITATION_CHECK_ENABLED` (default off) every judgment citation and statute section of the version is checked (Indian Kanoon, Vertex AI Search, the statutory register), and each problem is a `citation` item with `source: check` and severity `high` (judgment not found; section not in the act or omitted), `medium` (case name does not match the citation; repealed act; IPC/CrPC/Evidence Act superseded) or `low` (citations that could not be checked, grouped, without `applyInstruction`). Before SIM-238, `citation` was only the low-severity correspondence item. Do not filter severities per category. |
| `probing_prompts_response` | AI → backend | Reply to `probing_prompts_request` | `workspaceId`, `userId`, `chatId`, `chatType`, `actionableId`, `viewType`, `prompts[]`, `metadata` (only when tokens were spent) | Show the chips. |
| `applicable_law_relevance_response` | AI → backend | After the panel emit for the same request | `workspaceId`, `userId`, `law`, `requestId` | Match it to the request by `requestId`. |
| `analysis_docx_generate_response` | AI → backend | Reply to the DOCX request | `requestId`, normalised document | Build the DOCX. |
| `draft_file_build_response` | AI → backend | Reply to every `draft_file_build_request` | `requestId`, `workspaceId`, `draftId`, `status` (`ok` / `error`), `downloadUrl` (ok only), `errorCode` (error only), `placeholderCount`, `metadata` (only when a model was called) | Match by `requestId`. On `ok`, copy the file at once into the backend's own storage as the pending version. On `error`, report that version failed. Record the cost when `metadata` is present. |
| `draft_compare_response` | AI → backend | Reply to every `draft_compare_request` | `requestId`, `workspaceId`, `draftId`, `status` (`ok` / `error`), `leftVersion`, `rightVersion`, `blocks` + `stats` + `summaryStatus` + `summary` (ok only), `errorCode` + `errorSide` (error only), `metadata` (only when a model was called) | Match by `requestId`. Show the two versions side by side from `blocks`. Label `summary` as AI-generated. Record the cost when `metadata` is present. |
| `case_law_document_response` | AI → backend | Reply to an uploaded judgment | `requestId`, `workspaceId`, `userId`, `accepted`, `caseLaw`, `rejectionReason` | Close the request. Show the result or the rejection. |
| `template_blueprint_proposal` | AI → backend | A template needs a blueprint | proposal for one template; a global one has `scope: "global"`, no `userId`, and the request's `fileHash` | Show it on the approval screen. Drop a global proposal whose `fileHash` no longer matches. |
| `request_global_template_sync` | AI → backend | Every (re)connect | `requestId` | Reply `global_template_sync_response` with every published global template and the same `requestId`, even when empty. |
| `ai_heartbeat_pong` | AI → backend | Every ping | `requestId`, `serverSentAt` (echoed), `aiTimestamp`, `status`, `version`, `uptimeMs` | Mark the AI link alive. |

### Drafting Word file (SIM-211, SIM-216, SIM-219)

Status: **aligned with the backend's contract** (backend #39, 2026-11-18;
backend `docs/specs/SIM-222-draft-file-build-request/design.md` §3). The AI
service implements `draft_file_build_request` (SIM-216), the link and storage
rules (SIM-211) and the open-changes check (SIM-219).

#### `draft_file_build_request` (backend → AI)

| Field | Type | Required | Meaning |
|---|---|---|---|
| `requestId` | string (uuid) | yes | Idempotency key; re-sends with the same id are swallowed while in flight and answered from cache for 10 minutes after |
| `purpose` | `"rebuild"` \| `"first_file"` | no | Logged as an enum only; the build is the same |
| `workspaceId` | string | yes | Files the result under the workspace and bills any model cost to it |
| `userId` | string | yes | Case owner |
| `draftId` | string | yes | `user_draft_…`; echoed |
| `content` | string | yes | Draft text |
| `format` | `"markdown"` \| `"html"` | yes | `html` for drafts saved by the in-app editor |
| `formatLayout` | object \| null | no | SIM-217 shape (see "Chosen draft format"), letterhead images signed for 1 hour |
| `timestamp` | string | no | |

The AI also reads `title`, `templateId`, `templateVersion` and
`templateScope` when present; the backend does not send them today. Without a
title, the standard layout is chosen from the draft's own first heading.

Used for: **Rebuild Word file** (SIM-222) and the first Word file of an older
draft (SIM-218). The backend accepts the answer only for a pending version
with that `requestId`; with no answer in 20 minutes it reports the version
failed.

AI-side behaviour:

- `html` is converted to the same Markdown structure as a model-written draft
  (headings, bold/italic, nested lists, tables, line breaks), so a table or
  nested list comes out the same. Scripts, styles, frames and unknown tags are
  dropped or unwrapped, and no attribute is carried over.
- `formatLayout` is applied exactly as on a drafting turn (page, court block,
  letterhead). A letterhead image that cannot be downloaded is left out and
  logged; the build never fails for it. Image links are never stored.
- With `templateId`, the template is looked up as in the drafting chat. A
  template the AI no longer holds is not fetched: the standard layout is used
  and the answer is still `ok`.
- The build is capped at `DRAFT_DOCX_BUILD_TIMEOUT_SECONDS` (default 120), well
  inside the backend's 20 minutes.
- A request for a case that is deleted (pending or done purge) is answered
  `invalid_request`. It does **not** revoke a pending purge: a rebuild is the
  backend serving a stored draft, not the lawyer working on the case.
- Every answer, `error` included, is replayed to a re-send of the same
  `requestId` for 10 minutes. A new attempt needs a new `requestId`.

#### `draft_file_build_response` (AI → backend)

| Field | Type | Meaning |
|---|---|---|
| `requestId`, `workspaceId`, `draftId` | | Echoed |
| `status` | `"ok"` \| `"error"` | |
| `downloadUrl` | string | Only when `ok`. Short-lived link (`drafts/<workspaceId>/<uuid>.docx`, SIM-211); copy it at once |
| `errorCode` | `"invalid_request"` \| `"empty_content"` \| `"render_failed"` \| `"upload_failed"` \| `"timeout"` | Only when `error`. A short code, never text or a URL |
| `placeholderCount` | int | Additive extra: `<Label>` fill-ins left. Absent when the request could not be read |
| `metadata` | object | Additive extra: the usual cost block, only when a model was called |

Always answered, success or failure; never silent. The only exception is a
request with no readable `requestId`, which cannot be matched to anything.

#### The "open changes" check (both sides use this list)

A .docx has open changes when any of these parts:

- `word/document.xml`
- every `word/header*.xml` and `word/footer*.xml`
- `word/footnotes.xml`, `word/endnotes.xml`

contains any of these elements: `w:ins`, `w:del`, `w:moveFrom`, `w:moveTo`,
`w:rPrChange`, `w:pPrChange`, `w:sectPrChange`, `w:tblPrChange`,
`w:trPrChange`, `w:tcPrChange`, `w:tblGridChange`, `w:cellIns`, `w:cellDel`;

or `word/comments.xml` contains at least one `w:comment` that is **not an AI
comment** (SIM-234). An AI comment is a `w:comment` whose `w:author`, trimmed,
equals `SimplerToday AI` exactly (case-sensitive; `w:initials` is not part of
the rule). AI comments are the draft review the AI writes into the file; they
never block a revision. Everything else still counts:

- every other comment, including a lawyer's reply in an AI comment thread (in
  OOXML a reply is its own `w:comment` with the lawyer's author) and a resolved
  lawyer comment (**any non-AI comment counts**, resolved or not, until a file
  saved from ONLYOFFICE has been tested for how it marks resolved comments,
  SIM-214/SIM-215; see AC-43 of SIM-234);
- every tracked-change element above, **whatever its author**: the AI's own
  SIM-220 `w:ins`/`w:del` by `SimplerToday AI` still block. The comment rule
  never looks at tracked-change elements.

The name `SimplerToday AI` is reserved: the backend must not let an account use
it as a display name (ONLYOFFICE writes `editorConfig.user.name` as the author).
AI side: `AI_AUTHOR` in `app/processing/docx_review_state.py`; the same
constant is the SIM-220 tracked-change author.

#### Revising a file with pending changes (SIM-245)

Since SIM-245 the "open changes" check above no longer refuses a revision on
either side. The backend still scans every stored version and sends the result
as `latestVersion.openChanges`, but `DraftRevisionGuardService` no longer
throws `DRAFT_HAS_OPEN_CHANGES` (the code stays in the contract for
compatibility). With `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED` on (the
default), the AI:

1. **accepts every pending tracked change** in the parts listed above, any
   author: `w:ins` and `w:moveTo` content kept, `w:del` and `w:moveFrom`
   content removed, a deleted paragraph mark merges the paragraph into the
   next, a deleted row or cell removed, and every property-change record
   (`w:rPrChange`, `w:pPrChange` and the rest) dropped so the current
   formatting stays (`app/processing/docx_accept_changes.py`). A file whose
   changes cannot be accepted is refused as `base_unreadable`;
2. revises the accepted text and writes its revision as new tracked changes
   by `SimplerToday AI` (SIM-220), or as a clean file (SIM-219 fallbacks);
3. **keeps every non-AI comment**, replies included, in the delivered file
   (`app/processing/docx_lawyer_comments.py`): in place when its commented
   text is still visible, else on that text where it still exists (exact,
   then normalised), else on the whole first non-empty body paragraph.
   Author, date, initials, text and threading (`commentsExtended`,
   `commentsIds`, `commentsExtensible`) are kept. The AI's own comments are
   still stripped first ("Removing AI review comments" below) and the new
   review's comments are added after;
4. ends `ai_response.content` with "N pending changes were accepted before
   revising." (a count only; no new field).

An unreadable file, an open editor (`DRAFT_EDITOR_OPEN`) and a file still
saving (`DRAFT_FILE_SAVING`) still refuse. With the AI setting off, the AI
refuses with `draftRefusal.code: "open_changes"` exactly as before.
**Deploy the backend change first, then the AI.**

#### Removing AI review comments (SIM-234: rewrite and clean download)

One algorithm, used by the AI before it writes a tracked revision into the
lawyer's file, and by the backend's clean download. Reference implementation:
`strip_ai_review_comments` in `app/processing/docx_review_comments.py`.
Fictional fixtures with hand-written expected results:
`tests/fixtures/ai_review_comments/` (`<name>.docx` +
`<name>.expected.json`; `build_fixtures.py` rebuilds the inputs byte for byte).

1. Remove every AI comment (rule above) from `word/comments.xml`. An empty
   `comments.xml` is kept.
2. **Keep every lawyer reply** to a removed AI comment. A reply is a non-AI
   comment whose `w15:commentEx` (in `word/commentsExtended.xml`, matched by
   the `w14:paraId` of the comment's last paragraph) has `w15:paraIdParent`
   equal to the AI comment's last-paragraph `w14:paraId`. The first such reply
   (in `comments.xml` order) loses its `w15:paraIdParent`; later replies are
   re-parented to the first one. When the first reply has no
   `w:commentRangeStart` of its own, the removed AI comment's
   `w:commentRangeStart`, `w:commentRangeEnd` and `w:commentReference` are
   re-pointed to the reply's `w:id` instead of deleted, so it stays anchored.
3. For every other removed AI comment, remove by `w:id` from
   `word/document.xml`, every `word/header*.xml` / `word/footer*.xml`,
   `word/footnotes.xml` and `word/endnotes.xml`: `w:commentRangeStart`,
   `w:commentRangeEnd`, and the run holding `w:commentReference` (only the
   `w:commentReference` element when that run holds anything but `w:rPr`).
4. Remove the removed comments' entries from `word/commentsExtended.xml`
   (`w15:commentEx` by `w15:paraId`), `word/commentsIds.xml`
   (`w16cid:commentId` by `w16cid:paraId`) and `word/commentsExtensible.xml`
   (`w16cex:commentExtensible` by the `w16cid:durableId` found in
   `commentsIds.xml`), when those parts exist.
5. **Never touch** tracked-change elements (any author), lawyer comments, or
   any other part (copied byte for byte).
6. Check the result: readable, no AI comment left, the same number of non-AI
   comments and tracked changes. On any failure the backend refuses the clean
   copy rather than serve the commented file as "clean"; the AI falls back to
   the clean SIM-219 file.

The clean download returns a copy; the stored version, the editor copy and
`openChanges` are unchanged (like the redline view).

#### Links and storage

- Every draft file link the AI issues expires after
  `DRAFT_DOCX_LINK_TTL_SECONDS` (default 900, the backend's 15-minute
  signed-link expiry).
- AI files live under `drafts/<workspaceId>/<uuid>.docx` in the drafts bucket
  and are deleted by the workspace purge. The backend must copy the file
  immediately into its own private, encrypted storage; the AI's copy is not a
  store, and the link is a short-lived hand-off.

### Comparing draft versions (SIM-229)

Status: **proposed by the AI service, needs backend and frontend sign-off**
(SIM-229 open questions). Both events are new; no existing payload changes.

#### `draft_compare_request` (backend → AI)

| Field | Type | Required | Meaning |
|---|---|---|---|
| `requestId` | string | yes | Idempotency key |
| `workspaceId` | string | yes | The case; bills the summary |
| `userId` | string | yes | Case owner |
| `draftId` | string | yes | Echoed |
| `left` | side | yes | The older/base version (left column) |
| `right` | side | yes | The newer version (right column) |
| `summarize` | bool | no, default `true` | Ask for the AI summary |
| `timestamp` | string | no | Ignored |

A side is exactly one of:

- `{version, url, sha256}`: `url` is a short-lived signed link to the stored
  .docx, read once and never stored; `sha256` (hex or base64) is required and
  checked against the downloaded bytes;
- `{version, content, format}`: inline text (at most 2,000,000 characters),
  `format` `markdown` (default) or `html` (the in-app editor).

`version` is an integer ≥ 0 and is echoed. Both or neither of `url` and
`content` is `invalid_request`.

#### `draft_compare_response` (AI → backend)

| Field | Type | When | Meaning |
|---|---|---|---|
| `requestId`, `workspaceId`, `draftId` | string | always (readable ones) | Echoed |
| `status` | `"ok"` \| `"error"` | always | |
| `leftVersion`, `rightVersion` | int | when readable | Echoed |
| `errorCode` | see below | `error` only | A short code, never text or a URL |
| `errorSide` | `"left"` \| `"right"` | `error`, when one side caused it | Which version failed |
| `blocks` | list of blocks | `ok` only | Aligned, in reading order |
| `stats` | object | `ok` only | `insertedBlocks`, `deletedBlocks`, `changedBlocks`, `unchangedBlocks`, `insertedWords`, `deletedWords` |
| `summaryStatus` | `"ok"` \| `"partial"` \| `"failed"` \| `"no_changes"` \| `"not_requested"` \| `"disabled"` | `ok` only | Why `summary` is present or absent |
| `summary` | `{overview, materialChanges: [{blockIndex, category, description}]}` | `summaryStatus` `ok` / `partial` | AI summary. `blockIndex` indexes `blocks`; `category` is `parties`, `amounts`, `dates`, `reliefs`, `clause_added`, `clause_removed` or `other` |
| `metadata` | object | only when a model was called | The usual cost block |

A block: `kind` (`equal` / `changed` / `inserted` / `deleted`), `blockType`
(`heading` / `para` / `bullet` / `number` / `table`), `level` (headings and
lists), `leftMarker` / `rightMarker` (numbered items; display only). An
`equal` block carries `left` only (the right is identical); `deleted` carries
`left`; `inserted` carries `right`; `changed` carries `leftSpans` /
`rightSpans` only, each a list of `{text, op}` with `op` `equal` / `delete`
(left) or `equal` / `insert` (right). A side's span texts joined give its
text. Tables come one row per line, cells joined by ` | `.

`errorCode`: `invalid_request` (bad payload, or the case is deleted / pending
deletion), `base_unreadable` (download failed, link expired, not a .docx,
corrupt or empty), `digest_mismatch`, `too_large` (file over 25 MB, a side
over 500,000 characters after conversion, or the answer over 900,000 bytes),
`timeout` (past 120 s), `compare_failed`.

Rules:

- Always answered, success or failure. A request with no readable
  `requestId` is logged and not answered.
- Every answer, `error` included, is replayed to a re-send of the same
  `requestId` for 10 minutes. A new attempt needs a new `requestId`.
- The comparison is deterministic. Renumbering and bold/italic are not
  changes; a moved paragraph shows as deleted plus inserted. A failed summary
  never loses the diff: `status: ok`, `summaryStatus: failed`.
- A stored version with open tracked changes or comments is compared as
  stored, not refused.
- The AI keeps nothing after the 10-minute replay window, and the workspace
  purge erases it sooner.

### Chosen draft format (`formatLayout`, SIM-217)

Every drafting `user_message_request` carries the lawyer's chosen format as
`formatLayout` (`{id, name, type: "court" | "letterhead", formatting}`), top
level or as `draftOrigin.formatLayout`. The AI applies `formatting` to the
draft's Word file (`draftDocument.downloadUrl`) on every export: first draft,
revision, translation and final draft. No field is new; the AI used to ignore
this one.

- **`formatting.page`** (both types): `font`, `fontSize`, `lineSpacing`,
  `pageSize` (`A4` / `Legal` / `Letter`), `orientation`, `margins {top,
  bottom, left, right}` ("1in", "2.54cm", "25mm", "72pt"; a bare number is
  inches), `alignment` (`justified` / `left`), `watermark` (`None` / `DRAFT` /
  `CONFIDENTIAL` / `URGENT`), `pageNumber` (`<left|center|right>_<top|bottom>`,
  or `None`). These override the template's own settings.
- **`formatting.letterhead`** (`type: "letterhead"` only): `headerType`,
  `footerType` (`text` / `image`), `header{Text,Html,FontFamily,FontSize,
  Spacing,Bold,Italic,Underline,Align,Show}{Left,Center,Right}`, the same
  `footer…` keys, `headerImageUrl`, `headerImage{Left,Center,Right}`,
  `footerImageUrl`, `pageApplication` (`all` / `first`). `header…Html…`, when
  present (even `""`), replaces that block's text and bold; only `b`, `strong`,
  `i`, `em`, `u`, `br`, `p` and `div` are kept. `header…Show…` unset means
  shown. The letterhead replaces any header and footer the file had.
- **`formatting.court`** (`type: "court"` only): `courtHeader`,
  `jurisdiction`, `documentType`, `caseNumber`, `customFields[]`, each
  `{text, font, fontSize, bold, italic, underline, uppercase, lineSpacing,
  align}` (a custom field without `text` uses `label: value`). Inserted at the
  top of the body in that order; a line the draft already starts with is not
  repeated. The header is not touched.
- **Images must be fresh, short-lived `https` links to PNG or JPEG.** The AI
  downloads each once (about 10 s and 5 MB at most, public hosts only, no
  redirects), never stores the link, and skips an image it cannot fetch. A
  link to private storage the AI cannot read means no image, not a failed
  draft.
- Unknown keys and values are ignored, never an error; their key names (never
  values) are counted in the `draft_format applied` log line. A turn without
  the field keeps the session's last format, stored without image links.

## Advocates on record (SIM-237)

Drafting turns may carry the case's advocates, so the AI fills a draft's
advocate slots (`<Advocate Name>`, `<Enrolment No. 2>`, `<Advocate Details>`,
`<Senior Advocate>`, `<Advocate-on-Record>`, `<Through>` …) in code. All four
fields are additive and optional, `DRAFTING_ASSISTANT` only. Entry shape:
`{advocateId, name?, enrolmentNumber?, barCouncilState?, designation?, mobile?,
email?, chamberAddress?}` (snake_case also read).

| Field | Direction | Meaning |
|---|---|---|
| `advocatesOnRecord` | backend → AI | The case's ordered list (at most 10), resolved from the owner's chamber directory, removed entries skipped. Entry 1 is the main lawyer; `<Advocate Name 2>` is entry 2. The same list for everyone on the case. Absent or `[]`: the case has no list |
| `advocateDirectory` | backend → AI | The owner's chamber directory (at most 50), sent **only** when the case has no list. Used to ask "Which advocate(s) should appear on this draft?" once per drafting session and to read the answer |
| `assistingAdvocate` | backend → AI | One entry: the **sender's** own linked directory entry. Fills junior slots (`Through`, `Assisted by`, `Junior Counsel`) only. Never a fallback for the main advocate |
| `advocatesOnRecordSelected` | AI → backend, on `ai_response` | Directory `advocateId`s in the order the lawyer gave, on the turn a pick was read, and only when the sender may change the case (not a `view` collaborator). **Save it as the case list only if the case still has none; never overwrite.** The frontend need not show it |

- `openQuestions` may hold one item with `id: "advocates_on_record"`; it is an
  ordinary open question for the frontend.
- The AI validates every value (no `<`, `>`, `{{`, `}}`; caps: name 120,
  enrolment 60, state 60, designation 60, mobile 25, email 254, address 400)
  and drops a bad value or entry without failing the message.
- The AI never sends these values to a model (prompts carry tokens such as
  `{{onrecord1.name}}`, restored in code), never logs them and never stores
  them; the drafting session keeps only picked directory ids and one flag.
  The backend must not log them or store them with chat messages either.
- Only placeholders are filled. Text a lawyer typed is never replaced, and
  earlier versions are never refreshed after a directory edit.
- `ADVOCATE_PROFILE_FILL_ENABLED=false` makes the AI ignore all four fields.

## Rules both sides must follow

1. **Fresh signature on every connect.** Headers are never reused. Clocks stay
   within 300 s (NTP).
2. **`userId` is the owner.** A collaborator appears only in `askedBy`,
   `editedBy`, `stoppedBy` or `participants`. The AI service never re-keys state
   by them.
3. **Re-sends are expected.** The AI service dedupes:
   - `workspace_deleted`, `workspace_stop_request`, `document_reload_request`,
     `workspace_resume_request`, `missing_information_edited` and
     `draft_file_build_request` on `requestId`;
   - `workspace_version_restore` on `versionId`;
   - `workspace_sync` on a 180 s content fingerprint.

   Other events have no dedupe. A repeat runs again. `requestId`, when
   present, is also the correlation id on every log line for the event.
4. **Emit returns delivery.** `SocketClient.emit` never raises. It returns
   `True` only when the payload reached the socket. It waits up to
   `SOCKET_EMIT_WAIT_TIMEOUT_SECONDS` (default 15 s) for a reconnect first.
   `False` means dropped.
5. **Undelivered panels are kept.** A dropped `document_feature_response` is
   buffered per `(workspaceId, featureType)` and persisted, so it survives a
   restart. On reconnect, buffered envelopes go **first**. Then the last active
   case's cached panels are replayed, in product order, with a zero-cost
   metadata block. A stopped run's output is never buffered.
6. **Unsent chat replies are retried once.** One undelivered `ai_response` is
   kept and re-sent after the next `connected`.
7. **A lit loader always gets a terminal emit.** Each `featureType` named in
   `workspace:refresh` is followed by a `document_feature_response` of that
   type, even on failure or cancellation. `_release_refresh_loaders` sends the
   cached payload or a minimal fallback for any armed panel that produced
   nothing.
8. **Stop is a fence.** After a stop, work from the stopped run cannot emit
   `document_feature_response` or `workspace:refresh`. Those emits return
   `False`. `ai_response` is never fenced.
9. **Resume emits only what it declared.** No extra panel types.
10. **No personal data in logs.** Neither side logs payloads, names or
    signatures. The AI service logs event names, keys and counts.
11. **Open changes (SIM-219; no longer a refusal since SIM-245).** Both sides use one list. A
    draft .docx has open changes when `word/document.xml`, any
    `word/header*.xml` / `word/footer*.xml`, `word/footnotes.xml` or
    `word/endnotes.xml` contains `w:ins`, `w:del`, `w:moveFrom`, `w:moveTo`,
    `w:rPrChange`, `w:pPrChange`, `w:sectPrChange`, `w:tblPrChange`,
    `w:trPrChange`, `w:tcPrChange`, `w:tblGridChange`, `w:cellIns` or
    `w:cellDel` (any author), or when `word/comments.xml` has any `w:comment`
    whose `w:author` is not exactly `SimplerToday AI` (SIM-234: the AI's own
    review comments never block). Every non-AI comment counts, resolved or
    not, until ONLYOFFICE's marking of resolved comments is tested
    (SIM-214/SIM-215). AI side: `app/processing/docx_review_state.py`.
    Since SIM-245 the list decides what the AI accepts and keeps before a
    revision, not whether it refuses ("Revising a file with pending
    changes" above); the backend no longer refuses on it.
12. **AI review comments (SIM-234).** With `DRAFT_REVIEW_DOCX_COMMENTS_ENABLED`
    on, the draft file carries the review as Word comments by
    `SimplerToday AI`. The backend reserves that display name, applies rule 11
    in `scanOpenChanges`, offers a clean download built with "Removing AI
    review comments" above, and passes `draftReview.inDocument` through. **All
    four must be live in an environment before the flag is turned on there**;
    otherwise every revision of an AI draft is refused as open changes.
13. **Advocates on record (SIM-237).** The backend saves
    `advocatesOnRecordSelected` only when the case has no list, and sends
    `advocateDirectory` only when it has none. Advocate values are personal
    data: encrypted at rest on the backend, never logged by either side.
14. **Draft sources (SIM-239).** Before `DRAFT_SOURCES_ENABLED` is turned on
    in an environment, the backend's review sanitiser
    (`draft-review.util.ts`) accepts the `unsourced_fact` category and
    `draftSources` is passed through. The sources carry file names and quotes
    from the case documents: store them with the version record, as for
    `citations`.
15. **Draft citation check (SIM-238).** Before `DRAFT_CITATION_CHECK_ENABLED`
    is turned on in an environment, the backend's review sanitiser
    (`draft-review.util.ts`) must accept `citation` items of every severity
    (they were only `low` before) and an item without `applyInstruction`.
    No new field or category. Only the citation string (reporter, year,
    volume, court, page) is sent to Indian Kanoon and Vertex AI Search, never
    a case name.

## Changing this contract

- Add or change a field in `app/socket/schemas.py` first. Add an inbound
  event's `@self.sio.event` shim in `app/socket/client.py`, and register it in
  `_register_default_handlers` in `app/socket/events.py`.
- A payload change is called out in the PR and `CHANGELOG.md`, and the PR is
  labelled `needs-human-review`. The backend team is told before merge.
- New fields are additive and optional. The AI side tolerates unknown fields
  (`extra="ignore"` on most models).
- A new `featureType` needs cache and replay on reconnect, and loader pairing.
- `metadata` keys must exist in `AIResponseMetadata`.
  `_warn_unknown_metadata_keys` logs any that do not.
- Run `make e2e` (billed) before deploy when handlers or payloads change.

## Open questions with the other team

- `subscribe` / `unsubscribe` emits exist in `app/socket/client.py`, but no
  code calls them. Does the backend still expect them?
- `workspace_updated` is handled as legacy and does nothing. Can the backend
  confirm it no longer sends it?
- Reconnect replay covers only the most recently active case. Other cases rely
  on the persisted delivery buffer. Is that enough for the backend?
- Only one undelivered `ai_response` is kept. A second dropped reply before
  reconnect replaces the first.
- `emit_ai_response` re-raises a socket error from `sio.emit`, unlike `emit`.
  Every caller wraps it today.
- SIM-219: the AI reads the backend's `latestVersion` (2026-11-19). Open: the
  backend should confirm `draftRefusal` (`open_changes` / `base_unreadable`)
  is how it wants the AI's refusal, and the type of `openChanges` (the AI
  accepts a bool, a count or a list).
- SIM-230: does the backend store `draftReview` with the version record, or
  treat it as transient UI data? How does the frontend mark an applied
  suggestion (by `id`) and stop a double click (the chat path has no
  `requestId`, so two clicks are two revisions)?
- SIM-234: confirm live, in staging then production and before
  `DRAFT_REVIEW_DOCX_COMMENTS_ENABLED` is set there: (1) `scanOpenChanges`
  exempts only `w:comment` with author exactly `SimplerToday AI`, tracked-change
  regex unchanged; (2) the display name `SimplerToday AI` is reserved;
  (3) the clean download uses "Removing AI review comments" and passes the
  fixtures in `tests/fixtures/ai_review_comments/`; (4)
  `src/chat/utils/draft-review.util.ts` passes `inDocument` (boolean only)
  through; (5) this document matches the backend's copy. Also open: how
  ONLYOFFICE marks a resolved comment (`w15:done`), recorded here once tested.
- SIM-237: the backend needs a chamber entity, an encrypted advocate
  directory, the workspace `advocatesOnRecord` list and the three fields on
  `sendMessage` (linked tickets). Until then the fields are absent and drafts
  behave as before. The `askedBy` doc comment in the backend is stale.
- SIM-239: does `draft-review.util.ts` validate `category` values (it must
  accept `unsourced_fact`)? Will the backend pass `draftSources` through and
  store it with the version record? Frontend: are `text` plus `start`/`end`
  enough to place a marker in the rendered view, and how is a `not_found`
  fact shown?
- SIM-238: does `draft-review.util.ts` constrain severity per category, or
  drop an item without `applyInstruction`? Either would hide the new
  `citation` items.
- SIM-229 (`draft_compare_*`): the backend should confirm the largest
  .docx and inline text per side (defaults 25 MB / 500,000 characters), its
  Socket.IO `maxHttpBufferSize` (the AI refuses an answer over 900,000 bytes
  with `too_large`), how long it waits before showing a failure (the AI caps a
  run at 120 s), that it always has the version's `sha256`, and the extra
  error codes (`invalid_request`, `timeout`, `compare_failed`, `errorSide`).
  The frontend should confirm the block shape and the stats names.
- Could not verify from this repo: the backend's refusal handling, room names
  beyond `ai_service`, and how the backend persists `workspace:refresh`.

## History

| Date | Change | Spec / commit |
|---|---|---|
| 2026-10-21 | First version, written from the code | SIM-113 |
| 2026-10-27 | `rejectionFeedback` on the analysis report sent after a reject (additive) | SIM-163 |
| 2026-10-29 | AI handles `kb_document_added` / `kb_document_deleted` / `kb_sync`; chat citations gain `type: "knowledge_base"` (additive) | SIM-174 |
| 2026-11-17 | New `draft_docx_build_request` / `draft_docx_build_response`; draft links are a short-lived hand-off the backend copies into its own encrypted storage (replaces "serve `downloadUrl` as-is"); open-changes list (proposed, needs backend sign-off) | SIM-216, SIM-211, SIM-219 |
| 2026-11-17 | Drafting: `user_message_request` gains `draftId`, `baseVersion`, `baseDocumentUrl`; `ai_response` gains `draftDocument.draftId`, `draftDocument.baseVersion` and `draftRefusal` (additive, proposed) | SIM-219 |
| 2026-11-17 | Drafting: `ai_response` gains `draftDocument.trackedChanges` (additive, optional; behind a setting, default off) | SIM-220 |
| 2026-11-19 | Aligned with the backend's contract: `draft_file_build_request` / `draft_file_build_response` replace the `draft_docx_build_*` names (`purpose`, `formatLayout`; reply `status: ok | error`, `errorCode`; no `version`, `title`, `docxStatus`); `user_message_request.latestVersion` replaces `baseDocumentUrl` / `baseVersion` (still read without it) | SIM-216, SIM-219 |
| 2026-11-30 | Drafting: `ai_response` gains optional `draftReview` (readiness score and suggestions; additive). Apply = send `applyInstruction` back as the next message | SIM-230 |
| 2026-12-03 | Drafting: `draftReview.inDocument` (additive); the review as Word comments by `SimplerToday AI` (behind a flag, default off); open-changes check exempts AI comments only (tracked changes still count, any author); new "Removing AI review comments" algorithm for the clean download; `draftRefusal.comments` counts non-AI comments | SIM-234 |
| 2026-12-03 | Drafting: `user_message_request` gains `advocatesOnRecord`, `advocateDirectory`, `assistingAdvocate`; `ai_response` gains `advocatesOnRecordSelected` (all additive, optional); save the pick only when the case has no list | SIM-237 |
| 2026-12-03 | Drafting: `ai_response.draftSources` (additive, behind a flag, default off): the source of each date and amount of the draft; new `draftReview` category `unsourced_fact` (widens the enum) | SIM-239 |
| 2026-12-03 | Drafting: the `draftReview` `citation` category widens (no shape change): judgment and section verification items of high, medium and low severity (behind a flag, default off) | SIM-238 |
| 2026-11-30 | New `draft_compare_request` / `draft_compare_response`: compare two saved draft versions side by side, with an optional AI summary (additive, proposed) | SIM-229 |
| 2026-11-17 | AI applies the existing `formatLayout` (also read from `draftOrigin.formatLayout`) to the draft's Word file; letterhead images must be fresh https PNG/JPEG links | SIM-217 |
| 2026-12-03 | Open tracked changes or comments no longer refuse a revision: the AI accepts the pending changes, keeps every lawyer comment and states the count in `content` (`DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED`, default on); the backend stops sending `DRAFT_HAS_OPEN_CHANGES` (code kept). No payload shape change. Backend deploys first | SIM-245 |
