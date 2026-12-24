"""The numbers that prose restates are the numbers the rules use.

The guide, the skill and the MCP tool descriptions say "90%", "75%", "plus 15%"
and "within 25%" by hand. The rules live in the kit's ``scripts/quality.py`` and
in ``triage``; change one of them and these tests name every sentence to change.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from guardrail_hub import adrs, outcomes, triage
from guardrail_hub.kit import engine
from guardrail_hub.web_mcp import HubTools

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "agent-skills/plugins/guardrails/skills/guardrails"


def _percent(ratio: float) -> str:
    return f"{round(ratio * 100)}%"


NEAR = _percent(engine().NEAR_LIMIT)
UNUSED = _percent(engine().UNUSED_HEADROOM)
MARGIN = engine().MARGIN_PERCENT
FLOOR = _percent(triage.MARGINAL_OVER - 1)

HEADROOM_PROSE = {
    "kit/docs/quality-guide.md": (f"at {NEAR} of the limit", f"at {UNUSED} of the limit"),
    "docs/quality-guide.md": (f"plus {MARGIN}%",),
    str(SKILL / "references/exceptions.md"): (
        f"at {NEAR} of its limit",
        f"at {UNUSED} or less",
        f"\u00d7 {1 + MARGIN / 100:.2f}",
    ),
}
FLOOR_PROSE = (
    "README.md",
    "AGENTS.md",
    str(SKILL / "SKILL.md"),
    str(SKILL / "references/hub-tools.md"),
)


@pytest.mark.parametrize("path", sorted(HEADROOM_PROSE))
def test_the_headroom_marks_in_prose_are_the_kit_s(path: str) -> None:
    text = (ROOT / path).read_text(encoding="utf-8")

    missing = [phrase for phrase in HEADROOM_PROSE[path] if phrase not in text]

    assert not missing, f"{path} no longer states {missing}"


@pytest.mark.parametrize("path", FLOOR_PROSE)
def test_the_triage_floor_in_prose_is_the_one_triage_applies(path: str) -> None:
    assert f"within {FLOOR} of" in (ROOT / path).read_text(encoding="utf-8"), path


def test_the_tool_descriptions_agents_read_state_the_same_numbers() -> None:
    exceptions, queue = HubTools.list_exceptions.__doc__ or "", HubTools.work_queue.__doc__ or ""

    assert f"at {NEAR} of the" in exceptions and f"at {UNUSED} of the limit" in exceptions
    assert f"within {FLOOR} of their" in queue


def test_the_outcomes_prose_names_the_sample_and_the_bands_the_view_uses() -> None:
    tool = HubTools.decision_outcomes.__doc__ or ""
    guide = (SKILL / "references/hub-tools.md").read_text(encoding="utf-8")

    assert f"fewer than {outcomes.MIN_SAMPLE} decided findings" in tool
    assert f"fewer than {outcomes.MIN_SAMPLE} decided findings" in guide
    assert f"within {FLOOR}" in tool and f"`marginal` (within {FLOOR})" in guide
    for state in outcomes.HELD_ORDER:
        assert f"`{state}`" in tool and f"| `{state}` |" in guide, state


def test_the_suggested_limit_is_the_margin_the_prose_names() -> None:
    assert engine().suggested_limit(100) == 100 + MARGIN


def test_the_decision_record_bounds_in_prose_are_the_ones_applied() -> None:
    reference = (SKILL / "references/hub-tools.md").read_text(encoding="utf-8")

    assert f"up to {adrs.LINES_SHOWN} lines that name the file" in reference
    assert f"cut at {adrs.LINE_SHOWN} characters" in reference
    assert f"At most {adrs.RECORDS_SHOWN} records are listed" in reference
    assert f"`{adrs.DIRECTORY}/*.md`" in reference
