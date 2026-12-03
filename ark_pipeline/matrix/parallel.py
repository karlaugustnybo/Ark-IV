"""Ordered, bounded fan-out over work units.

Results come back in task order with at most `window × workers` in flight, so
memory does not grow with the number of units and reductions see one fixed
order whatever the worker count. With `cost` and `budget` the in-flight tasks'
estimated peak memory also stays under the budget, so one scheduler fits a
4 GB laptop and a large allocation: workers set the concurrency ceiling, the
budget lowers it while large units run.
"""

from __future__ import annotations

import multiprocessing
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from typing import Any, Callable, Iterable, Iterator

import pyarrow as pa


def _timed(function: Callable[..., Any], task: Any) -> tuple[Any, float]:
    started = time.perf_counter()
    result = function(task)
    # Arrow's allocator keeps freed pages: reading one unit's row group after
    # another holds ~0.8 GB that no live buffer uses. Return them per unit so
    # a budget bounds the real footprint, not just the units in flight.
    pa.default_memory_pool().release_unused()
    return result, time.perf_counter() - started


def ordered_map(function: Callable[[Any], Any], tasks: Iterable[Any], workers: int, *,
                initializer: Callable[..., None] | None = None,
                initargs: tuple = (), window: int = 2, cost: Callable[[Any], float] | None = None,
                budget: float | None = None) -> Iterator[tuple[Any, Any, float]]:
    """Yield (task, result, seconds) in task order. `function` must be importable.

    A larger `window` keeps workers busy behind one slow task, at the cost of
    holding more finished results; use it when results are small and tasks uneven.

    `cost(task)` estimates a task's peak bytes in its worker; a task counts
    against `budget` from submission until it is yielded. A task larger than
    the whole budget still runs, alone, so a budget never stalls the build.
    """
    if workers < 1 or window < 1:
        raise ValueError("workers and window must be positive")
    if (cost is None) != (budget is None):
        raise ValueError("cost and budget go together")
    if workers == 1:
        if initializer:
            initializer(*initargs)
        for task in tasks:
            result, seconds = _timed(function, task)
            yield task, result, seconds
        return
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
                             initializer=initializer, initargs=initargs) as pool:
        pending: deque = deque()
        held = 0.0
        try:
            for task in tasks:
                need = cost(task) if cost else 0.0
                while pending and (len(pending) >= window * workers or (budget is not None and held + need > budget)):
                    first, future, spent = pending.popleft()
                    held -= spent
                    yield (first, *future.result())
                pending.append((task, pool.submit(_timed, function, task), need))
                held += need
            while pending:
                first, future, _ = pending.popleft()
                yield (first, *future.result())
        finally:
            for _, future, _ in pending:
                future.cancel()
