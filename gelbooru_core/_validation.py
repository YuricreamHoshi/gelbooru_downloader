"""Value parsing shared by configuration and the Gelbooru client."""

import re
from urllib.parse import SplitResult, urlsplit


def unsigned_int(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value)
    return None


def http_url(value: object) -> SplitResult:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or re.search(r"[\x00-\x20\x7f\\]", value)
    ):
        raise ValueError("invalid HTTP URL")
    parsed = urlsplit(value)
    port = parsed.port
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or port == 0
    ):
        raise ValueError("invalid HTTP URL")
    return parsed
