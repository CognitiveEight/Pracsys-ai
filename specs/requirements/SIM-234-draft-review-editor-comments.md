# SIM-234: Drafting Assistant — draft review suggestions as comments in the editor

- **Jira:** SIM-234 (Story, label `needs-human-review`; follow-up to SIM-230)
- **Owner:** product owner (drafting)
- **Status:** draft (product decisions recorded 2026-12-03; see "Decisions")
- **Target branch flow:** feature/SIM-234-draft-review-editor-comments → development → staging → main

## Problem
After every draft or revision the lawyer gets a review (SIM-230,
`ai_response.draftReview`): a readiness score and a prioritised list of what
is still needed. It appears only as a card in the chat. When the lawyer clicks
**Open Editor** to work on the Word file in ONLYOFFICE, none of it is in the
document, so they have to switch between the chat card and the editor and find
each problem in the text by hand. Unfilled placeholders are highlighted in
yellow, but nothing in the file says what is wrong or how important it is.

Two contracts also stand in the way today:

- **Open review state (SIM-219/SIM-215).** Every `w:comment` in
  `word/comments.xml` counts as open review state. The AI service
  (`scan_review_state` in `app/processing/docx_review_state.py`) and the
  backend (`scanOpenChanges` in `pracsys-be/src/drafts/docx-open-changes.scanner.ts`)
  both apply this rule. A draft delivered with AI comments would block every
  later AI revision until the lawyer deleted every comment.
- **Ordering.** The SIM-230 review runs concurrently with the Word export, and
  the export uploads the file before the review is known.

## Goal
When the lawyer opens a delivered draft in the editor, each review suggestion
is a Word comment on the text it is about. ONLYOFFICE highlights that text and
lists the suggestions in its comments panel. The chat shows only a one-line
pointer to the editor. The lawyer's own comments, including replies in an AI
comment thread, and all tracked changes still block an AI revision. The AI's
own review comments never block a revision. The AI removes them whenever it
rewrites the draft, and the lawyer can download a clean copy without them.

## Scope
- In:
  - **Comments in the delivered .docx.** Every draft delivered by
    `_render_and_attach` that has a SIM-230 review gets these comments in the
    Word file uploaded for that version:
    - one comment per suggestion. The text starts with the priority
      (`HIGH` / `MEDIUM` / `LOW`), then the title, then the detail;
    - one short comment per unfilled placeholder occurrence, with no product
      cap;
    - every comment uses the author `SimplerToday AI`. This is the same name,
      byte for byte, that SIM-220 tracked changes already use
      (`DEFAULT_AUTHOR` in `app/processing/docx_track_changes.py`). It
      carries no personal data.
  - **Technical safety limit.** At most 500 comments per file, as a guard
    against a broken template. When the limit is hit, a count-only warning is
    logged.
  - **Anchoring.** Exact match first, then a normalised match (whitespace,
    Markdown markers, quote/dash variants, case). Only the first occurrence
    is used. A match may span runs. A suggestion with no anchor, or whose
    anchor is not found, is attached to the first non-empty body paragraph.
    The anchor is an internal quote the review model returns. It is never
    emitted.
  - **Ordering fix.** The file is uploaded once, after the review is known.
  - **Open review state contract change (AI and backend).** A `w:comment`
    whose `w:author` is exactly `SimplerToday AI` is a handled-by-AI comment
    and is not open review state. Everything else still counts:
    - every other comment, including a lawyer's reply in an AI thread and a
      resolved lawyer comment;
    - every tracked change, including the AI's own `w:ins`/`w:del` by
      `SimplerToday AI`.
  - **Comment lifecycle.**
    - An AI comment that the lawyer resolves or deletes is handled.
    - A lawyer's reply in an AI comment thread is the lawyer's own comment.
      It blocks an AI revision until it is resolved or deleted. Nothing a
      lawyer wrote is ever silently dropped.
    - Until ONLYOFFICE's resolved-comment marking is tested and recorded
      (DR-0018 section 7), a resolved lawyer comment still counts, as today.
      In practice it therefore blocks until it is deleted (see the design's
      open questions).
    - Known limitation: a lawyer can edit the text of an AI comment. If
      ONLYOFFICE keeps the AI author, the edited comment is still treated as
      an AI comment.
  - **Strip on rewrite.** Before a revision is written into the lawyer's own
    file (SIM-220 tracked changes), the AI removes its own review comments
    from that file. Tracked changes are not removed. The new version gets the
    new review's comments.
  - **Clean download.** The lawyer can download a copy of a stored version
    with the AI review comments removed. The backend strips the comments on
    download, using the same identification rule. The stored version is not
    changed. Lawyer comments, replies and all tracked changes are kept. The
    AI service provides the reference algorithm and fictional test fixtures.
  - **Chat shows a pointer, not the card.** When the comments were actually
    placed in the uploaded file, `draftReview` carries a new additive flag
    `inDocument: true`. The frontend then replaces the review card with one
    line, "N review suggestions are in the document — Open Editor". The rest
    of `draftReview` is unchanged.
  - **Draft compare (SIM-229).** Comments, their range markers and their
    reference runs are never reported as text changes. The current code
    already behaves this way, and tests prove it.
  - new flag `DRAFT_REVIEW_DOCX_COMMENTS_ENABLED`, **default false**;
  - docs: the "open changes" check and the AI-comment removal rule in
    `docs/contracts/backend-ai-socket-events.md`, `docs/socket-events.md`
    (`draftReview.inDocument`), the drafting feature page, CHANGELOG.
- Out (explicitly not doing):
  - **"Applied" status.** No change: the frontend's click-time marking stays
    as it is (Decision 5). Deriving it from the saved file is a possible
    follow-up only;
  - comments on files without a review: `translate_draft`, finalize re-export
    (`_handle_finalize_export`) and `draft_file_build_request` rebuilds
    (`build_docx_from_text`, SIM-216) (Decision 6);
  - treating a resolved **lawyer** comment as closed. It still blocks, as
    today;
  - comments in headers, footers, footnotes or text boxes;
  - removing AI tracked changes from the clean download (they are the
    lawyer's to accept or reject);
  - the pre-existing case where the template placeholder-fill route keeps a
    template's own comments (noted, not fixed);
  - the frontend and backend code changes themselves. They are needed, and
    are listed under "Users and surfaces".

## Users and surfaces
- Drafting Assistant: `user_message_request` (`chat_type = DRAFTING_ASSISTANT`)
  → `DraftingAgent._render_and_attach` → `_export_draft_docx` /
  `_export_tracked_revision` → `upload_draft_docx`. The file behind
  `draftDocument.downloadUrl` is the one the backend stores and ONLYOFFICE
  opens.
- Outbound `ai_response.draftReview`: new optional `inDocument`.
- The revision base check: `load_revision_base` / `_inspect` in
  `app/processing/draft_revision_base.py` (`draftRefusal`).
- Draft compare: `draft_compare_request`.
- **Backend (user's responsibility; reported "done", confirm live before the
  flag goes on):**
  - `scanOpenChanges` with the new comment rule;
  - the reserved display name `SimplerToday AI`;
  - the clean-download action;
  - pass `draftReview.inDocument` through its review sanitiser
    (`src/chat/utils/draft-review.util.ts` rebuilds `draftReview` from
    `version, status, score, suggestions` only, so the new field would be
    dropped today).
- **Frontend (needed):**
  - render the one-line note when `draftReview.inDocument` is true;
  - offer the clean download.

## Constraints
- [x] Changes a socket payload. New optional `ai_response.draftReview.inDocument`
  (additive). There are also changes of meaning:
  - the file behind `downloadUrl` now carries comments;
  - `draftRefusal.comments` counts non-AI comments only;
  - the shared "open changes" contract and `latestVersion.openChanges`
    follow the new rule.

  The backend and frontend must be told; both have changes to make.
- [ ] Role-dependent behaviour: n/a. Comments reproduce the review, which is
  produced for the turn's resolved role.
- [x] Touches personal data. Suggestion text can quote case content, and it
  now also sits in the Word file. That file is already purged by prefix
  (`drafts/<workspaceId>/`) and stored encrypted by the backend. No new cache
  is added. Comment text is never logged. The author holds no personal data.
- [ ] Adds a paid call: no. The existing `draft_review` call gains one
  optional output field (approved, Decision 7).
- [ ] Indian-law output: n/a.
- [x] Shared workspaces: every collaborator gets the same file. It contains
  no `applyInstruction`. A `view` collaborator gains no action.

## Success measure
- One line per delivered draft with a review:
  `draft_review_comments outcome= placed= suggestions= placeholders= anchor_quote= anchor_location= anchor_marker= fallback= limit_hit= ms=`
  (counts and codes only). Target with the flag on: `outcome=applied` on at
  least 98 % of delivered drafts; `fallback` below 30 % of suggestion
  comments; `limit_hit=yes` essentially never.
- No rise in `open_changes` refusals for drafts whose only comments are AI
  review comments. Measured on the backend refusal log and the AI's
  `draft_revise_from_base outcome=open_changes` line.
- Manual: a delivered draft opened in ONLYOFFICE shows each suggestion as a
  comment on the right text, and the chat shows the one-line note.

## Decisions (2026-12-03)
Recorded from the product owner's answers to the open questions; the
technical design remains `draft` until a human approves it.

1. **Placeholders:** one comment per unfilled placeholder occurrence, and no
   separate summary comment for the `placeholder` suggestion when at least one
   occurrence comment was placed (option a).
2. **No product cap.** Every placeholder occurrence and every suggestion gets
   its comment. The only limit is a technical safety limit of 500 comments
   per file, against a broken template. When it is hit, a count-only warning
   is logged.
3. **Clean download is in scope.** It is a backend strip on download that
   shares the AI-comment identification rule. The AI side supplies the
   reference algorithm (`strip_ai_review_comments`) and fictional fixtures.
4. **One author name:** `SimplerToday AI`, exactly as SIM-220 writes tracked
   changes today. The rule for comments looks only at `w:comment`.
   Tracked-change elements by that author still count as open changes.
5. **"Applied" status:** no change in this ticket (Pracsys is used only by
   lawyers). A possible follow-up only.
6. **Rebuild, finalize and translate** files get no comments.
7. **Anchor field approved** (tech lead): an optional `anchor` in the
   `draft_review` model output. It is internal and never emitted.
8. **Author-only identification plus the backend reserving the name** is
   approved.
9. **The backend side is the user's responsibility** and is reported done. It
   must be confirmed live (staging, then production) before the flag is
   switched on. The flag stays default false.
10. **Suggestions live in ONLYOFFICE, not in chat.** When the flag is on and
    the comments were placed, the chat card is replaced by a one-line note.
    The trigger is the new additive `draftReview.inDocument: true`, and
    the rest of `draftReview` is unchanged. This is a payload change, and the
    frontend change (plus a backend pass-through) is needed.
11. **ONLYOFFICE keeps the author name on save** (confirmed by the user). A
    manual AC re-verifies it.
12. **Comment lifecycle:**
    - an AI comment that is resolved or deleted is handled;
    - a lawyer's reply in an AI comment thread is the lawyer's own comment
      and blocks an AI revision until it is resolved. Until the resolved
      marking is tested, "resolved" falls back to "deleted", under the
      unchanged resolved-comment rule;
    - nothing a lawyer wrote is silently dropped;
    - an edited AI comment that keeps the AI author is still an AI comment
      (known limitation).

## Open questions
See the technical design, "Open questions".
