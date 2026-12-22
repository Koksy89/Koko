"""Each shortcut must give exactly what the plain method gives.

Every one of these replaced a slower, simpler computation. The simple one is
written out here (or switched back on) and the two are compared.
"""

from __future__ import annotations

import gc
import hashlib
import random
from collections import deque
from pathlib import Path

import pytest

from cascade_map import cli, lineage
from cascade_map.contracts.interfaces import (
    Confidence,
    LineageKind,
    Method,
    Provenance,
    SourceSpan,
    canonical_dumps,
)
from cascade_map.dependencies import Dependencies
from cascade_map.ingest.inventory import Ingestor
from cascade_map.lineage import LineageTracer, _edge_hash, _Env, _ModuleWalker
from cascade_map.parallel import _record_encoder, _Unusual
from cascade_map.resolve import Resolver

NESTED = """
STEP = 2
def helper(book, x):
    book["seen"] = x
    return book["seen"]
def search(df, book, x):
    total = x
    for a in range(9):
        for b in range(a):
            for c in range(b):
                for d in range(c):
                    while total:
                        if total > STEP:
                            alias = book
                            alias["best"] = total + carried
                            return alias["best"]
                        elif d:
                            del total
                            total = helper(book, carried)
                        carried = total + d
                        df["score"] = df["price"] * carried
        total = carried
    return total, {"k": total}["k"]
def main():
    return search(None, {"best": 1}, 3)
"""


def _trace(root: Path) -> tuple[object, object]:
    elements, _ = Ingestor(cache_dir=None, workers=1).inventory(str(root))
    edges, _ = Resolver(root).resolve(elements)
    return LineageTracer(root).trace_values(elements, edges)


def test_nested_loops_are_not_walked_exponentially_and_lose_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "engine.py").write_text(NESTED)
    walked = 0
    plain = _ModuleWalker.block

    def counted(self: _ModuleWalker, stmts: object) -> None:
        nonlocal walked
        walked += 1
        plain(self, stmts)  # type: ignore[arg-type]

    monkeypatch.setattr(_ModuleWalker, "block", counted)
    quick, quick_walks, walked = _trace(tmp_path), walked, 0
    monkeypatch.setattr(_ModuleWalker, "_loop_body", counted)
    full = _trace(tmp_path)
    assert quick == full and len(quick[0]) > 20  # type: ignore[arg-type]
    assert quick_walks < walked / 2, "the shortcut was never taken, so this proved nothing"


def test_edge_hash_matches_the_contract_serialiser() -> None:
    for note, col in (("", None), ('quote " slash \\ é \n 日本', 7)):
        fields = {
            "kind": "READS", "source": "m::a", "target": 'm::b["k"]', "path": "a b.py",
            "line": 3, "col": col, "method": "DATAFLOW", "confidence": "PROBABLE", "note": note,
        }
        expected = hashlib.sha256(canonical_dumps(fields).encode("ascii")).hexdigest()[:16]
        assert _edge_hash(**fields) == expected  # type: ignore[arg-type]


def test_layered_names_behave_like_one_full_table() -> None:
    rng = random.Random(1)
    keys = [(scope, name) for scope in ("", "f") for name in "abcd"]
    for _ in range(300):
        outer = {k: (rng.choice("xyz"),) for k in rng.sample(keys, 4)}
        plain, layered = [dict(outer), dict(outer)], [_Env(_Env(None, dict(outer))) for _ in "12"]
        for side in (0, 1):
            for _ in range(rng.randrange(5)):
                if rng.random() < 0.25:
                    name = rng.choice("abcd")
                    plain[side] = {k: v for k, v in plain[side].items() if k[1] != name}
                    layered[side].forget(name)
                else:
                    key, value = rng.choice(keys), (rng.choice("xyzw"),)
                    plain[side][key] = value
                    layered[side].own[key] = value
        merged = {
            k: tuple(sorted({*plain[0].get(k, ()), *plain[1].get(k, ())}))
            for k in plain[0].keys() | plain[1].keys()
        }
        got = layered[0].merged(layered[1])
        assert {k: got.get(k) for k in keys} == {k: merged.get(k, ()) for k in keys}


def test_containers_reaching_matches_a_search_from_each_start() -> None:
    rng = random.Random(2)
    span = SourceSpan(path="p", line=1)
    for _ in range(150):
        nodes = [f"n{i}" for i in range(9)]
        tracer = LineageTracer()
        upstream: dict[str, set[str]] = {n: set() for n in nodes}
        for _ in range(rng.randrange(20)):
            a, b = rng.sample(nodes, 2)
            upstream[b].add(a)
            tracer.add_edge(LineageKind.ASSIGNS, a, b, span, Method.DATAFLOW, Confidence.RESOLVED)
        givers = sorted(rng.sample(nodes, 4))
        got = tracer._containers_reaching(nodes, givers, {LineageKind.ASSIGNS})
        for start in nodes:
            seen, queue = {start}, deque([start])
            while queue:
                for source in upstream[queue.popleft()] - seen:
                    seen.add(source)
                    queue.append(source)
            assert {g for i, g in enumerate(givers) if got[start] >> i & 1} == seen & set(givers)


def test_record_writer_matches_the_contract_serialiser() -> None:
    span = SourceSpan(path='a"é%s', line=1)
    note = Provenance(method=Method.DATAFLOW, confidence=Confidence.RESOLVED, span=span, note="\t%d")
    bare = Provenance(method=Method.DATAFLOW, confidence=Confidence.RESOLVED)
    encode = _record_encoder()
    values = [note, {"b": [1, None, True], "a": (Method.DATAFLOW, {"z", "y"}), "s": span}, "x", -3]
    for value in [*values, bare, *values]:  # twice: the second answer is a remembered one
        assert encode(value) == canonical_dumps(value)
    for number in range(5000):  # short-lived spans, so freed addresses would be reused
        fresh = SourceSpan(path=f"p{number}", line=number)
        assert encode(fresh) == canonical_dumps(fresh)
        del fresh
    for refused in (1.5, {"a": [0.1]}, {1: 2}, object()):
        with pytest.raises(_Unusual):
            encode(refused)


def test_records_are_not_copied_to_workers_that_cannot_share_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cascade_map import parallel

    records = [SourceSpan(path=f"p{i}", line=i) for i in range(20_001)]
    for method, started in (("spawn", 1), ("fork", 2)):
        monkeypatch.setattr(parallel.multiprocessing, "get_start_method", lambda m=method: m)
        report = parallel.StageReport(stage="write")
        text = parallel.canonical_jsonl_many({"a": records}, 2, report, sort_key="path")["a"]
        assert report.started == started
        assert text.count("\n") == len(records)


def test_line_owner_is_the_innermost_container() -> None:
    rng = random.Random(3)
    card = Dependencies(".")
    for _ in range(200):
        spans = []
        for number in range(rng.randrange(1, 12)):
            start = rng.randrange(1, 40)
            spans.append((start, start + rng.randrange(12), f"e{number}"))
        owners = card._line_owners(spans)
        for line in range(60):
            inside = [s for s in spans if s[0] <= line <= s[1]]
            expected = max(inside, key=lambda s: (s[0], -s[1], s[2]))[2] if inside else ""
            assert (owners[line] if line < len(owners) else "") == expected


def test_the_collector_is_restored_even_after_an_error() -> None:
    @cli._without_gc
    def fail() -> None:
        assert not gc.isenabled()
        raise KeyError

    assert gc.isenabled()
    with pytest.raises(KeyError):
        fail()
    assert gc.isenabled()


def test_global_and_nonlocal_are_found_in_every_kind_of_block() -> None:
    import ast

    body = ast.parse(
        "if a:\n global g1\nelse:\n for i in x:\n  global g2\n"
        "try:\n pass\nexcept E:\n global g3\nfinally:\n nonlocal n1\n"
        "match a:\n case 1:\n  global g4\nwith a:\n while b:\n  global g5\n"
        "def inner():\n global hidden\n"
    ).body
    assert lineage._declared(body) == (frozenset({"g1", "g2", "g3", "g4", "g5"}), frozenset({"n1"}))
