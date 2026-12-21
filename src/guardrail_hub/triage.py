"""Findings grouped into the decisions they ask for.

A finding is one number over one threshold; a decision is about a file. A
function that is both long and complex is one question, and so are the six
over-threshold functions of one module: whoever refactors or accepts one
reads them all. So the unit of work is the cluster: every finding in one
file, or every new dependency in one repo.

Most standing findings sit just over their threshold. Those are below the
triage floor: reported, never queued, so nobody refactors or writes an
exception file for code whose only fault is being 10% over a number.

A decision somebody recorded keeps a cluster out of the queue too, for as long
as it still describes the code: until a finding it covers grows again.

Pure over ``Finding`` rows: no git, no cache, no Lithos (the caller passes the
recorded decisions).
"""

from __future__ import annotations

import datetime
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from guardrail_hub.findings import Finding, Status

# A standing finding within 25% of its threshold is below the triage floor.
MARGINAL_OVER = 1.25
# The cluster that holds a repo's new cross-component dependencies.
DEPENDENCIES = "dependencies"

# act: something here is worth a decision. watch: every undecided open finding
# is marginal. decided: a recorded decision still stands for every open
# finding. accepted: an exception already covers every finding.
Band = Literal["act", "watch", "decided", "accepted"]

# none: nobody recorded a decision. stands: one was, and the finding is no
# bigger than it was then. grew: the value rose after it. unverified: the hub
# cannot tell, because the history it keeps starts after the decision.
DecisionState = Literal["none", "stands", "grew", "unverified"]


@dataclass(frozen=True)
class Recorded:
    """A finding's newest recorded decision, as much as the rule needs.

    ``at`` is when it was recorded (an ISO timestamp; one without an offset is
    read as UTC). ``value`` is what the finding measured when its task was
    drafted, where the task says so.
    """

    at: str
    value: int | None = None


_STATUS_ORDER: dict[Status, int] = {"new": 0, "worsened": 1, "standing": 2}


def marginal(finding: Finding) -> bool:
    """Standing and barely over: not worth a refactor or an exception on its own."""
    return (
        finding.status == "standing"
        and finding.threshold is not None
        and finding.over <= MARGINAL_OVER
    )


def _instant(stamp: str) -> datetime.datetime | None:
    try:
        when = datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return when.replace(tzinfo=datetime.UTC) if when.tzinfo is None else when


def _grown(finding: Finding, recorded: Recorded) -> bool | None:
    """Whether the finding measures more than when its decision's task was drafted.

    None when the task recorded no value, or the finding has none (a dependency).
    """
    if recorded.value is None or finding.value is None:
        return None
    return finding.value > recorded.value


def _made_since(finding: Finding, when: datetime.datetime | None) -> bool:
    """The decision was recorded at or after the point the history vouches from."""
    since = finding.grew_at or finding.history_from
    return when is not None and since is not None and when >= since


def decision_state(finding: Finding, decided: Mapping[str, Recorded]) -> DecisionState:
    """Whether the finding's recorded decision still describes the code.

    A decision stands while the finding has not grown since: code that grew
    after it was decided is a new question. Two pieces of evidence show that,
    and either is enough.

    The value the task recorded: a finding no bigger than that has not grown,
    however much history the hub keeps.

    The history: a decision recorded at or after the last rise (``grew_at``)
    was made about the code as it is. With no rise in the history, that holds
    only for a decision recorded since the history starts (``history_from``).
    A rise before that start is invisible, so an older decision is
    ``unverified``, not standing: a finding decided at 14 that has measured 20
    for longer than the history is kept must not look decided.
    """
    recorded = decided.get(finding.key)
    if recorded is None:
        return "none"
    grown, when = _grown(finding, recorded), _instant(recorded.at)
    if grown is False or _made_since(finding, when):
        return "stands"
    seen_rising = finding.grew_at is not None and when is not None
    return "grew" if grown or seen_rising else "unverified"


def settled(finding: Finding, decided: Mapping[str, Recorded]) -> bool:
    """A recorded decision about the finding still stands (see ``decision_state``)."""
    return decision_state(finding, decided) == "stands"


@dataclass(frozen=True)
class Cluster:
    """Every finding in one file (or every new dependency in one repo)."""

    repo: str
    id: str  # the file's path, or DEPENDENCIES
    path: str
    module: str
    findings: tuple[Finding, ...]
    # Keys of the findings whose recorded decision still stands.
    settled: frozenset[str] = frozenset()

    @property
    def open(self) -> tuple[Finding, ...]:
        """The findings no exception accepts."""
        return tuple(f for f in self.findings if not f.accepted)

    @property
    def pending(self) -> tuple[Finding, ...]:
        """The open findings still waiting for a decision."""
        return tuple(f for f in self.open if f.key not in self.settled)

    @property
    def band(self) -> Band:
        if not self.open:
            return "accepted"
        if not self.pending:
            return "decided"
        return "watch" if all(marginal(f) for f in self.pending) else "act"

    @property
    def status(self) -> Status:
        """The most urgent status among the findings still to decide."""
        rows = self.pending or self.open or self.findings
        return min((f.status for f in rows), key=_STATUS_ORDER.__getitem__)

    @property
    def score(self) -> float:
        """The cluster ranks as its worst open finding does.

        Decided findings count too, so recording a decision never reorders
        the ranking under someone who is paging through it.
        """
        return max((f.score for f in self.open), default=0.0)

    @property
    def worst(self) -> Finding:
        """The finding to look at first: the worst still to decide."""
        rows = self.pending or self.open or self.findings
        return max(rows, key=lambda f: f.score)

    @property
    def targets(self) -> dict[str, tuple[Finding, ...]]:
        """The findings by function, module or dependency, worst target first."""
        grouped: dict[str, list[Finding]] = {}
        for finding in sorted(self.findings, key=lambda f: -f.score):
            grouped.setdefault(finding.target, []).append(finding)
        return {target: tuple(rows) for target, rows in grouped.items()}


def _cluster_id(finding: Finding) -> str:
    return finding.path or finding.module or DEPENDENCIES


def cluster_findings(
    findings: Iterable[Finding], decided: Mapping[str, Recorded] | None = None
) -> list[Cluster]:
    """Group findings into clusters, the highest-scoring cluster first.

    ``decided`` is each finding's newest recorded decision, by finding key
    (see ``decision_state``); without it no cluster is ``decided``.
    """
    decided = decided or {}
    grouped: dict[tuple[str, str], list[Finding]] = {}
    for finding in findings:
        grouped.setdefault((finding.repo, _cluster_id(finding)), []).append(finding)
    clusters = [
        Cluster(
            repo=repo,
            id=cluster_id,
            path=rows[0].path,
            module=next((f.module for f in rows if f.module), ""),
            findings=tuple(rows),
            settled=frozenset(f.key for f in rows if settled(f, decided)),
        )
        for (repo, cluster_id), rows in grouped.items()
    ]
    return sorted(clusters, key=lambda c: (-c.score, c.repo, c.id))


def work_queue(
    clusters: Iterable[Cluster], *, include_watch: bool = False, include_decided: bool = False
) -> list[Cluster]:
    """The clusters worth a decision.

    ``include_watch`` adds those below the floor, ``include_decided`` those
    whose recorded decision still stands.
    """
    wanted = {"act"} | ({"watch"} if include_watch else set())
    wanted |= {"decided"} if include_decided else set()
    return [c for c in clusters if c.band in wanted]


def ranked_after(
    ranked: Sequence[Cluster], queue: Sequence[Cluster], repo: str, cluster_id: str
) -> list[Cluster] | None:
    """The queue's clusters that rank below the named one.

    ``ranked`` is every cluster, as ``cluster_findings`` ordered them. The
    named cluster marks a position in that ranking, whether or not it is still
    in the queue: a decision recorded between two pages takes a cluster out of
    the queue without moving the ones below it. None when it is not ranked any
    more (its findings are gone, or the hub measured a newer commit).
    """
    position = next((i for i, c in enumerate(ranked) if (c.repo, c.id) == (repo, cluster_id)), None)
    if position is None:
        return None
    below = {(c.repo, c.id) for c in ranked[position + 1 :]}
    return [c for c in queue if (c.repo, c.id) in below]
