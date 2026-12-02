"""Dynamic arrays as lists and sets: the collecting aggregates and the set functions.

`make_list`, `make_set` and their `_if` forms collect values into a dynamic
array; `set_union`, `set_intersect` and `set_difference` combine arrays. Both
families take a dynamic array apart into its elements and compare elements as
typed values, so they share one definition of each — all of it measured on the
emulator (2026-12-02; the trap tests are `tests/test_collect.py` and
`tests/test_set_functions.py`):

* **An element is a JSON value, compared by its canonical text.** DuckDB
  re-serialises each element of a `CAST(… AS JSON[])`, so `2.50` and `2.5` are
  one value while `1`, `1.0`, `'1'` and `true` are four — as in Kusto, where
  they are four too. A bag's keys keep their order, and Kusto compares bags
  key-order-sensitively: `{"a":1,"b":2}` and `{"b":2,"a":1}` are two values.
* **Order is first occurrence.** `make_set` over `3, 3, 1, 2` is `[3, 1, 2]`,
  a `maxSize` of 2 keeps `[3, 1]`, and `set_union([3,1,3], [2,1,4])` is
  `[3, 1, 2, 4]`. `list_distinct` keeps
  one of each in no defined order, so :func:`ordered_distinct` sorts instead —
  O(n log n), where a `list_position` test per element would be O(n²).
* **A dynamic array contributes its elements, one level deep.** This is what
  `make_list` got wrong: over a dynamic column Kusto flattens each array
  (`[1,2]` and `[3]` make `[1,2,3]`), where `list(d)` collected the arrays.

The aggregates are rendered from :func:`render_collect`, the set functions
from :func:`render_set_function`; `translate/__init__.py` reaches both before
any registry template.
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


# ---------------------------------------------------------------------------
# set_union, set_intersect, set_difference
# ---------------------------------------------------------------------------

_NOT_DYNAMIC = (
    "error('duckdb-kql: {name}() takes only dynamic arguments; Kusto refuses "
    "any other type (SEM0234)')"
)


def _as_json(name: str, node: ir.Expr) -> str:
    """One argument as JSON, or a refusal where it is not a dynamic.

    Kusto refuses a non-dynamic argument outright — SEM0234, "all arguments
    are expected to have the same type 'dynamic'". A literal shows its kind
    here; anything else is asked of `typeof` at run time, where an untyped
    `NULL` is `dynamic(null)`'s rendering — a type DuckDB 2.0 names `"NULL"`,
    quotes included. A *typed* null (`long(null)`) is refused, as Kusto
    refuses a long.
    """
    from . import render_expr

    if isinstance(node, ir.Literal) and node.kind not in ("dynamic", None):
        raise KqlUnsupportedError(
            f"function:{name}",
            hint=f"{name}() takes only dynamic arguments; Kusto refuses a "
            f"{node.kind} (SEM0234)",
        )
    sql = render_expr(node)
    return (
        f"CASE WHEN {is_dynamic_type(sql)} OR typeof({sql}) IN ('NULL', '\"NULL\"') "
        f"THEN to_json({sql}) ELSE {_NOT_DYNAMIC.format(name=name)} END"
    )


def _arg(i: int) -> str:
    """Argument *i* (1-based) of the bound argument list."""
    return f"_a[{i}]"


def _is_null(i: int) -> str:
    return f"({_arg(i)} IS NULL OR json_type({_arg(i)}) = 'NULL')"


def _members(i: int) -> str:
    """Argument *i*'s elements; a scalar or a null has none."""
    return f"(CASE WHEN json_type({_arg(i)}) = 'ARRAY' THEN CAST({_arg(i)} AS JSON[]) ELSE [] END)"


def _without_nulls(items: str) -> str:
    """Every set function drops a null element, measured: `set_union([1,
    null], [null, 2])` is `[1, 2]` — where `make_set` keeps one."""
    return f"list_filter({items}, lambda _x: _x IS NOT NULL)"


def _set_body(name: str, count: int) -> str:
    """The function over the bound argument list `_a`, JSON elements in each.

    * `set_union`: every array's elements, first occurrence first; null only
      when **every** argument is null, and a scalar contributes nothing.
    * `set_intersect`: the **last** array's elements that every other array
      holds, in the last array's order — measured, `set_intersect([3,1,2],
      [2,3,1], [1,3])` is `[1, 3]`; null when **any** argument is null.
    * `set_difference`: the first array's elements that no other array holds;
      null when the first is null, `[]` when it is a scalar, and a null or
      scalar after it subtracts nothing.
    """
    indices = range(1, count + 1)
    if name == "set_union":
        empty = " AND ".join(_is_null(i) for i in indices)
        items = _without_nulls(f"flatten([{', '.join(_members(i) for i in indices)}])")
    elif name == "set_intersect":
        empty = " OR ".join(_is_null(i) for i in indices)
        # Every other array's elements, bound once: inside the per-element
        # lambda they would be re-parsed for each element tested.
        others = "[" + ", ".join(_members(i) for i in indices[:-1]) + "]"
        items = bind_once(
            others, "_m",
            f"list_filter({_without_nulls(_members(count))}, "
            "lambda _x: len(list_filter(_m, lambda _y: NOT list_contains(_y, _x))) = 0)",
        )
    else:
        empty = _is_null(1)
        others = f"flatten([{', '.join(_members(i) for i in indices[1:])}])"
        items = bind_once(
            others, "_o",
            f"list_filter({_without_nulls(_members(1))}, lambda _x: NOT list_contains(_o, _x))",
        )
    return f"CASE WHEN {empty} THEN NULL ELSE to_json({ordered_distinct(items)}) END"


def render_set_function(node: ir.FunctionCall) -> str:
    """`set_union`, `set_intersect`, `set_difference` — two or more dynamics."""
    name = node.name.lower()
    if len(node.args) < 2:
        raise KqlUnsupportedError(
            f"function:{name}", hint=f"{name}() takes two or more arrays, as in Kusto"
        )
    bound = "[" + ", ".join(_as_json(name, a) for a in node.args) + "]"
    return bind_once(bound, "_a", _set_body(name, len(node.args)))
