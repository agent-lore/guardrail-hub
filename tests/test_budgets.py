"""Unit tests for budget classification."""

from __future__ import annotations

from tests.conftest import make_metrics

from guardrail_hub.budgets import budget_actual, budget_statuses

ARCH = {
    "budgets": {
        "cross_component_edges": 6,
        "component_cycles": 0,
        "cross_module_private_refs": 2,
        "tests_private_imports": 4,
        "max_module_lines": 200,
        "future_metric": 3,
    }
}


def test_actual_extraction() -> None:
    metrics = make_metrics()

    assert budget_actual(metrics, "cross_component_edges") == 5
    assert budget_actual(metrics, "component_cycles") == 0
    assert budget_actual(metrics, "modules_over_800_lines") == 0
    assert budget_actual(metrics, "max_module_lines") is None  # removed in kit 1.7.5
    assert budget_actual(metrics, "module_cycles") == 0
    assert budget_actual(metrics, "cross_module_private_refs") == 2
    assert budget_actual(metrics, "tests_private_imports") == 1


def test_unknown_key_is_none() -> None:
    assert budget_actual(make_metrics(), "future_metric") is None


def test_missing_section_is_none() -> None:
    assert budget_actual({}, "cross_component_edges") is None


def test_levels() -> None:
    statuses = {s.key: s for s in budget_statuses(ARCH, make_metrics())}

    assert statuses["cross_component_edges"].level == "slack"  # 5 < 6: lower it to 5
    assert statuses["cross_component_edges"].headroom == 1
    assert statuses["component_cycles"].level == "ok"  # a zero that holds
    assert statuses["cross_module_private_refs"].level == "held"  # 2 == 2: a working ratchet
    assert statuses["tests_private_imports"].level == "slack"  # 1 < 4
    assert statuses["max_module_lines"].level == "unknown"  # a key the kit removed
    assert statuses["future_metric"].level == "unknown"
    assert statuses["future_metric"].actual is None


def test_breach() -> None:
    metrics = make_metrics(graph={"cross_component_edges": 9})

    statuses = {s.key: s for s in budget_statuses(ARCH, metrics)}

    assert statuses["cross_component_edges"].level == "breach"
    assert statuses["cross_component_edges"].headroom == -3


def test_no_metrics_all_unknown() -> None:
    statuses = budget_statuses(ARCH, None)

    assert statuses and all(s.level == "unknown" for s in statuses)


def test_no_budgets_section() -> None:
    assert budget_statuses({}, make_metrics()) == ()


def test_the_hub_and_the_pull_request_report_agree_on_every_budget() -> None:
    """The dashboard's level and the report's suggestion come from one rule.

    A budget the report asks to lower is ``slack`` on the dashboard and no
    other; one at its measured count is quiet in both.
    """
    from guardrail_hub.kit import engine

    declared = {"component_cycles": 0, "cross_module_private_refs": 2, "tests_private_imports": 4}
    metrics = make_metrics()
    review = engine().policy_config({"budgets": declared})
    review["actuals"] = {key: budget_actual(metrics, key) for key in declared}
    report = engine().report({**metrics, "review": review}, {**metrics, "review": review})

    slack = {s.key for s in budget_statuses({"budgets": declared}, metrics) if s.level == "slack"}
    asked = {
        key
        for key in declared
        if any(f"budget {key} to " in line for line in report["suggestions"])
    }

    assert slack == asked == {"tests_private_imports"}


def test_policy_defaults_come_from_the_kit() -> None:
    statuses = {s.key: s.policy for s in budget_statuses(ARCH, make_metrics())}

    assert statuses["component_cycles"] == "invariant"  # the kit's default for cycles
    assert statuses["cross_component_edges"] == "review"
    assert (
        budget_statuses({**ARCH, "policies": {"cross_component_edges": "context"}}, make_metrics())[
            1
        ].policy
        == "context"
    )
