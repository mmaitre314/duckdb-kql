"""Trap tests — a dynamic grouping key is refused, and `distinct *` is translated.

Measured on the emulator (2026-12-02): Kusto refuses to group by a dynamic —
SEM0001, "Distinct group key 'd' is of a 'dynamic' type. Please use an explicit
cast…", and the same for "Summarize group key". It refuses it everywhere it was
asked: a dynamic column, a path into one (`d.x`, named `d_x`), an element
`mv-expand` produced, a `split` result, `distinct *` over a table with a
dynamic column, and an empty input. `tostring(d)` and `mv-expand … to
typeof(long)` are accepted.

**What was wrong.** We answered every one, grouping by the JSON text — so a
query that cannot run on a cluster ran here, and grouped `{"a":1,"b":2}` and
`{"b":2,"a":1}` apart where no Kusto answer exists to compare. `distinct *` was
refused outright, for want of the input's columns.

**Why the obvious fix is wrong.** Refusing where the IR shows a dynamic —
`parse_json`, a literal, a path — misses the commonest key there is, a column,
which carries no type here (CLAUDE.md's static-predicate trap). So a key the
IR cannot place is guarded with `typeof` at run time, which DuckDB folds away
for any other type. The residue is an empty input: the guard never runs, and
the query answers no rows where Kusto refuses it.
"""

from __future__ import annotations

import pytest

import duckdb_kql
from duckdb_kql.errors import KqlUnsupportedError

duckdb = pytest.importorskip("duckdb")

D = "datatable(d:dynamic, a:long)[dynamic([1]), 1, dynamic({'x':1}), 2]"


def _rows(query: str) -> list[tuple]:
    return sorted(duckdb_kql.kql(duckdb_kql.connect(), query).fetchall(), key=repr)


@pytest.mark.parametrize(
    "query",
    [
        f"{D} | summarize count() by d",
        f"{D} | summarize count() by a, d",
        f"{D} | summarize make_set(a) by d",
        f"{D} | distinct d",
        f"{D} | distinct a, d",
        f"{D} | distinct *",
        "datatable(d:dynamic)[dynamic([1,2])] | mv-expand d | distinct d",
        "datatable(d:dynamic)[dynamic([1,2])] | mv-expand d | summarize count() by d",
        "datatable(s:string)['a,b'] | extend p = split(s, ',') | distinct p",
        "print d = dynamic([1]) | distinct d",
    ],
)
def test_a_dynamic_key_is_an_error_at_run_time(query: str) -> None:
    """SEM0001 on the emulator, each; the type is a column's, known at run time."""
    with pytest.raises(duckdb.Error, match="SEM0001"):
        duckdb_kql.kql(duckdb_kql.connect(), query).fetchall()


@pytest.mark.parametrize(
    "query", [f"{D} | summarize count() by d.x", f"{D} | distinct d.x",
              f"{D} | summarize count() by parse_json('[1]')"],
)
def test_a_key_the_ir_shows_is_dynamic_is_refused_at_translation(query: str) -> None:
    """SEM0001 on the emulator ("group key 'd_x'"); refused before any SQL."""
    with pytest.raises(KqlUnsupportedError, match="SEM0001"):
        duckdb_kql.to_sql(query)


def test_the_casts_kusto_accepts_are_answered() -> None:
    """Measured: `[1]` and `{"x":1}` once each; `1` and `2`."""
    assert _rows(f"{D} | summarize count() by tostring(d)") == [('[1]', 1), ('{"x":1}', 1)]
    query = "datatable(d:dynamic)[dynamic([1,2])] | mv-expand d to typeof(long) | distinct d"
    assert _rows(query) == [(1,), (2,)]


def test_distinct_star() -> None:
    """Measured: `['x', 1], ['y', 2], ['y', null]` under `b, a`, in that
    column order — a null groups with a null."""
    query = (
        "datatable(b:string, a:long)['x',1,'x',1,'y',2,'y',long(null),'y',long(null)]"
        " | distinct *"
    )
    rel = duckdb_kql.kql(duckdb_kql.connect(), query)
    assert rel.columns == ["b", "a"]
    assert sorted(rel.fetchall(), key=repr) == sorted(
        [("x", 1), ("y", 2), ("y", None)], key=repr
    )


def test_distinct_star_after_the_dynamic_column_is_dropped() -> None:
    """Measured: `[1], [2]` — the refusal is about the columns that reach it."""
    assert _rows(f"{D} | project-away d | distinct *") == [(1,), (2,)]


def test_a_scalar_key_is_untouched() -> None:
    assert _rows("range x from 1 to 6 step 1 | summarize count() by bin(x, 2)") == [
        (0, 1), (2, 2), (4, 2), (6, 1),
    ]


def test_over_no_rows_the_guard_never_runs() -> None:
    """**Not Kusto's answer**: it refuses this as SEM0001 too. The guard is
    evaluated per row; there are none."""
    assert _rows("datatable(d:dynamic)[] | summarize count() by d") == []
