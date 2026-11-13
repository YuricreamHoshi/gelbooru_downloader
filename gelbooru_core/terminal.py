"""Render download progress on a terminal or in redirected output."""

from collections.abc import Callable
from dataclasses import dataclass
import os
from shutil import get_terminal_size
from time import monotonic
from typing import TextIO

from .workflow import ProgressPhase, TransferProgress


_STAGE_LABELS = {
    "proxy": "Proxy / DNS",
    "queued": "Waiting for request slot",
    "backoff": "Retry backoff",
    "connecting": "Connecting",
    "headers": "Waiting for headers",
    "receiving": "Receiving",
}


def format_counts(counts: dict[str, int]) -> str:
    return " ".join(f"{key}={value}" for key, value in counts.items())


def _format_size(size: float) -> str:
    if size < 1024:
        return f"{size:.0f} B"
    for unit in ("KiB", "MiB"):
        size /= 1024
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size / 1024:.1f} GiB"


def _enable_multiline(stream: TextIO) -> tuple[bool, Callable[[], None] | None]:
    if os.name != "nt":
        return os.environ.get("TERM") != "dumb", None

    from ctypes import POINTER, WinDLL, byref
    from ctypes.wintypes import BOOL, DWORD, HANDLE
    from msvcrt import get_osfhandle

    try:
        handle = get_osfhandle(stream.fileno())
    except (AttributeError, OSError, ValueError):
        return False, None
    kernel = WinDLL("kernel32", use_last_error=True)
    get_mode = kernel.GetConsoleMode
    get_mode.argtypes = [HANDLE, POINTER(DWORD)]
    get_mode.restype = BOOL
    set_mode = kernel.SetConsoleMode
    set_mode.argtypes = [HANDLE, DWORD]
    set_mode.restype = BOOL
    original = DWORD()
    if not get_mode(handle, byref(original)):
        return False, None

    # ENABLE_PROCESSED_OUTPUT and ENABLE_VIRTUAL_TERMINAL_PROCESSING.
    mode = original.value | 0x0001 | 0x0004
    if mode == original.value:
        return True, None
    if not set_mode(handle, mode):
        return False, None

    def restore() -> None:
        set_mode(handle, original.value)

    return True, restore


@dataclass
class _SpeedSample:
    at: float
    byte_count: int = 0
    rate: float = 0.0
    has_sample: bool = False

    def update(self, now: float, byte_count: int, *, allow_early: bool = False) -> None:
        elapsed = now - self.at
        new_bytes = byte_count - self.byte_count
        early = allow_early and not self.has_sample and new_bytes > 0
        if elapsed > 0 and (elapsed >= 1 or early):
            self.rate = new_bytes / elapsed
            self.at = now
            self.byte_count = byte_count
            self.has_sample = self.has_sample or new_bytes > 0


def _aligned_file_rows(files: list[tuple[TransferProgress, float]], width: int) -> list[str]:
    if not files:
        return []

    details = [
        (
            _format_size(transfer.received_bytes),
            _format_size(transfer.total_bytes) if transfer.total_bytes else "?",
            f"{_format_size(rate)}/s",
        )
        for transfer, rate in files
    ]
    compact_widths = [max(map(len, column)) for column in zip(*details)]
    column_widths = [max(actual, preferred) for actual, preferred in zip(compact_widths, (10, 10, 12))]
    detail_spacing = len(" / ") + len("  ")
    bar_spacing = len("  []  ")
    minimum_bar = 4
    # Reserve space for a filename and a short bar before using the wider number columns.
    if sum(column_widths) + detail_spacing + bar_spacing + minimum_bar + 8 > width:
        column_widths = compact_widths
    received_width, total_width, speed_width = column_widths
    available = width - sum(column_widths) - detail_spacing - bar_spacing
    name_width = max(18, max(len(transfer.filename) for transfer, _ in files))
    name_width = min(name_width, max(1, available - minimum_bar))
    bar_width = min(16, available - name_width)

    rows = []
    for (transfer, _), (received, total, speed) in zip(files, details):
        filename = transfer.filename[:name_width].ljust(name_width)
        detail = f"{received:>{received_width}} / {total:>{total_width}}  {speed:>{speed_width}}"
        if bar_width < 1:
            rows.append(f"{filename}  {detail}"[:width])
            continue
        if transfer.total_bytes:
            filled = min(bar_width, bar_width * transfer.received_bytes // transfer.total_bytes)
            bar = "#" * filled + "-" * (bar_width - filled)
        else:
            bar = "?" + "-" * (bar_width - 1)
        rows.append(f"{filename}  [{bar}]  {detail}")
    return rows


class TerminalProgress:
    def __init__(self, stream: TextIO):
        self._stream = stream
        self._terminal = stream.isatty()
        self._multiline, self._restore_mode = _enable_multiline(stream) if self._terminal else (False, None)
        self._rows: tuple[str, ...] = ()
        self._summary = ""
        self._aggregate = _SpeedSample(monotonic())
        self._file_samples: dict[str, tuple[int, _SpeedSample]] = {}

    def __call__(
        self, counts: dict[str, int], total: int | None, phase: ProgressPhase,
        received_bytes: int, transfers: tuple[TransferProgress, ...],
    ) -> None:
        processed = str(sum(counts.values()))
        if total is not None:
            processed += f"/{total}"
        summary = f"{processed} {format_counts(counts)}"
        if not self._terminal:
            if phase in ("page", "empty"):
                print(summary, file=self._stream, flush=True)
            return
        if phase == "page":
            return

        now = monotonic()
        if phase in ("start", "idle", "empty"):
            self._aggregate = _SpeedSample(now, received_bytes)
        else:
            self._aggregate.update(now, received_bytes, allow_early=phase == "post")
        summary += f" speed={_format_size(self._aggregate.rate)}/s"
        if self._multiline:
            size = get_terminal_size()
            width = max(0, size.columns - 1)
            slots = max(0, size.lines - 1)
            rows = self._file_rows(transfers, now, width, slots)
            hidden = len(transfers) - len(rows)
            if hidden:
                suffix = f" +{hidden} active"
                summary = summary[:max(0, width - len(suffix))] + suffix
            self._draw((summary[:width], *rows), size.lines)
        else:
            stages = dict.fromkeys(
                _STAGE_LABELS[transfer.stage] for transfer in transfers
                if transfer.stage != "receiving" or transfer.is_api
            )
            if stages:
                summary += "  " + ", ".join(stages)
            if summary != self._summary:
                self._stream.write(f"\r{summary.ljust(len(self._summary))}")
                self._stream.flush()
                self._summary = summary

    def _file_rows(
        self, transfers: tuple[TransferProgress, ...], now: float, width: int, slots: int,
    ) -> list[str]:
        receiving = []
        visible = transfers[:slots]
        samples = {}
        for index, transfer in enumerate(transfers):
            if transfer.stage != "receiving" or transfer.is_api:
                continue
            previous = self._file_samples.get(transfer.filename)
            if previous is None or previous[0] != transfer.attempt:
                sample = _SpeedSample(transfer.started_at)
            else:
                sample = previous[1]
            sample.update(now, transfer.received_bytes)
            samples[transfer.filename] = transfer.attempt, sample
            if index < slots:
                receiving.append((transfer, sample.rate))
        self._file_samples = samples
        progress_rows = iter(_aligned_file_rows(receiving, width))
        return [
            next(progress_rows) if transfer.stage == "receiving" and not transfer.is_api
            else f"{transfer.filename}  {_STAGE_LABELS[transfer.stage]}"[:width]
            for transfer in visible
        ]

    def _draw(self, rows: tuple[str, ...], height: int) -> None:
        if rows == self._rows:
            return
        # The cursor stays at the first row between frames, even after clearing old rows.
        count = max(len(rows), min(len(self._rows), max(1, height)))
        lines = rows + ("",) * (count - len(rows))
        block = "\n\r".join(f"\x1b[2K{line}" for line in lines)
        back = f"\x1b[{count - 1}F" if count > 1 else "\r"
        self._stream.write(f"\r{block}{back}")
        self._stream.flush()
        self._rows = rows

    def finish(self) -> None:
        try:
            if self._multiline:
                self._draw((), get_terminal_size().lines)
            elif self._summary:
                print(file=self._stream)
        finally:
            if self._restore_mode is not None:
                self._restore_mode()
                self._restore_mode = None
