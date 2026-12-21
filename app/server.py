#!/usr/bin/env python3
"""Minimal Paperless tag-browser backend: serves the SPA and proxies the Paperless API.

- GET /api/bootstrap -> aggregated JSON (tags, correspondents, types, docs), cached briefly.
- Any other /api/* -> transparent reverse proxy to Paperless, injecting the API token.
- Static files from ./static.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
BASE = os.environ.get("PAPERLESS_URL", "http://paperless:8000").rstrip("/")
TOKEN = os.environ.get("PAPERLESS_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "8092"))
CACHE_TTL = 15.0

if not TOKEN:
    raise SystemExit("PAPERLESS_TOKEN is required")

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
        "paperless_url": BASE,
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
        fresh = time.time() - _cache["at"] < CACHE_TTL
        if not refresh and fresh and _cache["data"] is not None:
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

    def log_message(self, fmt, *args):  # keep logs quiet, one line per error only
        if len(args) > 1 and str(args[1]).startswith(("4", "5")):
            print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    # ---------- helpers ----------
    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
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
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def proxy(self, method: str):
        target = BASE + self.path
        body = self.read_body() if method in ("POST", "PATCH", "PUT", "DELETE") else None
        headers = {"Authorization": f"Token {TOKEN}"}
        ct = self.headers.get("Content-Type")
        if ct:
            headers["Content-Type"] = ct
        if self.headers.get("Accept"):
            headers["Accept"] = self.headers["Accept"]
        req = urllib.request.Request(target, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                ctype = r.headers.get("Content-Type", "application/octet-stream")
                data = r.read()
                cache = "no-cache"
                p = urllib.parse.urlparse(self.path).path
                if p.endswith(("/thumb/", "/preview/", "/download/")):
                    cache = "private, max-age=600"
                self.send_bytes(data, ctype, status=r.status, cache=cache)
        except urllib.error.HTTPError as e:
            data = e.read()
            self.send_bytes(data or b"{}", e.headers.get("Content-Type", "application/json"), status=e.code)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e)}, status=502)

    # ---------- routes ----------
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/healthz":
            return self.send_json({"ok": True})
        if path == "/api/bootstrap":
            refresh = "refresh=1" in (urllib.parse.urlparse(self.path).query or "")
            try:
                return self.send_json(bootstrap(refresh=refresh))
            except Exception as e:  # noqa: BLE001
                return self.send_json({"error": str(e)}, status=502)
        if path.startswith("/api/"):
            return self.proxy("GET")
        self.serve_static(path)

    def do_HEAD(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/"):
            return self.proxy("HEAD")
        self.serve_static(path)

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path.startswith("/api/"):
            return self.proxy("POST")
        self.send_json({"error": "not found"}, status=404)

    def do_PATCH(self):
        if urllib.parse.urlparse(self.path).path.startswith("/api/"):
            return self.proxy("PATCH")
        self.send_json({"error": "not found"}, status=404)

    def do_PUT(self):
        if urllib.parse.urlparse(self.path).path.startswith("/api/"):
            return self.proxy("PUT")
        self.send_json({"error": "not found"}, status=404)

    def do_DELETE(self):
        if urllib.parse.urlparse(self.path).path.startswith("/api/"):
            return self.proxy("DELETE")
        self.send_json({"error": "not found"}, status=404)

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
    print(f"paperless-tags listening on :{PORT} -> {BASE}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
