"""What was decided about findings, in aggregate, and whether each decision held.

A threshold exists to prompt a good decision. Whether it does shows only over
many decisions: a metric whose findings nearly all end in "accept" or "leave"
is asking a question whose answer is usually "fine as it is", and a refactor
that comes back did not settle anything. This module counts what the completed
finding tasks say, per metric and per repo, and compares each with what the
hub measures now.

It is evidence for a person's policy decision and nothing more: no threshold,
gate or budget reads these counts.

Pure over ``triage.Recorded`` and ``Finding`` rows: no git, no cache, no
Lithos (the caller passes what the completed tasks say).
"""

from __future__ import annotations

import datetime
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from guardrail_hub import triage
from guardrail_hub.findings import (
    Coverage,
    Finding,
    FindingHistory,
    exception_reviews,
    measured_findings,
    measures,
    threshold_of,
    value_before,
)

# What a completed task can say was decided, and whether its alert was worth
# raising: the words ``lithos_tasks`` reads from an outcome.
VERDICTS = ("refactor", "accept", "policy", "leave")
ALERTS = ("useful", "justified", "unhelpful")
ACCEPT = "accept"
# A completed task whose outcome does not open with a decision the hub can
# read. Counted under this name, never dropped.
UNREADABLE = "unreadable"
VERDICT_ORDER = (*VERDICTS, UNREADABLE)
UNRECORDED = "unrecorded"
ALERT_ORDER = (*ALERTS, UNRECORDED)
# Fewer decided findings than this say little about a metric or a repo.
MIN_SAMPLE = 10
FAR_OVER = 2.0

# What became of a decision, by what the hub measures now (``HELD_MEANS``).
Held = Literal[
    "resolved",
    "smaller",
    "stands",
    "grew",
    "lapsed",
    "not_landed",
    "unverified",
    "superseded",
    "unknown",
]
HELD_ORDER: tuple[Held, ...] = (
    "resolved",
    "smaller",
    "stands",
    "grew",
    "lapsed",
    "not_landed",
    "unverified",
    "superseded",
    "unknown",
)
HELD_MEANS: Mapping[Held, str] = {
    "resolved": "no longer a finding: under its threshold, or gone",
    "smaller": "still a finding, and smaller now than when its task was filed",
    "stands": "still a finding, and it has not grown since the decision",
    "grew": "it rose, or came back, after the decision",
    "lapsed": "accepted, and now over the limit its exception file allows",
    "not_landed": "a decision to refactor that the measurements never showed",
    "unverified": "the hub's history starts after the decision, so it cannot tell",
    "superseded": "a later task decided the same finding again",
    "unknown": "the repo is not measured, or its policy cannot be applied",
}
# The states that say a decision did not settle its finding.
NOT_HELD: frozenset[Held] = frozenset({"grew", "lapsed", "not_landed"})

# How far over its threshold the finding was when its task was filed
# (``_value_when_filed``, ``BAND_MEANS``).
Band = Literal["under", "marginal", "over", "far_over", "unrated"]
BAND_ORDER: tuple[Band, ...] = ("under", "marginal", "over", "far_over", "unrated")
BAND_MEANS: Mapping[Band, str] = {
    "under": "at or below the threshold as it is now",
    "marginal": "within 25% of the threshold: below the triage floor",
    "over": "more than 25% over, up to double",
    "far_over": "more than double the threshold",
    "unrated": "not known to have been over today's threshold then, or the metric has none",
}


@dataclass(frozen=True)
class Measured:
    """One repo as the hub measures it now, as much as judging a decision needs."""

    coverage: Coverage
    # Every decided finding still measured at its tip, by key: not a window's
    # findings, which leave out a dependency older than the window
    # (``measured_findings``). A decided key that is not here is gone.
    rows: Mapping[str, Finding] = field(default_factory=dict)
    # The keys whose exception file allows less than the code now measures.
    lapsed: frozenset[str] = frozenset()
    # The repo's review threshold for a metric (None: it has none).
    threshold: Callable[[str], int | None] = lambda _metric: None
    # What a finding (metric, target) measured at the last commit made before
    # a moment, None where that is not sure (``findings.value_before``).
    value_before: Callable[[str, str, datetime.datetime], int | None] = lambda *_: None

    @property
    def judged(self) -> bool:
        """Whether the hub has measurements a decision can be compared with."""
        return self.coverage.state in ("current", "behind")


def measured(
    history: FindingHistory | None,
    coverage: Coverage,
    today: datetime.date,
    decided: Collection[tuple[str, str]],
) -> Measured:
    """``Measured`` for one repo, from the whole of the history the hub keeps.

    ``decided`` is every (metric, target) a task decided there (``decided_in``):
    only those are looked up, so a repo's undecided dependencies cost nothing.
    """
    if history is None or history.error:
        return Measured(coverage)
    tip: Mapping[str, Any] = history.tip
    lapsed = frozenset(
        f"{history.repo}|{review.metric}|{review.target}"
        for review in exception_reviews(history)
        if review.state == "lapsed"
    )
    return Measured(
        coverage,
        {row.key: row for row in measured_findings(history, today, decided)},
        lapsed,
        lambda metric: threshold_of(tip, metric),
        value_before(history),
    )


@dataclass(frozen=True)
class Outcome:
    """One finding one completed task decided."""

    repo: str
    metric: str
    target: str
    verdict: str  # one of ``VERDICT_ORDER``
    held: Held
    band: Band
    alert: str  # one of ``ALERT_ORDER``
    task: str
    decided_at: str


@dataclass(frozen=True)
class Tally:
    """Every decided finding the hub can place.

    ``left_out`` counts the ones it cannot: a key that is not
    ``repo|metric|target``, a repo the hub does not know (one since removed
    from its config), a metric it does not measure. Left out, and said so.
    """

    outcomes: tuple[Outcome, ...]
    left_out: int = 0

    @property
    def tasks(self) -> int:
        return len({outcome.task for outcome in self.outcomes})

    @property
    def not_held(self) -> tuple[Outcome, ...]:
        """The decisions that did not settle their finding, newest first."""
        failed = (o for o in self.outcomes if o.held in NOT_HELD)
        return tuple(sorted(failed, key=lambda o: o.decided_at, reverse=True))


def _band(value: int | None, threshold: int | None) -> Band:
    if value is None or not threshold:
        return "unrated"
    over = value / threshold
    if over <= 1:
        return "under"
    if over <= triage.MARGINAL_OVER:
        return "marginal"
    return "over" if over <= FAR_OVER else "far_over"


def _parts(key: str) -> tuple[str, str, str] | None:
    """``repo|metric|target`` apart, or None where the key is not one (untrusted)."""
    repo, _, rest = key.partition("|")
    metric, _, target = rest.partition("|")
    return (repo, metric, target) if repo and metric and target else None


def decided_in(keys: Iterable[str]) -> dict[str, set[tuple[str, str]]]:
    """The (metric, target) of each finding key, by repo; a key that is not
    ``repo|metric|target`` is left out."""
    found: dict[str, set[tuple[str, str]]] = {}
    for repo, metric, target in filter(None, map(_parts, keys)):
        found.setdefault(repo, set()).add((metric, target))
    return found


def _placed(
    log: Iterable[tuple[str, triage.Recorded]], fleet: Mapping[str, Measured]
) -> tuple[list[tuple[str, triage.Recorded]], int]:
    """The entries that are a decision about a finding the hub can place, each
    once, and how many it cannot place.

    A finding a task lists and cannot decide is neither: the task says
    nothing about it (``triage.decision_state``, ``inapplicable``).
    """
    kept: dict[tuple[str, str], triage.Recorded] = {}
    left_out = 0
    for key, recorded in log:
        parts = _parts(key)
        if parts is None or parts[0] not in fleet or not measures(parts[1]):
            left_out += 1
        elif triage.answers(recorded, parts[1]):
            kept.setdefault((key, recorded.task), recorded)
    return [(key, recorded) for (key, _), recorded in kept.items()], left_out


def _newest(log: Iterable[tuple[str, triage.Recorded]]) -> dict[str, triage.Recorded]:
    """Each finding's newest decision. Of two completed at the same moment,
    the one filed later, so the answer does not depend on the order listed."""
    found: dict[str, triage.Recorded] = {}
    for key, recorded in log:
        held = found.get(key)
        age = (recorded.at, recorded.filed, recorded.task)
        if held is None or age > (held.at, held.filed, held.task):
            found[key] = recorded
    return found


# What the triage rule's answer about a finding still measured is called here.
_HELD_AS: Mapping[triage.DecisionState, Held] = {
    "stands": "stands",
    "grew": "grew",
    "not_landed": "not_landed",
}


def _measured_when_filed(
    metric: str, target: str, recorded: triage.Recorded, there: Measured
) -> int | None:
    """What the hub's history has for the finding as its task was filed."""
    filed = triage.instant(recorded.filed)
    if filed is None or "T" not in recorded.filed:  # a day alone is no baseline
        return None
    return there.value_before(metric, target, filed)


def _value_when_filed(
    metric: str, target: str, recorded: triage.Recorded, there: Measured
) -> int | None:
    """What the finding measured when its task was filed, as far as anything says.

    The history first, then what the task records. A refactor's record says
    nothing of it: it is corrected, on completion, to what the change left.
    """
    value = _measured_when_filed(metric, target, recorded, there)
    if value is None and recorded.verdict != triage.REFACTOR:
        return recorded.value
    return value


def _smaller(finding: Finding, recorded: triage.Recorded, there: Measured) -> bool:
    """Whether the finding ends smaller than its task found it.

    The value now against the last one measured before the task was filed,
    not any fall in between: on a busy file a value that rose while the task
    was open and came part of the way back has not improved. Whether the
    work landed at all is the other question (``triage.landed``), and any
    fall answers that.
    """
    before = _measured_when_filed(finding.metric, finding.target, recorded, there)
    return before is not None and finding.value is not None and finding.value < before


@dataclass(frozen=True)
class _Judge:
    """What saying what became of one decision needs from all the others."""

    newest: Mapping[str, triage.Recorded]
    shown: frozenset[str]
    now: datetime.datetime | None
    grace: datetime.timedelta

    def held(self, key: str, recorded: triage.Recorded, there: Measured) -> Held:
        if self.newest[key].task != recorded.task:
            return "superseded"
        if not there.judged:
            return "unknown"
        finding = there.rows.get(key)
        if finding is None:
            return "resolved"
        if recorded.verdict == ACCEPT and key in there.lapsed:
            return "lapsed"
        state = triage.decision_state(finding, self.newest, self.now, self.shown, self.grace)
        if state == "stands" and _smaller(finding, recorded, there):
            return "smaller"
        return _HELD_AS.get(state, "unverified")


def _judge(
    placed: Sequence[tuple[str, triage.Recorded]],
    fleet: Mapping[str, Measured],
    now: datetime.datetime | None,
    grace: datetime.timedelta,
) -> _Judge:
    newest = _newest(placed)
    judged = [repo for repo in fleet.values() if repo.judged]
    rows = [row for repo in judged for row in repo.rows.values()]
    # A repo the hub cannot judge shows nothing: its findings are not gone.
    seen = {k: r for k, r in newest.items() if fleet[k.partition("|")[0]].judged}
    return _Judge(newest, triage.landed(rows, seen), now, grace)


def tally(
    log: Iterable[tuple[str, triage.Recorded]],
    fleet: Mapping[str, Measured],
    now: datetime.datetime | None = None,
    grace: datetime.timedelta = triage.REFACTOR_GRACE,
) -> Tally:
    """Each finding each completed task decided, and what became of it.

    ``log`` is every completed finding task once per finding key it is about,
    as the triage rule reads a decision, and ``fleet`` each registered repo
    as it measures now. A decision is compared with the code only while it is
    its finding's newest: an earlier one is ``superseded``.
    """
    placed, left_out = _placed(log, fleet)
    judge = _judge(placed, fleet, now, grace)

    def outcomes() -> Iterator[Outcome]:
        for key, recorded in placed:
            repo, metric, target = key.split("|", 2)
            there = fleet[repo]
            value = _value_when_filed(metric, target, recorded, there)
            yield Outcome(
                repo=repo,
                metric=metric,
                target=target,
                verdict=recorded.verdict or UNREADABLE,
                held=judge.held(key, recorded, there),
                band=_band(value, there.threshold(metric)),
                alert=recorded.alert or UNRECORDED,
                task=recorded.task,
                decided_at=recorded.at,
            )

    return Tally(tuple(outcomes()), left_out)


# ── Counting ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class VerdictCount:
    """The findings that got one verdict: how many, what became of them
    (``held``), how far over their threshold they were (``over``) and what
    their outcomes say of the alert (``alerts``)."""

    count: int
    held: Mapping[str, int]
    over: Mapping[str, int]
    alerts: Mapping[str, int]


@dataclass(frozen=True)
class Split:
    """The decided findings of one metric, or of one repo."""

    name: str
    decided: int
    # Too few decided findings to say much (fewer than ``MIN_SAMPLE``).
    small_sample: bool
    verdicts: Mapping[str, VerdictCount]
    alerts: Mapping[str, int]

    @property
    def left_as_is(self) -> float:
        """The share of the decided findings that ended in accept or leave."""
        kept = self.verdicts[ACCEPT].count + self.verdicts["leave"].count
        return kept / self.decided if self.decided else 0.0


def _counted(values: Iterable[str], order: Sequence[str]) -> dict[str, int]:
    """How often each value occurs, in ``order``, without the ones that never do."""
    seen = Counter(values)
    return {name: seen[name] for name in order if seen[name]}


def count(name: str, outcomes: Sequence[Outcome]) -> Split:
    """``outcomes`` counted as one group called ``name``."""
    verdicts = {}
    for verdict in VERDICT_ORDER:
        given = [o for o in outcomes if o.verdict == verdict]
        verdicts[verdict] = VerdictCount(
            len(given),
            _counted((o.held for o in given), HELD_ORDER),
            _counted((o.band for o in given), BAND_ORDER),
            _counted((o.alert for o in given), ALERT_ORDER),
        )
    alerts = _counted((o.alert for o in outcomes), ALERT_ORDER)
    return Split(name, len(outcomes), len(outcomes) < MIN_SAMPLE, verdicts, alerts)


def split(outcomes: Iterable[Outcome], by: Literal["metric", "repo"]) -> list[Split]:
    """The outcomes counted per metric or per repo, the most decided first."""
    groups: dict[str, list[Outcome]] = {}
    for outcome in outcomes:
        groups.setdefault(getattr(outcome, by), []).append(outcome)
    splits = [count(name, rows) for name, rows in groups.items()]
    return sorted(splits, key=lambda s: (-s.decided, s.name))
