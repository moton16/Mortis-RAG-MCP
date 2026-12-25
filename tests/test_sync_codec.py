from __future__ import annotations

from array import array
import hashlib
import json
import math
import unicodedata
import zlib

import pytest

from mortis_rag_mcp._indexer.models import Chunk
from mortis_rag_mcp._indexer.sync_codec import (
    ArtifactRef,
    BaseManifest,
    DeltaEntry,
    HeadManifest,
    PreviousEpochRef,
    SYNC_FORMAT,
    SYNC_FORMAT_VERSION,
    SyncCodecError,
    SyncPathError,
    VectorBaseRef,
    check_case_collisions,
    decode_base_chunks,
    decode_base_vectors,
    decode_delta,
    decode_f16_vector,
    encode_base_chunks,
    encode_base_vectors,
    encode_delta,
    encode_f16_vector,
    read_vector_parts,
    validate_artifact_path,
    validate_sync_source,
    write_vector_parts,
)


def _sample_chunk(cid: str, source: str, text: str = "hello") -> Chunk:
    return Chunk(cid, text, source, "Title", {"start_line": 1, "end_line": 2, "chunk_index": 0}, embedding=None)


def test_f16_roundtrip_and_cosine_accuracy():
    vec = [0.6, -0.8, 0.0, 0.125]
    raw = encode_f16_vector(vec, expected_dim=4)
    assert len(raw) == 8
    decoded = decode_f16_vector(raw, 4)
    assert isinstance(decoded, array) and decoded.typecode == "f"
    dot = sum(a * b for a, b in zip(vec, decoded))
    cos = dot / (math.hypot(*vec) * math.hypot(*decoded))
    assert cos > 0.99999


@pytest.mark.parametrize(
    "bad_vec",
    [
        [],
        [True, 1.0],
        [float("nan"), 1.0],
        [float("inf"), 1.0],
        [-float("inf"), 1.0],
        [65505.0, 0.0],
        [-70000.0, 0.0],
        [0.0, 0.0],
        [1e-20, 0.0],  # underflows to zero in float16
        ["1.0", 0.0],
    ],
)
def test_f16_rejects_invalid_vectors(bad_vec):
    with pytest.raises(SyncCodecError):
        encode_f16_vector(bad_vec)


def test_base_chunks_roundtrip_and_decompression_bomb():
    meta = {"chunk_size": 1200, "chunker": 7}
    files = {"notes/a.md": ("sig-a", [_sample_chunk("c1", "notes/a.md", "内容 A" * 100)])}
    packed = encode_base_chunks(meta, files)
    dec_meta, dec_files = decode_base_chunks(packed)
    assert dec_meta == meta
    assert dec_files["notes/a.md"][0] == "sig-a"
    assert dec_files["notes/a.md"][1][0].content == "内容 A" * 100

    with pytest.raises(SyncCodecError, match="limit"):
        decode_base_chunks(packed, max_decompressed_bytes=64)

    with pytest.raises(SyncCodecError, match="magic"):
        decode_base_chunks(zlib.compress(b"BADMG\x01"))


def test_vector_parts_single_and_multipart_split_join(tmp_path):
    vecs = {f"c{i:03d}": [float((i % 7) + 1), -0.5, 0.25, 0.75] for i in range(50)}
    # Single file when total <= part_size_bytes
    single_dir = tmp_path / "single"
    parts, total_sha, total_size = write_vector_parts(
        single_dir, vecs, 4, remote_prefix="epochs/ep1", part_size_bytes=1024 * 1024
    )
    assert len(parts) == 1
    assert parts[0][1].path == "epochs/ep1/base_vectors.f16.bin"
    dim, decoded = read_vector_parts(
        [p for p, _ in parts],
        [r for _, r in parts],
        expected_dimension=4,
        expected_total_sha256=total_sha,
    )
    assert dim == 4 and set(decoded) == set(vecs)

    # Multi-part split when total > part_size_bytes
    multi_dir = tmp_path / "multi"
    parts_m, total_sha_m, total_size_m = write_vector_parts(
        multi_dir, vecs, 4, remote_prefix="epochs/ep1", part_size_bytes=200
    )
    assert len(parts_m) > 2
    assert total_sha_m == total_sha and total_size_m == total_size
    assert parts_m[0][1].path == "epochs/ep1/base_vectors.f16.part000.bin"
    dim_m, decoded_m = read_vector_parts(
        [p for p, _ in parts_m],
        [r for _, r in parts_m],
        expected_dimension=4,
        expected_total_sha256=total_sha_m,
    )
    assert dim_m == 4 and set(decoded_m) == set(vecs)

    # Tampering a part triggers SHA mismatch.
    bad_part = parts_m[0][0]
    raw = bytearray(bad_part.read_bytes())
    raw[-1] ^= 0xFF
    bad_part.write_bytes(bytes(raw))
    with pytest.raises(SyncCodecError, match="SHA-256"):
        read_vector_parts([p for p, _ in parts_m], [r for _, r in parts_m], expected_dimension=4)


def test_delta_roundtrip_and_bomb_limit():
    raw_delta = encode_delta(
        meta={"seq": 3, "epoch_id": "ep1"},
        source_signatures={"notes/new.md": "a" * 64},
        upsert_chunks={"notes/new.md": [_sample_chunk("c2", "notes/new.md", "delta text" * 50)]},
        delete_sources=["notes/old.md"],
        dimension=3,
        upsert_vectors={"c2": [1.0, 0.0, 0.0]},
        delete_vector_ids=["c_old"],
    )
    payload = decode_delta(raw_delta, expected_dimension=3)
    assert payload.meta == {"seq": 3, "epoch_id": "ep1"}
    assert payload.source_signatures["notes/new.md"] == "a" * 64
    assert payload.delete_sources == ["notes/old.md"]
    assert payload.delete_vector_ids == ["c_old"]
    assert list(payload.upsert_vectors["c2"]) == pytest.approx([1.0, 0.0, 0.0])

    with pytest.raises(SyncCodecError, match="dimension mismatch"):
        decode_delta(raw_delta, expected_dimension=4)
    with pytest.raises(SyncCodecError, match="limit"):
        decode_delta(raw_delta, max_decompressed_bytes=32)


def test_nfc_reserved_names_and_case_collisions():
    nfd = unicodedata.normalize("NFD", "café/笔记.md")
    nfc = unicodedata.normalize("NFC", "café/笔记.md")
    assert validate_sync_source(nfd) == nfc
    assert validate_sync_source("dir\\sub.md") == "dir/sub.md"

    for bad in ("CON.md", "sub/nul", "sub/aux.txt", "COM1/note.md", "../escape.md", "a/b.", "a/b?", "a/b:c.md"):
        with pytest.raises(SyncPathError):
            validate_sync_source(bad)

    with pytest.raises(SyncPathError, match="collision"):
        check_case_collisions(["Notes/Readme.md", "notes/readme.md"])
    check_case_collisions([nfd, nfc])  # Same canonical NFC path is not a collision.


def test_head_manifest_roundtrip_and_path_validation():
    sha = hashlib.sha256(b"x").hexdigest()
    manifest = HeadManifest(
        remote_id="main-vault",
        epoch_id="ep_20261224_a1",
        seq=2,
        writer_id="desktop-1",
        lease_until=1798095000.0,
        updated_at=1798094100.0,
        portable_vector_fingerprint="f" * 64,
        chunks_fingerprint={"chunker": 7, "chunk_size": 1200},
        base=BaseManifest(
            chunks=ArtifactRef("epochs/ep_20261224_a1/base_chunks.bin", 100, sha),
            vectors=VectorBaseRef(
                dimension=4,
                count=2,
                total_size=40,
                total_sha256=sha,
                parts=(
                    ArtifactRef("epochs/ep_20261224_a1/base_vectors.f16.part000.bin", 20, sha),
                    ArtifactRef("epochs/ep_20261224_a1/base_vectors.f16.part001.bin", 20, sha),
                ),
            ),
        ),
        deltas=(
            DeltaEntry(1, "epochs/ep_20261224_a1/deltas/000001_a.delta.bin", 50, sha, 1.0),
            DeltaEntry(2, "epochs/ep_20261224_a1/deltas/000002_b.delta.bin", 60, sha, 2.0),
        ),
        previous_epoch=PreviousEpochRef("ep_old", 100.0),
    )
    raw = manifest.to_json_bytes()
    parsed = HeadManifest.from_json_bytes(raw, expected_remote_id="main-vault")
    assert parsed == manifest
    assert parsed.format == SYNC_FORMAT and parsed.format_version == SYNC_FORMAT_VERSION

    # Remote ID mismatch rejected.
    with pytest.raises(SyncCodecError, match="remote_id mismatch"):
        HeadManifest.from_json_bytes(raw, expected_remote_id="other-vault")

    # Escaping artifact path rejected.
    bad = json.loads(raw.decode("utf-8"))
    bad["deltas"][0]["path"] = "epochs/other_epoch/deltas/000001.delta.bin"
    with pytest.raises(SyncPathError):
        HeadManifest.from_json_bytes(json.dumps(bad).encode("utf-8"))

    for bad_path in ("../x", "/abs/x", "epochs/ep1/a%20b", "epochs/ep1/a?b", "epochs/ep1/CON"):
        with pytest.raises(SyncPathError):
            validate_artifact_path(bad_path, expected_prefix="epochs/ep1/")

    # Oversized head.json rejected.
    with pytest.raises(SyncCodecError, match="limit"):
        HeadManifest.from_json_bytes(b" " * (1024 * 1024 + 1))
