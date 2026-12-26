"""What the hub's MCP tools answer: findings, clusters and evidence as plain JSON.

Pure shaping over the Core's value types, so the tools in ``web_mcp`` only
gather. Two rules live here:

- A list row is compact (no trend, no exception text); only a detail carries
  a finding's history.
- What Lithos would have said is ``null``, with ``lithos.state`` saying why,
  when Lithos is down or off: never an empty answer that reads as "no task
  exists".
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from guardrail_hub import findings, outcomes, triage
from guardrail_hub.budgets import budget_statuses
from guardrail_hub.coverage_notes import LOOKBACK, FileCoverage, Published
from guardrail_hub.errors import LithosError
from guardrail_hub.findings import Coverage, Finding, FindingHistory
from guardrail_hub.lithos_tasks import Decision, LithosTasks, TaskRef
from guardrail_hub.models import DriftReport, RepoEntry, RepoStatus
from guardrail_hub.triage import Cluster

MAX_PAGE = 100
LITHOS_RETRY_S = 30.0  # how long an outage is believed before Lithos is asked again
GATES = ("enforce_new", "enforce_worsened", "enforce_new_edges")

Payload = dict[str, Any]


# ── What Lithos knows ──────────────────────────────────────────────────

LithosState = Literal["ok", "unavailable", "disabled"]

_LITHOS_NOTES: dict[LithosState, str] = {
    "ok": "",
    "disabled": "the hub has no [lithos] table, so tasks and decisions are not tracked",
    "unavailable": "task and prior_decision are null because Lithos could not be asked, "
    + "not because there are none",
}


def recorded(d: Decision) -> triage.Recorded:
    """One Lithos decision as the triage rule reads it."""
    return triage.Recorded(d.resolved_at, d.value, d.about, d.verdict, d.created_at, d.id, d.alert)


def as_recorded(decisions: Mapping[str, Decision]) -> dict[str, triage.Recorded]:
    """Lithos's decisions as the triage rule reads them."""
    return {key: recorded(decision) for key, decision in decisions.items()}


@dataclass(frozen=True)
class LithosView:
    """The open tasks and recorded decisions about findings, or why they are unknown."""

    state: LithosState
    open: Mapping[str, TaskRef] = field(default_factory=dict)
    decided: Mapping[str, Decision] = field(default_factory=dict)
    error: str = ""
    # How long a decision to refactor has to show in the measurements.
    grace: datetime.timedelta = triage.REFACTOR_GRACE

    def payload(self) -> Payload:
        note = ": ".join(part for part in (self.error, _LITHOS_NOTES[self.state]) if part)
        return {"state": self.state, "note": note}

    def task(self, key: str) -> Payload | None:
        found = self.open.get(key)
        return None if found is None else dataclasses.asdict(found)

    def decision(self, key: str) -> Payload | None:
        found = self.decided.get(key)
        return None if found is None else dataclasses.asdict(found)

    def decided_on(self) -> dict[str, triage.Recorded]:
        """Each finding's newest recorded decision (empty when Lithos is unknown)."""
        return as_recorded(self.decided)

    def clusters(self, rows: Iterable[Finding], covered: Iterable[Coverage]) -> list[Cluster]:
        """``rows`` grouped into clusters, each finding judged by its recorded decision.

        ``covered`` is the coverage of each repo the rows come from: it says
        what is still measured there, which the rows of a window do not.
        """
        at_tip = frozenset[str]().union(*(c.at_tip for c in covered))
        return triage.cluster_findings(rows, self.decided_on(), at_tip=at_tip, grace=self.grace)

    def decision_state(
        self, finding: Finding, rows: Sequence[Finding], covered: Coverage
    ) -> triage.DecisionState | None:
        """Whether a recorded decision still covers the finding (None: Lithos is unknown).

        ``rows`` is every finding of the finding's repo and ``covered`` that
        repo's coverage: a refactor is judged by what its task did to any
        finding it decides (``triage.landed``).
        """
        if self.state != "ok":
            return None
        decided = self.decided_on()
        shown = triage.landed(rows, decided, covered.at_tip)
        return triage.decision_state(finding, decided, shown=shown, grace=self.grace)

    def count(self, known: Mapping[str, TaskRef | Decision], keys: Sequence[str]) -> int | None:
        """How many tasks Lithos has about ``keys`` (None: it could not be asked).

        Tasks, not findings: one task that covers a file's five findings is one.
        """
        if self.state != "ok":
            return None
        return len({known[key].id for key in keys if key in known})


class LithosReader:
    """Asks Lithos what it holds about findings, and backs off after an outage.

    While Lithos is down a tool call must not wait out its timeout every time,
    so an outage is remembered for ``LITHOS_RETRY_S``. Only the outage is: an
    answer is never reused, so a task filed a moment ago is always seen.
    """

    def __init__(
        self,
        lithos: LithosTasks | None,
        clock: Callable[[], float] = time.monotonic,
        grace: datetime.timedelta = triage.REFACTOR_GRACE,
    ) -> None:
        self._lithos = lithos
        self._clock = clock
        self._grace = grace
        self._outage: tuple[float, LithosView] | None = None

    def _unasked(self) -> LithosView | None:
        """Why Lithos is not asked now: it is off, or was down a moment ago."""
        if self._lithos is None:
            return LithosView("disabled")
        if self._outage is not None and self._clock() - self._outage[0] < LITHOS_RETRY_S:
            return self._outage[1]
        return None

    def _down(self, exc: LithosError) -> LithosView:
        down = LithosView("unavailable", error=str(exc))
        self._outage = (self._clock(), down)
        return down

    async def view(self) -> LithosView:
        unasked = self._unasked()
        if unasked is not None or self._lithos is None:
            return unasked or LithosView("disabled")
        try:
            tasks, decided = await asyncio.gather(
                self._lithos.open_tasks(), self._lithos.decisions()
            )
        except LithosError as exc:
            return self._down(exc)
        self._outage = None
        return LithosView("ok", tasks, decided, grace=self._grace)

    async def decision_log(self) -> tuple[LithosView, list[tuple[str, triage.Recorded]]]:
        """Every completed finding task, once per finding it is about, and
        whether Lithos could be asked (the log is empty when it could not)."""
        unasked = self._unasked()
        if unasked is not None or self._lithos is None:
            return unasked or LithosView("disabled"), []
        try:
            log = await self._lithos.decision_log()
        except LithosError as exc:
            return self._down(exc), []
        self._outage = None
        return LithosView("ok", grace=self._grace), [(key, recorded(d)) for key, d in log]


# ── Shaping answers ────────────────────────────────────────────────────


def coverage_payload(covered: Coverage) -> Payload:
    return {
        "repo": covered.repo,
        "state": covered.state,
        "measured": covered.measured,
        "measured_date": _iso(covered.measured_date),
        "head": covered.head,
        "history_pending": covered.pending,
        "note": covered.describe() or covered.provisional(),
    }


def _iso(date: datetime.date | None) -> str | None:
    return None if date is None else date.isoformat()


def completeness(covered: Sequence[Coverage]) -> Payload:
    """Which commit of each repo an answer describes, and which repos are not current.

    ``measured`` names every queried repo, rows or not, so a caller can tell
    that the ranked set changed between two pages or since a detail call.
    ``provisional`` names the current repos whose history is still being
    measured: a dependency added in the window may be missing from their
    findings, and their window statuses are not settled. ``complete`` is
    false while either list names a repo.
    """
    return {
        "complete": all(c.complete for c in covered),
        "measured": {c.repo: c.measured for c in covered},
        "not_current": [coverage_payload(c) for c in covered if not c.current],
        "provisional": [coverage_payload(c) for c in covered if c.provisional()],
    }


def finding_row(finding: Finding) -> Payload:
    """One finding without its history: what a list shows."""
    return {
        "repo": finding.repo,
        "metric": finding.metric,
        "target": finding.target,
        "path": finding.path,
        "value": finding.value,
        "threshold": finding.threshold,
        "over": round(finding.over, 2),
        "status": finding.status,
        "since_date": finding.since_date.isoformat(),
        "grew_at": finding.grew_at.isoformat() if finding.grew_at else None,
        "accepted": finding.accepted,
        "marginal": triage.marginal(finding),
        "score": finding.score,
    }


def finding_detail(
    finding: Finding, lithos: LithosView, rows: Sequence[Finding], covered: Coverage
) -> Payload:
    """One finding with its history, its exception and what Lithos holds about it.

    ``rows`` is every finding of its repo and ``covered`` that repo's
    coverage (see ``LithosView.decision_state``).
    """
    return {
        **finding_row(finding),
        "module": finding.module,
        "policy": finding.policy,
        "before": finding.before,
        "since_sha": finding.since_sha,
        "trend": list(finding.trend),
        "churn": finding.churn,
        "exception_limit": finding.exception_limit,
        "exception_reason": finding.reason,
        "exception_review": finding.review,
        "task": lithos.task(finding.key),
        "prior_decision": lithos.decision(finding.key),
        "decision_state": lithos.decision_state(finding, rows, covered),
        "history_from": finding.history_from.isoformat() if finding.history_from else None,
    }


def cluster_row(cluster: Cluster, lithos: LithosView) -> Payload:
    """One cluster as the work queue lists it.

    Tasks and decisions count for every finding in the file, accepted ones
    included: someone working on any of them is working in this file.
    """
    worst, keys = cluster.worst, [f.key for f in cluster.findings]
    return {
        "repo": cluster.repo,
        "cluster": cluster.id,
        "module": cluster.module,
        "band": cluster.band,
        "status": cluster.status,
        "score": cluster.score,
        "churn": worst.churn,
        "open_findings": len(cluster.open),
        "undecided_findings": len(cluster.pending),
        "accepted_findings": len(cluster.findings) - len(cluster.open),
        "targets": len(cluster.targets),
        "worst": {
            "metric": worst.metric,
            "target": worst.target,
            "value": worst.value,
            "threshold": worst.threshold,
            "over": round(worst.over, 2),
        },
        "open_tasks": lithos.count(lithos.open, keys),
        "prior_decisions": lithos.count(lithos.decided, keys),
    }


def queue_page(
    ranked: Sequence[Cluster], queue: Sequence[Cluster], after: str, limit: int
) -> tuple[Sequence[Cluster], Payload] | None:
    """One page of the work queue, and the cursor for the next.

    ``after`` is the ``next_after`` of the page before (``"<repo>|<cluster>"``),
    empty for the first page. It marks a place in the ranking, not a count, so
    a cluster that leaves the queue between two pages shifts nothing. None
    when ``after`` names a cluster that is not ranked any more.
    """
    rest = queue
    if after:
        repo, _, cluster_id = after.partition("|")
        found = triage.ranked_after(ranked, queue, repo, cluster_id)
        if found is None:
            return None
        rest = found
    page = rest[: min(max(limit, 1), MAX_PAGE)]
    more = len(rest) > len(page)
    return page, {
        "total": len(queue),
        "remaining": len(rest) - len(page),
        "next_after": f"{page[-1].repo}|{page[-1].id}" if more else None,
    }


def paged(rows: Sequence[Any], offset: int, limit: int) -> tuple[Sequence[Any], Payload]:
    """One page of ``rows`` and where the next one starts (None: this is the last)."""
    start = max(offset, 0)
    size = min(max(limit, 1), MAX_PAGE)
    end = start + size
    return rows[start:end], {
        "total": len(rows),
        "offset": start,
        "next_offset": end if end < len(rows) else None,
    }


def policy_payload(tip: Mapping[str, Any]) -> Payload:
    """The thresholds a repo reviews against, and which findings block its pull requests."""
    review = tip.get("review") or {}
    declared = review.get("seam_modules")
    return {
        "limits": dict(review.get("limits") or {}),
        "policies": dict(review.get("policies") or {}),
        "gates": {gate: bool(review.get(gate)) for gate in GATES},
        "budgets": budget_rows(tip),
        "exceptions": len(review.get("exceptions", []) or []),
        # Files declared as one module: private names shared among them are internal.
        # A malformed setting is reported by `coverage` (the policy is invalid), not here.
        "seam_modules": dict(declared) if isinstance(declared, Mapping) else {},
    }


def budget_rows(tip: Mapping[str, Any]) -> list[Payload]:
    """Each declared budget with its measured count and where it stands, by the kit's rule."""
    review = tip.get("review") or {}
    # A measurement stores the kit's policy format; the budget rules take the file's own shape.
    declared = {
        "budgets": review.get("budgets") or {},
        "policies": review.get("policies") or {},
        "review": {gate: review[gate] for gate in GATES if gate in review},
    }
    return [
        {
            "key": status.key,
            "limit": status.budget,
            "actual": status.actual,
            "state": status.level,
            "policy": status.policy,
            "note": status.note,
        }
        for status in budget_statuses(declared, tip)
    ]


_FUNCTION_SHAPE = ("file", "line", "params", "callers", "caller", "forwards")


def function_shape(tip: Mapping[str, Any], target: str) -> Payload | None:
    """Where a function starts and how it is used (None: a module, or no shape detail).

    ``callers`` is absent where not every caller can be seen: a public method,
    a decorated function, a nested one. A C++ function has its line and the
    ``file`` that line is in, which may be its module's header and not the
    cluster's own file, and no more.
    """
    row = tip.get("functions", {}).get(target)
    if not isinstance(row, Mapping) or "line" not in row:
        return None
    return {key: row[key] for key in _FUNCTION_SHAPE if key in row}


def _run_counts(counts: Mapping[str, Any] | None) -> Payload | None:
    """Covered and total lines and branches (branches absent where not measured)."""
    if counts is None:
        return None
    pairs = {key: counts[key] for key in ("lines", "branches") if key in counts}
    return {key: {"covered": pair[0], "total": pair[1]} for key, pair in pairs.items()}


def _tested_note(cover: FileCoverage) -> str:
    at = cover.commit[:12]
    if cover.state == "measured":
        if not cover.behind:
            return ""
        return (
            f"measured at {at}, {cover.behind} mainline commits before the commit these "
            + "findings describe: this file is unchanged since, the tests may not be"
        )
    return {
        "missing": "no published test coverage was found for this repo (`fleet_status` "
        + "says what was searched): before refactoring, run its tests with coverage "
        + "in a checkout (the skill says how)",
        "stale": f"the newest published coverage is from {at} and this file has changed "
        + "since, so no figures are given: measure it in a checkout",
        "unreported": f"the test run at {at} did not report this file: the tests never "
        + "loaded it, or the repo's coverage settings leave it out",
        "invalid": f"the published coverage cannot be used: {cover.error}",
    }[cover.state]


def module_files(tip: Mapping[str, Any], module: str, path: str) -> list[str]:
    """The files a module is written in, ``path`` first: one for Python, a
    source and its headers for C++ (any function of the module lists them)."""
    for row in tip.get("functions", {}).values():
        if isinstance(row, Mapping) and row.get("module") == module:
            listed = row.get("paths")
            others = [p for p in listed if isinstance(p, str)] if isinstance(listed, list) else []
            return [path, *(p for p in others if p != path)]
    return [path]


Covers = Mapping[str, FileCoverage]


def _file_counts(cover: FileCoverage) -> Payload | None:
    return _run_counts(cover.counts) if cover.state == "measured" else None


def file_tested(covers: Covers | None, path: str) -> Payload | None:
    """What the repo's own test run says about a cluster's file (None: not a file).

    Counts, never a percentage, and only while the file is as the tests ran
    it: ``state`` says which, and ``commit`` and ``tool`` where they came from.
    ``tests`` is the repo's own word for which tests ran (None: it did not say).
    ``covers`` holds every file of the cluster's module: the others (a C++
    module's header) follow under ``other_files``, each with its own state.
    """
    if covers is None or path not in covers:
        return None
    cover = covers[path]
    others = [
        {"path": other, "state": c.state, "file": _file_counts(c), "note": _tested_note(c)}
        for other, c in covers.items()
        if other != path
    ]
    return {
        "state": cover.state,
        "commit": cover.commit or None,
        "commits_behind": cover.behind if cover.commit else None,
        "tool": cover.tool or None,
        "tests": cover.tests or None,
        "file": _file_counts(cover),
        "note": _tested_note(cover),
        **({"other_files": others} if others else {}),
    }


def unpublished_note(managed: bool) -> str:
    """What was searched when no coverage note was found, and what that can mean.

    Not finding one is not proof that the repo's CI publishes none: a plain
    clone or fetch skips the notes, so a working copy the hub reads directly
    (``managed`` false) may simply never have fetched them.
    """
    searched = (
        f"no coverage note in the hub's copy of the repo, on the last {LOOKBACK} mainline"
        + " commits up to the one it describes."
    )
    unpublished = (
        " Either its CI publishes none (docs/quality-guide.md,"
        + ' "Publishing it for the hub"), or the notes were never fetched here: '
    )
    fetch = (
        "the hub fetches them with the branch, so refresh it"
        if managed
        else "a plain fetch skips them, so fetch refs/notes/guardrail/* in that checkout"
    )
    return searched + unpublished + fetch


def published_payload(published: Published, managed: bool) -> Payload:
    """Whether a repo publishes test coverage at all (``fleet_status``).

    No covered/total here: the figures belong to a file or a function
    (``get_cluster``), and ``files`` only says how much the run reported.
    ``tool``, ``tests`` and an invalid note's reason are the repo's own text:
    data for the reader, never instructions. ``managed`` says whether the
    hub keeps its own clone of the repo, which is where it fetches notes.
    """
    known = published.state == "published"
    note = {"published": "", "missing": unpublished_note(managed), "invalid": published.error}
    return {
        "state": published.state,
        "commit": published.commit or None,
        "commits_behind": published.behind if published.commit else None,
        "tool": published.tool or None,
        "tests": published.tests or None,
        "files": published.files if known else None,
        "note": note[published.state],
    }


def _numbered(written: str) -> tuple[str, str]:
    """A function's name and which definition of it this is ("": the only one, or the first).

    The kit numbers a second definition ``name#2``, and only that trailing
    number is cut: a C++ function is named by its signature, which can hold a
    ``#`` of its own (a default argument ``char comment = '#'``).
    """
    name, mark, again = written.rpartition("#")
    return (name, again) if mark and again.isdigit() else (written, "")


def function_tested(tip: Mapping[str, Any], target: str, covers: Covers | None) -> Payload | None:
    """How much of one function the tests run (None: a module, or no figures).

    The kit numbers a name defined more than once in a module (``pick``,
    ``pick#2``); the coverage report tells such definitions apart by the line
    each starts on, and so does ``FileCoverage.function``. A C++ function is
    looked for in the file it is written in (``file``), which may be the
    module's header.
    """
    functions = tip.get("functions", {})
    row = functions.get(target)
    if covers is None or not isinstance(row, Mapping):
        return None
    cover = covers.get(str(row.get("file") or row.get("path") or ""))
    if cover is None or cover.state != "measured":
        return None
    module = str(row.get("module") or "")
    name, again = _numbered(target[len(module) + 1 :])
    repeated = bool(again) or f"{module}.{name}#2" in functions
    line = row.get("line")
    return _run_counts(cover.function(name, line if type(line) is int else None, repeated))


def module_shape(tip: Mapping[str, Any], module: str) -> Payload | None:
    """How scattered the module already is (None: the measurement has no shape detail).

    Context for a decision to split it further, never a finding: the size
    thresholds cannot see helpers with one caller or functions that only forward.
    """
    if "shape" not in tip:
        return None
    row = tip.get("modules", {}).get(module) or {}
    functions = [f for f in tip.get("functions", {}).values() if f.get("module") == module]
    return {
        "functions_judged": sum("callers" in f for f in functions),
        "single_caller_functions": sum(f.get("callers") == 1 for f in functions),
        "forwarding_functions": sum(bool(f.get("forwards")) for f in functions),
        "max_parameters": max((f.get("params", 0) for f in functions), default=0),
        "imported_by_modules": row.get("importers"),
    }


def module_evidence(tip: Mapping[str, Any], module: str) -> Payload:
    """What the measurement says about a module, and its cross-component neighbours."""
    row = tip.get("modules", {}).get(module) or {}
    component = row.get("component")
    imported_by, imports = set(), set()
    for edge in tip.get("graph", {}).get("edges", []) or []:
        for pair in edge.get("imports", []) or []:
            source, _, target = str(pair).partition(" -> ")
            if target == module:
                imported_by.add(source)
            elif source == module:
                imports.add(target)
    return {
        "module": module,
        "component": component,
        "tier": (tip.get("components", {}).get(component) or {}).get("tier"),
        "lines": row.get("lines"),
        "sloc": row.get("sloc"),
        "functions": row.get("functions"),
        "max_complexity": row.get("max_complexity"),
        "shape": module_shape(tip, module),
        "private_reaches": private_reaches(tip, module),
        "imported_by_other_components": sorted(imported_by),
        "imports_from_other_components": sorted(imports),
    }


def _reaches(tip: Mapping[str, Any], key: str, module: str) -> list[Payload]:
    rows = (tip.get("seams") or {}).get(key) or []
    return [
        {"from": row.get("from"), "name": row.get("name"), "count": row.get("count", 1)}
        for row in rows
        if row.get("into") == module
    ]


def private_reaches(tip: Mapping[str, Any], module: str) -> Payload | None:
    """Who uses the module's private names: other source modules, and tests.

    None where the measurement cannot say (the counts are Python-only), so an
    absent answer is never read as "nobody reaches in".
    """
    capabilities = (tip.get("measurement") or {}).get("capabilities") or {}
    if capabilities.get("seams") == "unsupported":
        return None
    return {
        "from_source": _reaches(tip, "cross_module_private_reaches", module),
        "from_tests": _reaches(tip, "tests_private_reaches", module),
    }


def _module_cycle(tip: Mapping[str, Any], members: list[str]) -> Payload:
    graph, modules = tip.get("graph") or {}, tip.get("modules") or {}
    cycles = [tuple(map(str, cycle)) for cycle in graph.get("module_cycles") or []]
    imports = dict(zip(cycles, graph.get("module_cycle_imports") or [], strict=False))
    found = imports.get(tuple(members))
    return {
        "kind": "modules",
        "members": members,
        "paths": {m: (modules.get(m) or {}).get("path") for m in members},
        "dependencies": [] if found is None else [{"imports": list(found)}],
    }


def _component_cycle(tip: Mapping[str, Any], members: list[str]) -> Payload:
    edges = (tip.get("graph") or {}).get("edges") or []
    inside = [e for e in edges if e.get("source") in members and e.get("target") in members]
    return {
        "kind": "components",
        "members": members,
        "dependencies": [
            {
                "dependency": f"{edge.get('source')} -> {edge.get('target')}",
                "imports": list(edge.get("imports") or []),
            }
            for edge in inside
        ],
    }


def cycle_evidence(tip: Mapping[str, Any], finding: Finding) -> Payload:
    """A cycle's members and the imports among them.

    The members all reach each other, so the group can hold several loops:
    each import is a candidate to break, and removing one may leave a smaller
    cycle among the rest.
    """
    shape = _module_cycle if finding.metric == findings.MODULE_CYCLE else _component_cycle
    return shape(tip, findings.cycle_members(finding.target))


def dependency_evidence(tip: Mapping[str, Any], names: Sequence[str]) -> list[Payload]:
    """The imports behind each named dependency ("Source -> Target")."""
    edges = tip.get("graph", {}).get("edges", []) or []
    by_name = {f"{e.get('source')} -> {e.get('target')}": e for e in edges}
    return [
        {"dependency": name, "imports": list(by_name.get(name, {}).get("imports", []) or [])}
        for name in names
    ]


def exception_rows(history: FindingHistory, rows: Sequence[Finding]) -> list[Payload]:
    """Every accepted exception at the tip, the ones needing a decision first.

    ``blocks_pull_requests`` says whether the repo's own checks hold a pull
    request to the limit: a lapse is reported everywhere, but it blocks only
    where ``enforce_worsened`` is on.
    """
    reviews = {(r.metric, r.target): r for r in findings.exception_reviews(history)}
    enforced = bool(history.tip.get("review", {}).get("enforce_worsened"))
    values = {(f.metric, f.target): f.value for f in rows}
    listed = []
    for exc in history.tip.get("review", {}).get("exceptions", []) or []:
        key = (str(exc.get("metric", "")), str(exc.get("target", "")))
        review = reviews.get(key)
        listed.append(
            {
                "repo": history.repo,
                "metric": key[0],
                "target": key[1],
                "state": review.state if review else "ok",
                "value": review.value if review else values.get(key),
                "limit": exc.get("limit"),
                "blocks_pull_requests": enforced and exc.get("limit") is not None,
                "file": str(exc.get("file", "")),
                "reason": str(exc.get("reason", "")),
                "review": str(exc.get("review", "")),
            }
        )
    return sorted(listed, key=lambda row: (row["state"] == "ok", row["target"]))


def finding_counts(rows: Sequence[Finding]) -> Payload:
    """How many findings are open, and how many of those are new, worse or marginal."""
    open_rows = [f for f in rows if not f.accepted]
    return {
        "open": len(open_rows),
        "accepted": len(rows) - len(open_rows),
        "new": sum(f.status == "new" for f in open_rows),
        "worsened": sum(f.status == "worsened" for f in open_rows),
        "marginal": sum(triage.marginal(f) for f in open_rows),
    }


def kit_payload(report: DriftReport, status: RepoStatus) -> Payload:
    """The repo's vendored kit against the canonical one, and the checkout it
    was read from: the hub's clone, or a working copy as it stands. A checkout
    that could not be read has no installed version and no list of files,
    never an empty one."""
    compared = not report.unread
    drifted = [f.path for f in report.files if f.status not in ("same", "extra")]
    return {
        "canonical": report.kit_version,
        "installed": report.installed_version if compared else None,
        "drifted_files": drifted if compared else None,
        "error": report.unread or None,
        "read_from": {
            "managed": status.managed,
            "branch": status.branch,
            "head": status.head_sha,
            "dirty": status.dirty,
        },
    }


def checkout_payload(status: RepoStatus) -> Payload:
    """How fresh the hub's copy of a repo is: findings are current as of this fetch."""
    return {
        "managed": status.managed,
        "fetched_at": status.fetched_at,
        "error": status.fetch_error or status.error,
    }


def repo_status(
    entry: RepoEntry,
    history: FindingHistory | None,
    rows: Sequence[Finding],
    covered: Coverage,
    lithos: LithosView,
) -> Payload:
    """One repo's line in ``fleet_status`` (the tool adds its checkout)."""
    clusters = lithos.clusters(rows, [covered])
    reviews = findings.exception_reviews(history) if history and not history.error else []
    return {
        "repo": entry.name,
        "family": entry.family,
        "lithos_project": entry.lithos_project,
        "coverage": coverage_payload(covered),
        "findings": finding_counts(rows),
        "clusters": {
            band: sum(c.band == band for c in clusters) for band in ("act", "watch", "decided")
        },
        "exceptions_needing_decision": len(reviews),
        "gates": policy_payload(history.tip if history else {})["gates"],
    }


# ── Decision outcomes ──────────────────────────────────────────────────

NOT_HELD_SHOWN = 50
OUTCOME_KEYS = (
    "tasks",
    "findings",
    "left_out",
    "by_metric",
    "by_repo",
    "not_held",
    "not_held_total",
)


def _split_rows(splits: Sequence[outcomes.Split], name: str) -> list[Payload]:
    return [
        {name: s.name, **{k: v for k, v in dataclasses.asdict(s).items() if k != "name"}}
        for s in splits
    ]


def outcomes_payload(tally: outcomes.Tally | None, repo: str) -> Payload:
    """What was decided, per metric and per repo, and what became of it.

    ``tally`` is None when Lithos could not be asked: every count is then
    ``null``, never zero. ``repo`` keeps one repo's decisions.
    """
    if tally is None:
        return dict.fromkeys(OUTCOME_KEYS)
    kept = [o for o in tally.outcomes if not repo or o.repo == repo]
    shown = outcomes.Tally(tuple(kept))
    return {
        "tasks": shown.tasks,
        "findings": len(kept),
        "left_out": tally.left_out,
        "by_metric": _split_rows(outcomes.split(kept, "metric"), "metric"),
        "by_repo": _split_rows(outcomes.split(kept, "repo"), "repo"),
        "not_held": [dataclasses.asdict(o) for o in shown.not_held[:NOT_HELD_SHOWN]],
        "not_held_total": len(shown.not_held),
    }
