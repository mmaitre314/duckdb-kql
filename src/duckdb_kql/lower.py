"""Lowering — concrete syntax tree to IR (pipeline stage 2).

This is the only module that knows about ANTLR. It walks the generated tree and
produces ``ir`` nodes, raising ``KqlUnsupportedError`` for anything outside the
current wave so partial coverage fails loudly rather than silently.

Dispatch is by context **class name** rather than by visitor subclassing: the
generated visitor has hundreds of methods, most irrelevant, and a name-keyed
table keeps the supported surface readable and greppable.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as _dt
import re
from collections.abc import Callable, Iterator
from typing import Any

from . import ir
from ._antlr.KqlParser import KqlParser
from ._state import State
from .clusters import Resolved
from .entity_groups import Entity, ResolvedGroups, resolve_group
from .errors import KqlError, KqlSchemaError, KqlUnsupportedError, SourceSpan
from .params import ParameterDeclaration, normalize_type
from .parser import parse
from .stored_functions import ResolvedFunctions, StoredFunction, lookup, registered_names

__all__ = ["lower", "parse_entity_reference", "qualify", "query_parameters"]

#: Query-scope scalar bindings — `let` values and query parameters — keyed by
#: the KQL name they were declared under, substituted into the IR before
#: translation.
Scalars = dict[str, ir.Expr]

# KQL binary operator spellings preserved verbatim into the IR (see ir.BinaryOp).
_BINARY_TEXT_OPS = {
    "==", "!=", "<>", "=~", "!~", "<", "<=", ">", ">=",
    "+", "-", "*", "/", "%",
    "and", "or",
    "has", "!has", "has_cs", "!has_cs",
    "contains", "!contains", "contains_cs", "!contains_cs",
    "startswith", "!startswith", "startswith_cs", "!startswith_cs",
    "endswith", "!endswith", "endswith_cs", "!endswith_cs",
    "hasprefix", "!hasprefix", "hasprefix_cs", "!hasprefix_cs",
    "hassuffix", "!hassuffix", "hassuffix_cs", "!hassuffix_cs",
    "matches regex", "matchesregex",
}


def _cls(node: Any) -> str:
    return type(node).__name__.removesuffix("Context")


#: The parameter rules `join`, `lookup`, `union` and `macro-expand` read;
#: `summarize` and `mv-expand` take `StrictQueryOperatorParameter` instead.
_PARAMETER_RULES = ("RelaxedQueryOperatorParameter", "QueryOperatorParameter")


def _parameter(node: Any) -> tuple[str, str]:
    """An operator parameter's `name = value`, each stripped of whitespace.

    The name is returned as written, not folded: several refusals quote it
    back, and what they quote is behaviour (M3). Every parameter rule in the
    grammar requires the `=`, so the value is always the text after it.
    """
    name, _, value = node.getText().partition("=")
    return name.strip(), value.strip()


def _span(node: Any) -> SourceSpan | None:
    tok = getattr(node, "start", None)
    return SourceSpan(tok.line, tok.column) if tok is not None else None


def _unsupported(node: Any, what: str | None = None) -> KqlUnsupportedError:
    name = what or _cls(node)
    text = node.getText()[:60] if hasattr(node, "getText") else ""
    return KqlUnsupportedError(
        name,
        span=_span(node),
        hint=f"not implemented in this wave; near {text!r}" if text else None,
    )


def _children(node: Any) -> list[Any]:
    return [c for c in (getattr(node, "children", None) or []) if hasattr(c, "getText")]


def _rule_children(node: Any) -> list[Any]:
    return [c for c in _children(node) if type(c).__name__.endswith("Context")]


#: The three shapes a *name* takes in the grammar.
#:
#: `identifierOrKeywordOrEscapedName: identifierName | keywordName | escapedName`
#: — so most of KQL's keywords are legal names, and the parser only builds one of
#: these where a name is allowed. Seeing one means the grammar has already
#: decided it is a name, which is what makes reading it as one safe.
#:
#: Before this, a column called `id`, `count`, `by` or `range` reached the
#: lowerer as `KeywordName` and was reported as an unsupported *construct* — a
#: message about the language when the problem was one column's name. Kusto
#: accepts all of them, and `['...']` exists precisely to name things a plain
#: identifier cannot.
_NAME_KINDS = ("IdentifierName", "KeywordName", "EscapedName")


def _name_text(node: Any) -> str | None:
    """The name a node spells, or ``None`` if it does not spell one."""
    kind = _cls(node)
    if kind in ("IdentifierName", "KeywordName"):
        text: str = node.getText()
        return text
    if kind == "EscapedName":
        # `['my column']` — the name is the string's *value*, not its source
        # text, so quoting and escaping are resolved in exactly one place. Using
        # getText() here would produce a column literally called `['my column']`.
        literals = _find_all(node, "StringLiteralExpression")
        return _literal_string(literals[0]) if literals else None
    return None


def _find_name_nodes(node: Any) -> list[Any]:
    """Every name node under *node*, in source order, without descending into one.

    Deliberately **not** a blanket replacement for searching `IdentifierName`:
    a function name is a `KeywordName` too — `summarize ... by bin(t, 1h)` has
    one — so this is only used where the grammar allows nothing but names.
    """
    if _cls(node) in _NAME_KINDS:
        return [node]
    found: list[Any] = []
    for child in _rule_children(node):
        found.extend(_find_name_nodes(child))
    return found


def _find_names(node: Any) -> list[str]:
    return [text for n in _find_name_nodes(node) if (text := _name_text(n)) is not None]


def _collapse(node: Any) -> Any:
    """Skip pass-through rules that wrap exactly one child rule.

    The grammar has deep chains such as ``expression -> pipeExpression ->
    beforePipeExpression -> unnamedExpression -> ...``. Collapsing them keeps the
    lowering code focused on nodes that actually carry meaning.
    """
    while True:
        kids = _rule_children(node)
        if len(kids) == 1 and len(_children(node)) == 1:
            node = kids[0]
        else:
            return node


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------


def _lower_expr(node: Any) -> ir.Expr:
    node = _collapse(node)
    kind = _cls(node)

    if kind in _NAME_KINDS:
        name = _name_text(node)
        if name is not None:
            return ir.ColumnRef(name)

    if kind in ("LongLiteralExpression", "IntLiteralExpression"):
        bits = 64 if kind[0] == "L" else 32
        return _typed_literal(node, "long" if bits == 64 else "int", _integer_literal(bits))

    if kind in ("RealLiteralExpression", "DecimalLiteralExpression"):
        return _typed_literal(node, "real", float)

    if kind == "StringLiteralExpression":
        return ir.Literal(_string_literal(node), "string")

    if kind == "BooleanLiteralExpression":
        return _typed_literal(node, "bool", lambda t: t.strip().lower() == "true")

    if kind == "DateTimeLiteralExpression":
        return _typed_literal(node, "datetime", str)

    if kind == "TimeSpanLiteralExpression":
        return _typed_literal(node, "timespan", str)

    if kind == "GuidLiteralExpression":
        return _typed_literal(node, "guid", str)

    if kind in (
        "LiteralExpression", "NumericLiteralExpression", "NumberLikeLiteralExpression",
        # Sign/unsigned wrappers carry the real literal as their only child.
        "SignedLiteralExpression", "UnsignedLiteralExpression",
        "SignedLongLiteralExpression", "SignedRealLiteralExpression",
    ):
        inner = _rule_children(node)
        if inner:
            return _lower_expr(inner[0])
        return _lower_bare_literal(node)

    if kind in (
        "AdditiveExpression", "MultiplicativeExpression", "RelationalExpression",
        "LogicalAndExpression", "LogicalOrExpression", "StringOperatorExpression",
        "StringBinaryOperatorExpression", "StringBinaryExpression",
        "StringEqualityExpression",
    ):
        return _lower_binary(node)

    if kind == "EqualityExpression":
        return _lower_equality(node)

    if kind == "DynamicLiteralExpression":
        return _lower_dynamic_literal(node)

    if kind == "FunctionCallOrPathPathExpression":
        return _lower_path(node)

    if kind in ("EqualsEqualityExpression", "ListEqualityExpression",
                "BetweenEqualityExpression"):
        # PATCH 002 moved the left operand onto the parent, so these carry only
        # the operator and the right-hand side. Lowering one on its own would
        # quietly answer the right operand alone — which is how `where s ==
        # "abc"` once became `where s`. `_lower_equality` is the only way in.
        raise _unsupported(node, "binary-expression")

    if kind == "StarExpression":
        # Legal only as an `arg_max`/`arg_min` argument; `render_expr` refuses
        # it anywhere else, so it is carried rather than resolved here — what it
        # expands to is the operator's input columns, which this does not know.
        return ir.Wildcard()

    if kind == "ParenthesizedExpression":
        inner = _rule_children(node)
        if inner:
            return _lower_expr(inner[0])

    if kind in ("NamedFunctionCallExpression", "FunctionCallExpression", "CountExpression"):
        return _lower_function_call(node)

    if kind in ("NamedExpression", "ArgumentExpression"):
        # A named expression in scalar position: take the value side.
        kids = _rule_children(node)
        if len(kids) == 2:
            return _lower_expr(kids[1])
        if len(kids) == 1:
            return _lower_expr(kids[0])

    if kind == "UnaryMinusExpression":
        return ir.UnaryOp("-", _lower_expr(_rule_children(node)[0]))
    if kind == "UnaryPlusExpression":
        return _lower_expr(_rule_children(node)[0])

    if kind == "InvocationExpression":
        # The grammar spells a unary operator as a leading token on
        # `invocationExpression`, so `-1` never reaches UnaryMinusExpression.
        # Without this, `d[-1]` was reported unsupported.
        kids = _children(node)
        rules = _rule_children(node)
        if len(kids) == 2 and len(rules) == 1:
            op = kids[0].getText().strip().lower()
            operand = _lower_expr(rules[0])
            if op == "-":
                if isinstance(operand, ir.Literal) and isinstance(
                    operand.value, (int, float)
                ):
                    return ir.Literal(-operand.value, operand.kind)
                return ir.UnaryOp("-", operand)
            if op == "+":
                return operand
            if op in ("not", "!"):
                return ir.UnaryOp("not", operand)

    if kind == "ToScalarExpression":
        return _lower_toscalar(node)

    raise _unsupported(node, f"expression:{kind}")


def _lower_toscalar(node: Any) -> ir.Expr:
    """``toscalar(T)`` — see `ir.ToScalar` for what was measured.

    A scalar argument is its value (`toscalar(1)` is 1, measured) but still
    evaluated **once**: measured, `toscalar(rand(1000))` read twice is one
    number where `rand(1000)` read twice is two. So it is `toscalar(print e)`,
    and the node's CTE does the rest. A bare name is lowered as a table,
    because which it is is not known here; substitution makes it the scalar
    form when a scalar `let` binds it (`_substitute_once`).
    """
    # `toscalar kind=nooptimization (…)` is a hint to Kusto's planner, and
    # measured, it answers the same. (Inside the brackets it is SYN0002 there,
    # and a syntax error here too.)
    value = node.Expression
    if value is None:
        raise _unsupported(node, "toscalar")
    if _is_tabular_value(value, {}):
        return ir.ToScalar(_lower_query_node(value))
    return _scalar_toscalar(_lower_expr(value))


def _scalar_toscalar(expr: ir.Expr) -> ir.ToScalar:
    """`toscalar(e)` for a scalar *e*: the one row of `print e`."""
    return ir.ToScalar(ir.Query(ir.PrintSource((ir.NamedExpr(expr),)), []))


def _literal_text(node: Any) -> str:
    text: str = node.getText().strip()
    return text


def _typed_literal(
    node: Any, kind: str, convert: Callable[[str], ir.LiteralValue]
) -> ir.Literal:
    """Lower a literal, unwrapping the ``type(value)`` form.

    KQL allows an explicitly-typed literal — ``long(5)``, ``datetime(2015-01-01)``
    — and, importantly, a *typed null*: ``int(null)``. Feeding that raw text to
    ``int()`` used to raise a bare ValueError out of the public API.
    """
    text = _literal_text(node)

    # Unwrap `typename(...)`, e.g. int(null) / long(5) / datetime(2015-01-01).
    if text.endswith(")") and "(" in text:
        head, _, inner = text.partition("(")
        if head.strip().isidentifier():
            text = inner[:-1].strip()

    # The argument may itself be quoted -- `datetime('2015-01-01')` is as legal
    # as `datetime(2015-01-01)`. Keeping the quotes produced `TIMESTAMP
    # '''2015-01-01'''`, which DuckDB reads as a different string entirely.
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = _string_value(text)

    if text.lower() in ("null", ""):
        # A **typed** null keeps its type: `gettype(long(null))` is `long`,
        # so it renders as `CAST(NULL AS BIGINT)` (render_literal).
        return ir.Literal(None, kind)

    if kind == "datetime":
        text = _datetime_parts_to_iso(text)

    try:
        return ir.Literal(convert(text), kind)
    except _Unparseable as e:
        raise KqlUnsupportedError(
            f"literal:{kind}", span=_span(node),
            hint=f"{e} could not be parsed as a literal of type '{kind}' (Kusto: SYN0002)",
        ) from None
    except (ValueError, TypeError) as e:
        raise _unsupported(node, f"literal:{kind}") from e


class _Unparseable(ValueError):
    """An integer literal Kusto refuses to parse — measured, SYN0002."""


_DECIMAL = r"[+-]?[0-9]+"
_HEX_DIGITS = r"0[xX][0-9a-fA-F]+"


def _integer_literal(bits: int) -> Callable[[str], int]:
    """The value of an `int(…)` (32-bit) or `long(…)` (64-bit) literal.

    Measured: decimal digits must fit the type — `int(2147483648)` and
    `long(9223372036854775808)` are SYN0002, as is `int(1.0)` — and a leading
    zero is decimal (`int(010)` is 10). Hex is read **unsigned** and wraps:
    `int(0xFFFFFFFF)` is -1, `long(0x10)` is 16, and a signed one,
    `int(-0x10)`, is SYN0002. Python's `int()` read none of the hex forms and
    range-checked nothing, so `int(-2147483649)` answered where Kusto refuses.
    """

    def convert(text: str) -> int:
        body = text.strip()
        unsigned = body.lstrip("+-")
        hexadecimal = unsigned[:2].lower() == "0x"
        # Python's int() also reads `1_0` and non-ASCII digits; Kusto refuses
        # both (SYN0002, measured), so the digits are checked first.
        if not re.fullmatch(_HEX_DIGITS if hexadecimal else _DECIMAL, body):
            raise _Unparseable(repr(body))
        value = int(unsigned[2:], 16) if hexadecimal else int(body, 10)
        if hexadecimal:
            if value >= 1 << bits:
                raise _Unparseable(repr(body))
            return value - (1 << bits) if value >= 1 << (bits - 1) else value
        if not -(1 << (bits - 1)) <= value < 1 << (bits - 1):
            raise _Unparseable(repr(body))
        return value

    return convert


#: `datetime(2025, 6)` and `datetime(2025, 6, 14)` — year/month/day as separate
#: numbers. Measured on the emulator: a **fourth** part is an error there, so
#: this is not `make_datetime`'s hour/minute form under another name.
_DATETIME_PARTS = re.compile(
    r"^\s*(\d{1,4})\s*,\s*(\d{1,2})\s*(?:,\s*(\d{1,2})\s*)?$"
)


def _datetime_parts_to_iso(text: str) -> str:
    """`2025, 6, 14` -> `2025-06-14`; anything else is returned untouched.

    KQL spells a datetime literal two ways and only one of them is a date
    string. The comma form reached the emitter as the text `'2025, 6, 14'`,
    which no date parser accepts, so it became **null** — a silent wrong answer
    that outlived its own corpus cases, because the two queries using it were
    refused for an unrelated reason (a `let` function) and so never ran.

    The **single-number** form is deliberately left alone. It is not "a year":
    measured, `datetime(2025)` is 2025-01-01, `datetime(20250614)` is
    2025-06-14, and `datetime(1)` is one second past the epoch — at least three
    rules selected by magnitude and digit count, which six samples do not
    establish. It stays null here rather than being guessed at.
    """
    if "," not in text:
        return text
    found = _DATETIME_PARTS.match(text)
    if found is None:
        return text
    year, month, day = found.group(1), found.group(2), found.group(3) or "1"
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def _lower_bare_literal(node: Any) -> ir.Expr:
    text = node.getText().strip()
    if text.lower() in ("true", "false"):
        return ir.Literal(text.lower() == "true", "bool")
    try:
        return ir.Literal(int(text), "long")
    except ValueError:
        pass
    try:
        return ir.Literal(float(text), "real")
    except ValueError:
        pass
    if text[:1] in ("'", '"'):
        return ir.Literal(_string_value(text), "string")
    raise _unsupported(node, "literal")


def _string_literal(node: Any) -> str:
    """Decode a ``StringLiteralExpression``, which may be **several** literals.

    KQL concatenates adjacent string literals the way C does — measured,
    ``print x = 'a' 'b'`` is `ab`, and so is ``'a'"b"``. The lexer has already
    split them into one token child each, which is the only place the boundary
    survives: ``getText()`` drops the whitespace, so ``@'a' 'b'`` (two verbatim
    literals, `ab`) and ``@'a''b'`` (one verbatim literal holding a doubled
    quote, `a'b`) arrive as the same string. Decoding the children rather than
    the text keeps them apart.
    """
    children = list(getattr(node, "children", None) or [])
    if not children:
        return _string_value(node.getText())
    return "".join(_string_value(c.getText()) for c in children)


def _string_value(text: str) -> str:
    """Decode one KQL string literal, including the ``@`` verbatim form."""
    verbatim = text.startswith("@")
    if verbatim:
        text = text[1:]
    quote = text[0] if text[:1] in "'\"" else ""
    if quote and len(text) >= 2 and text[-1] == quote:
        body = text[1:-1]
    else:
        body = text
    if verbatim:
        # A verbatim literal has no backslash escapes; the one escape it does
        # have is a **doubled quote**. Measured, `@'a''b'` is `a'b` where the
        # non-verbatim `'a''b'` is two literals and reads `ab`.
        return body.replace(quote * 2, quote) if quote else body
    out, i = [], 0
    escapes = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"', "0": "\0"}
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            out.append(escapes.get(body[i + 1], body[i + 1]))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _op_text(node: Any) -> str:
    """The operator spelling, from a token or an ``*Operator`` rule node.

    `getText()` drops whitespace, so the two-word `matches regex` arrives
    glued together.
    """
    text = node.getText().strip().lower()
    return "matches regex" if text == "matchesregex" else text


def _lower_equality(node: Any) -> ir.Expr:
    """``a == b``, ``a in (...)``, ``a between (x .. y)`` — PATCH 002's shape.

    Upstream writes each of these as its own rule beginning with
    `Left=relationalExpression`, which costs ALL(*) an entire expression of
    lookahead before the operator can tell it which rule it is in — 42% of all
    prediction time, measured. The grammar now parses the left operand once and
    hangs the operator and its right-hand side off a *tail* whose alternative
    labels are the names upstream gave the rules, so the context classes the
    dispatch reads are unchanged and only the position of `Left` moved.

    With no tail there is one child and `_collapse` has already stepped through
    it, so reaching here with one child means a node that only *looks* like a
    pass-through; it is lowered rather than refused for the same reason
    `_collapse` exists.
    """
    kids = _rule_children(node)
    if len(kids) == 1:
        return _lower_expr(kids[0])
    if len(kids) != 2:
        raise _unsupported(node, "binary-expression")
    left, tail = kids
    kind = _cls(tail)
    if kind == "EqualsEqualityExpression":
        return _lower_binary(tail, left=_lower_expr(left))
    # `_list_operator_text` and the operator scan read the *token*, which sits
    # on the tail; only the operand list needs the left putting back in front.
    if kind == "ListEqualityExpression":
        return _lower_in_list(tail, [left, *_rule_children(tail)])
    if kind == "BetweenEqualityExpression":
        return _lower_between(tail, [left, *_rule_children(tail)])
    raise _unsupported(tail, "binary-expression")


def _lower_binary(node: Any, left: ir.Expr | None = None) -> ir.Expr:
    """Fold a binary chain left-associatively.

    *left* seeds the fold for a node whose left operand lives on its **parent**
    — the shape PATCH 002 gives `a == b`, where this node holds `== b` alone.

    The grammar uses two different shapes for binary expressions, and both
    occur in Wave 1:

    * **flat** — ``left '==' right`` (equality), where the operator is a bare
      token sitting between two operand rules;
    * **nested** — ``left (Operation)*`` (arithmetic, string operators), where
      each ``*Operation`` node holds *both* the operator and its right operand.
      The operator inside may itself be a rule (``StringBinaryOperator``) rather
      than a token, which is why operators are read via ``_op_text``.

    Handling only one shape silently returns the left operand alone — which is
    how ``where s == "abc"`` once became ``where s``.
    """
    kids = _children(node)
    rules = [k for k in kids if type(k).__name__.endswith("Context")]
    if not rules:
        raise _unsupported(node, "binary-expression")

    operations = [k for k in rules if _cls(k).endswith("Operation")]

    if operations:
        result = _lower_expr(rules[0])
        for part in operations:
            inner = _children(part)
            if len(inner) < 2:
                raise _unsupported(part, "binary-operation")
            op = _op_text(inner[0])
            right = [c for c in inner[1:] if type(c).__name__.endswith("Context")]
            if not right:
                raise _unsupported(part, "binary-operation")
            if op not in _BINARY_TEXT_OPS:
                raise _unsupported(part, f"operator:{op}")
            result = ir.BinaryOp(op, result, _lower_expr(right[-1]))
        return result

    # Flat shape: operand (token operand)*
    folded: ir.Expr | None = left
    pending_op: str | None = None
    for child in kids:
        if type(child).__name__.endswith("Context"):
            operand = _lower_expr(child)
            if folded is None:
                folded = operand
            elif pending_op is not None:
                folded = ir.BinaryOp(pending_op, folded, operand)
                pending_op = None
            else:
                raise _unsupported(node, "binary-expression")
        else:
            pending_op = _op_text(child)
            if pending_op not in _BINARY_TEXT_OPS:
                raise _unsupported(node, f"operator:{pending_op}")

    if folded is None:
        raise _unsupported(node, "binary-expression")
    return folded


@dataclasses.dataclass(frozen=True)
class LetFunction:
    """A scalar function declared by `let`, kept as its lowered body.

    ``parameters`` is ``(name, default)`` in declaration order; the declared
    type is not carried, because the body is inlined rather than bound and
    DuckDB types the result from the argument that arrives. A missing default
    is None, which makes the argument required.
    """

    name: str
    parameters: tuple[tuple[str, ir.Expr | None], ...]
    body: ir.Expr | None = None
    #: The name of the **tabular** parameter, when the function takes one. Such
    #: a function is a *pipeline*, not an expression: it is reached by `invoke`
    #: rather than by being called, and `operators` holds its body.
    tabular: str | None = None
    operators: tuple[ir.Operator, ...] = ()


def _lower_function_call(node: Any) -> ir.Expr:
    """Lower ``name(arg, ...)``.

    Shape: ``NamedFunctionCallExpression -> SimpleNameReference '(' Argument* ')'``.
    """
    _LET_FUNCTIONS = _LET_FUNCTIONS_STATE.get()
    kids = _rule_children(node)
    if not kids:
        return ir.FunctionCall(node.getText().rstrip("()"))
    name = kids[0].getText()
    declared = _LET_FUNCTIONS.get(name)
    if declared is None and _stored(name, None) is not None:
        # Before the arguments: a refusal here is what sends `x in (F())` to
        # its tabular reading, and an argument's error would pre-empt it.
        raise KqlUnsupportedError(
            f"function:{name}",
            span=_span(node),
            hint=f"{name!r} is a stored function, and it is tabular: a tabular "
            "expression is not expected here (Kusto: SEM0085)",
        )
    args = tuple(_lower_expr(k) for k in kids[1:])
    if declared is not None:
        return _inline_let_function(node, declared, args)
    return ir.FunctionCall(name, args)


def _inline_let_function(
    node: Any, declared: LetFunction, args: tuple[ir.Expr, ...]
) -> ir.Expr:
    """Substitute *args* into the function's body, in place of the call.

    Inlined rather than registered as a DuckDB UDF because a `let` function is
    a *query-scope* binding, like every other `let` here: it disappears with the
    query, and turning one into a connection-level object would outlive it.

    Parameters substitute by name over the body's `ColumnRef`s, which is exactly
    Kusto's scoping — measured, a parameter **shadows a column of the same
    name**: with a column `s` in scope, `F('xy')` over `let F = (s:string) {
    strlen(s) }` answers 2, the argument's length, not the column's.
    """
    assert declared.body is not None
    binding = _bind_let_arguments(node, declared, args)
    # `_substitute` walks the whole IR and is typed Any for that reason; the
    # body went in as an Expr and a substitution cannot change that.
    inlined: ir.Expr = _substitute(declared.body, binding)
    return inlined


def _bind_let_arguments(
    node: Any, declared: LetFunction, args: tuple[ir.Expr, ...]
) -> Scalars:
    """Match call arguments to *declared*'s scalar parameters, defaults included.

    Shared by a scalar call and by `invoke`, whose scalar arguments bind the
    same way — the tabular parameter is the pipeline and never appears here.
    """
    required = [name for name, default in declared.parameters if default is None]
    if len(args) > len(declared.parameters) or len(args) < len(required):
        raise KqlUnsupportedError(
            f"let function:{declared.name}",
            span=_span(node),
            hint=f"takes {len(required)}..{len(declared.parameters)} arguments, "
            f"got {len(args)}",
        )
    binding: Scalars = {}
    for i, (name, default) in enumerate(declared.parameters):
        value = args[i] if i < len(args) else default
        assert value is not None  # a missing default is a required parameter
        binding[name] = value
    return binding


def _lower_named(node: Any) -> ir.NamedExpr:
    """Lower ``name = expr`` (or a bare expression).

    The name arrives as a ``NamedExpressionNameClause`` that *includes* the
    trailing ``=`` token, so take the identifier out of it rather than the
    clause's raw text.
    """
    node = _collapse(node)
    if _cls(node) in ("NamedExpression", "ArgumentExpression"):
        kids = _rule_children(node)
        if len(kids) == 2 and _cls(kids[0]) == "NamedExpressionNameClause":
            names = _find_names(kids[0])
            name = names[0] if names else kids[0].getText().rstrip("= ")
            return ir.NamedExpr(_lower_expr(kids[1]), name)
        if len(kids) == 1:
            return ir.NamedExpr(_lower_expr(kids[0]))
    return ir.NamedExpr(_lower_expr(node))


# ---------------------------------------------------------------------------
# Sources and operators
# ---------------------------------------------------------------------------


def _lower_source(node: Any) -> ir.Source:
    _SCOPE = _SCOPE_STATE.get()
    node = _collapse(node)
    kind = _cls(node)

    if kind in _NAME_KINDS:
        name = _name_text(node)
        if name is not None:
            if _SCOPE is not None and name == _SCOPE[0]:
                # Kusto: "SEM0608: Unexpected entity in entity_group. Entity
                # group allows only entities with qualified names." The scope
                # stands for a *database*, so it needs a table after it.
                raise _unsupported(
                    node,
                    f"macro-expand scope {name!r} used as a table — "
                    f"write {name}.TableName",
                )
            return _stored_bare_source(node, name) or ir.TableRef(name)

    if kind == "FunctionCallOrPathPathExpression":
        scoped = _lower_scoped_table(node)
        if scoped is not None:
            return scoped
        qualified = _lower_qualified_table(node)
        if qualified is not None:
            return _stored_qualified_bare(node, qualified) or qualified

    if kind == "NamedFunctionCallExpression":
        called = _stored_call_source(node)
        if called is not None:
            return called

    if kind == "DotCompositeFunctionCallExpression":
        called = _stored_qualified_source(node)
        if called is not None:
            return called

    if kind == "RangeExpression":
        kids = _rule_children(node)
        if len(kids) != 4:
            raise _unsupported(node, "range")
        names = _find_names(kids[0])
        return ir.RangeSource(
            names[0] if names else kids[0].getText(),
            _lower_expr(kids[1]),
            _lower_expr(kids[2]),
            _lower_expr(kids[3]),
        )

    if kind == "DataTableExpression":
        cols, values = [], []
        for decl in _find_all(node, "RowSchemaColumnDeclaration"):
            parts = _rule_children(decl)
            names = _find_names(parts[0])
            cols.append((names[0] if names else parts[0].getText(),
                         parts[1].getText().lower()))
        for child in _rule_children(node):
            # Values are everything outside the schema declaration.
            if _cls(child).startswith("RowSchema"):
                continue
            values.append(_lower_expr(child))
        return ir.DataTable(tuple(cols), tuple(values))

    if kind == "PrintOperator":
        exprs = [_lower_named(c) for c in _rule_children(node)]
        return ir.PrintSource(tuple(exprs))

    # A bare scalar expression is a legal query (an implicit single-row print).
    try:
        return ir.PrintSource((ir.NamedExpr(_lower_expr(node)),))
    except KqlUnsupportedError:
        raise _unsupported(node, f"source:{kind}") from None


def _lower_qualified_table(node: Any) -> ir.TableRef | None:
    """``database("Sales").Orders`` -> ``TableRef("Orders", database="Sales")``.

    Returns ``None`` when the path is not a cross-database table reference, so
    the caller falls through to its own error rather than this one guessing.

    `cluster(...)` is refused rather than ignored. A cross-*cluster* reference
    names a service that does not exist here; quietly treating
    ``cluster("prod").database("Sales").Orders`` as the local `Sales` would
    answer a question about production with local data, which is the one failure
    this package exists to prevent.
    """
    root, *operations = _rule_children(node)
    call = _find_all(root, "NamedFunctionCallExpression")
    if not call:
        return None
    name_nodes = _rule_children(call[0])
    function = name_nodes[0].getText().lower() if name_nodes else ""

    if function == "cluster":
        resolved = _lower_cluster_table(call, operations)
        if resolved is None:
            raise _unsupported(
                node,
                "cluster() — expected cluster(...).database(...).Table",
            )
        return resolved
    if function != "database":
        return None

    literals = _find_all(call[0], "StringLiteralExpression")
    if len(literals) != 1:
        return None
    database = _literal_string(literals[0])
    if database is None:
        return None

    # Exactly one `.Name` after it. `database("X").Y.Z` is not a table.
    names = [n for op in operations for n in _find_names(op)]
    if len(names) != 1:
        return None
    return ir.TableRef(names[0], database=database)


def _lower_cluster_table(calls: list[Any], operations: list[Any]) -> ir.TableRef | None:
    """``cluster("c").database("d").T`` -> ``TableRef("T", database="d", cluster="c")``.

    The cluster is **recorded, not resolved**: whether some local database may
    stand in for it is a question for `qualify()`, which holds the mapping.
    Keeping the text lets the refusal quote the reference as the caller wrote it.

    Kusto requires the database — ``cluster("c").T`` is a semantic error
    (SEM0048, "database name must be explicit if the cluster value is set") — so
    anything of another shape is not a table reference and returns ``None`` for
    the caller to report in its own words.

    Both calls sit under the path's *root* as one
    ``DotCompositeFunctionCallExpression``; only ``.T`` is an operation.
    """
    if len(calls) != 2:
        return None
    cluster = _single_string_argument(calls[0], "cluster")
    database = _single_string_argument(calls[1], "database")
    if cluster is None or database is None:
        return None

    names = [n for op in operations for n in _find_names(op)]
    if len(names) != 1:
        return None
    return ir.TableRef(names[0], database=database, cluster=cluster)


def _single_string_argument(call: Any, expected: str) -> str | None:
    """The one string argument of ``expected(...)``, or ``None`` if it is not that."""
    names = _rule_children(call)
    if not names or names[0].getText().lower() != expected:
        return None
    literals = _find_all(call, "StringLiteralExpression")
    if len(literals) != 1:
        return None
    return _literal_string(literals[0])


def _literal_string(node: Any) -> str | None:
    """The value of a string-literal node, or ``None`` if it is not one.

    Routed through :func:`_lower_expr` rather than reading the text, so quoting
    and escaping are decided in exactly one place — `database('a\\'b')` cannot
    mean one thing here and another everywhere else.
    """
    lowered = _lower_expr(node)
    if isinstance(lowered, ir.Literal) and isinstance(lowered.value, str):
        return lowered.value
    return None


def _lower_operator(node: Any) -> ir.Operator | list[ir.Operator] | None:
    # `pipedOperator` is `'|' afterPipeOperator`, so it has a token child
    # alongside the rule child and the generic collapse won't descend into it.
    while _cls(node) in ("PipedOperator", "AfterPipeOperator"):
        rules = _rule_children(node)
        if not rules:
            raise _unsupported(node)
        node = rules[0]
    node = _collapse(node)
    kind = _cls(node)
    kids = _rule_children(node)

    if kind == "WhereOperator":
        return ir.Where(_lower_expr(kids[-1]))

    if kind == "ProjectOperator":
        return ir.Project(tuple(_lower_named(k) for k in kids))

    if kind == "ExtendOperator":
        return ir.Extend(tuple(_lower_named(k) for k in kids))

    if kind == "TakeOperator":
        # The count is an expression, not a bare token: `take int(10)` is legal
        # and used to reach int() as the literal text "int(10)", leaking a
        # ValueError straight out of the public API.
        count = _lower_expr(kids[-1])
        if not isinstance(count, ir.Literal) or not isinstance(count.value, int):
            raise _unsupported(node, "take", )
        return ir.Take(int(count.value))

    if kind == "GetSchemaOperator":
        return ir.GetSchema()

    if kind == "CountOperator":
        if kids:  # `count as Name`
            names = _find_names(kids[-1])
            return ir.Count(names[0] if names else kids[-1].getText())
        return ir.Count()

    if kind == "InvokeOperator":
        return _lower_invoke(node, kids)

    if kind in ("MvexpandOperator", "MvExpandOperator"):
        return _lower_mv_expand(node, kids)

    if kind in ("ParseOperator", "ParseWhereOperator"):
        return _lower_parse(node, kids, drop_unmatched=kind == "ParseWhereOperator")

    if kind == "RenderOperator":
        # `render` is a *visualization* directive. The emulator returns the
        # primary result table unchanged and puts the chart hint in a separate
        # metadata table, so dropping it is correct, not a shortcut.
        return None

    if kind == "ProjectAwayOperator":
        names = _find_names(node)
        if not names:
            raise _unsupported(node, "project-away")
        return ir.ProjectAway(tuple(names))

    if kind == "ProjectRenameOperator":
        renames = []
        for k in kids:
            named = _lower_named(k)
            if not named.name or not isinstance(named.expr, ir.ColumnRef):
                raise _unsupported(node, "project-rename")
            renames.append((named.expr.name, named.name))
        if not renames:
            raise _unsupported(node, "project-rename")
        return ir.ProjectRename(tuple(renames))

    if kind == "UnionOperator":
        return _lower_union(node, kids)

    if kind == "JoinOperator":
        return _lower_join(node, kids)

    if kind == "LookupOperator":
        return _lower_lookup(node, kids)

    if kind == "SummarizeOperator":
        aggregates: list[ir.NamedExpr] = []
        by: list[ir.NamedExpr] = []
        parameters: list[Any] = []
        for k in kids:
            if _cls(k) == "SummarizeOperatorByClause":
                by.extend(_lower_named(c) for c in _rule_children(k))
            elif _cls(k) == "StrictQueryOperatorParameter":
                # This used to test for a class the grammar never produces, so a
                # hint fell through and was lowered as an *aggregate* — refused
                # as `expression:StrictQueryOperatorParameter`.
                parameters.append(k)
            else:
                aggregates.append(_lower_named(k))
        for parameter in parameters:
            _check_summarize_parameter(parameter, by)
        return ir.Summarize(tuple(aggregates), tuple(by))

    if kind == "SortOperator":
        return ir.Sort(tuple(_lower_sort_key(k) for k in kids))

    if kind == "TopOperator":
        # `top N by X` — the count comes first, then exactly one ordered
        # expression. `top 2 by a, b` is a syntax error in Kusto and in the
        # vendored grammar, so a second key cannot arrive here.
        if len(kids) != 2:
            raise _unsupported(node, "top")
        count = _lower_expr(kids[0])
        if not isinstance(count, ir.Literal) or not isinstance(count.value, int):
            # As for `take`: the count is an expression in the grammar, so
            # `top int(3) by a` must not reach the emitter as the text "int(3)".
            raise _unsupported(node, "top")
        return ir.Top(int(count.value), (_lower_sort_key(kids[1]),))

    if kind == "DistinctOperator":
        # Lowered as *expressions*, not names. `_find_names` was used here and
        # violates its own contract — a function name is a `KeywordName` too —
        # so `distinct B2 = tostring(B)` collected `tostring` as a column and
        # threw the alias away. Measured: the emulator accepts an expression
        # here even though the documented syntax is a column list.
        stars = [k for k in kids if _cls(k) == "DistinctOperatorStarTarget"]
        if stars and len(stars) == len(kids):
            return ir.Distinct((), all_columns=True)
        if stars:
            # Measured: Kusto accepts `distinct *, a` and answers `a, b` — the
            # star's columns, `a` not repeated — a naming rule with one
            # measurement behind it, which is not enough to emit.
            raise _unsupported(node, "distinct *, …")
        if any(_cls(k) == "RelaxedQueryOperatorParameter" for k in kids):
            return ir.Distinct(_reparse_distinct(node, kids))

        targets: list[ir.NamedExpr] = []
        for k in kids:
            # The targets arrive under a single wrapper node, so descend to the
            # individual ones rather than lowering the wrapper as one
            # expression — that yielded a column named `State,EventType`.
            for target in _rule_children(k) or [k]:
                targets.append(_lower_named(target))
        if not targets:
            raise _unsupported(node, "distinct")
        return ir.Distinct(tuple(targets))

    raise _unsupported(node, kind)


def _reparse_distinct(node: Any, kids: list[Any]) -> tuple[ir.NamedExpr, ...]:
    """Recover ``distinct Name = f(x)``, which the vendored grammar mis-parses.

    ANTLR reads `Name = f` as a query-operator *parameter* and leaves `(x)` as
    the whole target list, so one expression arrives as two unrelated fragments.
    It happens only for a single-argument call in the first position —
    `Name = strcat(a, b)` and `a, Name = f(b)` both parse correctly — because
    only then is the remainder a valid parenthesised expression.

    Rebuilding the tree from those fragments is fragile, so the original source
    for the span is read back and parsed as an expression list instead. The text
    comes from the **input stream**, not ``getText()``: that concatenates token
    text and would turn ``B has 'x'`` into ``Bhas'x'``, silently changing what
    the expression means.
    """
    stream = kids[0].start.getInputStream()
    text = stream.getText(kids[0].start.start, kids[-1].stop.stop)
    try:
        reparsed = parse(f"print {text}").tree
    except KqlError:
        raise _unsupported(node, "distinct") from None
    prints = _find_all(reparsed, "PrintOperator")
    if not prints:
        raise _unsupported(node, "distinct")
    return tuple(_lower_named(c) for c in _rule_children(prints[0]))


# ---------------------------------------------------------------------------
# macro-expand and entity groups (docs/TRANSLATION.md R16)
# ---------------------------------------------------------------------------
#
# `macro-expand EG as s (body)` runs `body` once per entity and unions the
# results — measured, see the rule. So it lowers to an `ir.Union` and inherits
# every column-unification, `withsource` and `isfuzzy` behaviour R15 already
# implements, rather than introducing a second way to combine branches.

#: The scope name in force while a macro-expand body is being lowered, and the
#: entity it stands for. Per-statement state (`duckdb_kql._state`) rather than
#: a parameter threaded through `_lower_source`: the scope is *lexically* scoped to one
#: operator, but the lowering entry points that would have to carry it number
#: about a dozen, and a parameter that is None in all but one caller is a worse
#: description of the situation than a save-and-restore around the one place it
#: is true. Kusto refuses a nested macro-expand (SEM0611) and so does this, so
#: the binding never needs to stack.
_SCOPE_STATE: State[tuple[str, Entity] | None] = State("lower.scope", lambda: None)

#: `let`-bound entity groups, and the caller's named-group mapping, in force
#: for the query being lowered.
#: Scalar functions declared by `let F = (a:t, ...) { body }`, in declaration
#: order. Populated by `_lower_lets` and read by `_lower_function_call`, which
#: inlines the body at each call site. A name is registered only *after* its own
#: body is lowered, so a function cannot see itself — which is Kusto's rule too,
#: measured: a recursive `let` fails with SEM0260, "Unknown function".
_LET_FUNCTIONS_STATE: State[dict[str, LetFunction]] = State("lower.let_functions", dict)

_LET_GROUPS_STATE: State[dict[str, tuple[Entity, ...]]] = State("lower.let_groups", dict)
_NAMED_GROUPS_STATE: State[ResolvedGroups | None] = State("lower.named_groups", lambda: None)


@contextlib.contextmanager
def _macro_context(
    let_groups: dict[str, tuple[Entity, ...]], named: ResolvedGroups | None
) -> Iterator[None]:
    """Query-scope lowering state: entity groups and `let` functions.

    `_LET_FUNCTIONS` is reset here rather than merely restored. Every one of
    these is a **query-scope** binding, so a function declared by one call must
    not be callable from the next — and it was: the first version left the
    registry populated, and a second query calling `F` resolved it and answered.
    A `let` that outlives its query is a wrong answer to a query that never
    declared it.
    """
    with (
        _LET_GROUPS_STATE.bound(let_groups),
        _NAMED_GROUPS_STATE.bound(named),
        _LET_FUNCTIONS_STATE.bound({}),
    ):
        yield


@contextlib.contextmanager
def _scope_binding(name: str, entity: Entity) -> Iterator[None]:
    if _SCOPE_STATE.get() is not None:
        # Kusto: "SEM0611: macro '<name>' name is invalid. Make sure that the
        # macro is used in macro-expand query." Nesting is refused there, and a
        # guess at what it would mean is not worth the ambiguity here.
        raise KqlUnsupportedError(
            "macro-expand", hint="a nested macro-expand is refused, as Kusto refuses it"
        )
    with _SCOPE_STATE.bound((name, entity)):
        yield


# ---------------------------------------------------------------------------
# Stored functions
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _FunctionScope:
    """What a stored-function call can see, for the statement being lowered.

    A stored function is a macro expanded where it is called (measured,
    docs/stored-functions-proposal.md §2): a caller's `let` captures a name in
    its body, so the body is lowered afresh at each call, in the caller's
    scope, into a tabular binding of its own placed just before the binding —
    or the query — that holds the call. That placement is the whole of the
    capture rule: a caller's `let` declared earlier is in scope there, one
    declared later is not, and translation resolves the names by exact KQL name
    (TRANSLATION.md R7).
    """

    functions: ResolvedFunctions | None
    #: The database the query runs in, when the caller named it (`database=`).
    current: str | None
    clusters: Resolved | None
    #: The texts a generated binding name must not appear in (see `_fresh_name`).
    texts: tuple[str, ...]
    counter: int = 0
    #: The database whose functions an unqualified call resolves in: None at
    #: the top, the function's own inside its body.
    context: str | None = None
    #: The calls being expanded, outermost first, for the recursion check.
    expanding: list[tuple[str | None, str]] = dataclasses.field(default_factory=list)
    #: Bindings produced by calls, per scope, waiting to be placed.
    pending: list[list[tuple[str, ir.Query]]] = dataclasses.field(
        default_factory=lambda: [[]]
    )
    #: Tabular `let`s in scope here, by exact name: a caller's shadows a
    #: function of the same name (measured: 100, not the function's 7).
    visible: frozenset[str] = frozenset()
    #: Scalars in scope here, for the arguments of a call.
    scalars: Scalars = dataclasses.field(default_factory=dict)


_FN_STATE: State[_FunctionScope | None] = State("lower.fn", lambda: None)


@contextlib.contextmanager
def _function_scope(
    functions: ResolvedFunctions | None,
    current: str | None,
    clusters: Resolved | None,
    kql: str,
) -> Iterator[None]:
    """Stored functions in force for one statement."""
    texts = (kql, *(f.command for fns in (functions or {}).values() for f in fns.values()))
    with _FN_STATE.bound(_FunctionScope(functions, current, clusters, texts)):
        yield


@contextlib.contextmanager
def _nested_scope() -> Iterator[None]:
    """A scope whose `let`s and calls do not outlive it: a body."""
    _FN = _FN_STATE.get()
    if _FN is None:
        yield
        return
    saved = (_FN.visible, _FN.scalars)
    _FN.pending.append([])
    try:
        yield
    finally:
        _FN.pending.pop()
        _FN.visible, _FN.scalars = saved


def _drain_pending() -> list[tuple[str, ir.Query]]:
    """The bindings calls produced in this scope so far, to be placed now."""
    _FN = _FN_STATE.get()
    if _FN is None or not _FN.pending[-1]:
        return []
    out = list(_FN.pending[-1])
    _FN.pending[-1].clear()
    return out


def _see_tabular(name: str) -> None:
    _FN = _FN_STATE.get()
    if _FN is not None:
        _FN.visible = _FN.visible | {name}


def _stored(name: str, database: str | None) -> StoredFunction | None:
    """The definition *name* resolves to in *database* (None: the context's)."""
    _FN = _FN_STATE.get()
    if _FN is None or not _FN.functions:
        return None
    try:
        where = database if database is not None else _FN.context
        return lookup(_FN.functions, where, name, _FN.current)
    except ValueError as exc:
        raise KqlUnsupportedError(f"function:{name}", hint=str(exc)) from None


def _stored_call_source(node: Any) -> ir.Source | None:
    """``F(...)`` at a source position, if it names a stored function."""
    _LET_FUNCTIONS = _LET_FUNCTIONS_STATE.get()
    _FN = _FN_STATE.get()
    if _FN is None:
        return None
    kids = _rule_children(node)
    if not kids:
        return None
    found = _find_names(kids[0])
    name = found[0] if found else kids[0].getText()
    if name in _LET_FUNCTIONS:
        return None   # a caller's `let` function shadows it, and is not tabular
    function = _stored(name, None)
    if function is None:
        if _is_builtin(name):
            return None
        raise _unknown_function(node, name, None)
    return _expand(node, function, kids[1:])


def _stored_bare_source(node: Any, name: str, database: str | None = None) -> ir.Source | None:
    """A bare ``F`` (or ``database('D').F``), if it names a stored function.

    A caller's tabular `let` of that name wins, and a table only when no
    function has the name: Kusto resolves a bare name to the function first,
    whichever was created first (measured).
    """
    _FN = _FN_STATE.get()
    if _FN is None or (database is None and name in _FN.visible):
        return None
    function = _stored(name, database)
    if function is None:
        return None
    required = [p for p, default in _stored_parameters(function) if default is None]
    if required:
        raise KqlUnsupportedError(
            f"function:{name}",
            span=_span(node),
            hint=f"{name}(): function expects {len(required)} argument(s) — a bare "
            "name calls a function only when every parameter has a default "
            "(Kusto: SEM0219)",
        )
    return _expand(node, function, [])


def _stored_qualified_source(node: Any) -> ir.Source | None:
    """``database('D').F(...)`` or ``cluster('c').database('d').F(...)``."""
    _FN = _FN_STATE.get()
    if _FN is None:
        return None
    parts = _rule_children(node)
    calls = []
    for part in parts:
        found = _find_all(part, "NamedFunctionCallExpression")
        if not found:
            return None
        calls.append(found[0])
    if len(calls) < 2:
        return None
    heads = [(_rule_children(c)[0].getText().lower(), c) for c in calls[:-1]]
    cluster: str | None = None
    database: str | None = None
    if [h for h, _ in heads] == ["database"]:
        database = _single_string_argument(heads[0][1], "database")
    elif [h for h, _ in heads] == ["cluster", "database"]:
        cluster = _single_string_argument(heads[0][1], "cluster")
        database = _single_string_argument(heads[1][1], "database")
    else:
        return None
    if database is None:
        return None
    if cluster is not None:
        from .clusters import resolve

        # Through the `clusters=` map, as a table would be; unmapped is refused.
        database = resolve(cluster, database, _FN.clusters)
    call = calls[-1]
    kids = _rule_children(call)
    found = _find_names(kids[0])
    name = found[0] if found else kids[0].getText()
    function = _stored(name, database)
    if function is None:
        raise _unknown_function(node, name, database)
    return _expand(node, function, kids[1:])


def _stored_qualified_bare(node: Any, table: ir.TableRef) -> ir.Source | None:
    """``database('D').F`` — a qualified bare name — if D has a function F."""
    _FN = _FN_STATE.get()
    if _FN is None or not _FN.functions:
        return None
    database = table.database
    if table.cluster is not None:
        from .clusters import resolve

        database = resolve(table.cluster, table.database or "", _FN.clusters)
    if database is None:
        return None
    return _stored_bare_source(node, table.name, database)


def _is_builtin(name: str) -> bool:
    from .translate import _SPECIAL_FORMS
    from .translate.functions import AGGREGATE_FUNCTIONS, SCALAR_FUNCTIONS

    return name in SCALAR_FUNCTIONS or name in AGGREGATE_FUNCTIONS or name in _SPECIAL_FORMS


def _unknown_function(node: Any, name: str, database: str | None) -> KqlUnsupportedError:
    """SEM0260, with what *is* registered — never a table of that name.

    Unsupported rather than a schema error: a Kusto built-in this package does
    not map (`external_table`) and an unregistered stored function look the same
    from here, and the first is what unsupported means.
    """
    _FN = _FN_STATE.get()
    assert _FN is not None
    where = database if database is not None else _FN.context
    known = registered_names(_FN.functions, where, _FN.current)
    near = [k for k in known if k.casefold() == name.casefold() and k != name]
    place = f" for database {where!r}" if where is not None else ""
    return KqlUnsupportedError(
        f"function:{name}",
        span=_span(node),
        hint=(
            "no DuckDB mapping for a built-in of that name in this wave (see "
            f"translate/functions.py), and no stored function by that name is "
            f"registered{place}. If it is a stored function, it lives in the "
            "database, so register its definition with functions="
            f"[\"function {name}(...) {{ ... }}\"]"
            + (f"; did you mean {near[0]!r}? names are case-sensitive" if near else "")
            + (f"; registered: {known}" if known else "")
        ),
    )


def _stored_parameters(function: StoredFunction) -> list[tuple[str, ir.Expr | None]]:
    for kid in _rule_children(function.declaration):
        if _cls(kid) == "LetFunctionParameterList":
            return [_lower_let_parameter(p) for p in _rule_children(kid)]
    return []


def _expand(node: Any, function: StoredFunction, arg_nodes: list[Any]) -> ir.TableRef:
    """Expand one call into a binding of its own, and stand the call in for it."""
    _LET_FUNCTIONS = _LET_FUNCTIONS_STATE.get()
    _FN = _FN_STATE.get()
    assert _FN is not None
    key = (function.database, function.name)
    if key in _FN.expanding:
        cycle = " → ".join(n for _, n in [*_FN.expanding[_FN.expanding.index(key):], key])
        raise KqlUnsupportedError(
            f"function:{function.name}",
            span=_span(node),
            hint=f"recursive call to {function.name!r} is not allowed ({cycle}; "
            "Kusto: SEM0057)",
        )
    binding = _bind_stored_arguments(node, function, arg_nodes)

    body_node = next(
        k for k in _rule_children(function.declaration) if _cls(k) == "LetFunctionBody"
    )
    final = _collapse(
        next(k for k in _rule_children(body_node) if _cls(k) != "LetFunctionBodyStatement")
    )
    caller_visible = _FN.visible
    context = _FN.context
    let_functions = dict(_LET_FUNCTIONS)
    _FN.expanding.append(key)
    _FN.context = function.database
    try:
        with _nested_scope():
            # Dynamic, like the tables: a name the body does not bind is the
            # caller's. Measured with `skipvalidation` (which Kusto's own export
            # writes on every function): `let Kx = 5; FpG()` over `{ FpT |
            # extend k = Kx }` answers 5. The parameters bind over the caller's
            # (`let x = 100; FpQ(3)` is 3), the body's own `let`s over both, and
            # a column over all of them (R23).
            scalars, tabulars = _lower_lets(body_node, {**_FN.scalars, **binding})
            query = _lower_query_node(final)
            query = _substitute_query(query, _pipeline_scope(scalars))
            tabulars.extend(_drain_pending())
            names = {n for n, _ in tabulars} | set(_FN.visible)
            query = _resolve_in_subqueries(query, names)
            query.lets.extend((n, _resolve_in_subqueries(b, names)) for n, b in tabulars)
    except KqlError as exc:
        if isinstance(exc, KqlSchemaError) or "function:" in str(exc):
            raise
        raise KqlUnsupportedError(
            f"function:{function.name}", hint=f"in its body: {exc}"
        ) from exc
    finally:
        _FN.expanding.pop()
        _FN.context = context
        _LET_FUNCTIONS.clear()
        _LET_FUNCTIONS.update(let_functions)

    if function.database is not None and function.database != _FN.current:
        # Its tables are its database's — except a name the caller's `let`s
        # capture, which Kusto resolves to the `let` even across databases.
        query = _qualify_query(query, function.database, caller_visible, _FN.clusters)
    name = _fresh_name(function.name)
    _FN.pending[-1].append((name, query))
    return ir.TableRef(name)


def _bind_stored_arguments(
    node: Any, function: StoredFunction, arg_nodes: list[Any]
) -> Scalars:
    """Positional arguments, lowered in the **caller's** scope, plus defaults."""
    _FN = _FN_STATE.get()
    assert _FN is not None
    for arg in arg_nodes:
        if _find_all(arg, "NamedExpressionNameClause"):
            raise KqlUnsupportedError(
                f"function:{function.name}",
                span=_span(arg),
                hint="a named argument (`x = 5`) is not supported yet; pass it by position",
            )
    args = [_substitute(_lower_expr(a), _FN.scalars) for a in arg_nodes]
    parameters = _stored_parameters(function)
    required = [p for p, default in parameters if default is None]
    if len(args) > len(parameters) or len(args) < len(required):
        raise KqlUnsupportedError(
            f"function:{function.name}",
            span=_span(node),
            hint=f"{function.name}(): function expects "
            + (
                f"{len(parameters)}"
                if len(required) == len(parameters)
                else f"{len(required)}..{len(parameters)}"
            )
            + f" argument(s), got {len(args)} (Kusto: SEM0219)",
        )
    binding: Scalars = {}
    for i, (parameter, default) in enumerate(parameters):
        value = args[i] if i < len(args) else default
        assert value is not None
        binding[parameter] = value
    return binding


def _fresh_name(function: str) -> str:
    """A binding name for one call, appearing in no text the statement came from.

    A table reference reaches a binding by exact name (R7), so a name a query
    could spell would let that query read the expansion. None of the source
    texts contains this one, and an identifier can only be spelled from them.
    """
    _FN = _FN_STATE.get()
    assert _FN is not None
    while True:
        name = f"{function}()#{_FN.counter}"
        _FN.counter += 1
        if not any(name in text for text in _FN.texts):
            return name


def parse_entity_reference(text: str) -> Entity | None:
    """``database('d')`` / ``cluster('c').database('d')`` -> an `Entity`.

    Returns None when *text* is not a database reference — a bare name, say.

    Parsed by wrapping it in an inline group and running the ordinary path, so
    an entry in an `entity_groups=` mapping is handled by construction the same
    way the identical text written inline in a query is. Hand-rolled string
    splitting would be a second syntax that has to be kept in step with the
    first, and this runs once when a mapping is set, not per query.
    """
    tree = parse(f"macro-expand entity_group [{text}] as _s (_s.__probe__)").tree
    groups = _find_all(tree, "EntityGroupExpression")
    if not groups:
        return None
    try:
        entities = _lower_entity_group_expression(groups[0])
    except KqlUnsupportedError:
        return None
    return entities[0] if entities else None


def _within_macro_expand(node: Any) -> bool:
    """Whether *node* sits inside a ``macro-expand`` body."""
    parent = getattr(node, "parentCtx", None)
    while parent is not None:
        if _cls(parent) == "MacroExpandOperator":
            return True
        parent = getattr(parent, "parentCtx", None)
    return False


def _declare_let_function(decl: Any, scalars: Scalars) -> None:
    """Register ``let F = (a:t, b:t = d) { body }`` for later call sites.

    The body is lowered **here**, with the scalar `let`s declared before it
    already substituted, so a function closes over the scope it was written in
    rather than the one it is called from — measured: `let K = 7; let F =
    (x:long) { x + K }` answers 8 for `F(1)`.

    Registration happens *after* the body is lowered, which is what makes
    recursion impossible; Kusto refuses it too (SEM0260, "Unknown function"), so
    the ordering is the rule rather than an implementation limit.

    A **tabular** body — `let F = (n:long) { range x from 1 to n step 1 }` — is
    refused. Kusto supports it, but such a function is a *source*, and calling
    one where a table is expected is a different feature from substituting an
    expression into a scalar position.
    """
    _LET_FUNCTIONS = _LET_FUNCTIONS_STATE.get()
    kids = _rule_children(decl)
    if len(kids) < 2:
        raise _unsupported(decl, "let function")
    names = _find_names(kids[0])
    name = names[0] if names else kids[0].getText()

    parameters: list[tuple[str, ir.Expr | None]] = []
    tabular: str | None = None
    body_node = None
    for kid in kids[1:]:
        if _cls(kid) == "LetFunctionParameterList":
            for parameter in _rule_children(kid):
                if _cls(parameter) == "TabularParameter":
                    if tabular is not None:
                        raise KqlUnsupportedError(
                            f"let function:{name}",
                            span=_span(parameter),
                            hint="only one tabular parameter is supported",
                        )
                    tabular = _tabular_parameter_name(parameter)
                    continue
                if _cls(parameter) != "ScalarParameter":
                    raise _unsupported(parameter, "let function parameter")
                parameters.append(_lower_let_parameter(parameter))
        elif _cls(kid) == "LetFunctionBody":
            body_node = kid

    if body_node is None:
        raise _unsupported(decl, "let function")

    if tabular is not None:
        _declare_tabular_function(decl, name, parameters, tabular, body_node, scalars)
        return

    # The parameters count as scalars in scope for the tabular test below and
    # for a local `let` that reads one. Without them a body that is just a
    # parameter — `let F = (a:long) { a }` — reads as a bare name bound to
    # nothing, which `_is_tabular_value` calls a table alias, and the function
    # was refused as tabular.
    parameter_names = [p for p, _ in parameters]
    scope: Scalars = {
        **scalars,
        **{p: ir.ColumnRef(p) for p in parameter_names},
    }

    # A body is zero or more `let`s and then one expression. Each local is
    # lowered and substituted as it is met, so a later one sees it — measured:
    # `let a = x + 1; let b = a * 2; b` over `f(3)` is 8. The parameters stay as
    # `ColumnRef`s throughout, since it is the *call site* that binds them.
    locals_: Scalars = dict(scalars)
    declared = set(parameter_names)
    inner = []
    for kid in _rule_children(body_node):
        if _cls(kid) != "LetFunctionBodyStatement":
            inner.append(kid)
            continue
        _declare_body_local(kid, name, locals_, declared, scope)

    if len(inner) != 1:
        raise KqlUnsupportedError(
            f"let function:{name}",
            span=_span(decl),
            hint="the body must end in exactly one expression",
        )
    value = _collapse(inner[0])
    # The locals count too: a body ending in a bare local name — `let lowered =
    # ...; lowered` — is otherwise a name bound to nothing, which reads as a
    # table alias and refused the whole function as tabular.
    if _is_tabular_value(value, {**scope, **locals_}):
        raise KqlUnsupportedError(
            f"let function:{name}",
            span=_span(decl),
            hint="a tabular body is not supported; this handles scalar "
            "functions, whose body substitutes into an expression",
        )
    body = _substitute(_lower_expr(value), locals_)
    _LET_FUNCTIONS[name] = LetFunction(name, tuple(parameters), body)


def _lower_invoke(node: Any, kids: list[Any]) -> list[ir.Operator]:
    """``| invoke f(args)`` — splice a tabular function's body in.

    The function's body is already an operator list over its tabular parameter,
    and `invoke` is applied to a pipeline that *is* that parameter, so the
    operators simply continue it. Nothing needs renaming, because
    `_declare_tabular_function` checked that the body starts at the parameter
    and stored only what follows.

    Scalar arguments bind exactly as they do for a scalar call.
    """
    _LET_FUNCTIONS = _LET_FUNCTIONS_STATE.get()
    calls = _find_all(node, "NamedFunctionCallExpression")
    if not calls:
        raise _unsupported(node, "invoke")
    parts = _rule_children(calls[0])
    if not parts:
        raise _unsupported(node, "invoke")
    name = parts[0].getText()
    declared = _LET_FUNCTIONS.get(name)
    if declared is None or declared.tabular is None:
        raise KqlUnsupportedError(
            f"invoke:{name}",
            span=_span(node),
            hint="`invoke` takes a function declared with a tabular parameter, "
            "as `let f = (rows:(...)) { rows | ... }`",
        )
    args = tuple(_lower_expr(k) for k in parts[1:])
    binding = _bind_let_arguments(node, declared, args)
    # A pipeline position: a column of the piped rows shadows a parameter of
    # the same name, measured — `invoke f(5)` over rows with a `K` column reads
    # the column for `K` (100, not 5). A scalar function's parameter is the
    # other way round (see `_inline_let_function`).
    return [
        _substitute_operator(op, _pipeline_scope(binding)) for op in declared.operators
    ]


def _tabular_parameter_name(node: Any) -> str:
    """The name of a ``rows:(col:type, ...)`` parameter.

    The declared row schema is not carried. Kusto checks the argument against it
    (SEM0252) and this does not: a mismatch reaches DuckDB, which refuses the
    column the body reads. Both refuse; only the message differs.
    """
    for kid in _rule_children(node):
        if _cls(kid) == "ParameterName":
            found = _find_names(kid)
            return found[0] if found else kid.getText()
    raise _unsupported(node, "let function tabular parameter")


def _declare_tabular_function(
    decl: Any,
    name: str,
    parameters: list[tuple[str, ir.Expr | None]],
    tabular: str,
    body_node: Any,
    scalars: Scalars,
) -> None:
    """Register ``let f = (rows:(...), ...) { rows | ... }`` for `invoke`.

    A tabular function is a **pipeline**, not an expression: measured, `rows`
    stands for whatever is piped into `invoke`, and the body's operators run on
    it — `rows | summarize s=sum(v)` over three rows returns one, so the body
    genuinely replaces the input rather than extending it.

    That is why this is stored as an operator *list* and not a body expression.
    `invoke` splices the list onto the pipeline already in hand, which is exactly
    what the operator does, and it requires the body to start **at** the tabular
    parameter — anything else is a query this cannot splice into.
    """
    _LET_FUNCTIONS = _LET_FUNCTIONS_STATE.get()
    inner: list[Any] = []
    locals_: list[Any] = []
    for kid in _rule_children(body_node):
        (locals_ if _cls(kid) == "LetFunctionBodyStatement" else inner).append(kid)
    if locals_:
        # Dropping them is not an option and was the first thing this did: the
        # corpus's `clipped_average` binds `low` and `high` with `toscalar(T |
        # summarize percentiles(...))` and then filters on them, so ignoring the
        # bindings emitted SQL referencing a column that does not exist. Each one
        # is a scalar subquery over the *tabular parameter*, which is a different
        # feature from a scalar function's locals — those close over values, not
        # over the pipeline being spliced.
        raise KqlUnsupportedError(
            f"let function:{name}",
            span=_span(decl),
            hint="a `let` inside a tabular function body is not supported; it "
            "binds a scalar over the tabular parameter, which needs `toscalar`",
        )
    if len(inner) != 1:
        raise KqlUnsupportedError(
            f"let function:{name}",
            span=_span(decl),
            hint="the body must be one pipeline starting at the tabular parameter",
        )
    query = _lower_query_node(_collapse(inner[0]))
    if not isinstance(query.source, ir.TableRef) or query.source.name != tabular:
        raise KqlUnsupportedError(
            f"let function:{name}",
            span=_span(decl),
            hint=f"the body must start at `{tabular}`, the tabular parameter; a "
            "body sourced elsewhere is not something `invoke` can splice into",
        )
    # The body closes over the scalars declared before it, but it is a
    # pipeline, so a column of the rows it is spliced onto still wins: measured,
    # `let K = 5; … { rows | extend k = K }` over rows with a `K` column is 100.
    # A parameter shadows an outer binding of its name; closing over that
    # binding instead left the parameter nothing to bind at the call.
    closure = {k: v for k, v in scalars.items() if k not in {p for p, _ in parameters}}
    operators = tuple(
        _substitute_operator(op, _pipeline_scope(closure)) for op in query.operators
    )
    _LET_FUNCTIONS[name] = LetFunction(
        name, tuple(parameters), None, tabular, operators
    )


def _declare_body_local(
    node: Any, function: str, locals_: Scalars, declared: set[str], scope: Scalars
) -> None:
    """One ``let name = expr;`` inside a function body, bound into *locals_*.

    A local may not take a **parameter's** name: Kusto refuses that with SEM0079
    ("Let with the same name was already used in current context"), and allowing
    it here would silently shadow the argument the call site is about to bind.
    """
    statements = [k for k in _rule_children(node) if _cls(k) == "LetStatement"]
    if len(statements) != 1:
        raise _unsupported(node, "let function body statement")
    decls = _rule_children(statements[0])
    if not decls or _cls(decls[0]) != "LetVariableDeclaration":
        raise KqlUnsupportedError(
            f"let function:{function}",
            span=_span(node),
            hint="a function body takes plain `let name = expression;` bindings",
        )
    kids = _rule_children(decls[0])
    if len(kids) < 2:
        raise _unsupported(decls[0], "let")
    found = _find_names(kids[0])
    local = found[0] if found else kids[0].getText()
    _refuse_redeclared_let(local, declared)
    declared.add(local)

    value = _collapse(kids[-1])
    if _is_tabular_value(value, {**scope, **locals_}):
        raise KqlUnsupportedError(
            f"let function:{function}",
            span=_span(node),
            hint=f"the local `let {local}` binds a table; a scalar function's "
            "body is an expression",
        )
    locals_[local] = _substitute(_lower_expr(value), locals_)


def _lower_let_parameter(node: Any) -> tuple[str, ir.Expr | None]:
    """One ``name:type`` of a parameter list, with its optional default."""
    name = None
    default: ir.Expr | None = None
    for kid in _rule_children(node):
        cls = _cls(kid)
        if cls == "ParameterName":
            found = _find_names(kid)
            name = found[0] if found else kid.getText()
        elif cls == "ScalarParameterDefault":
            inner = _rule_children(kid)
            if not inner:
                raise _unsupported(kid, "let function parameter default")
            default = _lower_expr(inner[0])
    if name is None:
        raise _unsupported(node, "let function parameter")
    return name, default


def _lower_let_entity_groups(tree: Any) -> list[tuple[str, tuple[Entity, ...]]]:
    """Collect ``let EG = entity_group [...]`` declarations, in order."""
    out: list[tuple[str, tuple[Entity, ...]]] = []
    for decl in _find_all(tree, "LetEntityGroupDeclaration"):
        kids = _rule_children(decl)
        if len(kids) < 2:
            raise _unsupported(decl, "let entity_group")
        names = _find_names(kids[0])
        name = names[0] if names else kids[0].getText()
        out.append((name, _lower_entity_group_expression(kids[-1])))
    return out


def _lower_entity_group_expression(node: Any) -> tuple[Entity, ...]:
    """``entity_group [database('a'), cluster('c').database('b')]``."""
    entities: list[Entity] = []
    for child in _rule_children(node):
        entity = _lower_entity(child)
        if entity is None:
            raise _unsupported(
                child,
                "entity_group member — expected database(...) or "
                "cluster(...).database(...)",
            )
        entities.append(entity)
    if not entities:
        raise _unsupported(node, "entity_group")
    _refuse_duplicate_entities(node, entities)
    return tuple(entities)


def _lower_entity(node: Any) -> Entity | None:
    """One group member. ``None`` when it is not a database reference.

    A member has no trailing table name, so it is a chain of *calls*
    (`DotCompositeFunctionCallExpression`) rather than the path expression a
    `database('d').T` reference produces — a different node class for what
    reads like the same thing, which is why this does not reuse
    `_lower_qualified_table`.
    """
    calls: list[tuple[str, str | None]] = []
    for call in _find_all(node, "NamedFunctionCallExpression"):
        parts = _rule_children(call)
        if not parts:
            return None
        name = parts[0].getText().lower()
        literals = _find_all(call, "StringLiteralExpression")
        calls.append((name, _literal_string(literals[0]) if literals else None))

    if len(calls) == 1 and calls[0][0] == "database" and calls[0][1]:
        return Entity(database=calls[0][1])
    if (
        len(calls) == 2
        and [c[0] for c in calls] == ["cluster", "database"]
        and calls[0][1]
        and calls[1][1]
    ):
        from .clusters import normalize_cluster

        return Entity(database=calls[1][1], cluster=normalize_cluster(calls[0][1]))
    return None


def _refuse_duplicate_entities(node: Any, entities: list[Entity]) -> None:
    seen: set[tuple[str | None, str]] = set()
    for entity in entities:
        key = (entity.cluster, entity.database)
        if key in seen:
            raise _unsupported(
                node,
                f"entity_group listing {entity.as_kql()} twice",
            )
        seen.add(key)


def _lower_macro_expand(node: Any, kids: list[Any], rest: list[Any]) -> ir.Query:
    """``macro-expand <group> as <scope> ( body )`` -> a union over the entities.

    The body is lowered **once per entity**, with the scope name bound so that
    `scope.T` becomes that entity's table. Lowering it once and rewriting the
    IR afterwards is not equivalent: outside a macro-expand `scope.T` is
    ordinary dynamic property access on a column called `scope`, so by the time
    it is IR the two are indistinguishable.
    """
    with_source: str | None = None
    isfuzzy = False
    group_node = None
    scope_name = None
    body_nodes: list[Any] = []

    for k in kids:
        cls = _cls(k)
        if cls in _PARAMETER_RULES:
            name, value = _parameter(k)
            key = name.lower()
            if key == "isfuzzy":
                isfuzzy = value.lower() == "true"
            elif key in ("withsource", "with_source"):
                with_source = _string_value(value) if value[:1] in "\"'" else value
            elif key.startswith("hint."):
                continue        # distribution only; cannot change the result
            else:
                raise _unsupported(k, f"macro-expand parameter:{key}")
        elif cls == "MacroExpandEntityGroup":
            group_node = k
        elif cls == "Statement":
            # A body containing a `let` has several Statement children; the
            # pipeline is the last of them and the rest are its bindings.
            body_nodes.append(k)
        elif scope_name is None and _find_names(k):
            scope_name = _find_names(k)[0]

    if group_node is None or scope_name is None or not body_nodes:
        raise _unsupported(node, "macro-expand")

    entities = _resolve_macro_group(group_node)
    branches = [
        _lower_macro_body(body_nodes, scope_name, entity) for entity in entities
    ]

    if with_source is not None:
        # Refused, not approximated. Measured, Kusto qualifies every label as
        # soon as one branch is in a database other than the current one — and
        # under macro-expand every branch is a *different* database by
        # construction, so it always qualifies. Reproducing that needs the
        # current database's name, which belongs to the connection and not the
        # query. Emitting the bare table name instead would give every entity
        # the SAME label, which is precisely the question `withsource` is asked
        # to answer. See docs/macro-expand-proposal.md §8 for the queries that
        # would settle the remaining unknowns.
        raise _unsupported(
            node,
            "macro-expand withsource=",
        )

    first, *others = branches
    query = ir.Query(first.source, list(first.operators), list(first.lets))
    query.operators.append(
        ir.Union(tuple(others), "outer", with_source, isfuzzy)
    )
    query.operators.extend(_lower_operators(rest))
    return query


def _resolve_macro_group(node: Any) -> tuple[Entity, ...]:
    """The entity list, from an inline group, a `let`-bound one, or a name."""
    _LET_GROUPS = _LET_GROUPS_STATE.get()
    _NAMED_GROUPS = _NAMED_GROUPS_STATE.get()
    inline = _find_all(node, "EntityGroupExpression")
    if inline:
        return _lower_entity_group_expression(inline[0])
    names = _find_names(node)
    if not names:
        raise _unsupported(node, "macro-expand entity group")
    name = names[0]
    if name in _LET_GROUPS:
        return _LET_GROUPS[name]
    return resolve_group(name, _NAMED_GROUPS)


def _lower_macro_body(nodes: list[Any], scope: str, entity: Entity) -> ir.Query:
    """One branch: the body with *scope* bound to *entity*."""
    with _scope_binding(scope, entity), _nested_scope():
        statements = [s for n in nodes for s in _find_all(n, "QueryStatement")]
        if not statements:
            raise _unsupported(nodes[0], "macro-expand body")
        if len(statements) > 1:
            raise _unsupported(nodes[0], "macro-expand body — one query only")
        # A `let` inside the body is lowered here, in the scope's context —
        # measured, `macro-expand EG as s (let t = s.MT; t | count)` works.
        scalars: Scalars = {}
        tabulars: list[tuple[str, ir.Query]] = []
        for n in nodes:
            more_scalars, more_tabulars = _lower_lets(n, scalars, nested=True)
            scalars.update(more_scalars)
            tabulars.extend(more_tabulars)
        body = _lower_query_node(statements[0])
        body = _substitute_query(body, _pipeline_scope(scalars))
        tabulars.extend(_drain_pending())
        names = {name for name, _ in tabulars}
        body = _resolve_in_subqueries(body, names)
        body.lets.extend(
            (name, _resolve_in_subqueries(bound, names)) for name, bound in tabulars
        )
        return body


def _lower_scoped_table(node: Any) -> ir.TableRef | None:
    """``scope.T`` inside a macro-expand body -> that entity's ``T``."""
    _SCOPE = _SCOPE_STATE.get()
    if _SCOPE is None:
        return None
    scope, entity = _SCOPE
    root, *operations = _rule_children(node)
    root_names = _find_names(root)
    if not root_names or root_names[0] != scope:
        return None
    names = [n for op in operations for n in _find_names(op)]
    if len(names) != 1:
        # `scope.a.b` is not a table, and a bare `scope` is refused by Kusto
        # too (SEM0608).
        raise _unsupported(node, f"macro-expand scope reference {node.getText()!r}")
    return ir.TableRef(names[0], database=entity.database, cluster=entity.cluster)


#: Join kinds we implement, KQL spelling -> canonical (docs/TRANSLATION.md R5).
_JOIN_KINDS = {
    "innerunique": "innerunique",
    "inner": "inner",
    "leftouter": "leftouter",
    "rightouter": "rightouter",
    "fullouter": "fullouter",
    "leftsemi": "leftsemi",
    "rightsemi": "rightsemi",
    "leftanti": "leftanti",
    "rightanti": "rightanti",
    "anti": "leftanti",          # documented alias
    "leftantisemi": "leftanti",
    "rightantisemi": "rightanti",
}


def _lower_join(node: Any, kids: list[Any]) -> ir.Join:
    """Lower ``join kind=... (right) on keys``.

    The **default kind is innerunique**, not inner — the single most dangerous
    default in KQL, because the SQL that looks equivalent silently returns more
    rows (R5).
    """
    kind = "innerunique"
    right_node = None
    keys: list[ir.JoinKey] = []

    for k in kids:
        cls = _cls(k)
        if cls in _PARAMETER_RULES:
            name, value = _parameter(k)
            key = name.lower()
            if key.startswith("hint."):
                # Distribution hints (hint.strategy, hint.shufflekey, ...) tune
                # how a *cluster* executes the join. They cannot change the
                # result, and DuckDB is single-node, so honouring them by
                # ignoring them is correct rather than a shortcut.
                continue
            if key != "kind":
                raise _unsupported(k, f"join parameter:{name}")
            canonical = _JOIN_KINDS.get(value.lower())
            if canonical is None:
                raise _unsupported(k, f"join kind:{value}")
            kind = canonical
        elif cls == "JoinOperatorOnClause":
            keys.extend(_lower_join_key(c) for c in _rule_children(k))
        elif right_node is None:
            right_node = k

    if right_node is None:
        raise _unsupported(node, "join", )
    if not keys:
        raise _unsupported(node, "join", )

    return ir.Join(_lower_join_right(right_node), tuple(keys), kind)


def _check_summarize_parameter(node: Any, by: list[ir.NamedExpr]) -> None:
    """Accept a `summarize` shuffle hint as the no-op it is here, or refuse it.

    `hint.strategy = shuffle`, `hint.shufflekey` and `hint.num_partitions`
    choose how a *cluster* partitions the aggregation; Microsoft documents
    shuffle as preserving the result, and DuckDB is one node, so ignoring them
    is correct rather than a shortcut. Measured on the emulator, 2026-10-26:

    * `hint.strategy` takes `shuffle` alone — any case, quoted or not — and
      refuses every other value, `broadcast` included (SEM0249);
    * `hint.shufflekey` takes a bare column that a group key reads, as `by k`
      and `by kk = k` do, and refuses a string (SEM0259), an alias, a column
      no key reads, and a `summarize` with no `by`. Kusto also takes
      `by tostring(k)`, but not `by bin(k, 1)`, a rule two points cannot
      give; only a key that *is* the column is accepted here;
    * `hint.num_partitions` Kusto takes with any value at all, `'a'` and `-1`
      included. Only a positive integer is accepted here.

    Kusto also ignores every other name the grammar allows — `kind = foo`,
    `isfuzzy`, `hint.materialized` — on a `summarize`. Those are refused, so
    a typo or a parameter meant for another operator is not taken silently.
    """
    name, value = _parameter(node)
    key = name.lower()

    def refuse(construct: str, hint: str) -> KqlUnsupportedError:
        return KqlUnsupportedError(construct, span=_span(node), hint=hint)

    if key == "hint.strategy":
        spelling = _string_value(value) if value[:1] in "'\"@" else value
        if spelling.strip().lower() != "shuffle":
            raise refuse(
                f"summarize hint.strategy:{value}",
                "a summarize takes only hint.strategy = shuffle; Kusto refuses "
                "any other strategy (SEM0249)",
            )
    elif key == "hint.shufflekey":
        keys = {b.expr.name for b in by if isinstance(b.expr, ir.ColumnRef)}
        if value not in keys:
            raise refuse(
                f"summarize hint.shufflekey:{value}",
                "the shuffle key must be a column that is itself a group key "
                "(`by k`, `by kk = k`); Kusto refuses a string, an alias, or a "
                "column no key reads",
            )
    elif key == "hint.num_partitions":
        if not value.isdigit() or int(value) < 1:
            raise refuse(
                f"summarize hint.num_partitions:{value}",
                "the partition count must be a positive integer",
            )
    else:
        raise refuse(
            f"summarize parameter:{name}",
            "a summarize takes hint.strategy = shuffle, hint.shufflekey and "
            "hint.num_partitions; Kusto ignores the rest there, so a parameter "
            "meant for another operator would pass unnoticed",
        )


#: The only two kinds `lookup` has. Measured: the emulator rejects every other
#: spelling outright, including ones `join` accepts (`innerunique`, `fullouter`,
#: `leftanti`, ...), so accepting them here would let a query pass locally and
#: fail against a real cluster.
_LOOKUP_KINDS = ("leftouter", "inner")

#: Distribution hints `lookup` tolerates. `join` ignores every `hint.*`, but
#: `lookup` is narrower: the emulator accepts `hint.remote` and `hint.strategy`
#: and *rejects* `hint.shufflekey`. Mirroring that keeps us from being more
#: permissive than the engine we translate for.
_LOOKUP_HINTS = ("hint.remote", "hint.strategy")


def _lower_lookup(node: Any, kids: list[Any]) -> ir.Lookup:
    """Lower ``lookup kind=... (right) on keys`` (docs/TRANSLATION.md R14).

    Shares `join`'s `on` clause — the grammar reuses `joinOperatorOnClause` — so
    key parsing is shared too. What differs is the default kind (**leftouter**,
    not `innerunique`) and the output columns, which are decided later.
    """
    kind = "leftouter"
    right_node = None
    keys: list[ir.JoinKey] = []

    for k in kids:
        cls = _cls(k)
        if cls in _PARAMETER_RULES:
            name, value = _parameter(k)
            key = name.lower()
            if key in _LOOKUP_HINTS:
                # Cluster distribution only; cannot change the result, and
                # DuckDB is single-node.
                continue
            if key != "kind":
                raise _unsupported(k, f"lookup parameter:{name}")
            spelling = value.lower()
            if spelling not in _LOOKUP_KINDS:
                raise _unsupported(k, f"lookup kind:{value}")
            kind = spelling
        elif cls == "JoinOperatorOnClause":
            keys.extend(_lower_join_key(c) for c in _rule_children(k))
        elif right_node is None:
            right_node = k

    if right_node is None:
        raise _unsupported(node, "lookup")
    # The grammar makes `on` mandatory for lookup (unlike join, where it is
    # optional), so an empty key list means `on` with nothing after it.
    if not keys:
        raise _unsupported(node, "lookup")

    return ir.Lookup(_lower_join_right(right_node), tuple(keys), kind)


#: `union` parameters this understands. Anything else is refused rather than
#: ignored, because `kind` and `withsource` both change the result shape.
_UNION_KINDS = ("outer", "inner")


def _lower_union(node: Any, kids: list[Any]) -> ir.Union:
    """Lower ``union [kind=] [withsource=] [isfuzzy=] A, B, ...`` (R15)."""
    kind = "outer"
    with_source: str | None = None
    isfuzzy = False
    branches: list[ir.Query] = []

    for k in kids:
        cls = _cls(k)
        if cls in _PARAMETER_RULES:
            name, value = _parameter(k)
            key = name.lower()
            if key == "kind":
                if value.lower() not in _UNION_KINDS:
                    raise _unsupported(k, f"union kind:{value}")
                kind = value.lower()
            elif key in ("withsource", "with_source"):
                # Both spellings are accepted by the emulator.
                with_source = _string_value(value) if value[:1] in "\"'" else value
            elif key == "isfuzzy":
                isfuzzy = value.lower() == "true"
            elif key.startswith("hint."):
                # Distribution only; cannot change the result.
                continue
            else:
                raise _unsupported(k, f"union parameter:{name}")
        elif cls == "UnionOperatorExpression":
            branches.append(_lower_union_branch(k))

    if not branches:
        raise _unsupported(node, "union")
    return ir.Union(tuple(branches), kind, with_source, isfuzzy)


def _lower_union_branch(node: Any) -> ir.Query:
    """One `union` branch: a table, a wildcard pattern, or a parenthesized query."""
    inner = _collapse(node)

    # `UT*` — kept as a pattern; expanding it needs the catalog.
    if _cls(inner) == "WildcardedName" or _find_all(inner, "WildcardedName"):
        found = inner if _cls(inner) == "WildcardedName" else _find_all(inner, "WildcardedName")[0]
        return ir.Query(_lower_wildcard(found, node))

    # `database("D").T` inside a union parses as a *wildcarded* path even with no
    # wildcard in it, so it never reaches the path handler `_lower_source` uses.
    if _cls(inner) == "WildcardedPathExpression":
        qualified = _lower_qualified_table(inner)
        if qualified is not None:
            return ir.Query(qualified)

    return _lower_query_node(inner)


def _lower_wildcard(node: Any, whole: Any) -> ir.WildcardTableRef:
    """``UT*`` or ``database("D").UT*``.

    The pattern is kept verbatim; `to_sql` matches it against the schema, since
    only there is the set of tables known.
    """
    pattern = node.getText()
    database = None
    # `database("D").UT*` — the database is a string literal on the whole branch.
    literals = _find_all(whole, "StringLiteralExpression")
    if len(literals) > 1:
        # `cluster("C").database("D").UT*` — two literals, and guessing which is
        # which would resolve to the wrong database silently. Blocked rather
        # than half-implemented; a wildcard carries no cluster through the IR.
        raise _unsupported(whole, "union wildcard across clusters")
    if literals:
        database = _literal_string(literals[0])
    return ir.WildcardTableRef(pattern, database)


def _lower_join_right(node: Any) -> ir.Query:
    """The joined side is a parenthesised tabular expression."""
    return _lower_query_node(node)


def _lower_join_key(node: Any) -> ir.JoinKey:
    """One ``on`` entry: ``k`` or ``$left.a == $right.b``.

    ``on k`` is shorthand for the same column on both sides.
    """
    text = node.getText()
    if "$left" in text.lower() or "$right" in text.lower():
        # `$left.x` parses as a *path* expression, which is a dynamic/JSON
        # feature we do not lower yet. In a join's `on` clause it is only ever a
        # side-qualified column name, so read it off the text rather than
        # pulling all of path lowering forward.
        lhs, sep, rhs = text.partition("==")
        if not sep:
            raise _unsupported(node, "join key")
        return ir.JoinKey(
            _strip_side(lhs.strip(), "left"), _strip_side(rhs.strip(), "right")
        )

    expr = _lower_expr(node)
    if isinstance(expr, ir.ColumnRef):
        return ir.JoinKey(expr.name, expr.name)
    if isinstance(expr, ir.BinaryOp) and expr.op == "==":
        left, right = expr.left, expr.right
        if isinstance(left, ir.ColumnRef) and isinstance(right, ir.ColumnRef):
            return ir.JoinKey(_strip_side(left.name, "left"), _strip_side(right.name, "right"))
    raise _unsupported(node, "join key")


def _strip_side(name: str, side: str) -> str:
    """Drop a ``$left.`` / ``$right.`` qualifier."""
    prefix = f"${side}."
    lowered = name.lower()
    if lowered.startswith(prefix):
        return name[len(prefix):]
    # The lexer may deliver the qualifier without the '$'.
    if lowered.startswith(f"{side}."):
        return name[len(side) + 1:]
    return name


def _lower_sort_key(node: Any) -> ir.SortKey:
    node = _collapse(node)
    text = node.getText().lower()
    kids = _rule_children(node)
    expr_node = kids[0] if kids else node

    # KQL defaults to DESC (R6) — only an explicit asc/ascending flips it.
    ascending = "asc" in text and "desc" not in text
    nulls_first: bool | None = None
    if "nullsfirst" in text.replace(" ", ""):
        nulls_first = True
    elif "nullslast" in text.replace(" ", ""):
        nulls_first = False

    return ir.SortKey(_lower_expr(expr_node), ascending=ascending, nulls_first=nulls_first)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def query_parameters(kql: str) -> list[ParameterDeclaration]:
    """The parameters *kql* declares, in declaration order.

    Cheaper than a full translation and useful on its own: a caller can ask what
    a query expects before deciding what to supply.
    """
    return _lower_query_parameters(parse(kql).tree)


#: Graph-valued `let`s of the query being lowered: name -> the pipeline's head
#: and operators, as parse-tree nodes. Set for the duration of `lower`.
_GRAPH_LETS_STATE: State[dict[str, tuple[Any, list[Any]]]] = State("lower.graph_lets", dict)


def lower(
    kql: str,
    entity_groups: ResolvedGroups | None = None,
    functions: ResolvedFunctions | None = None,
    database: str | None = None,
    clusters: Resolved | None = None,
) -> ir.Query:
    """Parse *kql* and lower it to IR.

    *entity_groups* resolves a `macro-expand` written against a **named** group.
    It is needed here rather than in `qualify` because expanding a group changes
    how many union branches there are, which is structure and not annotation.

    *functions* are the stored functions a call may resolve to, expanded here
    for the same reason; *database* is the one the query runs in, which is
    where an unqualified call looks, and *clusters* resolves a call through
    `cluster(...)`.

    Raises:
        KqlSyntaxError: the query does not parse.
        KqlUnsupportedError: it parses but uses a construct outside this wave.
    """
    with _GRAPH_LETS_STATE.bound({}):
        return _lower(kql, entity_groups, functions, database, clusters)


def _lower(
    kql: str,
    entity_groups: ResolvedGroups | None,
    functions: ResolvedFunctions | None,
    database: str | None,
    clusters: Resolved | None,
) -> ir.Query:
    """:func:`lower`'s body."""
    tree = parse(kql).tree

    # These are NOT QueryStatements, so counting query statements alone would
    # silently DROP them. Refuse loudly instead. (`let` used to be in this list
    # for exactly that reason, and `set` followed it.)
    for stmt_kind, label in (
        ("AliasDatabaseStatement", "alias database"),
        ("DeclarePatternStatement", "declare pattern"),
        ("RestrictAccessStatement", "restrict"),
    ):
        if _find_all(tree, stmt_kind):
            raise KqlUnsupportedError(
                label, hint="statements other than a single query are Wave 1+"
            )

    # `set` statements are request options written into the query text, so they
    # are classified by the same table the client's `set_option` uses. Applied
    # before the query is lowered, since `set query_now` changes what `now()`
    # means everywhere below.
    _apply_set_statements(tree)

    # Only the statements at the **top level** count. Searching the tree for
    # `QueryStatement` is not the same question: a `macro-expand` body is itself
    # a `Statement > QueryStatement`, so `let T = macro-expand G as X (X.T); T`
    # has two of them and was refused as multi-statement. `_find_all` returns
    # the shallowest matches and does not descend into one, so asking it for
    # `Statement` stops at the top level and a nested body stays invisible.
    statements = [
        child
        for statement in _find_all(tree, "Statement")
        for child in _rule_children(statement)
        if _cls(child) == "QueryStatement"
    ]
    if not statements:
        raise KqlUnsupportedError("statement", hint="no query statement found")
    if len(statements) > 1:
        raise KqlUnsupportedError(
            "multi-statement", hint="only a single query statement is supported"
        )

    declarations = _lower_query_parameters(tree)
    # A parameter is in scope for the whole query, `let` bindings included, so it
    # seeds the same substitution pass those use.
    seed: Scalars = {
        d.name: ir.Parameter(d.name, d.type, d.slot) for d in declarations
    }
    # Groups are collected before the bindings, and the context wraps them, because
    # a `let` may itself be bound to a `macro-expand` — which resolves its group
    # through this context. Lowering the bindings outside it reported every group
    # as unmapped, however well mapped it was.
    groups = dict(_lower_let_entity_groups(tree))

    pipe = _collapse(statements[0])
    with _macro_context(groups, entity_groups), _function_scope(
        functions, database, clusters, kql
    ):
        scalars, tabulars = _lower_lets(tree, seed)
        if _cls(pipe) != "PipeExpression":
            # A source with no pipeline at all, e.g. `print 1` or `datatable()`.
            query = _lower_head(pipe, [])
        else:
            parts = _rule_children(pipe)
            query = _lower_head(parts[0], parts[1:])
        # Calls in the query itself: placed after every `let`, all of which the
        # query sees.
        tabulars.extend(_drain_pending())

    names = {name for name, _ in tabulars}
    query = _substitute_query(query, _pipeline_scope(scalars))
    query = _resolve_in_subqueries(query, names)
    # The bindings need the same pass: `let u = T | where x in (V)` is the same
    # expression as the top-level form and was previously left unresolved.
    # Resolved against the whole set rather than the names declared *before*
    # each one — a forward reference is Kusto's error to give, and refusing to
    # resolve it here would report it as a missing column instead.
    query.lets.extend(
        (name, _resolve_in_subqueries(bound, names)) for name, bound in tabulars
    )
    query.parameters.extend(declarations)
    return query


def _lower_head(head: Any, rest: list[Any]) -> ir.Query:
    """Build the query from its first element and the operators piped onto it.

    Exists for `union`, which is the one construct that can *start* a query and
    is also an operator. `union A, B` and `A | union B` return identical results
    — measured — so the leading form becomes the piped one here rather than
    being modelled a second time, and every later stage sees one shape.
    """
    _GRAPH_LETS = _GRAPH_LETS_STATE.get()
    head = _collapse(head)
    if _cls(head) in _NAME_KINDS and _GRAPH_LETS.get(_name_text(head) or "") is not None:
        # A graph-valued `let` (`let G = E | make-graph …; G | graph-match …`)
        # is not a CTE: it is spliced in front of the operators that use it.
        bound_head, bound_rest = _GRAPH_LETS[_name_text(head) or ""]
        return _lower_head(bound_head, bound_rest + rest)
    from .lower_graph import lower_graph_head, make_graph_index

    found = make_graph_index(rest)
    if found is not None:
        return lower_graph_head(head, rest[:found], rest[found], rest[found + 1:])
    if _cls(head) == "MacroExpandOperator":
        return _lower_macro_expand(head, _rule_children(head), rest)
    if _cls(head) == "UnionOperator":
        union = _lower_union(head, _rule_children(head))
        first, *others = union.branches
        query = ir.Query(first.source, list(first.operators))
        query.operators.append(dataclasses.replace(union, branches=tuple(others)))
        query.operators.extend(_lower_operators(rest))
        return query
    return ir.Query(_lower_source(head), _lower_operators(rest))


def _resolve_in_subqueries(query: ir.Query, tabular_names: set[str]) -> ir.Query:
    """Rewrite ``x in (T)`` where T is a tabular ``let`` into a subquery.

    At lowering time a bare `T` is indistinguishable from a column reference;
    only once the `let` bindings are known can it be resolved. Left as a
    ColumnRef it would compare against a column that does not exist.

    Applied to **every** query in the tree — the `let` bindings themselves, a
    join's or lookup's right side, and each union branch — not just the final
    pipeline. It used to run on the top level only, so `x in (T)` worked in the
    query but not one line higher in `let u = ... | where x in (T)`, which is
    the same expression in a place the walk never reached.
    """
    if not tabular_names:
        return query

    def fix(node: ir.Expr) -> ir.Expr:
        # `has_any` / `has_all` take the same shape of right-hand side as `in`,
        # so a tabular `let` on the right resolves the same way.
        if isinstance(node, (ir.InList, ir.HasList)):
            if (
                node.subquery is None
                and len(node.items) == 1
                and isinstance(node.items[0], ir.ColumnRef)
                and node.items[0].name in tabular_names
            ):
                return dataclasses.replace(
                    node,
                    items=(),
                    subquery=ir.Query(ir.TableRef(node.items[0].name)),
                )
            # Deeper too: a `toscalar` item's body, and a tabular one's own
            # `x in (T)` — `y in (A | where x in (T))`.
            return dataclasses.replace(
                node,
                items=tuple(fix(i) for i in node.items),
                subquery=None if node.subquery is None else recurse(node.subquery),
            )
        if isinstance(node, ir.BinaryOp):
            return dataclasses.replace(node, left=fix(node.left), right=fix(node.right))
        if isinstance(node, ir.UnaryOp):
            return dataclasses.replace(node, operand=fix(node.operand))
        if isinstance(node, ir.FunctionCall):
            return dataclasses.replace(node, args=tuple(fix(a) for a in node.args))
        if isinstance(node, ir.Between):
            return dataclasses.replace(
                node, value=fix(node.value), low=fix(node.low), high=fix(node.high)
            )
        if isinstance(node, ir.LetRef):
            return dataclasses.replace(node, value=fix(node.value))
        if isinstance(node, ir.ToScalar):
            return dataclasses.replace(node, query=recurse(node.query))
        return node

    def recurse(inner: ir.Query) -> ir.Query:
        return _resolve_in_subqueries(inner, tabular_names)

    ops: list[ir.Operator] = []
    for op in query.operators:
        if isinstance(op, ir.Where):
            ops.append(dataclasses.replace(op, predicate=fix(op.predicate)))
        elif isinstance(op, (ir.Project, ir.Extend, ir.Distinct)):
            ops.append(dataclasses.replace(
                op,
                expressions=tuple(
                    dataclasses.replace(e, expr=fix(e.expr)) for e in op.expressions
                ),
            ))
        elif isinstance(op, ir.Summarize):
            # `summarize n = countif(x in (T))`, and a `toscalar` in either list.
            ops.append(dataclasses.replace(
                op,
                aggregates=tuple(
                    dataclasses.replace(a, expr=fix(a.expr)) for a in op.aggregates
                ),
                by=tuple(dataclasses.replace(b, expr=fix(b.expr)) for b in op.by),
            ))
        elif isinstance(op, ir.Sort):
            ops.append(dataclasses.replace(
                op, keys=tuple(dataclasses.replace(k, expr=fix(k.expr)) for k in op.keys)
            ))
        elif isinstance(op, (ir.Join, ir.Lookup)):
            ops.append(dataclasses.replace(op, right=recurse(op.right)))
        elif isinstance(op, ir.Union):
            ops.append(
                dataclasses.replace(
                    op, branches=tuple(recurse(b) for b in op.branches)
                )
            )
        else:
            ops.append(op)

    lets: list[tuple[str, ir.Query | ir.Expr]] = [
        (name, recurse(bound) if isinstance(bound, ir.Query) else bound)
        for name, bound in query.lets
    ]
    source = query.source
    if isinstance(source, ir.GraphSource):
        from .lower_graph import map_queries

        source = map_queries(source, recurse)
    elif isinstance(source, ir.PrintSource):
        # `print v = toscalar(T | where k in (U) | count)`
        source = dataclasses.replace(
            source,
            expressions=tuple(
                dataclasses.replace(e, expr=fix(e.expr)) for e in source.expressions
            ),
        )
    return dataclasses.replace(
        query, source=source, operators=ops, lets=lets, parameters=list(query.parameters)
    )


def _find_all(node: Any, class_name: str) -> list[Any]:
    found: list[Any] = []
    if _cls(node) == class_name:
        found.append(node)
        return found
    for child in _rule_children(node):
        found.extend(_find_all(child, class_name))
    return found


# Re-exported for callers that want the raw parser type.
_ = KqlParser


# ---------------------------------------------------------------------------
# declare query_parameters
# ---------------------------------------------------------------------------


def _apply_set_statements(tree: Any) -> None:
    """Honour, ignore or refuse each ``set NAME [= VALUE]`` at the top level.

    Kusto's `set` statement sets a **request option** for the duration of the
    query — the same options `ClientRequestProperties.set_option` sends beside
    it — so the classification comes from one table (`duckdb_kql.options`) rather
    than a second list that can drift from the client's.

    Three outcomes, and the middle one is the reason this is not simply a
    refusal: an option classified as a no-op there is a no-op here too, so
    accepting it silently *is* honouring it. Refusing would reject a query Kusto
    runs, over an option that changes nothing either way.

    Measured on the emulator: a later `set` of the same option wins, `set`
    composes with `declare query_parameters` and `let`, and Kusto accepts an
    **unknown** option silently. We refuse an unknown one — see
    `duckdb_kql.options` for why.
    """
    from .options import (
        OPTION_SUPPORT,
        SET_STATEMENT_NO_OP,
        SET_STATEMENT_ONLY_AT_EXECUTION,
        OptionSupport,
        accepts,
    )
    from .translate import pin

    for statement in _find_all(tree, "SetStatement"):
        name, value = _read_set_statement(statement)
        # The fallback wording matters. Kusto has more request options than this
        # table lists, so "no such option" would be a claim about Kusto rather
        # than about us — and a caller who wrote a real one would be told it does
        # not exist.
        support, reason = OPTION_SUPPORT.get(
            name,
            (
                OptionSupport.REFUSED,
                "not one of the request options this translator implements; see "
                "duckdb_kql.options.OPTION_SUPPORT for the ones it does",
            ),
        )
        if name in SET_STATEMENT_ONLY_AT_EXECUTION:
            raise KqlUnsupportedError(
                f"set {name}",
                span=_span(statement),
                hint=SET_STATEMENT_ONLY_AT_EXECUTION[name],
            )
        if support == OptionSupport.NO_OP or name in SET_STATEMENT_NO_OP:
            continue
        if support == OptionSupport.CONDITIONAL:
            if accepts(name, _set_statement_payload(value)):
                continue
            raise KqlUnsupportedError(
                f"set {name}",
                span=_span(statement),
                hint=reason,
            )
        if name == "query_now":
            pin(_read_query_now(statement, value))
            continue
        raise KqlUnsupportedError(
            f"set {name}", span=_span(statement), hint=reason
        )


def _read_set_statement(statement: Any) -> tuple[str, Any | None]:
    """The option's name, lower-cased, and its value node if it has one.

    ``set notruncation`` carries no value, which the grammar allows; only the
    options that need one complain about its absence.
    """
    kids = _rule_children(statement)
    if not kids:
        raise _unsupported(statement, "set")
    found = _find_names(kids[0])
    name = (found[0] if found else kids[0].getText()).lower()
    return name, kids[1] if len(kids) > 1 else None


def _set_statement_payload(value: Any | None) -> Any:
    """What `options.accepts` reads from a ``set`` value: a timespan literal's
    text, wrapper removed, or a string literal's value — and None for anything
    else, a number or a bare name, which no conditional option accepts."""
    if value is None:
        return None
    try:
        lowered = _lower_expr(_collapse(value))
    except KqlError:
        return None
    if isinstance(lowered, ir.Literal) and lowered.kind in ("timespan", "string"):
        return lowered.value if isinstance(lowered.value, str) else None
    return None


def _read_query_now(statement: Any, value: Any | None) -> _dt.datetime:
    """The datetime a ``set query_now = datetime(...)`` names.

    Kusto requires a **datetime literal** here, measured: a string, a timespan, a
    long, a bare name and a missing value are each rejected with
    General_BadRequest, and `datetime(2020-01-02 03:04:05.678)` is accepted. So
    this refuses the same set rather than accepting a string it would have to
    guess the meaning of — the Python `query_now=` argument is the surface that
    takes an ISO string, where the caller can see the coercion.
    """
    if value is None:
        raise KqlUnsupportedError(
            "set query_now",
            span=_span(statement),
            hint="needs a value, as `set query_now = datetime(2020-01-02 12:00)`",
        )
    lowered = _lower_expr(_collapse(value))
    if not (isinstance(lowered, ir.Literal) and lowered.kind == "datetime"):
        raise KqlUnsupportedError(
            "set query_now",
            span=_span(statement),
            hint="takes a datetime literal, as `datetime(2020-01-02 12:00)`; "
            "Kusto refuses anything else here too",
        )
    from .params import as_datetime

    return as_datetime(lowered.value, "query_now")


def _lower_query_parameters(tree: Any) -> list[ParameterDeclaration]:
    """Collect ``declare query_parameters(...)`` declarations, in order.

    Slots are positional (``kqlp0``, ``kqlp1``, …) rather than derived from the
    declared name. A KQL identifier can be an escaped name holding arbitrary
    text; generating the slot keeps every byte of the emitted SQL ours.
    """
    declarations: list[ParameterDeclaration] = []
    seen: set[str] = set()

    for statement in _find_all(tree, "DeclareQueryParametersStatement"):
        for node in _find_all(statement, "DeclareQueryParametersStatementParameter"):
            kids = _rule_children(node)
            if len(kids) < 2:
                raise _unsupported(node, "query_parameters declaration")

            name = _parameter_name(kids[0])
            if name in seen:
                raise KqlSchemaError(name, hint="declared as a query parameter twice")
            seen.add(name)

            kind = normalize_type(kids[1].getText())
            default = None
            for extra in kids[2:]:
                if _cls(extra) == "ScalarParameterDefault":
                    default = _parameter_default(extra, kind)

            declarations.append(
                ParameterDeclaration(
                    name=name,
                    type=kind,
                    slot=f"kqlp{len(declarations)}",
                    default=default,
                )
            )

    return declarations


def _parameter_name(node: Any) -> str:
    """The declared name, with any ``['...']`` escaping removed."""
    text: str = node.getText()
    if text.startswith("['") and text.endswith("']"):
        return text[2:-2]
    if text.startswith('["') and text.endswith('"]'):
        return text[2:-2]
    return text


def _parameter_default(node: Any, kind: str) -> Any:
    """Evaluate a declaration's ``= <literal>`` default to a Python value.

    Only literals are accepted. A default that could *compute* would need the
    full expression machinery at bind time, and a parameter default is not worth
    that: declare it required instead.
    """
    from .params import coerce

    literals = _find_all(node, "LiteralExpression")
    if not literals:
        raise _unsupported(node, "query_parameters default")
    expr = _lower_expr(_collapse(literals[0]))
    if not isinstance(expr, ir.Literal):
        raise _unsupported(node, "query_parameters default")
    return coerce(expr.value, kind, "<default>")


# ---------------------------------------------------------------------------
# let bindings
# ---------------------------------------------------------------------------

#: Node kinds that make a `let` value tabular rather than scalar.
_TABULAR_VALUE = {
    "PipeExpression", "DataTableExpression", "RangeExpression", "PrintOperator",
    # The two operators that can also *start* a query, so a `let` bound to one is
    # tabular even though nothing pipes into it. `union` was here alone, and the
    # comment claiming it was the only one is how `macro-expand` came to be read
    # as a scalar: `let T = macro-expand G as X (X.T)` failed on the operator
    # rather than binding a table.
    "UnionOperator",
    "MacroExpandOperator",
}


def _is_tabular_value(node: Any, scalars: Scalars) -> bool:
    """Whether a ``let`` binds a table or a scalar.

    A pipeline or an inline table is unambiguous. A bare identifier is an alias
    for another table — unless it names a scalar `let` already in scope, in
    which case it is that scalar.

    Parentheses are stripped first. `let U = (T | where x == 1)` is legal KQL and
    was being read as a *scalar* binding, so it failed with "unsupported
    construct PipeExpression" — an error about the pipeline, when the only
    problem was the brackets around it.
    """
    _LET_FUNCTIONS = _LET_FUNCTIONS_STATE.get()
    node = _unparenthesize(node)
    kind = _cls(node)
    if kind in _TABULAR_VALUE:
        return True
    if kind == "FunctionCallOrPathPathExpression" and (
        _lower_scoped_table(node) or _is_database_path(node)
    ):
        # `let t = scope.T` inside a macro-expand body binds a TABLE. Without
        # this it read as a scalar, because `scope.T` is dynamic property access
        # to everything that has not been told what `scope` is. The same held
        # for `let t = database('D').T`, which failed as a table named `t`.
        return True
    if kind == "DotCompositeFunctionCallExpression" and _is_database_path(node):
        # `database('D').F()`, a stored function in another database.
        return True
    if kind == "NamedFunctionCallExpression":
        # `let X = ReadEvents()` binds the function's rows.
        kids = _rule_children(node)
        found = _find_names(kids[0]) if kids else []
        if not found or found[0] in _LET_FUNCTIONS:
            return False
        return _stored(found[0], None) is not None
    if kind in _NAME_KINDS:
        name = _name_text(node)
        return name is not None and name not in scalars
    return False


def _is_database_path(node: Any) -> bool:
    """Whether *node* starts at ``database(...)`` or ``cluster(...)``."""
    parts = _rule_children(node)
    calls = _find_all(parts[0], "NamedFunctionCallExpression") if parts else []
    if not calls:
        return False
    heads = _rule_children(calls[0])
    return bool(heads) and heads[0].getText().lower() in ("database", "cluster")


def _unparenthesize(node: Any) -> Any:
    """Strip redundant brackets around a tabular expression."""
    node = _collapse(node)
    while _cls(node) == "ParenthesizedExpression":
        rules = _rule_children(node)
        if not rules:
            break
        node = _collapse(rules[0])
    return node


def _lower_query_node(node: Any) -> ir.Query:
    """Lower a tabular expression node into a Query.

    Goes through `_lower_head` rather than `_lower_source` so that a subquery
    *starting* with `union` — a `let` binding, a join's right side, a nested
    union branch — lowers the same way a top-level one does.
    """
    node = _unparenthesize(node)
    if _cls(node) == "PipeExpression":
        parts = _rule_children(node)
        return _lower_head(parts[0], parts[1:])
    return _lower_head(node, [])


def _lower_operators(nodes: list[Any]) -> list[ir.Operator]:
    """Lower a run of piped operators, dropping the ones that are no-ops.

    `render` lowers to None: it is a visualization directive that leaves the
    result table untouched.
    """
    out: list[ir.Operator] = []
    for node in nodes:
        op = _lower_operator(node)
        if isinstance(op, list):
            # One written operator that desugars into several — `mv-expand` of a
            # computed expression is an `extend` and then an expansion.
            out.extend(op)
        elif op is not None:
            out.append(op)
    return out


def _pipeline_scope(scalars: Scalars) -> Scalars:
    """*scalars* as they are read at a pipeline position.

    There a column of the operator's input shadows a `let` or query parameter of
    the same name (R23), so each binding becomes a `LetRef` that keeps both and
    lets translation choose. Only a pipeline position: a scalar `let`'s own
    value, and a scalar function's body, parameters and locals, bind eagerly —
    measured, the function's closure and parameters win over a column there.
    """
    return {name: ir.LetRef(name, value) for name, value in scalars.items()}


def _substitute(node: Any, scalars: Scalars) -> Any:
    """Replace scalar ``let`` references inside an expression.

    A `let` is a query-scope binding, not a column, so this runs as a pass over
    the IR rather than being threaded through every lowering function.

    **The memo is not a micro-optimisation.** Substitution puts the *same*
    object at every reference — ``scalars.get(name)`` hands back what it was
    given — so a chain of `let`s that each read the one before is a DAG, and the
    node for step *n* has two edges to the node for step *n-1*, not two copies
    of it. Without a memo this walk rebuilds each shared node once per path
    through it, which turns that DAG back into a tree of 2^n nodes: a ten-step
    chain lowered to 3,095 nodes where 50 would do, and a fourteen-step one to
    49,183. Keeping the sharing costs one dict and is what lets the emitter see
    that two references are the same expression.

    Keyed on ``id`` rather than the node itself: the IR is frozen and hashable,
    so an equality-keyed memo would also merge nodes that are *equal* but were
    written separately, and this pass has no business deciding those are one
    expression. The memo lives for one top-level call, so every key is an object
    the caller is still holding and no id can be recycled under it.
    """
    return _substitute_memo(node, scalars, {})


def _substitute_memo(node: Any, scalars: Scalars, memo: dict[int, Any]) -> Any:
    """:func:`_substitute`'s recursion, carrying the sharing memo."""
    hit = memo.get(id(node), _MISSING)
    if hit is not _MISSING:
        return hit
    out = _substitute_once(node, scalars, memo)
    memo[id(node)] = out
    return out


#: A sentinel, because ``None`` is a value this memo legitimately stores.
_MISSING = object()


def _substitute_once(node: Any, scalars: Scalars, memo: dict[int, Any]) -> Any:
    """One node of :func:`_substitute`, before the memo is consulted."""

    def _substitute(node: Any, scalars: Scalars) -> Any:
        return _substitute_memo(node, scalars, memo)

    if isinstance(node, ir.ColumnRef):
        return scalars.get(node.name, node)
    if isinstance(node, ir.LetRef):
        # A binding made by an inner scope — an `invoke` argument — may read a
        # name an outer one binds: `invoke f(K)` puts `K` inside `f`'s parameter.
        return dataclasses.replace(node, value=_substitute(node.value, scalars))
    if isinstance(node, ir.BinaryOp):
        return dataclasses.replace(
            node,
            left=_substitute(node.left, scalars),
            right=_substitute(node.right, scalars),
        )
    if isinstance(node, ir.UnaryOp):
        return dataclasses.replace(node, operand=_substitute(node.operand, scalars))
    if isinstance(node, ir.FunctionCall):
        return dataclasses.replace(
            node, args=tuple(_substitute(a, scalars) for a in node.args)
        )
    if isinstance(node, ir.NamedExpr):
        return dataclasses.replace(node, expr=_substitute(node.expr, scalars))
    if isinstance(node, ir.PathAccess):
        # `let d = dynamic({...}); print d.a` — without this the base stays an
        # unbound column reference and the query fails to bind.
        return dataclasses.replace(
            node,
            base=_substitute(node.base, scalars),
            steps=tuple(
                s if s.index is None
                else dataclasses.replace(s, index=_substitute(s.index, scalars))
                for s in node.steps
            ),
        )
    if isinstance(node, (ir.InList, ir.HasList)):
        # `let areas = dynamic(['a','b']); T | where State has_any (areas)` is
        # real corpus KQL. Without HasList here the name stayed a ColumnRef and
        # the generated SQL referenced a column that does not exist.
        #
        # The tabular form's body is a query of its own, and it was never
        # reached: `let k = 2; … | where a in (T | where b > k)` failed to bind
        # — and over an input with a column `k`, DuckDB bound the body's `k`
        # to *that*, the outer row's, and answered. Measured: Kusto reads the
        # `let`, `[3]`; here every row.
        return dataclasses.replace(
            node,
            value=_substitute(node.value, scalars),
            items=tuple(_substitute(i, scalars) for i in node.items),
            subquery=None if node.subquery is None
            else _substitute_query(node.subquery, _body_scope(scalars)),
        )
    if isinstance(node, ir.ToScalar):
        query = node.query
        source = query.source
        if (
            not query.operators
            and isinstance(source, ir.TableRef)
            and source.database is None
            and source.cluster is None
            and source.name in scalars
        ):
            # `toscalar(c)` over a scalar `let` is its value — measured.
            return _substitute(_scalar_toscalar(ir.ColumnRef(source.name)), scalars)
        return dataclasses.replace(
            node, query=_substitute_query(query, _body_scope(scalars))
        )
    if isinstance(node, ir.Between):
        # `let Start = datetime(...); let End = Start + 7d;
        #  T | where StartTime between (Start .. End)` is corpus KQL too, and
        # without this the bounds stayed ColumnRefs — DuckDB then reported a
        # missing column called `Start`, which is the whole bug a walker that
        # does not descend into a new node produces.
        return dataclasses.replace(
            node,
            value=_substitute(node.value, scalars),
            low=_substitute(node.low, scalars),
            high=_substitute(node.high, scalars),
        )
    if isinstance(node, ir.SortKey):
        return dataclasses.replace(node, expr=_substitute(node.expr, scalars))
    if isinstance(node, ir.GraphElement):
        # Inside map()/all()/any() an element's property wins over a `let` of
        # the same name, and any other name reaches the `let` — measured. Which
        # it is depends on the element's properties, so both are kept.
        fallback = scalars.get(node.name)
        return node if fallback is None else dataclasses.replace(node, fallback=fallback)
    if isinstance(node, ir.GraphCall) and node.body is not None:
        return dataclasses.replace(node, body=_substitute(node.body, scalars))
    return node


def _body_scope(scalars: Scalars) -> Scalars:
    """*scalars* as a nested query's body reads them — `toscalar(T | …)`,
    `x in (T | …)`.

    The body is a pipeline of its own, so a column of *its* input shadows a
    binding (R23) and each is a `LetRef`, whatever the scope around it does.
    A binding whose value reads the row around the body — a scalar function's
    parameter bound to `i` in `extend c = f(i)` — becomes `ir.RowContext`:
    the body is evaluated once, outside any row, and Kusto refuses (CRT0018).
    """
    scope: Scalars = {}
    for name, value in scalars.items():
        inner = value.value if isinstance(value, ir.LetRef) else value
        scope[name] = ir.LetRef(name, ir.RowContext(name) if _reads_row(inner) else inner)
    return scope


def _reads_row(expr: ir.Expr) -> bool:
    """Whether *expr* reads a column, outside any nested query of its own."""
    stack: list[object] = [expr]
    while stack:
        current = stack.pop()
        if isinstance(current, (ir.Query, ir.RowContext)):
            continue
        if isinstance(current, ir.ColumnRef):
            return True
        if isinstance(current, (list, tuple)):
            stack.extend(current)
        elif dataclasses.is_dataclass(current) and not isinstance(current, type):
            stack.extend(getattr(current, f.name) for f in dataclasses.fields(current))
    return False


def _substitute_query(query: ir.Query, scalars: Scalars) -> ir.Query:
    if not scalars:
        return query
    source = query.source
    if isinstance(source, ir.DataTable):
        source = dataclasses.replace(
            source, values=tuple(_substitute(v, scalars) for v in source.values)
        )
    elif isinstance(source, ir.PrintSource):
        source = dataclasses.replace(
            source,
            expressions=tuple(_substitute(e, scalars) for e in source.expressions),
        )
    elif isinstance(source, ir.RangeSource):
        # `let n = 20; range y from 0 to n step 5`. Without this the bound stays
        # an unbound column reference and DuckDB rejects the query — a loud
        # failure, but for a query Kusto runs.
        source = dataclasses.replace(
            source,
            start=_substitute(source.start, scalars),
            stop=_substitute(source.stop, scalars),
            step=_substitute(source.step, scalars),
        )
    elif isinstance(source, ir.GraphSource):
        from .lower_graph import map_expressions, map_queries

        source = map_queries(source, lambda q: _substitute_query(q, scalars))
        source = map_expressions(source, lambda e: _substitute(e, scalars))
    return dataclasses.replace(
        query,
        source=source,
        operators=[_substitute_operator(op, scalars) for op in query.operators],
        lets=list(query.lets),
    )


def _substitute_operator(op: ir.Operator, scalars: Scalars) -> ir.Operator:
    if isinstance(op, ir.Where):
        return dataclasses.replace(op, predicate=_substitute(op.predicate, scalars))
    if isinstance(op, (ir.Project, ir.Extend, ir.Distinct)):
        return dataclasses.replace(
            op, expressions=tuple(_substitute(e, scalars) for e in op.expressions)
        )
    if isinstance(op, ir.Sort):
        return dataclasses.replace(
            op, keys=tuple(_substitute(k, scalars) for k in op.keys)
        )
    if isinstance(op, ir.Summarize):
        return dataclasses.replace(
            op,
            aggregates=tuple(_substitute(a, scalars) for a in op.aggregates),
            by=tuple(_substitute(k, scalars) for k in op.by),
        )
    if isinstance(op, (ir.Join, ir.Lookup)):
        return dataclasses.replace(op, right=_substitute_query(op.right, scalars))
    if isinstance(op, ir.Union):
        return dataclasses.replace(
            op, branches=tuple(_substitute_query(b, scalars) for b in op.branches)
        )
    return op


def _refuse_redeclared_let(name: str, declared: set[str]) -> None:
    """Kusto refuses a second ``let`` of the same name — SEM0079, both kinds.

    Not shadowing, which is what both halves here used to do in their own way
    and neither did on purpose. Scalars are a `dict`, so a redeclaration
    silently overwrote and `let v = 1; let v = 2; print x = v` answered **2**
    where a cluster refuses the query. Tabulars are a list, so two same-named
    bindings both became CTEs and DuckDB raised `Duplicate CTE name` — loud, but
    naming nothing the user wrote.

    Measured before choosing: *"Let with the same name was already used in
    current context"*, for `let v = 1; let v = 2` and for the tabular pair
    alike. So refusing closes both, and the scalar half is the one that was
    quietly wrong. A fix that made the tabular path shadow "like the scalar path
    already does" would have spread the defect rather than closed it.

    Deliberately scoped to `let`-vs-`let`. A `let` naming a declared **query
    parameter** goes through *seed*, and is left alone: the emulator refuses any
    query that declares a parameter without a client-side value, so it cannot
    say what that shadow does, and a refusal with no measurement behind it is
    the kind of guess this project does not make.
    """
    if name in declared:
        raise KqlUnsupportedError(
            f"let:{name}",
            hint=f"'{name}' is already bound by an earlier let in this query; "
            "Kusto refuses a redeclaration (SEM0079) rather than shadowing it",
        )


def _lower_lets(
    tree: Any, seed: Scalars | None = None, nested: bool = False
) -> tuple[Scalars, list[tuple[str, ir.Query]]]:
    """Collect ``let`` bindings in declaration order.

    Returns ``(scalars, tabulars)``. Later bindings may reference earlier ones,
    so scalars are substituted as they are collected. *seed* pre-populates the
    scalar scope — query parameters live there, since a ``let`` may read one.
    """
    _FN = _FN_STATE.get()
    _GRAPH_LETS = _GRAPH_LETS_STATE.get()
    scalars: Scalars = dict(seed or {})
    tabulars: list[tuple[str, ir.Query]] = []
    #: Names bound by a `let` in this context, for the SEM0079 check. Not
    #: `scalars`, which is seeded with query parameters.
    declared: set[str] = set()
    if _FN is not None:
        # A stored function called below takes its arguments from here.
        _FN.scalars = scalars

    for statement in _find_all(tree, "LetStatement"):
        # A `let` written *inside* a macro-expand body belongs to that body and
        # is lowered per entity, with the scope bound. Collecting it here would
        # lower `let t = scope.T` with no scope in force, where `scope.T` is
        # just dynamic property access on a column.
        if not nested and _within_macro_expand(statement):
            continue
        decls = _rule_children(statement)
        if not decls:
            continue
        decl = decls[0]
        kind = _cls(decl)

        if kind == "LetEntityGroupDeclaration":
            # Collected separately, by `_lower_let_entity_groups`: an entity
            # group is neither a scalar nor a table.
            continue
        if kind == "LetFunctionDeclaration":
            _declare_let_function(decl, scalars)
            continue

        kids = _rule_children(decl)
        if len(kids) < 2:
            raise _unsupported(decl, "let")
        let_names = _find_names(kids[0])
        name = let_names[0] if let_names else kids[0].getText()
        _refuse_redeclared_let(name, declared)
        declared.add(name)
        value = _collapse(kids[-1])

        from .lower_graph import is_graph_value

        if is_graph_value(value):
            parts = _rule_children(_unparenthesize(value))
            _GRAPH_LETS[name] = (parts[0], parts[1:])
            continue
        if kind == "LetMaterializeDeclaration" or _is_tabular_value(value, scalars):
            # `materialize()` caches the body, and for a deterministic body that
            # cannot change the result. For one calling `new_guid()` it does —
            # measured, `T | union T` is six distinct GUIDs over three rows, and
            # three when `T` is materialized — so the IR keeps it.
            bound = _substitute_query(_lower_query_node(value), _pipeline_scope(scalars))
            if kind == "LetMaterializeDeclaration":
                bound = dataclasses.replace(bound, materialized=True)
            # A stored function called in the value is a binding of its own,
            # placed just before this one: it sees the `let`s this one sees.
            tabulars.extend(_drain_pending())
            tabulars.append((name, bound))
            _see_tabular(name)
        else:
            scalars[name] = _substitute(_lower_expr(value), scalars)

    return scalars, tabulars


#: `in` family, KQL spelling -> (negated, case_insensitive).
_IN_OPERATORS = {
    "in": (False, False),
    "!in": (True, False),
    "in~": (False, True),
    "!in~": (True, True),
}


#: `has_any` / `has_all` share the `in` family's grammar rule
#: (`listEqualityExpression`) but not its semantics — see ir.HasList.
_HAS_LIST_OPERATORS = {"has_any": False, "has_all": True}


def _lower_in_list(node: Any, rules: list[Any]) -> ir.Expr:
    """Lower ``x in (a, b, ...)``, its ``!in`` / ``in~`` variants, and the
    ``has_any`` / ``has_all`` forms that share the same grammar rule.

    The operator is a bare token between the value and the parenthesised list,
    and the list items arrive as separate rule children.
    """
    op = None
    for child in _children(node):
        if not type(child).__name__.endswith("Context"):
            text = child.getText().strip().lower()
            if text in _IN_OPERATORS or text in _HAS_LIST_OPERATORS:
                op = text
                break
    if op is None:
        # Name the operator that is actually there. This used to say "in"
        # unconditionally — the handler's name, not the query's — so an
        # unsupported `has_any` was reported as an unsupported `in`, pointing
        # at the wrong half of the expression.
        raise _unsupported(node, _list_operator_text(node) or "in")

    if len(rules) < 2:
        raise _unsupported(node, op)

    if op in _HAS_LIST_OPERATORS:
        return _lower_has_list(node, rules, op)

    value = _lower_expr(rules[0])
    negated, case_insensitive = _IN_OPERATORS[op]

    items = []
    for r in rules[1:]:
        try:
            items.append(_lower_expr(r))
        # The PERF203 suppression below: the handler is per-item on purpose —
        # one rule failing to lower is what identifies the tabular form, so it
        # cannot be hoisted out of the loop.
        except KqlUnsupportedError:
            # The right-hand side may be a whole tabular expression rather than
            # a value list -- `x in (T | project col)`. That is what the vendored
            # grammar patch (grammar/UPSTREAM.md, PATCH 001) exists to accept.
            if len(rules) != 2:
                raise
            return ir.InList(
                value, (), negated, case_insensitive, _lower_query_node(r)
            )
    return ir.InList(value, tuple(items), negated, case_insensitive)


def _lower_between(node: Any, rules: list[Any]) -> ir.Expr:
    """Lower ``x between (low .. high)`` / ``x !between (low .. high)``.

    Three operand rules and one operator token; `..` and the brackets are
    punctuation. The negation is read from the token rather than from the node
    text, which would also match a `!between` occurring inside a string literal
    on the left.
    """
    if len(rules) != 3:
        raise _unsupported(node, "between")
    negated = (_list_operator_text(node) or "between").startswith("!")
    return ir.Between(
        _lower_expr(rules[0]), _lower_expr(rules[1]), _lower_expr(rules[2]), negated
    )


def _list_operator_text(node: Any) -> str | None:
    """The operator token of a ``listEqualityExpression`` or a ``between``.

    Everything between the value and the opening parenthesis is the operator, so
    the first bare token that is not punctuation is it. `in`/`has_any` use it
    only to name the construct in an error; `between` reads its **negation**
    from it, so `..` is excluded too rather than relying on the operator token
    coming first.
    """
    for child in _children(node):
        if type(child).__name__.endswith("Context"):
            continue
        text: str = child.getText().strip()
        if text and text not in ("(", ")", ",", ".."):
            return text.lower()
    return None


def _lower_has_list(node: Any, rules: list[Any], op: str) -> ir.Expr:
    """Lower ``x has_any (...)`` / ``x has_all (...)`` (R3).

    Term matching, not equality — the items are `has` needles. The right-hand
    side may be a value list, a `dynamic` array, or a tabular subquery; the
    emulator accepts all three.
    """
    value = _lower_expr(rules[0])
    require_all = _HAS_LIST_OPERATORS[op]

    items = []
    for r in rules[1:]:
        try:
            items.append(_lower_expr(r))
        except KqlUnsupportedError:
            # Same shape as the `in` case: a tabular right-hand side rather than
            # a value list. `x has_any (T | project col)` is accepted by Kusto.
            if len(rules) != 2:
                raise
            return ir.HasList(value, (), require_all, _lower_query_node(r))
    return ir.HasList(value, tuple(items), require_all)


# ---------------------------------------------------------------------------
# dynamic / JSON
# ---------------------------------------------------------------------------


def _lower_dynamic_literal(node: Any) -> ir.Expr:
    """``dynamic(<json>)`` — keep the JSON text verbatim.

    KQL's JSON dialect accepts single quotes where strict JSON requires double,
    so the payload is normalised rather than passed straight through.
    """
    values = [c for c in _rule_children(node) if _cls(c) == "JsonValue"]
    if not values or values[0].getText().strip().lower() == "null":
        # `dynamic(null)` is a **typed** null (TRANSLATION.md §3), not a bare
        # one. It used to lower to `Literal(None, "null")` and render as plain
        # NULL, which lost the type — and with it `tostring(dynamic(null))`,
        # which is the empty string in Kusto and came back as null here.
        return ir.Literal(None, "dynamic")
    from .lower_dynamic import lower as lower_dynamic

    # A payload holding a datetime, timespan, guid, typed number or nested
    # dynamic needs converting; plain JSON keeps the path below unchanged.
    converted = lower_dynamic(values[0])
    if converted is not None:
        return converted
    return ir.Literal(_normalize_json(values[0].getText().strip()), "dynamic")


def _normalize_json(text: str) -> str:
    """Rewrite KQL's JSON spelling into strict JSON.

    `dynamic({'a':1})` is legal KQL but not legal JSON, and DuckDB's parser
    rejects it. Converting quote by quote (rather than a blind replace) keeps
    apostrophes inside double-quoted strings intact.
    """
    out: list[str] = []
    in_double = in_single = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
        elif ch == "'" and not in_double:
            in_single = not in_single
            out.append('"')
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _lower_path(node: Any) -> ir.Expr:
    """``d.a``, ``d[0]``, ``d['a']`` and chains of them."""
    kids = _rule_children(node)
    if not kids:
        raise _unsupported(node, "path")

    base = _lower_expr(kids[0])
    steps: list[ir.PathStep] = []
    for op in kids[1:]:
        inner = _collapse(op)
        cls = _cls(inner)
        if cls == "FunctionCallOrPathPathOperation":
            names = _find_names(inner)
            if not names:
                raise _unsupported(inner, "path step")
            steps.append(ir.PathStep(name=names[0]))
        elif cls == "FunctionCallOrPathElementOperation":
            exprs = _rule_children(inner)
            if not exprs:
                raise _unsupported(inner, "path step")
            index = _lower_expr(exprs[0])
            # `d['a']` is property access spelled with brackets, not an index.
            if isinstance(index, ir.Literal) and index.kind == "string":
                steps.append(ir.PathStep(name=str(index.value)))
            else:
                steps.append(ir.PathStep(index=index))
        else:
            raise _unsupported(inner, "path step")

    if not steps:
        return base
    return ir.PathAccess(base, tuple(steps))


def _lower_parse(node: Any, kids: list[Any], *, drop_unmatched: bool) -> ir.Operator:
    """``parse [kind=k [flags=f]] Expression with <pattern>`` / ``parse-where``.

    The grammar already shapes the pattern into segments — each one an optional
    `*`, a string literal, and an optional column — so the arrangement rules
    Kusto's binder enforces by hand are true by construction here. The one it
    still has to check is a *leading* column, which the grammar permits and the
    binder rejects (a column must follow a literal).
    """
    kind, flags = "simple", None
    pattern = None
    expression = None
    for k in kids:
        cls = _cls(k)
        if cls == "ParseOperatorKindClause":
            text = k.getText()
            kind = text.split("=", 1)[1].split("flags")[0].strip().lower()
            for f in _rule_children(k):
                if _cls(f) == "ParseOperatorFlagsClause":
                    flags = f.getText().split("=", 1)[1].strip()
        elif cls == "ParseOperatorPattern":
            pattern = k
        elif expression is None:
            expression = k

    if expression is None or pattern is None:
        raise _unsupported(node, "parse")

    parts = _rule_children(pattern)
    for part in parts:
        if _cls(part) != "ParseOperatorPatternSegment":
            # `(LeadingColumn)?` — a column before any literal. Kusto rejects
            # it too ("name does not follow a string literal"), because there
            # is nothing to anchor the capture against.
            raise _unsupported(part, "parse", )
    segments = [_lower_parse_segment(p) for p in parts]
    if not segments:
        raise _unsupported(node, "parse", )

    # `(TrailingStar='*')?` is a token, not a rule: it is whatever is left of
    # the pattern once every segment's text is accounted for.
    consumed = "".join(p.getText() for p in parts)
    trailing_star = pattern.getText()[len(consumed):].strip() == "*"
    return ir.Parse(
        _lower_expr(expression), tuple(segments), kind, flags, drop_unmatched,
        trailing_star,
    )


def _lower_parse_segment(node: Any) -> ir.ParseSegment:
    literal = None
    name = col_type = None
    for k in _rule_children(node):
        cls = _cls(k)
        if cls == "StringLiteralExpression":
            literal = _string_literal(k)
        elif cls == "ParseOperatorNameAndOptionalType":
            names = _find_names(k)
            if not names:
                raise _unsupported(k, "parse")
            name = names[0]
            for t in _rule_children(k):
                if _cls(t) == "ScalarType":
                    col_type = t.getText().strip().lower()
    if literal is None:
        raise _unsupported(node, "parse")
    # The `*` is a token, not a rule, so it is read off the segment's text.
    skip = node.getText().lstrip().startswith("*")
    return ir.ParseSegment(literal, skip, name, col_type)


#: `kind=`/`bagexpansion=` values, mapped to "expand a bag to [key, value]".
_BAG_EXPANSION = {"bag": False, "array": True}


def _lower_mv_expand(node: Any, kids: list[Any]) -> ir.Operator | list[ir.Operator]:
    """``mv-expand [kind=] col [to typeof(T)][, …] [limit N]``.

    The grammar puts each column in its own ``MvexpandOperatorExpression``,
    with the ``to typeof`` clause as a sibling of the named expression inside
    it, and hangs ``limit`` off the operator rather than off a column.
    """
    item_index: str | None = None
    limit: int | None = None
    array_expansion = False
    targets: list[ir.MvExpandTarget] = []
    #: `name = expr` targets, lifted into an `extend` that runs first.
    computed: list[ir.NamedExpr] = []

    for k in kids:
        cls, text = _cls(k), k.getText()
        if cls == "MvapplyOperatorLimitClause":
            limit = int(text[len("limit"):])
            continue
        if "Parameter" in cls:
            name, value = _parameter(k)
            key = name.lower()
            if key == "with_itemindex":
                item_index = value
            elif key in ("kind", "bagexpansion") and value.lower() in _BAG_EXPANSION:
                array_expansion = _BAG_EXPANSION[value.lower()]
            else:
                raise _unsupported(k, f"mv-expand parameter:{text}")
            continue
        target, prelude = _lower_mv_expand_target(k)
        targets.append(target)
        if prelude is not None:
            computed.append(prelude)

    if not targets:
        raise _unsupported(node, "mv-expand")
    expanded = ir.MvExpand(tuple(targets), item_index, limit, array_expansion)
    if not computed:
        return expanded
    # `mv-expand name = expr` is `extend name = expr | mv-expand name`. Measured
    # on the emulator, the two agree on rows *and* on column order, including
    # when the alias shadows the column the expression reads — which `extend`
    # already handles by reading the input value (R21).
    return [ir.Extend(tuple(computed)), expanded]


def _lower_mv_expand_target(
    node: Any,
) -> tuple[ir.MvExpandTarget, ir.NamedExpr | None]:
    """One ``[name =] col_or_expr [to typeof(T)]`` of the list.

    The `to` clause is a **sibling** of the named expression, not part of it,
    so the named expression has to be picked out rather than lowering the whole
    node — which otherwise falls through as an unsupported expression.

    Returns the target, and the `extend` expression it needs first when the
    thing being expanded is **computed** rather than a column. The operator
    rewrites a column in place, so a computed expression has to become one, and
    the caller runs that `extend` ahead of the expansion.
    """
    to_type = None
    named = node
    for k in _rule_children(node):
        if _cls(k) == "MvapplyOperatorExpressionToClause":
            # `to typeof(long)`, with the parentheses and keywords stripped.
            to_type = k.getText().lower().partition("typeof(")[2].rstrip(")").strip()
        elif _cls(k) == "NamedExpression":
            named = k

    target = _lower_named(named)
    if isinstance(target.expr, ir.ColumnRef):
        return ir.MvExpandTarget(target.expr.name, target.name, to_type), None
    if target.name is None:
        # Kusto names an unnamed computed expansion by a rule this does not
        # reproduce: measured, it takes over the column it reads when it reads
        # exactly one (`mv-expand parse_json(a)` returns a column `a`), and is
        # `Column1` when it reads two or none. Naming it is one word, and
        # guessing which column it would consume is how a wrong column gets
        # silently replaced.
        raise KqlUnsupportedError(
            "mv-expand of an unnamed computed expression",
            span=_span(node),
            hint="give it a name — `mv-expand item = ...` — since Kusto's own "
            "name for it depends on how many columns the expression reads",
        )
    return (
        ir.MvExpandTarget(target.name, None, to_type),
        ir.NamedExpr(target.expr, target.name),
    )


# ---------------------------------------------------------------------------
# Default database qualification
# ---------------------------------------------------------------------------


def qualify(
    query: ir.Query,
    database: str | None,
    clusters: Resolved | None = None,
) -> ir.Query:
    """Give every unqualified table reference *database* as its database.

    This is how ``kql(con, q, database="sales")`` targets a database: the name
    is baked into the SQL as ``"sales"."T"`` at translate time, rather than the
    connection being switched to it and switched back.

    Switching was the obvious design and it cannot be made correct here. A
    relation from :func:`duckdb_kql.kql` is **lazy**, and DuckDB resolves an
    unqualified table name when the relation is *fetched* — so restoring the
    previous database before the caller fetches makes the query read the wrong
    one, silently. Two threads sharing a connection make it worse: measured, one
    query in 144 answered from the wrong database with no error. See
    ``docs/session-state-proposal.md`` §1-§2.

    Qualifying at translate time has none of that: nothing mutates, nothing to
    restore, and the answer cannot drift between building and fetching.

    Two kinds of name are deliberately left alone:

    * one that already names a database — ``database("other").T`` wins, as it
      does in Kusto;
    * one bound by a tabular ``let``, which is a CTE in the generated SQL and
      not a table at all. Qualifying it would produce SQL referring to a table
      that does not exist.
    """
    if database is None and clusters is None and not _mentions_cluster(query):
        return query
    return _qualify_query(query, database, frozenset(), clusters)


def _mentions_cluster(query: ir.Query) -> bool:
    """Whether anything in *query* names a cluster.

    Without this, a query containing `cluster(...)` would skip resolution
    entirely when no `database=` was given and no map was passed — and reach the
    emitter with an unrenderable reference. Refusing has to happen here, where
    the reason can be stated.
    """
    source = query.source
    if isinstance(source, ir.TableRef) and source.cluster is not None:
        return True
    if isinstance(source, ir.GraphSource):
        from .lower_graph import queries

        if any(_mentions_cluster(q) for q in queries(source)):
            return True
    for op in query.operators:
        if isinstance(op, (ir.Join, ir.Lookup)) and _mentions_cluster(op.right):
            return True
        if isinstance(op, ir.Union) and any(_mentions_cluster(b) for b in op.branches):
            return True
    return any(
        isinstance(bound, ir.Query) and _mentions_cluster(bound)
        for _, bound in query.lets
    )


def _qualify_query(
    query: ir.Query,
    database: str | None,
    bound: frozenset[str],
    clusters: Resolved | None,
) -> ir.Query:
    # A `let` may refer to an earlier one, so names accumulate in order.
    lets: list[tuple[str, ir.Query | ir.Expr]] = []
    seen = set(bound)
    for name, value in query.lets:
        if isinstance(value, ir.Query):
            lets.append(
                (name, _qualify_query(value, database, frozenset(seen), clusters))
            )
        else:
            lets.append((name, value))
        seen.add(name)
    scope = frozenset(seen)

    source = query.source
    if isinstance(source, ir.TableRef):
        source = _qualify_table(source, database, scope, clusters)
    elif (
        isinstance(source, ir.WildcardTableRef)
        and source.database is None
        and database is not None
    ):
        source = dataclasses.replace(source, database=database)
    elif isinstance(source, ir.GraphSource):
        from .lower_graph import map_queries

        source = map_queries(
            source, lambda q: _qualify_query(q, database, scope, clusters)
        )

    operators = [
        _qualify_operator(op, database, scope, clusters) for op in query.operators
    ]

    return dataclasses.replace(
        query, source=source, operators=operators, lets=lets, parameters=list(query.parameters)
    )


def _qualify_table(
    source: ir.TableRef,
    database: str | None,
    scope: frozenset[str],
    clusters: Resolved | None,
) -> ir.TableRef:
    """Resolve a cluster reference, or apply the default database."""
    if source.cluster is not None:
        from .clusters import resolve

        target = resolve(source.cluster, source.database or "", clusters)
        return dataclasses.replace(source, database=target, cluster=None)
    if source.database is None and database is not None and source.name not in scope:
        return dataclasses.replace(source, database=database)
    return source


def _qualify_operator(
    op: ir.Operator,
    database: str | None,
    scope: frozenset[str],
    clusters: Resolved | None,
) -> ir.Operator:
    if isinstance(op, (ir.Join, ir.Lookup)):
        return dataclasses.replace(
            op, right=_qualify_query(op.right, database, scope, clusters)
        )
    if isinstance(op, ir.Union):
        return dataclasses.replace(
            op,
            branches=tuple(
                _qualify_query(b, database, scope, clusters) for b in op.branches
            ),
        )
    if isinstance(op, ir.Where):
        return dataclasses.replace(
            op, predicate=_qualify_expr(op.predicate, database, scope, clusters)
        )
    if isinstance(op, (ir.Project, ir.Extend, ir.Distinct)):
        return dataclasses.replace(
            op,
            expressions=tuple(
                dataclasses.replace(e, expr=_qualify_expr(e.expr, database, scope, clusters))
                for e in op.expressions
            ),
        )
    if isinstance(op, ir.Summarize):
        return dataclasses.replace(
            op,
            aggregates=tuple(
                dataclasses.replace(a, expr=_qualify_expr(a.expr, database, scope, clusters))
                for a in op.aggregates
            ),
            by=tuple(
                dataclasses.replace(b, expr=_qualify_expr(b.expr, database, scope, clusters))
                for b in op.by
            ),
        )
    return op


def _qualify_expr(
    expr: ir.Expr,
    database: str | None,
    scope: frozenset[str],
    clusters: Resolved | None,
) -> ir.Expr:
    """Only subqueries carry table references; everything else is passed through."""
    if isinstance(expr, ir.ToScalar):
        return dataclasses.replace(
            expr, query=_qualify_query(expr.query, database, scope, clusters)
        )
    if isinstance(expr, ir.LetRef):
        # Every inlined scalar `let` arrives as one, `toscalar` bodies included.
        return dataclasses.replace(
            expr, value=_qualify_expr(expr.value, database, scope, clusters)
        )
    if isinstance(expr, (ir.InList, ir.HasList)):
        if expr.subquery is not None:
            return dataclasses.replace(
                expr, subquery=_qualify_query(expr.subquery, database, scope, clusters)
            )
        return expr
    if isinstance(expr, ir.BinaryOp):
        return dataclasses.replace(
            expr,
            left=_qualify_expr(expr.left, database, scope, clusters),
            right=_qualify_expr(expr.right, database, scope, clusters),
        )
    if isinstance(expr, ir.UnaryOp):
        return dataclasses.replace(
            expr, operand=_qualify_expr(expr.operand, database, scope, clusters)
        )
    if isinstance(expr, ir.FunctionCall):
        return dataclasses.replace(
            expr, args=tuple(_qualify_expr(a, database, scope, clusters) for a in expr.args)
        )
    if isinstance(expr, ir.Between):
        return dataclasses.replace(
            expr,
            value=_qualify_expr(expr.value, database, scope, clusters),
            low=_qualify_expr(expr.low, database, scope, clusters),
            high=_qualify_expr(expr.high, database, scope, clusters),
        )
    return expr
