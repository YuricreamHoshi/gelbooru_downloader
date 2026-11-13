"""Gelbooru post queries and original media transfers."""

from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
from http.client import HTTPException, HTTPResponse
import json
import math
from pathlib import Path
import re
from threading import Condition, local
import time
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, parse_qsl, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import config
from ._validation import http_url, unsigned_int


PAGE_SIZE = 100
_METADATA_FIELDS = ("tags", "rating", "score", "source", "width", "height")


class DownloadError(RuntimeError):
    pass


class RateLimited(DownloadError):
    pass


class PostNotFound(DownloadError):
    pass


class IncompleteTransfer(DownloadError):
    pass


@dataclass(frozen=True)
class Post:
    id: int | None
    file_url: str | None
    extension: str
    metadata: dict[str, object]


@dataclass(frozen=True)
class Page:
    posts: list[Post]
    total: int | None
    fingerprint: bytes


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        if value.isascii() and value.isdecimal():
            seconds = float(value)
        else:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


class GelbooruClient:
    def __init__(self, *, base_url: str, credentials: dict[str, str], delay: float, retries: int):
        self._base_url = base_url
        self._credentials = credentials.copy() if base_url == config.OFFICIAL_BASE_URL else {}
        self._delay = delay
        self._retries = retries
        self._next_request = 0.0
        self._request_gate = Condition()
        self._stop_error: tuple[type[Exception], tuple] | None = None
        self._thread = local()

    def stop(self, error: Exception | None = None) -> None:
        with self._request_gate:
            if self._stop_error is None:
                error = error if error is not None else CancelledError()
                self._stop_error = (type(error), error.args)
            self._request_gate.notify_all()

    def _raise_if_stopped(self) -> None:
        if self._stop_error is not None:
            error_type, args = self._stop_error
            raise error_type(*args) from None

    def check_running(self) -> None:
        with self._request_gate:
            self._raise_if_stopped()

    def _wait_for_request(self, retry_at: float) -> None:
        with self._request_gate:
            while True:
                self._raise_if_stopped()
                now = time.monotonic()
                wait = max(self._next_request, retry_at) - now
                if wait <= 0:
                    self._next_request = now + self._delay
                    return
                self._request_gate.wait(timeout=min(wait, 60))

    def _defer_requests(self, retry_at: float) -> None:
        with self._request_gate:
            self._next_request = max(self._next_request, retry_at)

    def fetch_page(self, tags: list[str], pid: int) -> Page:
        url = self._post_url(tags=" ".join(tags), limit=PAGE_SIZE, pid=pid)
        raw_posts, total = self._fetch(url, lambda response: _read_page(response, pid), api=True)
        posts = [_normalize_post(raw) for raw in raw_posts]
        identity = [post.id or raw for post, raw in zip(posts, raw_posts)]
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).digest()
        return Page(posts, total, fingerprint)

    def fetch_post(self, post_id: int) -> Post:
        url = self._post_url(id=post_id)
        raw_posts, _ = self._fetch(
            url, lambda response: _read_page(response, 0), api=True, missing_post_id=post_id,
        )
        if not raw_posts:
            raise PostNotFound(f"post {post_id} was not found")
        if len(raw_posts) == 1:
            post = _normalize_post(raw_posts[0])
            if post.id == post_id:
                return post
        raise PostNotFound(f"API returned an unexpected result for post {post_id}")

    def _post_url(self, **filters: str | int) -> str:
        params = {
            "page": "dapi", "s": "post", "q": "index", "json": 1,
            **filters, **self._credentials,
        }
        return f"{self._base_url}/index.php?{urlencode(params)}"

    def download_media(
        self,
        url: str | None,
        part_path: Path,
        *,
        on_start: Callable[[int | None], None] | None = None,
        on_bytes: Callable[[int], None] | None = None,
    ) -> tuple[int, str]:
        try:
            target = _media_url(url)
        except ValueError:
            raise DownloadError("post has no valid original file URL") from None

        host = target.hostname or ""
        referer = None
        if (
            self._base_url == config.OFFICIAL_BASE_URL
            and target.scheme == "https"
            and target.port in (None, 443)
            and (host == "gelbooru.com" or host.endswith(".gelbooru.com"))
        ):
            # The official CDN sends bare media requests to the post page.
            referer = f"{config.OFFICIAL_BASE_URL}/"
        try:
            return self._fetch(
                url,
                lambda response: _stream_media(
                    response, part_path, self.check_running, on_start, on_bytes,
                ),
                referer=referer,
            )
        except OSError as error:
            self.stop(error)
            raise

    def _fetch(self, url, read, *, api=False, referer: str | None = None, missing_post_id: int | None = None):
        label = "API request" if api else "media download"
        headers = {"User-Agent": "gelbooru_downloader/1.0"}
        if referer is not None:
            headers["Referer"] = referer
        request = Request(url, headers=headers)
        if not hasattr(self._thread, "opener"):
            self._thread.opener = build_opener(_NoRedirect())
        retry_at = 0.0
        for attempt in range(self._retries + 1):
            self._wait_for_request(retry_at)
            wait = None
            rate_limited = False
            try:
                with self._thread.opener.open(request, timeout=60) as response:
                    return read(response)
            except HTTPError as error:
                code = error.code
                wait = _retry_after(error.headers.get("Retry-After"))
                error.close()
                if api and code in (401, 403):
                    denied = DownloadError("API access denied. Check user_id and api_key in config.json.")
                    self.stop(denied)
                    raise denied from None
                if code == 404 and missing_post_id is not None:
                    raise PostNotFound(f"post {missing_post_id} was not found (HTTP 404)") from None
                if code != 429 and not 500 <= code <= 599:
                    raise DownloadError(f"{label} returned HTTP {code}") from None
                rate_limited = code == 429
                if rate_limited and attempt == self._retries:
                    error = RateLimited(f"{label} still rate limited (HTTP 429)")
                    self.stop(error)
                    raise error from None
                failure = f"{label} returned HTTP {code}"
            except (URLError, TimeoutError, ConnectionError, HTTPException, IncompleteTransfer):
                failure = f"{label} failed or returned an incomplete response"
            if attempt == self._retries:
                raise DownloadError(failure) from None
            backoff = wait if wait is not None else min(2 ** min(attempt, 6), 60)
            retry_at = time.monotonic() + backoff
            if rate_limited:
                self._defer_requests(retry_at)


def _read_page(response: HTTPResponse, pid: int) -> tuple[list[object], int | None]:
    try:
        payload = json.load(response)
    except (UnicodeError, ValueError, RecursionError):
        raise DownloadError("API returned invalid JSON") from None
    if payload == []:
        return [], None
    if not isinstance(payload, dict) or str(payload.get("success")).lower() == "false" or payload.get("error"):
        raise DownloadError("API returned an error or an invalid post page")

    attributes = payload.get("@attributes")
    total = unsigned_int(attributes.get("count")) if isinstance(attributes, dict) else None
    posts = payload.get("post")
    if isinstance(posts, dict):
        posts = [posts]
    if "post" not in payload and total is not None and pid * PAGE_SIZE >= total:
        posts = []
    if not isinstance(posts, list):
        raise DownloadError("API response is missing a valid post list")
    return posts, total


def _media_url(value: object) -> SplitResult:
    parsed = http_url(value)
    if any(key.lower() in {"api_key", "user_id"} for key, _ in parse_qsl(parsed.query)):
        raise ValueError("media URL contains a credential parameter")
    return parsed


def _normalize_post(raw: object) -> Post:
    if not isinstance(raw, dict) or not (post_id := unsigned_int(raw.get("id"))):
        return Post(None, None, ".bin", {})

    metadata = {key: raw.get(key) for key in _METADATA_FIELDS}
    url = raw.get("file_url")
    try:
        parsed = _media_url(url)
    except ValueError:
        return Post(post_id, None, ".bin", metadata)

    extension = Path(parsed.path).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", extension) or extension == ".json":
        extension = ".bin"
    return Post(post_id, url, extension, metadata)


def _stream_media(
    response: HTTPResponse, temporary: Path, check_running: Callable[[], None],
    on_start: Callable[[int | None], None] | None,
    on_bytes: Callable[[int], None] | None,
) -> tuple[int, str]:
    if response.status != 200 or response.headers.get_content_type() in {"text/html", "application/json"}:
        raise DownloadError("media endpoint did not return an original file")
    expected = unsigned_int(response.headers.get("Content-Length"))
    if on_start is not None:
        on_start(expected)
    size = 0
    digest = hashlib.sha256()
    with temporary.open("wb") as output:
        while True:
            check_running()
            chunk = response.read1(1024 * 1024)
            if not chunk:
                break
            if on_bytes is not None:
                on_bytes(len(chunk))
            output.write(chunk)
            size += len(chunk)
            digest.update(chunk)
    if not size or (expected is not None and size != expected):
        raise IncompleteTransfer("empty or incomplete media file")
    return size, digest.hexdigest()
