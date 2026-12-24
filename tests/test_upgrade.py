"""``guardrail-hub upgrade``: an installed kit brought to the canonical one, safely."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from tests.conftest import apply_core_kit, git, make_monorepo, make_repo

from guardrail_hub import upgrade
from guardrail_hub.cli import main
from guardrail_hub.errors import KitError
from guardrail_hub.kit import kit_root, kit_version, load_manifest

GUARDRAIL = "tests/guardrail"
INDEX = f"{GUARDRAIL}/_index.py"
SHAPE = f"{GUARDRAIL}/_shape.py"
CONFIG = "docs/architecture.toml"
MARKER = f"{GUARDRAIL}/KIT_VERSION"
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
HUB = Path(__file__).resolve().parents[1]
MAINLINE = "origin/main"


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
    _released(monkeypatch, installed.parent, INDEX, EARLIER)
    return installed


def _released(monkeypatch: pytest.MonkeyPatch, into: Path, path: str, content: str) -> None:
    """The history the hub ships, plus ``content`` as a state an earlier kit version had."""
    known = json.loads(upgrade.HISTORY_FILE.read_text(encoding="utf-8"))
    for kind, of in upgrade.DIGESTS.items():
        known[kind][path] = [*known[kind][path], of(path, content)]
    history = into / "kit_history.json"
    history.write_text(json.dumps(known), encoding="utf-8")
    monkeypatch.setattr(upgrade, "HISTORY_FILE", history)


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


def test_a_history_in_the_one_table_form_is_refused_not_read_as_empty(
    behind: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merge can bring the older file back: recording into it would drop every state."""
    known = json.loads(upgrade.HISTORY_FILE.read_text(encoding="utf-8"))
    history = tmp_path / "kit_history.json"
    history.write_text(json.dumps(known["logic"]), encoding="utf-8")
    monkeypatch.setattr(upgrade, "HISTORY_FILE", history)

    with pytest.raises(KitError, match="does not hold the tables"):
        upgrade.plan(behind)
    with pytest.raises(KitError, match="does not hold the tables"):
        upgrade.record()
    assert json.loads(history.read_text(encoding="utf-8")) == known["logic"]


def _current(repo: Path) -> None:
    (repo / MARKER).write_text(kit_version() + "\n", encoding="utf-8")


def _older_wording(path: str) -> str:
    """The canonical file as an earlier kit version worded it: one docstring, one comment."""
    current = canonical(path).decode("utf-8")
    older = current.replace('"""', '"""As an earlier kit version put it. ', 1)
    return older + "\n# a remark the kit has since dropped\n"


def test_a_port_its_formatter_rewrapped_is_the_same_kit_and_is_left_alone(installed: Path) -> None:
    _current(installed)
    narrow = [sys.executable, "-m", "ruff", "format", "--isolated", "--line-length", "60"]
    subprocess.run([*narrow, str(installed / INDEX)], check=True, capture_output=True)
    assert (installed / INDEX).read_bytes() != canonical(INDEX)
    commit(installed, "reformat")

    planned = upgrade.plan(installed)

    assert not planned.writes and not planned.kept and not planned.blocked
    assert upgrade.describe("fixture", planned, applied=False) == (
        f"fixture: kit {kit_version()}, nothing to do\n"
    )


def test_a_file_worded_as_an_earlier_kit_version_worded_it_is_replaced(
    installed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kit change to a docstring or a comment alone reaches a repo that has the file."""
    older = _older_wording(INDEX)
    assert upgrade.digest(INDEX, older) == upgrade.digest(INDEX, canonical(INDEX).decode("utf-8"))
    _current(installed)
    (installed / INDEX).write_text(older, encoding="utf-8")
    commit(installed, "as the kit version before this one left it")
    _released(monkeypatch, installed.parent, INDEX, older)

    planned = upgrade.plan(installed)
    report = upgrade.describe("fixture", planned, applied=False)

    assert planned.refresh == (INDEX,) and planned.writes == (INDEX,)
    assert not planned.replace and not planned.kept and not planned.blocked
    assert report.startswith(f"fixture: would refresh kit {kit_version()} in ")
    assert "comments, docstrings or literal splits are an earlier kit's" in report
    upgrade.apply(planned)
    assert (installed / INDEX).read_bytes() == canonical(INDEX)
    commit(installed, "the refresh")
    assert not upgrade.plan(installed).writes


def test_a_file_reworded_in_the_repo_is_kept_and_named_until_asked_for(installed: Path) -> None:
    """Its logic is the kit's, its wording is no kit version's: somebody wrote that here."""
    reworded = _older_wording(INDEX)
    _current(installed)
    (installed / INDEX).write_text(reworded, encoding="utf-8")
    commit(installed, "a note added in this repo")

    planned = upgrade.plan(installed)
    report = upgrade.describe("fixture", planned, applied=False)

    assert planned.kept == (INDEX,)
    assert not planned.writes and not planned.blocked and not planned.modified
    assert report.startswith(f"fixture: kit {kit_version()}, nothing to do\n")
    assert "KEPT, reworded in this repo" in report and "--refresh-text" in report
    upgrade.apply(planned)
    assert (installed / INDEX).read_text(encoding="utf-8") == reworded

    asked = upgrade.plan(installed, refresh_text=True)

    assert asked.overwrite == (INDEX,) and not asked.kept
    assert "replace (--refresh-text: reworded in this repo)" in upgrade.describe(
        "fixture", asked, applied=False
    )
    upgrade.apply(asked)
    assert (installed / INDEX).read_bytes() == canonical(INDEX)


def test_a_file_that_is_not_python_is_still_compared_as_text(
    installed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guide, earlier = "docs/quality-guide.md", "# The guide, as an earlier kit shipped it\n"
    (installed / guide).write_text(earlier, encoding="utf-8")
    commit(installed, "an older guide")
    _released(monkeypatch, installed.parent, guide, earlier)

    assert upgrade.plan(installed).replace == (guide,)

    (installed / guide).write_text(earlier + "\nA paragraph added here.\n", encoding="utf-8")
    commit(installed, "the guide edited in this repo")

    planned = upgrade.plan(installed)

    assert planned.modified == (guide,) and not planned.kept


def test_recording_the_kit_keeps_both_digests_of_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kit change to a comment alone is a state to record, or no repo on it is refreshed."""
    known = json.loads(upgrade.HISTORY_FILE.read_text(encoding="utf-8"))
    wording = upgrade.text_digest(INDEX, canonical(INDEX).decode("utf-8"))
    known["text"][INDEX] = [found for found in known["text"][INDEX] if found != wording]
    history = tmp_path / "kit_history.json"
    history.write_text(json.dumps(known), encoding="utf-8")
    monkeypatch.setattr(upgrade, "HISTORY_FILE", history)

    assert upgrade.unrecorded() == [INDEX]
    assert upgrade.record() == [INDEX]

    recorded = json.loads(history.read_text(encoding="utf-8"))
    assert set(recorded) == {"logic", "text"} and wording in recorded["text"][INDEX]
    assert upgrade.unrecorded() == []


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


@pytest.mark.parametrize("hidden_by", ["status.showUntrackedFiles=no", "an ignore rule"])
def test_a_local_only_file_git_would_not_mention_is_refused_and_keeps_its_bytes(
    behind: Path, hidden_by: str
) -> None:
    git(behind, "rm", "-q", "--cached", CONFIG)  # kept on disk, known to nobody but this checkout
    if hidden_by == "an ignore rule":
        (behind / ".gitignore").write_text(f"{CONFIG}\n", encoding="utf-8")
        git(behind, "add", ".gitignore")
    else:
        git(behind, "config", "status.showUntrackedFiles", "no")
    git(behind, "commit", "-q", "-m", "the config is local only", "--no-verify")
    local = OLD_CONFIG.replace("950", "955")
    (behind / CONFIG).write_text(local, encoding="utf-8")
    assert CONFIG not in git(behind, "status", "--porcelain")  # git says nothing by default

    planned = upgrade.plan(behind)

    assert planned.blocked and planned.uncommitted == (CONFIG,)
    with pytest.raises(KitError, match="refusing to upgrade"):
        upgrade.apply(planned)
    assert (behind / CONFIG).read_text(encoding="utf-8") == local


@pytest.mark.parametrize("staged", [False, True])
def test_a_kit_file_deleted_without_committing_is_not_put_back(
    installed: Path, staged: bool
) -> None:
    if staged:
        git(installed, "rm", "-q", SHAPE)
    else:
        (installed / SHAPE).unlink()

    planned = upgrade.plan(installed)

    # Missing reads as new in the kit, and git says the deletion is somebody's unfinished work.
    assert planned.add == (SHAPE,) and planned.uncommitted == (SHAPE,) and planned.blocked
    with pytest.raises(KitError, match="refusing to upgrade"):
        upgrade.apply(planned)
    assert not (installed / SHAPE).exists()


def test_a_config_reached_through_a_link_is_refused_and_its_target_keeps_an_edit(
    behind: Path,
) -> None:
    shared = behind / "docs" / "project.toml"
    (behind / CONFIG).rename(shared)
    (behind / CONFIG).symlink_to("project.toml")
    commit(behind, "the config is a link to a shared file")
    edited = OLD_CONFIG.replace("950", "955")
    shared.write_text(edited, encoding="utf-8")  # uncommitted, and git names the target

    planned = upgrade.plan(behind)
    report = upgrade.describe("fixture", planned, applied=False)

    assert planned.blocked
    assert planned.obstructed == (f"{CONFIG} (a symbolic link leads somewhere else)",)
    assert "REFUSED, the upgrade writes only regular files in place" in report
    with pytest.raises(KitError, match="refusing to upgrade"):
        upgrade.apply(planned)
    assert shared.read_text(encoding="utf-8") == edited


def test_something_else_where_a_kit_file_goes_is_refused_before_anything_is_written(
    behind: Path,
) -> None:
    (behind / SHAPE).mkdir()
    (behind / SHAPE / "keep.txt").write_text("not the kit's\n", encoding="utf-8")
    commit(behind, "a directory where the new kit file goes")

    planned = upgrade.plan(behind)

    assert planned.blocked and planned.obstructed == (f"{SHAPE} (not a regular file)",)
    assert (behind / INDEX).read_text(encoding="utf-8") == EARLIER


def test_a_write_that_fails_part_way_names_what_was_already_written(
    behind: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned = upgrade.plan(behind)
    write = Path.write_bytes

    def failing(self: Path, data: bytes) -> int:
        if self.name == "_shape.py":
            raise OSError("disk full")
        return write(self, data)

    monkeypatch.setattr(Path, "write_bytes", failing)

    with pytest.raises(KitError) as stopped:
        upgrade.apply(planned)

    assert "stopped part way: disk full" in str(stopped.value)
    assert f"Written before that: {INDEX}." in str(stopped.value)
    assert "Restore the working copy with git" in str(stopped.value)


def test_a_kit_newer_than_the_hub_is_never_taken_back(
    installed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = installed / GUARDRAIL / "KIT_VERSION"
    marker.write_text("1.10.0\n", encoding="utf-8")
    commit(installed, "a later kit release")
    monkeypatch.setattr(upgrade, "kit_version", lambda: "1.9.1")  # 1.10 is after 1.9

    with pytest.raises(KitError, match=r"is 1\.10\.0, newer than this hub's 1\.9\.1"):
        upgrade.plan(installed)
    assert marker.read_text(encoding="utf-8") == "1.10.0\n"
    # A copy from before the hub recorded versions is older than every release.
    marker.unlink()
    commit(installed, "a pre-hub copy")
    assert upgrade.plan(installed).installed == "pre-hub"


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


def test_the_command_replaces_a_reworded_file_only_with_refresh_text(
    installed: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _registry(tmp_path, installed)
    reworded = _older_wording(INDEX)
    _current(installed)
    (installed / INDEX).write_text(reworded, encoding="utf-8")
    commit(installed, "a note added in this repo")

    assert main(["upgrade", "--config", str(config), "--repo", "fixture"]) == 0
    assert "KEPT, reworded in this repo" in capsys.readouterr().out
    assert (installed / INDEX).read_text(encoding="utf-8") == reworded

    assert main(["upgrade", "--config", str(config), "--repo", "fixture", "--refresh-text"]) == 0
    assert f"fixture: refreshed kit {kit_version()}" in capsys.readouterr().out
    assert (installed / INDEX).read_bytes() == canonical(INDEX)


NOT_TOML = "broken: docs/architecture.toml is not valid TOML"
NOT_A_VERSION = "tests/guardrail/KIT_VERSION under"


@pytest.mark.parametrize(
    ("path", "content", "said", "status"),
    [
        (CONFIG, b"[budgets\n", NOT_TOML, 1),
        (CONFIG, b'[budgets]\nnote = "caf\xe9"\n', NOT_TOML, 1),
        # Valid TOML with a list where an adapter's table goes: that adapter is simply off.
        (CONFIG, b"containers = []\ntool_catalog = 3\nproject = 'x'\n", "broken: upgraded", 0),
        # A marker that is not text, or not a version, cannot show this is an upgrade.
        (MARKER, "1.7.3\n".encode("utf-16"), f"{NOT_A_VERSION}", 1),
        (MARKER, b"latest\n", "does not hold a kit version (latest)", 1),
        # Nor can one that is there and blank, or claims to be the copy with no marker.
        (MARKER, b"", "does not hold a kit version (unreadable)", 1),
        (MARKER, b" \n", "does not hold a kit version (unreadable)", 1),
        (MARKER, b"pre-hub\n", "does not hold a kit version (pre-hub)", 1),
    ],
)
def test_one_malformed_repo_does_not_stop_the_rest_of_the_fleet(
    behind: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    path: str,
    content: bytes,
    said: str,
    status: int,
) -> None:
    broken = make_repo(tmp_path / "other")
    apply_core_kit(broken)
    (broken / path).write_bytes(content)
    commit(broken, "a file written wrongly")
    registry = tmp_path / "config.toml"
    registry.write_text(
        f'[[repos]]\nname = "broken"\npath = "{broken}"\n\n'
        + f'[[repos]]\nname = "fixture"\npath = "{behind}"\n',
        encoding="utf-8",
    )

    assert main(["upgrade", "--config", str(registry), "--all"]) == status

    out = capsys.readouterr().out
    assert said in out
    assert f"fixture: upgraded kit 1.0.0 -> {kit_version()}" in out
    assert (behind / INDEX).read_bytes() == canonical(INDEX)
    assert (broken / path).read_bytes() == content


def test_a_kit_file_that_is_not_text_was_edited_here(behind: Path) -> None:
    (behind / INDEX).write_bytes(b"caf\xe9 = 1\n")
    commit(behind, "a kit file in another encoding")

    assert upgrade.plan(behind).modified == (INDEX,)


def test_the_migration_is_text_and_touches_only_the_two_tables_it_owns() -> None:
    migrated = upgrade.migrate(OLD_CONFIG.encode())

    assert len(migrated.notes) == 2 and not migrated.undecided
    again = upgrade.migrate(migrated.text.encode())  # idempotent
    assert (again.text, again.notes) == (migrated.text, ())
    quoted = '[budgets]\n"functions_over_10" = 46\ncomponent_cycles = 0\n'
    assert upgrade.migrate(quoted.encode()).text == "[budgets]\ncomponent_cycles = 0\n"
    untouched = "[review]\nfunction_complexity = 12\n\n[budgets]\ncomponent_cycles = 0\n"
    assert (
        upgrade.migrate(untouched.encode()).text,
        upgrade.migrate(untouched.encode()).notes,
    ) == (untouched, ())


def test_a_deleted_key_takes_the_rest_of_its_comment_and_nothing_else() -> None:
    config = (
        "[budgets]\n"
        + "module_cycles          = 0    # none today\n"
        + "max_module_lines       = 950  # ceiling with headroom: engine (885)\n"
        + "                              # had passed the old stop-loss on main.\n"
        + "\t\t\t\t# A module newly over 800 is judged per PR\n"
        + "# about the next key, at the margin: it stays\n"
        + "tests_private_imports  = 0\n"
        + "max_function_complexity = 30\n"
        + "    # an indented note under a key with no comment of its own: whose is it? it stays\n"
        + "  cross_module_private_refs = 0\n"
        + "\n[policies]\n"
        + '  max_module_lines = "review"  # an indented key\n'
        + "  # as far in as the key: not a continuation\n"
    )

    migrated = upgrade.migrate(config.encode())

    assert migrated.text == (
        "[budgets]\n"
        + "module_cycles          = 0    # none today\n"
        + "# about the next key, at the margin: it stays\n"
        + "tests_private_imports  = 0\n"
        + "    # an indented note under a key with no comment of its own: whose is it? it stays\n"
        + "  cross_module_private_refs = 0\n"
        + "\n[policies]\n"
        + "  # as far in as the key: not a continuation\n"
    )


def test_a_comment_carried_on_with_tabs_goes_with_a_key_indented_with_spaces() -> None:
    config = (
        "[budgets]\n"
        + "    max_module_lines = 950      # ceiling with headroom:\n"
        + "\t\t\t\t# four tabs, under that comment in an editor\n"
        + "    module_cycles = 0\n"
        + "\tmax_function_complexity = 30  # a key one tab in\n"
        + "        # eight spaces: as far in as that key, so it stays\n"
    )

    migrated = upgrade.migrate(config.encode())

    assert migrated.text == (
        "[budgets]\n"
        + "    module_cycles = 0\n"
        + "        # eight spaces: as far in as that key, so it stays\n"
    )


def test_a_key_left_for_a_decision_keeps_its_whole_comment() -> None:
    config = (
        "[budgets]\n"
        + "max_module_lines = 950  # an invariant here:\n"
        + "                        # nobody may pass it\n"
        + "\n[policies]\n"
        + 'max_module_lines = "invariant"\n'
    )

    migrated = upgrade.migrate(config.encode())

    assert migrated.text == config and len(migrated.undecided) == 1


def test_a_header_the_scanner_could_misread_does_not_cost_another_table_its_key() -> None:
    spaced = (
        '[policies]\nmax_module_lines = "review"\n\n'
        + '[notes . old]\nmax_module_lines = "kept: this table is not the kit\'s"\n\n'
        + '[ "budgets" ]\nmax_module_lines = 950\ncomponent_cycles = 0\n'
    )

    migrated = tomllib.loads(upgrade.migrate(spaced.encode()).text)

    assert migrated == {
        "policies": {},
        "notes": {"old": {"max_module_lines": "kept: this table is not the kit's"}},
        "budgets": {"component_cycles": 0},
    }


@pytest.mark.parametrize(
    ("config", "refusal"),
    [
        # Two assignments of one key are not TOML: which one is the invariant cannot be known.
        (
            "[budgets]\nmax_module_lines = 950\nmax_module_lines = 955\n\n"
            + '[policies]\nmax_module_lines = "invariant"\n',
            "is not valid TOML",
        ),
        # Valid TOML the line scanner does not read: nothing may be written from a guess.
        ("budgets = { max_module_lines = 950, component_cycles = 0 }\n", "cannot edit safely"),
        ("budgets.max_module_lines = 950\nbudgets.component_cycles = 0\n", "cannot edit safely"),
        (
            "[budgets]\ncomponent_cycles = 0\n\n[policies]\nlayers = [\n  [1, 2],\n]\n"
            + 'max_module_lines = "review"\n',
            "cannot edit safely",
        ),
    ],
)
def test_a_config_the_migration_cannot_edit_exactly_is_refused_whole(
    behind: Path, config: str, refusal: str
) -> None:
    (behind / CONFIG).write_text(config, encoding="utf-8")
    commit(behind, "a config written another way")

    with pytest.raises(KitError, match=refusal):
        upgrade.plan(behind)
    assert (behind / CONFIG).read_text(encoding="utf-8") == config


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


def _hub_git(*args: str) -> str | None:
    """Git in the hub's own checkout (None: no such ref or object, or no git history here)."""
    done = subprocess.run(
        ["git", "-C", str(HUB), *args], capture_output=True, text=True, check=False
    )
    return done.stdout if done.returncode == 0 else None


def test_every_kit_file_of_every_mainline_release_is_in_the_history() -> None:
    """A repo left untouched on any released kit must upgrade, not be refused as edited.

    ``make kit-history`` records only today's kit, so a state can be skipped when
    two kit versions land before the history catches up. This reads the mainline.
    It looks at the files the manifest installs, which are the ones the recorder
    records and the upgrade compares: a template such as the config skeleton is
    never an installed file, so it has no history to keep.
    """
    if _hub_git("rev-parse", "--verify", "-q", MAINLINE) is None:
        pytest.skip(f"{MAINLINE} is not in this checkout")
    if (_hub_git("rev-parse", "--is-shallow-repository") or "").strip() != "false":
        pytest.skip("a shallow checkout does not hold the mainline's history")
    known = json.loads(upgrade.HISTORY_FILE.read_text(encoding="utf-8"))
    installed_files = {kit_file.path for kit_file in load_manifest()}
    releases = (
        _hub_git("log", "--first-parent", "--format=%H", MAINLINE, "--", "kit") or ""
    ).split()
    seen: set[str] = set()
    missing = []
    for sha in releases:
        for row in (_hub_git("ls-tree", "-r", sha, "kit/") or "").splitlines():
            meta, path = row.split("\t", 1)
            relative = path.removeprefix("kit/")
            if row in seen or relative not in installed_files:
                continue
            seen.add(row)
            content = _hub_git("cat-file", "blob", meta.split()[2]) or ""
            for kind, of in upgrade.DIGESTS.items():
                try:
                    found = of(relative, content)
                except SyntaxError:
                    continue  # a file that never parsed cannot be an installed kit file
                if found not in known[kind].get(relative, ()):
                    missing.append(f"{sha[:7]} {kind} {relative} {found}")

    assert releases, "the mainline has no kit history"
    assert not missing, (
        "kit_history.json lacks states the mainline released (add each digest to its "
        + f"table, under its path; a merge may have dropped them): {missing}"
    )


@pytest.mark.parametrize(
    "config",
    [
        'budgets.max_module_lines = 950\npolicies.max_module_lines = "invariant"\n',
        'budgets = { max_module_lines = 950 }\npolicies = { max_module_lines = "invariant" }\n',
    ],
)
def test_an_invariant_written_inline_or_dotted_is_still_left_for_a_person(
    installed: Path, config: str
) -> None:
    (installed / CONFIG).write_text(config, encoding="utf-8")
    commit(installed, "the tables written another way")

    planned = upgrade.plan(installed)

    (undecided,) = planned.undecided
    assert undecided.startswith("max_module_lines: the kit removed this budget")
    assert planned.config_text is None and not planned.blocked  # the file is not touched
    assert "LEFT FOR A DECISION" in upgrade.describe("fixture", planned, applied=False)


def test_every_state_of_the_canonical_kit_is_in_the_history() -> None:
    """A kit change that is not recorded would make the next upgrade refuse this version."""
    missing = upgrade.unrecorded()
    assert not missing, f"run `make kit-history` and commit kit_history.json: {missing}"
