"""Read and validate downloader configuration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from typing import Literal

from ._validation import http_url, unsigned_int


OFFICIAL_BASE_URL = "https://gelbooru.com"
DIMENSION_FIELDS = ("width", "height")
MediaConnection = Literal["reuse", "fresh", "close"]


class ConfigError(ValueError):
    pass


def _is_query_term(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not re.search(r"[\s\x00-\x1f\x7f\ud800-\udfff]", value)
    )


@dataclass(frozen=True)
class DimensionFilter:
    width: tuple[int, int] = (0, 0)
    height: tuple[int, int] = (0, 0)

    @classmethod
    def from_config(cls, data: Mapping[str, object]) -> DimensionFilter:
        bounds: dict[str, tuple[int, int]] = {}
        for dimension in DIMENSION_FIELDS:
            if dimension not in data:
                continue
            value = data[dimension]
            if (
                not isinstance(value, list) or len(value) != 2
                or any(type(pixels) is not int or pixels < 0 for pixels in value)
            ):
                raise ConfigError(f"{dimension} must be an array of two nonnegative integers [min, max]")
            minimum, maximum = value
            if maximum and minimum > maximum:
                raise ConfigError(f"{dimension} minimum must not exceed its maximum when both are set")
            bounds[dimension] = (minimum, maximum)
        return cls(**bounds)

    def matches(self, metadata: Mapping[str, object]) -> bool:
        for dimension, (minimum, maximum) in (("width", self.width), ("height", self.height)):
            if minimum or maximum:
                pixels = unsigned_int(metadata.get(dimension))
                if not pixels or pixels < minimum or (maximum and pixels > maximum):
                    return False
        return True


@dataclass(frozen=True)
class Config:
    tags: list[str]
    limit: int | None
    parallel_downloads: int
    output_root: Path
    delay: float
    retries: int
    base_url: str
    credentials: dict[str, str] = field(repr=False)
    exclude: list[str] = field(default_factory=list)
    ids: list[int] = field(default_factory=list)
    media_connection: MediaConnection = "reuse"
    split_large_files: bool = False
    dimensions: DimensionFilter = DimensionFilter()

    @classmethod
    def load(
        cls,
        path: Path,
        *,
        overrides: Mapping[str, object] | None = None,
        allow_missing: bool = False,
    ) -> Config:
        output_base = path.parent
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError as error:
            if not allow_missing:
                raise ConfigError(f"cannot read config file ({error.strerror})") from None
            data = {}
            output_base = Path.cwd()
        except OSError as error:
            raise ConfigError(f"cannot read config file ({error.strerror})") from None
        except json.JSONDecodeError as error:
            raise ConfigError(f"invalid JSON at line {error.lineno}, column {error.colno}") from None
        except (UnicodeError, ValueError, RecursionError):
            raise ConfigError("config file must contain valid UTF-8 JSON") from None
        if not isinstance(data, dict):
            raise ConfigError("config file must contain a JSON object")
        if overrides:
            data.update(overrides)
            if "output_root" in overrides:
                output_base = Path.cwd()
        fields = {
            "tags", "exclude", "ids", "limit", "parallel_downloads", "output_root", "delay",
            "retries", "base_url", "user_id", "api_key", "media_connection", "split_large_files",
            *DIMENSION_FIELDS,
        }
        if data.keys() - fields:
            raise ConfigError("unknown config field. Allowed fields: " + ", ".join(sorted(fields)))

        ids = data.get("ids", [])
        if not isinstance(ids, list) or any(type(post_id) is not int or post_id < 1 for post_id in ids):
            raise ConfigError("ids must be a list of positive integers")
        ids = list(dict.fromkeys(ids))

        tags, exclude = [], []
        if not ids:
            tags = data.get("tags")
            if not isinstance(tags, list) or not tags or not all(map(_is_query_term, tags)):
                raise ConfigError("tags must contain at least one nonempty single tag when ids is empty")
            exclude = data.get("exclude", [])
            if not isinstance(exclude, list) or any(
                not _is_query_term(term) or term.startswith("-") for term in exclude
            ):
                raise ConfigError("exclude must be a list of nonempty single tags without a leading '-'")
        limit = data.get("limit", 0)
        if type(limit) is not int or limit < 0:
            raise ConfigError("limit must be a nonnegative integer")
        dimensions = DimensionFilter.from_config(data)
        parallel_downloads = data.get("parallel_downloads", 1)
        if type(parallel_downloads) is not int or parallel_downloads < 1:
            raise ConfigError("parallel_downloads must be a positive integer")
        root = data.get("output_root", "downloads")
        if not isinstance(root, str) or not root.strip() or re.search(r"[\x00-\x1f\ud800-\udfff]", root):
            raise ConfigError("output_root must be a nonempty path")
        delay = data.get("delay", 1.0)
        if type(delay) not in (int, float) or not 0 <= delay <= sys.float_info.max:
            raise ConfigError("delay must be a finite nonnegative number")
        retries = data.get("retries", 3)
        if type(retries) is not int or retries < 0:
            raise ConfigError("retries must be a nonnegative integer")
        media_connection = data.get("media_connection", "reuse")
        if media_connection not in ("reuse", "fresh", "close"):
            raise ConfigError("media_connection must be reuse, fresh, or close")
        split_large_files = data.get("split_large_files", False)
        if type(split_large_files) is not bool:
            raise ConfigError("split_large_files must be a boolean")
        base_url = data.get("base_url", OFFICIAL_BASE_URL)
        try:
            base = http_url(base_url)
            if base.query or base.fragment or "?" in base_url or "#" in base_url:
                raise ValueError
        except ValueError:
            raise ConfigError("base_url must be an HTTP(S) base URL without credentials or query") from None

        credentials = {}
        if "user_id" in data or "api_key" in data:
            user_id = unsigned_int(data.get("user_id"))
            api_key = data.get("api_key")
            if not user_id or not isinstance(api_key, str) or not api_key.strip() or not api_key.isprintable():
                raise ConfigError("user_id and api_key must be supplied together and be valid")
            credentials = {"user_id": str(user_id), "api_key": api_key}

        return cls(
            tags, limit or None, parallel_downloads, output_base / root, float(delay), retries,
            base_url.rstrip("/"), credentials, exclude=exclude, ids=ids,
            media_connection=media_connection, split_large_files=split_large_files,
            dimensions=dimensions,
        )
