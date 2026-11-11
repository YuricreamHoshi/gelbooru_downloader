from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import gelbooru_downloader as app
from gelbooru_core import config as app_config


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        self.server.requests.append((url.path, query))
        status, headers, body = self.server.route(url.path, query)
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class DownloaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server = cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / "config.json"
        self.output = self.root / "files" / "landscape"
        self.server.requests = []

    def run_config(self, **settings):
        config = {"tags": ["landscape"], "base_url": self.url, "output_root": "files",
                  "delay": 0, "retries": 0, **settings}
        self.config.write_text(json.dumps(config), encoding="utf-8")
        with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
            status = app.main(["--config", str(self.config)])
        return status, output.getvalue(), errors.getvalue()

    def page(self, *ids, total=3):
        return 200, {}, {
            "@attributes": {"count": total},
            "post": [{"id": post_id, "tags": "landscape", "width": 64,
                      "file_url": f"{self.url}/media/{post_id}.png"} for post_id in ids],
        }

    def test_config_pagination_and_optional_limit(self):
        def route(path, query):
            if path == "/index.php":
                page = int(query["pid"][0])
                return self.page(*{0: (1,), 1: (1, 2, 3)}.get(page, ()))
            return 200, {}, b"original"

        self.server.route = route
        self.assertEqual(self.run_config(limit=0)[0], 2)
        self.assertEqual(self.run_config(limt=1)[0], 2)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.run_config(limit=1)[0], 0)
        self.assertEqual([path for path, _ in self.server.requests], ["/index.php", "/media/1.png"])
        self.server.requests.clear()

        status, output, error = self.run_config(limit=1)
        self.assertEqual(status, 0, error)
        self.assertIn("downloaded=1 skipped=1 failed=0", output)
        self.assertEqual([path for path, _ in self.server.requests],
                         ["/index.php", "/index.php", "/media/2.png"])
        self.server.requests.clear()

        status, output, error = self.run_config()
        self.assertEqual(status, 0, error)
        self.assertIn("3/3 downloaded=1 skipped=2 failed=0", output)
        self.assertEqual([query["pid"] for path, query in self.server.requests if path == "/index.php"],
                         [["0"], ["1"], ["2"]])
        self.assertTrue((self.output / "3.png").is_file())

    def test_partial_transfer_and_recovery(self):
        body = b"complete image"
        interrupted = True

        def route(path, _query):
            if path == "/index.php":
                return self.page(7, 8, total=2)
            if interrupted and path == "/media/7.png":
                return 200, {"Content-Length": str(len(body))}, body[:3]
            return 200, {"Content-Length": str(len(body))}, body

        self.server.route = route
        status, output, error = self.run_config(limit=1)
        self.assertEqual(status, 0, error)
        self.assertIn("downloaded=1 skipped=0 failed=1", output)
        manifest_path = self.output / "manifest.json"
        self.assertEqual(set(json.loads(manifest_path.read_text())["posts"]), {"8"})
        self.assertFalse((self.output / "7.png").exists())
        self.assertFalse(list(self.output.glob("*.part")))
        self.assertEqual(json.loads((self.output / "errors.jsonl").read_text())["post_id"], 7)

        interrupted = False
        self.assertEqual(self.run_config(limit=1)[0], 0)
        entry = json.loads(manifest_path.read_text())["posts"]["7"]
        metadata = json.loads((self.output / entry["metadata"]).read_text())
        self.assertEqual((self.output / entry["file"]).read_bytes(), body)
        self.assertEqual((entry["size"], entry["sha256"]), (len(body), sha256(body).hexdigest()))
        self.assertEqual((metadata["id"], metadata["tags"], metadata["width"]), (7, "landscape", 64))

    def test_credentials_and_rate_limit(self):
        key = "dummy+key&="
        responses = iter((429, 200, 401, 200))

        def route(path, _query):
            if path != "/index.php":
                return 200, {}, b"image"
            status = next(responses)
            if status == 200:
                return self.page(1)
            return status, {"Retry-After": "0"}, {"message": key}

        self.server.route = route
        settings = {"user_id": 42, "api_key": key, "limit": 1}
        with patch.object(app_config, "OFFICIAL_BASE_URL", self.url):
            self.assertEqual(self.run_config(retries=1, **settings)[0], 0)
            status, _, error = self.run_config(**settings)
        self.assertEqual(status, 1)
        self.assertIn("access denied", error)
        self.assertNotIn(key, error)
        for path, query in self.server.requests:
            if path == "/index.php":
                self.assertEqual((query["api_key"], query["user_id"]), ([key], ["42"]))
            else:
                self.assertEqual(query, {})
        for path in self.output.glob("*.json"):
            self.assertNotIn(key, path.read_text())

        self.server.requests.clear()
        self.assertEqual(self.run_config(**settings, output_root="compatible")[0], 0)
        self.assertNotIn("api_key", self.server.requests[0][1])
        self.assertNotIn("user_id", self.server.requests[0][1])


if __name__ == "__main__":
    unittest.main()
