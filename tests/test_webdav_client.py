from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import quote, unquote, urlsplit

import pytest

from mortis_rag_mcp.webdav import (
    WebDavAuthError,
    WebDavClient,
    WebDavError,
    WebDavNotFound,
    WebDavPreconditionFailed,
    WebDavRedirectError,
    WebDavTooLarge,
    parse_retry_after,
)


def _start_mock_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def _make_stateful_handler(state: dict):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _check_auth(self) -> bool:
            expected = state.get("auth")
            if expected is None:
                return True
            got = self.headers.get("Authorization")
            if got != expected:
                self.send_response(401)
                self.end_headers()
                return False
            return True

        def _path(self) -> str:
            return unquote(urlsplit(self.path).path, encoding="utf-8")

        def _record(self) -> None:
            state["requests"].append(
                {
                    "method": self.command,
                    "path": self._path(),
                    "raw_path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "if_match": self.headers.get("If-Match"),
                    "depth": self.headers.get("Depth"),
                }
            )

        def _maybe_override(self) -> bool:
            script = state.get("overrides", [])
            if script:
                item = script.pop(0)
                status = item["status"]
                self.send_response(status)
                for k, v in item.get("headers", {}).items():
                    self.send_header(k, v)
                body = item.get("body", b"")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD" and body:
                    self.wfile.write(body)
                return True
            return False

        def do_HEAD(self):
            self._record()
            if not self._check_auth() or self._maybe_override():
                return
            p = self._path()
            if p in state["dirs"]:
                self.send_response(200)
                self.send_header("Content-Type", "httpd/unix-directory")
                self.end_headers()
                return
            if p in state["files"]:
                body, etag = state["files"][p]
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                if etag:
                    self.send_header("ETag", etag)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            self._record()
            if not self._check_auth() or self._maybe_override():
                return
            p = self._path()
            if p not in state["files"]:
                self.send_response(404)
                self.end_headers()
                return
            body, etag = state["files"][p]
            self.send_response(200)
            if state.get("omit_content_length") is not True:
                self.send_header("Content-Length", str(len(body)))
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b""
            self._record()
            if not self._check_auth() or self._maybe_override():
                return
            p = self._path()
            if_match = self.headers.get("If-Match")
            existing = state["files"].get(p)
            if if_match and (existing is None or existing[1] != if_match):
                self.send_response(412)
                self.end_headers()
                return
            etag = f'W/"{hashlib.sha256(body).hexdigest()[:12]}"' if state.get("weak_etag") else f'"{hashlib.sha256(body).hexdigest()[:12]}"'
            state["files"][p] = (body, etag)
            self.send_response(201 if existing is None else 204)
            self.send_header("ETag", etag)
            self.end_headers()

        def do_DELETE(self):
            self._record()
            if not self._check_auth() or self._maybe_override():
                return
            p = self._path()
            if p in state["files"]:
                del state["files"][p]
                self.send_response(204)
            else:
                self.send_response(404)
            self.end_headers()

        def do_MKCOL(self):
            self._record()
            if not self._check_auth() or self._maybe_override():
                return
            p = self._path().rstrip("/")
            if p in state["dirs"]:
                self.send_response(state.get("mkcol_exists_status", 405))
                self.end_headers()
                return
            parent = p.rsplit("/", 1)[0]
            if parent and parent not in state["dirs"]:
                self.send_response(409)
                self.end_headers()
                return
            state["dirs"].add(p)
            self.send_response(201)
            self.end_headers()

        def do_PROPFIND(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            self._record()
            if not self._check_auth() or self._maybe_override():
                return
            xml_body = state.get("propfind_xml")
            if xml_body is None:
                p = self._path().rstrip("/")
                depth = self.headers.get("Depth", "1")
                if p and p not in state["dirs"]:
                    self.send_response(404)
                    self.end_headers()
                    return
                xml_body = _build_propfind_xml(p, state, depth=depth)
            payload = xml_body.encode("utf-8") if isinstance(xml_body, str) else xml_body
            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return Handler


def _build_propfind_xml(collection_path: str, state: dict, *, depth: str) -> str:
    items = [
        f'<D:response><D:href>{quote(collection_path + "/", safe="/")}</D:href>'
        "<D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop>"
        "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
    ]
    if depth == "1":
        prefix = collection_path.rstrip("/") + "/"
        for d in sorted(state["dirs"]):
            if d.startswith(prefix) and "/" not in d[len(prefix) :]:
                name = d[len(prefix) :]
                items.append(
                    f'<D:response><D:href>{quote(d + "/", safe="/")}</D:href>'
                    f"<D:propstat><D:prop><D:displayname>{name}</D:displayname>"
                    "<D:resourcetype><D:collection/></D:resourcetype></D:prop>"
                    "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                )
        for f, (body, etag) in sorted(state["files"].items()):
            if f.startswith(prefix) and "/" not in f[len(prefix) :]:
                name = f[len(prefix) :]
                items.append(
                    f'<D:response><D:href>{quote(f, safe="/")}</D:href>'
                    f"<D:propstat><D:prop><D:displayname>{name}</D:displayname>"
                    f"<D:getcontentlength>{len(body)}</D:getcontentlength>"
                    f"<D:getetag>{etag}</D:getetag><D:resourcetype/></D:prop>"
                    "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                )
    return '<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">' + "".join(items) + "</D:multistatus>"


def test_https_enforcement_and_embedded_credentials_rejected():
    with pytest.raises(ValueError, match="https://"):
        WebDavClient("http://dav.example.com/dav")
    with pytest.raises(ValueError, match="credentials"):
        WebDavClient("https://user:secret@dav.example.com/dav")
    with pytest.raises(ValueError, match="scheme"):
        WebDavClient("ftp://dav.example.com/dav")
    client = WebDavClient("http://127.0.0.1:8080/dav", allow_insecure_http=True, password="super-secret-password")
    assert "super-secret-password" not in repr(client)


def test_redirect_refused_and_no_auth_leak():
    leak_state = {"hit": False}

    class EvilTarget(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            leak_state["hit"] = True
            self.send_response(200)
            self.end_headers()

    evil_srv, evil_url = _start_mock_server(EvilTarget)
    auth_raw = base64.b64encode(b"alice:top-secret-pw").decode("ascii")
    state = {
        "auth": f"Basic {auth_raw}",
        "dirs": set(),
        "files": {},
        "requests": [],
        "overrides": [{"status": 302, "headers": {"Location": f"{evil_url}/steal"}}],
    }
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        client = WebDavClient(
            url + "/dav",
            username="alice",
            password="top-secret-pw",
            allow_insecure_http=True,
            max_retries=2,
            _sleep=lambda _s: None,
        )
        with pytest.raises(WebDavRedirectError) as exc_info:
            client.get_bytes("head.json")
        assert exc_info.value.status == 302
        assert "top-secret-pw" not in str(exc_info.value)
        assert auth_raw not in str(exc_info.value)
        assert leak_state["hit"] is False
        assert len(state["requests"]) == 1
    finally:
        srv.shutdown()
        evil_srv.shutdown()


def test_retry_after_seconds_and_http_date():
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("999", cap=60.0) == 60.0
    assert parse_retry_after("not-a-date") is None
    future = datetime.now(timezone.utc) + timedelta(seconds=5)
    parsed = parse_retry_after(format_datetime(future, usegmt=True), cap=60.0)
    assert parsed is not None and 2.0 <= parsed <= 6.0

    slept: list[float] = []
    state = {
        "auth": None,
        "dirs": {"/dav"},
        "files": {"/dav/a.bin": (b"hello", '"e1"')},
        "requests": [],
        "overrides": [
            {"status": 429, "headers": {"Retry-After": "2"}},
            {"status": 503, "headers": {"Retry-After": format_datetime(future, usegmt=True)}},
        ],
    }
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        client = WebDavClient(
            url + "/dav",
            allow_insecure_http=True,
            max_retries=3,
            _sleep=slept.append,
        )
        resp = client.get_bytes("a.bin")
        assert resp.data == b"hello"
        assert resp.etag == '"e1"'
        assert len(slept) == 2
        assert slept[0] == 2.0
        assert 2.0 <= slept[1] <= 6.0
    finally:
        srv.shutdown()


def test_non_idempotent_put_does_not_retry_on_503():
    slept: list[float] = []
    state = {
        "auth": None,
        "dirs": {"/dav"},
        "files": {},
        "requests": [],
        "overrides": [{"status": 503}],
    }
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        client = WebDavClient(url + "/dav", allow_insecure_http=True, max_retries=3, _sleep=slept.append)
        with pytest.raises(WebDavError) as exc_info:
            client.put_bytes("head.json", b"{}", idempotent=False)
        assert exc_info.value.status == 503
        assert len(state["requests"]) == 1
        assert slept == []
    finally:
        srv.shutdown()


def test_mkcol_step_by_step_201_405_and_409():
    state = {
        "auth": None,
        "dirs": {"/dav"},
        "files": {},
        "requests": [],
        "mkcol_exists_status": 405,
    }
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        client = WebDavClient(
            url + "/dav",
            base_dir="/mortis-sync",
            allow_insecure_http=True,
        )
        client.mkcol_all("main-vault/epochs/ep1/deltas")
        assert "/dav/mortis-sync/main-vault/epochs/ep1/deltas" in state["dirs"]
        mkcols = [r["path"] for r in state["requests"] if r["method"] == "MKCOL"]
        assert mkcols == [
            "/dav/mortis-sync/",
            "/dav/mortis-sync/main-vault/",
            "/dav/mortis-sync/main-vault/epochs/",
            "/dav/mortis-sync/main-vault/epochs/ep1/",
            "/dav/mortis-sync/main-vault/epochs/ep1/deltas/",
        ]
        # Second call sees 405 (already exists) and succeeds silently.
        client.mkcol_all("main-vault/epochs/ep1/deltas")
        # 409 on existing directory falls back to PROPFIND Depth:0 verification.
        state["mkcol_exists_status"] = 409
        client.mkcol_all("main-vault/epochs/ep1/deltas")
        # 409 on genuinely missing parent (not in dirs) fails cleanly.
        state["overrides"] = [{"status": 409}]
        with pytest.raises(WebDavError) as exc_info:
            WebDavClient(url + "/dav", base_dir="missing-parent", allow_insecure_http=True).mkcol_all("child")
        assert exc_info.value.status == 409
    finally:
        srv.shutdown()


def test_propfind_namespaces_and_utf8_percent_encoding():
    # Uses default xmlns="DAV:" and lowercase d: prefix mix with UTF-8 paths.
    xml_payload = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<multistatus xmlns="DAV:">'
        "<response><href>/dav/sync/</href><propstat><prop><resourcetype><collection/></resourcetype></prop>"
        "<status>HTTP/1.1 200 OK</status></propstat></response>"
        "<response><href>/dav/sync/%E7%AC%94%E8%AE%B0%20%E5%BA%93/</href><propstat><prop>"
        "<displayname>笔记 库</displayname><resourcetype><collection/></resourcetype>"
        "<getetag>W/&quot;dir1&quot;</getetag></prop><status>HTTP/1.1 200 OK</status></propstat></response>"
        "<response><href>/dav/sync/head%20v1.json</href><propstat><prop>"
        "<getcontentlength>42</getcontentlength><getetag>&quot;abc&quot;</getetag><resourcetype/>"
        "</prop><status>HTTP/1.1 200 OK</status></propstat></response>"
        "</multistatus>"
    )
    state = {"auth": None, "dirs": {"/dav", "/dav/sync"}, "files": {}, "requests": [], "propfind_xml": xml_payload}
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        client = WebDavClient(url + "/dav", base_dir="sync", allow_insecure_http=True)
        entries = client.propfind_children("")
        assert len(entries) == 2
        by_name = {e.name: e for e in entries}
        assert by_name["笔记 库"].is_collection is True
        assert by_name["笔记 库"].href == "/dav/sync/笔记 库/"
        assert by_name["笔记 库"].etag == 'W/"dir1"'
        assert by_name["head%20v1.json" if "head%20v1.json" in by_name else "head v1.json"].size == 42
    finally:
        srv.shutdown()


def test_propfind_rejects_doctype_entity_declaration():
    state = {
        "auth": None,
        "dirs": {"/dav"},
        "files": {},
        "requests": [],
        "propfind_xml": b'<!DOCTYPE foo [<!ENTITY xxe "boom">]><D:multistatus xmlns:D="DAV:"/>',
    }
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        client = WebDavClient(url + "/dav", allow_insecure_http=True)
        with pytest.raises(WebDavError, match="disallowed XML"):
            client.propfind_children("")
    finally:
        srv.shutdown()


def test_etag_if_match_weak_etag_and_412():
    state = {"auth": None, "dirs": {"/dav"}, "files": {}, "requests": [], "weak_etag": True}
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        client = WebDavClient(url + "/dav", allow_insecure_http=True)
        put1 = client.put_bytes("head.json", b'{"seq":1}', content_type="application/json")
        assert put1.etag and put1.etag.startswith('W/"')
        stat = client.head("head.json")
        assert stat is not None and stat.etag == put1.etag
        put2 = client.put_bytes("head.json", b'{"seq":2}', if_match=put1.etag)
        assert put2.etag and put2.etag != put1.etag
        with pytest.raises(WebDavPreconditionFailed):
            client.put_bytes("head.json", b'{"seq":3}', if_match=put1.etag)
        assert client.delete("head.json") is True
        assert client.delete("head.json") is False
        assert client.head("head.json") is None
        with pytest.raises(WebDavNotFound):
            client.get_bytes("head.json")
    finally:
        srv.shutdown()


def test_streaming_put_get_and_byte_limit_truncation(tmp_path):
    state = {"auth": None, "dirs": {"/dav"}, "files": {}, "requests": [], "omit_content_length": True}
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        src = tmp_path / "payload.bin"
        payload = b"0123456789abcdef" * 5000  # 80 KB
        src.write_bytes(payload)
        client = WebDavClient(url + "/dav", allow_insecure_http=True)
        res = client.put_file("big.bin", src, idempotent=True)
        assert res.status == 201

        dest = tmp_path / "out.bin"
        dl = client.get_to_file("big.bin", dest, max_bytes=len(payload))
        assert dl.size == len(payload)
        assert dl.sha256 == hashlib.sha256(payload).hexdigest()
        assert dest.read_bytes() == payload

        capped = tmp_path / "capped.bin"
        with pytest.raises(WebDavTooLarge):
            client.get_to_file("big.bin", capped, max_bytes=1024)
        assert not capped.exists()
        assert list(tmp_path.glob("*.tmp")) == []
    finally:
        srv.shutdown()


def test_auth_error_redacts_password_and_header():
    secret = "p@ssword-VerySecret-123"
    basic = base64.b64encode(f"bob:{secret}".encode("utf-8")).decode("ascii")
    state = {"auth": f"Basic {basic}", "dirs": {"/dav"}, "files": {}, "requests": []}
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        client = WebDavClient(
            url + "/dav",
            username="bob",
            password="wrong-secret-value",
            allow_insecure_http=True,
        )
        with pytest.raises(WebDavAuthError) as exc_info:
            client.get_bytes("head.json")
        assert exc_info.value.status == 401
        assert "wrong-secret-value" not in str(exc_info.value)
        assert "Authorization:" not in str(exc_info.value)
    finally:
        srv.shutdown()


def test_has_missing_parent_distinguishes_404_from_existing_or_errors():
    state = {
        "auth": None,
        "dirs": {"/dav", "/dav/sync-root", "/dav/sync-root/existing"},
        "files": {},
        "requests": [],
    }
    srv, url = _start_mock_server(_make_stateful_handler(state))
    try:
        missing_base = WebDavClient(
            url + "/dav", base_dir="/no-such-base", allow_insecure_http=True, max_retries=0
        )
        assert missing_base.has_missing_parent("kb/head.json") is True

        existing_base = WebDavClient(
            url + "/dav", base_dir="/sync-root", allow_insecure_http=True, max_retries=0
        )
        assert existing_base.has_missing_parent("missing-kb/head.json") is True
        assert existing_base.has_missing_parent("existing/head.json") is False
    finally:
        srv.shutdown()

    class BlockerHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_PROPFIND(self):
            p = unquote(urlsplit(self.path).path, encoding="utf-8").rstrip("/")
            rtype = "<D:collection/>" if p == "/dav/sync-root" else ""
            body = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:multistatus xmlns:D="DAV:">'
                f"<D:response><D:href>{quote(p)}</D:href>"
                f"<D:propstat><D:prop><D:resourcetype>{rtype}</D:resourcetype></D:prop>"
                "<D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
                "</D:response></D:multistatus>"
            ).encode("utf-8")
            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv2, url2 = _start_mock_server(BlockerHandler)
    try:
        client = WebDavClient(
            url2 + "/dav", base_dir="/sync-root", allow_insecure_http=True, max_retries=0
        )
        assert client.has_missing_parent("blocker/head.json") is False
    finally:
        srv2.shutdown()


def test_has_missing_parent_returns_false_on_non_404_error():
    class ErrorHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_PROPFIND(self):
            self.send_response(500)
            self.end_headers()

    srv, url = _start_mock_server(ErrorHandler)
    try:
        client = WebDavClient(
            url + "/dav", base_dir="/sync-root", allow_insecure_http=True, max_retries=0
        )
        assert client.has_missing_parent("kb/head.json") is False
    finally:
        srv.shutdown()
