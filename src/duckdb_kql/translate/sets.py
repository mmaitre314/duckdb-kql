"""Dynamic arrays as lists and sets: the collecting aggregates.

`make_list`, `make_set` and their `_if` forms collect values into a dynamic
array. They take a dynamic array apart into its elements and compare elements
as typed values — all of it measured on the emulator (2026-12-02; the trap
test is `tests/test_collect.py`):

* **An element is a JSON value, compared by its canonical text.** DuckDB
  re-serialises each element of a `CAST(… AS JSON[])`, so `2.50` and `2.5` are
  one value while `1`, `1.0`, `'1'` and `true` are four — as in Kusto, where
  they are four too. A bag's keys keep their order, and Kusto compares bags
  key-order-sensitively: `{"a":1,"b":2}` and `{"b":2,"a":1}` are two values.
* **Order is first occurrence.** `make_set` over `3, 3, 1, 2` is `[3, 1, 2]`,
  and a `maxSize` of 2 keeps `[3, 1]`. `list_distinct` keeps
  one of each in no defined order, so :func:`ordered_distinct` sorts instead —
  O(n log n), where a `list_position` test per element would be O(n²).
* **A dynamic array contributes its elements, one level deep.** This is what
  `make_list` got wrong: over a dynamic column Kusto flattens each array
  (`[1,2]` and `[3]` make `[1,2,3]`), where `list(d)` collected the arrays.

The aggregates are rendered from :func:`render_collect`, which
`translate/__init__.py` reaches before any registry template.
"""

from __future__ import annotations

from .. import ir
from ..errors import KqlUnsupportedError
from .lambdas import bind_once

#: What `make_list`, `make_set` and their `_if` forms return at most, and the
#: largest `maxSize` they accept. Measured: 1,048,600 rows collect 1,048,576
#: elements with no `maxSize` given, and `maxSize` 1,048,577 is SEM0248.
MAX_COLLECTED = 1_048_576

#: Aggregate name -> (distinct, index of the predicate or None, index of maxSize).
COLLECTING: dict[str, tuple[bool, int | None, int]] = {
    "make_list": (False, None, 1),
    "make_set": (True, None, 1),
    "make_list_if": (False, 1, 2),
    "make_set_if": (True, 1, 2),
}


def is_dynamic_type(sql: str) -> str:
    """Whether *sql* is a dynamic in this translation: JSON, or a DuckDB list
    (`split` and its kin return one). Asked of `typeof`, at run time, because a
    column carries no type at translation time."""
    return f"(typeof({sql}) = 'JSON' OR typeof({sql}) LIKE '%]')"


def ordered_distinct(items: str) -> str:
    """The list *items* with the first occurrence of each value only, in order.

    Sorted by `(value, position)`, the first of each run of equal values kept,
    then sorted back by position. A null element is a value like any other here
    — `make_set` keeps one — and the callers that drop nulls do so first.

    The pairs are `row(…)`, not `{'k': _x, …}`: inside a lambda, DuckDB
    resolves a bare name in a struct literal to a same-named *column* in scope
    before the lambda's parameter (`lambdas.py`), so a table with a column `_x`
    or `_i` answered every set with that column's value.
    """
    keyed = "list_sort(list_transform(_l, lambda _x, _i: row(_x, _i)))"
    firsts = bind_once(
        keyed, "_s",
        "list_filter(_s, lambda _p, _j: _j = 1 OR _s[_j - 1][1] IS DISTINCT FROM _p[1])",
    )
    by_position = f"list_sort(list_transform({firsts}, lambda _p: row(_p[2], _p[1])))"
    return bind_once(items, "_l", f"list_transform({by_position}, lambda _p: _p[2])")


# ---------------------------------------------------------------------------
# make_list, make_set, make_list_if, make_set_if
# ---------------------------------------------------------------------------


def _elements(value: str, as_dynamic: str) -> str:
    """`JSON[]` — what one collected value contributes.

    A dynamic array contributes its elements, a dynamic null nothing, anything
    else itself. *as_dynamic* is the value as it is stored inside a dynamic (a
    datetime spelled as KQL spells it); the branch is chosen by `typeof`, so a
    string that happens to read as a JSON array stays a string. Asking
    `TRY_CAST(value AS JSON)` instead was how `make_set` crashed on the string
    `'[1,2]'`, which Kusto collects as a string.
    """
    flat = bind_once(
        f"to_json({value})", "_e",
        "CASE json_type(_e) WHEN 'ARRAY' THEN CAST(_e AS JSON[]) WHEN 'NULL' THEN [] ELSE [_e] END",
    )
    return f"CASE WHEN {is_dynamic_type(value)} THEN {flat} ELSE [{as_dynamic}] END"


def collect_sql(
    value: str, as_dynamic: str, predicate: str | None, *, distinct: bool, cap: int
) -> str:
    """One collecting aggregate, as a JSON array — `[]` when nothing survives.

    A row is skipped when its value is null or its predicate is not true; the
    survivors' elements are concatenated, deduplicated for a set (first
    occurrence first), and cut at *cap*. Kusto fills a set until it holds
    `maxSize` values, so the cut comes after the deduplication: `make_set` of
    `1, 1, 2, 3` with `maxSize` 2 is `[1, 2]`.
    """
    keep = f"{value} IS NOT NULL" + (f" AND ({predicate})" if predicate else "")
    items = f"flatten(list({_elements(value, as_dynamic)}) FILTER (WHERE {keep}))"
    if distinct:
        items = ordered_distinct(items)
    return f"to_json(coalesce(list_slice({items}, 1, {cap}), []))"


def _cap(name: str, args: tuple[ir.Expr, ...], index: int) -> int:
    """The `maxSize` argument, or Kusto's default, which is also its maximum.

    Kusto needs a constant: a column is SEM0040, a real SEM0031, and outside
    `[1..1048576]` SEM0248. It folds a constant expression (`1 + 1`,
    `toscalar(print 2)`), which this does not, so those are refused here
    rather than guessed at; and it fails at run time on `int(2)`, so an `int`
    literal is refused as well. A `long` literal — `2`, or `long(2)`, which
    lowers to one — is the case that is taken.
    """
    if len(args) <= index:
        return MAX_COLLECTED
    size = args[index]
    if not (
        isinstance(size, ir.Literal)
        and size.kind == "long"
        and isinstance(size.value, int)
        and not isinstance(size.value, bool)
    ):
        raise KqlUnsupportedError(
            f"aggregate:{name}",
            hint=f"{name}()'s maxSize must be a long literal here: Kusto "
            "refuses a column (SEM0040) or a real (SEM0031), fails at run time "
            "on int(n), and folds a constant expression, which this "
            "translation does not",
        )
    if not 1 <= size.value <= MAX_COLLECTED:
        raise KqlUnsupportedError(
            f"aggregate:{name}",
            hint=f"{name}() expects maxSize in [1..{MAX_COLLECTED}]; Kusto "
            "refuses anything else (SEM0248)",
        )
    return size.value


def render_collect(expr: ir.FunctionCall) -> str:
    """`make_list(x [, maxSize])`, `make_set_if(x, pred [, maxSize])` and kin."""
    from . import _dynamic_element, render_expr

    name = expr.name.lower()
    distinct, predicate_at, size_at = COLLECTING[name]
    if len(expr.args) not in (size_at, size_at + 1):
        raise KqlUnsupportedError(
            f"aggregate:{name}",
            hint=f"{name}() takes {size_at} or {size_at + 1} arguments",
        )
    cap = _cap(name, expr.args, size_at)
    value = expr.args[0]
    predicate = None if predicate_at is None else render_expr(expr.args[predicate_at])
    return collect_sql(
        render_expr(value), _dynamic_element(value), predicate, distinct=distinct, cap=cap
    )

