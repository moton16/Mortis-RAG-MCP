"""Query-time explicit alias resolver (frontmatter ``aliases`` + optional ``_glossary.md``).

Strictly whitelist-driven:
- Never treats arbitrary filenames in the vault as a global mention dictionary.
- Only builds from visible, active, non-exempt Markdown sources (never leaks
  ``rag: false`` / ``.vaultignore`` notes' aliases into global query expansion).
- Pure in-memory lazy cache, invalidated on sync/revoke/``invalidate_navigation_derived()``
  and glossary/visibility changes.
"""

from __future__ import annotations

import os
import re
import stat
import threading
from pathlib import Path
from typing import Any

from .._fs_utils import normalize_source_nfc
from .chunking import _FENCE_START_RE, frontmatter, is_frontmatter_exempt, strip_ignored_blocks

_PURE_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)?$")
_ASCII_ONLY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SENTENCE_END_CHARS = ("。", "！", "？", "!", "?", "；", ";")

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
        "have", "has", "had", "not", "but", "can", "will", "all", "any", "one",
        "two", "new", "use", "via", "per", "out", "now", "how", "who", "why",
        "的", "了", "是", "在", "有", "和", "就", "不", "人", "都", "一", "一个",
        "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看",
        "好", "自己", "这", "那", "我们", "你们", "他们", "什么", "怎么", "以及",
        "如果", "因为", "所以", "但是", "可以", "进行", "通过", "关于", "笔记",
        "总结", "文档", "记录", "目录", "索引",
    }
)


def _is_valid_term(term: str) -> bool:
    s = term.strip()
    if len(s) < 2 or len(s) > 40:
        return False
    if _PURE_NUMBER_RE.match(s):
        return False
    if s.lower() in _STOPWORDS:
        return False
    if any(ch in s for ch in _SENTENCE_END_CHARS):
        return False
    return True


def _clean_alias_list(items: list[str], *, max_per_group: int = 5) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        s = str(raw).strip().strip("'\"").strip()
        if not _is_valid_term(s):
            continue
        key = s.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= max_per_group + 1:
            break
    return out


def parse_glossary_text(text: str, *, max_per_group: int = 5) -> list[list[str]]:
    """Parse explicit ``Canonical: [a, b]`` / ``Canonical: a, b`` lines from ``_glossary.md``."""
    lines = text.splitlines()
    fm_end, _, _ = frontmatter(lines)
    body, _ = strip_ignored_blocks(lines[fm_end + 1 :])
    groups: list[list[str]] = []
    fence_char: str | None = None
    fence_len = 0

    for raw in body:
        fm = _FENCE_START_RE.match(raw)
        if fm:
            token = fm.group(1)
            ch, ln = token[0], len(token)
            if fence_char is None:
                fence_char, fence_len = ch, ln
                continue
            if ch == fence_char and ln >= fence_len:
                fence_char, fence_len = None, 0
                continue
        if fence_char is not None:
            continue
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        sep = ":" if ":" in line else ("：" if "：" in line else "")
        if not sep:
            continue
        # Use the earliest separator between ':' and '：' when both appear.
        idx_en = line.find(":")
        idx_cn = line.find("：")
        if idx_en != -1 and idx_cn != -1:
            idx = min(idx_en, idx_cn)
        else:
            idx = idx_en if idx_en != -1 else idx_cn
        canonical = line[:idx].strip().strip("'\"").strip()
        rhs = line[idx + 1 :].strip()
        if not _is_valid_term(canonical) or not rhs:
            continue
        if rhs.startswith("[") and rhs.endswith("]"):
            rhs = rhs[1:-1]
        raw_aliases = [part.strip() for part in rhs.replace("，", ",").split(",")]
        group = _clean_alias_list([canonical, *raw_aliases], max_per_group=max_per_group)
        if len(group) >= 2:
            groups.append(group)
    return groups


def _file_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (int(info.st_mtime_ns), int(info.st_size), int(info.st_ctime_ns))


class AliasResolver:
    """Lazy in-memory explicit alias map for query-time expansion."""

    def __init__(self, max_per_group: int = 5) -> None:
        self._max_per_group = max(1, int(max_per_group))
        self._lock = threading.RLock()
        self._revision = 0
        self._built_key: tuple[Any, ...] | None = None
        self._term_to_groups: dict[str, list[list[str]]] = {}
        self._terms_by_len: list[tuple[str, str]] = []

    def invalidate(self) -> None:
        with self._lock:
            self._revision += 1
            self._built_key = None
            self._term_to_groups = {}
            self._terms_by_len = []

    def _current_key(self, owner: Any) -> tuple[Any, ...]:
        nav_cfg = getattr(owner.config, "navigation", None)
        glossary_name = getattr(nav_cfg, "glossary_filename", "_glossary.md") or ""
        glossary_sig = None
        if glossary_name:
            try:
                gpath = (owner.vault_path / glossary_name).resolve()
                root = owner.vault_path.resolve()
                if gpath == root or root in gpath.parents:
                    glossary_sig = _file_sig(gpath)
            except OSError:
                glossary_sig = None
        ignore_sig = None
        if hasattr(owner, "_ignore_file_signature"):
            try:
                ignore_sig = owner._ignore_file_signature()
            except Exception:
                ignore_sig = None
        doc_epoch = 0
        try:
            store = owner._existing_document_store()
            if store is not None:
                doc_epoch = int(store.documents_epoch)
        except Exception:
            doc_epoch = -1
        return (self._revision, glossary_name, glossary_sig, ignore_sig, doc_epoch)

    def _ensure_built(self, owner: Any, visible_chunks: Any = None) -> None:
        key = self._current_key(owner)
        with self._lock:
            if self._built_key == key:
                return
            term_to_groups: dict[str, list[list[str]]] = {}
            display_by_cf: dict[str, str] = {}

            def _register_group(raw_group: list[str]) -> None:
                cleaned = _clean_alias_list(raw_group, max_per_group=self._max_per_group)
                if len(cleaned) < 2:
                    return
                for term in cleaned:
                    cf = term.casefold()
                    display_by_cf.setdefault(cf, term)
                    existing = term_to_groups.setdefault(cf, [])
                    if cleaned not in existing:
                        existing.append(cleaned)

            # 1. Explicit frontmatter aliases from visible, active Markdown chunks only.
            # Reuse caller-supplied visible_chunks when available to avoid an extra
            # full-vault _filter_visible_chunks() / is_ignored pass (issue #15).
            source_chunks = visible_chunks if visible_chunks is not None else owner.all_chunks()
            seen_sources: set[str] = set()
            for chunk in source_chunks:
                src = chunk.source
                if src in seen_sources:
                    continue
                if not src.lower().endswith((".md", ".markdown")):
                    continue
                raw_aliases = chunk.metadata.get("aliases")
                if not raw_aliases:
                    continue
                seen_sources.add(src)
                try:
                    src_nfc = normalize_source_nfc(src)
                    stem = Path(src_nfc).stem
                except ValueError:
                    stem = Path(src).stem
                _register_group([stem, *[str(a) for a in raw_aliases]])

            # 2. Optional explicit glossary file (must stay inside vault & not be ignored/exempt).
            glossary_name = key[1]
            if glossary_name and key[2] is not None:
                try:
                    gpath = (owner.vault_path / glossary_name).resolve()
                    root = owner.vault_path.resolve()
                    rel = normalize_source_nfc(gpath.relative_to(root).as_posix())
                    matcher = owner._ignore_matcher()
                    if not matcher.is_ignored(rel)[0]:
                        text = gpath.read_text(encoding="utf-8-sig")
                        lines = text.splitlines()
                        _, tags, props = frontmatter(lines)
                        exempt, _ = is_frontmatter_exempt(
                            tags,
                            props,
                            getattr(owner.config, "exclude_frontmatter_keys", ()),
                            getattr(owner.config, "exclude_tags", ()),
                        )
                        if not exempt:
                            for group in parse_glossary_text(text, max_per_group=self._max_per_group):
                                _register_group(group)
                except Exception:
                    pass

            terms_by_len = sorted(
                ((cf, display) for cf, display in display_by_cf.items()),
                key=lambda item: (-len(item[0]), item[0]),
            )
            self._term_to_groups = term_to_groups
            self._terms_by_len = terms_by_len
            self._built_key = key

    def expand_query(
        self,
        owner: Any,
        query: str,
        *,
        max_expansions: int = 5,
        visible_chunks: Any = None,
    ) -> dict[str, list[str]]:
        """Expand query terms using the explicit visible alias map.

        Returns ``{matched_term: [expansion1, ...]}``; empty dict when no alias fires.
        """
        q = (query or "").strip()
        if not q or max_expansions <= 0:
            return {}
        nav_cfg = getattr(owner.config, "navigation", None)
        if nav_cfg is not None and (
            not getattr(nav_cfg, "enabled", True)
            or not getattr(nav_cfg, "alias_expansion_enabled", True)
        ):
            return {}
        self._ensure_built(owner, visible_chunks=visible_chunks)
        with self._lock:
            if not self._terms_by_len:
                return {}
            q_cf = q.casefold()
            result: dict[str, list[str]] = {}
            added_cf: set[str] = set()
            total_added = 0

            for cf, display in self._terms_by_len:
                if total_added >= max_expansions:
                    break
                if _ASCII_ONLY_RE.match(cf):
                    if not re.search(rf"\b{re.escape(cf)}\b", q_cf):
                        continue
                else:
                    if cf not in q_cf:
                        continue
                expansions: list[str] = []
                for group in self._term_to_groups.get(cf, ()):
                    for member in group:
                        m_cf = member.casefold()
                        if m_cf == cf or m_cf in added_cf or m_cf in q_cf:
                            continue
                        if _ASCII_ONLY_RE.match(m_cf) and re.search(rf"\b{re.escape(m_cf)}\b", q_cf):
                            continue
                        expansions.append(member)
                        added_cf.add(m_cf)
                        total_added += 1
                        if total_added >= max_expansions:
                            break
                    if total_added >= max_expansions:
                        break
                if expansions:
                    result[display] = expansions
            return result
