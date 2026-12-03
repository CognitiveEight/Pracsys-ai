# SIM-237: Drafting Assistant — fill the advocates on record from the firm's advocate directory

- **Jira:** SIM-237 (Story, label `needs-human-review`)
- **Owner:** product owner (drafting)
- **Status:** draft (reworked 2026-12-03 after the product correction below)
- **Target branch flow:** feature/SIM-237-advocate-profile-autofill → development → staging → main

## Product correction (2026-12-03)
The first version of this spec filled the **asking** lawyer's own details.
That is wrong. The person typing in Pracsys is usually a **junior** lawyer.
The advocate placeholders need the details of the **main (senior) lawyer**,
the advocate on record, and of any further advocates on the case. The
junior's own details belong only in a "through" or "assisted by" junior slot.

## Problem
Most placeholders left in a delivered draft are advocate details:
`<Advocate Name>`, `<Enrolment No.>`, the advocate's mobile and email,
`<Chamber Address>`, and the signature block. For one case they are the same
on every draft, and across a firm they come from a short list of advocates.
The service has no source for them:

- **No advocate fields.** The backend user record has `name`,
  `organization` (free text), `email` and `avatar` only. There is no
  enrolment, Bar Council, designation or chamber field.
- **No firm.** There is no firm or chamber entity at all: no collection, and
  no membership.
- **The kickoff asks every time.** The template profiler treats "Advocate
  Name" and "Enrollment Number" as ordinary variables
  (`CANONICAL_VARIABLE_NAME_REFERENCE` in `app/prompts/drafting.py`), so the
  kickoff asks for them on every template draft. A deferred answer is left as
  a placeholder.
- **The review flags them every time.** The SIM-230 review
  (`app/langgraph/draft_review.py`) flags the leftover placeholders, and
  SIM-234 puts a Word comment on each one.

Juniors therefore retype the senior's details into every draft, or delete the
same review items every time.

## Goal
- **Directory.** A firm saves its advocates once, in an advocate directory.
- **Advocates on record.** Each case has an ordered list of advocates on
  record, with the main lawyer first.
- **Fill.** Every draft on the case has the advocate slots filled from that
  list, in the chat text and in the Word file. Whoever asks gets the same
  list.
- **Ask once.** When a case has no list yet, the assistant asks once which
  advocates should appear. It never uses the junior's own details instead.
- **Junior slot.** A template's "through" or "assisted by" slot is filled
  from the asking junior's own directory entry, when one exists.
- **Unknown details.** Anything unknown stays a placeholder, and SIM-230 still
  flags it.

## Scope
- In:
  - **Advocate directory (backend + frontend, linked tickets).** A list of
    advocates kept at firm or chamber level. Each advocate has:
    - name;
    - enrolment number;
    - Bar Council state;
    - designation (Senior Advocate / Advocate-on-Record / Advocate);
    - mobile;
    - email;
    - chamber address.

    The entries are stored encrypted. Any firm member can maintain the
    directory, and every change is audited (recommended; see the design,
    Backend). A firm member may link their own account to their entry, which
    gives the junior slot its details.
  - **Advocates on record per case (backend + frontend).** An ordered list of
    directory entries on the workspace. It is set once and editable by the
    owner or an `edit` collaborator.
  - **Payload (inbound, additive, optional, `DRAFTING_ASSISTANT` only):**
    - `user_message_request.advocatesOnRecord`: the case's list, resolved from
      the directory, in order. It replaces the earlier `advocateProfile`.
    - `advocateDirectory`: the directory, sent only while the case has no
      list, so the assistant can offer names.
    - `assistingAdvocate`: the asker's own linked entry, when it exists.
  - **Payload (outbound, additive, optional):**
    `ai_response.advocatesOnRecordSelected`, the directory ids the lawyer
    picked in chat. The backend saves it as the case's list when none is set
    yet. A `view` collaborator's pick is never sent.
  - **Ask once.** When there is no list and the directory is not empty, the
    kickoff asks "Which advocate(s) should appear on this draft?" and offers
    the directory names. The answer is mapped in code, never by a model. A
    skipped or unclear answer leaves the slots as placeholders. There is no
    fallback to the asker.
  - **Deterministic fill (AI service, no model call).** A fixed label table
    places each detail:
    - `<Advocate Name 1>` (or unnumbered) is advocate on record 1, the main
      lawyer; `<Advocate Name 2>` is the second, and so on;
    - Senior Advocate and AOR labels go to the first advocate on record with
      that designation;
    - junior, "through" and "assisted by" labels go to the asker's own entry;
    - party, client and other-side labels are never filled.

    The Word file gets the same fill in its headers and footers.
  - **Kickoff.** Advocate variables are not asked one by one. The single
    advocate question replaces them, or they are already covered.
  - **SIM-230 review.** Variables that were filled are not reported as
    `missing_field`.
  - **Keeping the details out of prompts.** No details are written into any
    prompt. Draft text that re-enters later prompts is masked with fixed
    tokens, which are restored afterwards.
  - The `ADVOCATE_PROFILE_FILL_ENABLED` flag, one count-only log line, the
    docs and the CHANGELOG.
- Out (explicitly not doing):
  - The backend and frontend code itself (linked tickets).
  - **Firm name** (open question; recommended as a separate label from the
    existing `organization` field).
  - **Role-aware "Advocate for the Petitioner"** (open question; recommended
    later).
  - **Refreshing earlier versions** when the directory or the case list
    changes (recommended no; old versions keep their values). A value already
    in the text is never replaced.
  - Unlabelled blanks, and labels in other languages.
  - `draft_file_build_request` (SIM-216) and `draft_compare_request`
    (SIM-229) text. Neither carries the list. See the design, "Residual
    exposure".
  - A `view` gate on drafting itself (SIM-219 Decision).

## Users and surfaces
- Frontend: a firm "Advocate directory" screen, and a per-case "Advocates on
  record" picker in the case settings. The backend stores both.
- `user_message_request` with `chat_type = DRAFTING_ASSISTANT`, handled by
  `_handle_drafting_assistant_message` (`app/socket/handlers/chat.py`) and then
  `DraftingAgent.handle_turn` (`app/langgraph/drafting_agent.py`).
- `ai_response`:
  - `openQuestions`, which carries the one advocate question;
  - `draftDocument`, with `content`, `placeholderCount` and the Word file;
  - `draftReview`;
  - the new `advocatesOnRecordSelected`.

## Constraints
- [x] Changes a socket payload. Three new optional inbound fields and one new
  optional outbound field, all additive. Backend and frontend must be told.
- [ ] Role-dependent behaviour: n/a. Matching is by label and designation,
  never by workspace role.
- [x] Touches personal data. Advocates' names, enrolment numbers, mobiles,
  emails and addresses enter drafts. They are never logged, never written to
  a prompt and never cached by the AI service outside the draft. The only new
  stored item is a list of directory ids in the drafting session, which the
  purge already erases.
- [ ] Adds a paid call: no.
- [ ] Indian-law output: n/a.
- [x] Shared workspaces:
  - the list belongs to the case, so everyone gets the same advocates;
  - only the junior slot depends on who asked;
  - saving a chat pick to the case is a mutation, so it is gated on
    `mutations_allowed`.

## Success measure
- One log line per turn that delivers a draft or asks the advocate question,
  counts only:
  `advocate_fill enabled= on_record= directory= assisting= asked= selected= filled= tokens_restored= docx_filled= excluded= unmatched_advocate= masked= ms=`.
- After release, on cases with a list: SIM-230 `placeholder` items that hold
  only advocate labels fall to near 0, and mean `placeholderCount` drops.
- Zero reported cases of an advocate's details in a party or client slot, or
  of a junior's details in a main-advocate slot. Release gate: manual review
  of 20 template drafts (AC-M2).

## Open questions
See the technical design, "Open questions". It records the user's earlier
answers with recommendations (firm name, role-aware labels, Bar Council state
and designation, refresh on edit), plus the new questions the directory model
raises.
