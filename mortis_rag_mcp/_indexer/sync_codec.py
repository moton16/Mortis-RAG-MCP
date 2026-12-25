"""Portable WebDAV sync codecs, ``head.json`` manifest, and path validators.

Pure standard-library module (``dependencies = []``). Provides:

- Binary formats with explicit magic headers and version bytes:
  * ``VMSCB`` v1: zlib-compressed base chunks (vector-free, bounded decompress)
  * ``VMSCF`` v1: raw IEEE 754 ``float16`` vectors (NO zlib; strict finiteness,
    overflow, and zero-norm checks; optional fixed-size ``.partNNN`` split/join)
  * ``VMSCD`` v1: zlib-compressed append-only delta (chunks + ``float16`` vectors
    + deletions + source signatures, bounded decompress)
- ``HeadManifest`` (``head.json``, capped at 1 MiB) with strict schema and
  artifact-path validation.
- Cross-OS safe ``source`` normalization (POSIX ``/`` + Unicode NFC + OS-independent
  Windows reserved name check + forbidden char check + casefold collision check).
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
from typing import Any, Iterable, Mapping, Sequence
import zlib

from .._fs_utils import is_cross_platform_reserved_segment, normalize_source_nfc
from .models import Chunk, _EMB_DTYPE

_BASE_CHUNKS_MAGIC = b"VMSCB"
_BASE_CHUNKS_VERSION = 1
_BASE_VECTORS_MAGIC = b"VMSCF"
_BASE_VECTORS_VERSION = 1
_DELTA_MAGIC = b"VMSCD"
_DELTA_VERSION = 1

SYNC_FORMAT = "mortis-rag-webdav-sync"
SYNC_FORMAT_VERSION = 1
MAX_HEAD_BYTES = 1 * 1024 * 1024
DEFAULT_BASE_MAX_DECOMPRESSED = 1 * 1024 * 1024 * 1024
DEFAULT_DELTA_MAX_DECOMPRESSED = 256 * 1024 * 1024
DEFAULT_PART_SIZE_BYTES = 16 * 1024 * 1024
_DECOMPRESS_BLOCK = 1 * 1024 * 1024
_F16_MAX = 65504.0

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_ARTIFACT_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_WIN_FORBIDDEN_CHARS = frozenset('<>:"|?*')


class SyncCodecError(ValueError):
    """Raised on corrupt, oversized, mismatched, or invalid sync payloads."""


class SyncPathError(SyncCodecError):
    """Raised on unsafe or cross-OS-colliding source/artifact paths."""


# ------------------------------------------------------------------ path checks


def _validate_safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise SyncCodecError(f"{label} must be a non-empty string")
    if ".." in value or value.endswith(".") or not _SAFE_ID_RE.fullmatch(value):
        raise SyncPathError(f"invalid {label}: {value!r}")
    if is_cross_platform_reserved_segment(value):
        raise SyncPathError(f"{label} is a reserved device name: {value!r}")
    return value


def validate_sync_source(source: str) -> str:
    """Validate and normalize a vault-relative source path for cross-OS sync."""
    try:
        normalized = normalize_source_nfc(source)
    except ValueError as exc:
        raise SyncPathError(str(exc)) from exc
    for seg in normalized.split("/"):
        if is_cross_platform_reserved_segment(seg):
            raise SyncPathError(f"source contains Windows reserved name segment {seg!r}: {source!r}")
        if seg.endswith(".") or seg.endswith(" "):
            raise SyncPathError(f"source segment ends with '.' or space {seg!r}: {source!r}")
        if any(ord(ch) < 32 or ch in _WIN_FORBIDDEN_CHARS for ch in seg):
            raise SyncPathError(f"source contains cross-OS forbidden character in {seg!r}: {source!r}")
    return normalized


def check_case_collisions(sources: Iterable[str]) -> None:
    """Detect distinct normalized paths that collide under case-folding."""
    seen: dict[str, str] = {}
    for source in sources:
        norm = validate_sync_source(source)
        folded = norm.casefold()
        existing = seen.get(folded)
        if existing is not None and existing != norm:
            raise SyncPathError(f"case-insensitive path collision: {existing!r} vs {norm!r}")
        seen[folded] = norm


def validate_artifact_path(rel_path: str, *, expected_prefix: str = "") -> str:
    """Strictly validate a manifest artifact path under the remote vault root."""
    if not isinstance(rel_path, str) or not rel_path:
        raise SyncPathError("artifact path must be a non-empty string")
    if (
        "\x00" in rel_path
        or "\\" in rel_path
        or "?" in rel_path
        or "#" in rel_path
        or "%" in rel_path
        or "://" in rel_path
        or rel_path.startswith("/")
        or rel_path.endswith("/")
    ):
        raise SyncPathError(f"invalid artifact path: {rel_path!r}")
    for seg in rel_path.split("/"):
        if seg in ("", ".", "..") or seg.endswith("."):
            raise SyncPathError(f"invalid artifact path segment {seg!r} in {rel_path!r}")
        if not _SAFE_ARTIFACT_SEG_RE.fullmatch(seg):
            raise SyncPathError(f"artifact path segment fails whitelist {seg!r} in {rel_path!r}")
        if is_cross_platform_reserved_segment(seg):
            raise SyncPathError(f"artifact path uses reserved segment {seg!r} in {rel_path!r}")
    if expected_prefix and not rel_path.startswith(expected_prefix):
        raise SyncPathError(
            f"artifact path {rel_path!r} escapes expected prefix {expected_prefix!r}"
        )
    return rel_path


# ------------------------------------------------------------------ primitives


def _pack_u32(buf: bytearray, value: int) -> None:
    buf += struct.pack("<I", value)


def _pack_str(buf: bytearray, text: str) -> None:
    raw = text.encode("utf-8")
    _pack_u32(buf, len(raw))
    buf += raw


def _read_u32(raw: memoryview, pos: int) -> tuple[int, int]:
    if pos + 4 > len(raw):
        raise SyncCodecError("truncated uint32 field")
    (val,) = struct.unpack_from("<I", raw, pos)
    return int(val), pos + 4


def _read_str(raw: memoryview, pos: int) -> tuple[str, int]:
    length, pos = _read_u32(raw, pos)
    if pos + length > len(raw):
        raise SyncCodecError("truncated string field")
    try:
        text = bytes(raw[pos : pos + length]).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SyncCodecError(f"invalid UTF-8 string: {exc}") from exc
    return text, pos + length


def _decompress_bounded_bytes(data: bytes, max_bytes: int) -> bytes:
    engine = zlib.decompressobj()
    out = bytearray()
    view = memoryview(data)
    offset = 0
    try:
        while offset < len(view):
            block = bytes(view[offset : offset + _DECOMPRESS_BLOCK])
            offset += len(block)
            remaining = max_bytes - len(out)
            if remaining <= 0:
                raise SyncCodecError(f"decompressed payload exceeds {max_bytes} byte limit")
            out += engine.decompress(block, remaining)
            if engine.unconsumed_tail:
                raise SyncCodecError(f"decompressed payload exceeds {max_bytes} byte limit")
        out += engine.flush()
    except zlib.error as exc:
        raise SyncCodecError(f"zlib decompression failed: {exc}") from exc
    if len(out) > max_bytes:
        raise SyncCodecError(f"decompressed payload exceeds {max_bytes} byte limit")
    return bytes(out)


def _decompress_bounded_file(path: Path, max_bytes: int) -> bytes:
    engine = zlib.decompressobj()
    out = bytearray()
    try:
        with path.open("rb") as src:
            while True:
                block = src.read(_DECOMPRESS_BLOCK)
                if not block:
                    break
                remaining = max_bytes - len(out)
                if remaining <= 0:
                    raise SyncCodecError(f"decompressed payload exceeds {max_bytes} byte limit")
                out += engine.decompress(block, remaining)
                if engine.unconsumed_tail:
                    raise SyncCodecError(f"decompressed payload exceeds {max_bytes} byte limit")
        out += engine.flush()
    except (OSError, zlib.error) as exc:
        raise SyncCodecError(f"failed to decompress {path.name}: {exc}") from exc
    if len(out) > max_bytes:
        raise SyncCodecError(f"decompressed payload exceeds {max_bytes} byte limit")
    return bytes(out)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_nonneg_int(val: Any, label: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise SyncCodecError(f"{label} must be a non-negative integer, got {val!r}")
    return val


def _check_finite_float(val: Any, label: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SyncCodecError(f"{label} must be numeric, got {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise SyncCodecError(f"{label} must be finite, got {val!r}")
    return out


# ------------------------------------------------------------------ float16 vectors


def encode_f16_vector(vec: Sequence[float] | array, *, expected_dim: int | None = None) -> bytes:
    """Validate and encode one embedding vector as little-endian IEEE 754 ``float16``."""
    try:
        raw_values = list(vec)
    except TypeError as exc:
        raise SyncCodecError("vector must be a numeric sequence") from exc
    dim = len(raw_values)
    if dim <= 0:
        raise SyncCodecError("vector must not be empty")
    if expected_dim is not None and dim != expected_dim:
        raise SyncCodecError(f"vector dimension mismatch: expected {expected_dim}, got {dim}")
    checked: list[float] = []
    for value in raw_values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SyncCodecError(f"vector element must be numeric (not bool), got {value!r}")
        num = float(value)
        if not math.isfinite(num):
            raise SyncCodecError("vector contains NaN or Inf")
        if abs(num) > _F16_MAX:
            raise SyncCodecError(f"vector element exceeds float16 max ({_F16_MAX}): {num}")
        checked.append(num)
    norm = math.hypot(*checked)
    if not math.isfinite(norm) or norm <= 0.0:
        raise SyncCodecError("vector has zero or non-finite norm")
    try:
        packed = struct.pack(f"<{dim}e", *checked)
    except (OverflowError, struct.error) as exc:
        raise SyncCodecError(f"float16 pack overflow: {exc}") from exc
    # Guard against extreme subnormal underflow collapsing an entire vector to zero.
    unpacked = struct.unpack(f"<{dim}e", packed)
    if not all(math.isfinite(x) for x in unpacked) or math.hypot(*unpacked) <= 0.0:
        raise SyncCodecError("vector underflowed to zero or non-finite in float16")
    return packed


def decode_f16_vector(raw: bytes | memoryview, dim: int) -> array:
    """Decode little-endian IEEE 754 ``float16`` bytes back to a validated ``float32`` array."""
    if dim <= 0:
        raise SyncCodecError(f"invalid vector dimension: {dim}")
    expected_bytes = dim * 2
    if len(raw) != expected_bytes:
        raise SyncCodecError(f"float16 payload length mismatch: expected {expected_bytes}, got {len(raw)}")
    try:
        values = struct.unpack(f"<{dim}e", raw)
    except struct.error as exc:
        raise SyncCodecError(f"float16 unpack failed: {exc}") from exc
    if not all(math.isfinite(v) for v in values):
        raise SyncCodecError("decoded float16 vector contains NaN or Inf")
    if math.hypot(*values) <= 0.0:
        raise SyncCodecError("decoded float16 vector has zero norm")
    return array(_EMB_DTYPE, values)


# ------------------------------------------------------------------ chunk helpers


def _pack_chunks_map(buf: bytearray, files: Mapping[str, tuple[str, Sequence[Chunk]]]) -> None:
    check_case_collisions(files.keys())
    norm_entries: list[tuple[str, str, Sequence[Chunk]]] = []
    for source, (signature, chunks) in files.items():
        norm_source = validate_sync_source(source)
        norm_entries.append((norm_source, str(signature), chunks))
    norm_entries.sort(key=lambda item: item[0])
    _pack_u32(buf, len(norm_entries))
    for norm_source, signature, chunks in norm_entries:
        _pack_str(buf, norm_source)
        _pack_str(buf, signature)
        _pack_u32(buf, len(chunks))
        for chunk in chunks:
            _pack_str(buf, str(chunk.id))
            _pack_str(buf, str(chunk.content))
            _pack_str(buf, str(chunk.title))
            _pack_str(buf, json.dumps(chunk.metadata, ensure_ascii=False, sort_keys=True))


def _unpack_chunks_map(raw: memoryview, pos: int) -> tuple[dict[str, tuple[str, list[Chunk]]], int]:
    file_count, pos = _read_u32(raw, pos)
    files: dict[str, tuple[str, list[Chunk]]] = {}
    for _ in range(file_count):
        raw_source, pos = _read_str(raw, pos)
        source = validate_sync_source(raw_source)
        signature, pos = _read_str(raw, pos)
        chunk_count, pos = _read_u32(raw, pos)
        chunks: list[Chunk] = []
        for _ in range(chunk_count):
            chunk_id, pos = _read_str(raw, pos)
            content, pos = _read_str(raw, pos)
            title, pos = _read_str(raw, pos)
            meta_str, pos = _read_str(raw, pos)
            try:
                metadata = json.loads(meta_str)
            except json.JSONDecodeError as exc:
                raise SyncCodecError(f"invalid chunk metadata JSON: {exc}") from exc
            if not isinstance(metadata, dict):
                raise SyncCodecError("chunk metadata must be a JSON object")
            chunks.append(Chunk(chunk_id, content, source, title, metadata, embedding=None))
        files[source] = (signature, chunks)
    check_case_collisions(files.keys())
    return files, pos


# ------------------------------------------------------------------ VMSCB (base chunks)


def encode_base_chunks(
    meta: Mapping[str, Any],
    files: Mapping[str, tuple[str, Sequence[Chunk]]],
) -> bytes:
    """Serialize vector-free base chunks into zlib-compressed ``VMSCB`` v1 bytes."""
    buf = bytearray(_BASE_CHUNKS_MAGIC)
    buf += struct.pack("<B", _BASE_CHUNKS_VERSION)
    _pack_str(buf, json.dumps(dict(meta), ensure_ascii=False, sort_keys=True))
    _pack_chunks_map(buf, files)
    return zlib.compress(bytes(buf), 6)


def decode_base_chunks(
    data: bytes,
    *,
    max_decompressed_bytes: int = DEFAULT_BASE_MAX_DECOMPRESSED,
) -> tuple[dict[str, Any], dict[str, tuple[str, list[Chunk]]]]:
    """Decode ``VMSCB`` v1 bytes with strict decompression limit and path checks."""
    raw = _decompress_bounded_bytes(data, max_decompressed_bytes)
    if len(raw) <= len(_BASE_CHUNKS_MAGIC) or raw[: len(_BASE_CHUNKS_MAGIC)] != _BASE_CHUNKS_MAGIC:
        raise SyncCodecError("invalid VMSCB magic header")
    pos = len(_BASE_CHUNKS_MAGIC)
    version = raw[pos]
    pos += 1
    if version != _BASE_CHUNKS_VERSION:
        raise SyncCodecError(f"unsupported VMSCB version: {version}")
    view = memoryview(raw)
    meta_str, pos = _read_str(view, pos)
    try:
        meta = json.loads(meta_str)
    except json.JSONDecodeError as exc:
        raise SyncCodecError(f"invalid VMSCB meta JSON: {exc}") from exc
    if not isinstance(meta, dict):
        raise SyncCodecError("VMSCB meta must be a JSON object")
    files, pos = _unpack_chunks_map(view, pos)
    if pos != len(view):
        raise SyncCodecError("trailing unexpected bytes in VMSCB payload")
    return meta, files


def dump_base_chunks(path: Path, meta: Mapping[str, Any], files: Mapping[str, tuple[str, Sequence[Chunk]]]) -> None:
    _atomic_write_bytes(Path(path), encode_base_chunks(meta, files))


def load_base_chunks(
    path: Path,
    *,
    max_decompressed_bytes: int = DEFAULT_BASE_MAX_DECOMPRESSED,
) -> tuple[dict[str, Any], dict[str, tuple[str, list[Chunk]]]]:
    raw = _decompress_bounded_file(Path(path), max_decompressed_bytes)
    if len(raw) <= len(_BASE_CHUNKS_MAGIC) or raw[: len(_BASE_CHUNKS_MAGIC)] != _BASE_CHUNKS_MAGIC:
        raise SyncCodecError("invalid VMSCB magic header")
    pos = len(_BASE_CHUNKS_MAGIC)
    version = raw[pos]
    pos += 1
    if version != _BASE_CHUNKS_VERSION:
        raise SyncCodecError(f"unsupported VMSCB version: {version}")
    view = memoryview(raw)
    meta_str, pos = _read_str(view, pos)
    try:
        meta = json.loads(meta_str)
    except json.JSONDecodeError as exc:
        raise SyncCodecError(f"invalid VMSCB meta JSON: {exc}") from exc
    if not isinstance(meta, dict):
        raise SyncCodecError("VMSCB meta must be a JSON object")
    files, pos = _unpack_chunks_map(view, pos)
    if pos != len(view):
        raise SyncCodecError("trailing unexpected bytes in VMSCB payload")
    return meta, files


# ------------------------------------------------------------------ VMSCF (raw float16 vectors)


def encode_base_vectors(
    vectors: Mapping[str, Sequence[float] | array],
    dimension: int,
) -> bytes:
    """Serialize vectors as raw (uncompressed) ``VMSCF`` v1 IEEE 754 ``float16``."""
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
        raise SyncCodecError(f"dimension must be a positive integer, got {dimension!r}")
    buf = bytearray(_BASE_VECTORS_MAGIC)
    buf += struct.pack("<B", _BASE_VECTORS_VERSION)
    _pack_u32(buf, dimension)
    _pack_u32(buf, len(vectors))
    for chunk_id in sorted(vectors):
        _pack_str(buf, str(chunk_id))
        buf += encode_f16_vector(vectors[chunk_id], expected_dim=dimension)
    return bytes(buf)


def decode_base_vectors(
    data: bytes,
    *,
    expected_dimension: int | None = None,
) -> tuple[int, dict[str, array]]:
    """Decode raw ``VMSCF`` v1 bytes into ``(dimension, {chunk_id: float32 array})``."""
    if len(data) < len(_BASE_VECTORS_MAGIC) + 9 or data[: len(_BASE_VECTORS_MAGIC)] != _BASE_VECTORS_MAGIC:
        raise SyncCodecError("invalid VMSCF magic header")
    pos = len(_BASE_VECTORS_MAGIC)
    version = data[pos]
    pos += 1
    if version != _BASE_VECTORS_VERSION:
        raise SyncCodecError(f"unsupported VMSCF version: {version}")
    view = memoryview(data)
    dimension, pos = _read_u32(view, pos)
    if dimension <= 0:
        raise SyncCodecError(f"invalid VMSCF dimension: {dimension}")
    if expected_dimension is not None and dimension != expected_dimension:
        raise SyncCodecError(
            f"VMSCF dimension mismatch: expected {expected_dimension}, got {dimension}"
        )
    count, pos = _read_u32(view, pos)
    byte_len = dimension * 2
    vectors: dict[str, array] = {}
    for _ in range(count):
        chunk_id, pos = _read_str(view, pos)
        if pos + byte_len > len(view):
            raise SyncCodecError("truncated VMSCF vector payload")
        vectors[chunk_id] = decode_f16_vector(view[pos : pos + byte_len], dimension)
        pos += byte_len
    if pos != len(view):
        raise SyncCodecError("trailing unexpected bytes in VMSCF payload")
    return dimension, vectors


# ------------------------------------------------------------------ manifest dataclasses


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    path: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, raw: Any, *, expected_prefix: str = "") -> "ArtifactRef":
        if not isinstance(raw, Mapping):
            raise SyncCodecError("artifact ref must be an object")
        path = validate_artifact_path(str(raw.get("path", "")), expected_prefix=expected_prefix)
        size = _check_nonneg_int(raw.get("size"), f"artifact({path}).size")
        sha = raw.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise SyncCodecError(f"artifact({path}).sha256 must be 64 lowercase hex chars")
        return cls(path=path, size=size, sha256=sha)


@dataclass(frozen=True, slots=True)
class VectorBaseRef:
    dimension: int
    count: int
    total_size: int
    total_sha256: str
    parts: tuple[ArtifactRef, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "count": self.count,
            "total_size": self.total_size,
            "total_sha256": self.total_sha256,
            "parts": [p.to_dict() for p in self.parts],
        }

    @classmethod
    def from_dict(cls, raw: Any, *, expected_prefix: str = "") -> "VectorBaseRef":
        if not isinstance(raw, Mapping):
            raise SyncCodecError("base.vectors must be an object")
        dimension = _check_nonneg_int(raw.get("dimension"), "base.vectors.dimension")
        if dimension <= 0:
            raise SyncCodecError("base.vectors.dimension must be >= 1")
        count = _check_nonneg_int(raw.get("count"), "base.vectors.count")
        total_size = _check_nonneg_int(raw.get("total_size"), "base.vectors.total_size")
        total_sha = raw.get("total_sha256")
        if not isinstance(total_sha, str) or not _SHA256_RE.fullmatch(total_sha):
            raise SyncCodecError("base.vectors.total_sha256 must be 64 lowercase hex chars")
        raw_parts = raw.get("parts")
        if not isinstance(raw_parts, list) or not raw_parts:
            raise SyncCodecError("base.vectors.parts must be a non-empty list")
        parts = tuple(ArtifactRef.from_dict(p, expected_prefix=expected_prefix) for p in raw_parts)
        if sum(p.size for p in parts) != total_size:
            raise SyncCodecError("base.vectors.total_size does not equal sum of part sizes")
        return cls(
            dimension=dimension,
            count=count,
            total_size=total_size,
            total_sha256=total_sha,
            parts=parts,
        )


@dataclass(frozen=True, slots=True)
class BaseManifest:
    chunks: ArtifactRef
    vectors: VectorBaseRef
    docstore: ArtifactRef | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "chunks": self.chunks.to_dict(),
            "vectors": self.vectors.to_dict(),
        }
        if self.docstore is not None:
            out["docstore"] = self.docstore.to_dict()
        return out

    @classmethod
    def from_dict(cls, raw: Any, *, expected_prefix: str = "") -> "BaseManifest":
        if not isinstance(raw, Mapping):
            raise SyncCodecError("base must be an object")
        chunks = ArtifactRef.from_dict(raw.get("chunks"), expected_prefix=expected_prefix)
        vectors = VectorBaseRef.from_dict(raw.get("vectors"), expected_prefix=expected_prefix)
        docstore_raw = raw.get("docstore")
        docstore = (
            ArtifactRef.from_dict(docstore_raw, expected_prefix=expected_prefix)
            if docstore_raw is not None
            else None
        )
        return cls(chunks=chunks, vectors=vectors, docstore=docstore)


@dataclass(frozen=True, slots=True)
class DeltaEntry:
    seq: int
    path: str
    size: int
    sha256: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "path": self.path,
            "size": self.size,
            "sha256": self.sha256,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Any, *, expected_prefix: str = "") -> "DeltaEntry":
        if not isinstance(raw, Mapping):
            raise SyncCodecError("delta entry must be an object")
        seq = _check_nonneg_int(raw.get("seq"), "delta.seq")
        if seq < 1:
            raise SyncCodecError("delta.seq must be >= 1")
        path = validate_artifact_path(str(raw.get("path", "")), expected_prefix=expected_prefix)
        size = _check_nonneg_int(raw.get("size"), f"delta({seq}).size")
        sha = raw.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise SyncCodecError(f"delta({seq}).sha256 must be 64 lowercase hex chars")
        created_at = _check_finite_float(raw.get("created_at", 0.0), f"delta({seq}).created_at")
        return cls(seq=seq, path=path, size=size, sha256=sha, created_at=created_at)


@dataclass(frozen=True, slots=True)
class PreviousEpochRef:
    epoch_id: str
    retired_at: float

    def to_dict(self) -> dict[str, Any]:
        return {"epoch_id": self.epoch_id, "retired_at": self.retired_at}

    @classmethod
    def from_dict(cls, raw: Any) -> "PreviousEpochRef":
        if not isinstance(raw, Mapping):
            raise SyncCodecError("previous_epoch must be an object")
        epoch_id = _validate_safe_id(raw.get("epoch_id"), "previous_epoch.epoch_id")
        retired_at = _check_finite_float(raw.get("retired_at"), "previous_epoch.retired_at")
        return cls(epoch_id=epoch_id, retired_at=retired_at)


@dataclass(frozen=True, slots=True)
class HeadManifest:
    remote_id: str
    epoch_id: str
    seq: int
    writer_id: str
    lease_until: float
    portable_vector_fingerprint: str
    chunks_fingerprint: Mapping[str, Any]
    base: BaseManifest
    deltas: tuple[DeltaEntry, ...] = ()
    previous_epoch: PreviousEpochRef | None = None
    format: str = SYNC_FORMAT
    format_version: int = SYNC_FORMAT_VERSION
    vector_encoding: str = "f16"
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        if self.format != SYNC_FORMAT or self.format_version != SYNC_FORMAT_VERSION:
            raise SyncCodecError(
                f"unsupported manifest format={self.format!r} version={self.format_version!r}"
            )
        _validate_safe_id(self.remote_id, "remote_id")
        _validate_safe_id(self.epoch_id, "epoch_id")
        _check_nonneg_int(self.seq, "seq")
        if self.vector_encoding != "f16":
            raise SyncCodecError(f"unsupported vector_encoding: {self.vector_encoding!r}")
        if not isinstance(self.portable_vector_fingerprint, str) or not self.portable_vector_fingerprint:
            raise SyncCodecError("portable_vector_fingerprint must be a non-empty string")
        if not isinstance(self.chunks_fingerprint, Mapping):
            raise SyncCodecError("chunks_fingerprint must be a mapping")
        if not isinstance(self.writer_id, str) or not self.writer_id:
            raise SyncCodecError("writer_id must be a non-empty string")
        _check_finite_float(self.lease_until, "lease_until")
        _check_finite_float(self.updated_at, "updated_at")
        epoch_prefix = f"epochs/{self.epoch_id}/"
        validate_artifact_path(self.base.chunks.path, expected_prefix=epoch_prefix)
        for part in self.base.vectors.parts:
            validate_artifact_path(part.path, expected_prefix=epoch_prefix)
        if self.base.docstore is not None:
            validate_artifact_path(self.base.docstore.path, expected_prefix=epoch_prefix)
        prev_seq = 0
        for delta in self.deltas:
            validate_artifact_path(delta.path, expected_prefix=epoch_prefix)
            if delta.seq <= prev_seq:
                raise SyncCodecError("deltas must be ordered with strictly ascending seq")
            if delta.seq > self.seq:
                raise SyncCodecError("delta.seq exceeds manifest seq")
            prev_seq = delta.seq

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "format": self.format,
            "format_version": self.format_version,
            "remote_id": self.remote_id,
            "epoch_id": self.epoch_id,
            "seq": self.seq,
            "vector_encoding": self.vector_encoding,
            "writer_id": self.writer_id,
            "lease_until": self.lease_until,
            "updated_at": self.updated_at,
            "portable_vector_fingerprint": self.portable_vector_fingerprint,
            "chunks_fingerprint": dict(self.chunks_fingerprint),
            "base": self.base.to_dict(),
            "deltas": [d.to_dict() for d in self.deltas],
        }
        if self.previous_epoch is not None:
            out["previous_epoch"] = self.previous_epoch.to_dict()
        return out

    def to_json_bytes(self) -> bytes:
        raw = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_HEAD_BYTES:
            raise SyncCodecError(f"head.json exceeds {MAX_HEAD_BYTES} byte limit ({len(raw)} bytes)")
        return raw

    @classmethod
    def from_json_bytes(cls, raw: bytes, *, expected_remote_id: str = "") -> "HeadManifest":
        if len(raw) > MAX_HEAD_BYTES:
            raise SyncCodecError(f"head.json exceeds {MAX_HEAD_BYTES} byte limit ({len(raw)} bytes)")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SyncCodecError(f"invalid head.json: {exc}") from exc
        if not isinstance(data, Mapping):
            raise SyncCodecError("head.json root must be an object")
        fmt = data.get("format")
        ver = data.get("format_version")
        if fmt != SYNC_FORMAT or ver != SYNC_FORMAT_VERSION or isinstance(ver, bool):
            raise SyncCodecError(f"unsupported head.json format={fmt!r} version={ver!r}")
        remote_id = _validate_safe_id(data.get("remote_id"), "remote_id")
        if expected_remote_id and remote_id != expected_remote_id:
            raise SyncCodecError(
                f"head.json remote_id mismatch: expected {expected_remote_id!r}, got {remote_id!r}"
            )
        epoch_id = _validate_safe_id(data.get("epoch_id"), "epoch_id")
        epoch_prefix = f"epochs/{epoch_id}/"
        seq = _check_nonneg_int(data.get("seq"), "seq")
        vec_enc = data.get("vector_encoding", "f16")
        writer_id = data.get("writer_id")
        lease_until = _check_finite_float(data.get("lease_until"), "lease_until")
        updated_at = _check_finite_float(data.get("updated_at", 0.0), "updated_at")
        portable_fp = data.get("portable_vector_fingerprint")
        chunks_fp = data.get("chunks_fingerprint")
        if not isinstance(chunks_fp, Mapping):
            raise SyncCodecError("head.json chunks_fingerprint must be a JSON object")
        base = BaseManifest.from_dict(data.get("base"), expected_prefix=epoch_prefix)
        raw_deltas = data.get("deltas", [])
        if not isinstance(raw_deltas, list):
            raise SyncCodecError("head.json deltas must be a list")
        deltas = tuple(DeltaEntry.from_dict(d, expected_prefix=epoch_prefix) for d in raw_deltas)
        prev_raw = data.get("previous_epoch")
        previous_epoch = PreviousEpochRef.from_dict(prev_raw) if prev_raw is not None else None
        return cls(
            format=fmt,
            format_version=ver,
            remote_id=remote_id,
            epoch_id=epoch_id,
            seq=seq,
            vector_encoding=str(vec_enc),
            writer_id=str(writer_id or ""),
            lease_until=lease_until,
            updated_at=updated_at,
            portable_vector_fingerprint=str(portable_fp or ""),
            chunks_fingerprint=chunks_fp,
            base=base,
            deltas=deltas,
            previous_epoch=previous_epoch,
        )


# ------------------------------------------------------------------ vector part split/join


def write_vector_parts(
    out_dir: Path,
    vectors: Mapping[str, Sequence[float] | array],
    dimension: int,
    *,
    stem: str = "base_vectors.f16",
    remote_prefix: str = "",
    part_size_bytes: int = DEFAULT_PART_SIZE_BYTES,
) -> tuple[list[tuple[Path, ArtifactRef]], str, int]:
    """Encode vectors as ``VMSCF`` and split into fixed-size immutable part files.

    Writes a single ``<stem>.bin`` when total size ``<= part_size_bytes`` (keeps
    request counts low on small/medium vaults), or ``<stem>.part000.bin``,
    ``<stem>.part001.bin``, ... when larger.
    """
    if isinstance(part_size_bytes, bool) or not isinstance(part_size_bytes, int) or part_size_bytes <= 0:
        raise SyncCodecError(f"part_size_bytes must be a positive integer, got {part_size_bytes!r}")
    payload = encode_base_vectors(vectors, dimension)
    total_size = len(payload)
    total_sha = _sha256_bytes(payload)
    dest_dir = Path(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    prefix = remote_prefix.strip("/")

    written: list[tuple[Path, ArtifactRef]] = []
    if total_size <= part_size_bytes:
        filename = f"{stem}.bin"
        local_path = dest_dir / filename
        _atomic_write_bytes(local_path, payload)
        remote_path = f"{prefix}/{filename}" if prefix else filename
        written.append((local_path, ArtifactRef(path=remote_path, size=total_size, sha256=total_sha)))
        return written, total_sha, total_size

    part_idx = 0
    for offset in range(0, total_size, part_size_bytes):
        chunk = payload[offset : offset + part_size_bytes]
        filename = f"{stem}.part{part_idx:03d}.bin"
        local_path = dest_dir / filename
        _atomic_write_bytes(local_path, chunk)
        remote_path = f"{prefix}/{filename}" if prefix else filename
        written.append(
            (local_path, ArtifactRef(path=remote_path, size=len(chunk), sha256=_sha256_bytes(chunk)))
        )
        part_idx += 1
    return written, total_sha, total_size


def read_vector_parts(
    part_paths: Sequence[Path],
    expected_parts: Sequence[ArtifactRef],
    *,
    expected_dimension: int | None = None,
    expected_total_sha256: str = "",
    max_total_bytes: int = DEFAULT_BASE_MAX_DECOMPRESSED,
) -> tuple[int, dict[str, array]]:
    """Verify per-part sizes/SHA-256, reassemble ``VMSCF``, and decode vectors."""
    if len(part_paths) != len(expected_parts) or not part_paths:
        raise SyncCodecError("vector part file count does not match manifest")
    joined = bytearray()
    total_digest = hashlib.sha256()
    for path, ref in zip(part_paths, expected_parts):
        part_digest = hashlib.sha256()
        part_size = 0
        try:
            with Path(path).open("rb") as src:
                while True:
                    block = src.read(_DECOMPRESS_BLOCK)
                    if not block:
                        break
                    part_size += len(block)
                    if len(joined) + len(block) > max_total_bytes:
                        raise SyncCodecError(f"vector parts exceed {max_total_bytes} byte limit")
                    part_digest.update(block)
                    total_digest.update(block)
                    joined.extend(block)
        except OSError as exc:
            raise SyncCodecError(f"failed to read vector part {path}: {exc}") from exc
        if part_size != ref.size:
            raise SyncCodecError(f"vector part size mismatch for {ref.path}: {part_size} != {ref.size}")
        if part_digest.hexdigest() != ref.sha256:
            raise SyncCodecError(f"vector part SHA-256 mismatch for {ref.path}")
    if expected_total_sha256 and total_digest.hexdigest() != expected_total_sha256:
        raise SyncCodecError("reassembled vector stream SHA-256 mismatch")
    return decode_base_vectors(bytes(joined), expected_dimension=expected_dimension)


# ------------------------------------------------------------------ VMSCD (delta)


@dataclass(slots=True)
class DeltaPayload:
    meta: dict[str, Any] = field(default_factory=dict)
    source_signatures: dict[str, str] = field(default_factory=dict)
    upsert_chunks: dict[str, list[Chunk]] = field(default_factory=dict)
    delete_sources: list[str] = field(default_factory=list)
    dimension: int = 0
    upsert_vectors: dict[str, array] = field(default_factory=dict)
    delete_vector_ids: list[str] = field(default_factory=list)


def encode_delta(
    *,
    meta: Mapping[str, Any] | None = None,
    source_signatures: Mapping[str, str] | None = None,
    upsert_chunks: Mapping[str, Sequence[Chunk]] | None = None,
    delete_sources: Sequence[str] | None = None,
    dimension: int = 0,
    upsert_vectors: Mapping[str, Sequence[float] | array] | None = None,
    delete_vector_ids: Sequence[str] | None = None,
) -> bytes:
    """Serialize an append-only ``VMSCD`` v1 delta (zlib level 6, ``f16`` vectors)."""
    sigs = {validate_sync_source(src): str(sig) for src, sig in (source_signatures or {}).items()}
    check_case_collisions(sigs.keys())
    deletes = sorted({validate_sync_source(src) for src in (delete_sources or ())})
    check_case_collisions(deletes)
    files_map: dict[str, tuple[str, Sequence[Chunk]]] = {}
    for src, chunks in (upsert_chunks or {}).items():
        norm = validate_sync_source(src)
        files_map[norm] = (sigs.get(norm, ""), chunks)
    check_case_collisions([*sigs.keys(), *files_map.keys(), *deletes])

    vecs = upsert_vectors or {}
    if vecs and (isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0):
        raise SyncCodecError("positive dimension is required when delta includes upsert_vectors")
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension < 0:
        raise SyncCodecError(f"invalid delta dimension: {dimension!r}")

    buf = bytearray(_DELTA_MAGIC)
    buf += struct.pack("<B", _DELTA_VERSION)
    _pack_str(buf, json.dumps(dict(meta or {}), ensure_ascii=False, sort_keys=True))
    _pack_u32(buf, len(sigs))
    for src in sorted(sigs):
        _pack_str(buf, src)
        _pack_str(buf, sigs[src])
    _pack_chunks_map(buf, files_map)
    _pack_u32(buf, len(deletes))
    for src in deletes:
        _pack_str(buf, src)
    _pack_u32(buf, dimension)
    _pack_u32(buf, len(vecs))
    for chunk_id in sorted(vecs):
        _pack_str(buf, str(chunk_id))
        buf += encode_f16_vector(vecs[chunk_id], expected_dim=dimension)
    del_ids = sorted({str(cid) for cid in (delete_vector_ids or ())})
    _pack_u32(buf, len(del_ids))
    for cid in del_ids:
        _pack_str(buf, cid)
    return zlib.compress(bytes(buf), 6)


def decode_delta(
    data: bytes,
    *,
    expected_dimension: int | None = None,
    max_decompressed_bytes: int = DEFAULT_DELTA_MAX_DECOMPRESSED,
) -> DeltaPayload:
    """Decode ``VMSCD`` v1 delta bytes with bounded decompression and strict checks."""
    raw = _decompress_bounded_bytes(data, max_decompressed_bytes)
    if len(raw) <= len(_DELTA_MAGIC) or raw[: len(_DELTA_MAGIC)] != _DELTA_MAGIC:
        raise SyncCodecError("invalid VMSCD magic header")
    pos = len(_DELTA_MAGIC)
    version = raw[pos]
    pos += 1
    if version != _DELTA_VERSION:
        raise SyncCodecError(f"unsupported VMSCD version: {version}")
    view = memoryview(raw)
    meta_str, pos = _read_str(view, pos)
    try:
        meta = json.loads(meta_str)
    except json.JSONDecodeError as exc:
        raise SyncCodecError(f"invalid VMSCD meta JSON: {exc}") from exc
    if not isinstance(meta, dict):
        raise SyncCodecError("VMSCD meta must be a JSON object")

    sig_count, pos = _read_u32(view, pos)
    source_signatures: dict[str, str] = {}
    for _ in range(sig_count):
        raw_src, pos = _read_str(view, pos)
        sig, pos = _read_str(view, pos)
        source_signatures[validate_sync_source(raw_src)] = sig

    files_map, pos = _unpack_chunks_map(view, pos)
    upsert_chunks = {src: chunks for src, (_sig, chunks) in files_map.items()}
    for src, (sig, _chunks) in files_map.items():
        if src not in source_signatures and sig:
            source_signatures[src] = sig

    del_count, pos = _read_u32(view, pos)
    delete_sources: list[str] = []
    for _ in range(del_count):
        raw_src, pos = _read_str(view, pos)
        delete_sources.append(validate_sync_source(raw_src))

    check_case_collisions([*source_signatures.keys(), *upsert_chunks.keys(), *delete_sources])

    dimension, pos = _read_u32(view, pos)
    vec_count, pos = _read_u32(view, pos)
    if vec_count > 0:
        if dimension <= 0:
            raise SyncCodecError("VMSCD contains vectors with non-positive dimension")
        if expected_dimension is not None and dimension != expected_dimension:
            raise SyncCodecError(
                f"VMSCD vector dimension mismatch: expected {expected_dimension}, got {dimension}"
            )
    upsert_vectors: dict[str, array] = {}
    byte_len = dimension * 2
    for _ in range(vec_count):
        chunk_id, pos = _read_str(view, pos)
        if pos + byte_len > len(view):
            raise SyncCodecError("truncated VMSCD vector payload")
        upsert_vectors[chunk_id] = decode_f16_vector(view[pos : pos + byte_len], dimension)
        pos += byte_len

    del_vec_count, pos = _read_u32(view, pos)
    delete_vector_ids: list[str] = []
    for _ in range(del_vec_count):
        cid, pos = _read_str(view, pos)
        delete_vector_ids.append(cid)

    if pos != len(view):
        raise SyncCodecError("trailing unexpected bytes in VMSCD payload")

    return DeltaPayload(
        meta=meta,
        source_signatures=source_signatures,
        upsert_chunks=upsert_chunks,
        delete_sources=delete_sources,
        dimension=dimension,
        upsert_vectors=upsert_vectors,
        delete_vector_ids=delete_vector_ids,
    )
