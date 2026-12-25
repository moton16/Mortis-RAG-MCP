from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from mortis_rag_mcp._indexer.links import LinksIndex, extract_links, resolve_link_target
from mortis_rag_mcp.config import AppConfig, CacheConfig, EmbeddingConfig, NavigationConfig
from mortis_rag_mcp.indexer import MarkdownIndexer
from mortis_rag_mcp.server import VaultMcpServer


def _make_config(tmp_path: Path, **nav_kwargs) -> AppConfig:
    return AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache")),
        navigation=NavigationConfig(**nav_kwargs),
    )


def test_extract_links_filters_noise_and_keeps_valid_links():
    text = """---
title: Demo
aliases: [Demo]
---
Intro with [[Target]] and [[Target#Sec|Display]] and [rel](sub/other.md#head).
Also [spaced](<dir/my note.md>) and | [[TableNote]] | inside markdown pipe table.
Skip image embeds ![[photo.png]] and ![alt](pic.png).
Skip inline code `[[InlineSkip]]` and ``[skip](bad.md)``.
Skip external [web](https://example.com/a.md) and [mail](mailto:a@b.com) and [self](#local).
Skip HTML comment <!-- [[CommentSkip]] -->.
<!--
[[MultiLineCommentSkip]]
-->
<!-- rag-ignore -->
[[IgnoredBlock]]
<!-- /rag-ignore -->
```markdown
[[FenceBacktick]]
[fence](fence.md)
```
~~~
[[FenceTilde]]
~~~
<table>
<tr><td>[[HtmlTableSkip]]</td></tr>
</table>
"""
    links = extract_links(text, "docs/start.md")
    targets = [(item["link_kind"], item["raw_target"], item["target_anchor"]) for item in links]
    assert ("wikilink", "Target", "") in targets
    assert ("wikilink", "Target", "Sec") in targets
    assert ("wikilink", "TableNote", "") in targets
    assert ("markdown", "sub/other.md", "head") in targets
    assert ("markdown", "dir/my note.md", "") in targets

    raw_set = {t[1] for t in targets}
    for forbidden in (
        "photo.png",
        "pic.png",
        "InlineSkip",
        "bad.md",
        "CommentSkip",
        "MultiLineCommentSkip",
        "IgnoredBlock",
        "FenceBacktick",
        "fence.md",
        "FenceTilde",
        "HtmlTableSkip",
    ):
        assert forbidden not in raw_set


def test_resolve_link_target_ambiguity_hash_and_nfc():
    known = {"a/dup.md", "b/dup.md", "docs/C#教程.md", "notes/caf\u00e9.md"}
    # Ambiguous bare short name must stay unresolved.
    assert resolve_link_target("dup", "x.md", known) == ""
    # Literal '#' in filename resolves cleanly.
    assert resolve_link_target("C", "x.md", known, target_anchor="教程") == "docs/C#教程.md"
    # NFD wikilink resolves to NFC canonical target.
    assert resolve_link_target("caf\u0065\u0301", "x.md", known) == "notes/caf\u00e9.md"
    # Escaping relative Markdown link is rejected.
    assert resolve_link_target("../../etc/passwd.md", "docs/x.md", known, link_kind="markdown") == ""


def test_links_lifecycle_reconcile_warm_backfill_and_rebuild(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "hub.md").write_text("# Hub\nSee [[LaterNote]] and [[Alpha]].\n", encoding="utf-8")
    (vault / "Alpha.md").write_text("# Alpha\nDetails here.\n", encoding="utf-8")
    cfg = _make_config(tmp_path)

    idx = MarkdownIndexer(vault, cfg)
    idx.sync()
    stats = idx.stats()
    assert stats["links_stats"]["total_links"] == 2
    assert stats["links_stats"]["broken_links_count"] == 1
    assert stats["links_stats"]["broken_links_sample"][0]["target"] == "LaterNote"

    # Adding target turns previously broken link live without re-reading hub.md.
    (vault / "LaterNote.md").write_text("# Later\nNow exists.\n", encoding="utf-8")
    idx.sync()
    stats2 = idx.stats()
    assert stats2["links_stats"]["broken_links_count"] == 0
    hints = idx.nav_hints_for_read(source="LaterNote.md")
    assert hints is not None
    assert hints["links"]["total_backlinks"] == 1
    assert hints["links"]["backlinks"][0]["source"] == "hub.md"

    # Warm-cache upgrade: delete links.sqlite, reopen indexer, sync() backfills via Fast-Stat path.
    links_path = idx._links_cache_path
    assert links_path is not None
    idx.close_document_store()
    links_path.unlink()
    reopened = MarkdownIndexer(vault, cfg)
    assert reopened._links_needs_backfill is True
    reopened.sync()
    assert reopened._links_needs_backfill is False
    assert reopened.stats()["links_stats"]["total_links"] == 2

    # Deleting target turns link broken again.
    (vault / "LaterNote.md").unlink()
    reopened.sync()
    assert reopened.stats()["links_stats"]["broken_links_count"] == 1

    # Rebuild recreates links cleanly.
    reopened.rebuild()
    assert reopened.stats()["links_stats"]["total_links"] == 2
    reopened.invalidate_navigation_derived()
    assert reopened._links_needs_backfill is True
    reopened.close_document_store()


def test_links_privacy_filtering_and_solo_isolation(tmp_path: Path, monkeypatch):
    reg_file = str(tmp_path / "vaults.toml")
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", reg_file)
    monkeypatch.setenv("VAULT_MCP_REGISTRY", reg_file)

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".vaultignore").write_text("ignored.md\n", encoding="utf-8")
    (vault / "public.md").write_text("# Public\nSee [[secret_fm]] and [[ignored]] and [[missing_note]].\n", encoding="utf-8")
    (vault / "secret_fm.md").write_text("---\nrag: false\n---\n# Secret\nSee [[public]].\n", encoding="utf-8")
    (vault / "ignored.md").write_text("# Ignored\nSee [[public]] and [[broken_in_ignored]].\n", encoding="utf-8")

    solo_vault = tmp_path / "solo"
    solo_vault.mkdir()
    (solo_vault / "solo_note.md").write_text("# Solo\nSee [[public]].\n", encoding="utf-8")

    cfg_path = tmp_path / "app.toml"
    cfg_path.write_text(
        f'[cache]\nenabled = true\ndir = "{(tmp_path / "cache").as_posix()}"\n',
        encoding="utf-8",
    )
    server = VaultMcpServer(cfg_path)
    server.registry.add(str(vault), name="MainVault")
    server.registry.add(str(solo_vault), name="SoloVault", solo=True)
    main_idx = server._indexer_for({"vault_path": "MainVault"})
    solo_idx = server._indexer_for({"vault_path": "SoloVault"})
    main_idx.sync()
    solo_idx.sync()

    # Neither secret_fm, ignored, nor solo_note may appear in public's nav_hints.
    res = server._kb_read({"source": "public.md", "vault_path": "MainVault"})
    assert "nav_hints" not in res

    # kb_stats broken sample must not include ignored.md's links.
    stats = server._kb_stats({"vault_path": "MainVault"})
    samples = stats["links_stats"]["broken_links_sample"]
    sample_sources = {item["source"] for item in samples}
    assert "ignored.md" not in sample_sources
    assert "secret_fm.md" not in sample_sources
    assert all(item["target"] != "broken_in_ignored" for item in samples)

    # include_nav=false suppresses hints even when links exist.
    (vault / "peer.md").write_text("# Peer\nLink to [[public]].\n", encoding="utf-8")
    main_idx.sync()
    res_with = server._kb_read({"source": "public.md", "vault_path": "MainVault"})
    assert res_with["nav_hints"]["links"]["backlinks"][0]["source"] == "peer.md"
    res_without = server._kb_read({"source": "public.md", "vault_path": "MainVault", "include_nav": False})
    assert "nav_hints" not in res_without
    server.shutdown()


def test_links_nav_max_bytes_and_sync_disabled_and_corruption_recovery(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "target.md").write_text("# Target\nMain body stays intact.\n", encoding="utf-8")
    for i in range(10):
        (vault / f"src_{i}.md").write_text(
            f"# Src {i}\nA somewhat long line of surrounding context mentioning [[target]] for budget trimming.\n",
            encoding="utf-8",
        )

    cfg = _make_config(tmp_path, nav_max_bytes=220)
    idx = MarkdownIndexer(vault, cfg)
    idx.sync()
    hints = idx.nav_hints_for_read(source="target.md")
    if hints is not None:
        assert len(json.dumps(hints, ensure_ascii=False).encode("utf-8")) <= 220

    # Corruption auto-recovery.
    links_path = idx._links_cache_path
    assert links_path is not None
    idx.close_document_store()
    links_path.write_bytes(b"corrupted-not-sqlite")
    recovered = LinksIndex(links_path)
    assert recovered.available is True
    assert recovered.last_error and "recovered" in recovered.last_error.lower()
    recovered.close()

    # sync_enabled=False must NOT trigger backfill or error when links DB is empty.
    links_path.unlink()
    ro_cfg = AppConfig(
        embedding=EmbeddingConfig(mode="static", dimension=8),
        cache=CacheConfig(enabled=True, dir=str(tmp_path / "cache")),
        sync_enabled=False,
    )
    ro_idx = MarkdownIndexer(vault, ro_cfg)
    assert ro_idx._links_needs_backfill is False
    assert ro_idx.nav_hints_for_read(source="target.md") is None
    ro_idx.close_document_store()
