"""Issue #21 Defect 2a: read-only same-namespace sibling cache vector reuse."""
from __future__ import annotations

import hashlib
import sqlite3
from array import array

import pytest

from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig, VectorConfig
from mortis_rag_mcp.indexer import MarkdownIndexer
from mortis_rag_mcp.vector import read_vectors_from_store


def _make_config(cache_dir, *, backend="memory", placement="home", dim=8, model="local-static"):
    return AppConfig(
        embedding=EmbeddingConfig(mode="static", model=model, dimension=dim),
        cache=CacheConfig(dir=str(cache_dir), enabled=True, placement=placement, namespace="default"),
        vector=VectorConfig(backend=backend),
    )


def test_sibling_cache_reuse_memory_backend_zero_reembed(tmp_path, monkeypatch):
    """Parent vault reuses vectors from a solo sub-vault cache in the same home namespace."""
    cache_dir = tmp_path / "shared_cache"
    parent_vault = tmp_path / "vault"
    sub_vault = parent_vault / "sub"
    sub_vault.mkdir(parents=True)
    text = "# Shared Note\n\nReusable paragraph content across sub-vault and parent.\n"
    (sub_vault / "note.md").write_text(text, encoding="utf-8")

    # Build solo sub-vault cache first.
    sub_idx = MarkdownIndexer(sub_vault, _make_config(cache_dir, backend="memory"))
    try:
        sub_idx.sync()
        assert len(sub_idx._chunks["note.md"]) >= 1
    finally:
        sub_idx.close_document_store()

    # Now build parent vault sharing the same cache_dir/namespace.
    parent_idx = MarkdownIndexer(parent_vault, _make_config(cache_dir, backend="memory"))
    try:
        embed_calls = []
        monkeypatch.setattr(
            parent_idx.embedding_provider,
            "embed",
            lambda texts: embed_calls.append(list(texts)) or [[0.1] * 8 for _ in texts],
        )
        parent_idx.sync()
        assert embed_calls == [], f"expected zero embed calls via sibling reuse, got {embed_calls}"
        assert parent_idx._chunks["sub/note.md"][0].embedding is not None
    finally:
        parent_idx.close_document_store()


def test_sibling_cache_reuse_sqlite_vec_backend(tmp_path, monkeypatch):
    """Read-only sibling reuse works for sqlite_vec stores and leaves donor untouched."""
    pytest.importorskip("sqlite_vec")
    cache_dir = tmp_path / "shared_cache"
    parent_vault = tmp_path / "vault"
    sub_vault = parent_vault / "sub"
    sub_vault.mkdir(parents=True)
    (sub_vault / "doc.md").write_text("# Doc\n\nVector reused via sqlite_vec read-only URI.\n", encoding="utf-8")

    sub_idx = MarkdownIndexer(sub_vault, _make_config(cache_dir, backend="sqlite_vec"))
    try:
        sub_idx.sync()
        donor_db = sub_idx._vectors_db_path
        assert donor_db is not None and donor_db.is_file()
        donor_bytes_before = hashlib.sha256(donor_db.read_bytes()).hexdigest()
    finally:
        sub_idx.close_document_store()

    parent_idx = MarkdownIndexer(parent_vault, _make_config(cache_dir, backend="sqlite_vec"))
    try:
        embed_calls = []
        monkeypatch.setattr(
            parent_idx.embedding_provider,
            "embed",
            lambda texts: embed_calls.append(list(texts)) or [[0.2] * 8 for _ in texts],
        )
        parent_idx.sync()
        assert embed_calls == []
        parent_chunks = parent_idx._chunks["sub/doc.md"]
        assert all(parent_idx._chunk_has_vector(c) for c in parent_chunks)
        assert hashlib.sha256(donor_db.read_bytes()).hexdigest() == donor_bytes_before
    finally:
        parent_idx.close_document_store()


def test_sibling_cache_reuse_fails_closed_on_mismatch_and_missing_key(tmp_path, monkeypatch):
    """Mismatched fingerprint/dim, missing embedding_key, and embedding_disabled reuse nothing."""
    cache_dir = tmp_path / "shared_cache"
    parent_vault = tmp_path / "vault"
    sub_vault = parent_vault / "sub"
    sub_vault.mkdir(parents=True)
    (sub_vault / "a.md").write_text("# A\n\nExact same body text.\n", encoding="utf-8")

    # Build donor with model-A.
    sub_idx = MarkdownIndexer(sub_vault, _make_config(cache_dir, backend="memory", model="model-a", dim=8))
    try:
        sub_idx.sync()
    finally:
        sub_idx.close_document_store()

    # Parent with different model -> must NOT reuse.
    parent_diff = MarkdownIndexer(parent_vault, _make_config(cache_dir, backend="memory", model="model-b", dim=8))
    try:
        embed_calls = []
        orig = parent_diff.embedding_provider.embed
        monkeypatch.setattr(
            parent_diff.embedding_provider,
            "embed",
            lambda texts: (embed_calls.append(list(texts)), orig(texts))[1],
        )
        parent_diff.sync()
        assert len(embed_calls) == 1
    finally:
        parent_diff.close_document_store()

    # Parent with missing embedding_key must NOT reuse via weak content_hash alone.
    parent_same = MarkdownIndexer(parent_vault, _make_config(cache_dir, backend="memory", model="model-a", dim=8))
    try:
        parent_same._chunks["sub/a.md"] = [
            parent_diff._chunks["sub/a.md"][0].__class__(
                "new-id",
                "# A\n\nExact same body text.\n",
                "sub/a.md",
                "A",
                {"content_hash": "deadbeefdeadbeef"},  # no embedding_key
                embedding=None,
            )
        ]
        assert parent_same._reuse_vectors_by_content_hash() == 0
        # embedding_disabled must also never reuse.
        parent_same._chunks["sub/a.md"][0].metadata["embedding_disabled"] = True
        parent_same._chunks["sub/a.md"][0].metadata["embedding_key"] = "any-key"
        assert parent_same._reuse_vectors_by_content_hash() == 0
    finally:
        parent_same.close_document_store()


def test_read_vectors_from_store_verifies_fingerprint_and_swallows_corrupt(tmp_path):
    """read_vectors_from_store rejects mismatched fingerprints and corrupt files."""
    corrupt = tmp_path / "corrupt.vec.sqlite"
    corrupt.write_bytes(b"not a sqlite db")
    assert read_vectors_from_store(corrupt, "fp-1", 8, ["c1"]) == {}

    wrong_meta = tmp_path / "wrong.vec.sqlite"
    with sqlite3.connect(str(wrong_meta)) as conn:
        conn.execute("CREATE TABLE vector_space_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO vector_space_meta VALUES ('fingerprint', 'fp-other')")
        conn.commit()
    assert read_vectors_from_store(wrong_meta, "fp-expected", 8, ["c1"]) == {}
    assert read_vectors_from_store(tmp_path / "missing.vec.sqlite", "fp-1", 8, ["c1"]) == {}

    # Valid sqlite_vec store with wrong expected_dim returns {}.
    pytest.importorskip("sqlite_vec")
    import sqlite_vec

    db = tmp_path / "ok.vec.sqlite"
    with sqlite3.connect(str(db)) as conn:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        conn.execute("CREATE TABLE vector_space_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO vector_space_meta VALUES ('fingerprint', 'fp-1')")
        conn.execute("CREATE TABLE vec_ids(vid INTEGER PRIMARY KEY AUTOINCREMENT, chunk_id TEXT NOT NULL UNIQUE)")
        conn.execute("CREATE VIRTUAL TABLE vec0_chunks USING vec0(embedding float[4] distance_metric=cosine)")
        conn.execute("INSERT INTO vec_ids(chunk_id) VALUES ('c1')")
        vid = conn.execute("SELECT vid FROM vec_ids WHERE chunk_id='c1'").fetchone()[0]
        conn.execute("INSERT INTO vec0_chunks(rowid, embedding) VALUES (?, ?)", (vid, sqlite_vec.serialize_float32([1.0, 0.0, 0.0, 0.0])))
        conn.commit()

    got = read_vectors_from_store(db, "fp-1", 4, ["c1"])
    assert "c1" in got and isinstance(got["c1"], array) and len(got["c1"]) == 4
    assert read_vectors_from_store(db, "fp-1", 8, ["c1"]) == {}
    assert read_vectors_from_store(db, "fp-wrong", 4, ["c1"]) == {}
