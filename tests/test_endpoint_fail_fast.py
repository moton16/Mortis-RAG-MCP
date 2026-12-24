"""Issue #21 Defect 2b: in-round fail-fast circuit breaker for offline local endpoints."""
from __future__ import annotations

import json
import urllib.error

from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig
from mortis_rag_mcp.indexer import MarkdownIndexer


def _local_free_config(tmp_path, *, max_workers=1) -> AppConfig:
    return AppConfig(
        embedding=EmbeddingConfig(
            mode="external",
            endpoint="http://127.0.0.1:8000/v1/embeddings",
            api_key="",
            model="local-bge",
            dimension=8,
        ),
        cache=CacheConfig(
            dir=str(tmp_path / "cache"),
            enabled=True,
            embedding_max_workers=max_workers,
        ),
    )


def test_local_free_endpoint_fails_fast_sequential(tmp_path, monkeypatch):
    """20 pending files with ConnectionRefusedError fail fast after 1 attempt."""
    calls = []

    def refused_urlopen(request, timeout=None):
        calls.append(json.loads(request.data.decode("utf-8")))
        raise urllib.error.URLError(ConnectionRefusedError(10061, "Connection refused"))

    monkeypatch.setattr("mortis_rag_mcp.providers.urlopen", refused_urlopen)
    vault = tmp_path / "vault"
    vault.mkdir()
    for i in range(20):
        (vault / f"note_{i:02d}.md").write_text(f"# Note {i}\n\nunique body {i}\n", encoding="utf-8")

    idx = MarkdownIndexer(vault, _local_free_config(tmp_path, max_workers=1))
    try:
        idx.sync()
        assert len(calls) == 1, f"expected fail-fast after 1 attempt, got {len(calls)}"
        assert idx._embedding_paused is False
        assert getattr(idx, "_embedding_endpoint_offline", None)
        assert idx._sync_lock.locked() is False
        assert idx._sync_progress.get("endpoint_offline") == getattr(idx, "_embedding_endpoint_offline", None)
        # Next round still probes once (no permanent cross-round freeze).
        idx.sync()
        assert len(calls) == 2
        assert idx._embedding_paused is False
    finally:
        idx.close_document_store()


def test_local_free_endpoint_fails_fast_threaded(tmp_path, monkeypatch):
    """Threaded pool skips remaining unstarted files once offline_event fires."""
    calls = []

    def refused_urlopen(request, timeout=None):
        calls.append(1)
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr("mortis_rag_mcp.providers.urlopen", refused_urlopen)
    vault = tmp_path / "vault"
    vault.mkdir()
    for i in range(20):
        (vault / f"note_{i:02d}.md").write_text(f"# Note {i}\n\nunique body {i}\n", encoding="utf-8")

    idx = MarkdownIndexer(vault, _local_free_config(tmp_path, max_workers=2))
    try:
        idx.sync()
        assert 1 <= len(calls) <= 2, f"expected threaded fail-fast (<=2 in-flight), got {len(calls)}"
        assert idx._embedding_paused is False
        assert getattr(idx, "_embedding_endpoint_offline", None)
        assert idx._sync_lock.locked() is False
    finally:
        idx.close_document_store()


def test_local_free_endpoint_clears_offline_on_recovery(tmp_path, monkeypatch):
    """Successful embed after endpoint recovery clears _embedding_endpoint_offline."""
    fail = {"on": True}

    class _FakeResp:
        def __init__(self, payload):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        if fail["on"]:
            raise ConnectionRefusedError("down")
        body = json.loads(request.data.decode("utf-8"))
        inputs = body["input"]
        return _FakeResp({"data": [{"index": i, "embedding": [0.5] * 8} for i in range(len(inputs))]})

    monkeypatch.setattr("mortis_rag_mcp.providers.urlopen", fake_urlopen)
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# A\n\nhello\n", encoding="utf-8")

    idx = MarkdownIndexer(vault, _local_free_config(tmp_path, max_workers=1))
    try:
        idx.sync()
        assert getattr(idx, "_embedding_endpoint_offline", None)
        fail["on"] = False
        idx.sync()
        assert getattr(idx, "_embedding_endpoint_offline", None) is None
        assert not idx.failed_files
    finally:
        idx.close_document_store()


def test_threaded_cancelled_futures_skip_without_failed_files_or_quarantine(tmp_path, monkeypatch):
    """Cancelled unstarted futures on offline_event must not pollute failed_files or quarantine."""
    import threading

    release = threading.Event()

    def refused_urlopen(request, timeout=None):
        release.wait(timeout=1.0)
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr("mortis_rag_mcp.providers.urlopen", refused_urlopen)
    vault = tmp_path / "vault"
    vault.mkdir()
    for i in range(12):
        (vault / f"n_{i:02d}.md").write_text(f"# N {i}\n\nunique body {i}\n", encoding="utf-8")

    # Release shortly after first call enters so unstarted futures are cancelled by the main loop.
    timer = threading.Timer(0.05, release.set)
    timer.start()
    idx = MarkdownIndexer(vault, _local_free_config(tmp_path, max_workers=2))
    try:
        idx.sync()
        timer.cancel()
        assert getattr(idx, "_embedding_endpoint_offline", None)
        assert idx._embedding_paused is False
        assert not any("CancelledError" in str(v) for v in idx.failed_files.values()), idx.failed_files
        assert 1 <= len(idx.failed_files) <= 2, f"only attempted files should fail, got {idx.failed_files}"
        # Only attempted files should have a quarantine entry.
        assert set(idx._embed_failure_quarantine) == set(idx.failed_files)
    finally:
        timer.cancel()
        release.set()
        idx.close_document_store()


def test_empty_pending_clears_stale_offline_flag(tmp_path):
    """When pending is empty (backlog cleared), a stale _embedding_endpoint_offline is cleared."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# A\n\nhello\n", encoding="utf-8")

    cfg = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(dir=str(tmp_path / "cache"), enabled=True),
    )
    idx = MarkdownIndexer(vault, cfg)
    try:
        idx.sync()
        idx._embedding_endpoint_offline = "stale offline error"
        idx._embed_missing()
        assert idx._embedding_endpoint_offline is None
    finally:
        idx.close_document_store()
