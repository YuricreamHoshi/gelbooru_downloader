from contextlib import chdir, nullcontext, redirect_stderr, redirect_stdout
from concurrent.futures import CancelledError, ThreadPoolExecutor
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
from gelbooru_core import transport
from gelbooru_core.client import DownloadError, GelbooruClient, PaginationLimitError
from gelbooru_core.ranges import PieceCancelled, RangeTransfer, _Representation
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
        self.discover_proxies = transport._proxy_settings
        self.enterContext(patch.object(
            transport, "_proxy_settings", return_value=transport._ProxySettings("environment", {}),
        ))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / "config.json"
        self.output = self.root / "files" / "landscape"
        self.server.requests = []

    def run_config(self, *, stdout=None, cli=(), **settings):
        config = {"tags": ["landscape"], "base_url": self.url, "output_root": "files",
                  "delay": 0, "retries": 0, **settings}
        self.config.write_text(json.dumps(config), encoding="utf-8")
        output = stdout if stdout is not None else StringIO()
        with redirect_stdout(output), redirect_stderr(StringIO()) as errors:
            status = app.main(["--config", str(self.config), *cli])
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

    def test_pixel_dimensions_filter_tag_results_before_media_requests(self):
        sizes = {1: (1919, 1080), 2: (1920, None), 3: ("1920", 1080),
                 4: (1920, 2161), 5: (3841, 1080), 6: (3840, 2160)}
        bounds = dict(width=[1920, 3840], height=[1080, 2160])

        def route(path, query):
            if path != "/index.php":
                return 200, {}, b"original"
            if "id" in query:
                ids = (int(query["id"][0]),)
            else:
                ids = {"0": (1, 2, 3, 4), "1": (3, 5, 6)}.get(query["pid"][0], ())
            status, headers, page = self.page(*ids, total=6)
            for post in page["post"]:
                post["width"], height = sizes[post["id"]]
                if height is not None:
                    post["height"] = height
            return status, headers, page

        self.server.route = route
        status, _, error = self.run_config(**bounds, cli=("--width", "3841", "3840"))
        self.assertEqual(status, 2)
        self.assertIn("width minimum must not exceed its maximum", error)
        for invalid in (1080, [1080], [1080, 2160, 0], [True, 0], ["1080", 0], [0, -1]):
            with self.subTest(height=invalid):
                status, _, error = self.run_config(height=invalid)
                self.assertEqual(status, 2)
                self.assertIn("height must be an array of two nonnegative integers", error)
        self.assertEqual(self.server.requests, [])

        status, output, error = self.run_config(**bounds, limit=2)
        self.assertEqual(status, 0, error)
        self.assertIn("6/6 downloaded=2 skipped=4 failed=0", output)
        self.assertEqual([path for path, _ in self.server.requests],
                         ["/index.php", "/media/3.png", "/index.php", "/media/6.png"])
        self.assertTrue(all(query["tags"] == ["landscape"]
                            for path, query in self.server.requests if path == "/index.php"))

        self.server.requests.clear()
        status, output, error = self.run_config(
            **bounds, cli=("--width", "0", "3840", "--height", "0", "0"),
        )
        self.assertEqual(status, 0, error)
        self.assertIn("6/6 downloaded=3 skipped=3 failed=0", output)
        self.assertEqual(sorted(path for path in self.output.glob("*.png")),
                         [self.output / f"{post_id}.png" for post_id in (1, 2, 3, 4, 6)])
        self.assertEqual([path for path, _ in self.server.requests if path.startswith("/media/")],
                         ["/media/1.png", "/media/2.png", "/media/4.png"])

        self.server.requests.clear()
        status, _, error = self.run_config(ids=[2], **bounds)
        self.assertEqual(status, 0, error)
        self.assertEqual([path for path, _ in self.server.requests], ["/index.php", "/media/2.png"])
        self.assertTrue((self.output.parent / "by-id" / "2.png").is_file())

    def test_cli_overrides_config_and_switches_query_modes(self):
        def route(path, query):
            if path != "/index.php":
                return 200, {}, b"original"
            if "id" in query:
                return self.page(int(query["id"][0]), total=1)
            return self.page(1, 2, total=2) if query["pid"] == ["0"] else self.page(total=2)

        self.server.route = route
        with patch.object(app, "run", wraps=app.run) as run:
            status, output, error = self.run_config(
                ids=[99], exclude=["old"], limit=1, delay=60, retries=3, split_large_files=True,
                cli=("--tag", "landscape", "sky", "--tag", "cloud", "--exclude", "comic",
                     "--exclude", "animated", "video", "--limit", "0", "--delay", "0",
                     "--retries", "0", "--no-split-large-files"),
            )
        self.assertEqual(status, 0, error)
        self.assertIn("downloaded=2", output)
        self.assertFalse(run.call_args.kwargs["split_large_files"])
        self.assertEqual(
            [query["tags"] for path, query in self.server.requests if path == "/index.php"],
            [["landscape sky cloud -comic -animated -video"]] * 2,
        )
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual((saved["ids"], saved["limit"], saved["split_large_files"]), ([99], 1, True))

        self.server.requests.clear()
        config_dir = self.root / "nested"
        config_dir.mkdir()
        self.config = config_dir / "config.json"
        with chdir(self.root):
            status, _, error = self.run_config(
                cli=("--id", "7", "8", "--id", "7", "--output-root", "cli-files"),
            )
            self.assertEqual(status, 0, error)
            self.assertEqual(self.run_config(exclude=["old"], limit=1, cli=("--no-exclude",))[0], 0)
        self.assertEqual(
            [query.get("id") for path, query in self.server.requests if path == "/index.php"],
            [["7"], ["8"], None],
        )
        self.assertEqual(self.server.requests[-2][1]["tags"], ["landscape"])
        self.assertTrue((self.root / "cli-files" / "by-id" / "8.png").is_file())
        self.assertTrue((config_dir / "files" / "landscape" / "1.png").is_file())

    def test_cli_can_run_without_default_config(self):
        def route(path, query):
            if path == "/index.php":
                return self.page(int(query["id"][0]), total=1)
            return 200, {}, b"original"

        self.server.route = route
        settings = ("--id", "7", "--base-url", self.url, "--delay", "0")
        with (
            chdir(self.root),
            patch.object(app, "DEFAULT_CONFIG", self.root / "missing" / "config.json"),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()) as errors,
        ):
            self.assertEqual(app.main(["--config", str(app.DEFAULT_CONFIG), *settings]), 2)
            with self.assertRaises(SystemExit) as conflict:
                app.main([*settings, "--tag", "landscape"])
            self.assertEqual(conflict.exception.code, 2)
            self.assertEqual(self.server.requests, [])
            self.assertEqual(app.main(list(settings)), 0, errors.getvalue())
        self.assertTrue((self.root / "downloads" / "by-id" / "7.png").is_file())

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

    def test_cursor_pagination_passes_depth_limit_and_short_pages(self):
        def route(_path, query):
            if int(query["pid"][0]) > 10:
                return 200, {"Content-Type": "text/html"}, b"Too deep! Pull it back some."
            terms = query["tags"][0].split()
            ascending = "sort:id:asc" in terms
            ids = list(range(1, 1206)) if ascending else list(range(1205, 0, -1))
            boundary = next((term for term in terms if term.startswith("id:")), None)
            if boundary:
                bound = int(boundary[4:])
                ids = [post_id for post_id in ids if (post_id > bound if ascending else post_id < bound)]
            if not ids:
                return 200, {}, {"@attributes": {"count": 0}}
            # A short first response must not terminate traversal.
            return self.page(*ids[:100 if boundary else 3], total=len(ids))

        self.server.route = route
        for sort in (None, "sort:id", "sort:id:desc", "sort:id:asc"):
            with self.subTest(sort=sort), patch.object(app_config, "OFFICIAL_BASE_URL", self.url):
                self.server.requests.clear()
                tags = ["landscape", "-comic"] + ([sort] if sort else [])
                original = tags.copy()
                client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
                try:
                    pages = list(client.iter_pages(tags))
                finally:
                    client.close()
                expected = list(range(1, 1206)) if sort == "sort:id:asc" else list(range(1205, 0, -1))
                self.assertEqual([post.id for page in pages for post in page.posts], expected)
                self.assertEqual(pages[-1].posts, [])
                self.assertEqual(tags, original)
                self.assertTrue(all(query["pid"] == ["0"] for _, query in self.server.requests))
                self.assertTrue(all("-comic" in query["tags"][0].split() for _, query in self.server.requests))

    def test_cursor_resume_failed_slots_and_interrupt_keep_query_identity(self):
        fail_four = True

        def route(path, query):
            if path == "/index.php":
                bound = next((int(term[4:]) for term in query["tags"][0].split()
                              if term.startswith("id:<")), 7)
                ids = [post_id for post_id in range(6, 0, -1) if post_id < bound]
                return self.page(*ids[:2], total=len(ids))
            if path == "/media/4.png" and fail_four:
                return 404, {}, b"missing"
            return 200, {}, b"image"

        class Progress:
            def __init__(self, interrupt=False):
                self.interrupt = interrupt
                self.totals = set()
                self.labels = set()

            def __call__(self, _counts, total, phase, _bytes, transfers):
                if total is not None:
                    self.totals.add(total)
                self.labels.update(t.filename for t in transfers if t.is_api)
                if self.interrupt and phase == "page":
                    raise KeyboardInterrupt()

            def finish(self):
                pass

        self.server.route = route
        with patch.object(app_config, "OFFICIAL_BASE_URL", self.url):
            self.assertEqual(self.run_config(limit=2, parallel_downloads=2)[0], 0)
            progress = Progress()
            with patch.object(app, "TerminalProgress", return_value=progress):
                status, output, error = self.run_config(limit=1, parallel_downloads=2, exclude=["comic"])
            self.assertEqual(status, 0, error)
            self.assertIn("downloaded=1 skipped=2 failed=1", output)
            self.assertEqual(progress.totals, {6})
            self.assertIn("API page 2", progress.labels)
            manifest = json.loads((self.output / "manifest.json").read_text())
            self.assertEqual(manifest["query"], {"tags": ["landscape"], "base_url": self.url})
            self.assertEqual(set(manifest["posts"]), {"6", "5", "3"})
            failure = json.loads((self.output / "errors.jsonl").read_text())
            self.assertEqual(failure["post_id"], 4)

            fail_four = False
            status, output, error = self.run_config(limit=1)
            self.assertEqual(status, 0, error)
            self.assertIn("downloaded=1 skipped=2 failed=0", output)
            self.assertTrue((self.output / "4.png").is_file())

            with patch.object(app, "TerminalProgress", return_value=Progress(interrupt=True)):
                self.assertEqual(self.run_config(output_root="interrupted", parallel_downloads=2)[0], 130)
            self.server.requests.clear()
            status, output, error = self.run_config(output_root="interrupted", limit=1)
            self.assertEqual(status, 0, error)
            self.assertIn("downloaded=1 skipped=2 failed=0", output)
            self.assertEqual([path for path, _ in self.server.requests if path != "/index.php"], ["/media/4.png"])
            self.assertFalse(list(self.root.rglob("*.part")))

    def test_pagination_preserves_other_queries_and_rejects_invalid_progress(self):
        self.server.route = lambda _path, query: self.page(
            *({0: (6, 5), 1: (4, 3)}.get(int(query["pid"][0]), ())), total=4,
        )
        for official, extra in (
            (False, []), (True, ["sort:score"]), (True, ["sort:random"]),
            (True, ["id:<10"]), (True, ["-id:>10"]),
            (True, ["sort:id:asc", "sort:id:desc"]),
        ):
            with self.subTest(official=official, extra=extra), (
                patch.object(app_config, "OFFICIAL_BASE_URL", self.url) if official else nullcontext()
            ):
                self.server.requests.clear()
                tags = ["landscape", *extra]
                client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
                try:
                    self.assertEqual(sum(len(page.posts) for page in client.iter_pages(tags)), 4)
                finally:
                    client.close()
                self.assertEqual([query["pid"] for _, query in self.server.requests], [["0"], ["1"], ["2"]])
                self.assertTrue(all(query["tags"] == [" ".join(tags)] for _, query in self.server.requests))

        for responses, message in (
            (((6, 5), (6, 5)), "repeated page"),
            (((6, 5), (7, 4)), "pagination boundary"),
            (((5, 6),), "invalid ID order"),
            (((0,),), "invalid ID order"),
        ):
            with self.subTest(responses=responses), patch.object(app_config, "OFFICIAL_BASE_URL", self.url):
                rows = iter(responses)
                self.server.route = lambda _path, _query: self.page(*next(rows), total=9)
                client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
                try:
                    with self.assertRaisesRegex(DownloadError, message):
                        list(client.iter_pages(["landscape"]))
                finally:
                    client.close()

    def test_api_depth_limit_is_distinct_and_does_not_retry(self):
        client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=3)
        self.addCleanup(client.close)
        for body, expected in (
            (b" \nToo deep! Pull it back some.", PaginationLimitError),
            (b"<html>temporary error</html>", DownloadError),
            (b'{"message":"Too deep!"}', DownloadError),
        ):
            with self.subTest(body=body):
                self.server.requests.clear()
                self.server.route = lambda _path, _query: (200, {"Content-Type": "text/html"}, body)
                with self.assertRaises(DownloadError) as caught:
                    client.fetch_page(["landscape"], 11)
                self.assertIs(type(caught.exception), expected)
                self.assertEqual(len(self.server.requests), 1)
                if expected is PaginationLimitError:
                    self.assertIn("pid=11", str(caught.exception))

        self.server.route = lambda _path, _query: (200, {}, b"Too deep! Pull it back some.")
        status, output, error = self.run_config(retries=3)
        self.assertEqual(status, 1)
        self.assertIn("pid=0, strategy=offset", error)
        self.assertNotIn("Finished:", output)
        self.assertNotIn("invalid JSON", error)

        self.server.route = lambda _path, _query: (200, {"Content-Type": "text/html"}, self.page(1)[2])
        self.assertEqual(client.fetch_page(["landscape"], 0).posts[0].id, 1)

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
        waiting_for_headers = Event()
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
                if "Waiting for headers" in first:
                    waiting_for_headers.set()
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
                if first:
                    waiting_for_headers.wait(3)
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
        self.assertTrue(waiting_for_headers.is_set(), output)
        self.assertIn("API page 1  Proxy / DNS", output)
        self.assertIn("API page 1  Connecting", output)
        self.assertIn("API page 1  Waiting for headers", output)
        self.assertTrue(both_rates.is_set(), output)
        self.assertTrue(first_erased.is_set(), output)
        self.assertTrue(second_updated.is_set(), output)
        for frame in frames:
            file_rows = [
                row for row in frame if row.startswith(("1.png ", f"{second_name} ")) and "  [" in row
            ]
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

    def test_deleted_and_restored_posts_stay_skipped_on_resume(self):
        def route(path, query):
            if path == "/index.php":
                ids = (int(query["id"][0]),) if "id" in query else (1, 2)
                response = self.page(*ids if query.get("pid", ["0"]) == ["0"] else (), total=2)
                for post in response[2]["post"]:
                    post["tags"] = "landscape comic" if post["id"] == 1 else "landscape"
                return response
            return 200, {}, b"image"

        self.server.route = route
        for settings, folder in (({}, self.output), ({"ids": [1, 2]}, self.output.parent / "by-id")):
            with self.subTest(settings=settings):
                self.assertEqual(self.run_config(**settings)[0], 0)
                for command, present in (("delete", False), ("restore", True), ("delete", False), ("purge", False), ("restore", False)):
                    selector = ["--id", "1"] if (command == "delete") == bool(settings) else ["--tag", "comic"]
                    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                        self.assertEqual(app.main([command, "--directory", str(folder), *selector]), 0)
                    self.server.requests = []
                    status, output, error = self.run_config(**settings)
                    self.assertEqual(status, 0, error)
                    self.assertIn("downloaded=0 skipped=2 failed=0", output)
                    self.assertEqual((folder / "1.png").exists(), present)
                    record = json.loads((folder / "manifest.json").read_text())["posts"]["1"]
                    if present:
                        self.assertNotIn("deletion", record)
                    else:
                        self.assertIn("deletion", record)
                    self.assertTrue((folder / "2.png").is_file())
                    if settings:
                        self.assertEqual(self.server.requests, [])
                    else:
                        self.assertTrue(all(path == "/index.php" for path, _ in self.server.requests))

    def test_large_media_splits_and_handles_range_responses(self):
        size = 6 * 1024 * 1024
        data = (bytes(range(251)) * (size // 251 + 1))[:size]
        digest = sha256(data).hexdigest()
        self.assertEqual(self.run_config(split_large_files="true")[0], 2)

        for case in ("date", "by-id", "priority", "retry", "prefix-retry", "ignored", "invalid", "wrong-validator", "unsatisfiable",
                     "changed", "rate-limit", "serial", "weak-validator", "cancel"):
            with self.subTest(case=case):
                self.assert_range_case(case, data, digest)

    def assert_range_case(self, case, data, digest):
        release_prefix = Event()
        release_cancel = Event()
        tail_received = Event()
        seen = []
        ranges = []
        looked_up = []
        primary_started = Event()
        range_started = Event()
        range_during_lookup = Event()
        full_requests = 0
        piece = 32 * 1024
        size = len(data)
        modified = "Sat, 01 Jan 2000 00:00:00 GMT"
        validator = "Last-Modified" if case == "date" else "ETag"
        value = modified if case == "date" else 'W/"old"' if case == "weak-validator" else '"original"'
        serial = case in ("serial", "weak-validator")
        self.server.route = (
            lambda _path, _query: self.page(1, 2, 3) if case == "priority" else self.page(1, total=1)
        )

        class RangeHandler(Handler):
            protocol_version = "HTTP/1.1"

            def handle(self):
                try:
                    super().handle()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def send_media(self, status, length, **headers):
                self.send_response(status)
                self.send_header("Content-Length", str(length))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()

            def do_GET(self):
                nonlocal full_requests
                if self.path.startswith("/index.php"):
                    if case == "by-id":
                        post_id = int(parse_qs(urlsplit(self.path).query)["id"][0])
                        looked_up.append(post_id)
                        if post_id == 9:
                            self.send_media(404, 0)
                            return
                        if post_id == 2 and primary_started.wait(3) and range_started.wait(0.5):
                            range_during_lookup.set()
                        body = json.dumps(self.server.id_page(post_id)[2]).encode()
                    else:
                        body = json.dumps(self.server.route(self.path, {})[2]).encode()
                    self.send_media(200, len(body))
                    self.wfile.write(body)
                    return
                header = self.headers.get("Range")
                seen.append((self.path, header))
                try:
                    if self.path != "/media/1.png":
                        self.send_media(200, 1)
                        self.wfile.write(b"x")
                    elif header is None:
                        full_requests += 1
                        self.send_media(200, size, **{validator: value})
                        self.wfile.write(data[:piece])
                        primary_started.set()
                        if full_requests == 1 and not serial:
                            release_prefix.wait(5)
                        if case == "prefix-retry" and full_requests == 1:
                            self.close_connection = True
                            return
                        if case == "cancel":
                            release_cancel.wait(5)
                        self.wfile.write(data[piece:])
                    else:
                        range_started.set()
                        self.serve_range(header)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def serve_range(self, header):
                start, end = map(int, header.removeprefix("bytes=").split("-"))
                ranges.append((start, end, self.headers.get("If-Range")))
                if case == "ignored":
                    self.send_media(200, size)
                elif case in ("unsatisfiable", "rate-limit") or (case == "changed" and len(ranges) > 1):
                    self.send_media(429 if case == "rate-limit" else 416, 0)
                else:
                    total = size + 1 if case == "invalid" else size
                    reply_value = '"replacement"' if case == "wrong-validator" else value
                    self.send_media(206, end - start + 1, **{
                        validator: reply_value, "Content-Range": f"bytes {start}-{end}/{total}",
                    })
                    if case in ("retry", "changed") and len(ranges) == 1:
                        self.wfile.write(data[start:start + piece])
                        self.close_connection = True
                    elif case == "cancel":
                        self.wfile.write(data[start:start + piece])
                        release_cancel.wait(5)
                        self.close_connection = True
                    elif case not in ("invalid", "wrong-validator"):
                        self.wfile.write(data[start:end + 1])
                if case in ("ignored", "invalid", "wrong-validator", "unsatisfiable", "rate-limit"):
                    release_prefix.set()

        download_tail = RangeTransfer.download_tail

        def observe_tail(transfer, *args, on_bytes):
            def received(count):
                on_bytes(count)
                tail_received.set()
                release_prefix.set()

            return download_tail(transfer, *args, on_bytes=received)

        class CancelProgress:
            def __call__(self, *_args):
                if tail_received.is_set():
                    release_cancel.set()
                    raise KeyboardInterrupt()

            def finish(self):
                release_cancel.set()

        settings = {
            "output_root": case,
            "limit": 3 if case == "priority" else 1,
            "parallel_downloads": 1 if case == "serial" else 2,
            "retries": 1 if case in ("retry", "prefix-retry", "changed") else 0,
            "split_large_files": True,
        }
        if case == "by-id":
            settings.update(ids=[9, 1, 2, 3], limit=2)
            self.server.id_page = lambda post_id: self.page(post_id, total=1)
        with (
            patch.object(self.server, "RequestHandlerClass", RangeHandler),
            patch.object(RangeTransfer, "download_tail", observe_tail),
            patch("gelbooru_core.ranges._OBSERVATION_S", 0),
            patch("gelbooru_core.ranges._MIN_REMAINING_S", 0),
            patch.object(app, "TerminalProgress", lambda _: CancelProgress()) if case == "cancel" else nullcontext(),
        ):
            status, output, error = self.run_config(**settings)

        directory = self.root / case / ("by-id" if case == "by-id" else "landscape")
        manifest = json.loads((directory / "manifest.json").read_text())["posts"]
        self.assertFalse(list(directory.glob("*.part")))
        if case in ("rate-limit", "cancel"):
            self.assertEqual(status, 1 if case == "rate-limit" else 130, error)
            self.assertEqual(manifest, {})
            self.assertEqual(len(ranges), 1)
            return
        self.assertEqual(status, 0, error)
        if case == "by-id":
            self.assertCountEqual(looked_up, [9, 1, 2])
            self.assertFalse(range_during_lookup.is_set())
            self.assertIn("Finished: downloaded=2 skipped=0 failed=1", output)
            self.assertEqual(json.loads((directory / "errors.jsonl").read_text())["post_id"], 9)
            self.assertEqual(set(manifest), {"1", "2"})
        else:
            self.assertIn("failed=0", output)
            self.assertEqual(set(manifest), {"1", "2", "3"} if case == "priority" else {"1"})
        self.assertEqual((directory / "1.png").read_bytes(), data)
        self.assertEqual(manifest["1"]["sha256"], digest)
        self.assertEqual(full_requests, 2 if case == "changed" else 1)
        if serial:
            self.assertEqual(ranges, [])
        else:
            self.assertEqual(len(ranges), 2 if case in ("retry", "prefix-retry", "changed") else 1)
            start, end, if_range = ranges[0]
            self.assertGreater(start, 0)
            self.assertEqual((end, if_range), (size - 1, value))
            if case in ("retry", "changed"):
                self.assertEqual(ranges[1], (start + piece, end, value))
            if case == "prefix-retry":
                self.assertEqual(ranges[1], (piece, start - 1, value))
        if case == "priority":
            self.assertEqual({path for path, _ in seen[:3]}, {f"/media/{n}.png" for n in (1, 2, 3)})
            self.assertIsNotNone(seen[-1][1])

    def test_range_observation_window_and_proposal_cancellation(self):
        size = 8 * 1024 * 1024
        transfer = RangeTransfer(self.root / "image.part")
        transfer._source = _Representation(size, "ETag", '"fixture"')
        transfer._response_at = 0.0
        now = [1.99]
        with patch("gelbooru_core.ranges.monotonic", side_effect=lambda: now[0]):
            self.assertIsNone(transfer.reserve_tail())
            now[0] = 2
            transfer._written = size // 2
            transfer._buckets[0] = transfer._written
            self.assertIsNone(transfer.reserve_tail())  # Fast while the initial burst is in the window.
            now[0] = 5
            proposal = transfer.reserve_tail()
            self.assertIsNotNone(proposal)  # The old burst has expired, leaving a zero rate.
            self.assertEqual(transfer._buckets, {})
            transfer._written += 2 * 1024 * 1024
            transfer._buckets[25] = 2 * 1024 * 1024
            with self.assertRaises(PieceCancelled):
                transfer._check_proposal(proposal)
            transfer._split = proposal.start
            transfer._written = proposal.start
            transfer._primary_finished = True
            transfer._check_proposal(proposal)  # Once confirmed, only overall cancellation applies.
            transfer.cancel()
            with self.assertRaises(PieceCancelled):
                transfer._check_proposal(proposal)

    def test_range_exact_estimate_and_retry_reset(self):
        size = 5 * 1024 * 1024
        transfer = RangeTransfer(self.root / "image.part")
        transfer._source = _Representation(size, "ETag", '"fixture"')
        transfer._response_at = 0.0
        transfer._written = size // 5
        transfer._buckets[9] = size // 5
        with patch("gelbooru_core.ranges.monotonic", return_value=2):
            proposal = transfer.reserve_tail()  # Four MiB left at 0.5 MiB/s.
            self.assertIsNotNone(proposal)
            transfer._reset_observation()
            self.assertEqual(transfer._buckets, {})
            self.assertIsNone(transfer._response_at)
            with self.assertRaises(PieceCancelled):
                transfer._check_proposal(proposal)
            transfer._source = proposal.source
            transfer._response_at = 0.0
            self.assertIsNone(transfer.reserve_tail())

    def test_credentials_and_rate_limit(self):
        key = "dummy+key&="
        responses = iter((429, 200, 401, 200, 429))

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

        status, output, error = self.run_config(**settings)
        self.assertEqual(status, 1)
        self.assertIn("still rate limited (HTTP 429)", error)
        self.assertNotIn("Finished:", output)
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

    def test_registry_proxy_cache_shares_lookup_and_refreshes(self):
        client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
        entered = Event()
        release = Event()
        settings = transport._ProxySettings("registry", {"https": "http://proxy:80"}, "old")
        now = 0

        def bypass(host):
            if host == "example.test:443" and not release.is_set():
                entered.set()
                if not release.wait(3):
                    raise AssertionError("lookup was not released")
            return host != "example.test:443"

        def prepare(host="example.test:443"):
            request = transport.TransportRequest(f"https://{host}/", {})
            client._proxy.prepare(request)
            return request.proxy

        with (
            patch.object(transport, "_proxy_settings", side_effect=lambda: settings),
            patch.object(transport, "monotonic", side_effect=lambda: now),
            patch.object(transport.urllib_request, "proxy_bypass", side_effect=bypass) as lookup,
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            futures = [pool.submit(prepare) for _ in range(4)]
            self.assertTrue(entered.wait(3))
            release.set()
            self.assertTrue(all(task.result(3)[-1] == "proxy:80" for task in futures))
            self.assertEqual(lookup.call_count, 1)
            self.assertIsNone(prepare("example.test:444"))
            self.assertIsNone(prepare("example.test:444"))
            self.assertEqual(lookup.call_count, 2)
            now = 301
            self.assertEqual(prepare()[-1], "proxy:80")
            settings = transport._ProxySettings("registry", {"https": "http://proxy:80"}, "new")
            self.assertEqual(prepare()[-1], "proxy:80")
            settings = transport._ProxySettings("registry", {"https": "http://other:80"}, "new")
            self.assertEqual(prepare()[-1], "other:80")
            self.assertEqual(lookup.call_count, 5)
            with (
                patch.object(transport, "_proxy_settings", wraps=self.discover_proxies),
                patch.object(transport.urllib_request, "getproxies_environment", return_value={
                    "https": "http://env:80", "no": "example.test:443",
                }),
            ):
                self.assertIsNone(prepare())
                self.assertEqual(prepare("example.test:444")[-1], "env:80")
            self.assertEqual(lookup.call_count, 5)

    def test_cancel_proxy_lookup_waiter(self):
        client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
        entered = Event()
        waiting = Event()
        release = Event()
        settings = transport._ProxySettings("registry", {"http": "http://proxy:80"})

        def bypass(_host):
            entered.set()
            if not release.wait(3):
                raise AssertionError("lookup was not released")
            return False

        def prepare():
            client._proxy.prepare(transport.TransportRequest(self.url, {}))

        wait = client._proxy._gate.wait

        def observed_wait(*args, **kwargs):
            waiting.set()
            return wait(*args, **kwargs)

        with (
            patch.object(transport, "_proxy_settings", return_value=settings),
            patch.object(transport.urllib_request, "proxy_bypass", side_effect=bypass),
            patch.object(client._proxy._gate, "wait", side_effect=observed_wait),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(prepare)
            try:
                self.assertTrue(entered.wait(3))
                second = pool.submit(prepare)
                self.assertTrue(waiting.wait(3))
                client.stop()
                with self.assertRaises(CancelledError):
                    second.result(3)
            finally:
                release.set()
            with self.assertRaises(CancelledError):
                first.result(3)

    def test_request_gate_admits_oldest_ready_waiter(self):
        client = GelbooruClient(base_url=self.url, credentials={}, delay=1, retries=0)
        now = [0.0]
        waiting = [Event() for _ in range(4)]
        events = []
        wait = client._request_gate.wait
        client._next_request = 1
        client._gate_observer = lambda item, at, reason: events.append((item.sequence, at, reason))

        def wait_once(timeout):
            self.assertGreater(timeout, 0)
            waiting[len(client._waiters) - 1].set()
            return wait(2)

        def advance(at):
            with client._request_gate:
                now[0] = at
                client._request_gate.notify_all()

        with (
            patch("gelbooru_core.client.time", monotonic=lambda: now[0]),
            patch.object(client._request_gate, "wait", side_effect=wait_once),
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            try:
                old = pool.submit(client._wait_for_request, 3)
                self.assertTrue(waiting[0].wait(2))
                first = pool.submit(client._wait_for_request, 0)
                self.assertTrue(waiting[1].wait(2))
                second = pool.submit(client._wait_for_request, 0)
                self.assertTrue(waiting[2].wait(2))
                advance(0.5)  # Spurious wake before the next admission.
                advance(1)
                first.result(2)
                retry = pool.submit(client._wait_for_request, 0)
                advance(2)
                second.result(2)
                advance(3)
                old.result(2)
                advance(4)
                retry.result(2)
                self.assertEqual(events, [(1, 1, "admitted"), (2, 2, "admitted"),
                                          (0, 3, "admitted"), (3, 4, "admitted")])
                self.assertEqual(client._waiters, {})
            finally:
                client.stop()

    def test_request_gate_releases_cancelled_tickets(self):
        client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
        waiting = Event()
        cancelled = Event()
        wait = client._request_gate.wait

        def check():
            if cancelled.is_set():
                raise RuntimeError("cancelled by callback")
            waiting.set()

        client._next_request = monotonic() + 60
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                tail = pool.submit(client._wait_for_request, 0, check)
                self.assertTrue(waiting.wait(2))
                cancelled.set()
                with self.assertRaisesRegex(RuntimeError, "cancelled by callback"):
                    tail.result(2)
                self.assertEqual(client._waiters, {})
                client._defer_requests(client._next_request + 1)
                with patch.object(client._request_gate, "wait", side_effect=lambda timeout: (waiting.set(), wait(timeout))[1]):
                    waiting.clear()
                    blocked = pool.submit(client._wait_for_request, 0)
                    self.assertTrue(waiting.wait(2))
                    client.stop()
                    with self.assertRaises(CancelledError):
                        blocked.result(2)
                self.assertEqual(client._waiters, {})
            finally:
                client.stop()
        zero = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
        with patch.object(zero._request_gate, "wait", side_effect=AssertionError("unexpected wait")):
            zero._wait_for_request(0)
            zero._wait_for_request(0)

    def test_reuses_tcp_connection_only_for_complete_responses_on_same_route(self):
        connections = []
        body = b"image"

        class PersistentHandler(Handler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                connections.append((self.path, self.client_address))
                redirect = self.path == "/redirect"
                self.send_response(302 if redirect else 200)
                if redirect:
                    self.send_header("Location", "/unexpected")
                    self.send_header("Content-Length", "0")
                elif self.path == "/chunked":
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header("Content-Length", str(len(body)))
                    if self.path == "/close":
                        self.send_header("Connection", "close")
                self.end_headers()
                if redirect:
                    return
                if self.path == "/truncated":
                    self.wfile.write(body[:2])
                    self.close_connection = True
                elif self.path == "/chunked":
                    self.wfile.write(b"5\r\nimage\r\n0\r\n\r\n")
                else:
                    self.wfile.write(body)

        client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
        self.addCleanup(client.close)
        part = self.root / "image.part"
        stages = []

        def fetch(path, base=None):
            stages.clear()
            return client.download_media(
                (base or self.url) + path, part,
                on_stage=lambda stage, attempt: stages.append((stage, attempt)),
            )

        with patch.object(self.server, "RequestHandlerClass", PersistentHandler):
            self.assertEqual(fetch("/first"), (len(body), sha256(body).hexdigest()))
            self.assertEqual(stages, [(stage, 1) for stage in (
                "proxy", "queued", "connecting", "headers", "receiving",
            )])
            self.assertEqual(fetch("/chunked"), (len(body), sha256(body).hexdigest()))
            self.assertNotIn(("connecting", 1), stages)
            fetch("/close")
            with self.assertRaisesRegex(DownloadError, "incomplete"):
                fetch("/truncated")
            with self.assertRaisesRegex(DownloadError, "HTTP 302"):
                fetch("/redirect")
            fetch("/after-redirect")
            fetch("/other-origin", self.url.replace("127.0.0.1", "localhost"))

        self.assertEqual([path for path, _ in connections], [
            "/first", "/chunked", "/close", "/truncated", "/redirect", "/after-redirect", "/other-origin",
        ])
        self.assertEqual(len({address for _, address in connections[:3]}), 1)
        self.assertEqual(len({address for _, address in connections}), 5)

    def test_proxy_auth_and_bypass_follow_selected_route(self):
        seen = []

        class ProxyHandler(Handler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Host"), self.headers.get("Proxy-Authorization")))
                self.send_response(200)
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"image")

        proxy = self.url.replace("http://", "http://user:p%40ss@")
        settings = transport._ProxySettings("environment", {"http": proxy, "no": "127.0.0.1"})
        client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=0)
        self.addCleanup(client.close)
        part = self.root / "image.part"
        with (
            patch.object(transport, "_proxy_settings", return_value=settings),
            patch.object(self.server, "RequestHandlerClass", ProxyHandler),
        ):
            client.download_media("http://example.test/image", part)
            client.download_media(f"{self.url}/image", part)
        self.assertEqual(seen, [
            ("http://example.test/image", "example.test", "Basic dXNlcjpwQHNz"),
            ("/image", urlsplit(self.url).netloc, None),
        ])

    def test_media_connection_config_controls_only_media_connections(self):
        requests = []
        make_page = self.page

        class PersistentHandler(Handler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                url = urlsplit(self.path)
                connection = self.headers.get("Connection")
                requests.append((url.path, self.client_address, connection))
                if url.path == "/index.php":
                    page = int(parse_qs(url.query)["pid"][0])
                    body = json.dumps(make_page(page + 1, total=2)[2]).encode()
                else:
                    body = b"image"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with patch.object(self.server, "RequestHandlerClass", PersistentHandler):
            for value in (None, "unknown", [], 1):
                with self.subTest(invalid=value):
                    status, _, error = self.run_config(media_connection=value)
                    self.assertEqual(status, 2)
                    self.assertIn("media_connection", error)
            self.assertEqual(requests, [])

            for mode in ("default", "reuse", "fresh", "close"):
                with self.subTest(mode=mode):
                    requests.clear()
                    setting = {} if mode == "default" else {"media_connection": mode}
                    status, output, error = self.run_config(limit=2, output_root=mode, **setting)
                    self.assertEqual(status, 0, error)
                    self.assertIn("Finished: downloaded=2 skipped=0 failed=0", output)
                    api = [(address, header) for path, address, header in requests if path == "/index.php"]
                    media = [(address, header) for path, address, header in requests if path != "/index.php"]
                    self.assertEqual(len(api), 2)
                    self.assertEqual(api[0], api[1])
                    self.assertIsNone(api[0][1])
                    self.assertEqual(len(media), 2)
                    self.assertEqual(len({address for address, _ in media}), 2 if mode in ("fresh", "close") else 1)
                    self.assertEqual({header for _, header in media}, {"close"} if mode == "close" else {None})

    def test_stale_keep_alive_uses_normal_retry_budget(self):
        class ClosingHandler(Handler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"image")
                self.close_connection = True

        part = self.root / "image.part"
        url = f"{self.url}/image"
        with patch.object(self.server, "RequestHandlerClass", ClosingHandler):
            for retries in (0, 1):
                client = GelbooruClient(base_url=self.url, credentials={}, delay=0, retries=retries)
                self.addCleanup(client.close)
                client.download_media(url, part)
                stages = []

                def fetch():
                    return client.download_media(
                        url, part, on_stage=lambda stage, attempt: stages.append((stage, attempt)),
                    )

                if retries:
                    self.assertEqual(fetch(), (5, sha256(b"image").hexdigest()))
                    self.assertIn(("backoff", 2), stages)
                    self.assertIn(("connecting", 2), stages)
                else:
                    with self.assertRaisesRegex(DownloadError, "failed or returned an incomplete"):
                        fetch()
                    self.assertTrue(all(attempt == 1 for _, attempt in stages))
                self.assertNotIn(("connecting", 1), stages)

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
            status, output, error = self.run_config(
                parallel_downloads=2, limit=3, retries=1, media_connection="close",
            )
        self.assertEqual(status, 0, error)
        self.assertIn("downloaded=3 skipped=0 failed=0", output)
        self.assertTrue(cooldown_set.is_set())
        self.assertGreaterEqual(third_started, deadline)


if __name__ == "__main__":
    unittest.main()
