# SIM-312: Google or AWS for OCR and speech

- **Jira:** not created yet
- **Owner:** product owner
- **Status:** draft
- **Target branch flow:** feature/SIM-<n>-ocr-speech-providers → development → staging → main

## Problem
Scanned documents and audio can only be read by Google Cloud. The service is
moving to AWS, and the team wants to change cloud at any time without a code
change.

## Goal
Either cloud can read scans and transcribe audio, chosen by one setting each.

## Scope
- In: Amazon Textract for OCR, Amazon Transcribe for speech, a setting for each,
  cost and gate0 reporting per provider.
- Out: removing Google; choosing a provider per case or per language; falling
  back from one cloud to the other; Textract tables and forms.

## Users and surfaces
Evidence upload, document reload, chat attachments and template scans. No panel
or payload changes.

## Constraints
- [x] Adds a paid call (OCR, STT) — cost must be metered
- [x] Touches personal data: client documents and recordings go to the chosen cloud

## Success measure
`OCR_PROVIDER=aws` / `SPEECH_PROVIDER=aws` read a sample of real scans and calls
as well as Google does, judged by a person before production is switched.

## Open questions
- Are evidence scans ever in Marathi, Tamil, Bengali or another regional
  language? AWS does not list them for Textract. Keep Google for OCR if so.
- Hindi handwriting: AWS says handwriting is English only.
