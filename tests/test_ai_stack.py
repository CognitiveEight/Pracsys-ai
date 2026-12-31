"""AI_STACK: one word selects Google or AWS, and the other side stays off."""

from __future__ import annotations

import asyncio
import json
import pathlib

import pytest
from qdrant_client import QdrantClient

from app.ai.gemini_client import ModelClient, gemini_client
from app.core import config as config_mod
from app.core.config import Settings, settings
from app.core.lifecycle import ApplicationLifecycle
from app.llm import stack
from app.llm.config import clear_caches, embedding_space_suffix, parse_profile
from app.llm.errors import EmbeddingError
from app.llm.types import LLMRequest
from app.search import vertex_ai_search
from app.utils.exceptions import ConfigurationError, VectorStoreError
from app.vectorstore.qdrant import DENSE_VECTOR, SPARSE_VECTOR, QdrantStore

_REQUIRED = {
    "socket_url": "http://backend.invalid",
    "secret_key": "x" * 40,
    "qdrant_url": "http://qdrant.invalid",
}
# Every setting that decides which AI service is called. A stack file missing
# one would let a leftover .env value through.
_SWITCHED = {
    "GATE0_ENFORCE", "LLM_DEFAULT", "LLM_FALLBACKS", "LLM_ROUTES", "LLM_GROUNDING_PROFILES",
    "LLM_SELECTABLE_MODELS", "LLM_MODEL_OPTIONS", "LLM_PRICING_OVERRIDES",
    "EMBEDDING_PROVIDER", "EMBEDDING_MODEL", "EMBEDDING_DIMENSIONS",
    "OCR_PROVIDER", "SPEECH_PROVIDER", "STORAGE_PROVIDER",
}


@pytest.fixture
def use_stack(monkeypatch):
    """Load the settings the way the service does and apply them."""

    def apply(name, **leftovers):
        monkeypatch.setenv("AI_STACK", name)
        for key, value in leftovers.items():
            monkeypatch.setenv(key, value)
        loaded = Settings(_env_file=None, **_REQUIRED)
        for field in ("ai_stack", "gemini_model", *(k.lower() for k in _SWITCHED)):
            monkeypatch.setattr(settings, field, getattr(loaded, field))
        monkeypatch.setattr(settings, "google_api_key", "test-google-key")
        monkeypatch.setattr(settings, "gate0_base_url", "http://gate0.invalid/v1")
        monkeypatch.setattr(settings, "gate0_api_key", "test-gate0-key")
        monkeypatch.setattr(settings, "aws_region", "ap-south-1")
        monkeypatch.setattr(settings, "aws_audio_bucket", "fictional-files")
        clear_caches()
        return loaded

    yield apply
    monkeypatch.undo()
    clear_caches()


# -- the switch ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["google", "aws"])
def test_every_stack_file_sets_every_switched_setting(name):
    path = config_mod._AI_STACK_DIR / f"{name}.env"
    keys = {
        line.split("=", 1)[0]
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    }
    assert _SWITCHED <= keys
    assert not {k for k in keys if k.endswith(("_KEY", "_TOKEN", "_SECRET"))}


def test_stack_files_ship_in_the_image():
    # The Dockerfile copies app/ only.
    root = pathlib.Path(config_mod.__file__).resolve().parents[1]
    assert root.name == "app" and config_mod._AI_STACK_DIR.is_relative_to(root)


def test_unset_changes_nothing(monkeypatch):
    for value in (None, ""):
        monkeypatch.delenv("AI_STACK", raising=False)
        if value is not None:
            monkeypatch.setenv("AI_STACK", value)
        monkeypatch.setenv("LLM_DEFAULT", "openai:some-model")
        loaded = Settings(_env_file=None, **_REQUIRED)
        assert loaded.ai_stack is None and loaded.llm_default == "openai:some-model"


def test_unknown_stack_stops_startup(monkeypatch):
    for bad in ("azure", "../aws"):
        monkeypatch.setenv("AI_STACK", bad)
        with pytest.raises(ValueError, match="AI_STACK"):
            Settings(_env_file=None, **_REQUIRED)


def test_the_stack_wins_over_leftover_settings(use_stack):
    loaded = use_stack(
        "aws",
        LLM_DEFAULT="gemini:gemini-3.8-flash",
        EMBEDDING_MODEL="gemini-embedding-001",
        EMBEDDING_DIMENSIONS="768",
        OCR_PROVIDER="google",
    )
    assert loaded.llm_default.startswith("gate0:claude-")
    assert (loaded.embedding_model, loaded.embedding_dimensions) == ("nova-embed-v1", 1024)
    assert loaded.ocr_provider == loaded.speech_provider == "aws"


def test_the_stack_wins_over_a_dotenv_file(tmp_path, monkeypatch):
    """AI_STACK and the leftovers normally sit in .env, not in the environment."""
    for key in ("AI_STACK", *_SWITCHED):
        monkeypatch.delenv(key, raising=False)
    dotenv = tmp_path / "fake.env"
    dotenv.write_text(
        "AI_STACK=AWS\nLLM_DEFAULT=gemini:some-model\nGATE0_ENFORCE=false\n"
        "SPEECH_PROVIDER=google\nAWS_REGION=ap-south-1\n",
        encoding="utf-8",
    )
    loaded = Settings(_env_file=dotenv, **_REQUIRED)
    assert loaded.ai_stack == "aws" and loaded.gate0_enforce is True
    assert loaded.llm_default.startswith("gate0:claude-") and loaded.speech_provider == "aws"
    assert loaded.aws_region == "ap-south-1"  # what the stack does not set still comes from .env


@pytest.mark.parametrize("name", ["google", "aws"])
def test_each_stack_is_a_clean_configuration(use_stack, name):
    use_stack(name)
    assert ModelClient().router.problems() == []
    assert stack.service_problems() == []


def test_no_aws_profile_is_gemini_and_every_google_one_is(use_stack):
    for name, expected in (("aws", False), ("google", True)):
        use_stack(name)
        router = ModelClient().router
        profiles = router.routing.all_profiles() + [router.embedding_profile()]
        assert router.routing.grounding
        assert {("gemini" in str(p)) for p in profiles} == {expected}


def test_each_stack_has_its_own_search_index(use_stack):
    use_stack("google")
    assert embedding_space_suffix() == ""  # today's collection, no re-index
    use_stack("aws")
    assert embedding_space_suffix() == "__gate0-nova-embed-v1-1024"


# -- the other side stays off ---------------------------------------------------


@pytest.mark.parametrize(
    "name, profile, blocked",
    [
        ("aws", "gemini:gemini-3.8-flash", True),
        ("aws", "gate0:gemini-3.8-flash", True),
        ("aws", "gate0:claude-sonnet-5-6", False),
        ("google", "bedrock:some-model", True),
        ("google", "gate0:claude-sonnet-5-6", True),
        ("google", "gemini:gemini-3.8-flash", False),
    ],
)
def test_the_other_stack_is_refused(use_stack, name, profile, blocked):
    use_stack(name)
    assert bool(stack.blocked_by_stack(parse_profile(profile))) is blocked


async def test_a_gemini_profile_is_never_called_on_aws(use_stack, monkeypatch):
    use_stack("aws")
    monkeypatch.setattr(settings, "llm_default", "gemini:gemini-3.8-flash")
    monkeypatch.setattr(settings, "gate0_enforce", False)
    client = ModelClient()

    async def fail(*_a, **_k):
        raise AssertionError("Gemini was called")

    provider = client.router.provider_for(parse_profile("gemini:gemini-3.8-flash"))
    monkeypatch.setattr(provider, "generate", fail)
    result = await client.router.complete(LLMRequest.from_prompt("q"), task="t", kind="generate")
    assert result.finish == "error" and "AI_STACK=aws" in result.error
    with pytest.raises(RuntimeError, match="AI_STACK=aws"):
        client.initialize()


async def test_an_aws_or_claude_profile_is_never_called_on_google(use_stack, monkeypatch):
    use_stack("google")
    monkeypatch.setattr(settings, "gate0_enforce", False)
    for spec in ("bedrock:some-model", "gate0:claude-sonnet-5-6"):
        monkeypatch.setattr(settings, "llm_default", spec)
        client = ModelClient()

        async def fail(*_a, **_k):
            raise AssertionError("the AWS side was called")

        provider = client.router.provider_for(parse_profile(spec))
        monkeypatch.setattr(provider, "generate", fail)
        result = await client.router.complete(
            LLMRequest.from_prompt("q"), task="t", kind="generate")
        assert result.finish == "error" and "AI_STACK=google" in result.error
        with pytest.raises(RuntimeError, match="AI_STACK=google"):
            client.initialize()


async def test_gemini_embeddings_are_never_called_on_aws(use_stack, monkeypatch):
    use_stack("aws")
    monkeypatch.setattr(settings, "gate0_enforce", False)
    monkeypatch.setattr(settings, "embedding_provider", "gemini")
    monkeypatch.setattr(settings, "embedding_model", "gemini-embedding-001")
    client = ModelClient()

    async def fail(*_a, **_k):
        raise AssertionError("Gemini was called")

    monkeypatch.setattr(client.router.provider_for(client.router.embedding_profile()), "embed", fail)
    with pytest.raises(EmbeddingError, match="AI_STACK=aws"):
        await client.router.embed(["text"], "document")


def test_mixed_services_stop_startup(use_stack, monkeypatch):
    use_stack("aws")
    monkeypatch.setattr(settings, "socket_url", "http://backend.invalid")
    monkeypatch.setattr(settings, "socket_secret_key", "x")
    monkeypatch.setattr(settings, "socket_auth_scheme", "v1")
    lifecycle = ApplicationLifecycle()
    lifecycle._validate_config()
    for name in ("ocr_provider", "speech_provider", "storage_provider"):
        with monkeypatch.context() as patch:
            patch.setattr(settings, name, "google")
            problem = f"AI_STACK=aws but {name.upper()}=google"
            assert stack.service_problems() == [problem]
            with pytest.raises(ConfigurationError, match=problem):
                lifecycle._validate_config()


def test_vertex_search_is_off_on_aws(use_stack, monkeypatch):
    monkeypatch.setattr(settings, "gcp_project_id", "p")
    monkeypatch.setattr(settings, "vertex_search_data_store_id", "d")
    use_stack("google")
    assert vertex_ai_search.is_configured()
    use_stack("aws")
    assert not vertex_ai_search.is_configured()


# -- two search indexes, one truth ------------------------------------------------


class _Memory(QdrantClient):
    pass


@pytest.fixture
def stores(monkeypatch):
    """Two stores (google / aws) over one in-memory Qdrant, fake embeddings."""
    client = _Memory(":memory:")
    calls = []

    async def embed_texts(texts, **_k):
        calls.append(len(texts))
        dims = settings.embedding_dimensions
        return [[1.0] + [0.0] * (dims - 1) for _ in texts]

    monkeypatch.setattr(gemini_client, "embed_texts", embed_texts)
    monkeypatch.setattr(type(gemini_client), "is_available", lambda self: True)
    monkeypatch.setattr("app.vectorstore.qdrant.QdrantClient", lambda *a, **k: client)
    monkeypatch.setattr(settings, "qdrant_collection_name", "t")
    monkeypatch.setattr(settings, "qdrant_chunks_collection", None)

    async def open_store(name):
        monkeypatch.setattr(settings, "ai_stack", name)
        for key, value in {
            "google": {"embedding_provider": "gemini", "embedding_model": "gemini-embedding-001",
                       "embedding_dimensions": 768},
            "aws": {"embedding_provider": "gate0", "embedding_model": "nova-embed-v1",
                    "embedding_dimensions": 1024},
        }[name].items():
            monkeypatch.setattr(settings, key, value)
        store = QdrantStore()
        await store.initialize()
        return store

    return open_store, client, calls


def _count(client, collection, workspace="ws"):
    points, _ = client.scroll(collection, limit=1000, with_payload=True)
    return sum(1 for p in points if p.payload.get("workspace_id") == workspace)


GOOGLE, AWS = "t_evidence_v1", "t_evidence_v1__gate0-nova-embed-v1-1024"
TEXT = "--- Page 1 ---\nThe tenant paid the deposit on 4 March 2024.\n"


async def test_a_case_follows_the_switch_once(stores):
    open_store, client, calls = stores
    google = await open_store("google")
    await google.add_document_chunks("ws", "d1", TEXT, {"filename": "lease.pdf"})
    before = await google.get_all_documents("ws")

    aws = await open_store("aws")
    assert aws.other_chunk_collections == [GOOGLE]
    calls.clear()
    after = await aws.get_all_documents("ws")
    assert [d["content"] for d in after] == [d["content"] for d in before]
    assert len(calls) == 1
    old = client.scroll(GOOGLE, limit=9, with_vectors=True)[0]
    new = client.scroll(AWS, limit=9, with_vectors=True)[0]
    assert [p.id for p in new] == [p.id for p in old]
    assert len(new[0].vector[DENSE_VECTOR]) == 1024
    assert new[0].vector[SPARSE_VECTOR] == old[0].vector[SPARSE_VECTOR]

    again = await open_store("aws")  # a restart copies nothing more
    await again.get_all_documents("ws")
    assert len(calls) == 1


async def test_a_custom_collection_name_is_copied_from_and_erased(stores, monkeypatch):
    open_store, client, _ = stores
    monkeypatch.setattr(settings, "qdrant_chunks_collection", "custom")
    monkeypatch.setattr(settings, "ai_stack", None)
    before = QdrantStore()
    await before.initialize()
    assert before.chunks_collection == "custom"
    await before.add_document_chunks("ws", "d1", TEXT)
    for name, own in (("google", GOOGLE), ("aws", AWS)):
        store = await open_store(name)
        assert store.chunks_collection == own and "custom" in store.other_chunk_collections
        assert len(await store.get_all_documents("ws")) == 1
    await store.delete_workspace("ws")
    assert [_count(client, c) for c in ("custom", GOOGLE, AWS)] == [0, 0, 0]


async def test_deletion_reaches_both_sides(stores):
    open_store, client, _ = stores
    google = await open_store("google")
    for ws, doc in (("ws", "d1"), ("ws", "d2"), ("other", "d1")):
        await google.add_document_chunks(ws, doc, TEXT)
    aws = await open_store("aws")
    await aws.get_all_documents("ws")

    await aws.delete_documents("ws", ["d1"])
    assert _count(client, GOOGLE) == _count(client, AWS) == 1
    await aws.delete_workspace("ws")
    assert _count(client, GOOGLE) == _count(client, AWS) == 0
    assert _count(client, GOOGLE, "other") == 1


async def test_a_failed_deletion_on_the_other_side_is_not_hidden(stores, monkeypatch):
    open_store, client, _ = stores
    google = await open_store("google")
    await google.add_document_chunks("ws", "d1", TEXT)
    aws = await open_store("aws")
    real = client.delete

    def delete(collection_name, **kwargs):
        if collection_name == GOOGLE:
            raise ConnectionError("down")
        return real(collection_name=collection_name, **kwargs)

    monkeypatch.setattr(client, "delete", delete)
    with pytest.raises(VectorStoreError):
        await aws.delete_documents("ws", ["d1"])
    with pytest.raises(VectorStoreError):
        await aws.delete_workspace("ws")
    client.delete_collection(GOOGLE)  # dropped by an operator: nothing left to erase
    await aws.delete_workspace("ws")
    assert aws.other_chunk_collections == []


async def test_a_reread_document_does_not_return_in_its_old_version(stores):
    open_store, client, _ = stores
    google = await open_store("google")
    await google.add_document_chunks("ws", "d1", TEXT)
    aws = await open_store("aws")
    await aws.add_document_chunks("ws", "d1", TEXT.replace("4 March", "9 April"))
    assert _count(client, GOOGLE) == 0
    back = await open_store("google")
    docs = await back.get_all_documents("ws")
    assert len(docs) == 1 and "9 April" in docs[0]["content"]


async def test_deleting_during_the_copy_does_not_bring_the_document_back(stores, monkeypatch):
    open_store, client, _ = stores
    google = await open_store("google")
    await google.add_document_chunks("ws", "d1", TEXT)
    aws = await open_store("aws")
    started, go = asyncio.Event(), asyncio.Event()

    async def slow(texts, **_k):
        started.set()
        await go.wait()
        return [[1.0] + [0.0] * 1023 for _ in texts]

    monkeypatch.setattr(gemini_client, "embed_texts", slow)
    copy = asyncio.create_task(aws.ensure_workspace_indexed("ws"))
    await started.wait()
    await aws.delete_documents("ws", ["d1"])
    go.set()
    await copy
    assert _count(client, AWS) == _count(client, GOOGLE) == 0


async def test_a_failed_copy_keeps_the_text_and_is_retried_after_a_restart(stores, monkeypatch):
    open_store, client, calls = stores
    google = await open_store("google")
    await google.add_document_chunks("ws", "d1", TEXT)
    aws = await open_store("aws")
    works = gemini_client.embed_texts

    async def broken(texts, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr(gemini_client, "embed_texts", broken)
    docs = await aws.get_all_documents("ws")
    assert "deposit" in docs[0]["content"]
    assert client.scroll(AWS)[0][0].payload["metadata"]["embedding_failed"] is True

    monkeypatch.setattr(gemini_client, "embed_texts", works)
    again = await open_store("aws")
    await again.get_all_documents("ws")
    assert "embedding_failed" not in client.scroll(AWS)[0][0].payload["metadata"]


async def test_without_ai_stack_nothing_is_copied(stores, monkeypatch):
    open_store, client, _ = stores
    google = await open_store("google")
    await google.add_document_chunks("ws", "d1", TEXT)
    aws = await open_store("aws")
    monkeypatch.setattr(settings, "ai_stack", None)
    await aws.get_all_documents("ws")
    assert _count(client, AWS) == 0


def test_stack_options_are_valid_json():
    for name in ("google", "aws"):
        text = (config_mod._AI_STACK_DIR / f"{name}.env").read_text(encoding="utf-8")
        for line in text.splitlines():
            if "={" in line or "=[" in line:
                json.loads(line.split("=", 1)[1])
