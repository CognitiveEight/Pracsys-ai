# SIM-319: draft and template Word files on S3

- **Jira:** SIM-319 (follows SIM-312; pairs with backend SIM-316)
- **Owner:** product owner
- **Status:** approved 2026-12-31
- **Target branch flow:** feature/SIM-319-draft-files-on-s3 → development → staging → main

## Problem
The AI side can run on AWS, but draft Word files and template layouts could
only be stored on Google. On an AWS server they had nowhere to go, so drafts
had no Word download.

## Goal
One setting decides where Word files are kept, and an AWS server uses one S3
bucket for everything.

## Scope
- In: `STORAGE_PROVIDER`, drafts and template layouts on S3, erasing them with
  the workspace, using the existing `AWS_AUDIO_BUCKET`.
- Out: copying old files between clouds; the backend (SIM-316); creating the
  bucket, its role or its lifecycle rules.

## Users and surfaces
Every draft with a Word download, `draft_file_build_request`, and templates.
No payload changes: only the host inside `downloadUrl` differs.

## Constraints
- [x] Stores personal data: drafts name the parties
- [x] Changes the workspace purge
- [ ] Adds a paid AI call

## Success measure
On an AWS server a lawyer can download a new draft as Word, and deleting the
case removes it from the bucket.
