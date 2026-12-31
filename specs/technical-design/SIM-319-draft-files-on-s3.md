# SIM-319: draft and template Word files on S3 — technical design

- **Requirements:** `specs/requirements/SIM-319-draft-files-on-s3.md`
- **Status:** approved by the product owner, 2026-12-31
- **Approver:** product owner

## Summary
`app/storage/object_store.py` is the only module that chooses between Google
and AWS for Word files. Drafts and template layouts go through it.

## Affected code
| File | Change |
|---|---|
| `app/storage/object_store.py` | New. Upload, download, signed link, delete by prefix, startup check |
| `app/storage/draft_files.py` | Uses it; names, folder and link lifetime unchanged |
| `app/langgraph/drafting_agent.py` | Template layouts use it |
| `app/core/config.py`, `app/ai_stacks/`, `app/llm/stack.py`, `app/core/lifecycle.py` | `STORAGE_PROVIDER`, set by `AI_STACK`, checked at startup |
| `app/llm/providers/aws.py` | S3 links in the regional, bucket-first form |
| `scripts/cleanup_legacy_draft_files.py` | Always reads the Google bucket |

## Event and payload changes
No shape change. `downloadUrl` has the S3 host when S3 is used.

## Design
- **Setting:** `google`, `aws` or unset (Google). `AI_STACK` sets it.
- **One bucket:** `AWS_AUDIO_BUCKET`, with `drafts/`, `ai-templates/` and
  `transcribe_audio_temp/`.
- **Link:** `https://<bucket>.s3.<region>.amazonaws.com/drafts/<workspaceId>/<32 hex>.docx`,
  valid for `DRAFT_DOCX_LINK_TTL_SECONDS`. SIM-316 accepts only this form, so
  bucket names with a dot are refused at startup.
- **Template layouts:** the stored address is `gs://…` or `s3://…`. One on the
  cloud not in use is skipped, not treated as a missing file (which would delete
  the template); the existing backfill rebuilds it from the original upload.
- **Purge:** once `STORAGE_PROVIDER` is set, a purge clears `drafts/<id>/` on
  both clouds while both buckets are configured. Each cloud is tried, then any
  error raises, so the purge retries and escalates. This deletion is the only use of the other cloud.
  Unset, only Google is touched, as before.

## Checklist against CLAUDE.md
- Role gate, model calls, metering, emits, loaders: unchanged
- Caches and purge: no new cache; purge extended as above
- Logging: no object names, links through `safe_url`

## Risks and rollback
- The backend refuses S3 links until SIM-316 is live with the same bucket and
  region. The draft still shows; only the Word file is missing.
- A 1-day expiry rule wider than `transcribe_audio_temp/` would delete drafts
  and layouts. DevOps must check it.
- With bucket versioning, deleted files stay as old versions until the bucket's
  own rule removes them.
- Rollback: `STORAGE_PROVIDER=google` (or `AI_STACK=google`) and restart.
  Never just unset it after running on S3, and keep `AWS_AUDIO_BUCKET` and
  `AWS_REGION` set: otherwise purges no longer reach the files on S3.

## Test plan
`tests/test_object_store.py`, `tests/test_draft_files.py`; one real upload,
link, download and delete on the server.
