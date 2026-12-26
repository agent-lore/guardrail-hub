"""``guardrail-hub drift`` as a command: what it prints and how it exits.

The drift engine itself is covered by ``test_drift.py``; these pin the
command's two renderings and its exit status over fixture repos.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from tests.conftest import apply_core_kit, make_repo

from guardrail_hub.cli import main
from guardrail_hub.kit import kit_version

GUARDRAIL = "tests/guardrail"
DIFFERS = "logic differs from canonical (formatting/docstrings already ignored)"
EXTRA = "repo-local addition on top of the kit (fine)"


@pytest.fixture()
def config(tmp_path: Path) -> Path:
    """A registry of three repos: one clean, one drifted, one with only a local addition."""
    clean = make_repo(tmp_path / "clean")
    drifted = make_repo(tmp_path / "drifted")
    extended = make_repo(tmp_path / "extended")
    for repo in (clean, drifted, extended):
        apply_core_kit(repo)
    (drifted / GUARDRAIL / "_index.py").write_text("def changed():\n    return 1\n")
    (drifted / GUARDRAIL / "_common.py").unlink()
    for repo in (drifted, extended):
        (repo / GUARDRAIL / "test_local.py").write_text("def test_x():\n    assert True\n")
    path = tmp_path / "config.toml"
    path.write_text(
        "".join(
            f'[[repos]]\nname = "{name}"\npath = "{repo}"\n'
            for name, repo in (("clean", clean), ("drifted", drifted), ("extended", extended))
        ),
        encoding="utf-8",
    )
    return path


def _drift(config: Path, *args: str) -> int:
    return main(["drift", "--config", str(config), *args])


def test_text_lists_each_repo_and_only_the_files_that_are_not_the_same(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _drift(config)

    assert status == 1
    assert capsys.readouterr().out == (
        f"clean: kit 1.0.0 (canonical {kit_version()}) — clean\n"
        + f"drifted: kit 1.0.0 (canonical {kit_version()}) — 3 finding(s)\n"
        + f"  missing  {GUARDRAIL}/_common.py [core]\n"
        + f"  differs  {GUARDRAIL}/_index.py [core] — {DIFFERS}\n"
        + f"  extra    {GUARDRAIL}/test_local.py [repo-local] — {EXTRA}\n"
        + f"extended: kit 1.0.0 (canonical {kit_version()}) — 1 finding(s)\n"
        + f"  extra    {GUARDRAIL}/test_local.py [repo-local] — {EXTRA}\n"
    )


def test_a_clean_repo_exits_zero(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _drift(config, "--repo", "clean") == 0
    assert capsys.readouterr().out == f"clean: kit 1.0.0 (canonical {kit_version()}) — clean\n"


def test_a_file_with_the_kit_s_logic_and_other_wording_is_counted_and_is_not_drift(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    index = config.parent / "clean" / "repo" / GUARDRAIL / "_index.py"
    index.write_text(index.read_text() + "\n# a remark added in this repo\n")

    assert _drift(config, "--repo", "clean") == 0
    assert capsys.readouterr().out == (
        f"clean: kit 1.0.0 (canonical {kit_version()}) — clean\n"
        + "  1 file(s) the same in logic are written differently (comments, docstrings or "
        + f"literal splits). Not drift: `guardrail-hub upgrade --config {config} --repo clean "
        + "--dry-run` says which it would replace\n"
    )
    assert _drift(config, "--repo", "clean", "--format", "json") == 0
    files = {f["path"]: f for f in json.loads(capsys.readouterr().out)[0]["files"]}
    assert files[f"{GUARDRAIL}/_index.py"]["text_differs"] is True
    assert files[f"{GUARDRAIL}/_common.py"]["text_differs"] is False


def test_the_suggested_dry_run_reads_the_registry_the_report_was_made_from(
    config: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    index = config.parent / "clean" / "repo" / GUARDRAIL / "_index.py"
    index.write_text(index.read_text() + "\n# a remark added in this repo\n")
    spaced = config.with_name("my registry.toml")
    spaced.write_text(config.read_text())

    assert main(["drift", "--config", str(spaced), "--repo", "clean"]) == 0
    named = capsys.readouterr().out
    monkeypatch.setenv("GUARDRAIL_HUB_CONFIG", str(config))
    assert main(["drift", "--repo", "clean"]) == 0
    found = capsys.readouterr().out

    # Quoted for a shell, and left out where the registry was found, not named.
    assert f"`guardrail-hub upgrade --config '{spaced}' --repo clean --dry-run`" in named
    assert "`guardrail-hub upgrade --repo clean --dry-run`" in found


def test_a_repo_local_addition_is_listed_but_is_not_drift(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _drift(config, "--repo", "extended") == 0
    assert "1 finding(s)" in capsys.readouterr().out


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_drift_exits_one_in_either_format(
    config: Path, capsys: pytest.CaptureFixture[str], fmt: str
) -> None:
    assert _drift(config, "--repo", "drifted", "--format", fmt) == 1
    assert capsys.readouterr().out


def test_a_kit_file_that_does_not_parse_is_drift(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clean = config.parent / "clean" / "repo"
    (clean / GUARDRAIL / "_index.py").write_text("def broken(:\n")

    assert _drift(config, "--repo", "clean") == 1
    assert f"  error    {GUARDRAIL}/_index.py [core]" in capsys.readouterr().out


def test_json_carries_every_file_of_every_selected_repo(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _drift(config, "--format", "json")

    out = capsys.readouterr().out
    reports = json.loads(out)
    assert status == 1
    assert out.startswith("[\n  {\n") and out.endswith("]\n")  # indented, newline-terminated
    assert [r["repo"] for r in reports] == ["clean", "drifted", "extended"]
    assert set(reports[0]) == {"repo", "kit_version", "installed_version", "unread", "files"}
    assert reports[0]["unread"] == ""
    assert (reports[1]["kit_version"], reports[1]["installed_version"]) == (kit_version(), "1.0.0")
    files = {f["path"]: f for f in reports[1]["files"]}
    assert files[f"{GUARDRAIL}/_index.py"] == {
        "path": f"{GUARDRAIL}/_index.py",
        "role": "core",
        "status": "differs",
        "detail": DIFFERS,
        "text_differs": False,
    }
    assert files[f"{GUARDRAIL}/_common.py"]["status"] == "missing"
    assert files[f"{GUARDRAIL}/conftest.py"]["status"] == "same"  # unlike text, "same" is listed
    assert {f["status"] for f in reports[0]["files"]} == {"same"}


def test_a_checkout_that_is_gone_is_not_compared_and_is_not_clean(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.rmtree(config.parent / "clean")

    assert _drift(config, "--repo", "clean") == 1
    gone = config.parent / "clean" / "repo"
    assert capsys.readouterr().out == f"clean: not compared — checkout not found at {gone}\n"

    assert _drift(config, "--repo", "clean", "--format", "json") == 1
    (report,) = json.loads(capsys.readouterr().out)
    assert report["unread"] == f"checkout not found at {gone}"
    assert report["installed_version"] is None  # not the marker of a kit that was read
    assert report["files"] == []


def test_an_unregistered_repo_is_an_error_not_an_empty_report(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _drift(config, "--repo", "ghost") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "guardrail-hub: repo 'ghost' is not in the registry\n"
