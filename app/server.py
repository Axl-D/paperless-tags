#!/usr/bin/env python3
"""Paperless Tags backend: serves the SPA and proxies a strict allowlist of Paperless API calls.

Security model (self-hosting):
- HTTP Basic auth required on everything except /healthz (APP_USER + APP_PASSWORD[_FILE]).
- Mutating requests require a same-origin Origin header, JSON Content-Type (DELETE excepted),
  and pass a path/method/body allowlist before being forwarded.
- The Paperless API token is read server-side (PAPERLESS_TOKEN or PAPERLESS_TOKEN_FILE)
  and never exposed to the browser.
- Security headers (CSP, nosniff, frame options, referrer policy) are added to every response.
- Upstream responses are streamed; HEAD does not download the body.
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
PORT = int(os.environ.get("PORT", "8092"))
CACHE_TTL = 15.0
MAX_JSON_BODY = 1_000_000
STREAM_CHUNK = 65536


def read_secret(value_env: str, file_env: str) -> str:
    path = os.environ.get(file_env, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise SystemExit(f"Cannot read {file_env} ({path}): {e}")
    return os.environ.get(value_env, "").strip()


BASE = os.environ.get("PAPERLESS_URL", "http://paperless:8000").rstrip("/")
TOKEN = read_secret("PAPERLESS_TOKEN", "PAPERLESS_TOKEN_FILE")
APP_USER = os.environ.get("APP_USER", "admin")
APP_PASSWORD = read_secret("APP_PASSWORD", "APP_PASSWORD_FILE")
PAPERLESS_PUBLIC_URL = os.environ.get("PAPERLESS_PUBLIC_URL", "").strip().rstrip("/")
EXTRA_ORIGINS = {o.strip().lower().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()}

if not TOKEN:
    raise SystemExit("PAPERLESS_TOKEN or PAPERLESS_TOKEN_FILE is required")
if not APP_PASSWORD:
    raise SystemExit("APP_PASSWORD or APP_PASSWORD_FILE is required (refusing to start unauthenticated)")

CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "frame-src 'self'; "
    "object-src 'self'; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'self'"
)

# ---------- Allowlist ----------
RE_DOC_ASSET = re.compile(r"^/api/documents/(\d+)/(thumb|preview|download)/$")
RE_DOC = re.compile(r"^/api/documents/(\d+)/$")
RE_TAG = re.compile(r"^/api/tags/(\d+)/$")
RE_TAG_LIST = re.compile(r"^/api/tags/$")
RE_BULK = re.compile(r"^/api/documents/bulk_edit/$")


def _is_int_list(v) -> bool:
    return isinstance(v, list) and len(v) <= 5000 and all(
        isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in v
    )


def _valid_name(v) -> bool:
    return isinstance(v, str) and bool(v.strip()) and len(v) <= 128


def validate_mutation(method: str, path: str, payload):
    """Return sanitized body bytes for the upstream request, or raise."""
    if method in ("GET", "HEAD"):
        if RE_DOC_ASSET.fullmatch(path):
            return None
        raise PermissionError("endpoint not allowed")
    if payload is not None and not isinstance(payload, dict):
        raise ValueError("JSON object required")

    if method == "PATCH":
        if RE_DOC.fullmatch(path):
            if not payload or not set(payload) <= {"title", "tags"}:
                raise PermissionError("fields not allowed")
            clean = {}
            if "title" in payload:
                t = payload["title"]
                if not isinstance(t, str) or not t.strip() or len(t) > 512:
                    raise ValueError("invalid title")
                clean["title"] = t.strip()
            if "tags" in payload:
                if not _is_int_list(payload["tags"]):
                    raise ValueError("invalid tags")
                clean["tags"] = payload["tags"]
            return json.dumps(clean).encode("utf-8")
        if RE_TAG.fullmatch(path):
            if not payload or set(payload) != {"name"} or not _valid_name(payload["name"]):
                raise ValueError("invalid tag rename body")
            return json.dumps({"name": payload["name"].strip()}).encode("utf-8")
        raise PermissionError("endpoint not allowed")

    if method == "POST":
        if RE_BULK.fullmatch(path):
            if not payload or set(payload) != {"documents", "method", "parameters"}:
                raise ValueError("invalid bulk_edit body")
            if payload.get("method") != "delete" or payload.get("parameters") not in ({}, None):
                raise PermissionError("bulk method not allowed")
            if not _is_int_list(payload.get("documents")) or not payload["documents"]:
                raise ValueError("invalid documents list")
            return json.dumps({"documents": payload["documents"], "method": "delete", "parameters": {}}).encode("utf-8")
        if RE_TAG_LIST.fullmatch(path):
            if not payload or set(payload) != {"name"} or not _valid_name(payload["name"]):
                raise ValueError("invalid tag create body")
            return json.dumps({"name": payload["name"].strip()}).encode("utf-8")
        raise PermissionError("endpoint not allowed")

    if method == "DELETE":
        if RE_TAG.fullmatch(path):
            if payload not in (None, {}):
                raise ValueError("DELETE takes no body")
            return None
        raise PermissionError("endpoint not allowed")

    raise PermissionError("method not allowed")


def validate_read(method: str, path: str):
    if not RE_DOC_ASSET.fullmatch(path):
        raise PermissionError("endpoint not allowed")


# ---------- Bootstrap cache ----------
_lock = threading.Lock()
_cache: dict = {"at": 0.0, "data": None}


def papi_get(path: str, params: dict | None = None):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    req = urllib.request.Request(BASE + path + q, headers={"Authorization": f"Token {TOKEN}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def get_all(path: str, params: dict | None = None):
    out, page = [], 1
    while True:
        p = dict(params or {})
        p.update({"page_size": 1000, "page": page})
        d = papi_get(path, p)
        out.extend(d.get("results", []))
        if not d.get("next"):
            break
        page += 1
    return out


def build_bootstrap():
    tags = get_all("/api/tags/")
    correspondents = get_all("/api/correspondents/")
    types = get_all("/api/document_types/")
    docs = get_all("/api/documents/", {
        "fields": "id,title,created,added,tags,correspondent,document_type,page_count,original_file_name",
        "ordering": "-created",
        "trashed": "false",
    })
    return {
        "generated_at": time.time(),
        "paperless_url": PAPERLESS_PUBLIC_URL or None,
        "tags": [{
            "id": t["id"], "name": t["name"], "color": t.get("color"),
            "document_count": t.get("document_count"),
            "is_inbox_tag": t.get("is_inbox_tag", False),
        } for t in tags],
        "correspondents": [{"id": c["id"], "name": c["name"]} for c in correspondents],
        "document_types": [{"id": x["id"], "name": x["name"]} for x in types],
        "documents": docs,
    }


def bootstrap(refresh: bool = False):
    with _lock:
        if not refresh and _cache["data"] is not None and time.time() - _cache["at"] < CACHE_TTL:
            return _cache["data"]
    data = build_bootstrap()
    with _lock:
        _cache["data"] = data
        _cache["at"] = time.time()
    return data


MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if len(args) > 1 and str(args[1]).startswith(("4", "5")):
            print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    # ---------- security ----------
    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", CSP)
        super().end_headers()

    def check_auth(self) -> bool:
        hdr = self.headers.get("Authorization", "")
        if hdr.startswith("Basic "):
            try:
                raw = base64.b64decode(hdr[6:].strip(), validate=True).decode("utf-8")
                user, _, pw = raw.partition(":")
                return hmac.compare_digest(user, APP_USER) and hmac.compare_digest(pw, APP_PASSWORD)
            except Exception:
                pass
        return False

    def require_auth(self) -> bool:
        if self.check_auth():
            return True
        self.send_json({"error": "authentication required"}, status=401,
                       extra_headers={"WWW-Authenticate": 'Basic realm="Paperless Tags", charset="UTF-8"'})
        return False

    def origin_allowed(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site == "cross-site":
            return False
        if not origin:
            return False
        norm = origin.lower().rstrip("/")
        if norm in EXTRA_ORIGINS:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        try:
            p = urllib.parse.urlparse(origin)
        except Exception:
            return False
        return p.scheme in ("http", "https") and p.netloc.lower() == host

    # ---------- helpers ----------
    def send_json(self, obj, status=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_bytes(self, body: bytes, ctype: str, status=200, cache="no-cache"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if n < 0 or n > MAX_JSON_BODY:
            raise ValueError("body too large")
        return self.rfile.read(n) if n else b""

    def stream_upstream(self, r):
        self.send_response(r.status)
        self.send_header("Content-Type", r.headers.get("Content-Type", "application/octet-stream"))
        length = r.headers.get("Content-Length")
        if length is not None:
            self.send_header("Content-Length", length)
        else:
            self.send_header("Connection", "close")
            self.close_connection = True
        disp = r.headers.get("Content-Disposition")
        if disp:
            self.send_header("Content-Disposition", disp)
        url = r.geturl()
        cache = "private, max-age=600" if any(k in url for k in ("/thumb/", "/preview/", "/download/")) else "no-store"
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command == "HEAD":
            return
        while True:
            chunk = r.read(STREAM_CHUNK)
            if not chunk:
                break
            self.wfile.write(chunk)

    def proxy_read(self, path: str):
        req = urllib.request.Request(BASE + path, headers={"Authorization": f"Token {TOKEN}"}, method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                self.stream_upstream(r)
        except urllib.error.HTTPError as e:
            data = e.read(65536)
            self.send_bytes(data or b"{}", e.headers.get("Content-Type", "application/json"), status=e.code)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e)}, status=502)

    def proxy_write(self, path: str, body: bytes):
        req = urllib.request.Request(
            BASE + path, data=body, method=self.command,
            headers={"Authorization": f"Token {TOKEN}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                self.stream_upstream(r)
        except urllib.error.HTTPError as e:
            data = e.read(65536)
            self.send_bytes(data or b"{}", e.headers.get("Content-Type", "application/json"), status=e.code)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e)}, status=502)

    def handle_mutation(self, method: str):
        path = urllib.parse.urlparse(self.path).path
        if not self.origin_allowed():
            return self.send_json({"error": "cross-origin request rejected"}, status=403)
        try:
            raw = self.read_body()
            if method in ("POST", "PATCH"):
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    return self.send_json({"error": "Content-Type must be application/json"}, status=415)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            else:
                payload = json.loads(raw.decode("utf-8")) if raw else None
            body = validate_mutation(method, path, payload)
        except PermissionError as e:
            return self.send_json({"error": f"forbidden: {e}"}, status=403)
        except (ValueError, UnicodeDecodeError) as e:
            return self.send_json({"error": f"bad request: {e}"}, status=400)
        return self.proxy_write(path, body or b"")

    # ---------- routes ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            return self.send_json({"ok": True})
        if not self.require_auth():
            return
        if path == "/api/bootstrap":
            refresh = "refresh=1" in (parsed.query or "")
            try:
                return self.send_json(bootstrap(refresh=refresh))
            except Exception as e:  # noqa: BLE001
                return self.send_json({"error": str(e)}, status=502)
        if path.startswith("/api/"):
            try:
                validate_read("GET", path)
            except PermissionError as e:
                return self.send_json({"error": f"forbidden: {e}"}, status=403)
            return self.proxy_read(self.path)
        self.serve_static(path)

    def do_HEAD(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/healthz":
            return self.send_json({"ok": True})
        if not self.require_auth():
            return
        if path.startswith("/api/"):
            try:
                validate_read("HEAD", path)
            except PermissionError as e:
                return self.send_json({"error": f"forbidden: {e}"}, status=403)
            return self.proxy_read(self.path)
        self.serve_static(path)

    def do_POST(self):
        if not self.require_auth():
            return
        return self.handle_mutation("POST")

    def do_PATCH(self):
        if not self.require_auth():
            return
        return self.handle_mutation("PATCH")

    def do_PUT(self):
        if not self.require_auth():
            return
        return self.send_json({"error": "method not allowed"}, status=405)

    def do_DELETE(self):
        if not self.require_auth():
            return
        return self.handle_mutation("DELETE")

    def do_OPTIONS(self):
        return self.send_json({"error": "method not allowed"}, status=405)

    def serve_static(self, path: str):
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        f = (STATIC / rel).resolve()
        try:
            f.relative_to(STATIC)
        except ValueError:
            return self.send_json({"error": "bad path"}, status=400)
        if not f.is_file():
            return self.send_json({"error": "not found"}, status=404)
        self.send_bytes(f.read_bytes(), MIME.get(f.suffix, "application/octet-stream"))


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print(f"paperless-tags listening on :{PORT} -> {BASE} (auth user={APP_USER})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
