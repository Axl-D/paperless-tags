#!/usr/bin/env python3
"""Paperless Tags backend: serves the SPA and proxies a strict allowlist of Paperless API calls.

Security model (self-hosting):
- Users sign in with their Paperless-ngx username and password. The server exchanges them
  for a Paperless API token via POST /api/token/, stores it in an in-memory session and
  sets an HttpOnly SameSite=Strict session cookie. No separate app credentials exist.
- Every route except /healthz, /login and its assets requires a valid session.
- Mutating requests require a same-origin Origin header, JSON Content-Type (DELETE excepted),
  and pass a path/method/body allowlist before being forwarded.
- Api calls are made with the signed-in user's Paperless token (server-side, never exposed).
- Security headers (CSP, nosniff, frame options, referrer policy) are added to every response.
- Upstream responses are streamed; HEAD does not download the body.
"""
from __future__ import annotations

import base64
import hashlib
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
COOKIE_NAME = "pt_session"
SESSION_TTL = 30 * 24 * 3600
LOGIN_WINDOW = 300
LOGIN_MAX_FAILS = 15


def read_secret(value_env: str, file_env: str) -> str:
    path = os.environ.get(file_env, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise SystemExit(f"Cannot read {file_env} ({path}): {e}")
    return os.environ.get(value_env, "").strip()


BASE = os.environ.get("PAPERLESS_URL", "http://paperless:8000").rstrip("/")
PAPERLESS_PUBLIC_URL = os.environ.get("PAPERLESS_PUBLIC_URL", "").strip().rstrip("/")
EXTRA_ORIGINS = {o.strip().lower().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()}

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

SESSION_SECRET = os.urandom(32)
_sessions: dict[str, dict] = {}
_sessions_lock = threading.Lock()


def _sign(sid: str) -> str:
    return hmac.new(SESSION_SECRET, sid.encode("utf-8"), hashlib.sha256).hexdigest()


def create_session(user: str, token: str) -> str:
    sid = base64.urlsafe_b64encode(os.urandom(24)).decode("ascii").rstrip("=")
    now = time.time()
    with _sessions_lock:
        # prune expired sessions
        for k in [k for k, v in _sessions.items() if v["exp"] < now]:
            _sessions.pop(k, None)
        _sessions[sid] = {"user": user, "token": token, "exp": now + SESSION_TTL}
    return sid + "." + _sign(sid)


def session_from_cookie(cookie: str):
    try:
        sid, sig = cookie.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sign(sid)):
            return None
        with _sessions_lock:
            sess = _sessions.get(sid)
            if not sess:
                return None
            if sess["exp"] < time.time():
                _sessions.pop(sid, None)
                return None
            return dict(sess, sid=sid)
    except Exception:
        return None


def drop_session(cookie: str) -> None:
    try:
        sid = cookie.rsplit(".", 1)[0]
    except Exception:
        return
    with _sessions_lock:
        _sessions.pop(sid, None)


def paperless_login(username: str, password: str) -> str:
    """Exchange Paperless username/password for a Paperless API token."""
    body = json.dumps({"username": username, "password": password}).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/api/token/", data=body, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    token = data.get("token") if isinstance(data, dict) else None
    if not token or not isinstance(token, str):
        raise ValueError("no token in Paperless response")
    return token


_login_fails: dict[str, list[float]] = {}
_login_fails_lock = threading.Lock()


def login_rate_limited(ip: str) -> bool:
    now = time.time()
    with _login_fails_lock:
        arr = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW]
        _login_fails[ip] = arr
        return len(arr) >= LOGIN_MAX_FAILS


def record_login_fail(ip: str) -> None:
    with _login_fails_lock:
        _login_fails.setdefault(ip, []).append(time.time())


def clear_login_fails(ip: str) -> None:
    with _login_fails_lock:
        _login_fails.pop(ip, None)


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
_cache: dict = {}


def papi_get(path: str, token: str, params: dict | None = None):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    req = urllib.request.Request(BASE + path + q, headers={"Authorization": f"Token {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def get_all(path: str, token: str, params: dict | None = None):
    out, page = [], 1
    while True:
        p = dict(params or {})
        p.update({"page_size": 1000, "page": page})
        d = papi_get(path, token, p)
        out.extend(d.get("results", []))
        if not d.get("next"):
            break
        page += 1
    return out


def build_bootstrap(token: str):
    tags = get_all("/api/tags/", token)
    correspondents = get_all("/api/correspondents/", token)
    types = get_all("/api/document_types/", token)
    docs = get_all("/api/documents/", token, {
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


def bootstrap(token: str, refresh: bool = False):
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with _lock:
        entry = _cache.get(key)
        if not refresh and entry and time.time() - entry["at"] < CACHE_TTL:
            return entry["data"]
    data = build_bootstrap(token)
    with _lock:
        _cache[key] = {"at": time.time(), "data": data}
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

    def get_cookie(self, name: str):
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v.strip()
        return None

    def cookie_header(self, token: str) -> str:
        secure = (self.headers.get("X-Forwarded-Proto", "").lower() == "https") or os.environ.get("COOKIE_SECURE") == "1"
        return (
            f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; "
            f"Max-Age={SESSION_TTL}" + ("; Secure" if secure else "")
        )

    def current_session(self):
        tok = self.get_cookie(COOKIE_NAME)
        return session_from_cookie(tok) if tok else None

    def check_auth(self) -> bool:
        return self.current_session() is not None

    def require_auth(self) -> bool:
        if self.check_auth():
            return True
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/") or self.command in ("POST", "PATCH", "PUT", "DELETE"):
            self.send_json({"error": "authentication required"}, status=401)
            return False
        self.send_response(302)
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()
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
        sess = self.current_session()
        if not sess:
            return self.send_json({"error": "authentication required"}, status=401)
        req = urllib.request.Request(BASE + path, headers={"Authorization": f"Token {sess['token']}"}, method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                self.stream_upstream(r)
        except urllib.error.HTTPError as e:
            data = e.read(65536)
            self.send_bytes(data or b"{}", e.headers.get("Content-Type", "application/json"), status=e.code)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e)}, status=502)

    def proxy_write(self, path: str, body: bytes):
        sess = self.current_session()
        if not sess:
            return self.send_json({"error": "authentication required"}, status=401)
        req = urllib.request.Request(
            BASE + path, data=body, method=self.command,
            headers={"Authorization": f"Token {sess['token']}", "Content-Type": "application/json"},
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

    def handle_login(self):
        if not self.origin_allowed():
            return self.send_json({"error": "cross-origin request rejected"}, status=403)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self.send_json({"error": "Content-Type must be application/json"}, status=415)
        ip = self.client_address[0]
        if login_rate_limited(ip):
            return self.send_json({"error": "Too many attempts. Try again in a few minutes."}, status=429)
        try:
            raw = self.read_body()
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            return self.send_json({"error": "bad request"}, status=400)
        if not isinstance(payload, dict):
            return self.send_json({"error": "bad request"}, status=400)
        user = str(payload.get("username") or "").strip()
        pw = str(payload.get("password") or "")
        if not user or not pw:
            return self.send_json({"error": "Enter your Paperless username and password"}, status=400)
        try:
            token = paperless_login(user, pw)
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403):
                record_login_fail(ip)
                time.sleep(0.25)
                return self.send_json({"error": "Invalid Paperless username or password"}, status=401)
            return self.send_json({"error": f"Paperless login failed ({e.code})"}, status=502)
        except Exception:
            return self.send_json({"error": "Could not reach Paperless"}, status=502)
        clear_login_fails(ip)
        cookie = create_session(user, token)
        return self.send_json({"ok": True, "user": user}, extra_headers={"Set-Cookie": self.cookie_header(cookie)})

    def handle_logout(self):
        if not self.origin_allowed():
            return self.send_json({"error": "cross-origin request rejected"}, status=403)
        tok = self.get_cookie(COOKIE_NAME)
        if tok:
            drop_session(tok)
        secure = (self.headers.get("X-Forwarded-Proto", "").lower() == "https") or os.environ.get("COOKIE_SECURE") == "1"
        cookie = f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0" + ("; Secure" if secure else "")
        return self.send_json({"ok": True}, extra_headers={"Set-Cookie": cookie})

    # ---------- routes ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            return self.send_json({"ok": True})
        if path in ("/login", "/login.html"):
            if self.check_auth():
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self.serve_static("/login.html")
        if path in ("/login.css", "/login.js"):
            return self.serve_static(path)
        if not self.require_auth():
            return
        if path == "/api/bootstrap":
            sess = self.current_session()
            if not sess:
                return self.send_json({"error": "authentication required"}, status=401)
            refresh = "refresh=1" in (parsed.query or "")
            try:
                return self.send_json(bootstrap(sess["token"], refresh=refresh))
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
        if path in ("/login", "/login.html"):
            return self.serve_static("/login.html")
        if path in ("/login.css", "/login.js"):
            return self.serve_static(path)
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
        path = urllib.parse.urlparse(self.path).path
        if path == "/auth/login":
            return self.handle_login()
        if path == "/auth/logout":
            return self.handle_logout()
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
    print(f"paperless-tags listening on :{PORT} -> {BASE} (login with Paperless credentials)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
