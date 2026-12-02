"""Trap tests — what `make_list`, `make_set` and their `_if` forms collect.

Every expectation below was measured on the emulator (2026-12-02). Kusto's
collecting aggregates:

* **flatten a dynamic array, one level deep** — over a dynamic column,
  `[1,2]` and `[3]` make `[1,2,3]`, while `[[1],[2]]` contributes `[1]` and
  `[2]`. A bag or a scalar is one element. `make_list` did this too, which no
  test asked: only `make_set` flattened.
* **honour `maxSize`, and cap at 1,048,576 without one** — `make_list(x, 2)`
  over 1..5 is `[1, 2]`, and 1,048,600 rows collect 1,048,576.
* **keep a set's first occurrences, in order** — `make_set` of `3, 3, 1, 2`
  with `maxSize` 2 is `[3, 1]`: the cap applies after de-duplication.
* **skip a null value but keep a null element** — `[1, null]` and a null
  row make `[1, null]` for both.

**What was wrong** (each measured on the previous code). `maxSize` was parsed
and never read: `make_list(x, 2)` over 1..5 answered all five, `make_set`
`[5,4,3,2,1]`, and `maxSize` 0 — SEM0248 in Kusto — answered too. `make_list`
over a dynamic column collected the arrays (`tostring` gave `[[1,2], [3]]`).
`make_set` crashed on a string that reads as a JSON array (`'[1,2]'`, a
ConversionException), and both spelled a datetime as DuckDB does —
`make_list`'s `tostring` was `['2020-01-01 00:00:00']`.

**Why the obvious fixes are wrong.**

* *Slice `list_distinct`'s output for `maxSize`.* `list_distinct` keeps one of
  each in no defined order — over 1..5 it gave `[5,4,3,2,1]` — so the slice
  kept the wrong two. Hence `sets.ordered_distinct`.
* *Decide "is it an array" with `TRY_CAST(value AS JSON)`.* That is the crash:
  the *string* `'[1,2]'` parses as an array. The type decides, via `typeof`.
* *Keep `make_list` a native list for scalars and use JSON for dynamics, in
  one `CASE`.* DuckDB unifies the branches' types: the scalar branch becomes
  `JSON[]` anyway, and a string branch is *parsed* as JSON and fails
  (`test_one_case_cannot_return_two_list_types`). So `make_list` returns a
  JSON array whatever it collects, as `make_set` always did.
"""

from __future__ import annotations

import json

import pytest

import duckdb_kql
from duckdb_kql.errors import KqlUnsupportedError

duckdb = pytest.importorskip("duckdb")


def _value(query: str) -> object:
    """The single cell *query* returns, as the JSON value it holds."""
    ((cell,),) = duckdb_kql.kql(duckdb_kql.connect(), query).fetchall()
    return json.loads(cell)


def _typed(value: object) -> str:
    """Compact JSON text: `1` and `1.0` stay two values, as in Kusto."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


R5 = "range x from 1 to 5 step 1"

#: `(query, Kusto's value)` — each measured on the emulator.
MEASURED = [
    # maxSize, and what counts towards it
    (f"{R5} | summarize make_list(x, 2)", [1, 2]),
    (f"{R5} | summarize make_set(x, 2)", [1, 2]),
    (f"{R5} | summarize make_list(x, long(2))", [1, 2]),
    ("datatable(x:long)[1, 1, 2, 3] | summarize make_set(x, 2)", [1, 2]),
    ("datatable(x:long)[3, 3, 1, 2] | summarize make_set(x, 2)", [3, 1]),
    ("datatable(x:long)[long(null), 1, long(null), 2, 3] | summarize make_list(x, 2)", [1, 2]),
    ("datatable(x:long)[long(null), 1, long(null), 2, 3] | summarize make_set(x, 2)", [1, 2]),
    ("datatable(d:dynamic)[dynamic([1,2,3]), dynamic([4])] | summarize make_set(d, 2)", [1, 2]),
    ("datatable(d:dynamic)[dynamic([1,2,3]), dynamic([4])] | summarize make_list(d, 1)", [1]),
    ("datatable(d:dynamic)[dynamic([1, 2]), dynamic([3])] | summarize make_list(d, 2)", [1, 2]),
    # flattening
    (
        "datatable(d:dynamic)[dynamic([1,2]), dynamic([3]), dynamic('z'), dynamic({'a':1})]"
        " | summarize make_list(d)",
        [1, 2, 3, "z", {"a": 1}],
    ),
    ("datatable(d:dynamic)[dynamic([[1],[2]]), dynamic([[1]])] | summarize make_list(d)",
     [[1], [2], [1]]),
    ("datatable(d:dynamic)[dynamic([[1],[2]]), dynamic([[1]])] | summarize make_set(d)",
     [[1], [2]]),
    ("datatable(d:dynamic)[dynamic(['a','b']), dynamic(['b','c'])] | summarize make_set(d)",
     ["a", "b", "c"]),
    ("range x from 1 to 3 step 1 | extend d = pack_array(x, x) | summarize make_list(d)",
     [1, 1, 2, 2, 3, 3]),
    ("range x from 1 to 3 step 1 | extend d = parse_json(strcat('[', x, ']'))"
     " | summarize make_list(d)", [1, 2, 3]),
    ("range x from 1 to 2 step 1 | extend d = split('a,b', ',') | summarize make_list(d)",
     ["a", "b", "a", "b"]),
    # nulls: a null value is skipped, a null element kept
    ("range x from 1 to 2 step 1 | extend d = dynamic(null) | summarize make_list(d)", []),
    ("range x from 1 to 2 step 1 | extend d = dynamic(null) | summarize make_set(d)", []),
    ("range x from 1 to 2 step 1 | extend d = parse_json('null') | summarize make_list(d)", []),
    ("range x from 1 to 2 step 1 | extend d = dynamic([]) | summarize make_set(d)", []),
    ("datatable(d:dynamic)[dynamic([1, null]), dynamic(null)] | summarize make_list(d)",
     [1, None]),
    ("datatable(d:dynamic)[dynamic([1, null]), dynamic(null)] | summarize make_set(d)",
     [1, None]),
    # typed values, and a string that reads as an array
    ("datatable(d:dynamic)[dynamic(1), dynamic(1.0), dynamic('1')] | summarize make_set(d)",
     [1, 1.0, "1"]),
    ("datatable(s:string)['[1,2]', 'x'] | summarize make_list(s)", ["[1,2]", "x"]),
    ("datatable(s:string)['[1,2]', 'x'] | summarize make_set(s)", ["[1,2]", "x"]),
    ("datatable(t:datetime)[datetime(2020-01-01), datetime(2020-01-01)] | summarize make_list(t)",
     ["2020-01-01T00:00:00.0000000Z", "2020-01-01T00:00:00.0000000Z"]),
    ("datatable(t:datetime)[datetime(2020-01-01), datetime(2020-01-01)] | summarize make_set(t)",
     ["2020-01-01T00:00:00.0000000Z"]),
    ("datatable(s:timespan)[1d, 90m] | summarize make_list(s)", ["1.00:00:00", "01:30:00"]),
    ("datatable(r:real)[2.5, 1.0] | summarize make_list(r)", [2.5, 1.0]),
    ("datatable(b:bool)[true, false, true] | summarize make_set(b)", [True, False]),
    # the _if forms
    (f"{R5} | summarize make_set_if(x, x > 2)", [3, 4, 5]),
    (f"{R5} | summarize make_set_if(x, x > 2, 2)", [3, 4]),
    (f"{R5} | summarize make_list_if(x, x > 1, 2)", [2, 3]),
    (f"{R5} | summarize make_set_if(x, x > 9)", []),
    (f"{R5} | summarize make_list_if(x, x > 9)", []),
    (f"{R5} | summarize make_set_if(x * 2, x > 2)", [6, 8, 10]),
    ("datatable(x:long, p:bool)[1, true, 2, bool(null), 3, false] | summarize make_set_if(x, p)",
     [1]),
    ("datatable(x:long, p:bool)[1, true, 2, bool(null), 3, false, 4, true]"
     " | summarize make_list_if(x, p)", [1, 4]),
    ("datatable(x:long)[1, long(null), 1, 2] | summarize make_set_if(x, true)", [1, 2]),
    ("datatable(d:dynamic)[dynamic(['a','b']), dynamic(['b','c']), dynamic('z')]"
     " | summarize make_set_if(d, true)", ["a", "b", "c", "z"]),
    ("datatable(d:dynamic)[dynamic([1,2]), dynamic([3])] | summarize make_list_if(d, true)",
     [1, 2, 3]),
]


@pytest.mark.parametrize(("query", "expected"), MEASURED)
def test_the_collection_is_kustos(query: str, expected: object) -> None:
    assert _typed(_value(query)) == _typed(expected)


def test_a_cap_applies_per_group() -> None:
    """Measured: `[1, 3]` for the odd group and `[2, 4]` for the even one."""
    rows = duckdb_kql.kql(
        duckdb_kql.connect(),
        "range x from 1 to 6 step 1 | summarize make_list(x, 2) by g = x % 2 | order by g asc",
    ).fetchall()
    assert [(g, json.loads(v)) for g, v in rows] == [(0, [2, 4]), (1, [1, 3])]


@pytest.mark.parametrize(
    ("aggregate", "name"),
    [("make_list_if(x, x > 1)", "list_x"), ("make_set_if(x, x > 1)", "set_x"),
     ("make_set_if(x * 2, x > 2)", "set_")],
)
def test_the_if_forms_are_named_as_kusto_names_them(aggregate: str, name: str) -> None:
    rel = duckdb_kql.kql(duckdb_kql.connect(), f"{R5} | summarize {aggregate}")
    assert rel.columns == [name]


@pytest.mark.parametrize("aggregate", ["make_list(x)", "make_set(x)", "make_list_if(x, true)"])
def test_without_a_max_size_kusto_still_stops_at_1048576(aggregate: str) -> None:
    """Measured: 1,048,600 rows collect 1,048,576 — for all three."""
    query = f"range x from 1 to 1048600 step 1 | summarize n = array_length({aggregate})"
    assert duckdb_kql.kql(duckdb_kql.connect(), query).fetchall() == [(1_048_576,)]


@pytest.mark.parametrize(
    ("size", "kusto"),
    [
        ("x", "SEM0040: failed to cast argument 2 to scalar constant"),
        ("2.0", "SEM0031: argument 2 must be a constant int or long value"),
        ("0", "SEM0248: expects an integer in range [1..1048576]"),
        ("-1", "refused"),
        ("1048577", "SEM0248"),
        ("'2'", "refused"),
        ("long(null)", "refused"),
        ("int(2)", "a run-time failure: 'The parameter is incorrect'"),
        ("1 + 1", "accepted, and folded — refused here, not guessed at"),
    ],
)
def test_a_max_size_that_is_not_a_long_literal_is_refused(size: str, kusto: str) -> None:
    with pytest.raises(KqlUnsupportedError, match="maxSize"):
        duckdb_kql.to_sql(f"{R5} | summarize make_list(x, {size})")


def test_a_column_max_size_is_refused_in_the_if_forms_too() -> None:
    """`make_set_if(x, x > 1, x)` is refused by Kusto."""
    with pytest.raises(KqlUnsupportedError, match="maxSize"):
        duckdb_kql.to_sql(f"{R5} | summarize make_set_if(x, x > 1, x)")


def test_a_column_named_like_a_lambda_parameter_is_not_read() -> None:
    """`make_set` de-duplicates inside lambdas whose struct literals read a
    same-named column before the parameter (`translate/lambdas.py`): over a
    table with a column `_x` it failed to bind, the column read inside the
    aggregate. Over rows the same lambda answers silently wrong
    (`tests/test_set_functions.py`)."""
    query = (
        "datatable(_x:long, _i:long, _p:long)[3, 9, 9, 3, 9, 9, 1, 9, 9, 2, 9, 9]"
        " | summarize make_set(_x)"
    )
    assert _value(query) == [3, 1, 2]


def test_one_case_cannot_return_two_list_types() -> None:
    """Why `make_list` returns JSON for every input: DuckDB gives a `CASE` one
    type, so a branch meant to keep a string column's native list is cast to
    `JSON[]` — by *parsing* the string, which fails."""
    con = duckdb.connect()
    con.execute("CREATE TABLE S AS SELECT 'a' AS s")
    one_case = (
        "SELECT flatten(list(CASE WHEN typeof(s) = 'JSON' THEN CAST(TRY_CAST(s AS JSON) "
        "AS JSON[]) ELSE [s] END)) FROM S"
    )
    with pytest.raises(duckdb.ConversionException, match="Malformed JSON"):
        con.sql(one_case).fetchall()


def test_list_distinct_has_no_order_to_slice() -> None:
    """Why a set is de-duplicated by sorting: DuckDB's `list_distinct` returns
    `[2, 1, 3]` here (DuckDB 2.0), not the first-occurrence order `[3, 1, 2]`
    that Kusto keeps — and it promises no order at all."""
    con = duckdb.connect()
    ((distinct,),) = con.sql("SELECT list_distinct([3, 1, 2, 3, 1])").fetchall()
    assert distinct != [3, 1, 2]
