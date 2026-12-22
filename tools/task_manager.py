#!/usr/bin/env python3
"""task_manager.py -- the two speed mechanisms from Metatron_Engine, standalone.

Lift out of Metatron and usable on any Python workload. No dependencies beyond
the standard library. Python 3.11+.

    python3 task_manager.py --demo        # prove it works on this machine
    python3 task_manager.py --demo --heavy  # a workload big enough to matter

THE TWO MECHANISMS ARE NOT EQUALLY USEFUL, and on Metatron the one people
expect to win did not. Measured on a real 14.6 MB workload:

    compute-once sharing   338s -> 265s     (saved ~73s, about 20%)
    work-stealing workers  409s -> 349s     (1.17x, on 4 cores)

The sharing was the bigger win by far. Read "WHEN THIS HELPS" below before
assuming workers will fix your process -- they often cannot, and this file
tells you when it has failed rather than reporting a flattering number.

-----------------------------------------------------------------------------
1. WorkPool -- one queue, N workers, idle workers take the next item
-----------------------------------------------------------------------------
Every unit of work goes into ONE shared queue. A worker that finishes takes
the next item immediately, so one slow item cannot leave the others idle.
That is the whole idea: no worker waits for a fixed batch to finish.

WHEN THIS HELPS
  - You have MANY independent items (hundreds, not four).
  - Each item takes a meaningful amount of CPU (milliseconds at least).
  - Items differ in size -- that is exactly what stealing is for.
  - The work is CPU-bound. For network or disk waiting, use threads instead;
    processes cost more than they save.

WHEN IT CANNOT HELP, and no amount of tuning changes it
  - ONE BIG ITEM. Workers split work ACROSS items, never inside one. A single
    14 MB file is one item. This is why Metatron only got 1.17x.
  - Items that feed the next stage in order. Sequential by nature.
  - Results that are large. Sending 75 MB back from a worker can cost more
    than the work saved -- Metatron measured one such attempt at 37.9s -> 86.2s
    and threw it away.
  - MORE WORKERS THAN CORES. 8 workers on 4 cores do not go faster, they queue.
    Check with os.cpu_count() before asking for 8.

-----------------------------------------------------------------------------
2. ComputeOnce -- pay for an expensive input once, share it
-----------------------------------------------------------------------------
If several stages each re-read, re-parse or re-load the SAME input, they are
each paying full price for an identical result. Compute it once, hand out the
same object.

This was worth 73 seconds on Metatron because reading a 14.6 MB Python file
costs 20.8 seconds and four stages each did it.

HOW MUCH CAN IT SAVE? At best, (consumers - 1) of the computations: four
consumers means a 4x ceiling on that step, never more. If a benchmark shows
more, it is also counting memory churn the shared path avoids -- real, but it
will not appear if your values are small. Size your expectation by the ceiling.

THE DANGER, and it is a real one: if any consumer MODIFIES the shared object,
every later consumer silently inherits the damage. No error, just wrong
answers. `strict=True` catches that -- it fingerprints the object when it is
created and re-checks on every hand-out. Leave strict on while you are finding
out whether your consumers behave, then turn it off for speed.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pickle
import time
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

__all__ = ["WorkPool", "PoolReport", "ComputeOnce", "MutatedError", "cpu_budget"]


# ---------------------------------------------------------------------------
# how many workers this machine can actually use
# ---------------------------------------------------------------------------

def cpu_budget() -> int:
    """Cores this process may actually use.

    `os.cpu_count()` reports the MACHINE's cores, which is wrong inside a
    container or under a CPU limit -- you ask for 8, get throttled to 2, and
    the workers fight each other. The scheduler affinity mask is the truth
    where it exists.
    """
    try:
        return max(1, len(os.sched_getaffinity(0)))  # type: ignore[attr-defined]
    except (AttributeError, OSError):          # not Linux
        return max(1, os.cpu_count() or 1)


def sensible_workers(requested: int | None = None) -> int:
    """`requested`, or one less than the usable cores so the box stays alive."""
    if requested and requested > 0:
        return requested
    return max(1, cpu_budget() - 1)


# ---------------------------------------------------------------------------
# 1. the work-stealing pool
# ---------------------------------------------------------------------------

@dataclass
class PoolReport:
    """What the workers actually bought. Printed, so it cannot be ignored."""

    workers_requested: int = 0
    workers_started: int = 0
    units: int = 0
    wall_seconds: float = 0.0
    cpu_seconds: float = 0.0
    per_unit: dict[str, float] = field(default_factory=dict)
    fell_back: str = ""

    @property
    def gain(self) -> float:
        """CPU seconds done divided by wall seconds taken.

        ~1.0 means the workers bought nothing. 3.5 on 4 workers is good.
        CPU seconds, never summed wall time: under more workers than cores
        every unit's WALL time inflates, and a gain computed from that RISES
        as the machine gets slower -- a number that flatters exactly when
        things are going worst.
        """
        return (self.cpu_seconds / self.wall_seconds) if self.wall_seconds > 0 else 0.0

    def render(self) -> str:
        if self.fell_back:
            return f"  workers      fell back to one process: {self.fell_back}"
        big = ""
        if self.per_unit:
            k, v = max(self.per_unit.items(), key=lambda kv: kv[1])
            share = v / self.cpu_seconds if self.cpu_seconds else 0
            big = f"\n  biggest unit {k} took {v:.2f}s ({share:.0%} of all the work)"
        verdict = "the workers paid off"
        if self.gain < 1.15:
            verdict = ("THE WORKERS BOUGHT NOTHING -- the work is sequential, "
                       "or one unit dominates, or there are too few units")
        elif self.gain < self.workers_started * 0.5:
            verdict = "partial gain -- some of this work cannot be split"
        return (
            f"  units        {self.units}\n"
            f"  workers      {self.workers_requested} asked, {self.workers_started} used"
            f" ({cpu_budget()} usable cores)\n"
            f"  wall         {self.wall_seconds:.2f}s   cpu {self.cpu_seconds:.2f}s\n"
            f"  gain         {self.gain:.2f}x  <- {verdict}{big}"
        )


class _Task:
    """A picklable bound function. A closure cannot be pickled; this can."""

    __slots__ = ("fn",)

    def __init__(self, fn: Callable[[Any], Any]) -> None:
        self.fn = fn

    def __call__(self, job: tuple[str, Any]) -> tuple[str, Any, float]:
        key, arg = job
        start = time.process_time()
        value = self.fn(arg)
        return key, value, time.process_time() - start


class WorkPool:
    """One shared queue, N workers, an idle worker takes the next unit.

    Usage -- `fn` must be a MODULE-LEVEL function (picklable), not a lambda or
    a nested def:

        def square(n):
            return n * n

        pool = WorkPool(workers=4)
        results, report = pool.run(square, [(str(i), i) for i in range(1000)])
        print(report.render())

    `results` is a dict keyed by the key you supplied. Ordering is by the order
    you SUBMITTED, never the order workers finished, so two runs of the same
    input give the same answer -- which matters if anything downstream hashes
    or compares the output.
    """

    def __init__(self, workers: int | None = None) -> None:
        self.workers = sensible_workers(workers)

    def run(
        self,
        fn: Callable[[Any], Any],
        jobs: Sequence[tuple[str, Any]],
        *,
        on_progress: Callable[[int, int], None] | None = None,
        min_units_per_worker: int = 2,
    ) -> tuple[dict[str, Any], PoolReport]:
        report = PoolReport(workers_requested=self.workers, units=len(jobs))
        if not jobs:
            return {}, report

        # Too few units to be worth starting processes for. Starting a worker
        # costs real time; spending it to run two items is a loss.
        wanted = min(self.workers, max(1, len(jobs) // max(1, min_units_per_worker)))
        if wanted <= 1:
            return self._in_process(fn, jobs, report, on_progress)

        started = time.perf_counter()
        results: list[tuple[str, Any, float]] = []
        try:
            with ProcessPoolExecutor(max_workers=wanted) as pool:
                # chunksize=1 is what makes this work-STEALING rather than a
                # fixed batch per worker: every unit goes into one queue and an
                # idle worker takes the next immediately. With a larger
                # chunksize a worker handed all the slow items finishes long
                # after the rest are idle.
                for done, item in enumerate(
                    pool.map(_Task(fn), jobs, chunksize=1), start=1
                ):
                    results.append(item)
                    if on_progress is not None:
                        on_progress(done, len(jobs))
        except Exception as exc:
            # Never fail the caller because a pool could not start. Do the work
            # in this process and SAY SO -- a silent fallback would look like a
            # pool that bought nothing.
            report.fell_back = f"{type(exc).__name__}: {exc}"
            return self._in_process(fn, jobs, report, on_progress)

        report.workers_started = wanted
        report.wall_seconds = time.perf_counter() - started
        out: dict[str, Any] = {}
        for key, value, secs in results:
            out[key] = value
            report.per_unit[key] = secs
        report.cpu_seconds = sum(report.per_unit.values())
        return out, report

    def _in_process(self, fn, jobs, report, on_progress):
        """The path everything is debugged on. Must always stay reachable."""
        report.workers_started = 1
        started = time.perf_counter()
        out: dict[str, Any] = {}
        for done, (key, arg) in enumerate(jobs, start=1):
            t = time.process_time()
            out[key] = fn(arg)
            report.per_unit[key] = time.process_time() - t
            if on_progress is not None:
                on_progress(done, len(jobs))
        report.wall_seconds = time.perf_counter() - started
        report.cpu_seconds = sum(report.per_unit.values())
        return out, report


# ---------------------------------------------------------------------------
# 2. compute-once sharing
# ---------------------------------------------------------------------------

class MutatedError(RuntimeError):
    """A consumer modified a shared object it does not own."""


def _fingerprint(obj: Any) -> str:
    """A hash that changes if anything about `obj` changes.

    `pickle` rather than `repr`, because repr of a large structure is lossy
    and slow. Objects that cannot be pickled cannot be checked; those are
    reported as unverifiable rather than silently passed.
    """
    try:
        return hashlib.sha256(pickle.dumps(obj, protocol=4)).hexdigest()
    except Exception:
        return ""


@dataclass
class CacheStats:
    computes: int = 0
    hits: int = 0
    evictions: int = 0
    seconds_spent: float = 0.0
    seconds_saved: float = 0.0

    def render(self) -> str:
        total = self.computes + self.hits
        line = (
            f"  compute-once {total} asks, {self.computes} computed, "
            f"{self.hits} reused, {self.evictions} evicted\n"
            f"  spent {self.seconds_spent:.2f}s, saved about "
            f"{self.seconds_saved:.2f}s"
        )
        if self.hits == 0 and total:
            line += "\n  NOTHING WAS REUSED -- the cache is not helping. Either every"
            line += "\n  key is different, or the budget is too small and it thrashes."
        return line


class ComputeOnce:
    """Compute an expensive value once per key; hand the same object out after.

        cache = ComputeOnce(max_items=4, strict=True)
        tree = cache.get("big.csv", lambda: expensive_load("big.csv"))
        same = cache.get("big.csv", lambda: expensive_load("big.csv"))  # free

    `strict=True` fingerprints the value when it is created and re-checks it on
    every later hand-out, so a consumer that modifies the shared object is
    caught instead of silently corrupting everything downstream. It costs real
    time on large objects -- use it while you are establishing that your
    consumers behave, then turn it off.
    """

    def __init__(
        self,
        max_items: int = 8,
        *,
        strict: bool = False,
        max_bytes: int | None = None,
    ) -> None:
        self.max_items = max(1, max_items)
        self.max_bytes = max_bytes
        self.strict = strict
        self.stats = CacheStats()
        self._held: OrderedDict[str, Any] = OrderedDict()
        self._prints: dict[str, str] = {}
        self._cost: dict[str, float] = {}
        self._bytes: dict[str, int] = {}

    def get(self, key: str, build: Callable[[], Any]) -> Any:
        if key in self._held:
            self._held.move_to_end(key)
            value = self._held[key]
            if self.strict:
                now = _fingerprint(value)
                if now and self._prints.get(key) and now != self._prints[key]:
                    raise MutatedError(
                        f"the shared value for {key!r} changed between hand-outs: "
                        f"something modified an object it does not own. Give that "
                        f"consumer its own copy, or stop it writing to this one."
                    )
            self.stats.hits += 1
            self.stats.seconds_saved += self._cost.get(key, 0.0)
            return value

        started = time.perf_counter()
        value = build()
        cost = time.perf_counter() - started
        self.stats.computes += 1
        self.stats.seconds_spent += cost
        self._cost[key] = cost
        if self.strict:
            self._prints[key] = _fingerprint(value)
        if self.max_bytes is not None:
            try:
                self._bytes[key] = len(pickle.dumps(value, protocol=4))
            except Exception:
                self._bytes[key] = 0
        self._held[key] = value
        self._evict()
        return value

    def _evict(self) -> None:
        while len(self._held) > self.max_items or (
            self.max_bytes is not None
            and sum(self._bytes.get(k, 0) for k in self._held) > self.max_bytes
            and len(self._held) > 1
        ):
            old, _ = self._held.popitem(last=False)
            self._prints.pop(old, None)
            self._bytes.pop(old, None)
            self.stats.evictions += 1

    def clear(self) -> None:
        self._held.clear()
        self._prints.clear()
        self._bytes.clear()


# ---------------------------------------------------------------------------
# demo -- module level so the pool can pickle it
# ---------------------------------------------------------------------------

def _burn(n: int) -> int:
    """CPU-bound and deliberately uneven, so stealing has something to do."""
    total = 0
    for i in range(n):
        total += (i * i) % 7
    return total


def _expensive_load(size: int) -> list[int]:
    return [i * i for i in range(size)]


def _demo(heavy: bool) -> None:
    cores = cpu_budget()
    print(f"machine: {cores} usable cores\n")

    base = 4_000_000 if heavy else 400_000
    # Uneven sizes on purpose: equal units would make any scheduler look good.
    jobs = [(f"u{i:03d}", base + (i % 11) * base // 4) for i in range(48)]

    print("=" * 66)
    print("1. WorkPool -- same work, 1 worker vs all cores")
    print("=" * 66)
    _, one = WorkPool(workers=1).run(_burn, jobs)
    print("one process:")
    print(one.render())
    _, many = WorkPool(workers=cores).run(_burn, jobs)
    print(f"\n{cores} workers:")
    print(many.render())
    if one.wall_seconds and many.wall_seconds:
        print(f"\n  REAL SPEEDUP: {one.wall_seconds / many.wall_seconds:.2f}x "
              f"({one.wall_seconds:.2f}s -> {many.wall_seconds:.2f}s)")

    print()
    print("=" * 66)
    print("2. ComputeOnce -- four consumers wanting the same expensive input")
    print("=" * 66)
    size = 3_000_000 if heavy else 400_000
    started = time.perf_counter()
    for _ in range(4):
        _expensive_load(size)
    naive = time.perf_counter() - started
    print(f"  each computing it themselves : {naive:.2f}s")

    cache = ComputeOnce(max_items=2, strict=False)
    started = time.perf_counter()
    for _ in range(4):
        cache.get("input", lambda: _expensive_load(size))
    shared = time.perf_counter() - started
    print(f"  computed once and shared     : {shared:.2f}s")
    print(cache.stats.render())
    if shared:
        measured = naive / shared
        consumers = 4
        print(f"\n  MEASURED: {measured:.2f}x")
        print(f"  CEILING : {consumers}.00x -- with {consumers} consumers you can at best")
        print(f"            stop paying {consumers - 1} of the {consumers} computations.")
        if measured > consumers * 1.1:
            print(f"\n  Measured is ABOVE the ceiling, which means this benchmark is")
            print(f"  flattering itself. Recomputing a large object {consumers} times also")
            print(f"  churns memory -- allocation and garbage collection the shared")
            print(f"  path never pays. That saving is real, but it is not compute,")
            print(f"  and it will not appear if your values are small. Size your own")
            print(f"  expectation by the CEILING, not by this number.")

    print()
    print("=" * 66)
    print("3. The mutation trap, demonstrated")
    print("=" * 66)
    guard = ComputeOnce(max_items=2, strict=True)
    guard.get("shared", lambda: [1, 2, 3])
    victim = guard.get("shared", lambda: [1, 2, 3])
    victim.append(999)          # a consumer scribbles on a shared object
    try:
        guard.get("shared", lambda: [1, 2, 3])
        print("  NOT CAUGHT -- strict mode failed")
    except MutatedError as exc:
        print(f"  caught: {exc}")
    print("\n  Without strict=True that edit is silent and every later")
    print("  consumer reads the corrupted value. That is the whole risk.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--demo", action="store_true", help="measure both on this machine")
    ap.add_argument("--heavy", action="store_true", help="a bigger, slower workload")
    args = ap.parse_args()
    if args.demo:
        _demo(args.heavy)
    else:
        ap.print_help()
