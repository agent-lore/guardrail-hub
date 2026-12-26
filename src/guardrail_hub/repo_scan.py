"""Worktree scanner: what a registered repo looks like right now.

Reads the checkout as-is (committed or not): ``docs/architecture.toml`` for
budgets and tiers, and the ``docs/generated/`` listing for the doc viewer. The
current metrics snapshot is the hub's own measurement of HEAD when the caller
has one, else the ``docs/generated/metrics.json`` a kit < 1.7 repo commits.
Any per-repo problem lands in ``RepoStatus.error`` — a broken or missing repo
renders as a badge, never a crash.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from guardrail_hub import gitio
from guardrail_hub.budgets import budget_statuses
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.models import ComponentRow, Measurement, RepoEntry, RepoSnapshot, RepoStatus

GENERATED_DIR = "docs/generated"
ARCHITECTURE_TOML = "docs/architecture.toml"


def _status(entry: RepoEntry) -> RepoStatus:
    """What the checkout is, as far as it could be asked. A path that cannot
    be looked at, or a git that cannot say, is an error on a checkout taken to
    be there: it is not a missing checkout and not a directory without a repo."""
    try:
        if not entry.path.is_dir():
            return RepoStatus(present=False, error=f"checkout not found at {entry.path}")
        if not gitio.is_git_repo(entry.path):
            return RepoStatus(present=True, is_git=False, error="not a git repository")
        if entry.subdir and not entry.root.is_dir():
            return RepoStatus(present=True, is_git=True, error=f"subdir {entry.subdir!r} not found")
        branch = gitio.current_branch(entry.path)
        return RepoStatus(
            present=True,
            is_git=True,
            branch=branch,
            on_default_branch=branch == entry.default_branch,
            dirty=gitio.is_dirty(entry.path),
            head_sha=gitio.head_sha(entry.path),
        )
    except RepoAccessError as exc:
        return RepoStatus(present=True, is_git=True, error=str(exc))
    except OSError as exc:
        return RepoStatus(present=True, is_git=True, error=f"cannot read {entry.path}: {exc}")


def _load_metrics(repo: Path) -> tuple[Mapping[str, Any] | None, str]:
    path = repo / GENERATED_DIR / "metrics.json"
    if not path.is_file():
        return None, "no metrics.json — kit not applied or diagrams never generated"
    try:
        metrics = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"unreadable metrics.json: {exc}"
    if not isinstance(metrics, dict):
        return None, "metrics.json is not a JSON object"
    for section in ("graph", "size", "complexity", "tests", "measurement", "review", "quality"):
        if section in metrics and not isinstance(metrics[section], dict):
            return None, f"invalid metrics section: {section}"
    return metrics, ""


def _load_architecture(repo: Path) -> Mapping[str, Any]:
    """What the repo's architecture.toml says ({}: it has none). Raises
    OSError where the file is there and cannot be read, and ValueError where
    it is not valid TOML: neither is a repo without budgets."""
    path = repo / ARCHITECTURE_TOML
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _tier_of(component: str, architecture: Mapping[str, Any]) -> str:
    tiers = architecture.get("tiers", {})
    if isinstance(tiers, Mapping):
        for tier, members in tiers.items():
            if isinstance(members, list) and component in members:
                return str(tier)
    return ""


def component_rows(
    metrics: Mapping[str, Any], architecture: Mapping[str, Any]
) -> tuple[ComponentRow, ...]:
    """Merge the snapshot's per-component graph/size/complexity stats into rows."""
    graph = metrics.get("graph", {}).get("components", {})
    size = metrics.get("size", {}).get("components", {})
    complexity = metrics.get("complexity", {}).get("components", {})
    if not isinstance(graph, Mapping):
        return ()
    rows: list[ComponentRow] = []
    for name in sorted(graph):
        g = graph.get(name, {})
        s = size.get(name, {}) if isinstance(size, Mapping) else {}
        c = complexity.get(name, {}) if isinstance(complexity, Mapping) else {}
        rows.append(
            ComponentRow(
                name=name,
                tier=_tier_of(name, architecture),
                modules=int(s.get("modules", 0)),
                lines=int(s.get("lines", 0)),
                sloc=int(s.get("sloc", 0)),
                fan_in=int(g.get("fan_in", 0)),
                fan_out=int(g.get("fan_out", 0)),
                instability=g.get("instability"),
                max_complexity=int(c.get("max_complexity", 0)),
                functions_over_10=int(c.get("functions_over_10", 0)),
            )
        )
    return tuple(rows)


def _doc_listing(repo: Path) -> tuple[str, ...]:
    generated = repo / GENERATED_DIR
    if not generated.is_dir():
        return ()
    return tuple(
        sorted(str(p.relative_to(generated)) for p in generated.rglob("*.md") if p.is_file())
    )


def measurement_status(entry: RepoEntry, metrics: Mapping[str, Any] | None) -> tuple[str, str]:
    if metrics is None:
        return "missing", "No metrics snapshot"
    meta = metrics.get("measurement", {})
    if not meta:
        return "legacy", "No provenance; measurement scope and comparability are unverified"
    try:
        root = entry.root.resolve()
        source = (root / meta["scope"]["source_root"]).resolve()
        if not source.is_relative_to(root) or not source.is_dir():
            return "invalid", "Measurement source root is unavailable or outside the checkout"
        suffixes = meta["scope"]["source_suffixes"]
        sources = {}
        for path in sorted(source.rglob("*")):
            if path.is_file() and path.suffix in suffixes:
                if not path.resolve().is_relative_to(root):
                    return "invalid", "Source file escapes the checkout"
                sources[path.relative_to(root).as_posix()] = hashlib.sha256(
                    path.read_text(encoding="utf-8").encode()
                ).hexdigest()
        current = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
        if current != meta["source_hash"]:
            return "stale", "Source in this checkout differs from the measured snapshot"
        return "measured", "Snapshot matches the measured source files"
    except (KeyError, TypeError, OSError, AttributeError, ValueError, RuntimeError) as exc:
        # RuntimeError: a source root that is a link leading back to itself.
        return "invalid", f"Invalid measurement provenance: {exc}"


def _current_metrics(
    entry: RepoEntry, measured: Measurement | None, measuring: bool
) -> tuple[Mapping[str, Any] | None, str, str]:
    """``(metrics, error, source)``: the hub's measurement of HEAD, else the committed file."""
    if measured is not None and measured.status == "measured":
        return measured.metrics, "", "hub"
    metrics, error = _load_metrics(entry.root)
    if metrics is not None:
        return metrics, "", "committed"
    if measured is not None:
        return None, f"cannot measure HEAD: {measured.error}", ""
    if measuring and not (entry.root / GENERATED_DIR / "metrics.json").is_file():
        return None, "HEAD not measured yet — the measuring pass has not reached it", ""
    return None, error, ""


def scan(
    entry: RepoEntry, measured: Measurement | None = None, measuring: bool = False
) -> RepoSnapshot:
    """Read one registered checkout into a RepoSnapshot (never raises).

    ``measured`` is the hub's measurement of HEAD, when it has one;
    ``measuring`` says the hub measures this repo at all (so a missing
    snapshot means "not yet", not "kit not applied").
    """
    status = _status(entry)
    if not status.present or not status.is_git or status.error:
        return RepoSnapshot(entry=entry, status=status)
    try:
        return _read(entry, status, measured, measuring)
    except OSError as exc:
        # Something in the checkout could not be read: its config, a directory
        # of generated files. What git said of the checkout stands (its
        # branch, whether it is dirty). The HEAD is left out, as for a checkout
        # that did not answer: nothing keeps such a snapshot, so the next read
        # looks again.
        unread = f"cannot read the checkout: {exc}"
        return RepoSnapshot(entry=entry, status=replace(status, head_sha="", error=unread))


def _read(
    entry: RepoEntry, status: RepoStatus, measured: Measurement | None, measuring: bool
) -> RepoSnapshot:
    """The snapshot of a checkout git answered for. Raises OSError where a
    path in it cannot be read, which is not a path that is absent."""
    metrics, metrics_error, source = _current_metrics(entry, measured, measuring)
    if metrics_error:
        status = RepoStatus(
            present=True,
            is_git=True,
            branch=status.branch,
            on_default_branch=status.on_default_branch,
            dirty=status.dirty,
            head_sha=status.head_sha,
            error=metrics_error,
        )
    try:
        architecture = _load_architecture(entry.root)
    except ValueError as exc:
        # Shown, and kept: it is what the commit holds until the next one.
        invalid = f"{ARCHITECTURE_TOML} is not valid TOML: {exc}"
        return RepoSnapshot(
            entry=entry, status=replace(status, error=invalid), measurement_status="invalid"
        )
    schema = metrics.get("schema") if metrics else None
    try:
        budgets = budget_statuses(architecture, metrics)
        components = component_rows(metrics, architecture) if metrics else ()
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        return RepoSnapshot(
            entry=entry,
            status=replace(status, error=f"Invalid metrics/configuration: {exc}"),
            measurement_status="invalid",
        )
    freshness, note = measurement_status(entry, metrics)
    return RepoSnapshot(
        entry=entry,
        status=status,
        schema=schema if isinstance(schema, int) else None,
        metrics=metrics,
        budgets=budgets,
        components=components,
        docs=_doc_listing(entry.root),
        measurement_status=freshness,
        measurement_note=note,
        architecture=architecture,
        source=source,
    )
