"""Decision outcomes: what completed finding tasks decided, and what became of it."""

from __future__ import annotations

import dataclasses
import datetime

import pytest

from guardrail_hub import lithos_tasks, outcomes
from guardrail_hub.findings import Coverage, Finding
from guardrail_hub.lithos_tasks import alert, decision_log, newest
from guardrail_hub.mcp_answers import recorded
from guardrail_hub.outcomes import Measured, Outcome, tally
from guardrail_hub.triage import Recorded

UTC = datetime.UTC
GREW = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
BEFORE, AFTER = "2026-05-01T00:00:00Z", "2026-07-01T00:00:00Z"
NOW = datetime.datetime(2026, 12, 1, tzinfo=UTC)
RUN = "r|function_complexity|pkg.mod.run"


def _finding(**changes: object) -> Finding:
    base = Finding(
        repo="r", metric="function_complexity", target="pkg.mod.run", path="src/pkg/mod.py",
        module="pkg.mod", value=30, threshold=10, policy="review", status="standing", before=30,
        since_sha="a" * 40, since_date=datetime.date(2026, 6, 1), accepted=False,
        exception_limit=None, trend=(30,), churn=0.0, score=5.0,
        grew_at=GREW,
    )  # fmt: skip
    return dataclasses.replace(base, **changes)  # type: ignore[arg-type]


def _decision(
    task: str = "t-1", verdict: str = "leave", at: str = AFTER, **more: object
) -> Recorded:
    """What a completed task says, as the hub reads it ("" verdict: it names none)."""
    return dataclasses.replace(Recorded(at, verdict=verdict, task=task), **more)  # type: ignore[arg-type]


def _repo(*rows: Finding, state: str = "current", lapsed: tuple[str, ...] = ()) -> Measured:
    cover = Coverage("r", state, at_tip=frozenset(row.key for row in rows))  # type: ignore[arg-type]
    return Measured(cover, {row.key: row for row in rows}, frozenset(lapsed), lambda _metric: 10)


def _one(decision: Recorded, repo: Measured, key: str = RUN) -> Outcome:
    (outcome,) = tally([(key, decision)], {"r": repo}, NOW).outcomes
    return outcome


def test_a_decision_made_about_the_code_as_it_is_stands() -> None:
    outcome = _one(_decision(), _repo(_finding()))

    assert (outcome.repo, outcome.metric, outcome.target) == (
        "r",
        "function_complexity",
        "pkg.mod.run",
    )
    assert (outcome.verdict, outcome.held, outcome.task) == ("leave", "stands", "t-1")


def test_a_finding_that_rose_after_its_decision_grew() -> None:
    assert _one(_decision(at=BEFORE), _repo(_finding())).held == "grew"


def test_a_finding_no_longer_measured_is_resolved() -> None:
    assert _one(_decision(verdict="refactor"), _repo()).held == "resolved"


def test_a_finding_measured_still_and_outside_the_window_has_not_resolved() -> None:
    # A dependency older than the window is at the tip and not among the rows.
    cover = Coverage("r", "current", at_tip=frozenset({RUN}))

    assert _one(_decision(), Measured(cover)).held == "stands"


def test_a_finding_smaller_since_its_task_was_filed_is_smaller() -> None:
    fell = datetime.datetime(2026, 6, 20, tzinfo=UTC)
    decided = _decision(verdict="refactor", filed="2026-06-10T00:00:00Z")

    assert _one(decided, _repo(_finding(fell_at=fell))).held == "smaller"


def test_an_accepted_finding_over_its_exception_s_limit_has_lapsed() -> None:
    accepted = _decision(verdict="accept")

    assert _one(accepted, _repo(_finding(), lapsed=(RUN,))).held == "lapsed"
    assert _one(_decision(), _repo(_finding(), lapsed=(RUN,))).held == "stands"  # a leave


def test_an_accepted_finding_outside_the_window_can_lapse_too() -> None:
    cover = Coverage("r", "current", at_tip=frozenset({RUN}))
    repo = Measured(cover, lapsed=frozenset({RUN}))

    assert _one(_decision(verdict="accept"), repo).held == "lapsed"


def test_a_refactor_the_measurements_never_showed_has_not_landed() -> None:
    since = datetime.datetime(2026, 1, 1, tzinfo=UTC)
    row = _finding(grew_at=None, history_from=since)
    promised = _decision(verdict="refactor", filed="2026-06-10T00:00:00Z")

    assert _one(promised, _repo(row)).held == "not_landed"


def test_a_decision_older_than_the_history_with_another_value_is_unverified() -> None:
    since = datetime.datetime(2026, 9, 1, tzinfo=UTC)
    row = _finding(grew_at=None, history_from=since)

    assert _one(_decision(value=14), _repo(row)).held == "unverified"


def test_an_earlier_decision_about_a_finding_decided_again_is_superseded() -> None:
    log = [(RUN, _decision("t-1", at=BEFORE)), (RUN, _decision("t-2", "accept"))]

    first, second = tally(log, {"r": _repo(_finding())}, NOW).outcomes

    assert (first.held, second.held) == ("superseded", "stands")


@pytest.mark.parametrize("state", ["unmeasured", "invalid"])
def test_a_repo_the_hub_cannot_judge_says_unknown_not_resolved(state: str) -> None:
    assert _one(_decision(), Measured(Coverage("r", state))).held == "unknown"  # type: ignore[arg-type]


def test_an_outcome_that_names_no_decision_is_counted_as_unreadable() -> None:
    log = [
        (RUN, _decision("t-1", "")),
        ("r|function_length|pkg.mod.run", _decision("t-2", "accept")),
    ]

    counted = tally(log, {"r": _repo(_finding())}, NOW)
    (split,) = outcomes.split(counted.outcomes, "repo")

    assert [o.verdict for o in counted.outcomes] == ["unreadable", "accept"]
    assert (split.decided, split.verdicts["unreadable"].count) == (2, 1)
    assert counted.tasks == 2


def test_a_finding_its_task_cannot_decide_is_not_a_decision_about_it() -> None:
    # A size finding's task that lists a private reach decides nothing about the reach.
    reach = "r|private_reach|pkg.mod"

    log = [(reach, _decision(about=RUN)), (RUN, _decision(about=RUN))]

    counted = tally(log, {"r": _repo(_finding())}, NOW)

    assert [o.metric for o in counted.outcomes] == ["function_complexity"]


@pytest.mark.parametrize(
    "key",
    [
        "gone|function_length|a.b",  # a repo the hub does not know
        "r|cyclomatic|a.b",  # a metric it does not measure
        "r||a.b",
        "r|function_length|",
        "r",
    ],
)
def test_a_decision_the_hub_cannot_place_is_left_out_and_counted(key: str) -> None:
    counted = tally([(key, _decision())], {"r": _repo()}, NOW)

    assert (counted.outcomes, counted.left_out) == ((), 1)


def test_a_finding_a_task_lists_twice_is_decided_once() -> None:
    counted = tally([(RUN, _decision()), (RUN, _decision())], {"r": _repo(_finding())}, NOW)

    assert len(counted.outcomes) == 1


def test_a_later_task_that_cannot_decide_a_finding_does_not_supersede_one_that_did() -> None:
    reach = "r|private_reach|pkg.mod"
    row = _finding(metric="private_reach", target="pkg.mod", threshold=None)
    log = [
        (reach, _decision("t-1", about=reach)),
        (reach, _decision("t-2", at="2026-08-01T00:00:00Z", about=RUN)),  # a size task's list
    ]

    (outcome,) = tally(log, {"r": _repo(row)}, NOW).outcomes

    assert (outcome.task, outcome.held) == ("t-1", "stands")


def test_of_two_decisions_completed_together_the_one_filed_later_is_the_newest() -> None:
    first = _decision("t-1", filed="2026-06-01T00:00:00Z")
    second = _decision("t-2", filed="2026-06-02T00:00:00Z")
    repo = {"r": _repo(_finding())}

    for log in ([(RUN, first), (RUN, second)], [(RUN, second), (RUN, first)]):
        held = {o.task: o.held for o in tally(log, repo, NOW).outcomes}
        assert held == {"t-1": "superseded", "t-2": "stands"}


def test_a_repo_behind_its_newest_commit_is_judged_by_what_is_measured() -> None:
    assert _one(_decision(at=BEFORE), _repo(_finding(), state="behind")).held == "grew"


def test_a_refactor_is_not_shown_by_a_repo_the_hub_cannot_judge() -> None:
    # One task, two repos: the unmeasured one's finding is not "gone".
    since = datetime.datetime(2026, 1, 1, tzinfo=UTC)
    promised = _decision(verdict="refactor", filed="2026-06-10T00:00:00Z")
    fleet = {
        "r": _repo(_finding(grew_at=None, history_from=since)),
        "u": Measured(Coverage("u", "unmeasured")),
    }

    here, there = tally([(RUN, promised), ("u|function_length|a.b", promised)], fleet, NOW).outcomes

    assert (here.held, there.held) == ("not_landed", "unknown")


@pytest.mark.parametrize(
    ("value", "band"),
    [
        (8, "under"),
        (10, "under"),
        (12, "marginal"),
        (20, "over"),
        (21, "far_over"),
        (None, "unrated"),
    ],
)
def test_how_far_over_is_what_the_task_recorded_against_the_threshold(
    value: int | None, band: str
) -> None:
    assert _one(_decision(value=value), _repo(_finding())).band == band


def test_a_metric_with_no_threshold_is_unrated() -> None:
    cover = Coverage("r", "current")
    repo = Measured(cover)  # no threshold for any metric

    assert _one(_decision(value=40), repo).band == "unrated"


def test_the_split_counts_verdicts_and_what_became_of_each_per_metric() -> None:
    length = "r|function_length|pkg.mod.run"
    log = [
        (RUN, _decision("t-1", "accept", value=12)),
        (length, _decision("t-1", "accept", value=300)),
        ("r|function_length|pkg.mod.gone", _decision("t-2", "refactor", alert="useful")),
    ]
    repo = _repo(_finding(), _finding(metric="function_length", value=300, threshold=75))

    counted = tally(log, {"r": repo}, NOW)
    by_metric = {s.name: s for s in outcomes.split(counted.outcomes, "metric")}

    longer = by_metric["function_length"]
    assert [s.name for s in outcomes.split(counted.outcomes, "metric")] == [
        "function_length",
        "function_complexity",
    ]  # the most decided first
    assert (longer.decided, longer.small_sample, longer.left_as_is) == (2, True, 0.5)
    assert longer.verdicts["refactor"] == outcomes.VerdictCount(1, {"resolved": 1}, {"unrated": 1})
    assert longer.verdicts["accept"] == outcomes.VerdictCount(1, {"stands": 1}, {"far_over": 1})
    assert longer.verdicts["policy"].count == 0
    assert longer.alerts == {"useful": 1, "unrecorded": 1}
    assert by_metric["function_complexity"].verdicts["accept"].over == {"marginal": 1}
    assert counted.tasks == 2  # one task decided two findings


def test_ten_decided_findings_are_no_longer_a_small_sample() -> None:
    made = [
        dataclasses.replace(_one(_decision(), _repo(_finding())), target=str(n)) for n in range(10)
    ]

    assert outcomes.count("all", made).small_sample is False
    assert outcomes.count("all", made[:9]).small_sample is True


def test_what_did_not_hold_is_listed_newest_first() -> None:
    other = "r|function_complexity|pkg.mod.other"
    log = [
        (RUN, _decision("t-1", at="2026-04-01T00:00:00Z")),
        (other, _decision("t-2", at="2026-05-01T00:00:00Z")),
        ("r|function_complexity|pkg.mod.fine", _decision("t-3")),
    ]
    repo = _repo(_finding(), _finding(target="pkg.mod.other"), _finding(target="pkg.mod.fine"))

    failed = tally(log, {"r": repo}, NOW).not_held

    assert [(o.task, o.held) for o in failed] == [("t-2", "grew"), ("t-1", "grew")]


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        ("decision: refactor\nalert: useful", "useful"),
        ("decision: accept\n- Alert was: justified exception", "justified"),
        ("decision: leave\n**Alert:** `unhelpful`", "unhelpful"),
        ("decision: leave\nalert: useful | justified | unhelpful", ""),  # nothing picked
        ("decision: leave\nalert: usefulness is debatable", ""),
        ("decision: leave\nthe alert: useful", ""),  # prose, not the line
        ("decision: leave", ""),
    ],
)
def test_the_alert_s_worth_is_read_from_a_line_of_its_own(outcome: str, said: str) -> None:
    assert alert(outcome) == said


def test_the_log_holds_every_completed_task_once_per_finding_it_is_about() -> None:
    other = "r|function_length|pkg.mod.run"
    payload = {
        "tasks": [
            {
                "id": "t-1",
                "outcome": "decision: accept\nalert: justified",
                "resolved_at": AFTER,
                "created_at": BEFORE,
                "metadata": {
                    "guardrail_finding": RUN,
                    "guardrail_covers": [other, RUN, other],  # listed again: still once
                    "guardrail_values": {RUN: 30, other: 200},
                },
            },
            {
                "id": "t-0",
                "outcome": "",
                "resolved_at": BEFORE,
                "metadata": {"guardrail_finding": RUN},
            },
            {"id": "", "metadata": {"guardrail_finding": RUN}},  # malformed: skipped
        ]
    }

    log = decision_log(payload)

    assert [(key, d.id, d.value, d.verdict, d.alert) for key, d in log] == [
        (RUN, "t-1", 30, "accept", "justified"),
        (other, "t-1", 200, "accept", "justified"),
        (RUN, "t-0", None, "", ""),
    ]
    assert recorded(log[0][1]) == Recorded(AFTER, 30, RUN, "accept", BEFORE, "t-1", "justified")
    assert newest(log)[RUN].id == "t-1"
    assert newest(reversed(log))[RUN].id == "t-1"


def test_the_words_counted_are_the_words_read_from_an_outcome() -> None:
    assert outcomes.VERDICTS == lithos_tasks.VERDICTS
    assert outcomes.ALERTS == lithos_tasks.ALERTS
