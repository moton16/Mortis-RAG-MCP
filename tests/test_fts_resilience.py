"""Tests for Issue #22 RC1: FTS resilience, WAL durability, indexed deletes, and recovery."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig
from mortis_rag_mcp.fts import FtsIndex, unlink_fts_sidecars
from mortis_rag_mcp.indexer import MarkdownIndexer


def _static_config(tmp_path: Path, **cache_kwargs) -> AppConfig:
    return AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(dir=str(tmp_path / "cache"), enabled=True, **cache_kwargs),
    )


def _fts_db_path(tmp_path: Path) -> Path:
    matches = list((tmp_path / "cache").rglob("*.fts.sqlite"))
    assert len(matches) == 1, f"expected single fts db, got {matches}"
    return matches[0]


def test_hidden_chunk_does_not_trigger_startup_rebuild(tmp_path, monkeypatch):
    """When a chunk in _chunks is hidden by .vaultignore, len(all_chunks()) !=
    sum(len(v)). Warm-cache startup must compare against raw _chunks count so
    it does NOT rebuild FTS on every restart."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "visible.md").write_text("# Visible\n可见笔记的星核内容\n", encoding="utf-8")
    (vault / "hidden.md").write_text("# Hidden\n被隐藏笔记的秘密内容\n", encoding="utf-8")
    cfg = _static_config(tmp_path)

    first = MarkdownIndexer(vault, cfg)
    try:
        first.sync()
        assert first._fts is not None
        raw_total = sum(len(chunks) for chunks in first._chunks.values())
        assert first._fts.count() == raw_total
    finally:
        first._fts.close()
        first.close_document_store()

    # Hide hidden.md without re-syncing so raw _chunks (in cache) still has it.
    (vault / ".vaultignore").write_text("hidden.md\n", encoding="utf-8")

    calls = []
    real_upsert_sources = FtsIndex.upsert_sources

    def counting_upsert_sources(self, mapping):
        items = list(mapping)
        calls.append(len(items))
        return real_upsert_sources(self, items)

    monkeypatch.setattr(FtsIndex, "upsert_sources", counting_upsert_sources)

    second = MarkdownIndexer(vault, cfg)
    try:
        raw_total_2 = sum(len(chunks) for chunks in second._chunks.values())
        visible_total_2 = len(second.all_chunks())
        assert visible_total_2 < raw_total_2, "fixture must have filtered chunks"
        assert calls == [], f"startup must not rebuild FTS on hidden chunk mismatch, got {calls}"
        assert second._fts is not None
        assert second._fts.count() == raw_total_2
        assert "fts_error" not in second.stats()
    finally:
        if second._fts is not None:
            second._fts.close()
        second.close_document_store()


def test_corrupt_fts_garbage_recovers_and_reports_error(tmp_path, capsys):
    """Garbage *.fts.sqlite recovers automatically, rebuilds rows, sets
    stats()['fts_error'], keeps fts_enabled=True, and prints nothing to stderr."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# A\n明日方舟攻略资料\n", encoding="utf-8")
    (vault / "b.md").write_text("# B\n集成电路版图设计笔记\n", encoding="utf-8")
    cfg = _static_config(tmp_path)

    first = MarkdownIndexer(vault, cfg)
    try:
        first.sync()
        raw_total = sum(len(chunks) for chunks in first._chunks.values())
        assert raw_total >= 2
    finally:
        first._fts.close()
        first.close_document_store()

    db_path = _fts_db_path(tmp_path)
    db_path.write_bytes(b"this is definitely not a sqlite database" * 32)
    # Also drop stale sidecars to verify they get cleaned during recovery.
    db_path.with_name(db_path.name + "-wal").write_bytes(b"stale-wal")
    db_path.with_name(db_path.name + "-shm").write_bytes(b"stale-shm")

    capsys.readouterr()
    second = MarkdownIndexer(vault, cfg)
    try:
        captured = capsys.readouterr()
        assert captured.err == "", f"FTS recovery must never log to stderr: {captured.err!r}"
        stats = second.stats()
        assert stats["fts_enabled"] is True
        assert stats.get("fts_error"), "expected stats()['fts_error'] after corruption recovery"
        assert second._fts is not None
        assert second._fts.count() == raw_total
        assert second.search("明日方舟", top_k=5, use_rerank=False)

        # Verify mapping table matches chunks_fts cleanly.
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
            fts_rows = conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
            map_rows = conn.execute("SELECT count(*) FROM chunks_fts_sources").fetchone()[0]
            assert fts_rows == map_rows == raw_total
        finally:
            conn.close()

        # Explicit rebuild clears fts_error on healthy FTS.
        second.rebuild()
        rebuilt_stats = second.stats()
        assert rebuilt_stats["fts_enabled"] is True
        assert "fts_error" not in rebuilt_stats
    finally:
        if second._fts is not None:
            second._fts.close()
        second.close_document_store()


def test_corrupt_fts_truncated_recovers(tmp_path, capsys):
    """A truncated *.fts.sqlite recovers automatically and rebuilds cleanly."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# A\n星核猎手档案记录\n", encoding="utf-8")
    cfg = _static_config(tmp_path)

    first = MarkdownIndexer(vault, cfg)
    try:
        first.sync()
        raw_total = sum(len(chunks) for chunks in first._chunks.values())
    finally:
        first._fts.close()
        first.close_document_store()

    db_path = _fts_db_path(tmp_path)
    original_bytes = db_path.read_bytes()
    assert len(original_bytes) > 512
    db_path.write_bytes(original_bytes[:512])

    capsys.readouterr()
    second = MarkdownIndexer(vault, cfg)
    try:
        assert capsys.readouterr().err == ""
        stats = second.stats()
        assert stats["fts_enabled"] is True
        assert stats.get("fts_error")
        assert second._fts is not None
        assert second._fts.count() == raw_total
    finally:
        if second._fts is not None:
            second._fts.close()
        second.close_document_store()


def test_legacy_user_version_0_upgrades_and_indexed_mutations_clean_orphans(tmp_path):
    """Legacy user_version=0 DB upgrades to user_version=2 with chunks_fts_sources
    populated; incremental upsert_source/upsert_sources/delete_source leave zero
    orphans in chunks_fts_sources."""
    db_path = tmp_path / "legacy.fts.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE chunks_fts USING fts5("
            "source UNINDEXED, chunk_id UNINDEXED, content, tokenize = 'trigram')"
        )
        conn.execute(
            "INSERT INTO chunks_fts(source, chunk_id, content) VALUES (?, ?, ?)",
            ("old.md", "old-1", "旧版索引内容"),
        )
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
    finally:
        conn.close()

    class _Chunk:
        def __init__(self, cid: str, content: str):
            self.id = cid
            self.content = content

    fts = FtsIndex(db_path)
    try:
        assert fts.available is True
        assert fts.last_error is not None and "user_version=0" in fts.last_error
        assert fts.count() == 0

        raw = sqlite3.connect(str(db_path))
        try:
            assert raw.execute("PRAGMA user_version").fetchone()[0] == 2
            tables = {
                r[0]
                for r in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert "chunks_fts" in tables
            assert "chunks_fts_sources" in tables
            indexes = {
                r[0]
                for r in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            assert "idx_fts_sources" in indexes
        finally:
            raw.close()

        # Bulk initial insert (empty fast path).
        fts.upsert_sources([
            ("a.md", [_Chunk("a1", "苹果香蕉葡萄"), _Chunk("a2", "橘子芒果西瓜")]),
            ("b.md", [_Chunk("b1", "星核猎手银狼")]),
        ])
        # Incremental single-source replacement.
        fts.upsert_source("a.md", [_Chunk("a3", "全新苹果内容")])
        # Incremental batch replacement (non-empty path).
        fts.upsert_sources([
            ("b.md", [_Chunk("b2", "全新银狼记录"), _Chunk("b3", "第二条银狼记录")]),
            ("c.md", [_Chunk("c1", "新增文件丙")]),
        ])
        # Delete source.
        fts.delete_source("a.md")

        # Verify zero orphans and exact rowid correspondence.
        check = sqlite3.connect(str(db_path))
        try:
            fts_pairs = sorted(
                check.execute("SELECT source, rowid FROM chunks_fts").fetchall()
            )
            map_pairs = sorted(
                check.execute("SELECT source, rowid_ref FROM chunks_fts_sources").fetchall()
            )
            assert fts_pairs == map_pairs
            assert len(fts_pairs) == 3
            assert all(src != "a.md" for src, _ in fts_pairs)
        finally:
            check.close()
        assert fts.search("全新苹果", 5) == []
        assert len(fts.search("银狼记录", 5)) == 2
        assert len(fts.search("新增文件", 5)) == 1
    finally:
        fts.close()


def test_wal_mode_and_purge_removes_sidecars(tmp_path):
    """FtsIndex uses WAL journal mode, and purge_cache() removes -wal/-shm sidecars."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Note\n持久化测试内容\n", encoding="utf-8")
    cfg = _static_config(tmp_path)

    idx = MarkdownIndexer(vault, cfg)
    try:
        idx.sync()
        db_path = _fts_db_path(tmp_path)
        assert idx._fts is not None
        with idx._fts._lock:
            mode = idx._fts._connect().execute("PRAGMA journal_mode").fetchone()[0]
            sync = idx._fts._connect().execute("PRAGMA synchronous").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert int(sync) == 1  # NORMAL

        wal_path = db_path.with_name(db_path.name + "-wal")
        shm_path = db_path.with_name(db_path.name + "-shm")
        # Ensure sidecars exist before purge (SQLite may checkpoint/delete on close).
        if not wal_path.exists():
            wal_path.write_bytes(b"dummy-wal")
        if not shm_path.exists():
            shm_path.write_bytes(b"dummy-shm")

        assert idx.purge_cache() is True
        assert not db_path.exists()
        assert not wal_path.exists()
        assert not shm_path.exists()
    finally:
        idx.close_document_store()


def test_clear_and_empty_upsert_sources_skip_delete(tmp_path):
    """clear() drops/recreates tables at user_version=2, and upsert_sources() on
    an empty table skips DELETE FROM chunks_fts completely."""
    class _Chunk:
        def __init__(self, cid: str, content: str):
            self.id = cid
            self.content = content

    db_path = tmp_path / "empty_fast.fts.sqlite"
    fts = FtsIndex(db_path)
    try:
        fts.upsert_source("a.md", [_Chunk("a1", "初始测试内容")])
        assert fts.count() == 1

        fts.clear()
        assert fts.count() == 0
        with fts._lock:
            conn = fts._connect()
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
            assert conn.execute("SELECT count(*) FROM chunks_fts_sources").fetchone()[0] == 0

            traced: list[str] = []
            conn.set_trace_callback(traced.append)
            try:
                fts.upsert_sources([
                    ("a.md", [_Chunk("a1", "重建测试内容一"), _Chunk("a2", "重建测试内容二")]),
                    ("b.md", [_Chunk("b1", "重建测试内容三")]),
                ])
            finally:
                conn.set_trace_callback(None)

        deletes = [stmt for stmt in traced if stmt.strip().upper().startswith("DELETE FROM CHUNKS_FTS")]
        assert deletes == [], f"empty upsert_sources must skip DELETEs, got {deletes}"
        assert fts.count() == 3
        with fts._lock:
            conn = fts._connect()
            assert conn.execute("SELECT count(*) FROM chunks_fts_sources").fetchone()[0] == 3
    finally:
        fts.close()


def test_unlink_fts_sidecars_and_stats_additive_fields(tmp_path):
    """unlink_fts_sidecars removes db + -wal + -shm, and stats() exposes
    embedding_endpoint_offline and fts_error additively only when non-None."""
    db_path = tmp_path / "sample.fts.sqlite"
    wal_path = db_path.with_name(db_path.name + "-wal")
    shm_path = db_path.with_name(db_path.name + "-shm")
    for p in (db_path, wal_path, shm_path):
        p.write_bytes(b"x")
    assert unlink_fts_sidecars(db_path) is True
    for p in (db_path, wal_path, shm_path):
        assert not p.exists()

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Note\nhello world\n", encoding="utf-8")
    idx = MarkdownIndexer(vault, _static_config(tmp_path))
    try:
        idx.sync()
        stats = idx.stats()
        assert "fts_error" not in stats
        assert "embedding_endpoint_offline" not in stats

        idx._embedding_endpoint_offline = "connection refused"
        idx._fts_error = "simulated error"
        stats2 = idx.stats()
        assert stats2["embedding_endpoint_offline"] == "connection refused"
        assert stats2["fts_error"] == "simulated error"
    finally:
        if idx._fts is not None:
            idx._fts.close()
        idx.close_document_store()
