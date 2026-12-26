"""In-process cache over the scanners — the web layer's only data entry point.

No database: everything derives from the checkouts, so the cache key derives
from checkout state. Snapshots key on ``(HEAD sha, mtime(metrics.json),
mtime(architecture.toml))`` — the mtimes catch a regenerated-but-uncommitted
``docs/generated/`` that HEAD alone would miss. Histories key on the default
branch tip. Dirty worktrees bypass snapshot caching so source-only edits update
the freshness badge even when generated files have not changed.

With ``[measure]`` enabled the hub measures mainline commits itself
(``measuring``: its passes, and their stop; cached on disk by ``measure``).
Snapshots and histories prefer those measurements, and a per-repo generation
counter — bumped whenever a measurement lands — joins the cache keys so views
pick up new points. A commit the hub has not measured falls back to the
snapshot the repo committed there, if any.

With ``[checkouts]`` enabled, ``entries``/``entry()`` hand out entries whose
``path`` points at the hub-managed clone, so every reader downstream works on
committed default-branch state; ``refresh()`` then fetches the clone before
forgetting caches. The managed-status badges (``fetched_at``/``fetch_error``)
are not part of the snapshot cache key — they change exactly when ``refresh``
clears the caches, so they re-render then. Disabled, ``refresh()`` degenerates
to today's clear-only semantics and never touches the working copies.
"""

from __future__ import annotations

import datetime
import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from guardrail_hub import (
    adrs,
    budget_ledger,
    checkouts,
    coupling,
    coverage_notes,
    docs_render,
    findings,
    gitio,
    history,
    hotspots,
    measure,
    repo_scan,
    review,
)
from guardrail_hub.config import HubConfig
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.measuring import Measuring
from guardrail_hub.models import (
    BudgetEvent,
    CouplingPair,
    MainlineCommit,
    Measurement,
    MetricPoint,
    ModuleHotspot,
    RepoEntry,
    RepoSnapshot,
)

logger = logging.getLogger(__name__)

_SnapshotKey = tuple[str, float, float, bool, int]
_HistoryKey = tuple[str, int]

# Per-entity detail a trend never charts. A history holds hundreds of
# snapshots in memory, so its points drop these; the full snapshot stays on
# disk for the views that need it (the current state, revision comparison).
_HISTORY_OMITS = ("functions", "domain_models")


def _mtime(entry: RepoEntry, rel: str) -> float:
    try:
        return (entry.root / rel).stat().st_mtime
    except OSError:
        return 0.0


def _snapshot_key(entry: RepoEntry, generation: int) -> _SnapshotKey:
    try:
        sha = gitio.head_sha(entry.path)
        dirty = gitio.is_dirty(entry.path)
    except RepoAccessError:
        sha, dirty = "", False
    return (
        sha,
        _mtime(entry, "docs/generated/metrics.json"),
        _mtime(entry, repo_scan.ARCHITECTURE_TOML),
        dirty,
        generation,
    )


def _slim(metrics: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metrics.items() if k not in _HISTORY_OMITS}


def _tip(entry: RepoEntry) -> str:
    """Default-branch tip (HEAD fallback). Raises RepoAccessError."""
    return gitio.mainline_tip(entry.path, entry.default_branch)


class RepoStore:
    """Cached access to snapshots and histories for every registered repo."""

    def __init__(self, config: HubConfig) -> None:
        self._config = config
        self._resolved = {e.name: checkouts.resolve(config.checkouts, e) for e in config.repos}
        self._lock = threading.Lock()
        self._fetch_errors: dict[str, str] = {}
        # Locks key on the CHECKOUT PATH, not the entry name: monorepo subdir
        # entries share one clone, and two concurrent refreshes of the same
        # clone dir would race clone-vs-clone (seen as "Directory not empty").
        self._fetch_locks: dict[str, threading.Lock] = {}
        for e in config.repos:
            self._fetch_locks.setdefault(str(e.path), threading.Lock())
        self._snapshots: dict[str, tuple[_SnapshotKey, RepoSnapshot]] = {}
        self._histories: dict[str, tuple[_HistoryKey, tuple[MetricPoint, ...]]] = {}
        # What the hub measures and when, and its stop: start a pass, ask for
        # one commit or stop them through this. `_generations` counts the
        # measurements it lands per repo. `_points` and `_committed` memoize
        # the slimmed per-commit snapshots histories chart — both are
        # immutable per sha, so never invalidated (a forced re-measure
        # replaces its `_points` entry).
        self.measuring = Measuring(config.measure, self._resolved, self._landed)
        self._generations: dict[str, int] = {}
        self._points: dict[tuple[str, str], Measurement] = {}
        self._committed: dict[tuple[str, str], Measurement | None] = {}
        self._ledgers: dict[str, tuple[str, tuple[BudgetEvent, ...]]] = {}
        self._couplings: dict[str, tuple[str, tuple[CouplingPair, ...]]] = {}
        self._hotspots: dict[str, tuple[str, tuple[ModuleHotspot, ...]]] = {}
        # The same two as of the commit an answer describes, kept apart: a page
        # that follows the branch would otherwise take turns with it.
        self._couplings_at: dict[str, tuple[str, tuple[CouplingPair, ...]]] = {}
        self._hotspots_at: dict[str, tuple[str, tuple[ModuleHotspot, ...]]] = {}
        # Each repo's decision records at the last commit asked about.
        self._records: dict[str, tuple[str, adrs.Library]] = {}
        # Per repo: the cache key, the history, and the commits still to measure
        # (kept with it: a repo with nothing measured has no history to carry them).
        self._findings: dict[str, tuple[str, findings.FindingHistory | None, int]] = {}
        self._commits: dict[str, tuple[str, tuple[MainlineCommit, ...]]] = {}

    @property
    def entries(self) -> tuple[RepoEntry, ...]:
        return tuple(self._resolved[e.name] for e in self._config.repos)

    def entry(self, name: str) -> RepoEntry | None:
        return self._resolved.get(name)

    def _generation(self, name: str) -> int:
        with self._lock:
            return self._generations.get(name, 0)

    def snapshot(self, entry: RepoEntry) -> RepoSnapshot:
        key = _snapshot_key(entry, self._generation(entry.name))
        with self._lock:
            cached = self._snapshots.get(entry.name)
            if cached is not None and cached[0] == key and not key[3]:
                return cached[1]
        measured = (
            measure.load(self._config.measure.dir, entry, key[0])
            if self.measuring.enabled and key[0]
            else None
        )
        snapshot = repo_scan.scan(entry, measured, measuring=self.measuring.enabled)
        if self._config.checkouts.enabled:
            with self._lock:
                fetch_error = self._fetch_errors.get(entry.name, "")
            status = replace(
                snapshot.status,
                managed=True,
                fetched_at=checkouts.last_fetch(entry.path),
                fetch_error=fetch_error,
            )
            snapshot = replace(snapshot, status=status)
        # A checkout that did not answer is not kept: it can be back, at the
        # commit and with the files the key was made from, for the next read.
        if snapshot.status.readable:
            with self._lock:
                self._snapshots[entry.name] = (key, snapshot)
        return snapshot

    def history(self, entry: RepoEntry) -> tuple[MetricPoint, ...]:
        """Metric series from the default branch (HEAD fallback).

        Cached by tip sha and, when the hub measures, by how many measurements
        have landed — so a running backfill shows up without a refresh. Empty
        while the repo cannot be read, and that is not kept: the next read
        asks again.
        """
        try:
            return self._history(entry)
        except RepoAccessError:
            return ()

    def _history(self, entry: RepoEntry) -> tuple[MetricPoint, ...]:
        """``history``, raising RepoAccessError where the repo cannot be read."""
        tip = _tip(entry)
        key = (tip, self._generation(entry.name))
        with self._lock:
            cached = self._histories.get(entry.name)
            if cached is not None and cached[0] == key:
                return cached[1]
        if self.measuring.enabled:
            points = history.mine_measured(
                entry,
                tip,
                lambda sha: self._history_snapshot(entry, sha),
                self._config.measure.max_commits,
            )
        else:
            points = history.mine_history(entry, tip)
        with self._lock:
            self._histories[entry.name] = (key, points)
        return points

    def _history_snapshot(self, entry: RepoEntry, sha: str) -> Measurement | None:
        """What a history point shows for ``sha``: the hub's measurement, else
        the snapshot committed there; None while neither exists yet."""
        memo = (entry.name, sha)
        with self._lock:
            if memo in self._points:
                return self._points[memo]
        found = measure.load(self._config.measure.dir, entry, sha)
        if found is not None and found.status == "measured":
            found = replace(found, metrics=_slim(found.metrics))
            with self._lock:
                self._points[memo] = found
            return found
        with self._lock:
            known, committed = memo in self._committed, self._committed.get(memo)
        if not known:
            status, _, metrics = history.committed_snapshot(entry, sha)
            if status == "measured":
                committed = Measurement(sha=sha, status="measured", metrics=_slim(metrics))
            with self._lock:
                self._committed[memo] = committed
        return committed or found

    def _landed(self, name: str, result: Measurement) -> None:
        """A measurement landed: the views kept for the repo no longer hold."""
        with self._lock:
            self._generations[name] = self._generations.get(name, 0) + 1
            self._points.pop((name, result.sha), None)

    def _by_tip[Row](
        self,
        kept: dict[str, tuple[str, tuple[Row, ...]]],
        entry: RepoEntry,
        read: Callable[[str], tuple[Row, ...]],
        *,
        measured: bool = False,
        at: str = "",
    ) -> tuple[Row, ...]:
        """What ``read`` finds at the default branch's tip, kept until the tip
        moves (with ``measured``: or a measurement lands). With ``at``, what
        it finds at that commit, kept until another is asked about (and with
        ``measured``, until that one is measured again).

        Empty while the repo cannot be read, and that is never kept: an outage
        does not move the tip, so an empty answer kept from one would stand
        until the next commit. The next read asks again.
        """
        try:
            return self._kept_by_tip(kept, entry, read, measured, at)
        except RepoAccessError:
            return ()

    def _kept_by_tip[Row](
        self,
        kept: dict[str, tuple[str, tuple[Row, ...]]],
        entry: RepoEntry,
        read: Callable[[str], tuple[Row, ...]],
        measured: bool = False,
        at: str = "",
    ) -> tuple[Row, ...]:
        """``_by_tip``, raising RepoAccessError where the repo cannot be read."""
        tip = at or _tip(entry)
        key = f"{tip}:{self._generation(entry.name)}" if measured else tip
        with self._lock:
            cached = kept.get(entry.name)
            if cached is not None and cached[0] == key:
                return cached[1]
        found = read(tip)
        with self._lock:
            kept[entry.name] = (key, found)
        return found

    def ledger(self, entry: RepoEntry) -> tuple[BudgetEvent, ...] | None:
        """Budget-change events from the default branch (None: the repo could
        not be read just now, which is not a repo whose limits never changed)."""
        try:
            read = self._kept_by_tip
            return read(self._ledgers, entry, lambda tip: budget_ledger.mine_ledger(entry, tip))
        except RepoAccessError:
            return None

    def coupling(self, entry: RepoEntry, at: str = "") -> tuple[CouplingPair, ...]:
        """Cross-component co-change pairs from the default branch: all of its
        history, or with ``at`` (a commit an answer describes) up to there."""
        kept = self._couplings_at if at else self._couplings
        return self._by_tip(kept, entry, lambda ref: coupling.mine_coupling(entry, ref), at=at)

    def hotspots(
        self, entry: RepoEntry, described: findings.FindingHistory | None = None
    ) -> tuple[ModuleHotspot, ...]:
        """Module hotspots from the default branch.

        Enrichment (SLOC, complexity) comes from the current snapshot, which
        may be a hub measurement that lands later. On an unmanaged worktree
        it can lag an uncommitted regeneration until the next refresh — the
        churn side is pure committed history either way.

        With ``described``, the history an answer is built from: churn up to
        the commit it describes, sized by that commit's measurement. A
        measurement that lands meanwhile then cannot leave a module's hotspot
        and its findings describing different commits.
        """

        def mine(ref: str) -> tuple[ModuleHotspot, ...]:
            if described is not None:
                return hotspots.mine_hotspots(entry, ref, described.tip)
            current = self.snapshot(entry)
            if not current.status.readable:  # rows sized by nothing are not kept
                raise RepoAccessError(current.status.error)
            return hotspots.mine_hotspots(entry, ref, current.metrics)

        at = "" if described is None else described.commits[-1][0]
        kept = self._hotspots_at if at else self._hotspots
        return self._by_tip(kept, entry, mine, measured=True, at=at)

    def findings_history(self, entry: RepoEntry) -> findings.FindingHistory | None:
        """Every finding across the measured mainline, cached by tip and measurements.

        Reads only the hub's own measurements (never measures on demand, never
        a committed snapshot): one analyzer, one policy, so commits compare.
        """
        if not self.measuring.enabled:
            return None
        try:
            tip = _tip(entry)
            key = f"{tip}:{self._generation(entry.name)}"
            with self._lock:
                cached = self._findings.get(entry.name)
                if cached is not None and cached[0] == key:
                    return cached[1]
            # Counted before the measurements are read: one that lands in between
            # then leaves a warning too many, never a history taken for settled.
            limit = self._config.measure.max_commits
            pending = measure.pending(self._config.measure.dir, entry, tip, limit)
            # Every mainline point, measured or not: the newest is what "current" means.
            points = self._history(entry)
        except RepoAccessError:
            # Nothing is claimed about a repo that cannot be read (its badge
            # says so), and nothing is kept: a count that failed is not a
            # count of zero, a history that could not be read is not an empty
            # one, and the next read asks again.
            with self._lock:
                self._findings.pop(entry.name, None)
            return None
        commits = [(p.sha, p.date) for p in points]
        times = {p.sha: p.timestamp for p in points if p.timestamp}
        result = findings.build_history(
            entry.name, commits, lambda sha: self._full(entry, sha), times
        )
        if result is not None:
            result = replace(result, pending=pending)
        with self._lock:
            self._findings[entry.name] = (key, result, pending)
        return result

    def repo_findings(self, entry: RepoEntry) -> list[findings.Finding] | None:
        """Every finding at the tip, ranked, in the default window (None: not measured)."""
        history = self.findings_history(entry)
        if history is None or history.error:
            return None  # the page falls back to the plain table and its policy error
        churn = {h.module: h.churn for h in self.hotspots(entry, history)}
        rows = findings.repo_findings(
            history, findings.DEFAULT_WINDOW, datetime.date.today(), churn
        )
        return sorted(rows, key=lambda f: -f.score)

    def findings_coverage(self, entry: RepoEntry) -> findings.Coverage:
        return self.covered_history(entry)[1]

    def covered_history(
        self, entry: RepoEntry
    ) -> tuple[findings.FindingHistory | None, findings.Coverage]:
        """A repo's finding history with the coverage that describes it, from
        one read: the count of a repo with nothing measured is only here."""
        history = self.findings_history(entry)
        return history, self._covered(entry, history)

    def _covered(
        self, entry: RepoEntry, history: findings.FindingHistory | None
    ) -> findings.Coverage:
        """Which commit ``history`` (as ``findings_history`` just gave it)
        describes, and how much is still to measure.

        A history carries its own count. A repo with nothing measured has no
        history to carry one: the count taken when that was found is used.
        """
        cover = findings.coverage(entry.name, history)
        if history is not None:
            return cover
        with self._lock:
            cached = self._findings.get(entry.name)
        return replace(cover, pending=cached[2] if cached else 0)

    def tests_coverage(
        self, entry: RepoEntry, measured: str, paths: list[str]
    ) -> dict[str, coverage_notes.FileCoverage]:
        """What the repo's published coverage says about each file at ``measured``.

        Read from the clone each time: a note can arrive after its commit
        (CI publishes it when the tests finish), so nothing here is cached.
        """
        return coverage_notes.for_files(entry, measured, paths)

    def tests_published(self, entry: RepoEntry, measured: str) -> coverage_notes.Published:
        """Whether the repo publishes test coverage, as of ``measured``: the
        commit the caller's findings describe, so one answer is about one
        commit ("": nothing is measured, and the tip is asked about). Not
        cached, for the reason ``tests_coverage`` gives."""
        try:
            at = measured or _tip(entry)
        except RepoAccessError as exc:
            return coverage_notes.Published("invalid", error=str(exc))
        return coverage_notes.published(entry, at)

    def decision_records(
        self,
        entry: RepoEntry,
        measured: str,
        tip: Mapping[str, Any],
        module: str,
        files: Sequence[str],
    ) -> adrs.Records:
        """The repo's decision records (``docs/adr/``) at ``measured`` that name
        ``module``, written in ``files``.

        Read from the commit, never the working tree. The records are a
        function of the commit, so they are read once and kept until another
        commit is asked about; naming a module among them is then in memory.
        A repo that cannot be read gives ``unreadable`` with git's reason,
        never an exception, and that answer is not kept.
        """
        with self._lock:
            kept = self._records.get(entry.name)
        if kept is None or kept[0] != measured:
            try:
                kept = (measured, adrs.read(entry, measured))
            except RepoAccessError as exc:
                return adrs.Records("unreadable", error=str(exc))
            with self._lock:
                self._records[entry.name] = kept
        return adrs.select(kept[1], adrs.terms(tip, module, files, kept[1].sources))

    def fleet_findings(
        self, repo: str | None, days: int, *, new_only: bool = False
    ) -> tuple[list[findings.Finding], list[findings.Coverage]]:
        """Findings at each tip (one repo, or all), ranked, and which commit each
        repo's findings describe; ``new_only`` keeps the ones new or worse in the window."""
        rows: list[findings.Finding] = []
        covered: list[findings.Coverage] = []
        for entry in (e for e in self.entries if repo in (None, e.name)):
            _, found, cover = self.repo_evidence(entry, days)
            rows += found
            covered.append(cover)
        kept = (f for f in rows if not new_only or f.status != "standing")
        return sorted(kept, key=lambda f: -f.score), covered

    def repo_evidence(
        self, entry: RepoEntry, days: int
    ) -> tuple[findings.FindingHistory | None, list[findings.Finding], findings.Coverage]:
        """One repo's history, its findings at the tip (ranked) and the commit
        they describe, from one read: a measurement that lands meanwhile
        cannot leave the three describing different commits."""
        history = self.findings_history(entry)
        cover = self._covered(entry, history)
        if history is None:
            return None, [], cover
        churn = {h.module: h.churn for h in self.hotspots(entry, history)}
        rows = findings.repo_findings(history, days, datetime.date.today(), churn)
        return history, sorted(rows, key=lambda f: -f.score), cover

    def attention_summary(self, entry: RepoEntry) -> findings.RepoSummary | None:
        history = self.findings_history(entry)
        return None if history is None else findings.summarize(history, datetime.date.today())

    def warm_findings(self) -> None:
        """Build every repo's findings history now, so pages never pay for it."""
        for entry in self.entries:
            self.findings_history(entry)

    def mainline_commits(self, entry: RepoEntry, limit: int = 200) -> tuple[MainlineCommit, ...]:
        """The newest default-branch commits with their subjects."""

        def read(tip: str) -> tuple[MainlineCommit, ...]:
            rows = gitio.mainline_subjects(entry.path, tip, limit)
            return tuple(MainlineCommit(*row) for row in rows)

        return self._by_tip(self._commits, entry, read)

    def resolve_ref(self, entry: RepoEntry, ref: str) -> str:
        """``#123`` names the mainline commit of that pull request; anything else is as given.

        The picker's recent commits answer first; an older pull request is
        looked up in the whole first-parent history.
        """
        if not (ref.startswith("#") and ref[1:].isdigit()):
            return ref
        found = next((c.sha for c in self.mainline_commits(entry) if c.pr == ref), None)
        if found is not None:
            return found
        try:
            rows = gitio.mainline_subjects(entry.path, _tip(entry), mentions=ref)
        except RepoAccessError:
            return ref
        return next((sha for sha, *rest in rows if MainlineCommit(sha, *rest).pr == ref), ref)

    def _full(self, entry: RepoEntry, sha: str) -> Mapping[str, Any] | None:
        found = measure.load(self._config.measure.dir, entry, sha)
        return found.metrics if found is not None and found.status == "measured" else None

    def revision_file(self, entry: RepoEntry, revision: str, path: str) -> str:
        target = docs_render.contained(entry.root, entry.root / path)
        if target is None or ".git" in Path(path).parts:
            raise RepoAccessError("file is outside the project")
        sha = gitio.resolve_commit(entry.path, revision)
        relative = target.relative_to(entry.root.resolve()).as_posix()
        relative = f"{entry.subdir}/{relative}" if entry.subdir else relative
        if gitio.file_size(entry.path, sha, relative) > 2_000_000:
            raise RepoAccessError("file exceeds display limit")
        return gitio.show_file(entry.path, sha, relative)

    def comparison(self, entry: RepoEntry, base: str, head: str) -> dict:
        """Compare two revisions; an empty ``head`` is the default branch, and an
        empty ``base`` the revision ``head`` is naturally compared with.

        A chosen head is compared with its first parent: what that commit
        changed, even when another project's commit sits before it in a
        monorepo (a commit that skipped the project compares equal, and says
        so). The default head opens on the project's last change: with hub
        measurement the commit before it; with committed snapshots only, the
        commit before the last change to the snapshot ``head`` carries.
        """
        result = review.compare(
            entry,
            self.resolve_ref(entry, base),
            self.resolve_ref(entry, head or entry.default_branch),
            lambda sha: self.measuring.measurement(entry, sha),
            self._baseline(entry, explicit_head=bool(head)),
        )
        if head and not base and result["error"] and result.get("base"):
            result["error"] = (
                f"the commit before {head}, {result['base'][:12]}, cannot be compared "
                + f"({result['error']}); choose a base to compare with"
            )
        elif head and not base and not result["error"]:
            note = review.untouched_warning(entry, result["head"])
            result["warnings"] = [*result["warnings"], *([note] if note else [])]
        return result

    def _baseline(self, entry: RepoEntry, *, explicit_head: bool) -> Callable[[str], str] | None:
        """How an empty base is chosen (None: the previous change to the project)."""
        if explicit_head:
            return lambda sha: review.first_parent(entry, sha)
        if not self.measuring.enabled:
            snapshot = history.snapshot_path(entry)
            return lambda sha: review.previous_revision(entry, sha, snapshot)
        return None

    def quality(self, entry: RepoEntry) -> dict:
        snapshot = self.snapshot(entry)
        # A hub measurement already carries the policy read at that commit,
        # exception files included; a committed snapshot may predate its toml.
        architecture = None if snapshot.source == "hub" else dict(snapshot.architecture)
        result = review.current_report(dict(snapshot.metrics or {}), architecture)
        if snapshot.measurement_status in {"stale", "invalid"}:
            evidence = dict(result.get("quality", {}))
            for key in ("branch_coverage", "mutation"):
                evidence[key] = {
                    **evidence.get(key, {}),
                    "status": snapshot.measurement_status,
                    "value": None,
                }
            result["quality"] = evidence
        return result

    def refresh(self, name: str | None = None) -> None:
        """Fetch managed clones (when enabled), then forget cached state.

        One repo by name, or everything. Fetch failures land in the managed
        status badges via ``_fetch_errors`` — never raised.
        """
        names = [e.name for e in self._config.repos] if name is None else [name]
        for repo_name in names:
            self._fetch_one(repo_name)
        with self._lock:
            for repo_name in names:
                self._snapshots.pop(repo_name, None)
                self._histories.pop(repo_name, None)
                self._ledgers.pop(repo_name, None)
                self._couplings.pop(repo_name, None)
                self._hotspots.pop(repo_name, None)
                self._couplings_at.pop(repo_name, None)
                self._hotspots_at.pop(repo_name, None)
                self._findings.pop(repo_name, None)
                self._commits.pop(repo_name, None)

    def _fetch_one(self, name: str) -> None:
        original = self._config.repo(name)
        if original is None or not self._config.checkouts.enabled:
            return
        with self._fetch_locks[str(original.path)]:
            error = checkouts.refresh(self._config.checkouts, original)
        with self._lock:
            self._fetch_errors[name] = error


StoreFactory = Callable[[HubConfig], RepoStore]
