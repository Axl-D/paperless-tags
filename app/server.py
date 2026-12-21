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
import codecs
import datetime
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
CACHE_TTL = 5.0
MAX_JSON_BODY = 1_000_000
STREAM_CHUNK = 65536
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "120"))
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "32"))
COOKIE_NAME = "pt_session"
VERSION = "0.1.0"
SESSION_TTL = 30 * 24 * 3600
LOGIN_WINDOW = 300
LOGIN_MAX_FAILS = 15
MAX_TRASH_ITEMS = 20000
MAX_TRASH_PAGES = 100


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
    "worker-src 'self'; "
    "manifest-src 'self'; "
    "frame-ancestors 'self'"
)

SESSION_SECRET = os.urandom(32)
_sessions: dict[str, dict] = {}
_sessions_lock = threading.Lock()

# Bootstrap cache: full per-user datasets keyed by sha256(Paperless token).
_lock = threading.Lock()
_cache: dict = {}
_cache_gen: dict = {}  # token key -> (purge generation, timestamp)
CACHE_MAX_AGE = 3600.0
CACHE_MAX_ENTRIES = 64


def _cache_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def drop_token_cache(token: str) -> None:
    key = _cache_key(token)
    with _lock:
        prev = _cache_gen.get(key)
        _cache_gen[key] = ((prev[0] if prev else 0) + 1, time.time())
        _cache.pop(key, None)


def _sign(sid: str) -> str:
    return hmac.new(SESSION_SECRET, sid.encode("utf-8"), hashlib.sha256).hexdigest()


def create_session(user: str, token: str) -> str:
    sid = base64.urlsafe_b64encode(os.urandom(24)).decode("ascii").rstrip("=")
    now = time.time()
    expired_tokens = []
    with _sessions_lock:
        # prune expired sessions (their bootstrap cache entries go too)
        for k in [k for k, v in _sessions.items() if v["exp"] < now]:
            s = _sessions.pop(k, None)
            if s:
                expired_tokens.append(s["token"])
        _sessions[sid] = {"user": user, "token": token, "exp": now + SESSION_TTL}
    for tok in expired_tokens:
        drop_token_cache(tok)
    return sid + "." + _sign(sid)


def session_from_cookie(cookie: str):
    try:
        sid, sig = cookie.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sign(sid)):
            return None
        expired_token = None
        with _sessions_lock:
            sess = _sessions.get(sid)
            if not sess:
                return None
            if sess["exp"] < time.time():
                _sessions.pop(sid, None)
                expired_token = sess["token"]
            else:
                return dict(sess, sid=sid)
        if expired_token:
            drop_token_cache(expired_token)
        return None
    except Exception:
        return None


def drop_session(cookie: str) -> None:
    try:
        sid = cookie.rsplit(".", 1)[0]
    except Exception:
        return
    with _sessions_lock:
        sess = _sessions.pop(sid, None)
    if sess:
        drop_token_cache(sess["token"])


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
RE_TRASH = re.compile(r"^/api/trash/$")
RE_TASK_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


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
            if not payload:
                raise PermissionError("fields not allowed")
            allowed = {"title", "created", "correspondent", "document_type"}
            if not set(payload) <= allowed:
                raise PermissionError("fields not allowed")
            clean = {}
            if "title" in payload:
                t = payload["title"]
                if not isinstance(t, str) or not t.strip() or len(t) > 512:
                    raise ValueError("invalid title")
                clean["title"] = t.strip()
            if "created" in payload:
                c = payload["created"]
                if not isinstance(c, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", c):
                    raise ValueError("invalid created date")
                try:
                    datetime.date.fromisoformat(c)
                except ValueError:
                    raise ValueError("invalid created date")
                clean["created"] = c
            for f in ("correspondent", "document_type"):
                if f in payload:
                    v = payload[f]
                    if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v <= 0):
                        raise ValueError(f"invalid {f}")
                    clean[f] = v
            if not clean:
                raise ValueError("no fields to update")
            return json.dumps(clean).encode("utf-8")
        if RE_TAG.fullmatch(path):
            if not payload:
                raise PermissionError("fields not allowed")
            fields = set(payload)
            if fields == {"name"}:
                if not _valid_name(payload["name"]):
                    raise ValueError("invalid tag rename body")
                return json.dumps({"name": payload["name"].strip()}).encode("utf-8")
            if fields == {"color"}:
                c = payload["color"]
                if not isinstance(c, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c):
                    raise ValueError("invalid tag color")
                return json.dumps({"color": c.lower()}).encode("utf-8")
            raise PermissionError("fields not allowed")
        raise PermissionError("endpoint not allowed")

    if method == "POST":
        if RE_BULK.fullmatch(path):
            if not payload or set(payload) != {"documents", "method", "parameters"}:
                raise ValueError("invalid bulk_edit body")
            m = payload.get("method")
            params = payload.get("parameters")
            if m == "delete":
                if params not in ({}, None):
                    raise ValueError("delete takes empty parameters")
                clean_params = {}
            elif m in ("add_tag", "remove_tag"):
                if not isinstance(params, dict) or set(params) != {"tag"} or not isinstance(params["tag"], int) \
                        or isinstance(params["tag"], bool) or params["tag"] <= 0:
                    raise ValueError("invalid tag parameters")
                clean_params = {"tag": params["tag"]}
            else:
                raise PermissionError("bulk method not allowed")
            if not _is_int_list(payload.get("documents")) or not payload["documents"]:
                raise ValueError("invalid documents list")
            return json.dumps({"documents": payload["documents"], "method": m, "parameters": clean_params}).encode("utf-8")
        if RE_TRASH.fullmatch(path):
            if not payload or set(payload) != {"action", "documents"}:
                raise ValueError("invalid trash body")
            if payload.get("action") != "restore":
                raise PermissionError("trash action not allowed")
            if not _is_int_list(payload.get("documents")) or not payload["documents"]:
                raise ValueError("invalid documents list")
            return json.dumps({"action": "restore", "documents": payload["documents"]}).encode("utf-8")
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


DOC_SEARCH_ORDERING = {"-created", "created", "-added", "title", "-title"}
DOC_SEARCH_FIELDS = "id,title,created,added,tags,correspondent,document_type,page_count,original_file_name"


def parse_doc_search(query: str) -> dict:
    """Validate the hybrid search query and build the upstream Paperless params."""
    qs = urllib.parse.parse_qs(query)

    def one(k: str, default: str = "") -> str:
        return (qs.get(k) or [default])[0]

    q = one("q").strip()
    if len(q) > 200:
        raise ValueError("query too long")

    def int_opt(k: str, default: int, lo: int, hi: int) -> int:
        raw = one(k, str(default))
        try:
            n = int(raw)
        except ValueError:
            raise ValueError(f"invalid {k}")
        if n < lo or n > hi:
            raise ValueError(f"invalid {k}")
        return n

    page = int_opt("page", 1, 1, 500)
    page_size = int_opt("page_size", 48, 1, 100)
    ordering = one("ordering", "-created")
    if ordering not in DOC_SEARCH_ORDERING:
        raise ValueError("invalid ordering")

    def int_list(k: str, max_n: int = 50) -> list[int]:
        raw = one(k).strip()
        if not raw:
            return []
        parts = raw.split(",")
        if len(parts) > max_n:
            raise ValueError(f"too many {k}")
        out = []
        for part in parts:
            part = part.strip()
            if not part.isdigit() or int(part) <= 0:
                raise ValueError(f"invalid {k}")
            out.append(int(part))
        return out

    inc = int_list("inc")
    exc = int_list("exc")
    match = one("match", "all")
    if match not in ("all", "any"):
        raise ValueError("invalid match")
    year = one("year", "").strip()
    if year and not re.fullmatch(r"\d{4}", year):
        raise ValueError("invalid year")

    params = {
        "fields": DOC_SEARCH_FIELDS,
        "ordering": ordering,
        "page_size": page_size,
        "page": page,
    }
    if q:
        params["query"] = q
    if inc:
        params["tags__id__all" if match == "all" else "tags__id__in"] = ",".join(map(str, inc))
    if exc:
        params["tags__id__none"] = ",".join(map(str, exc))
    if year:
        params["created__year"] = year
    return params


# ---------- Bootstrap cache ----------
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


def iter_json_results(resp, meta: dict | None = None, chunk_size: int = STREAM_CHUNK,
                      max_item_bytes: int = 4 * 1024 * 1024):
    """Yield each object of the top-level "results" array of a paginated Paperless response.

    Reads the response incrementally and parses one result object at a time, dropping the
    consumed bytes after each item. Paperless /api/trash/ does not support a ``fields``
    projection (verified on 3.6.2), so full document serializers including OCR ``content``
    are on the wire; this keeps them from piling up in parsed Python memory. Top-level
    fields other than "results" (count/next/previous) are stored in ``meta``.
    """
    decoder = json.JSONDecoder()
    utf8 = codecs.getincrementaldecoder("utf-8")()
    buf = ""
    eof = False
    if meta is None:
        meta = {}

    def more() -> bool:
        nonlocal buf, eof
        if eof:
            return False
        raw = resp.read(chunk_size)
        if not raw:
            buf += utf8.decode(b"", final=True)
            eof = True
            return False
        buf += utf8.decode(raw)
        return True

    def decode_at(i: int):
        while True:
            while i < len(buf) and buf[i] in " \t\r\n:":
                i += 1
            if i >= len(buf):
                if not more():
                    raise ValueError("unexpected end of JSON")
                continue
            if len(buf) - i > max_item_bytes:
                raise ValueError("JSON item too large")
            try:
                val, end = decoder.raw_decode(buf, i)
                return val, end
            except ValueError:
                if len(buf) - i > max_item_bytes:
                    raise ValueError("JSON item too large")
                if not more():
                    raise

    # top-level object: read keys in order until "results"
    i = 0
    while True:
        while i < len(buf) and buf[i] in " \t\r\n":
            i += 1
        if i < len(buf) and buf[i] == "{":
            i += 1
            break
        if not more():
            raise ValueError("unexpected response")
    while True:
        while i < len(buf) and buf[i] in " \t\r\n,":
            i += 1
        if i >= len(buf):
            if not more():
                raise ValueError("unexpected end of JSON")
            continue
        if buf[i] == "}":
            return
        key, i = decode_at(i)
        buf = buf[i:]
        i = 0
        if key == "results":
            break
        val, i = decode_at(i)
        meta[key] = val
        buf = buf[i:]
        i = 0
    # "results": [ item, item, ... ]
    while True:
        while i < len(buf) and buf[i] in " \t\r\n:":
            i += 1
        if i < len(buf):
            if buf[i] == "[":
                i += 1
                break
            raise ValueError("results is not a list")
        if not more():
            raise ValueError("unexpected end of JSON")
    buf = buf[i:]
    i = 0
    while True:
        while i < len(buf) and buf[i] in " \t\r\n,":
            i += 1
        if i >= len(buf):
            if not more():
                raise ValueError("unexpected end of JSON")
            continue
        if buf[i] == "]":
            return
        val, i = decode_at(i)
        yield val
        buf = buf[i:]
        i = 0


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


def compute_etag(data: dict) -> str:
    """ETag over the meaningful payload only, so an unchanged dataset keeps its ETag."""
    payload = {k: v for k, v in data.items() if k != "generated_at"}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return '"' + hashlib.sha256(raw).hexdigest()[:32] + '"'


def bootstrap(token: str, refresh: bool = False):
    key = _cache_key(token)
    now = time.time()
    with _lock:
        entry = _cache.get(key)
        if not refresh and entry and now - entry["at"] < CACHE_TTL:
            return entry["data"], entry["etag"]
        gen = _cache_gen.get(key, (0, 0))[0]
    data = build_bootstrap(token)
    etag = compute_etag(data)
    now = time.time()
    with _lock:
        for k in [k for k, v in _cache.items() if now - v["at"] > CACHE_MAX_AGE]:
            _cache.pop(k, None)
        for k in [k for k, v in _cache_gen.items() if now - v[1] > CACHE_MAX_AGE]:
            _cache_gen.pop(k, None)
        # If the token was logged out / expired while this build was in flight, drop the
        # result instead of re-populating the cache behind the purge.
        if _cache_gen.get(key, (0, 0))[0] == gen:
            _cache[key] = {"at": now, "data": data, "etag": etag}
            if len(_cache) > CACHE_MAX_ENTRIES:
                oldest = sorted(_cache.items(), key=lambda kv: kv[1]["at"])[: len(_cache) - CACHE_MAX_ENTRIES]
                for k, _ in oldest:
                    _cache.pop(k, None)
    return data, etag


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

# Unauthenticated static assets: PWA shell files and icons.
PUBLIC_STATIC = {
    "/manifest.webmanifest", "/sw.js",
    "/apple-touch-icon.png", "/icon-192.png", "/icon-512.png", "/icon.svg",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # idle timeout on client socket ops; slow clients cannot pin a worker forever
    _response_started = False
    _body_length = 0
    _body_pending = False

    def handle_one_request(self):
        self._response_started = False
        self._body_length = 0
        self._body_pending = False
        super().handle_one_request()

    def _framing_error(self):
        """Validate request framing for every method/route before any handler runs."""
        if self.headers.get_all("Transfer-Encoding"):
            return "Transfer-Encoding is not supported"
        lengths = self.headers.get_all("Content-Length") or []
        vals = [str(x).strip() for x in lengths]
        if len(set(vals)) > 1:
            return "ambiguous Content-Length"
        try:
            n = int(vals[0]) if vals else 0
        except ValueError:
            return "invalid Content-Length"
        if n < 0:
            return "invalid Content-Length"
        if n > MAX_JSON_BODY:
            return "body too large"
        self._body_length = n
        self._body_pending = n > 0
        return None

    def handle_expect_100(self):
        err = self._framing_error()
        if err:
            self.close_connection = True
            self.send_json({"error": err}, status=400)
            return False
        return super().handle_expect_100()

    def parse_request(self):
        if not super().parse_request():
            return False
        err = self._framing_error()
        if err:
            self.close_connection = True
            self.send_json({"error": err}, status=400)
            return False
        if self._body_length and self.command not in ("POST", "PATCH"):
            # A body on a bodyless method: answer it, then don't reuse the connection.
            self.close_connection = True
        return True

    def log_message(self, fmt, *args):
        if len(args) > 1 and str(args[1]).startswith(("4", "5")):
            print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def send_response(self, code, message=None):
        # Only final responses count: interim 100 Continue must not stop us from
        # sending the real response (or expiring a session) afterwards.
        if code >= 200:
            self._response_started = True
        super().send_response(code, message)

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

    def clear_cookie_header(self) -> str:
        secure = (self.headers.get("X-Forwarded-Proto", "").lower() == "https") or os.environ.get("COOKIE_SECURE") == "1"
        return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0" + ("; Secure" if secure else "")

    def expire_session(self):
        """The Paperless token behind this session is no longer accepted: drop the session,
        clear the cookie and return 401 so the frontend goes back to /login."""
        tok = self.get_cookie(COOKIE_NAME)
        if tok:
            drop_session(tok)
        return self.send_json(
            {"error": "Paperless session expired"},
            status=401,
            extra_headers={"Set-Cookie": self.clear_cookie_header()},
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
        if self._body_pending:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_bytes(self, body: bytes, ctype: str, status=200, cache="no-cache"):
        if self._body_pending:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_body(self):
        n = self._body_length
        self._body_pending = False
        return self.rfile.read(n) if n else b""

    def stream_upstream(self, r):
        self.send_response(r.status)
        self.send_header("Content-Type", r.headers.get("Content-Type", "application/octet-stream"))
        length = r.headers.get("Content-Length")
        if length is not None:
            self.send_header("Content-Length", length)
            if self.close_connection:
                self.send_header("Connection", "close")
        else:
            self.send_header("Connection", "close")
            self.close_connection = True
        disp = r.headers.get("Content-Disposition")
        if disp:
            self.send_header("Content-Disposition", disp)
        url = r.geturl()
        cache = "private, max-age=600" if any(k in url for k in ("/thumb/", "/preview/", "/download/")) else "no-store"
        self.send_header("Cache-Control", cache)
        if cache != "no-store":
            # Cache entries are per Paperless user: the browser must key them on the
            # session cookie so a different login in the same profile cannot reuse them.
            self.send_header("Vary", "Cookie")
        self.end_headers()
        if self.command == "HEAD":
            return
        while True:
            chunk = r.read(STREAM_CHUNK)
            if not chunk:
                break
            self.wfile.write(chunk)

    def _proxy_exception(self, e):
        """Turn a proxy failure into a response, but never write a second response after
        headers/body bytes have already gone out on this connection."""
        if getattr(self, "_response_started", False):
            self.close_connection = True
            return
        if isinstance(e, urllib.error.HTTPError):
            if e.code == 401:
                return self.expire_session()
            try:
                data = e.read(65536)
            except Exception:
                data = b""
            return self.send_bytes(data or b"{}", e.headers.get("Content-Type", "application/json"), status=e.code)
        if isinstance(e, (BrokenPipeError, ConnectionResetError)):
            self.close_connection = True
            return
        self.send_json({"error": str(e)}, status=502)

    def proxy_read(self, path: str):
        sess = self.current_session()
        if not sess:
            return self.send_json({"error": "authentication required"}, status=401)
        req = urllib.request.Request(BASE + path, headers={"Authorization": f"Token {sess['token']}"}, method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as r:
                self.stream_upstream(r)
        except Exception as e:  # noqa: BLE001
            self._proxy_exception(e)

    def proxy_write(self, path: str, body: bytes):
        sess = self.current_session()
        if not sess:
            return self.send_json({"error": "authentication required"}, status=401)
        req = urllib.request.Request(
            BASE + path, data=body, method=self.command,
            headers={"Authorization": f"Token {sess['token']}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as r:
                self.stream_upstream(r)
        except Exception as e:  # noqa: BLE001
            self._proxy_exception(e)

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
        self.read_body()  # consume any JSON body so the connection stays in sync
        tok = self.get_cookie(COOKIE_NAME)
        if tok:
            drop_session(tok)
        return self.send_json({"ok": True}, extra_headers={"Set-Cookie": self.clear_cookie_header()})

    # ---------- routes ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            return self.send_json({"ok": True, "version": VERSION})
        if path in ("/login", "/login.html"):
            if self.check_auth():
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self.serve_static("/login.html")
        if path in ("/login.css", "/login.js") or path in PUBLIC_STATIC:
            return self.serve_static(path)
        if not self.require_auth():
            return
        if path == "/api/bootstrap":
            sess = self.current_session()
            if not sess:
                return self.send_json({"error": "authentication required"}, status=401)
            refresh = "refresh=1" in (parsed.query or "")
            try:
                data, etag = bootstrap(sess["token"], refresh=refresh)
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    return self.expire_session()
                return self.send_json({"error": f"bootstrap failed ({e.code})"}, status=502)
            except Exception as e:  # noqa: BLE001
                return self.send_json({"error": str(e)}, status=502)
            inm = (self.headers.get("If-None-Match") or "").strip()
            if inm and inm == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self.send_json(data, extra_headers={"ETag": etag})
        if path == "/api/task-status":
            sess = self.current_session()
            if not sess:
                return self.send_json({"error": "authentication required"}, status=401)
            qs = urllib.parse.parse_qs(parsed.query)
            tid = (qs.get("task_id") or [""])[0]
            if not RE_TASK_UUID.fullmatch(tid):
                return self.send_json({"error": "invalid task id"}, status=400)
            try:
                req = urllib.request.Request(
                    f"{BASE}/api/tasks/?task_id={urllib.parse.quote(tid)}",
                    headers={"Authorization": f"Token {sess['token']}"},
                )
                with urllib.request.urlopen(req, timeout=20) as r:
                    td = json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    return self.expire_session()
                return self.send_json({"error": f"task lookup failed ({e.code})"}, status=502)
            except Exception as e:  # noqa: BLE001
                return self.send_json({"error": str(e)}, status=502)
            results = td.get("results") if isinstance(td, dict) else None
            if results:
                t = results[0]
                return self.send_json({
                    "status": str(t.get("status") or "").lower(),
                    "result": t.get("result"),
                    "related_document_ids": t.get("related_document_ids") or [],
                })
            return self.send_json({"status": "pending", "result": None})
        if path == "/api/trash-list":
            sess = self.current_session()
            if not sess:
                return self.send_json({"error": "authentication required"}, status=401)
            try:
                items, page = [], 1
                while True:
                    if page > MAX_TRASH_PAGES:
                        raise ValueError("trash list too large")
                    req = urllib.request.Request(
                        f"{BASE}/api/trash/?page_size=1000&page={page}",
                        headers={"Authorization": f"Token {sess['token']}"},
                    )
                    pm: dict = {}
                    with urllib.request.urlopen(req, timeout=30) as r:
                        for d in iter_json_results(r, pm):
                            if not isinstance(d, dict):
                                continue
                            items.append({
                                "id": d.get("id"),
                                "title": d.get("title") or "",
                                "created": str(d.get("created") or "")[:10],
                                "deleted_at": str(d.get("deleted_at") or "")[:10],
                            })
                            if len(items) > MAX_TRASH_ITEMS:
                                raise ValueError("trash list too large")
                    if not pm.get("next"):
                        break
                    page += 1
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    return self.expire_session()
                return self.send_json({"error": f"trash lookup failed ({e.code})"}, status=502)
            except Exception as e:  # noqa: BLE001
                return self.send_json({"error": str(e)}, status=502)
            return self.send_json({"count": len(items), "results": items})

        if path == "/api/doc-search":
            sess = self.current_session()
            if not sess:
                return self.send_json({"error": "authentication required"}, status=401)
            try:
                params = parse_doc_search(parsed.query)
            except ValueError as e:
                return self.send_json({"error": str(e)}, status=400)
            req = urllib.request.Request(
                BASE + "/api/documents/?" + urllib.parse.urlencode(params),
                headers={"Authorization": f"Token {sess['token']}"},
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    td = json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    return self.expire_session()
                return self.send_json({"error": f"search failed ({e.code})"}, status=502)
            except Exception as e:  # noqa: BLE001
                return self.send_json({"error": str(e)}, status=502)
            results = td.get("results") if isinstance(td, dict) else None
            if not isinstance(results, list):
                return self.send_json({"error": "unexpected search response"}, status=502)
            keys = ("id", "title", "created", "added", "tags", "correspondent", "document_type", "page_count", "original_file_name")
            docs = [{k: d.get(k) for k in keys} for d in results if isinstance(d, dict)]
            return self.send_json({
                "count": td.get("count"),
                "page": params["page"],
                "page_size": params["page_size"],
                "has_more": bool(td.get("next")),
                "results": docs,
            })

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
            return self.send_json({"ok": True, "version": VERSION})
        if path in ("/login", "/login.html"):
            return self.serve_static("/login.html")
        if path in ("/login.css", "/login.js") or path in PUBLIC_STATIC:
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


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        self._sem = threading.BoundedSemaphore(MAX_WORKERS)

    def process_request(self, request, client_address):
        if not self._sem.acquire(blocking=False):
            body = b"service overloaded"
            head = (
                "HTTP/1.1 503 Service Unavailable\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Cache-Control: no-store\r\n"
                "X-Content-Type-Options: nosniff\r\n"
                "X-Frame-Options: SAMEORIGIN\r\n"
                "Referrer-Policy: no-referrer\r\n"
                f"Content-Security-Policy: {CSP}\r\n"
                "Connection: close\r\n\r\n"
            )
            try:
                request.sendall(head.encode("latin-1") + body)
            except Exception:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._sem.release()


def main():
    srv = BoundedThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(
        f"paperless-tags listening on :{PORT} -> {BASE} "
        f"(login with Paperless credentials; max workers {MAX_WORKERS})",
        flush=True,
    )
    srv.serve_forever()


if __name__ == "__main__":
    main()
