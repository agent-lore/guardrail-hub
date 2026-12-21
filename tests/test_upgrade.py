"""``guardrail-hub upgrade``: an installed kit brought to the canonical one, safely."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from tests.conftest import apply_core_kit, git, make_monorepo, make_repo

from guardrail_hub import upgrade
from guardrail_hub.cli import main
from guardrail_hub.errors import KitError
from guardrail_hub.kit import kit_root, kit_version

GUARDRAIL = "tests/guardrail"
INDEX = f"{GUARDRAIL}/_index.py"
SHAPE = f"{GUARDRAIL}/_shape.py"
CONFIG = "docs/architecture.toml"
# An architecture.toml as a repo on an older kit wrote it: a removed ceiling in
# both tables, with comments of its own and a neighbour that must survive.
OLD_CONFIG = """
[project]
root_package = "fixture"

[components]
Core = ["fixture.core"]

[budgets]
# cycles are the architecture; keep them at zero
component_cycles = 0
max_module_lines = 950  # raised for the parser
module_cycles = 0

[policies]
max_module_lines = "review"
component_cycles = "invariant"

[notes]
max_module_lines = "a key of the same name in a table the kit does not own"
"""
EARLIER = "def earlier_kit_version():\n    return 1\n"


def commit(repo: Path, message: str = "state") -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, "--no-verify")


@pytest.fixture()
def installed(tmp_path: Path) -> Path:
    """A repo with the canonical kit, recorded as kit 1.0.0, everything committed."""
    repo = make_repo(tmp_path)
    apply_core_kit(repo)
    commit(repo, "install the kit")
    return repo


@pytest.fixture()
def behind(installed: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The same repo as an older kit left it: one file on an earlier canonical state,
    one file the kit had not added yet, and a config that declares a removed budget."""
    (installed / INDEX).write_text(EARLIER, encoding="utf-8")
    (installed / SHAPE).unlink()
    (installed / CONFIG).write_text(OLD_CONFIG, encoding="utf-8")
    commit(installed, "as an older kit left it")
    # The history the hub ships, plus the state this fixture calls an earlier kit version.
    known = json.loads(upgrade.HISTORY_FILE.read_text(encoding="utf-8"))
    known[INDEX] = [*known[INDEX], upgrade.digest(INDEX, EARLIER)]
    history = installed.parent / "kit_history.json"
    history.write_text(json.dumps(known), encoding="utf-8")
    monkeypatch.setattr(upgrade, "HISTORY_FILE", history)
    return installed


def canonical(path: str) -> bytes:
    return (kit_root() / path).read_bytes()


# --- the plan ----------------------------------------------------------------- #
def test_a_repo_on_the_canonical_kit_has_nothing_to_do(installed: Path) -> None:
    (installed / GUARDRAIL / "KIT_VERSION").write_text(kit_version() + "\n", encoding="utf-8")
    commit(installed)

    planned = upgrade.plan(installed)

    assert not planned.writes and not planned.blocked
    assert upgrade.describe("fixture", planned, applied=False) == (
        f"fixture: kit {kit_version()}, nothing to do\n"
    )


def test_the_plan_names_what_is_behind_what_is_new_and_what_the_config_loses(
    behind: Path,
) -> None:
    planned = upgrade.plan(behind)

    assert (planned.installed, planned.target) == ("1.0.0", kit_version())
    assert planned.replace == (INDEX,)
    assert planned.add == (SHAPE,)
    assert not planned.blocked
    assert [note.split(" deleted")[0] for note in planned.config_notes] == [
        "[budgets] max_module_lines",
        "[policies] max_module_lines",
    ]
    assert "[review] module_lines judges it instead" in planned.config_notes[0]
    # Planning writes nothing.
    assert (behind / INDEX).read_text(encoding="utf-8") == EARLIER
    assert git(behind, "status", "--porcelain") == ""


def test_upgrading_replaces_adds_migrates_and_a_second_run_finds_nothing(behind: Path) -> None:
    upgrade.apply(upgrade.plan(behind))

    assert (behind / INDEX).read_bytes() == canonical(INDEX)
    assert (behind / SHAPE).read_bytes() == canonical(SHAPE)
    assert (behind / GUARDRAIL / "KIT_VERSION").read_text(encoding="utf-8") == kit_version() + "\n"
    text = (behind / CONFIG).read_text(encoding="utf-8")
    config = tomllib.loads(text)
    assert config["budgets"] == {"component_cycles": 0, "module_cycles": 0}
    assert config["policies"] == {"component_cycles": "invariant"}
    # Text, not a rewrite: comments, order and the other table's key are as written.
    assert "# cycles are the architecture; keep them at zero\ncomponent_cycles = 0\n" in text
    assert config["notes"]["max_module_lines"].startswith("a key of the same name")
    assert text == OLD_CONFIG.replace(
        "max_module_lines = 950  # raised for the parser\n", ""
    ).replace('max_module_lines = "review"\n', "")
    commit(behind, "the upgrade")
    again = upgrade.plan(behind)
    assert not again.writes and not again.blocked


def test_a_reformatted_port_is_the_same_kit_and_is_left_alone(installed: Path) -> None:
    source = (installed / INDEX).read_text(encoding="utf-8")
    (installed / INDEX).write_text(
        "# reflowed for an 88-column repo\n\n" + source, encoding="utf-8"
    )
    commit(installed, "reformat")

    planned = upgrade.plan(installed)

    assert INDEX not in planned.replace and not planned.modified


# --- what it refuses ---------------------------------------------------------- #
def test_a_kit_file_edited_in_the_repo_is_refused_not_overwritten(behind: Path) -> None:
    patched = "def a_local_fix_nobody_upstreamed():\n    return 2\n"
    (behind / INDEX).write_text(patched, encoding="utf-8")
    commit(behind, "a local patch to the kit")

    planned = upgrade.plan(behind)
    report = upgrade.describe("fixture", planned, applied=False)

    assert planned.blocked and planned.modified == (INDEX,)
    assert "REFUSED, edited in this repo" in report and INDEX in report
    with pytest.raises(KitError, match="refusing to upgrade"):
        upgrade.apply(planned)
    assert (behind / INDEX).read_text(encoding="utf-8") == patched
    assert not (behind / SHAPE).exists()  # nothing else was written either


def test_uncommitted_changes_in_files_the_upgrade_writes_are_refused(behind: Path) -> None:
    (behind / CONFIG).write_text(OLD_CONFIG + "\n# work in progress\n", encoding="utf-8")
    (behind / "README.md").write_text("unrelated and untouched\n", encoding="utf-8")

    planned = upgrade.plan(behind)

    assert planned.blocked and planned.uncommitted == (CONFIG,)
    assert "uncommitted changes in files the upgrade writes" in upgrade.describe(
        "fixture", planned, applied=False
    )


def test_a_repo_without_a_kit_is_sent_to_apply(tmp_path: Path) -> None:
    bare = make_repo(tmp_path)

    with pytest.raises(KitError, match="no kit is installed"):
        upgrade.plan(bare)
    with pytest.raises(KitError, match="not a directory in a git repository"):
        upgrade.plan(tmp_path / "nowhere")


# --- monorepos, the command, the history -------------------------------------- #
def test_a_kit_instance_in_a_monorepo_subdirectory_upgrades_in_place(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path, "server")
    apply_core_kit(repo / "server")
    (repo / "server" / SHAPE).unlink()
    commit(repo, "a kit under server/, from before _shape.py")

    planned = upgrade.plan(repo / "server")
    upgrade.apply(planned)

    assert planned.add == (SHAPE,) and not planned.blocked
    assert (repo / "server" / SHAPE).read_bytes() == canonical(SHAPE)
    assert not (repo / SHAPE).exists()  # written under the instance, not the checkout root


def _registry(tmp_path: Path, repo: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(f'[[repos]]\nname = "fixture"\npath = "{repo}"\n', encoding="utf-8")
    return path


def test_the_command_writes_only_without_dry_run_and_exits_1_when_refused(
    behind: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _registry(tmp_path, behind)

    assert main(["upgrade", "--config", str(config), "--all", "--dry-run"]) == 0
    dry = capsys.readouterr().out
    assert f"fixture: would upgrade kit 1.0.0 -> {kit_version()}" in dry
    assert (behind / INDEX).read_text(encoding="utf-8") == EARLIER  # a dry run writes nothing

    assert main(["upgrade", "--config", str(config), "--repo", "fixture"]) == 0
    done = capsys.readouterr().out
    assert f"fixture: upgraded kit 1.0.0 -> {kit_version()}" in done
    assert "Nothing was committed, pushed or run." in done
    assert (behind / INDEX).read_bytes() == canonical(INDEX)

    # Run again on its own uncommitted result: everything is canonical, nothing to do.
    assert main(["upgrade", "--config", str(config), "--repo", "fixture"]) == 0
    assert f"fixture: kit {kit_version()}, nothing to do" in capsys.readouterr().out
    # A kit file somebody then edits is refused, and the command says so with its exit status.
    (behind / INDEX).write_text("def patched_here():\n    return 3\n", encoding="utf-8")
    assert main(["upgrade", "--config", str(config), "--repo", "fixture"]) == 1
    assert "REFUSED, edited in this repo" in capsys.readouterr().out
    assert main(["upgrade", "--config", str(config), "--repo", "missing"]) == 1
    assert "'missing' is not in the registry" in capsys.readouterr().err


def test_the_migration_is_text_and_touches_only_the_two_tables_it_owns() -> None:
    migrated = upgrade.migrate(OLD_CONFIG)

    assert len(migrated.notes) == 2 and not migrated.undecided
    assert upgrade.migrate(migrated.text) == upgrade.Migrated(migrated.text)  # idempotent
    quoted = '[budgets]\n"functions_over_10" = 46\ncomponent_cycles = 0\n'
    assert upgrade.migrate(quoted).text == "[budgets]\ncomponent_cycles = 0\n"
    untouched = "[review]\nfunction_complexity = 12\n\n[budgets]\ncomponent_cycles = 0\n"
    assert upgrade.migrate(untouched) == upgrade.Migrated(untouched)


def test_a_removed_budget_that_is_an_invariant_is_left_for_a_person(behind: Path) -> None:
    # It blocked. Its [review] replacement blocks only where a gate is on, and here none is.
    pinned = OLD_CONFIG.replace(
        'max_module_lines = "review"',
        'max_module_lines = "invariant"\ncross_component_edges = "review"',
    ).replace("module_cycles = 0\n", "module_cycles = 0\ncross_component_edges = 40\n")
    (behind / CONFIG).write_text(pinned, encoding="utf-8")
    commit(behind, "the ceiling is an invariant here")

    planned = upgrade.plan(behind)
    upgrade.apply(planned)
    report = upgrade.describe("fixture", planned, applied=True)

    config = tomllib.loads((behind / CONFIG).read_text(encoding="utf-8"))
    # The invariant and its policy are exactly as they were; the reviewed key beside it is gone.
    assert config["budgets"]["max_module_lines"] == 950
    assert config["policies"] == {"max_module_lines": "invariant", "component_cycles": "invariant"}
    assert "cross_component_edges" not in config["budgets"]
    (undecided,) = planned.undecided
    assert undecided.startswith("max_module_lines: the kit removed this budget, and here it is an")
    assert "LEFT FOR A DECISION, not changed" in report and "may change what blocks" in report
    assert not planned.blocked  # the rest of the upgrade goes ahead
    # Nothing else to do afterwards, and the open decision is still said.
    commit(behind, "the upgrade")
    again = upgrade.plan(behind)
    assert not again.writes and again.undecided == planned.undecided
    assert "LEFT FOR A DECISION" in upgrade.describe("fixture", again, applied=False)


def test_every_state_of_the_canonical_kit_is_in_the_history() -> None:
    """A kit change that is not recorded would make the next upgrade refuse this version."""
    missing = upgrade.unrecorded()
    assert not missing, f"run `make kit-history` and commit kit_history.json: {missing}"
