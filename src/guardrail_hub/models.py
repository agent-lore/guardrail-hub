"""Frozen value types shared across the hub.

These are pure data — no I/O, no behaviour beyond trivial derived properties —
so every tier can import them without dragging in git or the web stack.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

# held: a non-zero budget at its measured count. slack: the count is below it.
BudgetLevel = Literal["ok", "held", "slack", "breach", "unknown"]
DriftStatus = Literal["same", "differs", "missing", "extra", "error"]


# "Title (#123)" (GitHub squash: the trailing suffix only, so a title that cites
# another PR still names its own) or "Merge pull request #123 from ..." (merge commit).
_PR_REFERENCE = re.compile(r"^Merge pull request #(?P<merge>\d+)\b|\(#(?P<squash>\d+)\)\s*$")


@dataclass(frozen=True)
class RepoEntry:
    """One registered repo from the hub config.

    ``subdir`` supports monorepos: the kit instance (tests/guardrail/, docs/)
    lives under ``path/subdir`` while git operations stay on the checkout at
    ``path``. One checkout can register several entries with distinct subdirs.
    """

    name: str
    path: Path
    family: str = "default"
    default_branch: str = "main"
    subdir: str = ""
    # Lithos project slug for tasks raised from this repo's findings ("" = none).
    lithos_project: str = ""

    @property
    def root(self) -> Path:
        """The project root the kit instance sees (== path unless subdir is set)."""
        return self.path / self.subdir if self.subdir else self.path


@dataclass(frozen=True)
class RepoStatus:
    """Where a repo checkout is right now (badges, not gates).

    ``managed``/``fetched_at``/``fetch_error`` describe a hub-managed clone:
    when the snapshot came from one, ``branch``/``dirty`` describe the clone
    (anomalies there signal clone corruption, not user activity).
    """

    present: bool
    is_git: bool = False
    branch: str = ""
    on_default_branch: bool = False
    dirty: bool = False
    head_sha: str = ""
    error: str = ""
    managed: bool = False
    fetched_at: str = ""
    fetch_error: str = ""

    @property
    def readable(self) -> bool:
        """Whether the checkout answered: not for a missing directory, something
        that is not a repository, or a git failure. ``error`` alone does not
        say: a repo that is read and has no metrics yet carries one too."""
        return bool(self.head_sha)


@dataclass(frozen=True)
class Measurement:
    """One commit measured by the hub's canonical analyzer, or why it could not be."""

    sha: str
    status: str  # "measured" | "failed"
    metrics: Mapping[str, Any] = field(default_factory=dict)
    error: str = ""
    # Commit whose architecture.toml was applied when this one predates the kit.
    borrowed_config: str = ""


@dataclass(frozen=True)
class MainlineCommit:
    """One first-parent commit of the default branch, as the revision picker lists it."""

    sha: str
    date: str
    subject: str

    @property
    def pr(self) -> str:
        """The pull request a squash or merge commit names (``#123``), or ""."""
        match = _PR_REFERENCE.search(self.subject)
        return f"#{match['merge'] or match['squash']}" if match else ""


@dataclass(frozen=True)
class MetricPoint:
    """One mainline commit's metrics snapshot: hub-measured, or as committed."""

    sha: str
    date: datetime.date
    metrics: Mapping[str, Any]
    timestamp: str = ""
    status: str = "measured"
    error: str = ""
    # Commit whose architecture.toml the hub applied (a pre-adoption commit).
    borrowed_config: str = ""


@dataclass(frozen=True)
class BudgetStatus:
    """A single [budgets] entry compared against the measured metrics."""

    key: str
    budget: int
    actual: int | None
    headroom: int | None
    level: BudgetLevel
    policy: str = "review"
    # What to do about a key the kit removed, in the kit's words ("" otherwise).
    note: str = ""


@dataclass(frozen=True)
class ComponentRow:
    """Per-component stats merged from the metrics snapshot's three sections."""

    name: str
    tier: str
    modules: int
    lines: int
    sloc: int
    fan_in: int
    fan_out: int
    instability: float | None
    max_complexity: int
    functions_over_10: int


@dataclass(frozen=True)
class RepoSnapshot:
    """Everything the dashboard shows for one repo's current worktree state."""

    entry: RepoEntry
    status: RepoStatus
    schema: int | None = None
    metrics: Mapping[str, Any] | None = None
    budgets: tuple[BudgetStatus, ...] = ()
    components: tuple[ComponentRow, ...] = ()
    docs: tuple[str, ...] = ()
    measurement_status: str = "legacy"
    measurement_note: str = ""
    architecture: Mapping[str, Any] = field(default_factory=dict)
    # Where ``metrics`` came from: "hub" (measured by the hub at HEAD),
    # "committed" (the repo's own docs/generated/metrics.json), or "".
    source: str = ""

    @property
    def has_metrics(self) -> bool:
        return self.metrics is not None


@dataclass(frozen=True)
class CommitConvention:
    """How far a repo's mainline subjects follow the commit convention.

    ``prefixed`` of the ``commits`` read open with a conventional type
    (``fix:``, ``feat(scope):``, ...). A fix can only be counted where the
    subject says so: ``partial`` marks a repo where too few do.
    """

    prefixed: int = 0
    commits: int = 0
    partial: bool = True


@dataclass(frozen=True)
class FixChurn:
    """The part of a module's churn that came from fixes.

    ``churn`` and ``commits`` count the commits whose subject opens with
    ``fix``; ``share`` is those commits over all the module's commits. Where
    ``convention.partial`` is true the figures are a lower bound, and zero
    does not mean the module was never fixed.
    """

    churn: float = 0.0
    commits: int = 0
    share: float = 0.0
    convention: CommitConvention = CommitConvention()


@dataclass(frozen=True)
class ModuleHotspot:
    """Where risk concentrates: decay-weighted mainline churn x complexity.

    ``churn`` is recency-decayed line churn from real numstat history;
    ``score`` normalizes it by module size where per-module metrics exist
    (churn density x complexity), else falls back to the raw product.
    ``fixes`` is evidence of what the complexity has cost. It never moves
    ``score``.
    """

    module: str
    component: str
    churn: float
    commits: int
    sloc: int
    max_complexity: int
    score: float
    method: str = "churn density x module complexity"
    fixes: FixChurn = FixChurn()


@dataclass(frozen=True)
class CouplingPair:
    """Two modules in different components that keep changing in the same commits."""

    module_a: str
    component_a: str
    module_b: str
    component_b: str
    co_changes: int
    changes_a: int
    changes_b: int
    strength: float  # co_changes / min(changes_a, changes_b)
    weighted_co: float = 0.0  # co-changes decay-weighted by commit recency


@dataclass(frozen=True)
class BudgetEvent:
    """One change to a [budgets] value or an accepted exception in a repo's history.

    ``source`` is "budget" (a ``[budgets]`` key) or "exception" (one accepted
    finding, keyed ``metric: target``; its value is the exception's limit, None
    for an exception without one, such as a dependency). ``change`` records
    presence explicitly, since a limitless exception is None on both sides.
    """

    key: str
    old: int | None
    new: int | None
    sha: str
    date: datetime.date
    source: Literal["budget", "exception"] = "budget"
    change: Literal["", "added", "removed", "changed"] = ""

    @property
    def kind(self) -> Literal["raise", "lower", "added", "removed", "changed"]:
        if self.change:
            return self.change
        if self.old is None:
            return "added"
        if self.new is None:
            return "removed"
        return "raise" if self.new > self.old else "lower"


@dataclass(frozen=True)
class FileDrift:
    """Drift verdict for one kit file in one repo."""

    path: str
    role: str
    status: DriftStatus
    detail: str = ""
    # The same in logic, with other comments, docstrings or literal splits: not drift.
    text_differs: bool = False


@dataclass(frozen=True)
class DriftReport:
    """Kit drift for one repo: canonical version vs what the repo has."""

    repo: str
    kit_version: str
    installed_version: str
    files: tuple[FileDrift, ...] = field(default_factory=tuple)
    # Why nothing was compared ("" when it was): the checkout is not there or
    # could not be read. Such a report has no files, and that is not "clean".
    unread: str = ""

    @property
    def clean(self) -> bool:
        return not self.unread and all(f.status in ("same", "extra") for f in self.files)

    @property
    def written_differently(self) -> tuple[str, ...]:
        """Kit files the same in logic whose text is not the canonical kit's."""
        return tuple(f.path for f in self.files if f.text_differs)
