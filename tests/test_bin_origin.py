"""Trap tests — `bin` of a datetime counts from 0001-01-01, and of a timespan exactly.

Measured on the emulator (2026-12-02), folded and over rows alike: Kusto bins
a datetime from **0001-01-01**, where its ticks start, not from the Unix
epoch. 0001-01-01 is a Monday and 1970-01-01 a Thursday, so a weekly bin starts
on a Monday: `bin(datetime(1970-01-01), 7d)` is 1969-12-29.

**What was wrong.** The translation did the arithmetic on Unix epoch seconds,
under a docstring and a test that both said "KQL bins datetimes from the Unix
epoch". The two origins are 719,162 days apart, so they agree exactly for a
span that divides that — `1d`, `2d`, `1h` — and for nothing else: every `7d`,
`3d`, `14d`, `30d` or `7m` bucket started on the wrong boundary.
`summarize count() by bin(StartTime, 7d)` answered 53 weeks of 2007 where Kusto
answers 52 (`visualization-timechart-01`, a corpus case the sweep had filed as
nondeterministic — see `tests/test_behavior.py::_is_reproducible`). The test
that pinned the origin binned by `1d`, where the two agree.

A timespan went through seconds and a `BIGINT` cast, so `bin(2500ms, 500ms)`
was 2 seconds where Kusto answers 2.5; and a zero or negative span failed to
bind where Kusto answers null.

**And a timespan column was binned as a datetime.** Whether the value is a
timespan was decided from the IR, which cannot tell for a column, so
`bin(Duration, 1d)` over `EndTime - StartTime` answered a 1970 datetime —
silently, because the corpus case that does it (`summarize-operator-03`)
matches no rows. The expression now works for both types, `typeof` choosing
the origin (`test_a_timespan_column_bins_as_a_timespan`).

**Why the obvious fix is wrong.** `time_bucket` without an origin uses
2000-01-03 — a Monday, so it agrees on `7d` and still disagrees on `3d`
(`bin(datetime(2007-03-05 12:34), 3d)` is 2007-03-04; from 2000-01-03,
measured on DuckDB, it is 2007-03-03). The origin is passed explicitly.
"""

from __future__ import annotations

import datetime as dt

import pytest

import duckdb_kql

pytest.importorskip("duckdb")

D = dt.datetime

#: `(datetime, span, Kusto's bin)`, each measured on the emulator.
DATETIMES = [
    ("2007-01-01", "7d", D(2007, 1, 1)),
    ("2007-01-07 23:59", "7d", D(2007, 1, 1)),
    ("2007-01-08", "7d", D(2007, 1, 8)),
    ("1970-01-01", "7d", D(1969, 12, 29)),
    ("1969-07-20 20:17", "7d", D(1969, 7, 14)),
    ("0001-01-01", "7d", D(1, 1, 1)),
    ("0001-01-07", "7d", D(1, 1, 1)),
    ("9999-12-31", "7d", D(9999, 12, 27)),
    ("2007-03-05 12:34", "3d", D(2007, 3, 4)),
    ("2007-03-05 12:34", "5d", D(2007, 3, 1)),
    ("2007-03-05 12:34", "14d", D(2007, 2, 26)),
    ("2007-03-05 12:34", "30d", D(2007, 2, 14)),
    ("2007-03-05 12:34:56.789", "1h", D(2007, 3, 5, 12)),
    ("2007-03-05 12:34:56.789", "90m", D(2007, 3, 5, 12)),
    ("2007-03-05 12:34:56.789", "7m", D(2007, 3, 5, 12, 29)),
    ("2007-01-07 23:59", "7m", D(2007, 1, 7, 23, 53)),
    ("2007-03-05 12:34:56.789", "250ms", D(2007, 3, 5, 12, 34, 56, 750000)),
]


def _one(query: str) -> object:
    ((value,),) = duckdb_kql.kql(duckdb_kql.connect(), query).fetchall()
    return value


@pytest.mark.parametrize(("value", "span", "expected"), DATETIMES)
def test_a_datetime_bins_from_0001(value: str, span: str, expected: dt.datetime) -> None:
    assert _one(f"print bin(datetime({value}), {span})") == expected


@pytest.mark.parametrize(("value", "span", "expected"), DATETIMES)
def test_over_rows_too(value: str, span: str, expected: dt.datetime) -> None:
    query = f"datatable(t:datetime)[datetime({value})] | project bin(t, {span})"
    assert _one(query) == expected


def test_floor_is_bin() -> None:
    assert _one("print floor(datetime(2007-03-05 12:34), 3d)") == D(2007, 3, 4)


@pytest.mark.parametrize("span", ["0d", "-1d", "-7d"])
def test_a_datetime_binned_by_a_span_that_is_not_positive_is_null(span: str) -> None:
    """Measured: null, folded and over rows. It failed to bind."""
    assert _one(f"print bin(datetime(2007-03-05), {span})") is None
    query = f"datatable(t:datetime)[datetime(2007-03-05 12:34)] | project bin(t, {span})"
    assert _one(query) is None


#: `(timespan, span, Kusto's bin)`, each measured on the emulator.
TIMESPANS = [
    ("2500ms", "500ms", dt.timedelta(seconds=2.5)),
    ("2700ms", "1s", dt.timedelta(seconds=2)),
    ("1500ms", "1s", dt.timedelta(seconds=1)),
    ("-90m", "1h", dt.timedelta(hours=-2)),
    ("-1d - 1h", "1d", dt.timedelta(days=-2)),
    ("14d + 3h", "7d", dt.timedelta(days=14)),
    ("90m", "-1h", dt.timedelta(hours=2)),
    ("90m", "0s", None),
]


@pytest.mark.parametrize(("value", "span", "expected"), TIMESPANS)
def test_a_timespan_bins_exactly(value: str, span: str, expected: dt.timedelta | None) -> None:
    assert _one(f"print bin({value}, {span})") == expected


def test_a_timespan_column_bins_as_a_timespan() -> None:
    """Measured: `2.00:00:00`, `2.08:00:00`; `-3.00:00:00`, `-2.15:00:00`."""
    query = (
        "datatable(a:datetime, b:datetime)[datetime(2007-01-01), datetime(2007-01-03 12:00), "
        "datetime(2007-01-03 12:00), datetime(2007-01-01)] "
        "| extend d = b - a | project x = bin(d, 1d), y = bin(d, 7h), t = gettype(bin(d, 1d))"
    )
    rows = duckdb_kql.kql(duckdb_kql.connect(), query).fetchall()
    assert rows == [
        (dt.timedelta(days=2), dt.timedelta(days=2, hours=8), "timespan"),
        (dt.timedelta(days=-3), dt.timedelta(days=-2, hours=-15), "timespan"),
    ]


def test_a_wednesday_and_a_friday_share_a_week() -> None:
    """Measured: one bucket. Thursday-aligned bins split them in two, which is
    how a weekly count came out one row long."""
    query = (
        "datatable(t:datetime)[datetime(2007-01-03), datetime(2007-01-05)] "
        "| summarize count() by bin(t, 7d) | count"
    )
    assert _one(query) == 1
