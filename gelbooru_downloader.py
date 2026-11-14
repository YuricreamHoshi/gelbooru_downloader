"""Download original Gelbooru files and metadata by tags or post IDs."""

import argparse
from pathlib import Path
import sys

from gelbooru_core.client import DownloadError, GelbooruClient
from gelbooru_core.config import DIMENSION_FIELDS, Config, ConfigError
from gelbooru_core.storage import DownloadStore, StorageError
from gelbooru_core.terminal import TerminalProgress, format_counts
from gelbooru_core.workflow import run


DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, argument_default=argparse.SUPPRESS)
    parser.add_argument(
        "--config", type=Path, help="config file (default: config.json next to the script, if present)",
    )
    query = parser.add_mutually_exclusive_group()
    query.add_argument(
        "--tag", dest="tags", action="extend", nargs="+", metavar="TAG",
        help="search by tags, replacing the configured tags and clearing configured post IDs",
    )
    query.add_argument(
        "--id", dest="ids", action="extend", nargs="+", type=int, metavar="ID",
        help="download these post IDs instead of the configured query",
    )
    excludes = parser.add_mutually_exclusive_group()
    excludes.add_argument(
        "--exclude", action="extend", nargs="+", metavar="TAG", help="replace the configured exclusions",
    )
    excludes.add_argument(
        "--no-exclude", dest="exclude", action="store_const", const=[], help="clear configured exclusions",
    )
    parser.add_argument("--limit", type=int, help="maximum successfully saved new posts (0 means unlimited)")
    dimensions = parser.add_argument_group(
        "pixel dimensions (tag searches only)",
        "Filtered posts count as skipped. Progress totals come from the server's tag search.",
    )
    for dimension in DIMENSION_FIELDS:
        dimensions.add_argument(
            f"--{dimension}", type=int, nargs=2, metavar=("MIN", "MAX"),
            help=f"replace the inclusive {dimension} range in pixels (0 leaves that bound open)",
        )
    parser.add_argument("--parallel-downloads", type=int, help="maximum number of download workers")
    parser.add_argument("--output-root", help="output directory, relative to the working directory")
    parser.add_argument("--delay", type=float, help="minimum time between requests in seconds")
    parser.add_argument("--retries", type=int, help="maximum number of retries per request")
    parser.add_argument("--base-url", help="Gelbooru API base URL")
    parser.add_argument("--media-connection", choices=("reuse", "fresh", "close"), help="media connection strategy")
    parser.add_argument(
        "--split-large-files", action=argparse.BooleanOptionalAction, help="enable or disable large file splitting",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    overrides = vars(_argument_parser().parse_args(argv))
    config_path = overrides.pop("config", None)
    if "tags" in overrides:
        overrides["ids"] = []
    try:
        config = Config.load(
            (config_path or DEFAULT_CONFIG).absolute(), overrides=overrides,
            allow_missing=config_path is None,
        )
        client = GelbooruClient(
            base_url=config.base_url, credentials=config.credentials,
            delay=config.delay, retries=config.retries,
            media_connection=config.media_connection,
        )
        store = DownloadStore(
            output_root=config.output_root, tags=None if config.ids else config.tags,
            base_url=config.base_url,
        )
        search_tags = config.tags + [f"-{term}" for term in config.exclude]
        progress = TerminalProgress(sys.stdout)
        try:
            counts = run(
                client, store, tags=search_tags, ids=config.ids, limit=config.limit,
                parallel_downloads=config.parallel_downloads, on_progress=progress,
                split_large_files=config.split_large_files, dimensions=config.dimensions,
            )
        finally:
            progress.finish()
    except ConfigError as error:
        print(f"Config error: {error}", file=sys.stderr)
        return 2
    except (DownloadError, StorageError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Local I/O error: {error.strerror}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    print(f"Finished: {format_counts(counts)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
