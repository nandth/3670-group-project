import tempfile
import threading
import time
import unittest
from pathlib import Path

import socket

from http_server.protocol import Request
from http_server.server import HTTPServer
from http_server.routes import dispatch
from http_server.static_files import StaticConfig, guess_mime, resolve_safe_path, serve_static


def req(target, method="GET", headers=None, body=b""):
    return Request(method, target, "HTTP/1.1", dict(headers or {}), body)


class StaticUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "static"
        (self.root / "sub").mkdir(parents=True)
        (self.root / "index.html").write_text("<h1>hi</h1>")
        (self.root / "sub" / "index.html").write_text("sub")
        (self.root / "a.css").write_text("body{}")
        (self.root / "pic.png").write_bytes(b"\x89PNG\r\n")
        (Path(self.tmp.name) / "secret.txt").write_text("secret")

    def tearDown(self):
        self.tmp.cleanup()

    def get(self, target, method="GET", headers=None):
        return serve_static(req(target, method, headers), self.root)

    def test_serves_index_and_files(self):
        r = self.get("/")
        self.assertEqual((r.status, r.body), (200, b"<h1>hi</h1>"))
        self.assertEqual(self.get("/sub/").body, b"sub")
        self.assertEqual(self.get("/a.css?v=1").status, 200)  # query ignored

    def test_mime_types(self):
        self.assertEqual(self.get("/").headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(self.get("/a.css").headers["Content-Type"], "text/css; charset=utf-8")
        self.assertEqual(self.get("/pic.png").headers["Content-Type"], "image/png")
        self.assertEqual(guess_mime(Path("x.js")), "text/javascript; charset=utf-8")
        self.assertEqual(guess_mime(Path("x.unknownext")), "application/octet-stream")

    def test_missing_is_404(self):
        self.assertEqual(self.get("/nope.html").status, 404)

    def test_traversal_blocked(self):
        for target in ["/../secret.txt", "/%2e%2e/secret.txt", "/%2E%2E%2fsecret.txt",
                       "/sub/../../secret.txt", "/..%5csecret.txt", "/a%00.css",
                       "//../secret.txt"]:
            with self.subTest(target=target):
                r = self.get(target)
                self.assertIn(r.status, (403, 404))
                self.assertNotIn(b"secret", r.body)
        self.assertEqual(self.get("/../secret.txt").status, 403)

    def test_symlink_escape_blocked(self):
        link = self.root / "link.txt"
        try:
            link.symlink_to(Path(self.tmp.name) / "secret.txt")
        except OSError:
            self.skipTest("symlinks unsupported")
        self.assertEqual(self.get("/link.txt").status, 403)

    def test_permission_error_is_403(self):
        f = self.root / "locked.txt"
        f.write_text("x")
        f.chmod(0)
        try:
            if f.stat().st_mode & 0o777 == 0 and not _can_read(f):
                self.assertEqual(self.get("/locked.txt").status, 403)
            else:
                self.skipTest("running as a user that ignores permissions")
        finally:
            f.chmod(0o644)

    def test_dotfiles_blocked(self):
        (self.root / ".env").write_text("TOKEN=1")
        self.assertEqual(self.get("/.env").status, 403)
        self.assertEqual(self.get("/sub/.git/config").status, 403)

    def test_etag_and_304(self):
        first = self.get("/a.css")
        etag = first.headers["ETag"]
        again = self.get("/a.css", headers={"if-none-match": etag})
        self.assertEqual((again.status, again.body), (304, b""))
        self.assertEqual(self.get("/a.css", headers={"if-none-match": '"nope"'}).status, 200)
        self.assertEqual(self.get("/a.css", headers={"if-none-match": f'"x", W/{etag}'}).status, 304)
        self.assertEqual(self.get("/a.css", headers={"if-none-match": "*"}).status, 304)

    def test_if_modified_since(self):
        last = self.get("/a.css").headers["Last-Modified"]
        self.assertEqual(self.get("/a.css", headers={"if-modified-since": last}).status, 304)
        self.assertEqual(self.get("/a.css", headers={"if-modified-since": "Mon, 01 Jan 1990 00:00:00 GMT"}).status, 200)
        self.assertEqual(self.get("/a.css", headers={"if-modified-since": "garbage"}).status, 200)

    def test_gzip(self):
        import gzip
        (self.root / "big.txt").write_text("hello world " * 400)
        r = self.get("/big.txt", headers={"accept-encoding": "gzip, deflate"})
        self.assertEqual(r.headers["Content-Encoding"], "gzip")
        self.assertEqual(gzip.decompress(r.body), ("hello world " * 400).encode())
        self.assertTrue(r.headers["ETag"].endswith('-gz"'))
        self.assertNotIn("Content-Encoding", self.get("/big.txt").headers)
        self.assertNotIn("Content-Encoding", self.get("/big.txt", headers={"accept-encoding": "gzip;q=0"}).headers)
        self.assertNotIn("Content-Encoding", self.get("/pic.png", headers={"accept-encoding": "gzip"}).headers)

    def test_ranges(self):
        (self.root / "r.txt").write_text("0123456789")
        r = self.get("/r.txt", headers={"range": "bytes=2-5"})
        self.assertEqual((r.status, r.body, r.headers["Content-Range"]), (206, b"2345", "bytes 2-5/10"))
        self.assertEqual(self.get("/r.txt", headers={"range": "bytes=7-"}).body, b"789")
        self.assertEqual(self.get("/r.txt", headers={"range": "bytes=-3"}).body, b"789")
        self.assertEqual(self.get("/r.txt", headers={"range": "bytes=0-999"}).body, b"0123456789")
        bad = self.get("/r.txt", headers={"range": "bytes=50-60"})
        self.assertEqual((bad.status, bad.headers["Content-Range"]), (416, "bytes */10"))
        self.assertEqual(self.get("/r.txt", headers={"range": "bytes=0-1,4-5"}).status, 200)  # multi: ignored
        self.assertEqual(self.get("/r.txt", headers={"range": "junk"}).status, 200)

    def test_security_headers(self):
        h = self.get("/").headers
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertEqual(h["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(h["Cache-Control"], "no-cache")
        self.assertIn("max-age", self.get("/pic.png").headers["Cache-Control"])

    def test_redirect_and_autoindex(self):
        (self.root / "empty").mkdir()
        (self.root / "empty" / "a&b.txt").write_text("x")       # '&' must be escaped; valid on Windows too
        r = self.get("/empty")
        self.assertEqual((r.status, r.headers["Location"]), (301, "/empty/"))
        listing = self.get("/empty/").body.decode()
        self.assertIn("Index of /empty/", listing)
        self.assertIn("a&amp;b.txt", listing)                    # text is HTML-escaped
        self.assertIn('href="a%26b.txt"', listing)               # link is URL-quoted
        self.assertNotIn(">a&b.txt<", listing)
        try:                                                     # '<' is illegal in Windows filenames
            (self.root / "empty" / "<b>x.txt").write_text("x")
            self.assertNotIn("<b>x.txt", self.get("/empty/").body.decode())
        except OSError:
            pass
        off = serve_static(req("/empty/"), self.root, StaticConfig(autoindex=False))
        self.assertEqual(off.status, 403)

    def test_html_error_page_for_browsers(self):
        r = self.get("/missing", headers={"accept": "text/html,application/xhtml+xml"})
        self.assertEqual(r.status, 404)
        self.assertIn("text/html", r.headers["Content-Type"])
        self.assertIn(b"404", r.body)

    def test_stats_and_config_endpoints(self):
        import json
        from http_server import static_files as sf
        sf.reset_stats()
        self.get("/a.css")
        snap = json.loads(sf.stats_endpoint(req("/api/static-stats")).body)
        self.assertEqual(snap["ok"], 1)
        self.assertIn("text/css", snap["by_type"])
        bad = sf.config_endpoint(req("/api/static-config", "POST", body=b"{oops"))
        self.assertEqual(bad.status, 400)
        self.assertEqual(sf.config_endpoint(req("/x", "POST", body=b'{"gzip": "yes"}')).status, 400)
        self.assertEqual(sf.config_endpoint(req("/x", "POST", body=b'{"gzip": false}')).status, 200)
        self.assertFalse(sf.CONFIG.gzip_enabled)
        sf.config_endpoint(req("/x", "POST", body=b'{"gzip": true}'))

    def test_method_not_allowed(self):
        r = self.get("/", "POST")
        self.assertEqual(r.status, 405)
        self.assertEqual(r.headers["Allow"], "GET, HEAD")

    def test_resolve_safe_path(self):
        self.assertIsNone(resolve_safe_path("/../x", self.root))
        self.assertEqual(resolve_safe_path("/a.css", self.root), (self.root / "a.css").resolve())


def _can_read(path):
    try:
        path.read_bytes()
        return True
    except PermissionError:
        return False


class StaticIntegrationTests(unittest.TestCase):
    """Real sockets against the real static/ folder."""

    def setUp(self):
        self.server = HTTPServer(port=0, handler=dispatch, client_timeout=1)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 3
        while not self.server.port:
            if time.monotonic() > deadline:
                self.fail("Server did not start")
            time.sleep(0.005)

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(3)

    def fetch(self, path, method="GET"):
        raw = f"{method} {path} HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n".encode()
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as c:
            c.sendall(raw)
            data = b""
            while chunk := c.recv(4096):
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        return head.decode("latin-1"), body

    def test_home_page_and_assets(self):
        for path, mime in [("/", "text/html"), ("/css/style.css", "text/css"),
                           ("/js/main.js", "text/javascript"), ("/img/logo.svg", "image/svg+xml"),
                           ("/dashboard.html", "text/html"), ("/playground.html", "text/html")]:
            with self.subTest(path=path):
                head, body = self.fetch(path)
                self.assertTrue(head.startswith("HTTP/1.1 200"), head)
                self.assertIn(f"Content-Type: {mime}", head)
                self.assertTrue(body)

    def test_images_are_sent_byte_for_byte(self):
        static = Path(__file__).resolve().parent.parent / "http_server" / "static"
        for name, mime in [("img/sample.png", "image/png"), ("img/sample.jpg", "image/jpeg"),
                           ("img/sample.gif", "image/gif"), ("img/logo.svg", "image/svg+xml"),
                           ("favicon.ico", "image/x-icon")]:
            with self.subTest(name=name):
                head, body = self.fetch("/" + name)
                self.assertIn(f"Content-Type: {mime}", head)
                self.assertIn(f"Content-Length: {len(body)}", head)
                self.assertEqual(body, (static / name).read_bytes())

    def test_304_and_gzip_over_the_wire(self):
        import gzip
        raw = "GET /files/big.txt HTTP/1.1\r\nHost: t\r\nAccept-Encoding: gzip\r\nConnection: close\r\n\r\n"
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as c:
            c.sendall(raw.encode()); data = b""
            while chunk := c.recv(65536):
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        head = head.decode()
        self.assertIn("Content-Encoding: gzip", head)
        self.assertIn(b"socket", gzip.decompress(body))
        etag = next(l.split(": ", 1)[1] for l in head.split("\r\n") if l.startswith("ETag"))
        raw2 = f"GET /files/big.txt HTTP/1.1\r\nHost: t\r\nAccept-Encoding: gzip\r\nIf-None-Match: {etag}\r\nConnection: close\r\n\r\n"
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as c:
            c.sendall(raw2.encode()); data = b""
            while chunk := c.recv(65536):
                data += chunk
        self.assertIn(b" 304 ", data.split(b"\r\n")[0])
        self.assertTrue(data.endswith(b"\r\n\r\n"))

    def test_head_has_no_body(self):
        head, body = self.fetch("/", "HEAD")
        self.assertIn("200", head.splitlines()[0])
        self.assertEqual(body, b"")

    def test_errors_over_the_wire(self):
        self.assertIn(" 404 ", self.fetch("/missing.html")[0].splitlines()[0])
        self.assertIn(" 403 ", self.fetch("/%2e%2e/%2e%2e/etc/passwd")[0].splitlines()[0])
        self.assertIn(" 405 ", self.fetch("/", "POST")[0].splitlines()[0])
        head, _ = self.fetch("/index.html", "DELETE")
        self.assertIn(" 405 ", head.splitlines()[0]); self.assertIn("Allow: GET, HEAD", head)
        self.assertIn(" 404 ", self.fetch("/no-such-file", "POST")[0].splitlines()[0])


if __name__ == "__main__":
    unittest.main()
