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
dates of the recorded decisions).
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

_STATUS_ORDER: dict[Status, int] = {"new": 0, "worsened": 1, "standing": 2}


def marginal(finding: Finding) -> bool:
    """Standing and barely over: not worth a refactor or an exception on its own."""
    return (
        finding.status == "standing"
        and finding.threshold is not None
        and finding.over <= MARGINAL_OVER
    )


def settled(finding: Finding, decided: Mapping[str, str]) -> bool:
    """A recorded decision about the finding still stands.

    ``decided`` maps a finding's key to when its newest decision was recorded
    (an ISO timestamp; one without an offset is read as UTC). The decision
    stands while the value has not risen since: code that grew after it was
    decided is a new question. When the retained history shows no rise at all
    (``grew_at`` is None), any recorded decision stands. Otherwise a decision
    whose time cannot be read settles nothing.
    """
    recorded = decided.get(finding.key)
    if recorded is None or finding.grew_at is None:
        return recorded is not None
    try:
        when = datetime.datetime.fromisoformat(recorded)
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.UTC)
    return when >= finding.grew_at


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
    findings: Iterable[Finding], decided: Mapping[str, str] | None = None
) -> list[Cluster]:
    """Group findings into clusters, the highest-scoring cluster first.

    ``decided`` is when each finding's newest decision was recorded, by finding
    key (see ``settled``); without it no cluster is ``decided``.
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
