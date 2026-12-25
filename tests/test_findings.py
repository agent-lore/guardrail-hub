"""Findings over time, from synthetic per-commit measurements (no git, no analyzer)."""

from __future__ import annotations

import dataclasses
import datetime
from typing import Any

from guardrail_hub import findings, triage
from guardrail_hub.findings import BoardRepo, attention_board, build_history, repo_findings
from guardrail_hub.models import ModuleHotspot
from guardrail_hub.review import engine

TODAY = datetime.date(2026, 12, 20)


def ago(days: int) -> datetime.date:
    return TODAY - datetime.timedelta(days=days)


def measured(
    complexity: dict[str, int],
    edges: tuple[tuple[str, str], ...] = (),
    exceptions: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """One commit's metrics: functions by complexity, dependencies, exceptions."""
    review = engine().policy_config({"review": {}})
    review["exceptions"] = list(exceptions)
    return {
        "functions": {
            name: {
                "complexity": cx,
                "length": 10,
                "path": f"src/{name.rsplit('.', 1)[0].replace('.', '/')}.py",
                "module": name.rsplit(".", 1)[0],
            }
            for name, cx in complexity.items()
        },
        "modules": {},
        "graph": {"edges": [{"source": s, "target": t, "imports": []} for s, t in edges]},
        "review": review,
    }


def history(*commits: tuple[datetime.date, dict[str, Any]]) -> findings.FindingHistory:
    by_sha = {f"{i:040x}": metrics for i, (_, metrics) in enumerate(commits)}
    shas = [(f"{i:040x}", date) for i, (date, _) in enumerate(commits)]
    built = build_history("repo", shas, by_sha.get)
    assert built is not None
    return built


def by_target(rows: list[findings.Finding]) -> dict[str, findings.Finding]:
    return {f.target: f for f in rows}


def test_a_finding_that_appeared_in_the_window_is_new_and_dated_by_its_commit() -> None:
    h = history(
        (ago(60), measured({"pkg.a.run": 5})),
        (ago(10), measured({"pkg.a.run": 12})),
        (ago(2), measured({"pkg.a.run": 12})),
    )

    found = by_target(repo_findings(h, 30, TODAY, {}))["pkg.a.run"]

    assert (found.status, found.value, found.threshold, found.before) == ("new", 12, 10, None)
    assert (found.since_sha, found.since_date) == (h.commits[1][0], ago(10))
    assert found.trend == (None, 12, 12)
    assert found.path == "src/pkg/a.py" and found.module == "pkg.a"


def test_a_shorter_window_sees_the_same_finding_as_standing() -> None:
    h = history((ago(60), measured({"pkg.a.run": 5})), (ago(10), measured({"pkg.a.run": 12})))

    found = by_target(repo_findings(h, 7, TODAY, {}))["pkg.a.run"]

    assert found.status == "standing"
    assert found.since_date == ago(10)  # first seen, whatever the window


def test_growth_past_the_window_start_is_worsened_from_the_first_rise() -> None:
    h = history(
        (ago(100), measured({"pkg.a.run": 12})),
        (ago(20), measured({"pkg.a.run": 12})),
        (ago(5), measured({"pkg.a.run": 15})),
    )

    found = by_target(repo_findings(h, 30, TODAY, {}))["pkg.a.run"]

    assert (found.status, found.before, found.value) == ("worsened", 12, 15)
    assert found.since_date == ago(5)


def test_a_resolved_finding_is_not_listed() -> None:
    h = history((ago(40), measured({"pkg.a.run": 12})), (ago(1), measured({"pkg.a.run": 4})))

    assert repo_findings(h, 30, TODAY, {}) == []


def test_window_longer_than_history_starts_at_the_first_measured_commit() -> None:
    h = history(
        (ago(10), measured({"pkg.a.run": 12})),
        (ago(1), measured({"pkg.a.run": 12, "pkg.b.go": 14})),
    )

    rows = by_target(repo_findings(h, 180, TODAY, {}))

    assert rows["pkg.a.run"].status == "standing"  # present at the first commit
    assert rows["pkg.b.go"].status == "new"


def test_tip_policy_judges_every_commit_so_a_threshold_change_is_not_a_finding() -> None:
    old = measured({"pkg.a.run": 12})
    old["review"]["limits"] = {**old["review"]["limits"], "function_complexity": 15}
    h = history((ago(40), old), (ago(1), measured({"pkg.a.run": 12})))

    # the tip's threshold (10) applies to both commits: present all along
    assert by_target(repo_findings(h, 30, TODAY, {}))["pkg.a.run"].status == "standing"


def test_a_new_dependency_is_a_finding_but_an_old_one_is_the_architecture() -> None:
    h = history(
        (ago(40), measured({}, edges=(("Web", "Core"),))),
        (ago(3), measured({}, edges=(("Web", "Core"), ("Web", "Store")))),
    )

    rows = repo_findings(h, 30, TODAY, {})

    assert [(f.target, f.status, f.value) for f in rows] == [("Web -> Store", "new", None)]


def test_a_dependency_older_than_the_window_is_not_a_refactor_that_landed() -> None:
    # One task decided two new dependencies as a refactor, 19 days ago. Neither
    # went away, and the older of the two is older than a 30-day window.
    core, store, cache = ("Web", "Core"), ("Web", "Store"), ("Web", "Cache")
    commits = [
        (ago(60), measured({}, edges=(core,))),
        (ago(40), measured({}, edges=(core, store))),
        (ago(22), measured({}, edges=(core, store, cache))),
    ]
    filed = datetime.datetime.combine(ago(20), datetime.time(), datetime.UTC)
    done = filed + datetime.timedelta(days=1)
    task = triage.Recorded(done.isoformat(), verdict="refactor", filed=filed.isoformat(), task="t")
    edge = engine().EDGE_METRIC
    decided = {f"repo|{edge}|Web -> {name}": task for name in ("Store", "Cache")}
    now = datetime.datetime.combine(TODAY, datetime.time(), datetime.UTC)

    def bands(h: findings.FindingHistory, days: int) -> list[str]:
        rows = repo_findings(h, days, TODAY, {})
        at_tip = findings.coverage("repo", h).at_tip
        return [c.band for c in triage.cluster_findings(rows, decided, now, at_tip=at_tip)]

    unmerged = history(*commits)
    merged = history(*commits, (ago(1), measured({}, edges=(core, cache))))

    assert [len(repo_findings(unmerged, days, TODAY, {})) for days in (90, 30)] == [2, 1]
    assert bands(unmerged, 90) == bands(unmerged, 30) == ["act"]
    # Taking the older dependency out is the refactor: the task landed, in either window.
    assert bands(merged, 90) == bands(merged, 30) == ["decided"]


def ratchets(
    component_cycles: tuple[tuple[str, ...], ...] = (),
    module_cycles: tuple[tuple[str, ...], ...] = (),
    reaches: tuple[tuple[str, str, int], ...] = (),
    test_reaches: tuple[tuple[str, str, int], ...] = (),
) -> dict[str, Any]:
    """One commit's metrics: its cycles, and its private reaches as (from, into, count)."""

    def rows(found: tuple[tuple[str, str, int], ...]) -> list[dict[str, Any]]:
        return [
            {"from": source, "into": into, "name": f"{into}._private", "count": count}
            for source, into, count in found
        ]

    metrics = measured({})
    metrics["graph"] |= {
        "component_cycles": [list(c) for c in component_cycles],
        "module_cycles": [list(c) for c in module_cycles],
    }
    metrics["seams"] = {
        "cross_module_private_reaches": rows(reaches),
        "tests_private_reaches": rows(test_reaches),
    }
    metrics["modules"] = {
        into: {"path": f"src/{into.replace('.', '/')}.py"} for _, into, _ in reaches + test_reaches
    }
    return metrics


def test_a_cycle_is_a_finding_for_as_long_as_it_stands() -> None:
    h = history(
        (ago(200), ratchets(component_cycles=(("Common", "Config"),))),
        (
            ago(3),
            ratchets(
                component_cycles=(("Common", "Config"),),
                module_cycles=(("pkg.a", "pkg.b", "pkg.c"),),
            ),
        ),
    )

    rows = by_target(repo_findings(h, 30, TODAY, {"pkg.b": 4.0}))

    # Unlike an old dependency, an old cycle is still the question: a ratchet only holds it.
    standing, new = rows["Common + Config"], rows["pkg.a + pkg.b + pkg.c"]
    assert (standing.metric, standing.status, standing.value) == ("component_cycle", "standing", 2)
    assert (new.metric, new.status, new.value) == ("module_cycle", "new", 3)
    assert (standing.threshold, standing.policy, standing.accepted) == (None, "invariant", False)
    assert new.churn == 4.0  # as busy as its busiest module


def test_a_cycle_that_takes_in_another_module_is_a_new_cycle() -> None:
    h = history(
        (ago(40), ratchets(module_cycles=(("pkg.a", "pkg.b"),))),
        (ago(3), ratchets(module_cycles=(("pkg.a", "pkg.b", "pkg.c"),))),
    )

    rows = repo_findings(h, 30, TODAY, {})

    assert [(f.target, f.status) for f in rows] == [("pkg.a + pkg.b + pkg.c", "new")]


def test_private_reaches_are_one_finding_per_module_reached_into() -> None:
    before = ratchets(
        reaches=(("pkg.api", "pkg.store", 1),),
        test_reaches=(("tests/test_store.py", "pkg.store", 2),),
    )
    after = ratchets(
        reaches=(("pkg.api", "pkg.store", 1), ("pkg.cli", "pkg.store", 2)),
        test_reaches=(("tests/test_store.py", "pkg.store", 2), ("tests/test_api.py", "pkg.api", 1)),
    )
    h = history((ago(40), before), (ago(3), after))

    rows = {(f.metric, f.target): f for f in repo_findings(h, 30, TODAY, {})}

    # Three places reach into pkg.store: one decision about its interface, in its file.
    reach = rows[("private_reach", "pkg.store")]
    assert (reach.value, reach.before, reach.status) == (3, 1, "worsened")
    assert (reach.path, reach.module) == ("src/pkg/store.py", "pkg.store")
    assert rows[("tests_private_import", "pkg.store")].status == "standing"
    assert rows[("tests_private_import", "pkg.api")].status == "new"
    assert reach.policy == "review"  # the budget's own policy; no budget declared here


def test_a_ratchet_finding_ranks_by_what_it_is_not_by_a_threshold_it_does_not_have() -> None:
    tip = ratchets(
        component_cycles=(("A", "B", "C"),),
        reaches=(("pkg.api", "pkg.store", 3),),
        test_reaches=(("tests/test_cache.py", "pkg.cache", 3),),
    )
    tip["functions"] = measured({"pkg.big.run": 20})["functions"]
    h = history((ago(200), tip), (ago(100), tip))

    rows = repo_findings(h, 30, TODAY, {})

    ranked = [f.metric for f in sorted(rows, key=lambda f: -f.score)]
    # A cycle of three ranks like a function three times over; the same number of
    # reaches counts for more from the source than from the tests.
    assert ranked == [
        "component_cycle",
        "private_reach",
        "function_complexity",
        "tests_private_import",
    ]


def test_a_finding_remembers_when_its_value_last_rose() -> None:
    h = history(
        (ago(90), measured({"pkg.a.run": 12, "pkg.a.steady": 11})),
        (ago(40), measured({"pkg.a.run": 14, "pkg.a.steady": 11})),
        (ago(20), measured({"pkg.a.run": 13, "pkg.a.steady": 11, "pkg.a.late": 20})),
        (ago(2), measured({"pkg.a.run": 13, "pkg.a.steady": 11, "pkg.a.late": 20})),
    )

    found = by_target(repo_findings(h, 30, TODAY, {}))

    grew = {target: f.grew_at.date() if f.grew_at else None for target, f in found.items()}
    assert grew == {
        "pkg.a.run": ago(40),  # the later drop is not a rise
        "pkg.a.steady": None,  # there from the first commit kept, and flat since
        "pkg.a.late": ago(20),
    }
    # And when it last got smaller while staying a finding: where a refactor shows.
    fell = {target: f.fell_at.date() if f.fell_at else None for target, f in found.items()}
    assert fell == {"pkg.a.run": ago(20), "pkg.a.steady": None, "pkg.a.late": None}
    # Going away counts as a fall: under its threshold at one commit, back at the next.
    back = history(
        (ago(90), measured({"pkg.a.run": 14})),
        (ago(40), measured({"pkg.a.steady": 11})),
        (ago(2), measured({"pkg.a.run": 12, "pkg.a.steady": 11})),
    )
    returned = by_target(repo_findings(back, 30, TODAY, {}))["pkg.a.run"]
    assert returned.fell_at is not None and returned.fell_at.date() == ago(40)
    # Only the day is known here, so the end of it is used: a decision recorded
    # that day does not count as made since.
    assert found["pkg.a.late"].grew_at == datetime.datetime.combine(
        ago(20), datetime.time.max, datetime.UTC
    )


def test_history_sliding_past_a_flat_finding_never_reads_as_growth() -> None:
    points = [(ago(days), measured({"pkg.a.run": 12})) for days in (60, 40, 20)]

    whole = by_target(repo_findings(history(*points), 30, TODAY, {}))["pkg.a.run"]
    slid = by_target(repo_findings(history(*points[1:]), 30, TODAY, {}))["pkg.a.run"]

    # The first commit kept is not when it grew, wherever the window starts.
    assert whole.grew_at is None and slid.grew_at is None
    # How far back the hub can vouch for that moves with the window.
    assert whole.history_from == datetime.datetime.combine(ago(60), datetime.time.max, datetime.UTC)
    assert slid.history_from == datetime.datetime.combine(ago(40), datetime.time.max, datetime.UTC)


def _decided_then(*days: tuple[int, int], decided_days_ago: int, value: int | None) -> list[str]:
    """The decision's state as the history is cut shorter from the old end."""
    points = [(ago(when), measured({"pkg.a.run": measure})) for when, measure in days]
    stamp = f"{ago(decided_days_ago).isoformat()}T09:00:00+00:00"
    decided = {"repo|function_complexity|pkg.a.run": triage.Recorded(stamp, value)}
    states = []
    for kept in range(len(points)):
        (found,) = repo_findings(history(*points[kept:]), 30, TODAY, {})
        states.append(triage.decision_state(found, decided))
    return states


def test_a_finding_that_grew_after_its_decision_stays_open_as_the_history_slides() -> None:
    grew = ((80, 14), (60, 20), (40, 20), (20, 20))  # decided at 14, 70 days ago
    out_of_view = ["grew", *["unverified"] * 3]

    # Once the rise scrolls out of view the hub cannot tell, and never says "stands".
    assert _decided_then(*grew, decided_days_ago=70, value=14) == out_of_view
    assert _decided_then(*grew, decided_days_ago=70, value=None) == out_of_view
    # Only the tip measured (a backfill in progress) is the same question.
    assert _decided_then((20, 20), decided_days_ago=70, value=14) == ["unverified"]
    assert _decided_then((20, 20), decided_days_ago=70, value=None) == ["unverified"]


def test_a_flat_finding_keeps_its_decision_as_the_history_slides() -> None:
    flat = ((80, 14), (60, 14), (40, 14), (20, 14))

    assert _decided_then(*flat, decided_days_ago=70, value=14) == ["stands"] * 4
    # An older task recorded no value: it stands while the history reaches back to it.
    assert _decided_then(*flat, decided_days_ago=70, value=None) == ["stands", *["unverified"] * 3]


def test_a_refactored_function_that_grows_back_is_not_hidden_by_its_task() -> None:
    # Drafted at 20, refactored 60 days ago, task completed 50 days ago, grown back since.
    back_as_new = ((80, 20), (60, 8), (40, 16), (20, 16))  # 8 is under the threshold: gone
    back_as_worse = ((80, 20), (60, 13), (40, 16), (20, 16))
    seen_then_not = ["grew", "grew", "unverified", "unverified"]

    for regrown in (back_as_new, back_as_worse):
        # The draft's 20 is more than today's 16, and proves nothing about growth since.
        assert _decided_then(*regrown, decided_days_ago=50, value=20) == seen_then_not
        # Corrected to the refactored value or not recorded at all, the answer is the same.
        assert _decided_then(*regrown, decided_days_ago=50, value=None) == seen_then_not
    assert _decided_then(*back_as_worse, decided_days_ago=50, value=13) == seen_then_not


def test_a_rise_before_the_decision_never_reads_as_growth_after_it() -> None:
    # Drafted at 14, grown to 20 while the task was open, completed at 20, 50 days ago.
    rose_first = ((80, 14), (60, 20), (40, 20), (20, 20))

    # The draft's value is stale: beyond the history that is "cannot tell", not "grew".
    assert _decided_then(*rose_first, decided_days_ago=50, value=14) == [
        "stands",
        "stands",
        "unverified",
        "unverified",
    ]
    # Corrected when the task was completed, it vouches however much history is kept.
    assert _decided_then(*rose_first, decided_days_ago=50, value=20) == ["stands"] * 4


def test_the_commit_s_own_timestamp_dates_a_rise_when_the_store_supplies_it() -> None:
    commits = [(f"{i:040x}", ago(days)) for i, days in enumerate((30, 10))]
    by_sha = dict(
        zip(
            (sha for sha, _ in commits),
            (measured({"pkg.a.run": 5}), measured({"pkg.a.run": 12})),
            strict=True,
        )
    )
    stamp = f"{ago(10).isoformat()}T16:20:00+02:00"

    h = build_history("repo", commits, by_sha.get, {commits[1][0]: stamp})
    assert h is not None
    (found,) = repo_findings(h, 30, TODAY, {})

    assert found.grew_at == datetime.datetime.fromisoformat(stamp).astimezone(datetime.UTC)


def _exception(target: str, limit: int | None, metric: str = "function_complexity") -> dict:
    exc = {"metric": metric, "target": target, "reason": "kept whole", "review": "PR #1"}
    return {**exc, "file": f"{target}.toml", **({"limit": limit} if limit is not None else {})}


def test_exception_states_lapsed_near_limit_retired_and_unused_headroom() -> None:
    tip = measured(
        {"pkg.lapsed": 15, "pkg.near": 19, "pkg.quiet": 11, "pkg.fine": 16, "pkg.fixed": 9},
        exceptions=(
            _exception("pkg.lapsed", 13),
            _exception("pkg.near", 20),
            _exception("pkg.quiet", 20),
            _exception("pkg.fine", 20),
            _exception("pkg.fixed", 20),
            _exception("pkg.gone", 20),
        ),
    )

    reviews = {r.target: r.state for r in findings.exception_reviews(history((ago(1), tip)))}

    assert reviews == {
        "pkg.lapsed": "lapsed",
        "pkg.near": "near_limit",
        "pkg.quiet": "unused_headroom",
        "pkg.fixed": "retired",  # under its threshold: the exception is not needed
        "pkg.gone": "retired",  # the function no longer exists
    }  # pkg.fine (16 of 20) needs nothing


def test_the_hub_and_the_pull_request_report_agree_on_which_limits_to_lower() -> None:
    values = {f"pkg.f{value}": value for value in range(11, 21)}
    tip = measured(values, exceptions=tuple(_exception(name, 20) for name in values))

    hub = {
        r.target
        for r in findings.exception_reviews(history((ago(1), tip)))
        if r.state == "unused_headroom"
    }
    report = engine().report(tip, tip)["suggestions"]
    kit = {name for name in values if any(f"for {name} to " in line for line in report)}

    assert hub == kit == {f"pkg.f{value}" for value in range(11, 16)}
    # The limit either of them names is one neither then asks to change.
    assert all(
        engine().exception_state(value, findings.suggested_limit(value), 10) is None
        for value in values.values()
    )


def test_a_limit_with_nothing_lower_to_suggest_needs_no_decision_on_either_side() -> None:
    # With a threshold of 2, a value of 3 against a limit of 4 is exactly 75%,
    # and the limit the rule would name is 4 again.
    tip = measured({"pkg.small": 3}, exceptions=(_exception("pkg.small", 4),))
    tip["review"]["limits"]["function_complexity"] = 2

    reviews = findings.exception_reviews(history((ago(1), tip)))

    assert [r.state for r in reviews] == []
    assert engine().report(tip, tip)["suggestions"] == []


def test_board_ranks_by_how_far_over_and_how_busy_and_ranks_accepted_lower() -> None:
    h = history(
        (ago(40), measured({})),
        (
            ago(2),
            measured(
                {"pkg.quiet.big": 30, "pkg.busy.small": 12, "pkg.ok.big": 30},
                exceptions=(_exception("pkg.ok.big", 40),),
            ),
        ),
    )
    hot = ModuleHotspot(
        module="pkg.busy",
        component="C",
        churn=500.0,
        commits=9,
        sloc=10,
        max_complexity=12,
        score=1.0,
    )

    board = attention_board([BoardRepo("repo", h, [hot]), BoardRepo("empty", None, [])], 30, TODAY)

    # 1.2x but in the busiest module, then 3x in a quiet one; accepted ranks last
    assert [f.target for f in board.new_or_worse] == [
        "pkg.busy.small",
        "pkg.quiet.big",
        "pkg.ok.big",
    ]
    assert board.unmeasured == ("empty",)
    assert [h.hotspot.module for h in board.hotspots] == ["pkg.busy"]
    churned = by_target(list(board.new_or_worse))["pkg.busy.small"]
    assert churned.churn == 500.0 and churned.score > 1.0


def test_the_board_ranks_findings_by_the_churn_of_the_commit_they_describe() -> None:
    h = history((ago(40), measured({})), (ago(2), measured({"pkg.busy.small": 12})))

    def busy(churn: float) -> ModuleHotspot:
        return ModuleHotspot(
            module="pkg.busy",
            component="C",
            churn=churn,
            commits=9,
            sloc=10,
            max_complexity=12,
            score=1.0,
        )

    # The branch has moved on since the commit the findings describe.
    board = attention_board([BoardRepo("repo", h, [busy(500.0)], [busy(100.0)])], 30, TODAY)

    (finding,) = board.new_or_worse
    assert finding.churn == 100.0
    assert [hot.hotspot.churn for hot in board.hotspots] == [500.0]


def test_offenders_are_unaccepted_standing_findings() -> None:
    h = history(
        (
            ago(200),
            measured({"pkg.old": 30, "pkg.kept": 30}, exceptions=(_exception("pkg.kept", 40),)),
        ),
        (
            ago(1),
            measured({"pkg.old": 30, "pkg.kept": 30}, exceptions=(_exception("pkg.kept", 40),)),
        ),
    )

    board = attention_board([BoardRepo("repo", h, [])], 30, TODAY)

    assert [f.target for f in board.offenders] == ["pkg.old"]
    assert board.new_or_worse == ()


def test_build_history_is_none_until_something_is_measured() -> None:
    assert build_history("repo", [("a" * 40, TODAY)], lambda sha: None) is None


def test_finding_key_and_over_ratio() -> None:
    h = history((ago(40), measured({})), (ago(1), measured({"pkg.a.run": 15})))

    found = repo_findings(h, 30, TODAY, {})[0]

    assert found.key == "repo|function_complexity|pkg.a.run"
    assert found.over == 1.5


def _scoped(metrics: dict[str, Any], source_root: str) -> dict[str, Any]:
    return {
        **metrics,
        "measurement": {
            "definitions": {"complexity": 1},
            "language": "python",
            "scope": {"source_root": source_root},
            "tools": {},
        },
    }


def test_a_scope_change_restarts_history_instead_of_crediting_the_config_commit() -> None:
    h = history(
        (ago(60), _scoped(measured({}), "src/old")),
        (ago(20), _scoped(measured({"pkg.a.run": 14}), "src/new")),  # same code, new tree
        (ago(2), _scoped(measured({"pkg.a.run": 14}), "src/new")),
    )

    assert h.boundary == h.commits[0][0]
    assert len(h.commits) == 2  # the old scope is not compared with the new one
    assert by_target(repo_findings(h, 30, TODAY, {}))["pkg.a.run"].status == "standing"


def test_a_domain_list_edit_is_not_a_scope_boundary() -> None:
    old = _scoped(measured({}), "src/pkg")
    new = _scoped(measured({"pkg.a.run": 14}), "src/pkg")
    scope = {**new["measurement"]["scope"], "domain": {"include_modules": ["x"]}}
    new["measurement"] = {**new["measurement"], "scope": scope}

    h = history((ago(60), old), (ago(2), new))

    assert h.boundary == ""
    assert by_target(repo_findings(h, 30, TODAY, {}))["pkg.a.run"].status == "new"


def test_history_knows_when_its_newest_commit_is_not_measured() -> None:
    tip = measured({"pkg.a.run": 14})
    shas = [("a" * 40, ago(5)), ("b" * 40, ago(1))]

    behind = build_history("repo", shas, {"a" * 40: tip}.get)
    current = build_history("repo", shas[:1], {"a" * 40: tip}.get)

    assert behind is not None and current is not None
    assert (behind.head, behind.current, current.current) == ("b" * 40, False, True)
    board = attention_board([BoardRepo("repo", behind, [])], 30, TODAY)
    assert board.behind == ("repo",)
    assert [f.target for f in board.offenders] == ["pkg.a.run"]  # still shown, flagged as behind


def test_a_malformed_policy_becomes_a_per_repo_error() -> None:
    bad = measured({"pkg.a.run": 14})
    bad["review"]["limits"] = {**bad["review"]["limits"], "function_length": "75"}
    good = history((ago(2), measured({"pkg.b": 14})))

    h = history((ago(2), bad))
    board = attention_board([BoardRepo("bad", h, []), BoardRepo("good", good, [])], 30, TODAY)

    assert "Invalid threshold" in h.error and h.values == {}
    assert [name for name, _ in board.errors] == ["bad"]
    assert [f.target for f in board.offenders] == ["pkg.b"]  # the other repo is unaffected


def test_what_is_measured_includes_a_dependency_no_window_shows() -> None:
    core, store = ("Web", "Core"), ("Web", "Store")
    h = history(
        (ago(400), measured({}, edges=(core, store))), (ago(2), measured({}, edges=(core, store)))
    )
    asked = {(engine().EDGE_METRIC, "Web -> Core"), (engine().EDGE_METRIC, "Web -> Gone")}

    assert repo_findings(h, 180, TODAY, {}) == []
    (old,) = findings.measured_findings(h, TODAY, asked)  # only what was asked for
    assert (old.metric, old.target, old.status) == (engine().EDGE_METRIC, "Web -> Core", "standing")


def _at_noon(days_ago: int) -> datetime.datetime:
    return datetime.datetime.combine(ago(days_ago), datetime.time(12), datetime.UTC)


def _timed(h: findings.FindingHistory, *days_ago: int) -> findings.FindingHistory:
    """``h`` with a time of day known for each commit: noon, that many days ago."""
    stamps = {
        sha: _at_noon(days).isoformat() for (sha, _), days in zip(h.commits, days_ago, strict=True)
    }
    return dataclasses.replace(h, times=stamps)


def test_smaller_compares_the_tip_with_the_last_commit_before_a_moment() -> None:
    h = history(
        (ago(40), measured({"pkg.a.run": 15})),
        (ago(30), measured({"pkg.a.run": 22})),
        (ago(20), measured({"pkg.a.run": 18})),
    )
    smaller = findings.smaller_since(h)

    assert smaller("function_complexity", "pkg.a.run", _at_noon(25))  # 22 then, 18 now
    assert not smaller("function_complexity", "pkg.a.run", _at_noon(35))  # 15 then
    # Before the history starts there is nothing to compare with.
    assert not smaller("function_complexity", "pkg.a.run", _at_noon(50))
    assert not smaller("function_complexity", "pkg.a.gone", _at_noon(25))


def test_a_commit_carrying_an_older_time_is_not_taken_for_the_baseline() -> None:
    # The third commit follows the second on the mainline and keeps a time from before both.
    values = (10, 15, 15, 12)
    h = history(*((ago(40 - i), measured({"pkg.a.run": v})) for i, v in enumerate(values)))
    h = _timed(h, 40, 30, 45, 20)

    # Filed between the first two: the baseline is the first (10), and 12 is no smaller.
    assert not findings.smaller_since(h)("function_complexity", "pkg.a.run", _at_noon(35))


def test_a_commit_known_only_by_the_day_of_the_moment_leaves_no_sure_baseline() -> None:
    h = history(
        (ago(40), measured({"pkg.a.run": 20})),
        (ago(30), measured({"pkg.a.run": 12})),  # made that day, before or after noon
        (ago(20), measured({"pkg.a.run": 15})),
    )

    assert not findings.smaller_since(h)("function_complexity", "pkg.a.run", _at_noon(30))
    assert findings.smaller_since(_timed(h, 40, 30, 20))(
        "function_complexity", "pkg.a.run", _at_noon(30) - datetime.timedelta(hours=1)
    )


# ── A history that is only partly measured ─────────────────────────────


def _partly(
    commits: list[tuple[datetime.date, dict[str, Any]]], measured: set[int]
) -> findings.FindingHistory:
    """The history of ``commits`` when only those at the ``measured`` indexes are."""
    shas = [(f"{i:040x}", date) for i, (date, _) in enumerate(commits)]
    known = {f"{i:040x}": commits[i][1] for i in measured}
    built = build_history("repo", shas, known.get)
    assert built is not None
    return built


def test_a_commit_not_measured_yet_is_left_out_not_read_as_no_finding() -> None:
    commits = [
        (ago(60), measured({"pkg.a.run": 12})),
        (ago(20), measured({"pkg.a.run": 12})),  # the pass has not reached this one
        (ago(2), measured({"pkg.a.run": 12})),
    ]

    found = by_target(repo_findings(_partly(commits, {0, 2}), 30, TODAY, {}))["pkg.a.run"]

    # Had the gap counted as "no finding then", this would be new, and dated two days ago.
    assert (found.status, found.trend, found.since_date) == ("standing", (12, 12), ago(60))
    assert found.grew_at is None


def test_a_finding_older_than_what_is_measured_so_far_reads_standing_and_says_how_far_back() -> (
    None
):
    # It appeared ten days ago, inside the window; only the newest commit is measured.
    commits = [
        (ago(60), measured({"pkg.a.run": 5})),
        (ago(10), measured({"pkg.a.run": 12})),
        (ago(2), measured({"pkg.a.run": 12})),
    ]
    partly, whole = _partly(commits, {2}), _partly(commits, {0, 1, 2})

    early = by_target(repo_findings(partly, 30, TODAY, {}))["pkg.a.run"]
    late = by_target(repo_findings(whole, 30, TODAY, {}))["pkg.a.run"]

    assert (late.status, late.since_date) == ("new", ago(10))
    # Not known yet, and the row says where its knowledge starts: nothing before two days ago.
    assert (early.status, early.since_date, early.grew_at) == ("standing", ago(2), None)
    assert early.history_from is not None and early.history_from.date() == ago(2)
    # The repo's coverage is what says this is temporary.
    waiting = findings.coverage("repo", dataclasses.replace(partly, pending=2))
    assert waiting.current and not waiting.complete
    assert "2 mainline commits still to measure" in waiting.provisional()
    settled = findings.coverage("repo", whole)
    assert settled.complete and settled.provisional() == ""


def test_a_dependency_added_in_the_window_is_missing_until_its_history_is_measured() -> None:
    # Why a repo whose history is still being measured is not a complete
    # answer: a standing dependency is the architecture and is not listed,
    # and with no older commit measured a new one reads as standing.
    commits = [(ago(60), measured({})), (ago(10), measured({}, edges=(("Api", "Store"),)))]
    partly, whole = _partly(commits, {1}), _partly(commits, {0, 1})

    early = repo_findings(partly, 30, TODAY, {})
    late = repo_findings(whole, 30, TODAY, {})

    assert [(f.metric, f.target, f.status) for f in late] == [
        ("component_edge", "Api -> Store", "new")
    ]
    assert early == []
    board = findings.attention_board(
        [BoardRepo("repo", dataclasses.replace(partly, pending=1), ())], 30, TODAY
    )
    assert [(c.repo, c.complete) for c in board.provisional] == [("repo", False)]
    assert "a dependency added in the window may be missing" in board.provisional[0].provisional()
    assert findings.attention_board([BoardRepo("repo", whole, ())], 30, TODAY).provisional == ()
