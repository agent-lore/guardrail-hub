"""Findings over time: what needs attention across the fleet, and since when.

The hub measures every mainline commit with one analyzer, so for each finding
(a function or module over a review threshold, or a cross-component
dependency) it can say when it first appeared, which commit introduced or
worsened it, and how it has moved since. The per-commit rows come from the
canonical kit's own ``violations()`` (always under the tip's policy, so a
threshold change is never read as a code change), so the hub and CI agree
on what a finding is.

Pure over its inputs: the store hands in the commits and a loader for the
cached measurements, and this module never touches git or the cache itself.
"""

from __future__ import annotations

import bisect
import datetime
import itertools
import math
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple

from guardrail_hub.hotspots import decay_weight
from guardrail_hub.kit import engine
from guardrail_hub.models import ModuleHotspot

WINDOWS = (7, 30, 90, 180)
DEFAULT_WINDOW = 30
ACCEPTED_WEIGHT = 0.25  # an accepted finding was argued in its PR: rank it lower
HOTSPOTS_SHOWN = 15
OFFENDERS_SHOWN = 25

Identity = tuple[str, str]  # (metric, target)
Loader = Callable[[str], Mapping[str, Any] | None]
Status = Literal["new", "worsened", "standing"]
ExceptionState = Literal["lapsed", "near_limit", "retired", "unused_headroom"]


@dataclass(frozen=True)
class FindingHistory:
    """One repo's findings over its measured mainline commits, oldest first.

    ``values[identity][i]`` is the finding's value at commit ``i``, or None
    while it was not a finding there (a dependency's value is 1).
    """

    repo: str
    commits: tuple[tuple[str, datetime.date], ...]
    values: Mapping[Identity, tuple[int | None, ...]]
    tip: Mapping[str, Any]
    # The newest mainline commit, measured or not: when it is not the last
    # measured one, the findings describe an older commit (see ``current``).
    head: str = ""
    # The tip's policy cannot be applied (a malformed threshold, say): no findings.
    error: str = ""
    # Where history restarts after a measurement-scope change ("" = it does not).
    boundary: str = ""
    # Each commit's committer timestamp (ISO 8601), by sha, where it is known.
    times: Mapping[str, str] = field(default_factory=dict)
    # Mainline commits the hub has still to measure (``Coverage.provisional``).
    pending: int = 0

    @property
    def current(self) -> bool:
        """Whether the findings describe the newest mainline commit."""
        return not self.head or (bool(self.commits) and self.commits[-1][0] == self.head)


@dataclass(frozen=True)
class Finding:
    """One finding at the tip, with where it came from and how much it matters."""

    repo: str
    metric: str
    target: str
    path: str
    module: str
    value: int | None
    threshold: int | None
    policy: str
    status: Status
    before: int | None
    since_sha: str
    since_date: datetime.date
    accepted: bool
    exception_limit: int | None
    trend: tuple[int | None, ...]
    churn: float
    score: float
    # The accepted exception's own words (empty when there is none).
    reason: str = ""
    review: str = ""
    # When the value last rose, or the finding appeared (UTC): a decision
    # recorded since then was made about the code as it is now. None when the
    # history the hub retains shows neither: the finding is older than that
    # history and has not grown in it.
    grew_at: datetime.datetime | None = None
    # The oldest commit the hub compares against (UTC). Before it the hub knows
    # nothing: a rise there cannot be seen, so with no ``grew_at`` it can vouch
    # for "has not grown" only from here on.
    history_from: datetime.datetime | None = None
    # When the value last went down, or the finding went away before coming
    # back (UTC; None: the history kept shows neither). A refactor that landed
    # shows up here.
    fell_at: datetime.datetime | None = None
    # For what a ratchet counts: the repo-wide count its ``[budgets]`` key
    # declares. None for any other finding, and where the repo declares none.
    budget: int | None = None

    @property
    def key(self) -> str:
        """The finding's identity across the fleet (also a created task's metadata)."""
        return f"{self.repo}|{self.metric}|{self.target}"

    @property
    def over(self) -> float:
        """How far over its threshold, as a ratio (1.0 for a dependency)."""
        if self.value is None or not self.threshold:
            return 1.0
        return self.value / self.threshold


@dataclass(frozen=True)
class ExceptionReview:
    """An accepted exception that needs a decision, and why."""

    repo: str
    metric: str
    target: str
    limit: int | None
    value: int | None
    state: ExceptionState
    file: str
    reason: str


@dataclass(frozen=True)
class FleetHotspot:
    repo: str
    hotspot: ModuleHotspot


@dataclass(frozen=True)
class AttentionBoard:
    """Everything the Attention page shows for one window."""

    days: int
    new_or_worse: tuple[Finding, ...]
    exceptions: tuple[ExceptionReview, ...]
    hotspots: tuple[FleetHotspot, ...]
    offenders: tuple[Finding, ...]
    unmeasured: tuple[str, ...]
    # Repos whose newest commit is not measured yet: shown, but no task actions.
    behind: tuple[str, ...] = ()
    # Repos whose policy cannot be applied, with why.
    errors: tuple[tuple[str, str], ...] = ()
    # Repos whose history is still being measured, from the histories the
    # rows above were read from (``Coverage.provisional``).
    provisional: tuple[Coverage, ...] = ()


# ── What a ratchet counts, one finding per thing to decide ─────────────
#
# A ``[budgets]`` ratchet holds a repository-wide count and asks nobody to
# lower it. These findings are what the count is made of: each cycle, and each
# module that others reach into. They have no threshold of their own (the
# budget is the repo's), so none is ever "barely over", and no exception file
# accepts one: the outcome is a change, or a recorded decision to leave it.
COMPONENT_CYCLE = "component_cycle"
MODULE_CYCLE = "module_cycle"
PRIVATE_REACH = "private_reach"
TESTS_PRIVATE_IMPORT = "tests_private_import"
# Each finding metric, and the budget key that counts it (whose policy it takes).
RATCHETS = {
    COMPONENT_CYCLE: "component_cycles",
    MODULE_CYCLE: "module_cycles",
    PRIVATE_REACH: "cross_module_private_refs",
    TESTS_PRIVATE_IMPORT: "tests_private_imports",
}
CYCLES = (COMPONENT_CYCLE, MODULE_CYCLE)
_REACHES = {
    PRIVATE_REACH: "cross_module_private_reaches",
    TESTS_PRIVATE_IMPORT: "tests_private_reaches",
}
CYCLE_JOIN = " + "


def one_question(metric: str, other: str) -> bool:
    """Whether one task can decide a finding of each metric.

    A size finding ends in a refactor or an exception file. What a ratchet
    counts takes no exception, so an outcome for one cannot hold for the other.
    """
    return (metric in RATCHETS) == (other in RATCHETS)


def metric_of(key: str) -> str:
    """The metric in a finding's fleet key (``repo|metric|target``); "" when it is not one."""
    parts = key.split("|", 2)
    return parts[1] if len(parts) == 3 else ""


def _budget(tip: Mapping[str, Any], metric: str) -> int | None:
    """The count the repo's ``[budgets]`` declares for a ratchet metric (None: it declares none)."""
    declared = (tip.get("review") or {}).get("budgets") or {}
    limit = declared.get(RATCHETS.get(metric, "")) if isinstance(declared, Mapping) else None
    return limit if isinstance(limit, int) and not isinstance(limit, bool) else None


def cycle_members(target: str) -> list[str]:
    """The components or modules of a cycle finding's target."""
    return target.split(CYCLE_JOIN)


def _ratchet_rows(metrics: Mapping[str, Any]) -> dict[Identity, int]:
    """A measurement's cycles (by size) and its reached-into modules (by reaches)."""
    graph, seams = metrics.get("graph") or {}, metrics.get("seams") or {}
    rows: dict[Identity, int] = {}
    for metric, key in ((COMPONENT_CYCLE, "component_cycles"), (MODULE_CYCLE, "module_cycles")):
        cycles = graph.get(key)
        for members in cycles if isinstance(cycles, list) else []:
            rows[(metric, CYCLE_JOIN.join(map(str, members)))] = len(members)
    for metric, key in _REACHES.items():
        for reach in seams.get(key) or []:
            identity = (metric, str(reach.get("into")))
            rows[identity] = rows.get(identity, 0) + int(reach.get("count", 1))
    return rows


def _weight(metric: str, value: int | None, threshold: int | None) -> float:
    """How much a finding counts in the ranking, on the scale of "times over its threshold".

    A size finding has that ratio. A cycle of n counts as a finding n times
    over: every member is tied to every other. Reaches into one module count
    by their order of magnitude, and half as much from tests as from source:
    a test that imports a private name is brittle, source that does has
    already made the name part of the interface.
    """
    count = max(value or 1, 1)
    if metric in CYCLES:
        return float(count)
    if metric == PRIVATE_REACH:
        return 1 + math.log2(count)
    if metric == TESTS_PRIVATE_IMPORT:
        return 1 + math.log2(count) / 2
    return (value / threshold) if value is not None and threshold else 1.0


# ── One repo's history ─────────────────────────────────────────────────


def _edge_name(edge: Mapping[str, Any]) -> str:
    return f"{edge.get('source')} -> {edge.get('target')}"


def _rows_at(metrics: Mapping[str, Any], config: Mapping[str, Any]) -> dict[Identity, int]:
    """The findings in one measurement, under ``config``'s thresholds."""
    rows = {
        (row["metric"], row["target"]): int(row["actual"])
        for row in engine().violations(dict(metrics), dict(config))
    }
    for edge in metrics.get("graph", {}).get("edges", []) or []:
        rows[(engine().EDGE_METRIC, _edge_name(edge))] = 1
    return rows | _ratchet_rows(metrics)


_Measured = list[tuple[str, datetime.date, Mapping[str, Any]]]


def _incomparable(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """A measurement-scope change between two commits (the kit's own rule)."""
    if not (old.get("measurement") and new.get("measurement")):
        return False  # no provenance to compare: nothing to say
    return not engine().comparable(dict(old), dict(new))


def _comparable_tail(measured: _Measured) -> tuple[_Measured, str]:
    """The commits since the last scope change, and the commit history restarts at."""
    start = next(
        (
            i
            for i in range(len(measured) - 1, 0, -1)
            if _incomparable(measured[i - 1][2], measured[i][2])
        ),
        0,
    )
    return measured[start:], measured[start][0] if start else ""


def _policy_error(config: Mapping[str, Any]) -> str:
    try:
        return "; ".join(engine().policy_errors(dict(config)))
    except (TypeError, ValueError, AttributeError) as exc:
        return f"unreadable policy: {exc}"


def build_history(
    repo: str,
    commits: Sequence[tuple[str, datetime.date]],
    load: Loader,
    times: Mapping[str, str] | None = None,
) -> FindingHistory | None:
    """Walk the mainline once (oldest first); None when nothing is measured yet.

    ``commits`` includes unmeasured ones: the newest of them is the ``head``,
    so a history whose last measured commit is older says it is not current.
    ``times`` is each commit's committer timestamp by sha, where known.
    """
    times = times or {}
    measured, boundary = _comparable_tail(
        [(sha, date, m) for sha, date in commits if (m := load(sha)) is not None]
    )
    if not measured:
        return None
    head, tip = commits[-1][0], measured[-1][2]
    shas = tuple((sha, date) for sha, date, _ in measured)
    error = _policy_error(tip.get("review", {}))
    if error:
        return FindingHistory(repo, shas, {}, tip, head=head, error=error, times=times)
    per_commit = [_rows_at(metrics, tip.get("review", {})) for _, _, metrics in measured]
    values = {key: tuple(rows.get(key) for rows in per_commit) for key in set().union(*per_commit)}
    return FindingHistory(repo, shas, values, tip, head=head, boundary=boundary, times=times)


def _base_index(history: FindingHistory, start: datetime.date) -> int:
    """The last commit on or before ``start``; the first commit when none is."""
    older = [i for i, (_, date) in enumerate(history.commits) if date <= start]
    return older[-1] if older else 0


def _streak_start(series: tuple[int | None, ...]) -> int:
    """Where the finding's current unbroken run began."""
    i = len(series) - 1
    while i > 0 and series[i - 1] is not None:
        i -= 1
    return i


def _last_rise(series: tuple[int | None, ...]) -> int | None:
    """The newest commit at which the value went up, or appeared.

    None when the series shows neither: the finding was already there at the
    first commit kept and has not grown since. That is not a rise at the first
    commit: the window of commits kept moves on, and its start means nothing.
    """
    for i in range(len(series) - 1, 0, -1):
        before, after = series[i - 1], series[i]
        if after is not None and (before is None or after > before):
            return i
    return None


def _last_fall(series: tuple[int | None, ...]) -> int | None:
    """The newest commit at which the value went down or away (None: the series shows none).

    Going away counts: a finding that dropped under its threshold and came
    back later did get smaller in between.
    """
    for i in range(len(series) - 1, 0, -1):
        before, after = series[i - 1], series[i]
        if before is not None and (after is None or after < before):
            return i
    return None


def _committed_at(history: FindingHistory, index: int) -> datetime.datetime:
    """When commit ``index`` was made, in UTC.

    Without its timestamp only the day is known, and the end of that day is
    used: a decision recorded the same day then does not count as made since,
    which keeps a finding in view rather than hiding one that grew afterwards.
    """
    sha, date = history.commits[index]
    try:
        at = datetime.datetime.fromisoformat(history.times.get(sha, ""))
    except ValueError:
        at = datetime.datetime.combine(date, datetime.time.max)
    if at.tzinfo is None:
        at = at.replace(tzinfo=datetime.UTC)
    return at.astimezone(datetime.UTC)


def _grew_at(history: FindingHistory, series: tuple[int | None, ...]) -> datetime.datetime | None:
    rose = _last_rise(series)
    return None if rose is None else _committed_at(history, rose)


def _fell_at(history: FindingHistory, series: tuple[int | None, ...]) -> datetime.datetime | None:
    fell = _last_fall(series)
    return None if fell is None else _committed_at(history, fell)


def _worsened_at(series: tuple[int | None, ...], base: int) -> int:
    """The first commit after ``base`` whose value is above the base value."""
    start = series[base] or 0
    return next(
        (i for i in range(base + 1, len(series)) if (series[i] or 0) > start),
        len(series) - 1,
    )


# ── Turning a history into findings ────────────────────────────────────


def _entity(tip: Mapping[str, Any], metric: str, target: str) -> Mapping[str, Any]:
    section = "modules" if metric == "module_lines" or metric in _REACHES else "functions"
    found = tip.get(section, {}).get(target)
    return found if isinstance(found, Mapping) else {}


def _module_of(metric: str, target: str, entity: Mapping[str, Any]) -> str:
    if metric == "module_lines" or metric in _REACHES:
        return target
    return str(entity.get("module", ""))


def _exception(tip: Mapping[str, Any], identity: Identity) -> Mapping[str, Any]:
    for exc in tip.get("review", {}).get("exceptions", []) or []:
        if (exc.get("metric"), exc.get("target")) == identity:
            return exc
    return {}


def _threshold(tip: Mapping[str, Any], metric: str) -> int | None:
    if metric == engine().EDGE_METRIC or metric in RATCHETS:
        return None
    limits = tip.get("review", {}).get("limits", {})
    return int(limits.get(metric, engine().ENTITY_LIMITS[metric]))


def measures(metric: str) -> bool:
    """Whether ``metric`` is one the hub reports findings for (a key from Lithos is untrusted)."""
    return metric in engine().ENTITY_LIMITS or metric in RATCHETS or metric == engine().EDGE_METRIC


def threshold_of(tip: Mapping[str, Any], metric: str) -> int | None:
    """The repo's review threshold for ``metric``; None where the metric has
    none, or is not one the kit judges (a key from Lithos is untrusted)."""
    return _threshold(tip, metric) if metric in engine().ENTITY_LIMITS else None


def score(over: float, churn: float, age_days: int, accepted: bool) -> float:
    """Rank: how far over, times how busy the code is, times how recent."""
    weight = ACCEPTED_WEIGHT if accepted else 1.0
    return round(over * (1 + math.log1p(churn)) * (0.5 + decay_weight(age_days)) * weight, 3)


@dataclass(frozen=True)
class _Context:
    history: FindingHistory
    base: int
    today: datetime.date
    churn: Mapping[str, float]


def _finding(ctx: _Context, identity: Identity, status: Status, since: int) -> Finding:
    metric, target = identity
    series = ctx.history.values[identity]
    tip = ctx.history.tip
    entity, exc = _entity(tip, metric, target), _exception(tip, identity)
    module = _module_of(metric, target, entity)
    value = series[-1]
    since_sha, since_date = ctx.history.commits[since]
    limit = exc.get("limit")
    accepted = bool(exc) and (not isinstance(limit, int) or (value or 0) <= limit)
    threshold = _threshold(tip, metric)
    busiest = cycle_members(target) if metric == MODULE_CYCLE else [module]
    churn = max(ctx.churn.get(name, 0.0) for name in busiest)
    policy = engine().policy_mode(dict(tip.get("review", {})), RATCHETS.get(metric, metric))
    return Finding(
        repo=ctx.history.repo,
        metric=metric,
        target=target,
        path=str(entity.get("path", "")),
        module=module,
        value=None if metric == engine().EDGE_METRIC else value,
        threshold=threshold,
        policy=policy,
        status=status,
        before=series[ctx.base],
        since_sha=since_sha,
        since_date=since_date,
        accepted=accepted,
        exception_limit=limit if isinstance(limit, int) else None,
        trend=series[ctx.base :],
        churn=churn,
        score=score(
            _weight(metric, value, threshold), churn, (ctx.today - since_date).days, accepted
        ),
        reason=str(exc.get("reason", "")),
        review=str(exc.get("review", "")),
        grew_at=_grew_at(ctx.history, series),
        history_from=_committed_at(ctx.history, 0),
        fell_at=_fell_at(ctx.history, series),
        budget=_budget(tip, metric),
    )


def _classify(series: tuple[int | None, ...], base: int) -> tuple[Status, int] | None:
    """A tip finding's status in the window and the commit it dates from."""
    tip, before = series[-1], series[base]
    if tip is None:
        return None
    if before is None:
        return "new", _streak_start(series)
    if tip > before:
        return "worsened", _worsened_at(series, base)
    return "standing", _streak_start(series)


def _at_tip(
    ctx: _Context, old_dependencies: bool, only: Collection[Identity] | None = None
) -> list[Finding]:
    found = []
    for identity, series in ctx.history.values.items():
        classified = _classify(series, ctx.base)
        if classified is None or (only is not None and identity not in only):
            continue
        status, since = classified
        old = status == "standing" and identity[0] == engine().EDGE_METRIC
        if old and not old_dependencies:
            continue  # an old dependency is the architecture, not a finding
        found.append(_finding(ctx, identity, status, since))
    return found


def repo_findings(
    history: FindingHistory, days: int, today: datetime.date, churn: Mapping[str, float]
) -> list[Finding]:
    """Every finding at the tip, classified against the window's start."""
    base = _base_index(history, today - datetime.timedelta(days=days))
    return _at_tip(_Context(history, base, today, churn), old_dependencies=False)


def measured_findings(
    history: FindingHistory, today: datetime.date, identities: Collection[Identity]
) -> list[Finding]:
    """Those of ``identities`` that are measured at the tip, against the
    whole history kept.

    For judging what was decided about a finding, which no window bounds: a
    dependency older than every window is still the one a task decided, and
    still in the code. A queue or a page shows a window's (``repo_findings``).
    Only the ones asked for are built, and unranked: churn is not looked up.
    """
    return _at_tip(_Context(history, 0, today, {}), old_dependencies=True, only=identities)


def _day_only(history: FindingHistory, index: int) -> bool:
    """Whether all that is known of when commit ``index`` was made is its day."""
    try:
        datetime.datetime.fromisoformat(history.times.get(history.commits[index][0], ""))
    except ValueError:
        return True
    return False


def smaller_since(history: FindingHistory) -> Callable[[str, str, datetime.datetime], bool]:
    """A check of whether a finding (metric, target) measures less at the tip
    than at the last commit made before a moment.

    A value that dipped after that moment and came back is not smaller. The
    check answers False wherever it has nothing sure to compare with:

    - the history kept starts after the moment, or it was not a finding then
      or is none now;
    - the first commit after the moment is known by its day alone, and that
      day is the moment's: it may have been made before, and be the baseline.

    Commit times are not always in order (a rebase keeps an old one), so the
    baseline is the commit before the first one made later, not the last one
    with an earlier time.
    """
    reached: list[datetime.datetime] = []  # the latest time up to each commit, on first use

    def smaller(metric: str, target: str, when: datetime.datetime) -> bool:
        series = history.values.get((metric, target))
        if not series:
            return False
        if not reached:
            times = (_committed_at(history, i) for i in range(len(history.commits)))
            reached.extend(itertools.accumulate(times, max))
        later = bisect.bisect_right(reached, when)
        if later == 0:
            return False
        day = when.astimezone(datetime.UTC).date()
        unsure = later < len(series) and _day_only(history, later)
        if unsure and history.commits[later][1] <= day:
            return False
        before, now = series[later - 1], series[-1]
        return before is not None and now is not None and now < before

    return smaller


# ── Exceptions that need a decision ────────────────────────────────────


def suggested_limit(value: int) -> int:
    """The limit the kit suggests for an exception whose value is ``value``."""
    return engine().suggested_limit(value)


def limit_margin() -> int:
    """The room, in percent, a suggested limit leaves above the value (the kit's)."""
    return engine().MARGIN_PERCENT


def _current_value(tip: Mapping[str, Any], metric: str, target: str) -> int | None:
    if metric == engine().EDGE_METRIC:
        edges = tip.get("graph", {}).get("edges", []) or []
        return 1 if any(_edge_name(e) == target for e in edges) else None
    field = {"function_complexity": "complexity", "function_length": "length"}.get(metric, "lines")
    value = _entity(tip, metric, target).get(field)
    return value if isinstance(value, int) else None


def exception_reviews(history: FindingHistory) -> list[ExceptionReview]:
    """Accepted exceptions that have lapsed, are near their limit, or are stale."""
    reviews = []
    for exc in history.tip.get("review", {}).get("exceptions", []) or []:
        metric, target = str(exc.get("metric", "")), str(exc.get("target", ""))
        if metric != engine().EDGE_METRIC and metric not in engine().ENTITY_LIMITS:
            continue
        limit = exc.get("limit") if isinstance(exc.get("limit"), int) else None
        value = _current_value(history.tip, metric, target)
        # The kit's own rule, so the hub and a pull request's report agree on
        # which limits are too tight or too loose.
        state = engine().exception_state(value, limit, _threshold(history.tip, metric))
        if state is not None:
            reviews.append(
                ExceptionReview(
                    repo=history.repo,
                    metric=metric,
                    target=target,
                    limit=limit,
                    value=value,
                    state=state,
                    file=str(exc.get("file", "")),
                    reason=str(exc.get("reason", "")),
                )
            )
    return reviews


# ── The fleet board ────────────────────────────────────────────────────

_EXCEPTION_ORDER = {"lapsed": 0, "near_limit": 1, "retired": 2, "unused_headroom": 3}


def _churn(hotspots: Iterable[ModuleHotspot]) -> dict[str, float]:
    return {h.module: h.churn for h in hotspots}


@dataclass
class _Gathered:
    """Every repo's contribution to one board, before ranking."""

    findings: list[Finding] = field(default_factory=list)
    exceptions: list[ExceptionReview] = field(default_factory=list)
    hotspots: list[FleetHotspot] = field(default_factory=list)
    unmeasured: list[str] = field(default_factory=list)
    behind: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    provisional: list[Coverage] = field(default_factory=list)


class BoardRepo(NamedTuple):
    """One repo as the Attention board reads it."""

    name: str
    history: FindingHistory | None
    hotspots: Sequence[ModuleHotspot]  # the fleet panel's: they follow the branch
    # What its findings are ranked by: the churn up to the commit ``history``
    # describes (None: the same hotspots, where the two are one commit).
    ranked_by: Sequence[ModuleHotspot] | None = None


def _gather(repos: Sequence[BoardRepo], days: int, today: datetime.date) -> _Gathered:
    """Sort each repo into unmeasured, invalid policy, behind or current, and collect its rows."""
    gathered = _Gathered()
    for name, history, repo_hotspots, ranked_by in repos:
        gathered.hotspots += [FleetHotspot(name, h) for h in repo_hotspots]
        if history is None:
            gathered.unmeasured.append(name)
            continue
        if history.error:
            gathered.errors.append((name, history.error))
            continue
        if not history.current:
            gathered.behind.append(name)
        elif history.pending:
            gathered.provisional.append(coverage(name, history))
        churn = _churn(repo_hotspots if ranked_by is None else ranked_by)
        gathered.findings += repo_findings(history, days, today, churn)
        gathered.exceptions += exception_reviews(history)
    return gathered


def attention_board(repos: Sequence[BoardRepo], days: int, today: datetime.date) -> AttentionBoard:
    """The fleet's findings for one window, each section ranked."""
    g = _gather(repos, days, today)
    by_score = sorted(g.findings, key=lambda f: (-f.score, f.repo, f.target))
    standing = [f for f in by_score if f.status == "standing" and not f.accepted]
    return AttentionBoard(
        days=days,
        new_or_worse=tuple(f for f in by_score if f.status != "standing"),
        exceptions=tuple(sorted(g.exceptions, key=lambda e: (_EXCEPTION_ORDER[e.state], e.repo))),
        hotspots=tuple(sorted(g.hotspots, key=lambda h: -h.hotspot.score)[:HOTSPOTS_SHOWN]),
        offenders=tuple(standing[:OFFENDERS_SHOWN]),
        unmeasured=tuple(g.unmeasured),
        behind=tuple(g.behind),
        errors=tuple(g.errors),
        provisional=tuple(g.provisional),
    )


@dataclass(frozen=True)
class RepoSummary:
    """What an overview card says about a repo's findings (default window)."""

    new: int
    worsened: int
    lapsed: int
    near_limit: int
    current: bool = True  # False: the newest commit is not measured yet
    error: str = ""  # the policy cannot be applied, so nothing is counted


def summarize(history: FindingHistory, today: datetime.date) -> RepoSummary:
    """Unaccepted findings new or worse in the default window, and exceptions at risk."""
    if history.error:
        return RepoSummary(0, 0, 0, 0, current=history.current, error=history.error)
    rows = [f for f in repo_findings(history, DEFAULT_WINDOW, today, {}) if not f.accepted]
    states = [r.state for r in exception_reviews(history)]
    return RepoSummary(
        new=sum(f.status == "new" for f in rows),
        worsened=sum(f.status == "worsened" for f in rows),
        lapsed=states.count("lapsed"),
        near_limit=states.count("near_limit"),
        current=history.current,
    )


CoverageState = Literal["current", "behind", "unmeasured", "invalid"]


@dataclass(frozen=True)
class Coverage:
    """Which commit a repo's findings describe, so an incomplete answer never looks clean."""

    repo: str
    state: CoverageState
    measured: str = ""  # the newest measured commit the findings describe
    measured_date: datetime.date | None = None
    head: str = ""  # the newest mainline commit
    error: str = ""
    # The key of everything measured at ``measured``. A window's findings leave
    # some of it out (a dependency older than the window), so a key missing
    # from them is gone from the code only when it is missing here too.
    at_tip: frozenset[str] = frozenset()
    pending: int = 0  # mainline commits still to measure

    @property
    def current(self) -> bool:
        """Whether the findings describe the newest mainline commit."""
        return self.state == "current"

    @property
    def complete(self) -> bool:
        """Whether the answer leaves nothing out: the newest commit, read
        against a history that is all measured (``provisional``)."""
        return self.current and not self.pending

    def provisional(self) -> str:
        """Why a current repo's answer is not settled yet ("": it is).

        Each finding is compared with the oldest commit measured so far, so
        until the history is measured one older than that reads as standing.
        A dependency that reads as standing is the architecture and is not
        listed: one added in the window is then missing from the answer.
        """
        if not self.pending or not self.current:
            return ""
        still = f"{self.pending} mainline commits still to measure"
        missing = "a dependency added in the window may be missing"
        return f"{still}: {missing}, and what is new or worse, and since when, is provisional"

    def describe(self) -> str:
        """One line on why the answer is incomplete ("" when it is complete)."""
        return {
            "current": "",
            "behind": f"findings describe {self.measured[:12]} ({self.measured_date}); "
            + f"the newest commit {self.head[:12]} is not measured yet",
            "unmeasured": "no hub measurement yet: run `guardrail-hub measure`",
            "invalid": f"the policy cannot be applied, so nothing is counted: {self.error}",
        }[self.state]


def coverage(repo: str, history: FindingHistory | None) -> Coverage:
    if history is None:
        return Coverage(repo, "unmeasured")
    sha, date = history.commits[-1]
    state: CoverageState = (
        "invalid" if history.error else "current" if history.current else "behind"
    )
    at_tip = frozenset(
        f"{repo}|{metric}|{target}"
        for (metric, target), series in history.values.items()
        if series[-1] is not None
    )
    head = history.head or sha
    return Coverage(repo, state, sha, date, head, history.error, at_tip, history.pending)


def find(board_findings: Iterable[Finding], key: str) -> Finding | None:
    """One finding by its fleet key (``repo|metric|target``)."""
    return next((f for f in board_findings if f.key == key), None)
