"""Unit tests for config discovery, parsing, and env overrides."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from guardrail_hub import triage
from guardrail_hub.config import (
    DEFAULT_PORT,
    HubConfig,
    ServerConfig,
    find_config_path,
    load_config,
)
from guardrail_hub.errors import ConfigError

MINIMAL = """
[[repos]]
name = "alpha"
path = "/tmp/alpha"
"""


def _write(path: Path, content: str = MINIMAL) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def test_load_minimal_config(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path / "config.toml"))

    assert [r.name for r in config.repos] == ["alpha"]
    assert config.repos[0].family == "default"
    assert config.repos[0].default_branch == "main"
    assert config.server.port == DEFAULT_PORT


def test_repo_path_expands_user(tmp_path: Path) -> None:
    config = load_config(
        _write(tmp_path / "config.toml", '[[repos]]\nname = "a"\npath = "~/somewhere"\n')
    )

    assert config.repos[0].path == Path.home() / "somewhere"


def test_full_config_round_trip(tmp_path: Path) -> None:
    content = """
log_level = "debug"

[server]
host = "0.0.0.0"
port = 9000

[[repos]]
name = "alpha"
path = "/tmp/alpha"
family = "lithos"
default_branch = "trunk"
"""
    config = load_config(_write(tmp_path / "config.toml", content))

    assert config.log_level == "debug"
    assert config.server.host == "0.0.0.0"
    assert config.server.port == 9000
    entry = config.repos[0]
    assert (entry.family, entry.default_branch) == ("lithos", "trunk")
    assert config.repo("alpha") == entry
    assert config.repo("nope") is None


@pytest.mark.parametrize(
    "content, fragment",
    [
        ("", r"no \[\[repos\]\]"),
        ('[[repos]]\nname = "a"\n', "'path'"),
        ('[[repos]]\nname = ""\npath = "/x"\n', "'name'"),
        ('[[repos]]\nname = "a"\npath = "/x"\n[[repos]]\nname = "a"\npath = "/y"\n', "duplicate"),
        ('[[repos]]\nname = "a"\npath = "/x"\n[server]\nport = "eight"\n', "integer"),
        ("not toml [", "Invalid TOML"),
    ],
)
def test_invalid_configs_raise(tmp_path: Path, content: str, fragment: str) -> None:
    with pytest.raises(ConfigError, match=fragment):
        load_config(_write(tmp_path / "config.toml", content))


def test_env_overrides_beat_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUARDRAIL_HUB_HOST", "10.0.0.1")
    monkeypatch.setenv("GUARDRAIL_HUB_PORT", "1234")
    monkeypatch.setenv("GUARDRAIL_HUB_LOG_LEVEL", "warning")

    config = load_config(_write(tmp_path / "config.toml"))

    assert config.server.host == "10.0.0.1"
    assert config.server.port == 1234
    assert config.log_level == "warning"


def test_bad_port_env_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUARDRAIL_HUB_PORT", "eight")

    with pytest.raises(ConfigError, match="GUARDRAIL_HUB_PORT"):
        load_config(_write(tmp_path / "config.toml"))


def test_find_config_env_var_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = _write(tmp_path / "explicit.toml")
    monkeypatch.setenv("GUARDRAIL_HUB_CONFIG", str(explicit))

    assert find_config_path() == explicit


def test_find_config_env_var_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUARDRAIL_HUB_CONFIG", str(tmp_path / "nope.toml"))

    with pytest.raises(ConfigError, match="does not exist"):
        find_config_path()


def test_find_config_cwd_beats_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GUARDRAIL_HUB_CONFIG", raising=False)
    xdg = tmp_path / "xdg"
    (xdg / "guardrail-hub").mkdir(parents=True)
    xdg_config = _write(xdg / "guardrail-hub" / "config.toml")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    assert find_config_path() == xdg_config  # no CWD file -> XDG

    cwd_config = _write(cwd / "config.toml")
    assert find_config_path() == cwd_config  # CWD file wins


def test_find_config_nothing_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GUARDRAIL_HUB_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-xdg"))
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ConfigError, match="No config found"):
        find_config_path()


def test_repo_subdir_parses_and_roots(tmp_path: Path) -> None:
    content = """
[[repos]]
name = "mono-server"
path = "/tmp/mono"
subdir = "server"
"""
    config = load_config(_write(tmp_path / "config.toml", content))

    entry = config.repos[0]
    assert entry.subdir == "server"
    assert entry.root == Path("/tmp/mono/server")


def test_repo_subdir_defaults_to_checkout_root(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path / "config.toml"))

    entry = config.repos[0]
    assert entry.subdir == ""
    assert entry.root == entry.path


def test_repo_subdir_rejects_escapes(tmp_path: Path) -> None:
    content = '[[repos]]\nname = "a"\npath = "/tmp/a"\nsubdir = "../outside"\n'

    with pytest.raises(ConfigError, match="relative path inside the checkout"):
        load_config(_write(tmp_path / "config.toml", content))


def test_checkouts_absent_is_disabled_with_xdg_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    config = load_config(_write(tmp_path / "config.toml"))

    assert config.checkouts.enabled is False
    assert config.checkouts.dir == tmp_path / "data" / "guardrail-hub" / "checkouts"


def test_checkouts_default_dir_without_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    config = load_config(_write(tmp_path / "config.toml"))

    assert config.checkouts.dir == Path.home() / ".local" / "share" / "guardrail-hub" / "checkouts"


def test_checkouts_table_enables_by_default(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path / "config.toml", MINIMAL + "\n[checkouts]\n"))

    assert config.checkouts.enabled is True


def test_checkouts_dir_expands_user(tmp_path: Path) -> None:
    content = MINIMAL + '\n[checkouts]\nenabled = false\ndir = "~/clones"\n'

    config = load_config(_write(tmp_path / "config.toml", content))

    assert config.checkouts.enabled is False
    assert config.checkouts.dir == Path.home() / "clones"


@pytest.mark.parametrize(
    "content, fragment",
    [
        ('checkouts = "yes"\n' + MINIMAL, r"\[checkouts\] must be a table"),
        (MINIMAL + '\n[checkouts]\nenabled = "yes"\n', "boolean"),
        (MINIMAL + "\n[checkouts]\ndir = 7\n", "'dir'"),
    ],
)
def test_invalid_checkouts_raise(tmp_path: Path, content: str, fragment: str) -> None:
    with pytest.raises(ConfigError, match=fragment):
        load_config(_write(tmp_path / "config.toml", content))


def test_checkouts_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUARDRAIL_HUB_CHECKOUTS", "true")
    monkeypatch.setenv("GUARDRAIL_HUB_CHECKOUTS_DIR", "~/elsewhere")

    config = load_config(_write(tmp_path / "config.toml"))

    assert config.checkouts.enabled is True
    assert config.checkouts.dir == Path.home() / "elsewhere"


def test_checkouts_env_disables_file_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GUARDRAIL_HUB_CHECKOUTS", "0")

    config = load_config(_write(tmp_path / "config.toml", MINIMAL + "\n[checkouts]\n"))

    assert config.checkouts.enabled is False


def test_bad_checkouts_env_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUARDRAIL_HUB_CHECKOUTS", "maybe")

    with pytest.raises(ConfigError, match="GUARDRAIL_HUB_CHECKOUTS"):
        load_config(_write(tmp_path / "config.toml"))


def test_measure_is_on_for_a_config_file_and_off_for_a_config_built_in_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    loaded = load_config(_write(tmp_path / "config.toml"))

    assert loaded.measure.enabled is True
    assert loaded.measure.dir == tmp_path / "data" / "guardrail-hub" / "metrics"
    assert loaded.measure.max_commits == 300
    assert HubConfig(repos=(), server=ServerConfig()).measure.enabled is False


def test_measure_table_and_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    content = MINIMAL + '\n[measure]\nenabled = false\ndir = "~/snapshots"\nmax_commits = 40\n'

    config = load_config(_write(tmp_path / "config.toml", content))

    assert config.measure.enabled is False
    assert config.measure.dir == Path.home() / "snapshots"
    assert config.measure.max_commits == 40

    monkeypatch.setenv("GUARDRAIL_HUB_MEASURE", "1")
    monkeypatch.setenv("GUARDRAIL_HUB_MEASURE_DIR", str(tmp_path / "elsewhere"))
    overridden = load_config(tmp_path / "config.toml")

    assert overridden.measure.enabled is True
    assert overridden.measure.dir == tmp_path / "elsewhere"
    assert overridden.measure.max_commits == 40


@pytest.mark.parametrize(
    "content, fragment",
    [
        ('measure = "yes"\n' + MINIMAL, r"\[measure\] must be a table"),
        (MINIMAL + '\n[measure]\nenabled = "yes"\n', "boolean"),
        (MINIMAL + "\n[measure]\ndir = 7\n", "'dir'"),
        (MINIMAL + "\n[measure]\nmax_commits = 0\n", "at least 1"),
    ],
)
def test_invalid_measure_raise(tmp_path: Path, content: str, fragment: str) -> None:
    with pytest.raises(ConfigError, match=fragment):
        load_config(_write(tmp_path / "config.toml", content))


def test_lithos_is_off_without_its_table_and_on_with_it(tmp_path: Path) -> None:
    off = load_config(_write(tmp_path / "off.toml"))
    on = load_config(
        _write(
            tmp_path / "on.toml",
            MINIMAL + '\n[lithos]\nurl = "http://lithos.local:8765/mcp"\nagent = "hub-test"\n',
        )
    )

    assert not off.lithos.enabled
    assert on.lithos.enabled
    assert (on.lithos.url, on.lithos.agent, on.lithos.timeout_s) == (
        "http://lithos.local:8765/mcp",
        "hub-test",
        10,
    )


def test_the_grace_period_for_a_refactor_is_fourteen_days_unless_the_config_says(
    tmp_path: Path,
) -> None:
    default = load_config(_write(tmp_path / "a.toml", MINIMAL + "\n[lithos]\n"))
    longer = load_config(
        _write(tmp_path / "b.toml", MINIMAL + "\n[lithos]\nrefactor_grace_days = 30\n")
    )

    assert default.lithos.refactor_grace_days == triage.REFACTOR_GRACE.days == 14
    assert longer.lithos.refactor_grace_days == 30


@pytest.mark.parametrize(
    "agent", ["Guardrail-Hub", "guardrail_hub", "-hub", "hub-", "guardrail hub", "", "a" * 65]
)
def test_lithos_agent_must_be_a_lithos_agent_id(tmp_path: Path, agent: str) -> None:
    path = _write(tmp_path / "c.toml", MINIMAL + f'\n[lithos]\nagent = "{agent}"\n')

    with pytest.raises(ConfigError, match=r"must be a (Lithos agent id|non-empty string)"):
        load_config(path)


def test_a_64_character_agent_id_is_accepted(tmp_path: Path) -> None:
    agent = "a" * 62 + "-b"
    path = _write(tmp_path / "c.toml", MINIMAL + f'\n[lithos]\nagent = "{agent}"\n')

    assert load_config(path).lithos.agent == agent


def test_repo_lithos_project_is_an_optional_slug(tmp_path: Path) -> None:
    config = load_config(
        _write(
            tmp_path / "config.toml",
            '[[repos]]\nname = "a"\npath = "/x"\nlithos_project = "robot-companion"\n'
            + '[[repos]]\nname = "b"\npath = "/y"\n',
        )
    )

    assert [e.lithos_project for e in config.repos] == ["robot-companion", ""]


@pytest.mark.parametrize(
    ("content", "fragment"),
    [
        ('[[repos]]\nname = "a"\npath = "/x"\nlithos_project = "Robot Companion"\n', "slug"),
        ("lithos = 3\n" + MINIMAL, "[lithos] must be a table"),
        (MINIMAL + '\n[lithos]\nurl = "ftp://x"\n', "http(s) URL"),
        (MINIMAL + "\n[lithos]\ntimeout_s = 0\n", "at least 1"),
        (MINIMAL + "\n[lithos]\nrefactor_grace_days = 0\n", "'refactor_grace_days' must be"),
        (MINIMAL + "\n[lithos]\nrefactor_grace_days = 1000000\n", "from 1 to 3650"),
        (MINIMAL + '\n[lithos]\nrefactor_grace_days = "14"\n', "refactor_grace_days"),
    ],
)
def test_invalid_lithos_config_raises(tmp_path: Path, content: str, fragment: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(fragment)):
        load_config(_write(tmp_path / "config.toml", content))
