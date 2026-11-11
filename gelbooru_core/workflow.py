"""Coordinate page processing, deduplication, and download limits."""

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from itertools import count
from pathlib import Path
from queue import Empty, Queue
from typing import Literal

from .client import DownloadError, GelbooruClient, Post, RateLimited
from .storage import DownloadStore


ProgressPhase = Literal["start", "post", "page", "empty"]
ProgressReporter = Callable[[dict[str, int], int | None, ProgressPhase], None]


def run(
    client: GelbooruClient,
    store: DownloadStore,
    *,
    tags: list[str],
    limit: int | None,
    parallel_downloads: int,
    on_progress: ProgressReporter,
) -> dict[str, int]:
    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    seen_posts: set[int] = set()
    seen_pages: set[bytes] = set()
    total = None

    def report(phase: ProgressPhase) -> None:
        on_progress(counts.copy(), total, phase)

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

    executor = ThreadPoolExecutor(max_workers=parallel_downloads)
    pending: dict[Future[tuple[int, str]], tuple[int, Post, Path]] = {}
    completed: Queue[Future[tuple[int, str]]] = Queue()
    parts: set[Path] = set()
    try:
        for pid in count():
            page = client.fetch_page(tags, pid)
            if pid == 0:
                total = page.total
                if page.posts:
                    report("start")
            if not page.posts:
                report("empty")
                return counts

            if page.fingerprint in seen_pages:
                raise DownloadError("API returned a repeated page")
            seen_pages.add(page.fingerprint)

            posts = candidates(page.posts)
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
                    part = store.prepare(post_id, post.extension)
                    parts.add(part)
                    future = executor.submit(client.download_media, post.file_url, part)
                    pending[future] = post_id, post, part
                    future.add_done_callback(completed.put)

                if not pending:
                    break
                try:
                    # A timed wait lets Ctrl+C interrupt the main thread on Windows.
                    future = completed.get(timeout=0.2)
                except Empty:
                    continue
                client.check_running()
                post_id, post, part = pending.pop(future)
                try:
                    size, digest = future.result()
                except RateLimited:
                    raise
                except DownloadError as error:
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
            if limit is not None and counts["downloaded"] >= limit:
                return counts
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
