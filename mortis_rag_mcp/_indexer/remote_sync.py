"""WebDAV cross-device index sync orchestrator (``Base + Append-only Delta``).

Scope (Stage 3B): Markdown/TXT chunks and ``float16`` vectors only. Virtual
``doc_store`` chunks are skipped cleanly and reported via
``skipped_virtual_sources_count``. Physically isolated from ``kb_import``
(``snapshot.py``): private WebDAV ``consumer`` mode trusts synced text under
the user's own server while protecting ``local_dirty_sources`` from stale
overwrites.

Global lock order:
    ``exclusive_file_lock(sync.lock)`` -> ``owner._sync_lock`` -> ``owner._cache_lock``

All network downloads and codec validations happen strictly outside
``owner._sync_lock`` so concurrent MCP ``kb_search`` calls never stall.
"""

from __future__ import annotations

from array import array
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import tempfile
import threading
import time
from typing import Any, Mapping, TYPE_CHECKING
import uuid

from .._fs_utils import exclusive_file_lock
from ..config import SyncConfig, resolve_sync_password
from ..embedding_capabilities import portable_vector_fingerprint
from ..fts import FtsIndex
from ..registry import VaultRegistry, validate_remote_id
from ..webdav import WebDavClient, WebDavError, WebDavNotFound, WebDavPreconditionFailed
from .cache_codec import _CacheCodec, _VectorsCodec
from .models import Chunk, _EMB_DTYPE
from .snapshot import _backup_live_derived, _recreate_fts, _restore_live_derived
from .sync_codec import (
    ArtifactRef,
    BaseManifest,
    DeltaEntry,
    DeltaPayload,
    HeadManifest,
    MAX_HEAD_BYTES,
    PreviousEpochRef,
    SyncCodecError,
    VectorBaseRef,
    check_case_collisions,
    decode_delta,
    dump_base_chunks,
    encode_delta,
    load_base_chunks,
    read_vector_parts,
    validate_sync_source,
    write_vector_parts,
)

if TYPE_CHECKING:
    from ..indexer import MarkdownIndexer

_EPOCH_GRACE_SECONDS = 7 * 86400.0
_WRITER_LEASE_SECONDS = 900.0
_SAFE_WRITER_RE = re.compile(r"[^A-Za-z0-9._-]+")
_LOCK_TIMEOUT_SECONDS = 30.0


def _new_writer_id() -> str:
    node = _SAFE_WRITER_RE.sub("-", platform.node() or "host").strip("-")[:24] or "host"
    return f"{node}-{uuid.uuid4().hex[:8]}"


def _new_epoch_id(now: float) -> str:
    return f"ep_{int(now)}_{uuid.uuid4().hex[:6]}"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------ state paths


def sync_dir_for(owner: MarkdownIndexer) -> Path | None:
    """Return ``{cache_root}/{namespace}/sync`` without creating directories."""
    chunks_path = getattr(owner, "_chunks_cache_path", None)
    if chunks_path is None:
        return None
    # chunks_path = {cache_root}/{namespace}/chunks/vault_{key}.chunks.bin
    return Path(chunks_path).parent.parent / "sync"


def sync_state_path(owner: MarkdownIndexer) -> Path | None:
    sdir = sync_dir_for(owner)
    if sdir is None:
        return None
    return sdir / f"vault_{owner._cache_key()}.sync.json"


def sync_baseline_path(owner: MarkdownIndexer) -> Path | None:
    sdir = sync_dir_for(owner)
    if sdir is None:
        return None
    return sdir / f"vault_{owner._cache_key()}.sync_baseline.json"


def sync_lock_path(owner: MarkdownIndexer) -> Path:
    sdir = sync_dir_for(owner)
    if sdir is None:
        raise ValueError("cache must be enabled for WebDAV sync")
    return sdir / f"vault_{owner._cache_key()}.sync.lock"


@dataclass(slots=True)
class SyncState:
    remote_id: str = ""
    epoch_id: str = ""
    synced_seq: int = -1
    writer_id: str = ""
    base_sha256: str = ""
    local_dirty_sources: dict[str, str] = field(default_factory=dict)
    last_pull_at: float = 0.0
    last_push_at: float = 0.0
    last_remote_seq: int | None = None
    last_error: str = ""
    config_drift: bool = False
    delta_count: int = 0
    delta_bytes: int = 0
    base_bytes: int = 0
    previous_epoch_id: str = ""
    retired_epochs: dict[str, float] = field(default_factory=dict)
    pending_epoch_id: str = ""
    uploaded_parts: dict[str, str] = field(default_factory=dict)
    local_conflicts: int = 0

    def ensure_writer_id(self) -> str:
        if not self.writer_id:
            self.writer_id = _new_writer_id()
        return self.writer_id

    @classmethod
    def load(cls, path: Path | None) -> "SyncState":
        if path is None or not path.is_file():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return cls()
        if not isinstance(raw, Mapping):
            return cls()
        dirty = raw.get("local_dirty_sources")
        retired = raw.get("retired_epochs")
        uploaded = raw.get("uploaded_parts")
        last_remote = raw.get("last_remote_seq")
        return cls(
            remote_id=str(raw.get("remote_id") or ""),
            epoch_id=str(raw.get("epoch_id") or ""),
            synced_seq=int(raw.get("synced_seq", -1)) if isinstance(raw.get("synced_seq"), int) and not isinstance(raw.get("synced_seq"), bool) else -1,
            writer_id=str(raw.get("writer_id") or ""),
            base_sha256=str(raw.get("base_sha256") or ""),
            local_dirty_sources={str(k): str(v) for k, v in dirty.items()} if isinstance(dirty, Mapping) else {},
            last_pull_at=float(raw.get("last_pull_at") or 0.0),
            last_push_at=float(raw.get("last_push_at") or 0.0),
            last_remote_seq=int(last_remote) if isinstance(last_remote, int) and not isinstance(last_remote, bool) else None,
            last_error=str(raw.get("last_error") or ""),
            config_drift=bool(raw.get("config_drift", False)),
            delta_count=int(raw.get("delta_count") or 0),
            delta_bytes=int(raw.get("delta_bytes") or 0),
            base_bytes=int(raw.get("base_bytes") or 0),
            previous_epoch_id=str(raw.get("previous_epoch_id") or ""),
            retired_epochs={str(k): float(v) for k, v in retired.items() if isinstance(v, (int, float)) and not isinstance(v, bool)} if isinstance(retired, Mapping) else {},
            pending_epoch_id=str(raw.get("pending_epoch_id") or ""),
            uploaded_parts={str(k): str(v) for k, v in uploaded.items()} if isinstance(uploaded, Mapping) else {},
            local_conflicts=int(raw.get("local_conflicts") or 0),
        )

    def save(self, path: Path | None) -> None:
        if path is None:
            return
        _atomic_write_json(path, asdict(self))


def _load_baseline(path: Path | None) -> dict[str, tuple[str, list[str]]]:
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, tuple[str, list[str]]] = {}
    for src, item in raw.items():
        if isinstance(item, list) and len(item) == 2 and isinstance(item[1], list):
            out[str(src)] = (str(item[0]), [str(cid) for cid in item[1]])
    return out


def _save_baseline(path: Path | None, baseline: Mapping[str, tuple[str, list[str]]]) -> None:
    if path is None:
        return
    _atomic_write_json(path, {src: [sig, list(ids)] for src, (sig, ids) in sorted(baseline.items())})


def record_local_dirty(owner: MarkdownIndexer, dirty_sources: Mapping[str, str]) -> None:
    """Record local consumer edits in ``sync_state.json`` without blocking readers."""
    if not dirty_sources:
        return
    path = sync_state_path(owner)
    if path is None:
        return
    state = SyncState.load(path)
    changed = False
    for src, sig in dirty_sources.items():
        if state.local_dirty_sources.get(src) != sig:
            state.local_dirty_sources[src] = sig
            changed = True
    if changed:
        try:
            state.save(path)
            owner._sync_status_cache = None
        except OSError:
            pass


# ------------------------------------------------------------------ config / client helpers


def _resolve_remote_id(owner: MarkdownIndexer, explicit: str | None) -> str:
    if explicit is not None and str(explicit).strip():
        return validate_remote_id(str(explicit).strip(), allow_empty=False)
    entry = VaultRegistry().get(owner.vault_path)
    if entry is None or not entry.remote_id:
        raise ValueError(f"vault is not bound to a remote_id; run --sync bind --vault {owner.vault_path} --remote-id <id>")
    return validate_remote_id(entry.remote_id, allow_empty=False)


def _bound_remote_id_or_empty(owner: MarkdownIndexer) -> str:
    try:
        entry = VaultRegistry().get(owner.vault_path)
        return entry.remote_id if entry is not None else ""
    except Exception:
        return ""


def build_webdav_client(sync_cfg: SyncConfig) -> WebDavClient:
    if not sync_cfg.webdav_url.strip():
        raise ValueError("sync.webdav_url is required when WebDAV sync is enabled")
    password = resolve_sync_password(sync_cfg)
    return WebDavClient(
        sync_cfg.webdav_url,
        username=sync_cfg.username,
        password=password,
        base_dir=sync_cfg.base_dir,
        allow_insecure_http=sync_cfg.allow_insecure_http,
        timeout=sync_cfg.timeout,
        max_retries=sync_cfg.max_retries,
        retry_backoff=sync_cfg.retry_backoff,
    )


def chunks_fingerprint(owner: MarkdownIndexer) -> dict[str, Any]:
    return {k: v for k, v in owner._chunks_meta().items() if k != "key"}


def _compact_recommended(sync_cfg: SyncConfig, state: SyncState) -> bool:
    if state.delta_count >= sync_cfg.compact_warn_deltas:
        return True
    if state.base_bytes > 0 and (state.delta_bytes / state.base_bytes) >= sync_cfg.compact_warn_ratio:
        return True
    return False


def _is_virtual_chunk(chunk: Chunk) -> bool:
    meta = chunk.metadata or {}
    if meta.get("revision_id"):
        return True
    if meta.get("kind") in {"media_native", "media_proxy"}:
        return True
    if meta.get("source_kind") == "virtual":
        return True
    return False


def _collect_local_snapshot(owner: MarkdownIndexer) -> dict[str, Any]:
    """Capture consistent ``.md/.txt`` snapshot briefly inside ``owner._sync_lock``."""
    with owner._sync_lock:
        if owner._chunks_cache_path is None:
            raise ValueError("cache is disabled; enable [cache] before syncing")
        syncable_files: dict[str, tuple[str, list[Chunk]]] = {}
        raw_sources: list[str] = []
        skipped_virtual = 0
        all_ids: list[str] = []
        ram_vectors: dict[str, array] = {}

        for source, chunks in owner._chunks.items():
            if not chunks:
                continue
            if any(_is_virtual_chunk(c) for c in chunks):
                skipped_virtual += 1
                continue
            norm_src = validate_sync_source(source)
            raw_sources.append(norm_src)
            sig = str(owner._signatures.get(source) or "")
            stripped: list[Chunk] = []
            for chunk in chunks:
                all_ids.append(chunk.id)
                if chunk.embedding is not None and len(chunk.embedding):
                    ram_vectors[chunk.id] = array(_EMB_DTYPE, chunk.embedding)
                stripped.append(Chunk(chunk.id, chunk.content, norm_src, chunk.title, dict(chunk.metadata), embedding=None))
            syncable_files[norm_src] = (sig, stripped)

        check_case_collisions(raw_sources)
        vectors = dict(ram_vectors)
        if owner._vectors_on_disk and all_ids:
            missing_ids = [cid for cid in all_ids if cid not in vectors]
            if missing_ids:
                fetched = owner._vector_backend.get_vectors(missing_ids)
                for cid, vec in fetched.items():
                    if vec is not None and len(vec):
                        vectors[cid] = array(_EMB_DTYPE, vec)

        profile = owner._embedding_profile
        return {
            "files": syncable_files,
            "vectors": vectors,
            "skipped_virtual_sources_count": skipped_virtual,
            "portable_vector_fingerprint": portable_vector_fingerprint(profile),
            "chunks_fingerprint": chunks_fingerprint(owner),
            "dimension": int(profile.effective_dim),
            "local_vectors_meta": owner._vectors_meta(),
        }


def _file_sha256_if_exists(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return _sha256_file(path)
    except OSError:
        return None


def _fetch_head(client: WebDavClient, remote_id: str) -> tuple[HeadManifest | None, str | None]:
    rel_path = f"{remote_id}/head.json"
    try:
        resp = client.get_bytes(rel_path, max_bytes=MAX_HEAD_BYTES)
    except WebDavNotFound:
        return None, None
    except WebDavError as exc:
        # Some WebDAV servers (e.g. Jianguoyun) return HTTP 409 Conflict instead of
        # 404 when base_dir or an intermediate directory does not exist yet. Only
        # treat 409 as absent after confirming an ancestor collection returns 404.
        check_missing = getattr(client, "has_missing_parent", None)
        if exc.status == 409 and callable(check_missing) and check_missing(rel_path):
            return None, None
        raise
    manifest = HeadManifest.from_json_bytes(resp.data, expected_remote_id=remote_id)
    return manifest, resp.etag


def _verify_head_after_put(client: WebDavClient, remote_id: str, expected: HeadManifest) -> None:
    fetched, _etag = _fetch_head(client, remote_id)
    if fetched is None:
        raise WebDavError(f"post-PUT verification failed: {remote_id}/head.json disappeared")
    if (
        fetched.epoch_id != expected.epoch_id
        or fetched.seq != expected.seq
        or fetched.writer_id != expected.writer_id
        or fetched.base.chunks.sha256 != expected.base.chunks.sha256
    ):
        raise WebDavError(
            "CONFLICT: post-PUT head.json verification mismatch "
            f"(expected {expected.epoch_id}#{expected.seq}/{expected.writer_id}, "
            f"got {fetched.epoch_id}#{fetched.seq}/{fetched.writer_id})"
        )
    if expected.deltas and (
        not fetched.deltas or fetched.deltas[-1].sha256 != expected.deltas[-1].sha256
    ):
        raise WebDavError("CONFLICT: post-PUT head.json delta tip SHA-256 mismatch")


def _upload_resumable_file(
    client: WebDavClient,
    remote_path: str,
    local_path: Path,
    ref: ArtifactRef,
    uploaded_parts: dict[str, str],
) -> bool:
    """Upload an immutable artifact, skipping if already present and verified."""
    if uploaded_parts.get(ref.path) == ref.sha256:
        stat = client.head(remote_path)
        if stat is not None and stat.exists and (stat.content_length is None or stat.content_length == ref.size):
            return False
    client.put_file(remote_path, local_path, idempotent=True)
    uploaded_parts[ref.path] = ref.sha256
    return True


def _build_and_upload_base(
    client: WebDavClient,
    remote_id: str,
    epoch_id: str,
    snapshot: Mapping[str, Any],
    sync_cfg: SyncConfig,
    stage_dir: Path,
    uploaded_parts: dict[str, str],
    *,
    save_progress: Any = None,
) -> tuple[BaseManifest, int, int]:
    """Serialize & upload immutable base chunks + vector parts for ``epoch_id``."""
    epoch_prefix = f"epochs/{epoch_id}"
    client.mkcol_all(f"{remote_id}/{epoch_prefix}/deltas")

    chunks_local = stage_dir / "base_chunks.bin"
    dump_base_chunks(chunks_local, snapshot["chunks_fingerprint"], snapshot["files"])
    chunks_size = chunks_local.stat().st_size
    chunks_sha = _sha256_file(chunks_local)
    chunks_ref = ArtifactRef(path=f"{epoch_prefix}/base_chunks.bin", size=chunks_size, sha256=chunks_sha)
    if _upload_resumable_file(client, f"{remote_id}/{chunks_ref.path}", chunks_local, chunks_ref, uploaded_parts):
        if callable(save_progress):
            save_progress()

    part_size_bytes = int(sync_cfg.part_size_mb) * 1024 * 1024
    parts, total_sha, total_size = write_vector_parts(
        stage_dir,
        snapshot["vectors"],
        snapshot["dimension"],
        stem="base_vectors.f16",
        remote_prefix=epoch_prefix,
        part_size_bytes=part_size_bytes,
    )
    for local_part, ref in parts:
        if _upload_resumable_file(client, f"{remote_id}/{ref.path}", local_part, ref, uploaded_parts):
            if callable(save_progress):
                save_progress()

    base = BaseManifest(
        chunks=chunks_ref,
        vectors=VectorBaseRef(
            dimension=snapshot["dimension"],
            count=len(snapshot["vectors"]),
            total_size=total_size,
            total_sha256=total_sha,
            parts=tuple(ref for _p, ref in parts),
        ),
    )
    bytes_total = chunks_size + total_size
    return base, bytes_total, len(parts)


def _baseline_from_files(files: Mapping[str, tuple[str, list[Chunk]]]) -> dict[str, tuple[str, list[str]]]:
    return {src: (sig, [c.id for c in chunks]) for src, (sig, chunks) in files.items()}


def _save_error_state(owner: MarkdownIndexer, state_path: Path | None, state: SyncState, msg: str) -> None:
    state.last_error = str(msg)[:300]
    try:
        state.save(state_path)
    except OSError:
        pass
    owner._sync_status_cache = None


# ------------------------------------------------------------------ public API


def read_sync_summary(owner: MarkdownIndexer) -> dict[str, Any]:
    """Read-only, **zero-network-IO** sync status summary for ``kb_stats``."""
    sync_cfg = getattr(owner.config, "sync", None)
    if sync_cfg is None:
        return {"enabled": False, "bound": False, "role": "consumer"}
    remote_id = _bound_remote_id_or_empty(owner)
    state = SyncState.load(sync_state_path(owner))
    return {
        "enabled": bool(sync_cfg.enabled),
        "bound": bool(remote_id),
        "role": str(sync_cfg.role),
        "remote_id": remote_id or state.remote_id,
        "epoch_id": state.epoch_id,
        "synced_seq": state.synced_seq,
        "remote_seq": state.last_remote_seq,
        "config_drift": bool(state.config_drift),
        "compact_recommended": _compact_recommended(sync_cfg, state),
        "delta_count": state.delta_count,
        "local_conflicts": state.local_conflicts,
        "last_pull_at": state.last_pull_at or None,
        "last_push_at": state.last_push_at or None,
        "last_error": state.last_error or None,
    }


def status(
    owner: MarkdownIndexer,
    *,
    check_remote: bool = False,
    client: WebDavClient | None = None,
    remote_id: str | None = None,
) -> dict[str, Any]:
    """Return local sync status and optional remote ``head.json`` comparison."""
    sync_cfg = owner.config.sync
    bound_id = ""
    if remote_id:
        bound_id = validate_remote_id(remote_id, allow_empty=False)
    else:
        bound_id = _bound_remote_id_or_empty(owner)
    state = SyncState.load(sync_state_path(owner))
    info: dict[str, Any] = {
        **read_sync_summary(owner),
        "remote_id": bound_id,
        "bound": bool(bound_id),
        "base_bytes": state.base_bytes,
        "delta_bytes": state.delta_bytes,
        "previous_epoch_id": state.previous_epoch_id or None,
        "local_dirty_count": len(state.local_dirty_sources),
        "plaintext_password_warning": bool(sync_cfg.password_plaintext_warning),
        "vault_placement_warning": bool(sync_cfg.enabled and owner.config.cache.placement == "vault"),
    }
    if check_remote and bound_id:
        dav = client or build_webdav_client(sync_cfg)
        head, _etag = _fetch_head(dav, bound_id)
        if head is None:
            info["remote_present"] = False
        else:
            local_vec_fp = portable_vector_fingerprint(owner._embedding_profile)
            local_chunks_fp = chunks_fingerprint(owner)
            drift = (
                head.portable_vector_fingerprint != local_vec_fp
                or dict(head.chunks_fingerprint) != local_chunks_fp
            )
            info["remote_present"] = True
            info["remote_epoch_id"] = head.epoch_id
            info["remote_seq"] = head.seq
            info["remote_writer_id"] = head.writer_id
            info["remote_lease_until"] = head.lease_until
            info["remote_delta_count"] = len(head.deltas)
            info["config_drift"] = drift
    return info


def push(
    owner: MarkdownIndexer,
    *,
    client: WebDavClient | None = None,
    remote_id: str | None = None,
    takeover: bool = False,
    lease_seconds: float = _WRITER_LEASE_SECONDS,
) -> dict[str, Any]:
    """Publisher linear fast-forward push (resumable Base or immutable Delta)."""
    sync_cfg = owner.config.sync
    if sync_cfg.role != "publisher":
        raise ValueError(f"sync push requires role='publisher', got {sync_cfg.role!r}")
    rid = _resolve_remote_id(owner, remote_id)
    dav = client or build_webdav_client(sync_cfg)
    state_path = sync_state_path(owner)
    baseline_path = sync_baseline_path(owner)

    with exclusive_file_lock(sync_lock_path(owner), timeout=_LOCK_TIMEOUT_SECONDS):
        state = SyncState.load(state_path)
        state.remote_id = rid
        writer_id = state.ensure_writer_id()
        snapshot = _collect_local_snapshot(owner)
        now = time.time()

        remote_head, remote_etag = _fetch_head(dav, rid)
        if remote_head is not None:
            if remote_head.epoch_id != state.epoch_id or remote_head.seq > state.synced_seq:
                msg = (
                    f"REMOTE_DIVERGED: remote is at {remote_head.epoch_id}#{remote_head.seq}, "
                    f"local synced {state.epoch_id}#{state.synced_seq}; run --sync pull first"
                )
                _save_error_state(owner, state_path, state, msg)
                raise ValueError(msg)
            if remote_head.writer_id != writer_id and remote_head.lease_until > now and not takeover:
                msg = (
                    f"WRITER_LEASE_ACTIVE: remote writer {remote_head.writer_id!r} holds active lease "
                    f"until {remote_head.lease_until}; wait or pass --takeover"
                )
                _save_error_state(owner, state_path, state, msg)
                raise ValueError(msg)
            if (
                remote_head.portable_vector_fingerprint != snapshot["portable_vector_fingerprint"]
                or dict(remote_head.chunks_fingerprint) != snapshot["chunks_fingerprint"]
            ):
                msg = (
                    "CONFIG_DRIFT: local chunking/vector profile differs from remote epoch; "
                    "run --sync compact --apply to start a new epoch"
                )
                _save_error_state(owner, state_path, state, msg)
                raise ValueError(msg)

        # ---- Case 1: Initial Base push (resumable across interruptions) ----
        if remote_head is None:
            epoch_id = state.pending_epoch_id or _new_epoch_id(now)
            state.pending_epoch_id = epoch_id
            state.save(state_path)
            with tempfile.TemporaryDirectory(prefix="sync-push-", dir=str(sync_dir_for(owner))) as tmpdir:
                base, base_bytes, part_count = _build_and_upload_base(
                    dav,
                    rid,
                    epoch_id,
                    snapshot,
                    sync_cfg,
                    Path(tmpdir),
                    state.uploaded_parts,
                    save_progress=lambda: state.save(state_path),
                )
                state.save(state_path)
                manifest = HeadManifest(
                    remote_id=rid,
                    epoch_id=epoch_id,
                    seq=0,
                    writer_id=writer_id,
                    lease_until=now + float(lease_seconds),
                    updated_at=now,
                    portable_vector_fingerprint=snapshot["portable_vector_fingerprint"],
                    chunks_fingerprint=snapshot["chunks_fingerprint"],
                    base=base,
                    deltas=(),
                )
                try:
                    dav.put_bytes(
                        f"{rid}/head.json",
                        manifest.to_json_bytes(),
                        content_type="application/json",
                        idempotent=False,
                    )
                except WebDavError as exc:
                    _save_error_state(owner, state_path, state, str(exc))
                    raise
                _verify_head_after_put(dav, rid, manifest)

            state.epoch_id = epoch_id
            state.synced_seq = 0
            state.base_sha256 = base.chunks.sha256
            state.base_bytes = base_bytes
            state.delta_count = 0
            state.delta_bytes = 0
            state.last_push_at = now
            state.last_remote_seq = 0
            state.last_error = ""
            state.config_drift = False
            state.pending_epoch_id = ""
            state.uploaded_parts = {}
            state.save(state_path)
            _save_baseline(baseline_path, _baseline_from_files(snapshot["files"]))
            owner._sync_status_cache = None
            return {
                "pushed": True,
                "mode": "base",
                "remote_id": rid,
                "epoch_id": epoch_id,
                "seq": 0,
                "chunks": sum(len(c) for _, c in snapshot["files"].values()),
                "vectors": len(snapshot["vectors"]),
                "parts": part_count,
                "bytes_uploaded": base_bytes,
                "skipped_virtual_sources_count": snapshot["skipped_virtual_sources_count"],
            }

        # ---- Case 2: Incremental Delta push ----
        baseline = _load_baseline(baseline_path)
        current_files: dict[str, tuple[str, list[Chunk]]] = snapshot["files"]
        current_vectors: dict[str, array] = snapshot["vectors"]

        upsert_chunks: dict[str, list[Chunk]] = {}
        source_sigs: dict[str, str] = {}
        upsert_vectors: dict[str, array] = {}
        delete_vector_ids: set[str] = set()
        delete_sources: list[str] = []

        for src, (sig, chunks) in current_files.items():
            old = baseline.get(src)
            cur_ids = {c.id for c in chunks}
            if old is None or old[0] != sig or set(old[1]) != cur_ids:
                upsert_chunks[src] = chunks
                source_sigs[src] = sig
                for cid in cur_ids:
                    vec = current_vectors.get(cid)
                    if vec is not None:
                        upsert_vectors[cid] = vec
                if old is not None:
                    delete_vector_ids.update(set(old[1]) - cur_ids)

        for src, (_old_sig, old_ids) in baseline.items():
            if src not in current_files:
                delete_sources.append(src)
                delete_vector_ids.update(old_ids)

        if not upsert_chunks and not delete_sources and not upsert_vectors and not delete_vector_ids:
            return {
                "pushed": False,
                "no_changes": True,
                "remote_id": rid,
                "epoch_id": remote_head.epoch_id,
                "seq": remote_head.seq,
                "skipped_virtual_sources_count": snapshot["skipped_virtual_sources_count"],
            }

        next_seq = remote_head.seq + 1
        delta_bytes = encode_delta(
            meta={"epoch_id": remote_head.epoch_id, "seq": next_seq, "created_at": now},
            source_signatures=source_sigs,
            upsert_chunks=upsert_chunks,
            delete_sources=delete_sources,
            dimension=snapshot["dimension"],
            upsert_vectors=upsert_vectors,
            delete_vector_ids=sorted(delete_vector_ids),
        )
        if len(delta_bytes) > sync_cfg.max_delta_bytes:
            raise SyncCodecError(
                f"encoded delta ({len(delta_bytes)} bytes) exceeds sync.max_delta_bytes "
                f"({sync_cfg.max_delta_bytes}); run --sync compact --apply"
            )
        delta_sha = hashlib.sha256(delta_bytes).hexdigest()
        delta_rel = f"epochs/{remote_head.epoch_id}/deltas/delta_{next_seq:06d}_{uuid.uuid4().hex[:6]}.bin"
        dav.mkcol_all(f"{rid}/epochs/{remote_head.epoch_id}/deltas")
        dav.put_bytes(f"{rid}/{delta_rel}", delta_bytes, idempotent=True)

        delta_entry = DeltaEntry(
            seq=next_seq,
            path=delta_rel,
            size=len(delta_bytes),
            sha256=delta_sha,
            created_at=now,
        )
        new_deltas = (*remote_head.deltas, delta_entry)
        manifest = HeadManifest(
            remote_id=rid,
            epoch_id=remote_head.epoch_id,
            seq=next_seq,
            writer_id=writer_id,
            lease_until=now + float(lease_seconds),
            updated_at=now,
            portable_vector_fingerprint=snapshot["portable_vector_fingerprint"],
            chunks_fingerprint=snapshot["chunks_fingerprint"],
            base=remote_head.base,
            deltas=new_deltas,
            previous_epoch=remote_head.previous_epoch,
        )
        try:
            dav.put_bytes(
                f"{rid}/head.json",
                manifest.to_json_bytes(),
                content_type="application/json",
                if_match=remote_etag,
                idempotent=False,
            )
        except (WebDavPreconditionFailed, WebDavError) as exc:
            _save_error_state(owner, state_path, state, str(exc))
            raise
        _verify_head_after_put(dav, rid, manifest)

        state.synced_seq = next_seq
        state.last_push_at = now
        state.last_remote_seq = next_seq
        state.last_error = ""
        state.config_drift = False
        state.delta_count = len(new_deltas)
        state.delta_bytes = sum(d.size for d in new_deltas)
        state.save(state_path)
        _save_baseline(baseline_path, _baseline_from_files(current_files))
        owner._sync_status_cache = None
        return {
            "pushed": True,
            "mode": "delta",
            "remote_id": rid,
            "epoch_id": manifest.epoch_id,
            "seq": next_seq,
            "upserted_sources": len(upsert_chunks),
            "deleted_sources": len(delete_sources),
            "upserted_vectors": len(upsert_vectors),
            "bytes_uploaded": len(delta_bytes),
            "compact_recommended": _compact_recommended(sync_cfg, state),
            "skipped_virtual_sources_count": snapshot["skipped_virtual_sources_count"],
        }


def pull(
    owner: MarkdownIndexer,
    *,
    client: WebDavClient | None = None,
    remote_id: str | None = None,
) -> dict[str, Any]:
    """Pull remote Base or missing Deltas (Phase A lock-free download, Phase B atomic swap)."""
    sync_cfg = owner.config.sync
    rid = _resolve_remote_id(owner, remote_id)
    dav = client or build_webdav_client(sync_cfg)
    state_path = sync_state_path(owner)
    baseline_path = sync_baseline_path(owner)
    sdir = sync_dir_for(owner)
    if sdir is None:
        raise ValueError("cache is disabled; enable [cache] before pulling")
    sdir.mkdir(parents=True, exist_ok=True)

    with exclusive_file_lock(sync_lock_path(owner), timeout=_LOCK_TIMEOUT_SECONDS):
        state = SyncState.load(state_path)
        state.remote_id = rid
        now = time.time()

        # ---------------- Phase A: download & verify OUTSIDE owner._sync_lock ----------------
        try:
            manifest, _etag = _fetch_head(dav, rid)
        except Exception as exc:
            _save_error_state(owner, state_path, state, str(exc))
            raise
        if manifest is None:
            return {"pulled": False, "reason": "remote_empty", "remote_id": rid}

        local_vec_fp = portable_vector_fingerprint(owner._embedding_profile)
        local_chunks_fp = chunks_fingerprint(owner)
        if (
            manifest.portable_vector_fingerprint != local_vec_fp
            or dict(manifest.chunks_fingerprint) != local_chunks_fp
        ):
            msg = (
                "CONFIG_DRIFT: remote vector/chunking fingerprint does not match local config; "
                "pull aborted without modifying local index"
            )
            state.config_drift = True
            state.last_remote_seq = manifest.seq
            _save_error_state(owner, state_path, state, msg)
            return {
                "pulled": False,
                "config_drift": True,
                "remote_id": rid,
                "epoch_id": manifest.epoch_id,
                "remote_seq": manifest.seq,
                "error": msg,
            }

        delta_bytes_total = sum(d.size for d in manifest.deltas)
        base_bytes_total = manifest.base.chunks.size + manifest.base.vectors.total_size

        if state.epoch_id == manifest.epoch_id and state.synced_seq == manifest.seq:
            state.config_drift = False
            state.last_error = ""
            state.last_pull_at = now
            state.last_remote_seq = manifest.seq
            state.delta_count = len(manifest.deltas)
            state.delta_bytes = delta_bytes_total
            state.base_bytes = base_bytes_total
            state.save(state_path)
            owner._sync_status_cache = None
            return {
                "pulled": False,
                "up_to_date": True,
                "remote_id": rid,
                "epoch_id": manifest.epoch_id,
                "seq": manifest.seq,
            }

        # Decide delta replay vs full base download.
        use_delta = False
        deltas_to_apply: list[DeltaEntry] = []
        has_local_base = bool(getattr(owner, "_chunks_cache_loaded", False) or owner._chunks)
        if has_local_base and state.epoch_id == manifest.epoch_id and 0 <= state.synced_seq < manifest.seq:
            wanted = list(range(state.synced_seq + 1, manifest.seq + 1))
            by_seq = {d.seq: d for d in manifest.deltas}
            if all(s in by_seq for s in wanted):
                use_delta = True
                deltas_to_apply = [by_seq[s] for s in wanted]
        if not use_delta:
            deltas_to_apply = list(manifest.deltas)

        with tempfile.TemporaryDirectory(prefix="sync-stage-", dir=str(sdir)) as tmpdir:
            stage = Path(tmpdir)
            base_files: dict[str, tuple[str, list[Chunk]]] | None = None
            base_vectors: dict[str, array] | None = None
            downloaded_bytes = 0

            try:
                if not use_delta:
                    chunks_dl_path = stage / "base_chunks.bin"
                    dl = dav.get_to_file(
                        f"{rid}/{manifest.base.chunks.path}",
                        chunks_dl_path,
                        max_bytes=sync_cfg.max_base_bytes,
                    )
                    if dl.size != manifest.base.chunks.size or dl.sha256 != manifest.base.chunks.sha256:
                        raise SyncCodecError("downloaded base_chunks.bin size/SHA-256 mismatch")
                    downloaded_bytes += dl.size
                    _cmeta, base_files = load_base_chunks(
                        chunks_dl_path, max_decompressed_bytes=sync_cfg.max_base_bytes
                    )

                    part_paths: list[Path] = []
                    for idx, pref in enumerate(manifest.base.vectors.parts):
                        p_local = stage / f"vec_part_{idx:03d}.bin"
                        pdl = dav.get_to_file(
                            f"{rid}/{pref.path}",
                            p_local,
                            max_bytes=sync_cfg.max_base_bytes,
                        )
                        if pdl.size != pref.size or pdl.sha256 != pref.sha256:
                            raise SyncCodecError(f"downloaded vector part {pref.path} size/SHA-256 mismatch")
                        downloaded_bytes += pdl.size
                        part_paths.append(p_local)
                    _dim, base_vectors = read_vector_parts(
                        part_paths,
                        manifest.base.vectors.parts,
                        expected_dimension=int(owner._embedding_profile.effective_dim),
                        expected_total_sha256=manifest.base.vectors.total_sha256,
                        max_total_bytes=sync_cfg.max_base_bytes,
                    )

                decoded_deltas: list[DeltaPayload] = []
                for entry in deltas_to_apply:
                    d_local = stage / f"delta_{entry.seq:06d}.bin"
                    ddl = dav.get_to_file(
                        f"{rid}/{entry.path}",
                        d_local,
                        max_bytes=sync_cfg.max_delta_bytes,
                    )
                    if ddl.size != entry.size or ddl.sha256 != entry.sha256:
                        raise SyncCodecError(f"downloaded delta seq={entry.seq} size/SHA-256 mismatch")
                    downloaded_bytes += ddl.size
                    decoded_deltas.append(
                        decode_delta(
                            d_local.read_bytes(),
                            expected_dimension=int(owner._embedding_profile.effective_dim),
                            max_decompressed_bytes=sync_cfg.max_delta_bytes,
                        )
                    )
            except Exception as exc:
                _save_error_state(owner, state_path, state, str(exc))
                raise

            # ---------------- Phase B: brief atomic swap INSIDE owner._sync_lock ----------------
            with owner._sync_lock:
                backups = _backup_live_derived(owner, stage)
                try:
                    conflicts = 0
                    new_dirty = dict(state.local_dirty_sources)
                    new_baseline = {} if not use_delta else _load_baseline(baseline_path)

                    if use_delta:
                        merged_chunks: dict[str, list[Chunk]] = {
                            s: list(cs) for s, cs in owner._chunks.items()
                        }
                        merged_sigs: dict[str, str] = dict(owner._signatures)
                        merged_vectors: dict[str, array] = {}
                        for cs in owner._chunks.values():
                            for c in cs:
                                if c.embedding is not None and len(c.embedding):
                                    merged_vectors[c.id] = c.embedding
                        if owner._vectors_on_disk:
                            existing_ids = list(owner._vector_backend.list_ids())
                            if existing_ids:
                                merged_vectors.update(owner._vector_backend.get_vectors(existing_ids))
                    else:
                        # Keep any local virtual doc chunks intact while replacing .md/.txt layers.
                        merged_chunks = {
                            s: list(cs)
                            for s, cs in owner._chunks.items()
                            if any(_is_virtual_chunk(c) for c in cs)
                        }
                        merged_sigs = {s: owner._signatures[s] for s in merged_chunks if s in owner._signatures}
                        merged_vectors = {}
                        if owner._vectors_on_disk:
                            virt_ids = [c.id for cs in merged_chunks.values() for c in cs]
                            if virt_ids:
                                merged_vectors.update(owner._vector_backend.get_vectors(virt_ids))
                        else:
                            for cs in merged_chunks.values():
                                for c in cs:
                                    if c.embedding is not None and len(c.embedding):
                                        merged_vectors[c.id] = c.embedding

                        assert base_files is not None and base_vectors is not None
                        for src, (sig, chunks) in base_files.items():
                            new_baseline[src] = (sig, [c.id for c in chunks])
                            if src in new_dirty:
                                disk_sha = _file_sha256_if_exists(owner.vault_path / src)
                                if disk_sha == sig:
                                    new_dirty.pop(src, None)
                                else:
                                    # Keep local dirty consumer text/FTS instead of overwriting.
                                    if src in owner._chunks:
                                        merged_chunks[src] = list(owner._chunks[src])
                                        if src in owner._signatures:
                                            merged_sigs[src] = owner._signatures[src]
                                    conflicts += 1
                                    continue
                            stamped_chunks = []
                            for c in chunks:
                                meta = dict(c.metadata)
                                vec = base_vectors.get(c.id)
                                if vec is not None:
                                    meta["portable_vector_fingerprint"] = manifest.portable_vector_fingerprint
                                    merged_vectors[c.id] = array(_EMB_DTYPE, vec)
                                stamped_chunks.append(
                                    Chunk(c.id, c.content, src, c.title, meta, embedding=array(_EMB_DTYPE, vec) if (vec is not None and not owner._vectors_on_disk) else None)
                                )
                            merged_chunks[src] = stamped_chunks
                            merged_sigs[src] = sig

                    # Apply deltas in ascending seq order.
                    changed_fts_sources: set[str] = set()
                    deleted_fts_sources: set[str] = set()
                    for dp in decoded_deltas:
                        for src in dp.delete_sources:
                            new_baseline.pop(src, None)
                            if src in new_dirty and (owner.vault_path / src).is_file():
                                conflicts += 1
                                continue
                            old_cs = merged_chunks.pop(src, [])
                            merged_sigs.pop(src, None)
                            new_dirty.pop(src, None)
                            for c in old_cs:
                                merged_vectors.pop(c.id, None)
                            deleted_fts_sources.add(src)
                            changed_fts_sources.discard(src)

                        for del_vid in dp.delete_vector_ids:
                            merged_vectors.pop(del_vid, None)

                        for src, chunks in dp.upsert_chunks.items():
                            sig = dp.source_signatures.get(src, "")
                            new_baseline[src] = (sig, [c.id for c in chunks])
                            if src in new_dirty:
                                disk_sha = _file_sha256_if_exists(owner.vault_path / src)
                                if disk_sha == sig:
                                    new_dirty.pop(src, None)
                                else:
                                    conflicts += 1
                                    continue
                            stamped_chunks = []
                            for c in chunks:
                                meta = dict(c.metadata)
                                vec = dp.upsert_vectors.get(c.id) or merged_vectors.get(c.id)
                                if vec is not None:
                                    meta["portable_vector_fingerprint"] = manifest.portable_vector_fingerprint
                                    merged_vectors[c.id] = array(_EMB_DTYPE, vec)
                                stamped_chunks.append(
                                    Chunk(
                                        c.id,
                                        c.content,
                                        src,
                                        c.title,
                                        meta,
                                        embedding=(
                                            array(_EMB_DTYPE, vec)
                                            if (vec is not None and not owner._vectors_on_disk)
                                            else None
                                        ),
                                    )
                                )
                            merged_chunks[src] = stamped_chunks
                            merged_sigs[src] = sig
                            changed_fts_sources.add(src)
                            deleted_fts_sources.discard(src)

                        for vid, vec in dp.upsert_vectors.items():
                            if vid not in merged_vectors:
                                merged_vectors[vid] = array(_EMB_DTYPE, vec)

                    # Persist derived layers atomically with rollback protection.
                    owner._pending_vectors.clear()
                    owner._disk_vectors.clear()
                    if owner._vectors_on_disk:
                        live_ids = {c.id for cs in merged_chunks.values() for c in cs}
                        target_vecs = {cid: v for cid, v in merged_vectors.items() if cid in live_ids}
                        existing_disk = set(owner._vector_backend.list_ids())
                        obsolete = existing_disk - set(target_vecs)
                        if obsolete:
                            owner._vector_backend.delete_vectors(obsolete)
                        if target_vecs:
                            persisted = owner._vector_backend.upsert_vectors(target_vecs)
                            if persisted is not None and set(target_vecs) - set(persisted):
                                raise RuntimeError("sqlite_vec upsert incomplete during remote sync pull")
                            owner._disk_vectors = set(target_vecs) if persisted is None else set(persisted)
                    elif owner._vectors_cache_path is not None:
                        live_ids = {c.id for cs in merged_chunks.values() for c in cs}
                        live_vecs = {cid: v for cid, v in merged_vectors.items() if cid in live_ids}
                        _VectorsCodec.dump(owner._vectors_cache_path, owner._vectors_meta(), live_vecs)

                    if owner._chunks_cache_path is not None:
                        cache_payload = {
                            s: (
                                merged_sigs.get(s, ""),
                                [owner._strip_embedding(c) for c in cs],
                            )
                            for s, cs in merged_chunks.items()
                        }
                        if cache_payload:
                            _CacheCodec.dump(owner._chunks_cache_path, owner._chunks_meta(), cache_payload)
                        elif owner._chunks_cache_path.exists():
                            owner._chunks_cache_path.unlink()

                    owner._chunks = merged_chunks
                    owner._signatures = merged_sigs

                    if owner.config.use_hybrid and owner._fts_cache_path is not None:
                        if not use_delta:
                            if owner._fts is not None:
                                owner._fts.close()
                                owner._fts = None
                            _recreate_fts(owner)
                            if owner._fts is not None:
                                owner._fts.clear()
                                if merged_chunks:
                                    owner._fts.upsert_sources(merged_chunks)
                        else:
                            if owner._fts is None:
                                _recreate_fts(owner)
                            if owner._fts is not None:
                                for src in deleted_fts_sources:
                                    owner._fts.delete_source(src)
                                if changed_fts_sources:
                                    owner._fts.upsert_sources(
                                        {s: merged_chunks[s] for s in changed_fts_sources if s in merged_chunks}
                                    )

                    owner.invalidate_navigation_derived()
                    owner.last_sync = now

                    state.epoch_id = manifest.epoch_id
                    state.synced_seq = manifest.seq
                    state.base_sha256 = manifest.base.chunks.sha256
                    state.base_bytes = base_bytes_total
                    state.delta_count = len(manifest.deltas)
                    state.delta_bytes = delta_bytes_total
                    state.local_dirty_sources = new_dirty
                    state.local_conflicts = conflicts
                    state.last_pull_at = now
                    state.last_remote_seq = manifest.seq
                    state.last_error = ""
                    state.config_drift = False
                    state.previous_epoch_id = manifest.previous_epoch.epoch_id if manifest.previous_epoch else ""
                    state.save(state_path)
                    _save_baseline(baseline_path, new_baseline)
                    owner._sync_status_cache = None
                except BaseException:
                    _restore_live_derived(owner, backups)
                    raise

        return {
            "pulled": True,
            "mode": "delta" if use_delta else "base",
            "remote_id": rid,
            "epoch_id": manifest.epoch_id,
            "seq": manifest.seq,
            "deltas_applied": len(decoded_deltas),
            "bytes_downloaded": downloaded_bytes,
            "files": len(owner._chunks),
            "local_conflicts": state.local_conflicts,
            "compact_recommended": _compact_recommended(sync_cfg, state),
        }


def _delete_remote_tree(client: WebDavClient, rel_dir: str) -> None:
    try:
        entries = client.propfind_children(rel_dir)
    except WebDavNotFound:
        return
    for entry in entries:
        child = f"{rel_dir.rstrip('/')}/{entry.name}"
        if entry.is_collection:
            _delete_remote_tree(client, child)
        else:
            client.delete(child)
    client.delete(rel_dir)


def compact(
    owner: MarkdownIndexer,
    *,
    apply: bool = False,
    client: WebDavClient | None = None,
    remote_id: str | None = None,
    takeover: bool = False,
    lease_seconds: float = _WRITER_LEASE_SECONDS,
    grace_seconds: float = _EPOCH_GRACE_SECONDS,
) -> dict[str, Any]:
    """Publish a fresh compacted epoch Base (dry-run by default; ``apply=True`` executes)."""
    sync_cfg = owner.config.sync
    if sync_cfg.role != "publisher":
        raise ValueError(f"sync compact requires role='publisher', got {sync_cfg.role!r}")
    rid = _resolve_remote_id(owner, remote_id)
    snapshot = _collect_local_snapshot(owner)

    sdir = sync_dir_for(owner)
    if sdir is None:
        raise ValueError("cache is disabled; enable [cache] before compacting")
    sdir.mkdir(parents=True, exist_ok=True)

    # Dry-run measures exact encoded size with zero network traffic.
    with tempfile.TemporaryDirectory(prefix="sync-compact-dry-", dir=str(sdir)) as tmpdir:
        tmp = Path(tmpdir)
        chunks_local = tmp / "base_chunks.bin"
        dump_base_chunks(chunks_local, snapshot["chunks_fingerprint"], snapshot["files"])
        parts, _total_sha, vec_total_size = write_vector_parts(
            tmp,
            snapshot["vectors"],
            snapshot["dimension"],
            stem="base_vectors.f16",
            remote_prefix="epochs/dryrun",
            part_size_bytes=int(sync_cfg.part_size_mb) * 1024 * 1024,
        )
        estimated_bytes = chunks_local.stat().st_size + vec_total_size
        est_parts = len(parts)

    if not apply:
        return {
            "applied": False,
            "dry_run": True,
            "remote_id": rid,
            "chunks": sum(len(c) for _, c in snapshot["files"].values()),
            "vectors": len(snapshot["vectors"]),
            "parts": est_parts,
            "estimated_upload_bytes": estimated_bytes,
            "skipped_virtual_sources_count": snapshot["skipped_virtual_sources_count"],
        }

    dav = client or build_webdav_client(sync_cfg)
    state_path = sync_state_path(owner)
    baseline_path = sync_baseline_path(owner)

    with exclusive_file_lock(sync_lock_path(owner), timeout=_LOCK_TIMEOUT_SECONDS):
        state = SyncState.load(state_path)
        state.remote_id = rid
        writer_id = state.ensure_writer_id()
        now = time.time()
        remote_head, remote_etag = _fetch_head(dav, rid)
        if remote_head is not None and remote_head.writer_id != writer_id and remote_head.lease_until > now and not takeover:
            msg = (
                f"WRITER_LEASE_ACTIVE: remote writer {remote_head.writer_id!r} holds active lease "
                f"until {remote_head.lease_until}; wait or pass --takeover"
            )
            _save_error_state(owner, state_path, state, msg)
            raise ValueError(msg)

        new_epoch_id = _new_epoch_id(now)
        uploaded_parts: dict[str, str] = {}
        with tempfile.TemporaryDirectory(prefix="sync-compact-", dir=str(sdir)) as tmpdir:
            base, base_bytes, part_count = _build_and_upload_base(
                dav, rid, new_epoch_id, snapshot, sync_cfg, Path(tmpdir), uploaded_parts
            )
            prev_epoch: PreviousEpochRef | None = None
            retired_map = dict(state.retired_epochs)
            if remote_head is not None:
                prev_epoch = PreviousEpochRef(epoch_id=remote_head.epoch_id, retired_at=now)
                retired_map[remote_head.epoch_id] = now

            manifest = HeadManifest(
                remote_id=rid,
                epoch_id=new_epoch_id,
                seq=0,
                writer_id=writer_id,
                lease_until=now + float(lease_seconds),
                updated_at=now,
                portable_vector_fingerprint=snapshot["portable_vector_fingerprint"],
                chunks_fingerprint=snapshot["chunks_fingerprint"],
                base=base,
                deltas=(),
                previous_epoch=prev_epoch,
            )
            dav.put_bytes(
                f"{rid}/head.json",
                manifest.to_json_bytes(),
                content_type="application/json",
                if_match=remote_etag,
                idempotent=False,
            )
            _verify_head_after_put(dav, rid, manifest)

        state.epoch_id = new_epoch_id
        state.synced_seq = 0
        state.base_sha256 = base.chunks.sha256
        state.base_bytes = base_bytes
        state.delta_count = 0
        state.delta_bytes = 0
        state.last_push_at = now
        state.last_remote_seq = 0
        state.last_error = ""
        state.config_drift = False
        state.previous_epoch_id = prev_epoch.epoch_id if prev_epoch else ""
        state.retired_epochs = retired_map
        state.pending_epoch_id = ""
        state.uploaded_parts = {}
        state.save(state_path)
        _save_baseline(baseline_path, _baseline_from_files(snapshot["files"]))
        owner._sync_status_cache = None

        # Delete expired epochs ONLY after head.json switch is verified.
        deleted_epochs: list[str] = []
        keep_ids = {new_epoch_id}
        if prev_epoch is not None:
            keep_ids.add(prev_epoch.epoch_id)
        for old_ep, retired_at in list(retired_map.items()):
            if old_ep in keep_ids:
                continue
            if now - retired_at >= grace_seconds:
                try:
                    _delete_remote_tree(dav, f"{rid}/epochs/{old_ep}")
                    deleted_epochs.append(old_ep)
                    state.retired_epochs.pop(old_ep, None)
                except WebDavError:
                    pass
        if deleted_epochs:
            state.save(state_path)

        return {
            "applied": True,
            "dry_run": False,
            "remote_id": rid,
            "epoch_id": new_epoch_id,
            "previous_epoch_id": prev_epoch.epoch_id if prev_epoch else None,
            "deleted_epochs": deleted_epochs,
            "chunks": sum(len(c) for _, c in snapshot["files"].values()),
            "vectors": len(snapshot["vectors"]),
            "parts": part_count,
            "bytes_uploaded": base_bytes,
            "skipped_virtual_sources_count": snapshot["skipped_virtual_sources_count"],
        }
