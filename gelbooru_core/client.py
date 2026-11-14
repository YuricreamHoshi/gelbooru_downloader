"""Gelbooru post queries and original media transfers."""

from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import partial
import hashlib
from http.client import HTTPException, HTTPResponse
from itertools import count
import json
import math
from pathlib import Path
import re
from threading import Condition, local
import time
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, parse_qsl, urlencode
from urllib.request import HTTPRedirectHandler, build_opener

from . import config
from ._validation import http_url, unsigned_int
from .transport import (
    ConnectionPool, PooledHTTPHandler, PooledHTTPSHandler, PreparedProxyHandler,
    ProxyPolicy, RequestStage, StageReporter, TransportRequest,
)


PAGE_SIZE = 100
_METADATA_FIELDS = ("tags", "rating", "score", "source", "width", "height")


class DownloadError(RuntimeError):
    pass


class RateLimited(DownloadError):
    pass


class PostNotFound(DownloadError):
    pass


class PaginationLimitError(DownloadError):
    pass


class IncompleteTransfer(DownloadError):
    pass


class RangeRejected(DownloadError):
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


@dataclass(frozen=True)
class _RequestWaiter:
    sequence: int
    ready_at: float
    queued_at: float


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


def _cursor_direction(base_url: str, tags: list[str]) -> str | None:
    if base_url != config.OFFICIAL_BASE_URL:
        return None
    if any(tag.lstrip("-~").lower().startswith("id:") for tag in tags):
        return None
    sorts = [tag.lower() for tag in tags if tag.lstrip("-~").lower().startswith("sort:")]
    if not sorts:
        return "<"
    if len(sorts) == 1:
        return {"sort:id": "<", "sort:id:desc": "<", "sort:id:asc": ">"}.get(sorts[0])
    return None


class GelbooruClient:
    def __init__(
        self, *, base_url: str, credentials: dict[str, str], delay: float, retries: int,
        media_connection: config.MediaConnection = "reuse",
    ):
        self._base_url = base_url
        self._credentials = credentials.copy() if base_url == config.OFFICIAL_BASE_URL else {}
        self._delay = delay
        self._retries = retries
        self._media_connection = media_connection
        self._next_request = 0.0
        self._request_gate = Condition()
        self._waiters: dict[int, _RequestWaiter] = {}
        self._request_sequence = count()
        self._gate_observer: Callable[[_RequestWaiter, float, str], None] | None = None
        self._retry_observer: Callable[[str], None] | None = None
        self._stop_error: tuple[type[Exception], tuple] | None = None
        self._proxy = ProxyPolicy(Condition(), self.check_running)
        self._connections = ConnectionPool()
        self._thread = local()

    def close(self) -> None:
        """Close connections after all request threads have finished."""
        self._connections.close()

    def stop(self, error: Exception | None = None) -> None:
        with self._request_gate:
            if self._stop_error is None:
                error = error if error is not None else CancelledError()
                self._stop_error = (type(error), error.args)
            self._request_gate.notify_all()
        self._proxy.wake_waiters()

    def _raise_if_stopped(self) -> None:
        if self._stop_error is not None:
            error_type, args = self._stop_error
            raise error_type(*args) from None

    def check_running(self) -> None:
        with self._request_gate:
            self._raise_if_stopped()

    def _wait_for_request(self, retry_at: float, check_transfer: Callable[[], None] | None = None) -> None:
        reason = "interrupted"
        poll_cap = 0.2 if check_transfer is not None else 60
        waiter = None
        try:
            with self._request_gate:
                waiter = _RequestWaiter(next(self._request_sequence), retry_at, time.monotonic())
                try:
                    self._waiters[waiter.sequence] = waiter
                    self._request_gate.notify_all()
                    while True:
                        self._raise_if_stopped()
                        if check_transfer is not None:
                            check_transfer()
                        now = time.monotonic()
                        first = next((w for w in self._waiters.values() if w.ready_at <= now), None)
                        if first is waiter and now >= self._next_request:
                            self._next_request = now + self._delay
                            reason = "admitted"
                            left_at = now
                            return
                        deadline = min(
                            (w.ready_at for w in self._waiters.values() if w.ready_at > now),
                            default=now + poll_cap,
                        )
                        if self._next_request > now:
                            deadline = min(deadline, self._next_request)
                        self._request_gate.wait(timeout=min(poll_cap, deadline - now))
                except BaseException as error:
                    reason = "stopped" if self._stop_error is not None else type(error).__name__
                    raise
                finally:
                    if reason != "admitted":
                        left_at = time.monotonic()
                    self._waiters.pop(waiter.sequence, None)
                    self._request_gate.notify_all()
        finally:
            if waiter is not None and self._gate_observer is not None:
                self._gate_observer(waiter, left_at, reason)

    def _defer_requests(self, retry_at: float) -> None:
        with self._request_gate:
            self._next_request = max(self._next_request, retry_at)
            self._request_gate.notify_all()

    def fetch_page(self, tags: list[str], pid: int, *, on_stage: StageReporter | None = None) -> Page:
        url = self._post_url(tags=" ".join(tags), limit=PAGE_SIZE, pid=pid)
        raw_posts, total = self._fetch(
            url, lambda response, report: _read_page(response, pid, report), api=True, on_stage=on_stage,
        )
        posts = [_normalize_post(raw) for raw in raw_posts]
        identity = [post.id or raw for post, raw in zip(posts, raw_posts)]
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).digest()
        return Page(posts, total, fingerprint)

    def iter_pages(
        self, tags: list[str], *, on_stage: Callable[[int, RequestStage, int], None] | None = None,
    ) -> Iterator[Page]:
        """Keep ID-ordered official searches at offset zero; preserve other query semantics."""
        direction = _cursor_direction(self._base_url, tags)
        query = tags.copy()
        if direction is not None and not any(tag.lower().startswith("sort:") for tag in query):
            query.append("sort:id:desc")
        boundary = None
        seen_pages: set[bytes] = set()
        for logical_page in count():
            request_tags = query if boundary is None else [*query, f"id:{direction}{boundary}"]
            api_pid = logical_page if direction is None else 0
            try:
                page = self.fetch_page(
                    request_tags, api_pid,
                    on_stage=partial(on_stage, logical_page) if on_stage is not None else None,
                )
            except PaginationLimitError:
                strategy = "offset" if direction is None else "ID cursor"
                advice = (
                    "Narrow the query or use default/ID ordering without custom ID filters on Gelbooru."
                    if direction is None else "The server rejected an ID cursor query."
                )
                raise PaginationLimitError(
                    f"API rejected deep pagination (pid={api_pid}, strategy={strategy}). {advice}"
                ) from None
            if page.posts:
                if page.fingerprint in seen_pages:
                    raise DownloadError("API returned a repeated page")
                seen_pages.add(page.fingerprint)
                if direction is not None:
                    post_ids = [post.id for post in page.posts if post.id is not None]
                    ascending = direction == ">"
                    if not post_ids or any(
                        left >= right if ascending else left <= right
                        for left, right in zip(post_ids, post_ids[1:])
                    ):
                        raise DownloadError("API returned invalid ID order for cursor pagination")
                    if boundary is not None and any(
                        post_id <= boundary if ascending else post_id >= boundary for post_id in post_ids
                    ):
                        raise DownloadError("API did not advance the ID pagination boundary")
                    # Advance over the whole response, including completed and failed downloads.
                    boundary = post_ids[-1]
            yield page
            if not page.posts:
                return

    def fetch_post(self, post_id: int, *, on_stage: StageReporter | None = None) -> Post:
        raw_posts, _ = self._fetch(
            self._post_url(id=post_id), lambda response, report: _read_page(response, 0, report),
            api=True, on_stage=on_stage, missing_post_id=post_id,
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
        on_stage: StageReporter | None = None,
    ) -> tuple[int, str]:
        return self.fetch_media(
            url,
            lambda response, report: _stream_media(
                response, part_path, self.check_running, on_start, on_bytes, report,
            ),
            on_stage=on_stage,
        )

    def fetch_media(
        self, url: str | None, read, *, on_stage: StageReporter | None = None,
        request_headers: Callable[[], dict[str, str]] | None = None,
        check_transfer: Callable[[], None] | None = None,
    ):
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
                url, read, referer=referer, on_stage=on_stage,
                request_headers=request_headers, check_transfer=check_transfer,
            )
        except OSError as error:
            self.stop(error)
            raise

    def _fetch(
        self, url, read, *, api=False, referer: str | None = None, on_stage: StageReporter | None = None,
        request_headers: Callable[[], dict[str, str]] | None = None,
        check_transfer: Callable[[], None] | None = None,
        missing_post_id: int | None = None,
    ):
        label = "API request" if api else "media download"
        headers = {"User-Agent": "gelbooru_downloader/1.0"}
        if referer is not None:
            headers["Referer"] = referer
        keep_alive = api or self._media_connection == "reuse"
        if not api and self._media_connection == "close":
            headers["Connection"] = "close"
        if not hasattr(self._thread, "opener"):
            self._thread.opener = build_opener(
                PreparedProxyHandler(), _NoRedirect(),
                PooledHTTPHandler(self._connections), PooledHTTPSHandler(self._connections),
            )
        retry_at = 0.0
        for attempt in range(self._retries + 1):
            wait = None
            rate_limited = False
            try:
                request = TransportRequest(url, headers, on_stage, attempt + 1)
                while True:
                    if check_transfer is not None:
                        check_transfer()
                    request.report("proxy")
                    self._proxy.prepare(request)
                    request.report("backoff" if retry_at > time.monotonic() else "queued")
                    if check_transfer is None:
                        self._wait_for_request(retry_at)
                    else:
                        self._wait_for_request(retry_at, check_transfer)
                    if self._proxy.is_current(request):
                        break
                if request_headers is not None:
                    for name, value in request_headers().items():
                        request.add_header(name, value)
                reusable = False
                try:
                    if not keep_alive:
                        self._connections.discard()
                    with self._thread.opener.open(request, timeout=60) as response:
                        result = read(response, request.report)
                        self.check_running()
                        consumed = keep_alive and self._connections.body_consumed(response)
                    reusable = consumed
                    return result
                finally:
                    if not reusable:
                        self._connections.discard()
            except HTTPError as error:
                code = error.code
                wait = _retry_after(error.headers.get("Retry-After"))
                error.close()
                if code == 416 and request.has_header("Range"):
                    raise RangeRejected("media byte range rejected (HTTP 416)") from None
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
                retry_reason = f"http_{code}"
            except (URLError, TimeoutError, ConnectionError, HTTPException, IncompleteTransfer) as error:
                failure = f"{label} failed or returned an incomplete response"
                retry_reason = type(error).__name__
            if attempt == self._retries:
                raise DownloadError(failure) from None
            backoff = wait if wait is not None else min(2 ** min(attempt, 6), 60)
            retry_at = time.monotonic() + backoff
            if rate_limited:
                self._defer_requests(retry_at)
            if self._retry_observer is not None:
                self._retry_observer(retry_reason)


def _read_page(
    response: HTTPResponse, pid: int, report: Callable[[RequestStage], None],
) -> tuple[list[object], int | None]:
    report("receiving")
    try:
        raw = response.read()
    except OSError as error:
        raise URLError(error) from None
    try:
        payload = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        if raw.lstrip().startswith(b"Too deep!"):
            raise PaginationLimitError(f"API rejected deep pagination (pid={pid})") from None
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
    report: Callable[[RequestStage], None],
) -> tuple[int, str]:
    expected = media_length(response)
    report("receiving")
    if on_start is not None:
        on_start(expected)
    size = 0
    digest = hashlib.sha256()
    with temporary.open("wb") as output:
        while True:
            check_running()
            chunk = read_media_chunk(response, 1024 * 1024)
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


def media_length(response: HTTPResponse) -> int | None:
    if response.status != 200 or response.headers.get_content_type() in {"text/html", "application/json"}:
        raise DownloadError("media endpoint did not return an original file")
    return unsigned_int(response.headers.get("Content-Length"))


def read_media_chunk(response: HTTPResponse, size: int) -> bytes:
    try:
        return response.read1(size)
    except OSError as error:
        raise URLError(error) from None
