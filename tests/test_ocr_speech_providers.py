"""Google / AWS switch for OCR and speech. No network: AWS clients are real
botocore clients behind a Stubber, so every request is checked against AWS's
own service model."""

from __future__ import annotations

import io
import json
import sys
import threading
import wave
from pathlib import Path

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from PIL import Image
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.processing.audio_transcription as at  # noqa: E402
from app.ai import gate0_meter, pricing  # noqa: E402
from app.ai.pricing import service_price_for  # noqa: E402
from app.ai.usage import capture_usage  # noqa: E402
from app.core.config import Settings, settings  # noqa: E402
from app.processing import file_handlers as fh  # noqa: E402
from app.processing import ocr, ocr_textract, speech_transcribe  # noqa: E402

_KEYS = {"aws_access_key_id": "x", "aws_secret_access_key": "x"}


def _client(service):
    return boto3.client(service, region_name="ap-south-1", **_KEYS)


def _image(width=1000, height=1000, fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format=fmt)
    return buf.getvalue()


# --- the switch -------------------------------------------------------------


def test_google_is_the_default_and_a_typo_stops_start_up():
    fields = Settings.model_fields
    assert fields["ocr_provider"].default == fields["speech_provider"].default == "google"
    for name in ("ocr_provider", "speech_provider"):
        with pytest.raises(ValidationError) as caught:
            Settings(_env_file=None, socket_url="http://x.invalid", secret_key="x" * 40,
                     qdrant_url="http://x.invalid", **{name: "amazn"})
        assert [e["loc"] for e in caught.value.errors()] == [(name,)]


def test_google_setting_never_touches_aws(monkeypatch):
    monkeypatch.setattr(settings, "ocr_provider", "google")
    monkeypatch.setattr(ocr_textract, "read", lambda b: pytest.fail("AWS called"))
    monkeypatch.setattr(ocr, "_api_key", lambda: "")
    assert "Vision API key" in ocr.ocr_image(_image()).error


def test_google_speech_setting_never_touches_aws(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "speech_provider", "google")
    monkeypatch.setattr(at, "_SPEECH_AVAILABLE", True)
    monkeypatch.setattr(at, "_probe_duration_seconds", lambda p: 2.0)
    monkeypatch.setattr(at, "_transcribe_with_aws", lambda **k: pytest.fail("AWS called"))
    words = [at.RecognizedWord(1, "Hello.", 0.0, 0.4)]
    monkeypatch.setattr(
        at, "_transcribe_offline_with_diarization",
        lambda **k: at.TranscriptResult(
            raw_transcript="Hello.", detected_languages=["en-IN"], words=words))
    out = at._sync_transcribe(
        _wav(tmp_path / "a.wav"), languages=["en-IN"], min_speakers=1, max_speakers=2,
        chirp_region="us", enable_denoiser=True, enable_role_inference=False)
    assert out.success and "Hello." in out.transcript


# --- Textract ---------------------------------------------------------------


def _word(text, left, top, width=0.095, conf=96.0, flipped=False):
    right = left - width if flipped else left + width
    return {
        "BlockType": "WORD", "Text": text, "Confidence": conf,
        "Geometry": {
            "BoundingBox": {"Left": left, "Top": top, "Width": width, "Height": 0.02},
            "Polygon": [{"X": left, "Y": top}, {"X": right, "Y": top},
                        {"X": right, "Y": top + 0.02}, {"X": left, "Y": top + 0.02}],
        },
    }


@pytest.fixture
def textract(monkeypatch):
    monkeypatch.setattr(settings, "ocr_provider", "aws")
    monkeypatch.setattr(settings, "aws_region", "ap-south-1")
    monkeypatch.setattr(ocr, "_vision_client", lambda: pytest.fail("Google called"))
    client = _client("textract")
    monkeypatch.setattr(ocr_textract, "_textract_client", lambda: client)
    with Stubber(client) as stub:
        yield stub


_SENTENCE = ["renewed", "from", "02-05-2006", "to", "02-05-2012", "by", "the", "lessor."]


def test_textract_text_is_rebuilt_in_reading_order_and_billed_once(textract):
    words = [_word(t, 0.05 + i * 0.1, 0.1) for i, t in enumerate(_SENTENCE)]
    # Textract may return fragments out of order: the dates must not swap.
    blocks = [words[4], *words[:4], *words[5:]]
    textract.add_response(
        "detect_document_text", {"Blocks": blocks}, {"Document": {"Bytes": ANY}})
    with capture_usage() as usage:
        text = fh.FileProcessor.extract_text_from_image(_image(), mark_pages=True)
    assert text == "--- Page 1 ---\n" + " ".join(_SENTENCE)
    assert usage.ocr_units == 1
    textract.assert_no_pending_responses()


def test_textract_keeps_its_own_order_for_a_rotated_page(textract):
    blocks = [{"BlockType": "LINE", "Text": "its own order", "Confidence": 99.0}]
    blocks += [_word(t, 0.9 - i * 0.1, 0.1, flipped=True) for i, t in enumerate(_SENTENCE)]
    textract.add_response("detect_document_text", {"Blocks": blocks})
    assert ocr.ocr_image(_image()).text == "its own order"


def test_textract_low_confidence_uses_the_shared_threshold(textract):
    textract.add_response(
        "detect_document_text",
        {"Blocks": [{"BlockType": "LINE", "Text": "smudged"}, _word("smudged", 0.1, 0.1, conf=55.0)]})
    result = ocr.ocr_image(_image())
    assert result.confidence == pytest.approx(0.55) and result.low_confidence


def test_textract_failure_is_reported_not_billed_and_not_sent_to_google(textract):
    textract.add_client_error("detect_document_text", "AccessDeniedException", "no permission")
    with capture_usage() as usage:
        text = fh.FileProcessor.extract_text_from_image(_image())
    assert text.startswith("[Error extracting text from image: Amazon Textract error")
    assert usage.ocr_units == 0


def test_blank_page_and_missing_region(textract, monkeypatch):
    textract.add_response("detect_document_text", {"Blocks": [{"BlockType": "PAGE"}]})
    assert fh.FileProcessor.extract_text_from_image(_image()) == "[No text detected in image]"
    monkeypatch.setattr(settings, "aws_region", None)
    assert "set AWS_REGION" in fh.FileProcessor.extract_text_from_image(_image())


def test_word_boxes_are_in_image_pixels(textract):
    textract.add_response("detect_document_text", {"Blocks": [_word("Court", 0.1, 0.5)]})
    (x0, y0, x1, y1, text), = ocr.ocr_word_boxes(_image(2000, 1000))
    assert (x0, y0, x1, y1) == pytest.approx((200, 500, 390, 520)) and text == "Court"


def test_images_textract_would_reject_are_converted():
    data, width, height = ocr_textract._acceptable(_image(12_000, 100))
    assert max(Image.open(io.BytesIO(data)).size) <= ocr_textract.MAX_IMAGE_SIDE
    assert (width, height) == (12_000, 100)  # boxes stay in the original's pixels
    data, *_ = ocr_textract._acceptable(_image(50, 50, "BMP"))
    assert Image.open(io.BytesIO(data)).format == "PNG"


# --- Transcribe -------------------------------------------------------------


def _wav(path, seconds=2):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * seconds)
    return str(path)


def _item(text, start, speaker):
    return {"type": "pronunciation", "start_time": str(start), "end_time": str(start + 0.4),
            "speaker_label": speaker, "alternatives": [{"content": text, "confidence": "0.9"}]}


_PAYLOAD = {"results": {
    "transcripts": [{"transcript": "Hello. Yes?"}],
    "language_codes": [{"language_code": "en-IN"}, {"language_code": "hi-IN"}],
    "items": [
        _item("Hello", 0.0, "spk_0"),
        {"type": "punctuation", "speaker_label": "spk_0", "alternatives": [{"content": "."}]},
        _item("Yes", 1.0, "spk_1"),
        {"type": "punctuation", "speaker_label": "spk_1", "alternatives": [{"content": "?"}]},
    ],
}}


class _S3:
    def __init__(self, payload=_PAYLOAD):
        self.payload, self.objects, self.uploaded, self.deleted = payload, set(), [], []

    def upload_file(self, path, bucket, key):
        self.uploaded.append(key)

    def get_object(self, Bucket, Key):
        body = json.dumps(self.payload).encode()
        return {"Body": StreamingBody(io.BytesIO(body), len(body))}

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)


@pytest.fixture
def aws_speech(monkeypatch):
    monkeypatch.setattr(settings, "speech_provider", "aws")
    monkeypatch.setattr(settings, "aws_region", "ap-south-1")
    monkeypatch.setattr(settings, "aws_audio_bucket", "case-audio")
    monkeypatch.setattr(speech_transcribe.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        at, "_transcribe_offline_with_diarization", lambda **k: pytest.fail("Google called"))
    s3, client = _S3(), _client("transcribe")
    monkeypatch.setattr(
        speech_transcribe, "_aws_client", lambda name: s3 if name == "s3" else client)
    with Stubber(client) as stub:
        yield s3, stub


def _job(status, **extra):
    return {"TranscriptionJob": {"TranscriptionJobStatus": status, **extra}}


def _clip(path, **kw):
    kw.setdefault("languages", ["en-IN", "hi-IN"])
    kw.setdefault("max_speakers", 8)
    return speech_transcribe.transcribe_clip(path, duration_seconds=2.0, **kw)


def test_transcribe_end_to_end_with_speakers_billing_and_cleanup(tmp_path, monkeypatch, aws_speech):
    s3, stub = aws_speech
    stub.add_response("start_transcription_job", {}, {
        "TranscriptionJobName": ANY, "Media": ANY, "MediaFormat": "wav",
        "OutputBucketName": "case-audio", "OutputKey": ANY,
        "IdentifyMultipleLanguages": True, "LanguageOptions": ["en-IN", "hi-IN"],
        "Settings": {"ShowSpeakerLabels": True, "MaxSpeakerLabels": 8},
    })
    stub.add_response("get_transcription_job", _job("IN_PROGRESS"))
    stub.add_response("get_transcription_job", _job("COMPLETED"))
    stub.add_response("delete_transcription_job", {})
    wav = _wav(tmp_path / "a.wav")
    monkeypatch.setattr(at, "_probe_duration_seconds", lambda p: 2.0)
    monkeypatch.setattr(
        at, "_prepare_audio_for_recognition", lambda p: at.PreparedAudio(p, 16000, 1))
    with capture_usage() as usage:
        out = at._sync_transcribe(
            wav, languages=["en-IN", "hi-IN"], min_speakers=1, max_speakers=8, chirp_region="us",
            enable_denoiser=True, enable_role_inference=False)
    assert out.success, out.error
    assert out.transcript.splitlines() == ["[00:00] Speaker A: Hello.", "[00:01] Speaker B: Yes?"]
    assert out.detected_languages == ["en-IN", "hi-IN"]
    assert usage.stt_seconds == 2.0
    assert len(s3.deleted) == 2 and s3.uploaded[0] in s3.deleted
    stub.assert_no_pending_responses()


def test_failed_job_is_not_billed_and_is_cleaned_up(tmp_path, aws_speech):
    s3, stub = aws_speech
    stub.add_response("start_transcription_job", {})
    stub.add_response("get_transcription_job", _job("FAILED", FailureReason="bad audio"))
    stub.add_response("delete_transcription_job", {})
    with capture_usage() as usage, pytest.raises(speech_transcribe.JobFailed, match="bad audio"):
        _clip(_wav(tmp_path / "a.wav"))
    assert usage.stt_seconds == 0 and len(s3.deleted) == 2


def test_stop_while_waiting_cleans_up_and_bills_the_job_aws_still_runs(tmp_path, aws_speech):
    s3, stub = aws_speech
    stub.add_response("start_transcription_job", {})
    stub.add_response("get_transcription_job", _job("IN_PROGRESS"))
    stub.add_response("delete_transcription_job", {})
    checks = iter([None, None, None, at.TranscriptionCancelled("stop")])

    def check():
        exc = next(checks)
        if exc:
            raise exc

    with capture_usage() as usage, pytest.raises(at.TranscriptionCancelled):
        _clip(_wav(tmp_path / "a.wav"), check_cancelled=check)
    assert usage.stt_seconds == 2.0 and len(s3.deleted) == 2


def test_job_that_never_finishes_times_out(tmp_path, monkeypatch, aws_speech):
    _s3, stub = aws_speech
    monkeypatch.setattr(settings, "transcribe_job_timeout_seconds", -1.0)
    stub.add_response("start_transcription_job", {})
    stub.add_response("get_transcription_job", _job("QUEUED"))
    stub.add_response("delete_transcription_job", {})
    with pytest.raises(RuntimeError, match="not finished"):
        speech_transcribe.transcribe_clip(
            _wav(tmp_path / "a.wav"), languages=["en-IN"], max_speakers=2, duration_seconds=-1.0)


def test_job_request_shapes():
    one = speech_transcribe.job_request("j", "b", ["hi-IN"], 1)
    assert one["LanguageCode"] == "hi-IN"
    assert not {"Settings", "IdentifyMultipleLanguages"} & set(one)
    many = speech_transcribe.job_request("j", "b", at.DEFAULT_LANGUAGE_CODES, 99)
    assert len(many["LanguageOptions"]) == 5
    assert many["Settings"]["MaxSpeakerLabels"] == 30
    alias = speech_transcribe.job_request("j", "b", ["pa-Guru-IN"], 2)
    assert alias["LanguageCode"] == "pa-IN"


def test_long_recording_is_windowed_with_offsets(monkeypatch, aws_speech):
    monkeypatch.setattr(at, "_detect_silence_split_points", lambda p: [])
    clips, lock = {}, threading.Lock()

    def cut(source, out, start, end):
        with lock:
            clips[out] = (start, end)
        return _wav(out, 1)

    monkeypatch.setattr(at, "_extract_wav_clip", cut)

    # The recording: "word<n>" is spoken at second n, every 5 seconds.
    def fake(path, *, time_offset, **kw):
        start, end = clips[path]
        assert time_offset == start and end - start <= speech_transcribe.MAX_FILE_SECONDS
        said = range(-(-int(start) // 5) * 5, int(end), 5)
        items = [_item(f"word{n}", n - start, f"spk_{n // 5 % 2}") for n in said]
        return speech_transcribe.parse_transcript({"results": {"items": items}}, time_offset)

    monkeypatch.setattr(speech_transcribe, "transcribe_clip", fake)
    out = at._transcribe_with_aws("x.mp3", ["en-IN"], 1, 8, duration_seconds=7000.0)
    assert len(clips) == 3
    # Every word once, at its real time, despite the overlap between clips.
    assert [w.word for w in out.words] == [f"word{n}" for n in range(0, 7000, 5)]
    assert all(w.start_time == pytest.approx(int(w.word[4:])) for w in out.words)
    assert len({w.speaker_tag for w in out.words}) == 2 and out.timed_turns


def test_missing_bucket_fails_with_a_clear_message(tmp_path, monkeypatch, aws_speech):
    monkeypatch.setattr(settings, "aws_audio_bucket", None)
    out = at._sync_transcribe(
        _wav(tmp_path / "a.wav"), languages=["en-IN"], min_speakers=1, max_speakers=2,
        chirp_region="us", enable_denoiser=True, enable_role_inference=False)
    assert not out.success and "AWS_AUDIO_BUCKET" in out.error


# --- cost -------------------------------------------------------------------


def test_price_and_gate0_record_follow_the_provider(monkeypatch):
    for name in ("ocr_price_per_1k_units", "stt_price_per_minute"):
        monkeypatch.setattr(settings, name, None)
    monkeypatch.setattr(settings, "speech_provider", "google")
    assert service_price_for(stt_seconds=600)["sttPrice"] == 0.16
    assert gate0_meter.build_record("STT", 60)["routed_provider"] == "google"
    monkeypatch.setattr(settings, "speech_provider", "aws")
    monkeypatch.setattr(settings, "ocr_provider", "aws")
    assert service_price_for(stt_seconds=600)["sttPrice"] == 0.06
    record = gate0_meter.build_record("OCR", 1)
    assert (record["routed_provider"], record["routed_model"]) == ("aws", "aws-textract")
    record = gate0_meter.build_record("STT", 60)
    assert (record["routed_provider"], record["routed_model"]) == ("aws", "aws-transcribe")
    # Both clouds charge the same for OCR today, so tell the two rates apart.
    monkeypatch.setattr(pricing, "OCR_PRICE_PER_1K_UNITS_AWS", 9.0)
    assert service_price_for(ocr_units=1000)["ocrPrice"] == 9.0
    monkeypatch.setattr(settings, "stt_price_per_minute", 1.0)
    assert service_price_for(stt_seconds=60)["sttPrice"] == 1.0
