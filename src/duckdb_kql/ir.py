"""Intermediate representation — stage 2 of the pipeline.

A small, stable KQL AST sitting between ANTLR's concrete syntax tree and SQL
generation (``docs/implementation-plan.md`` §2). Everything downstream depends on
*this*, never on ANTLR, so the parser can be patched, regenerated, or replaced
without touching the translator.

Only Wave 1 is modelled. Anything not represented here raises
``KqlUnsupportedError`` during lowering, which is the intended behaviour —
partial coverage must fail loudly (``docs/TRANSLATION.md`` principle 5).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

#: What a KQL literal can hold once lexed. ``dynamic``, ``datetime``,
#: ``timespan`` and ``guid`` all arrive as their source text; ``null`` is None.
LiteralValue = int | float | str | bool | None

if TYPE_CHECKING:
    # Type-checker only: `params` imports nothing from here, and keeping the
    # runtime import out avoids making the IR depend on the binding layer.
    from .params import ParameterDeclaration

__all__ = [
    "Node", "Expr", "Operator", "Query",
    # expressions
    "Literal", "ColumnRef", "BinaryOp", "UnaryOp", "FunctionCall", "NamedExpr",
    "InList", "HasList", "Between", "Wildcard", "PathAccess", "PathStep", "Parameter",
    # sources
    "TableRef", "WildcardTableRef", "DataTable", "PrintSource", "RangeSource",
    # operators
    "Summarize", "Join", "JoinKey", "Lookup", "Union", "MvExpand", "MvExpandTarget",
    "Parse", "ParseSegment",
    "ProjectAway",
    "ProjectRename",
    "Where", "Project", "Extend", "Take", "Sort", "SortKey", "Top", "Count",
    "Distinct",
    # graphs
    "NodeTable", "MarkComponents", "MakeGraph", "PatternNode", "PatternEdge",
    "Pattern", "GraphMatch", "GraphToTable", "GraphSource", "GraphVar",
    "GraphProperty", "GraphElement", "GraphCall",
]


class Node:
    """Base for every IR node."""


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------


class Expr(Node):
    """A scalar expression."""


@dataclass(frozen=True)
class Literal(Expr):
    """A literal value.

    ``kind`` is the *KQL* type name (``long``, ``real``, ``string``, ``bool``,
    ``datetime``, ``timespan``, ``dynamic``, ``guid``, ``null``). Keeping the KQL
    type rather than a Python type is what lets the emitter choose the right
    DuckDB cast — see ``docs/TRANSLATION.md`` §3.

    ``value`` is the *lexical* value, not a converted one: a datetime literal
    holds the text KQL wrote, because the conversion depends on the same
    format-guessing ``todatetime()`` does (R8). ``kind`` is what says how to
    read it.
    """

    value: LiteralValue
    kind: str

    def __post_init__(self) -> None:
        if self.kind not in {
            "long", "int", "real", "decimal", "string", "bool",
            "datetime", "timespan", "dynamic", "guid", "null",
        }:
            raise ValueError(f"unknown literal kind: {self.kind!r}")


@dataclass(frozen=True)
class ColumnRef(Expr):
    """A reference to a column by name. Case-sensitive (R7)."""

    name: str


@dataclass(frozen=True)
class Parameter(Expr):
    """A value supplied by the caller, never spliced into the query text.

    ``declare query_parameters(user:string)`` binds a *value*, not a fragment of
    KQL. Rendering it as a literal would put caller-controlled text into the
    generated SQL and make the escaping rules the only thing standing between a
    caller and injection. Instead it renders as a DuckDB prepared-statement
    placeholder (``$slot``) and the value travels out of band, so no amount of
    quoting in the value can change the shape of the statement.

    ``slot`` is generated, never the caller's name: the SQL text then contains no
    caller-controlled bytes at all.
    """

    name: str
    kind: str
    slot: str


@dataclass(frozen=True)
class LetRef(Expr):
    """A name bound by a scalar ``let`` or a query parameter, read in a pipeline.

    Kusto resolves such a name against the operator's **input**: a column of
    the same name wins, and only otherwise is it the bound value (R23) —
    measured, ``let Value = 5; datatable(Value:long)[7] | extend k = Value``
    gives 7. Lowering cannot know the columns, so it keeps both halves here and
    translation, which can, decides (`schema.resolve_let_refs`). Nothing may
    render one unresolved.
    """

    name: str
    value: Expr


@dataclass(frozen=True)
class BinaryOp(Expr):
    """A binary operation.

    ``op`` is the *KQL* spelling (``==``, ``=~``, ``has``, ``contains_cs``, …),
    never the SQL one. Preserving the KQL spelling is essential: ``==`` and
    ``=~`` differ only in case sensitivity, and ``has`` is term-based while
    ``contains`` is substring (R2, R3). Collapsing them here would lose exactly
    the distinction the translator must honour.
    """

    op: str
    left: Expr
    right: Expr


@dataclass(frozen=True)
class UnaryOp(Expr):
    op: str
    operand: Expr


@dataclass(frozen=True)
class FunctionCall(Expr):
    name: str
    args: tuple[Expr, ...] = ()


@dataclass(frozen=True)
class NamedExpr(Node):
    """``name = expression``, as used by ``project``, ``extend``, ``summarize``.

    ``name`` is None when the expression is unnamed, in which case the emitter
    derives the output name (R12).
    """

    expr: Expr
    name: str | None = None


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


class Source(Node):
    """Whatever a pipeline starts from."""


@dataclass(frozen=True)
class TableRef(Source):
    """A table, optionally in another database.

    ``database("Sales").Orders`` is Kusto's cross-database reference and it
    lowers to here rather than to a function call: `database()` is not a scalar
    function, it is the first half of a qualified name. DuckDB spells the same
    thing ``"Sales"."Orders"`` once the file is attached, which is what makes
    this a rename rather than a feature.
    """

    name: str
    #: ``None`` means the connection's current database, which is what an
    #: unqualified name means in both languages.
    database: str | None = None
    #: The cluster a `cluster(...).database(...).Table` reference named, kept as
    #: written. It is **not** renderable — there is no cluster here — and must be
    #: resolved to a local database before emitting, or refused. Carried on the
    #: node so the refusal can quote the reference the way the caller wrote it.
    cluster: str | None = None

    @property
    def qualified(self) -> str:
        """``Orders`` or ``Sales.Orders`` — for messages, not for SQL."""
        name = self.name if self.database is None else f"{self.database}.{self.name}"
        return name if self.cluster is None else f"{self.cluster}.{name}"


@dataclass(frozen=True)
class WildcardTableRef(Source):
    """``union UT*`` — a pattern standing for every table whose name matches.

    Kept as a pattern rather than expanded during lowering, because expanding it
    needs the catalog and lowering has no connection. `to_sql` resolves it
    against the schema it is given.
    """

    pattern: str
    database: str | None = None


@dataclass(frozen=True)
class CommandSource(Source):
    """A control command's result, standing in as a table.

    Kusto composes the two dialects: `.show tables | limit 3` runs the command
    and pipes its result through ordinary query operators. The command half has
    no query syntax — it is a closed set of literals, not a grammar — so it
    arrives here already translated, and the pipeline after the first `|` is
    lowered by the normal path with this as its source.

    ``columns`` is what the command produces, needed by the operators that
    resolve names before the query runs (`join` renaming, `extend` ordering).
    """

    sql: str
    columns: tuple[str, ...]
    #: The command as written, for error messages that name what the user typed.
    command: str


@dataclass(frozen=True)
class DataTable(Source):
    """``datatable(col:type, ...) [values...]`` — inlines its own input.

    The bulk of the acceptance corpus is built on this
    (``docs/frequency-scan-results.md``), so it is Wave 1 despite looking exotic.
    """

    columns: tuple[tuple[str, str], ...]  # (name, kql_type)
    values: tuple[Expr, ...]

    @property
    def arity(self) -> int:
        return len(self.columns)


@dataclass(frozen=True)
class PrintSource(Source):
    """``print x = 1 + 1`` — a single-row source."""

    expressions: tuple[NamedExpr, ...]


# ---------------------------------------------------------------------------
# Tabular operators
# ---------------------------------------------------------------------------


class Operator(Node):
    """One stage of a pipeline; consumes a relation and produces one."""


@dataclass(frozen=True)
class Where(Operator):
    predicate: Expr


@dataclass(frozen=True)
class Project(Operator):
    """``project`` — selects and reorders; may compute. Column order matters."""

    expressions: tuple[NamedExpr, ...]


@dataclass(frozen=True)
class Extend(Operator):
    """``extend`` — appends columns, and *replaces* one that already exists."""

    expressions: tuple[NamedExpr, ...]


@dataclass(frozen=True)
class Take(Operator):
    """``take`` / ``limit`` — row order is not guaranteed (R10)."""

    count: int


@dataclass(frozen=True)
class SortKey(Node):
    expr: Expr
    #: KQL sorts **descending** by default — the opposite of SQL (R6).
    ascending: bool = False
    nulls_first: bool | None = None


@dataclass(frozen=True)
class Sort(Operator):
    keys: tuple[SortKey, ...]


@dataclass(frozen=True)
class Top(Operator):
    """``top N by X [asc|desc] [nulls first|last]`` — sort and cut, in one step.

    Kept as its own operator rather than lowered to `Sort` + `Take` so the
    1:1 operator-to-CTE correspondence holds (docs/TRANSLATION.md §1) and the
    emitted SQL reads like the query. The two are equivalent apart from ties,
    and ties are undefined in both (R10).

    One key only — `top 2 by a, b` is a syntax error in Kusto, and in the
    vendored grammar, so `keys` is a tuple purely to share `render_sort_keys`
    with `Sort`.
    """

    count: int
    keys: tuple[SortKey, ...]


@dataclass(frozen=True)
class GetSchema(Operator):
    """``getschema`` — replace the rows with a description of the columns.

    Unusual among operators in that its output does not depend on the input's
    *values* at all, only on its shape. That is what makes it useful as a test:
    it turns "what type is this column" into a row you can assert on.
    """


@dataclass(frozen=True)
class Count(Operator):
    """``count`` — a single row named ``Count``."""

    name: str = "Count"


@dataclass(frozen=True)
class Distinct(Operator):
    """``distinct a, b`` — and, measured, ``distinct B2 = tostring(B)``.

    Expressions, not just column names. The documented syntax is a column list,
    but the emulator accepts a named or bare expression and names the output by
    `summarize`'s rule: `tostring(B)` becomes `B`, `strcat(B,'!')` becomes
    `Column1`. Modelling this as a list of strings dropped the alias and turned
    the function's *name* into a column.

    ``distinct *`` is ``all_columns``, with no expressions: every input
    column, in order, under its own name.
    """

    expressions: tuple[NamedExpr, ...]
    all_columns: bool = False


@dataclass(frozen=True)
class RangeSource(Source):
    """``range name from start to stop step step`` — a generated column.

    Both endpoints are **inclusive**, and the result is empty when the range
    runs backwards.
    """

    name: str
    start: Expr
    stop: Expr
    step: Expr


@dataclass(frozen=True)
class RenderedAggregate(Expr):
    """An aggregate call already translated to SQL, standing in its own place.

    `summarize Revenue = round(sum(Total), 2)` is a **scalar expression over an
    aggregate**, and SQL writes it the same way. So the translation is: render
    the aggregates, put each back where it stood, and render the surrounding
    expression by the ordinary path — which is what keeps the null semantics,
    the operator table and the type sniffing consistent between an expression
    that happens to contain an aggregate and one that does not.

    This node is what "put each back" means. It is produced only by the
    summarize translator and never by lowering, so it cannot become a general
    escape hatch for hand-written SQL.
    """

    sql: str


@dataclass(frozen=True)
class ToScalar(Expr):
    """``toscalar(T)``: the first column of T's first row, evaluated once.

    Measured: not a SQL scalar subquery's "exactly one row" — more rows are
    fine and the first is taken, in T's order when it has one; an empty T is
    a null of the column's type, except a string, which is ``""``. The body
    is its own query, with its own columns: a name it cannot resolve is an
    error (SEM0100), never a column of the row around it. A scalar argument,
    ``toscalar(1)``, is lowered to itself and never reaches this node.
    """

    query: Query


@dataclass(frozen=True)
class RowContext(Expr):
    """A value from the row around a nested query, inside that query's body.

    A scalar function's parameter is bound to its argument, and when the
    argument reads the caller's row — `extend c = f(i)` — the parameter cannot
    reach a `toscalar` or `in (T)` body, which is evaluated once, outside any
    row. Measured, Kusto refuses: CRT0018, "can't use 'i' as it is defined
    outside its row-context scope". Left as the argument's column reference,
    the body would bind it to a column of its *own* that happens to share the
    name. Rendering one is that refusal; it never renders when a column of the
    body's input takes the name first (R23).
    """

    name: str


@dataclass(frozen=True)
class InList(Expr):
    """``x in (a, b, ...)`` and its negated / case-insensitive variants."""

    value: Expr
    items: tuple[Expr, ...]
    negated: bool = False
    case_insensitive: bool = False
    #: A tabular right-hand side: ``x in (SomeTable | project col)``. When set,
    #: ``items`` is empty and membership is tested against the query's first
    #: column.
    subquery: Query | None = None


@dataclass(frozen=True)
class Wildcard(Expr):
    """``*`` in an expression position — only `arg_max`/`arg_min` accept one.

    Carried as a node rather than expanded at lowering time because what it
    stands for is the operator's *input columns*, which the lowerer does not
    have. `render_expr` refuses it, so every other position still reports the
    star rather than silently dropping it.
    """


@dataclass(frozen=True)
class Between(Expr):
    """``x between (low .. high)`` and ``x !between (...)``.

    Its own node rather than a lowered ``x >= low and x <= high`` for two
    reasons. Desugaring would evaluate *value* twice, which KQL does not; and
    the **high bound may be a timespan** — ``t between (datetime(2020-01-01) ..
    3d)`` ends at ``low + 3d``, measured — a decision that needs the static type
    predicates, which live in the emitter and not here.
    """

    value: Expr
    low: Expr
    high: Expr
    negated: bool = False


@dataclass(frozen=True)
class HasList(Expr):
    """``x has_any (a, b, ...)`` / ``x has_all (...)``.

    Deliberately not an :class:`InList`. The grammar groups these with `in`
    (they share ``listEqualityExpression``), but the semantics are the `has`
    family's: each item is matched as a whole **term**, case-insensitively, not
    compared for equality (R3). ``x has_any ("err")`` is false for ``"errors"``
    where ``x in ("err")`` is simply a different question.
    """

    value: Expr
    items: tuple[Expr, ...]
    #: `has_all` requires every item; `has_any` requires one.
    require_all: bool = False
    #: A tabular right-hand side: ``x has_any (T | project col)``.
    subquery: Query | None = None


@dataclass(frozen=True)
class PathStep(Node):
    """One step of a ``dynamic`` access: ``.name``, ``['name']`` or ``[expr]``."""

    #: Set for a property step; None for an index step.
    name: str | None = None
    #: Set for an index step; None for a property step.
    index: Expr | None = None


@dataclass(frozen=True)
class PathAccess(Expr):
    """``d.a.b`` / ``d[0]`` / ``d['a']`` — navigation into a dynamic value.

    A missing property or an out-of-range index yields **null**, never an
    error (docs/TRANSLATION.md R9).
    """

    base: Expr
    steps: tuple[PathStep, ...]


@dataclass(frozen=True)
class ParseSegment(Node):
    """One *(optional skip, literal, optional column)* of a `parse` pattern.

    The grammar groups the pattern this way — `('*')? Text=stringLiteral
    (Column=nameAndOptionalType)?` — which is a friendlier shape than the flat
    list Kusto's own binder walks, because it makes "a column follows a
    literal" and "a `*` precedes a literal" true by construction.
    """

    literal: str
    skip: bool = False
    name: str | None = None
    type: str | None = None


@dataclass(frozen=True)
class Parse(Operator):
    """``parse [kind=] Expression with <pattern>`` and ``parse-where``.

    `drop_unmatched` is `parse-where`: same pattern, but a row that does not
    match — or whose declared conversions do not all succeed — is dropped
    rather than blanked.
    """

    expression: Expr
    segments: tuple[ParseSegment, ...]
    #: ``simple`` (the default), ``regex`` or ``relaxed``.
    kind: str = "simple"
    flags: str | None = None
    drop_unmatched: bool = False
    #: A trailing `*` — parsed, and semantically a no-op: the pattern is not
    #: anchored at the end, so "skip the rest" is what already happens.
    trailing_star: bool = False


@dataclass(frozen=True)
class MvExpandTarget(Node):
    """One column of an ``mv-expand``, with its optional alias and cast.

    ``to typeof(T)`` is a **conversion**, not a declaration: measured, a JSON
    string does not become a long (`'2' to typeof(long)` is null) and a
    fractional number does not become a bool. So the type travels here and the
    emitter decides what converts.
    """

    column: str
    name: str | None = None
    to_type: str | None = None


@dataclass(frozen=True)
class MvExpand(Operator):
    """``mv-expand col`` — one output row per array element.

    Several targets expand in **lockstep**, not as a cross product: the row
    count is the longest one and the shorter ones pad with null.
    """

    targets: tuple[MvExpandTarget, ...]
    #: `with_itemindex=Name` adds a 0-based position column.
    item_index: str | None = None
    #: `limit N` — at most N rows per input row.
    limit: int | None = None
    #: `kind=array` / `bagexpansion=array`: expand a bag to `[key, value]`
    #: pairs instead of single-key bags. `bag` is the default.
    array_expansion: bool = False


@dataclass(frozen=True)
class JoinKey(Node):
    """One equality in a join's ``on`` clause.

    ``on k`` is shorthand for ``$left.k == $right.k``, so both sides default to
    the same name.
    """

    left: str
    right: str


@dataclass(frozen=True)
class Join(Operator):
    """``join kind=... (rightQuery) on keys``.

    The default kind is **innerunique**, which de-duplicates the *left* key set
    before joining. It is NOT a SQL inner join (docs/TRANSLATION.md R5).
    """

    right: Query
    keys: tuple[JoinKey, ...]
    kind: str = "innerunique"


@dataclass(frozen=True)
class Lookup(Operator):
    """``lookup kind=... (rightQuery) on keys`` — enrich rows from a dimension table.

    Deliberately **not** a flavour of :class:`Join`, because two of its defining
    behaviours differ (docs/TRANSLATION.md R14):

    * the default kind is **leftouter**, not `join`'s `innerunique`;
    * the right side's **key columns are dropped** from the output rather than
      carried through with a ``1`` suffix.

    Only `leftouter` and `inner` exist — Kusto rejects every other kind.
    """

    right: Query
    keys: tuple[JoinKey, ...]
    kind: str = "leftouter"


@dataclass(frozen=True)
class Union(Operator):
    """``union [kind=] [withsource=] A, B, ...`` (docs/TRANSLATION.md R15).

    The leading form and the piped form are the *same thing*: measured on the
    emulator, `union A, B` and `A | union B` return identical results, so
    lowering makes the first branch the query's source and the rest these
    branches. Modelling them separately would be two code paths that must not
    disagree.
    """

    branches: tuple[Query, ...]
    #: `outer` keeps the union of column names, `inner` the intersection.
    kind: str = "outer"
    #: `withsource=Name` adds a leading column naming each row's branch.
    with_source: str | None = None
    #: `isfuzzy=true` drops branches whose table does not exist rather than
    #: failing. Only a missing *table* is tolerated; nothing else is.
    isfuzzy: bool = False


@dataclass(frozen=True)
class ProjectAway(Operator):
    """``project-away c1, c2`` — drop columns, keep the rest in order."""

    columns: tuple[str, ...]


@dataclass(frozen=True)
class ProjectRename(Operator):
    """``project-rename new = old`` — rename in place, keeping position."""

    renames: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Summarize(Operator):
    """``summarize agg, ... by key, ...``.

    Grouping keys come **first** in KQL's output, before the aggregates,
    regardless of where they appear in the query text (R12).
    """

    aggregates: tuple[NamedExpr, ...]
    by: tuple[NamedExpr, ...] = ()


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------


@dataclass
class Query(Node):
    """A complete query: a source followed by zero or more operators."""

    source: Source
    operators: list[Operator] = field(default_factory=list)
    #: ``let`` bindings, in declaration order.
    lets: list[tuple[str, Query | Expr]] = field(default_factory=list)
    #: ``declare query_parameters`` declarations, in declaration order. Values
    #: are supplied at execution time, not here.
    parameters: list[ParameterDeclaration] = field(default_factory=list)
    #: A `let` body written `materialize(…)`: evaluated once however often it is
    #: read. It only matters for a body that calls a volatile function — every
    #: other body answers the same either way — so it is otherwise ignored.
    materialized: bool = False

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        ops = " | ".join(type(o).__name__ for o in self.operators)
        return f"<Query {type(self.source).__name__}{' | ' + ops if ops else ''}>"


# ---------------------------------------------------------------------------
# Graphs (docs/graph-proposal.md, TRANSLATION.md R25)
#
# A graph exists only at translation time. `make-graph` and the graph
# operators after it lower to one `GraphSource`, which produces a table like
# any other source; the tabular operators after the graph operator follow it
# as an ordinary pipeline.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeTable(Node):
    """``with Nodes on Key`` — one of at most two node tables."""

    query: Query
    key: str


@dataclass(frozen=True)
class MarkComponents(Node):
    """``graph-mark-components [kind=weak|strong] [with_component_id=Name]``."""

    kind: str = "weak"
    name: str = "ComponentId"


@dataclass(frozen=True)
class MakeGraph(Node):
    """``Edges | make-graph Src --> Tgt [with N1 on K1 [, N2 on K2] | with_node_id=X]``.

    ``components`` are the `graph-mark-components` applied to the graph, in
    order; each adds a node property.
    """

    edges: Query
    source: str
    target: str
    nodes: tuple[NodeTable, ...] = ()
    node_id: str | None = None
    partition: str | None = None
    components: tuple[MarkComponents, ...] = ()


@dataclass(frozen=True)
class PatternNode(Node):
    """``(name)``; an anonymous ``()`` gets a hidden name no query can spell."""

    name: str
    anonymous: bool = False


@dataclass(frozen=True)
class PatternEdge(Node):
    """``-[name]->``, ``<--``, ``-[name*lo..hi]-`` …

    ``direction`` is ``"out"`` (left to right), ``"in"`` (right to left) or
    ``"any"``. ``low``/``high`` are None for a single edge, and the bounds of a
    variable-length edge otherwise — expressions, since a `let` may supply one,
    and integer literals once the `let`s are resolved.
    """

    name: str
    direction: str
    anonymous: bool = False
    low: Expr | None = None
    high: Expr | None = None

    @property
    def variable(self) -> bool:
        return self.low is not None


@dataclass(frozen=True)
class Pattern(Node):
    """One comma-separated sequence: ``nodes[0] edges[0] nodes[1] …``."""

    nodes: tuple[PatternNode, ...]
    edges: tuple[PatternEdge, ...]


@dataclass(frozen=True)
class GraphMatch(Node):
    """``graph-match`` — or ``graph-shortest-paths`` when *shortest* is set."""

    patterns: tuple[Pattern, ...]
    project: tuple[NamedExpr, ...]
    where: Expr | None = None
    cycles: str = "unique_edges"
    #: ``"any"`` or ``"all"`` for `graph-shortest-paths`; None for `graph-match`.
    shortest: str | None = None


@dataclass(frozen=True)
class GraphToTable(Node):
    """``graph-to-table nodes`` or ``graph-to-table edges``."""

    kind: str


@dataclass(frozen=True)
class GraphSource(Source):
    """A graph and the one operator that turns it back into a table."""

    graph: MakeGraph
    consumer: GraphMatch | GraphToTable


@dataclass(frozen=True)
class GraphVar(Expr):
    """A pattern variable used whole: a node's or edge's bag, or a path."""

    name: str


@dataclass(frozen=True)
class GraphProperty(Expr):
    """``v.prop`` — a property of a node or (single) edge variable.

    On a variable-length edge it means ``map(v, prop)``, which Kusto allows in
    `project` and refuses in `where` (SEM1054).
    """

    var: str
    prop: str


@dataclass(frozen=True)
class GraphElement(Expr):
    """A bare name inside ``map``/``all``/``any``: the element's property.

    Measured: the property wins over a `let` of the same name, and a name that
    is no property reaches the `let`. *fallback* is that `let`, filled in by
    the substitution pass.
    """

    name: str
    fallback: Expr | None = None


@dataclass(frozen=True)
class GraphCall(Expr):
    """A graph function.

    ``map``/``all``/``any`` carry *body*, and *inner* for ``inner_nodes(p)``.
    ``node_degree_in``/``node_degree_out``/``labels``/``node_id`` carry only
    *var* — or none, inside a ``map``/``all``/``any`` body, meaning the element.
    """

    name: str
    var: str | None = None
    inner: bool = False
    body: Expr | None = None
