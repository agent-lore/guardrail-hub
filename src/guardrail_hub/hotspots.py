"""Module hotspots: decay-weighted mainline churn where complexity lives.

Churn comes from real ``git log --numstat`` history (so a net-zero refactor
counts, unlike the old snapshot-delta derivation), weighted by recency with a
90-day half-life, and mapped to modules via :mod:`guardrail_hub.archmap` —
the same granularity as the change-coupling view. The score normalizes by
module SLOC where the snapshot carries per-module metrics (kit >= 1.5.0), so
"churn density x complexity" is roughly comparable across repos; older
snapshots fall back to the raw product with component-level complexity.

Churn does not say what kind of change it was, so each row also carries the
part that came from fixes: commits whose subject opens with the conventional
type ``fix``. Where fixes land is evidence that the complexity has cost
something. It is evidence only: it never moves ``score``, because a rank that
followed a commit-message habit would be easy to mistrust, and a repo that
does not write the type would look as if it never fixed anything. Each row
says how much of the mined history carries a type at all.

Determinism: commit age is measured against the newest commit in the mined
window — never wall clock — so the result is a pure function of ``ref`` and
cacheable by tip sha.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from guardrail_hub import archmap, gitio
from guardrail_hub.gitio import CommitChange
from guardrail_hub.models import CommitConvention, FixChurn, ModuleHotspot, RepoEntry

HALF_LIFE_DAYS = 90
MAX_COMMITS = 1000
# Mega-commits (mass refactors, formatting sweeps) are activity, not risk
# signal (Tornhill's standard guard) — same threshold as the coupling view.
MAX_COMMIT_MODULES = 25

# The Conventional Commits types (the Angular set). A subject follows the
# convention only when it opens with one of these: "Note: ..." is prose.
CONVENTIONAL_TYPES = frozenset(
    {"build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test"}
)
FIX_TYPE = "fix"
# Under this share of typed subjects, most of a repo's fixes would not say
# so: its fix figures are marked partial instead of read as "few fixes".
MIN_CONVENTION_SHARE = 0.6

_TYPED = re.compile(r"([A-Za-z]+)(?:\([^()]*\))?!?:\s")


def decay_weight(age_days: int) -> float:
    """Recency weight: 1.0 for the newest commit, halving every 90 days."""
    return 0.5 ** (age_days / HALF_LIFE_DAYS)


def commit_type(subject: str) -> str | None:
    """The conventional type a commit subject opens with, or None.

    ``fix: x``, ``fix(scope): x`` and ``fix!: x`` are fixes. ``revert: fix: x``
    is a revert and git's own ``Revert "fix: x"`` carries no type, so undoing
    a fix is never counted as one. Nothing else in a subject is read.
    """
    match = _TYPED.match(subject)
    kind = match.group(1).lower() if match else None
    return kind if kind in CONVENTIONAL_TYPES else None


def convention_of(commits: Sequence[CommitChange]) -> CommitConvention:
    """How many of the mined commits say what kind of change they are."""
    prefixed = sum(1 for _, subject, _ in commits if commit_type(subject) is not None)
    partial = not commits or prefixed / len(commits) < MIN_CONVENTION_SHARE
    return CommitConvention(prefixed=prefixed, commits=len(commits), partial=partial)


@dataclass(frozen=True)
class _Churn:
    """Per module, over the mined window: decay-weighted lines and commit
    counts, for every commit and for the fixes among them."""

    lines: Mapping[str, float]
    commits: Mapping[str, int]
    fix_lines: Mapping[str, float]
    fix_commits: Mapping[str, int]


def _module_churn(arch: archmap.ArchMap, files: Sequence[tuple[str, int]]) -> dict[str, int]:
    churn: dict[str, int] = {}
    for path, lines in files:
        module = arch.module_of(path)
        if module is not None:
            churn[module] = churn.get(module, 0) + lines
    return churn


def _weighted_churn(arch: archmap.ArchMap, commits: Sequence[CommitChange]) -> _Churn:
    dates = [datetime.date.fromisoformat(date) for date, _, _ in commits]
    newest = max(dates)
    lines: defaultdict[str, float] = defaultdict(float)
    fix_lines: defaultdict[str, float] = defaultdict(float)
    counts: Counter[str] = Counter()
    fix_counts: Counter[str] = Counter()
    for date, (_, subject, files) in zip(dates, commits, strict=True):
        per_module = _module_churn(arch, files)
        if not per_module or len(per_module) > MAX_COMMIT_MODULES:
            continue
        weight = decay_weight((newest - date).days)
        is_fix = commit_type(subject) == FIX_TYPE
        for module, changed in per_module.items():
            lines[module] += weight * changed
            counts[module] += 1
            if is_fix:
                fix_lines[module] += weight * changed
                fix_counts[module] += 1
    return _Churn(lines, counts, fix_lines, fix_counts)


def _mapping_at(metrics: Mapping[str, Any] | None, *keys: str) -> Mapping[str, Any] | None:
    value: Any = metrics
    for key in keys:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value if isinstance(value, Mapping) else None


def _build_row(
    module: str,
    component: str,
    churn: float,
    commits: int,
    module_stats: Mapping[str, Any] | None,
    component_cx: Mapping[str, Any] | None,
) -> ModuleHotspot | None:
    if module_stats is not None:
        stats = _mapping_at(module_stats, module)
        if stats is None:
            return None  # deleted or unscanned module — not a current hotspot
        sloc = int(stats.get("sloc", 0))
        max_cx = int(stats.get("max_complexity", 0))
        # Churn per 100 SLOC, complexity-weighted: normalized so repos of
        # different sizes rank on the same scale. max(1, …) keeps
        # complexity-free modules (C++ pre-complexity) ranked by churn.
        score = round(churn * max(1, max_cx) * 100 / max(sloc, 1), 1)
    else:
        comp_stats = _mapping_at(component_cx, component) or {}
        sloc = 0
        max_cx = int(comp_stats.get("max_complexity", 0))
        # Pre-1.5.0 snapshot (no per-module map): raw product, internally
        # consistent within the repo but not comparable across repos.
        score = round(churn * max(1, max_cx), 1)
    return ModuleHotspot(
        module=module,
        component=component,
        churn=churn,
        commits=commits,
        sloc=sloc,
        max_complexity=max_cx,
        score=score,
        method="churn density x module complexity"
        if module_stats is not None
        else "legacy raw churn x component complexity",
    )


def mine_hotspots(
    entry: RepoEntry, ref: str, metrics: Mapping[str, Any] | None
) -> tuple[ModuleHotspot, ...]:
    """Hotspot rows on ``ref``'s first-parent history, hottest first.

    ``metrics`` is the repo's latest snapshot (for per-module SLOC and
    complexity). When the snapshot has a ``modules`` map, modules absent from
    it (deleted, or outside the scanned source root) are dropped — history
    can't make something that no longer exists a hotspot.
    """
    arch = archmap.load_archmap(entry, ref)
    if arch is None:
        return ()
    commits = gitio.first_parent_numstat(entry.path, ref, MAX_COMMITS)
    if not commits:
        return ()
    churn = _weighted_churn(arch, commits)
    convention = convention_of(commits)
    module_stats = _mapping_at(metrics, "modules")
    component_cx = _mapping_at(metrics, "complexity", "components")
    rows = []
    for module in sorted(churn.lines):
        row = _build_row(
            module,
            arch.component_of(module) or "",
            round(churn.lines[module], 1),
            churn.commits[module],
            module_stats,
            component_cx,
        )
        if row is not None:
            fix_commits = churn.fix_commits.get(module, 0)
            fixes = FixChurn(
                churn=round(churn.fix_lines.get(module, 0.0), 1),
                commits=fix_commits,
                share=round(fix_commits / churn.commits[module], 2),
                convention=convention,
            )
            rows.append(dataclasses.replace(row, fixes=fixes))
    return tuple(sorted(rows, key=lambda r: (-r.score, -r.churn, r.module)))
