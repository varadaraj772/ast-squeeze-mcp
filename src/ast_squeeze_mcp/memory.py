"""RAM guardrails and bounded-resource helpers.

The indexer and compressor are designed to run beside an IDE, so every entry
point checks free physical memory before doing heavy work.  Nothing in this
module caches or retains repository data.
"""

from __future__ import annotations

import gc
import os
from dataclasses import asdict, dataclass
from typing import Any

import psutil

DEFAULT_MIN_FREE_RAM_MB = 512
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_BATCH_SIZE = 200
DEFAULT_SQLITE_CACHE_KIB = 16_000
DEFAULT_MAX_SYMBOLS_PER_FILE = 5_000
DEFAULT_MAX_EDGES_PER_FILE = 20_000


class MemoryGuardError(RuntimeError):
    """Raised when free RAM is below the configured safety floor."""


@dataclass(frozen=True, slots=True)
class MemoryStatus:
    total_mb: int
    available_mb: int
    percent_used: float
    threshold_mb: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """Per-run resource caps.  All sizes are explicit to avoid surprises."""

    min_free_ram_mb: int = DEFAULT_MIN_FREE_RAM_MB
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    batch_size: int = DEFAULT_BATCH_SIZE
    sqlite_cache_kib: int = DEFAULT_SQLITE_CACHE_KIB
    max_symbols_per_file: int = DEFAULT_MAX_SYMBOLS_PER_FILE
    max_edges_per_file: int = DEFAULT_MAX_EDGES_PER_FILE
    max_batch_symbols: int = 20_000
    max_batch_edges: int = 100_000


def available_ram_mb() -> int:
    """Return currently available physical RAM in MiB."""
    return int(psutil.virtual_memory().available // (1024 * 1024))


def rss_mb() -> float:
    """Return the current process RSS in MiB (0.0 if unavailable)."""
    try:
        return round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 2)
    except psutil.Error:  # pragma: no cover - platform specific
        return 0.0


def memory_status(min_free_mb: int = DEFAULT_MIN_FREE_RAM_MB) -> MemoryStatus:
    vm = psutil.virtual_memory()
    return MemoryStatus(
        total_mb=int(vm.total // (1024 * 1024)),
        available_mb=int(vm.available // (1024 * 1024)),
        percent_used=round(float(vm.percent), 1),
        threshold_mb=int(min_free_mb),
    )


def check_available_ram(min_free_mb: int = DEFAULT_MIN_FREE_RAM_MB) -> MemoryStatus:
    """Validate free RAM against ``min_free_mb``.

    Returns the observed :class:`MemoryStatus` when safe; raises
    :class:`MemoryGuardError` with concrete numbers otherwise.
    """
    if min_free_mb < 0:
        raise ValueError("min_free_mb must be >= 0")

    vm = psutil.virtual_memory()
    status = MemoryStatus(
        total_mb=int(vm.total // (1024 * 1024)),
        available_mb=int(vm.available // (1024 * 1024)),
        percent_used=round(float(vm.percent), 1),
        threshold_mb=int(min_free_mb),
    )
    if status.available_mb < min_free_mb:
        raise MemoryGuardError(
            "Insufficient free RAM to run safely: "
            f"{status.available_mb} MiB available of {status.total_mb} MiB "
            f"({status.percent_used}% used); floor is {min_free_mb} MiB. "
            "Close memory-heavy processes or lower --min-free-ram-mb."
        )
    return status


def bounded_gc() -> None:
    """Run a full GC.  Used after every batch to release Tree-sitter arenas."""
    gc.collect()


def format_mb(value: float) -> str:
    return f"{value:.1f} MiB" if isinstance(value, float) else f"{value} MiB"
