from __future__ import annotations

import subprocess
import sys
import threading
import unicodedata
from pathlib import Path

import pytest

from mortis_rag_mcp._fs_utils import (
    FileLockError,
    FileLockTimeoutError,
    exclusive_file_lock,
    is_cross_platform_reserved_segment,
    normalize_source_nfc,
)
from mortis_rag_mcp.config import AppConfig, CacheConfig
from mortis_rag_mcp.doc_store import (
    LockUnavailable,
    SourcePathError,
    _mutation_lock,
    normalize_source_path,
    resolve_storage_layout,
)
from mortis_rag_mcp.server import VaultMcpServer


def test_normalize_source_nfc_equivalences_and_separators():
    nfd = "caf\u0065\u0301/no\u0308te.md"
    nfc = "caf\u00e9/n\u00f6te.md"
    assert nfd != nfc
    out_nfd = normalize_source_nfc(nfd)
    out_nfc = normalize_source_nfc(nfc)
    assert out_nfd == out_nfc == nfc
    assert unicodedata.is_normalized("NFC", out_nfd)
    assert normalize_source_nfc(r"dir\sub\file.txt") == "dir/sub/file.txt"
    # Reserved device name enforcement is intentionally left to platform/protocol helpers.
    assert normalize_source_nfc("docs/aux.pdf") == "docs/aux.pdf"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        None,
        123,
        "a\x00b.md",
        "/abs/a.pdf",
        "\\abs\\a.pdf",
        "C:/x.pdf",
        "c:\\x.pdf",
        "D:rel.md",
        "//server/share/a.pdf",
        "\\\\server\\share\\a.pdf",
        "../a.pdf",
        "a/../b.pdf",
        "./a.md",
        "a/./b.md",
        "a//b.md",
        "a/",
    ],
)
def test_normalize_source_nfc_rejects_invalid_paths(bad):
    with pytest.raises(ValueError):
        normalize_source_nfc(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "segment",
    [
        "CON",
        "con",
        "PRN",
        "AUX",
        "NUL",
        "aux.txt",
        "NUL.tar.gz",
        "COM1",
        "com9",
        "COM1 ",
        "COM1.",
        "LPT1",
        "LPT9 . .md",
        "con. ",
    ],
)
def test_is_cross_platform_reserved_segment_true(segment):
    assert is_cross_platform_reserved_segment(segment) is True


@pytest.mark.parametrize(
    "segment",
    [
        "",
        "   ",
        ".",
        "CON1",
        "COM0",
        "COM10",
        "LPT0",
        "LPT10",
        "auxiliary.md",
        "foo.nul",
        ".nul",
        "normal.txt",
        None,
    ],
)
def test_is_cross_platform_reserved_segment_false(segment):
    assert is_cross_platform_reserved_segment(segment) is False  # type: ignore[arg-type]


def test_exclusive_file_lock_reentrant_and_releases_on_error(tmp_path: Path):
    lock_path = tmp_path / "nested" / "test.lock"
    with exclusive_file_lock(lock_path, timeout=0.5):
        assert lock_path.exists()
        with exclusive_file_lock(lock_path, timeout=0.1):
            pass

    with pytest.raises(RuntimeError, match="boom"):
        with exclusive_file_lock(lock_path, timeout=0.5):
            raise RuntimeError("boom")

    # Lock must be released after exception so re-acquiring succeeds.
    with exclusive_file_lock(lock_path, timeout=0.5):
        pass


def test_exclusive_file_lock_thread_contention_timeout(tmp_path: Path):
    lock_path = tmp_path / "contention.lock"
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with exclusive_file_lock(lock_path, timeout=0.15, poll_interval=0.02):
                pass
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    with exclusive_file_lock(lock_path, timeout=0.5):
        t = threading.Thread(target=worker)
        t.start()
        t.join(5.0)

    assert len(errors) == 1
    assert isinstance(errors[0], FileLockTimeoutError)
    assert isinstance(errors[0], TimeoutError)
    assert isinstance(errors[0], FileLockError)


def test_exclusive_file_lock_cross_process_contention(tmp_path: Path):
    lock_path = tmp_path / "xproc.lock"
    child_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from mortis_rag_mcp._fs_utils import exclusive_file_lock\n"
        "p = Path(sys.argv[1])\n"
        "with exclusive_file_lock(p, timeout=2.0, poll_interval=0.02):\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        stderr_out = proc.stderr.read() if (line != "LOCKED" and proc.stderr is not None) else ""
        assert line == "LOCKED", f"child failed to lock: stdout={line!r} stderr={stderr_out!r}"
        with pytest.raises(FileLockTimeoutError):
            with exclusive_file_lock(lock_path, timeout=0.15, poll_interval=0.02):
                pass
    finally:
        if proc.stdin is not None:
            try:
                proc.stdin.write("\n")
                proc.stdin.flush()
            except OSError:
                pass
            proc.stdin.close()
        proc.wait(timeout=5.0)
    assert proc.returncode == 0


def test_exclusive_file_lock_unwritable_path_fails_closed(tmp_path: Path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    lock_path = blocker / "cannot.lock"
    with pytest.raises(FileLockError):
        with exclusive_file_lock(lock_path, timeout=0.2):
            pass


def test_doc_store_mutation_lock_wraps_errors_and_preserves_body_exceptions(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    cfg = AppConfig(cache=CacheConfig(dir=str(tmp_path / "cache"), enabled=True))
    layout = resolve_storage_layout(cfg, vault)

    # Body FileLockError on an unrelated lock must NOT be miswrapped as LockUnavailable.
    blocker = tmp_path / "blocker_file"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(FileLockError):
        with _mutation_lock(layout, timeout=0.5):
            with exclusive_file_lock(blocker / "inner.lock", timeout=0.1):
                pass

    # Contention on mutation_lock_path still wraps into LockUnavailable.
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with _mutation_lock(layout, timeout=0.15):
                pass
        except BaseException as exc:
            errors.append(exc)

    with _mutation_lock(layout, timeout=0.5):
        t = threading.Thread(target=worker)
        t.start()
        t.join(5.0)

    assert len(errors) == 1
    assert isinstance(errors[0], LockUnavailable)

    # Unwritable mutation_lock_path also wraps into LockUnavailable.
    bad_layout = resolve_storage_layout(
        AppConfig(cache=CacheConfig(dir=str(blocker), enabled=True)), vault
    )
    with pytest.raises(LockUnavailable):
        with _mutation_lock(bad_layout, timeout=0.1):
            pass


def test_doc_store_normalize_source_path_aligns_with_nfc(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    nfd = "papers/caf\u0065\u0301.md"
    nfc = "papers/caf\u00e9.md"
    assert normalize_source_path(nfd, vault) == nfc
    assert normalize_source_path(r"a\b\c.md", vault) == "a/b/c.md"
    with pytest.raises(SourcePathError):
        normalize_source_path("a/../b.md", vault)
    with pytest.raises(SourcePathError):
        normalize_source_path("a\x00b.md", vault)


def test_kb_read_passes_for_read_true_on_both_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg_file = str(tmp_path / "vaults.toml")
    monkeypatch.setenv("MORTIS_RAG_REGISTRY", reg_file)
    monkeypatch.setenv("VAULT_MCP_REGISTRY", reg_file)

    vault = tmp_path / "notes"
    vault.mkdir()
    note = vault / "alpha.md"
    note.write_text("# Alpha\nhello world\n", encoding="utf-8")

    cfg_path = tmp_path / "app.toml"
    cfg_path.write_text('mode = "static"\n', encoding="utf-8")

    server = VaultMcpServer(cfg_path)
    server.registry.add(str(vault), name="AlphaVault")
    indexer = server._indexer_for({"vault_path": "AlphaVault"})
    indexer.sync()
    chunk_id = indexer.all_chunks()[0].id

    calls: list[dict] = []
    orig_refresh = indexer.request_refresh

    def spy_refresh(*args, **kwargs):
        calls.append({"args": args, "kwargs": dict(kwargs)})
        return orig_refresh(*args, **kwargs)

    monkeypatch.setattr(indexer, "request_refresh", spy_refresh)

    # 1. source branch
    server._kb_read({"source": "alpha.md", "vault_path": "AlphaVault"})
    assert len(calls) == 1
    assert calls[0]["kwargs"].get("for_read") is True

    # 2. chunk_id branch
    server._kb_read({"chunk_id": chunk_id, "vault_path": "AlphaVault"})
    assert len(calls) == 2
    assert calls[1]["kwargs"].get("for_read") is True
