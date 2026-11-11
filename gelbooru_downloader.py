"""Download original Gelbooru files and metadata for a configured tag query."""

import argparse
from pathlib import Path
import sys

from gelbooru_core.client import DownloadError, GelbooruClient
from gelbooru_core.config import Config, ConfigError
from gelbooru_core.storage import DownloadStore, StorageError
from gelbooru_core.workflow import ProgressPhase, run


DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")


def _format_counts(counts: dict[str, int]) -> str:
    return " ".join(f"{key}={value}" for key, value in counts.items())


class _TerminalProgress:
    def __init__(self):
        self._terminal = sys.stdout.isatty()
        self._active = False

    def __call__(self, counts: dict[str, int], total: int | None, phase: ProgressPhase) -> None:
        phases = ("start", "post", "empty") if self._terminal else ("page", "empty")
        if phase not in phases:
            return
        processed = str(sum(counts.values()))
        if total is not None:
            processed += f"/{total}"
        line = f"{processed} {_format_counts(counts)}"
        if self._terminal:
            print(f"\r{line}", end="", flush=True)
            self._active = True
        else:
            print(line, flush=True)

    def finish(self) -> None:
        if self._active:
            print()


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
        )
        store = DownloadStore(
            output_root=config.output_root, tags=config.tags, base_url=config.base_url,
        )
        progress = _TerminalProgress()
        try:
            counts = run(
                client, store, tags=config.tags, limit=config.limit,
                parallel_downloads=config.parallel_downloads, on_progress=progress,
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
    print(f"Finished: {_format_counts(counts)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
