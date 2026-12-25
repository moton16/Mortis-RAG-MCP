"""Issue #22 Root Cause 2: partial physical file failure must not knock out all vectors."""
from __future__ import annotations

import hashlib
import json

import pytest

from mortis_rag_mcp.config import AppConfig, EmbeddingConfig
from mortis_rag_mcp.doc_store import resolve_storage_layout
from mortis_rag_mcp.indexer import MarkdownIndexer


def _make_indexer(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    cfg = AppConfig(embedding=EmbeddingConfig(mode="static", dimension=8))
    cfg.cache.dir = str(tmp_path / "cache")
    cfg.cache.enabled = True
    idx = MarkdownIndexer(vault, cfg)
    idx._storage_layout = resolve_storage_layout(cfg, vault, registered_vaults=[])
    store = idx.document_store(write=True)
    if not hasattr(store, "replace_source_media_chunk_links"):
        def _shim(*, source, revision_id, profile_key, derived_generation_id, links, chunker_fingerprint=""):
            store.delete_media_chunk_links(source=source, profile_key=profile_key)
            return store.replace_media_chunk_links(
                revision_id=revision_id,
                profile_key=profile_key,
                derived_generation_id=derived_generation_id,
                chunker_fingerprint=chunker_fingerprint,
                links=links,
            )
        store.replace_source_media_chunk_links = _shim  # type: ignore[attr-defined]
    return idx


def _publish_virtual(idx, source="a.pdf", body="# Virtual\n\nneedle rendered text\n"):
    path = idx.vault_path / source
    path.write_bytes(b"binary-source")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    store = idx.document_store(write=True)
    staged = store.stage_revision(
        source=source,
        source_sha256=sha,
        render_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        parser_fingerprint="test",
        markdown=body,
    )
    store.commit_revision(staged.revision_id, source_sha256=sha)
    return staged


def test_gbk_physical_md_keeps_generation_ready_and_vectors_allowed(tmp_path):
    """A single undecodable GBK .md stays in failed_files without flipping generation stale."""
    idx = _make_indexer(tmp_path)
    try:
        _publish_virtual(idx)
        (idx.vault_path / "good.md").write_text("# Good\n\nhealthy markdown\n", encoding="utf-8")
        (idx.vault_path / "bad_gbk.md").write_bytes("中文内容GBK编码".encode("gbk"))
        idx.sync()

        assert "bad_gbk.md" in idx.failed_files
        assert "a.pdf" in idx._chunks
        assert "good.md" in idx._chunks
        generation = idx.document_store().get_derived_generation(idx._derived_profile_key())
        assert generation is not None
        assert generation.status == "ready"
        recorded = json.loads(generation.last_error)
        assert "bad_gbk.md" in recorded["files"]
        assert idx._vector_route_allowed() is True
    finally:
        idx.close_document_store()


def test_plain_md_embedding_error_keeps_generation_ready(tmp_path, monkeypatch):
    """A transient embed error on a plain .md file does not disable the vector route."""
    idx = _make_indexer(tmp_path)
    try:
        _publish_virtual(idx)
        (idx.vault_path / "ok.md").write_text("# OK\n\nvalid text\n", encoding="utf-8")
        idx.sync()
        assert idx._vector_route_allowed() is True

        (idx.vault_path / "flaky.md").write_text("# Flaky\n\ntransient failure\n", encoding="utf-8")
        original_embed = idx.embedding_provider.embed

        def flaky_embed(texts):
            if any("transient failure" in t for t in texts):
                raise RuntimeError("transient local error")
            return original_embed(texts)

        monkeypatch.setattr(idx.embedding_provider, "embed", flaky_embed)
        idx.sync()

        assert "flaky.md" in idx.failed_files
        generation = idx.document_store().get_derived_generation(idx._derived_profile_key())
        assert generation is not None
        assert generation.status == "ready"
        assert idx._vector_route_allowed() is True
    finally:
        idx.close_document_store()


def test_vector_revocation_failure_still_marks_generation_stale(tmp_path, monkeypatch):
    """Real revocation integrity failure must still mark generation stale."""
    idx = _make_indexer(tmp_path)
    try:
        _publish_virtual(idx)
        (idx.vault_path / "temp.md").write_text("# Temp\n\nwill be deleted\n", encoding="utf-8")
        idx.sync()
        (idx.vault_path / "temp.md").unlink()

        def failing_delete(_ids):
            raise RuntimeError("disk error")

        monkeypatch.setattr(idx._vector_backend, "delete_vectors", failing_delete)
        idx.sync()

        assert "vector revocation failed:" in idx.failed_files.get("temp.md", "")
        generation = idx.document_store().get_derived_generation(idx._derived_profile_key())
        assert generation is not None
        assert generation.status == "stale"
        assert idx._vector_route_allowed() is False
    finally:
        idx.close_document_store()
