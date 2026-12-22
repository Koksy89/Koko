#!/usr/bin/env python3
"""task_manager_2.py -- spread work across CPU cores, and compute shared inputs once.

Standalone: one file, standard library only, Python 3.11+.

    python3 task_manager_2.py --demo          # prove it on this machine
    python3 task_manager_2.py --demo --heavy  # the same with more work

    from task_manager_2 import WorkPool

    def score(item):                 # a normal top-level function
        return item * 2

    if __name__ == "__main__":       # required on macOS and Windows
        jobs = [(str(i), i) for i in range(1000)]
        results, report = WorkPool(workers=8).run(score, jobs)
        print(report.render())

HOW WorkPool SHARES THE WORK
  - One queue. Whichever core is free takes the next batch.
  - Batches size themselves from how long tasks really take: tiny tasks travel
    together, long tasks travel alone.
  - A core that is stuck on a slow batch hands back the tasks it has not
    started, and the free cores take them.

EACH TASK RUNS AT MOST ONCE
  - A task that raises is reported; nothing is run again because of it.
  - A worker process that dies is reported with the exact tasks that MAY have
    run (`uncertain`) and those that certainly did not (`not_run`). Nothing is
    re-run for you, because only you know whether a repeat is safe.

GETTING THE MOST OUT OF IT
  - Several runs in a row: keep one pool open, so starting it is paid once.
        with WorkPool(workers=8) as pool:
            pool.run(...); pool.run(...)
  - Every task needs the same big input: pass it as `shared=`. It is sent once
    per worker instead of once per task, and your function becomes
    fn(shared, item). Treat it as read-only.
  - You know roughly which tasks are long: pass `cost=`, a function giving each
    item's relative size. The longest start first, so none is left to the end.

WHAT IT CANNOT DO
  - Split ONE task. Work is shared across tasks, never inside one.
  - Beat a plain loop on a few milliseconds of work: starting processes costs
    more than that (more on macOS/Windows than on Linux).
  - Go faster with more workers than cores.
  - Speed up waiting (network, disk). Use threads for that.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import multiprocessing
import os
import pickle
import signal
import tempfile
import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, BrokenExecutor, ProcessPoolExecutor, wait
from dataclasses import dataclass, field
from functools import partial
from queue import SimpleQueue
from typing import Any

__all__ = [
    "WorkPool", "PoolReport", "TaskError", "WorkerCrashed",
    "ComputeOnce", "CacheStats", "MutatedError", "cpu_budget",
]

#: How much work a batch should hold. Handing over a batch costs a fraction of
#: a millisecond, so this keeps that cost near 1% while staying responsive.
BATCH_SECONDS = 0.03
#: A worker still inside a batch after this long returns what it has not started.
TIME_BOX_SECONDS = 0.1
MAX_BATCH = 16_384
#: Function + shared data above this size goes through a temporary file that
#: each worker reads once, rather than travelling with every batch.
INLINE_BYTES = 32_768
PROGRESS_SECONDS = 0.05

_UNSET: Any = object()
_PENDING: Any = object()

_GUARD_HELP = (
    "put the code that starts the work under `if __name__ == \"__main__\":` -- "
    "macOS and Windows re-import your script in every worker process"
)


def cpu_budget() -> int:
    """Cores this process may use: the affinity mask where there is one."""
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):  # macOS, Windows
        return max(1, os.cpu_count() or 1)


# ---------------------------------------------------------------------------
# errors and the report
# ---------------------------------------------------------------------------


class TaskError(RuntimeError):
    """A task raised. The original exception is `__cause__`.

    `results` holds every task that finished, `failures` every task that
    raised, `not_run` the keys that were never started.
    """

    def __init__(self, message: str, *, key: str, results: dict[str, Any],
                 failures: dict[str, BaseException], not_run: list[str]) -> None:
        super().__init__(message)
        self.key = key
        self.results = results
        self.failures = failures
        self.not_run = not_run


class WorkerCrashed(RuntimeError):
    """A worker process died (killed, out of memory, crashed in C code).

    `uncertain` are the keys handed out but never reported back: each MAY have
    run. `not_run` certainly did not. `results` holds everything that finished.
    """

    def __init__(self, message: str, *, results: dict[str, Any],
                 failures: dict[str, BaseException], uncertain: list[str],
                 not_run: list[str]) -> None:
        super().__init__(message)
        self.results = results
        self.failures = failures
        self.uncertain = uncertain
        self.not_run = not_run


@dataclass
class PoolReport:
    """What the workers actually bought, measured on this run."""

    workers_requested: int = 0
    workers_started: int = 0
    units: int = 0
    batches: int = 0
    #: Tasks returned unstarted by a busy worker and given to a free one.
    handed_back: int = 0
    startup_seconds: float = 0.0
    #: Everything, start-up included.
    wall_seconds: float = 0.0
    #: Processor time spent inside your tasks.
    cpu_seconds: float = 0.0
    #: Elapsed time spent inside your tasks, added up over the workers.
    busy_seconds: float = 0.0
    slowest_key: str = ""
    slowest_seconds: float = 0.0
    #: Tasks that raised. Only non-empty here with `on_error="collect"`.
    failures: dict[str, BaseException] = field(default_factory=dict)
    #: Why some or all tasks ran in this process instead of a worker.
    fell_back: str = ""

    @property
    def gain(self) -> float:
        """Processor seconds of work done per second of waiting. 1.0 = no gain."""
        return self.cpu_seconds / self.wall_seconds if self.wall_seconds > 0 else 0.0

    def _verdict(self) -> str:
        if self.workers_started <= 1:
            return "one process, so nothing was shared"
        if self.cpu_seconds < 0.5 * self.busy_seconds:
            return "the tasks mostly WAIT rather than compute; threads suit that better"
        if self.gain >= 0.7 * min(self.workers_started, cpu_budget()):
            return "the workers paid off"
        if self.slowest_seconds > 0.5 * self.wall_seconds:
            return "held back by one long task; split it if you can"
        if self.startup_seconds > 0.3 * self.wall_seconds:
            return "too little work to pay for starting the workers"
        if self.gain < 1.15:
            return "THE WORKERS BOUGHT NOTHING; the tasks are too small to hand over"
        return "partial gain"

    def render(self) -> str:
        lines = [
            f"  tasks        {self.units:,} in {self.batches:,} batches, "
            f"{self.handed_back:,} moved to a free core",
            f"  workers      {self.workers_requested} asked, {self.workers_started} used "
            f"({cpu_budget()} usable cores)",
            f"  time         {self.wall_seconds:.2f}s, of which start-up "
            f"{self.startup_seconds:.2f}s; processor {self.cpu_seconds:.2f}s",
            f"  gain         {self.gain:.2f}x  <- {self._verdict()}",
        ]
        if self.slowest_key:
            lines.append(f"  slowest task {self.slowest_key} took {self.slowest_seconds:.2f}s")
        if self.workers_requested > cpu_budget():
            lines.append("  note         more workers than cores: they take turns, not extra speed")
        if self.failures:
            lines.append(f"  FAILED       {len(self.failures)} task(s), see report.failures")
        if self.fell_back:
            lines.append(f"  note         ran in this process: {self.fell_back}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# inside a worker process
# ---------------------------------------------------------------------------

_loaded: tuple[str, Callable[[Any], Any]] | None = None


def _start_worker() -> None:
    # Ctrl-C reaches the whole process group; the parent handles it for all.
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _hello() -> int:
    return os.getpid()


def _bind(fn: Callable[..., Any], shared: tuple[Any, ...]) -> Callable[[Any], Any]:
    if not shared:
        return fn
    return partial(fn, shared[0])


def _load(token: str, source: bytes | str) -> Callable[[Any], Any]:
    """The function (with its shared data), read once per worker per run."""
    global _loaded
    if _loaded is None or _loaded[0] != token:
        _loaded = None  # free the previous run's data before loading this one's
        if isinstance(source, str):
            with open(source, "rb") as handle:
                fn, shared = pickle.load(handle)
        else:
            fn, shared = pickle.loads(source)
        _loaded = (token, _bind(fn, shared))
    return _loaded[1]


def _portable(exc: BaseException) -> tuple[bytes | None, str, str]:
    """An exception in a form that is certain to reach the parent."""
    trace = "".join(traceback.format_exception(exc))
    raw: bytes | None
    try:
        raw = pickle.dumps(exc)
        pickle.loads(raw)
    except Exception:
        raw = None
    return raw, f"{type(exc).__name__}: {exc}", trace


def _pack(values: list[Any], failed: list[tuple[int, Any]]) -> bytes:
    """Pickle the results; one that cannot travel becomes that task's failure."""
    try:
        return pickle.dumps(values, protocol=5)
    except Exception:
        for i, value in enumerate(values):
            try:
                pickle.dumps(value, protocol=5)
            except Exception as exc:
                values[i] = None
                failed.append((i, _portable(TypeError(
                    f"the task finished but its result cannot be sent back: {exc}"))))
        return pickle.dumps(values, protocol=5)


def _run_batch(token: str, source: bytes | str, blob: bytes, stop_on_error: bool) -> tuple[Any, ...]:
    """Run a batch in order. Returns early, saying how far it got, when the
    time box is up or (if asked) at the first failure."""
    try:
        call = _load(token, source)
        items = pickle.loads(blob)
    except Exception as exc:
        return (f"{type(exc).__name__}: {exc}",)  # no task was started
    values: list[Any] = []
    failed: list[tuple[int, Any]] = []
    slowest, slowest_at = 0.0, 0
    clock = time.perf_counter
    cpu = time.process_time()
    begun = last = clock()
    deadline = begun + TIME_BOX_SECONDS
    for item in items:
        try:
            values.append(call(item))
        except (Exception, SystemExit) as exc:
            failed.append((len(values), _portable(exc)))
            values.append(None)
            if stop_on_error:
                last = clock()
                break
        now = clock()
        if now - last > slowest:
            slowest, slowest_at = now - last, len(values) - 1
        last = now
        if now >= deadline:
            break
    cpu = time.process_time() - cpu
    done = len(values)
    return done, _pack(values, failed), failed, cpu, last - begun, slowest, slowest_at


# ---------------------------------------------------------------------------
# in the parent
# ---------------------------------------------------------------------------


class _Backlog:
    """Task numbers still to hand out; returned ones go out first."""

    def __init__(self, order: list[int]) -> None:
        self._order = order
        self._next = 0
        self._returned: list[list[int]] = []
        self._size = len(order)

    def __len__(self) -> int:
        return self._size

    def take(self, count: int) -> list[int]:
        if self._returned:
            piece = self._returned.pop()
            if len(piece) > count:
                self._returned.append(piece[count:])
                piece = piece[:count]
        else:
            piece = self._order[self._next:self._next + count]
            self._next += len(piece)
        self._size -= len(piece)
        return piece

    def give_back(self, piece: list[int]) -> None:
        if piece:
            self._returned.append(piece)
            self._size += len(piece)


class _Run:
    """The bookkeeping of one `run` call."""

    def __init__(self, jobs: list[tuple[str, Any]], order: list[int], report: PoolReport,
                 stop_on_error: bool, on_progress: Callable[[int, int], None] | None) -> None:
        self.keys = [key for key, _ in jobs]
        self.items = [item for _, item in jobs]
        # Filled in place, so results keep the order the jobs were given in.
        self.results: dict[str, Any] = dict.fromkeys(self.keys, _PENDING)
        self.failures: dict[str, BaseException] = {}
        self.backlog = _Backlog(order)
        self.report = report
        self.stop_on_error = stop_on_error
        self.finished = 0
        self._on_progress = on_progress
        self._told = 0.0

    @property
    def stopping(self) -> bool:
        return self.stop_on_error and bool(self.failures)

    def fail(self, index: int, exc: BaseException) -> None:
        self.failures[self.keys[index]] = exc
        self.results.pop(self.keys[index], None)

    def progress(self) -> None:
        if self._on_progress is None:
            return
        now = time.perf_counter()
        if self.finished == len(self.keys) or now - self._told >= PROGRESS_SECONDS:
            self._told = now
            self._on_progress(self.finished, len(self.keys))

    def slowest(self, index: int, seconds: float) -> None:
        if seconds > self.report.slowest_seconds:
            self.report.slowest_seconds = seconds
            self.report.slowest_key = self.keys[index]

    def absorb(self, batch: list[int], out: tuple[Any, ...]) -> None:
        """Take in one batch's outcome; unstarted tasks go back in the queue."""
        done, blob, failed, cpu, busy, slowest, slowest_at = out
        try:
            values = pickle.loads(blob)
        except Exception as exc:
            error = TypeError(f"the task finished but its result cannot be rebuilt: {exc}")
            for index in batch[:done]:
                self.fail(index, error)
        else:
            keys, results = self.keys, self.results
            for index, value in zip(batch, values):
                results[keys[index]] = value
            for at, (raw, text, trace) in failed:
                original: BaseException = RuntimeError(text)
                if raw:
                    with contextlib.suppress(Exception):
                        original = pickle.loads(raw)
                original.add_note(f"\nIn the worker process:\n{trace}")
                self.fail(batch[at], original)
        self.backlog.give_back(batch[done:])
        self.finished += done
        report = self.report
        report.batches += 1
        report.handed_back += len(batch) - done
        report.cpu_seconds += cpu
        report.busy_seconds += busy
        self.slowest(batch[slowest_at], slowest)
        self.progress()

    def here(self, call: Callable[[Any], Any], indices: Iterable[int]) -> None:
        """Run tasks in this process, with the same rules as a worker."""
        clock = time.perf_counter
        cpu = time.process_time()
        begun = last = clock()
        for index in indices:
            try:
                self.results[self.keys[index]] = call(self.items[index])
            except (Exception, SystemExit) as exc:
                self.fail(index, exc)
            now = clock()
            self.slowest(index, now - last)
            last = now
            self.finished += 1
            self.progress()
            if self.stopping:
                break
        self.report.batches += 1
        self.report.cpu_seconds += time.process_time() - cpu
        self.report.busy_seconds += last - begun

    def unfinished(self) -> list[str]:
        return [key for key, value in self.results.items() if value is _PENDING]

    def done_results(self) -> dict[str, Any]:
        return {k: v for k, v in self.results.items() if v is not _PENDING}


@contextlib.contextmanager
def _share_math_threads(workers: int) -> Iterator[None]:
    """Stop numpy & co. from starting one thread per core in EVERY worker.

    Read by those libraries as a new process loads them, so this matters on
    macOS and Windows. A value you have set yourself is left alone.
    """
    names = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
             "VECLIB_MAXIMUM_THREADS")
    added = [name for name in names if name not in os.environ]
    for name in added:
        os.environ[name] = str(max(1, cpu_budget() // workers))
    try:
        yield
    finally:
        for name in added:
            os.environ.pop(name, None)


class WorkPool:
    """Run independent tasks across `workers` cores. Default: every core.

    See the top of this file for how the work is shared and what is promised.
    `start_method` is Python's process start method; leave it unset.
    """

    def __init__(self, workers: int | None = None, *, start_method: str | None = None) -> None:
        self.workers = workers if workers and workers > 0 else cpu_budget()
        self._context = multiprocessing.get_context(start_method)
        self._keep_open = False
        self._executor: ProcessPoolExecutor | None = None

    def __enter__(self) -> WorkPool:
        self._keep_open = True
        return self

    def __exit__(self, *_: object) -> None:
        self._keep_open = False
        self.close()

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

    def run(
        self,
        fn: Callable[..., Any],
        jobs: Iterable[tuple[str, Any]],
        *,
        shared: Any = _UNSET,
        cost: Callable[[Any], float] | None = None,
        on_error: str = "raise",
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[dict[str, Any], PoolReport]:
        """Run every `(key, item)` job once. Returns `(results, report)`.

        `results` maps each key to its value, in the order the jobs were given.
        on_error="raise" stops at the first failing task and raises TaskError;
        "collect" finishes the rest and lists failures in `report.failures`.
        `on_progress(done, total)` is called about 20 times a second.
        """
        # A worker re-importing an unguarded script arrives here. Carrying on
        # would run every task again in every worker.
        if getattr(multiprocessing.current_process(), "_inheriting", False):
            raise RuntimeError(f"stopped before running your tasks twice: {_GUARD_HELP}")
        if on_error not in ("raise", "collect"):
            raise ValueError(f'on_error must be "raise" or "collect", not {on_error!r}')

        begun = time.perf_counter()
        jobs = list(jobs)
        order = list(range(len(jobs)))
        if cost is not None:
            sizes = [cost(item) for _, item in jobs]
            order.sort(key=sizes.__getitem__, reverse=True)
        report = PoolReport(workers_requested=self.workers, units=len(jobs))
        run = _Run(jobs, order, report, on_error == "raise", on_progress)
        if len(run.results) != len(jobs):
            raise ValueError("two jobs have the same key; one result would overwrite the other")
        if not jobs:
            return {}, report

        extra = () if shared is _UNSET else (shared,)
        uncertain: list[int] = []
        crashed = False
        if min(self.workers, len(jobs)) > 1:
            crashed = self._in_workers(run, fn, extra, uncertain)
        if not crashed and not run.stopping and len(run.backlog):
            report.workers_started = max(1, report.workers_started)
            run.here(_bind(fn, extra), self._everything(run.backlog))
        report.failures = run.failures
        report.wall_seconds = time.perf_counter() - begun
        self._raise_if_needed(run, crashed, uncertain)
        return run.results, report

    @staticmethod
    def _everything(backlog: _Backlog) -> Iterator[int]:
        while len(backlog):
            yield from backlog.take(len(backlog))

    @staticmethod
    def _raise_if_needed(run: _Run, crashed: bool, uncertain: list[int]) -> None:
        if not crashed and not run.stopping:
            return
        maybe = [run.keys[index] for index in uncertain]
        known = set(maybe)
        not_run = [key for key in run.unfinished() if key not in known]
        results = run.done_results()
        tally = f"{len(results)} finished, {len(not_run)} never started"
        if crashed:
            raise WorkerCrashed(
                f"a worker process died (killed, out of memory, or a crash in C code): "
                f"{tally}, {len(maybe)} may have run -- see .uncertain. Nothing was re-run.",
                results=results, failures=run.failures, uncertain=maybe, not_run=not_run)
        key, first = next(iter(run.failures.items()))
        raise TaskError(
            f"task {key!r} failed: {type(first).__name__}: {first} ({tally}; nothing ran twice)",
            key=key, results=results, failures=run.failures, not_run=not_run) from first

    # -- worker processes ---------------------------------------------------

    def _open(self, count: int) -> tuple[ProcessPoolExecutor | None, str]:
        """A pool with at least one worker known to be alive, or why not.

        No task is sent until a worker has answered, so failing here is always
        safe to recover from: nothing has run.
        """
        if self._executor is not None:
            return self._executor, ""
        executor = None
        try:
            with _share_math_threads(count):
                executor = ProcessPoolExecutor(count, mp_context=self._context,
                                               initializer=_start_worker)
                hellos = [executor.submit(_hello) for _ in range(count)]
                wait(hellos, return_when=FIRST_COMPLETED)[0].pop().result()
        except (BrokenExecutor, OSError, ImportError, ValueError, RuntimeError) as exc:
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
            return None, f"workers could not start ({type(exc).__name__}). Usual cause: {_GUARD_HELP}"
        if self._keep_open:
            self._executor = executor
        return executor, ""

    def _abandon(self, executor: ProcessPoolExecutor) -> None:
        """Stop the workers now, whatever they are doing."""
        self._executor = None
        processes = list((getattr(executor, "_processes", None) or {}).values())
        executor.shutdown(wait=False, cancel_futures=True)
        for process in processes:
            process.terminate()

    def _in_workers(self, run: _Run, fn: Callable[..., Any], extra: tuple[Any, ...],
                    uncertain: list[int]) -> bool:
        """Share the backlog out. True if a worker process died.

        Whatever is left in the backlog afterwards was never started, and is
        safe for the caller to run in this process.
        """
        report = run.report
        try:
            payload = pickle.dumps((fn, extra), protocol=5)
        except Exception as exc:
            report.fell_back = (f"the function or shared data cannot be sent to another process "
                                f"({exc}); define the function at the top level of a .py file")
            return False

        begun = time.perf_counter()
        count = self.workers if self._keep_open else min(self.workers, len(run.backlog))
        executor, report.fell_back = self._open(count)
        report.startup_seconds = time.perf_counter() - begun
        if executor is None:
            return False
        report.workers_started = count

        token = f"{os.getpid()}-{time.monotonic_ns()}"
        source: bytes | str = payload
        spool = ""
        try:
            if len(payload) > INLINE_BYTES:
                handle, spool = tempfile.mkstemp(prefix="task_manager_")
                with open(handle, "wb") as out:
                    out.write(payload)
                source = spool
            crashed = self._dispatch(run, executor, count, token, source, uncertain)
        except BaseException:  # Ctrl-C, or an error in on_progress
            self._abandon(executor)
            raise
        finally:
            if spool:
                os.unlink(spool)
        if crashed:
            self._abandon(executor)
        elif not self._keep_open:
            executor.shutdown(wait=True)
        return crashed

    def _dispatch(self, run: _Run, executor: ProcessPoolExecutor, count: int, token: str,
                  source: bytes | str, uncertain: list[int]) -> bool:
        backlog, items, report = run.backlog, run.items, run.report
        answers: SimpleQueue[Any] = SimpleQueue()
        flying: dict[Any, list[int]] = {}
        stay: list[int] = []  # items that cannot be sent to another process
        each = 0.0  # seconds per task, as currently measured
        crashed = halted = False
        while True:
            # One batch waiting per worker hides the hand-over delay. Pointless
            # for long tasks, and it would only widen `uncertain` after a crash.
            window = count * 2 if 0.0 < each < BATCH_SECONDS else count
            while len(backlog) and len(flying) < window and not (halted or run.stopping):
                size = 1
                if each > 0.0:
                    # Shrinks towards the end so the cores finish together.
                    fair = len(backlog) // (2 * count) + 1
                    size = max(1, min(int(BATCH_SECONDS / each), fair, MAX_BATCH))
                batch = backlog.take(size)
                try:
                    blob = pickle.dumps([items[index] for index in batch], protocol=5)
                except Exception:
                    good, bad = self._sendable(items, batch)
                    stay += bad
                    backlog.give_back(good)
                    continue
                try:
                    future = executor.submit(_run_batch, token, source, blob, run.stop_on_error)
                except BrokenExecutor:
                    backlog.give_back(batch)
                    crashed = halted = True
                    break
                flying[future] = batch
                future.add_done_callback(answers.put)
            if not flying:
                break
            future = answers.get()
            batch = flying.pop(future)
            if future.cancelled():
                backlog.give_back(batch)
                continue
            if future.exception() is not None:
                uncertain += batch
                crashed = halted = True
                continue
            out = future.result()
            if len(out) == 1:  # the worker could not load the work: nothing started
                backlog.give_back(batch)
                report.fell_back = (f"a worker could not load the function or its data ({out[0]}); "
                                    f"define it at the top level of a .py file")
                halted = True
                continue
            run.absorb(batch, out)
            measured = out[4] / out[0]
            each = max(1e-9, measured if each == 0.0 else 0.5 * (each + measured))
            if run.stopping:
                for other in list(flying):
                    other.cancel()
        if stay:
            backlog.give_back(stay)
            report.fell_back = report.fell_back or (
                f"{len(stay)} item(s) cannot be sent to another process")
        return crashed

    @staticmethod
    def _sendable(items: list[Any], batch: list[int]) -> tuple[list[int], list[int]]:
        good: list[int] = []
        bad: list[int] = []
        for index in batch:
            try:
                pickle.dumps(items[index], protocol=5)
            except Exception:
                bad.append(index)
            else:
                good.append(index)
        return good, bad


# ---------------------------------------------------------------------------
# compute once, share
# ---------------------------------------------------------------------------


class MutatedError(RuntimeError):
    """A consumer modified a shared object it does not own."""


def _pickled(value: Any) -> bytes | None:
    try:
        return pickle.dumps(value, protocol=5)
    except Exception:
        return None


@dataclass
class CacheStats:
    computes: int = 0
    hits: int = 0
    evictions: int = 0
    #: Values `strict` could not check, because they cannot be pickled.
    unverifiable: int = 0
    seconds_spent: float = 0.0
    seconds_saved: float = 0.0

    def render(self) -> str:
        asks = self.computes + self.hits
        lines = [
            f"  compute-once {asks} asks, {self.computes} computed, {self.hits} reused, "
            f"{self.evictions} evicted",
            f"  spent {self.seconds_spent:.2f}s, saved about {self.seconds_saved:.2f}s",
        ]
        if asks and not self.hits:
            lines.append("  NOTHING WAS REUSED: every key differs, or the limits are too small")
        if self.unverifiable:
            lines.append(f"  NOT CHECKED for changes: {self.unverifiable} value(s) strict mode cannot read")
        return "\n".join(lines)


@dataclass
class _Held:
    value: Any
    seconds: float
    size: int
    mark: str


class ComputeOnce:
    """Build an expensive value once per key, then hand out the same object.

        cache = ComputeOnce(max_items=4)
        table = cache.get("big.csv", lambda: load("big.csv"))
        again = cache.get("big.csv", lambda: load("big.csv"))  # free

    Safe to use from several threads: two asking for the same key get one
    computation. It lives in one process -- to give a value to WorkPool's
    workers, pass it as `shared=`.

    `strict=True` raises MutatedError if a consumer changed the shared object.
    It re-reads the whole object on every ask, so use it while testing.
    `max_bytes` bounds the total held, measured by pickled size.
    """

    def __init__(self, max_items: int = 8, *, strict: bool = False,
                 max_bytes: int | None = None) -> None:
        self.max_items = max(1, max_items)
        self.max_bytes = max_bytes
        self.strict = strict
        self.stats = CacheStats()
        self._held: OrderedDict[str, _Held] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self._building: dict[str, threading.Lock] = {}

    def get(self, key: str, build: Callable[[], Any]) -> Any:
        with self._lock:
            entry = self._reuse(key)
            gate = None if entry else self._building.setdefault(key, threading.Lock())
        if entry is None:
            assert gate is not None
            with gate:
                with self._lock:
                    entry = self._reuse(key)  # another thread may have built it
                if entry is None:
                    return self._build(key, build)
        if self.strict and entry.mark and self._mark(_pickled(entry.value)) != entry.mark:
            raise MutatedError(
                f"the shared value for {key!r} changed between hand-outs: something modified "
                f"an object it does not own. Give that consumer its own copy, or stop it "
                f"writing to this one.")
        return entry.value

    def _reuse(self, key: str) -> _Held | None:
        entry = self._held.get(key)
        if entry is not None:
            self._held.move_to_end(key)
            self.stats.hits += 1
            self.stats.seconds_saved += entry.seconds
        return entry

    def _build(self, key: str, build: Callable[[], Any]) -> Any:
        begun = time.perf_counter()
        value = build()
        seconds = time.perf_counter() - begun
        raw = _pickled(value) if self.strict or self.max_bytes is not None else None
        entry = _Held(value, seconds, len(raw or b""), self._mark(raw) if self.strict else "")
        with self._lock:
            self.stats.computes += 1
            self.stats.seconds_spent += seconds
            if self.strict and raw is None:
                self.stats.unverifiable += 1
            self._held[key] = entry
            self._bytes += entry.size
            self._building.pop(key, None)
            while len(self._held) > self.max_items or (
                self.max_bytes is not None and self._bytes > self.max_bytes and len(self._held) > 1
            ):
                self._bytes -= self._held.popitem(last=False)[1].size
                self.stats.evictions += 1
        return value

    @staticmethod
    def _mark(raw: bytes | None) -> str:
        return hashlib.sha256(raw).hexdigest() if raw is not None else ""

    def clear(self) -> None:
        with self._lock:
            self._held.clear()
            self._bytes = 0


# ---------------------------------------------------------------------------
# demo
# ---------------------------------------------------------------------------


def _burn(n: int) -> int:
    total = 0
    for i in range(n):
        total += (i * i) % 7
    return total


def _loop(sizes: list[int]) -> None:
    for size in sizes:
        _burn(size)


def _seconds(run: Callable[[], Any]) -> float:
    begun = time.perf_counter()
    run()
    return time.perf_counter() - begun


def _race(*runs: Callable[[], Any]) -> list[float]:
    """The fastest of three turns each. They take turns so that a slow moment
    on the machine is not charged to only one of them."""
    turns = [[_seconds(run) for run in runs] for _ in range(3)]
    return [min(column) for column in zip(*turns)]


def _demo(heavy: bool, workers: int | None) -> None:
    pool = WorkPool(workers)
    scale = 8 if heavy else 1
    print(f"{cpu_budget()} usable cores, {pool.workers} workers\n")
    loads = [
        ("48 uneven tasks", [300_000 * scale + (i % 11) * 80_000 * scale for i in range(48)]),
        ("one task per worker", [4_000_000 * scale] * pool.workers),
        ("20,000 small tasks", [1_000 * scale] * 20_000),
        ("small tasks, then big ones", [1_000] * 2_000 + [1_500_000 * scale] * 8),
    ]
    print(f"{'':28}{'plain loop':>11}{'WorkPool':>11}{'faster':>9}")
    for name, sizes in loads:
        jobs = [(str(i), size) for i, size in enumerate(sizes)]
        loop, ours = _race(partial(_loop, sizes), partial(pool.run, _burn, jobs))
        print(f"{name:28}{loop:>10.2f}s{ours:>10.2f}s{loop / ours:>8.2f}x")
    print("\nThe last run in detail:")
    print(pool.run(_burn, jobs)[1].render())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Spread work across CPU cores.")
    parser.add_argument("--demo", action="store_true", help="measure it on this machine")
    parser.add_argument("--heavy", action="store_true", help="more work per task")
    parser.add_argument("--workers", type=int, default=None, help="cores to use (default: all)")
    options = parser.parse_args()
    if options.demo:
        _demo(options.heavy, options.workers)
    else:
        parser.print_help()
