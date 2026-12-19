"""Metric time series over a repo's mainline commits.

Two sources, one shape. With hub measurement on, every first-parent commit is
a point, measured by the hub's canonical analyzer (``mine_measured``). Without
it, the series is mined from the snapshots a repo committed itself — the kit
< 1.7 arrangement, where the git history of ``docs/generated/metrics.json``
*is* the series (``mine_history``). Both walk first-parent history of the
default branch so a feature-branch checkout still charts mainline.
"""

from __future__ import annotations

import datetime
import json
import math
from collections.abc import Callable, Mapping
from typing import Any

from guardrail_hub import gitio
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.models import Measurement, MetricPoint, RepoEntry

SNAPSHOT_PATH = "docs/generated/metrics.json"


def snapshot_path(entry: RepoEntry) -> str:
    """Repo-relative path of the metrics snapshot (subdir-aware for monorepos)."""
    return f"{entry.subdir}/{SNAPSHOT_PATH}" if entry.subdir else SNAPSHOT_PATH


def committed_snapshot(entry: RepoEntry, sha: str) -> tuple[str, str, dict]:
    """``(status, error, metrics)`` for the snapshot a repo committed at ``sha``."""
    try:
        metrics = json.loads(gitio.show_file(entry.path, sha, snapshot_path(entry)))
        if not isinstance(metrics, dict):
            raise ValueError("snapshot is not a JSON object")
        for key in ("graph", "size", "complexity", "measurement", "quality", "tests"):
            if key in metrics and not isinstance(metrics[key], dict):
                raise ValueError(f"invalid snapshot section: {key}")
        if not isinstance(metrics.get("measurement", {}).get("capabilities", {}), dict):
            raise ValueError("invalid measurement capabilities")
    except RepoAccessError as exc:
        return "missing", str(exc), {}
    except (ValueError, TypeError) as exc:
        return "invalid", str(exc), {}
    return "measured", "", metrics


def _point(
    sha: str,
    timestamp: str,
    status: str,
    error: str,
    metrics: Mapping[str, Any],
    borrowed_config: str = "",
) -> MetricPoint:
    return MetricPoint(
        sha=sha,
        date=datetime.datetime.fromisoformat(timestamp).date(),
        metrics=metrics,
        timestamp=timestamp,
        status=status,
        error=error,
        borrowed_config=borrowed_config,
    )


def mine_history(entry: RepoEntry, ref: str) -> tuple[MetricPoint, ...]:
    """One MetricPoint per first-parent commit of ``ref`` touching the snapshot.

    Missing or malformed snapshots remain explicit gaps with commit identity.
    """
    commits = gitio.first_parent_commits(entry.path, ref, snapshot_path(entry))
    return tuple(
        _point(sha, timestamp, *committed_snapshot(entry, sha)) for sha, timestamp in commits
    )


def mine_measured(
    entry: RepoEntry,
    ref: str,
    lookup: Callable[[str], Measurement | None],
    limit: int,
) -> tuple[MetricPoint, ...]:
    """One MetricPoint per first-parent commit of ``ref``, from hub measurements.

    ``lookup`` returns what is known about a commit, or None when it has not
    been measured yet (a ``pending`` gap). Commits older than the first
    measured one are dropped: they predate the kit, or the backfill has not
    reached them, and neither is a gap in the series.
    """
    points: list[MetricPoint] = []
    commits = gitio.first_parent_commits(entry.path, ref, entry.subdir or ".", limit)
    for sha, timestamp in commits:
        found = lookup(sha)
        if found is None:
            points.append(_point(sha, timestamp, "pending", "not measured yet", {}))
        elif found.status == "measured":
            points.append(
                _point(sha, timestamp, "measured", "", found.metrics, found.borrowed_config)
            )
        else:
            points.append(_point(sha, timestamp, "invalid", found.error, {}))
    first = next((i for i, p in enumerate(points) if p.status == "measured"), len(points))
    return tuple(points[first:])


def extract(metrics: Mapping[str, Any], dotted_key: str) -> Any:
    """Value at a dotted path; a list-valued path is summarized via ``.count``.

    Same convention as the kit's scripts. Returns None for missing paths so
    charts and tables can render gaps instead of crashing on schema variance
    (e.g. ``mcp.tools`` exists only in repos with the tool-catalog adapter).
    Keys that themselves contain dots — module names under ``modules.`` — are
    matched greedily, longest joined run first: at each mapping level the
    longest dot-joined run of remaining segments that IS a key there is
    consumed (so ``modules.pkg.mod.sloc`` finds the ``pkg.mod`` entry even
    though the package module ``pkg`` is a sibling key).
    """
    capabilities = metrics.get("measurement", {}).get("capabilities", {})
    if capabilities.get(dotted_key, capabilities.get(dotted_key.split(".")[0])) == "unsupported":
        return None
    value: Any = metrics
    parts = dotted_key.split(".")
    i = 0
    while i < len(parts):
        if parts[i] == "count" and isinstance(value, list):
            return len(value)
        if not isinstance(value, Mapping):
            return None
        for j in range(len(parts), i, -1):
            joined = ".".join(parts[i:j])
            if joined in value:
                value = value[joined]
                i = j
                break
        else:
            return None
    return value


def series(points: tuple[MetricPoint, ...], keys: list[str]) -> dict[str, Any]:
    """Chart-ready shape: dates/shas plus one value list per requested key."""
    return {
        "dates": [p.date.isoformat() for p in points],
        "timestamps": [p.timestamp or p.date.isoformat() + "T00:00:00+00:00" for p in points],
        "statuses": [p.status for p in points],
        "errors": [p.error for p in points],
        # Non-empty where a pre-adoption commit was measured with a later
        # commit's architecture.toml: its component split is that commit's.
        "config_from": [p.borrowed_config for p in points],
        "measurements": [p.metrics.get("measurement", {}) for p in points],
        "shas": [p.sha for p in points],
        "series": {
            key: [
                extract(p.metrics, key) if value_status(p, key) == "measured" else None
                for p in points
            ]
            for key in keys
        },
        "value_statuses": {key: [value_status(p, key) for p in points] for key in keys},
        "boundaries": measurement_boundaries(points),
    }


def measurement_boundaries(points: tuple[MetricPoint, ...]) -> list[int]:
    """Indexes of points measured on a different basis from the one before.

    A trend line must break there: the two values are not comparable.
    """
    return [
        i
        for i in range(1, len(points))
        if points[i - 1].metrics.get("measurement", {}) != points[i].metrics.get("measurement", {})
        and measurement_basis(points[i - 1]) != measurement_basis(points[i])
    ]


def measurement_basis(point: MetricPoint) -> dict:
    metadata = dict(point.metrics.get("measurement", {}))
    metadata.pop("source_hash", None)
    return metadata


def value_status(point: MetricPoint, key: str) -> str:
    if point.status != "measured":
        return point.status
    section = key.split(".")[0]
    capabilities = point.metrics.get("measurement", {}).get("capabilities", {})
    if capabilities.get(key, capabilities.get(section)) == "unsupported":
        return "unsupported"
    if section == "quality" and len(key.split(".")) > 1:
        evidence = point.metrics.get("quality", {}).get(key.split(".")[1], {})
        if evidence.get("status", "missing") != "measured":
            return evidence.get("status", "missing")
    value = extract(point.metrics, key)
    if value is None:
        return "missing"
    return "measured" if type(value) in (int, float) and math.isfinite(value) else "invalid"
