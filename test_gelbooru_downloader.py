from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
from os import terminal_size
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, BrokenBarrierError, Event, Lock, Thread
from time import monotonic
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import gelbooru_downloader as app
from gelbooru_core import config as app_config
from gelbooru_core.client import DownloadError, GelbooruClient
from gelbooru_core.storage import DownloadStore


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

    def run_config(self, *, stdout=None, **settings):
        config = {"tags": ["landscape"], "base_url": self.url, "output_root": "files",
                  "delay": 0, "retries": 0, **settings}
        self.config.write_text(json.dumps(config), encoding="utf-8")
        output = stdout if stdout is not None else StringIO()
        with redirect_stdout(output), redirect_stderr(StringIO()) as errors:
            status = app.main(["--config", str(self.config)])
        return status, output.getvalue(), errors.getvalue()

    def page(self, *ids, total=3):
        return 200, {}, {
            "@attributes": {"count": total},
            "post": [{"id": post_id, "tags": "landscape", "width": 64,
                      "file_url": f"{self.url}/media/{post_id}.png"} for post_id in ids],
        }

    def test_config_pagination_and_optional_limit(self):
        tags = ["landscape", "sky", "rating:general"]
        exclude = ["comic", "animated"]
        filtered_query = ["landscape sky rating:general -comic -animated"]

        def route(path, query):
            if path == "/index.php":
                page = int(query["pid"][0])
                ids = {0: (1,), 1: (1, 3, 2)}.get(page, ())
                if query["tags"] == filtered_query:
                    return self.page(*(post_id for post_id in ids if post_id != 3), total=2)
                return self.page(*ids)
            return 200, {}, b"original"

        self.server.route = route
        self.assertEqual(self.run_config(limit=-1)[0], 2)
        self.assertEqual(self.run_config(tags=[])[0], 2)
        self.assertEqual(self.run_config(limt=1)[0], 2)
        self.assertEqual(self.run_config(exclude="comic")[0], 2)
        for term in ("-comic", "two tags"):
            status, _, error = self.run_config(exclude=[term])
            self.assertEqual(status, 2)
            self.assertIn("exclude", error)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.run_config(tags=tags, limit=1, exclude=[])[0], 0)
        self.assertEqual([path for path, _ in self.server.requests], ["/index.php", "/media/1.png"])
        self.assertEqual(self.server.requests[0][1]["tags"], ["landscape sky rating:general"])
        manifest_path, = self.output.parent.glob("*/manifest.json")
        output_dir = manifest_path.parent
        self.assertTrue(output_dir.name.startswith("landscape__sky__rating_general-"))
        self.assertEqual(json.loads(manifest_path.read_text())["query"]["tags"], tags)
        self.server.requests.clear()

        status, output, error = self.run_config(tags=tags, limit=1, exclude=exclude)
        self.assertEqual(status, 0, error)
        self.assertIn("2/2 downloaded=1 skipped=1 failed=0", output)
        self.assertEqual([path for path, _ in self.server.requests],
                         ["/index.php", "/index.php", "/media/2.png"])
        self.server.requests.clear()

        status, output, error = self.run_config(tags=tags, limit=0)
        self.assertEqual(status, 0, error)
        self.assertIn("3/3 downloaded=1 skipped=2 failed=0", output)
        self.assertNotIn("speed=", output)
        self.assertNotIn("\x1b[", output)
        self.assertEqual([query["pid"] for path, query in self.server.requests if path == "/index.php"],
                         [["0"], ["1"], ["2"]])
        self.assertTrue((output_dir / "3.png").is_file())

        self.server.requests.clear()
        status, output, error = self.run_config(tags=tags, exclude=exclude)
        self.assertEqual(status, 0, error)
        self.assertIn("2/2 downloaded=0 skipped=2 failed=0", output)
        self.assertEqual(
            [(path, query.get("pid"), query.get("tags")) for path, query in self.server.requests],
            [("/index.php", [str(page)], filtered_query) for page in range(3)],
        )
        self.assertTrue((output_dir / "3.png").is_file())

    def test_long_tag_query_reuses_a_short_directory(self):
        # 64 Python characters, but 124 UTF-16 code units.
        tags = [character * 20 for character in ("\U0001f331", "\U0001f332", "\U0001f333")]
        for query in (tags, tags, tags[::-1]):
            DownloadStore(output_root=self.output.parent, tags=query, base_url=self.url)

        manifests = sorted(self.output.parent.glob("*/manifest.json"))
        self.assertEqual(len(manifests), 2)
        for path in manifests:
            self.assertRegex(path.parent.name, r"^query-[0-9a-f]{16}$")
        self.assertCountEqual(
            [json.loads(path.read_text())["query"]["tags"] for path in manifests],
            [tags, tags[::-1]],
        )

    def test_downloads_by_id_and_skips_completed_ids_before_lookup(self):
        def route(path, query):
            if path == "/index.php":
                post_id = int(query["id"][0])
                if post_id == 9:
                    return 404, {}, b"missing"
                if post_id == 10:
                    return self.page(total=0)
                if post_id == 11:
                    return self.page(99, total=1)
                return self.page(post_id, total=1)
            return 200, {}, b"original"

        self.server.route = route
        # Exercise config parsing without the helper's default tags.
        self.config.write_text(json.dumps({
            "ids": [7, 7, 8], "base_url": self.url, "output_root": "files",
            "delay": 0, "limit": 1,
        }), encoding="utf-8")
        with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
            self.assertEqual(app.main(["--config", str(self.config)]), 0, errors.getvalue())
        self.assertIn("1/2 downloaded=1 skipped=0 failed=0", output.getvalue())
        self.assertEqual([path for path, _ in self.server.requests], ["/index.php", "/media/7.png"])

        self.server.requests.clear()
        self.assertEqual(self.run_config(ids=[True])[0], 2)
        self.assertEqual(self.server.requests, [])
        status, output, error = self.run_config(
            ids=[7, 9, 10, 11, 8, 8, 12], tags=["other"], exclude=["landscape"], limit=1,
        )
        self.assertEqual(status, 0, error)
        self.assertIn("5/6 downloaded=1 skipped=1 failed=3", output)
        self.assertEqual(
            [(path, query.get("id")) for path, query in self.server.requests],
            [("/index.php", [post_id]) for post_id in ("9", "10", "11", "8")]
            + [("/media/8.png", None)],
        )
        self.assertTrue(all("tags" not in query for _, query in self.server.requests))
        folder = self.output.parent / "by-id"
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertEqual(manifest["query"], {"mode": "ids", "base_url": self.url})
        self.assertEqual(set(manifest["posts"]), {"7", "8"})
        self.assertEqual(json.loads((folder / "8.json").read_text())["id"], 8)
        self.assertEqual(
            [json.loads(line)["post_id"] for line in (folder / "errors.jsonl").read_text().splitlines()],
            [9, 10, 11],
        )

    def test_terminal_updates_active_files_and_erases_completed_rows(self):
        both_rates = Event()
        first_erased = Event()
        second_updated = Event()
        rates_seen = set()
        frames = []
        chunk = b"0" * (32 * 1024)
        second_id = 12345678
        second_name = f"{second_id}.png"

        class TerminalOutput(StringIO):
            def isatty(self):
                return True

            def write(self, value):
                written = super().write(value)
                if "\x1b[2K" not in value:
                    return written
                rows = [
                    line.split("\n", 1)[0].split("\x1b", 1)[0].rstrip("\r")
                    for line in value.split("\x1b[2K")[1:]
                ]
                frames.append(rows)
                first = next((row for row in rows if row.startswith("1.png ")), "")
                second = next((row for row in rows if row.startswith(f"{second_name} ")), "")
                first_details = " ".join(first.split())
                second_details = " ".join(second.split())
                if first and second and "downloaded=0" in rows[0]:
                    if "32.0 KiB / 64.0 KiB" in first_details and not first.endswith("  0 B/s"):
                        rates_seen.add(1)
                    if "32.0 KiB / ?" in second_details and not second.endswith("  0 B/s"):
                        rates_seen.add(2)
                    if rates_seen == {1, 2}:
                        both_rates.set()
                if both_rates.is_set() and not first and second and rows[-1] == "":
                    first_erased.set()
                if first_erased.is_set() and "64.0 KiB / ?" in second_details:
                    second_updated.set()
                return written

        class SlowMediaHandler(Handler):
            def do_GET(self):
                if self.path not in ("/media/1.png", f"/media/{second_name}"):
                    return super().do_GET()
                first = self.path == "/media/1.png"
                self.send_response(200)
                if first:
                    self.send_header("Content-Length", str(2 * len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                self.wfile.flush()
                ready = (both_rates if first else first_erased).wait(6)
                self.wfile.write(chunk)
                self.wfile.flush()
                if ready and not first:
                    second_updated.wait(6)

        self.server.route = lambda _path, _query: self.page(1, second_id, total=2)
        with (
            patch.object(self.server, "RequestHandlerClass", SlowMediaHandler),
            patch("gelbooru_core.terminal._enable_multiline", return_value=(True, None)),
            patch("gelbooru_core.terminal.get_terminal_size", return_value=terminal_size((72, 24))),
        ):
            status, output, error = self.run_config(stdout=TerminalOutput(), limit=2, parallel_downloads=2)

        self.assertEqual(status, 0, error)
        self.assertTrue(both_rates.is_set(), output)
        self.assertTrue(first_erased.is_set(), output)
        self.assertTrue(second_updated.is_set(), output)
        for frame in frames:
            file_rows = [row for row in frame if row.startswith(("1.png ", f"{second_name} "))]
            if len(file_rows) == 2:
                first, second = file_rows
                for marker in ("[", "]", " / "):
                    self.assertEqual(first.index(marker), second.index(marker))
                self.assertEqual(len(first), len(second))
                self.assertLessEqual(len(first), 71)
        self.assertEqual(frames[-1], [""])
        self.assertNotIn(".json", output)
        self.assertTrue((self.output / f"{second_id}.json").is_file())
        self.assertIn("Finished: downloaded=2 skipped=0 failed=0", output)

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

    def test_media_referer_only_for_official_https_hosts(self):
        client = GelbooruClient(
            base_url=app_config.OFFICIAL_BASE_URL,
            credentials={"user_id": "42", "api_key": "dummy"}, delay=0, retries=0,
        )
        with patch("gelbooru_core.client.build_opener") as build:
            open_request = build.return_value.open
            for url, expected in (
                ("https://img4.gelbooru.com/image.png", "https://gelbooru.com/"),
                ("https://img4.gelbooru.com.example.test/image.png", None),
                ("http://img4.gelbooru.com/image.png", None),
            ):
                with self.subTest(url=url):
                    open_request.side_effect = HTTPError(url, 404, "Not found", Message(), None)
                    with self.assertRaisesRegex(DownloadError, "HTTP 404"):
                        client.download_media(url, self.root / "image.part")
                    request = open_request.call_args.args[0]
                    self.assertEqual(request.get_header("Referer"), expected)
                    self.assertEqual(request.full_url, url)

    def test_parallel_cap_and_failed_download_frees_limit_slot(self):
        pair = Barrier(2, timeout=3)
        lock = Lock()
        active = peak = 0

        def route(path, _query):
            nonlocal active, peak
            if path == "/index.php":
                return self.page(1, 2, 3, 4, 5, total=5)
            post_id = int(Path(path).stem)
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                if post_id <= 4:
                    pair.wait()
                return (404 if post_id == 1 else 200), {}, b"image"
            except BrokenBarrierError:
                return 500, {}, b"expected two overlapping requests"
            finally:
                with lock:
                    active -= 1

        self.server.route = route
        self.assertEqual(self.run_config(parallel_downloads=0)[0], 2)
        self.assertEqual(self.server.requests, [])
        status, output, error = self.run_config(parallel_downloads=2, limit=3)
        self.assertEqual(status, 0, error)
        self.assertEqual(peak, 2)
        self.assertIn("downloaded=3 skipped=0 failed=1", output)
        self.assertCountEqual([path for path, _ in self.server.requests], [
            "/index.php", "/media/1.png", "/media/2.png", "/media/3.png", "/media/4.png",
        ])
        manifest = json.loads((self.output / "manifest.json").read_text())
        self.assertEqual(set(manifest["posts"]), {"2", "3", "4"})
        self.assertFalse(list(self.output.glob("*.part")))

    def test_parallel_downloads_share_retry_after(self):
        second_started = Event()
        cooldown_set = Event()
        deadline = 0.0
        third_started = 0.0
        first_attempt = True
        defer_requests = GelbooruClient._defer_requests

        def observe_cooldown(client, retry_at):
            nonlocal deadline
            defer_requests(client, retry_at)
            deadline = retry_at
            cooldown_set.set()

        def route(path, _query):
            nonlocal first_attempt, third_started
            if path == "/index.php":
                return self.page(1, 2, 3)
            if path == "/media/1.png" and first_attempt:
                first_attempt = False
                if not second_started.wait(3):
                    return 500, {}, b"expected the second request to overlap"
                return 429, {"Retry-After": "1"}, b"rate limited"
            if path == "/media/2.png":
                second_started.set()
                if not cooldown_set.wait(3):
                    return 500, {}, b"expected a cooldown before completing this request"
            if path == "/media/3.png":
                third_started = monotonic()
            return 200, {}, b"image"

        self.server.route = route
        with patch.object(GelbooruClient, "_defer_requests", observe_cooldown):
            status, output, error = self.run_config(parallel_downloads=2, limit=3, retries=1)
        self.assertEqual(status, 0, error)
        self.assertIn("downloaded=3 skipped=0 failed=0", output)
        self.assertTrue(cooldown_set.is_set())
        self.assertGreaterEqual(third_started, deadline)


if __name__ == "__main__":
    unittest.main()
