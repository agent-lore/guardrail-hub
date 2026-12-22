"""Budget classification: [budgets] declarations against the measured metrics.

The canonical kit says which keys are budgets, how each is read from a
snapshot, what a key's default policy is, and where a count stands against its
limit (``budget_state`` in ``scripts/quality.py``). The hub asks it and keeps
no copy of any of that. A key the kit does not know (a newer repo's, or one the
kit has removed) classifies as ``unknown``, grey in the UI, rather than raising.

The canonical kit is part of the hub, not of a monitored repo: like findings
and measurement, budgets cannot be classified without it, and its absence is a
broken installation, not a badge.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from guardrail_hub.kit import engine
from guardrail_hub.models import BudgetLevel, BudgetStatus

# The kit's states under the names the views use. A budget of zero that holds
# is simply ok; a non-zero one that holds is a ratchet on debt still there.
_LEVELS: dict[str, BudgetLevel] = {
    "unmeasured": "unknown",
    "breach": "breach",
    "slack": "slack",
    "held": "held",
}


def budget_actual(metrics: Mapping[str, Any], key: str) -> int | None:
    """Measured value for a budget key, or None when unknown/unreadable."""
    if (
        key in {"cross_module_private_refs", "tests_private_imports"}
        and metrics.get("measurement", {}).get("capabilities", {}).get("seams") == "unsupported"
    ):
        return None
    try:
        return engine().budget_actual(dict(metrics), key)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _level(budget: int, actual: int | None) -> BudgetLevel:
    state = engine().budget_state(actual, budget)
    return "ok" if state == "held" and budget == 0 else _LEVELS[state]


def budget_statuses(
    architecture: Mapping[str, Any], metrics: Mapping[str, Any] | None
) -> tuple[BudgetStatus, ...]:
    """Classify every [budgets] entry against the metrics snapshot (sorted by key).

    ``architecture`` is the file as TOML reads it: gates under ``[review]``.
    """
    declared = architecture.get("budgets", {})
    if not isinstance(declared, Mapping):
        return ()
    # The kit's rules read its own policy format, where the [review] gates sit at the top.
    policies, review = architecture.get("policies", {}), architecture.get("review", {})
    config = engine().policy_config(
        {
            **architecture,
            "policies": policies if isinstance(policies, Mapping) else {},
            "review": review if isinstance(review, Mapping) else {},
        }
    )
    statuses: list[BudgetStatus] = []
    for key in sorted(declared):
        raw = declared[key]
        if isinstance(raw, bool) or not isinstance(raw, int):
            continue  # malformed entry; the repo's own guardrail flags it
        actual = budget_actual(metrics, key) if metrics is not None else None
        statuses.append(
            BudgetStatus(
                key=key,
                budget=raw,
                actual=actual,
                headroom=None if actual is None else raw - actual,
                level=_level(raw, actual),
                policy=engine().policy_mode(config, key),
                note=engine().removed_budget_note(key, config) or "",
            )
        )
    return tuple(statuses)
