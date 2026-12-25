"""Bottom-up filesystem, path normalization, and cross-process locking helpers.

Leaf module: depends strictly on the Python standard library. Must NOT import
from ``config.py``, ``doc_store.py``, ``indexer.py``, ``server.py``, or any
higher-level package module.
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterator

_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_CROSS_PLATFORM_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)


class FileLockError(OSError):
    """Fail-closed error raised when a cross-process file lock cannot be created or acquired."""


class FileLockTimeoutError(FileLockError, TimeoutError):
    """Raised when acquiring a cross-process file lock exceeds its timeout."""


def normalize_source_nfc(path: str) -> str:
    """Normalize a relative source path to POSIX ``/`` separators and Unicode NFC.

    Rejects non-strings, empty strings, NUL bytes, UNC paths, Windows drive
    letters, leading slashes (absolute paths), empty segments, ``.``, and ``..``.
    """
    if not isinstance(path, str) or not path:
        raise ValueError("source path must be a non-empty string")
    if "\x00" in path:
        raise ValueError("source path contains NUL byte")

    raw = path.replace("\\", "/")
    if raw.startswith("//"):
        raise ValueError(f"source path is a UNC path, forbidden: {path!r}")
    if _DRIVE_RE.match(raw):
        raise ValueError(f"source path contains a drive letter, forbidden: {path!r}")
    if raw.startswith("/"):
        raise ValueError(f"source path is absolute, forbidden: {path!r}")

    normalized_parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            raise ValueError(f"source path contains empty or '.' segment, forbidden: {path!r}")
        if part == "..":
            raise ValueError(f"source path contains parent traversal '..', forbidden: {path!r}")
        nfc_part = unicodedata.normalize("NFC", part)
        if nfc_part in ("", "."):
            raise ValueError(f"source path contains empty or '.' segment, forbidden: {path!r}")
        if nfc_part == "..":
            raise ValueError(f"source path contains parent traversal '..', forbidden: {path!r}")
        normalized_parts.append(nfc_part)

    return "/".join(normalized_parts)


def is_cross_platform_reserved_segment(segment: str) -> bool:
    """OS-independent check for Windows reserved device names (e.g. ``CON``, ``NUL``, ``aux.txt``).

    Strips extension (after the first ``.``) and trailing spaces/dots on the base
    name before case-insensitive comparison against ``CON``, ``PRN``, ``AUX``,
    ``NUL``, ``COM1``..``COM9``, and ``LPT1``..``LPT9``.
    """
    if not isinstance(segment, str) or not segment:
        return False
    stem = segment.split(".", 1)[0].rstrip(" .").upper()
    return stem in _CROSS_PLATFORM_RESERVED_NAMES


# --------------------------------------------------------------------------- OS lock

_LOCK_REGISTRY: dict[str, "_FileMutex"] = {}
_LOCK_REGISTRY_GUARD = threading.Lock()


class _FileMutex:
    """Thread-reentrant, cross-thread and cross-process mutually exclusive OS file lock.

    - In-process: ``threading.Lock`` ensures only one thread holds the lock per
      canonical path; the owning thread may re-enter safely.
    - Cross-process: Windows ``msvcrt.locking`` / POSIX ``fcntl.flock`` byte-range lock.
    - Fail-closed: creation/open failures raise ``FileLockError``; timeouts return
      ``False`` from ``acquire()`` (and raise ``FileLockTimeoutError`` from
      ``exclusive_file_lock()``).
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._mutex = threading.Lock()
        self._local = threading.local()
        self._handle: Any = None

    def acquire(self, timeout: float, *, poll_interval: float = 0.05) -> bool:
        depth = getattr(self._local, "depth", 0)
        if depth > 0:
            self._local.depth = depth + 1
            return True
        budget = max(0.0, float(timeout))
        deadline = time.monotonic() + budget
        if not self._mutex.acquire(timeout=budget):
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.path, "a+b")
        except OSError as exc:
            self._mutex.release()
            raise FileLockError(f"failed to create/open lock file {self.path}: {exc}") from exc
        if not self._acquire_os(handle, deadline, poll_interval=poll_interval):
            try:
                handle.close()
            finally:
                self._mutex.release()
            return False
        self._handle = handle
        self._local.depth = 1
        return True

    def release(self) -> None:
        depth = getattr(self._local, "depth", 0)
        if depth > 1:
            self._local.depth = depth - 1
            return
        self._local.depth = 0
        handle = self._handle
        self._handle = None
        try:
            if handle is not None:
                _release_os_lock(handle)
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            self._mutex.release()

    @staticmethod
    def _acquire_os(handle: Any, deadline: float, *, poll_interval: float = 0.05) -> bool:
        step = max(0.001, float(poll_interval))
        while True:
            if _try_os_lock(handle):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(step, remaining))


def _try_os_lock(handle: Any) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _release_os_lock(handle: Any) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _file_mutex_for(path: str | Path) -> _FileMutex:
    """Reuse one ``_FileMutex`` per normalized canonical path within the process."""
    try:
        key = os.path.normcase(os.path.realpath(os.fspath(path)))
    except OSError:
        key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _LOCK_REGISTRY_GUARD:
        mutex = _LOCK_REGISTRY.get(key)
        if mutex is None:
            mutex = _FileMutex(path)
            _LOCK_REGISTRY[key] = mutex
        return mutex


@contextlib.contextmanager
def exclusive_file_lock(
    lock_path: Path | str,
    *,
    timeout: float = 5.0,
    poll_interval: float = 0.05,
) -> Iterator[None]:
    """Acquire a fail-closed, thread-reentrant cross-process exclusive file lock.

    Raises ``FileLockTimeoutError`` (a subclass of both ``FileLockError`` and
    ``TimeoutError``) if the lock is not acquired within ``timeout`` seconds,
    or ``FileLockError`` if the lock file cannot be created/opened.
    """
    mutex = _file_mutex_for(lock_path)
    if not mutex.acquire(timeout, poll_interval=poll_interval):
        raise FileLockTimeoutError(
            f"file lock busy, not acquired within {timeout:.1f}s: {lock_path}"
        )
    try:
        yield
    finally:
        mutex.release()
