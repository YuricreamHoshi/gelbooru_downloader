"""Download Gelbooru posts, or delete and restore local posts by tags or IDs."""

import argparse
from pathlib import Path
import sys

from gelbooru_core.client import DownloadError, GelbooruClient
from gelbooru_core.cleanup import clean_posts, restore_posts
from gelbooru_core.config import DIMENSION_FIELDS, Config, ConfigError
from gelbooru_core.storage import DownloadStore, StorageError
from gelbooru_core.terminal import TerminalProgress, format_counts
from gelbooru_core.workflow import run


DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, argument_default=argparse.SUPPRESS,
        epilog="Offline file management: see 'delete --help', 'purge --help', or 'restore --help'.",
    )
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


def _cleanup_main(command: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"{Path(__file__).name} {command}",
        description={
            "delete": "Move matching posts and metadata into .trash.",
            "purge": "Permanently delete matching posts already in .trash.",
            "restore": "Restore intact deleted posts and metadata from .trash to the download directory.",
        }[command],
        epilog="Offline only. Do not run downloads or other cleanup commands in the same directory concurrently.",
    )
    parser.add_argument("--directory", type=Path, required=True, help="one download directory containing manifest.json")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--tag", dest="tags", action="extend", nargs="+", metavar="TAG",
        help="match any of these exact, case-sensitive metadata tags; may be repeated",
    )
    selection.add_argument(
        "--id", dest="ids", action="extend", nargs="+", type=int, metavar="ID",
        help="select these positive post IDs from the manifest; may be repeated",
    )
    if command == "restore":
        selection.add_argument("--all", action="store_true", help="restore all recoverable posts in this directory")
    parser.add_argument("--dry-run", action="store_true", help="preview matches without changing files")
    arguments = parser.parse_args(argv)
    try:
        options = {
            "tags": arguments.tags, "ids": arguments.ids, "dry_run": arguments.dry_run,
            "report": print, "report_error": lambda message: print(message, file=sys.stderr),
        }
        if command == "restore":
            counts = restore_posts(arguments.directory, all_posts=arguments.all, **options)
        else:
            counts = clean_posts(arguments.directory, permanent=command == "purge", **options)
    except ValueError as error:
        print(f"Argument error: {error}", file=sys.stderr)
        return 2
    except (StorageError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. Rerun the same cleanup command to continue.", file=sys.stderr)
        return 130
    prefix = "Dry run" if arguments.dry_run else "Finished"
    print(f"{prefix}: " + " ".join(f"{name}={value}" for name, value in counts.items()))
    return 1 if counts["failed"] else 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("delete", "purge", "restore"):
        return _cleanup_main(argv[0], argv[1:])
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
