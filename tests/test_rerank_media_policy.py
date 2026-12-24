"""Unit tests for Issue #18: reranker modalities, media_policy, slot-preserving merge,
diaglog hook forwarding, and multi-vault fanout per-owner proxy resolution.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mortis_rag_mcp._indexer.models import Chunk
from mortis_rag_mcp._indexer.search import rerank_chunks, resolve_rerank_inputs
from mortis_rag_mcp._server.fanout import fanout_search
from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig, RerankerConfig, load_config
from mortis_rag_mcp.indexer import MarkdownIndexer
from mortis_rag_mcp.registry import VaultRegistry
from mortis_rag_mcp.server import VaultMcpServer


class RecordingReranker:
    def __init__(self, scores: list[float] | None = None, order: list[int] | None = None) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self._scores = scores
        self._order = order

    def rerank_or_none(self, query: str, documents: list[str]) -> list[dict[str, Any]]:
        self.calls.append((query, list(documents)))
        indices = self._order if self._order is not None else list(range(len(documents)))
        out: list[dict[str, Any]] = []
        for idx in indices:
            score = self._scores[idx] if self._scores is not None else float(len(documents) - idx)
            out.append({"index": idx, "relevance_score": score})
        return out


def _make_native(
    cid: str,
    source: str = "doc.pdf",
    rev: str = "rev-1",
    occ: str = "occ-1",
    score: float = 0.016,
) -> Chunk:
    return Chunk(
        id=cid,
        content=f"[Media native: {source} / {rev} / {occ}]",
        source=source,
        title=occ,
        metadata={
            "source_kind": "virtual",
            "kind": "media_native",
            "revision_id": rev,
            "occurrence_id": occ,
            "media_occurrence_ids": [occ],
        },
        score=score,
    )


def _make_proxy(
    cid: str,
    content: str,
    source: str = "doc.pdf",
    rev: str = "rev-1",
    occ: str = "occ-1",
    fragment_index: int = 0,
) -> Chunk:
    return Chunk(
        id=cid,
        content=content,
        source=source,
        title="proxy",
        metadata={
            "source_kind": "virtual",
            "kind": "media_proxy",
            "revision_id": rev,
            "occurrence_id": occ,
            "fragment_index": fragment_index,
        },
    )


def _make_text(cid: str, content: str, source: str = "note.md", score: float = 0.02) -> Chunk:
    return Chunk(id=cid, content=content, source=source, title="h", metadata={}, score=score)


# 1. Config parsing & validation
def test_reranker_config_defaults_and_toml_parsing(tmp_path: Path):
    default_cfg = RerankerConfig()
    assert default_cfg.modalities == ("text",)
    assert default_cfg.media_policy == "proxy_text"

    empty_toml = tmp_path / "empty.toml"
    empty_toml.write_text("", encoding="utf-8")
    loaded_default = load_config(empty_toml)
    assert loaded_default.reranker.modalities == ("text",)
    assert loaded_default.reranker.media_policy == "proxy_text"

    for policy in ("proxy_text", "vector_only", "caption", "placeholder"):
        cfg_file = tmp_path / f"{policy}.toml"
        cfg_file.write_text(
            f'[reranker]\nmodalities = ["text", "image"]\nmedia_policy = "{policy}"\n',
            encoding="utf-8",
        )
        cfg = load_config(cfg_file)
        assert cfg.reranker.modalities == ("text", "image")
        assert cfg.reranker.media_policy == policy


@pytest.mark.parametrize(
    "toml_body",
    [
        '[reranker]\nmedia_policy = "unknown"\n',
        '[reranker]\nmodalities = []\n',
        '[reranker]\nmodalities = "text"\n',
        '[reranker]\nmodalities = ["video"]\n',
    ],
)
def test_reranker_config_rejects_invalid_values(tmp_path: Path, toml_body: str):
    cfg_file = tmp_path / "bad.toml"
    cfg_file.write_text(toml_body, encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(cfg_file)


def test_reranker_config_direct_construction_validation():
    with pytest.raises(ValueError):
        RerankerConfig(modalities="text")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RerankerConfig(modalities=())
    with pytest.raises(ValueError):
        RerankerConfig(modalities=("invalid",))
    with pytest.raises(ValueError):
        RerankerConfig(media_policy="bogus")


# 2. proxy_text policy
def test_proxy_text_strips_media_line_joins_fragments_and_checks_revision():
    native = _make_native("n1", rev="rev-2", occ="occ-1", score=0.018)
    # Stale revision proxy MUST be ignored
    stale_proxy = _make_proxy("p-stale", "[图表: 旧图注]\nMedia: doc.pdf / rev-1 / occ-1", rev="rev-1")
    # Multi-fragment proxies out of order
    frag1 = _make_proxy(
        "p-f1",
        "OCR: 第二段识别文字\nContext: 上下文\nMedia: doc.pdf / rev-2 / occ-1",
        rev="rev-2",
        fragment_index=1,
    )
    frag0 = _make_proxy("p-f0", "[图表: 系统架构图 (P.3)]", rev="rev-2", fragment_index=0)

    cfg = RerankerConfig(modalities=("text",), media_policy="proxy_text")
    texts, skips, anns = resolve_rerank_inputs([native], {"doc.pdf": [stale_proxy, frag1, frag0]}, cfg)

    assert skips == set()
    assert texts == ["[图表: 系统架构图 (P.3)]\nOCR: 第二段识别文字\nContext: 上下文"]
    assert "Media:" not in (texts[0] or "")
    assert "旧图注" not in (texts[0] or "")
    assert anns[0] == {"rerank_applied": True, "rerank_policy": "proxy_text"}


def test_proxy_text_bare_placeholder_or_missing_falls_back_to_vector_only():
    bare = _make_native("n-bare", occ="occ-bare", score=0.017)
    missing = _make_native("n-miss", occ="occ-miss", score=0.015)
    bare_proxy = _make_proxy("p-bare", "[图表: 无图注 (P.2)]\nMedia: doc.pdf / rev-1 / occ-bare", occ="occ-bare")
    cfg = RerankerConfig(modalities=("text",), media_policy="proxy_text")
    text = _make_text("t1", "普通文本", score=0.02)

    candidates = [text, bare, missing]
    texts, skips, anns = resolve_rerank_inputs(candidates, {"doc.pdf": [bare_proxy]}, cfg)
    assert skips == {1, 2}
    assert texts == ["普通文本", None, None]
    assert anns[1]["rerank_applied"] is False
    assert anns[1]["rerank_policy"] == "vector_only"
    assert anns[2]["rerank_applied"] is False

    reranker = RecordingReranker(scores=[5.0])
    out = rerank_chunks("q", candidates, reranker, doc_texts=texts, skip_indices=skips, annotations=anns)
    assert reranker.calls == [("q", ["普通文本"])]
    assert [c.id for c in out] == ["t1", "n-bare", "n-miss"]
    assert out[1].score == pytest.approx(0.017)
    assert out[1].metadata["rerank_applied"] is False
    assert out[2].score == pytest.approx(0.015)
    assert bare.metadata.get("rerank_applied") is None  # original chunk not mutated


# 3. vector_only policy & slot-preserving merge
def test_vector_only_slot_preserving_merge_and_skip_http_when_all_media():
    t0 = _make_text("t0", "doc zero", score=0.03)
    m1 = _make_native("m1", score=0.016)
    t2 = _make_text("t2", "doc two", score=0.012)

    cfg = RerankerConfig(modalities=("text",), media_policy="vector_only")
    texts, skips, anns = resolve_rerank_inputs([t0, m1, t2], {}, cfg)
    assert skips == {1}

    # Logits 10.0 / -5.0 vs RRF 0.016: m1 must stay pinned at slot 1!
    reranker = RecordingReranker(scores=[-5.0, 10.0], order=[1, 0])
    out = rerank_chunks("q", [t0, m1, t2], reranker, doc_texts=texts, skip_indices=skips, annotations=anns)
    assert reranker.calls == [("q", ["doc zero", "doc two"])]
    assert [c.id for c in out] == ["t2", "m1", "t0"]
    assert out[0].score == pytest.approx(10.0)
    assert out[1].score == pytest.approx(0.016)
    assert out[1].metadata["rerank_applied"] is False
    assert out[1].metadata["rerank_policy"] == "vector_only"
    assert out[2].score == pytest.approx(-5.0)

    # All media -> HTTP skipped completely
    m_only = [_make_native("ma", score=0.02), _make_native("mb", occ="occ-2", score=0.01)]
    t_only, s_only, a_only = resolve_rerank_inputs(m_only, {}, cfg)
    reranker2 = RecordingReranker()
    out2 = rerank_chunks("q", m_only, reranker2, doc_texts=t_only, skip_indices=s_only, annotations=a_only)
    assert reranker2.calls == []
    assert [c.id for c in out2] == ["ma", "mb"]
    assert all(c.metadata["rerank_applied"] is False for c in out2)


# 4. caption policy
def test_caption_policy_extracts_title_and_ocr_or_falls_back():
    n_ok = _make_native("n-ok", occ="occ-ok")
    n_empty = _make_native("n-empty", occ="occ-empty")
    p_ok = _make_proxy(
        "p-ok",
        "[图表: 滤波器幅频曲线 (P.5)]\nOCR: 截止频率 1kHz\n多行OCR内容\nContext: 忽略上下文\nMedia: doc.pdf / rev-1 / occ-ok",
        occ="occ-ok",
    )
    p_empty = _make_proxy(
        "p-empty",
        "[图表: 无图注 (P.6)]\nContext: 仅有上下文不算图注\nMedia: doc.pdf / rev-1 / occ-empty",
        occ="occ-empty",
    )
    cfg = RerankerConfig(modalities=("text",), media_policy="caption")
    texts, skips, anns = resolve_rerank_inputs([n_ok, n_empty], {"doc.pdf": [p_ok, p_empty]}, cfg)
    assert texts == ["滤波器幅频曲线\n截止频率 1kHz\n多行OCR内容", None]
    assert skips == {1}
    assert anns[0] == {"rerank_applied": True, "rerank_policy": "caption"}
    assert anns[1]["rerank_applied"] is False
    assert anns[1]["rerank_policy"] == "vector_only"


# 5. placeholder policy
def test_placeholder_policy_sends_native_placeholder_verbatim():
    native = _make_native("n1")
    cfg = RerankerConfig(modalities=("text",), media_policy="placeholder")
    texts, skips, anns = resolve_rerank_inputs([native], {}, cfg)
    assert skips == set()
    assert texts == [native.content]
    assert anns[0] == {"rerank_applied": True, "rerank_policy": "placeholder"}


# 6. image in modalities fails closed to vector_only with annotation
def test_multimodal_declared_image_falls_back_to_vector_only():
    native = _make_native("n1", score=0.019)
    proxy = _make_proxy("p1", "[图表: 架构图]\nMedia: doc.pdf / rev-1 / occ-1")
    cfg = RerankerConfig(modalities=("text", "image"), media_policy="proxy_text")
    texts, skips, anns = resolve_rerank_inputs([native], {"doc.pdf": [proxy]}, cfg)
    assert texts == [None]
    assert skips == {0}
    assert anns[0] == {
        "rerank_applied": False,
        "rerank_policy": "vector_only",
        "rerank_reason": "multimodal_transport_unavailable",
    }


# 7. diaglog enabled + use_rerank=True + media candidate must not raise TypeError
def test_diaglog_hook_forwards_kwargs_with_media_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg_file = tmp_path / "vaults.toml"
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))
    monkeypatch.setenv("VAULT_MCP_REGISTRY", str(reg_file))
    vault = tmp_path / "v"
    vault.mkdir()
    (vault / "note.md").write_text("# 标题\n\n测试内容 alpha\n", encoding="utf-8")

    server = VaultMcpServer()
    server.config.cache.dir = str(tmp_path / "cache")
    server.config.cache.enabled = True
    server.config.diag.enabled = True
    server.config.diag.dir = str(tmp_path / "diag")
    server.config.reranker = RerankerConfig(enabled=True, modalities=("text",), media_policy="proxy_text")
    server.registry.add(str(vault), name="V")

    indexer = server._indexer_for({"vault_path": str(vault)})
    indexer.sync()
    # Inject a paired media_native + media_proxy chunk into resident chunks
    native = _make_native("n-diag", source="doc.pdf", rev="rev-1", occ="occ-1")
    proxy = _make_proxy("p-diag", "[图表: alpha 说明图]\nMedia: doc.pdf / rev-1 / occ-1", source="doc.pdf")
    indexer._chunks["doc.pdf"] = [native, proxy]
    reranker = RecordingReranker()
    indexer.reranker_provider = reranker

    res = server.call_tool("kb_search", {"query": "alpha", "use_rerank": True, "vault_path": str(vault)})
    assert not res.get("isError")


# 8. Multi-vault fanout resolves proxy texts per owning indexer + sync_disabled cold branch
def test_fanout_resolves_proxy_per_owning_indexer_and_uses_provider_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg_file = tmp_path / "vaults.toml"
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))
    monkeypatch.setenv("VAULT_MCP_REGISTRY", str(reg_file))

    v1 = tmp_path / "v1"
    v2 = tmp_path / "v2"
    v1.mkdir()
    v2.mkdir()
    (v1 / "a.md").write_text("# V1\nalpha query text\n", encoding="utf-8")
    (v2 / "b.md").write_text("# V2\nalpha query text\n", encoding="utf-8")

    server = VaultMcpServer()
    server.config.cache.dir = str(tmp_path / "cache")
    server.config.cache.enabled = True
    server.registry.add(str(v1), name="V1")
    server.registry.add(str(v2), name="V2")

    idx1 = server._indexer_for({"vault_path": str(v1)})
    idx2 = server._indexer_for({"vault_path": str(v2)})
    idx1.sync()
    idx2.sync()

    # Same source/rev/occ across both vaults, DIFFERENT proxy captions!
    n1 = _make_native("native-v1", source="shared.pdf", rev="rev-1", occ="occ-1", score=0.5)
    p1 = _make_proxy("proxy-v1", "[图表: 属于V1的图注]\nMedia: shared.pdf / rev-1 / occ-1", source="shared.pdf")
    n2 = _make_native("native-v2", source="shared.pdf", rev="rev-1", occ="occ-1", score=0.5)
    p2 = _make_proxy("proxy-v2", "[图表: 属于V2的图注]\nMedia: shared.pdf / rev-1 / occ-1", source="shared.pdf")

    idx1._chunks["shared.pdf"] = [n1, p1]
    idx2._chunks["shared.pdf"] = [n2, p2]
    # Make search return only the native chunk from each vault to avoid dedupe issues
    monkeypatch.setattr(idx1, "search", lambda *a, **kw: [n1])
    monkeypatch.setattr(idx2, "search", lambda *a, **kw: [n2])

    reranker = RecordingReranker()
    idx1.config = replace(idx1.config, reranker=RerankerConfig(enabled=True, media_policy="proxy_text"), rerank_cap=10)
    idx1.reranker_provider = reranker
    # idx2 has NO reranker and a different media_policy; fanout must use idx1's provider config
    idx2.config = replace(idx2.config, reranker=RerankerConfig(enabled=False, media_policy="vector_only"), rerank_cap=1)
    idx2.reranker_provider = None

    try:
        fanout_search(server, "alpha", 10, True)
        assert len(reranker.calls) == 1
        sent_docs = reranker.calls[0][1]
        assert sent_docs == ["[图表: 属于V1的图注]", "[图表: 属于V2的图注]"]
    finally:
        server.shutdown()


def test_fanout_is_cold_sync_disabled_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg_file = tmp_path / "vaults_cold.toml"
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))
    monkeypatch.setenv("VAULT_MCP_REGISTRY", str(reg_file))

    v = tmp_path / "cold_vault"
    v.mkdir()
    (v / "note.md").write_text("# Cold\ncontent\n", encoding="utf-8")

    server = VaultMcpServer()
    server.config = replace(server.config, sync_enabled=False, cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache")))
    server.registry.add(str(v), name="Cold")
    try:
        res = fanout_search(server, "content", 5, False)
        key = str(v.resolve())
        assert "sync_disabled" in res["errors"][key]
        assert "indexing in progress" not in res["errors"][key]
        assert res["indexing_vaults"][key]["status"] == "sync_disabled"
        assert res["indexing_vaults"][key]["indexing_in_progress"] is False
    finally:
        server.shutdown()


def test_fanout_does_not_double_weight_beyond_cap_or_on_rerank_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg_file = tmp_path / "vaults_weight.toml"
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))
    monkeypatch.setenv("VAULT_MCP_REGISTRY", str(reg_file))

    v = tmp_path / "weighted_vault"
    v.mkdir()
    (v / "note.md").write_text("# W\nalpha\n", encoding="utf-8")

    server = VaultMcpServer()
    server.config.cache.dir = str(tmp_path / "cache")
    server.config.cache.enabled = True
    server.registry.add(str(v), name="W", weight=2.0)

    idx = server._indexer_for({"vault_path": str(v)})
    idx.sync()

    c0 = _make_text("c0", "first alpha", score=0.5)
    c1 = _make_text("c1", "second alpha", score=0.3)
    c2 = _make_text("c2", "third alpha beyond cap", score=0.1)
    monkeypatch.setattr(idx, "search", lambda *a, **kw: [c0, c1, c2])

    # Case (a): rerank succeeds with cap=2; c2 is beyond cap and MUST stay 0.1 * 2.0 = 0.2 (not 0.4)
    idx.config = replace(idx.config, reranker=RerankerConfig(enabled=True), rerank_cap=2)
    idx.reranker_provider = RecordingReranker(scores=[0.8, 0.9], order=[1, 0])
    try:
        res_cap = fanout_search(server, "alpha", 10, True)
        scores_cap = {c["id"]: c["score"] for c in res_cap["chunks"]}
        assert scores_cap["c1"] == pytest.approx(0.9 * 2.0)
        assert scores_cap["c0"] == pytest.approx(0.8 * 2.0)
        assert scores_cap["c2"] == pytest.approx(0.1 * 2.0)

        # Case (b): reranker returns None -> NO chunk double-weighted
        class NoneReranker:
            def rerank_or_none(self, q, docs):
                return None

        idx.reranker_provider = NoneReranker()
        res_none = fanout_search(server, "alpha", 10, True)
        scores_none = {c["id"]: c["score"] for c in res_none["chunks"]}
        assert scores_none["c0"] == pytest.approx(0.5 * 2.0)
        assert scores_none["c1"] == pytest.approx(0.3 * 2.0)
        assert scores_none["c2"] == pytest.approx(0.1 * 2.0)

        # Case (c): reranker raises -> NO chunk double-weighted
        class BoomReranker:
            def rerank_or_none(self, q, docs):
                raise RuntimeError("boom")

        idx.reranker_provider = BoomReranker()
        res_boom = fanout_search(server, "alpha", 10, True)
        scores_boom = {c["id"]: c["score"] for c in res_boom["chunks"]}
        assert scores_boom["c0"] == pytest.approx(0.5 * 2.0)
        assert scores_boom["c1"] == pytest.approx(0.3 * 2.0)
        assert scores_boom["c2"] == pytest.approx(0.1 * 2.0)
    finally:
        server.shutdown()


def test_fanout_groups_resolve_rerank_inputs_once_per_owning_indexer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from mortis_rag_mcp._server import fanout as fanout_mod

    reg_file = tmp_path / "vaults_group.toml"
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))
    monkeypatch.setenv("VAULT_MCP_REGISTRY", str(reg_file))

    v1 = tmp_path / "gv1"
    v2 = tmp_path / "gv2"
    v1.mkdir()
    v2.mkdir()
    (v1 / "a.md").write_text("# A\nalpha\n", encoding="utf-8")
    (v2 / "b.md").write_text("# B\nalpha\n", encoding="utf-8")

    server = VaultMcpServer()
    server.config.cache.dir = str(tmp_path / "cache")
    server.config.cache.enabled = True
    server.registry.add(str(v1), name="GV1")
    server.registry.add(str(v2), name="GV2")

    idx1 = server._indexer_for({"vault_path": str(v1)})
    idx2 = server._indexer_for({"vault_path": str(v2)})
    idx1.sync()
    idx2.sync()

    n1a = _make_native("n1a", source="doc.pdf", rev="rev-1", occ="occ-1", score=0.5)
    n1b = _make_native("n1b", source="doc.pdf", rev="rev-1", occ="occ-2", score=0.4)
    p1a = _make_proxy("p1a", "[图表: V1-A]\nMedia: doc.pdf / rev-1 / occ-1", source="doc.pdf", occ="occ-1")
    p1b = _make_proxy("p1b", "[图表: V1-B]\nMedia: doc.pdf / rev-1 / occ-2", source="doc.pdf", occ="occ-2")
    n2a = _make_native("n2a", source="doc.pdf", rev="rev-1", occ="occ-1", score=0.3)
    p2a = _make_proxy("p2a", "[图表: V2-A]\nMedia: doc.pdf / rev-1 / occ-1", source="doc.pdf")

    idx1._chunks["doc.pdf"] = [n1a, n1b, p1a, p1b]
    idx2._chunks["doc.pdf"] = [n2a, p2a]
    monkeypatch.setattr(idx1, "search", lambda *a, **kw: [n1a, n1b])
    monkeypatch.setattr(idx2, "search", lambda *a, **kw: [n2a])

    reranker = RecordingReranker()
    idx1.config = replace(idx1.config, reranker=RerankerConfig(enabled=True, media_policy="proxy_text"), rerank_cap=10)
    idx1.reranker_provider = reranker

    resolve_calls: list[int] = []
    orig_resolve = fanout_mod.resolve_rerank_inputs

    def counting_resolve(candidates, chunks_by_source, cfg):
        resolve_calls.append(len(candidates))
        return orig_resolve(candidates, chunks_by_source, cfg)

    monkeypatch.setattr(fanout_mod, "resolve_rerank_inputs", counting_resolve)

    try:
        fanout_search(server, "alpha", 10, True)
        assert sorted(resolve_calls) == [1, 2]
        assert reranker.calls[0][1] == ["[图表: V1-A]", "[图表: V1-B]", "[图表: V2-A]"]
    finally:
        server.shutdown()
