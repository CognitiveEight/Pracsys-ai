# SIM-312: Google or AWS for OCR and speech — technical design

- **Requirements:** `specs/requirements/SIM-312-ocr-speech-providers.md`
- **Status:** draft (built at the product owner's request; needs review)
- **Approver:** tech lead

## Summary
`OCR_PROVIDER` and `SPEECH_PROVIDER` (`google` by default, or `aws`) pick the
engine. Only the engine call differs. Reading order, page notes, windowing,
stitching, speaker correction and formatting are shared.

## Affected code
| File | Change |
|---|---|
| `app/processing/ocr_textract.py` | New. One image in, words with boxes and confidence out |
| `app/processing/speech_transcribe.py` | New. One WAV in, words with times and speakers out |
| `app/processing/ocr.py` | `ocr_image` / `ocr_word_boxes` dispatch; layout works on words from any engine |
| `app/processing/file_handlers.py` | OCR availability follows the provider |
| `app/processing/audio_transcription.py` | Dispatch; windowing takes the clip recogniser and file limit as arguments |
| `app/llm/providers/aws.py` | `sync_client`: the one place blocking AWS clients are made |
| `app/ai/pricing.py`, `app/ai/gate0_meter.py` | Rate and service label follow the provider |
| `app/core/config.py`, `env.example` | New settings |

## Event and payload changes
None.

## Design
- **OCR:** each page is one synchronous `DetectDocumentText` call with the image
  inline, so no bucket is needed. A page is billed once, on success.
- **Speech:** the clip is uploaded to `AWS_AUDIO_BUCKET`, a batch job runs, and
  the clip, transcript file and job record are deleted afterwards. Names are
  random. Several languages use multi-language identification. Recordings over
  `TRANSCRIBE_WINDOW_SECONDS` are cut and stitched, as for Google.
- **No fallback between clouds.** A failed read is reported, never sent to the
  other provider: that would send a client's document to a cloud nobody chose.
- A wrong provider name stops the service at start-up.

## Checklist against CLAUDE.md
- Role gate: n/a
- Long-running work: unchanged
- Loaders and `CancelledError`: unchanged; a stop is checked between polls
- Emits through the fence: n/a
- Model calls through the router: unchanged. OCR and speech are not model calls
  and do not go through gate0, as today; the optional meter reports them
- Paid calls metered at the lowest call site: yes, in the two new modules
- Caches and purge: no new cache. Temporary S3 objects are deleted per job
- Ingestion/deletion helpers: unchanged
- `mutations_allowed`: n/a
- Logging: counts, error types and random job names only

## Risks and rollback
- Set either setting back to `google` and restart.
- AWS cannot stop a running job. An abandoned one may write its transcript after
  clean-up, so the bucket needs a 1-day expiry rule on `transcribe_audio_temp/`.
- Textract allows 5 calls a second in Mumbai; throttled pages retry with back-off.
- A per-minute rate override (`STT_PRICE_PER_MINUTE`, `OCR_PRICE_PER_1K_UNITS`)
  applies to whichever provider is in use. Remove it when switching.

## Test plan
`tests/test_ocr_speech_providers.py` and `tests/test_ocr.py`; the offline
diarization and logging suites. A live check with an AWS account is still
needed. `make e2e` before deploy (ingestion is touched).

## Decisions
None beyond the above.
