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

from .client import DownloadError, GelbooruClient, Post, PostNotFound, RangeRejected, RateLimited
from .config import DimensionFilter
from .ranges import ByteRange, PieceCancelled, RangeTransfer
from .storage import DownloadStore
from .transport import RequestStage


ProgressPhase = Literal["start", "post", "page", "empty", "tick", "idle"]
TaskKind = Literal["lookup", "primary", "tail"]
TaskResult = Post | tuple[int, str] | None


@dataclass
class TransferProgress:
    filename: str
    total_bytes: int | None
    started_at: float
    attempt: int = 1
    received_bytes: int = 0
    stage: RequestStage = "receiving"
    is_api: bool = False


ProgressReporter = Callable[
    [dict[str, int], int | None, ProgressPhase, int, tuple[TransferProgress, ...]], None,
]


@dataclass
class _FileDownload:
    post: Post
    part: Path
    transfer: RangeTransfer | None
    workers: int = 0
    result: tuple[int, str] | None = None
    error: DownloadError | None = None
    fallback: bool = False


def run(
    client: GelbooruClient,
    store: DownloadStore,
    *,
    tags: list[str],
    limit: int | None,
    parallel_downloads: int,
    on_progress: ProgressReporter,
    split_large_files: bool = False,
    ids: list[int] | None = None,
    dimensions: DimensionFilter = DimensionFilter(),
) -> dict[str, int]:
    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    seen_posts: set[int] = set()
    total = None
    received_bytes = 0
    active: dict[int, TransferProgress] = {}
    progress_lock = Lock()
    api_progress: TransferProgress | None = None

    def update_stage(
        post_id: int, filename: str, stage: RequestStage, attempt: int, *, is_api: bool = False,
    ) -> None:
        with progress_lock:
            previous = active.get(post_id)
            if previous is None or previous.attempt != attempt:
                active[post_id] = TransferProgress(
                    filename, None, monotonic(), attempt, stage=stage, is_api=is_api,
                )
            else:
                previous.stage = stage

    def start_transfer(post_id: int, total_bytes: int | None) -> None:
        with progress_lock:
            transfer = active[post_id]
            transfer.total_bytes = total_bytes
            transfer.started_at = monotonic()

    def update_range_stage(post_id: int, filename: str, stage: RequestStage, _attempt: int) -> None:
        with progress_lock:
            if post_id not in active:
                active[post_id] = TransferProgress(filename, None, monotonic(), stage=stage)
            else:
                active[post_id].stage = stage

    def start_range_transfer(post_id: int, total_bytes: int | None) -> None:
        with progress_lock:
            transfer = active[post_id]
            if transfer.received_bytes:
                transfer.attempt += 1
                transfer.received_bytes = 0
            transfer.total_bytes = total_bytes
            transfer.started_at = monotonic()

    def record_bytes(post_id: int, size: int) -> None:
        nonlocal received_bytes
        with progress_lock:
            received_bytes += size
            active[post_id].received_bytes += size

    def report(phase: ProgressPhase) -> None:
        with progress_lock:
            byte_count = received_bytes
            transfers = tuple(replace(transfer) for transfer in active.values())
        if api_progress is not None:
            transfers = (api_progress, *transfers)
        on_progress(counts.copy(), total, phase, byte_count, transfers)

    def update_api_stage(pid: int, stage: RequestStage, attempt: int) -> None:
        nonlocal api_progress
        api_progress = TransferProgress(
            f"API page {pid + 1}", None, monotonic(), attempt, stage=stage, is_api=True,
        )
        report("tick")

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
                if (
                    dimensions.matches(post.metadata)
                    and not store.is_deleted(post_id)
                    and not store.is_completed(post_id)
                ):
                    yield post_id, post
                    continue
                counts["skipped"] += 1
            report("post")

    def id_candidates(post_ids: list[int]) -> Iterator[tuple[int, None]]:
        for post_id in post_ids:
            if store.is_deleted(post_id) or store.is_completed(post_id):
                counts["skipped"] += 1
                report("post")
            else:
                yield post_id, None

    def lookup(post_id: int) -> Post:
        try:
            return client.fetch_post(
                post_id, on_stage=partial(update_stage, post_id, f"API ID {post_id}", is_api=True),
            )
        except PostNotFound:
            raise
        except DownloadError as error:
            client.stop(error)
            raise

    executor = ThreadPoolExecutor(max_workers=parallel_downloads)
    pending: dict[Future[TaskResult], tuple[int, TaskKind]] = {}
    completed: Queue[Future[TaskResult]] = Queue()
    files: dict[int, _FileDownload] = {}
    looking_up: set[int] = set()
    parts: set[Path] = set()
    allow_split = split_large_files and parallel_downloads > 1

    def track(future: Future[TaskResult], post_id: int, kind: TaskKind) -> None:
        pending[future] = post_id, kind
        future.add_done_callback(completed.put)

    def submit(post_id: int, proposal: ByteRange | None = None) -> None:
        job = files[post_id]
        on_bytes = partial(record_bytes, post_id)
        filename = f"{post_id}{job.post.extension}"
        if proposal is not None:
            assert job.transfer is not None
            future = executor.submit(
                job.transfer.download_tail, client, job.post.file_url, proposal, on_bytes=on_bytes,
            )
        elif job.transfer is not None:
            future = executor.submit(
                job.transfer.download_primary, client, job.post.file_url,
                on_start=partial(start_range_transfer, post_id),
                on_bytes=on_bytes, on_stage=partial(update_range_stage, post_id, filename),
            )
        else:
            future = executor.submit(
                client.download_media, job.post.file_url, job.part,
                on_start=partial(start_transfer, post_id),
                on_bytes=on_bytes, on_stage=partial(update_stage, post_id, filename),
            )
        job.workers += 1
        track(future, post_id, "tail" if proposal is not None else "primary")

    def submit_file(post_id: int, post: Post) -> None:
        part = store.prepare(post_id, post.extension)
        parts.add(part)
        transfer = RangeTransfer(part) if allow_split else None
        if transfer is not None:
            parts.add(transfer.tail)
        files[post_id] = _FileDownload(post, part, transfer)
        submit(post_id)

    def clear_progress(post_id: int) -> None:
        with progress_lock:
            finished = active.pop(post_id, None)
        if finished is not None:
            report("tick")

    def discard(path: Path) -> None:
        path.unlink(missing_ok=True)
        parts.remove(path)

    pages = client.iter_pages(tags, on_stage=update_api_stage)
    try:
        for pid in count():
            posts: Iterator[tuple[int, Post | None]]
            if ids:
                total = len(ids)
                posts = id_candidates(ids)
            else:
                page = next(pages)
                api_progress = None
                if pid == 0:
                    total = page.total
                if not page.posts:
                    report("empty")
                    return counts
                posts = candidates(page.posts)

            report("start")
            while True:
                client.check_running()
                # Each post reserves one success through lookup and media transfer.
                while len(pending) < parallel_downloads and (
                    limit is None or counts["downloaded"] + len(files) + len(looking_up) < limit
                ):
                    candidate = next(posts, None)
                    if candidate is None:
                        break
                    client.check_running()
                    post_id, post = candidate
                    if post is None:
                        looking_up.add(post_id)
                        track(executor.submit(lookup, post_id), post_id, "lookup")
                    else:
                        submit_file(post_id, post)

                if allow_split and len(pending) < parallel_downloads:
                    eligible = sorted(
                        ((job.transfer.remaining(), post_id, job.transfer)
                         for post_id, job in files.items() if job.transfer is not None),
                        key=lambda entry: entry[0], reverse=True,
                    )
                    for _, post_id, transfer in eligible:
                        if len(pending) >= parallel_downloads:
                            break
                        proposal = transfer.reserve_tail()
                        if proposal is not None:
                            submit(post_id, proposal)

                if not pending:
                    break
                try:
                    # A timed wait lets Ctrl+C interrupt the main thread on Windows.
                    future = completed.get(timeout=0.2)
                except Empty:
                    report("tick")
                    continue
                client.check_running()
                post_id, kind = pending.pop(future)
                if kind == "lookup":
                    looking_up.remove(post_id)
                    clear_progress(post_id)
                    try:
                        post = future.result()
                    except PostNotFound as error:
                        store.record_failure(post_id, str(error))
                        counts["failed"] += 1
                        report("post")
                    else:
                        assert isinstance(post, Post)
                        submit_file(post_id, post)
                    continue

                is_tail = kind == "tail"
                job = files[post_id]
                job.workers -= 1
                try:
                    result = future.result()
                except RateLimited:
                    raise
                except PieceCancelled:
                    pass
                except DownloadError as error:
                    transfer = job.transfer
                    # A failed proposal leaves the original response in control of the file.
                    if not (is_tail and transfer is not None and not transfer.split):
                        if job.error is None and not job.fallback:
                            if isinstance(error, RangeRejected) and transfer is not None and transfer.split:
                                job.fallback = True
                            else:
                                job.error = error
                            if transfer is not None:
                                transfer.cancel()
                else:
                    if not is_tail:
                        assert not isinstance(result, Post)
                        job.result = result
                if job.workers:
                    continue

                clear_progress(post_id)
                if job.fallback:
                    assert job.transfer is not None
                    discard(job.transfer.tail)
                    job.part.unlink(missing_ok=True)
                    job.transfer = None
                    job.fallback = False
                    job.result = None
                    submit(post_id)
                    continue
                if job.error is None and job.transfer is not None and job.transfer.split:
                    try:
                        job.result = job.transfer.assemble(client)
                    except DownloadError as error:
                        job.error = error
                if job.transfer is not None:
                    discard(job.transfer.tail)
                if job.error is not None or job.result is None:
                    discard(job.part)
                    reason = str(job.error) if job.error is not None else "media transfer did not finish"
                    store.record_failure(post_id, reason)
                    counts["failed"] += 1
                else:
                    size, digest = job.result
                    post = job.post
                    store.commit(
                        post_id, post.extension, {**post.metadata, "file_url": post.file_url},
                        job.part, size, digest,
                    )
                    counts["downloaded"] += 1
                    parts.remove(job.part)
                del files[post_id]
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
        client.close()
        for part in parts:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                # Preserve the error that stopped the run.
                pass
