"""Save downloaded files, metadata, and completion records."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
from tempfile import NamedTemporaryFile


class StorageError(RuntimeError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tag_folder(tag: str) -> str:
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", tag).rstrip(" .")
    safe = safe[:80].rstrip(" .") or "tag"
    if PureWindowsPath(safe).is_reserved():
        safe = f"_{safe}"
    if safe != tag or "__" in tag:
        safe += "-" + hashlib.sha256(tag.encode()).hexdigest()[:12]
    return safe


def _query_folder(tags: list[str]) -> str:
    name = "__".join(map(_tag_folder, tags))
    if len(tags) <= 2 or len(name.encode("utf-16-le")) // 2 <= 120:
        return name
    encoded_tags = json.dumps(tags, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return f"query-{hashlib.sha256(encoded_tags).hexdigest()[:16]}"


def _write_json(path: Path, data: dict) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(data, output, ensure_ascii=True, indent=2)
            output.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_manifest(path: Path) -> dict:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise StorageError("cannot read existing manifest.json") from None
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("version")) is not int
        or manifest["version"] != 1
        or not isinstance(manifest.get("query"), dict)
        or not isinstance(manifest.get("posts"), dict)
    ):
        raise StorageError("invalid manifest.json")
    return manifest


def _load_manifest(path: Path, query: dict) -> dict:
    try:
        manifest = _read_manifest(path)
    except FileNotFoundError:
        manifest = {"version": 1, "query": query, "posts": {}}
        _write_json(path, manifest)
        return manifest
    if manifest.get("query") != query:
        raise StorageError("output directory belongs to a different query or API base URL")
    return manifest


class DownloadStore:
    def __init__(self, *, output_root: Path, tags: list[str] | None, base_url: str):
        self._tags = [] if tags is None else tags.copy()
        if tags is None:
            folder = "by-id"
            query = {"mode": "ids", "base_url": base_url}
        else:
            folder = _query_folder(self._tags)
            query = {"tags": self._tags, "base_url": base_url}
        self._directory = output_root / folder
        self._directory.mkdir(parents=True, exist_ok=True)
        self._manifest_path = self._directory / "manifest.json"
        self._manifest = _load_manifest(self._manifest_path, query)
        self._posts = self._manifest["posts"]

    def is_deleted(self, post_id: int) -> bool:
        record = self._posts.get(str(post_id))
        # Pending operations also suppress downloads. Even an invalid deletion
        # marker must not silently permit replacing a user's deleted post.
        return isinstance(record, dict) and "deletion" in record

    def is_completed(self, post_id: int) -> bool:
        record = self._posts.get(str(post_id))
        if not isinstance(record, dict):
            return False
        filename = record.get("file")
        metadata = f"{post_id}.json"
        size = record.get("size")
        if (
            not isinstance(filename, str)
            or not re.fullmatch(rf"{post_id}\.[a-z0-9]{{1,10}}", filename)
            or filename == metadata
            or record.get("metadata") != metadata
            or type(size) is not int
            or size <= 0
        ):
            return False
        media_path = self._directory / filename
        try:
            return (
                media_path.is_file()
                and media_path.stat().st_size == size
                and (self._directory / metadata).is_file()
            )
        except FileNotFoundError:
            return False

    def prepare(self, post_id: int, extension: str) -> Path:
        if self.is_deleted(post_id):
            raise StorageError(f"post {post_id} has a deletion record")
        key = str(post_id)
        if key in self._posts:
            # Remove stale completion before publishing any replacement files.
            del self._posts[key]
            _write_json(self._manifest_path, self._manifest)
        return self._directory / f".{post_id}{extension}.part"

    def commit(
        self,
        post_id: int,
        extension: str,
        metadata: dict[str, object],
        temporary: Path,
        size: int,
        digest: str,
    ) -> None:
        filename = f"{post_id}{extension}"
        metadata_name = f"{post_id}.json"
        temporary.replace(self._directory / filename)
        _write_json(self._directory / metadata_name, {
            **metadata, "id": post_id, "query_tags": self._tags, "fetched_at": _utc_now(),
        })

        self._posts[str(post_id)] = {
            "file": filename, "metadata": metadata_name, "size": size,
            "sha256": digest, "completed_at": _utc_now(),
        }
        _write_json(self._manifest_path, self._manifest)

    def record_failure(self, post_id: int | None, message: str) -> None:
        entry = {"post_id": post_id, "error": message, "timestamp": _utc_now()}
        with (self._directory / "errors.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")
