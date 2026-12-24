"""Tests for [index] sync_enabled = false (read-only search against existing disk cache)."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig, load_config
from mortis_rag_mcp.indexer import MarkdownIndexer
from mortis_rag_mcp.server import VaultMcpServer


def test_sync_enabled_config_defaults_and_validation(tmp_path: Path) -> None:
    assert AppConfig().sync_enabled is True
    with pytest.raises(ValueError):
        AppConfig(sync_enabled="yes")  # type: ignore[arg-type]

    cfg_path = tmp_path / "app.toml"
    cfg_path.write_text("[index]\nsync_enabled = false\n", encoding="utf-8")
    assert load_config(cfg_path).sync_enabled is False

    top_cfg = tmp_path / "top.toml"
    top_cfg.write_text("sync_enabled = false\n", encoding="utf-8")
    assert load_config(top_cfg).sync_enabled is False

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('[index]\nsync_enabled = "false"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(bad_cfg)


def test_indexer_no_watch_or_refresh_when_sync_disabled(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Title\nExisting indexed content.\n", encoding="utf-8")

    cache_dir = tmp_path / "cache"
    cfg_build = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(dir=str(cache_dir), enabled=True),
        sync_enabled=True,
    )
    builder = MarkdownIndexer(vault, cfg_build)
    builder.sync()

    cfg_ro = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(dir=str(cache_dir), enabled=True),
        sync_enabled=False,
    )
    indexer = MarkdownIndexer(vault, cfg_ro)
    try:
        assert indexer._chunks_cache_loaded is True
        indexer.start_watching()
        assert indexer._watch_thread is None
        assert indexer._fs_watcher is None
        assert indexer._fs_scheduler_thread is None
        assert indexer.request_refresh(immediate=True) is False
        assert indexer.try_sync_with_guard() is False
        hits = indexer.search("Existing indexed", top_k=5, use_rerank=False)
        assert hits and hits[0].source == "note.md"
    finally:
        indexer.stop_watching()


def test_server_skips_startup_sync_and_searches_existing_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "alpha.md").write_text("# Alpha\nQuantum entanglement notes.\n", encoding="utf-8")

    cache_dir = tmp_path / "cache"
    reg_file = tmp_path / "vaults.toml"
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))

    build_cfg = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(dir=str(cache_dir), enabled=True),
        sync_enabled=True,
    )
    builder = MarkdownIndexer(vault, build_cfg)
    builder.sync()

    # Add a new file after cache was persisted; with sync_enabled=false it must NOT be indexed.
    (vault / "beta.md").write_text("# Beta\nBrand new unindexed file.\n", encoding="utf-8")

    app_toml = tmp_path / "app.toml"
    app_toml.write_text(
        f"""
[embedding]
mode = "static"
dimension = 8

[cache]
enabled = true
dir = {cache_dir.as_posix()!r}

[index]
sync_enabled = false
""".strip()
        + "\n",
        encoding="utf-8",
    )

    from mortis_rag_mcp.registry import VaultRegistry

    VaultRegistry(reg_file).add(str(vault), "MainVault")

    server = VaultMcpServer(config_path=app_toml)
    try:
        time.sleep(0.1)
        # Startup must not eagerly load or sync indexers when sync_enabled = false.
        assert server._indexers == {}

        res = json.loads(
            server.call_tool(
                "kb_search",
                {"query": "Quantum entanglement", "vault_path": "MainVault", "use_rerank": False},
            )["content"][0]["text"]
        )
        assert res["chunks"]
        assert res["chunks"][0]["source"] == "alpha.md"
        assert res.get("indexing_in_progress") is not True

        global_res = json.loads(
            server.call_tool(
                "kb_search",
                {"query": "Quantum entanglement", "use_rerank": False},
            )["content"][0]["text"]
        )
        assert global_res["chunks"]
        assert global_res["chunks"][0]["source"] == "alpha.md"

        res_new = json.loads(
            server.call_tool(
                "kb_search",
                {"query": "Brand new unindexed", "vault_path": "MainVault", "use_rerank": False},
            )["content"][0]["text"]
        )
        assert res_new["chunks"] == []

        stats = json.loads(
            server.call_tool("kb_stats", {"vault_path": "MainVault"})["content"][0]["text"]
        )
        assert stats["index_state"] == "ready"
        assert stats["sync_enabled"] is False
        assert stats.get("indexing_in_progress") is not True
    finally:
        server.shutdown()


def test_sync_disabled_cold_search_and_kb_init_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "cold_vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Cold\nNot yet indexed.\n", encoding="utf-8")

    solo_vault = tmp_path / "solo_vault"
    solo_vault.mkdir()
    (solo_vault / "solo.md").write_text("# Solo\nSolo unindexed.\n", encoding="utf-8")

    cache_dir = tmp_path / "cache"
    reg_file = tmp_path / "vaults.toml"
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))

    app_toml = tmp_path / "app.toml"
    app_toml.write_text(
        f"""
[embedding]
mode = "static"
dimension = 8

[cache]
enabled = true
dir = {cache_dir.as_posix()!r}

[index]
sync_enabled = false
""".strip()
        + "\n",
        encoding="utf-8",
    )

    server = VaultMcpServer(config_path=app_toml)
    try:
        init_res = json.loads(
            server.call_tool("kb_init", {"path": str(vault), "name": "ColdVault"})["content"][0]["text"]
        )
        assert init_res["indexing"] == "disabled (sync_enabled=false)"

        solo_res = json.loads(
            server.call_tool("kb_init_solo", {"path": str(solo_vault), "name": "SoloVault"})["content"][0]["text"]
        )
        assert solo_res["indexing"] == "disabled (sync_enabled=false)"

        time.sleep(0.1)
        search_res = json.loads(
            server.call_tool(
                "kb_search",
                {"query": "Not yet indexed", "vault_path": "ColdVault", "use_rerank": False},
            )["content"][0]["text"]
        )
        assert search_res["status"] == "sync_disabled"
        assert search_res["chunks"] == []
        assert "sync_enabled=false" in search_res["message"]
        assert search_res["status"] != "indexing"

        stats = json.loads(
            server.call_tool("kb_stats", {"vault_path": "ColdVault"})["content"][0]["text"]
        )
        assert stats["sync_enabled"] is False
    finally:
        server.shutdown()


def test_sync_disabled_kb_rebuild_respects_confirm_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "paid_vault"
    vault.mkdir()
    (vault / "doc.md").write_text("# Doc\nHello paid world.\n", encoding="utf-8")

    cache_dir = tmp_path / "cache"
    reg_file = tmp_path / "vaults.toml"
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))

    app_toml = tmp_path / "app.toml"
    app_toml.write_text(
        f"""
[embedding]
mode = "external"
dimension = 8
endpoint = "https://example.invalid/v1/embeddings"
model = "test-model"
api_key = "dummy-not-used"

[cache]
enabled = true
dir = {cache_dir.as_posix()!r}

[index]
sync_enabled = false
""".strip()
        + "\n",
        encoding="utf-8",
    )

    from mortis_rag_mcp.registry import VaultRegistry

    VaultRegistry(reg_file).add(str(vault), "PaidVault")

    server = VaultMcpServer(config_path=app_toml)
    try:
        res = json.loads(
            server.call_tool("kb_rebuild", {"vault_path": "PaidVault"})["content"][0]["text"]
        )
        assert res["rebuild"] == "preview"
        assert res["applied"] is False
        assert res["requires"] == "confirm_cost=true"
    finally:
        server.shutdown()
