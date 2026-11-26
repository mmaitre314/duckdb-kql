"""Trap tests — the drift lane skips exactly the cases the acceptance sweep skips.

`tools/regen_expectations.py --check` re-runs every frozen case on a fresh
`:latest` emulator each night and fails on any difference. It skipped a case
only where `is_nondeterministic` sees the cause in the query text — `now()`,
`rand()`, `sample`. The acceptance sweep skipped one more kind, the cases named
in `NONDETERMINISTIC_BY_DATA`, whose data makes them nondeterministic; that list
lived in `tests/test_behavior.py`, where the tool could not import it. So the
drift lane went on comparing a tie-break.

**What was measured** (2026-11-26, `in-cs-operator-04` over the committed
fixture, ten runs on each image). `top 5 by lightning_events` has ALASKA and
NEW YORK at 5 and five states tied at 4 for the other three slots. The pinned
digest `de542bb2…` keeps KENTUCKY/TEXAS/WASHINGTON every time — the frozen
answer. The `:latest` of that day, `5b1bd801…`, keeps MISSOURI/VIRGINIA/
WASHINGTON every time. Each build is stable, and both are right: "Other" is 83
either way. The scheduled Oracle runs of 2026-11-25 and 2026-11-26 failed on it.

**Why the obvious fixes are wrong.**

* Re-freezing on the new build records one build's tie-break as ground truth,
  and the next build that breaks the tie differently fails the lane again.
* Naming the case in a second list in the tool is how this happened: two lists
  of what has no ground truth, and only one of them kept up to date. Both now
  ask `comparison.has_ground_truth`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from duckdb_kql.comparison import NONDETERMINISTIC_BY_DATA, has_ground_truth

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "tests" / "cases" / "docs" / "docs-corpus.json"

#: `in-cs-operator-04` on the emulator `:latest` of 2026-11-26 (`5b1bd801…`).
NEW_BUILD_ROWS = [
    ["Other", 83], ["WASHINGTON", 4], ["VIRGINIA", 4], ["ALASKA", 5],
    ["MISSOURI", 4], ["NEW YORK", 5],
]


def _regen():
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import regen_expectations
    finally:
        sys.path.pop(0)
    return regen_expectations.regen


class _Emulator:
    """Answers every query with *rows*, under the frozen case's columns."""

    def __init__(self, expected: dict[str, Any], rows: list[list[Any]]) -> None:
        self.answer = {**expected, "rows": rows}
        self.asked: list[str] = []

    def query(self, kql: str) -> Any:
        self.asked.append(kql)
        answer = self.answer

        class _Result:
            def to_dict(self) -> dict[str, Any]:
                return answer

        return _Result()


def _case(case_id: str) -> dict[str, Any]:
    cases = json.loads(CORPUS.read_text(encoding="utf-8"))["cases"]
    return next(c for c in cases if c["id"] == case_id)


def _check(tmp_path: Path, case: dict[str, Any], rows: list[list[Any]]) -> tuple[dict, _Emulator]:
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"cases": [case]}), encoding="utf-8")
    emulator = _Emulator(case["expected"], rows)
    report = _regen()(corpus, emulator, include_fixture_cases=True, check=True)
    return report["stats"], emulator


def test_a_tie_broken_differently_is_not_drift(tmp_path: Path) -> None:
    """The failing nightly, replayed: the new build's answer, with the fix."""
    stats, emulator = _check(tmp_path, _case("in-cs-operator-04"), NEW_BUILD_ROWS)
    assert (stats["drifted"], stats["skipped"]) == (0, 1)
    assert emulator.asked == [], "a case with no ground truth is not even run"


def test_the_same_answer_to_a_case_with_one_answer_is_drift(tmp_path: Path) -> None:
    """The skip is keyed on the case, not on a lenient compare: the same query
    and the same answer, under an id the list does not name, still drift."""
    case = {**_case("in-cs-operator-04"), "id": "a-case-with-no-tie"}
    stats, _ = _check(tmp_path, case, NEW_BUILD_ROWS)
    assert stats["drifted"] == 1


def test_the_query_text_half_still_skips(tmp_path: Path) -> None:
    case = {**_case("in-cs-operator-04"), "id": "x", "kql": "print t = now()"}
    stats, _ = _check(tmp_path, case, [["2026-11-26"]])
    assert (stats["drifted"], stats["skipped"]) == (0, 1)


def test_every_listed_case_has_no_ground_truth() -> None:
    for case_id in NONDETERMINISTIC_BY_DATA:
        assert not has_ground_truth(_case(case_id))
