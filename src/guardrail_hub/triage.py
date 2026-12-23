"""Findings grouped into the decisions they ask for.

A finding is one number over one threshold; a decision is about a file. A
function that is both long and complex is one question, and so are the six
over-threshold functions of one module: whoever refactors or accepts one
reads them all. So the unit of work is the cluster: every finding in one
file, or every new dependency in one repo. A private reach is a finding about
the module reached into, so it joins that file's cluster: one question about
one interface. A cycle belongs to no one file and is a cluster of its own.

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
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from guardrail_hub.findings import (
    COMPONENT_CYCLE,
    CYCLE_JOIN,
    CYCLES,
    Finding,
    Status,
    metric_of,
    one_question,
)

# A standing finding within 25% of its threshold is below the triage floor.
MARGINAL_OVER = 1.25
# The cluster that holds a repo's new cross-component dependencies.
DEPENDENCIES = "dependencies"
# What a cycle's cluster id starts with, before its kind and its members:
# "cycle:components:Common+Config", "cycle:modules:pkg.a+pkg.b".
CYCLE = "cycle:"

# act: something here is worth a decision. watch: every undecided open finding
# is marginal. decided: a recorded decision still stands for every open
# finding. accepted: an exception already covers every finding.
Band = Literal["act", "watch", "decided", "accepted"]

# none: nobody recorded a decision. stands: one was, and the finding has not
# grown since. grew: the history shows it rising after the decision. unverified:
# the hub cannot tell, because the history it keeps starts after the decision.
# inapplicable: the task was filed for a finding that asks a different question.
# not_landed: the decision was to refactor, and the measurements show no change.
DecisionState = Literal["none", "stands", "grew", "unverified", "inapplicable", "not_landed"]
# How long after its task is completed a refactor may take to reach the
# mainline before the hub says it never landed, unless the hub's config says
# otherwise (``[lithos] refactor_grace_days``).
REFACTOR_GRACE = datetime.timedelta(days=14)
REFACTOR = "refactor"


@dataclass(frozen=True)
class Recorded:
    """A finding's newest recorded decision, as much as the rule needs.

    ``at`` is when its task was completed (an ISO timestamp; one without an
    offset is read as UTC). ``value`` is what the task says the finding
    measured: filled in when the task was drafted, so it describes the code
    before a refactor unless whoever completed the task corrected it.
    ``about`` is the key of the finding the task was filed for, which may be
    another one in the same file (empty: not known, taken to be this one).
    ``verdict`` is what the task says was decided ("" where it does not say),
    and ``filed`` when the task was created: a refactor is looked for from then.
    ``task`` is the task's id: one task can decide several findings in a file.
    ``alert`` is whether the task says the alert was worth raising ("" where
    it does not): no rule here reads it, and the count of outcomes does.
    """

    at: str
    value: int | None = None
    about: str = ""
    verdict: str = ""
    filed: str = ""
    task: str = ""
    alert: str = ""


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


def _measured(finding: Finding, when: datetime.datetime | None) -> DecisionState | None:
    """What the history says of a decision recorded at ``when``; None when it cannot.

    A rise or a reappearance after the decision is growth. A decision recorded
    at or after the last rise (``grew_at``) was made about the code as it is.
    With no rise in the history that holds only from where the history starts
    (``history_from``): a rise before that start cannot be seen.
    """
    if when is None:
        return None
    if finding.grew_at is not None:
        return "grew" if finding.grew_at > when else "stands"
    reaches_back = finding.history_from is not None and when >= finding.history_from
    return "stands" if reaches_back else None


def _fell_since(finding: Finding, filed: datetime.datetime | None) -> bool:
    return filed is not None and finding.fell_at is not None and finding.fell_at >= filed


def smaller(finding: Finding, recorded: Recorded) -> bool:
    """Whether the finding has got smaller at some commit since its task was filed."""
    return _fell_since(finding, _instant(recorded.filed))


def answers(recorded: Recorded, metric: str) -> bool:
    """Whether the recorded decision can be about a finding of ``metric``."""
    return not recorded.about or one_question(metric, metric_of(recorded.about))


def landed(
    findings: Iterable[Finding], decided: Mapping[str, Recorded], at_tip: Collection[str] = ()
) -> frozenset[str]:
    """The tasks whose work the measurements show.

    One task is one decision, however many findings in a file it covers: a
    refactor that removed one of them and left another as it was did land. So
    a task has landed when any finding it decides is gone, or has got smaller
    since the task was filed. A finding the task lists and cannot decide (see
    ``decision_state``) says nothing about it either way.

    Gone means measured no longer, and ``findings`` alone cannot say that:
    they are a window's, which leaves out a dependency older than the window
    though it is still in the code. ``at_tip`` is the key of everything
    measured at each repo's tip (``findings.Coverage.at_tip``); without it
    ``findings`` must be all there is.
    """
    present = {f.key: f for f in findings}
    shown = set()
    for key, recorded in decided.items():
        if not answers(recorded, metric_of(key)):
            continue
        finding = present.get(key)
        gone = finding is None and key not in at_tip
        if gone or (finding is not None and smaller(finding, recorded)):
            shown.add(recorded.task)
    return frozenset(shown - {""})


def _never_landed(
    finding: Finding, recorded: Recorded, overdue: datetime.datetime, shown: frozenset[str]
) -> bool:
    """A decision to refactor that the measurements do not show, past its grace period.

    A refactor that reached the mainline made this finding smaller at some
    commit since its task was filed, or did so to another finding the same
    task decides (``shown``, from ``landed``). Only a history that reaches
    back to the filing can show there was none: where it starts later, or the
    task does not say when it was filed, the refactor may have landed out of
    sight. ``overdue`` is the latest a task can have been completed and be
    past its grace period.
    """
    done, filed = _instant(recorded.at), _instant(recorded.filed)
    if recorded.verdict != REFACTOR or done is None or filed is None:
        return False
    if done >= overdue or recorded.task in shown:
        return False
    if finding.history_from is None or filed < finding.history_from:
        return False
    return not _fell_since(finding, filed)


def decision_state(
    finding: Finding,
    decided: Mapping[str, Recorded],
    now: datetime.datetime | None = None,
    shown: frozenset[str] = frozenset(),
    grace: datetime.timedelta = REFACTOR_GRACE,
) -> DecisionState:
    """Whether the finding's recorded decision still describes the code.

    A decision stands while the finding has not grown since it was recorded:
    code that grew afterwards is a new question.

    Where the history reaches back to the decision, the measurements answer
    and the value in the task is not consulted. That value was written when
    the task was drafted: a function refactored from 20 to 8 and grown back to
    16 is under the 20 its task recorded, and has still grown since.

    Where the history starts after the decision, the value is all there is,
    and it vouches for one case only: a finding that still measures exactly
    that. Any other number means the code changed after the draft, on a side
    of the decision the hub cannot see, so the decision is ``unverified``, not
    standing and not grown: a finding decided at 14 that has measured 20 for
    longer than the history is kept must not look decided, and one that rose
    to 20 before it was decided must not look grown.

    A task decides only findings that take the same kind of answer as the one
    it was filed for (``findings.one_question``). Accepting a function's
    complexity with an exception file says nothing about who uses the
    module's private names, however the task lists its findings, so for those
    the decision is ``inapplicable``.

    A decision to refactor is a promise that the code will change, and
    "has not grown" cannot tell a refactor that merged from a pull request
    that was closed. So one that would otherwise stand is ``not_landed`` when
    ``grace`` has passed since its task was completed (by ``now``, default
    the current time) and neither this finding nor any other the task
    decides has got smaller or gone since the task was filed (``shown``: the
    tasks ``landed`` found, over every finding of the repo). Any other
    verdict, or none the hub can read, stands as before: accepting or leaving
    a finding promises no change.
    """
    recorded = decided.get(finding.key)
    if recorded is None:
        return "none"
    if not answers(recorded, finding.metric):
        return "inapplicable"
    state = _measured(finding, _instant(recorded.at))
    if state is None:
        unchanged = recorded.value is not None and finding.value == recorded.value
        state = "stands" if unchanged else "unverified"
    overdue = (now or datetime.datetime.now(datetime.UTC)) - grace
    never = state == "stands" and _never_landed(finding, recorded, overdue, shown)
    return "not_landed" if never else state


def settled(
    finding: Finding,
    decided: Mapping[str, Recorded],
    now: datetime.datetime | None = None,
    shown: frozenset[str] = frozenset(),
    grace: datetime.timedelta = REFACTOR_GRACE,
) -> bool:
    """A recorded decision about the finding still stands (see ``decision_state``)."""
    return decision_state(finding, decided, now, shown, grace) == "stands"


@dataclass(frozen=True)
class Cluster:
    """Every finding in one file (or every new dependency in one repo, or one cycle)."""

    repo: str
    id: str  # the file's path, DEPENDENCIES, or CYCLE and the cycle's members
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
    if finding.metric in CYCLES:
        kind = "components:" if finding.metric == COMPONENT_CYCLE else "modules:"
        return CYCLE + kind + finding.target.replace(CYCLE_JOIN, "+")
    return finding.path or finding.module or DEPENDENCIES


def cluster_findings(
    findings: Iterable[Finding],
    decided: Mapping[str, Recorded] | None = None,
    now: datetime.datetime | None = None,
    *,
    at_tip: Collection[str] = (),
    grace: datetime.timedelta = REFACTOR_GRACE,
) -> list[Cluster]:
    """Group findings into clusters, the highest-scoring cluster first.

    ``decided`` is each finding's newest recorded decision, by finding key
    (see ``decision_state``); without it no cluster is ``decided``. ``now``
    is the time a refactor's ``grace`` period is measured to (default: now).
    ``findings`` must be every finding of each repo given in its window, and
    ``at_tip`` what is measured there whatever the window (see ``landed``).
    """
    decided = decided or {}
    now = now or datetime.datetime.now(datetime.UTC)
    findings = list(findings)
    shown = landed(findings, decided, at_tip)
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
            settled=frozenset(f.key for f in rows if settled(f, decided, now, shown, grace)),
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
