# SIM-245: Drafting Assistant — revise a draft that has pending tracked changes or comments (auto-accept, keep comments)

- **Jira:** SIM-245 (Story, label `needs-human-review`; changes SIM-219/SIM-220/SIM-234 behaviour)
- **Owner:** product owner (drafting)
- **Status:** approved (product owner, 2026-12-03; see "Decisions")
- **Target branch flow:** feature/SIM-245-revise-with-pending-changes → development → staging → main

## Problem
SIM-219 refuses an AI revision when the latest stored version of a draft has
open tracked changes or lawyer comments:

- the backend throws `DRAFT_HAS_OPEN_CHANGES` ("Accept or reject changes
  first.") before the message is saved;
- the AI service answers `draftRefusal.code = "open_changes"` when the file it
  reads still has them.

In practice a lawyer leaves comments for a colleague, or has not yet gone
through the AI's previous suggested changes (SIM-220), and simply wants the
next change made. The refusal sends them back to the editor to settle every
change and delete every comment first. Deleting comments to unblock the AI
also throws away notes the firm wants to keep. The product owner has decided
the refusal is wrong.

## Goal
The lawyer can ask for a revision at any time. Pending tracked changes are
accepted first (the AI works from the text the lawyer sees), the AI's own
edits come back as new suggested changes as today, and every comment the
lawyer or a colleague wrote is still in the file afterwards.

## Scope
- In:
  - AI service: when the base file has pending tracked changes, accept them
    all before revising, in the main document, headers, footers, footnotes
    and endnotes (`w:ins`/`w:moveTo` kept, `w:del`/`w:moveFrom` removed,
    property-change records dropped so current formatting stays).
  - AI service: keep every non-AI comment (`w:comment` whose author is not
    exactly `SimplerToday AI`), replies included, in the delivered file:
    anchored on its text when that text still exists, otherwise on the first
    non-empty body paragraph. Author, date, initials, text and reply
    threading are kept.
  - AI service: the reply says, with a count only, how many pending changes
    were accepted ("N pending changes were accepted before revising.").
  - AI service: a new setting `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED`
    (default true). False restores the SIM-219 refusal exactly.
  - Backend: `DraftRevisionGuardService` no longer refuses on `openChanges`.
    The code `DRAFT_HAS_OPEN_CHANGES` stays in the contract for compatibility
    but is no longer thrown.
  - Docs: the AI ↔ backend contract ("open changes"), the drafting feature
    page, the changelogs, and the deploy order (backend first, then AI).
- Out (explicitly not doing):
  - Rejecting instead of accepting, or asking the lawyer which to do.
  - Keeping the lawyer's pending changes as pending changes next to the AI's
    (a mixed-author tracked file).
  - Resolving or deleting lawyer comments, or answering them.
  - The editor-open and file-saving refusals (`DRAFT_EDITOR_OPEN`,
    `DRAFT_FILE_SAVING`): unchanged.
  - An unreadable base file: still refused (`base_unreadable`), because there
    is no safe base.
  - A new socket field. The count is reply text only.
  - `w15:people` (`people.xml`) entries for carried comments.

## Users and surfaces
- `user_message_request` on a `DRAFTING_ASSISTANT` thread with
  `latestVersion` (SIM-219 revision turn) → `ai_response.content`,
  `draftDocument.downloadUrl` (the delivered .docx).
- Backend chat gateway: `DraftRevisionGuardService.assertCanRevise`.
- ONLYOFFICE editor: the lawyer's comments panel on the next version.

## Constraints
- [x] Changes a socket payload or `featureType`: no field changes; the
  backend stops sending error code `DRAFT_HAS_OPEN_CHANGES` and the AI stops
  sending `draftRefusal.code = "open_changes"` while the flag is on. Both
  values stay valid in the contract.
- [ ] Role-dependent behaviour
- [x] Touches personal data: lawyer comments (names, initials, free text) are
  copied into the next version of the file. No new storage, no logging of
  them; the file is still filed under `drafts/<workspaceId>/` (purge
  unchanged).
- [ ] Adds a paid call (no model call is added; acceptance and comment carry
  are deterministic)
- [ ] Indian-law output
- [ ] Shared workspaces: unchanged (a `view` collaborator cannot send a
  revision; the backend guard checks edit access first, as today)

## Success measure
- `draft_revise_from_base outcome=revised accepted=<n> comments=<n>` log
  lines with `accepted>0` on production revision turns, and no
  `open_changes` refusals while the flag is on.
- `draft_lawyer_comments outcome=ok kept= reanchored= fallback=` lines, and
  zero `outcome=failed`.
- Backend: no `DRAFT_HAS_OPEN_CHANGES` errors in the chat gateway logs.

## Decisions (product owner, 2026-12-03)
1. Replace the refusal with **auto-accept, keep comments**.
2. Accept rules: insertions and moved-to text kept, deletions and moved-from
   text removed, formatting-change records dropped (current formatting
   stays); all story parts the open-changes check reads.
3. The AI's revision is written as new tracked changes by `SimplerToday AI`
   exactly as SIM-220 does.
4. Every non-AI comment, replies included, is kept: on its text when it still
   exists (exact, then normalised match), else on the first non-empty body
   paragraph. SIM-234's strip of AI comments still runs; the new review's
   comments are added after.
5. The reply states the count only: "N pending changes were accepted before
   revising."
6. Editor-open, file-saving and unreadable-file refusals are unchanged.
7. Backend guard change is unconditional; the AI side is behind
   `DRAFT_REVISE_WITH_PENDING_CHANGES_ENABLED` (default true). Deploy the
   backend first, then the AI.

## Open questions
- None blocking. Whether ONLYOFFICE shows a carried comment's resolved
  (`w15:done`) state correctly is checked manually (see the acceptance
  criteria).
