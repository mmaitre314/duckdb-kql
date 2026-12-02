"""Trap tests — Kusto keys tell -0.0 from 0.0; `==` does not.

Measured on the emulator (2026-12-02). Negative zero is an ordinary value in
Kusto — `round(-0.4)` is one, `tostring` spells it `-0.0` — and every *keyed*
operation keeps it apart from 0.0: `summarize … by`, `distinct` (both forms),
`dcount`, `dcountif`, `join` and `lookup`. Comparison is IEEE: `-0.0 == 0.0`
is true, so `where` and `in` treat them as one.

**What was wrong.** DuckDB's grouping, hashing and `count(DISTINCT …)` merge
-0.0 into 0.0, so `summarize count() by round(x)` over `-0.4, 0.3, -0.2, 0.1`
answered one group of 4 where Kusto answers two groups of 2 — silently, and
for an ordinary query. `join … on r` matched `round(-0.4)` to `0.0`, a row
Kusto does not produce. And the literal `-0.0` rendered as `CAST(-0.0 AS
DOUBLE)`, which DuckDB reads as a DECIMAL with no negative zero, so `print
-0.0` answered 0.0.

**Why the obvious fixes are wrong.** Keying on the text of the value would
work, at the price of formatting every key of every type. The key is instead
the value *and* its sign bit (`functions.zero_sign`), which `typeof` folds to a
constant for anything but a real. And `datatable` is the exception that
forbids a blanket literal fix: measured, its `-0.0` *is* 0.0 (`tostring`
`'0.0'`, `1.0 / r` Infinity), while `print -0.0` keeps the sign.
"""

from __future__ import annotations

import math

import pytest

import duckdb_kql

pytest.importorskip("duckdb")

X = "datatable(x:real)[-0.4, 0.3, -0.2, 0.1]"


def _rows(query: str) -> list[tuple]:
    rows = duckdb_kql.kql(duckdb_kql.connect(), query).fetchall()
    return sorted(rows, key=lambda r: tuple(str(v) for v in r))


def test_summarize_by_keeps_negative_zero_apart() -> None:
    query = f"{X} | summarize n = count() by r = round(x) | extend s = tostring(r)"
    assert [(n, s) for _, n, s in _rows(query)] == [(2, "-0.0"), (2, "0.0")]


def test_with_another_key_too() -> None:
    query = (
        "datatable(a:string, x:real)['p', -0.4, 'p', 0.4, 'q', -0.4] "
        "| summarize n = count() by a, r = round(x) | extend s = tostring(r)"
    )
    assert [(a, n, s) for a, _, n, s in _rows(query)] == [
        ("p", 1, "-0.0"), ("p", 1, "0.0"), ("q", 1, "-0.0"),
    ]


@pytest.mark.parametrize(
    "query",
    [f"{X} | distinct r = round(x) | extend s = tostring(r)",
     f"{X} | extend r = round(x) | project r | distinct * | extend s = tostring(r)"],
)
def test_distinct_keeps_negative_zero_apart(query: str) -> None:
    assert [s for _, s in _rows(query)] == ["-0.0", "0.0"]


def test_dcount_counts_both() -> None:
    query = (
        f"{X} | summarize d = dcount(round(x)), di = dcountif(round(x), true), "
        "dz = dcountif(round(x), x > 0), dn = dcountif(round(x), x < 0)"
    )
    assert _rows(query) == [(2, 2, 1, 1)]


def test_join_and_lookup_do_not_match_negative_zero_to_zero() -> None:
    join = (
        "datatable(x:real)[-0.4, 0.3] | extend r = round(x) | join kind=inner "
        "(datatable(y:real, t:string)[0.0, 'zero'] | extend r = y) on r | project x, t"
    )
    assert _rows(join) == [(0.3, "zero")]
    lookup = (
        "datatable(x:real)[-0.4, 0.3] | extend r = round(x) "
        "| lookup (datatable(r:real, t:string)[0.0, 'zero']) on r | project x, t"
    )
    assert _rows(lookup) == [(-0.4, None), (0.3, "zero")]


def test_comparison_is_ieee() -> None:
    """Measured: true, true, true, false — and both rows kept by the `where`."""
    query = (
        "print a = -0.0 == 0.0, b = round(-0.4) == 0.0, c = round(-0.4) in (0.0), "
        "d = round(-0.4) != 0.0"
    )
    assert _rows(query) == [(True, True, True, False)]
    assert _rows("datatable(x:real)[-0.4, 0.3] | where round(x) == 0.0 | count") == [(2,)]


def test_the_literal_keeps_its_sign() -> None:
    ((a, b, c),) = _rows("print a = -0.0, b = tostring(-0.0), c = 1.0 / -0.0")
    assert (math.copysign(1.0, a), b, c) == (-1.0, "-0.0", float("-inf"))


def test_a_datatable_reads_negative_zero_as_zero() -> None:
    query = "datatable(r:real)[0.0, -0.0] | project s = tostring(r), inv = 1.0 / r"
    assert _rows(query) == [("0.0", math.inf), ("0.0", math.inf)]
    query = (
        "datatable(r:real)[0.0, -0.0, real(nan), real(nan)] | distinct * "
        "| extend s = tostring(r)"
    )
    assert [s for _, s in _rows(query)] == ["0.0", "NaN"]


def test_a_computed_negative_zero_is_a_key_of_its_own() -> None:
    query = (
        "range i from 1 to 2 step 1 | extend r = iff(i == 1, 0.0, -1.0 * 0.0) "
        "| distinct r | count"
    )
    assert _rows(query) == [(2,)]


def test_nan_is_one_key() -> None:
    """Measured: NaN groups with NaN (2 rows), and `dcount` counts it once."""
    nan = "datatable(x:real)[real(nan), real(nan), 1.0]"
    query = f"{nan} | summarize n = count() by x | extend s = tostring(x)"
    assert [(n, s) for _, n, s in _rows(query)] == [(1, "1.0"), (2, "NaN")]
    assert _rows(f"{nan} | summarize d = dcount(x)") == [(2,)]
