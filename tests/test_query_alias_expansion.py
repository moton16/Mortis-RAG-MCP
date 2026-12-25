from __future__ import annotations

import json
from pathlib import Path

from mortis_rag_mcp._indexer.aliases import AliasResolver, parse_glossary_text
from mortis_rag_mcp._indexer.search import fts_query, query_tokens
from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig, NavigationConfig
from mortis_rag_mcp.indexer import MarkdownIndexer
from mortis_rag_mcp.server import VaultMcpServer


def _make_indexer(tmp_path: Path, docs: dict[str, str], **nav_kwargs) -> MarkdownIndexer:
    vault = tmp_path / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    for name, body in docs.items():
        (vault / name).write_text(body, encoding="utf-8")
    cfg = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache")),
        navigation=NavigationConfig(**nav_kwargs),
    )
    idx = MarkdownIndexer(vault, cfg)
    idx.sync()
    return idx


def test_parse_glossary_guards_and_stopwords():
    text = """---
title: Glossary
---
- D触发器: [D-FF, 维持阻塞触发器]
- OS: 操作系统, OperatingSystem
- a: b, 123, 的
```
FakeTerm: [ShouldSkip]
```
这是一句普通说明文字：不应被当成别名词条。
"""
    groups = parse_glossary_text(text)
    assert ["D触发器", "D-FF", "维持阻塞触发器"] in groups
    assert ["OS", "操作系统", "OperatingSystem"] in groups
    assert all("ShouldSkip" not in g for g in groups)
    assert all("123" not in g for g in groups)
    assert all("的" not in g for g in groups)


def test_cross_file_alias_expansion_route_c_and_route_a(tmp_path: Path):
    idx = _make_indexer(
        tmp_path,
        {
            "林清月.md": "---\naliases: [清月, 潇湘剑主]\n---\n# 林清月\n角色档案。\n",
            "chapter10.md": "# 第十章\n林清月在竹林现身。\n",
            "chapter20.md": "# 第二十章\n维持阻塞触发器用于时序电路。\n",
            "_glossary.md": "D触发器: [D-FF, 维持阻塞触发器]\n",
            "os_doc.md": "# OS\n操作系统内核调度。iOS and cost are unrelated.\n",
        },
    )
    # 2-char CJK alias hits chapter10.md via Route C even though trigram FTS skips <3 chars.
    assert fts_query("清月") is None
    assert fts_query("清月", extra_terms=["林清月"]) == '"林清月"'
    assert query_tokens("明日方舟") == ["明日", "日方", "方舟"]
    assert fts_query("半导体物理") == '("半导体" OR "导体物" OR "体物理")'

    exp_2 = idx.expand_query_aliases("清月")
    assert "清月" in exp_2 and "林清月" in exp_2["清月"]
    hits_2 = idx.search("清月", top_k=5)
    assert "chapter10.md" in [c.source for c in hits_2]

    # >=3-char alias from _glossary.md works in FTS + Route C.
    hits_d = idx.search("D触发器", top_k=5)
    assert "chapter20.md" in [c.source for c in hits_d]

    # Word-boundary guard: 'OS' must not trigger inside 'iOS' or 'cost'.
    idx2 = _make_indexer(
        tmp_path / "wb",
        {
            "_glossary.md": "OS: [操作系统]\n",
            "notes.md": "# Mobile\niOS has low cost.\n",
        },
    )
    assert idx2.expand_query_aliases("iOS cost") == {}
    assert "OS" in idx2.expand_query_aliases("OS kernel")
    idx.close_document_store()
    idx2.close_document_store()


def test_alias_privacy_and_cjk_coverage_gate_preserved(tmp_path: Path):
    idx = _make_indexer(
        tmp_path,
        {
            "secret.md": "---\nrag: false\naliases: [秘密代号, 绝密代称]\n---\n# Secret\nhidden\n",
            "noise.md": "# 日常\n让我们明日再见\n",
            "other.md": "# Other\n秘密代号 appears nowhere relevant.\n",
            "ignored_glossary.md": "测试词: [展开词甲]\n",
        },
        glossary_filename="ignored_glossary.md",
    )
    (idx.vault_path / ".vaultignore").write_text("ignored_glossary.md\n", encoding="utf-8")
    idx.invalidate_navigation_derived()
    idx.sync()

    assert idx.expand_query_aliases("秘密代号") == {}
    assert idx.expand_query_aliases("测试词") == {}
    # Issue #21 coverage gate stays intact.
    assert idx.search("明日方舟", top_k=5) == []
    idx.close_document_store()


def test_server_expanded_aliases_compact_and_budget_safety(tmp_path: Path, monkeypatch):
    reg_file = str(tmp_path / "vaults.toml")
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", reg_file)
    monkeypatch.setenv("VAULT_MCP_REGISTRY", reg_file)

    vault = tmp_path / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "_glossary.md").write_text(
        "D触发器: [D-FF, 维持阻塞触发器, 边沿D触发器, 锁存器等价]\n",
        encoding="utf-8",
    )
    (vault / "note.md").write_text(
        "# 时序电路\n这里详细讨论维持阻塞触发器与时钟沿触发。\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "app.toml"
    cfg_path.write_text(
        f'[cache]\nenabled = true\ndir = "{(tmp_path / "cache").as_posix()}"\n',
        encoding="utf-8",
    )
    server = VaultMcpServer(cfg_path)
    server.registry.add(str(vault), name="Circuits")
    idx = server._indexer_for({"vault_path": "Circuits"})
    idx.sync()

    # Compact keeps exact 4 keys; expanded_aliases is top-level only when non-empty.
    res = server.call_tool(
        "kb_search",
        {"query": "D触发器", "vault_path": "Circuits", "compact": True, "budget_bytes": 3500},
    )
    payload = json.loads(res["content"][0]["text"])
    assert "expanded_aliases" in payload
    assert payload["chunks"]
    assert set(payload["chunks"][0].keys()) == {"source", "heading", "lines", "snippet"}
    assert len(res["content"][0]["text"].encode("utf-8")) <= 3500

    # Non-matching query omits expanded_aliases.
    res_plain = server.call_tool(
        "kb_search",
        {"query": "时钟沿", "vault_path": "Circuits", "compact": True},
    )
    payload_plain = json.loads(res_plain["content"][0]["text"])
    assert "expanded_aliases" not in payload_plain

    # Very tight budget must not overflow because of expanded_aliases.
    res_tight = server.call_tool(
        "kb_search",
        {"query": "D触发器", "vault_path": "Circuits", "compact": True, "budget_bytes": 500},
    )
    assert len(json.dumps(res_tight, ensure_ascii=False).encode("utf-8")) <= 500

    # Fan-out merges expanded_aliases across vaults without breaking budget or compact 4-key contract.
    vault2 = tmp_path / "vault2"
    vault2.mkdir()
    (vault2 / "extra.md").write_text("# 电路补充\nD-FF 边沿触发说明。\n", encoding="utf-8")
    server.registry.add(str(vault2), name="Circuits2")
    idx2 = server._indexer_for({"vault_path": "Circuits2"})
    idx2.sync()
    res_fan = server.call_tool(
        "kb_search",
        {"query": "D触发器", "vault_paths": ["Circuits", "Circuits2"], "compact": True, "budget_bytes": 3500},
    )
    payload_fan = json.loads(res_fan["content"][0]["text"])
    assert "expanded_aliases" in payload_fan
    assert len(res_fan["content"][0]["text"].encode("utf-8")) <= 3500
    assert set(payload_fan["chunks"][0].keys()) == {"source", "heading", "lines", "snippet", "vault"}
    server.shutdown()
