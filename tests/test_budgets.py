"""Unit tests for budget classification."""

from __future__ import annotations

from tests.conftest import make_metrics

from guardrail_hub.budgets import budget_actual, budget_statuses

ARCH = {
    "budgets": {
        "cross_component_module_edges": 6,
        "component_cycles": 0,
        "cross_module_private_refs": 2,
        "tests_private_imports": 4,
        "max_module_lines": 200,
        "functions_over_10": 0,
        "future_metric": 3,
    }
}


def test_actual_extraction() -> None:
    metrics = make_metrics()

    assert budget_actual(metrics, "cross_component_module_edges") == 5
    assert budget_actual(metrics, "component_cycles") == 0
    assert budget_actual(metrics, "max_module_lines") is None  # removed in kit 1.7.5
    # Removed in kit 1.9.1: [review] judges each function, module and dependency.
    for per_entity in ("cross_component_edges", "functions_over_10", "modules_over_800_lines"):
        assert budget_actual(metrics, per_entity) is None, per_entity
    assert budget_actual(metrics, "module_cycles") == 0
    assert budget_actual(metrics, "cross_module_private_refs") == 2
    assert budget_actual(metrics, "tests_private_imports") == 1


def test_unknown_key_is_none() -> None:
    assert budget_actual(make_metrics(), "future_metric") is None


def test_missing_section_is_none() -> None:
    assert budget_actual({}, "cross_component_module_edges") is None


def test_levels() -> None:
    statuses = {s.key: s for s in budget_statuses(ARCH, make_metrics())}

    assert statuses["cross_component_module_edges"].level == "slack"  # 5 < 6: lower it to 5
    assert statuses["cross_component_module_edges"].headroom == 1
    assert statuses["component_cycles"].level == "ok"  # a zero that holds
    assert statuses["cross_module_private_refs"].level == "held"  # 2 == 2: a working ratchet
    assert statuses["tests_private_imports"].level == "slack"  # 1 < 4
    assert statuses["max_module_lines"].level == "unknown"  # a key the kit removed
    assert statuses["functions_over_10"].level == "unknown"  # and one it removed later
    # A removed key says what to do, in the kit's words; an unknown one has nothing to say.
    assert "functions_over_10 was removed in kit 1.9.1" in statuses["functions_over_10"].note
    assert "[review] function_complexity" in statuses["functions_over_10"].note
    assert statuses["future_metric"].note == statuses["component_cycles"].note == ""
    assert statuses["future_metric"].level == "unknown"
    assert statuses["future_metric"].actual is None


def test_a_suppression_budget_is_classified_only_where_the_count_was_measured() -> None:
    arch = {"budgets": {"type_ignores": 5, "skipped_tests": 0, "lint_suppressions": 3}}
    counts = {"lint_suppressions": 4, "no_cover_pragmas": 0, "skipped_tests": 0}

    python = {
        s.key: s
        for s in budget_statuses(arch, make_metrics(suppressions=counts | {"type_ignores": 5}))
    }
    cpp = {s.key: s for s in budget_statuses(arch, make_metrics(suppressions=counts))}
    before_kit_1_9_9 = {s.key: s for s in budget_statuses(arch, make_metrics())}

    assert {key: (s.level, s.actual) for key, s in python.items()} == {
        "lint_suppressions": ("breach", 4),
        "skipped_tests": ("ok", 0),
        "type_ignores": ("held", 5),
    }
    assert {s.policy for s in python.values()} == {"review"}  # reported, never blocking
    # C++ has no type suppressions to count, and an older snapshot counted none
    # of these: no number, which is not a zero.
    assert (cpp["type_ignores"].level, cpp["type_ignores"].actual) == ("unknown", None)
    assert {(s.level, s.actual) for s in before_kit_1_9_9.values()} == {("unknown", None)}


def test_a_removed_key_that_was_an_invariant_says_what_deleting_it_changes() -> None:
    def note(review: dict) -> str:
        """The note for the file as TOML reads it: the gates sit under [review]."""
        pinned = {
            "budgets": {"cross_component_edges": 4},
            "policies": {"cross_component_edges": "invariant"},
            "review": review,
        }
        (status,) = budget_statuses(pinned, make_metrics())
        return status.note

    assert "It was declared an invariant, so it blocked." in note({})
    assert "get an explicit decision first" in note({})
    # The gate is read where the file declares it, so on and off read differently.
    assert "(here enforce_new_edges is off)" in note({"enforce_new_edges": False})
    assert "(here enforce_new_edges is off)" in note({})  # off unless switched on
    assert "(here enforce_new_edges is on)" in note({"enforce_new_edges": True})


def test_a_malformed_review_table_still_classifies_the_budgets() -> None:
    broken = {"budgets": {"component_cycles": 0}, "policies": "nonsense", "review": "nonsense"}

    (status,) = budget_statuses(broken, make_metrics())

    assert (status.key, status.level, status.policy) == ("component_cycles", "ok", "invariant")


def test_breach() -> None:
    metrics = make_metrics(graph={"cross_component_module_edges": 9})

    statuses = {s.key: s for s in budget_statuses(ARCH, metrics)}

    assert statuses["cross_component_module_edges"].level == "breach"
    assert statuses["cross_component_module_edges"].headroom == -3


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
    assert statuses["cross_component_module_edges"] == "review"
    declared = {**ARCH, "policies": {"cross_component_module_edges": "context"}}
    by_key = {s.key: s.policy for s in budget_statuses(declared, make_metrics())}
    assert by_key["cross_component_module_edges"] == "context"
