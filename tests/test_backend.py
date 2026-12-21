#!/usr/bin/env python3
"""Stdlib regression tests for paperless-tags (mock Paperless upstream, no live data)."""
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
import server  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def mock_handler(state):
    class Mock(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def _send(self, obj, status=200):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_POST(self):
            if self.path == "/api/token/":
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if data.get("username") == "u" and data.get("password") == "p":
                    return self._send({"token": "tok123"})
                return self._send({"detail": "bad"}, status=400)
            if state["auth_fail"] and self.path.startswith("/api/"):
                return self._send({"detail": "Invalid token."}, status=401)
            return self._send({"detail": "no"}, status=404)

        def do_PATCH(self):
            if state["auth_fail"] and self.path.startswith("/api/"):
                return self._send({"detail": "Invalid token."}, status=401)
            ln = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(ln) or b"{}")
            if self.path.startswith("/api/documents/"):
                doc_id = int(self.path.rstrip("/").split("/")[-1])
                out = {"id": doc_id, "title": "Doc", "created": "2026-01-02", "correspondent": None, "document_type": None}
                out.update(payload)
                return self._send(out)
            if self.path.startswith("/api/tags/"):
                tag_id = int(self.path.rstrip("/").split("/")[-1])
                out = {"id": tag_id, "name": "invoice", "color": None}
                out.update(payload)
                return self._send(out)
            return self._send({"detail": "no"}, status=404)

        def do_GET(self):
            path = self.path.split("?")[0]
            if state["auth_fail"] and path.startswith("/api/"):
                return self._send({"detail": "Invalid token."}, status=401)
            if path == "/api/tags/":
                return self._send({"count": 1, "next": None, "previous": None,
                                   "results": [{"id": 5, "name": "invoice", "color": "#a6cee3", "document_count": 1}]})
            if path in ("/api/correspondents/", "/api/document_types/"):
                return self._send({"count": 0, "next": None, "previous": None, "results": []})
            if path == "/api/documents/":
                doc = {"id": 1, "title": "Doc 1", "created": "2026-01-02", "added": "2026-01-02", "tags": [5],
                       "correspondent": None, "document_type": None, "page_count": 1, "original_file_name": "d.pdf"}
                state["last_documents_query"] = self.path
                if "query=facture" in self.path:
                    return self._send({"count": 2, "next": "http://next/page2", "previous": None, "results": [doc]})
                return self._send({"count": 1, "next": None, "previous": None, "results": [doc]})
            if path == "/api/trash/":
                if state["abort_stream"]:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b'{"count":1,"next":null,"previous":null,"results":[{"id":1')
                    self.wfile.flush()
                    self.close_connection = True
                    return
                return self._send({"count": 2, "next": None, "previous": None, "results": [
                    {"id": 11, "title": "Trashed A", "created": "2025-05-01T10:00:00+02:00",
                     "deleted_at": "2026-12-01T10:00:00+02:00", "content": "x" * 5000, "tags": [1, 2, 3]},
                    {"id": 12, "title": "Trashed B", "created": "2025-06-01T10:00:00+02:00",
                     "deleted_at": "2026-12-02T10:00:00+02:00", "content": "y" * 5000}]})
            if path == "/api/documents/1/thumb/":
                if state["abort_stream"]:
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b"0123456789")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                body = b"\x89PNG" + b"0" * 20
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                return
            return self._send({"detail": "nope"}, status=404)

    return Mock


def wait_port(port, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def start_app(port, mock_port, max_workers=4):
    env = dict(os.environ, PORT=str(port), PAPERLESS_URL=f"http://127.0.0.1:{mock_port}",
               MAX_WORKERS=str(max_workers), UPSTREAM_TIMEOUT="10")
    p = subprocess.Popen([sys.executable, "app/server.py"], cwd=ROOT, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not wait_port(port):
        p.terminate()
        raise RuntimeError("app did not start")
    try:
        p.wait(0.01)
    except Exception:
        pass
    return p


def raw_request(port, data, timeout=5):
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.sendall(data)
    chunks = []
    try:
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    except socket.timeout:
        pass
    s.close()
    return b"".join(chunks)


class UnitTests(unittest.TestCase):
    def test_iter_json_results_chunked(self):
        items = [
            {"id": 1, "title": 'a ] { "quote" } ,', "content": "x" * 500, "deleted_at": "d1"},
            {"id": 2, "title": "café — 日本語", "content": "y" * 300, "deleted_at": "d2"},
        ]
        raw = json.dumps({"count": 2, "next": None, "previous": None, "results": items},
                         ensure_ascii=False).encode("utf-8")

        class Resp:
            def __init__(self, b):
                self.b, self.pos = b, 0

            def read(self, n):
                out = self.b[self.pos:self.pos + n]
                self.pos += n
                return out

        for chunk in (1, 2, 7, 13, 64, 1024, 9999):
            meta = {}
            self.assertEqual(list(server.iter_json_results(Resp(raw), meta, chunk_size=chunk)), items)
            self.assertEqual(meta, {"count": 2, "next": None, "previous": None})
        with self.assertRaises(ValueError):
            list(server.iter_json_results(io.BytesIO(raw[:len(raw) // 2])))
        # truncated after items/comma must raise, not return a partial list
        full = json.dumps({"count": 2, "next": None, "previous": None, "results": items}).encode()
        for cut in (full.index(b"[") + 1, full.index(b'{"id": 2'), full.rindex(b"]")):
            with self.assertRaises(ValueError):
                list(server.iter_json_results(io.BytesIO(full[:cut])))
        # malformed/oversized stream aborts on the configured item budget
        big = b'{"count":1,"results":[{"id":1,"content":"' + b"x" * 50000 + b'"}'
        with self.assertRaises(ValueError):
            list(server.iter_json_results(io.BytesIO(big), max_item_bytes=4096, chunk_size=512))

    def test_etag_ignores_generated_at(self):
        a = {"generated_at": 1.0, "x": 1}
        b = {"generated_at": 2.0, "x": 1}
        c = {"generated_at": 2.0, "x": 2}
        self.assertEqual(server.compute_etag(a), server.compute_etag(b))
        self.assertNotEqual(server.compute_etag(a), server.compute_etag(c))

    def test_cache_purge_race(self):
        import threading
        started, release = threading.Event(), threading.Event()
        orig = server.build_bootstrap

        def fake(token):
            started.set()
            release.wait(2)
            return {"generated_at": 0, "tags": [], "correspondents": [], "document_types": [], "documents": []}

        server.build_bootstrap = fake
        key = server._cache_key("racetok")
        try:
            t = threading.Thread(target=server.bootstrap, args=("racetok", True))
            t.start()
            self.assertTrue(started.wait(2))
            server.drop_token_cache("racetok")
            release.set()
            t.join(2)
            self.assertNotIn(key, server._cache)
        finally:
            server.build_bootstrap = orig
            server._cache.pop(key, None)
            server._cache_gen.pop(key, None)


class AppTests(unittest.TestCase):
    def setUp(self):
        self.state = {"auth_fail": False, "abort_stream": False}
        self.mock_port = free_port()
        self.mock = ThreadingHTTPServer(("127.0.0.1", self.mock_port), mock_handler(self.state))
        threading.Thread(target=self.mock.serve_forever, daemon=True).start()
        self.port = free_port()
        self.app = start_app(self.port, self.mock_port)
        self.origin = f"http://127.0.0.1:{self.port}"
        self.cookie = self.login()

    def tearDown(self):
        self.app.terminate()
        self.app.wait(timeout=5)
        self.mock.shutdown()
        self.mock.server_close()

    def login(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/auth/login", json.dumps({"username": "u", "password": "p"}),
                     {"Content-Type": "application/json", "Origin": self.origin})
        r = conn.getresponse()
        r.read()
        conn.close()
        self.assertEqual(r.status, 200)
        return (r.getheader("Set-Cookie") or "").split(";")[0]

    def get(self, path, cookie=None, extra=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Cookie": cookie or self.cookie}
        headers.update(extra or {})
        conn.request("GET", path, headers=headers)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r, data

    def test_bootstrap_etag_304(self):
        r, _ = self.get("/api/bootstrap")
        self.assertEqual(r.status, 200)
        etag = r.getheader("ETag")
        r, _ = self.get("/api/bootstrap?refresh=1")
        self.assertEqual(r.getheader("ETag"), etag)
        r, _ = self.get("/api/bootstrap", extra={"If-None-Match": etag})
        self.assertEqual(r.status, 304)

    def test_asset_cache_headers(self):
        r, data = self.get("/api/documents/1/thumb/")
        self.assertEqual(r.status, 200)
        self.assertEqual(data, b"\x89PNG" + b"0" * 20)
        self.assertIn("Cookie", r.getheader("Vary") or "")
        self.assertIn("private", r.getheader("Cache-Control") or "")

    def test_trash_list_projection(self):
        r, data = self.get("/api/trash-list")
        self.assertEqual(r.status, 200)
        d = json.loads(data)
        self.assertEqual(d["count"], 2)
        self.assertEqual(set(d["results"][0]), {"id", "title", "created", "deleted_at"})
        self.assertNotIn("content", data.decode())

    def test_upstream_401_expires_session(self):
        self.state["auth_fail"] = True
        r, _ = self.get("/api/bootstrap?refresh=1")
        self.assertEqual(r.status, 401)
        self.assertIn("Max-Age=0", r.getheader("Set-Cookie") or "")
        r, data = self.get("/api/bootstrap")
        self.assertEqual(r.status, 401)
        self.assertIn("authentication required", json.loads(data).get("error", ""))

    def test_framing_errors_close_connection(self):
        base = (f"POST /auth/login HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: {self.origin}\r\n"
                "Content-Type: application/json\r\n")
        chunked = base + "Transfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"
        resp = raw_request(self.port, chunked.encode())
        self.assertTrue(resp.startswith(b"HTTP/1.1 400"), resp[:80])
        self.assertIn(b"Connection: close", resp)
        dup = (base + "Content-Length: 11\r\nContent-Length: 12\r\n\r\n"
               '{"username":"u","password":"p"}').encode()
        resp = raw_request(self.port, dup)
        self.assertTrue(resp.startswith(b"HTTP/1.1 400"), resp[:80])

    def test_midstream_abort_single_response(self):
        self.state["abort_stream"] = True
        resp = raw_request(self.port, (
            f"GET /api/documents/1/thumb/ HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            f"Cookie: {self.cookie}\r\n\r\n").encode())
        self.assertEqual(resp.count(b"HTTP/1.1 "), 1)
        self.assertNotIn(b'"error"', resp)

    def test_expect_100_and_upstream_401(self):
        self.state["auth_fail"] = True
        body = json.dumps({"documents": [1], "method": "delete", "parameters": {}}).encode()
        head = (f"POST /api/documents/bulk_edit/ HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Origin: {self.origin}\r\nCookie: {self.cookie}\r\nContent-Type: application/json\r\n"
                f"Expect: 100-continue\r\nContent-Length: {len(body)}\r\n\r\n").encode()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(head)
        time.sleep(0.3)
        first = s.recv(65536)
        self.assertIn(b"100 Continue", first)
        s.sendall(body)
        rest = b""
        try:
            while True:
                b = s.recv(65536)
                if not b:
                    break
                rest += b
        except socket.timeout:
            pass
        s.close()
        data = first + rest
        self.assertEqual(data.count(b"HTTP/1.1 "), 2)  # 100 Continue + one final 401
        self.assertIn(b"HTTP/1.1 401", data)
        self.assertIn(b"Max-Age=0", data)
        r, _ = self.get("/api/bootstrap")
        self.assertEqual(r.status, 401)

    def test_duplicate_empty_transfer_encoding_rejected(self):
        body = b'{"username":"u","password":"p"}'
        raw = (f"POST /auth/login HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: {self.origin}\r\n"
               "Content-Type: application/json\r\nTransfer-Encoding:\r\nTransfer-Encoding: chunked\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        resp = raw_request(self.port, raw)
        self.assertTrue(resp.startswith(b"HTTP/1.1 400"), resp[:120])
        self.assertIn(b"Connection: close", resp)

    def test_chunked_get_rejected(self):
        raw = ("GET /healthz HTTP/1.1\r\nHost: x\r\n"
               "Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n").encode()
        resp = raw_request(self.port, raw)
        self.assertTrue(resp.startswith(b"HTTP/1.1 400"), resp[:120])
        self.assertEqual(resp.count(b"HTTP/1.1 "), 1)

    def test_unauthenticated_body_closes_connection(self):
        body = b"{}"
        raw = (f"POST /api/documents/bulk_edit/ HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
               f"Origin: {self.origin}\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        resp = raw_request(self.port, raw)
        self.assertTrue(resp.startswith(b"HTTP/1.1 401"), resp[:120])
        self.assertIn(b"Connection: close", resp)

    def test_trash_list_truncated_is_502(self):
        self.state["abort_stream"] = True
        r, data = self.get("/api/trash-list")
        self.assertEqual(r.status, 502, data[:200])
        self.assertNotIn(b"Trashed", data)

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Cookie": self.cookie, "Origin": self.origin}
        if body is not None:
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        conn.request(method, path, json.dumps(body) if body is not None else None, h)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r, data

    def test_doc_search_route(self):
        r, data = self.req("GET", "/api/doc-search?q=facture&page=1&page_size=10&ordering=-created"
                                  "&inc=5&exc=7&match=all&year=2026")
        self.assertEqual(r.status, 200, data[:200])
        d = json.loads(data)
        self.assertEqual(d["count"], 2)
        self.assertTrue(d["has_more"])
        self.assertEqual(d["results"][0]["id"], 1)
        self.assertNotIn("content", d["results"][0])
        q = self.state["last_documents_query"]
        for part in ("query=facture", "tags__id__all=5", "tags__id__none=7", "created__year=2026",
                     "ordering=-created", "page=1", "page_size=10", "fields="):
            self.assertIn(part, q)
        for bad in ("/api/doc-search?ordering=evil", "/api/doc-search?page_size=101",
                    "/api/doc-search?year=26", "/api/doc-search?q=" + "x" * 201):
            r, _ = self.req("GET", bad)
            self.assertEqual(r.status, 400, bad)

    def test_doc_patch_metadata_validation(self):
        r, data = self.req("PATCH", "/api/documents/1/",
                           {"created": "2026-01-02", "correspondent": 3, "document_type": None})
        self.assertEqual(r.status, 200, data[:200])
        self.assertEqual(json.loads(data)["correspondent"], 3)
        for bad, expect in (({"created": "2026-02-30"}, 400), ({"created": "2026-1-2"}, 400),
                            ({"correspondent": "3"}, 400), ({"tags": [1]}, 403), ({}, 403)):
            r, _ = self.req("PATCH", "/api/documents/1/", bad)
            self.assertEqual(r.status, expect, (bad, r.status))

    def test_tag_color_patch(self):
        r, data = self.req("PATCH", "/api/tags/5/", {"color": "#AABBCC"})
        self.assertEqual(r.status, 200, data[:200])
        self.assertEqual(json.loads(data)["color"], "#aabbcc")
        r, _ = self.req("PATCH", "/api/tags/5/", {"color": "#abc"})
        self.assertEqual(r.status, 400)
        r, _ = self.req("PATCH", "/api/tags/5/", {"name": "x", "color": "#aabbcc"})
        self.assertEqual(r.status, 403)
        r, _ = self.req("PATCH", "/api/tags/5/", {"name": "renamed"})
        self.assertEqual(r.status, 200)

    def test_pwa_assets_public(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        for path, ctype in (("/manifest.webmanifest", "application/manifest+json"), ("/sw.js", "application/javascript")):
            conn.request("GET", path)
            r = conn.getresponse()
            body = r.read()
            self.assertEqual(r.status, 200, path)
            self.assertIn(ctype, r.getheader("Content-Type") or "")
            self.assertTrue(body)
        conn.request("GET", "/healthz")
        r = conn.getresponse()
        hz = json.loads(r.read())
        self.assertEqual(hz.get("version"), "0.1.0")
        conn.close()

    def test_bounded_pool_503(self):
        port = free_port()
        app2 = start_app(port, self.mock_port, max_workers=1)
        try:
            time.sleep(0.5)
            slow = socket.create_connection(("127.0.0.1", port), timeout=5)
            slow.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n")
            time.sleep(0.5)
            resp = raw_request(port, b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
            slow.close()
            self.assertTrue(resp.startswith(b"HTTP/1.1 503"), resp[:80])
            head, _, rest = resp.partition(b"\r\n\r\n")
            self.assertIn(b"Content-Length: 18", head)
            self.assertIn(b"Content-Security-Policy:", head)
            self.assertEqual(rest, b"service overloaded")
        finally:
            app2.terminate()
            app2.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
