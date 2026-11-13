"""Coordinate page processing, deduplication, and download limits."""

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import partial
from itertools import count
from pathlib import Path
from queue import Empty, Queue
from threading import Lock
from time import monotonic
from typing import Literal

from .client import DownloadError, GelbooruClient, Post, PostNotFound
from .storage import DownloadStore


ProgressPhase = Literal["start", "post", "page", "empty", "tick", "idle"]


@dataclass
class TransferProgress:
    filename: str
    total_bytes: int | None
    started_at: float
    attempt: int = 1
    received_bytes: int = 0


ProgressReporter = Callable[
    [dict[str, int], int | None, ProgressPhase, int, tuple[TransferProgress, ...]], None,
]


def run(
    client: GelbooruClient,
    store: DownloadStore,
    *,
    tags: list[str],
    limit: int | None,
    parallel_downloads: int,
    on_progress: ProgressReporter,
    ids: list[int] | None = None,
) -> dict[str, int]:
    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    seen_posts: set[int] = set()
    seen_pages: set[bytes] = set()
    total = None
    received_bytes = 0
    active: dict[int, TransferProgress] = {}
    progress_lock = Lock()

    def start_transfer(post_id: int, filename: str, total_bytes: int | None) -> None:
        with progress_lock:
            previous = active.get(post_id)
            attempt = 1 if previous is None else previous.attempt + 1
            active[post_id] = TransferProgress(filename, total_bytes, monotonic(), attempt)

    def record_bytes(post_id: int, size: int) -> None:
        nonlocal received_bytes
        with progress_lock:
            received_bytes += size
            active[post_id].received_bytes += size

    def report(phase: ProgressPhase) -> None:
        with progress_lock:
            byte_count = received_bytes
            transfers = tuple(replace(transfer) for transfer in active.values())
        on_progress(counts.copy(), total, phase, byte_count, transfers)

    def candidates(posts: list[Post]) -> Iterator[tuple[int, Post]]:
        for post in posts:
            post_id = post.id
            if post_id is None:
                store.record_failure(None, "post has no valid ID")
                counts["failed"] += 1
            elif post_id in seen_posts:
                continue
            else:
                seen_posts.add(post_id)
                if not store.is_completed(post_id):
                    yield post_id, post
                    continue
                counts["skipped"] += 1
            report("post")

    def id_candidates(post_ids: list[int]) -> Iterator[tuple[int, None]]:
        for post_id in post_ids:
            if store.is_completed(post_id):
                counts["skipped"] += 1
                report("post")
            else:
                yield post_id, None

    def download_candidate(post_id: int, post: Post | None, part: Path) -> tuple[Post, int, str]:
        if post is None:
            try:
                post = client.fetch_post(post_id)
            except PostNotFound:
                raise
            except DownloadError as error:
                client.stop(error)
                raise
        size, digest = client.download_media(
            post.file_url, part,
            on_start=partial(start_transfer, post_id, f"{post_id}{post.extension}"),
            on_bytes=partial(record_bytes, post_id),
        )
        return post, size, digest

    executor = ThreadPoolExecutor(max_workers=parallel_downloads)
    pending: dict[Future[tuple[Post, int, str]], tuple[int, Path]] = {}
    completed: Queue[Future[tuple[Post, int, str]]] = Queue()
    parts: set[Path] = set()
    try:
        for pid in count():
            posts: Iterator[tuple[int, Post | None]]
            if ids:
                total = len(ids)
                posts = id_candidates(ids)
            else:
                page = client.fetch_page(tags, pid)
                if pid == 0:
                    total = page.total
                if not page.posts:
                    report("empty")
                    return counts
                if page.fingerprint in seen_pages:
                    raise DownloadError("API returned a repeated page")
                seen_pages.add(page.fingerprint)
                posts = candidates(page.posts)

            report("start")
            while True:
                client.check_running()
                # Every outstanding transfer reserves one possible success.
                slots = parallel_downloads
                if limit is not None:
                    slots = min(slots, limit - counts["downloaded"])
                while len(pending) < slots:
                    candidate = next(posts, None)
                    if candidate is None:
                        break
                    client.check_running()
                    post_id, post = candidate
                    part = store.prepare(post_id, post.extension if post is not None else ".bin")
                    parts.add(part)
                    future = executor.submit(download_candidate, post_id, post, part)
                    pending[future] = post_id, part
                    future.add_done_callback(completed.put)

                if not pending:
                    break
                try:
                    # A timed wait lets Ctrl+C interrupt the main thread on Windows.
                    future = completed.get(timeout=0.2)
                except Empty:
                    report("tick")
                    continue
                client.check_running()
                post_id, part = pending.pop(future)
                with progress_lock:
                    finished = active.pop(post_id, None)
                if finished is not None:
                    report("tick")
                try:
                    post, size, digest = future.result()
                except DownloadError as error:
                    client.check_running()
                    part.unlink(missing_ok=True)
                    store.record_failure(post_id, str(error))
                    counts["failed"] += 1
                else:
                    store.commit(
                        post_id, post.extension, {**post.metadata, "file_url": post.file_url},
                        part, size, digest,
                    )
                    counts["downloaded"] += 1
                parts.remove(part)
                report("post")

            report("page")
            if ids or (limit is not None and counts["downloaded"] >= limit):
                return counts
            report("idle")
    except BaseException:
        client.stop()
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        for part in parts:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                # Preserve the error that stopped the run.
                pass
