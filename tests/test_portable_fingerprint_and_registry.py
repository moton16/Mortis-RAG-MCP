from __future__ import annotations

from types import SimpleNamespace

import pytest

from mortis_rag_mcp.embedding_capabilities import (
    portable_vector_fingerprint,
    portable_vector_spec,
    resolve_embedding_profile,
)
from mortis_rag_mcp.registry import REGISTRY_VERSION, VaultEntry, VaultRegistry, validate_remote_id


def _cfg(**overrides):
    base = dict(
        mode="external",
        model="BAAI/bge-m3",
        endpoint="https://api.siliconflow.cn/v1/embeddings",
        dimension=1024,
        send_dimensions=False,
        capability_profile="",
        client_slicing=False,
        adapter="openai_text",
        query_template="{text}",
        document_template="{text}",
        model_revision="",
        endpoint_revision="",
        preprocess_version="text-v1",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_portable_fingerprint_ignores_endpoint_and_host_details():
    desktop_local = resolve_embedding_profile(
        _cfg(
            endpoint="http://127.0.0.1:8000/v1/embeddings",
            endpoint_revision="local-vllm-2026",
            adapter="openai_text",
        )
    )
    laptop_cloud = resolve_embedding_profile(
        _cfg(
            endpoint="https://api.siliconflow.cn/v1/embeddings",
            endpoint_revision="sf-rev-9",
            adapter="openai",
        )
    )
    # Full local fingerprint still distinguishes endpoints.
    assert desktop_local.fingerprint != laptop_cloud.fingerprint
    # Portable sync fingerprint matches across hosts/endpoints.
    assert portable_vector_fingerprint(desktop_local) == portable_vector_fingerprint(laptop_cloud)
    spec = portable_vector_spec(desktop_local)
    for forbidden in ("endpoint", "endpoint_revision", "evidence_reference", "api_key", "adapter"):
        assert forbidden not in spec


def test_portable_fingerprint_detects_model_dim_template_and_alignment_changes():
    base = resolve_embedding_profile(_cfg())
    fp_base = portable_vector_fingerprint(base)

    variants = [
        resolve_embedding_profile(_cfg(model="custom-model", dimension=1024)),
        resolve_embedding_profile(_cfg(model="custom-model", dimension=768)),
        resolve_embedding_profile(_cfg(model_revision="rev2")),
        resolve_embedding_profile(_cfg(query_template="query: {text}")),
        resolve_embedding_profile(_cfg(document_template="doc: {text}")),
        resolve_embedding_profile(_cfg(preprocess_version="text-v2")),
        resolve_embedding_profile(_cfg(media_modalities=("image",), media_alignment_space_id="space-a")),
    ]
    for other in variants:
        assert portable_vector_fingerprint(other) != fp_base


def test_registry_v4_to_v5_migration_and_remote_id_roundtrip(tmp_path):
    assert REGISTRY_VERSION == 5
    reg_path = tmp_path / "vaults.toml"
    reg_path.write_text(
        'version = 4\n\n[[vaults]]\npath = "C:/Notes"\nname = "Notes"\nregistered_at = 1.0\n'
        'weight = 1.5\nsolo = false\ndescription = "Legacy v4"\n',
        encoding="utf-8",
    )
    reg = VaultRegistry(reg_path)
    entries = reg.load()
    assert len(entries) == 1
    assert entries[0].remote_id == ""
    assert entries[0].description == "Legacy v4"

    # Saving empty remote_id omits the key to keep vaults.toml clean.
    reg.save(entries)
    saved_text = reg_path.read_text(encoding="utf-8")
    assert "version = 5" in saved_text
    assert "remote_id" not in saved_text

    # Bind by display name, then verify persistence across fresh VaultRegistry instance.
    bound = reg.set_remote_id("Notes", "main-obsidian_01.v2")
    assert bound.remote_id == "main-obsidian_01.v2"
    reloaded = VaultRegistry(reg_path).load()
    assert reloaded[0].remote_id == "main-obsidian_01.v2"

    # Unbind by path.
    cleared = reg.set_remote_id("C:/Notes", "")
    assert cleared.remote_id == ""
    assert VaultRegistry(reg_path).load()[0].remote_id == ""


@pytest.mark.parametrize(
    "bad_id",
    [
        "../other",
        "a/b",
        "a\\b",
        "foo..bar",
        "foo.",
        "a%20b",
        "a?x=1",
        "a#frag",
        " leading",
        "trailing ",
        "has space",
        "ctrl\nchar",
        "-starts-with-dash",
        ".hidden",
        "CON",
        "nul.txt",
        "a" * 65,
    ],
)
def test_validate_remote_id_rejects_traversal_and_unsafe_names(bad_id):
    with pytest.raises(ValueError):
        validate_remote_id(bad_id, allow_empty=False)


def test_registry_dirty_remote_id_load_and_save_guard(tmp_path):
    reg_path = tmp_path / "vaults.toml"
    reg_path.write_text(
        'version = 5\n\n[[vaults]]\npath = "C:/Notes"\nname = "Notes"\nregistered_at = 1.0\n'
        'remote_id = "../../evil"\n',
        encoding="utf-8",
    )
    loaded = VaultRegistry(reg_path).load()
    assert loaded[0].remote_id == ""

    with pytest.raises(ValueError):
        VaultRegistry(reg_path).save(
            [VaultEntry(path="C:/Notes", name="Notes", registered_at=1.0, remote_id="../../evil")]
        )


def test_registry_set_remote_id_ambiguous_name_raises(tmp_path):
    reg = VaultRegistry(tmp_path / "vaults.toml")
    v1 = tmp_path / "v1"
    v2 = tmp_path / "v2"
    v1.mkdir()
    v2.mkdir()
    reg.add(v1, name="Shared")
    reg.add(v2, name="Shared")
    with pytest.raises(ValueError, match="ambiguous"):
        reg.set_remote_id("Shared", "remote-a")
