"""Offline, resumable deletion and restoration in one download directory."""

from collections.abc import Callable
import hashlib
import json
from pathlib import Path
import re
import stat
from typing import Literal

from .config import _is_query_term
from .storage import StorageError, _read_manifest, _utc_now, _write_json


def _is_link(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _directory_exists(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise StorageError(f"not a regular directory: {path}")
    return True


def _file_exists(root: Path, path: Path) -> bool:
    # The caller supplies validated basenames; only these two parents are allowed.
    if path.parent not in (root, root / ".trash"):
        raise StorageError(f"path outside the download directory: {path}")
    if not _directory_exists(path.parent):
        return False
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if _is_link(info) or not stat.S_ISREG(info.st_mode) or not path.resolve().is_relative_to(root):
        raise StorageError(f"not a regular file inside the download directory: {path}")
    return True


def _digest_valid(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _validate_record(key: str, record: object) -> None:
    if (
        not re.fullmatch(r"[1-9][0-9]*", key)
        or not isinstance(record, dict)
        or not isinstance(record.get("file"), str)
        or not re.fullmatch(rf"{key}\.[a-z0-9]{{1,10}}", record["file"])
        or record["file"] == f"{key}.json"
        or record.get("metadata") != f"{key}.json"
        or type(record.get("size")) is not int
        or record["size"] <= 0
        or not _digest_valid(record.get("sha256"))
    ):
        raise StorageError("invalid post record or filename in manifest.json")


def _deletion(record: dict) -> dict | None:
    if "deletion" not in record:
        return None
    deletion = record["deletion"]
    if (
        not isinstance(deletion, dict)
        or deletion.get("state") not in ("moving", "trashed", "purging", "purged", "restoring")
        or not isinstance(deletion.get("tags"), list)
        or not all(map(_is_query_term, deletion["tags"]))
        or type(deletion.get("metadata_size")) is not int
        or deletion["metadata_size"] <= 0
        or not _digest_valid(deletion.get("metadata_sha256"))
    ):
        raise StorageError("invalid deletion record in manifest.json")
    return deletion


def _snapshot(root: Path, key: str, record: dict) -> dict:
    path = root / record["metadata"]
    if not _file_exists(root, path):
        raise StorageError(f"missing metadata: {path.name}")
    data = path.read_bytes()
    try:
        metadata = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise StorageError(f"invalid metadata JSON: {path.name}") from None
    if (
        not isinstance(metadata, dict)
        or type(metadata.get("id")) is not int
        or str(metadata["id"]) != key
        or not isinstance(metadata.get("tags"), str)
        or not all(map(_is_query_term, metadata["tags"].split()))
    ):
        raise StorageError(f"invalid metadata ID or tags: {path.name}")
    return {
        "state": "moving", "tags": sorted(set(metadata["tags"].split())),
        "started_at": _utc_now(), "metadata_size": len(data),
        "metadata_sha256": hashlib.sha256(data).hexdigest(),
    }


def _files(record: dict, deletion: dict) -> tuple[tuple[str, int, str], ...]:
    return (
        (record["file"], record["size"], record["sha256"]),
        (record["metadata"], deletion["metadata_size"], deletion["metadata_sha256"]),
    )


def _verify(path: Path, size: int, digest: str) -> None:
    if path.stat().st_size != size:
        raise StorageError(f"file size differs from the recorded value: {path}")
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != digest:
        raise StorageError(f"file SHA-256 differs from the recorded value: {path}")


def _move_candidates(
    root: Path, record: dict, deletion: dict, *, resume: bool, to_trash: bool = True,
) -> list[Path]:
    candidates = []
    source_dir, destination_dir = (root, root / ".trash") if to_trash else (root / ".trash", root)
    for name, size, digest in _files(record, deletion):
        source, destination = source_dir / name, destination_dir / name
        source_exists = _file_exists(root, source)
        destination_exists = _file_exists(root, destination)
        if destination_exists:
            if not resume or source_exists:
                raise StorageError(f"refusing to overwrite existing file: {destination}")
            _verify(destination, size, digest)
        elif source_exists:
            _verify(source, size, digest)
            candidates.append(source)
        else:
            raise StorageError(f"missing file in both the directory and .trash: {name}")
    return candidates


def _move_files(root: Path, candidates: list[Path], destination_dir: Path) -> None:
    for source in candidates:
        destination = destination_dir / source.name
        if _file_exists(root, destination):
            raise StorageError(f"refusing to overwrite existing file: {destination}")
        if not _file_exists(root, source):
            raise StorageError(f"source file disappeared: {source}")
        source.rename(destination)


def _purge_candidates(root: Path, record: dict, deletion: dict) -> list[Path]:
    candidates = []
    for name, size, digest in _files(record, deletion):
        path = root / ".trash" / name
        if _file_exists(root, path):
            _verify(path, size, digest)
            candidates.append(path)
        elif deletion["state"] != "purging":
            raise StorageError(f"missing trash file: {name}")
    return candidates


def _save_deletion(root: Path, manifest: dict, key: str, deletion: dict | None) -> None:
    previous = manifest["posts"][key]
    updated = previous.copy()
    if deletion is None:
        updated.pop("deletion", None)
    else:
        updated["deletion"] = deletion
    manifest["posts"][key] = updated
    try:
        if not _file_exists(root, root / "manifest.json"):
            raise StorageError("manifest.json disappeared")
        _write_json(root / "manifest.json", manifest)
    except BaseException:
        # A later post must not accidentally persist this failed transition.
        manifest["posts"][key] = previous
        raise


def clean_posts(
    directory: Path, *, tags: list[str] | None = None, ids: list[int] | None = None,
    permanent: bool = False, dry_run: bool = False,
    report: Callable[[str], None] = print, report_error: Callable[[str], None] = print,
) -> dict[str, int]:
    """Move or purge matching posts; never recurse or touch unrecorded files."""
    return _process_posts(
        directory, action="purge" if permanent else "delete", tags=tags, ids=ids,
        dry_run=dry_run, report=report, report_error=report_error,
    )


def restore_posts(
    directory: Path, *, tags: list[str] | None = None, ids: list[int] | None = None,
    all_posts: bool = False, dry_run: bool = False,
    report: Callable[[str], None] = print, report_error: Callable[[str], None] = print,
) -> dict[str, int]:
    """Restore intact recorded posts and clear their deletion markers."""
    return _process_posts(
        directory, action="restore", tags=tags, ids=ids, all_posts=all_posts,
        dry_run=dry_run, report=report, report_error=report_error,
    )


def _process_posts(
    directory: Path, *, action: Literal["delete", "purge", "restore"],
    tags: list[str] | None, ids: list[int] | None, all_posts: bool = False,
    dry_run: bool, report: Callable[[str], None], report_error: Callable[[str], None],
) -> dict[str, int]:
    """Apply one action to selected posts, preserving recoverable checkpoints.

    Calls that write the same directory must be serialized with downloads and
    other cleanup calls. Pending records are durable before file operations.
    """
    if type(all_posts) is not bool or sum((tags is not None, ids is not None, all_posts)) != 1:
        raise ValueError("specify exactly one of tags, post IDs, or all posts")
    if tags is not None and (not tags or not all(map(_is_query_term, tags))):
        raise ValueError("tags must be nonempty individual tags without whitespace")
    if ids is not None and (not ids or any(type(post_id) is not int or post_id <= 0 for post_id in ids)):
        raise ValueError("post IDs must be positive integers")
    root = directory.resolve(strict=True)
    if not _directory_exists(root) or not _file_exists(root, root / "manifest.json"):
        raise StorageError("directory must contain an existing manifest.json")
    manifest = _read_manifest(root / "manifest.json")
    _directory_exists(root / ".trash")
    wanted = set(tags) if tags is not None else None
    fields = ("matched", "restored", "skipped", "failed") if action == "restore" else (
        "matched", "moved", "purged", "skipped", "failed",
    )
    counts = dict.fromkeys(fields, 0)
    keys = manifest["posts"] if ids is None else dict.fromkeys(map(str, ids))
    for key in keys:
        if key not in manifest["posts"]:
            counts["skipped"] += 1
            report(f"Skipped: post {key} is not recorded in manifest.json")
            continue
        record = manifest["posts"][key]
        try:
            _validate_record(key, record)
            deletion = _deletion(record)
            if action == "restore":
                if deletion is None:
                    counts["skipped"] += 1
                    continue
            elif action == "purge":
                if deletion is None or deletion["state"] == "purged":
                    counts["skipped"] += 1
                    continue
            elif deletion is not None and deletion["state"] not in ("moving", "restoring"):
                counts["skipped"] += 1
                continue
            resume = deletion is not None
            if deletion is None:
                deletion = _snapshot(root, key, record)
            if wanted is not None and not wanted.intersection(deletion["tags"]):
                counts["skipped"] += 1
                continue
            if action == "restore" and deletion["state"] == "purged":
                counts["skipped"] += 1
                report(f"Skipped: post {key} was permanently deleted and cannot be restored")
                continue
            counts["matched"] += 1
            if action != "restore" and deletion["state"] == "restoring":
                raise StorageError("restoration is incomplete; rerun restore for this post first")
            if action == "purge" and deletion["state"] == "moving":
                raise StorageError("logical deletion is incomplete; rerun delete for this post first")
            if action == "restore":
                candidates = _move_candidates(root, record, deletion, resume=True, to_trash=False)
            elif action == "purge":
                candidates = _purge_candidates(root, record, deletion)
            else:
                candidates = _move_candidates(root, record, deletion, resume=resume)
            if dry_run:
                description = "move to .trash" if action == "delete" else action
                report(f"Would {description}: post {key} ({record['file']}, {record['metadata']})")
                continue
            if action == "restore":
                pending = deletion if deletion["state"] == "restoring" else {
                    **deletion, "state": "restoring", "restore_started_at": _utc_now(),
                }
                _save_deletion(root, manifest, key, pending)
                _move_files(root, candidates, root)
                _save_deletion(root, manifest, key, None)
                counts["restored"] += 1
                report(f"Restored: post {key} ({record['file']}, {record['metadata']})")
            elif action == "purge":
                pending = {**deletion, "state": "purging"}
                _save_deletion(root, manifest, key, pending)
                for path in candidates:
                    if _file_exists(root, path):
                        path.unlink()
                _save_deletion(root, manifest, key, {**pending, "state": "purged", "purged_at": _utc_now()})
                counts["purged"] += 1
                report(f"Purged: post {key} ({record['file']}, {record['metadata']})")
            else:
                _save_deletion(root, manifest, key, deletion)
                trash = root / ".trash"
                trash.mkdir(exist_ok=True)
                _move_files(root, candidates, trash)
                _save_deletion(root, manifest, key, {**deletion, "state": "trashed", "trashed_at": _utc_now()})
                counts["moved"] += 1
                report(f"Moved to .trash: post {key} ({record['file']}, {record['metadata']})")
        except (StorageError, OSError) as error:
            counts["failed"] += 1
            report_error(f"Post {key}: {error}")
    return counts
