"""Split an in-flight media response only after a conditional tail request succeeds."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from email.utils import parsedate_to_datetime
import hashlib
from http.client import HTTPResponse
from pathlib import Path
import re
from threading import Lock
from time import monotonic

from ._validation import unsigned_int
from .client import (
    DownloadError, GelbooruClient, IncompleteTransfer, RangeRejected,
    _stream_media, media_length, read_media_chunk,
)
from .transport import StageReporter


_READ_SIZE = 1024 * 1024
_MIN_FILE = 4 * _READ_SIZE
_MIN_REMAINING = 2 * _READ_SIZE
_OBSERVATION_S = 2
_MIN_REMAINING_S = 8
_BUCKETS_PER_SECOND = 5
_WINDOW_BUCKETS = 25


class PieceCancelled(Exception):
    """The file no longer needs this worker."""


@dataclass(frozen=True)
class _Representation:
    size: int
    validator: str
    value: str

    @classmethod
    def from_response(cls, response: HTTPResponse, size: int | None):
        if (
            size is None or size < _MIN_FILE or not _identity(response)
            or response.headers.get("Transfer-Encoding") is not None
            or len(response.headers.get_all("Content-Length", [])) != 1
        ):
            return None
        tags = response.headers.get_all("ETag")
        if tags is not None:
            if len(tags) == 1 and re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', tags[0]):
                return cls(size, "ETag", tags[0])
            return None
        modified = response.headers.get_all("Last-Modified")
        dates = response.headers.get_all("Date")
        if not modified or len(modified) != 1 or not dates or len(dates) != 1:
            return None
        try:
            sent_at = parsedate_to_datetime(dates[0])
            modified_at = parsedate_to_datetime(modified[0])
        except (TypeError, ValueError, OverflowError):
            return None
        if (
            sent_at.utcoffset() == modified_at.utcoffset() == timedelta(0)
            and sent_at - modified_at >= timedelta(seconds=60)
        ):
            return cls(size, "Last-Modified", modified[0])
        return None


@dataclass(frozen=True)
class ByteRange:
    start: int
    stop: int
    source: _Representation

    def headers(self) -> dict[str, str]:
        return {
            "Accept-Encoding": "identity",
            "Range": f"bytes={self.start}-{self.stop - 1}",
            "If-Range": self.source.value,
        }

    def validate(self, response: HTTPResponse) -> None:
        headers = response.headers
        lengths = headers.get_all("Content-Length", [])
        if (
            response.status != 206
            or not _identity(response)
            or headers.get("Transfer-Encoding") is not None
            or headers.get_content_type() in {"text/html", "application/json", "multipart/byteranges"}
            or headers.get_all("Content-Range") != [f"bytes {self.start}-{self.stop - 1}/{self.source.size}"]
            or headers.get_all(self.source.validator) != [self.source.value]
            or len(lengths) != 1
            or unsigned_int(lengths[0]) != self.stop - self.start
        ):
            raise RangeRejected("media byte range or validator did not match")


def _identity(response: HTTPResponse) -> bool:
    encodings = response.headers.get_all("Content-Encoding", ["identity"])
    return len(encodings) == 1 and encodings[0].strip().lower() == "identity"


class RangeTransfer:
    """Keep the original response running until a worker has secured the tail."""

    def __init__(self, part: Path):
        self.part = part
        self.tail = part.with_suffix(".tail.part")
        self._lock = Lock()
        self._source: _Representation | None = None
        self._proposal: ByteRange | None = None
        self._tail_reserved = False
        self._primary_finished = False
        self._cancelled = False
        self._written = 0
        self._split: int | None = None
        self._response_at: float | None = None
        self._buckets: dict[int, int] = {}
        self._diagnostics: list[dict] | None = None
        self._last_eligibility: str | None = None

    @property
    def split(self) -> bool:
        with self._lock:
            return self._split is not None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True

    def _remaining(self) -> int:
        if self._source is None or self._tail_reserved or self._primary_finished or self._cancelled:
            return 0
        return self._source.size - self._written

    def remaining(self) -> int:
        with self._lock:
            return self._remaining()

    def _window(self, now: float) -> tuple[int, float, int]:
        assert self._response_at is not None
        elapsed = now - self._response_at
        current = int(elapsed * _BUCKETS_PER_SECOND)
        first = max(0, current - _WINDOW_BUCKETS + 1)
        for index in tuple(self._buckets):
            if index < first:
                del self._buckets[index]
        return current, elapsed - first / _BUCKETS_PER_SECOND, sum(self._buckets.values())

    def _record(self, event: str, now: float, **fields) -> None:
        if self._diagnostics is not None:
            self._diagnostics.append({"event": event, "at": now, **fields})

    def _ineligible(self, now: float, proposal: ByteRange | None = None) -> str | None:
        if self._cancelled:
            reason = "cancelled"
        elif proposal is not None and self._proposal is not proposal:
            reason = "source_changed"
        elif self._primary_finished or (proposal is not None and self._written > proposal.start):
            reason = "primary_passed_or_finished"
        elif self._source is None or self._response_at is None:
            reason = "representation_ineligible"
        else:
            _, window_s, window_bytes = self._window(now)
            observed_s = now - self._response_at
            remaining = self._source.size - self._written
            estimate = remaining * window_s / window_bytes if window_bytes else None
            if remaining < _MIN_REMAINING:
                reason = "remaining_too_small"
            elif observed_s < _OBSERVATION_S:
                reason = "observing"
            elif estimate is not None and estimate < _MIN_REMAINING_S:
                reason = "finishing_soon"
            else:
                reason = None
            self._record_eligibility(
                reason, now, observed_s=observed_s, window_s=window_s, window_bytes=window_bytes,
                remaining=remaining, estimate_s=estimate, estimate_state="finite" if window_bytes else "zero_rate",
            )
            return reason
        self._record_eligibility(reason, now)
        return reason

    def _record_eligibility(self, reason: str | None, now: float, **fields) -> None:
        status = reason or "eligible"
        if status != self._last_eligibility:
            self._last_eligibility = status
            self._record("eligibility", now, reason=reason, **fields)

    def reserve_tail(self) -> ByteRange | None:
        with self._lock:
            if self._tail_reserved:
                return None
            now = monotonic()
            if self._ineligible(now) is not None:
                return None
            assert self._source is not None
            remaining = self._source.size - self._written
            self._tail_reserved = True
            self._proposal = ByteRange(self._written + remaining // 2, self._source.size, self._source)
            self._record("proposed", now, start=self._proposal.start, stop=self._proposal.stop)
            return self._proposal

    def _check(self) -> None:
        with self._lock:
            if self._cancelled:
                raise PieceCancelled()

    def _check_proposal(self, proposal: ByteRange) -> None:
        now = monotonic()
        reason = "cancelled" if self._cancelled else None
        if self._split is None:
            reason = self._ineligible(now, proposal)
        if reason is not None:
            self._record("abandoned", now, reason=reason)
            raise PieceCancelled()

    def _reset_observation(self) -> None:
        self._source = self._proposal = None
        self._response_at = None
        self._buckets.clear()
        self._last_eligibility = None

    def download_primary(
        self, client: GelbooruClient, url: str | None, *,
        on_start: Callable[[int | None], None], on_bytes: Callable[[int], None], on_stage: StageReporter,
    ) -> tuple[int, str]:
        requested: ByteRange | None = None
        digest = hashlib.sha256()

        def headers():
            nonlocal requested, digest
            with self._lock:
                if self._cancelled:
                    raise PieceCancelled()
                if self._split is not None and self._source is not None:
                    requested = ByteRange(self._written, self._split, self._source)
                    return requested.headers()
                # A fresh 200 attempt supersedes any provisional range from the old response.
                requested = None
                self._reset_observation()
                self._written = 0
                digest = hashlib.sha256()
                return {"Accept-Encoding": "identity"}

        def receive_body(response, report):
            if requested is None:
                total = media_length(response)
                arrived_at = monotonic()
                source = _Representation.from_response(response, total)
                if source is None:
                    return _stream_media(response, self.part, client.check_running, on_start, on_bytes, report)
                on_start(total)
                with self._lock:
                    self._source = source
                    self._response_at = arrived_at
            else:
                requested.validate(response)
                total = requested.stop
            report("receiving")
            with self.part.open("wb" if requested is None else "ab") as output:
                while True:
                    client.check_running()
                    self._check()
                    with self._lock:
                        stop = self._split if self._split is not None else total
                        remaining = None if stop is None else stop - self._written
                    if remaining == 0:
                        break
                    chunk = read_media_chunk(response, _READ_SIZE if remaining is None else min(_READ_SIZE, remaining))
                    if not chunk:
                        break
                    with self._lock:
                        if self._split is not None:
                            chunk = chunk[:self._split - self._written]
                        output.write(chunk)
                        self._written += len(chunk)
                        if chunk and self._split is None:
                            index, _, _ = self._window(monotonic())
                            self._buckets[index] = self._buckets.get(index, 0) + len(chunk)
                    digest.update(chunk)
                    if chunk:
                        on_bytes(len(chunk))
            with self._lock:
                stop = self._split if self._split is not None else total
                size = self._written
            if not size or (stop is not None and size != stop):
                raise IncompleteTransfer("incomplete media prefix")
            return size, digest.hexdigest()

        def receive(response, report):
            try:
                return receive_body(response, report)
            except BaseException:
                with self._lock:
                    if self._split is None:
                        self._reset_observation()
                raise

        try:
            return client.fetch_media(
                url, receive, on_stage=on_stage, request_headers=headers, check_transfer=self._check,
            )
        finally:
            with self._lock:
                self._primary_finished = True

    def download_tail(
        self, client: GelbooruClient, url: str | None, proposal: ByteRange, *,
        on_bytes: Callable[[int], None],
    ) -> None:
        written = 0
        requested = proposal

        def check():
            with self._lock:
                self._check_proposal(proposal)

        def headers():
            nonlocal requested
            check()
            requested = ByteRange(proposal.start + written, proposal.stop, proposal.source)
            return requested.headers()

        def receive(response, report):
            nonlocal written
            requested.validate(response)
            with self._lock:
                self._check_proposal(proposal)
                if self._split is None:
                    self._split = proposal.start
                    self._record("confirmed", monotonic(), start=proposal.start)
            report("receiving")
            length = proposal.stop - proposal.start
            with self.tail.open("ab" if written else "wb") as output:
                while written < length:
                    client.check_running()
                    check()
                    chunk = read_media_chunk(response, min(_READ_SIZE, length - written))
                    if not chunk:
                        raise IncompleteTransfer("incomplete media tail")
                    output.write(chunk)
                    written += len(chunk)
                    on_bytes(len(chunk))

        client.fetch_media(url, receive, request_headers=headers, check_transfer=check)
        with self._lock:
            self._record("tail_completed", monotonic(), bytes=written)

    def assemble(self, client: GelbooruClient) -> tuple[int, str]:
        with self._lock:
            split = self._split
            total = self._source.size if self._source is not None else None
        if split is None or total is None or (
            self.part.stat().st_size != split or self.tail.stat().st_size != total - split
        ):
            raise DownloadError("media parts did not match the expected length")
        digest = hashlib.sha256()
        with self.part.open("r+b") as prefix, self.tail.open("rb") as tail:
            for chunk in iter(lambda: prefix.read(_READ_SIZE), b""):
                client.check_running()
                digest.update(chunk)
            prefix.seek(split)
            for chunk in iter(lambda: tail.read(_READ_SIZE), b""):
                client.check_running()
                prefix.write(chunk)
                digest.update(chunk)
            if prefix.tell() != total:
                raise DownloadError("assembled media did not match the expected length")
        return total, digest.hexdigest()
