"""Findings grouped into decisions: one cluster per file, and a floor under the queue."""

from __future__ import annotations

import dataclasses
import datetime

from guardrail_hub.findings import Finding
from guardrail_hub.triage import (
    DEPENDENCIES,
    Recorded,
    cluster_findings,
    decision_state,
    landed,
    marginal,
    ranked_after,
    settled,
    work_queue,
)

GREW = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.UTC)


def _finding(**changes: object) -> Finding:
    base = Finding(
        repo="r", metric="function_complexity", target="pkg.mod.run", path="src/pkg/mod.py",
        module="pkg.mod", value=30, threshold=10, policy="review", status="standing", before=30,
        since_sha="a" * 40, since_date=datetime.date(2026, 6, 1), accepted=False,
        exception_limit=None, trend=(30,), churn=0.0, score=5.0,
        grew_at=GREW,
    )  # fmt: skip
    return dataclasses.replace(base, **changes)  # type: ignore[arg-type]


def test_a_long_and_complex_function_is_one_target_in_one_cluster() -> None:
    rows = [
        _finding(metric="function_complexity", score=5.0),
        _finding(metric="function_length", value=200, threshold=75, score=7.0),
        _finding(target="pkg.mod.other", score=2.0),
    ]

    (cluster,) = cluster_findings(rows)

    assert (cluster.repo, cluster.id, cluster.module) == ("r", "src/pkg/mod.py", "pkg.mod")
    assert list(cluster.targets) == ["pkg.mod.run", "pkg.mod.other"]  # worst target first
    assert [f.metric for f in cluster.targets["pkg.mod.run"]] == [
        "function_length",
        "function_complexity",
    ]
    assert cluster.score == 7.0
    assert cluster.worst.metric == "function_length"


def test_a_standing_finding_just_over_its_threshold_is_below_the_floor() -> None:
    barely = _finding(value=12)  # 1.2x its threshold
    at_the_floor = _finding(value=25, threshold=20)  # exactly 1.25x
    well_over = _finding(value=13)

    assert marginal(barely)
    assert marginal(at_the_floor)
    assert not marginal(well_over)


def test_a_finding_that_is_new_or_growing_is_never_below_the_floor() -> None:
    assert not marginal(_finding(value=11, status="new"))
    assert not marginal(_finding(value=11, status="worsened"))


def test_a_dependency_has_no_threshold_so_it_is_never_marginal() -> None:
    edge = _finding(metric="component_edge", target="Api -> Store", value=None, threshold=None)

    assert not marginal(edge)


def test_the_queue_leaves_out_clusters_whose_open_findings_are_all_marginal() -> None:
    quiet = _finding(path="src/pkg/quiet.py", module="pkg.quiet", value=11, score=1.0)
    loud = _finding(path="src/pkg/loud.py", module="pkg.loud", value=40, score=9.0)
    clusters = cluster_findings([quiet, loud])

    assert [c.band for c in clusters] == ["act", "watch"]
    assert [c.id for c in work_queue(clusters)] == ["src/pkg/loud.py"]
    assert [c.id for c in work_queue(clusters, include_watch=True)] == [
        "src/pkg/loud.py",
        "src/pkg/quiet.py",
    ]


def test_one_finding_over_the_floor_queues_the_whole_file() -> None:
    rows = [_finding(value=11, score=1.0), _finding(target="pkg.mod.big", value=40, score=9.0)]

    (cluster,) = cluster_findings(rows)

    assert cluster.band == "act"
    assert len(cluster.open) == 2  # the marginal one is read in the same pass


def test_a_cluster_an_exception_fully_covers_is_never_queued() -> None:
    (cluster,) = cluster_findings([_finding(accepted=True, exception_limit=35)])

    assert cluster.band == "accepted"
    assert cluster.score == 0.0
    assert work_queue([cluster], include_watch=True) == []


def test_an_accepted_finding_does_not_raise_its_files_rank_or_urgency() -> None:
    rows = [
        _finding(accepted=True, status="worsened", score=50.0),
        _finding(target="pkg.mod.other", value=13, score=2.0),
    ]

    (cluster,) = cluster_findings(rows)

    assert (cluster.score, cluster.status) == (2.0, "standing")
    assert cluster.worst.target == "pkg.mod.other"


def test_a_cluster_is_as_urgent_as_its_most_urgent_open_finding() -> None:
    rows = [_finding(), _finding(target="pkg.mod.fresh", status="new", before=None)]

    (cluster,) = cluster_findings(rows)

    assert cluster.status == "new"


def test_a_repos_new_dependencies_are_one_cluster() -> None:
    edges = [
        _finding(metric="component_edge", target=name, path="", module="", status="new",
                 value=None, threshold=None, before=None, score=1.3)
        for name in ("Api -> Store", "Api -> Cache")
    ]  # fmt: skip

    (cluster,) = cluster_findings(edges)

    assert (cluster.id, cluster.path, cluster.band) == (DEPENDENCIES, "", "act")
    assert sorted(cluster.targets) == ["Api -> Cache", "Api -> Store"]


def test_a_reach_joins_the_file_it_reaches_into_and_a_cycle_stands_alone() -> None:
    def ratchet(metric: str, target: str, path: str = "", module: str = "") -> Finding:
        return _finding(
            metric=metric, target=target, path=path, module=module, value=2, threshold=None
        )

    rows = [
        _finding(score=3.0),
        ratchet("private_reach", "pkg.mod", "src/pkg/mod.py", "pkg.mod"),
        ratchet("tests_private_import", "pkg.mod", "src/pkg/mod.py", "pkg.mod"),
        ratchet("module_cycle", "pkg.a + pkg.b"),
        ratchet("component_cycle", "Api + Core"),
    ]

    clusters = {c.id: c for c in cluster_findings(rows)}

    # Too big, reached into from source and from tests: one question about one file.
    assert sorted(clusters) == [
        "cycle:components:Api+Core",
        "cycle:modules:pkg.a+pkg.b",
        "src/pkg/mod.py",
    ]
    assert len(clusters["src/pkg/mod.py"].findings) == 3
    # Standing, and with no threshold to be barely over: always worth a decision.
    assert {c.band for c in clusters.values()} == {"act"}
    assert not any(marginal(f) for f in rows[1:])


def test_a_component_cycle_and_a_module_cycle_with_the_same_names_are_two_clusters() -> None:
    # Components named after their modules: the members read the same, the questions do not.
    rows = [
        _finding(metric=metric, target="pkg.a + pkg.b", path="", module="", threshold=None)
        for metric in ("component_cycle", "module_cycle")
    ]

    clusters = {c.id: c for c in cluster_findings(rows)}

    assert sorted(clusters) == ["cycle:components:pkg.a+pkg.b", "cycle:modules:pkg.a+pkg.b"]
    assert [c.worst.metric for c in clusters.values()] == ["component_cycle", "module_cycle"]


def test_clusters_rank_by_score_across_repos_and_never_merge_them() -> None:
    rows = [
        _finding(repo="a", score=3.0),
        _finding(repo="b", score=8.0),  # the same path in another repo
        _finding(repo="a", path="src/pkg/z.py", module="pkg.z", score=8.0),
    ]

    ranked = [(c.repo, c.id) for c in cluster_findings(rows)]

    assert ranked == [("a", "src/pkg/z.py"), ("b", "src/pkg/mod.py"), ("a", "src/pkg/mod.py")]


# ── Recorded decisions ─────────────────────────────────────────────────

KEY = "r|function_complexity|pkg.mod.run"


def test_a_decision_stands_until_the_finding_grows_again() -> None:
    finding = _finding()  # last grew at 12:00 UTC on 1 June

    assert settled(finding, {KEY: Recorded("2026-11-30T09:00:00Z")})
    assert settled(finding, {KEY: Recorded("2026-06-01T12:00:00Z")})  # decided as it landed
    assert settled(finding, {KEY: Recorded("2026-06-01T15:00:00Z")})  # later the same day
    assert not settled(finding, {KEY: Recorded("2026-06-01T09:00:00Z")})  # it grew later that day
    assert not settled(finding, {KEY: Recorded("2026-05-31T23:59:59Z")})
    assert not settled(finding, {})


def test_a_decision_s_time_is_compared_as_an_instant_whatever_its_offset() -> None:
    finding = _finding()

    assert settled(finding, {KEY: Recorded("2026-06-01T14:30:00+02:00")})  # 12:30 UTC
    assert not settled(finding, {KEY: Recorded("2026-06-01T13:30:00+02:00")})  # 11:30 UTC
    assert settled(finding, {KEY: Recorded("2026-06-01T12:00:00")})  # no offset reads as UTC
    assert not settled(finding, {KEY: Recorded("")})  # a decision with no time settles nothing
    assert not settled(finding, {KEY: Recorded("last tuesday")})


KEPT_FROM = datetime.datetime(2026, 3, 1, tzinfo=datetime.UTC)  # the oldest commit kept


def test_a_flat_finding_stays_decided_while_the_history_reaches_back_to_the_decision() -> None:
    flat = _finding(grew_at=None, history_from=KEPT_FROM)  # no rise in the history kept

    assert settled(flat, {KEY: Recorded("2026-03-01T00:00:00Z")})
    assert settled(flat, {KEY: Recorded("2026-11-30T09:00:00Z")})
    assert not settled(flat, {})


def test_a_decision_older_than_the_history_is_unverified_not_standing() -> None:
    # Decided at 14, then 20 for longer than the history is kept: the rise has
    # scrolled out of it, and nothing left says the finding ever grew.
    grown = _finding(value=20, grew_at=None, history_from=KEPT_FROM)
    older = {KEY: Recorded("2026-01-10T09:00:00Z")}

    assert decision_state(grown, older) == "unverified"
    assert not settled(grown, older)
    assert decision_state(grown, {KEY: Recorded("")}) == "unverified"  # no time to compare
    assert decision_state(_finding(grew_at=None), older) == "unverified"  # no history at all


def test_beyond_the_history_the_recorded_value_vouches_only_for_an_unchanged_finding() -> None:
    older = "2026-01-10T09:00:00Z"  # before the oldest commit kept
    flat = _finding(value=14, grew_at=None, history_from=KEPT_FROM)
    now_20 = _finding(value=20, grew_at=None, history_from=KEPT_FROM)

    assert settled(flat, {KEY: Recorded(older, value=14)})  # 14 then, 14 now
    # Any other number changed after the draft, on a side of the decision nobody can see.
    assert decision_state(flat, {KEY: Recorded(older, value=18)}) == "unverified"
    assert decision_state(now_20, {KEY: Recorded(older, value=14)}) == "unverified"
    assert decision_state(_finding(value=14), {KEY: Recorded("", value=14)}) == "stands"
    assert decision_state(_finding(value=20), {KEY: Recorded("", value=14)}) == "unverified"


def test_a_rise_the_history_shows_after_the_decision_outranks_the_recorded_value() -> None:
    # Drafted at 20, refactored, decided in May; it grew back to 16 on 1 June.
    regrown = _finding(value=16)
    in_may = "2026-05-01T00:00:00Z"

    assert decision_state(regrown, {KEY: Recorded(in_may, value=20)}) == "grew"  # 16 is under 20
    assert decision_state(regrown, {KEY: Recorded(in_may, value=16)}) == "grew"
    assert not settled(regrown, {KEY: Recorded(in_may, value=20)})


def test_a_rise_between_the_draft_and_the_decision_does_not_reopen_it() -> None:
    # Drafted at 14, grew to 20 on 1 June, decided afterwards with the code in view.
    finding = _finding(value=20)

    assert settled(finding, {KEY: Recorded("2026-06-02T09:00:00Z", value=14)})
    assert decision_state(finding, {KEY: Recorded("2026-05-31T09:00:00Z", value=14)}) == "grew"


def test_a_decision_says_why_it_no_longer_stands() -> None:
    finding = _finding()

    assert decision_state(finding, {}) == "none"
    assert decision_state(finding, {KEY: Recorded("2026-11-30T09:00:00Z")}) == "stands"
    assert decision_state(finding, {KEY: Recorded("2026-05-31T23:59:59Z")}) == "grew"
    assert decision_state(finding, {KEY: Recorded("last tuesday")}) == "unverified"


def test_a_task_filed_for_a_size_finding_never_settles_a_reach_in_the_same_file() -> None:
    reach = _finding(metric="private_reach", target="pkg.mod", value=2, threshold=None)
    size = _finding()
    after = "2026-11-30T09:00:00Z"
    # One completed task, filed for the complexity and listing the reach too.
    one_task = {f.key: Recorded(after, about=KEY) for f in (size, reach)}

    (cluster,) = cluster_findings([size, reach], one_task)

    assert decision_state(size, one_task) == "stands"
    assert decision_state(reach, one_task) == "inapplicable"
    assert (cluster.band, [f.metric for f in cluster.pending]) == ("act", ["private_reach"])
    # The reverse holds too, and a task about the reach itself settles it.
    assert decision_state(size, {KEY: Recorded(after, about=reach.key)}) == "inapplicable"
    assert settled(reach, {reach.key: Recorded(after, about=reach.key)})
    tests_import = "r|tests_private_import|pkg.mod"
    assert settled(reach, {reach.key: Recorded(after, about=tests_import)})


HISTORY = datetime.datetime(2026, 5, 1, tzinfo=datetime.UTC)
FILED = datetime.datetime(2026, 7, 1, tzinfo=datetime.UTC)
DONE = FILED + datetime.timedelta(days=1)
MUCH_LATER = DONE + datetime.timedelta(days=30)


def _refactor(**changes: object) -> dict[str, Recorded]:
    """A decision to refactor ``_finding``: filed, then completed a day later."""
    recorded = Recorded(DONE.isoformat(), verdict="refactor", filed=FILED.isoformat(), task="t-1")
    return {_finding().key: dataclasses.replace(recorded, **changes)}  # type: ignore[arg-type]


def test_a_refactor_the_measurements_never_show_is_back_in_the_queue() -> None:
    unchanged = _finding(history_from=HISTORY)

    assert decision_state(unchanged, _refactor(), MUCH_LATER) == "not_landed"
    assert not settled(unchanged, _refactor(), MUCH_LATER)
    (cluster,) = cluster_findings([unchanged], _refactor(), MUCH_LATER)
    assert cluster.band == "act" and work_queue([cluster]) == [cluster]
    # Accepting or leaving a finding promises no change, so the same silence is fine.
    for verdict in ("leave", "accept", "policy"):
        assert decision_state(unchanged, _refactor(verdict=verdict), MUCH_LATER) == "stands"
    (left,) = cluster_findings([unchanged], _refactor(verdict="leave"), MUCH_LATER)
    assert left.band == "decided"


def test_a_refactor_has_a_grace_period_to_reach_the_mainline() -> None:
    unchanged = _finding(history_from=HISTORY)
    last_day = DONE + datetime.timedelta(days=14)

    assert decision_state(unchanged, _refactor(), last_day) == "stands"
    assert decision_state(unchanged, _refactor(), last_day + datetime.timedelta(1)) == "not_landed"


def test_a_refactor_landed_when_the_finding_got_smaller_since_its_task_was_filed() -> None:
    merged = _finding(history_from=HISTORY, fell_at=FILED + datetime.timedelta(days=3))
    before_the_task = _finding(history_from=HISTORY, fell_at=FILED - datetime.timedelta(days=3))

    assert decision_state(merged, _refactor(), MUCH_LATER) == "stands"
    assert decision_state(before_the_task, _refactor(), MUCH_LATER) == "not_landed"


def test_one_task_is_one_decision_however_many_findings_it_covers() -> None:
    # One task decided the function's complexity and its length; the merged
    # refactor shrank the complexity and left the length as it was.
    complexity = _finding(history_from=HISTORY, fell_at=FILED + datetime.timedelta(days=3))
    length = _finding(metric="function_length", value=200, threshold=75, history_from=HISTORY)
    one_task = {**_refactor(), length.key: _refactor()[complexity.key]}

    (cluster,) = cluster_findings([complexity, length], one_task, MUCH_LATER)

    assert landed([complexity, length], one_task) == {"t-1"}
    assert cluster.band == "decided"
    # The same when the refactor removed the complexity finding altogether...
    (alone,) = cluster_findings([length], one_task, MUCH_LATER)
    assert alone.band == "decided"
    # ...but not when neither moved, or when the finding that moved has a task of its own.
    flat = dataclasses.replace(complexity, fell_at=None)
    (unmoved,) = cluster_findings([flat, length], one_task, MUCH_LATER)
    other_task = {**one_task, complexity.key: Recorded(DONE.isoformat(), task="t-2")}
    (apart,) = cluster_findings([complexity, length], other_task, MUCH_LATER)
    assert unmoved.band == "act" and apart.band == "act"
    assert (
        decision_state(length, other_task, MUCH_LATER, landed([complexity, length], other_task))
        == "not_landed"
    )


def test_a_finding_the_task_cannot_decide_is_no_evidence_that_its_refactor_landed() -> None:
    # A task filed for the complexity also lists the module's private reach,
    # which it cannot decide. The reach fell; the complexity never moved.
    complexity = _finding(history_from=HISTORY)
    reach = _finding(
        metric="private_reach", target="pkg.mod", value=2, threshold=None,
        history_from=HISTORY, fell_at=FILED + datetime.timedelta(days=3),
    )  # fmt: skip
    task = dataclasses.replace(_refactor()[complexity.key], about=complexity.key)
    one_task = {complexity.key: task, reach.key: task}

    shown = landed([complexity, reach], one_task)

    assert shown == frozenset()
    assert decision_state(reach, one_task, MUCH_LATER, shown) == "inapplicable"
    assert decision_state(complexity, one_task, MUCH_LATER, shown) == "not_landed"
    # The same when the reach went away altogether.
    assert landed([complexity], one_task) == frozenset()


def test_what_is_still_measured_outside_the_window_has_not_gone() -> None:
    length = _finding(metric="function_length", value=200, threshold=75, history_from=HISTORY)
    one_task = {**_refactor(), length.key: _refactor()[_finding().key]}

    assert landed([length], one_task) == {"t-1"}
    assert landed([length], one_task, at_tip={_finding().key}) == frozenset()


def test_the_grace_period_is_the_one_given() -> None:
    unchanged = _finding(history_from=HISTORY)
    a_week, a_quarter = datetime.timedelta(days=7), datetime.timedelta(days=90)
    after_ten_days = DONE + datetime.timedelta(days=10)

    assert decision_state(unchanged, _refactor(), after_ten_days) == "stands"
    assert decision_state(unchanged, _refactor(), after_ten_days, grace=a_week) == "not_landed"
    assert decision_state(unchanged, _refactor(), MUCH_LATER, grace=a_quarter) == "stands"
    assert settled(unchanged, _refactor(), MUCH_LATER, grace=a_quarter)
    (short,) = cluster_findings([unchanged], _refactor(), after_ten_days, grace=a_week)
    (long,) = cluster_findings([unchanged], _refactor(), MUCH_LATER, grace=a_quarter)
    assert (short.band, long.band) == ("act", "decided")


def test_a_refactor_the_hub_could_not_have_seen_keeps_standing() -> None:
    history_starts_later = _finding(history_from=FILED + datetime.timedelta(days=5))
    reaches_back = _finding(history_from=HISTORY)

    # A fall before the history starts cannot be seen, so its absence proves nothing.
    assert decision_state(history_starts_later, _refactor(), MUCH_LATER) == "stands"
    assert decision_state(reaches_back, _refactor(filed=""), MUCH_LATER) == "stands"
    assert decision_state(reaches_back, _refactor(filed="yesterday"), MUCH_LATER) == "stands"
    # An outcome the hub cannot read as a verdict behaves as it always did.
    assert decision_state(reaches_back, _refactor(verdict=""), MUCH_LATER) == "stands"


def test_a_refactor_that_grew_back_is_grown_not_unlanded() -> None:
    grown = _finding(history_from=HISTORY, grew_at=DONE + datetime.timedelta(days=2))

    assert decision_state(grown, _refactor(), MUCH_LATER) == "grew"


def test_a_cluster_whose_open_findings_are_all_decided_leaves_the_queue() -> None:
    rows = [_finding(), _finding(target="pkg.other.run", path="src/pkg/other.py")]

    clusters = cluster_findings(rows, {KEY: Recorded("2026-11-30T09:00:00Z")})
    bands = {c.id: c.band for c in clusters}

    assert bands == {"src/pkg/mod.py": "decided", "src/pkg/other.py": "act"}
    assert [c.id for c in work_queue(clusters)] == ["src/pkg/other.py"]
    assert {c.id for c in work_queue(clusters, include_decided=True)} == set(bands)


def test_one_undecided_finding_keeps_its_cluster_in_the_queue() -> None:
    decided = {KEY: Recorded("2026-11-30T09:00:00Z")}
    growing = _finding(metric="function_length", value=200, threshold=75)
    barely = _finding(metric="function_length", value=80, threshold=75)

    (with_work,) = cluster_findings([_finding(), growing], decided)
    (below_floor,) = cluster_findings([_finding(), barely], decided)

    assert with_work.band == "act"
    assert below_floor.band == "watch"  # what is left undecided is marginal


def test_without_decisions_nothing_is_decided() -> None:
    (cluster,) = cluster_findings([_finding()])

    assert cluster.band == "act" and cluster.settled == frozenset()


def test_the_worst_finding_named_is_the_worst_still_to_decide() -> None:
    decided = {KEY: Recorded("2026-11-30T09:00:00Z")}
    length = _finding(metric="function_length", value=200, threshold=75, score=3.0)

    (cluster,) = cluster_findings([_finding(score=9.0), length], decided)

    assert [f.metric for f in cluster.pending] == ["function_length"]
    assert cluster.worst.metric == "function_length"
    assert cluster.score == 9.0  # the rank does not move when a decision is recorded


def _three() -> list[Finding]:
    return [
        _finding(target=f"pkg.{name}.run", path=f"src/pkg/{name}.py", score=score)
        for name, score in (("a", 9.0), ("b", 6.0), ("c", 3.0))
    ]


def test_paging_resumes_by_place_in_the_ranking_not_by_count() -> None:
    ranked = cluster_findings(_three())
    assert [c.id for c in ranked_after(ranked, work_queue(ranked), "r", "src/pkg/a.py") or []] == [
        "src/pkg/b.py",
        "src/pkg/c.py",
    ]

    # A is decided after its page was read: B is still next, not C.
    ranked = cluster_findings(
        _three(), {"r|function_complexity|pkg.a.run": Recorded("2026-11-30T09:00:00Z")}
    )
    queue = work_queue(ranked)
    resumed = ranked_after(ranked, queue, "r", "src/pkg/a.py")

    assert [c.id for c in queue] == ["src/pkg/b.py", "src/pkg/c.py"]
    assert [c.id for c in resumed or []] == ["src/pkg/b.py", "src/pkg/c.py"]
    assert ranked_after(ranked, queue, "r", "src/pkg/c.py") == []
    assert ranked_after(ranked, queue, "r", "src/pkg/gone.py") is None
