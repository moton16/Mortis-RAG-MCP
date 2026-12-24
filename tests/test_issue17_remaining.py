"""Issue #17 remaining items (A1 periodic checkpoint, A2 watch fallback skip, A4 retryable allowlist, kb_stats fields)."""
from __future__ import annotations

import errno
import json
import sqlite3
import threading
import time

from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig
from mortis_rag_mcp.indexer import MarkdownIndexer
from mortis_rag_mcp._indexer import sync_engine, watch
from mortis_rag_mcp.ingest.mineru import MineruError
from mortis_rag_mcp.ingest.worker import VirtualIngestWorker
from mortis_rag_mcp.server import VaultMcpServer


def _local_free_config(tmp_path) -> AppConfig:
    return AppConfig(
        embedding=EmbeddingConfig(
            mode="external",
            endpoint="http://127.0.0.1:8000/v1/embeddings",
            api_key="",
            model="local-bge",
            dimension=8,
        ),
        cache=CacheConfig(dir=str(tmp_path / "cache"), enabled=True, embedding_max_workers=1),
    )


def test_a1_periodic_checkpoint_for_local_free(tmp_path, monkeypatch):
    """is_local_free embed_missing calls checkpoint_embeddings periodically every N files."""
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
        body = json.loads(request.data.decode("utf-8"))
        inputs = body["input"]
        return _FakeResp({"data": [{"index": i, "embedding": [0.25] * 8} for i in range(len(inputs))]})

    monkeypatch.setattr("mortis_rag_mcp.providers.urlopen", fake_urlopen)
    monkeypatch.setattr(sync_engine, "_EMBED_CHECKPOINT_FILES", 3)

    vault = tmp_path / "vault"
    vault.mkdir()
    for i in range(7):
        (vault / f"f{i}.md").write_text(f"# F{i}\n\ncontent {i}\n", encoding="utf-8")

    idx = MarkdownIndexer(vault, _local_free_config(tmp_path))
    checkpoints = []
    orig_ckpt = idx.checkpoint_embeddings
    monkeypatch.setattr(
        idx,
        "checkpoint_embeddings",
        lambda bindings, captured_identity=None: (checkpoints.append(len(bindings)), orig_ckpt(bindings, captured_identity))[1],
    )
    try:
        idx.sync()
        assert checkpoints == [3, 3], f"expected periodic checkpoints at 3 and 6 files, got {checkpoints}"
    finally:
        idx.close_document_store()


def test_a1_no_checkpoint_when_all_failed(tmp_path, monkeypatch):
    """Zero checkpoints triggered if every embed attempt fails (embedding_changed_state guard)."""
    def fail_urlopen(request, timeout=None):
        raise ConnectionRefusedError("down")

    monkeypatch.setattr("mortis_rag_mcp.providers.urlopen", fail_urlopen)
    vault = tmp_path / "vault"
    vault.mkdir()
    for i in range(5):
        (vault / f"f{i}.md").write_text(f"# F{i}\n\ncontent {i}\n", encoding="utf-8")

    idx = MarkdownIndexer(vault, _local_free_config(tmp_path))
    checkpoints = []
    monkeypatch.setattr(idx, "checkpoint_embeddings", lambda bindings, captured_identity=None: checkpoints.append(bindings) or set())
    try:
        idx.sync()
        assert checkpoints == []
    finally:
        idx.close_document_store()


def test_a2_should_skip_fallback_sync_conditions(tmp_path):
    """Fallback sync skips when sync_lock is held, _fs_requested is pending, or endpoint is offline."""
    vault = tmp_path / "vault"
    vault.mkdir()
    idx = MarkdownIndexer(vault, _local_free_config(tmp_path))
    try:
        assert watch._should_skip_fallback_sync(idx) is False

        idx._embedding_endpoint_offline = "Connection refused"
        assert watch._should_skip_fallback_sync(idx) is True
        idx._embedding_endpoint_offline = None

        with idx._fs_debounce_lock:
            idx._fs_requested = True
        assert watch._should_skip_fallback_sync(idx) is True
        with idx._fs_debounce_lock:
            idx._fs_requested = False

        with idx._sync_lock:
            assert watch._should_skip_fallback_sync(idx) is True
        assert watch._should_skip_fallback_sync(idx) is False
    finally:
        idx.close_document_store()


def test_a4_retryable_job_error_allowlist_and_paid_safety():
    """Allowlist marks transient IO/network errors retryable without weakening paid safety."""
    fn = VirtualIngestWorker._is_retryable_job_error
    assert fn(PermissionError("file locked")) is True
    assert fn(TimeoutError("timed out")) is True
    assert fn(ConnectionError("reset")) is True
    assert fn(ConnectionResetError("reset by peer")) is True
    assert fn(sqlite3.OperationalError("database is locked")) is True
    assert fn(sqlite3.OperationalError("syntax error")) is False
    assert fn(OSError(errno.ECONNRESET, "reset")) is True
    assert fn(ValueError("bad input")) is False

    # Explicit retryable=False (e.g. SUBMISSION_UNKNOWN) must NEVER be overridden.
    unknown_err = MineruError("uncertain", retryable=False, code_str="SUBMISSION_UNKNOWN")
    assert fn(unknown_err) is False
    explicit_retry = MineruError("rate limited", retryable=True)
    assert fn(explicit_retry) is True


def test_kb_stats_exposes_fts_error_and_endpoint_offline(tmp_path):
    """_kb_stats additively exposes fts_error and embedding_endpoint_offline when set."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Note\n\nhello\n", encoding="utf-8")
    cfg_path = tmp_path / "app.toml"
    cfg_path.write_text(
        f"""
[embedding]
mode = "static"
dimension = 8

[cache]
enabled = true
dir = "{(tmp_path / 'cache').as_posix()}"

[index]
sync_enabled = false
""",
        encoding="utf-8",
    )
    server = VaultMcpServer(cfg_path)
    from mortis_rag_mcp.registry import VaultRegistry
    server.registry = VaultRegistry(tmp_path / "registry.json")
    server._kb_init({"vault_path": str(vault), "name": "test_vault"})
    try:
        idx = server._indexer_for({"vault": str(vault)})
        stats_clean = server._kb_stats({"vault": str(vault)})
        assert "embedding_endpoint_offline" not in stats_clean
        assert "fts_error" not in stats_clean

        idx._fts_error = "FTS corrupt recovered"
        idx._embedding_endpoint_offline = "Connection refused"
        stats_err = server._kb_stats({"vault": str(vault)})
        assert stats_err["fts_error"] == "FTS corrupt recovered"
        assert stats_err["embedding_endpoint_offline"] == "Connection refused"
    finally:
        for idx in list(server._indexers.values()):
            idx.close_document_store()
