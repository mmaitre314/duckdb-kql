"""Trap tests — `set_union`, `set_intersect` and `set_difference`.

Every expectation below was measured on the emulator (2026-12-02), folded and
over rows. The three functions share their elements and their equality with
`make_set` (`translate/sets.py`): values compare as typed JSON — `1`, `1.0`,
`'1'` and `true` are four, `2.5` and `2.50` one, and a bag's key order counts.
The rest is each function's own, and none of it is guessable:

* **Order.** `set_union` and `set_difference` keep first occurrences in order;
  `set_intersect` follows the **last** array — `set_intersect([3,1,2],
  [2,3,1], [1,3])` is `[1, 3]`.
* **Nulls.** All three drop a null element. A null *argument* makes
  `set_intersect` null, makes `set_union` null only when every argument is,
  and makes `set_difference` null only in first place.
* **Scalars.** A dynamic scalar is an empty array: `set_difference(5, [1])` is
  `[]`, `set_intersect(1, [1])` is `[]`, and `set_union` ignores it. An element
  `mv-expand` produced is one.
* **Types.** Anything that is not a dynamic is SEM0234 — a literal at
  translation, a column at run time.

**Why the obvious mapping is wrong.** DuckDB has `list_intersect` and
`list_distinct`; neither keeps an order, and both compare DuckDB values, so the
JSON elements of a dynamic array would compare as text — `2.50` against `2.5` —
had `CAST(… AS JSON[])` not re-serialised them. And `set_intersect`'s order is
the last array's, which no "filter the first" mapping gives.

**Not Kusto's answers.** Kusto's own `set_difference` disagrees with itself
when an array mixes types: which elements it removes depends on how the arrays
were built and on which evaluator runs (TRANSLATION.md §9). The answers it
gives that typed equality does not are pinned in `ROW_ENGINE`, as ours and
Kusto's side by side.
"""

from __future__ import annotations

import json

import pytest

import duckdb_kql
from duckdb_kql.errors import KqlUnsupportedError

duckdb = pytest.importorskip("duckdb")


def _values(query: str) -> list[object]:
    """Each cell of the single row *query* returns, decoded; null stays None."""
    ((*cells,),) = duckdb_kql.kql(duckdb_kql.connect(), query).fetchall()
    return [None if c is None else json.loads(c) for c in cells]


def _typed(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


#: `(expression, Kusto's value)` — each measured folded, in a `print`.
FOLDED = [
    ("set_difference(dynamic([1,2,3]), dynamic([1,2,4]))", [3]),
    ("set_difference(dynamic([3,1,2,3,1]), dynamic([]))", [3, 1, 2]),
    ("set_difference(dynamic([1,2,3,4,5]), dynamic([1]), dynamic([5]))", [2, 3, 4]),
    ("set_difference(dynamic(['a','A','b']), dynamic(['a']))", ["A", "b"]),
    ("set_difference(dynamic(['a', 'b']), dynamic(['A']))", ["a", "b"]),
    ("set_difference(dynamic([1, 1.0, '1', true]), dynamic([]))", [1, 1.0, "1", True]),
    ("set_difference(dynamic([1, 1.0, '1']), dynamic([1]))", [1.0, "1"]),
    ("set_difference(dynamic([1, 2]), dynamic([1.0]))", [1, 2]),
    ("set_difference(dynamic([1, 2]), dynamic(['1']))", [1, 2]),
    ("set_difference(dynamic([1, null, null]), dynamic([]))", [1]),
    ("set_difference(dynamic([1, null]), dynamic([null]))", [1]),
    ("set_difference(dynamic([[1],[1],[2]]), dynamic([[2]]))", [[1]]),
    ("set_difference(dynamic([{'a':1},{'a':1}]), dynamic([]))", [{"a": 1}]),
    ("set_difference(dynamic([{'a':1,'b':2}]), dynamic([{'b':2,'a':1}]))", [{"a": 1, "b": 2}]),
    ("set_difference(dynamic(null), dynamic([1]))", None),
    ("set_difference(dynamic(null), dynamic(null))", None),
    ("set_difference(dynamic([1]), dynamic(null))", [1]),
    ("set_difference(dynamic([1]), dynamic(null), dynamic([1]))", []),
    ("set_difference(dynamic(5), dynamic([1]))", []),
    ("set_difference(dynamic(1), dynamic(null))", []),
    ("set_difference(dynamic([1,2]), dynamic(2))", [1, 2]),
    ("set_difference(dynamic([2.5, 2.50]), dynamic([]))", [2.5]),
    ("set_difference(dynamic([]), dynamic([1]))", []),
    ("set_difference(split('a,b,c', ','), pack_array('b'))", ["a", "c"]),
    ("set_difference(dynamic([1, 1.5]), dynamic([1]))", [1.5]),
    ("set_difference(dynamic([1, [2]]), dynamic([1]))", [[2]]),
    ("set_difference(dynamic([1, 2]), dynamic([1, 'z']))", [2]),
    ("set_difference(dynamic([true]), dynamic([true]))", []),
    ("set_difference(dynamic([true, false]), dynamic([true]))", [False]),
    ("set_intersect(dynamic([3,1,2,1]), dynamic([1,3]))", [1, 3]),
    ("set_intersect(dynamic([3,1,2]), dynamic([2,3,1]))", [2, 3, 1]),
    ("set_intersect(dynamic([1,3]), dynamic([3,1,2,1]))", [3, 1]),
    ("set_intersect(dynamic([5,4,3,2,1]), dynamic([1,2,3,4,5]))", [1, 2, 3, 4, 5]),
    ("set_intersect(dynamic(['b','a','c']), dynamic(['c','b','a']))", ["c", "b", "a"]),
    ("set_intersect(dynamic([3,1,2]), dynamic([2,3,1]), dynamic([1,3]))", [1, 3]),
    ("set_intersect(dynamic([1, 1.0, '1', null]), dynamic([1.0, '1', 1, null]))", [1.0, "1", 1]),
    ("set_intersect(dynamic([[1],{'a':1}]), dynamic([{'a':1},[1]]))", [{"a": 1}, [1]]),
    ("set_intersect(dynamic([3,1,2]), dynamic([1,1,3]))", [1, 3]),
    ("set_intersect(dynamic([1]), dynamic([]))", []),
    ("set_intersect(dynamic(null), dynamic([1]))", None),
    ("set_intersect(dynamic([1]), dynamic(null))", None),
    ("set_intersect(dynamic(null), dynamic(1))", None),
    ("set_intersect(dynamic(1), dynamic([1]))", []),
    ("set_intersect(dynamic([1]), dynamic(1))", []),
    ("set_intersect(dynamic([true, 'a']), dynamic([true]))", [True]),
    ("set_intersect(dynamic([true]), dynamic([true, 'a']))", [True]),
    ("set_union(dynamic([3,1,3]), dynamic([2,1,4]))", [3, 1, 2, 4]),
    ("set_union(dynamic([1, 1.0, '1']), dynamic([1, true]))", [1, 1.0, "1", True]),
    ("set_union(dynamic([1, null]), dynamic([null, 2]))", [1, 2]),
    ("set_union(dynamic([3,1,null]), dynamic([2,1]))", [3, 1, 2]),
    ("set_union(dynamic(null), dynamic([1]))", [1]),
    ("set_union(dynamic([1]), dynamic(null))", [1]),
    ("set_union(dynamic(null), dynamic(null))", None),
    ("set_union(dynamic(null), dynamic(1))", []),
    ("set_union(dynamic(1), dynamic(2))", []),
    ("set_union(dynamic(1), dynamic([2]))", [2]),
    ("set_union(dynamic([2]), dynamic(1))", [2]),
    ("set_union(dynamic([[1],[1]]), dynamic([{'b':1,'a':2},{'a':2,'b':1}]))",
     [[1], {"b": 1, "a": 2}, {"a": 2, "b": 1}]),
    ("set_union(dynamic([1]), dynamic([2]), dynamic([3, 1]))", [1, 2, 3]),
    ("set_union(dynamic([]), dynamic([]))", []),
    ("set_union(dynamic([0.0]), dynamic([-0.0]))", [0.0, -0.0]),
    ("set_union(dynamic([true]), dynamic([true]))", [True]),
    ("set_union(dynamic([true, 'a']), dynamic([true]))", [True, "a"]),
]


@pytest.mark.parametrize(("expression", "expected"), FOLDED)
def test_folded_as_kusto_folds(expression: str, expected: object) -> None:
    assert _typed(_values(f"print r = {expression}")[0]) == _typed(expected)


R = "datatable(a:dynamic, b:dynamic)"

#: `(rows, projection, Kusto's values)` — each measured over rows.
OVER_ROWS = [
    (f"{R}[dynamic([3,1,2,3,1]), dynamic([2])]", "set_difference(a, b)", [3, 1]),
    (f"{R}[dynamic([1, null]), dynamic([])]", "set_difference(a, b)", [1]),
    (f"{R}[dynamic(null), dynamic([1])]", "set_difference(a, b)", None),
    (f"{R}[dynamic(5), dynamic([1])]", "set_difference(a, b)", []),
    (f"{R}[dynamic([1, 2]), dynamic([1.0])]", "set_difference(a, b)", [1, 2]),
    (f"{R}[dynamic([1, 2]), dynamic([1])]", "set_difference(a, b)", [2]),
    (f"{R}[dynamic([1, 'x']), dynamic(['x'])]", "set_difference(a, b)", [1]),
    (f"{R}[dynamic([1, 'x']), dynamic([1, 'x'])]", "set_difference(a, b)", []),
    (f"{R}[dynamic([{{'a':1,'b':2}}]), dynamic([{{'b':2,'a':1}}])]", "set_difference(a, b)",
     [{"a": 1, "b": 2}]),
    (f"{R}[dynamic([true, 'a']), dynamic([true])]", "set_difference(a, b)", ["a"]),
    (f"{R}[dynamic([3,1,2,1]), dynamic([1,3])]", "set_intersect(a, b)", [1, 3]),
    (f"{R}[dynamic([5,4,3,2,1]), dynamic([1,2,3,4,5])]", "set_intersect(a, b)", [1, 2, 3, 4, 5]),
    (f"{R}[dynamic(['b','a','c']), dynamic(['c','b','a'])]", "set_intersect(a, b)",
     ["c", "b", "a"]),
    (f"{R}[dynamic([1, 2]), dynamic([1])]", "set_intersect(a, b)", [1]),
    (f"{R}[dynamic([1, 'z']), dynamic([1])]", "set_intersect(a, b)", [1]),
    (f"{R}[dynamic([3,1,3]), dynamic([2,1,4])]", "set_union(a, b)", [3, 1, 2, 4]),
    (f"{R}[dynamic(null), dynamic([1])]", "set_union(a, b)", [1]),
    (f"{R}[dynamic(1), dynamic([2])]", "set_union(a, b)", [2]),
    (f"{R}[dynamic([1, 'z']), dynamic([1])]", "set_union(a, b)", [1, "z"]),
    ("range i from 1 to 1 step 1 | extend a = pack_array(i, tostring(i)), b = pack_array(i)",
     "set_difference(a, b)", ["1"]),
    ("range i from 1 to 1 step 1 | extend a = pack_array(i, 'x'), b = pack_array('x')",
     "set_difference(a, b)", [1]),
    ("datatable(s:string, t:string)['[\"a\", 1]', '[\"a\"]']",
     "set_difference(parse_json(s), parse_json(t))", [1]),
    ("datatable(s:string, t:string)['[1.5, \"a\"]', '[1.5]']",
     "set_difference(parse_json(s), parse_json(t))", ["a"]),
    ("datatable(s:string, t:string)['[1, \"1\"]', '[1]']",
     "set_intersect(parse_json(s), parse_json(t))", [1]),
    ("datatable(s:string, t:string)['[1, 2]', '[1, \"z\"]']",
     "set_union(parse_json(s), parse_json(t))", [1, 2, "z"]),
]


@pytest.mark.parametrize(("rows", "projection", "expected"), OVER_ROWS)
def test_over_rows_as_kusto_computes(rows: str, projection: str, expected: object) -> None:
    assert _typed(_values(f"{rows} | project r = {projection}")[0]) == _typed(expected)


def test_an_element_mv_expand_produced_is_a_dynamic_scalar() -> None:
    """Measured: `[2]` for both rows — the expanded `1` and `2` contribute
    nothing, as a dynamic scalar does."""
    query = (
        "datatable(d:dynamic)[dynamic([1,2])] | mv-expand d "
        "| project r = set_union(d, dynamic([2]))"
    )
    rows = duckdb_kql.kql(duckdb_kql.connect(), query).fetchall()
    assert [json.loads(r) for (r,) in rows] == [[2], [2]]


#: `(query, ours, Kusto's)` — where Kusto's `set_difference` contradicts
#: itself (TRANSLATION.md §9). **Kusto's answers here are not ours**; each
#: differs from what Kusto gives for the same values another way.
ROW_ENGINE = [
    # A number in an array that mixes types, over rows: Kusto keeps it.
    ("datatable(s:string, t:string)['[1, \"1\"]', '[1]'] "
     "| project r = set_difference(parse_json(s), parse_json(t))", ["1"], [1, "1"]),
    (f"{R}[dynamic([1, '1']), dynamic([1])] | project r = set_difference(a, b)", ["1"], [1, "1"]),
    (f"{R}[dynamic([1, 2]), dynamic([1, 'z'])] | project r = set_difference(a, b)", [2], [1, 2]),
    ("datatable(s:string, t:string)['[1, 1.5]', '[1]'] "
     "| project r = set_difference(parse_json(s), parse_json(t))", [1.5], [1, 1.5]),
    # A boolean in an array that mixes types: Kusto keeps it folded.
    ("print r = set_difference(dynamic([true, 'a']), dynamic([true]))", ["a"], [True, "a"]),
    ("print r = set_difference(dynamic([false, 'a']), dynamic([false]))", ["a"], [False, "a"]),
    ("datatable(s:string, t:string)['[true, \"a\"]', '[true]'] "
     "| project r = set_difference(parse_json(s), parse_json(t))", ["a"], [True, "a"]),
]


@pytest.mark.parametrize(("query", "ours", "kusto"), ROW_ENGINE)
def test_where_kusto_contradicts_itself_we_answer_by_typed_equality(
    query: str, ours: object, kusto: object
) -> None:
    assert _typed(_values(query)[0]) == _typed(ours) != _typed(kusto)


@pytest.mark.parametrize("name", ["set_union", "set_intersect", "set_difference"])
def test_one_argument_is_refused(name: str) -> None:
    """Measured: Kusto refuses `set_union(dynamic([1]))`."""
    with pytest.raises(KqlUnsupportedError, match="two or more"):
        duckdb_kql.to_sql(f"print r = {name}(dynamic([1]))")


@pytest.mark.parametrize(
    "call", ["set_union(1, dynamic([2]))", "set_union('x', dynamic([2]))",
             "set_difference(dynamic([1]), 1)"],
)
def test_a_literal_that_is_not_dynamic_is_refused(call: str) -> None:
    """SEM0234 on the emulator: "all arguments are expected to have the same
    type 'dynamic'"."""
    with pytest.raises(KqlUnsupportedError, match="SEM0234"):
        duckdb_kql.to_sql(f"print r = {call}")


def test_a_column_that_is_not_dynamic_is_an_error_at_run_time() -> None:
    """SEM0234 on the emulator; a column's type is known only at run time here."""
    query = "datatable(s:string)['[1]'] | project r = set_union(s, dynamic([2]))"
    with pytest.raises(duckdb.Error, match="SEM0234"):
        duckdb_kql.kql(duckdb_kql.connect(), query).fetchall()


def test_a_user_column_named_like_a_parameter_is_not_captured() -> None:
    """Columns named like every lambda parameter the SQL uses. This answered
    `[2]` three times: in `{'k': _x, 'i': _i}` DuckDB read the *columns* `_x`
    and `_i`, not the parameters (`translate/lambdas.py`)."""
    query = (
        "datatable(_a:dynamic, _x:dynamic, _i:long, _p:long, _l:long, _s:long, _o:long)"
        "[dynamic([1,2,3]), dynamic([2]), 7, 7, 7, 7, 7] "
        "| project r = set_difference(_a, _x), i = set_intersect(_a, _x), u = set_union(_x, _a)"
    )
    assert _values(query) == [[1, 3], [2], [2, 1, 3]]
