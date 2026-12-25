"""Per-vault derived link navigation index (outlinks, backlinks, broken links)
and read-only cross-file / cross-chapter semantic neighbor lookup.

Follows ``fts.py``'s proven sidecar SQLite pattern:
- ``journal_mode=WAL``, ``synchronous=NORMAL``, ``user_version=1``;
- Corruption auto-recovery with ``-wal``/``-shm`` sidecar unlink;
- Pure derived data: completely rebuildable from disk ``.md``/``.markdown`` files,
  never placed in ``doc_store`` or snapshot v2 archives, never touches
  ``Chunk.metadata`` or ``chunks.bin``.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import sqlite3
import threading
from pathlib import Path, PurePosixPath
from typing import Any, Collection, Iterable
from urllib.parse import unquote

from .._fs_utils import normalize_source_nfc
from ..fts import unlink_fts_sidecars
from .chunking import _FENCE_START_RE, frontmatter, strip_ignored_blocks
from .models import Chunk, _extract_snippet

_SCHEMA_VERSION = 1

_LINKS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS links(
  src_source TEXT NOT NULL,
  src_line INTEGER NOT NULL,
  raw_target TEXT NOT NULL,
  target_anchor TEXT NOT NULL DEFAULT '',
  link_kind TEXT NOT NULL,
  resolved_target TEXT NOT NULL DEFAULT '',
  context_snippet TEXT NOT NULL DEFAULT ''
)
"""

_LINKS_SRC_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_links_src ON links(src_source)"
_LINKS_RESOLVED_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_links_resolved ON links(resolved_target)"

_META_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
)
"""

_CORRUPTION_MARKERS = ("malformed", "not a database", "corrupt")

_WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\[\]\r\n]+)\]\]")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]\r\n]*\]\(\s*(<[^>\r\n]+>|[^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_EXTERNAL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_HTML_TABLE_OPEN_RE = re.compile(r"<\s*table\b", re.IGNORECASE)
_HTML_TABLE_CLOSE_RE = re.compile(r"</\s*table\s*>", re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")

_MD_LINK_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
_READABLE_SUFFIXES = (".md", ".markdown", ".txt")


def _is_corruption_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _CORRUPTION_MARKERS)


def unlink_links_sidecars(path: Path) -> bool:
    """Unlink a links SQLite file and its ``-wal``/``-shm`` sidecars cleanly."""
    return unlink_fts_sidecars(path)


def _nfc_casefold(value: str) -> str:
    return normalize_source_nfc(value).casefold() if value else ""


def _safe_norm_nfc(value: str) -> str:
    try:
        return normalize_source_nfc(value)
    except ValueError:
        return ""


def _stem_key(source: str) -> str:
    nfc = _safe_norm_nfc(source)
    if not nfc:
        return ""
    return Path(nfc).stem.casefold()


def parse_wikilink_expr(
    raw: str,
    known_sources: Collection[str],
    vault_path: Path | None = None,
) -> tuple[str, str | None]:
    """Parse ``[[Target]]`` / ``[[Target|Alias]]`` / ``[[Target#Heading]]`` syntax.

    Preserves note names that literally contain ``#`` (e.g. ``C#教程.md``) when
    either the file exists directly on disk or its stem is present in
    ``known_sources``. Returns ``(clean_target, anchor_or_none)``.
    """
    text = raw.strip()
    if text.startswith("[[") and text.endswith("]]"):
        inner = text[2:-2].strip()
    else:
        inner = text
    if "|" in inner:
        inner = inner.partition("|")[0].strip()
    if "#" not in inner:
        return inner, None
    inner_norm = inner.replace("\\", "/")
    known_stems = {Path(s).stem.casefold() for s in known_sources}
    direct_exists = False
    if vault_path is not None:
        try:
            direct_exists = (vault_path / inner_norm).resolve().is_file()
        except OSError:
            direct_exists = False
    if direct_exists or Path(inner_norm).stem.casefold() in known_stems:
        return inner, None
    note_part, _, head_part = inner.partition("#")
    anchor = head_part.strip() or None
    return note_part.strip(), anchor


def _build_source_indexes(
    known_sources: Collection[str],
) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]]]:
    """Build exact, casefolded-NFC, and stem lookup maps over visible sources."""
    exact_map: dict[str, str] = {}
    cf_map: dict[str, str] = {}
    stem_map: dict[str, list[str]] = {}
    for src in sorted(known_sources):
        nfc = _safe_norm_nfc(src)
        if not nfc:
            continue
        exact_map.setdefault(nfc, nfc)
        cf_map.setdefault(nfc.casefold(), nfc)
        stem = Path(nfc).stem.casefold()
        if stem:
            stem_map.setdefault(stem, []).append(nfc)
    return exact_map, cf_map, stem_map


def resolve_link_target(
    raw_target: str,
    src_source: str,
    known_sources: Collection[str],
    *,
    target_anchor: str = "",
    link_kind: str = "wikilink",
    _indexes: tuple[dict[str, str], dict[str, str], dict[str, list[str]]] | None = None,
) -> str:
    """Resolve an extracted wikilink or relative Markdown link to an NFC source path.

    Returns ``""`` for broken, external, escaping, or ambiguous targets (never guesses).
    """
    target = str(raw_target or "").strip()
    if not target:
        return ""
    exact_map, cf_map, stem_map = (
        _indexes if _indexes is not None else _build_source_indexes(known_sources)
    )

    if link_kind == "markdown":
        if target.startswith("#") or _EXTERNAL_SCHEME_RE.match(target):
            return ""
        decoded = unquote(target).replace("\\", "/").strip()
        if not decoded or decoded.startswith("/") or "\x00" in decoded:
            return ""
        src_nfc = _safe_norm_nfc(src_source)
        base_dir = PurePosixPath(src_nfc).parent.as_posix() if src_nfc else ""
        joined = decoded if not base_dir or base_dir == "." else f"{base_dir}/{decoded}"
        normed = posixpath.normpath(joined)
        rel = _safe_norm_nfc(normed)
        if not rel:
            return ""
        if rel in exact_map:
            return exact_map[rel]
        cf = rel.casefold()
        if cf in cf_map:
            return cf_map[cf]
        if not Path(rel).suffix:
            for sfx in _READABLE_SUFFIXES:
                cand = f"{rel}{sfx}"
                if cand in exact_map:
                    return exact_map[cand]
                if cand.casefold() in cf_map:
                    return cf_map[cand.casefold()]
        return ""

    # Wikilink resolution: mirror server.py:_kb_read F5b semantics.
    # If extraction split on '#', test literal filename containing '#' first (e.g. C#教程).
    candidates_to_try = [target]
    if target_anchor:
        candidates_to_try.insert(0, f"{target}#{target_anchor}")

    for cand_raw in candidates_to_try:
        clean = cand_raw.replace("\\", "/").strip()
        if not clean or "\x00" in clean:
            continue
        rel = _safe_norm_nfc(clean)
        if rel and rel in exact_map:
            return exact_map[rel]
        if rel and rel.casefold() in cf_map:
            return cf_map[rel.casefold()]
        if "/" in clean:
            if rel and not Path(rel).suffix:
                for sfx in _READABLE_SUFFIXES:
                    with_sfx = f"{rel}{sfx}"
                    if with_sfx in exact_map:
                        return exact_map[with_sfx]
                    if with_sfx.casefold() in cf_map:
                        return cf_map[with_sfx.casefold()]
            continue
        # Bare short name without slash: match unique stem (casefold).
        stem = Path(clean).stem.casefold()
        if not stem:
            continue
        # Normalize NFC for stem comparison across macOS/Windows.
        nfc_stem = _safe_norm_nfc(stem) or stem
        matches = stem_map.get(nfc_stem.casefold(), [])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            # Ambiguous -> leave unresolved instead of guessing.
            return ""
    return ""


def _make_context_snippet(line: str, start: int, end: int, max_len: int = 72) -> str:
    clean = " ".join(line.split())
    if not clean:
        return ""
    if len(clean) <= max_len:
        return clean
    anchor = " ".join(line[start:end].split())
    pos = clean.find(anchor) if anchor else -1
    if pos == -1:
        return clean[:max_len].rstrip() + "..."
    half = max_len // 2
    s = max(0, pos - half)
    e = min(len(clean), s + max_len)
    if e - s < max_len:
        s = max(0, e - max_len)
    prefix = "..." if s > 0 else ""
    suffix = "..." if e < len(clean) else ""
    return f"{prefix}{clean[s:e].strip()}{suffix}"


def _mask_inline_code_and_comments(line: str) -> str:
    """Replace inline HTML comments and inline code spans with spaces to preserve offsets."""
    masked = _HTML_COMMENT_RE.sub(lambda m: " " * len(m.group(0)), line)
    return _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), masked)


def extract_links(text: str, source: str) -> list[dict[str, Any]]:
    """Extract explicit wikilinks and relative Markdown links from a Markdown file.

    Skips frontmatter, ``<!-- rag-ignore -->`` blocks, fenced code blocks,
    inline code spans, HTML comments, HTML ``<table>...</table>`` blocks, and
    image embeds (``![[...]]`` / ``![...](...)``).
    """
    src_nfc = _safe_norm_nfc(source)
    if not src_nfc or not text:
        return []
    lines = text.splitlines()
    fm_end, _, _ = frontmatter(lines)
    body_start = fm_end + 1
    body, _ = strip_ignored_blocks(lines[body_start:])

    extracted: list[dict[str, Any]] = []
    fence_char: str | None = None
    fence_len = 0
    in_html_comment = False
    html_table_depth = 0

    for offset, raw_line in enumerate(body):
        line_no = body_start + offset + 1

        # Track multi-line HTML comments outside code fences.
        if fence_char is None:
            work = raw_line
            if in_html_comment:
                end_idx = work.find("-->")
                if end_idx == -1:
                    continue
                work = " " * (end_idx + 3) + work[end_idx + 3:]
                in_html_comment = False
            # Strip complete inline comments, check if a new unclosed comment begins.
            work = _HTML_COMMENT_RE.sub(lambda m: " " * len(m.group(0)), work)
            open_idx = work.find("<!--")
            if open_idx != -1:
                work = work[:open_idx]
                in_html_comment = True
        else:
            work = raw_line

        fm = _FENCE_START_RE.match(work)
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

        # Track HTML <table>...</table> blocks (never skip Markdown pipe tables).
        opens = len(_HTML_TABLE_OPEN_RE.findall(work))
        closes = len(_HTML_TABLE_CLOSE_RE.findall(work))
        if html_table_depth > 0 or opens > 0:
            html_table_depth = max(0, html_table_depth + opens - closes)
            continue

        masked = _mask_inline_code_and_comments(work)
        if "[[" not in masked and "](" not in masked:
            continue

        for match in _WIKILINK_RE.finditer(masked):
            inner = match.group(1).strip()
            if not inner:
                continue
            target_part = inner.partition("|")[0].strip()
            if not target_part:
                continue
            if "#" in target_part:
                raw_target, _, anchor = target_part.partition("#")
                raw_target = raw_target.strip()
                anchor = anchor.strip()
            else:
                raw_target = target_part
                anchor = ""
            if not raw_target:
                continue
            extracted.append(
                {
                    "src_source": src_nfc,
                    "src_line": line_no,
                    "raw_target": raw_target,
                    "target_anchor": anchor,
                    "link_kind": "wikilink",
                    "context_snippet": _make_context_snippet(raw_line, match.start(), match.end()),
                }
            )

        for match in _MD_LINK_RE.finditer(masked):
            href = match.group(1).strip()
            if href.startswith("<") and href.endswith(">"):
                href = href[1:-1].strip()
            if not href or href.startswith("#") or _EXTERNAL_SCHEME_RE.match(href):
                continue
            if "#" in href:
                raw_target, _, anchor = href.partition("#")
                raw_target = raw_target.strip()
                anchor = unquote(anchor.strip())
            else:
                raw_target = href
                anchor = ""
            if not raw_target:
                continue
            # Restrict Markdown relative links to text-note targets (or extensionless).
            decoded_target = unquote(raw_target).replace("\\", "/")
            suffix = Path(decoded_target).suffix.lower()
            if suffix and suffix not in _MD_LINK_SUFFIXES:
                continue
            extracted.append(
                {
                    "src_source": src_nfc,
                    "src_line": line_no,
                    "raw_target": raw_target,
                    "target_anchor": anchor,
                    "link_kind": "markdown",
                    "context_snippet": _make_context_snippet(raw_line, match.start(), match.end()),
                }
            )

    return extracted


class LinksIndex:
    """Per-vault derived links SQLite index. Thread-safe via internal RLock."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.last_error: str | None = None

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.execute(_LINKS_TABLE_SQL)
        conn.execute(_LINKS_SRC_INDEX_SQL)
        conn.execute(_LINKS_RESOLVED_INDEX_SQL)
        conn.execute(_META_TABLE_SQL)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(_SCHEMA_VERSION),),
        )
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _reset_and_unlink(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        unlink_links_sidecars(self.path)

    def _recover_from_corruption(self, exc: BaseException) -> None:
        self.last_error = f"Links database recovered from corruption: {exc}"
        self._reset_and_unlink()
        try:
            self._connect()
        except Exception:
            pass

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            for attempt in range(2):
                conn = sqlite3.connect(str(self.path), check_same_thread=False)
                try:
                    version_row = conn.execute("PRAGMA user_version").fetchone()
                    version = int(version_row[0]) if version_row else 0
                    has_tables = (
                        conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
                        ).fetchone()
                        is not None
                    )
                    if version != _SCHEMA_VERSION and has_tables:
                        if attempt == 0:
                            conn.close()
                            unlink_links_sidecars(self.path)
                            self.last_error = (
                                f"Links schema changed from user_version={version} "
                                f"to {_SCHEMA_VERSION} (rebuilt)"
                            )
                            continue
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    self._ensure_schema(conn)
                    conn.commit()
                    self._conn = conn
                    return conn
                except sqlite3.DatabaseError as exc:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    if attempt == 0 and _is_corruption_error(exc):
                        unlink_links_sidecars(self.path)
                        self.last_error = f"Links database recovered from corruption: {exc}"
                        continue
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    raise
                except Exception as exc:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    raise
        return self._conn

    @property
    def available(self) -> bool:
        with self._lock:
            try:
                conn = self._connect()
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='links'"
                ).fetchone()
                return row is not None
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                    if self._conn is not None:
                        try:
                            row = self._conn.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='links'"
                            ).fetchone()
                            return row is not None
                        except Exception as inner:
                            self.last_error = f"{type(inner).__name__}: {inner}"
                            return False
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                return False
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return False

    def count(self) -> int:
        with self._lock:
            try:
                return int(self._connect().execute("SELECT count(*) FROM links").fetchone()[0])
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                return 0
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return 0

    def has_any_links(self) -> bool:
        with self._lock:
            try:
                row = self._connect().execute("SELECT 1 FROM links LIMIT 1").fetchone()
                return row is not None
            except Exception:
                return False

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            try:
                conn = self._connect()
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                        (str(key), str(value)),
                    )
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            try:
                row = self._connect().execute(
                    "SELECT value FROM meta WHERE key = ?", (str(key),)
                ).fetchone()
                return str(row[0]) if row else None
            except Exception:
                return None

    def upsert_source(self, source: str, links: Iterable[dict[str, Any]]) -> None:
        self.upsert_sources(((source, links),))

    def upsert_sources(self, mapping: Any) -> None:
        items = list(mapping.items()) if hasattr(mapping, "items") else list(mapping)
        with self._lock:
            try:
                conn = self._connect()
                with conn:
                    for source, rows in items:
                        src_nfc = _safe_norm_nfc(source)
                        if not src_nfc:
                            continue
                        conn.execute("DELETE FROM links WHERE src_source = ?", (src_nfc,))
                        payload = [
                            (
                                src_nfc,
                                int(item.get("src_line", 1)),
                                str(item.get("raw_target", "")),
                                str(item.get("target_anchor", "")),
                                str(item.get("link_kind", "wikilink")),
                                _safe_norm_nfc(str(item.get("resolved_target", "")))
                                if item.get("resolved_target")
                                else "",
                                str(item.get("context_snippet", "")),
                            )
                            for item in rows
                            if item.get("raw_target")
                        ]
                        if payload:
                            conn.executemany(
                                "INSERT INTO links("
                                "src_source, src_line, raw_target, target_anchor, "
                                "link_kind, resolved_target, context_snippet"
                                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                                payload,
                            )
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"

    def delete_source(self, source: str) -> None:
        src_nfc = _safe_norm_nfc(source)
        if not src_nfc:
            return
        with self._lock:
            try:
                conn = self._connect()
                with conn:
                    conn.execute("DELETE FROM links WHERE src_source = ?", (src_nfc,))
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"

    def reconcile_targets(self, known_sources: Collection[str]) -> int:
        """Re-resolve all stored ``resolved_target`` values in one transaction."""
        indexes = _build_source_indexes(known_sources)
        with self._lock:
            try:
                conn = self._connect()
                distinct_rows = conn.execute(
                    "SELECT DISTINCT src_source, raw_target, target_anchor, link_kind, resolved_target "
                    "FROM links"
                ).fetchall()
                updates: list[tuple[str, str, str, str, str]] = []
                for src_source, raw_target, target_anchor, link_kind, old_resolved in distinct_rows:
                    new_resolved = resolve_link_target(
                        raw_target,
                        src_source,
                        known_sources,
                        target_anchor=target_anchor,
                        link_kind=link_kind,
                        _indexes=indexes,
                    )
                    if new_resolved != (old_resolved or ""):
                        updates.append((new_resolved, src_source, raw_target, target_anchor, link_kind))
                if updates:
                    with conn:
                        conn.executemany(
                            "UPDATE links SET resolved_target = ? "
                            "WHERE src_source = ? AND raw_target = ? AND target_anchor = ? AND link_kind = ?",
                            updates,
                        )
                return len(updates)
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                return 0
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return 0

    def get_outlinks(
        self,
        source: str,
        *,
        visible_sources: Collection[str],
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        src_nfc = _safe_norm_nfc(source)
        if not src_nfc or limit <= 0:
            return []
        visible_set = {_safe_norm_nfc(s) for s in visible_sources}
        if src_nfc not in visible_set:
            return []
        with self._lock:
            try:
                rows = self._connect().execute(
                    "SELECT resolved_target, target_anchor, src_line "
                    "FROM links WHERE src_source = ? AND resolved_target != '' "
                    "ORDER BY src_line, resolved_target",
                    (src_nfc,),
                ).fetchall()
            except Exception:
                return []
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for resolved, anchor, _line in rows:
            target_nfc = _safe_norm_nfc(resolved)
            if not target_nfc or target_nfc == src_nfc or target_nfc not in visible_set:
                continue
            key = (target_nfc, anchor or "")
            if key in seen:
                continue
            seen.add(key)
            item: dict[str, Any] = {"source": target_nfc}
            if anchor:
                item["heading"] = anchor
            out.append(item)
            if len(out) >= limit:
                break
        return out

    def get_backlinks(
        self,
        source: str,
        *,
        visible_sources: Collection[str],
        limit: int = 5,
    ) -> tuple[list[dict[str, Any]], int]:
        src_nfc = _safe_norm_nfc(source)
        if not src_nfc:
            return [], 0
        visible_set = {_safe_norm_nfc(s) for s in visible_sources}
        if src_nfc not in visible_set:
            return [], 0
        with self._lock:
            try:
                rows = self._connect().execute(
                    "SELECT src_source, src_line, context_snippet "
                    "FROM links WHERE resolved_target = ? "
                    "ORDER BY src_source, src_line",
                    (src_nfc,),
                ).fetchall()
            except Exception:
                return [], 0
        filtered: list[dict[str, Any]] = []
        for s_src, s_line, snippet in rows:
            s_nfc = _safe_norm_nfc(s_src)
            if not s_nfc or s_nfc == src_nfc or s_nfc not in visible_set:
                continue
            filtered.append(
                {
                    "source": s_nfc,
                    "line": int(s_line),
                    "snippet": str(snippet),
                }
            )
        total = len(filtered)
        return filtered[: max(0, limit)], total

    def broken_summary(
        self,
        *,
        visible_sources: Collection[str],
        sample_limit: int = 10,
    ) -> dict[str, Any]:
        visible_set = {_safe_norm_nfc(s) for s in visible_sources}
        with self._lock:
            try:
                rows = self._connect().execute(
                    "SELECT src_source, src_line, raw_target, target_anchor, resolved_target "
                    "FROM links ORDER BY src_source, src_line"
                ).fetchall()
            except Exception:
                return {"total_links": 0, "broken_links_count": 0, "broken_links_sample": []}
        total_visible = 0
        broken_count = 0
        samples: list[dict[str, Any]] = []
        for s_src, s_line, raw_target, anchor, resolved in rows:
            s_nfc = _safe_norm_nfc(s_src)
            if not s_nfc or s_nfc not in visible_set:
                continue
            total_visible += 1
            r_nfc = _safe_norm_nfc(resolved) if resolved else ""
            if not r_nfc or r_nfc not in visible_set:
                broken_count += 1
                if len(samples) < max(0, sample_limit):
                    target_disp = f"{raw_target}#{anchor}" if anchor else str(raw_target)
                    samples.append(
                        {
                            "source": s_nfc,
                            "line": int(s_line),
                            "target": target_disp,
                        }
                    )
        return {
            "total_links": total_visible,
            "broken_links_count": broken_count,
            "broken_links_sample": samples,
        }

    def clear(self) -> None:
        with self._lock:
            try:
                conn = self._connect()
                with conn:
                    conn.execute("DROP TABLE IF EXISTS links")
                    conn.execute("DROP TABLE IF EXISTS meta")
                    self._ensure_schema(conn)
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def purge(self) -> bool:
        with self._lock:
            self.close()
            return unlink_links_sidecars(self.path)


# ------------------------------------------------------- semantic neighbors


def find_semantic_neighbors(
    owner: Any,
    source: str,
    start_line: int | None = None,
    end_line: int | None = None,
    chunk_id: str | None = None,
    *,
    limit: int = 3,
    min_score: float = 0.55,
) -> list[dict[str, Any]]:
    """Find cross-file (or cross-chapter for large ``.txt``) vector neighbors for ``kb_read``.

    Read-only and side-effect free: never mutates live ``Chunk.score``, skips
    ``static`` mode and non-ready derived generations, filters ``media_native``
    and hidden/exempt sources strictly.
    """
    if limit <= 0:
        return []
    nav_cfg = getattr(owner.config, "navigation", None)
    if nav_cfg is not None and not getattr(nav_cfg, "enabled", True):
        return []
    if getattr(owner.config.embedding, "mode", "static") == "static":
        return []
    if not owner._vector_route_allowed():
        return []
    src_nfc = _safe_norm_nfc(source)
    if not src_nfc:
        return []

    visible_chunks = owner.all_chunks()
    by_id: dict[str, Chunk] = {}
    file_chunks: list[Chunk] = []
    for chunk in visible_chunks:
        if chunk.metadata.get("kind") == "media_native":
            continue
        by_id[chunk.id] = chunk
        if _safe_norm_nfc(chunk.source) == src_nfc:
            file_chunks.append(chunk)

    eligible_seeds = [c for c in file_chunks if not c.metadata.get("embedding_disabled")]
    if not eligible_seeds:
        return []

    seed: Chunk | None = None
    if chunk_id:
        seed = next((c for c in eligible_seeds if c.id == chunk_id), None)
    else:
        req_s = int(start_line) if start_line is not None else 1
        req_e = int(end_line) if end_line is not None else max(
            int(c.metadata.get("end_line", 1)) for c in eligible_seeds
        )

        def _seed_sort_key(c: Chunk) -> tuple[int, int, int]:
            cs = int(c.metadata.get("start_line", 1))
            ce = int(c.metadata.get("end_line", cs))
            covers_start = 1 if cs <= req_s <= ce else 0
            overlap = max(0, min(ce, req_e) - max(cs, req_s) + 1)
            c_idx = int(c.metadata.get("chunk_index", 0) or 0)
            return (-covers_start, -overlap, c_idx)

        seed = min(eligible_seeds, key=_seed_sort_key)

    if seed is None:
        return []

    backend = getattr(owner, "_vector_backend", None)
    if backend is None:
        return []

    seed_vec = None
    try:
        got = backend.get_vectors([seed.id])
        seed_vec = got.get(seed.id) if got else None
    except Exception:
        seed_vec = None
    if seed_vec is None and not getattr(owner, "_vectors_on_disk", False):
        seed_vec = seed.embedding
    if seed_vec is None or not len(seed_vec):
        return []

    overfetch = min(max(40, limit * 8), 200)
    try:
        pairs = backend.query(seed_vec, overfetch)
    except Exception:
        return []
    if not pairs:
        return []

    seed_src_nfc = _safe_norm_nfc(seed.source)
    seed_heading = str(seed.metadata.get("heading") or "").strip()
    seed_idx = int(seed.metadata.get("chunk_index") or 0)
    is_txt = seed_src_nfc.lower().endswith(".txt")
    has_cross_file = any(
        _safe_norm_nfc(by_id[cid].source) != seed_src_nfc
        for cid, score in pairs
        if cid in by_id and cid != seed.id and float(score) >= min_score
    )
    allow_same_file = is_txt and (len(file_chunks) >= 10 or not has_cross_file)

    neighbors: list[dict[str, Any]] = []
    for cid, raw_score in pairs:
        if cid == seed.id:
            continue
        score = float(raw_score)
        if score < min_score:
            continue
        cand = by_id.get(cid)
        if cand is None:
            continue
        cand_src_nfc = _safe_norm_nfc(cand.source)
        if cand_src_nfc == seed_src_nfc:
            if not allow_same_file:
                continue
            cand_heading = str(cand.metadata.get("heading") or "").strip()
            cand_idx = int(cand.metadata.get("chunk_index") or 0)
            if (seed_heading and cand_heading == seed_heading) or abs(cand_idx - seed_idx) <= 2:
                continue
        neighbors.append(
            {
                "source": cand.source,
                "heading": cand.metadata.get("heading", cand.title),
                "start_line": int(cand.metadata.get("start_line", 1)),
                "end_line": int(cand.metadata.get("end_line", 1)),
                "score": round(score, 4),
                "snippet": _extract_snippet(cand.content, None, max_len=60),
            }
        )
        if len(neighbors) >= limit:
            break
    return neighbors


# --------------------------------------------------------------- budget packer


def _json_utf8_len(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def pack_nav_hints(
    links_hint: dict[str, Any] | None,
    semantic_neighbors: list[dict[str, Any]] | None,
    max_bytes: int,
) -> dict[str, Any] | None:
    """Pack ``nav_hints`` strictly within ``max_bytes`` UTF-8 bytes without touching正文."""
    budget = max(0, int(max_bytes))
    if budget <= 0:
        return None
    hints: dict[str, Any] = {}
    if links_hint:
        outlinks = list(links_hint.get("outlinks") or [])
        backlinks = list(links_hint.get("backlinks") or [])
        total_bl = int(links_hint.get("total_backlinks") or 0)
        if outlinks or backlinks or total_bl:
            links_obj: dict[str, Any] = {}
            if outlinks:
                links_obj["outlinks"] = outlinks
            if backlinks:
                links_obj["backlinks"] = backlinks
            if total_bl:
                links_obj["total_backlinks"] = total_bl
            hints["links"] = links_obj
    if semantic_neighbors:
        hints["semantic_neighbors"] = list(semantic_neighbors)
    if not hints:
        return None
    if _json_utf8_len(hints) <= budget:
        return hints

    # Progressively trim snippets and tail entries until within budget.
    if "semantic_neighbors" in hints:
        for item in hints["semantic_neighbors"]:
            if "snippet" in item and len(item["snippet"]) > 24:
                item["snippet"] = item["snippet"][:24]
    if "links" in hints:
        for item in hints["links"].get("backlinks", []):
            if "snippet" in item and len(item["snippet"]) > 24:
                item["snippet"] = item["snippet"][:24]

    while _json_utf8_len(hints) > budget:
        if hints.get("semantic_neighbors"):
            hints["semantic_neighbors"].pop()
            if not hints["semantic_neighbors"]:
                hints.pop("semantic_neighbors", None)
        elif hints.get("links", {}).get("backlinks"):
            hints["links"]["backlinks"].pop()
            if not hints["links"]["backlinks"]:
                hints["links"].pop("backlinks", None)
        elif hints.get("links", {}).get("outlinks"):
            hints["links"]["outlinks"].pop()
            if not hints["links"]["outlinks"]:
                hints["links"].pop("outlinks", None)
        else:
            return None
        if "links" in hints and not hints["links"].get("outlinks") and not hints["links"].get("backlinks"):
            hints.pop("links", None)
        if not hints:
            return None
    return hints
