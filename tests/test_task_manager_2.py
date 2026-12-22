"""`tools/task_manager_2.py`: every task at most once, right answers, shared evenly.

Each task that matters here writes its own number to a file when it starts, so
"ran once" is counted rather than inferred. The spawn start method is used
wherever macOS behaves differently from Linux.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

from task_manager_2 import (  # noqa: E402
    ComputeOnce,
    MutatedError,
    TaskError,
    WorkerCrashed,
    WorkPool,
)

METHODS = ("fork", "spawn") if sys.platform.startswith("linux") else ("spawn",)


def square(n: int) -> int:
    return n * n


def _log(path: str, number: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.write(fd, f"{number}\n".encode())
    os.close(fd)


def logged(arg: tuple[str, int, str]) -> int:
    path, number, action = arg
    _log(path, number)
    if action == "raise":
        raise ValueError(f"task {number} is broken")
    if action == "exit":
        sys.exit(3)
    if action == "die":
        os.kill(os.getpid(), signal.SIGKILL)
    if action.startswith("sleep"):
        time.sleep(float(action[5:]))
    return number


def add(shared: dict[str, int], n: int) -> int:
    return shared["base"] + n


def pid_after(seconds: float) -> int:
    time.sleep(seconds)
    return os.getpid()


def unsendable_result(n: int) -> object:
    return (lambda: n) if n == 3 else n


class NeedsTwo(Exception):
    """Pickles, but cannot be rebuilt: the classic custom-exception trap."""

    def __init__(self, a: int, b: int) -> None:
        super().__init__("two")


def raise_needs_two(n: int) -> int:
    raise NeedsTwo(1, 2)


def _jobs(path: Path, count: int, special: dict[int, str] | None = None) -> list:
    special = special or {}
    return [(f"k{i}", (str(path), i, special.get(i, ""))) for i in range(count)]


def _ran(path: Path) -> Counter:
    return Counter(int(line) for line in path.read_text().split()) if path.exists() else Counter()


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("workers", [1, 2, 4, 8])
def test_right_answers_in_submission_order(workers: int, method: str) -> None:
    jobs = [(str(i), i) for i in range(3000)]
    results, report = WorkPool(workers, start_method=method).run(square, jobs)
    assert list(results.items()) == [(str(i), i * i) for i in range(3000)]
    assert report.workers_started == workers and not report.fell_back


def test_every_task_runs_exactly_once(tmp_path: Path) -> None:
    log = tmp_path / "log"
    # Quick tasks teach the pool to use big batches; the sleeps then overrun
    # them, so tasks really are handed back and shared out again.
    special = {i: "sleep0.05" for i in range(1500, 1530)}
    _, report = WorkPool(4).run(logged, _jobs(log, 3000, special))
    assert _ran(log) == Counter(range(3000))
    assert report.handed_back > 0, "nothing was redistributed, so this proved less than it claims"


@pytest.mark.parametrize("workers", [1, 4])
def test_a_failing_task_never_causes_a_second_run(workers: int, tmp_path: Path) -> None:
    log = tmp_path / "log"
    with pytest.raises(TaskError) as caught:
        WorkPool(workers).run(logged, _jobs(log, 200, {5: "raise"}))
    error, ran = caught.value, _ran(log)
    assert max(ran.values()) == 1
    assert error.key == "k5" and isinstance(error.__cause__, ValueError)
    # The three lists account for every job, and each is true.
    assert {f"k{i}" for i in ran} == set(error.results) | {"k5"}
    assert set(error.not_run) == {f"k{i}" for i in range(200)} - {f"k{i}" for i in ran}


@pytest.mark.parametrize("workers", [1, 4])
def test_collect_finishes_the_rest(workers: int, tmp_path: Path) -> None:
    log = tmp_path / "log"
    results, report = WorkPool(workers).run(
        logged, _jobs(log, 200, {5: "raise", 90: "exit"}), on_error="collect")
    assert _ran(log) == Counter(range(200))
    assert set(report.failures) == {"k5", "k90"} and len(results) == 198


@pytest.mark.parametrize("method", METHODS)
def test_a_dead_worker_is_reported_not_rerun(method: str, tmp_path: Path) -> None:
    log = tmp_path / "log"
    jobs = _jobs(log, 60, {i: "sleep0.02" for i in range(60)} | {20: "die"})
    with pytest.raises(WorkerCrashed) as caught:
        WorkPool(4, start_method=method).run(logged, jobs)
    error, ran = caught.value, _ran(log)
    assert max(ran.values()) == 1
    assert "k20" in error.uncertain
    assert not set(error.not_run) & {f"k{i}" for i in ran}, "a task listed as not run did run"
    assert len(error.results) + len(error.uncertain) + len(error.not_run) == 60


@pytest.mark.parametrize("guarded", [True, False])
def test_a_script_on_macos_rules_runs_once(guarded: bool, tmp_path: Path) -> None:
    """Without the `__main__` guard every worker re-imports the script. The
    work must still happen once, in the parent, and say why."""
    log = tmp_path / "log"
    body = """
        results, report = WorkPool(3, start_method="spawn").run(
            task, [(str(i), i) for i in range(30)])
        print("SUM", sum(results.values()), "FELL_BACK", bool(report.fell_back))
    """
    body = textwrap.dedent(body)
    if guarded:
        body = "if __name__ == '__main__':\n" + textwrap.indent(body, "    ")
    script = tmp_path / "script.py"
    script.write_text(textwrap.dedent(f"""
        import os, sys
        sys.path.insert(0, {str(TOOLS)!r})
        from task_manager_2 import WorkPool
        def task(n):
            fd = os.open({str(log)!r}, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            os.write(fd, f"{{n}}\\n".encode()); os.close(fd)
            return n
    """) + body)
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    assert f"SUM {sum(range(30))} FELL_BACK {not guarded}" in out.stdout, out.stderr[-2000:]
    assert _ran(log) == Counter(range(30))


def test_a_function_that_cannot_travel_runs_here_once() -> None:
    seen: list[int] = []
    results, report = WorkPool(4).run(lambda n: seen.append(n) or n, [(str(i), i) for i in range(9)])
    assert seen == list(range(9)) and len(results) == 9 and report.fell_back


def test_one_item_that_cannot_travel_does_not_stop_the_rest() -> None:
    jobs = [(str(i), i) for i in range(50)] + [("gen", (i for i in range(3)))]
    results, report = WorkPool(4).run(type, jobs)
    assert results["gen"].__name__ == "generator" and results["7"] is int
    assert len(results) == 51 and "1 item" in report.fell_back


def test_results_and_errors_that_cannot_travel_fail_only_their_task() -> None:
    results, report = WorkPool(2).run(
        unsendable_result, [(str(i), i) for i in range(20)], on_error="collect")
    assert set(report.failures) == {"3"} and len(results) == 19
    with pytest.raises(TaskError, match="NeedsTwo"):
        WorkPool(2).run(raise_needs_two, [("a", 1), ("b", 2)])


def test_few_long_tasks_each_get_a_core() -> None:
    """Regression: 4 tasks used to get 2 workers, 2 tasks used to get 1."""
    results, _ = WorkPool(4).run(pid_after, [(str(i), 0.3) for i in range(4)])
    assert len(set(results.values())) == 4


@pytest.mark.parametrize("method", METHODS)
def test_shared_data_and_reused_pool(method: str) -> None:
    big = {"base": 1000, **{str(i): i for i in range(20_000)}}  # travels by file
    with WorkPool(3, start_method=method) as pool:
        for base in (1000, 5):
            results, report = pool.run(add, [(str(i), i) for i in range(100)],
                                       shared=big | {"base": base})
            assert results == {str(i): base + i for i in range(100)} and not report.fell_back
        assert pool.run(square, [("x", 3), ("y", 4)])[0] == {"x": 9, "y": 16}
        assert report.startup_seconds < 0.05, "the pool was not reused"


def test_longest_first_when_cost_is_given(tmp_path: Path) -> None:
    log = tmp_path / "log"
    WorkPool(1).run(logged, _jobs(log, 10), cost=lambda arg: arg[1])
    assert log.read_text().split() == [str(i) for i in range(9, -1, -1)]


def test_duplicate_keys_and_bad_options_are_refused_before_anything_runs(tmp_path: Path) -> None:
    log = tmp_path / "log"
    jobs = _jobs(log, 3)
    with pytest.raises(ValueError, match="same key"):
        WorkPool(2).run(logged, [*jobs, jobs[0]])
    with pytest.raises(ValueError, match="on_error"):
        WorkPool(2).run(logged, jobs, on_error="ignore")
    assert not log.exists()
    assert WorkPool(2).run(logged, [])[0] == {}


def test_progress_only_goes_up_and_ends_at_the_total() -> None:
    seen: list[tuple[int, int]] = []
    WorkPool(4).run(square, [(str(i), i) for i in range(5000)],
                    on_progress=lambda done, total: seen.append((done, total)))
    assert seen == sorted(seen) and seen[-1] == (5000, 5000)


def test_ctrl_c_stops_the_workers(tmp_path: Path) -> None:
    log = tmp_path / "log"

    def interrupt(done: int, total: int) -> None:
        raise KeyboardInterrupt

    begun = time.perf_counter()
    with pytest.raises(KeyboardInterrupt):
        WorkPool(2).run(logged, _jobs(log, 8, {i: "sleep30" for i in range(1, 8)}),
                        on_progress=interrupt)
    assert time.perf_counter() - begun < 10


def test_compute_once_across_threads_and_strict_mode() -> None:
    built: list[int] = []

    def build() -> list[int]:
        built.append(1)
        time.sleep(0.05)
        return [1, 2, 3]

    cache = ComputeOnce()
    threads = [threading.Thread(target=cache.get, args=("k", build)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(built) == 1 and cache.stats.hits == 7

    strict = ComputeOnce(strict=True)
    strict.get("k", build).append(99)
    with pytest.raises(MutatedError):
        strict.get("k", build)
    strict.get("f", lambda: (lambda: 1))
    assert strict.stats.unverifiable == 1, "an unchecked value must not look checked"

    small = ComputeOnce(max_bytes=5000)
    for name in "abc":
        small.get(name, lambda: b"x" * 2000)
    assert small.stats.evictions == 1
