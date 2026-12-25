from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from mortis_rag_mcp._server.fanout import apply_budget
from mortis_rag_mcp.config import AppConfig, AtlasConfig, CacheConfig, EmbeddingConfig, SyncConfig
from mortis_rag_mcp.indexer import MarkdownIndexer
from mortis_rag_mcp.server import VaultMcpServer


def _write_cfg(tmp_path: Path, extra: str = "") -> Path:
    cfg_path = tmp_path / "app.toml"
    cache_dir = (tmp_path / "cache").as_posix()
    cfg_path.write_text(
        f'[cache]\nenabled = true\ndir = "{cache_dir}"\n{extra}\n',
        encoding="utf-8",
    )
    return cfg_path


def test_atlas_config_validation_and_app_config_type_guards():
    cfg = AppConfig()
    assert isinstance(cfg.sync, SyncConfig)
    assert isinstance(cfg.atlas, AtlasConfig)
    assert cfg.atlas.enabled is True
    assert cfg.atlas.prefixes == ("_atlas/",)
    assert cfg.atlas.max_hints == 3

    try:
        AppConfig(sync="bad")  # type: ignore[arg-type]
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for invalid sync")

    try:
        AppConfig(atlas="bad")  # type: ignore[arg-type]
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for invalid atlas")


def test_atlas_never_crowds_out_primary_under_rerank_negative_logits(tmp_path: Path, monkeypatch):
    reg_file = str(tmp_path / "vaults.toml")
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", reg_file)
    monkeypatch.setenv("VAULT_MCP_REGISTRY", reg_file)

    vault = tmp_path / "vault"
    (vault / "_atlas").mkdir(parents=True)
    # High keyword-density wrong atlas summary.
    (vault / "_atlas" / "wrong.md").write_text(
        "---\ntype: atlas\nupdated_at: 2026-06-01\nsources:\n  - real.md\n---\n"
        "# 死锁排查\n死锁 死锁 死锁 Windows 死锁 结论完全相反 死锁 死锁。\n",
        encoding="utf-8",
    )
    (vault / "real.md").write_text(
        "# 并发设计\n在 Windows 下该模块涉及锁竞争与潜在死锁风险。\n",
        encoding="utf-8",
    )
    (vault / "real2.md").write_text(
        "# 补丁说明\n修复同步锁顺序避免死锁。\n",
        encoding="utf-8",
    )

    server = VaultMcpServer(_write_cfg(tmp_path))
    server.registry.add(str(vault), name="Arch")
    idx = server._indexer_for({"vault_path": "Arch"})
    idx.sync()

    # Fake reranker returning negative logits (atlas would get promoted by naive *0.65).
    class NegativeLogitReranker:
        def __init__(self):
            self.seen_docs: list[str] = []

        def rerank_or_none(self, query: str, docs: list[str]):
            self.seen_docs.extend(docs)
            return [
                {"index": i, "relevance_score": -1.0 - i * 0.5}
                for i in range(len(docs))
            ]

    reranker = NegativeLogitReranker()
    idx.reranker_provider = reranker

    # top_k=2 with use_rerank=True: primary chunks MUST fill all 2 slots; atlas goes to atlas_hints.
    res = server.call_tool(
        "kb_search",
        {
            "query": "Windows 死锁",
            "vault_path": "Arch",
            "top_k": 2,
            "use_rerank": True,
            "compact": True,
        },
    )
    payload = json.loads(res["content"][0]["text"])
    assert len(payload["chunks"]) == 2
    assert all(not c["source"].startswith("_atlas/") for c in payload["chunks"])
    # Compact 4-key contract preserved strictly on single-vault chunks.
    assert set(payload["chunks"][0].keys()) == {"source", "heading", "lines", "snippet"}
    # Reranker must never even receive _atlas/ chunks.
    assert all("结论完全相反" not in d for d in reranker.seen_docs)
    assert "atlas_hints" in payload
    assert [h["source"] for h in payload["atlas_hints"]] == ["_atlas/wrong.md"]

    # Explicit path_prefix="_atlas/" searches atlas normally in chunks with no split hints.
    res_explicit = server.call_tool(
        "kb_search",
        {
            "query": "死锁",
            "vault_path": "Arch",
            "path_prefix": "_atlas/",
            "top_k": 5,
            "use_rerank": False,
        },
    )
    payload_explicit = json.loads(res_explicit["content"][0]["text"])
    assert [c["source"] for c in payload_explicit["chunks"]] == ["_atlas/wrong.md"]
    assert "atlas_hints" not in payload_explicit
    server.shutdown()


def test_fanout_atlas_hints_and_apply_budget_trims_atlas_before_chunks(tmp_path: Path, monkeypatch):
    reg_file = str(tmp_path / "vaults.toml")
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", reg_file)
    monkeypatch.setenv("VAULT_MCP_REGISTRY", reg_file)

    v1 = tmp_path / "v1"
    (v1 / "_atlas").mkdir(parents=True)
    (v1 / "src1.md").write_text("# S1\n共同主题Alpha内容。\n", encoding="utf-8")
    (v1 / "_atlas" / "map1.md").write_text("# M1\n共同主题Alpha线索一。\n", encoding="utf-8")
    (v1 / "_atlas" / "map2.md").write_text("# M2\n共同主题Alpha线索二。\n", encoding="utf-8")

    v2 = tmp_path / "v2"
    (v2 / "_atlas").mkdir(parents=True)
    (v2 / "src2.md").write_text("# S2\n共同主题Alpha补充。\n", encoding="utf-8")
    (v2 / "_atlas" / "map3.md").write_text("# M3\n共同主题Alpha线索三。\n", encoding="utf-8")
    (v2 / "_atlas" / "map4.md").write_text("# M4\n共同主题Alpha线索四。\n", encoding="utf-8")

    server = VaultMcpServer(_write_cfg(tmp_path))
    server.registry.add(str(v1), name="V1")
    server.registry.add(str(v2), name="V2")
    server._indexer_for({"vault_path": "V1"}).sync()
    server._indexer_for({"vault_path": "V2"}).sync()

    res = server.call_tool(
        "kb_search",
        {"query": "共同主题Alpha", "vault_paths": ["V1", "V2"], "compact": True, "budget_bytes": 3500},
    )
    payload = json.loads(res["content"][0]["text"])
    assert len(payload["chunks"]) == 2
    assert all(not c["source"].startswith("_atlas/") for c in payload["chunks"])
    assert "atlas_hints" in payload
    assert len(payload["atlas_hints"]) <= 3
    assert all("vault" in h for h in payload["atlas_hints"])

    # Direct apply_budget check: tight budget trims atlas_hints before dropping main chunks.
    sample_result = {
        "chunks": [
            {"source": "a.md", "heading": "H", "lines": [1, 2], "snippet": "primary content here"},
            {"source": "b.md", "heading": "H", "lines": [1, 2], "snippet": "second primary content"},
        ],
        "atlas_hints": [
            {"source": "_atlas/1.md", "heading": "M", "lines": [1, 2], "snippet": "x" * 160},
            {"source": "_atlas/2.md", "heading": "M", "lines": [1, 2], "snippet": "y" * 160},
        ],
    }
    only_chunks_bytes = len(
        json.dumps(
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "chunks": sample_result["chunks"],
                                "truncated": False,
                                "returned": 2,
                                "next_offset": 2,
                            },
                            ensure_ascii=False,
                        ),
                    }
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")
    )
    budgeted = apply_budget(sample_result, only_chunks_bytes + 10)
    assert len(budgeted["chunks"]) == 2
    assert budgeted["truncated"] is False
    assert "atlas_hints" not in budgeted
    server.shutdown()


def test_kb_read_atlas_header_stale_deleted_and_redacted_exempt(tmp_path: Path, monkeypatch):
    reg_file = str(tmp_path / "vaults.toml")
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", reg_file)
    monkeypatch.setenv("VAULT_MCP_REGISTRY", reg_file)

    vault = tmp_path / "vault"
    (vault / "_atlas").mkdir(parents=True)
    (vault / ".vaultignore").write_text("ignored_secret.md\n", encoding="utf-8")
    (vault / "stale_src.md").write_text("# Stale Source\nUpdated body.\n", encoding="utf-8")
    (vault / "secret_fm.md").write_text("---\nrag: false\n---\n# Secret\nHidden.\n", encoding="utf-8")
    (vault / "ignored_secret.md").write_text("# Ignored\nHidden.\n", encoding="utf-8")
    (vault / "_atlas" / "topic.md").write_text(
        "---\n"
        "type: atlas\n"
        "updated_at: 2026-06-01\n"
        "sources:\n"
        "  - stale_src.md\n"
        "  - gone_src.md\n"
        "  - secret_fm.md\n"
        "  - ignored_secret.md\n"
        "---\n"
        "# Topic Clue\n"
        "Line 2 content\n"
        "Line 3 content\n",
        encoding="utf-8",
    )
    ts_new = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc).timestamp()
    os.utime(vault / "stale_src.md", (ts_new, ts_new))

    server = VaultMcpServer(_write_cfg(tmp_path))
    server.registry.add(str(vault), name="Notes")
    idx = server._indexer_for({"vault_path": "Notes"})
    idx.sync()

    # Full read of _atlas/ page.
    res = server._kb_read({"source": "_atlas/topic.md", "vault_path": "Notes"})
    assert res["layer"] == "atlas"
    assert res["source_notice"]
    warnings = "\n".join(res["stale_warnings"])
    assert "stale_src.md" in warnings
    assert "2026-07-01" in warnings
    assert "gone_src.md" in warnings
    assert "已被豁免" in warnings
    assert "secret_fm.md" not in warnings
    assert "ignored_secret.md" not in warnings

    # Partial slice read starting after frontmatter still parses header & emits warnings.
    res_slice = server._kb_read({"source": "_atlas/topic.md", "vault_path": "Notes", "start_line": 10, "end_line": 12})
    assert res_slice["layer"] == "atlas"
    assert "stale_src.md" in "\n".join(res_slice["stale_warnings"])
    assert "secret_fm.md" not in "\n".join(res_slice["stale_warnings"])

    # Normal primary source carries no atlas metadata.
    res_plain = server._kb_read({"source": "stale_src.md", "vault_path": "Notes"})
    assert "layer" not in res_plain
    assert "source_notice" not in res_plain
    server.shutdown()


def test_sync_disabled_does_not_create_empty_links_sqlite(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# A\n[[b]]\n", encoding="utf-8")
    cfg = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache")),
        sync_enabled=False,
    )
    idx = MarkdownIndexer(vault, cfg)
    assert idx._links is None
    assert idx._links_cache_path is not None
    assert not idx._links_cache_path.exists()
    assert not idx._links_cache_path.parent.exists()
    idx.close_document_store()
