"""End-to-end: the kit's generators run against a real (synthetic) C++ project.

Applies the canonical kit with ``language = "cpp"`` into a scratch git repo,
authors a real ``docs/architecture.toml`` over a tiny .h/.cpp tree, then runs
``pytest tests/guardrail`` in a subprocess — twice, because of the documented
first-run ordering gotcha — and asserts the generated artifacts. This is the
same shape every real C++ port (e.g. a robot client) will use.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from guardrail_hub.installer import apply_kit

ARCHITECTURE = """\
[project]
root_package = "agent"
src_layout = "src"
language = "cpp"

[component_docs]
App = "The composition root."
Core = "The engine."
Util = "Leaf helpers."
Gen = "Generated protobuf headers (build dir)."

[components]
App = ["agent.app"]
Core = ["agent.core"]
Util = ["agent.util"]
Gen = ["agent.gen"]

[tiers]
App = ["App"]
Core = ["Core"]
Foundation = ["Util", "Gen"]

[budgets]
cross_component_module_edges = 4
component_cycles = 0
module_cycles = 0
lint_suppressions = 1
type_ignores = 0

[domain]
include_modules = []
exclude_modules = []

[cpp.virtual_includes]
"gen/" = "gen"
"""

SOURCES = {
    "src/util/log.h": "#pragma once\nvoid log_line(const char* msg);\n",
    "src/core/engine.h": '#pragma once\n#include "util/log.h"\nstruct Engine { int run(); };\n',
    "src/core/engine.cpp": (
        '#include "core/engine.h"\n'
        '#include "gen/api.pb.h"\n'
        "// block comment lines are counted as sloc (accepted approximation)\n"
        "int Engine::run() { return 0; }  // NOLINT(readability-convert-member-functions-to-static)\n"
    ),
    "src/app/main.cpp": (
        '#include "core/engine.h"\n#include "util/log.h"\nint main() { return Engine{}.run(); }\n'
    ),
    "tests/test_engine.cpp": (
        '#include "core/engine.h"\n'
        "TEST(Engine, DISABLED_Runs) { EXPECT_EQ(Engine{}.run(), 0); }\n"
        'TEST(Engine, OnTheRobot) { if (!on_robot()) GTEST_SKIP() << "host build"; }\n'
    ),
    # test_agent_instructions: a repository keeps its instructions in AGENTS.md
    "AGENTS.md": "# agent\n\nBuild with cmake.\n",
    "CLAUDE.md": "@AGENTS.md\n",
}


@pytest.fixture(scope="module")
def cpp_project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("cppkit") / "agent"
    (target / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=target, check=True)
    for rel, content in SOURCES.items():
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    apply_kit(target, language="cpp", root_package="agent")
    # replace the installer's TODO skeleton with a real, resolved config
    (target / "docs" / "architecture.toml").write_text(ARCHITECTURE, encoding="utf-8")
    (target / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")

    # The FIRST run must pass even though docs/generated/ starts empty —
    # conftest.py generates every artifact before validation (this is the
    # regression guard for the old run-twice ordering gotcha).
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/guardrail", "-q", "-p", "no:cacheprovider"],
        cwd=target,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return target


def test_component_diagram_shows_include_edges_and_virtual_seam(cpp_project: Path) -> None:
    diagram = (cpp_project / "docs" / "generated" / "architecture.md").read_text(encoding="utf-8")

    assert "graph TD" in diagram
    assert "App --> Core" in diagram
    assert "Core --> Gen" in diagram  # via [cpp.virtual_includes]
    assert "Core --> Util" in diagram


def test_metrics_merge_pairs_and_language_sections(cpp_project: Path) -> None:
    # the snapshot is a local, self-ignoring output — never under docs/generated/
    assert not (cpp_project / "docs" / "generated" / "metrics.json").exists()
    assert (cpp_project / ".guardrail" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    metrics = json.loads((cpp_project / ".guardrail" / "metrics.json").read_text(encoding="utf-8"))

    # engine.h + engine.cpp merge into one module; log.h and main.cpp are one each
    assert metrics["size"]["total_modules"] == 3
    assert metrics["graph"]["cross_component_edges"] == 4
    # every module-level edge is unique here, so the weighted count matches
    assert metrics["graph"]["cross_component_module_edges"] == 4
    assert metrics["domain"]["models"] == 0
    # the seams scan is python-only; cpp instances carry the zeroed section
    assert metrics["seams"]["cross_module_private_refs"] == 0
    assert metrics["seams"]["tests_private_detail"] == []
    # callers are resolved for Python only: no function is judged, none has a
    # parameter count; who imports a module is language-blind
    assert metrics["shape"]["functions_judged"] == 0
    assert metrics["shape"]["single_caller_functions"] == 0
    assert not any("callers" in f or "params" in f for f in metrics["functions"].values())
    # a module is a source and its header: each function says which it is in
    run = metrics["functions"]["agent.core.engine.Engine::run()"]
    assert (run["path"], run["paths"]) == (
        "src/core/engine.cpp",
        ["src/core/engine.cpp", "src/core/engine.h"],
    )
    assert (run["file"], run["line"]) == ("src/core/engine.cpp", 4)
    assert all("importers" in module for module in metrics["modules"].values())
    assert metrics["size"]["components"]["Core"]["modules"] == 1
    # complexity comes from lizard for cpp: Engine::run + main are the only
    # function DEFINITIONS (log.h holds a declaration, which lizard skips)
    assert metrics["complexity"]["total_functions"] == 2
    assert metrics["complexity"]["functions_over_10"] == 0
    assert metrics["complexity"]["components"]["Core"]["max_function"] == (
        "agent.core.engine.Engine::run()"
    )


def test_suppressions_are_counted_where_cpp_has_them_and_unmeasured_where_it_does_not(
    cpp_project: Path,
) -> None:
    metrics = json.loads((cpp_project / ".guardrail" / "metrics.json").read_text(encoding="utf-8"))
    report = (cpp_project / ".guardrail" / "metrics.md").read_text(encoding="utf-8")

    # No count of type suppressions: C++ has none to count, which is not zero.
    assert metrics["suppressions"] == {
        "conditional_skips": 1,
        "lint_suppressions": 1,
        "no_cover_pragmas": 0,
        "skipped_tests": 1,
        "unreadable_files": 0,
        "modules": {"agent.core.engine": {"lint_suppressions": 1}},
        "test_files": {"tests/test_engine.cpp": {"conditional_skips": 1, "skipped_tests": 1}},
    }
    assert metrics["measurement"]["capabilities"]["suppressions.type_ignores"] == "unsupported"
    # The declared budgets: one is held at its count, the other has no measurement.
    assert metrics["review"]["actuals"]["lint_suppressions"] == 1
    assert "type_ignores" not in metrics["review"]["actuals"]
    assert "| `lint_suppressions` | 1 | 1 | held | review |" in report
    assert "| `type_ignores` | — | 0 | unmeasured | review |" in report
    assert "Budget type_ignores has no supported measurement." in report
    assert "(`type: ignore`, `pyright: ignore`): not measured for this language" in report


def test_a_tracefile_becomes_coverage_of_the_functions_the_snapshot_names(
    cpp_project: Path,
) -> None:
    # What a C++ test run leaves (gcovr --lcov): lines and how often each ran.
    tracefile = "SF:src/core/engine.cpp\nDA:4,2\nend_of_record\nSF:src/app/main.cpp\nDA:3,0\nend_of_record\n"
    (cpp_project / "coverage.info").write_text(tracefile, encoding="utf-8")
    command = [sys.executable, "scripts/coverage_evidence.py", "normalize", "coverage.info"]

    done = subprocess.run(
        [*command, "--out", "evidence.json", "--tool", "gcovr 8.9"],
        cwd=cpp_project,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    evidence = json.loads((cpp_project / "evidence.json").read_text(encoding="utf-8"))
    metrics = json.loads((cpp_project / ".guardrail" / "metrics.json").read_text(encoding="utf-8"))
    assert evidence["tool"] == "gcovr 8.9"
    assert evidence["files"] == {
        "src/app/main.cpp": {
            "lines": [0, 1],
            "functions": {"main()": {"line": 3, "lines": [0, 1]}},
        },
        "src/core/engine.cpp": {
            "lines": [1, 1],
            "functions": {"Engine::run()": {"line": 4, "lines": [1, 1]}},
        },
    }
    # The same name and the same first line as the snapshot's: that is the join.
    for path, entry in evidence["files"].items():
        for name, counts in entry["functions"].items():
            (row,) = [f for t, f in metrics["functions"].items() if t.endswith("." + name)]
            assert (row["file"], row["line"]) == (path, counts["line"])


def test_domain_model_artifact_is_omitted_for_cpp(cpp_project: Path) -> None:
    generated = cpp_project / "docs" / "generated"

    assert not (generated / "domain_model.md").exists()
    assert (generated / "README.md").is_file()
    index = (generated / "README.md").read_text(encoding="utf-8")
    assert "domain_model.md" not in index
    assert "test_layering_contract.py" in index  # the cpp enforcement legend


def test_generated_prose_uses_declared_tier_names(cpp_project: Path) -> None:
    """Index/metrics prose must speak the repo's own [tiers] vocabulary."""
    generated = cpp_project / "docs" / "generated"
    index = (generated / "README.md").read_text(encoding="utf-8")
    metrics_md = (cpp_project / ".guardrail" / "metrics.md").read_text(encoding="utf-8")

    assert "grouped by tier (App → Core → Foundation)" in index
    assert "Tier subgraphs (App / Core / Foundation)" in index
    assert "Tier-skipping edges (App → Foundation)" in metrics_md
    assert "Entrypoints" not in index and "Entrypoints" not in metrics_md


def test_component_page_lists_merged_module(cpp_project: Path) -> None:
    page = (cpp_project / "docs" / "generated" / "components" / "Core.md").read_text(
        encoding="utf-8"
    )

    assert "`agent.core.engine`" in page
    assert "## Public API" in page  # section header present, no Python API entries
    assert "### `agent.core.engine`" not in page


def test_upward_include_edge_fails_layering_contract(cpp_project: Path) -> None:
    offender = cpp_project / "src" / "util" / "bad.h"
    offender.write_text('#pragma once\n#include "core/engine.h"\n', encoding="utf-8")
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/guardrail/test_layering_contract.py",
                "-q",
                "-p",
                "no:cacheprovider",
            ],
            cwd=cpp_project,
            capture_output=True,
            text=True,
        )
    finally:
        offender.unlink()

    assert result.returncode != 0
    assert "Util -> Core" in result.stdout
