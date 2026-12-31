"""SIM-319: draft and template Word files on Google or AWS. No network."""

from __future__ import annotations

import datetime as dt
import re

import pytest

import app.llm.providers.aws as aws
from app.core.config import Settings, settings
from app.llm import stack
from app.storage import draft_files, gcs, object_store

WS = "6af5743ad8e1c12884c13492"
BUCKET, REGION = "fictional-files", "ap-south-1"


class FakeS3:
    """Keeps objects in memory; lists two per page, as S3 lists in pages."""

    def __init__(self):
        self.objects, self.fail_delete = {}, False

    def put_object(self, *, Bucket, Key, Body, ContentType):
        assert Bucket == BUCKET
        self.objects[Key], self.content_type = Body, ContentType

    def get_object(self, *, Bucket, Key):
        import io

        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, *, Bucket, Key):
        if self.fail_delete:
            raise RuntimeError("simulated storage outage")
        del self.objects[Key]

    def get_paginator(self, _name):
        return self

    def paginate(self, *, Bucket, Prefix):
        keys = [k for k in sorted(self.objects) if k.startswith(Prefix)]
        yield from ({"Contents": [{"Key": k} for k in keys[i:i + 2]]} for i in range(0, len(keys), 2))
        yield {}

    def generate_presigned_url(self, _op, *, Params, ExpiresIn):
        self.ttl = ExpiresIn
        return f"https://{BUCKET}.s3.{REGION}.amazonaws.com/{Params['Key']}?X-Amz-Signature=x"


def _refuse(*_a, **_k):
    raise AssertionError("the other cloud was used")


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    for name, value in (("storage_provider", "aws"), ("aws_audio_bucket", BUCKET),
                        ("aws_region", REGION), ("gcs_docx_bucket_name", None)):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(object_store, "_s3", lambda: fake)
    monkeypatch.setattr(gcs, "get_gcs_client", _refuse)
    return fake


def test_draft_goes_to_s3_with_the_link_the_backend_accepts(s3):
    url = draft_files.upload_draft_docx(WS, b"docx")
    # SIM-316: our bucket's address, drafts/<workspaceId>/<32 hex>.docx.
    assert re.fullmatch(
        rf"https://{BUCKET}\.s3\.{REGION}\.amazonaws\.com/drafts/{WS}/[0-9a-f]{{32}}\.docx",
        url.split("?")[0],
    )
    assert list(s3.objects.values()) == [b"docx"] and 60 <= s3.ttl <= 900
    assert s3.content_type == draft_files.DOCX_MIME


@pytest.mark.parametrize("region", [REGION, "us-east-1"])
def test_the_real_sdk_signs_that_address(monkeypatch, region):
    pytest.importorskip("boto3")
    for name, value in (("AWS_ACCESS_KEY_ID", "fictional"), ("AWS_SECRET_ACCESS_KEY", "fictional")):
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(aws, "_sync_clients", {})
    for name, value in (("storage_provider", "aws"), ("aws_audio_bucket", BUCKET), ("aws_region", region)):
        monkeypatch.setattr(settings, name, value)
    url = object_store.signed_link("drafts/w/a.docx", dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=15))
    assert url.startswith(f"https://{BUCKET}.s3.{region}.amazonaws.com/drafts/w/a.docx?")
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url


def test_template_file_round_trip(s3):
    uri = object_store.upload("ai-templates/u/t.docx", b"layout", draft_files.DOCX_MIME)
    assert uri == f"s3://{BUCKET}/ai-templates/u/t.docx"
    assert object_store.is_readable(uri) and object_store.download(uri) == b"layout"


def test_an_address_on_the_other_cloud_is_never_opened(s3, monkeypatch):
    assert not object_store.is_readable("gs://old/ai-templates/u/t.docx")
    with pytest.raises(ValueError):
        object_store.download("gs://old/ai-templates/u/t.docx")
    monkeypatch.setattr(settings, "storage_provider", None)
    assert not object_store.is_readable(f"s3://{BUCKET}/x") and not object_store.is_readable(None)


async def test_a_template_saved_on_google_is_rebuilt_from_its_original(s3, monkeypatch):
    from app.langgraph.drafting_agent import DraftingAgent

    asked = []

    async def backfill(self, *, tpl, user_id, template_id):
        asked.append(template_id)
        return None

    async def purge(self, **_k):
        raise AssertionError("the template was deleted")

    # The render path swallows storage errors, so a refusal alone proves nothing.
    opened = []
    monkeypatch.setattr(object_store, "download", opened.append)
    monkeypatch.setattr(gcs, "download_bytes", lambda *a: opened.append(a))
    monkeypatch.setattr(DraftingAgent, "_lazy_backfill_template_skeleton", backfill)
    monkeypatch.setattr(DraftingAgent, "_purge_orphan_template", purge)
    data, _ = await DraftingAgent()._render_draft_docx(
        markdown="# Fictional notice\n\nText.", draft_title="Fictional notice",
        tpl={"template_docx_gcs_uri": "gs://old/t.docx", "extension": "docx",
             "source_url": "https://files.example/t.docx", "extracted_text": ""},
        user_id="u", template_id="t",
    )
    assert asked == ["t"] and data and opened == []


@pytest.fixture
def templates(monkeypatch):
    """The template cache and the download of an original file, in memory."""
    import app.langgraph.template_store as ts
    from app.processing.document_processor import document_processor

    class Store:
        puts, deleted = [], []

        async def put(self, *, user_id, template_id, payload):
            self.puts.append(payload)
            return True

        async def delete(self, *, user_id, template_id):
            self.deleted.append(template_id)
            return True

    store = Store()
    store.puts, store.deleted, store.downloads = [], [], []

    async def download(url, _filename):
        store.downloads.append(url)
        return b"original", 8

    monkeypatch.setattr(ts, "template_store", store)
    monkeypatch.setattr(document_processor, "http_client", object(), raising=False)
    monkeypatch.setattr(document_processor, "_download_file", download)
    return store


async def test_the_rebuilt_layout_is_stored_on_the_cloud_in_use(s3, templates):
    from app.langgraph.drafting_agent import DraftingAgent

    old = {"template_docx_gcs_uri": "gs://old/t.docx", "extension": "docx", "name": "Fictional",
           "source_url": "https://files.example/t.docx"}
    assert await DraftingAgent()._lazy_backfill_template_skeleton(
        tpl=old, user_id="u", template_id="t") == b"original"
    (saved,), (key,) = templates.puts, s3.objects
    assert saved["template_docx_gcs_uri"] == f"s3://{BUCKET}/{key}"
    assert key.startswith("ai-templates/") and s3.objects[key] == b"original"
    assert object_store.download(saved["template_docx_gcs_uri"]) == b"original"
    assert templates.deleted == []


@pytest.mark.parametrize("address, kept", [("gs://old/t.docx", None), (f"s3://{BUCKET}/t.docx", f"s3://{BUCKET}/t.docx")])
async def test_a_resync_does_not_carry_an_address_across_clouds(s3, templates, monkeypatch, address, kept):
    from app.langgraph.drafting_agent import PROFILE_SCHEMA_VERSION, DraftingAgent

    async def no_model(self, **_k):
        return {}

    monkeypatch.setattr(DraftingAgent, "_classify_document_type", no_model)
    monkeypatch.setattr(DraftingAgent, "_extract_template_profile", no_model)
    payload = await DraftingAgent().ingest_template(
        user_id="u", template_id="t", name="Fictional", category="Document Draft", extension="docx",
        mime_type=None, file_url="https://files.example/new", path=None, file_hash="h",
        previous_payload={
            "file_hash": "h", "extracted_text": "Fictional clause.", "extension": "docx",
            "document_type": "Notice", "interactive_variables": [{"key": "a"}],
            "profile_schema_version": PROFILE_SCHEMA_VERSION, "template_docx_gcs_uri": address,
        },
    )
    # Kept in the library; without a layout address, the next draft rebuilds it.
    assert payload["template_docx_gcs_uri"] == kept
    assert payload["source_url"] == "https://files.example/new" and payload["extracted_text"]
    assert templates.puts == [payload] and templates.deleted == [] and templates.downloads == []


def test_purge_clears_every_page_of_that_case_only(s3):
    for _ in range(5):
        draft_files.upload_draft_docx(WS, b"x")
    draft_files.upload_draft_docx(WS + "x", b"other")
    s3.objects["ai-templates/u/t.docx"] = b"layout"
    assert draft_files.delete_workspace_draft_files(WS) == 5
    assert len(s3.objects) == 2


def test_a_failed_delete_is_raised_so_the_purge_retries(s3):
    draft_files.upload_draft_docx(WS, b"x")
    s3.fail_delete = True
    with pytest.raises(RuntimeError):
        draft_files.delete_workspace_draft_files(WS)


def test_a_failed_listing_is_raised_not_read_as_empty(s3, monkeypatch):
    draft_files.upload_draft_docx(WS, b"x")

    def broken(**_k):
        yield {"Contents": []}
        raise RuntimeError("simulated listing outage")

    monkeypatch.setattr(s3, "paginate", broken)
    with pytest.raises(RuntimeError, match="listing"):
        draft_files.delete_workspace_draft_files(WS)


@pytest.mark.parametrize("active", ["google", "aws"])
def test_a_failure_on_either_cloud_fails_the_purge(s3, monkeypatch, active):
    def down(*_a):
        raise RuntimeError("simulated google outage")

    monkeypatch.setattr(settings, "storage_provider", active)
    monkeypatch.setattr(settings, "gcs_docx_bucket_name", "old-google")
    monkeypatch.setattr(gcs, "list_blob_names", down)
    with pytest.raises(RuntimeError, match="google"):
        draft_files.delete_workspace_draft_files(WS)
    monkeypatch.setattr(gcs, "list_blob_names", lambda *_a: [])
    s3.objects[f"drafts/{WS}/c.docx"], s3.fail_delete = b"x", True
    with pytest.raises(RuntimeError, match="storage"):
        draft_files.delete_workspace_draft_files(WS)


@pytest.mark.parametrize("active", ["google", "aws"])
def test_after_a_switch_the_purge_reaches_both_clouds(s3, monkeypatch, active):
    google = {f"drafts/{WS}/a.docx", "drafts/other/b.docx"}
    s3.objects[f"drafts/{WS}/c.docx"] = b"x"
    monkeypatch.setattr(settings, "storage_provider", active)
    monkeypatch.setattr(settings, "gcs_docx_bucket_name", "old-google")
    monkeypatch.setattr(gcs, "list_blob_names", lambda _b, p: [n for n in google if n.startswith(p)])
    monkeypatch.setattr(gcs, "delete_blob_strict", lambda _b, n: google.discard(n))
    assert draft_files.delete_workspace_draft_files(WS) == 2
    assert google == {"drafts/other/b.docx"} and not s3.objects


def test_unset_never_touches_aws(monkeypatch):
    monkeypatch.setattr(settings, "storage_provider", None)
    monkeypatch.setattr(settings, "aws_audio_bucket", BUCKET)
    monkeypatch.setattr(settings, "gcs_docx_bucket_name", "google-files")
    monkeypatch.setattr(object_store, "_s3", _refuse)
    monkeypatch.setattr(gcs, "upload_bytes", lambda *_a, **_k: "")
    monkeypatch.setattr(gcs, "generate_signed_url", lambda b, n, *, expires_at: f"https://g/{b}/{n}")
    monkeypatch.setattr(gcs, "list_blob_names", lambda _b, _p: [])
    assert draft_files.upload_draft_docx(WS, b"x").startswith("https://g/google-files/drafts/")
    assert draft_files.delete_workspace_draft_files(WS) == 0
    assert object_store.problems() == []


def test_startup_names_the_missing_setting(s3, monkeypatch):
    from app.core.lifecycle import ApplicationLifecycle, ConfigurationError

    assert object_store.problems() == []
    monkeypatch.setattr(settings, "aws_audio_bucket", "dotted.name")
    assert "no dots" in object_store.problems()[0]
    monkeypatch.setattr(settings, "socket_auth_scheme", "v1")
    monkeypatch.setattr(settings, "ai_stack", None)
    with pytest.raises(ConfigurationError, match="AWS_AUDIO_BUCKET.*no dots"):
        ApplicationLifecycle()._validate_config()
    monkeypatch.setattr(settings, "aws_audio_bucket", BUCKET)
    monkeypatch.setattr(settings, "aws_region", None)
    with pytest.raises(ConfigurationError, match="AWS_REGION"):
        ApplicationLifecycle()._validate_config()
    monkeypatch.setattr(settings, "aws_region", REGION)
    monkeypatch.setattr(settings, "aws_audio_bucket", " ")
    with pytest.raises(ConfigurationError, match="AWS_AUDIO_BUCKET"):
        ApplicationLifecycle()._validate_config()
    with pytest.raises(RuntimeError, match="AWS_AUDIO_BUCKET"):
        draft_files.upload_draft_docx(WS, b"x")


def test_one_cloud_failing_does_not_keep_files_on_the_other(s3, monkeypatch):
    def down(*_a):
        raise RuntimeError("simulated google outage")

    draft_files.upload_draft_docx(WS, b"x")
    monkeypatch.setattr(settings, "gcs_docx_bucket_name", "old-google")
    monkeypatch.setattr(gcs, "list_blob_names", down)
    with pytest.raises(RuntimeError, match="google"):
        draft_files.delete_workspace_draft_files(WS)
    assert not s3.objects


def test_startup_needs_the_region_when_a_purge_will_reach_s3(s3, monkeypatch):
    monkeypatch.setattr(settings, "storage_provider", "google")
    monkeypatch.setattr(settings, "aws_region", None)
    assert object_store.problems() == ["Word files on S3 need AWS_REGION"]
    monkeypatch.setattr(settings, "aws_audio_bucket", None)
    assert object_store.problems() == []


@pytest.mark.parametrize("name", ["google", "aws"])
def test_the_stack_selects_storage(monkeypatch, name):
    monkeypatch.setenv("AI_STACK", name)
    monkeypatch.setenv("STORAGE_PROVIDER", "aws" if name == "google" else "google")
    assert Settings(_env_file=None).storage_provider == name
    monkeypatch.setenv("AI_STACK", "")
    monkeypatch.setenv("STORAGE_PROVIDER", "")
    assert Settings(_env_file=None).storage_provider is None


def test_storage_of_the_other_side_is_reported(monkeypatch):
    for setting in ("ai_stack", "ocr_provider", "speech_provider"):
        monkeypatch.setattr(settings, setting, "aws")
    monkeypatch.setattr(settings, "storage_provider", "google")
    assert stack.service_problems() == ["AI_STACK=aws but STORAGE_PROVIDER=google"]
