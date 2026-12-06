"""Opt-in, bounded Python allocation snapshots for memory investigations."""

from __future__ import annotations

import gc
import ctypes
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
        self._last_sample: dict[str, float] = {}
        self._previous_sizes: dict[str, dict[str, tuple[int, int]]] = {}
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
        objects = gc.get_objects()
        closed_protocols = 0
        open_protocols = 0
        sample_closed_protocol = None
        sample_connection = None
        for obj in objects:
            kind = type(obj)
            key = (kind.__module__, kind.__name__)
            if key in watched:
                watched[key] += 1
            if key == ("nodriver.core.connection", "Connection"):
                if sample_connection is None and getattr(obj, "websocket", None) is None:
                    sample_connection = obj
            if key == ("websockets.legacy.client", "WebSocketClientProtocol"):
                if getattr(obj, "closed", False):
                    closed_protocols += 1
                    if sample_closed_protocol is None:
                        sample_closed_protocol = obj
                else:
                    open_protocols += 1

        details = [f"{name}={count}" for (_, name), count in watched.items()]
        details.append(f"WebSocketClientProtocol_closed={closed_protocols}")
        details.append(f"WebSocketClientProtocol_open={open_protocols}")

        if sample_closed_protocol is not None:
            references = []
            for referrer in gc.get_referrers(sample_closed_protocol):
                if not isinstance(referrer, dict):
                    continue
                attributes = [
                    str(key) for key, value in referrer.items() if value is sample_closed_protocol
                ]
                if not attributes:
                    continue
                owners = []
                for owner in gc.get_referrers(referrer):
                    owner_type = type(owner)
                    if getattr(owner, "__dict__", None) is referrer:
                        owners.append(f"{owner_type.__module__}.{owner_type.__name__}")
                references.append(
                    f"{','.join(owners) or 'unknown_owner'}[{','.join(attributes)}]"
                )
            details.append(
                "closed_protocol_referrers=" + ("|".join(references[:6]) or "none_found")
            )

        if sample_connection is not None:
            references = []
            for referrer in gc.get_referrers(sample_connection):
                if isinstance(referrer, dict):
                    attributes = [
                        str(key) for key, value in referrer.items() if value is sample_connection
                    ]
                    owners = [
                        f"{type(owner).__module__}.{type(owner).__name__}"
                        for owner in gc.get_referrers(referrer)
                        if getattr(owner, "__dict__", None) is referrer
                    ]
                    if attributes:
                        references.append(
                            f"{','.join(owners) or 'unknown_owner'}[{','.join(attributes)}]"
                        )
                elif isinstance(referrer, list) and any(
                    item is sample_connection for item in referrer
                ):
                    owners = [
                        f"{type(owner).__module__}.{type(owner).__name__}"
                        for owner in gc.get_referrers(referrer)
                        if getattr(owner, "__dict__", None) is referrer
                    ]
                    references.append(f"{','.join(owners) or 'list_owner'}[list]")
            details.append("closed_connection_referrers=" + ("|".join(references[:6]) or "none_found"))

        del objects
        return ",".join(details)

    def _libc_heap_stats(self) -> str:
        """Trim large free glibc arenas and report the before/after heap state."""
        class MallInfo2(ctypes.Structure):
            _fields_ = [(name, ctypes.c_size_t) for name in (
                "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks",
                "fsmblks", "uordblks", "fordblks", "keepcost",
            )]

        try:
            libc = ctypes.CDLL(None)
            mallinfo2 = libc.mallinfo2
            mallinfo2.restype = MallInfo2
            before = mallinfo2()
            rss_before = self._process.memory_info().rss
            trimmed = 0
            if before.fordblks >= 64 * 1024 * 1024:
                malloc_trim = libc.malloc_trim
                malloc_trim.argtypes = [ctypes.c_size_t]
                malloc_trim.restype = ctypes.c_int
                trimmed = malloc_trim(0)
            after = mallinfo2()
            rss_after = self._process.memory_info().rss
            mib = 1024 * 1024
            return (
                f"libc_uordblks_mib={after.uordblks / mib:.1f},"
                f"libc_fordblks_mib={after.fordblks / mib:.1f},"
                f"libc_hblkhd_mib={after.hblkhd / mib:.1f},"
                f"malloc_trim={trimmed},"
                f"rss_trimmed_mib={(rss_before - rss_after) / mib:.1f}"
            )
        except (AttributeError, OSError):
            return "libc_heap=unavailable"

    def record_snapshot(self, platform: str) -> None:
        """Log a bounded allocation diff when the configured interval elapses."""
        if not self.interval_seconds or not tracemalloc.is_tracing():
            return

        with self._lock:
            now = time.monotonic()
            last_sample = self._last_sample.get(platform, 0.0)
            if last_sample and now - last_sample < self.interval_seconds:
                return

            snapshot = tracemalloc.take_snapshot()
            statistics = snapshot.statistics("lineno")
            current_sizes = self._site_sizes(statistics)
            traced_current, traced_peak = tracemalloc.get_traced_memory()
            rss = self._process.memory_info().rss
            object_counts = self._runtime_object_counts()
            libc_heap = self._libc_heap_stats()

            previous_sizes = self._previous_sizes.get(platform)
            if previous_sizes is None:
                top = [
                    f"{site}={size / (1024 * 1024):.2f}MiB/{count}allocs"
                    for site, (size, count) in list(current_sizes.items())[:8]
                ]
                comparison = "baseline"
            else:
                sites = current_sizes.keys() | previous_sizes.keys()
                differences = []
                for site in sites:
                    current_size, current_count = current_sizes.get(site, (0, 0))
                    previous_size, previous_count = previous_sizes.get(site, (0, 0))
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

            self._previous_sizes[platform] = current_sizes
            self._last_sample[platform] = now
            tracemalloc.reset_peak()
            del statistics
            del snapshot
            self.logger.debug(
                "Python allocation profile platform=%s comparison=%s rss_mib=%.1f "
                "traced_current_mib=%.1f traced_peak_mib=%.1f objects=%s libc_heap=%s sites=%s",
                platform,
                comparison,
                rss / (1024 * 1024),
                traced_current / (1024 * 1024),
                traced_peak / (1024 * 1024),
                object_counts,
                libc_heap,
                "; ".join(top) if top else "no positive allocation sites",
            )
