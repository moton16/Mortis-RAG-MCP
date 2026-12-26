"""Pure-stdlib RFC 4918 WebDAV client for universal cross-device index sync.

Designed to work against any standards-compliant WebDAV server (Nextcloud,
Synology WebDAV Server, Alist, Jianguoyun, Apache/Nginx ``mod_dav``, Caddy,
etc.) without third-party dependencies or provider-specific quirks:

- Reuses :data:`mortis_rag_mcp.providers._NO_REDIRECT_OPENER` so 3xx redirects
  are never followed (prevents leaking ``Authorization`` Basic credentials).
- Enforces ``https://`` by default (opt-in ``allow_insecure_http=True`` for
  local/LAN testing) and rejects embedded ``user:pass@host`` URL credentials.
- Supports bounded retry with ``Retry-After`` (integer seconds or HTTP-date)
  plus exponential backoff and jitter, strictly gated by ``idempotent=True`` so
  ambiguous mutable ``PUT head.json`` requests are never blindly retried.
- Supports opportunistic ``ETag`` / ``If-Match`` (preserving weak ETags) and
  maps HTTP 412 to :class:`WebDavPreconditionFailed`.
- Streams downloads and uploads with hard byte caps, SHA-256 hashing, and
  atomic temp-file replacement.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import math
import os
from pathlib import Path
import random
import re
import socket
import threading
import time
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from urllib.request import Request
import xml.etree.ElementTree as ET

from .providers import _NO_REDIRECT_OPENER

_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_STREAM_BLOCK = 64 * 1024
_DEFAULT_MAX_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_RETRY_WAIT = 60.0
_AUTH_HEADER_RE = re.compile(r"(?i)(authorization\s*:\s*)([^\r\n]+)")
_XML_DANGEROUS_DECL_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<D:propfind xmlns:D="DAV:">'
    "<D:prop>"
    "<D:displayname/>"
    "<D:getcontentlength/>"
    "<D:getetag/>"
    "<D:resourcetype/>"
    "<D:getlastmodified/>"
    "</D:prop>"
    "</D:propfind>"
).encode("utf-8")


class WebDavError(RuntimeError):
    """Base error for WebDAV operations (credentials are always redacted)."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        method: str = "",
        path: str = "",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.method = method
        self.path = path
        self.retry_after = retry_after


class WebDavNotFound(WebDavError):
    """HTTP 404 Not Found."""


class WebDavAuthError(WebDavError):
    """HTTP 401/403 authentication or authorization failure."""


class WebDavPreconditionFailed(WebDavError):
    """HTTP 412 Precondition Failed (e.g. ``If-Match`` ETag mismatch)."""


class WebDavRedirectError(WebDavError):
    """HTTP 3xx redirect refused (never forwarded to avoid leaking credentials)."""


class WebDavTooLarge(WebDavError):
    """Response body exceeded the configured hard byte limit."""


@dataclass(frozen=True, slots=True)
class WebDavStat:
    exists: bool
    etag: str | None = None
    content_length: int | None = None
    content_type: str = ""
    is_collection: bool = False


@dataclass(frozen=True, slots=True)
class WebDavResponse:
    status: int
    data: bytes
    etag: str | None = None
    content_type: str = ""
    headers: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class WebDavDownloadResult:
    status: int
    size: int
    sha256: str
    etag: str | None = None
    content_type: str = ""


@dataclass(frozen=True, slots=True)
class WebDavPutResult:
    status: int
    etag: str | None = None


@dataclass(frozen=True, slots=True)
class WebDavEntry:
    name: str
    href: str
    is_collection: bool
    size: int | None = None
    etag: str | None = None
    last_modified: str | None = None


def parse_retry_after(value: str | None, *, cap: float = _DEFAULT_MAX_RETRY_WAIT) -> float | None:
    """Parse HTTP ``Retry-After`` as either numeric seconds or HTTP-date.

    Returns ``None`` if absent or unparseable; clamps valid delays to
    ``[0.0, cap]``.
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return min(seconds, cap)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    delta = (target - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(delta):
        return None
    return min(max(0.0, delta), cap)


def _validate_base_url(base_url: str, *, allow_insecure_http: bool) -> tuple[str, str, str]:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("webdav_url must be a non-empty URL")
    parts = urlsplit(base_url.strip())
    scheme = parts.scheme.lower()
    if scheme != "https" and not (allow_insecure_http and scheme == "http"):
        if scheme == "http":
            raise ValueError(
                "webdav_url must use https:// by default "
                "(set allow_insecure_http=True only for trusted LAN/testing)"
            )
        raise ValueError(f"unsupported webdav_url scheme: {scheme!r}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("webdav_url must not embed credentials; pass username/password separately")
    if not parts.hostname:
        raise ValueError("webdav_url must include a host")
    if parts.query or parts.fragment:
        raise ValueError("webdav_url must not contain query or fragment components")
    base_path = parts.path.rstrip("/")
    return scheme, parts.netloc, base_path


def _split_clean_path(rel_path: str, *, allow_empty: bool) -> list[str]:
    if not isinstance(rel_path, str):
        raise ValueError("WebDAV path must be a string")
    if "\x00" in rel_path or "\\" in rel_path:
        raise ValueError(f"invalid WebDAV path (forbidden char): {rel_path!r}")
    if "?" in rel_path or "#" in rel_path or "://" in rel_path:
        raise ValueError(f"invalid WebDAV path (query/fragment/scheme): {rel_path!r}")
    if rel_path.startswith("/"):
        raise ValueError(f"WebDAV relative path must not start with '/': {rel_path!r}")
    stripped = rel_path.rstrip("/")
    if not stripped:
        if allow_empty:
            return []
        raise ValueError("WebDAV path must not be empty")
    segments: list[str] = []
    for seg in stripped.split("/"):
        if seg in ("", ".", ".."):
            raise ValueError(f"invalid WebDAV path segment {seg!r} in {rel_path!r}")
        if any(ord(ch) < 32 for ch in seg):
            raise ValueError(f"invalid WebDAV path (control character): {rel_path!r}")
        segments.append(seg)
    return segments


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    if ":" in tag:
        return tag.rsplit(":", 1)[1].lower()
    return tag.lower()


def _parse_content_length(headers: Any) -> int | None:
    if headers is None:
        return None
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _read_bounded_stream(stream: Any, max_bytes: int) -> bytes:
    out = bytearray()
    while True:
        chunk = stream.read(_STREAM_BLOCK)
        if not chunk:
            break
        if len(out) + len(chunk) > max_bytes:
            raise WebDavTooLarge(f"WebDAV response exceeded {max_bytes} byte limit")
        out.extend(chunk)
    return bytes(out)


def _header_dict(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    return {str(k): str(v) for k, v in headers.items()}


def _extract_etag(headers: Any) -> str | None:
    if headers is None:
        return None
    raw = headers.get("ETag")
    if raw is None:
        return None
    val = str(raw).strip()
    return val or None


class WebDavClient:
    """Minimal, universal RFC 4918 WebDAV client using only Python stdlib."""

    def __init__(
        self,
        base_url: str,
        *,
        username: str = "",
        password: str = "",
        base_dir: str = "",
        allow_insecure_http: bool = False,
        timeout: float = 30.0,
        max_retries: int = 3,
        retry_backoff: float = 1.0,
        max_retry_wait: float = _DEFAULT_MAX_RETRY_WAIT,
        opener: Any = None,
        _sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError(f"timeout must be a positive finite number, got {timeout!r}")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not 0 <= max_retries <= 10:
            raise ValueError(f"max_retries must be an integer in [0, 10], got {max_retries!r}")
        if (
            not isinstance(retry_backoff, (int, float))
            or isinstance(retry_backoff, bool)
            or not math.isfinite(retry_backoff)
            or retry_backoff <= 0
        ):
            raise ValueError(f"retry_backoff must be a positive finite number, got {retry_backoff!r}")
        if (
            not isinstance(max_retry_wait, (int, float))
            or isinstance(max_retry_wait, bool)
            or not math.isfinite(max_retry_wait)
            or max_retry_wait < 0
        ):
            raise ValueError(f"max_retry_wait must be a non-negative finite number, got {max_retry_wait!r}")

        scheme, netloc, base_path = _validate_base_url(
            base_url, allow_insecure_http=bool(allow_insecure_http)
        )
        cleaned_dir = base_dir.strip("/") if isinstance(base_dir, str) else ""
        base_dir_segs = _split_clean_path(cleaned_dir, allow_empty=True) if cleaned_dir else []
        base_path_segs = [unquote(s) for s in base_path.split("/") if s]
        self._scheme = scheme
        self._netloc = netloc
        self._base_path_segs = tuple(base_path_segs)
        self._base_dir_segs = tuple(base_dir_segs)
        self._root_segs = tuple(base_path_segs + base_dir_segs)
        self._username = str(username or "")
        self._password = str(password or "")
        self._basic_token = ""
        self._auth_header = ""
        if self._username or self._password:
            raw_cred = f"{self._username}:{self._password}".encode("utf-8")
            self._basic_token = base64.b64encode(raw_cred).decode("ascii")
            self._auth_header = f"Basic {self._basic_token}"
        self.timeout = float(timeout)
        self.max_retries = max_retries
        self.retry_backoff = float(retry_backoff)
        self.max_retry_wait = float(max_retry_wait)
        self._opener = _NO_REDIRECT_OPENER if opener is None else opener
        self._sleep = _sleep

    def __repr__(self) -> str:
        root_path = "/" + "/".join(self._root_segs) if self._root_segs else "/"
        return f"WebDavClient(url={self._scheme}://{self._netloc}{root_path!r}, auth={'set' if self._auth_header else 'none'})"

    def _redact(self, text: Any) -> str:
        out = str(text)
        for secret in (self._auth_header, self._basic_token, self._password):
            if secret:
                out = out.replace(secret, "***")
        out = _AUTH_HEADER_RE.sub(r"\1***", out)
        return out

    def _build_url(
        self,
        rel_segs: list[str],
        *,
        trailing_slash: bool = False,
        base_override: tuple[str, ...] | None = None,
    ) -> tuple[str, str]:
        prefix = self._root_segs if base_override is None else base_override
        all_segs = [*prefix, *rel_segs]
        encoded_path = "/" + "/".join(quote(seg, safe="") for seg in all_segs) if all_segs else "/"
        if trailing_slash and not encoded_path.endswith("/"):
            encoded_path += "/"
        url = urlunsplit((self._scheme, self._netloc, encoded_path, "", ""))
        return url, encoded_path

    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        hdrs: dict[str, str] = {"User-Agent": "mortis-rag-mcp-webdav/1"}
        if self._auth_header:
            hdrs["Authorization"] = self._auth_header
        if extra:
            hdrs.update(extra)
        return hdrs

    def _error_from_http(self, exc: HTTPError, method: str, path: str) -> WebDavError:
        status = int(exc.code) if exc.code is not None else None
        retry_after = parse_retry_after(
            exc.headers.get("Retry-After") if exc.headers is not None else None,
            cap=self.max_retry_wait,
        )
        reason = self._redact(getattr(exc, "reason", "") or "")
        msg = f"WebDAV {method} {path} failed: HTTP {status}" + (f" ({reason})" if reason else "")
        kwargs = {"status": status, "method": method, "path": path, "retry_after": retry_after}
        if status is not None and 300 <= status < 400:
            return WebDavRedirectError(
                f"WebDAV {method} {path} refused redirect HTTP {status} (redirects disabled)",
                **kwargs,
            )
        if status == 404:
            return WebDavNotFound(msg, **kwargs)
        if status in (401, 403):
            return WebDavAuthError(msg, **kwargs)
        if status == 412:
            return WebDavPreconditionFailed(msg, **kwargs)
        return WebDavError(msg, **kwargs)

    def _retry_delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(max(0.0, retry_after), self.max_retry_wait)
        base = self.retry_backoff * (2 ** attempt)
        jittered = base * random.uniform(0.8, 1.2)
        return min(max(0.0, jittered), self.max_retry_wait)

    def _open_with_retry(
        self,
        method: str,
        rel_segs: list[str],
        *,
        data_factory: Callable[[], Any] | None = None,
        headers: Mapping[str, str] | None = None,
        trailing_slash: bool = False,
        base_override: tuple[str, ...] | None = None,
        idempotent: bool = False,
        accept_statuses: tuple[int, ...] = (),
        response_handler: Callable[[Any, int], Any] | None = None,
    ) -> Any:
        url, display_path = self._build_url(
            rel_segs, trailing_slash=trailing_slash, base_override=base_override
        )
        attempts = (1 + self.max_retries) if idempotent else 1
        last_exc: Exception | None = None

        for attempt in range(attempts):
            payload = data_factory() if data_factory is not None else None
            close_payload = hasattr(payload, "close") and not isinstance(payload, (bytes, bytearray))
            req = Request(url, data=payload, headers=self._headers(headers), method=method)
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
                    if 300 <= status < 400:
                        raise WebDavRedirectError(
                            f"WebDAV {method} {display_path} refused redirect HTTP {status}",
                            status=status,
                            method=method,
                            path=display_path,
                        )
                    if response_handler is not None:
                        return response_handler(resp, status)
                    return status, _header_dict(resp.headers), b""
            except HTTPError as exc:
                status = int(exc.code) if exc.code is not None else None
                try:
                    if status in accept_statuses:
                        return status, _header_dict(exc.headers), b""
                    err = self._error_from_http(exc, method, display_path)
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                if idempotent and status in _RETRYABLE_STATUSES and attempt + 1 < attempts:
                    last_exc = err
                    self._sleep(self._retry_delay(attempt, err.retry_after))
                    continue
                raise err from None
            except WebDavError:
                raise
            except (
                TimeoutError,
                socket.timeout,
                http.client.IncompleteRead,
                http.client.RemoteDisconnected,
                ConnectionResetError,
                URLError,
                OSError,
            ) as exc:
                err = WebDavError(
                    f"WebDAV {method} {display_path} transport error: {self._redact(exc)}",
                    method=method,
                    path=display_path,
                )
                if idempotent and attempt + 1 < attempts:
                    last_exc = err
                    self._sleep(self._retry_delay(attempt, None))
                    continue
                raise err from None
            finally:
                if close_payload:
                    try:
                        payload.close()
                    except OSError:
                        pass
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------ public API

    def head(self, rel_path: str) -> WebDavStat | None:
        """Issue ``HEAD`` on ``rel_path``; returns ``None`` on 404."""
        segs = _split_clean_path(rel_path, allow_empty=False)

        def _handle(resp: Any, status: int) -> WebDavStat:
            ctype = str(resp.headers.get("Content-Type", "") or "")
            return WebDavStat(
                exists=True,
                etag=_extract_etag(resp.headers),
                content_length=_parse_content_length(resp.headers),
                content_type=ctype,
                is_collection="directory" in ctype.lower(),
            )

        result = self._open_with_retry(
            "HEAD",
            segs,
            idempotent=True,
            accept_statuses=(404,),
            response_handler=_handle,
        )
        if isinstance(result, tuple) and result[0] == 404:
            return None
        return result

    def get_bytes(self, rel_path: str, *, max_bytes: int = _DEFAULT_MAX_BYTES) -> WebDavResponse:
        """Download ``rel_path`` into memory with a strict byte ceiling."""
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError(f"max_bytes must be a non-negative integer, got {max_bytes!r}")
        segs = _split_clean_path(rel_path, allow_empty=False)

        def _handle(resp: Any, status: int) -> WebDavResponse:
            declared = _parse_content_length(resp.headers)
            if declared is not None and declared > max_bytes:
                raise WebDavTooLarge(
                    f"WebDAV GET {rel_path} declared {declared} bytes > limit {max_bytes}",
                    status=status,
                    method="GET",
                    path=rel_path,
                )
            data = _read_bounded_stream(resp, max_bytes)
            return WebDavResponse(
                status=status,
                data=data,
                etag=_extract_etag(resp.headers),
                content_type=str(resp.headers.get("Content-Type", "") or ""),
                headers=_header_dict(resp.headers),
            )

        return self._open_with_retry("GET", segs, idempotent=True, response_handler=_handle)

    def get_to_file(
        self,
        rel_path: str,
        dest_path: str | Path,
        *,
        max_bytes: int = _DEFAULT_MAX_BYTES,
    ) -> WebDavDownloadResult:
        """Stream ``rel_path`` atomically to ``dest_path`` with hard byte cap and SHA-256."""
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError(f"max_bytes must be a non-negative integer, got {max_bytes!r}")
        segs = _split_clean_path(rel_path, allow_empty=False)
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.part.tmp")

        def _handle(resp: Any, status: int) -> WebDavDownloadResult:
            declared = _parse_content_length(resp.headers)
            if declared is not None and declared > max_bytes:
                raise WebDavTooLarge(
                    f"WebDAV GET {rel_path} declared {declared} bytes > limit {max_bytes}",
                    status=status,
                    method="GET",
                    path=rel_path,
                )
            digest = hashlib.sha256()
            written = 0
            try:
                with tmp.open("wb") as sink:
                    while True:
                        chunk = resp.read(_STREAM_BLOCK)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > max_bytes:
                            raise WebDavTooLarge(
                                f"WebDAV GET {rel_path} exceeded {max_bytes} byte limit",
                                status=status,
                                method="GET",
                                path=rel_path,
                            )
                        digest.update(chunk)
                        sink.write(chunk)
                tmp.replace(dest)
            except BaseException:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
            return WebDavDownloadResult(
                status=status,
                size=written,
                sha256=digest.hexdigest(),
                etag=_extract_etag(resp.headers),
                content_type=str(resp.headers.get("Content-Type", "") or ""),
            )

        return self._open_with_retry("GET", segs, idempotent=True, response_handler=_handle)

    def put_bytes(
        self,
        rel_path: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        if_match: str | None = None,
        idempotent: bool = False,
    ) -> WebDavPutResult:
        """Upload raw ``bytes`` via ``PUT`` with optional ``If-Match`` precondition."""
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("data must be bytes")
        segs = _split_clean_path(rel_path, allow_empty=False)
        payload = bytes(data)
        hdrs = {
            "Content-Type": content_type,
            "Content-Length": str(len(payload)),
        }
        if if_match:
            hdrs["If-Match"] = str(if_match)

        def _handle(resp: Any, status: int) -> WebDavPutResult:
            return WebDavPutResult(status=status, etag=_extract_etag(resp.headers))

        return self._open_with_retry(
            "PUT",
            segs,
            data_factory=lambda: payload,
            headers=hdrs,
            idempotent=bool(idempotent),
            response_handler=_handle,
        )

    def put_file(
        self,
        rel_path: str,
        src_path: str | Path,
        *,
        content_type: str = "application/octet-stream",
        if_match: str | None = None,
        idempotent: bool = False,
    ) -> WebDavPutResult:
        """Stream a local file via ``PUT`` with explicit ``Content-Length``."""
        segs = _split_clean_path(rel_path, allow_empty=False)
        src = Path(src_path)
        size = src.stat().st_size
        hdrs = {
            "Content-Type": content_type,
            "Content-Length": str(size),
        }
        if if_match:
            hdrs["If-Match"] = str(if_match)

        def _handle(resp: Any, status: int) -> WebDavPutResult:
            return WebDavPutResult(status=status, etag=_extract_etag(resp.headers))

        return self._open_with_retry(
            "PUT",
            segs,
            data_factory=lambda: src.open("rb"),
            headers=hdrs,
            idempotent=bool(idempotent),
            response_handler=_handle,
        )

    def delete(self, rel_path: str) -> bool:
        """Idempotent ``DELETE``; returns ``True`` if deleted, ``False`` if absent (404)."""
        segs = _split_clean_path(rel_path, allow_empty=False)
        result = self._open_with_retry(
            "DELETE",
            segs,
            idempotent=True,
            accept_statuses=(404,),
            response_handler=lambda _resp, status: (status, {}, b""),
        )
        status = result[0] if isinstance(result, tuple) else int(result)
        return status != 404

    def _exists_as_collection(
        self,
        rel_segs: list[str],
        *,
        base_override: tuple[str, ...] | None = None,
    ) -> bool:
        try:
            entries = self._propfind(
                rel_segs, depth="0", max_bytes=1 * 1024 * 1024, base_override=base_override
            )
            return any(e.is_collection for e in entries)
        except WebDavNotFound:
            return False
        except WebDavError:
            # Fallback to HEAD for servers that reject PROPFIND Depth:0.
            result = self._open_with_retry(
                "HEAD",
                rel_segs,
                base_override=base_override,
                idempotent=True,
                accept_statuses=(404,),
                response_handler=lambda resp, status: (status, _header_dict(resp.headers), b""),
            )
            status = result[0] if isinstance(result, tuple) else 0
            return 200 <= status < 300

    def has_missing_parent(self, rel_path: str) -> bool:
        """Return ``True`` only when an ancestor collection of ``rel_path`` returns 404.

        Used to disambiguate servers (e.g. Jianguoyun) that respond with HTTP 409
        Conflict instead of 404 when ``GET`` targets a path under a missing
        ``base_dir`` or intermediate directory. Any non-404 error or non-collection
        segment returns ``False`` so genuine conflicts and failures still surface.
        """
        segs = _split_clean_path(rel_path, allow_empty=False)
        full_parent = [*self._base_dir_segs, *segs[:-1]]
        for depth_idx in range(1, len(full_parent) + 1):
            prefix = full_parent[:depth_idx]
            try:
                entries = self._propfind(
                    prefix,
                    depth="0",
                    max_bytes=1 * 1024 * 1024,
                    base_override=self._base_path_segs,
                )
            except WebDavNotFound:
                return True
            except WebDavError:
                return False
            if not any(e.is_collection for e in entries):
                return False
        return False

    def mkcol_all(self, rel_dir: str = "") -> None:
        """Create ``base_dir`` (if configured) and ``rel_dir`` step by step.

        Handles ``201`` (created), ``405`` (already exists per RFC 4918), and
        ``409`` (verifies existence via ``PROPFIND Depth:0`` / ``HEAD`` before
        failing, covering servers with quirky ``MKCOL`` conflict semantics).
        """
        target_segs = _split_clean_path(rel_dir, allow_empty=True)
        full_segs = [*self._base_dir_segs, *target_segs]
        for depth_idx in range(1, len(full_segs) + 1):
            prefix = full_segs[:depth_idx]
            result = self._open_with_retry(
                "MKCOL",
                prefix,
                trailing_slash=True,
                base_override=self._base_path_segs,
                idempotent=True,
                accept_statuses=(405, 409),
                response_handler=lambda _resp, status: (status, {}, b""),
            )
            status = result[0] if isinstance(result, tuple) else int(result)
            if status in (200, 201, 204, 405):
                continue
            if status == 409:
                if self._exists_as_collection(prefix, base_override=self._base_path_segs):
                    continue
                _, display_path = self._build_url(
                    prefix, trailing_slash=True, base_override=self._base_path_segs
                )
                raise WebDavError(
                    f"WebDAV MKCOL {display_path} failed: HTTP 409 (parent missing or conflict)",
                    status=409,
                    method="MKCOL",
                    path=display_path,
                )

    def _propfind(
        self,
        rel_segs: list[str],
        *,
        depth: str,
        max_bytes: int,
        base_override: tuple[str, ...] | None = None,
    ) -> list[WebDavEntry]:
        _, req_path = self._build_url(
            rel_segs, trailing_slash=True, base_override=base_override
        )

        def _handle(resp: Any, status: int) -> bytes:
            declared = _parse_content_length(resp.headers)
            if declared is not None and declared > max_bytes:
                raise WebDavTooLarge(
                    f"WebDAV PROPFIND {req_path} declared {declared} bytes > limit {max_bytes}",
                    status=status,
                    method="PROPFIND",
                    path=req_path,
                )
            return _read_bounded_stream(resp, max_bytes)

        raw = self._open_with_retry(
            "PROPFIND",
            rel_segs,
            data_factory=lambda: _PROPFIND_BODY,
            headers={
                "Depth": depth,
                "Content-Type": "application/xml; charset=utf-8",
                "Content-Length": str(len(_PROPFIND_BODY)),
            },
            trailing_slash=True,
            base_override=base_override,
            idempotent=True,
            response_handler=_handle,
        )
        if _XML_DANGEROUS_DECL_RE.search(raw):
            raise WebDavError(
                f"WebDAV PROPFIND {req_path} returned disallowed XML declaration",
                method="PROPFIND",
                path=req_path,
            )
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            raise WebDavError(
                f"WebDAV PROPFIND {req_path} returned invalid XML: {exc}",
                method="PROPFIND",
                path=req_path,
            ) from None

        entries: list[WebDavEntry] = []
        for elem in root:
            if _local_tag(elem.tag) != "response":
                continue
            href_raw = ""
            prop_elem: ET.Element | None = None
            for child in elem:
                lname = _local_tag(child.tag)
                if lname == "href":
                    href_raw = (child.text or "").strip()
                elif lname == "propstat":
                    status_text = ""
                    candidate_prop: ET.Element | None = None
                    for pchild in child:
                        plname = _local_tag(pchild.tag)
                        if plname == "status":
                            status_text = (pchild.text or "").strip()
                        elif plname == "prop":
                            candidate_prop = pchild
                    if candidate_prop is not None and (not status_text or " 200 " in f" {status_text} "):
                        prop_elem = candidate_prop
            if not href_raw:
                continue
            try:
                decoded_path = unquote(urlsplit(href_raw).path, encoding="utf-8", errors="strict")
            except UnicodeDecodeError:
                raise WebDavError(
                    f"WebDAV PROPFIND {req_path} returned non-UTF-8 percent-encoded href",
                    method="PROPFIND",
                    path=req_path,
                ) from None
            if depth == "1" and decoded_path.rstrip("/") == unquote(req_path).rstrip("/"):
                continue
            displayname = ""
            size: int | None = None
            etag: str | None = None
            last_modified: str | None = None
            is_collection = False
            if prop_elem is not None:
                for p in prop_elem:
                    plname = _local_tag(p.tag)
                    if plname == "displayname" and p.text:
                        displayname = p.text.strip()
                    elif plname == "getcontentlength" and p.text:
                        try:
                            size = int(p.text.strip())
                        except ValueError:
                            size = None
                    elif plname == "getetag" and p.text:
                        etag = p.text.strip() or None
                    elif plname == "getlastmodified" and p.text:
                        last_modified = p.text.strip() or None
                    elif plname == "resourcetype":
                        is_collection = any(_local_tag(rt.tag) == "collection" for rt in p)
            if href_raw.endswith("/"):
                is_collection = True
            path_name = decoded_path.rstrip("/").rsplit("/", 1)[-1]
            entries.append(
                WebDavEntry(
                    name=displayname or path_name,
                    href=decoded_path,
                    is_collection=is_collection,
                    size=size,
                    etag=etag,
                    last_modified=last_modified,
                )
            )
        return entries

    def propfind_children(
        self,
        rel_dir: str = "",
        *,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> list[WebDavEntry]:
        """List direct children of ``rel_dir`` via ``PROPFIND Depth: 1``."""
        segs = _split_clean_path(rel_dir, allow_empty=True)
        return self._propfind(segs, depth="1", max_bytes=max_bytes)
