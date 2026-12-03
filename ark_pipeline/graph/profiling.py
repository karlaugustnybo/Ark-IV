"""Always-on structured timing (redesign "Profiling", first layer).

Nested spans record wall time, CPU time of this process and its finished
children, peak RSS, and caller-supplied work counts. Profiles land in records
and never in keys or artifact bytes. Deep sampling profilers are a separate,
on-demand layer and are not started here.
"""

from __future__ import annotations

import os
import resource
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ark_pipeline.runtime.resources import effective_limits

_RSS_UNIT = 1 if sys.platform == "darwin" else 1024  # ru_maxrss: bytes on macOS, KiB on Linux


def host() -> dict[str, Any]:
    """Comparable-by-default context: `ARK_HOST_CLASS` names the sandbox class."""
    limits = effective_limits()
    return {"host_class": os.environ.get("ARK_HOST_CLASS"), "cpus": limits["cpus"],
            "memory_bytes": limits["memory_bytes"]}


def _snapshot() -> dict[str, float]:
    times = os.times()
    own = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return {"wall": time.perf_counter(), "user": times.user + times.children_user,
            "system": times.system + times.children_system,
            "read_blocks": own.ru_inblock + children.ru_inblock,
            "written_blocks": own.ru_oublock + children.ru_oublock,
            "peak_rss": max(own.ru_maxrss, children.ru_maxrss) * _RSS_UNIT}


class Profile:
    """One stage's span tree. Not thread-safe: open spans from the coordinating thread."""

    def __init__(self, name: str):
        self.root: dict[str, Any] = {"name": name, "children": []}
        self._stack = [self.root]

    @contextmanager
    def span(self, name: str, **counts: int | float) -> Iterator[dict[str, Any]]:
        """Time a phase. Add work counts to the yielded dict (`span["rows"] = n`)."""
        node: dict[str, Any] = {"name": name, "children": [], **counts}
        self._stack[-1]["children"].append(node)
        self._stack.append(node)
        before = _snapshot()
        try:
            yield node
        finally:
            after = _snapshot()
            self._stack.pop()
            wall = after["wall"] - before["wall"]
            cpu = after["user"] - before["user"] + after["system"] - before["system"]
            cores = host()["cpus"]
            node.update(
                wall_seconds=wall, cpu_user_seconds=after["user"] - before["user"],
                cpu_system_seconds=after["system"] - before["system"],
                # CPU time ÷ (wall time × cores); children count once they exit.
                utilization=cpu / (wall * cores) if wall > 0 else None,
                # Process-lifetime high-water mark, not this span's own peak.
                peak_rss_bytes=int(after["peak_rss"]),
                read_bytes=int(after["read_blocks"] - before["read_blocks"]) * 512,
                written_bytes=int(after["written_blocks"] - before["written_blocks"]) * 512)
            if not node["children"]:
                del node["children"]

    def unit(self, unit_id: str, seconds: float, **counts: int | float) -> None:
        """Per-unit timing for partitioned work, so skew is visible without a rerun."""
        self._stack[-1].setdefault("unit_timings", []).append({"unit": unit_id, "seconds": seconds, **counts})
