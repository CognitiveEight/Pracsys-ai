"""
Audio transcription with speaker diarization.

``SPEECH_PROVIDER`` picks the engine: Google Cloud Speech-to-Text V2 (Chirp 3,
the default) or Amazon Transcribe (``app/processing/speech_transcribe.py``).
Either gives words with times and native speaker tags; the rest is shared, with Gemini-based content re-diarization as a refinement
step. Returns a single formatted transcript suitable for the
`document_feature_response` `transcript` field — e.g.::

    [00:00] Speaker A: Hello, can you hear me?
    [00:03] Speaker B: Yes, what do you want now?

Public entry point: ``await transcribe_audio(file_path)``.
The sync GCP/ffmpeg pipeline is run via ``asyncio.to_thread`` so it does not
block the event loop.

Adapted from the reference Streamlit project at /project/chirp_audio.py.
ffmpeg must be installed on PATH; pyannote / torch are optional and used
only as a diarization fallback when GCS-backed BatchRecognize is unavailable.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
import warnings
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

from loguru import logger

from app.utils.redact import chars

from app.ai.usage import record_stt_seconds
from app.core.config import settings

try:
    from google.api_core.client_options import ClientOptions
    from google.api_core.exceptions import (
        GoogleAPICallError,
        ServiceUnavailable,
        Unauthenticated,
    )
    from google.cloud.speech_v2 import SpeechClient as SpeechV2Client
    from google.cloud.speech_v2.types import cloud_speech

    _SPEECH_AVAILABLE = True
except Exception as _e:  # pragma: no cover - import-time guard only
    SpeechV2Client = None  # type: ignore[assignment]
    cloud_speech = None  # type: ignore[assignment]
    ClientOptions = None  # type: ignore[assignment]
    GoogleAPICallError = Exception  # type: ignore[assignment]
    ServiceUnavailable = Exception  # type: ignore[assignment]
    Unauthenticated = Exception  # type: ignore[assignment]
    _SPEECH_AVAILABLE = False
    _SPEECH_IMPORT_ERROR = str(_e)
else:
    _SPEECH_IMPORT_ERROR = ""

# Optional voice diarization fallback (only loaded if HUGGINGFACE_TOKEN is set).
try:
    import torch  # type: ignore

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r".*torchcodec is not installed correctly.*",
            category=UserWarning,
        )
        from pyannote.audio import Pipeline as PyannotePipeline  # type: ignore
except Exception:  # pragma: no cover
    torch = None  # type: ignore[assignment]
    PyannotePipeline = None  # type: ignore[assignment]


# ── Constants ─────────────────────────────────────────────────────────────────
DEFAULT_LANGUAGE_CODES = [
    "en-IN", "hi-IN", "as-IN", "bn-IN", "gu-IN", "kn-IN",
    "ml-IN", "mr-IN", "or-IN", "pa-Guru-IN", "ta-IN", "te-IN",
]
DIARIZATION_SUPPORTED_LANGUAGES: frozenset[str] = frozenset({
    "cmn-Hans-CN", "de-DE", "en-GB", "en-IN", "en-US",
    "es-ES", "es-US", "fr-CA", "fr-FR", "hi-IN",
    "it-IT", "ja-JP", "ko-KR", "pt-BR",
})
CHUNK_TARGET_SECONDS = 40.0
CHUNK_OVERLAP_SECONDS = 1.5
MIN_SILENCE_SECONDS = 0.6
MIN_CHUNK_SECONDS = 12.0
SILENCE_NOISE_THRESHOLD_DB = -35
DEFAULT_CHIRP_REGION = "us"
# Chirp 3 BatchRecognize rejects any file longer than this with INVALID_ARGUMENT
# ("Only audio files up to 20 minutes long are supported for BatchRecognize").
BATCH_MAX_FILE_SECONDS = 20 * 60
# Windowed sample format: every window clip is cut to PCM16 mono 16 kHz.
_WINDOW_SAMPLE_RATE = 16000
_PYANNOTE_PIPELINE = None


class TranscriptionCancelled(Exception):
    """The awaiting task was cancelled (Stop, purge, disconnect)."""


class AudioTooLongError(RuntimeError):
    """The recording exceeds ``audio_max_duration_minutes``."""


class SpeakerRangeRejected(RuntimeError):
    """Chirp 3 refused the requested diarization speaker range (INVALID_ARGUMENT
    naming speakers or diarization). The caller retries once at a lower maximum
    rather than falling back to chunked Recognize under a refused range."""


# Set by ``_sync_transcribe`` in the worker thread's own context copy, so each
# transcription sees only its own event. Window workers inherit it through
# ``contextvars.copy_context``.
_CANCEL_EVENT: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "audio_cancel_event", default=None
)


def _raise_if_cancelled() -> None:
    """Checkpoint between paid calls: a thread cannot be cancelled from asyncio,
    so long loops poll this and stop at the next step boundary."""
    event = _CANCEL_EVENT.get()
    if event is not None and event.is_set():
        raise TranscriptionCancelled("audio transcription cancelled")


# ── Dataclasses ───────────────────────────────────────────────────────────────
@dataclass
class PreparedAudio:
    path: str
    sample_rate_hertz: int
    channel_count: int
    cleanup_path: Optional[str] = None


@dataclass
class SpeakerSegment:
    speaker_tag: int
    text: str
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    speaker_label: Optional[str] = None  # "Speaker A", "Speaker B", ...
    inferred_role: Optional[str] = None


@dataclass
class RoleInference:
    role_by_speaker: dict[int, str]
    confidence_by_speaker: dict[int, int]
    evidence_by_speaker: dict[int, list[str]]
    detected_roles: list[str]


@dataclass
class RecognizedWord:
    speaker_tag: int
    word: str
    start_time: Optional[float]
    end_time: Optional[float]


@dataclass
class TranscriptResult:
    raw_transcript: str
    detected_languages: list[str]
    words: list[RecognizedWord]
    timed_turns: Optional[list[dict]] = None
    speaker_source: str = "diarization"
    # False when the tags come from chunked Recognize, whose per-chunk tags are
    # aligned across chunks and drift; the speaker count is then not trusted.
    native_tags_reliable: bool = True
    # The diarization maximum Chirp accepted (audio_max_speakers, or
    # audio_max_speakers_retry after a rejected range). None = not recorded.
    max_speakers_used: Optional[int] = None


@dataclass
class AudioChunk:
    path: str
    start_time: float
    end_time: float
    keep_start: float
    keep_end: float


@dataclass
class AudioTranscriptionResult:
    """Return value of the public ``transcribe_audio`` API."""

    success: bool
    transcript: str = ""  # Formatted: "[MM:SS] Speaker A: text\n..."
    raw_transcript: str = ""
    segments: list[dict[str, Any]] = field(default_factory=list)
    detected_languages: list[str] = field(default_factory=list)
    speaker_source: str = ""
    error: Optional[str] = None
    duration_seconds: Optional[float] = None


# ── Model helpers ─────────────────────────────────────────────────────────────
# Text-only calls over the transcript (diarization, speaker roles, Hinglish
# transliteration). They run inside the asyncio.to_thread transcription worker,
# so they go through gemini_client.generate_sync: routed per task like every
# other call (LLM_ROUTES keys "audio_diarization" / "audio_transliteration"),
# bounded by the request timeout, logged as llm_call and billed to the scope
# that started the transcription.
_TASK_DIARIZATION = "audio_diarization"
_TASK_TRANSLITERATION = "audio_transliteration"


def _gemini_configured() -> bool:
    """Whether a model can serve the audio calls (name kept for callers)."""
    from app.ai.gemini_client import gemini_client

    return gemini_client.is_available()


def _extract_json_object(text: str) -> Optional[dict | list]:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = re.search(r"(\{.*\}|\[.*\])", text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def _coerce_valid_json_text(raw: str) -> Optional[str]:
    text = (raw or "").strip()
    if not text:
        return None
    if "```" in text:
        match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.I)
        if match:
            text = match.group(1).strip()
    candidate = _extract_json_object(text)
    if candidate is not None:
        return json.dumps(candidate)
    text = re.sub(r",\s*([\]}])", r"\1", text)
    try:
        json.loads(text)
        return text
    except json.JSONDecodeError:
        return None


def _generate_model_text(
    prompt: str, *, max_output_tokens: int, json_mode: bool, task: str
) -> Optional[str]:
    """One blocking model call from the transcription worker thread. Returns
    None when the call fails or yields no text."""
    from app.ai.gemini_client import gemini_client, is_generation_error

    # JSON callers repair truncated arrays themselves (_try_repair_truncated_json_array)
    # from the FULL text; a model repair round only sees a preview of it.
    kwargs: dict = (
        {"response_mime_type": "application/json", "repair_json": False} if json_mode else {}
    )
    text = gemini_client.generate_sync(
        prompt, temperature=0.0, max_tokens=max_output_tokens, task=task, **kwargs
    )
    if is_generation_error(text):
        logger.warning("Audio model call failed ({}): {}", task, (text or "")[:200])
        return None
    text = (text or "").strip()
    return text or None


def _generate_gemini_json_raw(
    prompt: str, *, max_output_tokens: int = 2048, task: str = _TASK_DIARIZATION
) -> Optional[str]:
    """Run a JSON-mode model call and return the response text.
    Returns None only when the call itself fails or yields no text.

    Use this when callers want a chance to repair a truncated response that
    ``_generate_gemini_json`` would discard wholesale.
    """
    if not _gemini_configured():
        logger.warning("Audio JSON call skipped: no model configured")
        return None
    text = _generate_model_text(
        prompt, max_output_tokens=max_output_tokens, json_mode=True, task=task
    )
    if not text:
        logger.warning("Audio JSON call returned empty text")
    return text


def _generate_gemini_json(prompt: str, *, max_output_tokens: int = 2048) -> Optional[dict]:
    """Run a JSON-mode model call. Returns None on any failure."""
    text = _generate_gemini_json_raw(prompt, max_output_tokens=max_output_tokens)
    if not text:
        return None
    valid = _coerce_valid_json_text(text)
    if not valid:
        logger.warning(
            "Audio Gemini JSON response not valid JSON (preview={!r})", chars(text)
        )
        return None
    obj = _extract_json_object(valid)
    if not isinstance(obj, dict):
        logger.warning(
            "Audio Gemini JSON response was not an object (got {})", type(obj).__name__
        )
        return None
    return obj


def _generate_gemini_plaintext_raw(
    prompt: str, *, max_output_tokens: int = 4096
) -> Optional[str]:
    """Run a model call WITHOUT JSON mode and return the raw text response.

    Used by the Hinglish backstop. Plain-text mode has two advantages over
    JSON mode for guaranteed transliteration coverage:
      1. No JSON wrapper to truncate. The response is just the converted
         text — even if the output cuts off mid-sentence, the part that
         arrived is USABLE Hinglish (not invalid syntax we throw away).
      2. Smaller response footprint per token — the model spends every
         token on actual content, not on structural punctuation.

    Returns None only when the call itself errors or yields no text.
    """
    if not _gemini_configured():
        return None
    return _generate_model_text(
        prompt, max_output_tokens=max_output_tokens, json_mode=False, task=_TASK_TRANSLITERATION
    )


def _generate_gemini_text(prompt: str, *, max_output_tokens: int = 128) -> Optional[str]:
    if not _gemini_configured():
        return None
    return _generate_model_text(
        prompt, max_output_tokens=max_output_tokens, json_mode=False, task=_TASK_DIARIZATION
    )


# ── Project + credentials resolution ──────────────────────────────────────────
# Cached so we resolve only once per process.
_RESOLVED_CREDENTIALS_PATH: Optional[str] = None
_CREDENTIALS_RESOLVED: bool = False


def _candidate_base_dirs() -> list[str]:
    bases: list[str] = []
    cwd = os.getcwd()
    if cwd:
        bases.append(cwd)
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if repo_root not in bases:
        bases.append(repo_root)
    return bases


def _is_service_account_json(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError, TypeError):
        return False
    return isinstance(obj, dict) and obj.get("type") == "service_account"


def _resolve_credentials_path() -> Optional[str]:
    """Locate the Speech-specific service-account JSON for Chirp 3 + GCS.

    Resolution order — first non-empty wins:
      1. ``settings.speech_google_application_credentials`` /
         ``SPEECH_GOOGLE_APPLICATION_CREDENTIALS`` env var.
      2. ``settings.google_application_credentials`` /
         ``GOOGLE_APPLICATION_CREDENTIALS`` env var (the OCR fallback —
         only useful if that SA also has Speech permissions).

    Relative paths are resolved against cwd then the repo root.
    The resolved path is **not** written back to ``os.environ`` — credentials
    are passed explicitly to ``SpeechV2Client`` / GCS ``Client`` so the OCR
    path keeps using its own ``GOOGLE_APPLICATION_CREDENTIALS``.
    """
    global _RESOLVED_CREDENTIALS_PATH, _CREDENTIALS_RESOLVED
    if _CREDENTIALS_RESOLVED:
        return _RESOLVED_CREDENTIALS_PATH

    raw_candidates = [
        getattr(settings, "speech_google_application_credentials", None),
        os.getenv("SPEECH_GOOGLE_APPLICATION_CREDENTIALS"),
        settings.google_application_credentials,
        os.getenv("GOOGLE_APPLICATION_CREDENTIALS"),
    ]
    bases = _candidate_base_dirs()

    resolved: Optional[str] = None
    for raw in raw_candidates:
        if not raw:
            continue
        candidates: list[str] = []
        if os.path.isabs(raw):
            candidates.append(raw)
        else:
            candidates.extend(os.path.join(base, raw) for base in bases)
        for cand in candidates:
            if os.path.exists(cand) and _is_service_account_json(cand):
                resolved = os.path.abspath(cand)
                break
        if resolved:
            break

    if resolved:
        logger.info("Audio: using Speech service account at {}", resolved)
    else:
        logger.warning(
            "Audio: no Speech service-account JSON resolved. Set "
            "SPEECH_GOOGLE_APPLICATION_CREDENTIALS in .env or pass an absolute "
            "path. Falling back to Application Default Credentials, which will "
            "fail if gcloud user creds are expired."
        )

    _RESOLVED_CREDENTIALS_PATH = resolved
    _CREDENTIALS_RESOLVED = True
    return resolved


def _load_service_account_credentials():
    """Return a ``service_account.Credentials`` for the resolved path, or None."""
    path = _resolve_credentials_path()
    if not path:
        return None
    try:
        from google.oauth2 import service_account  # type: ignore
    except ImportError:
        return None
    try:
        return service_account.Credentials.from_service_account_file(path)
    except Exception as exc:  # pragma: no cover - propagates via client error
        logger.warning("Audio: failed to load service-account credentials: {}", exc)
        return None


def _resolve_project_id() -> Optional[str]:
    candidate = (
        os.getenv("GOOGLE_CLOUD_PROJECT")
        or settings.gcp_project_id
        or os.getenv("GCP_PROJECT_ID")
    )
    if candidate:
        return candidate
    creds_path = _resolve_credentials_path()
    if not creds_path:
        return None
    try:
        with open(creds_path, "r", encoding="utf-8") as fh:
            return json.load(fh).get("project_id")
    except (OSError, ValueError, TypeError):
        return None


def _get_gcs_bucket() -> Optional[str]:
    """Return the GCS bucket name for temporary audio storage, or None."""
    bucket = (
        getattr(settings, "gcs_bucket_name", None)
        or os.getenv("GCS_BUCKET_NAME")
        or os.getenv("GOOGLE_CLOUD_BUCKET")
        or ""
    )
    return bucket.strip() or None


# ── ffmpeg + WAV preparation ──────────────────────────────────────────────────
def _ffmpeg_env() -> dict:
    env = os.environ.copy()
    # Keep system ffmpeg from being shadowed by Conda-shipped libs.
    for key in ("LD_LIBRARY_PATH", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH"):
        env.pop(key, None)
    return env


def _convert_audio_to_pcm_wav(input_audio_file: str) -> str:
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        raise RuntimeError(
            "ffmpeg is not installed on PATH. Install ffmpeg or supply a 16-bit PCM WAV."
        )

    with tempfile.NamedTemporaryFile(
        prefix="chirp_pcm16_", suffix=".wav", delete=False
    ) as temp_file:
        output_path = temp_file.name

    cmd = [
        ffmpeg_path, "-y", "-i", input_audio_file,
        "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", output_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, env=_ffmpeg_env())
    if result.returncode != 0:
        try:
            os.remove(output_path)
        except OSError:
            pass
        raise RuntimeError(
            "ffmpeg conversion failed. stderr:\n"
            f"{result.stderr.strip() or 'No stderr output from ffmpeg.'}"
        )
    return output_path


def _prepare_audio_for_recognition(audio_file: str) -> PreparedAudio:
    cleanup_path: Optional[str] = None
    prepared_path = audio_file

    needs_conversion = not audio_file.lower().endswith(".wav")
    if not needs_conversion:
        try:
            with wave.open(audio_file, "rb") as wav_file:
                needs_conversion = (
                    wav_file.getcomptype() != "NONE"
                    or wav_file.getsampwidth() != 2
                    or wav_file.getframerate() != 16000
                    or wav_file.getnchannels() != 1
                )
        except wave.Error:
            needs_conversion = True

    if needs_conversion:
        logger.info("Audio: normalising input with ffmpeg  PCM16 mono 16kHz")
        prepared_path = _convert_audio_to_pcm_wav(audio_file)
        cleanup_path = prepared_path

    with wave.open(prepared_path, "rb") as wav_file:
        return PreparedAudio(
            path=prepared_path,
            sample_rate_hertz=wav_file.getframerate(),
            channel_count=wav_file.getnchannels(),
            cleanup_path=cleanup_path,
        )


def _wav_duration_seconds(audio_file: str) -> float:
    with wave.open(audio_file, "rb") as wav_file:
        return wav_file.getnframes() / float(wav_file.getframerate())


def _probe_duration_seconds(audio_file: str) -> Optional[float]:
    """Duration of any ffmpeg-readable file, without decoding it. None if unknown."""
    if audio_file.lower().endswith(".wav"):
        try:
            return _wav_duration_seconds(audio_file)
        except (wave.Error, EOFError, OSError):
            pass
    ffprobe_path = shutil.which("ffprobe")
    if not ffprobe_path:
        return None
    cmd = [
        ffprobe_path, "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        audio_file,
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, env=_ffmpeg_env(), timeout=120, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Audio: ffprobe could not read duration: {}", exc)
        return None
    if result.returncode != 0:
        return None
    try:
        value = float(result.stdout.strip())
    except ValueError:
        return None
    return value if value > 0 else None


def _enforce_duration_cap(duration_seconds: Optional[float]) -> None:
    """Reject a recording over the configured cap before any paid call."""
    cap_minutes = float(getattr(settings, "audio_max_duration_minutes", 0) or 0)
    if duration_seconds is None or cap_minutes <= 0:
        return
    if duration_seconds > cap_minutes * 60:
        raise AudioTooLongError(
            f"audio_too_long: {duration_seconds / 60:.0f} min exceeds the "
            f"{cap_minutes:.0f} min limit (AUDIO_MAX_DURATION_MINUTES)"
        )


@dataclass
class AudioWindow:
    """One recognition job's slice of a long recording, in seconds.

    ``start_time``/``end_time`` is the audio sent to the recognizer, which
    overlaps the neighbouring windows; ``keep_start``/``keep_end`` is the
    non-overlapping part whose words this window contributes.
    """

    start_time: float
    end_time: float
    keep_start: float
    keep_end: float


def _plan_batch_windows(
    duration_seconds: float,
    split_points: list[float],
    *,
    window_seconds: float,
    overlap_seconds: float,
    max_file_seconds: float = BATCH_MAX_FILE_SECONDS,
) -> list[AudioWindow]:
    """Cut ``[0, duration]`` into windows no longer than ``window_seconds``.

    Each cut lands on the last pause in the final quarter of the allowed span,
    so a sentence is rarely split; with no pause there it is a hard cut, and
    the overlap still lets both sides see the words around it.
    """
    window_seconds = min(float(window_seconds), float(max_file_seconds))
    overlap_seconds = max(0.0, float(overlap_seconds))
    core_max = window_seconds - 2 * overlap_seconds
    if core_max < 60.0:
        raise ValueError(
            "audio_batch_window_seconds must exceed 2 * audio_window_overlap_seconds + 60"
        )
    core_min = core_max * 0.75
    windows: list[AudioWindow] = []
    cursor = 0.0
    while cursor < duration_seconds - 1e-6:
        hard_end = cursor + core_max
        if hard_end >= duration_seconds:
            end = duration_seconds
        else:
            pauses = [p for p in split_points if cursor + core_min <= p <= hard_end]
            end = pauses[-1] if pauses else hard_end
        windows.append(
            AudioWindow(
                start_time=max(0.0, cursor - overlap_seconds),
                end_time=min(duration_seconds, end + overlap_seconds),
                keep_start=cursor,
                keep_end=end,
            )
        )
        cursor = end
    return windows


def _detect_silence_split_points(audio_file: str) -> list[float]:
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        return []
    cmd = [
        ffmpeg_path, "-i", audio_file,
        "-af",
        f"silencedetect=noise={SILENCE_NOISE_THRESHOLD_DB}dB:d={MIN_SILENCE_SECONDS}",
        "-f", "null", "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, env=_ffmpeg_env())
    output = f"{result.stdout}\n{result.stderr}"
    silence_starts = [float(v) for v in re.findall(r"silence_start: ([0-9.]+)", output)]
    silence_ends = [float(v) for v in re.findall(r"silence_end: ([0-9.]+)", output)]
    points: list[float] = []
    for start, end in zip(silence_starts, silence_ends):
        if end > start:
            points.append((start + end) / 2.0)
    return sorted(points)


def _build_chunk_ranges(
    duration_seconds: float, split_points: list[float]
) -> list[tuple[float, float]]:
    ranges: list[tuple[float, float]] = []
    cursor = 0.0
    while cursor < duration_seconds:
        target_end = min(duration_seconds, cursor + CHUNK_TARGET_SECONDS)
        min_end = min(duration_seconds, cursor + MIN_CHUNK_SECONDS)
        candidates = [p for p in split_points if min_end <= p <= target_end]
        if candidates:
            chunk_end = candidates[-1]
        elif target_end < duration_seconds:
            future = [p for p in split_points if target_end < p <= target_end + 8.0]
            chunk_end = future[0] if future else target_end
        else:
            chunk_end = duration_seconds
        if chunk_end <= cursor:
            chunk_end = min(duration_seconds, cursor + CHUNK_TARGET_SECONDS)
        ranges.append((cursor, chunk_end))
        cursor = chunk_end
    return ranges


def _extract_wav_clip(source_audio: str, output_path: str, start_time: float, end_time: float) -> None:
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        raise RuntimeError("ffmpeg is required to extract chunked audio clips.")
    cmd = [
        ffmpeg_path, "-y",
        "-ss", f"{start_time:.3f}",
        "-to", f"{end_time:.3f}",
        "-i", source_audio,
        "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", output_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, env=_ffmpeg_env())
    if result.returncode != 0:
        raise RuntimeError(
            "ffmpeg chunk extraction failed. stderr:\n"
            f"{result.stderr.strip() or 'No stderr output from ffmpeg.'}"
        )


def _split_pcm_wav_by_silence(audio_file: str) -> tuple[list[AudioChunk], str]:
    duration_seconds = _wav_duration_seconds(audio_file)
    split_points = _detect_silence_split_points(audio_file)
    base_ranges = _build_chunk_ranges(duration_seconds, split_points)

    output_dir = tempfile.mkdtemp(prefix="chirp_chunks_")
    chunks: list[AudioChunk] = []
    for index, (base_start, base_end) in enumerate(base_ranges):
        chunk_start = max(0.0, base_start - (0.0 if index == 0 else CHUNK_OVERLAP_SECONDS))
        chunk_end = min(
            duration_seconds,
            base_end + (0.0 if index == len(base_ranges) - 1 else CHUNK_OVERLAP_SECONDS),
        )
        chunk_path = os.path.join(output_dir, f"chunk_{index:04d}.wav")
        _extract_wav_clip(audio_file, chunk_path, chunk_start, chunk_end)
        chunks.append(
            AudioChunk(
                path=chunk_path,
                start_time=chunk_start,
                end_time=chunk_end,
                keep_start=base_start,
                keep_end=base_end,
            )
        )
    return chunks, output_dir


# ── Speech-to-Text V2 plumbing ────────────────────────────────────────────────
def _duration_to_seconds(duration: object) -> Optional[float]:
    if duration is None:
        return None
    seconds = getattr(duration, "seconds", 0)
    nanos = getattr(duration, "nanos", 0)
    try:
        return float(seconds) + float(nanos) / 1_000_000_000
    except (TypeError, ValueError):
        return None


def _parse_speaker_label(label: str) -> int:
    if not label:
        return 0
    try:
        val = int(label)
        return max(0, val)
    except ValueError:
        pass
    match = re.search(r"(\d+)$", label)
    if match:
        n = int(match.group(1))
        if re.match(r"(?i)speaker[_-]?\d+$", label):
            return n + 1
        return n if n > 0 else 1
    return 0


def _v2_response_to_transcript_result(response, time_offset: float = 0.0) -> TranscriptResult:
    detected_languages: list[str] = []
    raw_lines: list[str] = []
    diarized_words: list[RecognizedWord] = []

    for result in getattr(response, "results", []):
        language_code = getattr(result, "language_code", "") or ""
        if language_code and language_code not in detected_languages:
            detected_languages.append(language_code)
        alternatives = getattr(result, "alternatives", [])
        if not alternatives:
            continue
        transcript = (getattr(alternatives[0], "transcript", "") or "").strip()
        if transcript:
            raw_lines.append(transcript)

    for result in getattr(response, "results", []):
        alternatives = getattr(result, "alternatives", [])
        if not alternatives:
            continue
        for word_info in getattr(alternatives[0], "words", []):
            token = (getattr(word_info, "word", "") or "").strip()
            if not token:
                continue
            speaker_label = str(getattr(word_info, "speaker_label", "") or "").strip()
            speaker_tag_raw = getattr(word_info, "speaker_tag", 0)
            speaker_tag = (
                _parse_speaker_label(speaker_label)
                if speaker_label
                else int(speaker_tag_raw or 0)
            )
            start_time = _duration_to_seconds(getattr(word_info, "start_offset", None))
            end_time = _duration_to_seconds(getattr(word_info, "end_offset", None))
            diarized_words.append(
                RecognizedWord(
                    speaker_tag=speaker_tag,
                    word=token,
                    start_time=None if start_time is None else start_time + time_offset,
                    end_time=None if end_time is None else end_time + time_offset,
                )
            )

    # Chirp 3 BatchRecognize emits 0-indexed speaker IDs; shift to 1-indexed
    # (the rest of the pipeline treats tag 0 as "untagged").
    if diarized_words and min(w.speaker_tag for w in diarized_words) == 0:
        diarized_words = [
            RecognizedWord(
                speaker_tag=w.speaker_tag + 1,
                word=w.word,
                start_time=w.start_time,
                end_time=w.end_time,
            )
            for w in diarized_words
        ]

    return TranscriptResult(
        raw_transcript="\n".join(raw_lines),
        detected_languages=detected_languages,
        words=diarized_words,
    )


def _v2_batch_response_to_transcript_result(
    batch_response, time_offset: float = 0.0
) -> TranscriptResult:
    for file_result in getattr(batch_response, "results", {}).values():
        if file_result is None:
            continue
        error = getattr(file_result, "error", None)
        if error and getattr(error, "code", 0) != 0:
            raise RuntimeError(
                f"BatchRecognize file error (code {error.code}): "
                f"{getattr(error, 'message', str(error))}"
            )
        transcript_response = getattr(file_result, "transcript", None)
        if transcript_response is not None:
            return _v2_response_to_transcript_result(transcript_response, time_offset=time_offset)
    return TranscriptResult(raw_transcript="", detected_languages=[], words=[])


def _render_text_from_words(words: list[RecognizedWord]) -> str:
    if not words:
        return ""
    parts: list[str] = []
    previous_end: Optional[float] = None
    sentence_break = re.compile(r"[.!?]['\"]?$")
    for word in sorted(words, key=lambda w: ((w.start_time or 0.0), (w.end_time or 0.0))):
        token = word.word.strip()
        if not token:
            continue
        if parts:
            if previous_end is not None and word.start_time is not None and (word.start_time - previous_end) > 1.0:
                parts.append("\n")
            elif sentence_break.search(parts[-1]):
                parts.append(" ")
            elif re.match(r"^[,.;:!?)]", token):
                pass
            else:
                parts.append(" ")
        parts.append(token)
        previous_end = word.end_time if word.end_time is not None else previous_end
    return "".join(parts).strip()


def _build_timed_turns(words: list[RecognizedWord]) -> list[dict]:
    turns: list[dict] = []
    for word in sorted(words, key=lambda w: ((w.start_time or 0.0), (w.end_time or 0.0))):
        token = word.word.strip()
        speaker_tag = int(word.speaker_tag or 0)
        if not token:
            continue
        start_time = word.start_time if word.start_time is not None else 0.0
        end_time = word.end_time if word.end_time is not None else start_time
        if (
            turns
            and turns[-1]["speaker_tag"] == speaker_tag
            and start_time - turns[-1]["end_time"] <= 0.9
        ):
            if re.match(r"^[,.;:!?)]", token):
                turns[-1]["text"] = f"{turns[-1]['text']}{token}"
            else:
                turns[-1]["text"] = f"{turns[-1]['text']} {token}".strip()
            turns[-1]["end_time"] = max(turns[-1]["end_time"], end_time)
        else:
            turns.append(
                {
                    "speaker_tag": speaker_tag if speaker_tag > 0 else 1,
                    "start_time": start_time,
                    "end_time": end_time,
                    "text": token,
                }
            )
    return turns


def _trim_words_to_window(
    words: list[RecognizedWord], keep_start: float, keep_end: float
) -> list[RecognizedWord]:
    trimmed: list[RecognizedWord] = []
    for word in words:
        start_time = word.start_time if word.start_time is not None else keep_start
        end_time = word.end_time if word.end_time is not None else start_time
        if end_time < keep_start or start_time > keep_end:
            continue
        trimmed.append(word)
    return trimmed


def _merge_text_with_overlap(existing_text: str, new_text: str) -> str:
    if not existing_text:
        return new_text
    if not new_text:
        return existing_text
    e = existing_text.strip()
    n = new_text.strip()
    if not n:
        return existing_text
    if n in e or e.endswith(n):
        return existing_text
    if n.startswith(e):
        return new_text
    sep = "\n" if not existing_text.endswith("\n") else ""
    return f"{existing_text}{sep}{n}"


def _merge_transcript_results(results: list[TranscriptResult]) -> TranscriptResult:
    detected_languages: list[str] = []
    merged_raw = ""
    words: list[RecognizedWord] = []
    for r in results:
        if r.raw_transcript:
            merged_raw = _merge_text_with_overlap(merged_raw, r.raw_transcript)
        for code in r.detected_languages:
            if code not in detected_languages:
                detected_languages.append(code)
        words.extend(r.words)
    timed_turns = _build_timed_turns(words)
    rebuilt = _render_text_from_words(words)
    if rebuilt:
        merged_raw = rebuilt
    return TranscriptResult(
        raw_transcript=merged_raw.strip(),
        detected_languages=detected_languages,
        words=words,
        timed_turns=timed_turns,
    )


def _align_speakers_across_chunks(
    chunk_word_lists: list[list[RecognizedWord]],
    keep_windows: list[tuple[float, float]],
) -> list[RecognizedWord]:
    """Re-map per-chunk speaker tags to globally consistent ones."""
    if not chunk_word_lists:
        return []
    all_words: list[RecognizedWord] = []
    global_counter = 0
    local_to_global: dict[tuple[int, int], int] = {}

    for chunk_idx, (words, (keep_start, _keep_end)) in enumerate(
        zip(chunk_word_lists, keep_windows)
    ):
        if not words:
            continue
        local_tags = sorted({w.speaker_tag for w in words if w.speaker_tag > 0})
        if not local_tags:
            all_words.extend(words)
            continue

        if chunk_idx == 0 or not all_words:
            for tag in local_tags:
                global_counter += 1
                local_to_global[(chunk_idx, tag)] = global_counter
        else:
            overlap_floor = keep_start - CHUNK_OVERLAP_SECONDS * 2
            prev_overlap = [
                w for w in all_words
                if w.start_time is not None and w.start_time >= overlap_floor
            ]
            curr_overlap = [
                w for w in words
                if w.start_time is not None and w.start_time < keep_start
            ]
            pair_votes: dict[tuple[int, int], int] = {}
            for cw in curr_overlap:
                if not prev_overlap:
                    break
                ct = cw.start_time or 0.0
                best = min(prev_overlap, key=lambda pw: abs((pw.start_time or 0.0) - ct))
                if abs((best.start_time or 0.0) - ct) < 0.8:
                    pair_votes[(cw.speaker_tag, best.speaker_tag)] = (
                        pair_votes.get((cw.speaker_tag, best.speaker_tag), 0) + 1
                    )
            new_map: dict[int, int] = {}
            assigned: set[int] = set()
            for (local_tag, global_tag), _ in sorted(
                pair_votes.items(), key=lambda x: x[1], reverse=True
            ):
                if local_tag not in new_map and global_tag not in assigned:
                    new_map[local_tag] = global_tag
                    assigned.add(global_tag)
            for tag in local_tags:
                if tag not in new_map:
                    global_counter += 1
                    new_map[tag] = global_counter
                local_to_global[(chunk_idx, tag)] = new_map[tag]

        for w in words:
            g = local_to_global.get((chunk_idx, w.speaker_tag), w.speaker_tag)
            all_words.append(
                RecognizedWord(
                    speaker_tag=g, word=w.word,
                    start_time=w.start_time, end_time=w.end_time,
                )
            )
    return sorted(all_words, key=lambda w: ((w.start_time or 0.0), (w.end_time or 0.0)))


def _gcs_client(project_id: str):
    from google.cloud import storage as gcs  # type: ignore

    creds = _load_service_account_credentials()
    if creds is not None:
        return gcs.Client(project=project_id, credentials=creds)
    return gcs.Client(project=project_id)


def _upload_to_gcs_temp(bucket_name: str, local_path: str, project_id: str) -> str:
    try:
        client = _gcs_client(project_id)
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "google-cloud-storage is required for GCS-backed BatchRecognize. "
            "Install it with: pip install google-cloud-storage"
        ) from exc

    bucket = client.bucket(bucket_name)
    blob_name = f"chirp_audio_temp/{uuid.uuid4().hex}.wav"
    blob = bucket.blob(blob_name)
    blob.upload_from_filename(local_path)
    return f"gs://{bucket_name}/{blob_name}"


def _delete_from_gcs(gcs_uri: str, project_id: str) -> None:
    try:
        client = _gcs_client(project_id)
    except ImportError:
        return
    without_scheme = gcs_uri[5:]
    bucket_name, _, blob_name = without_scheme.partition("/")
    try:
        client.bucket(bucket_name).blob(blob_name).delete()
    except Exception as exc:
        logger.debug("Could not delete temp GCS object {}: {}", gcs_uri, exc)


# gRPC code 13 = INTERNAL. Speech V2 BatchRecognize occasionally surfaces this
# as a transient per-file error; retrying with backoff usually clears it before
# we have to fall back to the slower chunked Recognize path.
_BATCH_RETRYABLE_CODES: frozenset[int] = frozenset({13, 14})  # INTERNAL, UNAVAILABLE
_BATCH_MAX_ATTEMPTS = 3
_BATCH_BACKOFF_SECONDS = (2.0, 5.0)  # delays before attempt 2, attempt 3


def _batch_error_code(exc: BaseException) -> Optional[int]:
    """Extract the gRPC code from either a wrapped RuntimeError or a Google API exception."""
    msg = str(exc)
    match = re.search(r"code\s+(\d+)", msg)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            pass
    code = getattr(exc, "code", None)
    if callable(code):
        try:
            value = code()
            return int(getattr(value, "value", value))
        except Exception:
            return None
    if isinstance(code, int):
        return code
    return None


def _is_speaker_range_rejection(exc: BaseException) -> bool:
    """True when ``exc`` is Chirp refusing the diarization speaker range.

    Matches INVALID_ARGUMENT only (gRPC code 3, as a per-file BatchRecognize
    error or a raised ``InvalidArgument``) whose text names speakers or
    diarization. Everything else, cancellation included, is not a rejection.
    """
    if isinstance(exc, SpeakerRangeRejected):
        return True
    if isinstance(exc, TranscriptionCancelled):
        return False
    grpc_code = getattr(exc, "grpc_status_code", None)
    invalid_argument = _batch_error_code(exc) == 3 or (
        getattr(grpc_code, "name", "") == "INVALID_ARGUMENT"
    )
    if not invalid_argument:
        return False
    text = str(exc).lower()
    return "speaker" in text or "diarization" in text


def _recognize_with_batch_chirp3_gcs(
    client,
    recognizer: str,
    config,
    prepared_audio: PreparedAudio,
    project_id: str,
    gcs_bucket: str,
) -> Optional[TranscriptResult]:
    try:
        duration = _wav_duration_seconds(prepared_audio.path)
    except Exception:
        duration = None
    if duration is not None and duration > BATCH_MAX_FILE_SECONDS:
        # Callers route long audio to the windowed path; this guard keeps a
        # future caller from paying for an upload BatchRecognize must reject.
        logger.warning(
            "Audio: {:.0f}s exceeds the BatchRecognize limit; skipping batch", duration
        )
        return None
    return _batch_recognize_wav(
        client, recognizer, config, prepared_audio.path, project_id, gcs_bucket
    )


def _batch_recognize_wav(
    client,
    recognizer: str,
    config,
    wav_path: str,
    project_id: str,
    gcs_bucket: str,
    *,
    time_offset: float = 0.0,
    label: str = "",
) -> Optional[TranscriptResult]:
    """One BatchRecognize job over one PCM16 WAV (at most 20 minutes).

    Returns None when the job fails or comes back empty; the caller decides
    the fallback. Raises ``SpeakerRangeRejected`` when Chirp refuses the
    diarization speaker range, so the caller can retry at a lower maximum
    instead of silently landing on chunked Recognize. The temp GCS object is
    always deleted.
    """
    import time

    gcs_uri: Optional[str] = None
    try:
        _raise_if_cancelled()
        logger.info(
            "Audio: uploading{} to gs://{}/chirp_audio_temp/ for BatchRecognize",
            f" {label}" if label else "",
            gcs_bucket,
        )
        gcs_uri = _upload_to_gcs_temp(gcs_bucket, wav_path, project_id)

        file_metadata = cloud_speech.BatchRecognizeFileMetadata(uri=gcs_uri)
        request = cloud_speech.BatchRecognizeRequest(
            recognizer=recognizer,
            config=config,
            files=[file_metadata],
            recognition_output_config=cloud_speech.RecognitionOutputConfig(
                inline_response_config=cloud_speech.InlineOutputConfig(),
            ),
        )

        last_exc: Optional[BaseException] = None
        # Cost basis: the audio duration of each job that actually processed
        # the file. It is recorded only once the job returns without a per-file
        # error: a rejected job (e.g. code 3, "too long") transcribed nothing,
        # and charging it overstated the case's spend by the full duration.
        # wav_path is always a normalised PCM16 WAV, so the duration is exact.
        billable_seconds = 0.0
        try:
            billable_seconds = _wav_duration_seconds(wav_path)
        except Exception as dur_exc:  # duration is for costing only
            logger.debug("Audio: could not read duration for cost metering: {}", dur_exc)
        for attempt in range(1, _BATCH_MAX_ATTEMPTS + 1):
            _raise_if_cancelled()
            try:
                operation = client.batch_recognize(request=request)
                batch_response = operation.result(timeout=900)
                result = _v2_batch_response_to_transcript_result(
                    batch_response, time_offset=time_offset
                )
                record_stt_seconds(billable_seconds)
                if result.words or result.raw_transcript:
                    logger.info(
                        "Audio: BatchRecognize{} with diarization succeeded (attempt {})",
                        f" {label}" if label else "",
                        attempt,
                    )
                    return result
                logger.warning(
                    "Audio: BatchRecognize{} returned empty result (attempt {})",
                    f" {label}" if label else "",
                    attempt,
                )
                return None
            except Exception as exc:
                last_exc = exc
                if _is_speaker_range_rejection(exc):
                    # Not billed (record_stt_seconds runs only after a clean
                    # job) and the temp object is still deleted (finally).
                    raise SpeakerRangeRejected(
                        "BatchRecognize rejected the diarization speaker range"
                    ) from exc
                code = _batch_error_code(exc)
                if code in _BATCH_RETRYABLE_CODES and attempt < _BATCH_MAX_ATTEMPTS:
                    delay = _BATCH_BACKOFF_SECONDS[attempt - 1]
                    logger.warning(
                        "Audio: BatchRecognize transient error code {} on attempt {} "
                        "({}); retrying in {}s",
                        code, attempt, exc, delay,
                    )
                    time.sleep(delay)
                    continue
                break

        logger.warning(
            "Audio: BatchRecognize{} via GCS failed ({})",
            f" {label}" if label else "",
            last_exc,
        )
        return None
    finally:
        if gcs_uri:
            _delete_from_gcs(gcs_uri, project_id)


def _normalise_token(word: str) -> str:
    return re.sub(r"[^\w]", "", (word or "").lower())


def _stitch_window_results(
    results: list[Optional[TranscriptResult]],
    windows: list[AudioWindow],
    *,
    min_speakers: int,
) -> list[RecognizedWord]:
    """Join per-window words into one timeline with consistent speaker tags.

    Each BatchRecognize job numbers its speakers independently. Neighbouring
    windows share ``2 * overlap`` seconds of audio, so the same word appears in
    both at (nearly) the same time; those pairs vote on which local tag is
    which global speaker. A speaker who is silent in the overlap is matched to
    a known speaker not otherwise claimed (most recently active first) once at
    least ``min_speakers`` are known, rather than minted as a new speaker.
    Words are then kept only from each window's own ``[keep_start, keep_end)``
    so nothing in an overlap is emitted twice.
    """
    stitched: list[RecognizedWord] = []
    last_active: dict[int, int] = {}  # global tag -> index of last window it spoke in
    next_global = 0
    prev_words: list[RecognizedWord] = []
    prev_window: Optional[AudioWindow] = None
    last_idx = len(windows) - 1

    for idx, (res, window) in enumerate(zip(results, windows)):
        words = list(res.words) if res is not None else []
        local_counts: dict[int, int] = {}
        for w in words:
            if w.speaker_tag > 0:
                local_counts[w.speaker_tag] = local_counts.get(w.speaker_tag, 0) + 1
        mapping: dict[int, int] = {}

        if local_counts and prev_words and prev_window is not None:
            ov_start, ov_end = window.start_time, prev_window.end_time
            prev_ov = [
                w for w in prev_words
                if w.speaker_tag > 0 and w.start_time is not None
                and ov_start <= w.start_time <= ov_end
            ]
            votes: dict[tuple[int, int], int] = {}
            for cw in words:
                if cw.speaker_tag <= 0 or cw.start_time is None:
                    continue
                if not (ov_start <= cw.start_time <= ov_end):
                    continue
                token = _normalise_token(cw.word)
                if not token:
                    continue
                best: Optional[RecognizedWord] = None
                best_gap = 0.75
                for pw in prev_ov:
                    gap = abs((pw.start_time or 0.0) - cw.start_time)
                    if gap < best_gap and _normalise_token(pw.word) == token:
                        best, best_gap = pw, gap
                if best is not None:
                    key = (cw.speaker_tag, best.speaker_tag)
                    votes[key] = votes.get(key, 0) + 1
            claimed: set[int] = set()
            for (local_tag, global_tag), _ in sorted(
                votes.items(), key=lambda kv: kv[1], reverse=True
            ):
                if local_tag not in mapping and global_tag not in claimed:
                    mapping[local_tag] = global_tag
                    claimed.add(global_tag)

        claimed_globals = set(mapping.values())
        spare = sorted(
            (g for g in last_active if g not in claimed_globals),
            key=lambda g: last_active[g],
            reverse=True,
        )
        for local_tag in sorted(local_counts, key=lambda t: local_counts[t], reverse=True):
            if local_tag in mapping:
                continue
            if spare and len(last_active) >= min_speakers:
                mapping[local_tag] = spare.pop(0)
            else:
                next_global += 1
                mapping[local_tag] = next_global

        remapped = [
            RecognizedWord(
                speaker_tag=mapping.get(w.speaker_tag, w.speaker_tag) if w.speaker_tag > 0 else 0,
                word=w.word,
                start_time=w.start_time,
                end_time=w.end_time,
            )
            for w in words
        ]
        for g in mapping.values():
            last_active[g] = idx
        for w in remapped:
            if w.start_time is None:
                stitched.append(w)
                continue
            in_keep = window.keep_start <= w.start_time < window.keep_end or (
                idx == last_idx and w.start_time >= window.keep_start
            )
            if in_keep:
                stitched.append(w)
        if remapped:
            prev_words = remapped
            prev_window = window

    return sorted(stitched, key=lambda w: ((w.start_time or 0.0), (w.end_time or 0.0)))


def _recognize_long_audio_windowed(
    client,
    recognizer: str,
    config,
    source_path: str,
    duration_seconds: float,
    project_id: str,
    gcs_bucket: str,
    *,
    min_speakers: int,
) -> TranscriptResult:
    """Transcribe a recording longer than BatchRecognize allows.

    The recording is cut at pauses into overlapping windows (each under the
    20-minute limit), cut straight from the source so the whole recording is
    never held as one WAV. Windows run as parallel BatchRecognize jobs; a
    window whose job fails falls back to chunked Recognize on that window
    only. A window that cannot be transcribed at all fails the whole
    transcription: a transcript silently missing twenty minutes is worse
    than an explicit failure the lawyer can retry with Reload.
    """

    def _recognize_clip(clip_path: str, time_offset: float, label: str) -> TranscriptResult:
        res = _batch_recognize_wav(
            client, recognizer, config, clip_path, project_id, gcs_bucket,
            time_offset=time_offset, label=label,
        )
        if res is not None and res.words:
            return res
        _raise_if_cancelled()
        return _recognize_chunked_with_chirp3_v2(
            client,
            recognizer,
            config,
            PreparedAudio(
                path=clip_path,
                sample_rate_hertz=_WINDOW_SAMPLE_RATE,
                channel_count=1,
            ),
            reason=f"BatchRecognize returned nothing for {label}",
            time_offset=time_offset,
        )

    return _transcribe_in_windows(
        source_path,
        duration_seconds,
        _recognize_clip,
        window_seconds=float(getattr(settings, "audio_batch_window_seconds", 1140.0)),
        min_speakers=min_speakers,
    )


def _transcribe_in_windows(
    source_path: str,
    duration_seconds: float,
    recognize_clip: Callable[[str, float, str], TranscriptResult],
    *,
    window_seconds: float,
    min_speakers: int,
    max_file_seconds: float = BATCH_MAX_FILE_SECONDS,
) -> TranscriptResult:
    """Cut a recording into overlapping windows, run ``recognize_clip(path,
    time_offset, label)`` on each in parallel and stitch the results. Any
    window that raises fails the whole transcription."""
    overlap_seconds = float(getattr(settings, "audio_window_overlap_seconds", 15.0))
    concurrency = max(1, int(getattr(settings, "audio_batch_concurrency", 4)))

    split_points = _detect_silence_split_points(source_path)
    windows = _plan_batch_windows(
        duration_seconds,
        split_points,
        window_seconds=window_seconds,
        overlap_seconds=overlap_seconds,
        max_file_seconds=max_file_seconds,
    )
    total = len(windows)
    logger.info(
        "Audio: {:.0f}s recording is longer than one {:.0f}s job; "
        "transcribing in {} windows (concurrency {})",
        duration_seconds, window_seconds, total, concurrency,
    )

    work_dir = tempfile.mkdtemp(prefix="audio_windows_")

    def _transcribe_window(index: int, window: AudioWindow) -> TranscriptResult:
        _raise_if_cancelled()
        label = f"window {index + 1}/{total}"
        clip_path = os.path.join(work_dir, f"window_{index:04d}.wav")
        _extract_wav_clip(source_path, clip_path, window.start_time, window.end_time)
        try:
            return recognize_clip(clip_path, window.start_time, label)
        finally:
            try:
                os.remove(clip_path)
            except OSError:
                pass

    results: list[Optional[TranscriptResult]] = []
    try:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            # Each worker runs in a copy of this thread's context, so STT cost
            # is billed to the case and logs keep their request_id, and the
            # cancel event reaches every window.
            futures = [
                pool.submit(contextvars.copy_context().run, _transcribe_window, i, w)
                for i, w in enumerate(windows)
            ]
            try:
                results = [f.result() for f in futures]
            except BaseException:
                for f in futures:
                    f.cancel()
                raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    # At least 2, so a default minimum of 1 does not change how windows are
    # matched: with 1, a speaker silent in the first overlap would be merged
    # into the only known speaker one window earlier than before.
    stitched = _stitch_window_results(results, windows, min_speakers=max(2, min_speakers))
    detected_languages: list[str] = []
    for r in results:
        for code in (r.detected_languages if r is not None else []):
            if code not in detected_languages:
                detected_languages.append(code)
    logger.info(
        "Audio: stitched {} windows into {} words, {} speakers",
        total, len(stitched), len({w.speaker_tag for w in stitched if w.speaker_tag > 0}),
    )
    return TranscriptResult(
        raw_transcript=_render_text_from_words(stitched),
        detected_languages=detected_languages,
        words=stitched,
        timed_turns=_build_timed_turns(stitched),
        # A window that fell back to chunked Recognize carries False.
        native_tags_reliable=all(r.native_tags_reliable for r in results if r is not None),
    )


def _recognize_chunked_with_chirp3_v2(
    client,
    recognizer: str,
    config,
    prepared_audio: PreparedAudio,
    *,
    reason: str = "no GCS bucket configured",
    time_offset: float = 0.0,
) -> TranscriptResult:
    logger.info("Audio: pause-aware chunking with Recognize ({})", reason)
    chunks, chunk_dir = _split_pcm_wav_by_silence(prepared_audio.path)
    chunk_results: list[TranscriptResult] = []
    chunk_word_lists: list[list[RecognizedWord]] = []
    keep_windows: list[tuple[float, float]] = []
    try:
        for chunk_idx, chunk in enumerate(chunks):
            _raise_if_cancelled()
            with open(chunk.path, "rb") as audio_handle:
                request = cloud_speech.RecognizeRequest(
                    recognizer=recognizer,
                    config=config,
                    content=audio_handle.read(),
                )
            try:
                response = client.recognize(request=request)
            except Exception as exc:
                if _is_speaker_range_rejection(exc):
                    # Every chunk would be refused the same way; skipping them
                    # all would return an empty recording.
                    raise SpeakerRangeRejected(
                        "Recognize rejected the diarization speaker range"
                    ) from exc
                logger.warning("Audio: Recognize failed for chunk {} ({}); skipping", chunk_idx, exc)
                continue
            # Cost: billed per chunk of submitted audio. CHUNK_OVERLAP_SECONDS is
            # added to both ends of each chunk in _split_pcm_wav_by_silence, so the
            # summed seconds legitimately exceed the file's wall-clock duration —
            # that is what Google bills, not a metering bug.
            record_stt_seconds(chunk.end_time - chunk.start_time)
            # time_offset places a window's chunks on the whole recording's clock.
            res = _v2_response_to_transcript_result(
                response, time_offset=time_offset + chunk.start_time
            )
            keep_start = time_offset + chunk.keep_start
            keep_end = time_offset + chunk.keep_end
            res.words = _trim_words_to_window(
                res.words, keep_start=keep_start, keep_end=keep_end
            )
            chunk_results.append(res)
            chunk_word_lists.append(res.words)
            keep_windows.append((keep_start, keep_end))
    finally:
        shutil.rmtree(chunk_dir, ignore_errors=True)

    aligned_words = _align_speakers_across_chunks(chunk_word_lists, keep_windows)
    if aligned_words:
        timed_turns = _build_timed_turns(aligned_words)
        return TranscriptResult(
            raw_transcript=_render_text_from_words(aligned_words),
            detected_languages=list(
                {
                    code
                    for r in chunk_results
                    for code in r.detected_languages
                }
            ),
            words=aligned_words,
            timed_turns=timed_turns,
            native_tags_reliable=False,
        )
    merged = _merge_transcript_results(chunk_results)
    merged.native_tags_reliable = False
    return merged


def _transcribe_offline_with_diarization(
    audio_file: str,
    project_id: Optional[str],
    language_codes: list[str],
    min_speakers: int,
    max_speakers: int,
    chirp_region: str,
    enable_denoiser: bool,
    duration_seconds: Optional[float] = None,
) -> TranscriptResult:
    if not _SPEECH_AVAILABLE:
        raise RuntimeError(
            f"google-cloud-speech is not installed: {_SPEECH_IMPORT_ERROR}"
        )

    project_id = project_id or _resolve_project_id()
    if not project_id:
        raise RuntimeError(
            "Missing Google Cloud project id. Set GCP_PROJECT_ID or GOOGLE_APPLICATION_CREDENTIALS."
        )
    if min_speakers < 1 or max_speakers < min_speakers:
        raise ValueError("Invalid diarization range.")

    diarization_langs = [lc for lc in language_codes if lc in DIARIZATION_SUPPORTED_LANGUAGES]
    if not diarization_langs:
        diarization_langs = language_codes[:1]
        logger.warning(
            "Audio: no requested languages support Chirp 3 diarization; falling back to '{}'",
            diarization_langs[0],
        )
    elif len(diarization_langs) > 3:
        diarization_langs = diarization_langs[:3]

    gcs_bucket = _get_gcs_bucket()
    window_limit = min(
        float(getattr(settings, "audio_batch_window_seconds", 1140.0)),
        float(BATCH_MAX_FILE_SECONDS),
    )
    if duration_seconds is None:
        duration_seconds = _probe_duration_seconds(audio_file)
    _enforce_duration_cap(duration_seconds)

    use_windows = bool(gcs_bucket) and duration_seconds is not None and (
        duration_seconds > window_limit
    )
    if use_windows:
        # Windows are cut straight from the source to PCM16 mono 16 kHz, so a
        # long recording is never converted into one multi-GB WAV.
        prepared_audio = PreparedAudio(
            path=audio_file, sample_rate_hertz=_WINDOW_SAMPLE_RATE, channel_count=1
        )
    else:
        prepared_audio = _prepare_audio_for_recognition(audio_file)
        if duration_seconds is None:
            # No ffprobe: the normalised WAV gives the exact duration.
            duration_seconds = _wav_duration_seconds(prepared_audio.path)
            try:
                _enforce_duration_cap(duration_seconds)
            except AudioTooLongError:
                if prepared_audio.cleanup_path:
                    try:
                        os.remove(prepared_audio.cleanup_path)
                    except OSError:
                        pass
                raise
            use_windows = bool(gcs_bucket) and duration_seconds > window_limit
    sa_credentials = _load_service_account_credentials()
    client_kwargs: dict = {
        "client_options": ClientOptions(
            api_endpoint=f"{chirp_region}-speech.googleapis.com"
        ),
    }
    if sa_credentials is not None:
        client_kwargs["credentials"] = sa_credentials
    client = SpeechV2Client(**client_kwargs)
    recognizer = f"projects/{project_id}/locations/{chirp_region}/recognizers/_"

    denoiser_cfg = None
    if enable_denoiser:
        try:
            denoiser_cfg = cloud_speech.DenoiserConfig(denoise_audio=True)
        except AttributeError:
            logger.debug("Audio: DenoiserConfig unavailable in installed google-cloud-speech")

    def _config_kwargs_for(max_count: int) -> dict:
        diarization_config = cloud_speech.SpeakerDiarizationConfig(
            min_speaker_count=max(1, min_speakers),
            max_speaker_count=max(min_speakers, max_count),
        )
        kwargs: dict = dict(
            explicit_decoding_config=cloud_speech.ExplicitDecodingConfig(
                encoding=cloud_speech.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=prepared_audio.sample_rate_hertz,
                audio_channel_count=prepared_audio.channel_count,
            ),
            language_codes=diarization_langs,
            model="chirp_3",
            features=cloud_speech.RecognitionFeatures(
                enable_automatic_punctuation=True,
                enable_word_time_offsets=True,
                diarization_config=diarization_config,
            ),
        )
        if denoiser_cfg is not None:
            kwargs["denoiser_config"] = denoiser_cfg
        return kwargs

    transcript_result: Optional[TranscriptResult] = None

    def _run(cfg) -> TranscriptResult:
        if use_windows:
            return _recognize_long_audio_windowed(
                client,
                recognizer,
                cfg,
                prepared_audio.path,
                float(duration_seconds),
                project_id,
                gcs_bucket,
                min_speakers=min_speakers,
            )
        reason = "no GCS bucket configured"
        if gcs_bucket:
            res = _recognize_with_batch_chirp3_gcs(
                client=client,
                recognizer=recognizer,
                config=cfg,
                prepared_audio=prepared_audio,
                project_id=project_id,
                gcs_bucket=gcs_bucket,
            )
            if res is not None:
                return res
            reason = "BatchRecognize failed or returned nothing"
        return _recognize_chunked_with_chirp3_v2(
            client=client,
            recognizer=recognizer,
            config=cfg,
            prepared_audio=prepared_audio,
            reason=reason,
        )

    def _attempt(config_kwargs: dict) -> TranscriptResult:
        try:
            return _run(cloud_speech.RecognitionConfig(**config_kwargs))
        except Unauthenticated as exc:
            raise RuntimeError(
                "Google auth failed (401) for Speech-to-Text V2. "
                "Verify service-account access and Speech API permissions."
            ) from exc
        except ServiceUnavailable:
            raise RuntimeError(
                "Google Speech service returned 503. Retry later."
            ) from None
        except GoogleAPICallError as exc:
            text = str(exc)
            if "invalid argument" in text.lower() and len(diarization_langs) > 1:
                primary = diarization_langs[0]
                logger.warning(
                    "Audio: Chirp 3 rejected language set; retrying with primary language '{}'",
                    primary,
                )
                retry_kwargs = {**config_kwargs, "language_codes": [primary]}
                return _run(cloud_speech.RecognitionConfig(**retry_kwargs))
            raise RuntimeError(f"Speech V2 Chirp 3 recognition failed: {exc}") from exc

    # At most two speaker ranges: the configured one, then once at the lower
    # retry maximum if Chirp refuses the first. SpeakerRangeRejected is not a
    # GoogleAPICallError, so the language-set retry above never sees it.
    retry_cap = int(getattr(settings, "audio_max_speakers_retry", 6))
    speaker_maxima = [max_speakers]
    retry_max = max(min_speakers, min(max_speakers, retry_cap))
    if retry_max < max_speakers:
        speaker_maxima.append(retry_max)
    used_max = max_speakers
    try:
        for attempt_no, max_count in enumerate(speaker_maxima):
            if attempt_no:
                _raise_if_cancelled()
                logger.warning(
                    "Audio: Chirp 3 rejected speaker range max {}; retrying with max {}",
                    speaker_maxima[attempt_no - 1], max_count,
                )
            try:
                transcript_result = _attempt(_config_kwargs_for(max_count))
            except SpeakerRangeRejected:
                if attempt_no + 1 < len(speaker_maxima):
                    continue
                # Fail rather than run chunked Recognize under a range we know
                # is refused: transcriptStatus "failed" lets the lawyer reload.
                raise RuntimeError(
                    f"Speech V2 Chirp 3 rejected the speaker range (max {max_count})"
                ) from None
            used_max = max_count
            break
    finally:
        if prepared_audio.cleanup_path and os.path.exists(prepared_audio.cleanup_path):
            try:
                os.remove(prepared_audio.cleanup_path)
            except OSError:
                pass

    if transcript_result is None:
        raise RuntimeError("Speech recognition did not return a response.")
    if transcript_result.words:
        timed_turns = _build_timed_turns(transcript_result.words)
        transcript_result.timed_turns = timed_turns
        rebuilt = _render_text_from_words(transcript_result.words)
        if rebuilt:
            transcript_result.raw_transcript = rebuilt
    transcript_result.max_speakers_used = used_max
    return transcript_result


def _transcribe_with_aws(
    audio_file: str,
    language_codes: list[str],
    min_speakers: int,
    max_speakers: int,
    duration_seconds: Optional[float] = None,
) -> TranscriptResult:
    """The Amazon Transcribe counterpart of ``_transcribe_offline_with_diarization``.

    Transcribe has no minimum speaker count and no chunked fallback: a failed
    job fails the transcription, which the lawyer can retry with Reload.
    """
    from app.processing.speech_transcribe import (
        MAX_FILE_SECONDS,
        transcribe_clip,
        unavailable_reason,
    )

    reason = unavailable_reason()
    if reason:
        raise RuntimeError(reason)
    if duration_seconds is None:
        duration_seconds = _probe_duration_seconds(audio_file)
    _enforce_duration_cap(duration_seconds)

    def _recognize_clip(clip_path: str, time_offset: float, label: str) -> TranscriptResult:
        _raise_if_cancelled()
        clip = transcribe_clip(
            clip_path,
            languages=language_codes,
            max_speakers=max_speakers,
            duration_seconds=_wav_duration_seconds(clip_path),
            time_offset=time_offset,
            check_cancelled=_raise_if_cancelled,
        )
        logger.info("Audio: Amazon Transcribe finished {} ({} words)", label, len(clip.words))
        return TranscriptResult(
            raw_transcript=clip.text,
            detected_languages=clip.languages,
            words=[RecognizedWord(w.speaker, w.text, w.start, w.end) for w in clip.words],
        )

    window_seconds = float(settings.transcribe_window_seconds)
    prepared: Optional[PreparedAudio] = None
    try:
        if duration_seconds is None:
            # No ffprobe: the normalised WAV gives the exact duration.
            prepared = _prepare_audio_for_recognition(audio_file)
            duration_seconds = _wav_duration_seconds(prepared.path)
            _enforce_duration_cap(duration_seconds)
        if duration_seconds > window_seconds:
            result = _transcribe_in_windows(
                audio_file, duration_seconds, _recognize_clip,
                window_seconds=window_seconds, min_speakers=min_speakers,
                max_file_seconds=MAX_FILE_SECONDS,
            )
        else:
            prepared = prepared or _prepare_audio_for_recognition(audio_file)
            result = _recognize_clip(prepared.path, 0.0, "recording")
    finally:
        if prepared and prepared.cleanup_path and os.path.exists(prepared.cleanup_path):
            try:
                os.remove(prepared.cleanup_path)
            except OSError:
                pass
    if result.words:
        result.timed_turns = _build_timed_turns(result.words)
        result.raw_transcript = _render_text_from_words(result.words) or result.raw_transcript
    result.max_speakers_used = max_speakers
    return result


# ── Speaker segments + diarization correction ────────────────────────────────
def _build_speaker_segments(transcript_result: TranscriptResult) -> list[SpeakerSegment]:
    if transcript_result.timed_turns:
        return [
            SpeakerSegment(
                speaker_tag=int(turn["speaker_tag"]),
                text=str(turn["text"]),
                start_time=float(turn["start_time"]),
                end_time=float(turn["end_time"]),
            )
            for turn in transcript_result.timed_turns
            if str(turn.get("text", "")).strip()
        ]
    segments: list[SpeakerSegment] = []
    for word_info in transcript_result.words:
        token = word_info.word.strip()
        speaker_tag = int(word_info.speaker_tag or 0)
        if not token or speaker_tag <= 0:
            continue
        if segments and segments[-1].speaker_tag == speaker_tag:
            segments[-1].text = f"{segments[-1].text} {token}".strip()
            segments[-1].end_time = word_info.end_time
        else:
            segments.append(
                SpeakerSegment(
                    speaker_tag=speaker_tag,
                    text=token,
                    start_time=word_info.start_time,
                    end_time=word_info.end_time,
                )
            )
    return segments


def _merge_consecutive_same_speaker(segments: list[SpeakerSegment]) -> list[SpeakerSegment]:
    merged: list[SpeakerSegment] = []
    for s in segments:
        if merged and merged[-1].speaker_tag == s.speaker_tag:
            merged[-1].text = f"{merged[-1].text} {s.text}".strip()
            merged[-1].end_time = s.end_time
        else:
            merged.append(
                SpeakerSegment(
                    speaker_tag=s.speaker_tag,
                    text=s.text,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    inferred_role=s.inferred_role,
                )
            )
    return merged


# A Gemini correction of reliable native tags (3+ speakers) may move at most
# this share of turns; more than that is a different diarization, not a fix.
_MAX_NATIVE_CORRECTION_SHARE = 0.25
# Near-silent false speakers (3+ speakers only): under this share of all words
# AND at most this many turns. Conservative; tune on real recordings.
_NEAR_SILENT_WORD_SHARE = 0.02
_NEAR_SILENT_MAX_TURNS = 2


def _distinct_tags(segments: list[SpeakerSegment]) -> set[int]:
    return {int(s.speaker_tag or 0) for s in segments}


def _merge_near_silent_speakers(
    segments: list[SpeakerSegment],
) -> tuple[list[SpeakerSegment], int]:
    """Fold near-silent false speakers into their neighbours.

    Runs only with 3 or more distinct speakers, and never merges below 2, so a
    two-person call is never reduced to one. A speaker is near-silent when it
    has under ``_NEAR_SILENT_WORD_SHARE`` of all words and at most
    ``_NEAR_SILENT_MAX_TURNS`` turns. Each of its turns takes the speaker of
    the previous turn (the next one for the opening turn). Returns the new
    segments and how many speakers were merged.
    """
    segments = _merge_consecutive_same_speaker(segments)
    merged = 0
    while len(_distinct_tags(segments)) > 2:
        words: dict[int, int] = {}
        turns: dict[int, int] = {}
        for seg in segments:
            tag = int(seg.speaker_tag or 0)
            words[tag] = words.get(tag, 0) + len((seg.text or "").split())
            turns[tag] = turns.get(tag, 0) + 1
        total_words = sum(words.values())
        if total_words <= 0:
            break
        candidates = [
            t for t in words
            if words[t] / total_words < _NEAR_SILENT_WORD_SHARE
            and turns[t] <= _NEAR_SILENT_MAX_TURNS
        ]
        if not candidates:
            break
        target = min(candidates, key=lambda t: (words[t], turns[t], t))
        for i, seg in enumerate(segments):
            if int(seg.speaker_tag or 0) != target:
                continue
            if i > 0:
                seg.speaker_tag = segments[i - 1].speaker_tag
            else:
                following = next(
                    (s for s in segments[1:] if int(s.speaker_tag or 0) != target), None
                )
                if following is not None:
                    seg.speaker_tag = following.speaker_tag
        segments = _merge_consecutive_same_speaker(segments)
        merged += 1
    return segments, merged


def _correct_native_tags(
    segments: list[SpeakerSegment], native_count: int, max_speakers: int
) -> Optional[list[SpeakerSegment]]:
    """Gemini correction of reliable native tags (3+ speakers).

    Accepted only when Gemini returns exactly ``native_count`` speakers that
    map one to one onto the native tags (majority vote per Gemini speaker) and
    it changes at most ``_MAX_NATIVE_CORRECTION_SHARE`` of turns. Corrected
    turns take the native tag their Gemini speaker maps to, so letters still
    follow the native first-appearance order. Returns None to keep the native
    tags as they are.
    """
    native = [int(s.speaker_tag or 0) for s in segments]
    assignments = _gemini_assign_utterances(
        [s.text for s in segments],
        speaker_count=native_count,
        max_speakers=max_speakers,
    )
    if not assignments:
        return None
    gemini: list[int] = []
    prev = assignments.get(0, 1)
    for i in range(len(segments)):
        prev = assignments.get(i, prev)
        gemini.append(prev)
    if len(set(gemini)) != native_count:
        logger.info(
            "Audio: correction pass returned {} speakers for {} native; keeping native tags",
            len(set(gemini)), native_count,
        )
        return None
    votes: dict[int, dict[int, int]] = {}
    for g, n in zip(gemini, native):
        votes.setdefault(g, {})
        votes[g][n] = votes[g].get(n, 0) + 1
    mapping = {
        g: max(counts, key=lambda n: (counts[n], -n)) for g, counts in votes.items()
    }
    if len(set(mapping.values())) != native_count:
        logger.info("Audio: correction pass does not map one to one; keeping native tags")
        return None
    corrected = [mapping[g] for g in gemini]
    changed = sum(1 for c, n in zip(corrected, native) if c != n)
    if changed > _MAX_NATIVE_CORRECTION_SHARE * len(native):
        logger.info(
            "Audio: correction pass would change {} of {} turns; keeping native tags",
            changed, len(native),
        )
        return None
    logger.info("Audio: correction pass changed {} of {} turns", changed, len(native))
    out = [
        SpeakerSegment(
            speaker_tag=tag, text=seg.text, start_time=seg.start_time, end_time=seg.end_time
        )
        for seg, tag in zip(segments, corrected)
    ]
    return _merge_consecutive_same_speaker(out)


def _choose_speaker_segments(
    segments: list[SpeakerSegment],
    transcript_result: TranscriptResult,
    raw_transcript: str,
    *,
    max_speakers: int,
) -> tuple[list[SpeakerSegment], str, str]:
    """Decide whose speaker tags to trust. Returns (segments, speaker_source, mode).

    - reliable native tags, 3+ speakers: kept; Gemini may only correct turns
      without changing the count (``_correct_native_tags``);
    - reliable, 2 speakers: today's 2-speaker call pass (``gemini_diarization``);
    - reliable, 1 speaker: N-speaker pass over 1..max; accepted only if it finds
      2 or more speakers (``gemini_multi_diarization``);
    - unreliable (chunked) tags: N-speaker pass over 1..max
      (``gemini_multi_diarization``), or the 2-speaker pass when max <= 2.
    Any Gemini failure keeps the native tags, merged.
    """
    source = transcript_result.speaker_source
    reliable = transcript_result.native_tags_reliable
    native_count = len({t for t in _distinct_tags(segments) if t > 0})
    native_merged = _merge_consecutive_same_speaker(segments)
    timed_turns = transcript_result.timed_turns

    if reliable and native_count >= 3:
        corrected = _correct_native_tags(native_merged, native_count, max_speakers)
        return (corrected or native_merged), source, "correction"

    if (reliable and native_count == 2) or (not reliable and max_speakers <= 2):
        mode = "two_speaker" if reliable else "chunked_two_speaker"
        gemini_segs = _gemini_full_diarization(raw_transcript, timed_turns=timed_turns)
        if gemini_segs and len(_distinct_tags(gemini_segs)) >= 2:
            return gemini_segs, "gemini_diarization", mode
        return native_merged, source, mode

    if max_speakers <= 1:
        return native_merged, source, "single"

    mode = "split_check" if reliable else "chunked"
    gemini_segs = _gemini_full_diarization(
        raw_transcript, timed_turns=timed_turns, max_speakers=max_speakers
    )
    if not gemini_segs:
        return native_merged, source, mode
    if reliable and len(_distinct_tags(gemini_segs)) < 2:
        # The N-speaker pass agrees it is one voice: keep the native result.
        return native_merged, source, mode
    return gemini_segs, "gemini_multi_diarization", mode


def _split_utterances(raw_transcript: str) -> list[str]:
    out: list[str] = []
    for line in (raw_transcript or "").splitlines():
        line = line.strip()
        if not line:
            continue
        for part in re.split(r"(?<=[\.\?\!])\s+", line):
            part = part.strip()
            if part:
                out.append(part)
    return out


# Gemini 2.5 Flash / Pro support up to this many output tokens. Use the full
# budget so 40-min and 2-hour calls don't get silently truncated.
_GEMINI_MAX_OUTPUT_TOKENS = 65536
# Hard cap on utterances per Gemini call. With the compact digit-string encoding
# (one char per utterance), 5000 utterances ≈ 5000 chars ≈ ~1500 output tokens —
# fits well under the budget, leaving plenty of headroom for prompt/JSON wrapper.
_GEMINI_DIARIZATION_MAX_UTTERANCES = 5000


def _gemini_full_diarization(
    raw_transcript: str,
    max_utterances: int = _GEMINI_DIARIZATION_MAX_UTTERANCES,
    timed_turns: Optional[list[dict]] = None,
    *,
    speaker_count: Optional[int] = None,
    max_speakers: int = 2,
) -> Optional[list[SpeakerSegment]]:
    """Content-based re-diarization using Gemini.

    The defaults run today's 2-speaker call pass (tag 1 = lawyer, 2 = caller)
    and return None unless both speakers appear. With ``speaker_count`` (exact)
    or ``max_speakers`` above 2 it runs the neutral N-speaker pass instead, in
    which one speaker is a valid answer.

    Primary speaker-assignment path when Chirp 3 BatchRecognize is unavailable
    (the chunked Recognize fallback does not produce reliable cross-chunk
    speaker tags). Uses a compact digit-string encoding (``"1212..."``) so even
    a 2-hour call's assignment list fits well inside the model output budget.

    When ``timed_turns`` is provided, each turn becomes one "utterance" and its
    ``start_time``/``end_time`` are preserved on the resulting segments. This
    avoids the [00:00] timestamp problem when re-diarizing a transcript that
    came back from chunked Recognize. Without ``timed_turns`` the function
    falls back to sentence-splitting the raw text (no timestamps).
    """
    # Build (text, start_time, end_time) tuples per utterance.
    utterance_items: list[tuple[str, Optional[float], Optional[float]]] = []
    if timed_turns:
        for turn in timed_turns:
            text = str(turn.get("text", "")).strip()
            if not text:
                continue
            start = turn.get("start_time")
            end = turn.get("end_time")
            utterance_items.append(
                (
                    text,
                    float(start) if start is not None else None,
                    float(end) if end is not None else None,
                )
            )
    if not utterance_items:
        utterance_items = [(s, None, None) for s in _split_utterances(raw_transcript)]

    if len(utterance_items) < 2:
        logger.info(
            "Audio: Gemini diarization skipped ({} utterances)", len(utterance_items)
        )
        return None
    utterances = [u[0] for u in utterance_items]
    two_speaker = _is_two_speaker_mode(speaker_count, max_speakers)
    speaker_map = _gemini_assign_utterances(
        utterances,
        max_utterances=max_utterances,
        speaker_count=speaker_count,
        max_speakers=max_speakers,
    )
    if not speaker_map:
        return None

    prev = 1
    segments: list[SpeakerSegment] = []
    for i, (utt, start_t, end_t) in enumerate(utterance_items):
        spk = speaker_map.get(i, prev)
        prev = spk
        if segments and segments[-1].speaker_tag == spk:
            segments[-1].text = f"{segments[-1].text} {utt}".strip()
            # Extend the trailing timestamp; keep start_time anchored to first turn.
            if end_t is not None:
                cur_end = segments[-1].end_time
                segments[-1].end_time = end_t if cur_end is None else max(cur_end, end_t)
        else:
            segments.append(
                SpeakerSegment(
                    speaker_tag=spk, text=utt, start_time=start_t, end_time=end_t,
                )
            )
    if two_speaker and len({s.speaker_tag for s in segments}) < 2:
        return None
    return segments


def _is_two_speaker_mode(speaker_count: Optional[int], max_speakers: int) -> bool:
    """Today's 2-speaker call pass: no exact count asked and a maximum of 2."""
    return speaker_count is None and max_speakers <= 2


def _gemini_assign_utterances(
    utterances: list[str],
    *,
    max_utterances: int = _GEMINI_DIARIZATION_MAX_UTTERANCES,
    speaker_count: Optional[int] = None,
    max_speakers: int = 2,
) -> Optional[dict[int, int]]:
    """Utterance index -> speaker, in one call or in overlapping blocks.

    The assignment functions are looked up at call time so tests can patch them.
    """
    if len(utterances) > max_utterances:
        # Long recordings used to be cut to the first max_utterances here, and
        # every later utterance was dropped from the transcript. Assign them in
        # overlapping blocks instead.
        return _gemini_diarization_assignments_blocked(
            utterances,
            block_size=max_utterances,
            speaker_count=speaker_count,
            max_speakers=max_speakers,
        )
    if _is_two_speaker_mode(speaker_count, max_speakers):
        return _gemini_diarization_assignments(utterances)
    return _gemini_multi_speaker_assignments(
        utterances, speaker_count=speaker_count, max_speakers=max_speakers
    )


# Utterances repeated at the start of each block so its 1/2 labels can be
# checked against the previous block's and flipped if the model swapped them.
_GEMINI_DIARIZATION_BLOCK_OVERLAP = 200


def _map_block_tags(
    prev_map: dict[int, int],
    block: dict[int, int],
    overlap_range: range,
    known_count: int,
    expected_count: Optional[int],
    *,
    max_speakers: Optional[int] = None,
) -> Optional[dict[int, int]]:
    """Map one block's local speaker numbers onto the speakers already known.

    Each call numbers its speakers independently. In the overlap (global
    indices ``overlap_range``; ``block`` is indexed from ``overlap_range.start``)
    the pairs ``(block_tag, known_tag)`` vote, and tags are assigned greedily by
    vote count, one to one: the same method as ``_stitch_window_results``.
    A block tag absent from the overlap takes an unclaimed known speaker once
    ``known_count`` has reached ``expected_count`` (exact mode), otherwise the
    next new tag. In range mode a block that would push the total above
    ``max_speakers`` is rejected (None). For two speakers this is the old
    flip / no-flip decision.

    The first block (nothing known yet) keeps its own numbers, so the
    2-speaker pass keeps tag 1 = lawyer, tag 2 = caller.
    """
    block_tags: list[int] = []
    for j in sorted(block):
        if block[j] not in block_tags:
            block_tags.append(block[j])
    if known_count <= 0 or not prev_map:
        mapping = {b: b for b in block_tags}
    else:
        votes: dict[tuple[int, int], int] = {}
        offset = overlap_range.start
        for j in overlap_range:
            prev_tag, new_tag = prev_map.get(j), block.get(j - offset)
            if prev_tag is None or new_tag is None:
                continue
            votes[(new_tag, prev_tag)] = votes.get((new_tag, prev_tag), 0) + 1
        mapping = {}
        claimed: set[int] = set()
        # Ties go to the identity pair, then the lowest tags, so a 2-speaker
        # tie keeps the labels as they are (the old rule flipped only on a
        # strict majority).
        for (new_tag, prev_tag), _ in sorted(
            votes.items(), key=lambda kv: (-kv[1], kv[0][0] != kv[0][1], kv[0])
        ):
            if new_tag not in mapping and prev_tag not in claimed:
                mapping[new_tag] = prev_tag
                claimed.add(prev_tag)
        known = sorted(set(prev_map.values()))
        count = len(known)
        next_new = max(known, default=0) + 1
        for b in block_tags:
            if b in mapping:
                continue
            unclaimed = [g for g in known if g not in claimed]
            if expected_count is not None and count >= expected_count and unclaimed:
                mapping[b] = unclaimed[0]
            else:
                mapping[b] = next_new
                next_new += 1
                count += 1
            claimed.add(mapping[b])
    total = len(set(prev_map.values()) | set(mapping.values()))
    limit = expected_count if expected_count is not None else max_speakers
    if limit is not None and total > limit:
        return None
    return mapping


def _gemini_diarization_assignments_blocked(
    utterances: list[str],
    *,
    block_size: int,
    speaker_count: Optional[int] = None,
    max_speakers: int = 2,
) -> Optional[dict[int, int]]:
    """Speaker assignments for more utterances than one call takes.

    Returns None if any block fails, or would raise the speaker total above the
    limit: a partial map would label the rest of the recording with whoever
    spoke last, which is worse than native diarization tags.
    """
    total = len(utterances)
    overlap = min(_GEMINI_DIARIZATION_BLOCK_OVERLAP, max(0, block_size // 4))
    two_speaker = _is_two_speaker_mode(speaker_count, max_speakers)
    expected = 2 if two_speaker else speaker_count
    speaker_map: dict[int, int] = {}
    start = 0
    block_no = 0
    while start < total:
        _raise_if_cancelled()
        block_no += 1
        context_start = max(0, start - overlap)
        end = min(total, context_start + block_size)
        sub = utterances[context_start:end]
        if two_speaker:
            block = _gemini_diarization_assignments(sub)
        else:
            block = _gemini_multi_speaker_assignments(
                sub, speaker_count=speaker_count, max_speakers=max_speakers
            )
        if not block:
            logger.warning(
                "Audio: Gemini diarization block {} failed; keeping native speaker tags",
                block_no,
            )
            return None
        tag_map = _map_block_tags(
            speaker_map,
            block,
            range(context_start, start),
            len(set(speaker_map.values())),
            expected,
            max_speakers=max_speakers,
        )
        if tag_map is None:
            logger.warning(
                "Audio: Gemini diarization block {} exceeds the speaker limit; "
                "keeping native speaker tags",
                block_no,
            )
            return None
        for j in range(start, end):
            tag = block.get(j - context_start)
            if tag is not None:
                speaker_map[j] = tag_map[tag]
        start = end
    logger.info(
        "Audio: Gemini diarization assigned {} utterances in {} blocks, {} speakers",
        total, block_no, len(set(speaker_map.values())),
    )
    return speaker_map


def _gemini_diarization_assignments(utterances: list[str]) -> Optional[dict[int, int]]:
    """One Gemini call: utterance index -> speaker 1 (lawyer) or 2 (caller)."""
    last_idx = len(utterances) - 1
    numbered = "\n".join(f"{i}. {s}" for i, s in enumerate(utterances))

    prompt = (
        "This is a 2-speaker phone-call recording — typically a legal consultation\n"
        "between a CALLER (client/victim seeking help) and a LAWYER (advising).\n"
        "The transcript may be in English, Hindi, or code-switched between them.\n\n"
        "Speaker 1 = LAWYER: asks short clarifying questions, asks for facts /\n"
        "dates / proof, gives professional guidance. Common turns: \"बताइए\",\n"
        "\"ठीक है\", \"कब हुआ\", \"क्या प्रूफ है\", \"WhatsApp कर दीजिए\".\n"
        "Speaker 2 = CALLER: narrates a personal problem in first person; long\n"
        "descriptive turns; emotional language; asks for help.\n\n"
        "CRITICAL — Quoted speech: when one speaker quotes another (\"He said:\n"
        "...\"), the whole sentence is still that speaker. Do not switch the\n"
        "speaker tag inside a quote.\n\n"
        f"Assign EVERY numbered utterance from 0 to {last_idx} to Speaker 1 or 2.\n"
        "Both speakers must appear at least once. Do not invent extra speakers.\n\n"
        "Output format — ONLY this JSON, no commentary:\n"
        f'{{"assignments":"<string of exactly {len(utterances)} digits, each "1" or "2", '
        "indexed by utterance order>\"}\n"
        f'Example for 5 utterances where 0,2,4=Lawyer and 1,3=Caller: {{"assignments":"12121"}}\n\n'
        "Utterances:\n" + numbered
    )

    logger.info(
        "Audio: Gemini diarization running on {} utterances (max output tokens {})",
        len(utterances), _GEMINI_MAX_OUTPUT_TOKENS,
    )
    data = _generate_gemini_json(prompt, max_output_tokens=_GEMINI_MAX_OUTPUT_TOKENS)
    if not data:
        logger.warning("Audio: Gemini diarization failed (empty/invalid response)")
        return None
    assignments_raw = data.get("assignments")
    speaker_map: dict[int, int] = {}

    # Preferred compact form: a digit-string of '1' and '2'.
    if isinstance(assignments_raw, str):
        digits = re.sub(r"[^12]", "", assignments_raw)
        if not digits:
            logger.warning("Audio: Gemini diarization returned empty digit string")
            return None
        for i, ch in enumerate(digits):
            if i > last_idx:
                break
            speaker_map[i] = int(ch)
    # Backward-compat: still accept a list of {"i":N,"s":1} objects.
    elif isinstance(assignments_raw, list):
        for item in assignments_raw:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item.get("i", item.get("index", -1)))
                spk = int(item.get("s", item.get("speaker", 0)))
            except (TypeError, ValueError):
                continue
            if 0 <= idx <= last_idx and spk in (1, 2):
                speaker_map[idx] = spk
    else:
        logger.warning(
            "Audio: Gemini diarization returned unexpected assignments type: {}",
            type(assignments_raw).__name__,
        )
        return None

    if not speaker_map:
        logger.warning("Audio: Gemini diarization parsed zero valid assignments")
        return None
    return speaker_map


# Assignments are one digit per utterance, so the N-speaker pass can name at
# most 9 speakers (the configured maximum is 8).
_MAX_DIGIT_SPEAKERS = 9


def _gemini_multi_speaker_assignments(
    utterances: list[str],
    *,
    speaker_count: Optional[int] = None,
    max_speakers: int = 8,
) -> Optional[dict[int, int]]:
    """One Gemini call: utterance index -> speaker 1..K (or 1..M), neutral roles.

    ``speaker_count`` asks for exactly that many speakers (the correction pass
    over reliable native tags); otherwise the model decides, between 1 and
    ``max_speakers``. Speakers are numbered in order of first appearance.
    Unlike the 2-speaker parser, a digit out of range (or any other character
    besides whitespace and commas) rejects the whole block: stripping it would
    shift every later utterance onto the wrong speaker.
    """
    if not utterances:
        return None
    limit = int(speaker_count) if speaker_count else int(max_speakers)
    limit = max(1, min(limit, _MAX_DIGIT_SPEAKERS))
    last_idx = len(utterances) - 1
    numbered = "\n".join(f"{i}. {s}" for i, s in enumerate(utterances))
    if speaker_count:
        count_rule = (
            f"There are exactly {limit} speakers. Use every number from 1 to {limit} "
            "at least once and no other number.\n"
        )
    else:
        count_rule = (
            f"There are between 1 and {limit} speakers. Decide how many from the "
            "content (who answers whom, changes of voice, names used in address). "
            "Use 1 if only one person speaks. Do not invent speakers.\n"
        )
    prompt = (
        "This is a transcript of a recording of a meeting, hearing or call.\n"
        "The transcript may be in English, Hindi, or code-switched between them.\n"
        "Decide which speaker said each numbered utterance.\n\n"
        + count_rule
        + "Number the speakers 1, 2, 3... in the order they first speak: utterance 0 "
        "is always speaker 1, and the next new voice is speaker 2.\n\n"
        "CRITICAL — Quoted speech: when one speaker quotes another (\"He said:\n"
        "...\"), the whole sentence is still that speaker. Do not switch the\n"
        "speaker inside a quote.\n\n"
        f"Assign EVERY numbered utterance from 0 to {last_idx}.\n\n"
        "Output format — ONLY this JSON, no commentary:\n"
        f'{{"assignments":"<string of exactly {len(utterances)} digits, each from 1 to '
        f'{limit}, indexed by utterance order>"}}\n'
        'Example for 5 utterances by 3 speakers: {"assignments":"12131"}\n\n'
        "Utterances:\n" + numbered
    )

    logger.info(
        "Audio: Gemini N-speaker diarization running on {} utterances (mode={} limit={})",
        len(utterances), "exact" if speaker_count else "range", limit,
    )
    data = _generate_gemini_json(prompt, max_output_tokens=_GEMINI_MAX_OUTPUT_TOKENS)
    if not data:
        logger.warning("Audio: Gemini N-speaker diarization failed (empty/invalid response)")
        return None
    assignments_raw = data.get("assignments")
    allowed = {str(d) for d in range(1, limit + 1)}
    speaker_map: dict[int, int] = {}
    if isinstance(assignments_raw, str):
        compact = re.sub(r"[\s,]", "", assignments_raw)
        if not compact:
            logger.warning("Audio: Gemini N-speaker diarization returned empty digit string")
            return None
        bad = sum(1 for ch in compact if ch not in allowed)
        if bad:
            logger.warning(
                "Audio: Gemini N-speaker diarization returned {} invalid characters "
                "(limit {}, {}); rejecting the block",
                bad, limit, chars(compact),
            )
            return None
        for i, ch in enumerate(compact[: last_idx + 1]):
            speaker_map[i] = int(ch)
    elif isinstance(assignments_raw, list):
        for item in assignments_raw:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item.get("i", item.get("index", -1)))
                spk = int(item.get("s", item.get("speaker", 0)))
            except (TypeError, ValueError):
                continue
            if 0 <= idx <= last_idx and 1 <= spk <= limit:
                speaker_map[idx] = spk
    else:
        logger.warning(
            "Audio: Gemini N-speaker diarization returned unexpected assignments type: {}",
            type(assignments_raw).__name__,
        )
        return None
    if not speaker_map:
        logger.warning("Audio: Gemini N-speaker diarization parsed zero valid assignments")
        return None
    return speaker_map


def _build_role_prompt(segments: list[SpeakerSegment], max_chars: int = 12000) -> str:
    by_speaker: dict[int, list[str]] = {}
    for seg in segments:
        tag = int(seg.speaker_tag or 0)
        if tag <= 0:
            continue
        by_speaker.setdefault(tag, []).append(seg.text.strip())
    lines: list[str] = []
    for tag in sorted(by_speaker):
        combined = " ".join(p for p in by_speaker[tag] if p).strip()
        if not combined:
            continue
        if len(combined) > 3500:
            combined = f"{combined[:3500]} ... [truncated]"
        lines.append(f"Speaker {tag}: {combined}")
    blob = "\n".join(lines).strip()
    if len(blob) > max_chars:
        blob = f"{blob[:max_chars]} ... [prompt-truncated]"
    return (
        "You are classifying speakers in a recorded phone call between a "
        "client/victim (the caller, seeking legal help) and a lawyer (the "
        "advisor on the receiving end). Use the content of each turn — "
        "questions about facts, timelines, prior incidents typically come from "
        "the lawyer; descriptions of what happened, requests for help, and "
        "emotional context typically come from the client.\n"
        "Roles: `victim_party` (the caller/client), `lawyer` (the legal "
        "advisor), `unknown` (use only if the content is too sparse to decide).\n"
        "Assign DISTINCT roles when the call is clearly two-party — do not "
        "label both speakers with the same role.\n"
        'Return JSON only: {"speakers":[{"speaker_tag":1,"role":"victim_party|lawyer|unknown",'
        '"confidence":0-100,"reason":"short reason"}]}\n\n'
        "Transcript:\n" + blob
    )


def _heuristic_speaker_roles(
    segments: list[SpeakerSegment],
) -> Optional[dict[int, str]]:
    """Last-resort role assignment when Gemini role inference fails.

    Heuristic for a 2-party legal call:
    - Lawyer turns are typically SHORTER (clarifying questions) and contain
      MORE question marks than caller turns (which are long, descriptive
      narratives).
    - The caller (= victim_party) is the other speaker.

    Returns ``{speaker_tag: role}`` for exactly 2 speakers, or ``None`` if
    we don't have enough data to decide.
    """
    by_tag: dict[int, list[str]] = {}
    for seg in segments:
        tag = int(seg.speaker_tag or 0)
        if tag <= 0:
            continue
        text = (seg.text or "").strip()
        if text:
            by_tag.setdefault(tag, []).append(text)

    if len(by_tag) != 2:
        return None

    def _score(turns: list[str]) -> tuple[float, float]:
        """Returns (mean_turn_chars, question_density). Lower mean + higher q = lawyer."""
        if not turns:
            return (0.0, 0.0)
        total_chars = sum(len(t) for t in turns)
        mean_chars = total_chars / len(turns)
        questions = sum(t.count("?") for t in turns)
        q_density = questions / max(1, len(turns))
        return (mean_chars, q_density)

    tag_a, tag_b = sorted(by_tag.keys())
    mean_a, q_a = _score(by_tag[tag_a])
    mean_b, q_b = _score(by_tag[tag_b])

    # Need a clear signal — both totals must be non-trivial.
    if mean_a == 0 or mean_b == 0:
        return None

    # Combine the two cues: lawyer = shorter mean turn + more question marks.
    # `score_a` higher ⇒ tag_a is more lawyer-like.
    score_a = (1.0 / mean_a) + q_a
    score_b = (1.0 / mean_b) + q_b
    if abs(score_a - score_b) < 1e-6:
        return None

    if score_a > score_b:
        return {tag_a: "lawyer", tag_b: "victim_party"}
    return {tag_a: "victim_party", tag_b: "lawyer"}


def _infer_speaker_roles_with_gemini(segments: list[SpeakerSegment]) -> Optional[RoleInference]:
    if not segments:
        return None
    speaker_ids = sorted({int(s.speaker_tag) for s in segments if int(s.speaker_tag) > 0})
    if not speaker_ids:
        return None

    logger.info(
        "Audio: role inference running for speakers {}", speaker_ids,
    )
    # Retry on transient Gemini failures. The role-inference call is small
    # and idempotent so retries are cheap; without them a single network
    # hiccup loses role labels for the whole transcript.
    import time as _time
    backoffs = (0.0, 0.5, 2.0)  # 3 attempts: immediate, +0.5s, +2s
    data: Optional[dict] = None
    for attempt, delay in enumerate(backoffs, start=1):
        if delay:
            _time.sleep(delay)
        data = _generate_gemini_json(
            _build_role_prompt(segments, max_chars=12000),
            max_output_tokens=8000,
        )
        if data:
            if attempt > 1:
                logger.info(
                    "Audio: role inference Gemini call succeeded on attempt {}",
                    attempt,
                )
            break
        logger.warning(
            "Audio: role inference Gemini call returned no data (attempt {}/{})",
            attempt, len(backoffs),
        )
    if not data:
        return None

    speakers = data.get("speakers")
    if not isinstance(speakers, list):
        logger.warning(
            "Audio: role inference returned unexpected `speakers` type: {}",
            type(speakers).__name__,
        )
        return None

    role_by_speaker: dict[int, str] = {}
    confidence_by_speaker: dict[int, int] = {}
    evidence_by_speaker: dict[int, list[str]] = {}
    detected_roles: list[str] = []
    for item in speakers:
        if not isinstance(item, dict):
            continue
        try:
            tag = int(item.get("speaker_tag"))
        except (TypeError, ValueError):
            continue
        if tag not in speaker_ids:
            continue
        role = str(item.get("role", "unknown")).strip().lower()
        if role not in {"victim_party", "lawyer", "unknown"}:
            role = "unknown"
        try:
            confidence = max(0, min(100, int(item.get("confidence", 0))))
        except (TypeError, ValueError):
            confidence = 0
        reason = str(item.get("reason", "")).strip()
        role_by_speaker[tag] = role
        confidence_by_speaker[tag] = confidence
        evidence_by_speaker[tag] = [reason] if reason else []
        if role != "unknown" and role not in detected_roles:
            detected_roles.append(role)

    if not role_by_speaker:
        logger.warning("Audio: role inference returned no usable assignments")
        return None
    logger.info(
        "Audio: role inference produced {} (confidences: {})",
        role_by_speaker, confidence_by_speaker,
    )
    return RoleInference(
        role_by_speaker=role_by_speaker,
        confidence_by_speaker=confidence_by_speaker,
        evidence_by_speaker=evidence_by_speaker,
        detected_roles=detected_roles,
    )


# ── Output formatting ─────────────────────────────────────────────────────────
def _format_mmss(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    minutes = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{minutes:02d}:{secs:02d}"


def _build_speaker_letter_map(segments: list[SpeakerSegment]) -> dict[int, str]:
    mapping: dict[int, str] = {}
    next_letter_index = 0
    for seg in segments:
        tag = int(seg.speaker_tag or 0)
        if tag in mapping:
            continue
        # A, B, C, ..., Z, AA, AB...
        letter = chr(ord("A") + next_letter_index) if next_letter_index < 26 else f"S{tag}"
        mapping[tag] = letter
        next_letter_index += 1
    return mapping


# `inferred_role` values → user-facing label. Caller = client/victim seeking
# help; Receiver = the party on the receiving side of the call (typically a
# legal advisor, but the user-visible label stays generic).
#
# Note: the internal `lawyer` enum value is preserved across the codebase
# (it is the semantic anchor the diarization / role-inference prompts use to
# reason about which speaker is asking the clarifying questions). Only the
# display label is rewritten to "Receiver" here.
#
# IMPORTANT — role assignment contract:
# When `transcript_result.speaker_source == "gemini_diarization"` the speaker
# tags ALREADY encode roles per the prompt in `_gemini_full_diarization`:
# tag 1 = lawyer, tag 2 = victim_party. We derive `inferred_role` from the tag
# directly in `_sync_transcribe`; do NOT add a second Gemini call to "discover"
# what the diarization prompt has already established.
# For `speaker_source == "diarization"` (Chirp 3 BatchRecognize native) the
# tags are reliable but contain no role info — we still call
# `_infer_speaker_roles_with_gemini`, with a heuristic fallback if Gemini fails.
_ROLE_TO_LABEL = {
    "victim_party": "Caller",
    "lawyer": "Receiver",
}


def _build_role_label_map(
    segments: list[SpeakerSegment],
    letter_map: dict[int, str],
) -> dict[int, str]:
    """Map ``speaker_tag`` → display label, preferring inferred role when reliable.

    Falls back to ``Speaker A/B`` when role inference is missing OR ambiguous
    (e.g. the model assigned the same role to multiple speakers — a low-confidence
    signal that's safer not to render). Three or more speakers are always
    neutral (``Speaker A``, ``B``, ``C``...), whatever roles the segments carry.
    """
    if len(letter_map) > 2:
        return {tag: f"Speaker {letter}" for tag, letter in letter_map.items()}
    role_by_tag: dict[int, str] = {}
    for seg in segments:
        tag = int(seg.speaker_tag or 0)
        if tag in role_by_tag:
            continue
        inferred = (seg.inferred_role or "").strip().lower()
        if inferred in _ROLE_TO_LABEL:
            role_by_tag[tag] = inferred

    used_labels = list(role_by_tag.values())
    role_collision = len(used_labels) != len(set(used_labels))
    if role_collision:
        logger.warning(
            "Audio: role-label collision (multiple speakers assigned same role: {}); "
            "falling back to Speaker A/B labels",
            role_by_tag,
        )
    elif not role_by_tag:
        logger.info(
            "Audio: no roles inferred for any speaker — using Speaker A/B labels"
        )

    label_map: dict[int, str] = {}
    for tag, letter in letter_map.items():
        inferred = role_by_tag.get(tag)
        if inferred and not role_collision:
            label_map[tag] = _ROLE_TO_LABEL[inferred]
        else:
            label_map[tag] = f"Speaker {letter}"
    return label_map


# ── Hinglish transliteration ──────────────────────────────────────────────────
# Devanagari Unicode block (Hindi, Marathi, etc. write here). Detecting any
# code-point in this range tells us the segment carries native-script content
# we should transliterate to Roman/Hinglish.
_DEVANAGARI_RE = re.compile(r"[ऀ-ॿ]")


def _has_devanagari(text: str) -> bool:
    return bool(text) and bool(_DEVANAGARI_RE.search(text))


# Number of utterances per Gemini call. Small enough that the JSON response
# fits comfortably even when server-side streaming truncates aggressively.
# Empirically, batches of 25 still hit truncation on a server with strict
# streaming caps when the late utterances run long; 10 keeps each response
# well below the cliff. Stragglers that survive Pass 1 are caught by smaller
# retry passes inside `_transliterate_segments_to_hinglish`.
_HINGLISH_BATCH_SIZE = 10
# Retry-pass batch sizes applied to whatever segments STILL carry Devanagari
# after the previous pass. Each pass shrinks the per-call response further so
# the truncation boundary becomes irrelevant. The final 1 means we'll send
# one-utterance calls only as a last resort for stragglers.
_HINGLISH_RETRY_BATCH_SIZES = (5, 1)

# Number of plain-text Gemini retries to attempt for any segment that
# survives the JSON-mode multi-pass pipeline. Each retry is a single
# one-segment call with no JSON wrapper, so even truncated responses
# return USABLE Hinglish (we just take whatever streamed in). 4 attempts
# with brief sleeps between covers transient infrastructure failures
# without becoming pathological.
_HINGLISH_PLAINTEXT_RETRY_ATTEMPTS = 4


def _try_repair_truncated_json_array(text: str, key: Optional[str] = None) -> Optional[list]:
    """Salvage a partial JSON response that streamed in either shape:

    1. ``{"<key>": [ "...", "...", ...`` — wrapped object form
    2. ``[ "...", "...", ...`` — bare array form (when prompt asked for one)

    that got cut off before the closing ``]`` (or ``]}``).

    Strategy: locate the array opening (either via ``"<key>": [`` if a key is
    provided AND found, or via the first top-level ``[``). Walk forward
    collecting complete ``"..."`` string tokens at depth 1 (skipping nested
    objects/arrays). Stop at the last complete string. Re-parse a tidy
    ``[ ... ]`` synthesised from the recovered items.

    Returns the list of recovered string items on success, ``None`` otherwise.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    s = text.strip()
    # Optional fenced-code stripping (``` ```json ```)
    if s.startswith("```"):
        m = re.search(r"```(?:json)?\s*([\s\S]*?)(?:```|$)", s, flags=re.I)
        if m:
            s = m.group(1).strip()

    # Locate the start of the array.
    array_open = -1
    if key:
        pat = re.compile(rf'"{re.escape(key)}"\s*:\s*\[', re.DOTALL)
        m = pat.search(s)
        if m:
            array_open = m.end()
    if array_open < 0:
        # Fallback: first top-level `[` in the response.
        idx = s.find("[")
        if idx < 0:
            return None
        array_open = idx + 1

    body = s[array_open:]

    # Walk through the array body, collecting complete top-level string items.
    # A "top-level" item here means depth 1 inside the array we just opened —
    # we ignore content inside nested objects/arrays.
    items: list[str] = []
    i = 0
    n = len(body)
    depth = 0  # depth of nested {} or [] inside the array body
    while i < n:
        ch = body[i]
        if depth == 0 and ch == ']':
            break  # the model actually closed the array — fine
        if depth == 0 and ch == '"':
            # Capture this string token (depth-1 string item).
            j = i + 1
            buf: list[str] = []
            closed = False
            while j < n:
                cj = body[j]
                if cj == "\\" and j + 1 < n:
                    buf.append(body[j:j + 2])
                    j += 2
                    continue
                if cj == '"':
                    closed = True
                    break
                buf.append(cj)
                j += 1
            if not closed:
                # Truncated mid-string → stop collecting; what we have so far
                # is the salvageable subset.
                break
            try:
                items.append(json.loads('"' + "".join(buf) + '"'))
            except json.JSONDecodeError:
                pass
            i = j + 1
            continue
        if ch == '{' or ch == '[':
            depth += 1
        elif ch == '}' or ch == ']':
            if depth > 0:
                depth -= 1
        i += 1
    if not items:
        return None
    return items


# Max characters per utterance sent to Gemini in a single transliteration
# request. A single speaker turn can be a multi-paragraph monologue (40+s of
# uninterrupted speech); when the Hindi response for that turn alone exceeds
# the server's effective output cap, even a batch-of-1 call fails. We split
# such utterances on sentence boundaries before the Gemini call and re-join
# the Hinglish parts after — each sub-call's response is small and reliable.
_HINGLISH_MAX_CHARS_PER_UTTERANCE = 600
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[।!?\.])\s+")
_COMMA_SPLIT_RE = re.compile(r"(?<=[,;])\s+")


def _greedy_pack(parts: list[str], max_chars: int) -> list[str]:
    """Pack already-split tokens into chunks of at most ``max_chars`` chars."""
    chunks: list[str] = []
    cur = ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if not cur:
            cur = p
        elif len(cur) + 1 + len(p) <= max_chars:
            cur = f"{cur} {p}"
        else:
            chunks.append(cur)
            cur = p
    if cur:
        chunks.append(cur)
    return chunks


def _split_long_utterance_for_translit(text: str, max_chars: int = _HINGLISH_MAX_CHARS_PER_UTTERANCE) -> list[str]:
    """Split a long utterance into sub-utterance chunks for transliteration.

    Tries split granularities in order — sentence terminators (। ! ? .) →
    comma/semicolon → whitespace word boundaries — and stops at the first
    one that actually produces multiple chunks under ``max_chars``. Spoken
    Hindi often arrives as one long run-on without sentence terminators,
    so the comma + whitespace fallbacks are essential. If even
    word-boundary splitting can't fit (single huge token), returns the
    whole text untouched — better to send it whole than to slice mid-word.
    """
    s = (text or "").strip()
    if not s or len(s) <= max_chars:
        return [s] if s else []

    # Try each granularity in turn.
    for splitter in (
        lambda t: [p for p in _SENTENCE_SPLIT_RE.split(t) if p.strip()],
        lambda t: [p for p in _COMMA_SPLIT_RE.split(t) if p.strip()],
        lambda t: t.split(),  # word-level fallback
    ):
        parts = splitter(s)
        if len(parts) <= 1:
            continue
        # Bail out if any single token already exceeds max_chars — this
        # splitter can't help us. Fall through to the next granularity.
        if any(len(p) > max_chars for p in parts):
            # Word-level fallback can't have tokens longer than max_chars
            # except for single-word giants — accept those.
            if splitter.__name__ == "<lambda>" and parts == s.split():
                pass
            else:
                continue
        chunks = _greedy_pack(parts, max_chars)
        if len(chunks) > 1:
            return chunks
    return [s]


def _transliterate_piece_group(
    expanded_texts: list[str],
    *,
    batch_label: str = "",
) -> Optional[list[Optional[str]]]:
    """One model call (plus the terse retry) over at most
    ``_HINGLISH_BATCH_SIZE`` pieces. Returns one entry per piece (``None``
    where the model gave nothing), or ``None`` when nothing came back."""
    numbered = "\n".join(
        f"{i+1}. {(t or '').strip()}" for i, t in enumerate(expanded_texts)
    )
    prompt = f"""Convert the following spoken-language utterances from Devanagari (Hindi) script to Roman / Hinglish script.

RULES (apply strictly):
1. Preserve MEANING and SPOKEN SOUND — write Hindi words the way they are pronounced, using Roman letters as a Hindi speaker would casually type on a phone (e.g. मैं → main, हूं → hoon, बात → baat, कर रहा → kar raha, ठीक है → theek hai, क्या → kya, नहीं → nahi, मेरी → meri, मतलब → matlab).
2. Words that the speaker said in ENGLISH (already in the source as-is, like "WhatsApp", "yes", "ok", "company", "WhatsApp pe", "consultation", "yes sir", "policy") MUST stay in their original English spelling. Do NOT translate them.
3. Code-switched / Hinglish phrases stay code-switched (e.g. "Within 24 hours" stays as "Within 24 hours"; "ये एंप्लॉयमेंट एग्रीमेंट को" → "yeh employment agreement ko").
4. Numbers, currency (₹2000, ₹7000), and dates stay verbatim — do not translate or rewrite them.
5. Do NOT translate Hindi to English. The output must be the same Hindi (or Hinglish) words, just typed in Roman letters.
6. Preserve punctuation and the order of utterances exactly.

Return ONLY this JSON:
{{"transliterated":["<utterance 1 in Hinglish>","<utterance 2 in Hinglish>", ...]}}

The output array MUST have exactly {len(expanded_texts)} entries, in the same order as the numbered list below. If an utterance is already fully in Roman script, return it unchanged.

Utterances:
{numbered}
"""
    # Smaller per-batch budget — the response is just N short strings, so we
    # don't need 65k tokens (which on some preview models silently downgrades
    # the actual cap). 8000 is plenty for 25 utterances of typical length.
    raw = _generate_gemini_json_raw(prompt, max_output_tokens=8000, task=_TASK_TRANSLITERATION)

    arr: Optional[list] = None
    if raw:
        # Try the strict parse first.
        valid = _coerce_valid_json_text(raw)
        if valid:
            obj = _extract_json_object(valid)
            if isinstance(obj, dict):
                cand = obj.get("transliterated")
                if isinstance(cand, list):
                    arr = cand
            elif isinstance(obj, list):
                arr = obj
        # Strict parse failed → try to salvage whatever streamed in.
        if arr is None:
            salvaged = _try_repair_truncated_json_array(raw, key="transliterated")
            if salvaged:
                logger.warning(
                    "Audio: Hinglish batch{} — primary response truncated; "
                    "JSON repair recovered {}/{} utterances",
                    batch_label, len(salvaged), len(expanded_texts),
                )
                arr = salvaged

    # If we still have nothing, retry with a terser prompt (smaller schema,
    # less likely to hit the truncation boundary). Apply repair to that
    # response too.
    if arr is None:
        logger.warning(
            "Audio: Hinglish batch{} — primary attempt produced no usable "
            "output; retrying with terse prompt",
            batch_label,
        )
        terse_prompt = (
            "Transliterate each Devanagari Hindi utterance to Roman/Hinglish. "
            "Keep English words verbatim. Numbers and ₹ amounts unchanged. "
            "Reply ONLY with a JSON array of strings, no object wrapper, no "
            "commentary. Array length must be exactly "
            f"{len(expanded_texts)}.\n\nUtterances:\n{numbered}"
        )
        retry_raw = _generate_gemini_json_raw(terse_prompt, max_output_tokens=8000, task=_TASK_TRANSLITERATION)
        if retry_raw:
            valid = _coerce_valid_json_text(retry_raw)
            if valid:
                obj = _extract_json_object(valid)
                if isinstance(obj, list):
                    arr = obj
                elif isinstance(obj, dict):
                    for v in obj.values():
                        if isinstance(v, list):
                            arr = v
                            break
            if arr is None:
                salvaged = _try_repair_truncated_json_array(retry_raw, key="transliterated")
                if salvaged:
                    logger.warning(
                        "Audio: Hinglish batch{} — terse retry truncated; "
                        "JSON repair recovered {}/{} utterances",
                        batch_label, len(salvaged), len(expanded_texts),
                    )
                    arr = salvaged

    if arr is None:
        return None
    out: list[Optional[str]] = [None] * len(expanded_texts)
    for i in range(min(len(arr), len(expanded_texts))):
        v = arr[i]
        if isinstance(v, str) and v.strip():
            out[i] = v.strip()
    return out


def _transliterate_one_batch_to_hinglish(
    batch_texts: list[str],
    *,
    batch_label: str = "",
) -> Optional[list[Optional[str]]]:
    """Convert a batch of utterances from Devanagari to Hinglish, one Gemini
    call per ``_HINGLISH_BATCH_SIZE`` pieces. Returns a list of strings the
    same length as ``batch_texts`` (may contain ``None`` for items where the model didn't emit a useful
    string). Returns ``None`` on total failure (no data from Gemini AND no
    salvage from JSON repair).

    Long single utterances (multi-paragraph monologues) are split on sentence
    boundaries before the Gemini call and re-joined after, so a single very
    long turn never has to fit into one streaming response.
    """
    if not batch_texts:
        return []

    # Expand any over-long utterance into smaller sentence chunks. Keep a
    # mapping from original index → range of expanded indices so we can
    # rejoin the Hinglish parts after the call returns.
    expanded_texts: list[str] = []
    expansion_map: list[tuple[int, int]] = []  # (start_in_expanded, count)
    for t in batch_texts:
        parts = _split_long_utterance_for_translit(t or "")
        if not parts:
            parts = [(t or "").strip()]
        expansion_map.append((len(expanded_texts), len(parts)))
        expanded_texts.extend(parts)
    expanded_was_split = len(expanded_texts) != len(batch_texts)
    if expanded_was_split:
        logger.info(
            "Audio: Hinglish batch{} — expanded {} utterance(s) into {} "
            "sentence-chunks (long-turn split)",
            batch_label, len(batch_texts), len(expanded_texts),
        )

    # Send the pieces in groups of _HINGLISH_BATCH_SIZE. The retry passes
    # shrink the batch by SEGMENT, which cannot help when diarization collapsed
    # a whole recording into one segment: all 134 pieces of an 87-minute call
    # went into a single 8000-token call, which returned nothing every time.
    # Pieces already in Roman script are kept as they are and not re-sent.
    expanded_out: list[Optional[str]] = [
        None if _has_devanagari(t) else ((t or "").strip() or None)
        for t in expanded_texts
    ]
    todo = [i for i, t in enumerate(expanded_texts) if _has_devanagari(t)]
    groups = [
        todo[g:g + _HINGLISH_BATCH_SIZE]
        for g in range(0, len(todo), _HINGLISH_BATCH_SIZE)
    ]
    any_group_ok = False
    for gi, group in enumerate(groups, 1):
        if gi > 1:
            _raise_if_cancelled()
        label = batch_label if len(groups) == 1 else f"{batch_label} group {gi}/{len(groups)}"
        got = _transliterate_piece_group(
            [expanded_texts[i] for i in group], batch_label=label
        )
        if got is None:
            continue
        any_group_ok = True
        for i, v in zip(group, got):
            if v is not None:
                expanded_out[i] = v
    if groups and not any_group_ok:
        return None

    out: list[Optional[str]] = [None] * len(batch_texts)
    for orig_idx, (start, count) in enumerate(expansion_map):
        parts = expanded_out[start:start + count]
        # Some sub-chunks may have failed (Gemini returned None for them).
        # Don't reject the whole segment — the segment-level backstop pass
        # (`_run_hinglish_plaintext_backstop_on_segments`) runs after every
        # JSON-mode pass and will fix any segment that still has Devanagari.
        # For now: emit a string when at least one sub-chunk came back; emit
        # None only when every sub-chunk failed (segment stays Devanagari and
        # the backstop catches it).
        if not parts or all(p is None for p in parts):
            out[orig_idx] = None
            continue
        joined_parts: list[str] = []
        original_parts = expanded_texts[start:start + count]
        for sub_i, p in enumerate(parts):
            if isinstance(p, str) and p.strip():
                joined_parts.append(p.strip())
            else:
                # Sub-chunk Gemini failed on → keep the original Devanagari
                # for that part; the plain-text backstop later will catch
                # any segment text that still contains Devanagari.
                joined_parts.append(original_parts[sub_i])
        out[orig_idx] = " ".join(joined_parts)
    return out


def _gemini_plaintext_transliterate_one(
    devanagari_text: str, *, attempts: int = _HINGLISH_PLAINTEXT_RETRY_ATTEMPTS,
) -> Optional[str]:
    """Final-backstop Gemini call for ONE Devanagari utterance, in plain-text
    mode (no JSON wrapper). Retries up to ``attempts`` times.

    Used only for segments that survived the JSON-mode multi-pass pipeline —
    these are typically long monologues whose JSON response truncated mid-
    array. By dropping the JSON envelope we eliminate the failure mode where
    the entire batch gets discarded over a missing closing ``]``.

    Returns the transliterated string the first time the response comes back
    fully Roman (no Devanagari) and non-trivially different from the input.
    Returns the longest partial Hinglish result we got from any attempt as a
    last resort. Returns None only when EVERY attempt failed to return text
    AND the input is still entirely Devanagari (nothing usable).
    """
    src = (devanagari_text or "").strip()
    if not src or not _has_devanagari(src):
        return src or None

    prompt = (
        "Transliterate the following Devanagari (Hindi) utterance into Roman "
        "/ Hinglish script. Write Hindi words the way a native speaker would "
        "casually type them on a phone (e.g. मैं → main, हूं → hoon, बात → "
        "baat, ठीक है → theek hai, क्या → kya, नहीं → nahi). Keep English "
        "words, numbers, and currency amounts unchanged. Reply with ONLY the "
        "transliterated text — no quotes, no JSON, no commentary, no labels. "
        "Preserve punctuation order.\n\n"
        f"Devanagari utterance:\n{src}\n\n"
        "Hinglish:"
    )

    best_partial: Optional[str] = None
    for attempt in range(1, attempts + 1):
        raw = _generate_gemini_plaintext_raw(prompt, max_output_tokens=4096)
        if not raw:
            continue
        candidate = raw.strip()
        # Strip any model-emitted preamble like "Hinglish:" or surrounding quotes.
        candidate = re.sub(r'^(Hinglish|Roman|Output)\s*:\s*', '', candidate, flags=re.I)
        candidate = candidate.strip().strip('"').strip("'").strip()
        if not candidate:
            continue
        if not _has_devanagari(candidate):
            # Clean Hinglish — accept on first success.
            return candidate
        # Partial conversion (some Devanagari remains) — keep the longest
        # partial as a fallback if every attempt fails to fully convert.
        if best_partial is None or len(candidate) > len(best_partial):
            best_partial = candidate

    if best_partial is not None:
        logger.warning(
            "Audio: Hinglish plain-text retry returned partial conversion after "
            "{} attempts ({} chars in, {} chars out)",
            attempts, len(src), len(best_partial),
        )
        return best_partial
    return None


def _run_hinglish_plaintext_backstop_on_segments(
    segments: list[SpeakerSegment],
) -> int:
    """Walk every segment that still carries Devanagari and replace its
    text with the plain-text Gemini retry's output. Returns count of
    segments converted. Mutates segments in place.
    """
    converted = 0
    for seg in segments:
        text = seg.text or ""
        if not _has_devanagari(text):
            continue
        new_text = _gemini_plaintext_transliterate_one(text)
        if new_text and new_text.strip() and not _has_devanagari(new_text):
            seg.text = new_text.strip()
            converted += 1
        elif new_text and new_text.strip() and len(new_text) >= len(text) * 0.5:
            # Partial conversion — better than leaving the whole thing in
            # Devanagari script for the FE, accept the partial Hinglish.
            seg.text = new_text.strip()
            converted += 1
    return converted


def _run_hinglish_plaintext_backstop_on_lines(
    texts: list[str], pending_idx: list[int],
) -> int:
    """Heal-path counterpart of ``_run_hinglish_plaintext_backstop_on_segments``.
    Operates on a parallel list of strings indexed by ``pending_idx``.
    Mutates ``texts`` in place. Returns count of lines converted.
    """
    converted = 0
    for i in pending_idx:
        text = texts[i]
        if not _has_devanagari(text):
            continue
        new_text = _gemini_plaintext_transliterate_one(text)
        if new_text and new_text.strip() and not _has_devanagari(new_text):
            texts[i] = new_text.strip()
            converted += 1
        elif new_text and new_text.strip() and len(new_text) >= len(text) * 0.5:
            texts[i] = new_text.strip()
            converted += 1
    return converted


def _run_hinglish_pass_on_indices(
    segments: list[SpeakerSegment],
    indices: list[int],
    *,
    batch_size: int,
    pass_label: str,
) -> int:
    """Run one transliteration pass over a list of segment indices.

    Splits the indices into chunks of ``batch_size``, calls Gemini per chunk,
    and applies any returned Hinglish strings IN PLACE on the segments. Returns
    the number of segments actually converted in this pass.

    The retry-pass-on-stragglers loop in ``_transliterate_segments_to_hinglish``
    calls this helper repeatedly with shrinking ``batch_size`` to chase down
    utterances that an earlier pass lost to server-side stream truncation.
    """
    if not indices:
        return 0
    chunks: list[list[int]] = [
        indices[i:i + batch_size] for i in range(0, len(indices), batch_size)
    ]
    pass_converted = 0
    for ci, chunk in enumerate(chunks, 1):
        _raise_if_cancelled()
        chunk_segs = [segments[i] for i in chunk]
        chunk_texts = [(s.text or "").strip() for s in chunk_segs]
        batch_label = f" {pass_label} {ci}/{len(chunks)} (size {len(chunk)})"
        result = _transliterate_one_batch_to_hinglish(
            chunk_texts, batch_label=batch_label
        )
        if result is None:
            logger.warning(
                "Audio: Hinglish batch{} failed; {} segments stay Devanagari",
                batch_label, len(chunk_segs),
            )
            continue

        chunk_converted = 0
        for i, seg in enumerate(chunk_segs):
            if i >= len(result):
                break
            new_text = result[i]
            if not isinstance(new_text, str) or not new_text.strip():
                continue
            new_text = new_text.strip()
            if _has_devanagari(new_text) and new_text == (seg.text or "").strip():
                continue
            seg.text = new_text
            chunk_converted += 1
        pass_converted += chunk_converted
        logger.info(
            "Audio: Hinglish batch{} — {}/{} segments converted",
            batch_label, chunk_converted, len(chunk_segs),
        )
    return pass_converted


def _transliterate_segments_to_hinglish(
    segments: list[SpeakerSegment],
) -> list[SpeakerSegment]:
    """Convert Devanagari Hindi text in each segment to Roman / Hinglish.

    Chirp 3 transcribes Hindi audio in Devanagari script ("मैम, मैं बात कर
    रहा हूं"). The product wants Hinglish output ("Maam, main baat kar raha
    hoon") so a lawyer reading the transcript can scan the spoken content
    without needing Devanagari literacy. Already-Roman / English / mixed
    code-switched portions are preserved verbatim — only the Devanagari runs
    are transliterated.

    Implementation: a multi-pass pipeline that progressively shrinks the
    per-call batch size to defeat server-side stream truncation:

      1. **Pass 1** — batches of ``_HINGLISH_BATCH_SIZE`` (10) over every
         segment that contains Devanagari.
      2. **Pass 2** — if any segments STILL carry Devanagari (e.g. because
         a Pass 1 batch's response truncated mid-array), retry just those
         segments with a smaller batch size.
      3. **Pass 3** — last-ditch one-utterance-per-call retries for the
         residual stragglers.

    The smaller each call's response is, the less surface area there is for
    truncation, so each pass strictly outperforms the previous one on
    coverage. Mutates segments in place AND returns them.
    """
    if not segments:
        return segments

    # Skip the round-trip entirely when no segment carries Devanagari (audio
    # was English-only, or the transcript was already in Roman script).
    if not any(_has_devanagari(seg.text or "") for seg in segments):
        return segments

    if not _gemini_configured():
        logger.warning(
            "Audio: Hinglish transliteration skipped — Gemini not configured; "
            "transcript will retain Devanagari script."
        )
        return segments

    total = len(segments)
    pending = [i for i, s in enumerate(segments) if _has_devanagari(s.text or "")]
    logger.info(
        "Audio: Hinglish transliteration starting — {} of {} segments need "
        "conversion (initial batch size {})",
        len(pending), total, _HINGLISH_BATCH_SIZE,
    )

    # Pass 1 — primary batch size.
    converted = _run_hinglish_pass_on_indices(
        segments, pending,
        batch_size=_HINGLISH_BATCH_SIZE, pass_label="P1",
    )

    # Retry passes — chase down whatever the primary pass left in Devanagari.
    for pass_idx, retry_size in enumerate(_HINGLISH_RETRY_BATCH_SIZES, 2):
        pending = [
            i for i, s in enumerate(segments) if _has_devanagari(s.text or "")
        ]
        if not pending:
            break
        logger.info(
            "Audio: Hinglish retry pass P{} — {} stragglers, batch size {}",
            pass_idx, len(pending), retry_size,
        )
        converted += _run_hinglish_pass_on_indices(
            segments, pending,
            batch_size=retry_size, pass_label=f"P{pass_idx}",
        )

    # Final guaranteed-clean backstop: any segment still carrying Devanagari
    # after every JSON-mode retry exhausted gets one more pass through Gemini
    # in PLAIN-TEXT mode (no JSON wrapper). Plain-text responses are immune
    # to the JSON-truncation failure mode that bit the JSON-mode passes —
    # whatever streamed in is usable Hinglish, not invalid syntax we discard.
    backstop_pending = sum(1 for s in segments if _has_devanagari(s.text or ""))
    if backstop_pending:
        logger.info(
            "Audio: Hinglish plain-text backstop running for {} residual segment(s) "
            "that survived all JSON-mode retry passes",
            backstop_pending,
        )
        backstop_converted = _run_hinglish_plaintext_backstop_on_segments(segments)
        if backstop_converted:
            logger.info(
                "Audio: Hinglish plain-text backstop converted {}/{} residual segment(s)",
                backstop_converted, backstop_pending,
            )
            converted += backstop_converted

    residual = sum(1 for s in segments if _has_devanagari(s.text or ""))
    logger.info(
        "Audio: Hinglish transliteration applied to {}/{} segments "
        "({} still Devanagari after all passes including plain-text backstop)",
        converted, total, residual,
    )
    return segments


_TRANSCRIPT_LINE_RE = re.compile(
    r"^\s*(?P<prefix>\[\d{2}:\d{2}(?::\d{2})?\]\s*[^:]+?:\s*)"
    r"(?P<text>.*)$"
)


def transliterate_formatted_transcript_to_hinglish(formatted: str) -> str:
    """Convert Devanagari Hindi text inside an already-formatted transcript
    to Roman / Hinglish, preserving timestamps (``[MM:SS]``), speaker labels
    (``Receiver:`` / ``Caller:`` / ``Speaker A:``), punctuation and line
    breaks. Used to retroactively heal cached transcripts that were generated
    before Hinglish output was supported.

    Implementation: parse the formatted transcript into per-line entries,
    extract the spoken text portion of each line, run the texts through the
    SAME batched transliteration as the live audio path
    (`_transliterate_one_batch_to_hinglish`), then re-assemble the lines
    with original timestamps + speaker labels intact. This inherits the
    chunked / repair-friendly behaviour and avoids the one-shot truncation
    failure mode that bit the server.

    Returns the (possibly-transliterated) string. Returns the input unchanged
    on any failure — Devanagari is still readable so this is lossless.
    """
    if not formatted or not _has_devanagari(formatted):
        return formatted
    if not _gemini_configured():
        logger.warning(
            "Audio: cannot heal cached Devanagari transcript — Gemini not "
            "configured; transcript stays in Devanagari."
        )
        return formatted

    # Parse line-by-line into (prefix, text) pairs. Lines that don't match the
    # `[MM:SS] Label: text` shape are kept verbatim with prefix="" and the
    # whole line as text — they get transliterated and re-emitted as-is.
    lines = formatted.split("\n")
    prefixes: list[str] = []
    texts: list[str] = []
    needs_translit_idx: list[int] = []
    for i, line in enumerate(lines):
        m = _TRANSCRIPT_LINE_RE.match(line)
        if m:
            prefixes.append(m.group("prefix"))
            texts.append(m.group("text"))
        else:
            prefixes.append("")
            texts.append(line)
        if _has_devanagari(texts[-1]):
            needs_translit_idx.append(i)

    if not needs_translit_idx:
        return formatted  # Nothing to transliterate after parsing.

    total_to_translit = len(needs_translit_idx)
    logger.info(
        "Audio: cached transcript heal starting — {} of {} lines need "
        "transliteration (initial batch size {})",
        total_to_translit, len(lines), _HINGLISH_BATCH_SIZE,
    )

    def _run_heal_pass(pending_line_idx: list[int], *, batch_size: int, label: str) -> int:
        """Run one heal pass over the given line indices. Mutates ``texts``
        in place and returns the count of lines successfully converted."""
        if not pending_line_idx:
            return 0
        chunks = [
            pending_line_idx[i:i + batch_size]
            for i in range(0, len(pending_line_idx), batch_size)
        ]
        converted = 0
        for ci, chunk in enumerate(chunks, 1):
            chunk_texts = [texts[i] for i in chunk]
            batch_label = f" heal {label} {ci}/{len(chunks)} (size {len(chunk)})"
            result = _transliterate_one_batch_to_hinglish(
                chunk_texts, batch_label=batch_label
            )
            if result is None:
                logger.warning(
                    "Audio: cached heal batch{} failed; {} lines stay Devanagari",
                    batch_label, len(chunk_texts),
                )
                continue
            chunk_converted = 0
            for j, line_idx in enumerate(chunk):
                if j >= len(result):
                    break
                new_text = result[j]
                if not isinstance(new_text, str) or not new_text.strip():
                    continue
                new_text = new_text.strip()
                if _has_devanagari(new_text) and new_text == texts[line_idx].strip():
                    continue
                texts[line_idx] = new_text
                chunk_converted += 1
            converted += chunk_converted
            logger.info(
                "Audio: cached heal batch{} — {}/{} lines converted",
                batch_label, chunk_converted, len(chunk_texts),
            )
        return converted

    # Pass 1 — primary batch size.
    healed_count = _run_heal_pass(
        needs_translit_idx, batch_size=_HINGLISH_BATCH_SIZE, label="P1"
    )

    # Retry passes — chase down stragglers with shrinking batch sizes.
    for pass_idx, retry_size in enumerate(_HINGLISH_RETRY_BATCH_SIZES, 2):
        residual_idx = [i for i in needs_translit_idx if _has_devanagari(texts[i])]
        if not residual_idx:
            break
        logger.info(
            "Audio: cached heal retry P{} — {} stragglers, batch size {}",
            pass_idx, len(residual_idx), retry_size,
        )
        healed_count += _run_heal_pass(
            residual_idx, batch_size=retry_size, label=f"P{pass_idx}"
        )

    # Final guaranteed-clean backstop: any line still in Devanagari after
    # the JSON-mode passes gets one more pass through Gemini in plain-text
    # mode (no JSON envelope). Same rationale as the live-transcribe path.
    backstop_idx = [i for i in needs_translit_idx if _has_devanagari(texts[i])]
    if backstop_idx:
        logger.info(
            "Audio: cached heal plain-text backstop running for {} residual line(s)",
            len(backstop_idx),
        )
        backstop_converted = _run_hinglish_plaintext_backstop_on_lines(
            texts, backstop_idx
        )
        if backstop_converted:
            logger.info(
                "Audio: cached heal plain-text backstop converted {}/{} residual line(s)",
                backstop_converted, len(backstop_idx),
            )
            healed_count += backstop_converted

    if healed_count == 0:
        return formatted

    rebuilt = "\n".join(prefixes[i] + texts[i] for i in range(len(lines)))
    residual = sum(1 for i in needs_translit_idx if _has_devanagari(texts[i]))
    logger.info(
        "Audio: cached transcript healed — {}/{} lines converted "
        "({} still Devanagari after plain-text backstop) ({} chars  {} chars)",
        healed_count, total_to_translit, residual, len(formatted), len(rebuilt),
    )
    return rebuilt


def _format_transcript_with_speakers(segments: list[SpeakerSegment]) -> str:
    """Produce ``[MM:SS] <label>: text`` lines for the document_assessments transcript.

    ``<label>`` is ``Caller`` / ``Receiver`` for a two-person call whose roles
    were inferred, and ``Speaker A``, ``Speaker B``, ``Speaker C``... otherwise
    (always for three or more speakers).
    """
    if not segments:
        return ""
    letter_map = _build_speaker_letter_map(segments)
    label_map = _build_role_label_map(segments, letter_map)
    lines: list[str] = []
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        ts = _format_mmss(seg.start_time or 0.0)
        label = label_map.get(int(seg.speaker_tag or 0), f"Speaker {letter_map.get(int(seg.speaker_tag or 0), '?')}")
        lines.append(f"[{ts}] {label}: {text}")
    return "\n".join(lines)


# ── Sync orchestration ────────────────────────────────────────────────────────
def _sync_transcribe(
    file_path: str,
    *,
    languages: list[str],
    min_speakers: int,
    max_speakers: int,
    chirp_region: str,
    enable_denoiser: bool,
    enable_role_inference: bool,
    cancel_event: Optional[threading.Event] = None,
) -> AudioTranscriptionResult:
    # This thread runs in its own copy of the caller's context, so setting the
    # event here is visible only to this transcription and its window workers.
    _CANCEL_EVENT.set(cancel_event)
    if not os.path.exists(file_path):
        return AudioTranscriptionResult(success=False, error="file_not_found")

    use_aws = settings.speech_provider == "aws"
    if not use_aws and not _SPEECH_AVAILABLE:
        return AudioTranscriptionResult(
            success=False,
            error=f"google-cloud-speech not installed: {_SPEECH_IMPORT_ERROR}",
        )

    duration_seconds: Optional[float] = None
    try:
        duration_seconds = _probe_duration_seconds(file_path)
        if duration_seconds is not None:
            logger.info("Audio: duration {:.0f}s", duration_seconds)

        if use_aws:
            transcript_result = _transcribe_with_aws(
                audio_file=file_path,
                language_codes=languages,
                min_speakers=min_speakers,
                max_speakers=max_speakers,
                duration_seconds=duration_seconds,
            )
        else:
            transcript_result = _transcribe_offline_with_diarization(
                audio_file=file_path,
                project_id=None,
                language_codes=languages,
                min_speakers=min_speakers,
                max_speakers=max_speakers,
                chirp_region=chirp_region,
                enable_denoiser=enable_denoiser,
                duration_seconds=duration_seconds,
            )
    except TranscriptionCancelled:
        logger.warning("Audio: transcription cancelled before recognition finished")
        return AudioTranscriptionResult(
            success=False, error="transcription_cancelled", duration_seconds=duration_seconds
        )
    except Exception as exc:
        logger.error("Audio transcription failed: {}", exc)
        return AudioTranscriptionResult(
            success=False, error=f"transcription_failed: {exc}", duration_seconds=duration_seconds
        )

    raw_transcript = (transcript_result.raw_transcript or "").strip()
    if not raw_transcript:
        return AudioTranscriptionResult(
            success=False,
            error="empty_transcript",
            detected_languages=transcript_result.detected_languages,
            speaker_source=transcript_result.speaker_source,
            duration_seconds=duration_seconds,
        )

    segments = _build_speaker_segments(transcript_result)
    if not segments:
        # Single-speaker fallback — preserve content even without diarization.
        segments = [SpeakerSegment(speaker_tag=1, text=raw_transcript)]
        transcript_result.speaker_source = "no_diarization"

    initial_speaker_count = len({s.speaker_tag for s in segments})
    logger.info(
        "Audio: speaker_source={}, raw segments={}, unique speakers={}",
        transcript_result.speaker_source, len(segments), initial_speaker_count,
    )

    max_used = int(transcript_result.max_speakers_used or max_speakers)
    reliable = transcript_result.native_tags_reliable
    mode = "native"
    # Choose whose speaker tags to trust (native vs a Gemini text pass).
    # ``timed_turns`` carries the word timestamps so re-diarized segments keep
    # their times instead of all collapsing to [00:00].
    if enable_role_inference:
        segments, transcript_result.speaker_source, mode = _choose_speaker_segments(
            segments, transcript_result, raw_transcript, max_speakers=max_used
        )
    else:
        segments = _merge_consecutive_same_speaker(segments)

    # Near-silent cap: fold speakers with almost no words into a neighbour
    # (3+ speakers only, never below 2). Only a result still above the
    # configured maximum collapses to one speaker; that can happen only on the
    # unreliable chunked path or after a stitch that minted extra speakers.
    segments, near_silent_merged = _merge_near_silent_speakers(segments)
    if len(_distinct_tags(segments)) > max_used:
        logger.warning(
            "Audio: {} distinct speakers exceed the maximum {}; collapsing to one speaker",
            len(_distinct_tags(segments)), max_used,
        )
        for seg in segments:
            seg.speaker_tag = 1
            seg.inferred_role = None
        segments = _merge_consecutive_same_speaker(segments)
        transcript_result.speaker_source = "collapsed_no_diarization"

    final_count = len({t for t in _distinct_tags(segments) if t > 0})
    logger.info(
        "Audio: diarization mode={} native_speakers={} reliable={} final_speakers={} "
        "near_silent_merged={} source={}",
        mode, initial_speaker_count, reliable, final_count, near_silent_merged,
        transcript_result.speaker_source,
    )

    role_inference: Optional[RoleInference] = None
    if final_count >= 3:
        # Three or more speakers always get neutral Speaker A, B, C... labels.
        for seg in segments:
            seg.inferred_role = None
    elif enable_role_inference and segments and final_count == 2:
        # When the speaker tags came from the 2-speaker `_gemini_full_diarization`
        # pass, its PROMPT has already pinned roles per tag:
        #   tag 1 = Lawyer, tag 2 = Caller (= victim_party).
        # So we derive `inferred_role` directly from the tag — no second
        # Gemini call needed (and no second Gemini failure mode).
        if transcript_result.speaker_source == "gemini_diarization":
            implicit_role_by_tag = {1: "lawyer", 2: "victim_party"}
            for seg in segments:
                tag = int(seg.speaker_tag or 0)
                if tag in implicit_role_by_tag:
                    seg.inferred_role = implicit_role_by_tag[tag]
            logger.info(
                "Audio: roles derived from gemini_diarization tags "
                "(tag 1=lawyer, tag 2=caller) — skipping role-inference Gemini call"
            )
        else:
            # Native tags or the neutral N-speaker pass: reliable tags but no
            # role meaning. Run the role-inference call, heuristic on failure.
            role_inference = _infer_speaker_roles_with_gemini(segments)
            if role_inference:
                for seg in segments:
                    inferred = role_inference.role_by_speaker.get(seg.speaker_tag)
                    if inferred and inferred != "unknown":
                        seg.inferred_role = inferred
            else:
                heuristic_roles = _heuristic_speaker_roles(segments)
                if heuristic_roles:
                    for seg in segments:
                        role = heuristic_roles.get(int(seg.speaker_tag or 0))
                        if role:
                            seg.inferred_role = role
                    logger.info(
                        "Audio: applied heuristic role inference {}",
                        heuristic_roles,
                    )
    else:
        # One speaker: role labels would be misleading for a single tag.
        logger.debug(
            "Audio: single-speaker source ({}); skipping role inference",
            transcript_result.speaker_source,
        )

    # Devanagari → Hinglish: convert Hindi script to Roman so the transcript
    # is readable for users not literate in Devanagari. English / code-switched
    # portions are preserved verbatim. Runs in-place; on any failure the
    # segments stay in their original script (lossless). Track whether the
    # source had Devanagari so we know to rebuild raw_transcript afterwards.
    original_had_devanagari = _has_devanagari(raw_transcript) or any(
        _has_devanagari(s.text or "") for s in segments
    )
    try:
        segments = _transliterate_segments_to_hinglish(segments)
    except TranscriptionCancelled:
        raise
    except Exception as exc:
        # Cosmetic step over a finished, already-billed transcript: a failure
        # keeps the Devanagari text instead of discarding the whole recording.
        logger.opt(exception=exc).error(
            "Audio: Hinglish transliteration failed; keeping the original script"
        )

    formatted = _format_transcript_with_speakers(segments)

    seg_dicts: list[dict[str, Any]] = []
    letter_map = _build_speaker_letter_map(segments)
    label_map = _build_role_label_map(segments, letter_map)
    for seg in segments:
        d = asdict(seg)
        tag = int(seg.speaker_tag or 0)
        d["speaker_label"] = label_map.get(tag, f"Speaker {letter_map.get(tag, '?')}")
        seg_dicts.append(d)

    # If the source had Devanagari, rebuild raw_transcript from the
    # (now-transliterated) segments so downstream consumers — vector store
    # ingestion, Gemini analysis on raw_transcript, summary/strength
    # generation — see the same Hinglish script the FE renders. If
    # transliteration partially failed, the leftover Devanagari segments are
    # carried through verbatim (still readable, no data loss).
    if original_had_devanagari:
        rebuilt_raw = " ".join(
            (s.text or "").strip() for s in segments if (s.text or "").strip()
        ).strip()
        if rebuilt_raw:
            raw_transcript = rebuilt_raw

    return AudioTranscriptionResult(
        success=True,
        transcript=formatted,
        raw_transcript=raw_transcript,
        segments=seg_dicts,
        detected_languages=transcript_result.detected_languages,
        speaker_source=transcript_result.speaker_source or "diarization",
        duration_seconds=duration_seconds,
    )


# ── Public async entry point ──────────────────────────────────────────────────
async def transcribe_audio(
    file_path: str,
    *,
    languages: Optional[list[str]] = None,
    min_speakers: Optional[int] = None,
    max_speakers: Optional[int] = None,
    chirp_region: Optional[str] = None,
    enable_denoiser: bool = True,
    enable_role_inference: bool = True,
) -> AudioTranscriptionResult:
    """Transcribe a local audio file with speaker diarization.

    Heavy work runs inside ``asyncio.to_thread`` so the event loop stays
    responsive. Returns an ``AudioTranscriptionResult`` — never raises for the
    common failure modes (empty audio, missing creds, ffmpeg errors, GCP
    failures); the caller should branch on ``result.success`` and fall back to
    ``transcript_status: "failed"`` when False.
    """
    langs = languages or _settings_languages() or DEFAULT_LANGUAGE_CODES
    min_s = int(min_speakers if min_speakers is not None else getattr(settings, "audio_min_speakers", 1))
    max_s = int(max_speakers if max_speakers is not None else getattr(settings, "audio_max_speakers", 8))
    region = (
        chirp_region
        or getattr(settings, "chirp_region", None)
        or DEFAULT_CHIRP_REGION
    )
    cancel_event = threading.Event()

    def _run_in_thread() -> AudioTranscriptionResult:
        try:
            return _sync_transcribe(
                file_path,
                languages=langs,
                min_speakers=min_s,
                max_speakers=max_s,
                chirp_region=region,
                enable_denoiser=enable_denoiser,
                enable_role_inference=enable_role_inference,
                cancel_event=cancel_event,
            )
        except TranscriptionCancelled:
            # Raised by a checkpoint after recognition (diarization blocks,
            # transliteration batches). Nobody awaits this result any more.
            return AudioTranscriptionResult(success=False, error="transcription_cancelled")

    try:
        return await asyncio.to_thread(_run_in_thread)
    except asyncio.CancelledError:
        # asyncio cannot interrupt the worker thread. Signal it so it stops at
        # its next checkpoint instead of running (and billing) for hours.
        cancel_event.set()
        logger.warning("Audio: transcription task cancelled; stopping worker at next checkpoint")
        raise


def _settings_languages() -> Optional[list[str]]:
    raw = getattr(settings, "audio_languages", None)
    if not raw:
        return None
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [code.strip() for code in str(raw).split(",") if code.strip()]
