"""Tests for atomic replace_source_media_chunk_links and distinct _media_error codes."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from mortis_rag_mcp._indexer.reading import VirtualReadError
from mortis_rag_mcp._server.media_dispatch import _media_error
from mortis_rag_mcp.config import AppConfig, CacheConfig
from mortis_rag_mcp.doc_store import (
    DocumentStore,
    MediaOccurrenceSpec,
    StoreConflict,
    StoreContractError,
    resolve_storage_layout,
)

PNG_A = b"\x89PNG\r\n\x1a\n" + b"A" * 16


def _commit_revision(store: DocumentStore, source: str, occ_id: str, sha: str, md: str) -> str:
    staged = store.stage_revision(
        source=source,
        source_sha256=sha,
        render_sha256=hashlib.sha256(md.encode("utf-8")).hexdigest(),
        parser_fingerprint="test-1",
        markdown=md,
        capabilities={"coverage": "full"},
    )
    blob_id = store.put_media_blob(data=PNG_A, mime_type="image/png", width=8, height=8)
    store.attach_occurrences(
        staged.revision_id,
        [
            MediaOccurrenceSpec(
                occurrence_id=occ_id,
                blob_id=blob_id,
                kind="image",
                ordinal=0,
                mime_type="image/png",
                page=1,
                caption="fig",
            )
        ],
    )
    store.commit_revision(staged.revision_id)
    return staged.revision_id


def test_replace_source_media_chunk_links_replaces_atomically_and_rolls_back(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    cfg = AppConfig(cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache"), placement="home"))
    layout = resolve_storage_layout(cfg, vault, registered_vaults=[])
    store = DocumentStore(layout, cfg)
    store.open(write=True)
    try:
        rev1 = _commit_revision(store, "doc.pdf", "occ-1", "a" * 64, "# v1\n")
        rev2 = _commit_revision(store, "doc.pdf", "occ-2", "b" * 64, "# v2\n")
        other_rev = _commit_revision(store, "other.pdf", "occ-x", "c" * 64, "# other\n")

        # Seed initial links for rev1 (target profile), rev1 (other profile), and other.pdf
        written = store.replace_source_media_chunk_links(
            source="doc.pdf",
            revision_id=rev1,
            profile_key="prof-a",
            derived_generation_id="gen-1",
            links=[{"occurrence_id": "occ-1", "chunk_id": "c-old", "relation": "proxy"}],
            chunker_fingerprint="cf-1",
        )
        assert written == 1
        store.replace_source_media_chunk_links(
            source="doc.pdf",
            revision_id=rev1,
            profile_key="prof-b",
            derived_generation_id="gen-1",
            links=[{"occurrence_id": "occ-1", "chunk_id": "c-prof-b", "relation": "proxy"}],
        )
        store.replace_source_media_chunk_links(
            source="other.pdf",
            revision_id=other_rev,
            profile_key="prof-a",
            derived_generation_id="gen-1",
            links=[{"occurrence_id": "occ-x", "chunk_id": "c-other", "relation": "proxy"}],
        )

        # Inject failure during insert on the second link (KeyError inside loop after DELETE!)
        with pytest.raises(KeyError):
            store.replace_source_media_chunk_links(
                source="doc.pdf",
                revision_id=rev2,
                profile_key="prof-a",
                derived_generation_id="gen-2",
                links=[
                    {"occurrence_id": "occ-2", "chunk_id": "c-new-1", "relation": "proxy"},
                    {"occurrence_id": "occ-2", "relation": "proxy"},  # missing chunk_id
                ],
            )

        # Rollback verified: old rev1 link for prof-a is STILL intact, no rev2 rows leaked!
        assert [r["chunk_id"] for r in store.list_media_chunk_links(revision_id=rev1)] in (
            ["c-old", "c-prof-b"],
            ["c-prof-b", "c-old"],
        )
        assert store.list_media_chunk_links(revision_id=rev2) == []

        # Also test duplicate link returns true inserted row count via INSERT OR IGNORE
        written2 = store.replace_source_media_chunk_links(
            source="doc.pdf",
            revision_id=rev2,
            profile_key="prof-a",
            derived_generation_id="gen-2",
            links=[
                {"occurrence_id": "occ-2", "chunk_id": "c-new-1", "relation": "proxy"},
                {"occurrence_id": "occ-2", "chunk_id": "c-new-1", "relation": "proxy"},
            ],
            chunker_fingerprint="cf-2",
        )
        assert written2 == 1
        assert [r["chunk_id"] for r in store.get_media_chunk_links(
            revision_id=rev2, profile_key="prof-a", derived_generation_id="gen-2"
        )] == ["c-new-1"]
        # Old rev1 link for prof-a is gone; prof-b and other.pdf untouched
        rev1_remaining = store.list_media_chunk_links(revision_id=rev1)
        assert [(r["profile_key"], r["chunk_id"]) for r in rev1_remaining] == [("prof-b", "c-prof-b")]
        other_remaining = store.list_media_chunk_links(revision_id=other_rev)
        assert [(r["profile_key"], r["chunk_id"]) for r in other_remaining] == [("prof-a", "c-other")]

        with pytest.raises(StoreContractError):
            store.replace_source_media_chunk_links(
                source="", revision_id=rev2, profile_key="prof-a",
                derived_generation_id="gen-2", links=[],
            )
    finally:
        store.close()


def _parse_err(exc: BaseException) -> dict:
    res = _media_error(exc)
    assert res["isError"] is True
    return json.loads(res["content"][0]["text"])


def test_media_error_distinguishes_stale_source_changed_and_store_conflict():
    stale = _parse_err(VirtualReadError("STALE", "old rev"))
    assert stale["code"] == "MEDIA_UNAVAILABLE"
    assert stale["reason_code"] == "STALE"
    assert "stale" in stale["message"].lower()

    changed = _parse_err(VirtualReadError("SOURCE_CHANGED", "sha mismatch"))
    assert changed["code"] == "MEDIA_UNAVAILABLE"
    assert changed["reason_code"] == "SOURCE_CHANGED"
    assert "changed" in changed["message"].lower()
    assert "stale" not in changed["message"].lower()

    conflict = _parse_err(StoreConflict("gen moved"))
    assert conflict["code"] == "MEDIA_UNAVAILABLE"
    assert conflict["reason_code"] == "STORE_CONFLICT"
    assert conflict["retryable"] is True
    assert "conflict" in conflict["message"].lower()
    assert "stale" not in conflict["message"].lower()
