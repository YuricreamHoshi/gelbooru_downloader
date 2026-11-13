"""Download original Gelbooru files and metadata by tags or post IDs."""

import argparse
from pathlib import Path
import sys

from gelbooru_core.client import DownloadError, GelbooruClient
from gelbooru_core.config import Config, ConfigError
from gelbooru_core.storage import DownloadStore, StorageError
from gelbooru_core.terminal import TerminalProgress, format_counts
from gelbooru_core.workflow import run


DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG,
        help="config file (default: config.json next to the script)",
    )
    args = parser.parse_args(argv)
    try:
        config = Config.load(args.config.absolute())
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
                split_large_files=config.split_large_files,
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
