"""Opt-in, bounded Python allocation snapshots for memory investigations."""

from __future__ import annotations

import gc
import logging
import threading
import time
import tracemalloc
from collections.abc import Iterable

import psutil


class MemoryProfiler:
    """Compare retained Python allocations at a bounded interval."""

    def __init__(self, interval_seconds: int, log_level: int) -> None:
        self.interval_seconds = max(0, interval_seconds)
        self.logger = logging.getLogger(__name__)
        self.logger.setLevel(log_level)
        self._lock = threading.Lock()
        self._last_sample = 0.0
        self._previous_sizes: dict[str, tuple[int, int]] | None = None
        self._process = psutil.Process()
        if self.interval_seconds and not tracemalloc.is_tracing():
            tracemalloc.start(1)

    @staticmethod
    def _site_sizes(statistics: Iterable[tracemalloc.Statistic]) -> dict[str, tuple[int, int]]:
        return {
            f"{stat.traceback[0].filename}:{stat.traceback[0].lineno}": (stat.size, stat.count)
            for stat in statistics
        }

    @staticmethod
    def _runtime_object_counts() -> str:
        """Count likely browser websocket owners without retaining references."""
        watched = {
            ("nodriver.core.connection", "Connection"): 0,
            ("nodriver.core.connection", "Listener"): 0,
            ("websockets.legacy.protocol", "WebSocketCommonProtocol"): 0,
            ("websockets.legacy.client", "WebSocketClientProtocol"): 0,
            ("websockets.extensions.permessage_deflate", "PerMessageDeflate"): 0,
        }
        for obj in gc.get_objects():
            kind = type(obj)
            key = (kind.__module__, kind.__name__)
            if key in watched:
                watched[key] += 1
        return ",".join(f"{name}={count}" for (_, name), count in watched.items())

    def record_snapshot(self, platform: str) -> None:
        """Log a bounded allocation diff when the configured interval elapses."""
        if not self.interval_seconds or not tracemalloc.is_tracing():
            return

        with self._lock:
            now = time.monotonic()
            if self._last_sample and now - self._last_sample < self.interval_seconds:
                return

            snapshot = tracemalloc.take_snapshot()
            statistics = snapshot.statistics("lineno")
            current_sizes = self._site_sizes(statistics)
            traced_current, traced_peak = tracemalloc.get_traced_memory()
            rss = self._process.memory_info().rss
            object_counts = self._runtime_object_counts()

            if self._previous_sizes is None:
                top = [
                    f"{site}={size / (1024 * 1024):.2f}MiB/{count}allocs"
                    for site, (size, count) in list(current_sizes.items())[:8]
                ]
                comparison = "baseline"
            else:
                sites = current_sizes.keys() | self._previous_sizes.keys()
                differences = []
                for site in sites:
                    current_size, current_count = current_sizes.get(site, (0, 0))
                    previous_size, previous_count = self._previous_sizes.get(site, (0, 0))
                    size_diff = current_size - previous_size
                    count_diff = current_count - previous_count
                    if size_diff:
                        differences.append((size_diff, count_diff, site))
                differences.sort(reverse=True)
                top = [
                    f"{site}={size_diff / (1024 * 1024):+.2f}MiB/{count_diff:+d}allocs"
                    for size_diff, count_diff, site in differences[:8]
                ]
                comparison = "interval_diff"

            self._previous_sizes = current_sizes
            self._last_sample = now
            tracemalloc.reset_peak()
            del statistics
            del snapshot
            self.logger.debug(
                "Python allocation profile platform=%s comparison=%s rss_mib=%.1f "
                "traced_current_mib=%.1f traced_peak_mib=%.1f objects=%s sites=%s",
                platform,
                comparison,
                rss / (1024 * 1024),
                traced_current / (1024 * 1024),
                traced_peak / (1024 * 1024),
                object_counts,
                "; ".join(top) if top else "no positive allocation sites",
            )
