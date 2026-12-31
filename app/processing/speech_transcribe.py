"""
Amazon Transcribe as the speech engine (``SPEECH_PROVIDER=aws``).

Only the engine call lives here: one WAV clip in, its words with times and
speaker numbers out. Cutting long recordings, stitching, speaker correction,
Hinglish and formatting are shared with Google in ``audio_transcription.py``.

Transcribe reads its audio from S3, so each clip is uploaded to
``AWS_AUDIO_BUCKET`` under :data:`TEMP_PREFIX` and the clip, the transcript
file and the job record are deleted afterwards, whatever happened. AWS cannot
stop a running job, so one we give up on may still write its transcript later:
put a one-day expiry rule on the prefix.

Credentials come only from the standard AWS chain (role, profile, env). The
role needs ``transcribe:StartTranscriptionJob``, ``GetTranscriptionJob`` and
``DeleteTranscriptionJob``, and ``s3:PutObject``, ``GetObject`` and
``DeleteObject`` on the bucket. The bucket must be in ``AWS_REGION``.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from loguru import logger

from app.core.config import settings

TEMP_PREFIX = "transcribe_audio_temp/"
#: AWS documents one hour as the longest file a job accepts.
MAX_FILE_SECONDS = 3600.0
#: Transcribe's own range for MaxSpeakerLabels.
_MIN_SPEAKER_LABELS, _MAX_SPEAKER_LABELS = 2, 30
#: AWS recommends at most five candidate languages.
_MAX_LANGUAGE_OPTIONS = 5
#: Our (Google) language codes that AWS spells differently.
_LANGUAGE_ALIASES = {"pa-Guru-IN": "pa-IN", "cmn-Hans-CN": "zh-CN"}


class JobFailed(RuntimeError):
    """AWS reported the job as failed, so nothing was transcribed or billed."""


@dataclass
class ClipWord:
    speaker: int  # 1-based; 0 when Transcribe gave no speaker
    text: str
    start: float
    end: float


@dataclass
class ClipTranscript:
    text: str = ""
    languages: List[str] = field(default_factory=list)
    words: List[ClipWord] = field(default_factory=list)


def unavailable_reason() -> Optional[str]:
    """Why Transcribe cannot be used, or None. Does not check credentials."""
    from app.llm.providers.aws import sync_sdk_installed

    if not sync_sdk_installed():
        return "Amazon Transcribe needs boto3, which is not installed"
    missing = [
        name for name, value in (
            ("AWS_REGION", settings.aws_region), ("AWS_AUDIO_BUCKET", settings.aws_audio_bucket),
        ) if not (value or "").strip()
    ]
    return f"Amazon Transcribe not configured (set {' and '.join(missing)})" if missing else None


def _aws_client(service: str) -> Any:
    from app.llm.providers.aws import sync_client

    return sync_client(service, read_timeout=120.0)


def job_request(
    job_name: str, bucket: str, languages: List[str], max_speakers: int
) -> Dict[str, Any]:
    """The StartTranscriptionJob request for one uploaded clip."""
    codes = list(dict.fromkeys(_LANGUAGE_ALIASES.get(c, c) for c in languages))
    request: Dict[str, Any] = {
        "TranscriptionJobName": job_name,
        "Media": {"MediaFileUri": f"s3://{bucket}/{TEMP_PREFIX}{job_name}.wav"},
        "MediaFormat": "wav",
        "OutputBucketName": bucket,
        "OutputKey": f"{TEMP_PREFIX}{job_name}.json",
    }
    if len(codes) == 1:
        request["LanguageCode"] = codes[0]
    else:
        # Hindi and English in one call: each stretch in its own language.
        request["IdentifyMultipleLanguages"] = True
        if codes:
            request["LanguageOptions"] = codes[:_MAX_LANGUAGE_OPTIONS]
    if max_speakers > 1:
        request["Settings"] = {
            "ShowSpeakerLabels": True,
            "MaxSpeakerLabels": max(_MIN_SPEAKER_LABELS, min(_MAX_SPEAKER_LABELS, max_speakers)),
        }
    return request


def _speaker_number(label: Any) -> int:
    match = re.search(r"(\d+)$", str(label or ""))
    return int(match.group(1)) + 1 if match else 0  # spk_0 is the first speaker


def parse_transcript(payload: Dict[str, Any], time_offset: float = 0.0) -> ClipTranscript:
    """Transcribe's result file. Punctuation is joined to the word before it."""
    results = payload.get("results") or {}
    words: List[ClipWord] = []
    for item in results.get("items") or []:
        alternatives = item.get("alternatives") or [{}]
        content = (alternatives[0].get("content") or "").strip()
        if not content:
            continue
        if item.get("type") == "punctuation" or item.get("start_time") is None:
            if words:
                words[-1].text += content
            continue
        start = float(item["start_time"])
        words.append(ClipWord(
            speaker=_speaker_number(item.get("speaker_label")),
            text=content,
            start=start + time_offset,
            end=float(item.get("end_time") or start) + time_offset,
        ))
    languages = [
        entry["language_code"] for entry in results.get("language_codes") or []
        if entry.get("language_code")
    ]
    if not languages and results.get("language_code"):
        languages = [results["language_code"]]
    text = "\n".join(
        (t.get("transcript") or "").strip() for t in results.get("transcripts") or []
    ).strip()
    return ClipTranscript(text=text, languages=languages, words=words)


def _wait(
    transcribe: Any, job_name: str, timeout: float, check_cancelled: Callable[[], None]
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        check_cancelled()
        job = transcribe.get_transcription_job(TranscriptionJobName=job_name)["TranscriptionJob"]
        status = job.get("TranscriptionJobStatus")
        if status == "COMPLETED":
            return
        if status == "FAILED":
            raise JobFailed(
                f"Amazon Transcribe job failed: {job.get('FailureReason') or 'no reason given'}"
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Amazon Transcribe job not finished after {timeout:.0f}s")
        time.sleep(max(1.0, float(settings.transcribe_poll_seconds)))


def transcribe_clip(
    wav_path: str,
    *,
    languages: List[str],
    max_speakers: int,
    duration_seconds: float,
    time_offset: float = 0.0,
    check_cancelled: Callable[[], None] = lambda: None,
) -> ClipTranscript:
    """Transcribe one WAV (at most an hour). Raises on failure.

    The audio is billed once the job is accepted, except when the job itself
    fails: a job we stop waiting for still runs, and AWS still charges it.
    """
    from app.ai.usage import record_stt_seconds

    reason = unavailable_reason()
    if reason:
        raise RuntimeError(reason)
    bucket = (settings.aws_audio_bucket or "").strip()
    s3, transcribe = _aws_client("s3"), _aws_client("transcribe")
    job_name = f"st-{uuid.uuid4().hex}"  # random: no case or file name reaches AWS
    request = job_request(job_name, bucket, languages, max_speakers)
    audio_key, output_key = f"{TEMP_PREFIX}{job_name}.wav", request["OutputKey"]
    started = False
    # A floor for queueing, and twice real time for a long clip.
    timeout = max(float(settings.transcribe_job_timeout_seconds), 2.0 * duration_seconds)
    try:
        check_cancelled()
        s3.upload_file(wav_path, bucket, audio_key)
        check_cancelled()
        transcribe.start_transcription_job(**request)
        started = True
        try:
            _wait(transcribe, job_name, timeout, check_cancelled)
        except JobFailed:
            raise
        except BaseException:
            record_stt_seconds(duration_seconds)
            raise
        record_stt_seconds(duration_seconds)
        body = s3.get_object(Bucket=bucket, Key=output_key)["Body"].read()
        return parse_transcript(json.loads(body), time_offset)
    finally:
        _clean_up(s3, transcribe, bucket, [audio_key, output_key], job_name if started else None)


def _clean_up(
    s3: Any, transcribe: Any, bucket: str, keys: List[str], job_name: Optional[str]
) -> None:
    """Delete every copy AWS holds. A failure is logged, never raised: it must
    not discard a finished transcript."""
    for key in keys:
        try:
            s3.delete_object(Bucket=bucket, Key=key)
        except Exception as exc:
            logger.error("Audio: could not delete temp object {}: {}", key, type(exc).__name__)
    if job_name:
        try:
            transcribe.delete_transcription_job(TranscriptionJobName=job_name)
        except Exception as exc:
            logger.warning("Audio: could not delete job {}: {}", job_name, type(exc).__name__)
