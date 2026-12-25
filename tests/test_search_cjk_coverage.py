"""Tests for Issue #21 Defect 1: Route C CJK bigram coverage gate."""
from __future__ import annotations

from array import array
from pathlib import Path

from mortis_rag_mcp._indexer.models import Chunk
from mortis_rag_mcp._indexer.search import _cjk_bigram_runs, fts_query, query_tokens, search_single_vault
from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig
from mortis_rag_mcp.indexer import MarkdownIndexer


def _make_indexer(tmp_path: Path, docs: dict[str, str]) -> MarkdownIndexer:
    vault = tmp_path / "vault"
    vault.mkdir()
    for name, body in docs.items():
        (vault / name).write_text(body, encoding="utf-8")
    cfg = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache")),
    )
    idx = MarkdownIndexer(vault, cfg)
    idx.sync()
    return idx


def test_cjk_four_char_noise_excluded_from_route_c(tmp_path: Path):
    idx = _make_indexer(
        tmp_path,
        {
            "noise.md": "# 日常\n让我们明日再见\n",
        },
    )
    assert idx._fts is not None and idx._fts.available
    assert idx.search("明日方舟", top_k=5) == []


def test_cjk_four_char_exact_and_coverage_pass(tmp_path: Path):
    idx = _make_indexer(
        tmp_path,
        {
            "exact.md": "# 游戏\n明日方舟攻略与干员培养\n",
            "near.md": "# 文学\n明日的方舟驶向远方\n",  # matches 明日 + 方舟 = 2/3 bigrams
            "noise.md": "# 日常\n让我们明日再见\n",  # matches 明日 only = 1/3 bigrams
        },
    )
    results = idx.search("明日方舟", top_k=10)
    sources = [c.source for c in results]
    assert "exact.md" in sources
    assert "near.md" in sources
    assert "noise.md" not in sources
    assert sources[0] == "exact.md"


def test_cjk_repeated_chars_deduplicated_and_route_b_media_native_preserved(tmp_path: Path):
    idx = _make_indexer(
        tmp_path,
        {
            "noise.md": "# 日常\n让我们明日再见\n",
        },
    )
    # query_tokens and fts_query remain unchanged; repeated bigrams are deduplicated
    assert query_tokens("明日方舟") == ["明日", "日方", "方舟"]
    assert fts_query("半导体物理") == '("半导体" OR "导体物" OR "体物理")'
    assert _cjk_bigram_runs("哈哈哈哈") == [("哈哈",)]

    # Inject a media_native chunk that has zero CJK overlap with query, returned by Route B
    native = Chunk(
        id="media-native-1",
        content="[Media native: doc.pdf / rev-1 / occ-00001]",
        source="doc.pdf",
        title="occ-00001",
        metadata={"source_kind": "virtual", "kind": "media_native", "revision_id": "rev-1", "occurrence_id": "occ-00001"},
        embedding=array("f", [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
    )
    idx._chunks["doc.pdf"] = [native]
    idx.config.embedding.mode = "external"
    idx._vector_route_allowed = lambda: True  # type: ignore[method-assign]

    class FakeVecBackend:
        def query(self, vec, limit):
            return [("media-native-1", 0.91)]

    idx._vector_backend = FakeVecBackend()  # type: ignore[assignment]
    idx._filter_visible_chunks = lambda chunks: chunks  # type: ignore[method-assign]

    hits = search_single_vault(idx, "明日方舟", top_k=5, query_vector=[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    assert [c.id for c in hits] == ["media-native-1"]
