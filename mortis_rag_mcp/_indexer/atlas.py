"""Standalone guardrail helpers for transparent ``_atlas/`` Markdown clue pages.

Pure standard library module (Stage 4A) ready for Stage 4B wiring into
``config.py``, ``search.py``, ``fanout.py``, and ``server.py``:
- ``is_atlas_source``: POSIX+NFC normalized directory prefix matcher.
- ``inspect_atlas_provenance``: frontmatter ``sources`` / ``updated_at`` checks
  with strict redaction for exempted/ignored/hidden sources (never leaks paths).
- ``partition_atlas_chunks``: separates ``_atlas/`` chunks out of primary search
  results into compact ``atlas_hints`` so default reranking (including negative
  logits) and ``compact=True`` 4-key contracts stay unharmed.
"""

from __future__ import annotations

import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .._fs_utils import normalize_source_nfc
from .chunking import _INDEXABLE_TEXT_EXTS, frontmatter, is_frontmatter_exempt
from .models import _extract_snippet

ATLAS_SOURCE_NOTICE = "二手整理线索，非一手事实；若与原文冲突请以原文为准并修正"
_REDACTED_EXEMPT_WARNING = "引用的某来源当前已被豁免，无法核验是否过期"
_INVALID_SOURCE_WARNING = "引用的某来源路径非法或越出知识库范围，无法核验"
_BAD_UPDATED_AT_WARNING = "线索页 updated_at 格式无法解析，跳过更新时间比对"
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _safe_norm_nfc(value: str) -> str:
    try:
        return normalize_source_nfc(value)
    except ValueError:
        return ""


def _normalize_prefixes(prefixes: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for raw in prefixes:
        text = str(raw or "").replace("\\", "/").strip().strip("/")
        if not text:
            continue
        nfc = _safe_norm_nfc(text)
        if not nfc:
            continue
        dir_prefix = nfc + "/"
        if os.name == "nt":
            dir_prefix = dir_prefix.casefold()
        out.append(dir_prefix)
    return tuple(out)


def is_atlas_source(source: str, prefixes: tuple[str, ...] = ("_atlas/",)) -> bool:
    """Return True when ``source`` lies under any configured atlas directory prefix."""
    src_nfc = _safe_norm_nfc(source)
    if not src_nfc:
        return False
    cmp_src = src_nfc.casefold() if os.name == "nt" else src_nfc
    for p_dir in _normalize_prefixes(prefixes):
        if cmp_src.startswith(p_dir):
            return True
    return False


def _path_prefix_targets_atlas(path_prefix: str, prefixes: tuple[str, ...]) -> bool:
    cleaned = str(path_prefix or "").replace("\\", "/").strip().lstrip("/")
    if not cleaned:
        return False
    nfc = _safe_norm_nfc(cleaned.rstrip("/"))
    if not nfc:
        return False
    cmp_path = nfc.casefold() if os.name == "nt" else nfc
    for p_dir in _normalize_prefixes(prefixes):
        p_bare = p_dir.rstrip("/")
        if cmp_path == p_bare or cmp_path.startswith(p_dir):
            return True
    return False


def _parse_updated_at(raw: Any) -> tuple[float | None, bool]:
    """Parse ISO date/datetime or epoch number. Returns ``(epoch_or_none, parse_failed)``."""
    if raw is None or isinstance(raw, bool):
        return None, False
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            return None, True
        return val, False
    text = str(raw).strip().strip("'\"").strip()
    if not text:
        return None, False
    if _DATE_ONLY_RE.match(text):
        try:
            dt = datetime.strptime(text, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, microsecond=999999, tzinfo=timezone.utc
            )
            return dt.timestamp(), False
        except ValueError:
            return None, True
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp(), False
    except ValueError:
        return None, True


def _lookup_nfc(mapping: dict[str, Any], rel: str) -> Any:
    if rel in mapping:
        return mapping[rel]
    for k, v in mapping.items():
        if _safe_norm_nfc(k) == rel:
            return v
    return None


def _source_mtime(disk_path: Path | None, src_chunks: Any) -> float | None:
    if disk_path is not None:
        try:
            return float(os.stat(disk_path).st_mtime)
        except OSError:
            pass
    if src_chunks:
        mtimes = [
            float(c.metadata["mtime"])
            for c in src_chunks
            if isinstance(getattr(c, "metadata", None), dict)
            and isinstance(c.metadata.get("mtime"), (int, float))
            and not isinstance(c.metadata.get("mtime"), bool)
        ]
        if mtimes:
            return max(mtimes)
    return None


def inspect_atlas_provenance(owner: Any, source: str, content: str) -> dict[str, Any]:
    """Validate an ``_atlas/`` page's frontmatter ``sources`` and ``updated_at``.

    Security invariant: exempted/ignored/hidden source paths (``.vaultignore``,
    frontmatter ``rag: false``, or non-active ``doc_store`` visibility) MUST NEVER
    be echoed in ``stale_warnings``.
    """
    _ = source  # reserved for callers passing read source context
    warnings: list[str] = []
    seen_warnings: set[str] = set()

    def _add_warning(msg: str) -> None:
        if msg not in seen_warnings:
            seen_warnings.add(msg)
            warnings.append(msg)

    lines = (content or "").splitlines()
    fm_end, _, props = frontmatter(lines)
    if fm_end < 0 or not props:
        return {
            "layer": "atlas",
            "source_notice": ATLAS_SOURCE_NOTICE,
            "stale_warnings": warnings,
        }

    updated_epoch, bad_updated = _parse_updated_at(props.get("updated_at"))
    if bad_updated:
        _add_warning(_BAD_UPDATED_AT_WARNING)

    raw_sources = props.get("sources")
    if isinstance(raw_sources, str):
        cited = [raw_sources] if raw_sources.strip() else []
    elif isinstance(raw_sources, (list, tuple)):
        cited = [item for item in raw_sources if item is not None and not isinstance(item, bool)]
    else:
        cited = []

    if not cited:
        return {
            "layer": "atlas",
            "source_notice": ATLAS_SOURCE_NOTICE,
            "stale_warnings": warnings,
        }

    matcher = None
    matcher_fn = getattr(owner, "_ignore_matcher", None)
    if callable(matcher_fn):
        try:
            matcher = matcher_fn()
        except Exception:
            matcher = None

    docs: dict[str, Any] = {}
    docs_fn = getattr(owner, "_visible_documents", None)
    if callable(docs_fn):
        try:
            docs = docs_fn() or {}
        except Exception:
            docs = {}

    chunks_map: dict[str, Any] = getattr(owner, "_chunks", None) or {}
    vault_path_raw = getattr(owner, "vault_path", None)
    vault_root: Path | None = None
    if vault_path_raw is not None:
        try:
            vault_root = Path(vault_path_raw).expanduser().resolve()
        except OSError:
            vault_root = None

    is_cold = (
        not chunks_map
        and getattr(owner, "last_sync", None) is None
        and not getattr(owner, "_chunks_cache_loaded", False)
    )
    cfg = getattr(owner, "config", None)
    excl_keys = getattr(cfg, "exclude_frontmatter_keys", ()) if cfg is not None else ()
    excl_tags = getattr(cfg, "exclude_tags", ()) if cfg is not None else ()

    for item in cited:
        raw_entry = str(item).strip()
        if not raw_entry:
            continue
        rel = _safe_norm_nfc(raw_entry)
        if not rel:
            _add_warning(_INVALID_SOURCE_WARNING)
            continue

        # 1. Check .vaultignore / exclude_patterns (redacted warning).
        if matcher is not None:
            try:
                if matcher.is_ignored(rel)[0]:
                    _add_warning(_REDACTED_EXEMPT_WARNING)
                    continue
            except Exception:
                pass

        # 2. Check doc_store visibility (redacted warning for non-active docs).
        doc = _lookup_nfc(docs, rel)
        if doc is not None and str(getattr(doc, "visibility", "active")) != "active":
            _add_warning(_REDACTED_EXEMPT_WARNING)
            continue

        # 3. Resolve physical file safely inside vault.
        disk_path: Path | None = None
        disk_exists = False
        if vault_root is not None:
            try:
                candidate = (vault_root / rel).resolve()
                if candidate == vault_root or vault_root in candidate.parents:
                    disk_path = candidate
                    disk_exists = candidate.is_file()
                else:
                    _add_warning(_INVALID_SOURCE_WARNING)
                    continue
            except OSError:
                disk_path = None
                disk_exists = False

        src_chunks = _lookup_nfc(chunks_map, rel)
        suffix = Path(rel).suffix.lower()

        # 4. Physical text file absent from owner._chunks or indexed as [] (e.g. rag: false).
        if disk_exists and doc is None and not src_chunks and suffix in _INDEXABLE_TEXT_EXTS:
            if suffix in {".md", ".markdown"} and disk_path is not None:
                try:
                    src_lines = disk_path.read_text(encoding="utf-8-sig").splitlines()
                    _, s_tags, s_props = frontmatter(src_lines)
                    if is_frontmatter_exempt(s_tags, s_props, excl_keys, excl_tags)[0]:
                        _add_warning(_REDACTED_EXEMPT_WARNING)
                        continue
                except Exception:
                    pass
            if src_chunks is None and not is_cold:
                _add_warning(_REDACTED_EXEMPT_WARNING)
                continue

        # 5. Missing/deleted source.
        if not disk_exists and not src_chunks and doc is None:
            _add_warning(f"⚠️ 引用的《{rel}》已不存在或已删除，本线索可能过期，请回读核验")
            continue

        # 6. Stale mtime vs updated_at (gracefully skipped if updated_at/mtime missing).
        if updated_epoch is not None and disk_exists:
            src_mtime = _source_mtime(disk_path, src_chunks)
            if src_mtime is not None and src_mtime > updated_epoch:
                mtime_date = datetime.fromtimestamp(src_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
                _add_warning(
                    f"⚠️ 引用的《{rel}》已于 {mtime_date} 更新，本线索可能过期，请回读核验"
                )

    return {
        "layer": "atlas",
        "source_notice": ATLAS_SOURCE_NOTICE,
        "stale_warnings": warnings,
    }


def partition_atlas_chunks(
    chunks: Sequence[Any],
    *,
    prefixes: tuple[str, ...] = ("_atlas/",),
    path_prefix: str = "",
    max_hints: int = 3,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Split ``_atlas/`` chunks out of primary results into compact ``atlas_hints``.

    When ``path_prefix`` explicitly targets an atlas prefix, returns all chunks
    in-place with ``atlas_hints = []``.
    """
    if _path_prefix_targets_atlas(path_prefix, prefixes):
        return list(chunks), []

    primary: list[Any] = []
    hints: list[dict[str, Any]] = []
    seen_sources: set[str] = set()
    limit = max(0, int(max_hints))

    for chunk in chunks:
        src = getattr(chunk, "source", "")
        if not is_atlas_source(src, prefixes):
            primary.append(chunk)
            continue
        if len(hints) >= limit:
            continue
        key = _safe_norm_nfc(src) or src
        if key in seen_sources:
            continue
        seen_sources.add(key)
        meta = getattr(chunk, "metadata", None) or {}
        start_line = int(meta.get("start_line", 1))
        end_line = int(meta.get("end_line", start_line))
        hints.append(
            {
                "source": src,
                "heading": meta.get("heading", getattr(chunk, "title", "")),
                "lines": [start_line, end_line],
                "snippet": _extract_snippet(getattr(chunk, "content", ""), None, max_len=100),
            }
        )

    return primary, hints
