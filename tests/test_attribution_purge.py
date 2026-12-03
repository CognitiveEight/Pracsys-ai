"""SIM-244: the panel-citation attributor cache must not outlive a purge.

``app/rag/attribution._cache`` holds a case's evidence passages. It is module
state, so the purge's ``self.__dict__`` sweep cannot reach it; the purge calls
``forget_workspace`` instead, and a build that straddles the purge must not
put the passages back. Fictional data only; no Qdrant, no model.
"""

from typing import Any, Dict, List

import pytest

from app.rag import attribution
from app.vectorstore.qdrant import vector_store
from app.workspace import persistence

WS = "ws_sim244_attr"
OTHER = "ws_sim244_attr_other"

CHUNKS: List[Dict[str, Any]] = [
    {
        "original_document_id": "doc_a",
        "chunk_index": 0,
        "text": "--- Page 1 ---\nA fictional notice dated 01.02.2026 was served.",
        "metadata": {},
    }
]


@pytest.fixture
def fake_store(monkeypatch):
    state = {"version": 1, "bump_during_read": False, "block_during_read": False}

    def _version(workspace_id: str) -> int:
        return state["version"]

    async def _chunks(workspace_id: str, *a, **kw):
        if state["bump_during_read"]:
            state["version"] += 1
        if state["block_during_read"]:
            persistence.block_workspace_persistence(workspace_id)
        return list(CHUNKS)

    async def _docs(workspace_id: str, *a, **kw):
        return [{"document_id": "doc_a", "filename": "notice", "content": CHUNKS[0]["text"]}]

    monkeypatch.setattr(vector_store, "evidence_version", _version)
    monkeypatch.setattr(vector_store, "get_document_chunks", _chunks)
    monkeypatch.setattr(vector_store, "get_all_documents", _docs)
    for ws in (WS, OTHER):
        attribution._cache.pop(ws, None)
        persistence.allow_workspace_persistence(ws)
    yield state
    for ws in (WS, OTHER):
        attribution._cache.pop(ws, None)
        persistence.allow_workspace_persistence(ws)


async def test_forget_workspace_drops_only_that_case(fake_store):
    assert await attribution.attributor_for(WS) is not None
    assert await attribution.attributor_for(OTHER) is not None
    assert WS in attribution._cache and OTHER in attribution._cache

    assert attribution.forget_workspace(WS) is True
    assert WS not in attribution._cache
    assert OTHER in attribution._cache
    assert attribution.forget_workspace(WS) is False
    assert attribution.forget_workspace("") is False


async def test_build_during_purge_is_not_cached(fake_store):
    # The purge blocks persistence first; a build whose reads were in flight
    # at that moment still returns, but leaves nothing behind.
    fake_store["block_during_read"] = True
    assert await attribution.attributor_for(WS) is not None
    assert WS not in attribution._cache


async def test_build_across_evidence_change_is_not_cached(fake_store):
    # delete_workspace bumps the evidence version.
    fake_store["bump_during_read"] = True
    assert await attribution.attributor_for(WS) is not None
    assert WS not in attribution._cache


async def test_ordinary_build_is_still_cached(fake_store):
    first = await attribution.attributor_for(WS)
    assert attribution._cache[WS][2] is first
    assert await attribution.attributor_for(WS) is first
