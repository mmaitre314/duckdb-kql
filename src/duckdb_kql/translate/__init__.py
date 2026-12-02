"""Translation — IR to DuckDB SQL (pipeline stage 3).

Renders a KQL pipeline as a chain of CTEs, one per operator, per
``docs/TRANSLATION.md`` §1. The 1:1 correspondence keeps generated SQL
debuggable; DuckDB's optimizer collapses the chain, so there is no cost to it.

Every rule marked ``Rn`` below is a semantic invariant from ``TRANSLATION.md``
§4 — a place where KQL and SQL look identical and behave differently.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import math
import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from .. import ir
from .._state import State
from ..errors import KqlUnsupportedError
from . import lambdas, naming, sets, sharing
from .functions import (
    _TODATETIME,
    _TOTIMESPAN,
    BINARY_OPERATORS,
    long_or_wider,
    lookup,
    lookup_aggregate,
    term_match_sql,
    zero_sign,
)
from .regexfrag import find_lookaround, neutralise_groups, to_re2_named_groups

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..params import ParameterDeclaration
    from ..schema import Schema

__all__ = ["to_sql", "TranslationResult"]

#: Placeholder slot -> the value bound to it. See duckdb_kql.params.
Parameters = dict[str, Any]

#: KQL type name -> DuckDB type (docs/TRANSLATION.md §2).
#:
#: Aliases included. KQL accepts several spellings for most types and they are
#: not decoration — the documentation's own examples use them, and `parse … t:
#: date` in the corpus is one. Transcribed from `Symbols/ScalarTypes.cs`
#: (`PrimitiveSymbol`'s second argument) rather than guessed, so the set is the
#: same one a cluster accepts. Note `int` and its unsigned/narrow aliases all
#: map to INTEGER: KQL has no unsigned or narrow integer *type*, only names
#: that mean `int`.
TYPE_MAP = {
    "bool": "BOOLEAN",
    "boolean": "BOOLEAN",
    "int": "INTEGER",
    "int32": "INTEGER", "uint": "INTEGER", "uint32": "INTEGER",
    "int8": "INTEGER", "uint8": "INTEGER", "int16": "INTEGER", "uint16": "INTEGER",
    "long": "BIGINT",
    "int64": "BIGINT", "ulong": "BIGINT", "uint64": "BIGINT",
    "real": "DOUBLE",
    "double": "DOUBLE",
    "float": "DOUBLE",
    "decimal": "DECIMAL(38,9)",
    "string": "VARCHAR",
    "datetime": "TIMESTAMP",
    "date": "TIMESTAMP",
    "timespan": "INTERVAL",
    "time": "INTERVAL",
    "guid": "UUID",
    "uuid": "UUID", "uniqueid": "UUID",
    "dynamic": "JSON",
}


class TranslationResult(str):
    """The generated SQL, plus what has to travel alongside it.

    It *is* the SQL string, so anything expecting one keeps working, but it also
    carries ``parameters`` — the values for the ``$slot`` placeholders a
    ``declare query_parameters`` query renders. Those are not optional extras:
    running the SQL without them fails, which is the point. The values were
    never text in the first place, so there is nothing to escape.
    """

    udfs: frozenset[str] = frozenset()
    parameters: Parameters = {}  # noqa: RUF012 - immutable-by-convention default
    #: Declared parameters left without a value or a default. The SQL is still
    #: valid text, but it cannot run until these are supplied.
    unbound: tuple[str, ...] = ()
    #: The query's ``declare query_parameters`` declarations, in order. Needed
    #: by anything that has to explain a generated ``$slot`` back to a human —
    #: the build-time CLI writes them into the SQL's header, because otherwise a
    #: consumer is handed a placeholder with no way to know what belongs in it.
    declarations: tuple[ParameterDeclaration, ...] = ()
    #: The ``$slot`` placeholders the SQL actually contains. Not every declared
    #: parameter reaches the SQL — one may be unused, or shadowed everywhere by
    #: a column of its name (R23) — and DuckDB refuses a value bound to a
    #: placeholder the statement does not mention.
    slots: frozenset[str] = frozenset()

    def with_parameters(
        self,
        parameters: Parameters,
        unbound: tuple[str, ...] = (),
        declarations: tuple[ParameterDeclaration, ...] = (),
    ) -> TranslationResult:
        result = TranslationResult(str(self))
        result.udfs = self.udfs
        result.slots = self.slots
        result.parameters = parameters
        result.unbound = unbound
        result.declarations = declarations
        return result


# ---------------------------------------------------------------------------
# Identifiers and literals
# ---------------------------------------------------------------------------


def quote_ident(name: str) -> str:
    """Always double-quote (R7).

    KQL identifiers are case-sensitive while DuckDB folds case, so emitting a
    bare identifier risks silently merging two distinct KQL columns.
    """
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


def quote_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def render_parameter(param: ir.Parameter) -> str:
    """A declared parameter, as a DuckDB placeholder with its declared type.

    The cast is not decoration. Without it DuckDB has to infer a placeholder's
    type from context, and in positions like ``SELECT $p`` there is no context
    to infer from; stating the declared type keeps a parameter behaving exactly
    like the literal it stands in for.
    """
    _NAMES = _NAMES_STATE.get()
    if _NAMES is not None:
        _NAMES.slots.add(param.slot)
    return f"CAST(${param.slot} AS {TYPE_MAP[param.kind]})"


#: Literal kinds whose typed null keeps its type in a column. Measured: `print
#: a = long(null) | project gettype(a)` is `long`, and so for each of these —
#: a bare NULL was DuckDB's `"NULL"` type, which every one reported as `string`.
_TYPED_NULLS = frozenset(
    {"int", "long", "real", "decimal", "datetime", "timespan", "bool", "guid"}
)


#: The operators Kusto computes in `long` when both operands are `int`.
_ARITHMETIC = frozenset({"+", "-", "*", "/", "%"})


def _widen_int(node: ir.Expr, sql: str) -> str:
    """*sql* as a BIGINT when *node* is statically an `int`.

    Measured: `int` arithmetic is `long` in Kusto — `int + int`, `*`, `/`,
    `%` and unary `-` over rows are all `long`, and `int(2147483647) +
    int(1)` is 2147483648. DuckDB keeps `INTEGER + INTEGER` an INTEGER and
    raises an overflow at 2^31, so an operand known to be an `int` is widened
    first. Known only where the IR says so (`_is_int_expr`): a column of type
    int still meets DuckDB's rule, which is `docs/column-types-proposal.md`'s.
    """
    return f"CAST({sql} AS BIGINT)" if _is_int_expr(node) else sql


def _is_int_expr(node: ir.Expr) -> bool:
    """Whether *node* is certainly a 32-bit `int`: an `int(…)` literal, a
    `toint()`, or `iff`/`coalesce`/`max_of`/`min_of` over those — measured,
    each of those stays `int` in Kusto, and in DuckDB stays INTEGER."""
    if isinstance(node, (ir.Literal, ir.Parameter)):
        return node.kind == "int"
    if isinstance(node, ir.FunctionCall):
        name, args = node.name.lower(), node.args
        if name == "toint":
            return True
        if name in ("iff", "iif"):
            return len(args) == 3 and _is_int_expr(args[1]) and _is_int_expr(args[2])
        if name in ("coalesce", "max_of", "min_of"):
            return bool(args) and all(_is_int_expr(a) for a in args)
    return False


def render_literal(lit: ir.Literal) -> str:
    if lit.value is None and lit.kind in _TYPED_NULLS:
        return f"CAST(NULL AS {TYPE_MAP[lit.kind]})"
    if lit.kind == "null" or lit.value is None:
        return "NULL"
    if lit.kind == "bool":
        return "TRUE" if lit.value else "FALSE"
    if lit.kind == "string":
        return quote_string(str(lit.value))
    if lit.kind == "long":
        # KQL's default integer is 64-bit; don't let DuckDB infer INTEGER and
        # overflow at 2^31 (docs/TRANSLATION.md §2).
        return f"CAST({int(lit.value)} AS BIGINT)"
    if lit.kind == "int":
        # `int(…)` is 32-bit — measured, an Int32 column whose `gettype` is
        # `int`. It was BIGINT, so every such column said `long`. Arithmetic
        # on it is promoted back to long, as Kusto's is (`_widen_int`).
        return f"CAST({int(lit.value)} AS INTEGER)"
    if lit.kind in ("real", "decimal"):
        value = float(lit.value)
        if value != value or value in (float("inf"), float("-inf")):
            # `real(nan)` reached DuckDB as the bare word `nan` — a column.
            text = "NaN" if value != value else ("Infinity" if value > 0 else "-Infinity")
            return f"CAST('{text}' AS DOUBLE)"
        if value == 0 and math.copysign(1.0, value) < 0:
            # DuckDB reads `-0.0` as a DECIMAL, which has no negative zero:
            # `print -0.0` answered 0.0, where Kusto's is -0.0. Text keeps it.
            return "CAST('-0.0' AS DOUBLE)"
        return f"CAST({lit.value} AS DOUBLE)"
    if lit.kind == "datetime":
        # A `datetime(...)` literal accepts everything todatetime() does, so it
        # must go through the same conversion (R8). `TIMESTAMP '12-02-2022'` is
        # both wrong and *loud* — DuckDB raises rather than returning the date
        # KQL would. DuckDB constant-folds this, so there is no runtime cost.
        return _TODATETIME.format(quote_string(str(lit.value)))
    if lit.kind == "timespan":
        return _render_timespan_literal(str(lit.value))
    if lit.kind == "guid":
        return f"UUID {quote_string(str(lit.value))}"
    if lit.kind == "dynamic":
        if lit.value is None:
            return "CAST(NULL AS JSON)"
        return f"CAST({quote_string(str(lit.value))} AS JSON)"
    raise KqlUnsupportedError(f"literal:{lit.kind}")


def _render_timespan_literal(text: str) -> str:
    """A timespan literal: DuckDB's own reading where it has one, ticks where not.

    `INTERVAL '1d'` agrees with Kusto for every unit DuckDB parses — measured,
    spelling by spelling — but DuckDB has no `tick`, `nanosecond` or bare
    `milli`, nor the `d.hh:mm:ss` clock form, so `time(1.02:03:04)` and `1tick`
    failed to translate at all. Those are converted to ticks here. A tick is
    100 ns and DuckDB keeps microseconds, so a value that is not a whole number
    of microseconds is refused: `1tick` as zero would be a wrong answer.
    """
    from ..timespans import needs_ticks, ticks

    try:
        count = ticks(text)
    except ValueError as exc:
        # `timespan(l)` reaches here as the text `l`: Kusto refuses it as a
        # literal, and `INTERVAL 'l'` failed in DuckDB's binder instead.
        raise KqlUnsupportedError("literal:timespan", hint=str(exc)) from None
    if not needs_ticks(text):
        return f"INTERVAL {quote_string(text)}"
    if count % 10:
        raise KqlUnsupportedError(
            "literal:timespan",
            hint=f"{text} is {count} ticks of 100 ns; DuckDB keeps whole "
            "microseconds, so it cannot be held exactly",
        )
    return f"to_microseconds(CAST({count // 10} AS BIGINT))"


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------


def render_expr(node: ir.Expr) -> str:
    if type(node).__name__ == "_Sql":
        # Already SQL — `translate.graph` hands rendered columns to helpers
        # such as `render_kql_tostring` that take an expression.
        return node.sql  # type: ignore[attr-defined, no-any-return]
    bound = sharing.slot_for(node)
    if bound is not None:
        # This operator computes *node* once, in a derived table under its FROM,
        # and reads the column here. See translate/sharing.py for when it may.
        return quote_ident(bound)

    if isinstance(node, ir.Literal):
        return render_literal(node)

    if isinstance(node, _GRAPH_EXPRESSIONS):
        from .graph import render_graph_expr

        return render_graph_expr(node)

    if isinstance(node, ir.Parameter):
        return render_parameter(node)

    if isinstance(node, ir.LetRef):
        # Every stage resolves these against its input first (R23). Rendering
        # the value here instead is exactly the bug that rule fixes, so a path
        # that forgot to resolve fails loudly rather than answering.
        raise KqlUnsupportedError(
            f"let:{node.name}",
            hint="internal: a let-bound name reached SQL unresolved; please "
            "report the query",
        )

    if isinstance(node, ir.ColumnRef):
        return quote_ident(node.name)

    if isinstance(node, ir.ToScalar):
        return render_toscalar(node)

    if isinstance(node, ir.RowContext):
        raise KqlUnsupportedError(
            f"toscalar:{node.name}",
            hint=f"`{node.name}` is bound to a value of the row around this nested "
            "query, which is evaluated once, outside any row (Kusto: CRT0018)",
        )

    if isinstance(node, ir.RenderedAggregate):
        # Already SQL — see render_aggregate. Parenthesised at construction.
        return node.sql

    if isinstance(node, ir.UnaryOp):
        if node.op == "-":
            return f"(-{_widen_int(node.operand, render_expr(node.operand))})"
        if node.op in ("not", "!"):
            return f"(NOT {render_expr(node.operand)})"
        raise KqlUnsupportedError(f"unary:{node.op}")

    if isinstance(node, ir.BinaryOp):
        if node.op == "/" and (
            _is_timespan_expr(node.left) or _is_timespan_expr(node.right)
        ):
            # Dividing two timespans yields a NUMBER in KQL (`dow / 1d` is "how
            # many days"). DuckDB has no interval division at all, so this would
            # otherwise fail to bind rather than silently mislead.
            return (
                f"(epoch({render_expr(node.left)}) / epoch({render_expr(node.right)}))"
            )
        if node.op == "/" and (_is_real_expr(node.left) or _is_real_expr(node.right)):
            # `//` is the right default (see BINARY_OPERATORS) but it returns
            # NULL for division by zero, where KQL's *float* division returns
            # ±Infinity. `1.0 / 0` is Infinity in Kusto and null under `//`.
            # Where an operand is visibly a real, say so and use plain `/`.
            # Where it is not — a column — `//` still divides correctly and only
            # a zero divisor differs; that residue is in the divergence catalog.
            return f"({render_expr(node.left)} / {render_expr(node.right)})"
        if (
            node.op in ("==", "!=", "<>")
            and _is_dynamic_expr(node.left)
            and _is_dynamic_expr(node.right)
        ):
            # Kusto refuses this outright — SEM0001, "Cannot compare dynamic
            # values without explicit cast" — because it cannot know which
            # comparison is meant. DuckDB compares the JSON text and answers,
            # so without this the query would run where a cluster would not.
            raise KqlUnsupportedError(
                f"operator:{node.op}",
                hint="Kusto refuses to compare two dynamics; cast one with "
                "tostring()/tolong() to say which comparison is meant",
            )
        spec = BINARY_OPERATORS.get(node.op)
        if spec is None:
            raise KqlUnsupportedError(
                f"operator:{node.op}", hint="no DuckDB mapping in this wave"
            )
        left = render_expr(node.left)
        # `matches regex` is the one operator whose right side is a pattern.
        right = (
            render_regex(node.right)
            if node.op == "matches regex"
            else render_expr(node.right)
        )
        if node.op in _ARITHMETIC:
            left, right = _widen_int(node.left, left), _widen_int(node.right, right)

        def build(sqls: Sequence[str]) -> str:
            rendered = _render_term_operator(node, sqls) or spec.template.format(*sqls)
            if spec.null_result is None:
                return rendered
            return _apply_null_semantics(
                rendered,
                spec.null_result,
                ((node.left, sqls[0]), (node.right, sqls[1])),
            )

        if _is_string_context(node):
            return _in_string_context(((node.left, left), (node.right, right)), build)
        return build((left, right))

    if isinstance(node, ir.PathAccess):
        return render_path(node)

    if isinstance(node, ir.InList):
        return render_in_list(node)

    if isinstance(node, ir.HasList):
        return render_has_list(node)

    if isinstance(node, ir.Between):
        return render_between(node)

    if isinstance(node, ir.FunctionCall):
        special = _SPECIAL_FORMS.get(node.name.lower())
        if special is not None:
            rendered = special(node)
            if rendered is not None:
                return rendered
            # A special form that answers None has **declined** this call and the
            # generic path below takes it. Five of them do — see the comment
            # on `_SPECIAL_FORMS`. Not an unconditional `return`, on purpose.
        fn_spec = lookup(node.name)
        if fn_spec is None:
            raise KqlUnsupportedError(
                f"function:{node.name}",
                hint="no DuckDB mapping in this wave; see translate/functions.py",
            )
        args = [_render_arg(node.name, i, a) for i, a in enumerate(node.args)]
        try:
            return fn_spec.render(args)
        except ValueError as e:
            raise KqlUnsupportedError(f"function:{node.name}", hint=str(e)) from None

    raise KqlUnsupportedError(f"expression:{type(node).__name__}")


#: Expressions only `translate.graph` knows how to render.
_GRAPH_EXPRESSIONS = (ir.GraphVar, ir.GraphProperty, ir.GraphElement, ir.GraphCall)


def render_bin(node: ir.FunctionCall, name: str = "bin") -> str:
    """``bin(value, roundTo)`` — round *down* to a multiple of *roundTo*.

    Two different computations share one KQL name, and which applies is decided
    by the *type* of ``roundTo``, so it is resolved here rather than by a
    template. A timespan means datetime binning.

    KQL bins a datetime from **0001-01-01**, where its ticks start — measured:
    `bin(datetime(1970-01-01), 7d)` is 1969-12-29, so weekly bins start on a
    Monday. This said "the Unix epoch" and did the arithmetic on epoch seconds,
    which agrees only for a span that divides the 719,162 days between the two
    origins — `1d`, `2d`, `1h` — and put every `7d`, `3d` or `7m` bucket on the
    wrong boundary. The test that pinned it binned by `1d`, where both origins
    agree. A zero or negative span is null for a datetime.

    A timespan is binned from zero by floor division: `bin(2500ms, 500ms)` is
    2.5 seconds (through seconds and a `BIGINT` cast it was 2), `bin(-90m, 1h)`
    is -2h, a zero span is null and `bin(90m, -1h)` is 2h.

    **The value's type is not known here** — `bin(Duration, 1d)` over a column
    holding `EndTime - StartTime` is a timespan, and a bare column was assumed
    to be a datetime. So the expression works for either: it subtracts the
    remainder, as microseconds, from the value itself — a `TIMESTAMP` minus an
    interval stays a `TIMESTAMP`, an `INTERVAL` minus one an `INTERVAL` — and
    `typeof` picks the origin. `time_bucket` with the origin passed is exact
    for a datetime but does not bind for a timespan.
    """
    if len(node.args) != 2:
        raise KqlUnsupportedError(name, hint="expects (value, roundTo)")
    value, round_to = node.args
    v, r = render_expr(value), render_expr(round_to)

    span_literal = round_to
    if isinstance(round_to, ir.UnaryOp) and round_to.op == "-":
        span_literal = round_to.operand
    if not (isinstance(span_literal, ir.Literal) and span_literal.kind == "timespan"):
        return _numeric_bin(v, r)

    # A timespan bin size means the value is temporal — but binning a *timespan*
    # yields a timespan, while binning a datetime yields a datetime. The
    # emulator confirms: bin(14d + 3h, 1d) is 14.00:00:00, not a date in 1970.
    span = f"epoch_us({r})"
    timespan = f"typeof({v}) = 'INTERVAL'"
    since_origin = f"(epoch_us({v}) + CASE WHEN {timespan} THEN 0 ELSE {_EPOCH_TICKS // 10} END)"
    # `%` truncates toward zero; the second `%` makes it a floor for either sign.
    remainder = f"((({since_origin} % {span}) + {span}) % {span})"
    binnable = f"({span} > 0 OR ({span} < 0 AND {timespan}))"
    return f"CASE WHEN {binnable} THEN {v} - to_microseconds({remainder}) END"


_INTEGER_SQL_TYPES = (
    "('TINYINT', 'SMALLINT', 'INTEGER', 'BIGINT', 'HUGEINT', "
    "'UTINYINT', 'USMALLINT', 'UINTEGER', 'UBIGINT', 'UHUGEINT')"
)


def _numeric_bin(v: str, r: str) -> str:
    """Numeric ``bin(v, r)``: a `long` for integers, a `real` otherwise.

    Measured over rows: `bin(7, 5)` is the long 5, `bin(-7, 5)` is -10 and
    `bin(9007199254740993, 1)` is exact, so integers are not binned through a
    double; one real operand makes it `floor(v / r) * r` in doubles (`bin(0.3,
    0.1)` is 0.2). A zero size is null for integers and NaN for reals; an `int`
    or `bool` is binned as a `long`. ``floor(v / r) * r`` answered the double
    5.0 for `bin(7, 5)`, and lost every integer above 2^53.

    The operand types are known only at run time, and CASE unifies its branch
    types, so the branches are written to keep the operand's type rather than
    chosen by it: ``//`` truncates integers and divides doubles, ``q - q % 1``
    truncates a double without turning an integer into one, and ``'NaN'``
    adapts to the branch type it is only ever selected under. Kusto's integer
    path adjusts the *dividend* when the signs differ — `(v - r + 1) / r * r`
    for a negative value and a positive size — and wraps where that overflows:
    `bin(-9223372036854775806, 4)` is 9223372036854775804 there. The same
    expression overflows loudly here instead of answering the mathematically
    right value, which would disagree just as silently. The lambda evaluates
    each operand once, and ``NULLIF`` keeps an integer zero size null on
    DuckDB 2.0, which raises on a division by zero.

    The fields are read as ``_bin['v']``, not ``_bin.v``: a qualified name
    prefers a *column* `_bin` in scope over the lambda's parameter, and
    `bin(x, 5)` beside a column `_bin` failed to bind
    (`tests/test_lambda_capture.py`).
    """
    bv, br = "_bin['v']", "_bin['r']"
    q = f"({bv} // NULLIF({br}, 0))"
    body = (
        f"CASE WHEN typeof({q}) IN {_INTEGER_SQL_TYPES} THEN "
        f"(CASE WHEN ({bv} < 0) <> ({br} < 0) THEN {bv} + sign({br}) - {br} "
        f"ELSE {bv} END) // NULLIF({br}, 0) * {br} "
        f"WHEN {br} = 0 AND {bv} IS NOT NULL THEN 'NaN' "
        f"WHEN isinf({q}) OR isnan({q}) THEN {q} * {br} "
        f"ELSE ({q} - {q} % 1 - CASE WHEN {q} % 1 < 0 THEN 1 ELSE 0 END) * {br} END"
    )
    pair = f"struct_pack(v := {long_or_wider(v)}, r := {long_or_wider(r)})"
    return lambdas.bind_once(pair, "_bin", body)


def _is_timespan_expr(node: ir.Expr) -> bool:
    """Whether an expression is statically known to be a timespan.

    Only literals and arithmetic over them can be decided without a schema;
    a bare column answers False whatever it holds, so a caller that must be
    right for a timespan column asks `typeof` at run time, as `render_bin`
    does.
    """
    if isinstance(node, (ir.Literal, ir.Parameter)):
        return node.kind == "timespan"
    if isinstance(node, ir.FunctionCall):
        return node.name.lower() in _TIMESPAN_RETURNING
    if isinstance(node, ir.BinaryOp) and node.op in ("+", "-"):
        return _is_timespan_expr(node.left) and _is_timespan_expr(node.right)
    if isinstance(node, ir.BinaryOp) and node.op == "*":
        # `5 * 1h` is a timespan; a scalar factor does not change that.
        return _is_timespan_expr(node.left) or _is_timespan_expr(node.right)
    if isinstance(node, ir.UnaryOp):
        return _is_timespan_expr(node.operand)
    return False


#: Functions whose result is a timespan, so arithmetic on them is timespan
#: arithmetic. `dayofweek` is the surprising one — it returns a *timespan*
#: (days since Sunday), not an integer.
_TIMESPAN_RETURNING = frozenset({"totimespan", "timespan", "dayofweek", "to_timespan"})


def print_column_name(named: ir.NamedExpr, position: int) -> str:
    """An unnamed ``print`` column is ``print_0``, ``print_1``, ... in KQL.

    Not a generic positional name — output names are user-visible.
    """
    if named.name:
        return named.name
    if isinstance(named.expr, ir.ColumnRef):
        return named.expr.name
    return f"print_{position}"


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def render_wildcard(source: ir.WildcardTableRef, schema: Schema | None) -> str:
    """``UT*`` — the matching tables, unioned by name.

    Expanded here rather than at lowering because only this stage knows the
    catalog. Kusto refuses a pattern matching nothing, so `match_wildcard` does.
    """
    from ..schema import match_wildcard

    names = match_wildcard(source, schema)
    parts = [f"SELECT * FROM {_qualified_name(name)}" for name in names]
    return "(" + "\nUNION ALL BY NAME ".join(parts) + ")"


def _qualified_name(name: str) -> str:
    """``Sales.Orders`` -> ``"Sales"."Orders"``; a bare name stays bare."""
    database, _, table = name.rpartition(".")
    if not database:
        return quote_ident(table)
    return f"{quote_ident(database)}.{quote_ident(table)}"


def render_table_ref(source: ir.TableRef) -> str:
    """``"Orders"``, ``"Sales"."Orders"``, or the CTE of a ``let`` in scope.

    Two parts, not three: DuckDB reads ``"db"."name"`` as catalog-and-table and
    finds it wherever the database's search path puts it. Pinning ``"main"`` in
    the middle would be more explicit and would stop resolving the moment
    someone attaches a file whose tables live in another schema.

    A bare name bound by a tabular ``let`` is rendered as that binding's CTE,
    looked up here by its **exact** KQL name — see :class:`_CteNames` for why
    DuckDB is not allowed to make that choice.
    """
    if source.database is None:
        cte = _let_cte(source.name)
        return quote_ident(cte if cte is not None else source.name)
    return f"{quote_ident(source.database)}.{quote_ident(source.name)}"


def render_source(source: ir.Source, schema: Schema | None = None) -> str:
    if isinstance(source, ir.TableRef):
        return f"SELECT * FROM {render_table_ref(source)}"

    if isinstance(source, ir.WildcardTableRef):
        return f"SELECT * FROM {render_wildcard(source, schema)}"

    if isinstance(source, ir.PrintSource):
        # A one-row input, so a `toscalar` can be bound to a column (see
        # `sharing.bind_repeats`); nothing else is, as a print reads no rows.
        scope = sharing.bind_repeats(
            [e.expr for e in source.expressions], '(SELECT 1 AS "_one")', []
        ) if _reads_toscalar(source.expressions) else None
        try:
            cols = [
                f"{render_expr(e.expr)} AS {quote_ident(print_column_name(e, i))}"
                for i, e in enumerate(source.expressions)
            ]
        finally:
            if scope is not None:
                sharing.release()
        if scope is None or not scope.names:
            return "SELECT " + ", ".join(cols)
        return "SELECT " + ", ".join(cols) + f" FROM {scope.source}"

    if isinstance(source, ir.CommandSource):
        # Already SQL — see duckdb_kql.control. Wrapped so the operators after
        # it compose exactly as they would over a table.
        return f"SELECT * FROM ({source.sql})"

    if isinstance(source, ir.RangeSource):
        return render_range(source)

    if isinstance(source, ir.DataTable):
        return render_datatable(source)

    if isinstance(source, ir.GraphSource):
        from .graph import render as render_graph

        return render_graph(source, schema)

    raise KqlUnsupportedError(f"source:{type(source).__name__}")


def render_getschema(prev: str) -> str:
    """``getschema`` — the input's columns, as rows.

    DuckDB's `DESCRIBE` is the only thing that knows a subquery's column types,
    and it works as a subquery itself, so the shape is available without the
    translator having to track types through the pipeline.

    Column names, order and the 0-based ordinal are Kusto's, measured on the
    emulator. `DataType` is the .NET name it reports (`System.SByte` for a bool,
    `System.Data.SqlTypes.SqlDecimal` for a decimal), derived from the same
    table the Kusto client labels its columns with — see duckdb_kql.types.
    """
    from ..types import kusto_type_sql, net_type_sql

    inner = (
        "SELECT column_name AS \"ColumnName\", "
        "CAST(row_number() OVER () - 1 AS INTEGER) AS \"ColumnOrdinal\", "
        f"{kusto_type_sql('column_type')} AS \"ColumnType\" "
        f"FROM (DESCRIBE SELECT * FROM {prev})"
    )
    return (
        'SELECT "ColumnName", "ColumnOrdinal", '
        f'{net_type_sql(chr(34) + "ColumnType" + chr(34))} AS "DataType", '
        f'"ColumnType" FROM ({inner})'
    )


def _datatable_value(value: ir.Expr) -> ir.Expr:
    """A `datatable` cell as Kusto reads it: `-0.0` is 0.0 there — measured,
    `tostring` is `'0.0'` and `1.0 / r` Infinity — where `print -0.0` keeps
    the sign (`render_literal`)."""
    if isinstance(value, ir.Literal) and value.kind == "real" and value.value == 0:
        return ir.Literal(0.0, "real")
    return value


def render_datatable(dt: ir.DataTable) -> str:
    """Render ``datatable(...)`` as a VALUES list.

    Values are given as a flat stream and wrap across the declared columns.
    """
    arity = dt.arity
    if arity == 0:
        raise KqlUnsupportedError("datatable", hint="no columns declared")
    if len(dt.values) % arity:
        raise KqlUnsupportedError(
            "datatable",
            hint=f"{len(dt.values)} values do not divide into {arity} columns",
        )

    names = [quote_ident(n) for n, _ in dt.columns]
    types = [TYPE_MAP.get(t, "VARCHAR") for _, t in dt.columns]

    if not dt.values:
        # An empty datatable still has a schema; SELECT ... WHERE FALSE keeps it.
        cols = ", ".join(
            f"CAST(NULL AS {t}) AS {n}" for n, t in zip(names, types, strict=True)
        )
        return f"SELECT {cols} WHERE FALSE"

    rows = []
    for start in range(0, len(dt.values), arity):
        cells = [
            f"CAST({render_expr(_datatable_value(v))} AS {t})"
            for v, t in zip(dt.values[start : start + arity], types, strict=True)
        ]
        rows.append("(" + ", ".join(cells) + ")")

    collist = ", ".join(names)
    return f"SELECT * FROM (VALUES {', '.join(rows)}) AS _dt({collist})"


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# The query clock
# ---------------------------------------------------------------------------

#: The placeholder a pinned clock renders as. Reserved: declared parameters are
#: numbered `kqlp0`, `kqlp1`, … so this cannot collide with one.
CLOCK_SLOT = "kqlnow"

#: The wall-clock expression, used when no clock is pinned. DuckDB's `now()` is
#: fixed for the transaction, which is the property Kusto has too — measured,
#: `now() == now()` is true there in both the folder and the row engine — so
#: two references inside one statement already agree without any help.
WALL_CLOCK = "(now() AT TIME ZONE 'UTC')"

@dataclasses.dataclass
class Clock:
    """The instant `now()` resolves to for one translation, and whether it was read.

    Mutable because the value can arrive two ways and the later one wins: a
    ``query_now=`` argument opens the context, and a ``set query_now = ...``
    statement in the query text overrides it once lowering finds one — which is
    Kusto's own model, where a `set` statement *sets the request property*.
    """

    moment: dt.datetime | None = None
    #: True once something rendered the clock. Binding the value regardless would
    #: hand DuckDB a parameter no placeholder mentions, which it rejects.
    used: bool = False


#: The clock in force. Per-statement state (`duckdb_kql._state`) rather than an
#: argument threaded through every renderer, for the same reason the entity
#: groups are in `lower`: `now()` can appear anywhere an expression can,
#: including inside a nested query, and every one of them has to see the same
#: value.
_ACTIVE_CLOCK_STATE: State[Clock | None] = State("translate.clock", lambda: None)


@contextlib.contextmanager
def clock(moment: dt.datetime | None) -> Iterator[Clock]:
    """Pin `now()` to *moment* for the duration, or leave the wall clock alone.

    Opened for **every** translation, even with no *moment*, so a `set` statement
    found during lowering has somewhere to put its value.

    Deliberately **inherited** by nested translations: a `now()` on a join's
    right side or inside a `toscalar` is the same instant as one in the outer
    query, which is the whole point of pinning it.
    """
    active = Clock(moment)
    with _ACTIVE_CLOCK_STATE.bound(active):
        yield active


def pin(moment: dt.datetime) -> None:
    """Point the active clock at *moment* — what ``set query_now`` does.

    A no-op with no clock context open, which cannot happen through `to_sql` but
    keeps a direct caller of the emitter from having to care.
    """
    _ACTIVE_CLOCK = _ACTIVE_CLOCK_STATE.get()
    if _ACTIVE_CLOCK is not None:
        _ACTIVE_CLOCK.moment = moment


def render_clock() -> str:
    """The SQL for "now", pinned or not.

    A pinned clock renders as the **one** bound placeholder, not as a formatted
    literal repeated per reference. Two reasons, and neither is tidiness: a
    binding cannot be mistaken for caller text that needed escaping, and every
    reference is then visibly the same value rather than several literals a
    reader has to compare.
    """
    _ACTIVE_CLOCK = _ACTIVE_CLOCK_STATE.get()
    if _ACTIVE_CLOCK is None or _ACTIVE_CLOCK.moment is None:
        return WALL_CLOCK
    _ACTIVE_CLOCK.used = True
    return f"CAST(${CLOCK_SLOT} AS {TYPE_MAP['datetime']})"


def _render_now(node: ir.FunctionCall) -> str:
    """``now()`` / ``now(offset)`` — the query clock, plus an optional offset.

    **The offset used to be dropped.** The registry declared arities ``(0, 1)``
    against the template ``(now() AT TIME ZONE 'UTC')``, which has no ``{0}``,
    and `str.format` discards an argument a template does not mention — so
    `now(1h)` rendered exactly like `now()` and answered an hour early, silently.
    Measured on the emulator: `now(1h) - now()` is 3600 seconds and `now(-2h)` is
    -7200, so the offset is added.
    """
    if len(node.args) == 0:
        return render_clock()
    if len(node.args) != 1:
        raise KqlUnsupportedError(
            "now", hint="takes no arguments, or one timespan offset"
        )
    return f"({render_clock()} + {render_expr(node.args[0])})"


def _render_ago(node: ir.FunctionCall) -> str:
    """``ago(span)`` — the query clock minus *span*.

    A special form rather than a template because the clock is not a constant
    string once it can be pinned.
    """
    if len(node.args) != 1:
        raise KqlUnsupportedError("ago", hint="takes one timespan")
    return f"({render_clock()} - {render_expr(node.args[0])})"


def _quoted(names: list[str]) -> str:
    """A comma-separated, double-quoted identifier list."""
    return ", ".join(quote_ident(n) for n in names)


def render_operator(op: ir.Operator, prev: str, cols: list[str] | None = None) -> str:
    """Render one operator as a SELECT over *prev*.

    *cols* is the incoming column order where it is known — from the IR for a
    `datatable`/`print`/`range` source, or from the caller's schema for a table.
    `extend` and `mv-expand` need it, both to keep a replaced column in place.
    """
    if isinstance(op, ir.Where):
        scope = sharing.bind_repeats([op.predicate], prev, cols)
        try:
            predicate = render_expr(op.predicate)
        finally:
            sharing.release()
        # `SELECT *` would carry the bound columns into the output, so anything
        # bound is excluded again here — the binding is an implementation of the
        # predicate, not a column the query asked for.
        kept = "*" if not scope.names else f"* EXCLUDE ({_quoted(scope.names)})"
        return f"SELECT {kept} FROM {scope.source} WHERE {predicate}"

    if isinstance(op, ir.Project):
        names = naming.project_names(op.expressions)
        scope = sharing.bind_repeats([e.expr for e in op.expressions], prev, cols)
        try:
            projected = [
                f"{render_expr(e.expr)} AS {quote_ident(name)}"
                for e, name in zip(op.expressions, names, strict=True)
            ]
        finally:
            sharing.release()
        # No EXCLUDE needed: `project` writes its output columns out in full.
        return f"SELECT {', '.join(projected)} FROM {scope.source}"

    if isinstance(op, ir.Extend):
        # `extend` REPLACES a column whose name already exists, **in its original
        # position**, and appends otherwise. A plain `SELECT *, expr AS c` is
        # silently wrong on a collision — DuckDB emits two columns named `c`
        # without complaining. A *generated* name replaces too: `extend abs(x)`
        # is named `x` (naming.py).
        names = naming.extend_names(op.expressions, cols)
        scope = sharing.bind_repeats(
            [e.expr for e in op.expressions],
            prev,
            None if cols is None else cols + names,
        )
        try:
            rendered = {
                n: f"{render_expr(e.expr)} AS {quote_ident(n)}"
                for e, n in zip(op.expressions, names, strict=True)
            }
        finally:
            sharing.release()
        prev = scope.source
        if cols is not None:
            # Column order is user-visible (TRANSLATION.md §1, §5), so when the
            # incoming columns are known the list is written out explicitly: a
            # replaced name keeps its slot, new ones go on the end.
            select = [rendered.get(c, quote_ident(c)) for c in cols]
            select += [rendered[n] for n in names if n not in cols]
            return f"SELECT {', '.join(select)} FROM {prev}"
        # Without a schema we cannot tell a replacement from an addition, and
        # `EXCLUDE`/`REPLACE` each error in the opposite case. `COLUMNS(lambda x:
        # x NOT IN (...))` filters dynamically, so it is correct either way — but
        # it appends, so a *replaced* column moves to the end. That is the one
        # residual divergence, and it is why Layer 1 always passes a schema.
        excluded = ", ".join(quote_string(n) for n in names + scope.names)
        added = ", ".join(rendered[n] for n in names)
        return f"SELECT COLUMNS(lambda x: x NOT IN ({excluded})), {added} FROM {prev}"

    if isinstance(op, ir.Take):
        # Row order is undefined without a terminal sort (R10).
        return f"SELECT * FROM {prev} LIMIT {op.count}"

    if isinstance(op, ir.GetSchema):
        return render_getschema(prev)

    if isinstance(op, ir.Count):
        return f"SELECT count(*) AS {quote_ident(op.name)} FROM {prev}"

    if isinstance(op, ir.Distinct):
        if op.all_columns:
            # Every column guarded at once: `COLUMNS(*)` in a WHERE expands to
            # one condition per column, ANDed, and `alias` names the column.
            # DISTINCT ON, with each column's sign: plain DISTINCT merges -0.0
            # into 0.0 (`functions.zero_sign`).
            return (
                f"SELECT DISTINCT ON (COLUMNS(*), {zero_sign('COLUMNS(*)')}) * FROM {prev} WHERE "
                f"CASE WHEN {sets.is_dynamic_type('COLUMNS(*)')} THEN "
                f"error({quote_string(_DYNAMIC_KEY.format(operator='Distinct'))} "
                f"|| alias(COLUMNS(*))) ELSE true END"
            )
        keys = [
            (group_key(e.expr, name, "Distinct"), name)
            for e, name in zip(
                op.expressions, naming.distinct_names(op.expressions), strict=True
            )
        ]
        targets = ", ".join(f"{sql} AS {quote_ident(name)}" for sql, name in keys)
        # GROUP BY rather than DISTINCT, so each key's sign can be grouped by
        # without being selected: DISTINCT merges -0.0 into 0.0.
        group = ", ".join(part for sql, _ in keys for part in (sql, zero_sign(sql)))
        return f"SELECT {targets} FROM {prev} GROUP BY {group}"

    if isinstance(op, ir.ProjectAway):
        excluded = ", ".join(quote_ident(c) for c in op.columns)
        return f"SELECT * EXCLUDE ({excluded}) FROM {prev}"

    if isinstance(op, ir.ProjectRename):
        # RENAME keeps each column in its original position, which is what KQL
        # does; re-selecting would move renamed columns to the end.
        renames = ", ".join(
            f"{quote_ident(old)} AS {quote_ident(new)}" for old, new in op.renames
        )
        return f"SELECT * RENAME ({renames}) FROM {prev}"

    if isinstance(op, ir.MvExpand):
        return render_mv_expand(op, prev, cols)

    if isinstance(op, ir.Parse):
        return render_parse(op, prev, cols)

    if isinstance(op, ir.Summarize):
        return render_summarize(op, prev, cols)

    if isinstance(op, ir.Sort):
        return f"SELECT * FROM {prev} ORDER BY {render_sort_keys(op.keys)}"

    if isinstance(op, ir.Top):
        # `sort by X | take n` in one CTE. The direction and null placement are
        # `sort`'s, defaults included (R6) — measured, `top 3 by a` is
        # descending and `top 3 by a asc` puts nulls first.
        #
        # The count is clamped at zero because DuckDB *refuses* a negative
        # LIMIT ("LIMIT/OFFSET cannot be negative") where Kusto answers an
        # empty table — measured, `top -1 by a` returns no rows there. An
        # engine error for a query the reference engine accepts is a
        # divergence like any other.
        return (
            f"SELECT * FROM {prev} ORDER BY {render_sort_keys(op.keys)} "
            f"LIMIT {max(op.count, 0)}"
        )

    if isinstance(op, (ir.Join, ir.Lookup, ir.Union)):
        # These need both sides' columns, so they are rendered by to_sql(),
        # which threads the schema. Reaching here means a bug, not a gap.
        name = (
            "union" if isinstance(op, ir.Union)
            else "lookup" if isinstance(op, ir.Lookup)
            else "join"
        )
        raise KqlUnsupportedError(
            name, hint=f"internal: {name} must be rendered by to_sql"
        )

    raise KqlUnsupportedError(f"operator:{type(op).__name__}")


def render_sort_keys(keys: tuple[ir.SortKey, ...]) -> str:
    parts = []
    for key in keys:
        # KQL defaults to DESC — the opposite of SQL (R6) — so always emit the
        # direction explicitly rather than relying on either engine's default.
        direction = "ASC" if key.ascending else "DESC"
        # KQL treats null as the SMALLEST value, so it sorts first ascending and
        # last descending — the opposite of what this emitted until the oracle
        # was asked (R6). `datatable(x:int) [3, int(null), 1] | sort by x asc`
        # returns null, 1, 3 on the emulator; `desc` returns 3, 1, null.
        # DuckDB's own default is NULLS LAST regardless of direction, so this
        # has to be stated either way.
        if key.nulls_first is None:
            nulls = "NULLS FIRST" if key.ascending else "NULLS LAST"
        else:
            nulls = "NULLS FIRST" if key.nulls_first else "NULLS LAST"
        parts.append(f"{render_expr(key.expr)} {direction} {nulls}")
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def to_sql(query: ir.Query, schema: Schema | None = None) -> TranslationResult:
    """Render an IR query as DuckDB SQL (a CTE chain).

    *schema* maps table name to column names. It is only consulted for queries
    containing a ``join``, which needs both sides' columns to reproduce KQL's
    column renaming; everything else translates schema-free.

    The barrier is what makes this the entry point rather than a synonym for
    :func:`_render_query`: a nested query — a tabular `let`, a join's right
    side, the body of a `toscalar` reached from inside an expression — has its
    own FROM, and must not read a column the operator *around* it bound. See
    ``translate/sharing.py``.

    The outermost call also decides the generated CTE names for the whole
    statement, since a nested query sees every CTE around it (:class:`_CteNames`).
    """
    if _NAMES_STATE.get() is not None:
        with sharing.barrier():
            return _render_query(query, schema)
    names = _CteNames(_table_names(query, schema))
    with _NAMES_STATE.bound(names):
        with sharing.barrier():
            result = _render_query(query, schema)
        result.slots = frozenset(names.slots)
        return result


@dataclasses.dataclass
class _CteNames:
    """The generated CTE names of one statement, and the `let`s in scope.

    A tabular `let` used to become a CTE under its **own** name, leaving DuckDB
    to decide what a table reference meant — and DuckDB matches quoted
    identifiers case-insensitively where KQL identifiers are case-sensitive
    (R7). So a binding captured a table whose name differs only in case,
    silently. Measured on the emulator::

        let fpt = datatable(Value:long)[100]; FpT | summarize s = sum(Value)
            Kusto 7 (the table)          here 100 (the let)

    The generated stage names had the same flaw from the other side: a user's
    table called `_s0`, read from a nested query, resolved to the stage CTE.

    So the translator makes the choice, in KQL's terms, and DuckDB is never
    asked. Each binding gets a reserved name no referenced table can match
    under DuckDB's folding, a bare `TableRef` reaches it only by **exact** KQL
    name, and only where it is in scope: a binding's own body sees the bindings
    declared before it and not itself, which is Kusto's sequential `let` and
    the reason `let T = T | where …` still reads the table.

    The counter is statement-wide, not per query: a nested query's binding must
    not reuse an outer one's CTE name, or DuckDB would let it shadow a
    reference that KQL resolves to the outer binding.
    """

    #: Case-folded names the statement reads as tables — every bare
    #: `TableRef`, and every table the schema knows (a wildcard may match one).
    taken: frozenset[str]
    #: KQL `let` name -> CTE name, innermost scope last.
    scopes: list[dict[str, str]] = dataclasses.field(default_factory=list)
    #: KQL `let` name -> the table it aliases, or None — its `withsource` label
    #: (`_table_label`). Kept beside `scopes`, one dict per scope.
    labels: list[dict[str, str | None]] = dataclasses.field(default_factory=list)
    counter: int = 0
    #: The parameter placeholders rendered so far (`TranslationResult.slots`).
    slots: set[str] = dataclasses.field(default_factory=set)
    #: Each scope's WITH list as it is built — its `let` CTEs in order, and the
    #: `toscalar` bodies hoisted into it between them — one per scope.
    withs: list[list[str]] = dataclasses.field(default_factory=list)
    #: Per scope: a hoisted `toscalar` body's SQL -> its CTE, so that the same
    #: body is evaluated once wherever it is read.
    hoisted: list[dict[str, str]] = dataclasses.field(default_factory=list)
    #: The CTEs of `let`s evaluated afresh at every read: a body calling a
    #: volatile function, or reading such a `let`, and not `materialize`d.
    volatile: set[str] = dataclasses.field(default_factory=set)
    #: Per scope: the schema its pipeline renders with, `let`s included — what
    #: a nested query read from an expression (`toscalar`, `in (T | …)`) needs
    #: for a `join` or `lookup` of its own.
    schemas: list[Schema | None] = dataclasses.field(default_factory=list)

    def binding_name(self, name: str) -> str:
        """A fresh CTE name for the binding *name*, free of every taken name."""
        index = self.counter
        self.counter += 1
        prefix = "_l"
        while f"{prefix}{index}_{name}".casefold() in self.taken:
            prefix = "_" + prefix
        return f"{prefix}{index}_{name}"


#: The statement being rendered, or None between statements. Per-statement state
#: like the clock and the sharing scopes, set and cleared by :func:`to_sql`.
_NAMES_STATE: State[_CteNames | None] = State("translate.names", lambda: None)


def render_toscalar(node: ir.ToScalar) -> str:
    """``toscalar(T)``: one row, computed once, read as a scalar subquery.

    The body becomes a `MATERIALIZED` CTE rather than an inline subquery, for
    two reasons, and either alone would be enough:

    * **Once.** Kusto evaluates it once — measured, `let x = toscalar(R |
      take 1); print x == x` is true — and a `let` is inlined at every use, so
      inline it would be one evaluation per use, free to disagree.
    * **No row around it.** A name the body cannot resolve is SEM0100 in
      Kusto. Inline, DuckDB resolves it against the *outer* query instead —
      `T | extend m = toscalar(U | where a == b)` with `b` a column of `T`
      would correlate silently and answer per row. A CTE body has no outer row
      to bind to, so it fails to bind, as Kusto fails to compile.

    The CTE goes into the outermost scope that binds every table the body
    reads, so one body read from a `let`'s body and from the query is still
    one evaluation. The same body text in that scope is the same CTE: KQL
    evaluating two copies separately could only agree or not, and agreeing is
    one of its answers.
    """
    _NAMES = _NAMES_STATE.get()
    assert _NAMES is not None
    target = _toscalar_scope(node.query)
    body = str(to_sql(node.query, _nested_schema()))
    # Two copies of a *volatile* body do not agree: measured, `toscalar(print
    # new_guid()) == toscalar(print new_guid())` is false. One copy read twice
    # through a `let` does — `let x = toscalar(print new_guid()); print x == x`
    # is true — and a `let` puts the same node at every read, so such a body
    # is keyed by the node rather than by its text.
    key = f"{body}\0{id(node)}" if _is_volatile_query(node.query) else body
    cte = _NAMES.hoisted[target].get(key)
    if cte is None:
        cte = _NAMES.binding_name("scalar")
        _NAMES.hoisted[target][key] = cte
        _NAMES.withs[target].append(
            f"{quote_ident(cte)} AS MATERIALIZED ({_first_value(body)})"
        )
    return f'(SELECT "v" FROM {quote_ident(cte)})'


def _is_volatile_query(query: ir.Query) -> bool:
    """Whether *query* may answer differently each time it is evaluated.

    It calls a volatile function (`sharing.VOLATILE`), or reads a `let` that is
    evaluated afresh at every read. A `materialize`d one is evaluated once, so
    reading it is as stable as reading a table — measured, a `let` over a
    materialized `new_guid()` body, read twice, is the same three GUIDs.
    """
    names = _NAMES_STATE.get()
    afresh = names.volatile if names is not None else set()
    for node in sharing.descend(query):
        if isinstance(node, ir.FunctionCall) and node.name.lower() in sharing.VOLATILE:
            return True
        if (
            isinstance(node, ir.TableRef)
            and node.database is None
            and node.cluster is None
            and _let_cte(node.name) in afresh
        ):
            return True
    return False


def _reads_toscalar(node: object) -> bool:
    """Whether *node* holds a `toscalar` outside any nested query."""
    stack: list[object] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ir.ToScalar):
            return True
        if isinstance(current, ir.Query):
            continue
        if isinstance(current, (list, tuple)):
            stack.extend(current)
        elif dataclasses.is_dataclass(current) and not isinstance(current, type):
            stack.extend(getattr(current, f.name) for f in dataclasses.fields(current))
    return False


def _nested_schema() -> Schema | None:
    """The schema a query nested in an expression of this scope renders with."""
    _NAMES = _NAMES_STATE.get()
    return _NAMES.schemas[-1] if _NAMES is not None and _NAMES.schemas else None


def _first_value(body: str) -> str:
    """The first column of *body*'s first row, as a one-row relation.

    Measured: more rows than one are fine, and the first is taken in the
    body's order (`sort`, `top`); `LIMIT 1` over the ordered subquery keeps it.
    An empty body is a null of the column's type — but KQL has no null string,
    and there it is `""` (`isnull` false, `strlen` 0). The `LEFT JOIN` tells an
    empty body from a null first value, and only the empty one is changed: a
    null already in DuckDB data stays null, as it does everywhere else (R4).
    The `''` literal takes the column's type, so the other types are untouched.
    """
    return (
        "SELECT CASE WHEN typeof(_f._c1) = 'VARCHAR' AND _f._p IS NULL THEN '' "
        'ELSE _f._c1 END AS "v" FROM (SELECT 1) AS _one LEFT JOIN '
        f"(SELECT _c1, true AS _p FROM ({body}) AS _q(_c1) LIMIT 1) AS _f ON true"
    )


def _toscalar_scope(query: ir.Query) -> int:
    """The scope a `toscalar` body is hoisted into: the innermost one binding
    a table it reads, or the statement's when it reads none.

    A name bound in two scopes on the stack is refused. A scalar `let` is
    inlined where it is used, so its `toscalar` body is rendered there, and
    a nested scope binding the same name would capture it — KQL scoping is
    lexical, and the body means the binding where it was written.
    """
    _NAMES = _NAMES_STATE.get()
    assert _NAMES is not None
    found = 0
    for name in _free_table_names(query):
        depths = [i for i, scope in enumerate(_NAMES.scopes) if name in scope]
        if len(depths) > 1:
            raise KqlUnsupportedError(
                f"toscalar:{name}",
                hint=f"`{name}` is bound by a let here and by another around it, "
                "and which one this toscalar() reads depends on where it was "
                "written; rename one of them",
            )
        if depths:
            found = max(found, depths[0])
    return found


def _free_table_names(query: ir.Query) -> set[str]:
    """Bare table names *query* reads that none of its own `let`s binds."""
    names: set[str] = set()
    bound: set[str] = set()
    stack: list[object] = [query]
    while stack:
        current = stack.pop()
        if isinstance(current, (list, tuple)):
            stack.extend(current)
            continue
        if not dataclasses.is_dataclass(current) or isinstance(current, type):
            continue
        if isinstance(current, ir.Query):
            bound.update(name for name, _ in current.lets)
        if isinstance(current, ir.TableRef) and current.database is None:
            names.add(current.name)
        stack.extend(getattr(current, f.name) for f in dataclasses.fields(current))
    return names - bound


def _let_cte(name: str) -> str | None:
    """The CTE of the innermost tabular `let` named exactly *name*, if one is in scope."""
    _NAMES = _NAMES_STATE.get()
    if _NAMES is None:
        return None
    for scope in reversed(_NAMES.scopes):
        if name in scope:
            return scope[name]
    return None


def _let_label(name: str) -> tuple[bool, str | None]:
    """``(bound, label)`` for *name*: whether a `let` in scope binds it, and
    the table it aliases if it is only an alias."""
    _NAMES = _NAMES_STATE.get()
    if _NAMES is None:
        return False, None
    for labels in reversed(_NAMES.labels):
        if name in labels:
            return True, labels[name]
    return False, None


def _alias_label(bound: ir.Query) -> str | None:
    """The table *bound* is a bare alias of, followed through other aliases.

    Measured: `let A = FpT; union withsource=Src A, FpU` labels the first branch
    `FpT`, and so does `let B = A` over it and a stored function `{ FpT }` or
    `{ let t = FpT; t }` — while one operator anywhere (`FpT | where …`) makes
    it `union_argN`.
    """
    if bound.operators or not isinstance(bound.source, ir.TableRef):
        return None
    source = bound.source
    if source.database is None and source.cluster is None:
        for name, inner in reversed(bound.lets):
            if name == source.name:
                return _alias_label(inner) if isinstance(inner, ir.Query) else None
        found, label = _let_label(source.name)
        if found:
            return label
    return source.name


def _table_names(query: ir.Query, schema: Schema | None) -> frozenset[str]:
    """Every bare name *query* could read as a table, case-folded.

    Walked by dataclass field, as `_referenced_columns` is, so a `TableRef`
    nested in an expression — `x in (T | project c)` — is not missed.
    """
    found = {key.casefold() for key in schema or {} if "." not in key}
    stack: list[object] = [query]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if isinstance(current, (list, tuple)):
            stack.extend(current)
            continue
        if not dataclasses.is_dataclass(current) or isinstance(current, type):
            continue
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ir.TableRef) and current.database is None:
            found.add(current.name.casefold())
        stack.extend(getattr(current, f.name) for f in dataclasses.fields(current))
    return frozenset(found)


def _render_query(query: ir.Query, schema: Schema | None = None) -> TranslationResult:
    """:func:`to_sql`'s body, once the enclosing binding scopes are hidden."""
    _NAMES = _NAMES_STATE.get()
    assert _NAMES is not None
    scope: dict[str, str] = {}
    _NAMES.scopes.append(scope)
    _NAMES.labels.append({})
    _NAMES.withs.append([])
    _NAMES.hoisted.append({})
    _NAMES.schemas.append(schema)
    try:
        return _render_scoped(query, schema, scope)
    finally:
        _NAMES.scopes.pop()
        _NAMES.labels.pop()
        _NAMES.withs.pop()
        _NAMES.hoisted.pop()
        _NAMES.schemas.pop()


def _render_scoped(
    query: ir.Query, schema: Schema | None, scope: dict[str, str]
) -> TranslationResult:
    """Render *query* with its own tabular `let`s entering *scope* in order."""
    _NAMES = _NAMES_STATE.get()
    from ..schema import (
        let_ref_names,
        output_columns,
        resolve_let_refs,
        resolve_source_let_refs,
    )

    assert _NAMES is not None
    # Each binding is rendered, and its columns learned, seeing only the ones
    # declared before it — sequential, as Kusto's `let` is. The body then sees
    # them all.
    # Shared with `render_toscalar`, which hoists bodies into it as they render.
    let_ctes = _NAMES.withs[-1]
    schema = dict(schema) if schema is not None else None
    for name, bound in query.lets:
        if not isinstance(bound, ir.Query):
            continue
        cte = _NAMES.binding_name(name)
        # A volatile body is the one place caching shows: Kusto evaluates a
        # `let` at every read, and `materialize()` once — measured, `T | union
        # T` over three rows of `new_guid()` is six GUIDs, and three
        # materialized. DuckDB caches a CTE read twice, so each is spelled out;
        # every other body keeps the SQL it had.
        how = ""
        if _is_volatile_query(bound):
            how = "MATERIALIZED " if bound.materialized else "NOT MATERIALIZED "
            if not bound.materialized:
                _NAMES.volatile.add(cte)
        let_ctes.append(f"{quote_ident(cte)} AS {how}({to_sql(bound, schema)})")
        _NAMES.labels[-1][name] = _alias_label(bound)
        scope[name] = cte
        schema = _schema_with_let(schema, name, bound)
    _NAMES.schemas[-1] = schema
    query = _promote_fuzzy_source(query, schema)
    # A source has no input columns, so its let-bound names are their values.
    query = ir.Query(
        resolve_source_let_refs(query.source),
        query.operators,
        query.lets,
        query.parameters,
    )

    stage = _stage_prefix(_NAMES.taken)
    stages = [render_source(query.source, schema)]
    # Resolved up front rather than on first join: `extend` needs it too, to
    # keep a replaced column in its original position. A `datatable`/`print`/
    # `range` source carries its columns in the IR, so this succeeds with no
    # schema at all; a bare table without one leaves it None and only `join`
    # then has to fail.
    cols = _known_source_cols(query.source, schema)

    for index, op in enumerate(query.operators):
        prev = f"{stage}{len(stages) - 1}"
        # First, so every check and renderer below sees columns and values only.
        if cols is None and let_ref_names(op):
            # The input's columns are unknown, so the choice R23 makes cannot
            # be made here. Assume the value, and make DuckDB prove it: a guard
            # stage fails the query if the input turns out to have the column.
            stages.append(_shadow_guard(prev, let_ref_names(op)))
            prev = f"{stage}{len(stages) - 1}"
            op = resolve_let_refs(op, [])
        else:
            op = resolve_let_refs(op, cols)
        if cols is not None:
            _refuse_forward_reference(op, cols)
        if cols is None and _mv_expand_needs_columns(op):
            # Raises KqlSchemaError naming the table, exactly as `join` does —
            # see :func:`_mv_expand_needs_columns` for why this one cannot
            # degrade quietly the way the rest of the pipeline does.
            cols = _source_cols(query, schema)
        if isinstance(op, ir.Union):
            from ..schema import union_output_columns

            if cols is None:
                cols = _source_cols(query, schema)
            stages.append(render_union(op, prev, cols, query, schema, index == 0))
            cols = union_output_columns(op, cols, schema)
        elif isinstance(op, (ir.Join, ir.Lookup)):
            # Only these force us to resolve columns, so only these can fail for
            # lack of a schema.
            if cols is None:
                cols = _source_cols(query, schema)
            right_cols = output_columns(op.right, schema)
            right_sql = str(to_sql(op.right, schema))
            if isinstance(op, ir.Lookup):
                from ..schema import lookup_output_columns

                stages.append(render_lookup(op, prev, cols, right_sql, right_cols))
                cols = lookup_output_columns(
                    cols, right_cols, [k.right for k in op.keys]
                )
            else:
                from ..schema import join_output_columns

                stages.append(render_join(op, prev, cols, right_sql, right_cols))
                cols = join_output_columns(cols, right_cols, op.kind)
        else:
            stages.append(render_operator(op, prev, cols))
            if cols is not None:
                from ..schema import _operator_columns

                cols = _operator_columns(op, cols, schema)

    if len(stages) == 1 and not let_ctes:
        return TranslationResult(stages[0])

    ctes = let_ctes + [f"{stage}{i} AS ({sql})" for i, sql in enumerate(stages)]
    body = f"SELECT * FROM {stage}{len(stages) - 1}"
    return TranslationResult("WITH " + ",\n     ".join(ctes) + f"\n{body}")


def _shadow_guard(prev: str, names: list[str]) -> str:
    """A pass-through stage that fails if *prev* has a column in *names*.

    For a let-bound name read where the input's columns are unknown — `to_sql`
    with no schema, which is how `duckdb-kql translate` writes SQL files. KQL
    reads a column of that name in preference to the binding (R23); the stage
    after this one assumes there is none, and this is what makes that an
    assumption DuckDB checks rather than one it silently gets wrong.

    Decided by the input's **shape**, via ``DESCRIBE`` — so an empty input with
    the column fails too — and by exact name, since `value` does not shadow
    `Value` in KQL. Measured on DuckDB: the predicate folds to a constant, so a
    query with no such column pays nothing per row. Refusing at translation
    instead was the first version, and it refused every parameterized query the
    CLI translates, for a clash almost none of them have.
    """
    listed = ", ".join(quote_string(n) for n in names)
    which = ", ".join(f"`{n}`" for n in names)
    one = len(names) == 1
    message = (
        f"duckdb-kql: {which} {'is' if one else 'are'} bound by a let or query "
        f"parameter, and this pipeline's input also has a column of "
        f"{'that name' if one else 'one of those names'}, which KQL reads instead "
        "(R23). The SQL was translated without the input's columns; translate "
        "with schema= to read the column."
    )
    return (
        f"SELECT * FROM {prev} WHERE CASE WHEN EXISTS (SELECT 1 FROM "
        f"(DESCRIBE SELECT * FROM {prev}) WHERE column_name IN ({listed})) "
        f"THEN error({quote_string(message)}) ELSE TRUE END"
    )


def _referenced_columns(node: object) -> set[str]:
    """Every column name *node* reads, however deeply nested.

    Walks by dataclass field rather than by an isinstance ladder, so a new
    `ir.Expr` shape is covered the day it is added instead of the day someone
    notices it was missed. That matters here: a name this misses is a refusal
    that silently does not happen.
    """
    found: set[str] = set()
    # Iterative, and with `seen`, because the IR is a **DAG**: a scalar `let`
    # read twice is one node reached twice, so a recursive walk visits it once
    # per path and a chain of ten such bindings costs 2^10 visits. That is not
    # hypothetical — it was 15.7 million calls on a twenty-step chain, and it
    # was the whole cost of translating one, dwarfing the emitting.
    stack: list[object] = [node]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if isinstance(current, ir.ColumnRef):
            found.add(current.name)
            continue
        if isinstance(current, ir.Query):
            # A subquery (`x in (T | project c)`) has its own column scope.
            continue
        if isinstance(current, (list, tuple)):
            stack.extend(current)
            continue
        if not dataclasses.is_dataclass(current) or isinstance(current, type):
            continue
        if id(current) in seen:
            continue
        seen.add(id(current))
        stack.extend(getattr(current, f.name) for f in dataclasses.fields(current))
    return found


def _refuse_forward_reference(op: ir.Operator, cols: list[str]) -> None:
    """An assignment sees the operator's **input** columns, and nothing else.

    Kusto evaluates a clause's assignments against the operator's input, not
    left-to-right against each other, so a name bound by the same clause is not
    in scope for it — SEM0100, *"Failed to resolve scalar expression named
    'a'"*::

        datatable(x:long)[10] | extend a = x + 1, b = a + 1     refused
        datatable(x:long)[10] | extend a = x + 1 | extend b = a + 1    fine

    We answered 12 for the first, which is a query that runs here and fails in
    production. **Only the forward reference is wrong.** Where the name is also
    an input column the reference resolves to the input, both engines agree, and
    that must keep working — `extend x = x + 1, b = x + 1` gives `b = 11`, from
    the *pre*-extend `x`. A "fix" that made assignments sequential would break
    that agreement, which is why the check is `introduced - input` rather than
    `introduced`.

    Order-insensitive on purpose: measured, `summarize s = sum(a) by a = x` is
    refused too, and there `a` is introduced *after* the reference in the query
    text. One clause, one scope.

    Needs the input column list to tell the two cases apart, so it is skipped
    when there is no schema — the same limitation R7's collision check has.
    """
    named = _clause_named_exprs(op)
    if named is None:
        return
    # Only an explicit `name = expr` **binds**. An unnamed entry either copies a
    # column through (`project ['my col'], id`) or takes an auto-generated name
    # (R12's `Column1`), and neither is something the clause could then shadow.
    # Counting them turned `project c` over a table whose schema does not list
    # `c` into a forward reference — an unknown column reported as the wrong
    # error, and the support-matrix probe caught it.
    introduced = {e.name for e in named if e.name} - set(cols)
    if not introduced:
        return
    for expr in named:
        clash = sorted(_referenced_columns(expr.expr) & introduced)
        if clash:
            raise KqlUnsupportedError(
                f"{_operator_keyword(op)}:{clash[0]}",
                hint=f"{clash[0]!r} is assigned by this same clause and is not "
                "an input column, so Kusto cannot resolve it here (SEM0100); "
                "split the clause in two, or read the input column instead",
            )


def _clause_named_exprs(op: ir.Operator) -> tuple[ir.NamedExpr, ...] | None:
    """The named expressions that share one scope, or None if this operator has none."""
    if isinstance(op, (ir.Project, ir.Extend, ir.Distinct)):
        return op.expressions
    if isinstance(op, ir.Summarize):
        # Keys and aggregates are one scope: an aggregate may not read a key's
        # name either, measured.
        return op.by + op.aggregates
    return None


def _operator_keyword(op: ir.Operator) -> str:
    from ..schema import _operator_name

    return _operator_name(op)


#: A generated stage name: the prefix plus the stage's index.
_STAGE_NAME = re.compile(r"_+s\d+\Z")


def _stage_prefix(taken: frozenset[str]) -> str:
    """A prefix for the generated per-stage CTEs that no table can collide with.

    A stage CTE shares the ``WITH`` — and every nested query's view of it — with
    each table the statement reads, so a table called `_s0` read from a nested
    query resolved to the stage instead. (A tabular `let` used to collide the
    same way, as `Duplicate CTE name`; bindings now have reserved names of their
    own, see :class:`_CteNames`.) Underscore-prefixed names are unusual but not
    reserved, and a KQL query has no way to know what this translator calls its
    internals.

    *taken* is case-folded, because DuckDB's name resolution is. Lengthening the
    prefix rather than refusing keeps the query working, and keeps the *usual*
    answer `_s` — so the emitted SQL is unchanged for every query that does not
    do this. Repeats until it finds a free prefix, which terminates because each
    round is longer than the last and the name set is finite.
    """
    prefix = "_s"
    while any(
        name.startswith(prefix) and _STAGE_NAME.fullmatch(name) for name in taken
    ):
        prefix = "_" + prefix
    return prefix


def _promote_fuzzy_source(query: ir.Query, schema: Schema | None) -> ir.Query:
    """Let ``isfuzzy=true`` drop the **first** branch as well as the others.

    A union's first branch is the query's own source, not one of
    `ir.Union.branches`, so `surviving_branches` could never drop it:
    `union isfuzzy=true UT1, NoSuchTable` worked and
    `union isfuzzy=true NoSuchTable, UT1` raised, which is a difference Kusto
    does not make. Reaching a missing first branch also made
    `macro-expand isfuzzy=true` fail whenever the *first* entity was the one
    lacking the table.

    Resolved here rather than at lowering because it needs the schema — whether
    a table exists is not knowable from the query text.
    """
    from ..errors import KqlSchemaError
    from ..schema import output_columns, surviving_branches

    if schema is None:
        return query
    index = next(
        (
            i
            for i, candidate in enumerate(query.operators)
            if isinstance(candidate, ir.Union) and candidate.isfuzzy
        ),
        None,
    )
    if index is None:
        return query
    op = query.operators[index]
    assert isinstance(op, ir.Union)

    head = ir.Query(query.source, list(query.operators[:index]), list(query.lets))
    try:
        output_columns(head, schema)
    except KqlSchemaError:
        pass
    else:
        return query        # the first branch is fine; nothing to promote

    survivors = list(surviving_branches(op, schema))
    if not survivors:
        # Every branch is missing. Kusto has nothing to return either, and the
        # original error names the table, which is more use than an empty table.
        return query

    promoted, *rest = survivors
    out = ir.Query(
        promoted.source,
        list(promoted.operators),
        list(query.lets) + list(promoted.lets),
        list(query.parameters),
    )
    out.operators.append(dataclasses.replace(op, branches=tuple(rest)))
    out.operators.extend(query.operators[index + 1:])
    return out


def _schema_with_let(
    schema: Schema | None, name: str, bound: ir.Query
) -> Schema | None:
    """Extend *schema* with the columns the tabular ``let`` *name* produces.

    Without this a join whose side is a `let`-bound table cannot resolve its
    columns, even though they are fully determined by the binding. A binding
    whose columns cannot be known here leaves the schema as it was; a join
    that needs them reports it.
    """
    from ..schema import output_columns

    try:
        columns = output_columns(bound, schema)
    except Exception:  # noqa: BLE001 - resolve lazily; join reports it
        return schema
    extended = dict(schema or {})
    extended[name] = columns
    return extended


def _known_source_cols(source: ir.Source, schema: Schema | None) -> list[str] | None:
    """The source's columns, or None when they cannot be known here.

    Not knowing the columns is only fatal for `join`, `lookup` and an aliased
    `mv-expand`, which ask separately and report it properly. Knowing them and
    finding an R7 case collision *is* fatal, and `source_columns_or_none` keeps
    the two apart — see its docstring.
    """
    from ..schema import source_columns_or_none

    return source_columns_or_none(source, schema)


def _mv_expand_needs_columns(op: ir.Operator) -> bool:
    """Whether this `mv-expand` cannot be rendered without the input columns.

    Most of the pipeline degrades gracefully without a schema: `extend` and a
    plain `mv-expand` put a replaced column at the end instead of in place,
    which is a visible ordering difference and nothing worse. **An alias or a
    `with_itemindex=` name does not degrade — it corrupts**, because whether the
    name collides with an existing column is exactly what cannot be known here:

        T3(id, b, a)  |  mv-expand b = a  |  project b

    R18 says the expansion *replaces* `b`. Without the column list the star
    keeps the old `b` and appends a second one, so DuckDB has two, `project b`
    binds to the stale one, and the query answers ``'orig'`` twice where a
    cluster answers 10 and 20 — right row count, no error, wrong values. The
    same gap renames a colliding `with_itemindex` to DuckDB's `b_1` instead of
    Kusto's measured `b1`.

    So these two forms join `join`/`lookup` in forcing column resolution, and
    fail with `KqlSchemaError` when there is no schema to resolve against.
    Refusing is the point: principle 5, and the alternative here is a wrong
    answer rather than a loud one. `duckdb_kql.kql()` derives the schema from
    the connection, so this only reaches a caller using `to_sql()` on a bare
    table without passing one.
    """
    return isinstance(op, ir.MvExpand) and bool(
        op.item_index or any(t.name for t in op.targets)
    )


def _source_cols(query: ir.Query, schema: Schema | None) -> list[str]:
    """Columns produced by the query up to (not including) its first join."""
    from ..schema import _operator_columns, _source_columns

    cols = _source_columns(query.source, schema)
    for op in query.operators:
        if isinstance(op, (ir.Join, ir.Lookup, ir.Union)):
            break
        cols = _operator_columns(op, cols, schema)
    return cols


# ---------------------------------------------------------------------------
# summarize (R12)
# ---------------------------------------------------------------------------


def summarize_names(
    op: ir.Summarize, cols: list[str] | None
) -> tuple[list[str], list[list[str]]]:
    """`summarize`'s output names: one per key, and one or more per aggregate.

    One namespace, keys first — measured, `summarize sum(x) by sum_x = i` is
    `sum_x, sum_x1` with the *key* keeping the name — and the same rule as
    every other operator (:class:`naming.Namer`). An aggregate wrapped in a
    scalar takes its name through the same allow-list a key does:
    `round(sum(y), 2)` is `sum_y` and `strlen(tostring(count()))`
    `strlen_count_`, but `pow(min(x), 2)` is `Column1`. A `ColumnN` steps past
    an input column of that name, as in `extend`.

    `arg_max`/`arg_min` are the one aggregate producing several columns, and
    their names come from :func:`arg_max_names`, renamed past any taken.
    """
    namer = naming.Namer(
        naming.declared([*op.by, *(a for a in op.aggregates if a.name)], "summarize"),
        skip=cols or (),
    )
    keys = [namer.name(key) for key in op.by]
    aggregates: list[list[str]] = []
    for agg in op.aggregates:
        several = arg_max_names(agg, keys, cols)
        if several is not None:
            aggregates.append([namer.take(name) for name in several])
        else:
            aggregates.append([namer.name(agg)])
    return keys, aggregates


def _render_aggregate_call(expr: ir.FunctionCall) -> str:
    """One aggregate call, `sum(x)` -> `sum("x")`.

    The nesting check lives here because this is the only place an aggregate is
    rendered — putting it in the caller left the plain `summarize sum(sum(x))`
    path uncovered, and the refusal came back from DuckDB at execution instead.
    """
    spec = lookup_aggregate(expr.name)
    if spec is None:  # pragma: no cover - callers check first
        raise KqlUnsupportedError(f"aggregate:{expr.name}")
    nested = next(filter(None, (_nested_aggregate(a) for a in expr.args)), None)
    if nested is not None:
        raise KqlUnsupportedError(
            f"aggregate:{nested}",
            hint=f"{expr.name}() cannot contain another aggregate; Kusto "
            "refuses this too",
        )
    if spec.name in sets.COLLECTING:
        return sets.render_collect(expr)
    args = [render_expr(a) for a in expr.args]
    try:
        return spec.render(args)
    except ValueError as e:
        raise KqlUnsupportedError(f"aggregate:{expr.name}", hint=str(e)) from None


def _nested_aggregate(expr: ir.Expr) -> str | None:
    """The name of an aggregate anywhere inside *expr*, if there is one."""
    if isinstance(expr, ir.FunctionCall):
        if lookup_aggregate(expr.name) is not None:
            return expr.name
        return next(filter(None, (_nested_aggregate(a) for a in expr.args)), None)
    if isinstance(expr, ir.BinaryOp):
        return _nested_aggregate(expr.left) or _nested_aggregate(expr.right)
    if isinstance(expr, ir.UnaryOp):
        return _nested_aggregate(expr.operand)
    if isinstance(expr, ir.Between):
        return next(
            filter(
                None,
                (_nested_aggregate(e) for e in (expr.value, expr.low, expr.high)),
            ),
            None,
        )
    return None


def _lift_aggregates(expr: ir.Expr, *, depth: int = 0) -> tuple[ir.Expr, int]:
    """Replace every aggregate call in *expr* with its SQL. Returns the count.

    Also enforces the two rules Kusto enforces, both measured on the emulator:

    * **An aggregate may not contain another.** `sum(sum(x))` is refused there
      and here; SQL would reject it too, but with a message about nesting rather
      than about KQL.
    * **A column may not appear outside an aggregate.** `sum(x) + x` and
      `strcat(g, tostring(count()))` are refused by Kusto *even when `g` is a
      grouping key* — and that second one is why this check is not left to
      DuckDB, which would happily accept a grouped column and return a result
      the real engine never would.
    """
    if isinstance(expr, ir.FunctionCall) and lookup_aggregate(expr.name) is not None:
        if depth > 0:
            raise KqlUnsupportedError(
                f"aggregate:{expr.name}",
                hint="an aggregate cannot contain another aggregate; Kusto "
                "refuses this too",
            )
        # Not recursed into: inside an aggregate a column is exactly where it
        # belongs, so the rule below does not apply. Nesting is checked by
        # _render_aggregate_call.
        return ir.RenderedAggregate(f"({_render_aggregate_call(expr)})"), 1

    if isinstance(expr, ir.ColumnRef):
        raise KqlUnsupportedError(
            f"summarize: column {expr.name!r} outside an aggregate",
            hint="every column in a summarize expression must be inside an "
            "aggregate function. Kusto refuses this even for a `by` key, so "
            "translating it would accept a query the real engine rejects",
        )

    if isinstance(expr, ir.FunctionCall):
        lifted, total = [], 0
        for arg in expr.args:
            new, found = _lift_aggregates(arg, depth=depth)
            lifted.append(new)
            total += found
        return dataclasses.replace(expr, args=tuple(lifted)), total

    if isinstance(expr, ir.BinaryOp):
        left, a = _lift_aggregates(expr.left, depth=depth)
        right, b = _lift_aggregates(expr.right, depth=depth)
        return dataclasses.replace(expr, left=left, right=right), a + b

    if isinstance(expr, ir.UnaryOp):
        operand, found = _lift_aggregates(expr.operand, depth=depth)
        return dataclasses.replace(expr, operand=operand), found

    if isinstance(expr, ir.Between):
        value, a = _lift_aggregates(expr.value, depth=depth)
        low, b = _lift_aggregates(expr.low, depth=depth)
        high, c = _lift_aggregates(expr.high, depth=depth)
        return dataclasses.replace(expr, value=value, low=low, high=high), a + b + c

    return expr, 0


def render_aggregate(named: ir.NamedExpr) -> str:
    """One `summarize` output expression.

    Usually a bare aggregate call, but KQL allows any scalar expression over
    aggregates — `round(sum(Total), 2)`, `sum(x) / count()`,
    `strcat('n=', tostring(count()))` — and so does SQL, which is what makes
    this a matter of rendering the pieces in place rather than a new feature.
    """
    expr = named.expr

    if isinstance(expr, ir.FunctionCall) and lookup_aggregate(expr.name) is not None:
        return _render_aggregate_call(expr)

    if isinstance(expr, ir.FunctionCall) and lookup(expr.name) is None:
        # Neither a known aggregate nor a known scalar function. In summarize
        # position the overwhelmingly likely reading is an aggregate we have not
        # implemented, and saying so beats a message about its arguments.
        raise KqlUnsupportedError(
            f"aggregate:{expr.name}",
            hint="no DuckDB mapping in this wave; see translate/functions.py",
        )

    if not isinstance(expr, (ir.FunctionCall, ir.BinaryOp, ir.UnaryOp)):
        # `summarize x` is not valid KQL; refuse rather than emit a bare column
        # that DuckDB would reject with a confusing group-by error.
        raise KqlUnsupportedError(
            "summarize", hint="each aggregate must be an aggregate function call"
        )

    lifted, found = _lift_aggregates(expr)
    if not found:
        raise KqlUnsupportedError(
            "summarize", hint="each expression must contain an aggregate function"
        )
    return render_expr(lifted)


#: `arg_max` maximises, `arg_min` minimises; everything else about them is the
#: same, so one renderer takes both.
_ARG_EXTREMES = {"arg_max": "max", "arg_min": "min"}


def arg_max_targets(
    agg: ir.NamedExpr, key_names: list[str], cols: list[str] | None
) -> tuple[str, ir.ColumnRef, list[ir.ColumnRef]] | None:
    """``arg_max``/``arg_min`` broken into `(extreme, maximised, returned)`.

    None when *agg* is not one of these, so every other aggregate takes the
    ordinary single-column path.

    Shared by the emitter and by :func:`duckdb_kql.schema.output_columns`,
    because these are the only aggregates producing **several** output columns
    from one call and the two have to agree on which. They did not: the column
    walker counted one column per aggregate, so `summarize arg_max(stamp, *) by
    key | project value` was refused for a `value` the summarize really does
    produce.

    `*` is every input column except the maximised one and the grouping keys —
    measured; those are already columns of the output and Kusto does not repeat
    them. Listing one explicitly *does* repeat it under a suffixed name, which
    is `disambiguate`'s job and not this one.
    """
    if not isinstance(agg.expr, ir.FunctionCall):
        return None
    extreme = _ARG_EXTREMES.get(agg.expr.name.lower())
    if extreme is None:
        return None

    args = agg.expr.args
    if len(args) < 2:
        raise KqlUnsupportedError(
            f"aggregate:{agg.expr.name}",
            hint="expects the expression to maximise and at least one to return",
        )
    maximised, returned = args[0], args[1:]
    if not isinstance(maximised, ir.ColumnRef):
        raise KqlUnsupportedError(
            f"aggregate:{agg.expr.name}",
            hint="the expression to maximise must be a column; Kusto names the "
            "output of a computed one `max_`, which this does not reproduce",
        )

    picked: list[ir.ColumnRef] = []
    for expr in returned:
        if isinstance(expr, ir.Wildcard):
            if cols is None:
                raise KqlUnsupportedError(
                    f"aggregate:{agg.expr.name}",
                    hint="`*` needs the input columns; pass schema= or use "
                    "duckdb_kql.kql(con, ...), or list the columns explicitly",
                )
            already = {maximised.name, *key_names}
            picked.extend(ir.ColumnRef(c) for c in cols if c not in already)
            continue
        if not isinstance(expr, ir.ColumnRef):
            raise KqlUnsupportedError(
                f"aggregate:{agg.expr.name}",
                hint="each expression to return must be a column; Kusto names a "
                "computed one `max_<expr>_argN`, which this does not reproduce",
            )
        picked.append(expr)
    return extreme, maximised, picked


def arg_max_names(
    agg: ir.NamedExpr, key_names: list[str], cols: list[str] | None
) -> list[str] | None:
    """The output column names of an `arg_max`/`arg_min`, or None."""
    targets = arg_max_targets(agg, key_names, cols)
    if targets is None:
        return None
    _extreme, maximised, picked = targets
    return [agg.name or maximised.name, *(e.name for e in picked)]


def _render_arg_max(
    agg: ir.NamedExpr, key_names: list[str], cols: list[str] | None
) -> list[tuple[str, str]] | None:
    """``arg_max(ExprToMaximize, ExprToReturn, ...)`` -> one column each.

    Two things stop this being DuckDB's `arg_max` directly, both measured:

    * **DuckDB's skips rows whose returned value is null.** For
      `[(t=2, v=null), (t=1, v='y')]` it answers `'y'`; Kusto answers the value
      at the maximum, which is null. Wrapping the value in a struct fixes it —
      the struct is never null, so no row is skipped, and the field comes back
      null as it should.
    * **When every maximised value is null Kusto still returns a row.** DuckDB's
      `arg_max` answers null there, so `any_value` supplies the fallback. Which
      row either engine picks is arbitrary, and with more than one such row the
      answer is nondeterministic on both sides (R10).

    Output names are KQL's and come from :func:`arg_max_names`, so the emitted
    columns and the ones the schema walker predicts cannot drift apart.
    """
    targets = arg_max_targets(agg, key_names, cols)
    if targets is None:
        return None
    extreme, maximised, picked = targets
    names = arg_max_names(agg, key_names, cols)
    assert names is not None

    order = render_expr(maximised)
    out: list[tuple[str, str]] = [(names[0], f"{extreme}({order})")]
    for name, expr in zip(names[1:], picked, strict=True):
        value = render_expr(expr)
        boxed = f"{{'v': {value}}}"
        out.append(
            (
                name,
                f"COALESCE(arg_{extreme}({boxed}, {order}), any_value({boxed}))['v']",
            )
        )
    return out


#: Kusto's refusal of a dynamic grouping key, SEM0001 — measured for
#: `distinct` and `summarize … by`, over a column, a path (`d.x`), an element
#: `mv-expand` produced and a `split` result alike. The key's name follows.
_DYNAMIC_KEY = (
    "duckdb-kql: {operator} group key is a dynamic, which Kusto refuses to "
    "group by (SEM0001); cast it, as in tostring(...): "
)


def group_key(expr: ir.Expr, name: str, operator: str) -> str:
    """A `distinct` or `summarize … by` key, refused where it is a dynamic.

    Kusto refuses to group by a dynamic, even over no rows. Where the IR shows
    one — a dynamic literal, `parse_json`, a path into a dynamic — that is a
    refusal here too; anywhere else, a column above all, the type is DuckDB's
    to know, so the key is guarded with `typeof`, which DuckDB folds away for
    any other type (no measurable cost on 5M rows). Over an empty input the
    guard never runs, and that query answers no rows where Kusto refuses it.
    We answered every one of these, grouping by the JSON text.
    """
    if _is_dynamic_expr(expr):
        raise KqlUnsupportedError(
            f"{operator.lower()} by dynamic",
            hint=f"{operator} group key '{name}' is a dynamic, which Kusto refuses to "
            "group by (SEM0001); cast it, as in tostring(...)",
        )
    sql = render_expr(expr)
    if isinstance(expr, ir.Literal):
        return sql
    message = quote_string(_DYNAMIC_KEY.format(operator=operator) + name)
    return f"CASE WHEN {sets.is_dynamic_type(sql)} THEN error({message}) ELSE {sql} END"


def render_summarize(op: ir.Summarize, prev: str, cols: list[str] | None = None) -> str:
    """Render ``summarize`` as GROUP BY.

    Grouping keys are emitted **first**, which is the order KQL returns them in
    regardless of where they appear in the query text (R12).
    """
    if not op.aggregates and not op.by:
        raise KqlUnsupportedError("summarize", hint="nothing to aggregate")

    select: list[str] = []
    group: list[str] = []
    key_names, aggregate_names = summarize_names(op, cols)
    for i, key in enumerate(op.by):
        # The aggregate *list* has been guarded since `sum(sum(x))`; the `by`
        # keys went through a bare `render_expr` and reached DuckDB's binder,
        # which answers "GROUP BY clause cannot contain aggregates" — a message
        # about SQL for a query written in KQL. Kusto refuses it as SEM0237.
        inner = _nested_aggregate(key.expr)
        if inner is not None:
            raise KqlUnsupportedError(
                f"summarize by:{inner}",
                hint=f"a group key cannot contain the aggregate {inner}(); "
                "Kusto refuses this (SEM0237)",
            )
        sql = group_key(key.expr, key_names[i], "Summarize")
        select.append(f"{sql} AS {quote_ident(key_names[i])}")
        # Group by the expression itself rather than by output position: an
        # alias is not visible to GROUP BY in every context, and repeating the
        # expression is what DuckDB will fold anyway. Its sign beside it keeps
        # -0.0 apart from 0.0, as Kusto's keys do (`functions.zero_sign`).
        group += [sql, zero_sign(sql)]

    # Two aggregates can generate the same name (`summarize make_set(y),
    # make_set(y)`). KQL suffixes the later one -- set_y, set_y1 -- with no
    # separator; DuckDB's own de-duplication would produce set_y_1.
    for agg, names in zip(op.aggregates, aggregate_names, strict=True):
        # `arg_max` is the one aggregate that produces *several* output columns
        # from one call, so it yields a list rather than a single item.
        argmax = _render_arg_max(agg, key_names, cols)
        if argmax is not None:
            for name, (_, sql) in zip(names, argmax, strict=True):
                select.append(f"{sql} AS {quote_ident(name)}")
            continue
        select.append(f"{render_aggregate(agg)} AS {quote_ident(names[0])}")

    sql = f"SELECT {', '.join(select)} FROM {prev}"
    if group:
        sql += f" GROUP BY {', '.join(group)}"
    return sql


# ---------------------------------------------------------------------------
# join (R5)
# ---------------------------------------------------------------------------

#: KQL join kind -> SQL join type. `innerunique` is handled separately.
_SQL_JOIN_TYPE = {
    "innerunique": "INNER",
    "inner": "INNER",
    "leftouter": "LEFT",
    "rightouter": "RIGHT",
    "fullouter": "FULL OUTER",
    "leftsemi": "SEMI",
    "rightsemi": "SEMI",
    "leftanti": "ANTI",
    "rightanti": "ANTI",
}


def render_key_equality(keys: Sequence[ir.JoinKey]) -> str:
    """The ``ON`` predicate for `join` and `lookup` keys.

    ``IS NOT DISTINCT FROM``, not ``=``. KQL matches a **null key to a null
    key**; SQL's ``=`` answers NULL and drops the pair. Measured on the
    emulator across every kind:

        datatable(Row:string, Key:int) ["1", 1, "2", int(null)]
        | join kind=leftouter (datatable(Key:int, Alias:string) [int(null), "dnull"])
          on Key

    returns ``dnull`` on the null row, and `leftanti` correspondingly does *not*
    return it. Emitting ``=`` silently loses every null-keyed match — the exact
    class of quiet wrong answer this project exists to prevent.
    """
    # And -0.0 is not 0.0, as for every key (`functions.zero_sign`).
    return " AND ".join(
        f"_l.{quote_ident(k.left)} IS NOT DISTINCT FROM _r.{quote_ident(k.right)} AND "
        f"{zero_sign('_l.' + quote_ident(k.left))} IS NOT DISTINCT FROM "
        f"{zero_sign('_r.' + quote_ident(k.right))}"
        for k in keys
    )


def render_lookup(
    op: ir.Lookup, prev: str, left_cols: list[str], right_sql: str, right_cols: list[str]
) -> str:
    """Render ``lookup`` (docs/TRANSLATION.md R14).

    Two measured differences from `join` drive this, and both are the kind that
    would otherwise pass a smoke test and be wrong in the details:

    * the default kind is **leftouter**, where `join` defaults to `innerunique`.
      So `lookup` never de-duplicates the left key set — duplicate left rows all
      survive.
    * the right side's **key columns are dropped**, so the output has no ``Key1``.
    """
    sql_type = {"leftouter": "LEFT", "inner": "INNER"}.get(op.kind)
    if sql_type is None:
        raise KqlUnsupportedError(
            f"lookup kind:{op.kind}", hint="lookup supports only leftouter and inner"
        )

    from ..schema import lookup_output_columns  # avoids a cycle

    dropped = {k.right for k in op.keys}
    kept = [c for c in right_cols if c not in dropped]
    out_names = lookup_output_columns(left_cols, right_cols, [k.right for k in op.keys])

    projection = ", ".join(
        [f"_l.{quote_ident(c)} AS {quote_ident(c)}" for c in left_cols]
        + [
            f"_r.{quote_ident(src)} AS {quote_ident(out)}"
            for src, out in zip(kept, out_names[len(left_cols):], strict=True)
        ]
    )
    return (
        f"SELECT {projection} FROM {prev} AS _l "
        f"{sql_type} JOIN ({right_sql}) AS _r ON {render_key_equality(op.keys)}"
    )


def render_join(
    op: ir.Join, prev: str, left_cols: list[str], right_sql: str, right_cols: list[str]
) -> str:
    """Render ``join`` (docs/TRANSLATION.md R5).

    The default kind, **innerunique**, is the most dangerous default in KQL: it
    de-duplicates the *left* key set before joining, so the SQL that looks
    equivalent — a plain INNER JOIN — silently returns more rows. Measured on
    the emulator, a left side with two 'a' rows joined to two right 'a' rows
    gives 2 rows under innerunique and 4 under inner.

    Semi and anti joins return one side's columns only; every other kind returns
    both, with the right side's colliding names suffixed (``k`` -> ``k1``).
    """
    kind = op.kind
    sql_type = _SQL_JOIN_TYPE.get(kind)
    if sql_type is None:
        raise KqlUnsupportedError(f"join kind:{kind}")

    left = prev
    if kind == "innerunique":
        # Keep one left row per key. DISTINCT ON keeps the first row it meets,
        # which matched the emulator's choice on every probe — but neither
        # engine *promises* which row survives, so a left side with duplicate
        # keys and differing other columns is inherently engine-specific.
        keys = ", ".join(quote_ident(k.left) for k in op.keys)
        left = f"(SELECT DISTINCT ON ({keys}) * FROM {prev})"

    on = render_key_equality(op.keys)

    # Anti/semi are directional: KQL's `rightanti` keeps unmatched RIGHT rows,
    # which is DuckDB's ANTI JOIN with the sides swapped.
    if kind in ("rightsemi", "rightanti"):
        body = (
            f"SELECT _r.* FROM ({right_sql}) AS _r "
            f"{sql_type} JOIN {left} AS _l ON {on}"
        )
        return body
    if kind in ("leftsemi", "leftanti"):
        return (
            f"SELECT _l.* FROM {left} AS _l "
            f"{sql_type} JOIN ({right_sql}) AS _r ON {on}"
        )

    projection = ", ".join(
        [f"_l.{quote_ident(c)} AS {quote_ident(c)}" for c in left_cols]
        + [
            f"_r.{quote_ident(src)} AS {quote_ident(out)}"
            for src, out in zip(right_cols, _renamed(left_cols, right_cols), strict=True)
        ]
    )
    return (
        f"SELECT {projection} FROM {left} AS _l "
        f"{sql_type} JOIN ({right_sql}) AS _r ON {on}"
    )


def render_union(
    op: ir.Union,
    prev: str,
    left_cols: list[str],
    query: ir.Query,
    schema: Schema | None,
    leading: bool,
) -> str:
    """Render ``union`` (docs/TRANSLATION.md R15).

    ``UNION ALL BY NAME`` is the whole trick: it matches branches by column name
    and fills the gaps with null, which is exactly Kusto's *outer* union. A
    plain ``UNION ALL`` matches positionally and would pair unrelated columns
    whenever two branches list the same names in a different order.

    ``ALL``, not ``UNION``: Kusto does not de-duplicate. Measured —
    `union UT1, UT1` returns the row twice.

    The final projection is not redundant. Column order is user-visible (R1),
    ``kind=inner`` has to drop the columns BY NAME just added as null, and
    naming the columns explicitly means the order comes from
    `union_output_columns` — measured against the emulator — rather than from
    DuckDB's own rule for what BY NAME puts where.
    """
    from ..schema import surviving_branches, union_output_columns

    out_cols = union_output_columns(op, left_cols, schema)
    let_names = frozenset(name for name, _ in query.lets)

    qualify = _union_qualifies(query, op, leading)
    arms = _left_arms(op, prev, query, schema, leading, let_names, qualify)
    for index, branch in enumerate(surviving_branches(op, schema), start=1):
        arms += _branch_arms(branch, index, schema, let_names, qualify)

    selects = []
    for sql, label in arms:
        projection = "*"
        if op.with_source:
            projection = f"{quote_string(label)} AS {quote_ident(op.with_source)}, *"
        selects.append(f"SELECT {projection} FROM ({sql})")

    body = "\nUNION ALL BY NAME ".join(selects)
    keep = ", ".join(quote_ident(c) for c in out_cols)
    return f"SELECT {keep} FROM ({body})"


def _left_arms(
    op: ir.Union,
    prev: str,
    query: ir.Query,
    schema: Schema | None,
    leading: bool,
    let_names: frozenset[str],
    qualify: bool,
) -> list[tuple[str, str]]:
    """The arms for the union's left side — the query so far.

    `union A, B` and `A | union B` lower to the same IR, so the left side is
    branch 0 either way and gets branch 0's `withsource` label.
    """
    if leading and isinstance(query.source, ir.WildcardTableRef):
        return _wildcard_arms(query.source, schema)
    label = "union_arg0"
    if leading and isinstance(query.source, ir.TableRef):
        label = _table_label(query.source, let_names, qualify) or label
    return [(f"SELECT * FROM {prev}", label)]


def _branch_arms(
    branch: ir.Query,
    index: int,
    schema: Schema | None,
    let_names: frozenset[str],
    qualify: bool,
) -> list[tuple[str, str]]:
    if not branch.operators and isinstance(branch.source, ir.WildcardTableRef):
        return _wildcard_arms(branch.source, schema)
    label = f"union_arg{index}"
    if not branch.operators and isinstance(branch.source, ir.TableRef):
        label = _table_label(branch.source, let_names, qualify) or label
    return [(str(to_sql(branch, schema)), label)]


def _wildcard_arms(
    source: ir.WildcardTableRef, schema: Schema | None
) -> list[tuple[str, str]]:
    """One arm per matched table, each labelled with its own name.

    Measured: `union withsource=Src UT*` reports `UT1` and `UT2`, not one shared
    label for the pattern — so a wildcard cannot be rendered as a single arm.
    """
    from ..schema import match_wildcard

    return [
        (f"SELECT * FROM {_qualified_name(name)}", name.rpartition(".")[2])
        for name in match_wildcard(source, schema)
    ]


def _table_label(
    source: ir.TableRef, let_names: frozenset[str], qualify: bool
) -> str | None:
    """The `withsource` label for a bare table branch, or None for `union_argN`.

    A `let`-bound name is *not* a table and does not get its name: measured,
    `let A = FpT | where …; union withsource=Src A, FpU` reports `union_arg0`
    for it. **Unless it is only an alias**: `let A = FpT` reports `FpT`, through
    a chain of aliases and through a stored function whose body is one
    (`_alias_label`). This said "a `let`-bound name" unconditionally, which was
    measured on a binding with an operator in it.

    **Known residue — the database qualifier.** Measured, Kusto qualifies every
    label as soon as one branch resolves to a database other than the *current*
    one, and leaves them all bare otherwise:

        union withsource=S database('Other').MT   -> database("Other").MT
        union withsource=S database('Current').MT -> MT
        union withsource=S MT, MT2                -> MT, MT2
        union withsource=S MT, database('Other').MT
                    -> database("Current").MT, database("Other").MT

    Reproducing that needs the name of the *current* database, which arrives
    with the connection and not with the query — `to_sql` has no connection at
    all. So labels stay bare, which is right whenever every branch is in the
    current database and is the common case locally. `qualify` is threaded
    through for when that plumbing exists; it is False today.

    This is also why `macro-expand` refuses `withsource=`: there every branch is
    explicitly a *different* database, so Kusto always qualifies and bare labels
    would be identical for every entity — which defeats the point of asking.
    """
    if source.database is None and source.cluster is None:
        bound, label = _let_label(source.name)
        if bound:
            return label
    if source.name in let_names:
        return None
    if qualify and source.database:
        return f'database("{source.database}").{source.name}'
    return source.name


def _union_qualifies(query: ir.Query, op: ir.Union, leading: bool) -> bool:
    """Whether this union's labels carry a `database(...)` qualifier.

    Always False: deciding it needs the current database's name, which is a
    property of the connection and not of the query. See `_table_label`.
    """
    return False


def _renamed(left_cols: list[str], right_cols: list[str]) -> list[str]:
    from ..schema import join_output_columns

    return join_output_columns(left_cols, right_cols, "inner")[len(left_cols):]


def _never_null(node: ir.Expr) -> bool:
    """Whether *node* is statically incapable of evaluating to null."""
    return isinstance(node, ir.Literal) and node.value is not None


def _apply_null_semantics(
    rendered: str, when_null: str, operands: Sequence[tuple[ir.Expr, str]]
) -> str:
    """Give *rendered* KQL's null behaviour rather than SQL's (R4).

    KQL's equality, membership and string-matching operators are **total**: a
    null operand makes the positive form false and the negated form true. SQL
    answers NULL to both, and `where` drops the row — so `| where s !contains
    "x"` silently loses every null row instead of keeping it.

    The trap is that null-on-*both*-sides is the one case KQL leaves NULL
    (`a == b` with both null is null, not false), so a blanket ``coalesce``
    would trade one wrong answer for another on `where a != b`. When an operand
    is a literal that cannot be null that case is unreachable and the cheap form
    is exact — which is nearly every real predicate, so the generated SQL stays
    readable. Otherwise the comparison is guarded.

    All of this is measured on the emulator (`tests/test_null_semantics.py`),
    not read off the documentation.
    """
    if any(_never_null(expr) for expr, _ in operands):
        return f"coalesce({rendered}, {when_null})"
    both_null = " AND ".join(f"{sql} IS NULL" for _, sql in operands)
    return f"CASE WHEN {both_null} THEN NULL ELSE coalesce({rendered}, {when_null}) END"


def _in_result(sql: str, node: ir.InList, value: str) -> str:
    """``in`` / ``!in`` with KQL's null behaviour rather than SQL's (R4).

    Verified on the emulator for all three forms — a literal list, a
    ``dynamic([...])`` array and a subquery behave identically: a null left
    operand makes ``in`` false and ``!in`` **true**, where SQL leaves both NULL
    and `where` drops the row. Unlike ``==``, membership has no symmetric
    both-null case to preserve, so the plain coalesce is exact.
    """
    rendered = f"(NOT {sql})" if node.negated else sql
    if _never_null(node.value):
        return rendered
    return f"coalesce({rendered}, {'TRUE' if node.negated else 'FALSE'})"


def _row_column(expr: ir.Expr) -> str | None:
    """A column *expr* reads from the row, if any — a `toscalar` reads none."""
    stack: list[object] = [expr]
    while stack:
        node = stack.pop()
        if isinstance(node, (list, tuple)):
            stack.extend(node)
        elif isinstance(node, (ir.ColumnRef, ir.RowContext)):
            return node.name
        elif dataclasses.is_dataclass(node) and not isinstance(node, ir.ToScalar):
            stack.extend(getattr(node, f.name) for f in dataclasses.fields(node))
    return None


def _require_constant_items(node: ir.InList | ir.HasList) -> None:
    """Refuse a list operand that reads the row, as Kusto does (SEM0040).

    Measured on the emulator for `in`, `!in`, `in~`, `has_any` and `has_all`
    alike: every item must be a constant — a literal, a `let` constant, a query
    parameter, a `toscalar`, or a function of those. `s in (w)`, `s has_any (n)`,
    `pack_array(w)`, `n[0]` and `strcat(w, '')` are all SEM0040. They were
    answered here, and wrongly for a dynamic column: `s has_any (n)` was 0
    with the needle in `n`, and `s in (n)` leaked a DuckDB conversion error.
    """
    if isinstance(node, ir.HasList):
        operator = "has_all" if node.require_all else "has_any"
    else:
        operator = f"{'!' if node.negated else ''}in{'~' if node.case_insensitive else ''}"
    for item in node.items:
        column = _row_column(item)
        if column is not None:
            raise KqlUnsupportedError(
                f"{operator}:{column}",
                hint=f"the right-hand side of {operator} must be constant, and this "
                f"reads the column {column!r}; Kusto refuses it (SEM0040)",
            )


def render_in_list(node: ir.InList) -> str:
    """``x in (a, b, ...)`` and its ``!in`` / ``in~`` variants.

    The ``~`` suffix is case-INsensitive (R2), matching `=~` rather than `==`.
    Lowering both sides keeps the comparison symmetric — comparing a lowered
    column against un-lowered literals would silently miss matches.

    A membership test against strings is a **string context**, so a `dynamic`
    left operand is unwrapped first — see :func:`_in_string_context`. Measured:
    `s in ("x")` over ``dynamic(["x"])`` is true in Kusto and crashed here.

    **Not** for the subquery form. The guard renders the whole test twice, and
    DuckDB flattens `IN (subquery)` into a semi-join whose key is computed for
    every row — so the unreached branch's ``json_type()`` ran anyway and
    `State in~ (…)` died on `Malformed JSON … "PENNSYLVANIA"`. Coercing only
    the left operand instead would keep one subquery but break the typed cases
    the guard exists to protect (`ts in (T)` must still compare datetimes), so
    the subquery form keeps today's behaviour and the residue is recorded.
    """
    _require_constant_items(node)
    string_context = node.subquery is None and (
        node.case_insensitive
        or any(_is_string_expr(i) or _is_dynamic(i) for i in node.items)
    )
    if string_context:
        return _in_string_context(
            ((node.value, render_expr(node.value)),),
            lambda sqls: _render_in_list(node, sqls[0]),
        )
    return _render_in_list(node, render_expr(node.value))


def _render_in_list(node: ir.InList, value: str) -> str:
    if node.subquery is not None:
        # KQL tests against the subquery's **first column** and ignores the
        # rest — measured: `x in (T)` where T is `(k, v)` matches on `k`, and a
        # value of the wrong type for `k` is an error (SEM0025) rather than a
        # fallback to `v`. `SELECT *` sent every column and DuckDB refused with
        # "Subquery returns 2 columns - expected 1", which only ever surfaced
        # once `top` made `T | summarize … | top 5 by …` translatable.
        #
        # The alias list picks the first column **without needing the schema**:
        # DuckDB accepts fewer aliases than there are columns and applies them
        # left to right, so `AS _q(_c1)` names column one whatever it is called.
        inner = f"SELECT _c1 FROM ({to_sql(node.subquery, _nested_schema())}) AS _q(_c1)"
        if node.case_insensitive:
            # Lower BOTH sides: comparing a lowered value against un-lowered
            # rows would silently miss matches.
            value = f"lower({value})"
            inner = (
                f"SELECT lower(CAST(_c1 AS VARCHAR)) "
                f"FROM ({to_sql(node.subquery, _nested_schema())}) AS _q(_c1)"
            )
        sql = f"({value} IN ({inner}))"
        return _in_result(sql, node, value)

    scalars = [i for i in node.items if isinstance(i, ir.ToScalar)]
    if scalars:
        # Measured: `id in (allowed, "z")` with `allowed` an array is a list of
        # its elements and "z" — each `toscalar` is tested on its own, the rest
        # as the plain list they are.
        tests = [_in_toscalar(node, value, render_expr(i)) for i in scalars]
        rest = [i for i in node.items if not isinstance(i, ir.ToScalar)]
        if rest:
            plain = dataclasses.replace(node, items=tuple(rest), negated=False)
            tests.append(_render_in_list(plain, value))
        sql = tests[0] if len(tests) == 1 else "(" + " OR ".join(tests) + ")"
        return _in_result(sql, node, value)

    # `x in (dynamic([...]))` tests membership in an ARRAY, not equality with
    # one value — a plain IN would compare the value against the whole array.
    if len(node.items) == 1 and _is_dynamic(node.items[0]):
        arr = f"CAST({render_expr(node.items[0])} AS VARCHAR[])"
        needle = f"CAST({value} AS VARCHAR)"
        if node.case_insensitive:
            arr = f"list_transform({arr}, lambda v: lower(v))"
            needle = f"lower({needle})"
        sql = f"list_contains({arr}, {needle})"
        return _in_result(sql, node, needle)

    items = [render_expr(i) for i in node.items]
    if node.case_insensitive:
        value = f"lower({value})"
        items = [f"lower({i})" for i in items]
    sql = f"({value} IN ({', '.join(items)}))"
    return _in_result(sql, node, value)


def _in_toscalar(node: ir.InList, value: str, item: str) -> str:
    """``x in (s)`` where *s* is a `toscalar`, whose type only DuckDB knows.

    Measured: membership in it when it is an array (`make_set`, `make_list`),
    equality when it is a scalar — typed, `2 in (2.0)` is true — and a
    dynamic scalar compares as its value. Each branch reads *s* through
    `to_json`, so every branch binds whatever the type turns out to be; only
    the one taken runs.
    """
    json = f"to_json({item})"
    needle = f"CAST({value} AS VARCHAR)"
    members = f"CAST({json} AS VARCHAR[])"
    scalar = f"json_extract_string({json}, '$')"
    # `=`, not `IN (…)`: DuckDB reads `x IN ((SELECT …))` as an IN-subquery,
    # plans it as a join that runs whatever the CASE says, and refuses to bind
    # it against a list — `make_set` is one.
    typed = f"({value} = {item})"
    if node.case_insensitive:
        needle = f"lower({needle})"
        members = f"list_transform({members}, lambda v: lower(v))"
        scalar = f"lower({scalar})"
        typed = f"({needle} = lower(CAST({item} AS VARCHAR)))"
    return (
        f"(CASE WHEN json_type({json}) = 'ARRAY' THEN list_contains({members}, {needle}) "
        f"WHEN typeof({item}) = 'JSON' THEN {needle} = {scalar} ELSE {typed} END)"
    )


def render_between(node: ir.Between) -> str:
    """``x between (low .. high)`` -> SQL ``BETWEEN``.

    Measured against the emulator, on rows rather than folded constants, and
    DuckDB's `BETWEEN` matches it on every case checked: inclusive at both ends,
    **null wherever any of the three is null** (the value and each bound), and a
    reversed range is simply false rather than an error. `!between` is `NOT
    BETWEEN`, null-propagating in the same way — unlike the `!contains` family,
    whose null handling had to be pinned separately.

    So this is one place the obvious SQL is the right SQL. It also evaluates the
    value once, which `x >= low and x <= high` would not.
    """
    _refuse_unordered_between(node)
    value, low = render_expr(node.value), render_expr(node.low)
    op = "NOT BETWEEN" if node.negated else "BETWEEN"
    return f"({value} {op} {low} AND {_between_high(node)})"


#: Types `between` refuses, measured one by one. It takes the *ordered* scalars
#: — int, long, real, datetime, timespan, and bool — and rejects the rest with
#: SEM0208, naming which of its three arguments was wrong.
_BETWEEN_REFUSED_KINDS = frozenset({"string", "dynamic", "guid"})


def _refuse_unordered_between(node: ir.Between) -> None:
    """Kusto refuses `'a' between ('a' .. 'b')` (SEM0208); so does this.

    SQL would happily answer it — `BETWEEN` orders strings — so without this we
    return rows where a cluster returns an error, which is a divergence even
    though it is not a wrong number.

    Only claimed where the IR carries the type. A bare string column still
    reaches DuckDB and still answers, because nothing here knows it is a string
    — that residue is `docs/column-types-proposal.md`'s, not something a shape
    predicate can close, and guessing from shape is how `_is_bool_expr` went
    wrong. Literals are the case that can be settled, and settling it is what
    keeps the common mistake from looking supported.
    """
    for position, operand in enumerate((node.value, node.low, node.high), start=1):
        if isinstance(operand, (ir.Literal, ir.Parameter)):
            if operand.kind in _BETWEEN_REFUSED_KINDS:
                raise KqlUnsupportedError(
                    "between",
                    hint=f"argument #{position} is a {operand.kind}; `between` "
                    "takes ordered scalars (numeric, datetime, timespan, bool) "
                    "and Kusto refuses the rest (SEM0208)",
                )


def _between_high(node: ir.Between) -> str:
    """The high bound, which is a *duration* when it is a timespan.

    Measured: `t between (datetime(2020-01-01) .. 3d)` ends at 2020-01-04
    inclusive, so a timespan high bound means ``low + high``. It is genuinely
    conditional on the types and not on the syntax — `d between (2h .. 6h)` over
    a timespan column is the plain reading (7h is outside it), and Kusto refuses
    the other mixtures outright: `long .. timespan` is SEM0234, `timespan ..
    datetime` SEM0232.

    Kusto decides this from its static types. Here the claim is only made when
    the IR carries it — both bounds statically typed — and a bare column carries
    nothing, so anything less falls through to the plain reading. That
    conservatism is safe in the one direction that matters: when the plain
    reading is the wrong guess, the operands are a TIMESTAMP and an INTERVAL and
    DuckDB's binder **refuses** them rather than answering. Checked, for each
    mixture this can produce. So a missed completion costs an error, never a row
    from the wrong window.
    """
    if _is_timespan_expr(node.high) and _is_datetime_expr(node.low):
        return f"({render_expr(node.low)} + {render_expr(node.high)})"
    return render_expr(node.high)


def render_has_list(node: ir.HasList) -> str:
    """``x has_any (a, b, ...)`` / ``x has_all (...)`` (R3).

    These share the `in` family's *grammar* but none of its semantics: each item
    is a `has` needle, matched as a whole **term**, case-insensitively. Measured
    on the emulator — ``"errors" has_any ("error")`` is **false**, exactly as
    ``has`` is, where an `in`-style equality test would be a different question
    entirely.

    So `has_any` is an OR of term matches and `has_all` an AND, sharing one term
    definition with `has` via :func:`term_match_sql`.

    Nulls follow `has`: a null left operand makes both **false** (measured), so
    the result is coalesced rather than left as SQL's NULL.
    """
    _require_constant_items(node)
    if node.subquery is not None:
        # See render_in_list: guarding around a subquery duplicates it and
        # defeats the guard, because DuckDB computes the join key eagerly.
        return _render_has_list(node, render_expr(node.value))
    return _in_string_context(
        ((node.value, render_expr(node.value)),),
        lambda sqls: _render_has_list(node, sqls[0]),
    )


def _render_has_list(node: ir.HasList, value: str) -> str:
    joiner = " AND " if node.require_all else " OR "

    if node.subquery is not None:
        return _render_has_subquery(node, node.subquery, value)

    parts = []
    for item in node.items:
        if isinstance(item, ir.Literal) and item.kind == "string":
            parts.append(
                term_match_sql(value, quote_string(str(item.value)),
                               needle_text=str(item.value))
            )
            continue
        unrolled = _unrolled_needles(node, value, item)
        parts.append(unrolled if unrolled is not None else _has_item(node, value, item))

    if not parts:
        # `has_any ()` cannot be written — the grammar needs at least one item.
        raise KqlUnsupportedError("has_all" if node.require_all else "has_any")

    sql = f"({joiner.join(parts)})"
    return _has_list_result(sql, node)


def _has_item(node: ir.HasList, value: str, item: ir.Expr) -> str:
    """One `has_any`/`has_all` operand whose needles are not literal strings.

    Measured on the emulator, an operand's needles are:

    * a **scalar's** string form, one needle — and a null is `''`, which every
      value has: `s has_any (long(null))` and `has_any (dynamic(null))` are
      true for every row;
    * an **array's** leaves, flattened however deep — `dynamic([['x'],
      ['world']])` has the needles `x` and `world` — with a null leaf `''`;
    * never a **bag**: SEM0022, at any depth and through a `toscalar` too.

    Which an operand is, only DuckDB knows: `split(…)` is an array that no
    predicate over the IR recognised, and treating it as a scalar searched for
    the text `["world"]` — 0 where Kusto has 1. So the shape is asked of
    `typeof` at run time, and a JSON or LIST operand is flattened by
    :func:`_runtime_needles`. Only where the IR carries the type — a literal,
    or a parameter declared as other than `dynamic` — is the question skipped.
    """
    if isinstance(item, ir.Literal) and item.kind == "dynamic" and _holds_a_bag(item.value):
        operator = "has_all" if node.require_all else "has_any"
        raise KqlUnsupportedError(
            f"{operator}:bag",
            hint=f"a property bag is not a {operator} needle; Kusto refuses it (SEM0022)",
        )
    sql = render_expr(item)
    one = term_match_sql(value, f"coalesce(CAST({sql} AS VARCHAR), '')")
    if isinstance(item, (ir.Literal, ir.Parameter)) and item.kind != "dynamic":
        return one
    needles = _runtime_needles(sql)
    t = lambdas.parameter("t", value)
    matched = f"len(list_filter({needles}, lambda {t}: {term_match_sql(value, t)}))"
    many = f"({matched} = len({needles}))" if node.require_all else f"({matched} > 0)"
    shaped = f"typeof({sql}) = 'JSON' OR typeof({sql}) LIKE '%]'"
    return f"(CASE WHEN {shaped} THEN {many} ELSE {one} END)"


def _holds_a_bag(text: object) -> bool:
    """Whether a literal dynamic's JSON has an object at any depth."""
    try:
        value = json.loads(str(text))
    except (TypeError, ValueError):
        return False
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            return True
        if isinstance(current, list):
            stack.extend(current)
    return False


#: The error a bag needle raises — Kusto refuses one outright (SEM0022).
_BAG_NEEDLE = (
    "error('duckdb-kql: a bag is not a has_any/has_all needle; Kusto refuses it (SEM0022)')"
)


def _runtime_needles(sql: str) -> str:
    """Every leaf of the JSON form of *sql*, as text, `''` for a null; a bag raises.

    A scalar expression, not a subquery over ``json_tree``, which this was:
    the operand is often a `toscalar` the sharing pass has bound into a
    column, and a subquery over a column is correlated — DuckDB ran
    ``json_tree`` for every row, whichever branch of `_has_item` the row took.
    ``json_extract(j, '$..*')`` is every descendant of *j*, in one call.

    One `list_filter` over these, and the term pattern is rebuilt per needle
    because the lambda variable is not a constant — see `_unrolled_needles`
    for why a literal array does not come here.
    """
    descendants = "json_extract(_j, '$..*')"
    body = (
        f"CASE json_type(_j) WHEN 'OBJECT' THEN {_BAG_NEEDLE} "
        "WHEN 'ARRAY' THEN CASE "
        f"WHEN len(list_filter({descendants}, lambda _e: json_type(_e) = 'OBJECT')) > 0 "
        f"THEN {_BAG_NEEDLE} "
        f"ELSE list_transform(list_filter({descendants}, lambda _e: json_type(_e) <> 'ARRAY'), "
        "lambda _e: coalesce(_e ->> '$', '')) END "
        "ELSE [coalesce(_j ->> '$', '')] END"
    )
    return lambdas.bind_once(f"coalesce(to_json({sql}), 'null'::JSON)", "_j", body)


def _render_has_subquery(node: ir.HasList, subquery: ir.Query, value: str) -> str:
    """``x has_any (T)`` / ``x has_all (T)`` — a **tabular** right-hand side.

    KQL tests against the subquery's first column. The needles are real runtime
    data here, so the pattern cannot be folded the way `_unrolled_needles` folds
    a literal array, and RE2 recompiles it for every *(row, needle)* pair.

    Two things make that affordable:

    * **`EXISTS`, not an aggregate.** ``bool_or`` over a correlated scalar
      subquery visits every pair; `EXISTS` stops at the first hit and DuckDB
      turns it into a semi-join.
    * **A substring prefilter.** A whole-term match implies a case-insensitive
      substring match, so ``contains`` is a sound cheap gate in front of the
      regex — and it rejects almost every pair without compiling anything.

    Measured together on the corpus fixture: 3415ms -> 45ms, same 44 groups.

    It also **fixes** the degenerate case. ``has_all`` over an empty subquery is
    true on the emulator, matching ``has_all (dynamic([]))``; the old
    ``bool_and`` over zero rows gave NULL and the coalesce turned it into false.
    ``NOT EXISTS`` over nothing is true, which is the measured answer.
    """
    inner = str(to_sql(subquery, _nested_schema()))
    needle = "CAST(_needle AS VARCHAR)"
    # Sound because `has` implies `contains`, case-insensitively (R3).
    prefilter = f"contains(lower({value}), lower({needle}))"
    # A CASE, not `prefilter AND regex`: the gate only pays if it runs first,
    # and DuckDB 2.0 reorders an AND to run the regex first — the corpus
    # `has_any` went 57ms -> 1.7s. `ELSE prefilter` keeps the AND's value
    # exactly, null included: the prefilter is null only for a null haystack or
    # needle, where the regex is null too. `has_all` reads that null.
    matched = (
        f"(CASE WHEN {prefilter} THEN {term_match_sql(value, needle)} ELSE {prefilter} END)"
    )
    source = f"({inner}) AS _q(_needle)"
    if not node.require_all:
        return _has_list_result(f"EXISTS (SELECT 1 FROM {source} WHERE {matched})", node)
    # "every needle matches" is "no needle fails". The left operand has to be
    # tested separately: a null haystack finds no failures, so NOT EXISTS would
    # answer true where KQL answers false (R4).
    return _has_list_result(
        f"({value} IS NOT NULL AND NOT EXISTS "
        f"(SELECT 1 FROM {source} WHERE NOT coalesce({matched}, TRUE)))",
        node,
    )


#: The `has` family — each operator's `(case_sensitive, negated, lead, trail)`,
#: *lead* and *trail* being the boundaries `term_match_sql` requires. Only these
#: build a term pattern; the rest of the string operators are LIKE-based.
_TERM_OPERATORS = {
    f"{neg}{op}{cs}": (cs == "_cs", neg == "!", lead, trail)
    for op, lead, trail in (("has", True, True), ("hasprefix", True, False),
                            ("hassuffix", False, True))
    for neg in ("", "!")
    for cs in ("", "_cs")
}


def _render_term_operator(node: ir.BinaryOp, sqls: Sequence[str]) -> str | None:
    """`has` against a **literal** needle, with the term pattern folded.

    Returns ``None`` for anything else, leaving the operator table's template —
    which builds the pattern from two ``CASE`` expressions — to handle a needle
    that is genuinely unknown until the query runs.

    Worth the special case because the folded form is a constant RE2 compiles
    once: measured on the 5,000-row corpus fixture, `Text has 'x'` went from
    51ms to 15ms. The same fold inside `has_any`'s list is worth far more; see
    :func:`_unrolled_needles`.
    """
    spec = _TERM_OPERATORS.get(node.op)
    if spec is None:
        return None
    if not (isinstance(node.right, ir.Literal) and node.right.kind == "string"):
        return None
    case_sensitive, negated, lead, trail = spec
    matched = term_match_sql(
        sqls[0],
        quote_string(str(node.right.value)),
        case_sensitive=case_sensitive,
        needle_text=str(node.right.value),
        lead=lead,
        trail=trail,
    )
    return f"NOT {matched}" if negated else matched


def _literal_needles(item: ir.Expr) -> list[str | None] | None:
    """The needles of ``dynamic([...])`` when they can be read at translation time.

    ``None`` — meaning "leave it to run time" — unless the item is a **literal**
    array whose every element is a string or a JSON null. Numbers and booleans
    are excluded on purpose: DuckDB's ``JSON -> VARCHAR[]`` cast renders them
    (`1`, `true`, `1.5`) and reproducing that formatting here would be a second
    implementation to keep in step, for needles nobody writes. An empty array is
    excluded too, so the ``len(...) = len(...)`` shape keeps deciding the
    degenerate `has_all (dynamic([]))`, which is **true**.
    """
    if not (isinstance(item, ir.Literal) and item.kind == "dynamic"):
        return None
    try:
        value = json.loads(str(item.value))
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list) or not value:
        return None
    if not all(v is None or isinstance(v, str) for v in value):
        return None
    return list(value)


def _unrolled_needles(node: ir.HasList, value: str, item: ir.Expr) -> str | None:
    """``has_any``/``has_all`` over a literal array, one constant test per needle.

    **This is the difference between 28 milliseconds and 28 seconds.** The
    run-time form puts the term test inside ``list_filter(arr, lambda t: …)``, where
    the regex pattern is concatenated from the lambda variable — so RE2 has no
    constant to compile and rebuilds the pattern for every *(row, needle)* pair.
    On the 5,000-row corpus fixture, `has_all` over four needles meant ~60,000
    regex compilations and 28.6 **seconds**; unrolled it is 28.6 milliseconds,
    for identical results. It was 98% of the acceptance suite's query time.

    A **null** needle matches anything, exactly as `has ""` does. Measured:
    ``'x' has_any (dynamic(['a', null]))`` is true on the emulator and was false
    here, because ``list_filter`` drops a null predicate rather than keeping the
    row — a silent wrong answer that only became visible while unrolling.

        has_any (dynamic([null]))          all rows
        has_any (dynamic(['a', null]))     all rows
        has_all (dynamic(['a', null]))     the rows matching 'a'
        has_all (dynamic([null]))          all rows
    """
    needles = _literal_needles(item)
    if needles is None:
        return None
    if not node.require_all and any(n is None for n in needles):
        return "TRUE"
    present = [n for n in needles if n is not None]
    if not present:
        return "TRUE"  # `has_all` of nothing but nulls
    tests = [
        term_match_sql(value, quote_string(n), needle_text=n) for n in present
    ]
    joiner = " AND " if node.require_all else " OR "
    return f"({joiner.join(tests)})"


def _has_list_result(sql: str, node: ir.HasList) -> str:
    """Give `has_any`/`has_all` KQL's null behaviour rather than SQL's (R4).

    Measured: a null (or empty) left operand makes both false, matching `has`
    rather than leaving NULL for `where` to drop.
    """
    if _never_null(node.value):
        return sql
    return f"coalesce({sql}, FALSE)"


def _is_dynamic_expr(node: ir.Expr) -> bool:
    """Whether an expression statically yields a dynamic value."""
    if isinstance(node, ir.PathAccess):
        return True
    return _is_dynamic(node)


def _is_dynamic(node: ir.Expr) -> bool:
    if isinstance(node, (ir.Literal, ir.Parameter)):
        return node.kind == "dynamic"
    if isinstance(node, ir.FunctionCall):
        return node.name.lower() in ("parse_json", "todynamic", "pack_array")
    return False


#: Binary operators whose operands are **always** strings in KQL — the emulator
#: refuses `long_col contains "1"` (SEM0709) and `dt =~ "x"` (SEM0065). A
#: `dynamic` reaching one of these is coerced to its string form, so these are
#: the operators where an unwrap is unconditionally right.
_STRING_OPERATORS = frozenset(
    {"=~", "!~", "matches regex"}
    | {
        f"{neg}{op}{cs}"
        for op in ("contains", "has", "startswith", "endswith")
        for neg in ("", "!")
        for cs in ("", "_cs")
    }
)

#: Functions whose result is a string, for deciding whether `==` is a string
#: comparison. Deliberately short: over-claiming here would stringify an
#: equality that should stay typed, which is the regression `datetime_col ==
#: "2020-01-01"` would suffer (Kusto coerces the *literal* to datetime there,
#: and so does DuckDB today).
_STRING_RETURNING = frozenset(
    {"tostring", "strcat", "strcat_delim", "strcat_array", "tolower", "toupper",
     "substring", "replace_string", "trim", "trim_start", "trim_end",
     "format_datetime", "format_timespan", "strrep", "reverse"}
)


def _is_string_expr(node: ir.Expr) -> bool:
    if isinstance(node, (ir.Literal, ir.Parameter)):
        return node.kind == "string"
    if isinstance(node, ir.FunctionCall):
        return node.name.lower() in _STRING_RETURNING
    return False


def _is_string_context(node: ir.BinaryOp) -> bool:
    """Whether *node*'s operands are compared **as strings**.

    Two cases. The `contains`/`has`/`startswith` family always is. Equality is
    polymorphic — measured, `datetime_col == "2020-01-01"` coerces the literal
    to a datetime and answers true — so it counts only when the other side is
    visibly a string, which is when a `dynamic` on this side must be unwrapped.
    """
    if node.op in _STRING_OPERATORS:
        return True
    if node.op in ("==", "!=", "<>"):
        return _is_string_expr(node.left) or _is_string_expr(node.right)
    return False


def _may_be_dynamic(node: ir.Expr) -> bool:
    """Whether *node* could turn out to be a `dynamic` at run time.

    A bare column: the schema carries names, not types, so `mv-expand`'s output
    is indistinguishable here from a `string` column. Everything else — a
    literal, a bound parameter, a call with a known mapping — is decided
    statically by :func:`_is_dynamic_expr` and needs no run-time guard.
    """
    return isinstance(node, ir.ColumnRef)


def _in_string_context(
    operands: Sequence[tuple[ir.Expr, str]],
    build: Callable[[Sequence[str]], str],
    index: int = 0,
) -> str:
    """Render ``build`` with each operand seen as KQL sees it in a string context.

    KQL coerces a `dynamic` to its **unwrapped** text before any string
    operator, so `s == "x"` over `dynamic(["x"])` is true and ``k contains s``
    finds `x`, not `"x"`. Rendering the comparison against the raw JSON instead
    is wrong in two directions at once: `s == "x"` crashed (DuckDB casts the
    literal to JSON, and `x` is not JSON) while `s startswith "x"` quietly
    answered **false**, the quote getting in the way.

    A column's type is unknown here, so an unwrap cannot simply be emitted: a
    `datetime` column compared to a string must keep comparing as a datetime.
    The discrimination is therefore left to DuckDB, which does know — one
    ``typeof(...) = 'JSON'`` guard per unresolved operand, with the whole
    operator rendered on each side of it. Only the taken branch evaluates, so
    the JSON cast that used to crash is never reached; and a branch that cannot
    even *bind* keeps its refusal, which is how `long_col contains "1"` stays
    an error rather than becoming a string match Kusto rejects.
    """
    if index == len(operands):
        return build([sql for _, sql in operands])

    expr, sql = operands[index]
    if _is_dynamic_expr(expr):
        # Statically a dynamic: unwrap outright, no branch needed.
        resolved = list(operands)
        resolved[index] = (expr, _unwrap_json_scalar(sql))
        return _in_string_context(resolved, build, index + 1)
    if not _may_be_dynamic(expr):
        return _in_string_context(operands, build, index + 1)

    unwrapped = list(operands)
    unwrapped[index] = (expr, _unwrap_json_scalar(sql))
    return (
        f"CASE WHEN typeof({sql}) = 'JSON' "
        f"THEN {_in_string_context(unwrapped, build, index + 1)} "
        f"ELSE {_in_string_context(operands, build, index + 1)} END"
    )


#: Function name -> the argument positions KQL reads as **strings**, for the
#: functions the emulator *accepts* over a `dynamic`. It refuses several
#: neighbours — `countof`, `extract`, `replace_string`, `trim`, `url_encode`
#: all answer SEM02xx — so this is an allow-list of measured behaviour rather
#: than a guess at which functions "look stringy".
#:
#: Unlike the operators, these need no ``typeof`` branch around the whole call:
#: the argument is a string either way, so routing it through
#: :func:`render_kql_tostring` — which already dispatches on `typeof` — is
#: exactly right, and leaves a `string` column rendering as itself.
_STRING_ARG_POSITIONS: dict[str, tuple[int, ...]] = {
    "strlen": (0,),
    "toupper": (0,),
    "tolower": (0,),
    "substring": (0,),
    "split": (0,),
    "indexof": (0, 1),
    # `isempty`/`isnotempty` ask whether the *string form* is empty, so a
    # dynamic goes through the same unwrap: measured, `isempty(dynamic(''))` is
    # true while `isempty(dynamic([]))` is false — the JSON text `[]` is not
    # empty, and the difference only appears once the quoting is gone.
    "isempty": (0,),
    "isnotempty": (0,),
}


#: (function, argument position) that carries a **user regex**. Every one of
#: these hands the pattern to RE2 verbatim, so each needs the `.NET` named-group
#: spelling rewritten — see :func:`render_regex`.
_REGEX_ARG_POSITIONS: dict[str, tuple[int, ...]] = {
    "extract": (0,),
    "extract_all": (0,),
    "replace_regex": (1,),
}


def constant_string(node: ir.Expr) -> str | None:
    """*node*'s value if it is a compile-time constant string, else None.

    Kusto requires a **scalar constant** where a regex goes (SEM0040), which is
    not the same as a literal: `strcat('(', '[a-z]+', ')')` is constant and was
    refused here, while `strcat('(', p, ')')` over a column is not and is
    refused by both.

    Only `strcat` folds, and only over strings. Kusto's notion of constant is
    wider — any expression it can evaluate at compile time — but each function
    added here is another place to get a conversion subtly wrong, and `strcat`
    is how a pattern actually gets assembled. Anything else falls through to the
    existing refusal, which costs a query rather than an answer.
    """
    if isinstance(node, ir.Literal) and node.kind == "string":
        return str(node.value)
    if isinstance(node, ir.FunctionCall) and node.name.lower() == "strcat":
        parts = [constant_string(a) for a in node.args]
        if parts and all(part is not None for part in parts):
            return "".join(part for part in parts if part is not None)
    return None


def render_regex(node: ir.Expr) -> str:
    """Render an expression that DuckDB will read as a **regex**.

    Kusto accepts `(?<name>…)` for a named capturing group; RE2 accepts only
    `(?P<name>…)` and rejects the other outright, so a pattern a cluster runs
    reached the caller as a raw DuckDB exception. Rewritten only for a
    **literal** pattern: a regex arriving in a column cannot be rewritten at
    translation time, and Kusto requires a constant for most of these anyway.
    """
    pattern = constant_string(node)
    if pattern is not None:
        lookaround = find_lookaround(pattern)
        if lookaround is not None:
            raise KqlUnsupportedError(
                f"regex lookaround:{lookaround}",
                hint="RE2 cannot execute lookaround and rejects the whole "
                "pattern; Kusto refuses it too (SEM0420)",
            )
        return render_expr(ir.Literal(to_re2_named_groups(pattern), "string"))
    return render_expr(node)


#: Kusto's wrapper around the user's regex, read off its own error messages:
#: `trim_start('[', s)` is refused as "Regex pattern is ill-formed: ^([)", and
#: `trim_end` and `trim` print `([)$` and `^([)|([)$`.
_TRIM_WRAPPERS = {
    "trim_start": "^({0})",
    "trim_end": "({0})$",
    "trim": "^({0})|({0})$",
}


def _render_trim(node: ir.FunctionCall) -> str:
    """``trim(regex, s)``, ``trim_start`` and ``trim_end`` — Kusto's pattern, verbatim.

    Kusto splices the regex into a group, anchors it, and removes **every**
    match of the result. DuckDB's RE2, handed the same pattern with `'g'`,
    answers the same, quirks included — on all 295 probes Kusto answered, of
    297 measured. Only one match goes at each end (`trim('a', 'aaaa')` is
    `aa`); `trim('a$', 'aa')` is `a`, because the two anchors are one pattern,
    not `trim_end` of `trim_start`;
    and a regex `a)|(b` breaks out of the group in both engines, so
    `trim_end('a)|(b', 'xaxbx')` is `xxbx` in each.

    The obvious rendering, `'^' || regex`, is what `trim_start` had, and it
    anchors only the first alternative: `^a|x` strips an `x` anywhere, so
    `trim_start('a|x', 'bxa')` answered `ba` where Kusto leaves `bxa` alone.

    Kusto requires a string literal (SEM0207), and a non-empty one (SEM0217).
    A `let` holding one arrives here as the literal, a `strcat` of literals is
    folded (Kusto refuses it, which costs it nothing here), and a string query
    parameter is spliced at run time by the same concatenation Kusto does.
    """
    name = node.name.lower()
    if len(node.args) != 2:
        raise KqlUnsupportedError(name, hint="expects (regex, text)")
    regex, text = node.args
    wrapper = _TRIM_WRAPPERS[name]
    pattern = constant_string(regex)
    if pattern == "":
        raise KqlUnsupportedError(name, hint="the regex is empty; Kusto refuses it (SEM0217)")
    if pattern is not None:
        rendered = render_regex(ir.Literal(wrapper.format(pattern), "string"))
    elif isinstance(regex, ir.Parameter) and regex.kind == "string":
        value = render_expr(regex)
        pieces = [render_expr(ir.Literal(part, "string")) for part in wrapper.split("{0}")]
        rendered = "(" + f" || {value} || ".join(pieces) + ")"
    else:
        raise KqlUnsupportedError(
            name, hint="the regex must be a string literal, as Kusto requires (SEM0207)"
        )
    return f"regexp_replace({render_expr(text)}, {rendered}, '', 'g')"


def _render_arg(name: str, index: int, node: ir.Expr) -> str:
    """Render one function argument, as a string where KQL reads one."""
    regexes = _REGEX_ARG_POSITIONS.get(name.lower())
    if regexes and index in regexes:
        return render_regex(node)
    positions = _STRING_ARG_POSITIONS.get(name.lower())
    if positions and index in positions and (
        _is_dynamic_expr(node) or _may_be_dynamic(node)
    ):
        return render_kql_tostring(node)
    return render_expr(node)


def render_range(source: ir.RangeSource) -> str:
    """``range name from start to stop step step``.

    Both endpoints are **inclusive**, which is what ``generate_series`` gives
    (``range`` in DuckDB excludes the stop, so the near-identical name is a
    trap). A backwards range yields no rows in both engines.

    A **numeric** range casts its bounds to BIGINT. ``generate_series`` is
    overloaded on exact types and has no HUGEINT form, so an expression that
    merely widens made the whole query fail to bind — `array_length(x) - 1` did,
    because DuckDB's json_array_length returns UBIGINT.

    A **temporal** range must not be cast: `generate_series(TIMESTAMP,
    TIMESTAMP, INTERVAL)` is its own overload, and casting a datetime to BIGINT
    does not even convert. So the cast is skipped the moment any bound is
    visibly temporal — a `range` over dates steps by a timespan, which makes
    that easy to see.
    """
    bounds = [source.start, source.stop, source.step]
    temporal = any(
        _is_datetime_expr(e) or _is_timespan_expr(e) for e in bounds
    )
    rendered = ", ".join(
        render_expr(e) if temporal else f"CAST({render_expr(e)} AS BIGINT)"
        for e in bounds
    )
    return (
        f"SELECT UNNEST(generate_series({rendered})) AS {quote_ident(source.name)}"
    )


# ---------------------------------------------------------------------------
# dynamic / JSON (R9)
# ---------------------------------------------------------------------------


def render_path(node: ir.PathAccess) -> str:
    """``d.a``, ``d[0]``, ``d['a']`` — navigation into a dynamic value.

    **A missing property or an out-of-range index is null, never an error**
    (R9), which is what ``json_extract`` already does — so the mapping is a
    good one *provided* the path is built correctly.

    KQL indexes from the end with a negative index (``d[-1]`` is the last
    element). DuckDB spells that ``$[#-1]``, so a bare ``$[-1]`` would silently
    return null instead of the last element.
    """
    base = render_expr(node.base)

    # A fully static path can be one json_extract call.
    static = _static_path(node.steps)
    if static is not None:
        return f"json_extract({base}, {quote_string(static)})"

    # A runtime index has to build its own path fragment.
    sql = base
    for step in node.steps:
        if step.name is not None:
            sql = f"json_extract({sql}, {quote_string('$.' + _json_path_key(step.name))})"
        else:
            assert step.index is not None  # a step is a name or an index
            idx = render_expr(step.index)
            frag = (
                f"'$[' || CASE WHEN {idx} < 0 THEN '#' || CAST({idx} AS VARCHAR) "
                f"ELSE CAST({idx} AS VARCHAR) END || ']'"
            )
            sql = f"json_extract({sql}, {frag})"
    return sql


def _static_path(steps: tuple[ir.PathStep, ...]) -> str | None:
    """The whole path as one JSON-path string, or ``None`` if any step is dynamic.

    Returning ``None`` rather than testing the steps twice keeps the "every step
    is static" condition in one place — the place that relies on it.
    """
    path = "$"
    for step in steps:
        if step.name is not None:
            path += f".{_json_path_key(step.name)}"
            continue
        index = _static_index(step.index)
        if index is None:
            return None
        # KQL indexes from the end with a negative index; DuckDB spells that
        # `$[#-1]`, and a bare `$[-1]` silently returns null instead.
        path += f"[{'#' + str(index) if index < 0 else index}]"
    return path


def _static_index(expr: ir.Expr | None) -> int | None:
    if isinstance(expr, ir.Literal) and isinstance(expr.value, int):
        return expr.value
    if isinstance(expr, ir.UnaryOp) and expr.op == "-":
        inner = _static_index(expr.operand)
        return None if inner is None else -inner
    return None


def _json_path_key(name: str) -> str:
    """Quote a property name if it is not a bare JSON-path identifier."""
    if name.isidentifier():
        return name
    escaped = name.replace('"', '\\"')
    return f'"{escaped}"'


#: The struct one `regexp_extract` produces, holding every captured column.
_PARSE_CAPTURES = "_parse"


def render_parse(op: ir.Parse, prev: str, cols: list[str] | None = None) -> str:
    """``parse Expression with <pattern>`` and ``parse-where``.

    The whole pattern becomes **one** regex with a named group per declared
    column, matched once per row by ``regexp_extract(s, pattern, [names])``,
    which answers a struct. Each column is then a field of that struct with its
    conversion applied.

    Three of DuckDB's behaviours make this an unusually close fit, and all three
    are load-bearing rather than convenient:

    * a **non-match returns the empty string in every field**, which is exactly
      what Kusto gives an unmatched *string* column — measured, `'nomatch'`
      parsed with `"a=" a` yields `''`, not null;
    * RE2's inline ``(?i)``/``(?s)``/``(?m)``/``(?U)`` are Kusto's flags, and
      RE2's bare ``$`` means end-of-*text* (not "before a final newline", the
      way Python and .NET read it), which is what `kind=simple` needs;
    * ``regexp_matches`` over the same pattern gives `parse-where` its
      predicate.

    See :func:`_parse_pattern` for how the pattern is built — the difference
    between `kind=simple` and `kind=regex` lives almost entirely there — and
    :func:`_parse_row_ok` for the all-or-nothing conversion rule, which is the
    part that is not guessable.
    """
    if op.kind not in ("simple", "relaxed", "regex"):
        raise KqlUnsupportedError(
            f"parse kind={op.kind}", hint="expected simple, regex or relaxed"
        )
    if op.kind == "relaxed" and op.drop_unmatched:
        # Kusto refuses this outright — SEM0477, "parse-where: only simple or
        # regex modes are supported" — so accepting it would answer a query a
        # cluster rejects.
        raise KqlUnsupportedError(
            "parse-where kind=relaxed",
            hint="Kusto refuses it too (SEM0477): parse-where supports only "
            "simple and regex",
        )
    _parse_flags(op)

    source = render_expr(op.expression)
    declared = [s for s in op.segments if s.name]
    names = [s.name for s in declared]
    if len(set(names)) != len(names):
        # Kusto refuses a repeated declaration; DuckDB would silently keep one.
        raise KqlUnsupportedError("parse", hint="a column is declared twice")
    _refuse_empty_literal(op)
    _refuse_unanchored_string_column(op)

    pattern = quote_string(_parse_pattern(op))
    if names:
        name_list = ", ".join(quote_string(str(n)) for n in names)
        captures = f"regexp_extract({source}, {pattern}, [{name_list}])"
    else:
        # `regexp_extract` refuses an empty name list, and a pattern that
        # declares nothing is only a filter anyway.
        captures = "NULL"

    ok = _parse_row_ok(op, source, pattern)
    rendered = {
        str(s.name): _parse_column(s, ok) for s in declared
    }
    if cols is not None:
        from ..schema import replacing

        select = [rendered.get(c, quote_ident(c)) for c in cols]
        select += [rendered[n] for n in replacing(cols, list(rendered)) if n not in cols]
    else:
        # Without a schema a declared name may or may not already exist, and
        # `EXCLUDE` errors in the case it does not. `COLUMNS(...)` filters
        # dynamically and is correct either way — but it appends, so a replaced
        # column moves to the end. Same residual divergence as `extend`.
        excluded = ", ".join(quote_string(str(n)) for n in names)
        keep = f"COLUMNS(lambda x: x NOT IN ({excluded}))" if names else "*"
        select = [keep, *rendered.values()]

    inner = f"SELECT *, {captures} AS {quote_ident(_PARSE_CAPTURES)} FROM {prev}"
    sql = f"SELECT {', '.join(select)} FROM ({inner}) AS _p"
    if op.drop_unmatched and ok is not None:
        sql += f" WHERE {ok}"
    return sql


#: Hyphenated, bare, or braced — all three answered on the emulator, and the
#: braces are an **alternation** rather than an optional `\{?…\}?` pair on
#: purpose: under `flags=U` RE2 reads `?` as lazy, the closing brace would be
#: dropped, and `TRY_CAST('{74be…3642' AS UUID)` is null. Alternation is
#: greediness-neutral, so `U` cannot break the pair apart.
_GUID_SHAPE = (
    r"\s*(?:\{[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}"
    r"-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}\}"
    r"|[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}"
    r"-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12})"
)

#: The two date orders are separate branches because the separator picks the
#: order: `2020-01-01` and `02/17/2016 08:40:01` both answer, and
#: `2020/01/01T00:00:00` — the ISO order with slashes — answers **null**. A
#: single `[-/]` branch would accept it and quietly disagree. Years are four
#: digits with `-` and one to four with `/`, also measured (`20-01-01T00:00:00`
#: is null, `1/2/34` is 2034).
_DATETIME_SHAPE = (
    r"\s*(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}/\d{1,4})"
    r"(?:[Tt ]\s*\d{1,2}:\d{1,2}(?::\d{1,2}(?:\.\d*)?)?)?"
    r"(?:[Zz]|[-+]\d{1,2}(?::\d{1,2})?)?"
)

#: `hh:mm[:ss]`, or `d.hh:mm:ss` where the seconds stop being optional.
#: Measured: `00:01` answers, `1.02:03` does not, `1d` and `3` never do — so the
#: suffix forms `totimespan` accepts are not part of the shape.
_TIMESPAN_SHAPE = (
    r"\s*-?(?:\d+\.\d{1,2}:\d{1,2}:\d{1,2}|\d{1,2}:\d{1,2}(?::\d{1,2})?)"
    r"(?:\.\d*)?"
)


#: `name: T` compiles to a **type-shaped** capture, not a wildcard. Measured by
#: putting the column before a `*` — which lets the capture take as much as its
#: shape allows — and reading back what it took:
#:
#:     v: long  over 'v=  12abc'   ->  12     leading space ok, '+ 12' is not
#:     v: real  over 'v=1e3abc'    ->  1.0    the exponent is NOT part of it
#:     v: bool  over 'v=2x'        ->  true   a number counts, 'yes' does not
#:     v: guid  over 'v=74BE…3642x'->  the guid, hyphenated or not
#:
#: This is *why* Kusto refuses `*` after a **string** column and allows it after
#: a typed one (SEM0476): a typed capture knows where to stop on its own, and a
#: string capture only knows "up to the next literal".
_PARSE_TYPE_PATTERNS = {
    "long": r"\s*[-+]?\d+",
    "int": r"\s*[-+]?\d+",
    "int32": r"\s*[-+]?\d+", "int64": r"\s*[-+]?\d+",
    "uint": r"\s*[-+]?\d+", "uint32": r"\s*[-+]?\d+", "uint64": r"\s*[-+]?\d+",
    "ulong": r"\s*[-+]?\d+", "int8": r"\s*[-+]?\d+", "uint8": r"\s*[-+]?\d+",
    "int16": r"\s*[-+]?\d+", "uint16": r"\s*[-+]?\d+",
    # No exponent: `1e3` captured `1`, so `e` terminates the shape.
    "real": r"\s*[-+]?(?:\d+\.?\d*|\.\d+)",
    "double": r"\s*[-+]?(?:\d+\.?\d*|\.\d+)",
    "float": r"\s*[-+]?(?:\d+\.?\d*|\.\d+)",
    "decimal": r"\s*[-+]?(?:\d+\.?\d*|\.\d+)",
    "bool": r"\s*(?:[tT][rR][uU][eE]|[fF][aA][lL][sS][eE]|[-+]?\d+)",
    "boolean": r"\s*(?:[tT][rR][uU][eE]|[fF][aA][lL][sS][eE]|[-+]?\d+)",
    "guid": _GUID_SHAPE,
    "uuid": _GUID_SHAPE,
}


#: `kind=regex` shapes **every** typed column, not only the one before a `*`,
#: and the shapes are not the same ones — see `_PARSE_TYPE_PATTERNS`. Measured
#: by *boundary scan* rather than by guessing: for every way of splitting a
#: value into `<capture><literal>`, ask the emulator whether the pattern still
#: answers, and the splits that do are exactly the prefixes the shape matches.
#:
#: The scan is what makes these exact rather than plausible. Over `27xy` a
#: `long` answers at cuts 1, 2 and 4 and not 3, which is `\s*[-+]?\d+` and
#: nothing else; over `2020-01-01T00:00:00Z` a `datetime` answers at 10, 15, 16,
#: 18, 19 and 20 — so the date alone is enough, minutes may be one digit,
#: seconds are optional, and a bare `:` is not a stopping point.
#:
#: Two differences from the simple-mode table are worth naming, because both
#: are silent if got wrong:
#:
#: * `bool` here is **true/false only** — `q=12` answers null in regex mode and
#:   true in simple;
#: * `real` here has **no leading dot** — `.5` answers null in regex mode and
#:   0.5 in simple.
_PARSE_REGEX_TYPE_PATTERNS = {
    "long": r"\s*[-+]?\d+",
    "int": r"\s*[-+]?\d+",
    "int32": r"\s*[-+]?\d+", "int64": r"\s*[-+]?\d+",
    "uint": r"\s*[-+]?\d+", "uint32": r"\s*[-+]?\d+", "uint64": r"\s*[-+]?\d+",
    "ulong": r"\s*[-+]?\d+", "int8": r"\s*[-+]?\d+", "uint8": r"\s*[-+]?\d+",
    "int16": r"\s*[-+]?\d+", "uint16": r"\s*[-+]?\d+",
    # No bare trailing dot: measured, `1.` before a literal answers null where
    # `1.5` answers 1.5, so the shape stops at `1` and the `.` has to be matched
    # by whatever follows.
    "real": r"\s*[-+]?\d+(?:\.\d+)?",
    "double": r"\s*[-+]?\d+(?:\.\d+)?",
    "float": r"\s*[-+]?\d+(?:\.\d+)?",
    "decimal": r"\s*[-+]?\d+(?:\.\d+)?",
    "bool": r"\s*(?i:true|false)",
    "boolean": r"\s*(?i:true|false)",
    "guid": _GUID_SHAPE,
    "uuid": _GUID_SHAPE,
    "datetime": _DATETIME_SHAPE,
    "date": _DATETIME_SHAPE,
    "timespan": _TIMESPAN_SHAPE,
    "time": _TIMESPAN_SHAPE,
}


def _parse_regex_capture(op: ir.Parse, index: int) -> str:
    """One column's fragment under `kind=regex`: a shape, or a greedy wildcard.

    Greedy and not lazy — measured, `"a" v "c"` over `aXcYc` gives `XcY` in
    regex mode against `X` in simple. `flags=U` inverts it, which is why the
    quantifier is written in its ordinary sense and left to `(?U)`.
    """
    segment = op.segments[index]
    if segment.type in (None, "string", "dynamic"):
        return ".*"
    shape = _PARSE_REGEX_TYPE_PATTERNS.get(str(segment.type))
    if shape is None:
        raise KqlUnsupportedError(
            f"parse kind=regex type:{segment.type}",
            hint="the text this type's capture matches has not been measured; "
            f"known: {sorted(_PARSE_REGEX_TYPE_PATTERNS)}",
        )
    if str(segment.type) in _PARSE_TEMPORAL:
        # The two temporal shapes hold up everywhere the sweep can see them
        # *except* two positions, and in both the emulator stops behaving like a
        # regex engine at all.
        #
        # At the very end of the pattern, with nothing after the column:
        #
        #     'v=2020/01/01T00:00:00'    ->  null
        #     'v=2020/01/01T00:00:00X'   ->  2020-01-01T00:00:00Z
        #
        # A trailing `X` in the *data* cannot make a shape match more, so
        # whatever runs there is not one; three other forms flip the same way
        # (a bare date, `hh:mm` without seconds, and a UTC offset), and a
        # `timespan` in that position answers null for every value tried.
        #
        # Under `flags=U`, where every other shape simply inverts, the temporal
        # ones answer null instead — `02/17/2016 08:40:01` under `U` is null on
        # the emulator and would be `0002-02-17` from a lazily-read shape.
        if _ends_the_pattern(op, index):
            raise KqlUnsupportedError(
                f"parse kind=regex type:{segment.type} at the end of the pattern",
                hint="Kusto's answer here does not follow from the capture — a "
                "trailing character in the data changes it — so put a literal "
                "or a '*' after the column, where the behaviour is measured",
            )
        if op.flags and "U" in op.flags:
            raise KqlUnsupportedError(
                f"parse kind=regex flags=U type:{segment.type}",
                hint=f"`U` inverts every quantifier, but a {segment.type} "
                "capture does not invert with them — it stops answering "
                "altogether, which no lazy reading of a shape reproduces",
            )
    return shape


#: The types whose `kind=regex` capture is only reproducible in the middle of a
#: pattern. See `_parse_regex_capture` for the two positions and why.
_PARSE_TEMPORAL = ("datetime", "date", "timespan", "time")


def _ends_the_pattern(op: ir.Parse, index: int) -> bool:
    """Whether nothing at all follows this column — no literal, no `*`."""
    return index == len(op.segments) - 1 and not op.trailing_star


#: `flags=` letters that map onto an RE2 inline flag with the same meaning. All
#: four were measured to *do* something on the emulator, one flag at a time:
#:
#:     i   "A=5"     "a=" v          ->  '5'  where without it there is no match
#:     s   "a=x\ny"  "a=x." v        ->  'y'  `.` crossed the newline
#:     m   "x\na=1"  "^a=" v         ->  '1'  `^` matched mid-string
#:     U   "y=1,x=2,x=9,"  * "x=" v ","  ->  '9' against '2,x=9'
#:
#: `x` is Kusto's fifth and is refused: RE2 has no ignore-pattern-whitespace
#: mode at all, and DuckDB answers *"invalid perl operator: (?x"*.
_PARSE_FLAGS = "ismU"


def _parse_flags(op: ir.Parse) -> str:
    """The inline flag prefix for the assembled pattern, e.g. ``(?iU)``.

    `U` is the reason this is written inline rather than passed to
    `regexp_extract`'s options argument: DuckDB accepts `i`, `s` and `m` there
    and rejects `U` outright. Inline, RE2 takes all of them.

    And `U` has to be **global**, which is worth stating because it looks like
    it should not be. It swaps the greediness of *everything* in the pattern,
    the `*` skips included — measured on `y=1,x=2,x=9,`:

        parse kind=regex          s with * "x=" v ","   ->  '2,x=9'
        parse kind=regex flags=U  s with * "x=" v ","   ->  '9'

    A greedy skip reached the *last* `x=` under `U`. So the emitter writes
    every quantifier in its ordinary sense and lets one `(?U)` invert the lot,
    rather than trying to emit inverted forms itself.
    """
    if not op.flags:
        return ""
    if op.kind != "regex":
        # SEM0472: "parse: regex flags can be provided only on regex mode".
        raise KqlUnsupportedError(
            f"parse kind={op.kind} flags={op.flags}",
            hint="Kusto refuses flags outside regex mode too (SEM0472)",
        )
    unknown = sorted(set(op.flags) - set(_PARSE_FLAGS))
    if unknown:
        raise KqlUnsupportedError(
            f"parse flags={op.flags}",
            hint=f"unmapped flag(s) {''.join(unknown)!r}; i, s, m and U are "
            "implemented, and RE2 has no equivalent of x",
        )
    # Deduplicated and ordered so the emitted SQL is stable.
    return "(?" + "".join(f for f in _PARSE_FLAGS if f in op.flags) + ")"


def _refuse_empty_literal(op: ir.Parse) -> None:
    """An empty string literal anywhere in the pattern, which Kusto refuses.

    Two columns with nothing between them is the case that matters — written as
    two bare names (`parse s with "t=" t rest`) the grammar catches it first,
    and written with an empty literal (`parse s with "a=" a "" b`) it parses
    cleanly and would translate to two adjacent wildcards whose split is
    undefined: the first takes everything and the second nothing.

    Kusto's own rule is broader and simpler, so it is the one reproduced here —
    measured, every one of these is SEM0476 *"Empty string …"*:

        parse s with "" v
        parse s with "a=" v ""
        parse s with "a=" a "" b
        parse s with * "" v

    A *leading* column, which is the one place an empty literal would be
    natural, is a different production and is refused in `lower` instead.
    """
    for segment in op.segments:
        if segment.literal:
            continue
        raise KqlUnsupportedError(
            "parse: empty string literal in the pattern",
            hint="Kusto refuses it too (SEM0476); with nothing between two "
            "captures there is no defined place for the first to end",
        )


def _refuse_unanchored_string_column(op: ir.Parse) -> None:
    """`*` directly after a **string** column is ambiguous, and Kusto says so.

    Measured: `parse s with "n=" n * "m=" m` answers SEM0476, *"Using '*' after
    string column is ambiguous"*, while the same pattern with `n: long` is fine
    (see `_PARSE_TYPE_PATTERNS` for why). Two lazy wildcards in a row have no
    defined split, so accepting it would be picking an answer rather than
    reproducing one.

    A trailing `*` counts, and so does a string column that simply ends the
    pattern with a `*` after it.
    """
    for index, segment in enumerate(op.segments):
        if segment.name is None or segment.type not in (None, "string"):
            continue
        following = op.segments[index + 1] if index + 1 < len(op.segments) else None
        if (following is not None and following.skip) or (
            following is None and op.trailing_star
        ):
            raise KqlUnsupportedError(
                "parse", hint=f"using '*' after the string column {segment.name!r} "
                "is ambiguous; Kusto refuses it too (SEM0476). Give the column a "
                "type, or anchor it with a literal",
            )


def _parse_capture(op: ir.Parse, index: int) -> str:
    """The regex a declared column compiles to.

    Two policies, because `kind=regex` is not `kind=simple` with a flag on it.

    In **regex** mode every column is a plain regex fragment: a string column is
    `.*` (greedy, unanchored) and a typed column is its **shape**, everywhere in
    the pattern rather than only before a `*`. Measured, `"n=" n: long` over
    `n=27x` answers 27 in regex mode and null in simple.

    In **simple**/**relaxed** mode a string column is `.*?` and relies on the
    next literal — or the end anchor — to stop it, and a typed column carries a
    shape only where a ``*`` follows, the one position with nothing to stop it.
    Everywhere else the shape is not merely unnecessary but *wrong*: measured,
    `"q=" b: bool` over `q=12x` answers null, where a shaped capture would have
    taken `12` and answered true.
    """
    segment = op.segments[index]
    if op.kind == "regex":
        return _parse_regex_capture(op, index)
    if not _followed_by_skip(op, index):
        # Something concrete follows — the next segment's literal, or the end of
        # the input — so a lazy wildcard knows where to stop and no shape is
        # needed even for a typed column. Measured both ways:
        #
        #   relaxed, `"n=" n: long ",m=" m: long` over `n=xx,m=23`  ->  null, 23
        #       the pattern still matched, so the capture was not digits-only;
        #   `"q=" b: bool` over `q=12x`                             ->  null
        #       a *trailing* column takes everything and then fails to convert,
        #       where a shaped one would have taken `12` and answered true.
        #
        # The end anchor that stops the *last* column is on the whole pattern,
        # not here — see `_parse_pattern`, which needs it for a trailing literal
        # as well.
        return ".*?"

    shape = _PARSE_TYPE_PATTERNS.get(str(segment.type))
    if shape is not None:
        if index == len(op.segments) - 1:
            # Before a *trailing* `*` the shape is **optional**, which is only
            # observable in `kind=relaxed`: measured, `"p|" a: string "-q|"
            # b: long *` over `p|1-q|xx` answers `('1', null)` relaxed, where a
            # required shape would have failed the match and blanked `a` too.
            # (Under `simple` the all-or-nothing rule blanks `a` either way, so
            # the two spellings are indistinguishable there.)
            return f"(?:{shape})?"
        return shape
    # A string column here is refused by `_refuse_unanchored_string_column`,
    # which runs first and shares this position test.
    raise KqlUnsupportedError(
        f"parse type:{segment.type} before '*'",
        hint=f"the text a {segment.type} column matches has not been measured, "
        "so it can only be used where a literal or the end of the pattern "
        "follows it",
    )


def _followed_by_skip(op: ir.Parse, index: int) -> bool:
    """Whether a `*` comes directly after this segment's column.

    The only position where a capture has nothing to stop it: a following
    literal anchors it, the end of the pattern anchors it, and a `*` does
    neither. It is exactly where a typed column needs its shape and where a
    string column is ambiguous enough that Kusto refuses it.
    """
    if index + 1 < len(op.segments):
        return op.segments[index + 1].skip
    return op.trailing_star


def _parse_pattern(op: ir.Parse) -> str:
    """The whole pattern as one regex.

    Four pieces, and the mode changes three of them:

    ==============  =========================  ==========================
    piece           `simple` / `relaxed`       `regex`
    ==============  =========================  ==========================
    a literal       escaped — matched as text  the user's own regex
    a `*` skip      ``.*?``                    ``.*?``
    a string column ``.*?`` — lazy             ``.*`` — greedy
    the whole thing anchored at end-of-text    unanchored
    ==============  =========================  ==========================

    The **end anchor** is the one that is easy to miss, because it only shows
    when the pattern ends with a *literal* rather than a column. Measured, and
    the same in `simple` and `relaxed`:

        'aXcYc'       parse s with "a" v "c"      ->  'XcY'   not 'X'
        'abcbd'       parse s with "a" v "b"      ->  ''      no match at all
        'k=1,k=2,end' parse s with "k=" v ","     ->  ''      no match at all
        'aXc' + \\n    parse s with "a" v "c"      ->  ''      \\n is not consumed

    A lazy capture with nothing after it stops at the first `c`; Kusto's stops
    at the last, because the whole pattern has to reach the end of the input.
    The last line is why the anchor is RE2's bare ``$`` and not Python's or
    .NET's: those match *before* a final newline, RE2's means end of text.

    `kind=regex` is not anchored — the same four inputs give `'XcY'`, `'bc'`,
    `'1,k=2'` and `'X'` — and its columns are greedy rather than lazy, which
    `flags=U` then inverts wholesale. See :func:`_parse_flags`.
    """
    out = [_parse_flags(op)]
    for index, segment in enumerate(op.segments):
        if segment.skip:
            # `.*?` and not `.*`: measured, `* "x=" v ","` over `y=1,x=2,x=9,`
            # stops at the *first* `x=`. Under `(?U)` RE2 reads this as greedy,
            # which is exactly what Kusto's `flags=U` does to the skip too.
            out.append(".*?")
        out.append(
            neutralise_groups(segment.literal)
            if op.kind == "regex"
            else re.escape(segment.literal)
        )
        if segment.name:
            out.append(f"(?P<{segment.name}>{_parse_capture(op, index)})")
    if op.trailing_star:
        out.append(".*?")
    if op.kind != "regex":
        out.append("$")
    return "".join(out)


def _parse_row_ok(op: ir.Parse, source: str, pattern: str) -> str | None:
    """Whether the row matched **and** every declared conversion succeeded.

    `kind=simple` is **all-or-nothing**, which a two-column example cannot show
    and three columns can. Measured:

        datatable(s:string)['a=1,b=2,c=zz,d=4']
        | parse s with "a=" a: long ",b=" b ",c=" c: long ",d=" d
            ->  a=null  b=''  c=null  d=''

    `a=1` converts perfectly well and is blanked anyway. An **empty** capture
    into a typed column counts as a failure too — `'a=,b=2'` blanks the row —
    so there is no "empty is not a failure" exception to carve out.

    `parse-where` is then exactly this predicate in a `WHERE`.

    ``kind=relaxed`` is the *absence* of all this: each column converts on its
    own, which is what the raw expressions already do — an unmatched capture is
    `''` from `regexp_extract` and a failed `TRY_CAST` is null. So relaxed needs
    no predicate at all, and returns ``None``.
    """
    if op.kind == "relaxed":
        return None
    tests = [f"regexp_matches({source}, {pattern})"]
    tests += [
        f"{_parse_convert(s)} IS NOT NULL" for s in op.segments if s.name and s.type
    ]
    return "(" + " AND ".join(tests) + ")"


def _parse_column(segment: ir.ParseSegment, ok: str | None) -> str:
    """One output column: the captured text, converted, blanked if the row failed."""
    value = _parse_convert(segment)
    name = quote_ident(str(segment.name))
    if ok is None:  # relaxed — every column stands alone
        return f"{value} AS {name}"
    # A string column that did not match is `''`, which is what `regexp_extract`
    # already returns for an unmatched pattern; a typed one is null.
    blank = "''" if segment.type in (None, "string") else "NULL"
    return f"CASE WHEN {ok} THEN {value} ELSE {blank} END AS {name}"


def _kql_bool_from_text(text: str) -> str:
    """KQL's `bool` conversion **from text**, which DuckDB's cast is not.

    Measured, and wrong in both directions if taken from `TRY_CAST(… AS
    BOOLEAN)`:

    * DuckDB is too **generous** — it accepts `yes`, `no`, `y`, `n`, `t`, `f`,
      all of which Kusto answers null for;
    * DuckDB is too **strict** — Kusto reads an integer, so `'2'`, `'-1'`,
      `'+1'` and `'0002'` are all true and `'0'` is false, where the cast
      refuses anything but `0`/`1`.

    Only *integer* text converts: `'1.5'` and `'0.0'` are **null**, not true.
    That is why the integer branch is a shape test and not `TRY_CAST(… AS
    BIGINT)`, which rounds `'1.5'` to 2 and would answer true.

    Whitespace is trimmed, tabs included — `'\\ttrue'` is true on a cluster.
    Hence `regexp_replace` rather than `trim`, whose default character set is
    spaces only; `trim('\\ttrue')` is unchanged and casts to null.

    Takes rendered SQL of unknown type, so it casts to VARCHAR itself: every
    branch of a `CASE` has to **bind** even when it never runs, and
    `regexp_matches` has no non-VARCHAR overload.
    """
    as_text = f"CAST({text} AS VARCHAR)"
    trimmed = f"regexp_replace({as_text}, '^\\s+|\\s+$', '', 'g')"
    return (
        f"CASE WHEN regexp_matches({as_text}, '^\\s*[-+]?\\d+\\s*$') "
        f"THEN TRY_CAST({trimmed} AS BIGINT) <> 0 "
        f"WHEN regexp_matches({as_text}, '(?i)^\\s*(true|false)\\s*$') "
        f"THEN TRY_CAST({trimmed} AS BOOLEAN) END"
    )


def _parse_convert(segment: ir.ParseSegment) -> str:
    """The captured text under `name: T`, or the text itself for a bare name."""
    captured = f"{quote_ident(_PARSE_CAPTURES)}.{quote_ident(str(segment.name))}"
    if segment.type is None:
        return captured
    duck = TYPE_MAP.get(segment.type)
    if duck is None:
        raise KqlUnsupportedError(
            f"parse type:{segment.type}", hint=f"known: {sorted(TYPE_MAP)}"
        )
    # Reuse the conversion the `to<T>()` functions use rather than a bare cast.
    # Not tidiness: KQL accepts date formats DuckDB's own cast does not, and the
    # corpus depends on it — `releaseTime: date` over `02/17/2016 08:40:01` is
    # MM/DD/YYYY, which `TRY_CAST(... AS TIMESTAMPTZ)` rejects and
    # `_TODATETIME`'s format list handles. A bare cast made the conversion fail,
    # which under the all-or-nothing rule blanked the entire row.
    if duck == "TIMESTAMP":
        return f"({_TODATETIME.format(captured)})"
    if duck == "INTERVAL":
        return f"({_TOTIMESPAN.format(captured)})"
    if duck == "BOOLEAN":
        return _kql_bool_from_text(captured)
    if duck in ("BIGINT", "INTEGER"):
        # Measured: `tolong('1.5')` is **null** in Kusto, and `'.5'` and `'1e3'`
        # are too — only integer text converts. DuckDB's `TRY_CAST(… AS BIGINT)`
        # *rounds*, answering 2, 1 and 1000, so the shape test is what keeps
        # them null. (`tolong` itself has the same divergence and cannot be
        # fixed the same way: it must also serve a numeric argument, where
        # `tolong(1.5)` really is 2. See docs/column-types-proposal.md.)
        return (
            f"CASE WHEN regexp_matches({captured}, '^\\s*[-+]?\\d+\\s*$') "
            f"THEN TRY_CAST({captured} AS {duck}) END"
        )
    if duck.startswith("DECIMAL"):
        # `todecimal` has no mapping either, and the reason is the same: DuckDB
        # renders DECIMAL(38,9) as `1.000000000` where Kusto renders `1`.
        raise KqlUnsupportedError(
            "parse type:decimal",
            hint="DuckDB's DECIMAL keeps its scale in the rendered value "
            "(1.000000000, not 1); `todecimal` is unmapped for the same reason",
        )
    # R1 — a conversion that cannot parse is null, never an error.
    return f"TRY_CAST({captured} AS {duck})"


def render_mv_expand(op: ir.MvExpand, prev: str, cols: list[str] | None = None) -> str:
    """``mv-expand [kind=] col [to typeof(T)][, …] [limit N]``.

    Three shapes for one column, all measured on the emulator:

    * an **array** expands to one row per element;
    * an **object** expands to one row per key, each a single-key bag —
      ``{"a":1,"b":2}`` becomes two rows, not one;
    * a **null** yields one row carrying null, while an **empty array** yields
      *no* rows at all.

    Several columns expand in **lockstep**, not as a cross product: the row
    count is the longest list's and the shorter ones pad with null. DuckDB's
    own rule for several ``UNNEST``s in one select list is exactly that,
    including both edges — an empty list beside a one-element list gives one
    row with null, and all-empty gives none — so the zip needs no arithmetic.

    The **column shape** follows `extend`'s rule, which is not what the operator
    looks like it does. Measured on ``datatable(id, a, b)``:

        mv-expand a       -> id, a, b     the expansion replaces `a` in place
        mv-expand x = a   -> id, a, b, x  a NEW column; `a` keeps the whole array
        mv-expand b = a   -> id, a, b     `b` is replaced in place, `a` kept

    So the alias names an *output* column that replaces a same-named input and
    is appended otherwise — the source column only disappears when it happens to
    be the target. Rendering as ``* EXCLUDE (a), UNNEST(...) AS a`` got both
    halves wrong: it moved the expanded column to the end (column order is
    user-visible, R1) and it dropped `a` under an alias.

    Writing the list out needs the incoming columns, and the two branches below
    differ in what they risk without them. The ``EXCLUDE`` fallback is only
    reached for a **same-name** expansion, where the worst case is position —
    `extend`'s documented residue. Anything with an alias or a
    ``with_itemindex=`` name never reaches it: :func:`_mv_expand_needs_columns`
    raises first, because there the fallback would emit two columns of the same
    name and answer with the stale one.
    """
    from ..schema import disambiguate, mv_expand_output_columns

    rendered = {t: _mv_expand_unnest(op, t) for t in op.targets}
    names = {t: t.name or t.column for t in op.targets}

    if cols is None:
        replaced = [
            quote_ident(t.column) for t in op.targets if names[t] == t.column
        ]
        star = f"* EXCLUDE ({', '.join(replaced)})" if replaced else "*"
        select = [star, *rendered.values()]
        index_name = op.item_index
    else:
        by_name = {names[t]: sql for t, sql in rendered.items()}
        select = [by_name.get(c, quote_ident(c)) for c in cols]
        select += [sql for name, sql in by_name.items() if name not in cols]
        index_name = (
            disambiguate(op.item_index, mv_expand_output_columns(op, cols)[:-1])
            if op.item_index
            else None
        )

    if index_name:
        # The index list has to be as long as the LONGEST expanded list, since
        # that is how many rows the zip produces. Clamping it to at least one —
        # which an earlier version did — gave an empty array one row carrying
        # null instead of the no rows Kusto answers.
        longest = f"greatest({', '.join(_mv_expand_length(t) for t in op.targets)})"
        length = longest if len(op.targets) > 1 else _mv_expand_length(op.targets[0])
        if op.limit is not None:
            length = f"least({length}, CAST({max(op.limit, 0)} AS BIGINT))"
        select.append(
            f"UNNEST(generate_series(CAST(0 AS BIGINT), {length} - 1)) "
            f"AS {quote_ident(index_name)}"
        )
    return f"SELECT {', '.join(select)} FROM {prev}"


def _mv_expand_elements(op: ir.MvExpand, target: ir.MvExpandTarget) -> str:
    """The JSON list one target expands into, before ``UNNEST``.

    A null or a scalar becomes a one-element list, which is what gives the
    measured "a null yields one row carrying null" while an empty array yields
    none — `json_array(NULL)` is `[null]`, not `[]`.
    """
    col = quote_ident(target.column)
    k = lambdas.parameter("k", col)
    # `kind=array` / `bagexpansion=array`: a bag becomes two-element
    # `[key, value]` arrays rather than single-key bags. Measured to leave a
    # plain array alone.
    pair = "json_array" if op.array_expansion else "json_object"
    bag = (
        f"list_transform(json_keys({col}), "
        f"lambda {k}: {pair}({k}, json_extract({col}, '$.\"' || {k} || '\"')))"
    )
    elements = (
        f"CAST(CASE json_type({col}) "
        f"WHEN 'ARRAY' THEN json_extract({col}, '$[*]') "
        f"WHEN 'OBJECT' THEN {bag} "
        f"ELSE json_array({col}) END AS JSON[])"
    )
    if op.limit is not None:
        # `limit N` caps the rows *per input row*, so it truncates each list
        # before the zip rather than the result afterwards. `limit 0` answers
        # no rows, and `list_slice(l, 1, 0)` is `[]`.
        elements = f"list_slice({elements}, 1, {max(op.limit, 0)})"
    return elements


def _mv_expand_unnest(op: ir.MvExpand, target: ir.MvExpandTarget) -> str:
    out = quote_ident(target.name or target.column)
    value = f"UNNEST({_mv_expand_elements(op, target)})"
    if target.to_type is not None:
        value = _mv_expand_convert(value, target.to_type)
    return f"{value} AS {out}"


def _mv_expand_length(target: ir.MvExpandTarget) -> str:
    col = quote_ident(target.column)
    return (
        f"CASE json_type({col}) "
        f"WHEN 'ARRAY' THEN CAST(json_array_length({col}) AS BIGINT) "
        f"WHEN 'OBJECT' THEN CAST(json_array_length(json_keys({col})) AS BIGINT) "
        f"ELSE CAST(1 AS BIGINT) END"
    )


#: `to typeof(T)` -> the JSON types T accepts, and the DuckDB type to cast to.
#: Measured element by element, and it is a **conversion** rather than a
#: declaration: `'2' to typeof(long)` is null, because a JSON string is not a
#: number there, and `2.5 to typeof(bool)` is null while `2` is true.
_MV_EXPAND_CONVERSIONS: dict[str, tuple[tuple[str, ...], str]] = {
    "long": (("UBIGINT", "BIGINT", "DOUBLE"), "BIGINT"),
    "int": (("UBIGINT", "BIGINT", "DOUBLE"), "INTEGER"),
    "real": (("UBIGINT", "BIGINT", "DOUBLE"), "DOUBLE"),
    "double": (("UBIGINT", "BIGINT", "DOUBLE"), "DOUBLE"),
    "bool": (("BOOLEAN", "UBIGINT", "BIGINT"), "BOOLEAN"),
    "boolean": (("BOOLEAN", "UBIGINT", "BIGINT"), "BOOLEAN"),
    "datetime": (("VARCHAR",), "TIMESTAMP"),
    "guid": (("VARCHAR",), "UUID"),
}


def _mv_expand_convert(value: str, to_type: str) -> str:
    """``to typeof(T)`` over one expanded element.

    Not a cast of the JSON text — that would convert far too much. Measured:

        [1, 2.5, -2.5, '2020-01-01T00:00:00Z', true, null] to typeof(long)
            -> 1, 2, -2, null, null, null

    So a number converts (truncating **toward zero**, not flooring: -2.5 is
    -2), and a JSON string does not. `to typeof(bool)` takes a JSON boolean or
    a whole number — `2` is true, `2.5` is null. `to typeof(datetime)` and
    `to typeof(guid)` are the mirror image, taking only a string.

    `timespan` and `decimal` are refused: every input tried, `'1.00:00:00'`
    included, came back null there, so there is no rule to reproduce — and
    answering null for everything would look like a working conversion.
    """
    if to_type == "string":
        # Exactly R17's conversion, and this is where it was measured from:
        # `null to typeof(string)` is `''`, not null.
        return _unwrap_json_scalar(value)
    if to_type == "dynamic":
        return value
    conversion = _MV_EXPAND_CONVERSIONS.get(to_type)
    if conversion is None:
        raise KqlUnsupportedError(
            f"mv-expand to typeof({to_type})",
            hint="every input tried converts to null there, so there is no "
            "measured rule to reproduce",
        )
    accepted, duck_type = conversion
    kinds = ", ".join(f"'{k}'" for k in accepted)
    if duck_type == "BOOLEAN":
        # A JSON boolean is itself; a whole number is "not zero". Rendered as
        # `<> 0` rather than a cast because DuckDB's VARCHAR -> BOOLEAN accepts
        # only '1'/'0'/'true'/'false' and answers null for 2, where Kusto says
        # true. The `= trunc` test is what keeps 2.5 null.
        return (
            f"CASE WHEN json_type({value}) = 'BOOLEAN' THEN CAST({value} AS BOOLEAN) "
            f"WHEN json_type({value}) IN ({kinds}) THEN "
            f"TRY_CAST({value} AS DOUBLE) <> 0 END"
        )
    if duck_type in ("BIGINT", "INTEGER"):
        # Truncation toward zero, which `trunc` does and a cast does not:
        # DuckDB rounds -2.5 to -3 (half away from zero), Kusto answers -2.
        return (
            f"CASE WHEN json_type({value}) IN ({kinds}) THEN "
            f"TRY_CAST(trunc(TRY_CAST({value} AS DOUBLE)) AS {duck_type}) END"
        )
    if duck_type == "TIMESTAMP":
        # R8 — via TIMESTAMPTZ so a trailing `Z` or an offset is resolved
        # rather than silently kept as a local wall time.
        return (
            f"CASE WHEN json_type({value}) IN ({kinds}) THEN "
            f"TRY_CAST({_unwrap_json_scalar(value)} AS TIMESTAMPTZ) "
            f"AT TIME ZONE 'UTC' END"
        )
    return (
        f"CASE WHEN json_type({value}) IN ({kinds}) THEN "
        f"TRY_CAST({_unwrap_json_scalar(value)} AS {duck_type}) END"
    )


def render_kql_tostring(node: ir.Expr) -> str:
    """``tostring(x)`` using **KQL's** spelling, not SQL's.

    Four cases differ from a plain CAST, all measured on the emulator:

    * a **datetime** is ``2020-01-01T00:00:00.0000000Z`` — ISO 8601 with seven
      fractional digits and a ``Z``, not ``2020-01-01 00:00:00``;
    * a **bool** is ``True``/``False`` (.NET capitalisation), not ``true``;
    * a **dynamic string** is the string itself, not its quoted JSON form, and
      a **dynamic null** is the empty string;
    * **null is the empty string, for every type**. `tostring` is total in KQL:
      ``isnull(tostring(int(null)))`` is false and ``strlen`` of it is 0,
      measured for bool/int/long/real/datetime/timespan/guid/dynamic alike.
      That is what the outer ``coalesce`` is for, and it is why `strcat` needs
      no null handling of its own.

    This matters beyond formatting: ``hash_md5()`` hashes the string form, so
    the wrong spelling produces a wrong digest with no error at all. And it is
    where `mv-expand` lands: every expanded element is a dynamic, so
    ``strlen(tostring(s))`` answered **3** for ``'x'`` where Kusto says 1.

    **The dispatch is by run-time `typeof`, not by static inspection of the
    IR.** It used to be static — an allow-list of bool-valued operators and one
    of datetime-valued functions — and the allow-list was wrong twice over. It
    missed most of the ways to spell a bool (``tostring(x has 'a')`` gave
    ``'false'``), and, worse, a bare **column** carries no static type here at
    all, so a `bool` column stringified as ``'true'`` and a `datetime` column
    as ``'2020-01-02 03:04:05.6'``. Both are wrong answers on ordinary log
    data, and both are invisible: the result is still a plausible string. A
    `typeof` guard cannot have that hole — DuckDB knows the type at execution
    — and it keeps a genuine VARCHAR holding the text ``"q"`` intact rather
    than unwrapping it to ``q``.

    The branches must **bind** for every operand type, not just the one they
    fire on, because DuckDB binds all of them: hence the CAST inside the
    `strftime`, and the bool branch comparing the VARCHAR form rather than
    testing the operand as a condition.

    The two static shortcuts that remain are size, not semantics. A statically
    known dynamic or datetime skips the dispatch because the operand is
    substituted once instead of five times, and ``datetime('...')`` renders as
    a multi-line `try_strptime` list that is unreadable repeated.
    """
    if _is_dynamic_expr(node):
        return _unwrap_json_scalar(render_expr(node))

    rendered = render_expr(node)
    if _is_datetime_expr(node):
        return f"coalesce({_kql_datetime_text(rendered)}, '')"
    return (
        f"coalesce(CASE typeof({rendered})"
        f" WHEN 'JSON' THEN {rendered} ->> '$'"
        f" WHEN 'BOOLEAN' THEN CASE CAST({rendered} AS VARCHAR)"
        f" WHEN 'true' THEN 'True' WHEN 'false' THEN 'False' END"
        f" WHEN 'TIMESTAMP' THEN {_kql_datetime_text(f'CAST({rendered} AS TIMESTAMP)')}"
        f" WHEN 'INTERVAL' THEN {_kql_timespan_text(f'CAST({rendered} AS INTERVAL)')}"
        # Measured: a NaN is `NaN` in Kusto; DuckDB writes `nan`, or `-nan`
        # when the sign bit is set, as `bin(1.0, real(+inf))` leaves it.
        f" WHEN 'DOUBLE' THEN CASE CAST({rendered} AS VARCHAR)"
        f" WHEN 'nan' THEN 'NaN' WHEN '-nan' THEN 'NaN' ELSE CAST({rendered} AS VARCHAR) END"
        f" ELSE CAST({rendered} AS VARCHAR) END, '')"
    )


def _kql_timespan_text(rendered: str) -> str:
    """An INTERVAL as KQL prints it: ``[-][d.]hh:mm:ss[.fffffff]``.

    Measured: `1.00:00:00`, `-02:00:00`, `00:00:01.5000000`, `-1.12:00:00`,
    `100.00:00:00` — the day part only when there is one, the fraction only
    when it is not zero, and then always seven digits. DuckDB's own spelling is
    `1 day` and `02:03:04.5`, which `tostring`, `strcat` and `pack_array` all
    answered. The seventh digit is always `0`: DuckDB keeps microseconds.

    The microsecond count is bound once through a one-element list, rather than
    substituting *rendered* into each of the eight places it is read.
    """
    a = "abs(_us)"
    return lambdas.bind_once(
        f"epoch_us({rendered})",
        "_us",
        f"CASE WHEN _us < 0 THEN '-' ELSE '' END"
        f" || CASE WHEN {a} >= 86400000000 THEN CAST({a} // 86400000000 AS VARCHAR) || '.'"
        f" ELSE '' END"
        f" || lpad(CAST({a} // 3600000000 % 24 AS VARCHAR), 2, '0')"
        f" || ':' || lpad(CAST({a} // 60000000 % 60 AS VARCHAR), 2, '0')"
        f" || ':' || lpad(CAST({a} // 1000000 % 60 AS VARCHAR), 2, '0')"
        f" || CASE WHEN {a} % 1000000 <> 0"
        f" THEN '.' || lpad(CAST({a} % 1000000 AS VARCHAR), 6, '0') || '0' ELSE '' END",
    )


def _kql_datetime_text(rendered: str) -> str:
    """A TIMESTAMP as KQL prints it: ``2020-01-02T03:04:05.6000000Z``.

    ``%f`` is microseconds (6 digits); KQL prints 100ns ticks (7), and the
    seventh is always 0 because DuckDB stores microseconds. Sub-microsecond
    input is therefore truncated, not rounded — see docs/TRANSLATION.md §2.
    """
    return f"(strftime({rendered}, '%Y-%m-%dT%H:%M:%S.%f') || '0Z')"


def _unwrap_json_scalar(rendered: str) -> str:
    """A `dynamic` as KQL spells it: the value, not its JSON encoding.

    Measured against the emulator, `strlen` included so it is the value and not
    the display being pinned:

        tostring(dynamic('x'))      -> 'x'        (1, not 3)
        tostring(dynamic(null))     -> ''         (0, and isnull is FALSE)
        tostring(dynamic(1))        -> '1'
        tostring(dynamic([1,2]))    -> '[1,2]'
        tostring(dynamic({'a':1}))  -> '{"a":1}'

    So only a JSON *string* unwraps and a JSON *null* becomes empty; a
    composite keeps its JSON text, which DuckDB already spells the same way.

    DuckDB's ``->> '$'`` happens to be exactly that rule already — it unquotes a
    string and leaves every other form as its JSON text — with one hole: it
    returns SQL NULL for a JSON null, where KQL returns the empty string. So the
    whole conversion is one ``coalesce``. It is worth having as its own function
    anyway: it is emitted twice per guarded operand, and the reason `''` is
    right rather than null is the surprising part.
    """
    return f"coalesce({rendered} ->> '$', '')"


#: Functions whose result is a datetime, for static type reasoning.
_DATETIME_RETURNING = frozenset(
    {"todatetime", "datetime", "now", "ago", "startofday", "startofmonth",
     "startofyear", "startofweek", "endofday", "endofmonth", "endofyear"}
)


#: Functions whose result is a real. Deliberately short: the only thing this
#: decides is whether `/` may keep SQL's float division, and a *wrong* claim
#: here silently turns integer division back into 3.5. Anything not listed
#: falls through to `//`, which is correct for both integers and floats.
_REAL_RETURNING = frozenset({"todouble", "toreal"})


def _is_real_expr(node: ir.Expr) -> bool:
    """Whether an expression is statically known **not** to be an integer."""
    if isinstance(node, (ir.Literal, ir.Parameter)):
        return node.kind in ("real", "decimal")
    if isinstance(node, ir.FunctionCall):
        return node.name.lower() in _REAL_RETURNING
    if isinstance(node, ir.UnaryOp):
        return _is_real_expr(node.operand)
    if isinstance(node, ir.BinaryOp) and node.op in ("+", "-", "*", "/"):
        # Arithmetic with a real operand yields a real, in KQL as in SQL. This
        # is what carries `1.0` through to the division in `1.0 * x / y` — the
        # idiom the docs use to force float division, and the one place a
        # zero divisor has to produce Infinity rather than null.
        return _is_real_expr(node.left) or _is_real_expr(node.right)
    return False


def _is_datetime_expr(node: ir.Expr) -> bool:
    if isinstance(node, (ir.Literal, ir.Parameter)):
        return node.kind == "datetime"
    if isinstance(node, ir.FunctionCall):
        return node.name.lower() in _DATETIME_RETURNING
    return False


# ---------------------------------------------------------------------------
# Functions whose shape a template cannot express
# ---------------------------------------------------------------------------


#: Literal kind -> the family a conditional's branches must agree on. Absent
#: means "no static claim": `dynamic` is KQL's universal branch type, a `null`
#: literal carries no type here (`long(null)` lowers to kind `null`), and a
#: column or a call is simply unknown.
#:
#: `int` and `long` share a family — measured, `iff(1>0, int(3), 5)` answers 3.
#: `real` does **not** join them: `coalesce(5, 1.5)` is SEM0525 on a cluster,
#: which is stricter than SQL and stricter than it looks.
_BRANCH_FAMILIES = {
    "int": "int", "long": "int", "real": "real", "string": "string",
    "bool": "bool", "datetime": "datetime", "timespan": "timespan",
}


def _refuse_mixed_branch_types(fn: str, branches: list[ir.Expr]) -> None:
    """Kusto requires a conditional's branches to be **one** type.

    `case(1>0, "positive", 5)` is SEM0525 there; here it reached DuckDB, which
    tried to make the branches agree and raised
    ``Could not convert string 'positive' to INT64`` — a message about SQL
    types, naming a value the caller can see but not a rule they broke.

    Only *literal* branches are judged, so this stops the leak without
    inventing a type system: two literals of different families cannot be what
    Kusto accepts, and everything else stays unclaimed. A column-typed branch
    still leaks, which is the residue `docs/column-types-proposal.md` covers —
    but it is now the uncommon case rather than the first one anybody hits.
    """
    families: dict[str, str] = {}
    for branch in branches:
        if isinstance(branch, ir.Literal):
            family = _BRANCH_FAMILIES.get(branch.kind)
            if family is not None:
                families.setdefault(family, branch.kind)
    if len(families) > 1:
        spelled = ", ".join(sorted(families.values()))
        raise KqlUnsupportedError(
            f"{fn}:mixed-types",
            hint=f"every branch must be the same type; got {spelled}. Kusto "
            "refuses this (SEM0525) — convert one branch with tostring(), "
            "tolong() or similar to say which type is meant",
        )


def _render_case(node: ir.FunctionCall) -> str:
    """``case(pred, value, pred, value, ..., else)`` — variadic CASE WHEN."""
    args = [render_expr(a) for a in node.args]
    if len(args) < 3 or len(args) % 2 == 0:
        raise KqlUnsupportedError(
            "case", hint="expects alternating predicate/value pairs plus an else"
        )
    _refuse_mixed_branch_types("case", [*node.args[1::2], node.args[-1]])
    parts = [f"WHEN {args[i]} THEN {args[i + 1]}" for i in range(0, len(args) - 1, 2)]
    return f"CASE {' '.join(parts)} ELSE {args[-1]} END"


def _render_strcat(node: ir.FunctionCall) -> str:
    """``strcat(a, b, …)`` — every argument in **KQL's** string form.

    Not DuckDB's `concat` over the raw values. Measured,
    `strcat('a', 1, true, dynamic([1,2]))` is `a1True[1,2]`: the bool is .NET's
    `True`, a datetime is `2020-01-02T00:00:00.0000000Z`, and a dynamic string
    is unquoted. Concatenating the raw values got the last two wrong — silently,
    since the answer is still a plausible string.

    A **null** argument contributes the empty string, measured: `strcat('a',
    dynamic(null), 'b')` is `ab` with length 2. No handling needed here —
    `render_kql_tostring` is total and never yields SQL NULL.
    """
    return f"concat({', '.join(render_kql_tostring(a) for a in node.args)})"


def _render_strcat_array(node: ir.FunctionCall) -> str:
    """``strcat_array(array, delimiter)`` — the elements' string forms, joined.

    Measured: a string element is unquoted, a bool is the JSON ``true`` (not
    .NET's ``True``), a null is the empty string, a nested object or array is
    its compact JSON, and a value that is no array is stringified whole —
    `strcat_array(dynamic("abc"), "-")` is `abc`. The delimiter is read as a
    string: `strcat_array(dynamic(["a","b"]), 5)` is `a5b`.
    """
    if len(node.args) != 2:
        raise KqlUnsupportedError("function:strcat_array", hint="takes 2 arguments")
    # `to_json`, not a CAST: a CAST re-parses a native string list as JSON text.
    array = f"to_json({render_expr(node.args[0])})"
    delimiter = render_kql_tostring(node.args[1])
    # TRY_CAST although only an array reaches it: DuckDB 2.0 evaluates
    # `array_to_string` of a *constant* while binding, guard or no guard, so
    # `strcat_array(dynamic("abc"), "-")` raised "Expected ARRAY" there.
    elements = (
        f"list_transform(TRY_CAST({array} AS JSON[]), lambda _sa: coalesce(_sa ->> '$', ''))"
    )
    return (
        f"CASE WHEN json_type({array}) = 'ARRAY' "
        f"THEN array_to_string({elements}, {delimiter}) "
        f"ELSE coalesce({array} ->> '$', '') END"
    )


def _render_strcat_delim(node: ir.FunctionCall) -> str:
    """``strcat_delim(delim, a, b, …)`` — as `strcat`, joined by *delim*.

    `render_kql_tostring`'s totality is load-bearing here, not just tidy:
    DuckDB's `concat_ws` **skips** a NULL argument, so
    `strcat_delim('-', 'a', dynamic(null), 'b')` would come back as `a-b` where
    Kusto measures `a--b` — the empty value keeps its slot.
    """
    if not node.args:
        raise KqlUnsupportedError("strcat_delim", hint="expects a delimiter")
    delim, *rest = node.args
    joined = ", ".join(render_kql_tostring(a) for a in rest)
    return f"concat_ws({render_kql_tostring(delim)}, {joined})"


def _render_substring(node: ir.FunctionCall) -> str:
    """``substring(source, start [, length])`` — 0-based, clamping, R11.

    Every rule measured on the emulator, and none of them is SQL's:

        ('abcdefg', 1, 3)  -> 'bcd'     0-based, not 1-based
        ('abcdefg', 10, 3) -> ''        past the end clamps to empty
        ('abcdefg', 5, 10) -> 'fg'      an over-long length clamps
        ('abcdefg', 1, -1) -> ''        a negative length is empty
        ('abcdefg', -3, 2) -> 'ef'      a negative start counts from the END
        ('abc', -10)       -> ''        ...and reaching past the start is EMPTY

    That last pair is the trap. A negative start is not clamped to zero — going
    back further than the string is long gives nothing, where clamping would
    give the whole string. So the offset is resolved here and only a
    non-negative index is ever handed to DuckDB, whose own negative-start
    handling pairs the length differently again.

    Character-oriented throughout: `substring('héllo', 1, 3)` is 'éll' (R11).
    """
    if len(node.args) not in (2, 3):
        raise KqlUnsupportedError(
            "substring", hint="expects (source, start) or (source, start, length)"
        )
    source = _render_arg("substring", 0, node.args[0])
    start = render_expr(node.args[1])
    # `start` is repeated, so a volatile expression would be evaluated twice.
    # Every KQL function that could be volatile here (`rand`) returns a real,
    # which is not a legal index, so this cannot change an answer.
    offset = f"(CASE WHEN {start} < 0 THEN length({source}) + {start} ELSE {start} END)"
    if len(node.args) == 2:
        taken = f"substring({source}, {offset} + 1)"
    else:
        # A negative length clamps to zero rather than counting backwards, and
        # a **null** one propagates. Not `greatest(len, 0)`, whose DuckDB answer
        # for null is 0 — that turned a null length into `''`.
        #
        # Both indices propagate, and pinning that took measuring the right
        # path. Kusto's constant folder and its row engine **disagree** here:
        #
        #   print x = substring('abcdefg', long(null))              -> 'abcdefg'
        #   datatable(s:string)['abcdefg'] | project substring(s, long(null))
        #                                                           -> null
        #
        # ...and the same split for a null length. `print` reads a null index as
        # 0; the row engine propagates, `isnull` true and `strlen` null. The row
        # engine is the one that runs over data, and it agrees with R4, so it is
        # the one reproduced. A review that measured only `print` concluded the
        # opposite and asked for `coalesce(start, 0)`; that would have matched
        # the folded shape and broken every tabular query.
        length = render_expr(node.args[2])
        clamped = f"(CASE WHEN {length} < 0 THEN 0 ELSE {length} END)"
        taken = f"substring({source}, {offset} + 1, {clamped})"
    return f"(CASE WHEN {offset} < 0 THEN '' ELSE {taken} END)"


def _render_countof(node: ir.FunctionCall) -> str:
    """``countof(text, search [, kind])`` — occurrences, not characters.

    The default kind is ``normal`` (a plain substring); ``regex`` switches to a
    pattern. **The two modes differ on overlap**, which is the trap: measured,

        countof("aaaa", "aa")            -> 3     normal, OVERLAPPING
        countof("aaaa", "aa", "regex")   -> 2     regex, non-overlapping
        countof("aaa", "aa")             -> 2
        countof("ααα", "αα")             -> 2     characters, not bytes (R11)

    Overlap makes the obvious subtraction wrong. This used to compute
    ``(length(s) - length(replace(s, n, ''))) / length(n)``, and `replace` is
    non-overlapping left-to-right, so it answered 2 for the first line — quietly,
    and against this repo's own published support matrix, which said
    "overlapping" while the code's docstring said the opposite. Kusto's
    canonical example is the overlapping one; three-way contradiction settled by
    measurement.

    There is no DuckDB counting function that overlaps, and RE2 has no
    lookahead to build one with, so the count is over **positions**: every start
    index at which the needle sits. Two edges measured with it — an empty needle
    is 0 rather than a division by zero, and a *null haystack* is 0 rather than
    null, which is the one place this function does not propagate.
    """
    args = [render_expr(a) for a in node.args]
    kind = "normal"
    if len(args) == 3:
        third = node.args[2]
        if not isinstance(third, ir.Literal):
            raise KqlUnsupportedError("countof", hint="kind must be a literal")
        kind = str(third.value).lower()
    if kind == "regex":
        return f"length(regexp_extract_all({args[0]}, {args[1]}))"
    if kind != "normal":
        raise KqlUnsupportedError(f"countof:{kind}")
    text, needle = args[0], args[1]
    starts = f"generate_series(1, length(coalesce({text}, '')) - length({needle}) + 1)"
    i = lambdas.parameter("i", text, needle)
    matches = (
        f"list_filter({starts}, lambda {i}: substr({text}, {i}, length({needle})) = {needle})"
    )
    return (
        f"CASE WHEN {needle} IS NULL THEN NULL "
        f"WHEN length({needle}) = 0 THEN 0 "
        f"ELSE CAST(len({matches}) AS BIGINT) END"
    )


def _render_tobool(node: ir.FunctionCall) -> str | None:
    """`tobool(x)` / `toboolean(x)` — text and numbers follow different rules.

    A **number** is its nonzero-ness, fractions included: `tobool(1.5)` is true.
    **Text** is `true`/`false` or an integer, so `tobool('1.5')` is **null** —
    the same value, spelled two ways, converts differently. `TRY_CAST(… AS
    BOOLEAN)` got the text side wrong in both directions (see
    :func:`_kql_bool_from_text`) and the numeric side right.

    Telling the two apart was the blocker: an operand is usually a bare column
    and the IR carries no type for one. `docs/column-types-proposal.md` is
    still the way to know this at *translation* time, but the answer is not
    needed until execution, and DuckDB knows it then — the same `typeof`
    dispatch `tostring` uses (R20). So the recorded residue is now drained
    rather than waiting on that work.

    Declines any other arity so `lookup()` reports it naming the function.
    """
    if len(node.args) != 1:
        return None
    value = render_expr(node.args[0])
    return (
        f"CASE WHEN typeof({value}) = 'VARCHAR' "
        f"THEN ({_kql_bool_from_text(value)}) "
        f"ELSE TRY_CAST({value} AS BOOLEAN) END"
    )


def _render_conditional(node: ir.FunctionCall) -> str | None:
    """`iff`/`iif`/`coalesce` — check the branch types, then **decline**.

    Always returns None, so the registry template renders the call exactly as
    before. A special form purely for the guard: the shape these need is a
    template, and only the refusal is not expressible in one.
    """
    branches = node.args[1:] if node.name.lower() in ("iff", "iif") else list(node.args)
    _refuse_mixed_branch_types(node.name.lower(), list(branches))
    return None


def _render_zip(node: ir.FunctionCall) -> str:
    """``zip(a, b, ...)`` — element-wise grouping into arrays.

    DuckDB's ``list_zip`` builds STRUCTs, not lists, so it renders as
    ``[{"":1,"":3}]`` rather than ``[[1,3]]``. Indexing by position instead
    gives the arrays KQL returns.

    KQL pads to the **longest** input with nulls (``zip([1,2],[3])`` is
    ``[[1,3],[2,null]]``), which is what out-of-range list indexing yields.
    """
    if len(node.args) < 2:
        raise KqlUnsupportedError("zip", hint="expects at least two arrays")
    # to_json() first: an argument may already be a native DuckDB LIST (from
    # make_list) rather than JSON text, and casting that straight to JSON[]
    # fails to parse.
    lists = [f"CAST(to_json({render_expr(a)}) AS JSON[])" for a in node.args]
    longest = "greatest(" + ", ".join(f"len({x})" for x in lists) + ")"
    i = lambdas.parameter("i", *lists)
    row = ", ".join(f"{x}[{i}]" for x in lists)
    return (
        f"to_json(list_transform("
        f"generate_series(CAST(1 AS BIGINT), CAST({longest} AS BIGINT)), "
        f"lambda {i}: [{row}]))"
    )


def _render_make_datetime(node: ir.FunctionCall) -> str:
    """``make_datetime(y, m, d [, h, mi, s])`` — missing parts default to zero."""
    args = [render_expr(a) for a in node.args]
    if len(args) not in (3, 6):
        raise KqlUnsupportedError("make_datetime", hint="expects 3 or 6 arguments")
    args += ["0"] * (6 - len(args))
    return (
        f"make_timestamp(CAST({args[0]} AS BIGINT), CAST({args[1]} AS BIGINT), "
        f"CAST({args[2]} AS BIGINT), CAST({args[3]} AS BIGINT), "
        f"CAST({args[4]} AS BIGINT), "
        # KQL TRUNCATES the sub-second part; make_timestamp rounds, which lands
        # a microsecond out for anything finer than a microsecond.
        f"(floor(CAST({args[5]} AS DOUBLE) * 1000000) / 1000000))"
    )


def _render_make_timespan(node: ir.FunctionCall) -> str:
    """``make_timespan(h, m [, s])`` — hours and minutes, not days."""
    args = [render_expr(a) for a in node.args]
    if len(args) not in (2, 3):
        raise KqlUnsupportedError("make_timespan", hint="expects 2 or 3 arguments")
    total = f"to_hours(CAST({args[0]} AS BIGINT)) + to_minutes(CAST({args[1]} AS BIGINT))"
    if len(args) == 3:
        total += f" + to_seconds(CAST({args[2]} AS BIGINT))"
    return f"({total})"


#: KQL datetime part names -> DuckDB's.
#: The units common to both domains below — every period that is both a
#: quantity you can add and a field you can read.
_SHARED_PARTS = {
    "year": "year", "quarter": "quarter", "month": "month", "day": "day",
    "hour": "hour", "minute": "minute", "second": "second",
    "millisecond": "millisecond", "microsecond": "microsecond",
}

#: `datetime_add` / `datetime_diff` — *periods*, things with a length. Measured
#: on the emulator, and the two domains are **not** the same list: these take
#: `week` and refuse `week_of_year` and `dayofyear`, which are ordinals rather
#: than durations — "add one week-of-year" is not a question.
_ARITHMETIC_PARTS = {**_SHARED_PARTS, "week": "week"}

#: `datetime_part` — *fields*, things a datetime has. The mirror image: it takes
#: `week_of_year` and `dayofyear` and refuses bare `week`.
#:
#: One table used to serve all three, which broke both ways at once.
#: `datetime_add("dayofyear", …)` reached DuckDB and asked for a function called
#: `to_dayofyears`, and `datetime_add("week_of_year", …)` quietly *answered* —
#: the same root cause, and the quiet half is the worse one.
_EXTRACTION_PARTS = {**_SHARED_PARTS, "week_of_year": "week", "dayofyear": "dayofyear"}


def _date_part(node: ir.Expr, fn: str, parts: dict[str, str]) -> str:
    if not isinstance(node, ir.Literal) or node.kind != "string":
        raise KqlUnsupportedError(fn, hint="the part must be a string literal")
    part = parts.get(str(node.value).lower())
    if part is None:
        raise KqlUnsupportedError(
            f"{fn}:{node.value}",
            hint=f"{fn} takes {sorted(parts)}; Kusto refuses anything else here "
            "(SEM0235), and the period lists differ between datetime_part and "
            "datetime_add/datetime_diff",
        )
    return part


def _render_datetime_add(node: ir.FunctionCall) -> str:
    """``datetime_add(part, amount, datetime)``."""
    if len(node.args) != 3:
        raise KqlUnsupportedError("datetime_add", hint="expects (part, amount, date)")
    part = _date_part(node.args[0], "datetime_add", _ARITHMETIC_PARTS)
    return (
        f"({render_expr(node.args[2])} + "
        f"to_{part}s(CAST({render_expr(node.args[1])} AS BIGINT)))"
    )


def _render_datetime_diff(node: ir.FunctionCall) -> str:
    """``datetime_diff(part, first, second)`` — first MINUS second.

    DuckDB's ``date_diff`` takes the arguments the other way round, so a direct
    mapping returns the negated answer.
    """
    if len(node.args) != 3:
        raise KqlUnsupportedError("datetime_diff", hint="expects (part, first, second)")
    part = _date_part(node.args[0], "datetime_diff", _ARITHMETIC_PARTS)
    return (
        f"date_diff('{part}', {render_expr(node.args[2])}, {render_expr(node.args[1])})"
    )


def _render_datetime_part(node: ir.FunctionCall) -> str:
    if len(node.args) != 2:
        raise KqlUnsupportedError("datetime_part", hint="expects (part, date)")
    if (
        isinstance(node.args[0], ir.Literal)
        and str(node.args[0].value).lower() == "nanosecond"
    ):
        # KQL keeps 100ns ticks; DuckDB stores microseconds. The last digit is
        # simply not there to return, so answering would mean quietly rounding
        # a value the caller asked for *because* they wanted that precision.
        raise KqlUnsupportedError(
            "datetime_part:nanosecond",
            hint="DuckDB stores microseconds; the 100ns tick cannot be recovered",
        )
    part = _date_part(node.args[0], "datetime_part", _EXTRACTION_PARTS)
    return f"CAST(date_part('{part}', {render_expr(node.args[1])}) AS BIGINT)"


#: A `format_datetime` element -> its `strftime` spelling. Kusto's elements are
#: runs of one letter, and a longer run is read greedily as repeats of the
#: longest element — measured, `ddd` is `dd` then `d` (`055` on the 5th) and
#: `yyyyy` is `yyyy` then `y`. The fractions, `f` and `F`, are not here: they
#: are `_fraction`.
_DATETIME_ELEMENTS = {
    "d": "%-d", "dd": "%d", "h": "%-I", "hh": "%I", "H": "%-H", "HH": "%H",
    "m": "%-M", "mm": "%M", "M": "%-m", "MM": "%m", "s": "%-S", "ss": "%S",
    "y": "%-y", "yy": "%y", "yyyy": "%Y", "tt": "%p",
}

#: The longest element of each letter; `t` has only `tt`, `y` has no `yyy`.
_ELEMENT_RUNS = {"d": 2, "h": 2, "H": 2, "m": 2, "M": 2, "s": 2, "y": 4, "t": 2, "f": 7, "F": 7}

#: Kusto's documented delimiters. Anything else — `T`, a tab, a quoted literal,
#: `%d` — is refused there (SEM0255), so it is refused here.
_DATETIME_DELIMITERS = frozenset(" /-:,._[]")


def _format_elements(fmt: str) -> list[str]:
    """*fmt* split into Kusto's elements and delimiters, or a refusal."""
    out: list[str] = []
    i = 0
    while i < len(fmt):
        char = fmt[i]
        if char in _DATETIME_DELIMITERS:
            out.append(char)
            i += 1
            continue
        longest = _ELEMENT_RUNS.get(char)
        if longest is None:
            raise KqlUnsupportedError(
                f"format_datetime:{char}",
                hint="not a format element or delimiter; Kusto refuses it (SEM0255)",
            )
        end = i
        while end < len(fmt) and fmt[end] == char:
            end += 1
        run = end - i
        while run:
            take = min(run, longest)
            out.append(char * take)
            run -= take
        i = end
    for element in out:
        if element in ("t", "yyy"):
            # `t` is refused by Kusto. `yyy` it answers as `yy`, but only at the
            # very end of the format, and refuses it anywhere else.
            raise KqlUnsupportedError(
                f"format_datetime:{element}",
                hint="Kusto refuses it, or answers it only at the end of the format",
            )
        if element in ("fffffff", "FFFFFFF"):
            raise KqlUnsupportedError(
                f"format_datetime:{element}",
                hint="the seventh digit is the 100ns tick, which DuckDB does not "
                "store; ffffff is the finest available",
            )
    return out


def _fraction(value: str, element: str) -> str:
    """`f`… and `F`…: the first *n* digits of the fraction, never rounded.

    `F` is those same digits, zero-padded and **with** trailing zeros, or
    nothing when all of them are zero — measured, `FFFFFF` of `.0617500` is
    `061750` and `FF` of `.0050000` is empty. Microsoft's table says otherwise
    (`FFFFFFF` of `.0001150` -> `000115`), as .NET's own `F` would, and .NET
    also drops a `.` before an empty `F`; Kusto keeps it, so `ss.FFF` of a
    whole second is `05.`.
    """
    digits = f"substr(strftime({value}, '%f'), 1, {len(element)})"
    if element[0] == "f":
        return digits
    return f"(CASE WHEN {digits} = '{'0' * len(element)}' THEN '' ELSE {digits} END)"


def _render_format_datetime(node: ir.FunctionCall) -> str:
    """``format_datetime(date, format)`` — Kusto's elements, parsed here.

    The format must be a non-empty literal (SEM0207, SEM0217), so it is parsed
    at translation time into one `strftime` per run of plain elements and one
    expression per fraction, joined with `||` so a null date stays null: over
    rows, `format_datetime(datetime(null), …)` is null in Kusto. (Kusto's
    constant folder answers `''` for the same literal null.) With more than one
    piece the date goes through a lambda, so it is written and evaluated once.
    """
    if len(node.args) != 2:
        raise KqlUnsupportedError("format_datetime", hint="expects (date, format)")
    fmt = constant_string(node.args[1])
    if not fmt:
        raise KqlUnsupportedError(
            "format_datetime",
            hint="the format must be a non-empty string literal, as Kusto requires "
            "(SEM0207, SEM0217)",
        )
    if any(is_kind(node.args[0]) for is_kind in (_is_string_expr, _is_timespan_expr)):
        raise KqlUnsupportedError(
            "format_datetime", hint="the date must be a datetime, as Kusto requires (SEM0254)"
        )
    date = render_expr(node.args[0])
    elements = _format_elements(fmt)
    if not any(element[0] in "fF" for element in elements):
        return f"strftime({date}, '{''.join(_DATETIME_ELEMENTS.get(e, e) for e in elements)}')"
    pieces: list[str] = []
    plain: list[str] = []
    for element in [*elements, ""]:
        if element and element[0] not in "fF":
            plain.append(_DATETIME_ELEMENTS.get(element, element))
            continue
        if plain:
            pieces.append(f"strftime(_fd, '{''.join(plain)}')")
            plain.clear()
        if element:
            pieces.append(_fraction("_fd", element))
    return lambdas.bind_once(date, "_fd", " || ".join(pieces))


def _render_round(node: ir.FunctionCall) -> str:
    """``round(x)`` and ``round(x, precision)``.

    Both cast to DOUBLE first, and that cast is the whole point. DuckDB's
    two-argument ``round`` returns DECIMAL and rounds the *decimal* value, so
    ``round(1.005, 2)`` is ``1.01`` there and ``1.0`` in Kusto — which rounds
    the double ``1.00499999…`` that ``1.005`` actually is. Measured across six
    cases, including a negative precision (``round(12345, -2)`` is ``12300.0``,
    a real, not the integer DuckDB's own ``round`` returns).
    """
    if len(node.args) not in (1, 2):
        raise KqlUnsupportedError(
            "function:round", hint="round() takes (1, 2) argument(s)"
        )
    value = f"CAST({render_expr(node.args[0])} AS DOUBLE)"
    if len(node.args) == 1:
        return f"round({value})"
    # DuckDB overloads `round` on an **INTEGER** precision only, and a KQL
    # integer literal renders as BIGINT (§2), so without this cast the pair
    # matches no overload and the query fails to bind.
    return f"round({value}, CAST({render_expr(node.args[1])} AS INTEGER))"


def _render_bin_or_floor(node: ir.FunctionCall) -> str:
    """`floor` **is** `bin` in KQL, two arguments and all.

    The emulator refuses `floor(7.9)` with *"bin(): function expects 2
    argument(s)"* and answers -10 for `floor(-7, 5)`. Mapping it to SQL's
    `floor` answered a query Kusto rejects, and would have answered -7.
    """
    return render_bin(node, name=node.name.lower())


def _render_tostring(node: ir.FunctionCall) -> str | None:
    """`tostring(x)` — R17's dynamic-in-string-context helper.

    Declines any other arity so `lookup()` reports the arity error naming the
    function, which is what it did before this was a special form.
    """
    if len(node.args) != 1:
        return None
    return render_kql_tostring(node.args[0])


def _render_reverse(node: ir.FunctionCall) -> str | None:
    """`reverse(x)` reverses the value's **string form**, whatever its type.

    `reverse(12345)` is `'54321'` and `reverse(3h)` is `'00:00:30'`. DuckDB's
    `reverse` takes VARCHAR only, so a bare mapping produced SQL that would not
    bind for anything else. (Do not start a comment line with `type:` — mypy
    reads it as a PEP 484 type comment and reports a syntax error here.)

    A plain CAST is not enough either: it agrees with KQL for numbers and
    disagrees for datetimes, where KQL prints seven fractional digits and a `Z`.
    Reversing the wrong rendering is a wrong answer that still looks like a
    reversed string, so this goes through the same KQL-spelling helper the hash
    functions use.
    """
    if len(node.args) != 1:
        return None
    return f"reverse({render_kql_tostring(node.args[0])})"


def _render_pack_array(node: ir.FunctionCall) -> str:
    """`pack_array(...)` — `json_array`, not `to_json([...])`.

    `json_array()` takes mixed types, which `to_json([...])` cannot. Each
    element goes through :func:`_dynamic_element` for a datetime's spelling.
    """
    return f"json_array({', '.join(_dynamic_element(a) for a in node.args)})"


def _dynamic_element(node: ir.Expr) -> str:
    """A value as it is stored inside a `dynamic`: a datetime as KQL spells it.

    Measured: `tostring(pack_array(datetime(2020-01-01)))` is
    `["2020-01-01T00:00:00.0000000Z"]`, the spelling a `dynamic([datetime(…)])`
    literal stores too. DuckDB's JSON writes `"2020-01-01 00:00:00"` — a
    plausible string that compares, sorts and round-trips through
    `todatetime` differently. A column carries no type here, so the choice is
    DuckDB's run-time `typeof`, as in :func:`render_kql_tostring`.
    """
    rendered = render_expr(node)
    return (
        f"CASE typeof({rendered}) "
        f"WHEN 'TIMESTAMP' THEN to_json({_kql_datetime_text(f'CAST({rendered} AS TIMESTAMP)')}) "
        f"WHEN 'INTERVAL' THEN to_json({_kql_timespan_text(f'CAST({rendered} AS INTERVAL)')}) "
        f"ELSE to_json({rendered}) END"
    )


#: `json_type` -> what `gettype` calls a value inside a dynamic. Measured: an
#: integer is `long`, a real is `double` (not `real`), an object `dictionary`.
_DYNAMIC_GETTYPE = {
    "ARRAY": "array", "OBJECT": "dictionary", "BIGINT": "long", "UBIGINT": "long",
    "DOUBLE": "double", "VARCHAR": "string", "BOOLEAN": "bool",
}


#: A literal's kind -> its `gettype`. `dynamic(null)` is `null`; any other
#: dynamic literal is decided by its content, at run time.
_LITERAL_GETTYPE = {
    "long": "long", "int": "int", "real": "real", "decimal": "decimal",
    "string": "string", "bool": "bool", "datetime": "datetime",
    "timespan": "timespan", "guid": "guid", "dynamic": "null",
}


def _render_gettype(node: ir.FunctionCall) -> str | None:
    """`gettype(x)` — Kusto's type name, not DuckDB's.

    It was `lower(json_type(x))`, which answered DuckDB's names (`ubigint`,
    `varchar`, `boolean`) for a dynamic and nonsense for anything else.
    Measured: a scalar is named by its type — `long`, `int`, `real`, `string`,
    `bool`, `datetime`, `timespan`, `guid`, `decimal`, typed nulls included —
    and a dynamic by what it holds: `array`, `dictionary`, `null`, `long`,
    `double`, `string`, `bool`. The scalar names come from the table
    `getschema` uses (`types.DUCKDB_TO_KQL`), so the two cannot disagree.

    **Residue:** Kusto keeps a datetime, timespan or guid stored inside a
    dynamic as that type; here it is JSON, so it reports as `string` or `long`.
    """
    if len(node.args) != 1:
        return None
    from ..types import kusto_type_sql

    arg = node.args[0]
    if isinstance(arg, ir.Literal) and arg.kind in _LITERAL_GETTYPE:
        # A literal's IR carries its type, which its SQL may not: `int(1)` is
        # emitted as a BIGINT, and a typed null as a bare NULL.
        if arg.kind == "dynamic" and arg.value is not None:
            pass
        else:
            return quote_string(_LITERAL_GETTYPE[arg.kind])
    rendered = render_expr(arg)
    content = " ".join(
        f"WHEN {quote_string(j)} THEN {quote_string(k)}" for j, k in _DYNAMIC_GETTYPE.items()
    )
    held = f"coalesce(CASE json_type(to_json({rendered})) {content} END, 'null')"
    k = lambdas.parameter("_k", rendered)
    return lambdas.bind_once(
        kusto_type_sql(f"typeof({rendered})"),
        k,
        f"CASE WHEN {k} = 'dynamic' THEN {held} ELSE {k} END",
    )


#: KQL's integer syntax for `tolong`/`toint` of a string, measured: optional
#: surrounding whitespace and sign, then decimal digits or `0x` hex. `"5.7"`,
#: `"1e3"`, `"5."` and `"1_000"` are null — DuckDB's cast reads all four.
_INTEGER_TEXT = r"^\s*[+-]?([0-9]+|0[xX][0-9a-fA-F]+)\s*$"

#: Ticks from 0001-01-01 to the Unix epoch: `tolong(datetime(…))` counts from
#: the former.
_EPOCH_TICKS = 621355968000000000


def _integer_from_text(text: str, sql_type: str) -> str:
    return (
        f"CASE WHEN regexp_matches({text}, {quote_string(_INTEGER_TEXT)}) "
        f"THEN TRY_CAST(trim({text}) AS {sql_type}) END"
    )


def _integer_from_real(real: str, bits: int) -> str:
    """Truncate toward zero, **saturating** at the type's bounds — measured over
    rows: `toint(1e10)` is 2147483647, `tolong(1e30)` 9223372036854775807. NaN
    and infinity are null. (Kusto's constant folder answers `toint(1e10)` with
    -2147483648 instead; a literal real that large is not data anyone has.)"""
    high, low = 2 ** (bits - 1) - 1, -(2 ** (bits - 1))
    sql_type = "BIGINT" if bits == 64 else "INTEGER"
    return (
        f"CASE WHEN isnan({real}) OR isinf({real}) THEN NULL "
        f"WHEN {real} >= {float(high + 1)!r} THEN CAST({high} AS {sql_type}) "
        f"WHEN {real} <= {float(low)!r} THEN CAST({low} AS {sql_type}) "
        f"ELSE CAST(trunc({real}) AS {sql_type}) END"
    )


def _wrap_int32(value: str) -> str:
    """A long wrapped to 32 bits — measured: `toint(9999999999)` is 1410065407."""
    return lambdas.bind_once(
        f"({value} % 4294967296 + 4294967296) % 4294967296",
        "_w",
        "CAST(CASE WHEN _w >= 2147483648 THEN _w - 4294967296 ELSE _w END AS INTEGER)",
    )


def _render_tick_conversion(node: ir.FunctionCall) -> str | None:
    """`tolong`, `toint`, `todouble`, `toreal` — KQL's conversions, by input type.

    The registry's numeric casts were DuckDB's, and five answers differed from
    Kusto's, all quietly. Measured:

    * a **timespan** is its tick count (`tolong(1d)` 864000000000), and a
      **datetime** its ticks since 0001-01-01 — both were null;
    * a **string** is an integer only in KQL's syntax: `tolong("5.7")` is null,
      not 5, and `"1e3"` null, not 1000;
    * `toint` of a **long** wraps to 32 bits (`toint(9999999999)` 1410065407,
      not null), while `toint` of a **real** saturates and of a string
      overflows to null;
    * a **dynamic** converts as what it holds — `tolong(dynamic("5.7"))` is
      null by the string rule.

    A column carries no type here, so the dispatch is DuckDB's run-time
    `typeof`, bound once through a one-element list.
    """
    if len(node.args) != 1:
        return None
    name = node.name.lower()
    arg = node.args[0]
    bound = {"toint": 2**31, "tolong": 2**63}.get(name)
    if (
        bound is not None
        and isinstance(arg, ir.Literal)
        and isinstance(arg.value, float)
        and arg.value == arg.value  # NaN is null both ways, measured
        and not -bound <= arg.value < bound
    ):
        # Measured: Kusto's constant folder answers `toint(1e10)` with
        # -2147483648 while its row engine saturates to 2147483647. A literal
        # this large has two answers, so it gets none.
        raise KqlUnsupportedError(
            f"function:{name}",
            hint=f"{name} of the constant {arg.value!r}, outside the type's range: "
            "Kusto folds it to one value and computes another over rows",
        )
    v = "_v"
    ticks_span = f"(epoch_us(CAST({v} AS INTERVAL)) * 10)"
    ticks_time = f"(epoch_us(CAST({v} AS TIMESTAMP)) * 10 + {_EPOCH_TICKS})"
    if name in ("todouble", "toreal"):
        spec = lookup(name)
        assert spec is not None
        j = f"TRY_CAST({v} AS JSON)"
        body = (
            f"CASE typeof({v}) WHEN 'INTERVAL' THEN CAST({ticks_span} AS DOUBLE) "
            f"WHEN 'TIMESTAMP' THEN CAST({ticks_time} AS DOUBLE) "
            # A dynamic string parses as the string would: `todouble(dynamic(" 7 "))` is 7.
            f"WHEN 'JSON' THEN CASE json_type({j}) WHEN 'VARCHAR' "
            f"THEN TRY_CAST(trim({j} ->> '$') AS DOUBLE) ELSE {spec.render([v])} END "
            f"ELSE {spec.render([v])} END"
        )
    else:
        bits = 64 if name == "tolong" else 32
        sql_type = "BIGINT" if bits == 64 else "INTEGER"

        def from_long(value: str) -> str:
            return value if bits == 64 else _wrap_int32(value)

        j = f"TRY_CAST({v} AS JSON)"
        text = f"({j} ->> '$')"
        held = (
            f"CASE json_type({j}) "
            f"WHEN 'BIGINT' THEN {from_long(f'TRY_CAST({j} AS BIGINT)')} "
            f"WHEN 'UBIGINT' THEN {from_long(f'TRY_CAST({j} AS BIGINT)')} "
            f"WHEN 'DOUBLE' THEN {_integer_from_real(f'CAST({j} AS DOUBLE)', bits)} "
            f"WHEN 'BOOLEAN' THEN CAST(CAST({j} AS BOOLEAN) AS {sql_type}) "
            f"WHEN 'VARCHAR' THEN {_integer_from_text(text, sql_type)} "
            f"END"
        )
        body = (
            f"CASE WHEN typeof({v}) IN ('DOUBLE', 'FLOAT') OR typeof({v}) LIKE 'DECIMAL%' "
            f"THEN {_integer_from_real(f'CAST({v} AS DOUBLE)', bits)} "
            f"WHEN typeof({v}) = 'VARCHAR' "
            f"THEN {_integer_from_text(f'CAST({v} AS VARCHAR)', sql_type)} "
            f"WHEN typeof({v}) = 'JSON' THEN {held} "
            f"WHEN typeof({v}) = 'INTERVAL' THEN {from_long(ticks_span)} "
            f"WHEN typeof({v}) = 'TIMESTAMP' THEN {from_long(ticks_time)} "
            f"WHEN typeof({v}) = 'BOOLEAN' THEN CAST(CAST({v} AS BOOLEAN) AS {sql_type}) "
            f"WHEN typeof({v}) LIKE '%INT%' THEN {from_long(f'TRY_CAST({v} AS BIGINT)')} "
            f"END"
        )
    return lambdas.bind_once(render_expr(node.args[0]), v, body)


def _render_bag_pack(node: ir.FunctionCall) -> str | None:
    """`bag_pack(k, v, …)` / `pack(…)` — values as :func:`_dynamic_element`."""
    if len(node.args) % 2:
        return None
    parts = []
    for key, value in zip(node.args[::2], node.args[1::2], strict=True):
        parts += [render_expr(key), _dynamic_element(value)]
    return f"json_object({', '.join(parts)})"


#: KQL hash function -> DuckDB's. Kept beside the renderer that reads it so the
#: pair cannot drift.
_HASHES = {"hash_md5": "md5", "hash_sha1": "sha1", "hash_sha256": "sha256"}


def _render_hash(node: ir.FunctionCall) -> str | None:
    """`hash_md5` / `hash_sha1` / `hash_sha256`, over KQL's **string** form.

    A datetime must be spelled the way KQL spells it or the digest is wrong —
    silently, and in security-relevant code. Any other arity declines, so the
    arity error still comes from `lookup()` naming the function.

    The `nullif` is the other half of that: measured, Kusto hashes the empty
    string to the **empty string**, not to `d41d8cd9…`, and since
    `render_kql_tostring` maps every null to `''` that covers `hash_md5(x)` for
    a null `x` too. `md5(NULL)` is NULL, so one `coalesce` restores KQL's
    spelling without naming the operand twice.
    """
    if len(node.args) != 1:
        return None
    text = render_kql_tostring(node.args[0])
    return f"coalesce({_HASHES[node.name.lower()]}(nullif({text}, '')), '')"


def _render_array_concat(node: ir.FunctionCall) -> str:
    """`array_concat(...)` — variadic in KQL, binary in DuckDB, so folded."""
    args = [f"CAST(to_json({render_expr(a)}) AS JSON[])" for a in node.args]
    if not args:
        return "CAST('[]' AS JSON)"
    folded = args[0]
    for nxt in args[1:]:
        folded = f"list_concat({folded}, {nxt})"
    return f"CAST({folded} AS JSON)"


def _render_todatetime(node: ir.FunctionCall) -> str | None:
    """`todatetime(T)` where T is **already** a datetime is a no-op in KQL.

    The string-parsing template does not bind against a TIMESTAMP — it reached
    DuckDB as `try_strptime(TIMESTAMP, VARCHAR[])` and came back as a raw
    BinderException rather than any KQL error. Every other shape declines and
    the registry's template takes it, which is the common case.
    """
    if len(node.args) == 1 and _is_datetime_expr(node.args[0]):
        return render_expr(node.args[0])
    return None


def _render_totimespan(node: ir.FunctionCall) -> str | None:
    """`totimespan(x)` — KQL's conversion by input type, decided at run time.

    It used to short-circuit only an argument the IR *knew* was a timespan, and
    a bare column never is: `totimespan(ts)` over a timespan column reached the
    string parser and failed to bind, and so did every other non-string type.
    Measured, Kusto takes them all, and two answers here were quietly wrong:

    * a **timespan** is itself, and a **string** parses as one;
    * a **number** or **bool** is a tick count — `totimespan(123)` is
      `00:00:00.0000123` and a real truncates, as `tolong` does;
    * a **datetime** is its ticks since 0001-01-01, as `tolong(t)` is;
    * a **dynamic** converts as what it holds: `totimespan(dynamic(5))` is five
      ticks and `dynamic('01:00:00')` an hour, where both answered null.

    A tick is 100 ns and DuckDB keeps microseconds, so a tick count that is not
    a whole number of them is an **error** at run time, as `1tick` is refused as
    a literal: answering `00:00:00.0000120` for 123 ticks would be a wrong
    answer. A column carries no type here, so the dispatch is DuckDB's
    `typeof`, bound once through a one-element list as `tolong`'s is.
    """
    if len(node.args) != 1:
        return None
    arg = node.args[0]
    if _is_timespan_expr(arg):
        return render_expr(arg)
    text = _TOTIMESPAN.format
    if _is_string_expr(arg):
        return text(render_expr(arg))
    v = "_v"
    j = f"TRY_CAST({v} AS JSON)"
    inside = f"({j} ->> '$')"
    real = _integer_from_real(f"CAST({j} AS DOUBLE)", 64)
    held = (
        f"CASE json_type({j}) "
        f"WHEN 'VARCHAR' THEN {text(inside)} "
        f"WHEN 'BIGINT' THEN {_timespan_from_ticks(f'TRY_CAST({j} AS BIGINT)')} "
        f"WHEN 'UBIGINT' THEN {_timespan_from_ticks(f'TRY_CAST({j} AS BIGINT)')} "
        f"WHEN 'DOUBLE' THEN {_timespan_from_ticks(real)} "
        f"WHEN 'BOOLEAN' THEN {_timespan_from_ticks(f'CAST(CAST({j} AS BOOLEAN) AS BIGINT)')} "
        "END"
    )
    body = (
        f"CASE WHEN typeof({v}) = 'INTERVAL' THEN CAST({v} AS INTERVAL) "
        f"WHEN typeof({v}) = 'VARCHAR' THEN {text(f'CAST({v} AS VARCHAR)')} "
        f"WHEN typeof({v}) = 'JSON' THEN {held} "
        f"WHEN typeof({v}) = 'TIMESTAMP' "
        f"THEN to_microseconds(epoch_us(CAST({v} AS TIMESTAMP)) + {_EPOCH_TICKS // 10}) "
        f"WHEN typeof({v}) IN ('DOUBLE', 'FLOAT') OR typeof({v}) LIKE 'DECIMAL%' "
        f"THEN {_timespan_from_ticks(_integer_from_real(f'CAST({v} AS DOUBLE)', 64))} "
        f"WHEN typeof({v}) = 'BOOLEAN' "
        f"THEN {_timespan_from_ticks(f'CAST(CAST({v} AS BOOLEAN) AS BIGINT)')} "
        f"WHEN typeof({v}) LIKE '%INT%' THEN {_timespan_from_ticks(f'TRY_CAST({v} AS BIGINT)')} "
        "END"
    )
    return lambdas.bind_once(render_expr(arg), v, body)


def _timespan_from_ticks(ticks: str) -> str:
    """A tick count as an INTERVAL, or an error when it is not whole microseconds."""
    return lambdas.bind_once(
        ticks,
        "_t",
        "CASE WHEN _t % 10 <> 0 THEN "
        "error('duckdb-kql: totimespan of ' || CAST(_t AS VARCHAR) || ' ticks of 100 ns, "
        "which is not a whole number of microseconds, all DuckDB keeps') "
        "ELSE to_microseconds(_t // 10) END",
    )


#: A function whose SQL needs Python rather than a `{0}`-style template, and
#: which `render_expr` consults **before** the registry.
#:
#: A form may answer ``None`` to **decline**, in which case the generic
#: `lookup()`/`.render()` path takes the call. That is not decoration: five of
#: these are conditional. `tostring`, `reverse` and the `hash_*` family handle
#: exactly one argument and let every other arity fall through so the arity
#: error still names the function; `todatetime` short-circuits only when the
#: argument is *already* a datetime and otherwise wants the registry's
#: string-parsing template, which is the common case; `totimespan` takes every
#: one-argument call, dispatching on the run-time type.
#:
#: Before this was one mechanism it was two — eight of these were `if
#: node.name.lower() == …` arms written around the dict lookup, half of them
#: before it and half after. Merging them is safe only because no name appears
#: twice; if one ever does, the order between the two groups stops being
#: irrelevant and this comment is wrong.
#: (`Callable` is a TYPE_CHECKING-only import; the annotation is never
#: evaluated, because this module has `from __future__ import annotations`.)
_SPECIAL_FORMS: dict[str, Callable[[ir.FunctionCall], str | None]] = {
    "now": _render_now,
    "ago": _render_ago,
    "bin": _render_bin_or_floor,
    "floor": _render_bin_or_floor,
    "tostring": _render_tostring,
    "reverse": _render_reverse,
    "pack_array": _render_pack_array,
    "bag_pack": _render_bag_pack,
    "gettype": _render_gettype,
    "tolong": _render_tick_conversion,
    "toint": _render_tick_conversion,
    "todouble": _render_tick_conversion,
    "toreal": _render_tick_conversion,
    "pack": _render_bag_pack,
    "hash_md5": _render_hash,
    "hash_sha1": _render_hash,
    "hash_sha256": _render_hash,
    "array_concat": _render_array_concat,
    "todatetime": _render_todatetime,
    "totimespan": _render_totimespan,
    "timespan": _render_totimespan,
    "case": _render_case,
    "strcat": _render_strcat,
    "strcat_delim": _render_strcat_delim,
    "strcat_array": _render_strcat_array,
    "substring": _render_substring,
    "round": _render_round,
    "countof": _render_countof,
    "tobool": _render_tobool,
    "toboolean": _render_tobool,
    "iff": _render_conditional,
    "iif": _render_conditional,
    # `coalesce` is `_render_coalesce`, registered below — it emits rather than
    # declining, and calls the same branch-type guard itself.
    "zip": _render_zip,
    "set_union": sets.render_set_function,
    "set_intersect": sets.render_set_function,
    "set_difference": sets.render_set_function,
    "make_datetime": _render_make_datetime,
    "make_timespan": _render_make_timespan,
    "datetime_add": _render_datetime_add,
    "datetime_diff": _render_datetime_diff,
    "datetime_part": _render_datetime_part,
    "format_datetime": _render_format_datetime,
    "trim": _render_trim,
    "trim_start": _render_trim,
    "trim_end": _render_trim,
}


#: KQL period name -> (DuckDB date_trunc unit, DuckDB interval unit).
_PERIODS = {
    "day": ("day", "DAY"), "month": ("month", "MONTH"), "year": ("year", "YEAR"),
}


def _render_period(node: ir.FunctionCall) -> str:
    """``startof*`` / ``endof*``, with KQL's optional period offset.

    Two things a template cannot express:

    * the **offset** argument shifts by whole periods, and ignoring it returns
      a plausible datetime for the *wrong* period;
    * KQL's weeks start on **Sunday**, while DuckDB's ``date_trunc('week')``
      starts Monday — a one-day error for every Sunday;
    * ``endof*`` is the last instant *inside* the period, not the start of the
      next one.
    """
    name = node.name.lower()
    if not 1 <= len(node.args) <= 2:
        raise KqlUnsupportedError(name, hint="expects (date [, offset])")
    value = render_expr(node.args[0])
    period = name.removeprefix("startof").removeprefix("endof")

    if period == "week":
        start = f"(date_trunc('day', {value}) - to_days(CAST(dayofweek({value}) AS INTEGER)))"
        step = "INTERVAL 7 DAY"
    else:
        trunc, unit = _PERIODS[period]
        start = f"date_trunc('{trunc}', {value})"
        step = f"INTERVAL 1 {unit}"

    if len(node.args) == 2:
        offset = render_expr(node.args[1])
        start = f"({start} + CAST({offset} AS BIGINT) * {step})"

    if name.startswith("startof"):
        return start
    return f"({start} + {step} - INTERVAL 1 MICROSECOND)"


#: One IPv4 octet, 0-255, **without** leading zeros — measured: `01.02.03.04`
#: is null on a cluster, so the leading-zero forms are not merely tidied away.
_IPV4_OCTET = "(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9][0-9]|[0-9])"
#: A CIDR prefix, 0-32. Anything outside the range is null, `/33` included.
_IPV4_PREFIX = "(3[0-2]|[12][0-9]|[0-9])"


def _render_parse_ipv4(node: ir.FunctionCall) -> str:
    """``parse_ipv4(s)`` — a dotted quad, optionally with a CIDR prefix, as a long.

    Measured on the emulator, and three of the five rules are not guessable:

    * a **CIDR suffix masks** the address rather than being ignored —
      `203.0.113.10/24` is 3405803776, the `/24` network, not the host;
    * **leading zeros are rejected**: `01.02.03.04` is null, not 16909060;
    * surrounding **whitespace is tolerated**, so `' 203.0.113.10'` parses.

    Everything invalid answers null rather than raising, which is R1's rule and
    happens to be what `regexp_matches` failing gives here for free.

    The whole validation lives in the regex — octet range and prefix range
    included — so the arithmetic below runs only on input already known to be
    well formed, and there is no second place for the two to disagree.

    The trimmed text is bound by a scalar subquery rather than repeated: it is
    needed eight times, and inline that made a nested call cost eight times the
    body. See :func:`_render_parse_ipv6` for the same treatment.
    """
    if len(node.args) != 1:
        raise KqlUnsupportedError("parse_ipv4", hint="expects one string argument")
    subject = render_expr(node.args[0])
    octets = "\\.".join([_IPV4_OCTET] * 4)
    pattern = quote_string(f"^{octets}(/{_IPV4_PREFIX})?$")
    # `TRY_CAST`, not `CAST`, throughout. The regex decides validity, but it
    # decides it in a *different* SELECT item from these conversions, and a
    # subquery's select list is evaluated whether or not a later CASE uses it —
    # so `parse_ipv4('192.0.2.1/not-a-prefix')` raised a DuckDB
    # ConversionException where Kusto answers null. On input the regex accepts,
    # every one of these is digits and TRY_CAST is the same as CAST.
    value = " + ".join(
        f"TRY_CAST(split_part(_kqla, '.', {i}) AS BIGINT) * {256 ** (4 - i)}"
        for i in range(1, 5)
    )
    # 4294967296 - 2^(32-p) is the /p netmask: 0 at /0, 4294967295 at /32.
    stage = (
        f"SELECT split_part(_kqlt, '/', 1) AS _kqla, "
        f"regexp_matches(_kqlt, {pattern}) AS _kqlok, "
        "CASE WHEN strpos(_kqlt, '/') > 0 "
        "THEN TRY_CAST(split_part(_kqlt, '/', 2) AS BIGINT) ELSE 32 END AS _kqlp "
        f"FROM (SELECT trim({subject}) AS _kqlt)"
    )
    return (
        f"(SELECT CASE WHEN _kqlok "
        f"THEN (({value}) & (4294967296 - (1 << (32 - _kqlp)))) END FROM ({stage}))"
    )


def _render_parse_ipv6(node: ir.FunctionCall) -> str:
    """``parse_ipv6(s)`` -> the address in full, lower-case, zero-padded form.

    `2001:db8::10` becomes `2001:0db8:0000:0000:0000:0000:0000:0010`. Every rule
    measured on the emulator, and the last three are not obvious:

    * a `%zone` suffix is **dropped**, so `fe80::1%eth0` parses;
    * a **bare IPv4** is the IPv4-mapped address — `203.0.113.10` is
      `::ffff:cb00:710a` in full — and an IPv4 tail anywhere becomes the last
      two groups;
    * a CIDR suffix **masks**, as `parse_ipv4`'s does, but over 128 bits — and
      when the address has a dotted tail the prefix is an **IPv4** one:
      measured, `1.2.3.4/24` and `::ffff:1.2.3.4/24` agree, `/0` still keeps the
      `::ffff:` mapping, and `/120` is refused where it is legal over 128 bits;
    * invalid input is the **empty string**, not null.

    The mask is applied group by group rather than to a 128-bit integer, which
    keeps it inside DuckDB's exact integer range and clear of HUGEINT's sign
    bit. For group *i* the prefix covers it whole, misses it whole, or cuts it
    partway, and only the last needs arithmetic.

    **Written as nested scalar subqueries** so each stage is computed once.
    Spelled inline, the address feeds the dotted-quad test, the `::` expansion,
    the validity check and the mask, each of which needs it more than once — the
    first version repeated it about twenty times and emitted 63 KB of SQL for a
    single call, making this the corpus's slowest query. A correlated subquery
    is the only binding form available inside a scalar expression, and DuckDB
    resolves the outer column through it.
    """
    if len(node.args) != 1:
        raise KqlUnsupportedError("parse_ipv6", hint="expects one string argument")
    subject = render_expr(node.args[0])

    # Stage 1 — lower-cased and trimmed, `%zone` removed, prefix split off.
    text = f"regexp_replace(lower(trim({subject})), '%[^/]*', '')"
    stage1 = (
        "SELECT split_part(_kqlt, '/', 1) AS _kqla, "
        "CASE WHEN strpos(_kqlt, '/') > 0 "
        "THEN TRY_CAST(split_part(_kqlt, '/', 2) AS INTEGER) END AS _kqlgiven "
        f"FROM (SELECT {text} AS _kqlt)"
    )

    # Stage 2 — a trailing dotted quad becomes two hex groups, and decides
    # whether the prefix counts 32 bits or 128.
    quad = quote_string(r"([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$")
    octets = [f"TRY_CAST(regexp_extract(_kqla, {quad}, {n}) AS INTEGER)" for n in range(1, 5)]
    tail = quote_string(r"(^|:)([0-9]{1,3}\.){3}[0-9]{1,3}$")
    dotted = (
        f"regexp_matches(_kqla, {tail}) AND "
        + " AND ".join(f"{o} < 256" for o in octets)
    )
    pair = f"printf('%x:%x', {octets[0]} * 256 + {octets[1]}, {octets[2]} * 256 + {octets[3]})"
    stage2 = (
        f"SELECT CASE WHEN _kqld THEN CASE WHEN strpos(_kqla, ':') = 0 "
        f"THEN '::ffff:' || {pair} ELSE regexp_replace(_kqla, '[0-9.]+$', {pair}) END "
        f"ELSE _kqla END AS _kqlr, "
        # No suffix means the whole address, which is the limit rather than a
        # constant 128: for a dotted form that limit is 32, and defaulting to
        # 128 made every prefix-less `::1.2.3.4` fail its own range check.
        f"coalesce(_kqlgiven, CASE WHEN _kqld THEN 32 ELSE 128 END) AS _kqlp, _kqld "
        f"FROM (SELECT _kqla, _kqlgiven, {dotted} AS _kqld FROM ({stage1}))"
    )

    # Stage 3 — expand `::` into exactly eight groups.
    left = "list_filter(str_split(split_part(_kqlr, '::', 1), ':'), lambda x: x <> '')"
    right = "list_filter(str_split(split_part(_kqlr, '::', 2), ':'), lambda x: x <> '')"
    stage3 = (
        f"SELECT CASE WHEN strpos(_kqlr, '::') > 0 THEN list_concat(list_concat({left}, "
        f"list_transform(range(8 - len({left}) - len({right})), lambda x: '0')), {right}) "
        f"ELSE str_split(_kqlr, ':') END AS _kqlg, "
        f"CASE WHEN _kqld THEN 96 + _kqlp ELSE _kqlp END AS _kqlbits, "
        f"_kqlp BETWEEN 0 AND CASE WHEN _kqld THEN 32 ELSE 128 END "
        # more than one `::` is not an address; the length difference counts them
        f"AND length(_kqlr) - length(replace(_kqlr, '::', '')) <= 2 AS _kqlshape "
        f"FROM ({stage2})"
    )

    value = "CAST(('0x' || x) AS INTEGER)"
    kept = (
        f"CASE WHEN 16 * i <= _kqlbits THEN {value} "
        f"WHEN 16 * (i - 1) >= _kqlbits THEN 0 "
        f"ELSE {value} & ((65535 << (16 - (_kqlbits - 16 * (i - 1)))) & 65535) END"
    )
    valid = (
        "_kqlshape AND len(_kqlg) = 8 "
        "AND len(list_filter(_kqlg, lambda x: regexp_matches(x, '^[0-9a-f]{1,4}$'))) = 8"
    )
    masked = f"list_transform(_kqlg, lambda x, i: lpad(printf('%x', {kept}), 4, '0'))"
    return (
        f"(SELECT CASE WHEN {valid} "
        f"THEN list_aggregate({masked}, 'string_agg', ':') ELSE '' END FROM ({stage3}))"
    )


#: scheme://[user:password@]host[:port][path][?query][#fragment].
#: Userinfo is captured only when it carries a colon — measured, the `user` of
#: `https://user@h.io/p` ends up in **Host**, as `user@h.io`, not in Username.
#: A bracketed IPv6 host is one unit.
_URL_PATTERN = (
    r"^([A-Za-z][A-Za-z0-9+.\-]*)://"
    r"(?:([^:@/?#]*):([^@/?#]*)@)?"
    r"(\[[^\]]*\]|[^:/?#]*)"
    r"(?::([0-9]*))?"
    r"([^?#]*)"
    r"(?:\?([^#]*))?"
    r"(?:#(.*))?$"
)


#: The pattern's capture groups, **in group order** — the name list handed to
#: `regexp_extract`, which maps names onto groups by position.
_URL_GROUPS = ("s", "user", "pw", "host", "port", "path", "query", "frag")

#: Output key -> the group it comes from. `Query Parameters` and `Fragment` are
#: appended separately, so this is the plain six; the order is the order Kusto
#: returns them in, which is not the pattern's.
_URL_FIELDS = (
    ("Scheme", "s"), ("Host", "host"), ("Port", "port"), ("Path", "path"),
    ("Username", "user"), ("Password", "pw"),
)


def _render_parse_url(node: ir.FunctionCall) -> str:
    """``parse_url(s)`` — the URL's parts as a dynamic, measured field by field.

    Five rules here are the parser's rather than the RFC's, and each was
    measured on the emulator:

    * **userinfo splits only on a colon.** `https://user@h.io/p` puts `user@h.io`
      in *Host* and leaves Username empty.
    * **query keys are sorted**, and a key seen more than once holds an
      **array**: `?x=1&y=2&x=3` is `{"x":["1","3"],"y":"2"}`.
    * a parameter with an **empty key or value** is dropped — `?k=`, `?=v` and
      `?flag` all contribute nothing.
    * a **lone trailing slash** is the empty path, but only at end of input:
      `https://h.io/` has Path `''` while `https://h.io/?x=1` and
      `https://h.io/#` both have `/`.
    * nothing is **percent-decoded**, and nothing is case-folded.

    Anything that does not match answers the same object with every field empty
    — not null — which is what a failed `regexp_extract` gives for free.

    **Written as nested scalar subqueries**, for the reason
    :func:`_render_parse_ipv6` is. One `regexp_extract` with a *name list*
    returns all eight groups as a struct, and the query string then feeds the
    pair list, the key list and each key's values. Spelled inline that repeated
    the subject fourteen times over a 3.4 KB body, so a single nested call —
    `parse_url(strcat(a, b))` is enough — reached 46 KB.
    """
    if len(node.args) != 1:
        raise KqlUnsupportedError("parse_url", hint="expects one string argument")
    subject = render_expr(node.args[0])
    pattern = quote_string(_URL_PATTERN)
    names = ", ".join(quote_string(g) for g in _URL_GROUPS)

    # Stage 1 — the whole match in one pass, plus the raw text the path rule
    # needs. `regexp_extract` with a name list returns a struct, and a non-match
    # fills every field with the empty string rather than null.
    stage1 = (
        f"SELECT regexp_extract(_kqlu, {pattern}, [{names}]) AS _kqlm, _kqlu "
        f"FROM (SELECT {subject} AS _kqlu)"
    )
    # Stage 2 — the query string split into key/value pairs, once.
    stage2 = (
        "SELECT _kqlm, _kqlu, list_transform(list_filter(str_split(_kqlm.query, '&'), "
        "lambda p: strpos(p, '=') > 1 AND length(p) > strpos(p, '=')), "
        "lambda p: {'k': p[1:strpos(p, '=') - 1], 'v': p[strpos(p, '=') + 1:]}) AS _kqlps "
        f"FROM ({stage1})"
    )

    # A lone `/` is the empty path only when the input ends there; a `?` or `#`
    # anywhere means the slash was a real path. Neither can occur *inside* the
    # path, so testing the whole string is safe.
    path = (
        "CASE WHEN _kqlm.path = '/' AND NOT regexp_matches(_kqlu, '[?#]') "
        "THEN '' ELSE _kqlm.path END"
    )
    fields = {name: f"_kqlm.{field}" for name, field in _URL_FIELDS}
    fields["Path"] = path

    # Built as text rather than through `json_object` so the key order is this
    # function's to set; Kusto's is fixed and not alphabetical.
    body = " || ',' || ".join(
        [f"""'"{name}":' || to_json({sql})::VARCHAR""" for name, sql in fields.items()]
        + [f"""'"Query Parameters":' || {_URL_QUERY_OBJECT}"""]
        + ["""'"Fragment":' || to_json(_kqlm.frag)::VARCHAR"""]
    )
    return f"(SELECT CAST('{{' || {body} || '}}' AS JSON) FROM ({stage2}))"


#: The `Query Parameters` object, as JSON *text*, over the bound pair list `ps`.
#:
#: Built as text rather than through `json_object` so the key order is ours to
#: set: Kusto sorts the keys, and a repeated key becomes an array rather than
#: the last value winning.
_URL_VALUES = "list_transform(list_filter(_kqlps, lambda x: x.k = k), lambda x: x.v)"
_URL_ENTRY = (
    f"to_json(k)::VARCHAR || ':' || CASE WHEN len({_URL_VALUES}) = 1 "
    f"THEN to_json({_URL_VALUES}[1])::VARCHAR ELSE to_json({_URL_VALUES})::VARCHAR END"
)
_URL_QUERY_OBJECT = (
    "('{' || coalesce(list_aggregate(list_transform(list_sort(list_distinct("
    f"list_transform(_kqlps, lambda x: x.k))), lambda k: {_URL_ENTRY}), 'string_agg', ','), '')"
    " || '}}')"
).replace("'}}'", "'}'")


def _render_coalesce(node: ir.FunctionCall) -> str:
    """``coalesce(a, b, ...)`` — first non-null, and for a **string** non-empty.

    SQL's `COALESCE` skips null and stops. KQL skips the empty string too, which
    is the whole of the reported bug: `coalesce('', 'fallback')` answered `''`.
    Measured on the emulator, and the rule is narrower than "falsy" — only the
    empty string qualifies:

    ============================  =========
    argument                      skipped?
    ============================  =========
    ``''``                        yes
    ``' '`` (a space)             no
    ``0``, ``0.0``, ``false``     no
    ``0s`` (a zero timespan)      no
    ``dynamic([])``, ``{}``       no
    null, of any type             yes
    ============================  =========

    So the test is emptiness of the *rendered* value, and casting to VARCHAR
    applies it to every type without needing to know which one this is: the
    empty string is the only value whose text form is empty, and `CAST(NULL AS
    VARCHAR)` is null, so nulls fall out of the same comparison. That matters
    because Kusto requires every argument to share one type (SEM0525) but a bare
    column does not say which — `docs/column-types-proposal.md`'s gap, side-
    stepped here rather than guessed at.

    When *every* argument is skipped the answer is type-dependent: measured, all-
    empty strings give `''` while all-null longs give null. `isnull` cannot see
    the difference — it is always false for a KQL string — but `strlen` can, 0
    against null, which is how this was caught after the first version returned
    null for both.

    So the raw arguments are appended after the filtered ones. `coalesce` takes
    the first non-null of the whole list, so the tail is reached only when every
    value was null or empty, and it then yields the first *non-null* raw one —
    `''` when any argument was an empty string, null when they were all null.
    That reproduces both cases without naming either type.
    """
    if not 2 <= len(node.args) <= 64:
        raise KqlUnsupportedError(
            "coalesce",
            hint=f"takes 2 to 64 arguments, got {len(node.args)} (Kusto: SEM0223)",
        )
    # Kusto requires one type across the arguments (SEM0525). This used to run
    # via `_render_conditional`, which guarded and then declined to the registry
    # template; emitting here instead has to carry the guard with it.
    _refuse_mixed_branch_types("coalesce", list(node.args))
    rendered = [render_expr(arg) for arg in node.args]
    filtered = [f"CASE WHEN CAST({r} AS VARCHAR) <> '' THEN {r} END" for r in rendered]
    return f"coalesce({', '.join(filtered + rendered)})"


def _render_extract_all(node: ir.FunctionCall) -> str:
    """``extract_all(regex [, captureGroups], text)`` — every match's groups.

    Measured on the emulator, over rows and folded, because four separate rules
    hide in one signature and only one of them is the obvious reading:

    * the result is the **capture groups**, never the whole match. With one
      group selected it is a flat array, with several an array per match holding
      that match's groups, in the order asked for.
    * a regex with **no** capture group is refused (SEM0213), as is one with
      more than 16.
    * the regex must be a **scalar constant** (SEM0040), so a column cannot
      reach here — which is what makes counting its groups at translation time
      sound rather than a guess.
    * **no match answers null**, not an empty array.

    `captureGroups` picks and orders the groups. Indices outside `[1..n]` are
    dropped rather than refused, and if that leaves nothing the call behaves as
    though the argument had been omitted — measured: `[1,5]` over a two-group
    regex gives group 1 alone, while `[5]` and `[]` both give every group.
    """
    if len(node.args) == 2:
        regex, selection, text = node.args[0], None, node.args[1]
    elif len(node.args) == 3:
        regex, selection, text = node.args
    else:
        raise KqlUnsupportedError(
            "extract_all", hint="expects (regex, text) or (regex, captureGroups, text)"
        )

    groups = _capture_group_count(regex)
    wanted = _extract_all_capture_groups(selection, groups)
    pattern, subject = render_regex(regex), render_expr(text)

    if len(wanted) == 1:
        # DuckDB's third argument is the group; without it `regexp_extract_all`
        # returns the whole match, which is the bug this replaced.
        matches = f"regexp_extract_all({subject}, {pattern}, {wanted[0]})"
    else:
        m = lambdas.parameter("m", pattern)
        per_match = ", ".join(
            f"regexp_extract({m}, {pattern}, {g})" for g in wanted
        )
        matches = (
            f"list_transform(regexp_extract_all({subject}, {pattern}), "
            f"lambda {m}: [{per_match}])"
        )
    # `len` of a null list is null, so a null subject falls through the implicit
    # ELSE to null as well — which is what Kusto answers for one.
    return f"CASE WHEN len({matches}) > 0 THEN to_json({matches}) END"


#: Kusto's own bound, reported by SEM0213.
_EXTRACT_ALL_MAX_GROUPS = 16


def _capture_group_count(node: ir.Expr) -> int:
    """Capture groups in a **literal** regex, refusing what Kusto refuses.

    Previously returned 1 for anything it could not read, which silently picked
    the flat single-group shape for a regex that might have had any number —
    and 1 for a regex with *none*, where Kusto raises. Kusto requires this
    argument to be a scalar constant (SEM0040), so "cannot read it" is a refusal
    here rather than a guess.

    `(?:...)` and the other `(?`-led forms are not captures; a named group
    `(?<name>...)` is, which the `(?` test alone got wrong. Parentheses inside a
    character class are literal.
    """
    pattern = constant_string(node)
    if pattern is None:
        raise KqlUnsupportedError(
            "extract_all",
            hint="the regex must be a compile-time constant — a literal, or "
            "`strcat` of literals; Kusto requires a scalar constant here too "
            "(SEM0040), and its capture groups decide the result shape",
        )
    count, i, in_class = 0, 0, False
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if in_class:
            in_class = c != "]"
        elif c == "[":
            in_class = True
        elif c == "(":
            rest = pattern[i + 1:]
            # `(?<name>` and `(?'name'` capture; `(?:`, `(?=`, `(?<=` and the
            # rest of the `(?` family do not.
            named = re.match(r"\?(?:<(?![=!])|P<|')", rest)
            if not rest.startswith("?") or named:
                count += 1
        i += 1
    if not 1 <= count <= _EXTRACT_ALL_MAX_GROUPS:
        raise KqlUnsupportedError(
            "extract_all",
            hint=f"the regex has {count} capture groups; Kusto requires "
            f"[1..{_EXTRACT_ALL_MAX_GROUPS}] (SEM0213)",
        )
    return count


def _extract_all_capture_groups(selection: ir.Expr | None, groups: int) -> list[int]:
    """Which groups to return, in order — the `captureGroups` argument.

    Out-of-range indices are dropped and an empty result means "all groups",
    both measured. Group **names** are accepted by Kusto (SEM0214 names the
    failure) and refused here: mapping a name to its index needs a second reader
    of the regex, and refusing costs a query rather than an answer.
    """
    if selection is None:
        return list(range(1, groups + 1))
    if not isinstance(selection, ir.Literal) or selection.kind != "dynamic":
        raise KqlUnsupportedError(
            "extract_all",
            hint="captureGroups must be a dynamic array literal, e.g. dynamic([1, 2])",
        )
    try:
        members = json.loads(str(selection.value))
    except ValueError:
        members = None
    if not isinstance(members, list):
        raise KqlUnsupportedError(
            "extract_all", hint="captureGroups must be a dynamic *array*, e.g. dynamic([1])"
        )
    for member in members:
        if isinstance(member, str):
            raise KqlUnsupportedError(
                "extract_all",
                hint="selecting a capture group by name is not supported; use its "
                "1-based index, e.g. dynamic([1])",
            )
        if not isinstance(member, int) or isinstance(member, bool):
            raise KqlUnsupportedError(
                "extract_all", hint=f"captureGroups member {member!r} is not an index"
            )
    wanted = [m for m in members if 1 <= m <= groups]
    return wanted or list(range(1, groups + 1))


_SPECIAL_FORMS.update(
    {
        "coalesce": _render_coalesce,
        "parse_ipv4": _render_parse_ipv4,
        "parse_ipv6": _render_parse_ipv6,
        "parse_url": _render_parse_url,
        "extract_all": _render_extract_all,
        **{
            n: _render_period
            for n in (
                "startofday", "startofmonth", "startofyear", "startofweek",
                "endofday", "endofmonth", "endofyear", "endofweek",
            )
        },
    }
)
