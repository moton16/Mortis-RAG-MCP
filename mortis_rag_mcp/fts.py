"""Per-vault FTS5 (trigram) index used as one RRF route in hybrid search.

The index is a derived, rebuildable side channel of the authoritative in-memory
chunks: it stores a redundant copy of each chunk's content ONLY so SQLite's FTS5
can run BM25 against it. Chunk objects (metadata/title/embedding) never come
from here — results map back by chunk_id.

Trigram tokenizer handles CJK substring matching well (verified on SQLite 3.50+)
but requires >= 3-char queries; shorter queries simply yield no rows, which the
caller handles by skipping this route (the bigram lexical route covers them).
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

# WAL + NORMAL: durable enough to prevent database corruption on unexpected
# interruption while keeping incremental sync writes fast.
_SCHEMA_VERSION = 2

_FTS_TABLE_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  source UNINDEXED,
  chunk_id UNINDEXED,
  content,
  tokenize = 'trigram'
)
"""

_SOURCES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS chunks_fts_sources(
  source TEXT NOT NULL,
  rowid_ref INTEGER NOT NULL
)
"""

_SOURCES_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_fts_sources ON chunks_fts_sources(source)
"""

_CORRUPTION_MARKERS = ("malformed", "not a database", "corrupt")


def _is_corruption_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _CORRUPTION_MARKERS)


def unlink_fts_sidecars(path: Path) -> bool:
    """Unlink an FTS SQLite file and its -wal/-shm sidecars cleanly."""
    removed = True
    base = Path(path)
    for candidate in (
        base,
        base.with_name(base.name + "-wal"),
        base.with_name(base.name + "-shm"),
    ):
        try:
            if candidate.exists():
                candidate.unlink()
        except OSError:
            removed = False
    return removed


class FtsIndex:
    """One sqlite db per vault. Thread-safe via an internal RLock (the watcher
    thread syncs while search threads query)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.last_error: str | None = None

    # ------------------------------------------------------------------ conn

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.execute(_FTS_TABLE_SQL)
        conn.execute(_SOURCES_TABLE_SQL)
        conn.execute(_SOURCES_INDEX_SQL)
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _reset_and_unlink(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        unlink_fts_sidecars(self.path)

    def _recover_from_corruption(self, exc: BaseException) -> None:
        self.last_error = f"FTS database recovered from corruption: {exc}"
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
                    if version < _SCHEMA_VERSION and has_tables:
                        if attempt == 0:
                            conn.close()
                            unlink_fts_sidecars(self.path)
                            self.last_error = (
                                f"FTS schema upgraded from user_version={version} "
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
                        unlink_fts_sidecars(self.path)
                        self.last_error = f"FTS database recovered from corruption: {exc}"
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
        """True when the connection opened and the fts5 virtual table exists."""
        with self._lock:
            try:
                conn = self._connect()
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
                ).fetchone()
                return row is not None
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                    if self._conn is not None:
                        try:
                            row = self._conn.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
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
                return int(self._connect().execute("SELECT count(*) FROM chunks_fts").fetchone()[0])
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                return 0
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return 0

    # ------------------------------------------------------------- mutation

    @staticmethod
    def _delete_source_indexed(conn: sqlite3.Connection, source: str) -> None:
        conn.execute(
            "DELETE FROM chunks_fts WHERE rowid IN "
            "(SELECT rowid_ref FROM chunks_fts_sources WHERE source = ?)",
            (source,),
        )
        conn.execute("DELETE FROM chunks_fts_sources WHERE source = ?", (source,))

    def upsert_source(self, source: str, chunks: Iterable[Any]) -> None:
        """Replace all rows of one source (indexed delete-by-source then insert)."""
        rows = [(source, chunk.id, chunk.content) for chunk in chunks]
        with self._lock:
            conn = self._connect()
            with conn:
                self._delete_source_indexed(conn, source)
                if rows:
                    prev_max_rowid = int(
                        conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM chunks_fts").fetchone()[0]
                    )
                    conn.executemany(
                        "INSERT INTO chunks_fts(source, chunk_id, content) VALUES (?, ?, ?)",
                        rows,
                    )
                    conn.execute(
                        "INSERT INTO chunks_fts_sources(source, rowid_ref) "
                        "SELECT source, rowid FROM chunks_fts WHERE rowid > ?",
                        (prev_max_rowid,),
                    )

    def upsert_sources(self, mapping: Any) -> None:
        """Replace rows for many sources inside **one** transaction.

        Empty index fast path skips all DELETE statements and bulk-inserts all
        rows in one executemany followed by a single mapping table backfill.
        Non-empty index uses the indexed chunks_fts_sources table to avoid
        O(N^2) full-table scans on UNINDEXED source columns.
        """
        items = list(mapping.items()) if hasattr(mapping, "items") else list(mapping)
        with self._lock:
            conn = self._connect()
            with conn:
                is_empty = conn.execute("SELECT 1 FROM chunks_fts LIMIT 1").fetchone() is None
                if is_empty:
                    rows = [
                        (source, chunk.id, chunk.content)
                        for source, chunks in items
                        for chunk in chunks
                    ]
                    if rows:
                        conn.executemany(
                            "INSERT INTO chunks_fts(source, chunk_id, content) VALUES (?, ?, ?)",
                            rows,
                        )
                        conn.execute(
                            "INSERT INTO chunks_fts_sources(source, rowid_ref) "
                            "SELECT source, rowid FROM chunks_fts WHERE rowid > ?",
                            (0,),
                        )
                else:
                    for source, _chunks in items:
                        self._delete_source_indexed(conn, source)
                    prev_max_rowid = int(
                        conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM chunks_fts").fetchone()[0]
                    )
                    for source, chunks in items:
                        chunk_rows = [(source, chunk.id, chunk.content) for chunk in chunks]
                        if chunk_rows:
                            conn.executemany(
                                "INSERT INTO chunks_fts(source, chunk_id, content) VALUES (?, ?, ?)",
                                chunk_rows,
                            )
                    conn.execute(
                        "INSERT INTO chunks_fts_sources(source, rowid_ref) "
                        "SELECT source, rowid FROM chunks_fts WHERE rowid > ?",
                        (prev_max_rowid,),
                    )

    def delete_source(self, source: str) -> None:
        with self._lock:
            try:
                conn = self._connect()
                with conn:
                    self._delete_source_indexed(conn, source)
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"

    def clear(self) -> None:
        with self._lock:
            try:
                conn = self._connect()
                with conn:
                    conn.execute("DROP TABLE IF EXISTS chunks_fts")
                    conn.execute("DROP TABLE IF EXISTS chunks_fts_sources")
                    self._ensure_schema(conn)
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc):
                    self._recover_from_corruption(exc)
                else:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"

    # --------------------------------------------------------------- query

    @staticmethod
    def _like_prefix(path_prefix: str) -> str:
        """把目录前缀转成 LIKE 用的模式串：转义 % / _ / \\ 三个通配符。

        LIKE 里没有转义符的话，路径中带 _ 的目录名（如 raw_notes/）会匹配到
        任意字符，过滤结果就比预期宽。
        """
        escaped = path_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return escaped + "%"

    def search(self, match_sql: str, limit: int, path_prefix: str = "") -> list[tuple[str, float]]:
        """BM25 top-N: returns [(chunk_id, bm25_score)] best-first (bm25 ascending).

        path_prefix 非空时把 source 前缀条件下推到 SQL 层（source 是 UNINDEXED
        列，可直接出现在 WHERE 里，零 schema 变更）。这纯粹是减少候选量的优化，
        正确性由调用方的统一后过滤兜底。
        """
        with self._lock:
            conn = self._connect()
            if path_prefix:
                norm_prefix = path_prefix.replace("\\", "/").rstrip("/")
                pat1 = self._like_prefix(norm_prefix)
                pat2 = self._like_prefix(".mortis-parsed/" + norm_prefix)
                rows = conn.execute(
                    "SELECT chunk_id, bm25(chunks_fts) FROM chunks_fts "
                    "WHERE chunks_fts MATCH ? AND (source LIKE ? ESCAPE '\\' OR source LIKE ? ESCAPE '\\') "
                    "ORDER BY bm25(chunks_fts) LIMIT ?",
                    (match_sql, pat1, pat2, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT chunk_id, bm25(chunks_fts) FROM chunks_fts "
                    "WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT ?",
                    (match_sql, max(1, int(limit))),
                ).fetchall()
            return [(str(chunk_id), float(score)) for chunk_id, score in rows]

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
            return unlink_fts_sidecars(self.path)
