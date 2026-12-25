from __future__ import annotations

from array import array
from pathlib import Path

from mortis_rag_mcp._indexer.links import find_semantic_neighbors
from mortis_rag_mcp._indexer.models import Chunk
from mortis_rag_mcp._indexer.search import semantic_rank
from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig, NavigationConfig
from mortis_rag_mcp.indexer import MarkdownIndexer


def _make_ext_indexer(tmp_path: Path, docs: dict[str, str], **nav_kwargs) -> MarkdownIndexer:
    vault = tmp_path / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    for name, body in docs.items():
        (vault / name).write_text(body, encoding="utf-8")
    cfg = AppConfig(
        embedding=EmbeddingConfig(mode="external", endpoint="http://127.0.0.1:1/v1/embeddings", model="fake", dimension=4),
        cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache")),
        navigation=NavigationConfig(**nav_kwargs),
    )

    class _NoopProvider:
        is_local_free = True

        def embed(self, texts):
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    idx = MarkdownIndexer(vault, cfg, embedding_provider=_NoopProvider())
    idx.sync()
    return idx


def test_semantic_rank_never_mutates_live_chunk_scores():
    c1 = Chunk("c1", "alpha", "a.md", "A", {"chunk_index": 0}, score=0.123, embedding=array("f", [1.0, 0.0, 0.0, 0.0]))
    c2 = Chunk("c2", "beta", "b.md", "B", {"chunk_index": 0}, score=0.456, embedding=array("f", [0.0, 1.0, 0.0, 0.0]))
    ranked = semantic_rank([1.0, 0.0, 0.0, 0.0], [c1, c2])
    assert ranked[0].score > 0.99
    assert ranked[1].score < 0.01
    # Original objects must stay untouched.
    assert c1.score == 0.123
    assert c2.score == 0.456


def test_static_mode_and_disallowed_vector_route_return_empty(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "a.md").write_text("# A\nhello\n", encoding="utf-8")
    (vault / "b.md").write_text("# B\nworld\n", encoding="utf-8")
    cfg = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=4),
        cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache")),
    )
    idx = MarkdownIndexer(vault, cfg)
    idx.sync()
    assert find_semantic_neighbors(idx, "a.md", limit=3, min_score=0.0) == []

    ext_idx = _make_ext_indexer(tmp_path / "ext", {"a.md": "# A\nhello\n", "b.md": "# B\nworld\n"})
    ext_idx._vector_route_allowed = lambda: False  # type: ignore[method-assign]
    assert find_semantic_neighbors(ext_idx, "a.md", limit=3, min_score=0.0) == []
    idx.close_document_store()
    ext_idx.close_document_store()


def test_on_disk_overfetch_filters_same_source_media_and_hidden(tmp_path: Path):
    idx = _make_ext_indexer(
        tmp_path,
        {
            "a.md": "# A\nseed content\n",
            "b.md": "# B\ncross file neighbor\n",
            "hidden.md": "# Hidden\nsecret text\n",
        },
        semantic_min_score=0.5,
    )
    a_chunk = idx._chunks["a.md"][0]
    b_chunk = idx._chunks["b.md"][0]
    hidden_chunk = idx._chunks["hidden.md"][0]
    # Simulate media_native chunk in _chunks.
    native = Chunk(
        "media-native-1",
        "[Media native: a.md / rev / occ]",
        "a.md",
        "occ",
        {"kind": "media_native", "chunk_index": 1, "start_line": 1, "end_line": 1},
    )
    idx._chunks["a.md"].append(native)
    # Mark hidden.md ignored via .vaultignore.
    (idx.vault_path / ".vaultignore").write_text("hidden.md\n", encoding="utf-8")

    queries: list[int] = []

    class FakeDiskBackend:
        name = "sqlite_vec"
        on_disk = True

        def get_vectors(self, ids):
            return {cid: array("f", [1.0, 0.0, 0.0, 0.0]) for cid in ids if cid == a_chunk.id}

        def query(self, vec, limit):
            queries.append(limit)
            return [
                (a_chunk.id, 1.0),
                (native.id, 0.99),
                (hidden_chunk.id, 0.98),
                (b_chunk.id, 0.87),
            ]

    idx._vectors_on_disk = True
    idx._vector_backend = FakeDiskBackend()  # type: ignore[assignment]
    a_chunk.embedding = None
    b_chunk.embedding = None

    neighbors = find_semantic_neighbors(idx, "a.md", chunk_id=a_chunk.id, limit=3, min_score=0.55)
    assert queries and queries[0] >= 40
    assert [n["source"] for n in neighbors] == ["b.md"]
    assert neighbors[0]["score"] == 0.87
    idx.close_document_store()


def test_large_single_file_txt_allows_cross_chapter_recall(tmp_path: Path):
    sections = []
    for i in range(12):
        sections.append(f"第{i + 1}章 标题{i + 1}\n章节内容 {i + 1}。\n")
    idx = _make_ext_indexer(tmp_path, {"novel.txt": "\n".join(sections)}, semantic_min_score=0.5)
    chunks = idx._chunks["novel.txt"]
    assert len(chunks) >= 10
    # Give distinct vectors so seed (idx 0) matches idx 1 (adjacent -> excluded),
    # idx 2 (adjacent -> excluded), and idx 6 (far chapter -> included).
    seed = chunks[0]
    for i, c in enumerate(chunks):
        c.metadata["chunk_index"] = i
        c.metadata["heading"] = f"第{i + 1}章"
        if i in (0, 1, 2, 6):
            c.embedding = array("f", [1.0, 0.0, 0.0, 0.0])
        elif i == 8:
            c.embedding = array("f", [0.9, 0.1, 0.0, 0.0])
        else:
            c.embedding = array("f", [0.0, 1.0, 0.0, 0.0])
    # Same heading on chunk 7 must also be excluded even though index distance > 2.
    chunks[7].metadata["heading"] = seed.metadata["heading"]
    chunks[7].embedding = array("f", [1.0, 0.0, 0.0, 0.0])

    orig_scores = [c.score for c in chunks]
    neighbors = find_semantic_neighbors(idx, "novel.txt", chunk_id=seed.id, limit=3, min_score=0.55)
    assert [c.score for c in chunks] == orig_scores
    headings = [n["heading"] for n in neighbors]
    assert "第7章" in headings
    assert "第9章" in headings
    assert "第1章" not in headings
    assert "第2章" not in headings
    assert "第3章" not in headings
    assert "第8章" not in headings
    idx.close_document_store()
