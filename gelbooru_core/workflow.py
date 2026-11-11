"""Coordinate page processing, deduplication, and download limits."""

from collections.abc import Callable
from itertools import count
from typing import Literal

from .client import DownloadError, GelbooruClient, Post, RateLimited
from .storage import DownloadStore


ProgressPhase = Literal["start", "post", "page", "empty"]
ProgressReporter = Callable[[dict[str, int], int | None, ProgressPhase], None]


def _process_post(
    client: GelbooruClient, store: DownloadStore, post: Post,
) -> Literal["downloaded", "skipped", "failed"]:
    post_id = post.id
    if post_id is None:
        store.record_failure(None, "post has no valid ID")
        return "failed"
    if store.is_completed(post_id):
        return "skipped"

    try:
        store.save(
            post_id,
            post.extension,
            {**post.metadata, "file_url": post.file_url},
            lambda part_path: client.download_media(post.file_url, part_path),
        )
    except RateLimited:
        raise
    except DownloadError as error:
        store.record_failure(post_id, str(error))
        return "failed"
    return "downloaded"


def run(
    client: GelbooruClient,
    store: DownloadStore,
    *,
    tags: list[str],
    limit: int | None,
    on_progress: ProgressReporter,
) -> dict[str, int]:
    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    seen_posts: set[int] = set()
    seen_pages: set[bytes] = set()
    total = None

    def report(phase: ProgressPhase) -> None:
        on_progress(counts.copy(), total, phase)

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

        for post in page.posts:
            if post.id is not None:
                if post.id in seen_posts:
                    continue
                seen_posts.add(post.id)

            counts[_process_post(client, store, post)] += 1
            report("post")
            if limit is not None and counts["downloaded"] >= limit:
                report("page")
                return counts
        report("page")
