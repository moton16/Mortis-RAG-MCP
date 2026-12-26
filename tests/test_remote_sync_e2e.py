from __future__ import annotations

from array import array
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from urllib.parse import quote, unquote, urlsplit

import pytest

from mortis_rag_mcp._indexer import remote_sync
from mortis_rag_mcp._indexer.models import Chunk
from mortis_rag_mcp._indexer.sync_codec import write_vector_parts
from mortis_rag_mcp.config import (
    AppConfig,
    CacheConfig,
    ChunkingConfig,
    EmbeddingConfig,
    SyncConfig,
    VectorConfig,
    load_config,
)
from mortis_rag_mcp.doctor import check_sync
from mortis_rag_mcp.indexer import MarkdownIndexer
from mortis_rag_mcp.registry import VaultRegistry
from mortis_rag_mcp.server import VaultMcpServer, _tool_definitions, main as server_main
from mortis_rag_mcp.webdav import WebDavClient, WebDavError


def _start_webdav_server():
    state = {
        "dirs": {"/dav"},
        "files": {},  # path -> (bytes, etag)
        "requests": [],
        "fail_once": {},  # (method, path_suffix) -> status
        "corrupt_get": set(),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _path(self) -> str:
            return unquote(urlsplit(self.path).path, encoding="utf-8")

        def _check_injected(self) -> bool:
            p = self._path()
            for (method, suffix), status in list(state["fail_once"].items()):
                if self.command == method and p.endswith(suffix):
                    del state["fail_once"][(method, suffix)]
                    self.send_response(status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return True
            return False

        def _record(self) -> None:
            state["requests"].append({"method": self.command, "path": self._path()})

        def do_HEAD(self):
            self._record()
            if self._check_injected():
                return
            p = self._path().rstrip("/")
            if p in state["dirs"]:
                self.send_response(200)
                self.send_header("Content-Type", "httpd/unix-directory")
                self.end_headers()
                return
            if p in state["files"]:
                body, etag = state["files"][p]
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                if etag:
                    self.send_header("ETag", etag)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            self._record()
            if self._check_injected():
                return
            p = self._path()
            if p not in state["files"]:
                self.send_response(404)
                self.end_headers()
                return
            body, etag = state["files"][p]
            if any(s in p for s in state["corrupt_get"]):
                body = b"CORRUPTED" + body[9:]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b""
            self._record()
            if self._check_injected():
                return
            p = self._path()
            if_match = self.headers.get("If-Match")
            existing = state["files"].get(p)
            if if_match and (existing is None or existing[1] != if_match):
                self.send_response(412)
                self.end_headers()
                return
            etag = f'"{hashlib.sha256(body).hexdigest()[:12]}"'
            state["files"][p] = (body, etag)
            self.send_response(201 if existing is None else 204)
            self.send_header("ETag", etag)
            self.end_headers()

        def do_DELETE(self):
            self._record()
            if self._check_injected():
                return
            p = self._path().rstrip("/")
            if p in state["files"]:
                del state["files"][p]
                self.send_response(204)
            elif p in state["dirs"]:
                state["dirs"].discard(p)
                self.send_response(204)
            else:
                self.send_response(404)
            self.end_headers()

        def do_MKCOL(self):
            self._record()
            if self._check_injected():
                return
            p = self._path().rstrip("/")
            if p in state["dirs"]:
                self.send_response(405)
                self.end_headers()
                return
            parent = p.rsplit("/", 1)[0]
            if parent and parent not in state["dirs"]:
                self.send_response(409)
                self.end_headers()
                return
            state["dirs"].add(p)
            self.send_response(201)
            self.end_headers()

        def do_PROPFIND(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            self._record()
            if self._check_injected():
                return
            p = self._path().rstrip("/")
            depth = self.headers.get("Depth", "1")
            if p and p not in state["dirs"]:
                self.send_response(404)
                self.end_headers()
                return
            items = [
                f'<D:response><D:href>{quote(p + "/", safe="/")}</D:href>'
                "<D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop>"
                "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
            ]
            if depth == "1":
                prefix = p + "/"
                for d in sorted(state["dirs"]):
                    if d.startswith(prefix) and "/" not in d[len(prefix) :]:
                        name = d[len(prefix) :]
                        items.append(
                            f'<D:response><D:href>{quote(d + "/", safe="/")}</D:href>'
                            f"<D:propstat><D:prop><D:displayname>{name}</D:displayname>"
                            "<D:resourcetype><D:collection/></D:resourcetype></D:prop>"
                            "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                        )
                for f, (body, etag) in sorted(state["files"].items()):
                    if f.startswith(prefix) and "/" not in f[len(prefix) :]:
                        name = f[len(prefix) :]
                        items.append(
                            f'<D:response><D:href>{quote(f, safe="/")}</D:href>'
                            f"<D:propstat><D:prop><D:displayname>{name}</D:displayname>"
                            f"<D:getcontentlength>{len(body)}</D:getcontentlength>"
                            f"<D:getetag>{etag}</D:getetag><D:resourcetype/></D:prop>"
                            "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                        )
            xml = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:multistatus xmlns:D="DAV:">' + "".join(items) + "</D:multistatus>"
            ).encode("utf-8")
            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(xml)))
            self.end_headers()
            self.wfile.write(xml)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    host, port = srv.server_address
    return srv, f"http://{host}:{port}/dav", state


def _make_cfg(
    cache_dir: Path,
    *,
    role: str,
    webdav_url: str,
    endpoint: str,
    model: str = "custom-embed",
    dim: int = 4,
    backend: str = "memory",
    chunk_size: int = 1200,
    part_size_mb: int = 16,
    auto_pull: bool = True,
) -> AppConfig:
    return AppConfig(
        embedding=EmbeddingConfig(
            mode="external",
            model=model,
            endpoint=endpoint,
            api_key="",
            dimension=dim,
            send_dimensions=False,
        ),
        vector=VectorConfig(backend=backend),
        cache=CacheConfig(dir=str(cache_dir), enabled=True, placement="home", namespace="default"),
        chunking=ChunkingConfig(mode="legacy_chars", legacy_explicit=True, mode_explicit=True),
        chunk_size=chunk_size,
        chunk_overlap=0,
        sync=SyncConfig(
            enabled=True,
            role=role,
            webdav_url=webdav_url,
            allow_insecure_http=True,
            base_dir="/sync-root",
            part_size_mb=part_size_mb,
            auto_pull_on_start=auto_pull,
            max_retries=0,
        ),
    )


class _FakeEmbedProvider:
    is_local_free = True

    def __init__(self, dim: int = 4) -> None:
        self.dim = dim
        self.calls: list[list[str]] = []

    def embed(self, texts, *, request_context=None):
        batch = list(texts)
        self.calls.append(batch)
        out = []
        for t in batch:
            h = hashlib.sha256(t.encode("utf-8")).digest()
            vals = [(h[i % len(h)] / 127.5) - 1.0 for i in range(self.dim)]
            norm = sum(v * v for v in vals) ** 0.5 or 1.0
            out.append([v / norm for v in vals])
        return out


def _attach_fake_embed(indexer: MarkdownIndexer, provider: _FakeEmbedProvider) -> None:
    indexer.embedding_provider = provider


def test_sync_e2e_base_delta_different_endpoints_and_nav_invalidation(tmp_path):
    srv, dav_url, state = _start_webdav_server()
    try:
        pub_vault = tmp_path / "pub_vault"
        con_vault = tmp_path / "con_vault"
        pub_vault.mkdir()
        con_vault.mkdir()

        (pub_vault / "alpha.md").write_text(
            "---\naliases:\n  - 阿尔法\n---\n# Alpha\nSee [[beta]] for details.\n",
            encoding="utf-8",
        )
        (pub_vault / "beta.md").write_text("# Beta\nUnique beta payload.\n", encoding="utf-8")
        # Copy notes to consumer (different vault root path, different embedding endpoint).
        (con_vault / "alpha.md").write_text((pub_vault / "alpha.md").read_text(encoding="utf-8"), encoding="utf-8")
        (con_vault / "beta.md").write_text((pub_vault / "beta.md").read_text(encoding="utf-8"), encoding="utf-8")

        pub_cfg = _make_cfg(
            tmp_path / "pub_cache",
            role="publisher",
            webdav_url=dav_url,
            endpoint="http://127.0.0.1:8000/v1/embeddings",
        )
        con_cfg = _make_cfg(
            tmp_path / "con_cache",
            role="consumer",
            webdav_url=dav_url,
            endpoint="https://cloud.example.test/v1/embeddings",
        )

        pub = MarkdownIndexer(pub_vault, pub_cfg)
        pub_prov = _FakeEmbedProvider(4)
        _attach_fake_embed(pub, pub_prov)
        pub.sync()
        assert len(pub_prov.calls) > 0

        # Add a synthetic virtual doc chunk on publisher to verify virtual sources are skipped cleanly.
        pub._chunks["papers/v.pdf"] = [
            Chunk(
                "virt-1",
                "virtual parsed content",
                "papers/v.pdf",
                "v.pdf",
                {"revision_id": "rev-1", "start_line": 1, "end_line": 2, "chunk_index": 0},
                embedding=array("f", [1.0, 0.0, 0.0, 0.0]),
            )
        ]

        push_base = remote_sync.push(pub, remote_id="kb-main")
        assert push_base["pushed"] is True
        assert push_base["mode"] == "base"
        assert push_base["seq"] == 0
        assert push_base["skipped_virtual_sources_count"] == 1

        # Consumer pulls Base with zero embedding calls despite differing endpoint URL!
        con = MarkdownIndexer(con_vault, con_cfg)
        con_prov = _FakeEmbedProvider(4)
        _attach_fake_embed(con, con_prov)
        pull_base = remote_sync.pull(con, remote_id="kb-main")
        assert pull_base["pulled"] is True
        assert pull_base["mode"] == "base"
        assert "alpha.md" in con._chunks and "papers/v.pdf" not in con._chunks
        assert con_prov.calls == []
        # Populate aliases/links, then verify pull invalidates them cleanly.
        assert "alpha" in con.expand_query_aliases("阿尔法") or "阿尔法" in str(con.expand_query_aliases("alpha"))
        assert con._links is not None and con._links_needs_backfill is True
        con.sync()
        assert con_prov.calls == []  # consumer sync MUST skip embedding even with local_free=True!
        assert con._links.count() >= 1

        # Publisher modifies alpha.md, adds gamma.md, deletes beta.md -> Delta push.
        (pub_vault / "alpha.md").write_text("# Alpha Updated\nNew alias check.\n", encoding="utf-8")
        (pub_vault / "gamma.md").write_text("# Gamma\nGamma note.\n", encoding="utf-8")
        (pub_vault / "beta.md").unlink()
        pub._chunks.pop("papers/v.pdf", None)
        pub.sync()
        push_delta = remote_sync.push(pub, remote_id="kb-main")
        assert push_delta["pushed"] is True
        assert push_delta["mode"] == "delta"
        assert push_delta["seq"] == 1
        assert push_delta["deleted_sources"] == 1

        # Consumer pulls Delta only.
        state["requests"].clear()
        pull_delta = remote_sync.pull(con, remote_id="kb-main")
        assert pull_delta["pulled"] is True
        assert pull_delta["mode"] == "delta"
        assert pull_delta["seq"] == 1
        assert "gamma.md" in con._chunks and "beta.md" not in con._chunks
        assert con._links_needs_backfill is True
        assert con._links.count() == 0  # cleared for backfill after pull
        # Confirm base_chunks.bin was NOT re-downloaded during delta pull.
        get_paths = [r["path"] for r in state["requests"] if r["method"] == "GET"]
        assert not any("base_chunks.bin" in p for p in get_paths)
        assert con_prov.calls == []

        # Up-to-date pull is a lightweight head.json check.
        pull_noop = remote_sync.pull(con, remote_id="kb-main")
        assert pull_noop["pulled"] is False and pull_noop["up_to_date"] is True

        # No-change push returns no_changes.
        push_noop = remote_sync.push(pub, remote_id="kb-main")
        assert push_noop["pushed"] is False and push_noop["no_changes"] is True

        # Compact dry-run makes zero PUT requests; --apply creates new epoch and keeps previous_epoch.
        state["requests"].clear()
        dry = remote_sync.compact(pub, apply=False, remote_id="kb-main")
        assert dry["dry_run"] is True and dry["applied"] is False
        assert not any(r["method"] == "PUT" for r in state["requests"])

        old_epoch = push_base["epoch_id"]
        comp = remote_sync.compact(pub, apply=True, remote_id="kb-main", grace_seconds=0.0)
        assert comp["applied"] is True
        assert comp["previous_epoch_id"] == old_epoch
        # 1-generation grace keeps previous_epoch intact on first compact.
        assert comp["deleted_epochs"] == []
        # Second compact after grace_seconds=0 deletes old_epoch AFTER head switch.
        comp2 = remote_sync.compact(pub, apply=True, remote_id="kb-main", grace_seconds=0.0)
        assert old_epoch in comp2["deleted_epochs"]

        pub.close_document_store()
        con.close_document_store()
    finally:
        srv.shutdown()


def test_sync_multipart_resume_after_mid_base_failure(tmp_path, monkeypatch):
    srv, dav_url, state = _start_webdav_server()
    try:
        pub_vault = tmp_path / "pub"
        pub_vault.mkdir()
        for i in range(6):
            (pub_vault / f"n{i}.md").write_text(f"# Note {i}\nBody content {i}\n" * 5, encoding="utf-8")

        pub_cfg = _make_cfg(
            tmp_path / "pub_cache",
            role="publisher",
            webdav_url=dav_url,
            endpoint="http://127.0.0.1:8000/v1/embeddings",
            dim=16,
        )
        # Force small part size via monkeypatch to test real multi-part split & resume.
        orig_write = write_vector_parts

        def _small_parts(*args, **kwargs):
            kwargs["part_size_bytes"] = 80
            return orig_write(*args, **kwargs)

        monkeypatch.setattr(remote_sync, "write_vector_parts", _small_parts)

        pub = MarkdownIndexer(pub_vault, pub_cfg)
        _attach_fake_embed(pub, _FakeEmbedProvider(16))
        pub.sync()

        # Fail part001 once mid-upload.
        state["fail_once"][("PUT", "base_vectors.f16.part001.bin")] = 503
        with pytest.raises(WebDavError):
            remote_sync.push(pub, remote_id="multi-kb")
        # head.json must NOT have been published on failure.
        assert not any(p.endswith("/head.json") for p in state["files"])

        state["requests"].clear()
        res = remote_sync.push(pub, remote_id="multi-kb")
        assert res["pushed"] is True and res["parts"] > 2
        put_paths = [r["path"] for r in state["requests"] if r["method"] == "PUT"]
        # part000 was already uploaded and verified — MUST NOT be re-uploaded on retry!
        assert not any("part000" in p for p in put_paths)
        assert not any("base_chunks.bin" in p for p in put_paths)
        assert any("part001" in p for p in put_paths)
        pub.close_document_store()
    finally:
        srv.shutdown()


def test_sync_sqlite_vec_consumer_pull(tmp_path):
    pytest.importorskip("sqlite_vec")
    srv, dav_url, _state = _start_webdav_server()
    try:
        pub_vault = tmp_path / "pub"
        con_vault = tmp_path / "con"
        pub_vault.mkdir()
        con_vault.mkdir()
        (pub_vault / "a.md").write_text("# A\nVector disk test.\n", encoding="utf-8")
        (con_vault / "a.md").write_text("# A\nVector disk test.\n", encoding="utf-8")

        pub = MarkdownIndexer(
            pub_vault,
            _make_cfg(
                tmp_path / "pub_cache",
                role="publisher",
                webdav_url=dav_url,
                endpoint="http://127.0.0.1:8000/v1/embeddings",
                backend="sqlite_vec",
            ),
        )
        _attach_fake_embed(pub, _FakeEmbedProvider(4))
        pub.sync()
        remote_sync.push(pub, remote_id="vec-kb")

        con = MarkdownIndexer(
            con_vault,
            _make_cfg(
                tmp_path / "con_cache",
                role="consumer",
                webdav_url=dav_url,
                endpoint="https://cloud.example/v1/embeddings",
                backend="sqlite_vec",
            ),
        )
        con_prov = _FakeEmbedProvider(4)
        _attach_fake_embed(con, con_prov)
        res = remote_sync.pull(con, remote_id="vec-kb")
        assert res["pulled"] is True
        assert con._vectors_on_disk is True
        assert len(con._vector_backend.list_ids()) == 1
        assert con_prov.calls == []
        pub.close_document_store()
        con.close_document_store()
    finally:
        srv.shutdown()


def test_sync_config_drift_divergence_rollback_and_dirty_protection(tmp_path):
    srv, dav_url, state = _start_webdav_server()
    try:
        v_pub = tmp_path / "pub"
        v_pub2 = tmp_path / "pub2"
        v_con = tmp_path / "con"
        for v in (v_pub, v_pub2, v_con):
            v.mkdir()
            (v / "note.md").write_text("# Note\nOriginal text.\n", encoding="utf-8")

        pub = MarkdownIndexer(
            v_pub,
            _make_cfg(tmp_path / "c_pub", role="publisher", webdav_url=dav_url, endpoint="http://127.0.0.1:8000/e"),
        )
        _attach_fake_embed(pub, _FakeEmbedProvider(4))
        pub.sync()
        remote_sync.push(pub, remote_id="guard-kb")

        # 1) Config drift fail-safe: consumer with different dimension refuses pull with 0 payload GETs.
        con_drift = MarkdownIndexer(
            v_con,
            _make_cfg(
                tmp_path / "c_drift",
                role="consumer",
                webdav_url=dav_url,
                endpoint="https://cloud.example/e",
                dim=8,
            ),
        )
        state["requests"].clear()
        drift_res = remote_sync.pull(con_drift, remote_id="guard-kb")
        assert drift_res["pulled"] is False and drift_res["config_drift"] is True
        get_paths = [r["path"] for r in state["requests"] if r["method"] == "GET"]
        assert len(get_paths) == 1 and get_paths[0].endswith("head.json")
        assert not con_drift._chunks

        # 2) Writer divergence: second publisher without pull is rejected.
        pub2 = MarkdownIndexer(
            v_pub2,
            _make_cfg(tmp_path / "c_pub2", role="publisher", webdav_url=dav_url, endpoint="http://127.0.0.1:8000/e"),
        )
        _attach_fake_embed(pub2, _FakeEmbedProvider(4))
        pub2.sync()
        with pytest.raises(ValueError, match="REMOTE_DIVERGED"):
            remote_sync.push(pub2, remote_id="guard-kb")

        # Pull-reconcile then push with --takeover (active lease from pub).
        remote_sync.pull(pub2, remote_id="guard-kb")
        (v_pub2 / "extra.md").write_text("# Extra\nAdded after pull.\n", encoding="utf-8")
        pub2.sync()
        with pytest.raises(ValueError, match="WRITER_LEASE_ACTIVE"):
            remote_sync.push(pub2, remote_id="guard-kb")
        ok = remote_sync.push(pub2, remote_id="guard-kb", takeover=True)
        assert ok["pushed"] is True and ok["seq"] == 1

        # 3) Corrupt download rollback: consumer keeps previous valid index intact.
        con = MarkdownIndexer(
            v_con,
            _make_cfg(tmp_path / "c_con", role="consumer", webdav_url=dav_url, endpoint="https://cloud.example/e"),
        )
        _attach_fake_embed(con, _FakeEmbedProvider(4))
        assert remote_sync.pull(con, remote_id="guard-kb")["pulled"] is True
        prev_chunks = dict(con._chunks)

        # Publish seq 2, then corrupt its delta on download.
        (v_pub2 / "note.md").write_text("# Note\nRemote v2.\n", encoding="utf-8")
        pub2.sync()
        remote_sync.push(pub2, remote_id="guard-kb")
        state["corrupt_get"].add("delta_000002")
        with pytest.raises(Exception):
            remote_sync.pull(con, remote_id="guard-kb")
        assert set(con._chunks) == set(prev_chunks)
        state["corrupt_get"].clear()

        # 4) Consumer local_dirty_sources protection: local edit not overwritten by divergent remote delta.
        # Keep synced extra.md present locally (normal note-sync topology).
        (v_con / "extra.md").write_text("# Extra\nAdded after pull.\n", encoding="utf-8")
        (v_con / "note.md").write_text("# Note\nLocal consumer edit.\n", encoding="utf-8")
        con.sync()
        dirty_res = remote_sync.pull(con, remote_id="guard-kb")
        assert dirty_res["pulled"] is True
        assert dirty_res["local_conflicts"] >= 1
        assert "Local consumer edit" in con._chunks["note.md"][0].content

        # 5) Check consumer preserves synced extra.md and its vector when endpoint differs.
        assert "extra.md" in con._chunks
        assert con._chunks["extra.md"][0].embedding is not None

        pub.close_document_store()
        pub2.close_document_store()
        con_drift.close_document_store()
        con.close_document_store()
    finally:
        srv.shutdown()


def test_sync_phase_b_rollback_on_cache_failure(tmp_path, monkeypatch):
    srv, dav_url, _state = _start_webdav_server()
    try:
        v_pub = tmp_path / "pub"
        v_con = tmp_path / "con"
        v_pub.mkdir()
        v_con.mkdir()
        (v_pub / "a.md").write_text("# A\nBase v1.\n", encoding="utf-8")
        (v_con / "a.md").write_text("# A\nBase v1.\n", encoding="utf-8")

        pub = MarkdownIndexer(
            v_pub,
            _make_cfg(tmp_path / "c_pub", role="publisher", webdav_url=dav_url, endpoint="http://127.0.0.1:8000/e"),
        )
        _attach_fake_embed(pub, _FakeEmbedProvider(4))
        pub.sync()
        remote_sync.push(pub, remote_id="rb-kb")

        con = MarkdownIndexer(
            v_con,
            _make_cfg(tmp_path / "c_con", role="consumer", webdav_url=dav_url, endpoint="https://cloud.example/e"),
        )
        _attach_fake_embed(con, _FakeEmbedProvider(4))
        assert remote_sync.pull(con, remote_id="rb-kb")["pulled"] is True

        # Push seq 1 with b.md, then inject failure inside Phase B chunks dump.
        (v_pub / "b.md").write_text("# B\nDelta v2.\n", encoding="utf-8")
        pub.sync()
        remote_sync.push(pub, remote_id="rb-kb")

        orig_dump = remote_sync._CacheCodec.dump

        def _boom(*args, **kwargs):
            raise OSError("disk full simulated")

        monkeypatch.setattr(remote_sync._CacheCodec, "dump", _boom)
        with pytest.raises(OSError, match="disk full simulated"):
            remote_sync.pull(con, remote_id="rb-kb")
        # Previous valid base index MUST be restored intact.
        assert set(con._chunks) == {"a.md"}
        assert remote_sync.read_sync_summary(con)["synced_seq"] == 0
        monkeypatch.setattr(remote_sync._CacheCodec, "dump", orig_dump)
        # Retry succeeds cleanly once disk recovers.
        assert remote_sync.pull(con, remote_id="rb-kb")["pulled"] is True
        assert set(con._chunks) == {"a.md", "b.md"}
        pub.close_document_store()
        con.close_document_store()
    finally:
        srv.shutdown()


def test_cli_sync_kb_stats_zero_network_and_doctor_checks(tmp_path, monkeypatch):
    srv, dav_url, state = _start_webdav_server()
    try:
        reg_file = tmp_path / "vaults.toml"
        monkeypatch.setenv("MORTIS_RAG_REGISTRY", str(reg_file))
        monkeypatch.setenv("VAULT_MCP_REGISTRY", str(reg_file))
        monkeypatch.setenv("MORTIS_SYNC_PASS", "env-secret-pw")

        vault = tmp_path / "vault"
        vault.mkdir()
        (vault / "a.md").write_text("# A\nHello sync.\n", encoding="utf-8")
        VaultRegistry().add(vault, name="MyVault")

        cfg_path = tmp_path / "app.toml"
        cfg_path.write_text(
            f"""
[embedding]
mode = "static"
dimension = 8

[cache]
enabled = true
placement = "home"
dir = "{(tmp_path / 'cache').as_posix()}"

[sync]
enabled = true
role = "consumer"
webdav_url = "{dav_url}"
username = "alice"
password = "literal-password-123"
allow_insecure_http = true
base_dir = "/cli-sync"
auto_pull_on_start = false
""",
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        assert cfg.sync.password_plaintext_warning is True
        doc = check_sync(cfg)
        assert doc["ok"] is True and "明文" in doc["detail"]
        assert "literal-password-123" not in doc["detail"]

        # placement="vault" + sync.enabled=True -> doctor reports error.
        cfg_vault_cache = AppConfig(
            cache=CacheConfig(placement="vault", enabled=True),
            sync=SyncConfig(enabled=True, webdav_url=dav_url, allow_insecure_http=True),
        )
        doc_bad = check_sync(cfg_vault_cache)
        assert doc_bad["ok"] is False and "placement=vault" in doc_bad["detail"]

        # CLI bind / status / unbind.
        assert server_main(["--app-config", str(cfg_path), "--sync", "bind", "--vault", str(vault), "--remote-id", "cli-kb", "--quiet"]) == 0
        assert VaultRegistry().get(vault).remote_id == "cli-kb"
        assert server_main(["--app-config", str(cfg_path), "--sync", "status", "--vault", str(vault), "--quiet"]) == 0

        # kb_stats performs ZERO network IO and preserves exact 17 MCP tools.
        assert len(_tool_definitions()) == 17
        state["requests"].clear()
        mcp_srv = VaultMcpServer(cfg_path)
        try:
            stats = mcp_srv._kb_stats({"vault_path": str(vault)})
            assert "sync" in stats
            assert stats["sync"]["bound"] is True
            assert stats["sync"]["remote_id"] == "cli-kb"
            assert "literal-password-123" not in json.dumps(stats["sync"])
            assert state["requests"] == []
        finally:
            mcp_srv.shutdown()

        assert server_main(["--app-config", str(cfg_path), "--sync", "unbind", "--vault", str(vault), "--quiet"]) == 0
        assert VaultRegistry().get(vault).remote_id == ""
    finally:
        srv.shutdown()


def test_upload_resumable_reuploads_on_sha_mismatch_same_size(tmp_path):
    from mortis_rag_mcp._indexer.sync_codec import ArtifactRef

    srv, dav_url, state = _start_webdav_server()
    try:
        client = WebDavClient(dav_url, allow_insecure_http=True, base_dir="/sync-root")
        client.mkcol_all("kb/epochs/ep1")
        local = tmp_path / "part0.bin"
        payload = b"ABCD1234"
        local.write_bytes(payload)
        remote_path = "kb/epochs/ep1/base_vectors.f16.part000.bin"
        client.put_bytes(remote_path, b"WXYZ5678", idempotent=True)  # same length (8), different content!

        new_sha = hashlib.sha256(payload).hexdigest()
        ref = ArtifactRef(path="epochs/ep1/base_vectors.f16.part000.bin", size=len(payload), sha256=new_sha)
        uploaded_parts = {ref.path: "0" * 64}  # stale/mismatched SHA

        state["requests"].clear()
        did_upload = remote_sync._upload_resumable_file(client, remote_path, local, ref, uploaded_parts)
        assert did_upload is True
        assert uploaded_parts[ref.path] == new_sha
        assert any(r["method"] == "PUT" for r in state["requests"])

        # Exact SHA match skips re-upload cleanly.
        state["requests"].clear()
        did_upload_again = remote_sync._upload_resumable_file(client, remote_path, local, ref, uploaded_parts)
        assert did_upload_again is False
        assert not any(r["method"] == "PUT" for r in state["requests"])
    finally:
        srv.shutdown()


def test_pull_zero_base_bytes_without_local_cache_downloads_base(tmp_path):
    srv, dav_url, _state = _start_webdav_server()
    try:
        v_pub = tmp_path / "pub"
        v_con = tmp_path / "con"
        v_pub.mkdir()
        v_con.mkdir()
        (v_pub / "a.md").write_text("# A\nBase file.\n", encoding="utf-8")
        (v_con / "a.md").write_text("# A\nBase file.\n", encoding="utf-8")

        pub = MarkdownIndexer(
            v_pub,
            _make_cfg(tmp_path / "c_pub", role="publisher", webdav_url=dav_url, endpoint="http://127.0.0.1:8000/e"),
        )
        _attach_fake_embed(pub, _FakeEmbedProvider(4))
        pub.sync()
        base_res = remote_sync.push(pub, remote_id="zb-kb")

        (v_pub / "b.md").write_text("# B\nDelta file.\n", encoding="utf-8")
        pub.sync()
        remote_sync.push(pub, remote_id="zb-kb")

        con = MarkdownIndexer(
            v_con,
            _make_cfg(tmp_path / "c_con", role="consumer", webdav_url=dav_url, endpoint="https://cloud.example/e"),
        )
        _attach_fake_embed(con, _FakeEmbedProvider(4))
        # Simulate abnormal state: epoch matches, synced_seq=0, base_bytes=0, local cache empty.
        st = remote_sync.SyncState(
            remote_id="zb-kb",
            epoch_id=base_res["epoch_id"],
            synced_seq=0,
            base_bytes=0,
        )
        st.save(remote_sync.sync_state_path(con))
        assert not con._chunks and not getattr(con, "_chunks_cache_loaded", False)

        res = remote_sync.pull(con, remote_id="zb-kb")
        assert res["pulled"] is True
        assert res["mode"] == "base"
        assert set(con._chunks) == {"a.md", "b.md"}
        pub.close_document_store()
        con.close_document_store()
    finally:
        srv.shutdown()


def test_missing_parent_409_treated_as_absent_while_real_409_raises(tmp_path):
    """Simulate Jianguoyun: GET under a missing base_dir returns HTTP 409 while
    PROPFIND on the missing base_dir itself returns 404. Genuine 409 when all
    parent collections exist must still raise WebDavError(status=409)."""
    state = {
        "dirs": {"/dav"},
        "files": {},
        "force_409_paths": set(),
    }

    def _multistatus_xml(href: str, is_dir: bool) -> bytes:
        rtype = "<D:collection/>" if is_dir else ""
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:multistatus xmlns:D="DAV:">'
            f"<D:response><D:href>{quote(href)}</D:href>"
            "<D:propstat><D:prop>"
            f"<D:resourcetype>{rtype}</D:resourcetype>"
            "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
            "</D:response></D:multistatus>"
        ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _path(self) -> str:
            return unquote(urlsplit(self.path).path, encoding="utf-8")

        def do_PROPFIND(self):
            p = self._path().rstrip("/")
            if p in state["dirs"]:
                body = _multistatus_xml(p + "/", True)
                self.send_response(207)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if p in state["files"]:
                body = _multistatus_xml(p, False)
                self.send_response(207)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_MKCOL(self):
            p = self._path().rstrip("/")
            parent = p.rsplit("/", 1)[0]
            if parent and parent not in state["dirs"]:
                self.send_response(409)
                self.end_headers()
                return
            if p in state["dirs"]:
                self.send_response(405)
                self.end_headers()
                return
            state["dirs"].add(p)
            self.send_response(201)
            self.end_headers()

        def do_GET(self):
            p = self._path()
            if p in state["force_409_paths"]:
                self.send_response(409)
                self.end_headers()
                return
            if p in state["files"]:
                body, etag = state["files"][p]
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", etag)
                self.end_headers()
                self.wfile.write(body)
                return
            parent = p.rsplit("/", 1)[0]
            if parent not in state["dirs"]:
                self.send_response(409)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b""
            p = self._path()
            etag = f'"{hashlib.sha256(body).hexdigest()[:12]}"'
            state["files"][p] = (body, etag)
            self.send_response(201)
            self.send_header("ETag", etag)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    dav_url = f"http://{srv.server_address[0]}:{srv.server_address[1]}/dav/"
    try:
        v_pub = tmp_path / "pub"
        v_pub.mkdir()
        (v_pub / "a.md").write_text("# Hello\nJianguoyun 409 check.\n", encoding="utf-8")
        pub = MarkdownIndexer(
            v_pub,
            _make_cfg(tmp_path / "c_pub", role="publisher", webdav_url=dav_url, endpoint="http://127.0.0.1:8000/e"),
        )
        _attach_fake_embed(pub, _FakeEmbedProvider(4))
        pub.sync()

        # 1. base_dir (/sync-root) does not exist -> GET returns 409, PROPFIND confirms 404.
        st = remote_sync.status(pub, remote_id="jgy-kb", check_remote=True)
        assert st["remote_present"] is False

        # 2. Initial push succeeds and creates remote directories automatically.
        res = remote_sync.push(pub, remote_id="jgy-kb")
        assert res["pushed"] is True
        assert res["mode"] == "base"

        # 3. Genuine 409 when all parent collections exist must still raise.
        state["dirs"].add("/dav/sync-root/conflict-kb")
        state["force_409_paths"].add("/dav/sync-root/conflict-kb/head.json")
        with pytest.raises(WebDavError) as exc_info:
            remote_sync.status(pub, remote_id="conflict-kb", check_remote=True)
        assert exc_info.value.status == 409

        pub.close_document_store()
    finally:
        srv.shutdown()
