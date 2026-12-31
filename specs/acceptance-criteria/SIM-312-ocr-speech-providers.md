# SIM-312: Google or AWS for OCR and speech — acceptance criteria

- **Requirements:** `specs/requirements/SIM-312-ocr-speech-providers.md`
- **Design:** `specs/technical-design/SIM-312-ocr-speech-providers.md`

Tests are in `tests/test_ocr_speech_providers.py` unless a file is named.

| ID | Given | When | Then | Verified by |
|---|---|---|---|---|
| AC-1 | neither setting is set | a scan or recording is read | Google is used, as before | `test_google_is_the_default_and_a_typo_stops_start_up`, `test_google_setting_never_touches_aws`, `test_google_speech_setting_never_touches_aws`, `tests/test_ocr.py` |
| AC-2 | an unknown provider name | the service starts | it stops with a settings error | `test_google_is_the_default_and_a_typo_stops_start_up` |
| AC-3 | `OCR_PROVIDER=aws` | a page is read | text is in reading order, billed once | `test_textract_text_is_rebuilt_in_reading_order_and_billed_once` |
| AC-4 | `OCR_PROVIDER=aws`, Textract fails | a page is read | the error is reported; Google is not called; nothing billed | `test_textract_failure_is_reported_not_billed_and_not_sent_to_google` |
| AC-5 | `SPEECH_PROVIDER=aws` | a recording is read | speakers and times are right, billed once, temp copies deleted | `test_transcribe_end_to_end_with_speakers_billing_and_cleanup` |
| AC-6 | a job fails, or the lawyer stops the update | — | temp copies are deleted | `test_failed_job_is_not_billed_and_is_cleaned_up`, `test_stop_while_waiting_cleans_up_and_bills_the_job_aws_still_runs` |
| AC-7 | a recording longer than one job allows | it is read | it is cut and stitched with correct times | `test_long_recording_is_windowed_with_offsets` |
| AC-8 | AWS is chosen | costs are reported | the AWS rate and service name are used | `test_price_and_gate0_record_follow_the_provider` |
| AC-9 | real Hindi and English scans and calls | both providers read them | a person judges AWS good enough | **manual**: needs an AWS account |

## Definition of done
- [ ] Every AC above has a passing check, or a signed-off manual result
- [ ] `make lint` and `make test` pass
- [ ] `make e2e` run (ingestion is touched)
- [ ] `CHANGELOG.md` updated
