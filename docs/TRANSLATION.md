# TRANSLATION.md — Normative KQL → DuckDB SQL Mapping Guide

> **Status: normative.** This is the specification the translator must follow —
> the analogue of Bun's `PORTING.md`, written *before* the implementation (see
> [`lessons-from-bun-rewrite.md`](./lessons-from-bun-rewrite.md) L2).
>
> Every rule here is binding. A deviation requires a comment citing *why*, and a
> test. If you find yourself writing a paragraph to justify a workaround, the
> mapping is wrong — fix the mapping.
>
> **Verification status.** The semantic rules in §4 are drawn from Microsoft's
> public KQL documentation, which is our normative specification. Each one names
> the trap test that pins it against the Kusto Emulator. **A rule is not "known"
> until its test exists and passes.** Until then it is a documented expectation,
> not a verified fact.
>
> Those citations used to be invented IDs — `trap-r7-identifiers` and the like —
> that appeared nowhere in the test tree. That is not bookkeeping pedantry: it is
> how R7's collision clause went years unimplemented, because there was no
> artifact anyone could open and find missing. They are now real paths, and
> `tests/test_docs.py` fails if one stops resolving.

## 0. Governing principles

1. **Docs are the spec; the emulator verifies.** Microsoft's public docs (CC-BY)
   define correct behavior. The Kusto Emulator confirms it. Never infer semantics
   from another translator's source.
2. **SQL first, UDF last.** Prefer a native DuckDB expression, then a SQL
   template, then — only if neither is correct or practical — a Python UDF (§7).
3. **Fix the rule, not the query.** Never special-case one query to make a test
   pass. Fix the mapping entry or the invariant so the whole class is repaired.
4. **Never weaken, skip, or delete a test.** If the oracle disagrees with us, we
   are wrong. Changing an expectation requires a written argument that the
   *oracle* was wrong.
5. **Fail loudly, never silently wrong.** An unsupported construct must raise
   `KqlUnsupportedError` with the construct name and source span. A wrong answer
   is far worse than a clear refusal.
6. **Every mapping carries a test.** No entry lands in the registry without at
   least one corpus case and, for anything in §4, a trap test.

## 1. Pipeline architecture

KQL is a linear pipeline of tabular operators. Render it as a **chain of CTEs**,
one per operator, in source order. DuckDB optimizes straight through them, and
the 1:1 correspondence makes generated SQL debuggable.

```
Logs | where Level == "Error" | project Component | take 10
```
```sql
WITH _s0 AS (SELECT * FROM "Logs"),
     _s1 AS (SELECT * FROM _s0 WHERE "Level" = 'Error'),
     _s2 AS (SELECT "Component" FROM _s1),
     _s3 AS (SELECT * FROM _s2 LIMIT 10)
SELECT * FROM _s3
```

**Conventions**
- CTE names: `_s0`, `_s1`, … in pipeline order. Never reuse or reorder.
- One operator → exactly one CTE. Do **not** fuse operators, even when trivially
  fusable; readability and 1:1 traceability beat cosmetic SQL brevity. DuckDB's
  optimizer collapses them anyway.
- The translator tracks an ordered **output column list** per stage; operators
  that reshape columns (`project`, `project-away`, `extend`, `summarize`) update
  it. Column order is user-visible and must be preserved.
- `let` bindings become CTEs (tabular) or inlined scalars (scalar), emitted before
  `_s0`.
- All identifiers are emitted **double-quoted** (§4 R7). All string literals are
  emitted single-quoted with `''` escaping.

## 2. Type mapping

| KQL type | DuckDB type | Notes |
|---|---|---|
| `bool` | `BOOLEAN` | |
| `int` | `INTEGER` | 32-bit; arithmetic on two of them is a `long` (R13) |
| `long` | `BIGINT` | 64-bit; KQL's default integer type |
| `real` | `DOUBLE` | |
| `decimal` | `DECIMAL(38,9)` | the scale is rendered, so `1` reads as `1.000000000` — which is why `todecimal` and `parse … : decimal` are refused rather than mapped |
| `string` | `VARCHAR` | UTF-8; `strlen` counts **characters** (§4 R11) |
| `datetime` | `TIMESTAMP` | **always UTC** (§4 R8); **100 ns ticks are lost** — see below |
| `timespan` | `INTERVAL` | see §3 literals |
| `guid` | `UUID` | |
| `dynamic` | `JSON` | §4 R9; lists/structs only where provably equivalent |

**Integer default:** a bare integer literal in KQL is `long` → emit `BIGINT`.
Do not let DuckDB infer `INTEGER` and silently overflow at 2^31.

**Datetime resolution: KQL keeps 100 ns *ticks*, DuckDB stores microseconds.**
The seventh fractional digit is therefore **discarded, not rounded**, and this
is the one lossy mapping in the table:

```
datetime(2024-01-01T12:34:56.1234567Z)   ->  ...1234560Z, the 7 is gone
```

Everything downstream inherits it — `tostring` prints a trailing `0` because
there is nothing else to print (R20), and `datetime_part("nanosecond", …)` is
**refused** rather than answering a rounded value, since a caller asking for
nanoseconds is asking for exactly the digit that is missing. A **timespan** is
held to the same standard without the exception: `1tick`,
`time(00:00:00.0000005)`, `totimespan(123)` and `totimespan('…0000005')` are
refused — at translation for a literal, by a run-time `error()` otherwise —
where DuckDB's `INTERVAL` would have dropped the tick without a word. Ordinary log
timestamps are microsecond-resolution or coarser and are unaffected; a value
carrying real tick precision is not round-trippable here at all.

## 3. Literal mapping

| KQL | DuckDB |
|---|---|
| `"text"` / `'text'` | `'text'` (escape `'` → `''`) |
| `true` / `false` | `TRUE` / `FALSE` |
| `123` | `123::BIGINT` |
| `int(5)` | `CAST(5 AS INTEGER)` |
| `0xFF`, `int(0xFFFFFFFF)` | hex is **unsigned and wraps** to the type: `255`, `-1` |
| `1.5` | `1.5::DOUBLE` |
| `datetime(2024-01-01)` | `TIMESTAMP '2024-01-01'` |
| `datetime(null)` | `CAST(NULL AS TIMESTAMP)` |
| `1d`, `90m`, `100ms`, `1s`, `1h`, `1tick` | `INTERVAL '1 day'`, `INTERVAL '90 minutes'`, `INTERVAL '100 milliseconds'`, … ; `1tick` = 100 ns |
| `dynamic({...})` / `dynamic([...])` | `'…'::JSON` |
| `dynamic(null)` | `CAST(NULL AS JSON)` |
| `guid(...)` | `UUID '…'` |

Typed nulls (`int(null)`, `long(null)`, …) map to `CAST(NULL AS <type>)` — never a
bare `NULL`, which would lose type information in a `UNION`, and which `gettype`
reported as `string` for every one of them.

An integer literal Kusto cannot parse is refused, as Kusto refuses it (SYN0002,
measured): out of range for its type (`int(2147483648)`), a sign before hex
(`int(-0x10)`), a fraction (`int(1.0)`), and `1_0` or non-ASCII digits, which
Python's `int()` would otherwise have read. A leading zero is decimal:
`int(010)` is 10.

## 4. Semantic invariants — the golden rules

**This section is the heart of the guide.** Each rule is a place where KQL and SQL
look identical and behave differently — the *"syntactically identical, semantically
different"* failure mode that produced most of Bun's regressions. Every rule names
the trap test whose expectations come from the emulator, by path, so the claim can
be opened and read.

---

### R1 — Conversions return **null**, never an error → `TRY_CAST`
*Traps: `tests/test_countof_tobool.py`, `tests/test_substring_floor_todatetime.py`, `tests/test_parse.py`, `tests/test_type_conversions.py`*

KQL's `toint()`, `tolong()`, `todouble()`, `todatetime()`, `toguid()`,
`totimespan()` return **null** on unparseable input. DuckDB's `CAST` **throws**.

> **Always emit `TRY_CAST`, never `CAST`,** for any KQL conversion function.

`CAST` is permitted only where the translator itself constructs a provably-valid
value (e.g. typed null literals, §3).

`TRY_CAST` is necessary and not sufficient: **what** converts, and to what, is
KQL's, and differs from DuckDB's by input type. Measured, and each was a quiet
wrong answer when the numeric functions were plain casts:

| input | `tolong` | `toint` | DuckDB's cast |
|---|---|---|---|
| timespan `1d` | `864000000000` (ticks) | ticks wrapped to 32 bits: `711573504` | null |
| datetime `2020-01-01` | `637134336000000000` (ticks since 0001-01-01) | wrapped | null |
| string `"5.7"`, `"1e3"`, `"5."` | null — KQL's integer syntax is sign, digits or `0x` hex | null | `5`, `1000`, `5` |
| long `9999999999` | itself | **wraps**: `1410065407` | null |
| real `1e10` (rows) | `10000000000` | **saturates**: `2147483647` | null |
| dynamic | as what it holds — `dynamic("5.7")` is null by the string rule | | |

`todouble`/`toreal` give a timespan's and a datetime's ticks too. The dispatch
is run-time `typeof`, for R20's reason: a column carries no type here. One
case is refused rather than answered: a real **literal** outside the range,
because Kusto's constant folder answers `toint(1e10)` with -2147483648 while
its row engine saturates.

`totimespan` is the mirror image, measured 2026-10-25: a number or bool is a
**tick count** (`totimespan(1230)` is `00:00:00.0001230`, a real truncates), a
datetime its ticks since 0001-01-01, a timespan itself, a string — surrounding
whitespace and all — a parsed timespan, and a dynamic as what it holds
(`dynamic(50)` is five microseconds; it was null). It short-circuited only an
argument the IR *knew* was a timespan, so a timespan **column** reached the
string parser and failed to bind. A tick count, string or literal that is not a
whole number of microseconds is an **error**, not a rounded answer (§2).
*Trap: `tests/test_totimespan.py`.*

---

### R2 — String comparison case-sensitivity
*Traps: `tests/test_keyword_names.py`, `tests/test_case_collisions.py`*

| KQL | Case | DuckDB |
|---|---|---|
| `==` | **sensitive** | `=` |
| `!=` | **sensitive** | `<>`, wrapped so a null operand is **true** (R4) |
| `=~` | **insensitive** | `lower(a) = lower(b)` |
| `!~` | **insensitive** | `lower(a) <> lower(b)` |

> `==` on strings is **case-sensitive**; `=~` is the insensitive form. Do not
> assume SQL collation defaults.

---

### R3 — `has` is **term-based**; `contains` is **substring**; both default **case-insensitive**
*Traps: `tests/test_has_list.py`, `tests/test_hasprefix_hassuffix.py`*

The highest-risk family in the language.

| KQL | Meaning | Case (default) |
|---|---|---|
| `contains` | **substring** | insensitive |
| `contains_cs` | substring | sensitive |
| `has` | **whole term** (tokenized) | insensitive |
| `has_cs` | whole term | sensitive |
| `startswith` / `endswith` | prefix / suffix | insensitive |
| `startswith_cs` / `endswith_cs` | prefix / suffix | sensitive |
| `hasprefix` / `hassuffix` | **term** prefix / suffix | insensitive |
| `hasprefix_cs` / `hassuffix_cs` | term prefix / suffix | sensitive |
| `has_any (a, b, …)` | whole term, **any** item matches | insensitive |
| `has_all (a, b, …)` | whole term, **every** item matches | insensitive |

- `contains` → `ILIKE '%' || … || '%'` (escape `%`/`_` in the pattern).
- `has` → **not** a substring match. `Text has "err"` is **false** for
  `"error"`, because `has` matches whole terms delimited by non-alphanumeric
  characters. Emit a tokenization-aware form (regex on term boundaries), never a
  bare `LIKE '%x%'`.

**What a term is, exactly.** A run of Unicode letters and digits; *every* other
character delimits one — **underscore included**. This is not regex `\b`, which
counts `_` as a word character:

> `"a_b" has "a"` is **true** in Kusto. Emitting `\ba\b` makes it **false**.

Measured on the emulator across ~30 punctuation characters (all delimit) against
`a1`, `aa` and `éa` (none do — accented letters are term characters). The
mapping is therefore `(?:^|[^\pL\pN])needle(?:$|[^\pL\pN])`, spelled with the
brace-free `\pL` form because these patterns double as `str.format` templates.

**`hasprefix` and `hassuffix` are the same pattern with one boundary dropped**,
which is the whole difference between the three operators and is why they share
one function. `hasprefix` keeps the **leading** boundary only — some term
*starts with* the needle — and `hassuffix` the trailing one. Measured:

| query | Kusto | why |
|---|---|---|
| `'x-error' hasprefix 'err'` | true | `-` ends the previous term |
| `'x-error' hassuffix 'err'` | **false** | `or` follows, so no term ends there |
| `'err or' hasprefix 'r o'` | false | the `r` inside `err` has no boundary before |
| `'x ab y' hasprefix ' a'` | **true** | needle starts with a delimiter, so no boundary applies |

That last row is the same edge rule `has` has: a boundary is required at an edge
only when the **needle's own** character at that edge is a term character. Which
means the rule composes — the two flags select which edges to consider, and the
needle still decides whether each one applies.

**`has_any` / `has_all` are the list forms of `has`, not of `in`.** The grammar
groups them with `in` — they share `listEqualityExpression` — but they are term
matches, not equality tests: `"errors" has_any ("error")` is **false**, exactly
as `has` is. `has_any` is an OR of term matches, `has_all` an AND, over one
shared term definition. The right-hand side may be a value list, a `dynamic`
array, or a tabular subquery; all three were confirmed accepted.

There is **no** `!has_any`, `!has_all` or `has_any_cs` — Kusto rejects all
three, so they are refused here too.

**Two degenerate needle sets, both measured, neither guessable:**

| form | Kusto |
|---|---|
| `has_any (dynamic([null]))`, `has_any (dynamic(['a', null]))` | **every row** — a null needle matches anything, exactly as `has ""` does |
| `has_all (dynamic(['a', null]))` | the rows matching `'a'` — the null drops out of the conjunction |
| `has_all (dynamic([]))`, `has_all (T)` for an empty `T` | **every row** — the empty conjunction is true |
| `has_any (dynamic([]))` | no rows |

Both were wrong here until the term pattern was folded: `list_filter` drops a
null predicate rather than keeping the row, and `bool_and` over zero rows is
NULL, which the R4 coalesce turned into false.

**The term pattern must be a constant wherever the needle is.** A literal needle
lets the boundary be decided at translation time (`is_term_char`, checked
exhaustively against RE2's `[\pL\pN]`), so RE2 compiles the pattern once; built
from `CASE` expressions instead it is rebuilt and recompiled **per row**, and
inside a `list_filter` lambda per *(row, needle)*. Measured on a 5,000-row
table: `has_all` over four literal needles went from **28 seconds** to 29ms.
A literal `dynamic([...])` array is therefore unrolled into one constant test
per needle rather than filtered at run time.

For a **tabular** right-hand side the needles are real runtime data and cannot
be folded, so that form uses `EXISTS` (which short-circuits and decorrelates
into a semi-join) behind a `contains` prefilter — sound because a term match
implies a case-insensitive substring match. Measured: 3415ms → 45ms.

**`not()` is a function, not the `!` prefix.** It is also the one member of this
neighbourhood that does *not* get R4's totality treatment: `not(bool(null))` is
**null**, not true, so SQL's `NOT` maps across directly. `not(1)` is `false`, so
the argument is cast rather than required to be boolean.
- Every operator above has a negated form (`!has`, `!contains`, …), and each is
  **true** on a null operand rather than null (R4) — a bare `NOT (…)` silently
  drops those rows.

> Getting `has` wrong yields plausible-but-wrong results on real log queries. It
> must be implemented as a family, with the whole matrix tested at once.

---

### R4 — Null semantics
*Trap: `tests/test_null_semantics.py`*

- **Aggregates ignore nulls:** `count(Expr)` counts **non-null** values
  (→ `count(expr)`), while bare `count()` counts **all rows** (→ `count(*)`).
  `sum`/`avg`/`min`/`max` ignore nulls, matching SQL.
- **The equality, membership and matching families are TOTAL**, where SQL's are
  three-valued. Measured on the emulator (`tests/test_null_semantics.py`):

  | family | non-null | one operand null | both null |
  |---|---|---|---|
  | `==` `=~` `in` `contains` `has` `startswith` `endswith` `matches regex` | as expected | **false** | null |
  | `!=` `!~` `!in` `!contains` `!has` `!startswith` `!endswith` | as expected | **true** | null |
  | `<` `<=` `>` `>=` | as expected | null | null |

  A naive `NOT (…)` therefore **drops** every null row from
  `| where s !contains "x"` — a smaller, plausible answer with nothing to
  indicate it. The emitter wraps these in `coalesce(…, TRUE/FALSE)`. The both-null
  row of the table is why it cannot do so unconditionally: `a == b` with both
  sides null is null, so a blanket coalesce trades one wrong answer for another.
  When either operand is a literal that case is unreachable and the cheap form
  is exact; otherwise the comparison is guarded.
- **Ordering comparisons are not total** and must stay three-valued — the fix
  above must not be extended to them.
- **Known divergence:** KQL has no null `string` — an absent string *is* the
  empty string, so `isnull(s)` is always false and `s == ""` is true for it. A
  DuckDB `VARCHAR` really can be NULL, so `s == ""` against a null column is
  true in Kusto and false here. Not reconciled: doing so means coalescing every
  string operand to `''`, which changes `isnull`/`isempty` as well.
- `isnull()`, `isnotnull()`, `isempty()` (null **or** empty string),
  `isnotempty()`, `coalesce()` — note `isempty` ≠ `isnull`.
- Arithmetic propagates null.

---

### R5 — `join` defaults to `innerunique`, **not** SQL inner join ⚠️
*Trap: `tests/test_join.py`*

This is the single most dangerous default in KQL.

> A bare `| join (T) on Key` is **`innerunique`**: it **de-duplicates the left
> side's join keys** before joining. Emitting `INNER JOIN` is **wrong** and
> silently returns extra rows.

| KQL `kind=` | DuckDB |
|---|---|
| *(omitted)* / `innerunique` | de-duplicate left key set first, then inner join |
| `inner` | `INNER JOIN` |
| `leftouter` | `LEFT JOIN` |
| `rightouter` | `RIGHT JOIN` |
| `fullouter` | `FULL JOIN` |
| `leftsemi` | `SEMI JOIN` / `WHERE EXISTS` |
| `rightsemi` | mirror of `leftsemi` |
| `leftanti` (`anti`) | `ANTI JOIN` / `WHERE NOT EXISTS` |
| `rightanti` | mirror of `leftanti` |

Implement **all kinds in one wave**, never incrementally.

---

### R6 — `sort` defaults to **descending**
*Traps: `tests/test_column_order_and_null_sort.py`, `tests/test_top.py`*

> `sort by X` and `order by X` default to **`desc`** — the opposite of SQL's
> `ASC` default. Always emit an explicit `ASC`/`DESC`.

Null ordering (`nulls first`/`last`) must be pinned by the oracle and emitted
explicitly rather than relying on DuckDB's default.

---

### R7 — Identifiers are **case-sensitive**
*Trap: `tests/test_case_collisions.py`*

KQL identifiers are case-sensitive; DuckDB's are case-insensitive by default.
`Foo` and `foo` are distinct KQL columns.

> **Always emit double-quoted identifiers.** Never emit a bare identifier, even
> when it looks safe. Detect collisions that survive DuckDB's folding and raise
> `KqlSchemaError` rather than resolving them arbitrarily.

**Quoting is not enough**, which is the half that is easy to skip. Measured
against DuckDB itself, not assumed:

* a quoted `"FOO"` **falls back** to a `foo` column when no exact match exists
  — `SELECT "FOO" FROM (SELECT 1 AS "foo")` returns 1, with no error;
* a SELECT list producing both spellings **renames the second** to `Foo_1`.

Together those turn a legal KQL query into wrong numbers under a plausible
schema:

| query | Kusto | quoted-only rendering |
|---|---|---|
| `datatable(foo:long)[1,2,3] \| extend Foo = foo+100 \| project foo, Foo` | `1, 101` | `foo=1, Foo_1=1` |
| `datatable(Foo:long, foo:long)[1,2] \| project Foo, foo` | `1, 2` | `1, 1` |
| `datatable(Foo:long, foo:long)[1,2] \| project foo` | `2` | `1` |
| `datatable(a:string, A:string)['x','y'] \| summarize count() by a, A` | `x, y` | `x, x` |

So the collision check is not defensive polish; it is the rule. It runs
wherever a column list is *computed* — `_source_columns` and
`_operator_columns` in `schema.py` — so the error names the stage that
introduced the pair. **These queries are legal KQL and we refuse them**,
deliberately: no rendering can keep two names that are one name to the engine
underneath, and a caller who never meant to collide is far commoner than one
who did. `project-rename` is the way out.

Not checked when no schema is available, because then there is no column list
to check — one more reason `duckdb_kql.kql()` is the better entry point.

**Tables and tabular `let`s: the translator resolves them, never DuckDB.**
*Trap: `tests/test_let_case_capture.py`.* Columns cannot be kept apart, but CTE
names can, because the translator chooses them. A binding used to become a CTE
under its own name, and then DuckDB's folding decided what a table reference
meant — `let fpt = <100>; FpT | …` answered 100 where Kusto reads the table
(7). Now each tabular `let` is a CTE under a reserved name, a bare table
reference reaches it only by **exact** KQL name and only in scope (a binding
sees the ones declared before it, not itself), and the generated names — the
bindings' and the stages' `_s0`, `_s1`… — step around every name the statement
reads as a table. `let a` and `let A` are two bindings, as in Kusto.

**Lambda parameters: named against what the body embeds.**
*Trap: `tests/test_lambda_capture.py`.* Inside a DuckDB `lambda t: …` an
unqualified `t` — or `"t"`, or `"T"` — is the parameter, whatever column of that
name is in scope. A body that embeds a rendered user expression therefore
captures the user's column `t`: `t has_any (p)` matched every row, and
`gettype(_k)` and `mv-expand k` answered wrong values with no error. Every such
lambda takes its parameter name from `translate.lambdas.parameter`, which
lengthens it until nothing the body embeds resolves to it. A *qualified*
reference resolves the other way — `t.v` prefers a column `t` — so a lambda
reads a struct field as `t['v']`.

---

### R8 — datetime is UTC; binning has an origin
*Traps: `tests/test_datetime_traps.py`, `tests/test_int_and_bin.py`, `tests/test_bin_origin.py`*

- `datetime` is **always UTC**; never emit `TIMESTAMPTZ` or apply a local zone.
- `now()` and `ago(ts)` must be **evaluated once per query**, not per row, so
  repeated references agree. `ago(x)` → `(now() - <x>)` with a single evaluation.
- `bin(value, roundTo)` is a **floor to a multiple of `roundTo` from
  0001-01-01** for a datetime — Kusto's tick origin, not the Unix epoch, so a
  `7d` bin starts on a Monday. `time_bucket` with that origin passed is exact;
  its default origin and `date_trunc` are not. A zero or negative span is null.
  Pin every unit against the oracle before use.
- `bin()` also applies to **numeric** values (`bin(x, 10)` → floor to multiple of
  10), and **keeps the operand's type**, measured: two integers bin to an exact
  `long` (`bin(7, 5)` is 5, `bin(-7, 5)` is -10, `bin(9007199254740993, 1)` is
  itself), one real makes it `floor(v / r) * r` in doubles (`bin(0.3, 0.1)` is
  0.2). A zero size is null for integers and NaN for reals; an `int` or `bool`
  bins as a `long`. `floor(v / r) * r` for everything answered `5.0` and lost
  every integer above 2^53. The types are known only at run time, so each
  branch of the emitted CASE is written to keep its operand's type rather than
  chosen by it. **Residue:** Kusto's integer path adjusts the dividend when the
  signs differ and wraps where that overflows, near ±2^63 —
  `bin(-9223372036854775806, 4)` is 9223372036854775804 there — and that is an
  overflow error here; a `decimal` bins as a `real`; and `bin(1d, 2)`, a
  timespan by a number, is refused.

---

### R9 — `dynamic`: missing property is **null**, never an error
*Traps: `tests/test_dynamic.py`, `tests/test_dynamic_group_keys.py`*

- Accessing a missing property or out-of-range index returns **null**, never an
  error. Map to `json_extract`, which must not be allowed to raise.
- Distinguish `json_extract` (JSON value) from `json_extract_string` (text) —
  choosing wrong yields spuriously quoted strings.
- `parse_json`/`todynamic` on invalid input → null (R1), not an error.
- `mv-expand` expansion of an empty or null array: row-preserving behavior must be
  pinned by the oracle (it differs from a naive `UNNEST`, which drops rows).
- What comes *out* of `mv-expand` is a dynamic scalar, and the next operator is
  usually a string one — see R17, which is where that goes wrong.
- **A dynamic is never a grouping key.** `distinct d`, `summarize … by d` and
  `distinct *` over a dynamic column are SEM0001 in Kusto, even over no rows —
  as are a path (`d.x`), an `mv-expand` element and a `split` result. Refused
  at translation where the IR shows the dynamic, and by a `typeof` guard on
  the key otherwise; DuckDB would group by the JSON text.

---

### R10 — Nondeterministic operators must be asserted as sets
*Traps: `tests/test_behavior.py`, `tests/test_drift_check.py` (`NONDETERMINISTIC_BY_DATA`), `tests/test_new_guid.py`*

`take`/`limit`, `sample`, and `top … by` tie-breaking are **not deterministic** in
KQL. The translation is still `LIMIT`, but tests must compare **unordered**, and
we must never claim a specific row order absent a terminal `sort`.

**A volatile function is evaluated where Kusto evaluates it.** `new_guid()` is
DuckDB's `uuid()`, a fresh value per call, and measured 2026-11-08: two calls in
one row differ, a scalar `let` holding it read twice is two values (R22), and a
column holding one is stable downstream. Caching is where the engines part. A
tabular `let` is evaluated at every read and `materialize()` once — over three
rows `T | union T` is six GUIDs, or three materialized — where DuckDB computes a
CTE read twice only once; so a `let` whose body is volatile, or reads one that
is, is `NOT MATERIALIZED`, and `MATERIALIZED` when written so. Every other body
keeps its SQL. `sharing.VOLATILE` is the list, and nothing on it is ever bound
to a shared column.

---

### R11 — Strings are character-oriented; approximations are approximate
*Traps: `tests/test_substring_floor_todatetime.py`, `tests/test_countof_tobool.py`, `tests/test_summarize.py`*

- `strlen` counts **characters**, not bytes → `length()` (not `octet_length`).
  `substring` uses **0-based** indices and must tolerate negative/out-of-range
  input without erroring (KQL clamps; SQL's `substring` is 1-based). A **null**
  index propagates on both start and length, so `greatest(length, 0)` is the
  wrong clamp — DuckDB's `greatest(NULL, 0)` is 0, which turned a null length
  into `''`. The *source* does not propagate: a null string is `''` (R20).

  Measuring this needs care, because Kusto answers it two ways. Its constant
  folder reads a null index as 0 — `print x = substring('abcdefg', long(null))`
  is `'abcdefg'` — while the row engine propagates. The row engine is what runs
  over data, so it is what the mapping reproduces; a `print`-only measurement
  gets the opposite answer and looks just as authoritative.
- `countof`'s default `normal` kind counts **overlapping** occurrences —
  `countof('aaaa', 'aa')` is 3 — while its `regex` kind does not (2). No DuckDB
  function overlaps and RE2 has no lookahead, so the substring kind counts start
  positions instead.
- `dcount`/`dcountif` are **approximate** (HLL) in KQL, and the honest-looking
  mapping to `approx_count_distinct` is nevertheless the wrong one. Measured
  against the emulator, at corpus cardinalities KQL's estimate returns the
  *exact* value while `approx_count_distinct` is ~13% low (37 against 32) —
  outside any sane tolerance, and enough to reorder `top N by dcount`. So the
  mapping is exact `count(DISTINCT …)`: it matches the oracle and is
  reproducible. The residual risk runs the other way — at cardinalities high
  enough for KQL's own estimate to drift — and is what the drift lane is for.
- `percentile`/`percentiles` use **nearest-rank**, not linear interpolation →
  `quantile_disc`. Measured per state on the fixture, `disc` matched all 52
  groups exactly where `quantile_cont` was off by up to 39%. At large N KQL
  switches to an estimate and the 5% approximate-function tolerance covers the
  remaining ~0.07%.

---

### R12 — Output column naming: `project`, `extend`, `summarize`, `distinct`
*Traps: `tests/test_column_naming.py`, `tests/test_summarize.py`, `tests/test_distinct.py`*

Auto-generated names are user-visible and must match exactly — a later operator
reads the column by them. One rule serves every operator that names a column
(`translate/naming.py`), measured on 693 probes on 2026-10-25.

**An aggregate's name** is its prefix and its argument's name: `count()` →
`count_`, `avg(X)` → `avg_X`, `sum(x + z)` → `sum_`, `make_list(x)` →
`list_x`. Group-by keys come first, in source order, then aggregates. An
explicit `Name =` overrides. Null group keys form their own group. A column
outside an aggregate is refused, as Kusto refuses it — *including* a `by` key,
which plain SQL would accept.

**An expression is named after its column only through an allow-list** — in
`project`, `extend`, a `by` key, a `distinct` target, an aggregate's argument
and a scalar wrapping an aggregate alike. This is a list, not a principle, and
every entry was measured:

| | |
|---|---|
| passes the name through | `tostring` `toint` `tolong` `todouble` `toreal` `tobool` `toboolean` `todatetime` `totimespan` `timespan` `toguid` `todecimal` `tohex` `todynamic` `parse_json` `split` `bin` `bin_at` `floor` `ceiling` `round` `startofday` `abs` `sqrt` `log` `log10` `log2` `exp` `exp2` `gamma` `sin` `cos` `tan` `asin` `acos` `atan` `atan2` `binary_and` `binary_or` `binary_xor` `binary_not` `binary_shift_left` `binary_shift_right` `format_datetime` |
| adds a prefix | `strlen(s)` → `strlen_s`, `gettype(x)` → `type_x`; with no name to add, `strlen_` |
| adds a suffix | `array_sort_asc(d)` → `d_sorted`, but `array0_sorted` for anything other than a bare column |
| falls back to `ColumnN` | everything else — including `tolower`, `toupper`, `isempty`, `strcat`, `sign`, `pow`, `exp10`, `cot`, `degrees`, `startofweek`, `dayofweek`, and any operator |

So `tostring(B)` is `B` while `tolower(B)` is `Column1`, and `round(sum(y), 2)`
is `sum_y` while `pow(min(x), 2)` is `Column1`. The pass-through nests —
`tostring(toint(C))` is `C`, `strlen(tostring(count()))` is `strlen_count_` —
but a call outside the list **breaks the chain**: `abs(-C)` and
`tolower(tostring(B))` are both `Column1`. A path is its steps joined: `d.a`
and `d['a']` are `d_a`, `d.b[-1]` is `d_b__1`; `d[i]` is a random GUID there,
so it is refused unnamed.

**`extend` replaces.** A generated name equal to an input column writes over
that column, as an explicit one does: `extend abs(x)` replaces `x`. Two equal
names in one `extend` are refused, as Kusto refuses them (SEM0034).

**Assignment, left to right.** A positional `ColumnN` counts **only the targets
that need one** — `project a, a+1` is `a, Column1`. Each column takes its name
unless an earlier one has it, and then the first of `name1`, `name2`, … that is
neither taken nor spelled out anywhere in the list: `project abs(x), sqrt(x),
x1 = 100` is `x, x2, x1`, and `project i + 1, Column1 = 100` is `Column1,
Column11` — the *explicit* name moves. In `extend` and `summarize` a `ColumnN`
steps past an input column's name (`Column2` when `Column1` exists); in
`project` it does not. A name spelled out twice is refused (SEM0034).

**Known residue.** `distinct` numbers some positional names one higher, by no
rule the measurements give — `distinct i + 1`, `distinct -C` and `distinct
cot(x)` are `Column2` — and here they count from one; and a `gettype` naming a
`distinct` target is positional there (`distinct gettype(s)` is `Column1`,
though `distinct strlen(gettype(x))` is `strlen_type_x`), which is reproduced.

### R13 — `/` on two integers is **integer** division

*Traps: `tests/test_division.py`, `tests/test_int_and_bin.py`*

`7 / 2` is `3`, not `3.5`, and it **truncates toward zero**: `-7 / 2` is `-3`,
not `-4`. One real operand makes the whole expression real. Division by zero is
`null` for integers and `±Infinity` for reals.

Rendered with DuckDB's `//`, which despite the spelling is not floor division —
it truncates toward zero on integers and behaves as ordinary division on floats
(`7.5 // 2` is `3.75`). The divisor is `NULLIF(…, 0)`: DuckDB 2.0 *raises* on
a division by zero (`error_on_division_by_zero`), so the null is written into
the SQL rather than left to a session setting `to_sql()`'s caller would not
have. *Trap: `tests/test_duckdb2.py`.* DuckDB decides which from the operand types, which is
exactly the type information the translator does not have. SQL's plain `/`
promotes to double and answers `3.5`: a silently wrong number in the most
ordinary arithmetic in the language.

The one place `/` is still emitted is when an operand is *visibly* a real — a
literal, `todouble`/`toreal`, or arithmetic involving one — because `//` returns
null for a zero divisor where KQL's float division returns `±Infinity`. Under a
bare real column that residue remains; see the support matrix.

**Two `int`s compute in `long`.** Measured: `int(2147483647) + int(1)` is
2147483648, and `+ - * / %` over two ints are all `long` — so are `abs`, `bin`
and the `binary_*` family of one (`binary_shift_left(int(5), 40)` is
5497558138880). DuckDB keeps `INTEGER + INTEGER` an INTEGER and overflows at
2^31. The functions widen at run time (`functions.long_or_wider`): a static
`CAST(x AS BIGINT)` would *round* a real column. Arithmetic cannot do the same,
because that widening refuses to mix with a TIMESTAMP and `T + 1d` would stop
binding, so `+ - * / %` widen an operand only where the IR proves it an `int` —
an `int(…)` literal, `toint`, or `iff`/`coalesce`/`max_of`/`min_of` over those,
which stay `int` themselves. **Residue:**
an `int` *column* under arithmetic is still DuckDB's INTEGER — `gettype` says
`int` and the sum overflows at 2^31, loudly — until column types are carried
(`docs/column-types-proposal.md`).

---

### R14 — `lookup` is not `join kind=leftouter`, and join keys match **null to null**

*Traps: `tests/test_lookup.py`, `tests/test_negative_zero.py`*

Two independent rules, both measured on the emulator, both of the "looks right,
returns the wrong rows" kind — and a third about every key.

**(a) `lookup` has its own defaults and its own column rule.**

> `| lookup (D) on Key` defaults to **`leftouter`** — *not* `join`'s
> `innerunique` — and **drops the right side's key columns** from the output.

Only `leftouter` and `inner` exist; the emulator rejects `innerunique`,
`fullouter`, `leftsemi`, `leftanti` and the rest outright, so accepting them
would let a query pass locally and fail on a real cluster. Because the default
is `leftouter`, `lookup` never de-duplicates the left key set the way a bare
`join` does.

The column rule is specifically about *keys*, not collisions in general. With
left `(Row, Key, V)` and right `(Key, V, Alias)` on `Key`:

| | output |
|---|---|
| `join kind=leftouter` | `Row, Key, V, Key1, V1, Alias` |
| `lookup` | `Row, Key, V, V1, Alias` |

`Key1` is gone; `V1` remains. With `on $left.K1 == $right.K2` it is `K2` that
disappears and `K1` that stays — the key is identified by its name on the right.

**(b) A null key matches a null key.** This one applies to `join` too:

> KQL's join/lookup key equality is **not** SQL's `=`. `Key == null` on the left
> matches `Key == null` on the right.

Measured across every kind: `leftouter`, `inner` and `innerunique` all return the
matched row, and `leftanti` correspondingly does *not* return it. SQL's `=`
answers NULL and drops the pair, so both operators emit
**`IS NOT DISTINCT FROM`**. Emitting `=` silently loses every null-keyed match.

**Known residue.** KQL has no null string — an outer join's unmatched `string`
column is `''` there and NULL in DuckDB. `isempty()` reads both correctly, but a
downstream `| where Alias != ""` keeps the unmatched row here and drops it in
Kusto. Fixing it needs column *types*, which the translator does not carry — the
schema is names only. Applies equally to `join kind=leftouter`; see the support
matrix.

**(c) A key tells -0.0 from 0.0.** Measured 2026-12-02: `join`, `lookup`,
`summarize … by`, `distinct` and `dcount` keep negative zero apart from zero —
`round(-0.4)` is -0.0, so `summarize count() by round(x)` makes two groups
around zero — while `==` and `in` are IEEE and call them equal. DuckDB's
grouping, hashing and `count(DISTINCT …)` merge them, so every key carries its
sign bit beside it (`functions.zero_sign`), which `typeof` folds away for any
other type. The literal `-0.0` keeps its sign in an expression and loses it in
a `datatable`, both measured.

---

### R15 — `union` matches columns by **name**, not by position

*Trap: `tests/test_union.py`*

> A KQL `union` pairs each branch's columns **by name** and pads what is missing
> with null. SQL's `UNION ALL` pairs them **by position**.

Rendered with DuckDB's **`UNION ALL BY NAME`**, which is the same rule. Plain
`UNION ALL` would line up two branches that list the same names in a different
order and answer with a string in a float column; plain `UNION` would also
de-duplicate, and KQL does not — measured, `union UT1, UT1` returns each row
twice.

The rest was read off the emulator, because none of it is guessable:

| | behaviour |
|---|---|
| default kind | **`outer`** — the *union* of the branches' columns |
| `kind=inner` | the *intersection* of the column names |
| column order | **first appearance, left to right** — `union A, B` gives `x, y, z`; `union B, A` gives `x, z, y` |
| `withsource=Col` | one leading column naming each row's branch |
| `isfuzzy=true` | a branch whose **table does not exist** is dropped instead of failing |
| `union UT*` | every table matching the pattern; matching *nothing* is an error (SEM0100), not an empty result |

Column order is user-visible (R1), so the emitter names the output columns
explicitly rather than inheriting whatever `BY NAME` produces.

**`withsource` labels are positional unless the branch is a bare table.** A bare
table reports its own name with any database qualifier stripped
(`database('D').UT2` → `UT2`); a wildcard reports each *matched* table's name,
so it cannot be rendered as one arm. Everything else — a subquery branch, a
piped left side, and, measured, a **`let`-bound name** — is `union_argN`,
counting the left side as branch 0.

`union A, B` and `A | union B` return identical results, so both lower to one
`ir.Union` whose left side is branch 0. Two code paths here would be two things
that must never disagree.

`isfuzzy` deliberately does not fire when no schema was supplied: "I have no
catalog" is not "this table does not exist", and conflating them would drop
every branch and return a short answer that looks like data.

**Known residue**, both about columns rather than rows:

* Two branches giving the **same column name a different type** diverge: Kusto
  splits them (`c_string`, `c_real`), DuckDB casts both into one column.
  Detecting it needs column *types*, which the schema does not carry — the same
  limit as R14's null-string residue.
* A **wildcard expands in name order** here and in **creation order** in Kusto.
  Measured: tables made as `Zed`, `Alpha`, `Mid` give `union *` the columns
  `z1, a1, m1` there, `a1, m1, z1` here. A DuckDB catalog does not record
  creation order, so this is deterministic rather than faithful; the rows are
  identical either way, and only the column order of the outer union moves.

See the support matrix.

---

### R16 — `macro-expand` is `union` with the source rewritten per entity

*Trap: `tests/test_macro_expand.py`*

> `macro-expand G as s (body)` evaluates **body once per entity** in the group
> and unions the results. It is not a second way to combine branches.

Measured against two databases, and every part of it is R15's:

| | behaviour |
|---|---|
| `count` inside the parentheses | one row **per entity** |
| `count` after the closing paren | one row, over the union |
| differing schemas | outer union of column names in first-appearance order |
| `isfuzzy=true` | drops an entity whose **table** is missing |
| `hint.*` | accepted; cannot change the result |
| row order | undefined, as R10 already says |

So it lowers to an `ir.Union` and inherits all of that, rather than growing a
parallel implementation that would have to be kept in step.

**`scope.T` is not a table reference to the lowerer.** Outside a macro-expand it
is dynamic property access on a column called `scope`, and nothing in the syntax
tells them apart. The body is therefore lowered **once per entity with the scope
bound**, not lowered once and rewritten — by the time it is IR the two readings
are indistinguishable. The same applies inside the body: `let t = s.T` binds a
*table*, which only the bound scope reveals.

**Where the entities come from.** Inline (`entity_group [...]`) and `let`-bound
groups carry them in the query text. A **named** group is cluster-side state
created by `.create entity_group`, so it is supplied by the caller through
`entity_groups=`, on exactly the reasoning `cluster()` uses (R3 of
`duckdb_kql.clusters`): expanding an unknown group to nothing would answer a
question about several databases with none. Entries are KQL entity references as
text, so a `cluster(...)` entity resolves through the existing `clusters=` map
and the two features compose.

**It can start a query, so a `let` can bind it.** `let T = macro-expand G as s
(s.MT); T` is ordinary KQL — measured on the emulator, it answers exactly as the
bare operator does, the binding's name may even shadow the table the body reads,
and `s.MT` still resolves to the *entity's* table rather than to the binding.
`union` is the only other operator that starts a query this way, and treating it
as the only one is what broke this: see
`tests/test_macro_expand.py::test_a_let_can_bind_a_macro_expand`, which records
the three stacked bugs one query hit.

Refused, each because Kusto refuses it: a duplicate entity (SEM0614), a nested
`macro-expand` (SEM0611), a bare scope used as a table (SEM0608), and an empty
group.

**`withsource=` is refused**, and this is the one place the desugar does not
carry over. Measured, Kusto qualifies *every* label as soon as one branch is in
a database other than the current one:

```
union withsource=S database('Other').T   ->  database("Other").T
union withsource=S database('Current').T ->  T
union withsource=S T, T2                 ->  T, T2
union withsource=S T, database('Other').T
                    ->  database("Current").T, database("Other").T
```

Reproducing that needs the name of the *current* database, which arrives with
the connection and not with the query — `to_sql` has no connection at all. Under
`macro-expand` every branch is a different database by construction, so Kusto
always qualifies and a bare table name would label every entity identically,
which is the one thing `withsource` is asked not to do. Plain `union` keeps bare
labels, which are right whenever every branch is in the current database.

---

### R17 — A `dynamic` in a **string context** is its unwrapped text
*Trap: `tests/test_dynamic_strings.py`*

A KQL `dynamic` is DuckDB `JSON`, and the two disagree about a value's text
form: JSON quotes a string, KQL does not. Kusto coerces a dynamic to its
unquoted text before every string operator, so the disagreement surfaces as a
**wrong answer** rather than an error — and it surfaces on the line after
`mv-expand`, which is the main producer of dynamic scalars.

Measured, with `strlen` proving it is the value and not the display:

| expression | Kusto | naive rendering |
|---|---|---|
| `tostring(dynamic('x'))` | `x` (1) | `"x"` (3) |
| `tostring(dynamic(null))` | `` (0, **not** null) | null |
| `tostring(dynamic([1,2]))` | `[1,2]` | `[1,2]` ✓ |
| `s startswith 'x'` over `dynamic(['x'])` | true | **false** |
| `s contains '"'` over `dynamic(['x'])` | false | **true** |
| `s == 'x'` over `dynamic(['x'])` | true | *crash* |

**The conversion** is `coalesce(x ->> '$', '')`. DuckDB's `->> '$'` is already
KQL's rule for every form — it unquotes a string and leaves everything else as
its JSON text — with one hole: it returns SQL null for a JSON null, where KQL
returns the empty string. `tostring(dynamic(null))` being `''` rather than null
is the single conversion in KQL that does not propagate null.

**Where it applies.** Three places, and the mechanism differs because the
translator has column *names* but not column *types*:

1. **`tostring` and its callers** (`strcat`, `strcat_delim`, the hash
   functions, `reverse`) go through one helper, so the family is fixed at once.
2. **String-only functions** — `strlen`, `toupper`, `tolower`, `substring`,
   `split`, `indexof`, `isempty`, `isnotempty` — coerce the argument through
   that same helper. An allow-list, not a rule: `countof`, `extract`,
   `replace_string`, `trim` and `url_encode` all **refuse** a dynamic on a
   cluster (SEM02xx), so a "looks stringy" heuristic would invent coercions.
3. **Operators** get a run-time branch instead of a coercion, because equality
   is polymorphic. Measured, `datetime_col == '2020-01-01'` coerces the
   *literal* to a datetime and answers true, so stringifying the column would
   answer false. The whole comparison is therefore rendered on both sides of a
   `typeof(x) = 'JSON'` guard; only the taken branch evaluates, and a branch
   that cannot even *bind* keeps its refusal — which is how `long_col contains
   '1'` stays an error, as it is on a cluster (SEM0709).

The `contains`/`has`/`startswith`/`endswith`/`matches regex`/`=~`/`!~` family
is always a string context. `==`/`!=` count only when the other operand is
visibly a string.

**Comparing two dynamics is refused** — Kusto answers SEM0001, "Cannot compare
dynamic values without explicit cast", and DuckDB would happily compare the
JSON text. Only decidable when both sides are statically dynamic.

**Residue**, all recorded in `tests/test_dynamic_strings.py` and all in the
loud direction unless marked:

| case | Kusto | here |
|---|---|---|
| `s == 1`, `s == true` over a string dynamic | false | conversion error |
| `s < 'y'` | refuses (SEM0064) | conversion error |
| `k == s` (string column vs dynamic column) | true | conversion error |
| `s + 1` (arithmetic over a dynamic) | 2 | binder error |
| `s in (subquery)` | coerces | compares JSON text (**mild**) |
| `s == s` (two dynamic *columns*) | refuses | answers (**mild**) |
| `countof`/`extract`/`replace_string` over a dynamic | refuse | answer (**mild**) |
| `summarize by` / `sort by` a dynamic | refuse | answer (**mild**) |

Every one of them needs the column's *type* at translation time, which the
schema does not carry. That plumbing is its own piece of work, specified in
[`column-types-proposal.md`](column-types-proposal.md) — it would also drain
R14's null-string residue and `reverse()`'s datetime divergence, and it would
turn the `typeof(...) = 'JSON'` guard above from the default into the fallback.
Worth knowing while reading this rule: Microsoft's own type system declares
`string` as **wider than** `dynamic`, so all of R17 is one widening conversion
in the official model (`Symbols/ScalarTypes.cs`).

---

### R18 — `mv-expand` zips, replaces in place, and **converts**
*Trap: `tests/test_dynamic.py`*

Three separate rules, none of them what the operator looks like it does.

**The column shape is `extend`'s.** Measured on `datatable(id, a, b)`:

```
mv-expand a       ->  id, a, b     the expansion replaces `a` where it stands
mv-expand x = a   ->  id, a, b, x  a NEW column; `a` keeps the whole array
mv-expand b = a   ->  id, a, b     `b` is overwritten; `a` kept
```

So the alias names an *output* column that replaces a same-named input and is
appended otherwise — the source disappears only when it happens to be the
target. `* EXCLUDE (a), UNNEST(…) AS a` got both halves wrong: it moved the
expanded column to the end (column order is user-visible, R1) and dropped `a`
under an alias. `with_itemindex=` always lands last and collides like a join
key — measured, `with_itemindex=b` over a table that already has `b` answers
**b1**, not DuckDB's own `b_1`.

Writing the list out needs the incoming columns, and **an alias or a
`with_itemindex=` name without a schema is refused rather than approximated.**
The two cases are not alike. A same-name expansion falls back to `* EXCLUDE
(a), UNNEST(…) AS a`, whose only residue is position — `extend`'s residue, and
visible. An alias has no safe fallback: whether it collides with an existing
column is exactly what is unknown, so the star keeps the old column and appends
a second of the same name, DuckDB resolves a later reference to the **stale**
one, and `T(id, b, a) | mv-expand b = a | project b` answers `orig` twice where
a cluster answers 10 and 20. Right row count, no error, wrong values — so these
forms join `join`/`lookup` in raising `KqlSchemaError`. `duckdb_kql.kql()`
derives the schema from the connection and never sees it.

**Several columns zip, they do not cross-product.** The row count is the
longest list's and the shorter ones pad with null. DuckDB's rule for several
`UNNEST`s in one select list is exactly that, both edges included, so the zip
needs no arithmetic:

| a | b | rows |
|---|---|---|
| `[10,20,30]` | `['p']` | `(10,'p') (20,null) (30,null)` |
| `[]` | `['p']` | `(null,'p')` — an **empty** array padded against a non-empty one contributes a null row, unlike the single-column case where it yields none |
| `[]` | `[]` | none |
| `null` | `['p','q']` | `(null,'p') (null,'q')` — a null is *one* element, not zero |
| `{'k':1}` | `['p','q']` | `({"k":1},'p') (null,'q')` — an object counts one per key |

The index list must therefore be as long as the **longest** expansion, with no
floor of one: clamping it to at least one gave an empty array a single row
carrying null where Kusto answers none.

**`to typeof(T)` converts; it does not declare.** Measured element by element
over `[1, 2.5, -2.5, '2', true, null]`:

| T | result |
|---|---|
| `long` / `int` | `1, 2, -2, null, null, null` — a number, truncated **toward zero** (a cast would make -2.5 into -3) |
| `real` / `double` | `1.0, 2.5, -2.5, null, null, null` |
| `bool` | `true, null, null, null, true, null` — a JSON boolean or a *whole* number; `2` is true and `2.5` is null |
| `string` | `'1', '2.5', '-2.5', '2', 'true', ''` — exactly R17's conversion |
| `datetime` / `guid` | the mirror image: only a JSON **string** converts |
| `timespan` / `decimal` | **refused** — every input tried, `'1.00:00:00'` included, is null there, so there is no rule to reproduce, and answering null for everything would look like a working conversion |

A JSON *string* is not a number here: `'2' to typeof(long)` is null, which is
what makes this a conversion rather than a declaration and why a cast of the
JSON text would be wrong.

**`limit N`** caps the rows produced *per input row*, so it truncates each list
before the zip rather than the result afterwards; `limit 0` answers no rows.
**`kind=array`** / **`bagexpansion=array`** turns a bag into two-element
`[key, value]` arrays instead of single-key bags, and leaves a plain array
alone. `bag` is the default.

**Not implemented:** `mv-expand` of a non-dynamic column, which Kusto refuses
(SEM0447) and needs the column's type; and `mv-apply`, which runs a
sub-pipeline per element and is a different operator.

---

### R19 — `parse` is all-or-nothing, and its captures are type-shaped
*Trap: `tests/test_parse.py`*

`parse Expression with <pattern>` compiles to **one** regex with a named group
per declared column, matched once per row by `regexp_extract(s, pattern,
[names])`. DuckDB fits it unusually well: a non-match returns `''` in every
field, which *is* Kusto's rule for a string column.

Four rules, none of them guessable, all measured:

**A non-match keeps the row.** `''` for a string column, null for a typed one —
not null for strings, and not dropped. `parse-where` drops it instead.

**`kind=simple` is all-or-nothing.** If *any* declared column fails to convert,
the entire row is blanked — including columns that converted fine:

```
datatable(s:string)['a=1,b=2,c=zz,d=4']
| parse s with "a=" a: long ",b=" b ",c=" c: long ",d=" d
    ->  a=null  b=''  c=null  d=''      `a=1` is perfectly good and is blanked
```

A two-column example cannot tell this from "stop at the first failure"; three
can. An **empty** capture into a typed column counts as a failure too, so there
is no "empty is not a failure" exception. `kind=relaxed` converts each column
independently. `parse-where` is then exactly *matched **and** every conversion
succeeded* — and `parse-where kind=relaxed` is refused, as Kusto refuses it
(SEM0477).

**`kind=simple` reaches the end of the input; `kind=regex` does not.** The
pattern is anchored at end-of-text in `simple` and `relaxed`, which is only
visible when it ends with a *literal* rather than a column:

```
'aXcYc'        parse s with "a" v "c"    ->  'XcY'   a lazy capture, forced long
'abcbd'        parse s with "a" v "b"    ->  ''      no match at all
'aXc' + \n     parse s with "a" v "c"    ->  ''      the newline is not consumed
```

The anchor is RE2's bare `$`, which means end of *text* — Python's and .NET's
would match before that final newline and answer `'X'`. `kind=regex` has no
anchor, and the same three inputs give `'XcY'`, `'bc'` and `'X'`.

**A capture is lazy, except before a `*` — and in `kind=regex` it is greedy.**
`"a" v "c"` over `aXcYc` gives `X` in simple mode, the first `c` and not the
last, and `*` skips non-greedily too. The exception in simple mode is the one
position with nothing to stop the capture: a column immediately followed by a
`*`. There a **typed** column matches its *type's shape* (`\s*[-+]?\d+` for an
integer, and so on), which is why Kusto allows `*` after a typed column and
refuses it after a **string** one (SEM0476) — we refuse it too. A *trailing*
`*` is a no-op and makes the shape optional; a `*` in the middle does not.

**`kind=regex` is a different capture policy, not a flag on the same one.**
Literals become the user's regex, string columns are greedy, and typed columns
are shaped *everywhere* rather than only before a `*` — `"n=" n: long` over
`n=27x` is 27 in regex mode and null in simple. The shapes themselves differ
too: `bool` is `true`/`false` only here (`12` is null, where simple mode reads
it as true) and `real` takes no leading dot (`.5` is null, where simple mode
reads 0.5). `flags=i`, `s`, `m` and `U` become one inline `(?…)` prefix, which
is how Kusto composes them as well — it reports a bad flag as `(?I)`. `U` has
to be global: it inverts the `*` skips along with everything else.

Two things a user's regex fragment cannot be passed through as written.
`regexp_extract` maps its name list onto groups **by position**, so any
capturing group in a fragment would shift every column after it; each one is
rewritten to `(?:…)` by `translate.regexfrag`. And an **unbalanced**
parenthesis is a literal to Kusto (`parse kind=regex s with ")" v` over `a)b`
is `b`) where RE2 rejects the whole pattern, so it is escaped. Lookaround and
backreferences are refused: RE2 has neither, and Kusto's own analysis refuses
lookaround too (SEM0476).

**The conversions are KQL's, not DuckDB's.** Three places where `TRY_CAST` is
too generous, each one a silent wrong answer if taken:

| text | Kusto | `TRY_CAST` |
|---|---|---|
| `'1.5'` as `long` | null | **2** — it rounds |
| `'yes'` as `bool` | null | **true** — DuckDB accepts yes/no/t/f |
| `'02/17/2016 08:40:01'` as `datetime` | the datetime | **null** — the cast has no MM/DD/YYYY |

So an integer column tests the text is integer-shaped first, a bool accepts
only `true`/`false` or a whole number, and a datetime reuses `todatetime`'s
format list.

`parse` knows its argument is *text*; `tolong`/`tobool` must also serve a
**numeric** one, where the answer genuinely differs — `tolong(1.5)` is 2 while
`tolong('1.5')` is null, and `tobool(1.5)` is true while `tobool('1.5')` is
null. That looked like it had to wait for column types, and for `tobool` it did
not: the answer is not needed until *execution*, and R20's run-time `typeof`
dispatch supplies it there. `tobool` now shares `parse`'s exact text rule and
is measured clean. **`tolong`/`toint` are the same fix and are not yet done**:
`tolong('1.5')` still answers 1 here and null on a cluster.

`todynamic` has a recorded residue of its own, found by the `parse` sweep and
not yet fixed: KQL wraps text that is not JSON as a dynamic **string**, so
`todynamic('abc')` is `'abc'` on a cluster and null here, and a `: dynamic`
column in `parse` inherits that. `totimespan` had the mirror-image bug and *is*
fixed — DuckDB's `INTERVAL` cast silently ignores trailing text, so
`totimespan('00:01:00 junk')` answered one minute where a cluster answers null,
and a shape test now guards it.

**Not implemented:** `: decimal` (DuckDB renders the scale — `1.000000000`, not
`1`), `flags=x` (RE2 has no ignore-pattern-whitespace mode), a
`datetime`/`timespan` column before a `*` in simple mode (no measured shape), a
temporal column at the **end** of a `kind=regex` pattern or under `flags=U`
(see below), and `parse-kv`. Each refuses rather than guessing. See
[`parse-proposal.md`](parse-proposal.md).

**The temporal shapes have an edge.** `datetime` and `timespan` are the only
declared types whose `kind=regex` capture is not a plain regex on the
emulator's side. Two positions give it away, and both are refused rather than
approximated:

* at the very end of the pattern, a character in the **data** after the value
  changes the answer — `'v=2020/01/01T00:00:00'` is null and
  `'v=2020/01/01T00:00:00X'` is the datetime, which no shape can do;
* under `flags=U`, where every other shape simply inverts, a temporal capture
  stops answering at all.

The refusal is **positional**, so one case slips past it: a fragment that can
itself match the empty string — `"|"`, `"(x)?"` — leaves a temporal column
effectively at the end of the pattern without being last in the source. There a
cluster answers null and we answer a value; a fragment that must consume a
character agrees. That is the only place a disagreement runs in this direction.

Everywhere else the shapes hold across the differential sweep, and the residue
runs the other way: this translator answers null where a cluster answers a
value — a blank row rather than a wrong one. Two such are known and recorded
rather than fixed: a trailing `datetime` column in `simple`/`relaxed` over text
with trailing junk (Kusto parses a prefix; we take the whole capture and fail),
and `: dynamic`, which is the `todynamic` gap noted above rather than a `parse`
one.

### R20 — A value's **string form** is .NET's, and `tostring` is total
*Traps: `tests/test_tostring.py`, `tests/test_dynamic_literals.py`*

R17 is about one type reaching a string context. This is the rule underneath
it: every type has a KQL string form, and four of them are not SQL's.

| expression | Kusto | `CAST(… AS VARCHAR)` |
|---|---|---|
| `tostring(true)` | `True` | **`true`** |
| `tostring(datetime(2020-01-02 03:04:05.6))` | `2020-01-02T03:04:05.6000000Z` | **`2020-01-02 03:04:05.6`** |
| `tostring(dynamic('x'))` | `x` | **`"x"`** (R17) |
| `tostring(int(null))` | `''`, `strlen` 0, `isnull` **false** | **null** |
| `tostring(real(nan))` | `NaN` | **`nan`**, or **`-nan`** with the sign bit set |

The last row is the one that is easy to miss. `tostring` is **total**: it
returns the empty string for a null of *every* type — bool, int, long, real,
datetime, timespan, guid, dynamic all measured — which is why `strcat` needs no
null handling and why `strcat_delim('-', 'a', int(null), 'b')` is `a--b` and
not `a-b`. The hash family inherits it, and adds a rule of its own: Kusto
hashes the empty string to the **empty string**, not to `d41d8cd9…`.

**The dispatch is DuckDB's run-time `typeof`, not static inspection of the
IR.** This is the load-bearing part, and it was learned the hard way. A static
predicate can only answer for expressions whose type the IR carries, and the
commonest operand — a bare `ColumnRef` — carries none. So a static version is
not merely incomplete at the edges: it is wrong for `tostring(bool_column)` and
`tostring(datetime_column)`, which is most real usage. Every branch of the
`CASE` must also *bind* for every operand type, because DuckDB binds all of
them: hence the CAST inside the `strftime`, and a bool branch that compares the
VARCHAR form rather than testing the operand as a condition.

**Where it applies:** `tostring` and everything that renders through it —
`strcat`, `strcat_delim`, `hash_md5`/`hash_sha1`/`hash_sha256`, `reverse`, and
R17's string-only function list. A wrong string form is not cosmetic there: the
hash functions digest it, so the query returns a plausible digest that no
cluster would ever produce.

**Inside a `dynamic`, a datetime is stored as that string form.** Measured:
`dynamic([datetime(2020-01-01)])` and `pack_array(datetime(2020-01-01))` are
both `["2020-01-01T00:00:00.0000000Z"]`, and DuckDB's JSON writes
`"2020-01-01 00:00:00"` — which `pack_array` answered, quietly, while the
literal failed outright. The other non-JSON elements of a `dynamic(...)`
literal are each stored their own way, also measured: a timespan as a **long
tick count** (`dynamic([1d])` is `[864000000000]`, though `pack_array(1d)`
stringifies it), a guid as its lower-case string, `long(null)` as `null`,
adjacent strings concatenated. **Residue:** Kusto keeps the element's type
under the string, so `gettype(dynamic([datetime(…)])[0])` is `datetime` there
and a string here.

**A timespan's string form is `[-][d.]hh:mm:ss[.fffffff]`** — measured
`1.00:00:00`, `-02:00:00`, `00:00:01.5000000` — the day part only when there
is one, the fraction only when non-zero and then seven digits. DuckDB's is
`1 day`, which `tostring`, `strcat` and `pack_array` all answered. And
**`gettype` names KQL's types**: `long`, `int`, `real`, `string`, `bool`,
`datetime`, `timespan`, `guid` for a scalar — typed nulls included — and for a
dynamic what it holds: `array`, `dictionary`, `null`, `long`, `double`.

**Residue.** Sub-microsecond input truncates rather than rounds — KQL prints
100ns ticks and DuckDB stores microseconds, so the seventh digit is always `0`.
And the two static shortcuts in `render_kql_tostring` (a statically known
`dynamic` or `datetime` skips the dispatch) are a *size* optimisation only:
`datetime('…')` renders as a multi-line `try_strptime` list, and the dispatch
would substitute it five times into one expression.

### R21 — An assignment sees the operator's **input** columns, and nothing else
*Trap: `tests/test_clause_scope.py`*

A clause's assignments are evaluated against what flows *into* the operator,
not left-to-right against each other. So a name the same clause binds is not in
scope for it, and Kusto answers SEM0100 — *"Failed to resolve scalar expression
named 'a'"*:

```
datatable(x:long)[10] | extend a = x + 1, b = a + 1        refused
datatable(x:long)[10] | extend a = x + 1 | extend b = a + 1   12
```

The trap is that **the two halves of this rule pull opposite ways**, and SQL
gets one of them right by accident. DuckDB has a lateral-column-alias fallback
that fires only when no upstream column of that name exists — so the first line
above quietly answered 12, while the shape that looks identical:

```
datatable(x:long)[10] | extend x = x + 1, b = x + 1    ->   x=11, b=11
```

is *correct*, and correct precisely because `b` reads the **pre-extend** `x`.
Anyone reading the first case as "assignments should be sequential" would fix
it by making them sequential and silently break the second, which is the
commonest shape in real queries: transforming a column under its own name.

So the check is `introduced − input`, not `introduced`. Only an explicit
`name = expr` introduces a binding; an unnamed entry copies a column through
(`project ['my col']`) or takes R12's auto-generated name, and neither can
shadow anything.

Applies to `project`, `extend`, `distinct`, and `summarize` — whose keys and
aggregates are **one** scope, measured: `summarize s = sum(a) by a = x` is
refused even though `a` is introduced after the reference in the query text.
The rule is therefore order-insensitive.

Needs the input column list, so it does not fire without a schema — the same
limit R7's collision check has.

### R22 — A scalar `let` is **substituted**, not evaluated once
*Trap: `tests/test_let_sharing.py`*

`let` is a macro over the query text, not a binding evaluated one time and
reused. Measured on the emulator:

```
let r = rand(); datatable(x:int)[1] | project a = r, b = r, c = r
                                 ->   three different numbers
rand() == rand()                 ->   false
```

So a binding read *n* times is emitted *n* times, and that is the semantics
rather than an implementation shortcut. `new_guid()` looks like a
counter-example and is not: two separate calls to it compare **equal** within a
row, so it says nothing about `let` — the probe that used it answered this
question backwards.

The consequence is a cost, not a wrong answer: a chain of bindings each read
twice is 2^n copies of the first, and a reported ten-step chain translated
13 KB of KQL into 1.39 MB of SQL. The emitter may therefore compute a repeated
sub-expression **once**, in a derived table under the operator's FROM, and read
it as a column — but only where doing so is unobservable:

- never for a **volatile** expression, which is the one `rand()` distinguishes;
- never in a way that adds an evaluation. A column is computed for every row
  whether or not the `iff` reading it takes that branch, and hoisting out of an
  untaken branch can turn an answer into a DuckDB error — the same trap
  `parse_ipv4` carries `TRY_CAST` for. So the branch is **rebuilt around the
  binding**, arm for arm: `iff(c, x, BIG)` binds `CASE WHEN c THEN NULL ELSE
  BIG END`. The NULL arm is load-bearing — `WHEN NOT c` reads the same and is
  not, because a null predicate takes KQL's ELSE while `NOT null` is null.
  `iff`, `iif` and `case` are rebuilt; `coalesce` and `and`/`or` are not, and a
  repeat reachable only through those stays inlined;
- only when the **input column names are known**, because the stages carry the
  input through with `SELECT *` and a column already bearing the generated name
  would answer in its place, silently. Without a schema nothing is bound.

See `src/duckdb_kql/translate/sharing.py` for the three encodings of "compute it
once" that were measured, and why the nested derived table is the only one that
is both small and fast.

Kusto is *stricter* than this translator about where a scalar `let` may be
written: `let a = tolower(s); T | project a` is SEM0100 there — a top-level
`let` is a scalar constant and cannot read a table column — and we accept it.
That is a separate divergence, recorded in §9.

### R23 — A column shadows a `let` or query parameter of the same name
*Trap: `tests/test_let_column_shadowing.py`*

In a pipeline, a name means the **column** of the operator's input if there is
one, and the scalar `let` or declared query parameter only otherwise. Measured:

```
let Value = 5; datatable(Value:long)[7] | extend k = Value      k = 7
let Value = 5; datatable(x:long)[7]     | extend k = Value      k = 5
let v = 5; datatable(x:long)[1] | extend v = 10, k = v          k = 5   (R21)
declare query_parameters(Value:long); datatable(Value:long)[7] | extend k = Value
                                                                 k = 7   (Value=5)
```

R22's substitution used to be unconditional and answered 5 for the first. It
holds in `invoke` bodies and tabular `let` bodies too, which are pipelines, and
in the body of a `toscalar(T | …)` or `x in (T | …)` (R26). It
does **not** hold for a scalar function's closure, parameters and locals — they
win over a column (`let K = 7; let F = (x:long) { x + K }` gives `F(1)` = 8 over
a `K` column of 100) — nor for a `let`'s own value, which binds where it is
written, with no columns in scope.

Lowering keeps both halves in an `ir.LetRef` and translation chooses, since only
translation knows the columns. A bare reference is named after the binding in
`project`, `extend` and `distinct` (`project v` is a column `v`), and not in
`summarize by` (`Column1`) or `print` (`print_0`). Where the input's columns
are unknown — `to_sql` with no schema — the value is assumed behind a guard
stage that fails the query, by name and at run time, if the input has the column
after all: right answer or no answer, and a parameterized query still
translates offline.

### R24 — A stored function expands at the call site
*Trap: `tests/test_stored_functions.py`*

A stored function is database-side state, registered here with `functions=`
as a list of its definitions (`function Name(params) { body }`). It is **not** a view evaluated in its own scope.
Measured, with `FpF() { FpT }` over a table `FpT` holding 7:

```
FpF() | summarize s = sum(Value)                                          7
let FpT = datatable(Value:long)[100]; FpF() | summarize s = sum(Value)   100
let F = () { FpT }; let FpT = datatable(Value:long)[100]; F() | …          7   (a query-local let: lexical)
```

So each call is lowered afresh into a tabular binding of its own, placed
immediately before the binding — or the query — that holds it: a caller's
`let` declared earlier captures a name in the body, one declared later does
not, and names still match by exact spelling (R7). Scalars are dynamic the same
way: a name the body does not bind is the caller's, its parameters and its own
`let`s bind over the caller's, and a column over all of them (R23). The body's
unqualified tables and nested calls resolve in the **function's** database
(`database('Other').FpF()` reads Other's `FpT`), except a name a caller's `let`
captures. A function beats a table of the same name; a bare name calls it only
when no parameter is required, and is otherwise refused rather than read as the
table. The obvious implementation — each function as a `let` prepended to the
query — is lexical, and answers 7 where Kusto answers 100.

### R25 — A graph is two relations, and its identity rules are Kusto's, not SQL's
*Traps: `tests/test_graph.py`, `tests/test_graph_pushdown.py`, `tests/test_graph_preparation.py`, `tests/test_grammar_graph.py`*

`make-graph` builds nothing at run time. It lowers, with the graph operator
after it, to one source whose SQL holds an **edge relation** — one row per edge
row, numbered by `row_number()` in a `MATERIALIZED` CTE — and a **node
relation**, one row per id. A fixed-length pattern is a join over those; a
variable-length edge is a recursive CTE carrying its path. Each obvious SQL
choice here answers wrongly, measured:

```
datatable(s:long, t:long)[1,2, long(null),3, 4,long(null)] | make-graph s --> t with_node_id=id
  | graph-match (a)-->(b)-->(c) project a.id, b.id, c.id          4, null, 3   (`=` joins: nothing)
["A","A"]  | graph-match (a)--(b)                                  (A,A) twice   (UNION: once)
["A","B"]  | graph-match (a)--(b)--(c)                             empty         (an edge per orientation: A-B-A)
["A","B",long(null)], ["B","C",1] | … all(p, w > 0), any(p, w > 0)  false, false (list_bool_and: true)
```

So: a null id is a node, and every id comparison is `IS NOT DISTINCT FROM`,
every anti-join `NOT EXISTS`; every edge row is an edge, duplicates included;
an undirected edge is **one** edge in both orientations, so `unique_edges`
forbids walking it back — and that rule spans every edge of the match, fixed
and variable-length together. `cycles=none` gives distinct variables distinct
nodes and makes each variable-length edge a simple path avoiding the pattern's
nodes. A node or edge used whole is a bag **without** its null and
empty-string properties. `graph-shortest-paths` finds the shortest **simple**
path within the range, after the `where` has chosen the eligible ones. Where
Kusto's answer is arbitrary — which node table's row wins for an id in both
(measured both ways), which tied path `output=any` returns, how components are
numbered — any of its answers is right, and tests compare only what is fixed.
Kusto's compile-time type refusals (SEM1019, SEM1079, SEM1006) are run-time
guards here, because the schema carries names and not types: a cast would
match `'1'` with `1`.

A variable-length edge's walk starts only where the `where` lets it. Conjuncts
that read nothing but the path's start node seed it; when only the end node is
constrained, the walk is built backwards from there with its edges still in
pattern order. A top-level `all(p, c)` / `all(inner_nodes(p), c)` stops a
failing prefix, and only the properties the query reads are carried. Each of
these is an **earlier copy** of a test the outer `WHERE` still applies, so it
can drop only walks the outer test drops anyway. That is the whole argument for
exactness, and why nothing else moves: not a conjunct relating two variables,
not one side of an `or`, not `any`. A pattern that nothing constrains still
enumerates every walk in range, and the recursive CTE holds all of them: in
the reported graph, three million walks need more than 1 GB, while the selective
match that used to exhaust that budget now fits in 256 MB without spilling.

What a graph's relations carry is what its consumer can observe: the
properties it reads (a whole element reads all of its kind), and a node
numbering only for `graph-mark-components` and `graph-to-table nodes`. A walk
starts as a zero-length stub at a node; anchored on an edge, a CTE without
statistics estimated the walks as a cross product and DuckDB 1.x hashed the
whole edge relation at every hop. (DuckDB 2.0 hashes a recursive step's edges
once and keeps them across hops, whichever way the walk is anchored.) Neither
change alters a row: a property not carried is one nothing reads, and each
edge's start is exactly one node.

### R26 — `toscalar` is computed **once**, outside any row, from the **first** row
*Trap: `tests/test_toscalar.py`*

`toscalar(T)` is the first column of T's first row — not SQL's scalar
subquery, which wants at most one row and keeps no order. Measured:

```
toscalar(datatable(a:long, b:string)[1,"x", 2,"y"])       1        (first row, first column)
toscalar(datatable(a:long)[3,1,2] | sort by a desc)       3        (the body's order)
toscalar(datatable(x:long)[])                             null of type long
toscalar(datatable(x:string)[])                           ""       (isnull false, strlen 0)
let x = toscalar(range i from 1 to 100000 step 1 | take 1); print x == x     true
toscalar(1), toscalar(c + 1)                              the value, also computed once
```

R22 substitutes a scalar `let` at every use, so a `toscalar` bound by one would
be evaluated once per use if it were rendered inline. It is a `MATERIALIZED`
CTE instead, with exactly one row: in the outermost scope that binds every
table its body reads, so a body read from a `let`'s body and from the query is
still one evaluation, and the same body text there is the same CTE — unless
the body is volatile (R10): `toscalar(print new_guid()) == toscalar(print
new_guid())` is false, two evaluations, while one `toscalar` read twice through
a `let` is one, so such a body is keyed by its node instead of its text. The CTE
also has no outer row: a name the body cannot resolve is SEM0100 in Kusto, and
inline DuckDB would resolve it against the row around the subquery and
correlate, silently. A scalar function's parameter bound to a row value reaching
the body is CRT0018 there, and refused here — inlined, it would bind to a
column of the body's own that shares its name. Kusto's scoping is lexical, so a
`let` name bound twice on the scope stack around an inlined body is refused
rather than chosen.

The value is read as a column of a derived table under the operator, never as a
subquery in place: DuckDB refuses a subquery inside a lambda's body, and the
run-time type dispatch of `gettype`, `tostring` and others puts its operand
there. Its type is known only to DuckDB, so `x in (s)` decides at run time:
membership when `s` is an array (`make_set`, `make_list`, flattened among other
items), typed equality when it is a scalar (`2 in (2.0)` is true), and every
branch reads `s` through `to_json` so that each binds whatever the type is. `=`,
never `IN ((SELECT …))`, which DuckDB plans as a semi-join that runs whatever a
`CASE` around it says. `has_any`/`has_all` take an array's elements the same way.

An unnamed `toscalar` column is `__scalar_` and a random GUID in Kusto — in
`extend`, `project`, `distinct`, `summarize by` and an aggregate's name, and
through `tostring` — so it is refused; `toscalar(…) + 1` is `Column1` and
`sum(i * toscalar(…))` is `sum_`, measured, and are not.

The quiet sibling: scalar `let`s never reached the body of `x in (T | …)` or
`x has_any (T | …)`. That failed to bind — unless the outer row had a column of
the same name, which DuckDB then read: `let k = 2; … | where a in (T | where b >
k)` over a `k` column was every row, where Kusto answers `[3]`.

---

## 5. Tabular operator conventions

| KQL | DuckDB rendering |
|---|---|
| `where P` | `SELECT * FROM prev WHERE <P>` |
| `project a, b=expr` | `SELECT "a", <expr> AS "b" FROM prev` — sets column order |
| `project-away c` | expand to the explicit remaining column list (never `SELECT *`) |
| `project-keep` / `project-reorder` | explicit column list |
| `project-rename new=old` | `SELECT "old" AS "new", …` preserving position |
| `extend c=expr` | `SELECT prev.*, <expr> AS "c"` — **but** if `c` already exists it **replaces** it, so emit the explicit column list |
| `take n` / `limit n` | `LIMIT n` (R10) |
| `top n by X [asc\|desc]` | `ORDER BY <X> <dir> LIMIT n` (R6 default, R10 ties) |
| `sort by X [asc\|desc]` | `ORDER BY <X> <dir>` — always explicit (R6) |
| `distinct a, b` | `SELECT DISTINCT "a","b"` |
| `count` | `SELECT count(*) AS "Count"` |
| `summarize …  by …` | `GROUP BY` (R12 naming, R4 null handling) |
| `join` | R5 — kind-dependent |
| `union [kind=]` | `UNION ALL BY NAME` with an explicit output column list (R15) |
| `mv-expand [kind=] [x =] c [to typeof(T)][, …] [limit N]` | One `UNNEST` per target, written into an explicit column list — see R18 |
| `parse [kind=] E with <pattern>` / `parse-where` | One `regexp_extract` with a named group per column — see R19 |
| `datatable(...)` / `print` / `range` | `VALUES` / `SELECT` / `range()` — self-contained, ideal for corpus tests |

**`union` column unification:** KQL unions produce the **superset** of columns,
filling missing ones with null — unlike SQL `UNION ALL`, which requires matching
arity *and* pairs columns positionally. DuckDB's `UNION ALL BY NAME` does both
halves of that, so branches are emitted as-is and the final projection names the
unified column set in KQL's order. `kind=inner` restricts to common columns.
`union` is **not** deduplicating → `UNION ALL`. Full rules in R15.

**Execution hints are no-ops, and only the ones Kusto takes.** A hint chooses
how a *cluster* runs an operator, not what it answers, and DuckDB is one node,
so honouring one is ignoring it. `join` ignores every `hint.*`; `lookup` takes
`hint.remote` and `hint.strategy` only. `summarize` takes `hint.strategy =
shuffle` — any case, quoted or not, but no other strategy, which Kusto refuses
(SEM0249) — `hint.shufflekey` naming a column that is itself a group key, and a
positive `hint.num_partitions`. Every other parameter on a `summarize` is
refused, though Kusto ignores them there, so a typo is not taken silently.
Measured 2026-10-26; *trap: `tests/test_summarize_hints.py`*.

## 6. Scalar function registry

Function mappings live in a **reviewable data file** (TSV/YAML), not in code — the
`LIFETIMES.tsv` analogue. It generates both the translator's dispatch and the
coverage matrix.

Columns: `kql_name`, `arity`, `kind` (`native` | `template` | `udf` |
`unsupported`), `duckdb`, `rules` (applicable R-IDs), `wave`, `source_url`,
`test_ids`, `notes`.

```tsv
kql_name  arity  kind      duckdb                                    rules    wave  test_ids
strlen    1      native    length({0})                               R11      1     case-strlen-01
toupper   1      native    upper({0})                                         1     case-toupper-01
toint     1      template  TRY_CAST({0} AS INTEGER)                  R1       1     test_parse.py
ago       1      template  (now() - {0})                             R8       1     test_datetime_traps.py
iff       3      template  CASE WHEN {0} THEN {1} ELSE {2} END                1     case-iff-01
contains  2      template  ({0} ILIKE '%' || escape({1}) || '%')      R3       1     test_has_list.py
```

Rules: one row per KQL function; `unsupported` rows are legitimate and drive
`KqlUnsupportedError`; every row cites its doc URL and at least one test.

## 7. UDF policy

A Python UDF is permitted **only** when no correct native or template form exists.
Order of preference: **native → template → UDF → `unsupported`**.

- Register on the connection via `con.create_function(...)`, namespaced `kql_*`,
  **idempotently** (track per connection; never double-register).
- The translator records which UDFs a query needs; only those are registered — a
  query needing none touches none.
- Prefer **Arrow/vectorized** signatures; per-row Python is a last resort.
- Every UDF's docstring must state: why no SQL form exists, its performance
  characteristics, and its R-rule references.
- Candidates: term-boundary matching for `has` (if regex proves insufficient),
  some `parse`/regex extraction, IPv4/CIDR operations, exotic `dynamic`
  manipulation.

## 8. Errors

| Error | Raised when |
|---|---|
| `KqlSyntaxError` | parse failure — include source span |
| `KqlUnsupportedError` | recognized construct we don't translate — include name + span |
| `KqlSchemaError` | unknown table/column, or an identifier collision (R7) |

Never emit SQL that "probably works." Refusing is always better than a silent
wrong answer (principle 5).

## 9. Open items

Five items are genuinely open. The rest are kept, struck through and dated, because
a settled question that vanishes gets re-opened by the next reader — and §10
sends every contributor through §4 before they map anything.

- Whether the emitter builds SQL strings directly or via `sqlglot`
  (`implementation-options.md` Option 2) — deferred; keep the emitter behind a
  narrow interface either way.
- A **top-level** scalar `let` that reads a table column is accepted here and
  refused by Kusto. `let a = tolower(s); T | project r = a` answers SEM0100 on
  the emulator — a top-level `let` is a scalar constant, and `s` is not in scope
  where it is written — while we resolve `s` against whatever table follows.
  Measured 2026-09-19. This is R21's failure in a different clothing: a query
  that runs here and fails in production. Untouched so far because the fix is a
  scope rule, not a mapping, and the same spelling *inside* a function body —
  where the column arrives as a parameter — is legal and common.
- **Regex shorthand classes are Unicode in Kusto and ASCII in RE2.** Measured
  2026-10-25: `extract(@'\d', 0, '٣x')` is `٣`, `'٣' matches regex @'\d'` is
  true, `\w` matches `é`, and `trim_start(@'\s', …)` strips a U+00A0. DuckDB's
  RE2 matches none of them, so every regex function answers differently on
  non-ASCII text, with no error. Kusto's `$` *is* RE2's (end of text, not
  before a final newline), so this is not .NET semantics either; the fix is
  probably a rewrite of `\d` `\w` `\s` and their negations in the literal
  pattern, and it wants its own measurements first.
- **Case-insensitive `has` folds two characters Kusto does not.** Measured
  2026-11-08, folded and over rows: `'\u212a' has 'k'` (the Kelvin sign) and
  `'ſ' has 's'` (the long s) are false in Kusto and true here, because RE2's
  `(?i)` folds both to ASCII — for a literal needle and a run-time one alike
  (`tests/test_runtime_needles.py`). Neither `lower()` nor .NET's invariant
  casing explains both answers, so the rule wants measuring across the scripts
  with case before anything changes; the `has_any (T)` prefilter, which uses
  `lower()`, answers these two the way Kusto does and `has` does not.
- **Kusto's `set_difference` is inconsistent when an array mixes types.**
  Measured 2026-12-02: whether an element is removed depends on how the arrays
  were built and on which evaluator runs, not only on their values. Over rows,
  `[1, "1"]` minus `[1]` keeps the `1` — arrays from `parse_json` of a column or
  from a `datatable` literal alike — and so do `[1, 2]` minus `[1, "z"]` and
  `[1, 1.5]` minus `[1]`; folded, the `1` is removed. Booleans go the other
  way: `[true, "a"]` minus `[true]` keeps the `true` folded and over
  `parse_json` rows, and removes it over `datatable` rows. Arrays built by
  `pack_array` match. `set_union` and `set_intersect` match the same arrays
  every way they were asked. We answer by typed equality throughout, as the
  sibling functions and the documentation do; `tests/test_set_functions.py`
  pins the Kusto answers that differ. Refusing would need the rule, and no
  rule we found predicts it.
- ~~`extend` and `project` name an unnamed expression positionally and never
  after its column.~~ **Settled 2026-10-25:** `extend abs(x)` is named `x` and
  replaces it, and the positional, renaming and aggregate-wrapper rules were
  wrong too. One rule now serves every operator — **R12**, pinned by
  `tests/test_column_naming.py`.
- ~~Null-ordering defaults for `sort` (R6).~~ **Settled 2026-08-05:** KQL treats
  null as the **smallest** value — `sort by x asc` returns null first, `desc`
  returns it last. The emitter had this inverted while its comments asserted the
  opposite as fact. Pinned by `tests/test_column_order_and_null_sort.py`.
- ~~`decimal` precision/scale policy (§2).~~ **Settled:** `DECIMAL(38,9)`
  (`translate/__init__.py`, `TYPE_MAP`). The scale is *why* `todecimal` and
  `parse … : decimal` are refused rather than mapped — DuckDB renders the scale,
  so `1` comes back as `1.000000000`. §2's table says so now instead of pointing
  back here.
- ~~Exact `percentile` algorithm + tolerance (R11).~~ **Settled:**
  `quantile_disc`, because KQL uses nearest-rank rather than linear
  interpolation. Measured per state on the fixture: `disc` matched all 52 groups
  exactly, `cont` was off by up to 39% — a gap the 5% approximate-function
  tolerance would have hidden on smaller inputs (`functions.py`, `percentile`).
- ~~`has` tokenization: regex boundaries vs UDF.~~ **Settled:** regex boundaries,
  in one place — `term_match_sql` (`functions.py`), shared by the binary and list
  forms. No UDF exists, and R3 records the boundary rule that a bare `\b` gets
  wrong (`_` is a term separator in Kusto and a word character in regex).
- ~~`mv-expand` null/empty-array row preservation (R9).~~ **Settled:** measured
  in full and written up as **R18**, including the two edges that do not follow
  from each other — a null is *one* element rather than zero, and an empty array
  contributes no row alone but a null row when zipped against a non-empty one.

## 10. Adding a mapping — checklist

1. Read the **Microsoft doc page** for the construct; note the URL.
2. Check it against §4 — does any R-rule apply? If it's a new divergence, **add a
   rule and a trap test** before implementing.
3. Add the registry row (§6) at the lowest sufficient `kind`.
4. Add corpus cases; generate expectations from the **emulator**, not by hand.
5. **Adversarial pass:** in a fresh context with only the diff, try to break it —
   case sensitivity? nulls? empty input? type coercion? ties? overflow?
6. Implement the whole **family** at once (§5 of the lessons doc), not one
   function at a time.
7. Flip the corpus cases from `xfail` and confirm the coverage matrix moved.
