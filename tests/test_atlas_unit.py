from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from mortis_rag_mcp._indexer.atlas import (
    ATLAS_SOURCE_NOTICE,
    inspect_atlas_provenance,
    is_atlas_source,
    partition_atlas_chunks,
)
from mortis_rag_mcp._indexer.models import Chunk
from mortis_rag_mcp._indexer.scanning import IgnoreMatcher


def _make_stub_owner(
    vault: Path,
    *,
    chunks: dict[str, list[Chunk]] | None = None,
    ignore_patterns: list[str] | None = None,
    documents: dict[str, object] | None = None,
    last_sync: float | None = 1.0,
):
    matcher = IgnoreMatcher(ignore_patterns or [])
    docs = documents or {}
    return SimpleNamespace(
        vault_path=vault,
        _chunks=chunks if chunks is not None else {},
        last_sync=last_sync,
        _chunks_cache_loaded=chunks is not None,
        config=SimpleNamespace(exclude_frontmatter_keys=("no_rag",), exclude_tags=("private",)),
        _ignore_matcher=lambda: matcher,
        _visible_documents=lambda: docs,
    )


def test_is_atlas_source_prefix_and_nfc_handling():
    assert is_atlas_source("_atlas/topic.md") is True
    assert is_atlas_source("_atlas/sub/deep.md") is True
    assert is_atlas_source("_atlas\\topic.md") is True
    assert is_atlas_source("_atlas/topic.md", prefixes=("/_atlas",)) is True
    assert is_atlas_source("_atlas_notes/other.md") is False
    assert is_atlas_source("notes/_atlas/file.md") is False
    assert is_atlas_source("notes/topic.md") is False
    assert is_atlas_source("../_atlas/evil.md") is False
    # NFD prefix & source equivalence
    assert is_atlas_source("图\u0065\u0301/a.md", prefixes=("图\u00e9/",)) is True


def test_inspect_atlas_provenance_all_warning_classes_and_redaction(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "fresh.md").write_text("# Fresh\n", encoding="utf-8")
    (vault / "stale.md").write_text("# Stale\n", encoding="utf-8")
    (vault / "secret_fm.md").write_text("---\nrag: false\n---\n# Secret\n", encoding="utf-8")
    (vault / "secret_ignored.md").write_text("# Ignored\n", encoding="utf-8")

    # Set explicit timestamps: updated_at = 2026-06-01
    ts_old = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc).timestamp()
    ts_new = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc).timestamp()
    os.utime(vault / "fresh.md", (ts_old, ts_old))
    os.utime(vault / "stale.md", (ts_new, ts_new))

    chunks = {
        "fresh.md": [Chunk("c1", "fresh", "fresh.md", "Fresh", {"mtime": ts_old})],
        "stale.md": [Chunk("c2", "stale", "stale.md", "Stale", {"mtime": ts_new})],
        "secret_ignored.md": [Chunk("c3", "ignored", "secret_ignored.md", "Ign", {})],
        # secret_fm.md intentionally omitted from _chunks to simulate rag: false
    }
    docs = {
        "private_virtual.pdf": SimpleNamespace(visibility="exempt"),
    }
    owner = _make_stub_owner(
        vault,
        chunks=chunks,
        ignore_patterns=["secret_ignored.md"],
        documents=docs,
    )

    content = """---
type: atlas
updated_at: 2026-06-01
sources:
  - fresh.md
  - stale.md
  - deleted_note.md
  - secret_fm.md
  - secret_ignored.md
  - private_virtual.pdf
  - ../escape.md
---
# Clue summary
"""
    info = inspect_atlas_provenance(owner, "_atlas/clue.md", content)
    assert info["layer"] == "atlas"
    assert info["source_notice"] == ATLAS_SOURCE_NOTICE
    warnings = info["stale_warnings"]
    joined = "\n".join(warnings)

    # Fresh note must not trigger a warning.
    assert "fresh.md" not in joined
    # Stale and deleted notes must trigger explicit warnings.
    assert "stale.md" in joined
    assert "2026-06-15" in joined
    assert "deleted_note.md" in joined
    # Exempted/ignored/hidden/traversal paths MUST NEVER leak into warnings.
    assert "secret_fm.md" not in joined
    assert "secret_ignored.md" not in joined
    assert "private_virtual.pdf" not in joined
    assert "escape.md" not in joined
    assert "已被豁免" in joined
    assert "路径非法" in joined


def test_inspect_atlas_provenance_single_string_and_bad_updated_at_and_cold_cache(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "secret.md").write_text("---\nrag: false\n---\n# Secret\n", encoding="utf-8")
    (vault / "normal.md").write_text("# Normal\nhello\n", encoding="utf-8")

    # Cold cache owner: secret.md still caught via frontmatter; normal.md is NOT falsely marked exempt.
    cold_owner = _make_stub_owner(vault, chunks=None, last_sync=None)
    res_secret = inspect_atlas_provenance(
        cold_owner,
        "_atlas/a.md",
        "---\nupdated_at: not-a-date\nsources: secret.md\n---\nbody\n",
    )
    assert any("updated_at" in w for w in res_secret["stale_warnings"])
    assert any("已被豁免" in w for w in res_secret["stale_warnings"])
    assert all("secret.md" not in w for w in res_secret["stale_warnings"])

    res_normal = inspect_atlas_provenance(
        cold_owner,
        "_atlas/b.md",
        "---\nupdated_at: 2026-06-01\nsources: normal.md\n---\nbody\n",
    )
    assert all("已被豁免" not in w for w in res_normal["stale_warnings"])


def test_partition_atlas_chunks_splits_dedupes_caps_and_respects_explicit_prefix():
    p1 = Chunk("p1", "primary one", "notes/a.md", "A", {"heading": "H1", "start_line": 1, "end_line": 5})
    p2 = Chunk("p2", "primary two", "notes/b.md", "B", {"heading": "H2", "start_line": 2, "end_line": 6})
    a1 = Chunk("a1", "atlas clue one", "_atlas/t1.md", "T1", {"heading": "Map", "start_line": 1, "end_line": 9})
    a1_dup = Chunk("a1b", "atlas clue one second chunk", "_atlas/t1.md", "T1", {"heading": "More", "start_line": 10, "end_line": 15})
    a2 = Chunk("a2", "atlas clue two", "_atlas/t2.md", "T2", {"heading": "Map2", "start_line": 1, "end_line": 4})
    a3 = Chunk("a3", "atlas clue three", "_atlas/t3.md", "T3", {"heading": "Map3", "start_line": 1, "end_line": 4})
    a4 = Chunk("a4", "atlas clue four", "_atlas/t4.md", "T4", {"heading": "Map4", "start_line": 1, "end_line": 4})

    mixed = [a1, p1, a1_dup, a2, p2, a3, a4]
    primary, hints = partition_atlas_chunks(mixed, max_hints=3)
    assert [c.id for c in primary] == ["p1", "p2"]
    assert [h["source"] for h in hints] == ["_atlas/t1.md", "_atlas/t2.md", "_atlas/t3.md"]
    assert set(hints[0].keys()) == {"source", "heading", "lines", "snippet"}
    assert hints[0]["lines"] == [1, 9]

    # Explicit path_prefix targeting _atlas/ keeps all chunks intact and returns no split hints.
    for prefix in ("_atlas/", "_atlas", "_atlas/t1.md"):
        kept, split_hints = partition_atlas_chunks(mixed, path_prefix=prefix, max_hints=3)
        assert kept == mixed
        assert split_hints == []

    # max_hints=0 still removes atlas pages from primary results.
    primary_zero, hints_zero = partition_atlas_chunks(mixed, max_hints=0)
    assert [c.id for c in primary_zero] == ["p1", "p2"]
    assert hints_zero == []
