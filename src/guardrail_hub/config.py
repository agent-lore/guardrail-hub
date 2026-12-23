"""Configuration and registry loading.

The hub is configured by a TOML file that lives OUTSIDE this repo (the registry
of monitored checkouts is machine-local). Discovery follows the lithos-loom
XDG idiom, and parsing/env-overrides follow the lithos-lens idiom: env beats
file beats built-in default.

Discovery order:

1. ``GUARDRAIL_HUB_CONFIG`` env var (explicit path)
2. ``./config.toml`` in CWD (project-local dev override, gitignored)
3. ``$XDG_CONFIG_HOME/guardrail-hub/config.toml`` (fallback ``~/.config/guardrail-hub/``)

The repo ships ``config.example.toml`` as the template.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from guardrail_hub.errors import ConfigError
from guardrail_hub.models import RepoEntry

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_LOG_LEVEL",
    "DEFAULT_PORT",
    "CheckoutsConfig",
    "HubConfig",
    "MeasureConfig",
    "ServerConfig",
    "find_config_path",
    "load_config",
]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8600
DEFAULT_LOG_LEVEL = "info"

_CONFIG_FILENAME = "config.toml"


# ── Dataclasses ────────────────────────────────────────────────────────


def _data_dir() -> Path:
    """The hub's XDG data home (``~/.local/share`` fallback)."""
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "guardrail-hub"


def _default_checkouts_dir() -> Path:
    """Where the hub keeps its managed clones."""
    return _data_dir() / "checkouts"


def _default_measure_dir() -> Path:
    """Where the hub caches the snapshots it measures."""
    return _data_dir() / "metrics"


@dataclass(frozen=True)
class ServerConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT


@dataclass(frozen=True)
class CheckoutsConfig:
    """Hub-managed clones: read committed default-branch state, not worktrees.

    Disabled (no ``[checkouts]`` table) keeps today's behaviour: the dashboard
    reads the registered working copies directly.
    """

    enabled: bool = False
    dir: Path = field(default_factory=_default_checkouts_dir)


@dataclass(frozen=True)
class MeasureConfig:
    """Hub-side measurement: the canonical analyzer over each mainline commit.

    Enabled, the hub measures commits itself and caches the snapshots under
    ``dir``, so repos need not commit a metrics snapshot. Disabled, it reads
    only the snapshots repos have committed (kit < 1.7). A config file enables
    it unless ``[measure] enabled = false``; a ``HubConfig`` built in code
    leaves it off.
    """

    enabled: bool = False
    dir: Path = field(default_factory=_default_measure_dir)
    max_commits: int = 300


DEFAULT_LITHOS_URL = "http://localhost:8765/mcp"
DEFAULT_LITHOS_AGENT = "guardrail-hub"
# Lithos's agent-id rule: it refuses a new id that breaks it (``invalid_agent_id``).
_AGENT_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_AGENT_ID_MAX = 64
# Ten years: longer than any refactor waits, and far inside what a date can hold.
MAX_REFACTOR_GRACE_DAYS = 3650


@dataclass(frozen=True)
class LithosConfig:
    """Where the hub creates tasks for findings (its one write to an outside service).

    Disabled (no ``[lithos]`` table) hides the task actions; a present table
    enables them by default. ``url`` is the Lithos MCP endpoint (streamable HTTP).
    ``refactor_grace_days`` is how long after its task is completed a decision
    to refactor has to show in the measurements before the hub says it never
    landed.
    """

    enabled: bool = False
    url: str = DEFAULT_LITHOS_URL
    agent: str = DEFAULT_LITHOS_AGENT
    timeout_s: int = 10
    refactor_grace_days: int = 14


@dataclass(frozen=True)
class HubConfig:
    repos: tuple[RepoEntry, ...]
    server: ServerConfig
    log_level: str = DEFAULT_LOG_LEVEL
    checkouts: CheckoutsConfig = field(default_factory=CheckoutsConfig)
    measure: MeasureConfig = field(default_factory=MeasureConfig)
    lithos: LithosConfig = field(default_factory=LithosConfig)

    def repo(self, name: str) -> RepoEntry | None:
        for entry in self.repos:
            if entry.name == name:
                return entry
        return None


# ── Discovery ──────────────────────────────────────────────────────────


def _config_dir() -> Path:
    """Return the user's guardrail-hub config directory.

    Honours ``XDG_CONFIG_HOME`` per the XDG base-directory spec; falls back
    to ``~/.config/guardrail-hub``.
    """
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "guardrail-hub"


def _default_config_candidates() -> list[Path]:
    """Filesystem candidates checked when ``GUARDRAIL_HUB_CONFIG`` is unset."""
    return [
        Path.cwd() / _CONFIG_FILENAME,
        _config_dir() / _CONFIG_FILENAME,
    ]


def find_config_path() -> Path:
    """Locate the active config file via env var or the default candidates."""
    explicit = os.environ.get("GUARDRAIL_HUB_CONFIG")
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ConfigError(f"GUARDRAIL_HUB_CONFIG points at {path}, which does not exist")
        return path
    for candidate in _default_config_candidates():
        if candidate.is_file():
            return candidate
    raise ConfigError(
        "No config found. Create "
        f"{_config_dir() / _CONFIG_FILENAME} (see config.example.toml in the "
        "guardrail-hub repo) or set GUARDRAIL_HUB_CONFIG."
    )


# ── Parsing ────────────────────────────────────────────────────────────


def _require_str(table: dict[str, Any], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: {key!r} must be a non-empty string")
    return value.strip()


def _optional_str(table: dict[str, Any], key: str, default: str, where: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: {key!r} must be a non-empty string")
    return value.strip()


def _optional_int(table: dict[str, Any], key: str, default: int, where: str) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: {key!r} must be an integer")
    return value


def _optional_bool(table: dict[str, Any], key: str, default: bool, where: str) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: {key!r} must be a boolean")
    return value


def _optional_subdir(table: dict[str, Any], where: str) -> str:
    """A relative path inside the checkout (monorepos); empty = the checkout root."""
    value = table.get("subdir", "")
    if not isinstance(value, str):
        raise ConfigError(f"{where}: 'subdir' must be a string")
    subdir = value.strip().strip("/")
    if subdir and (subdir.startswith("..") or Path(subdir).is_absolute()):
        raise ConfigError(f"{where}: 'subdir' must be a relative path inside the checkout")
    return subdir


_PROJECT_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")


def _optional_project(table: dict[str, Any], where: str) -> str:
    """A Lithos project slug (``robot-companion``); empty = no task actions."""
    value = table.get("lithos_project", "")
    if not isinstance(value, str) or (value and not _PROJECT_SLUG.fullmatch(value)):
        raise ConfigError(f"{where}: 'lithos_project' must be a kebab-case project slug")
    return value


def _parse_repos(raw: Any) -> tuple[RepoEntry, ...]:
    if raw is None:
        raise ConfigError("config has no [[repos]] entries — nothing to monitor")
    if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
        raise ConfigError("[[repos]] must be an array of tables")
    entries: list[RepoEntry] = []
    seen: set[str] = set()
    for i, table in enumerate(raw):
        where = f"[[repos]] entry {i + 1}"
        name = _require_str(table, "name", where)
        if name in seen:
            raise ConfigError(f"{where}: duplicate repo name {name!r}")
        seen.add(name)
        path = Path(_require_str(table, "path", where)).expanduser()
        entries.append(
            RepoEntry(
                name=name,
                path=path,
                family=_optional_str(table, "family", "default", where),
                default_branch=_optional_str(table, "default_branch", "main", where),
                subdir=_optional_subdir(table, where),
                lithos_project=_optional_project(table, where),
            )
        )
    return tuple(entries)


def _parse_server(raw: Any) -> ServerConfig:
    if raw is None:
        return ServerConfig()
    if not isinstance(raw, dict):
        raise ConfigError("[server] must be a table")
    return ServerConfig(
        host=_optional_str(raw, "host", DEFAULT_HOST, "[server]"),
        port=_optional_int(raw, "port", DEFAULT_PORT, "[server]"),
    )


def _parse_checkouts(raw: Any) -> CheckoutsConfig:
    """Absent table = disabled (today's behaviour); present table enables by default."""
    if raw is None:
        return CheckoutsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("[checkouts] must be a table")
    where = "[checkouts]"
    enabled = _optional_bool(raw, "enabled", True, where)
    raw_dir = raw.get("dir")
    if raw_dir is None:
        return CheckoutsConfig(enabled=enabled)
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        raise ConfigError(f"{where}: 'dir' must be a non-empty string")
    return CheckoutsConfig(enabled=enabled, dir=Path(raw_dir.strip()).expanduser())


def _parse_measure(raw: Any) -> MeasureConfig:
    """Absent table = enabled with defaults: the dashboard needs measurements."""
    if raw is None:
        return MeasureConfig(enabled=True)
    if not isinstance(raw, dict):
        raise ConfigError("[measure] must be a table")
    where = "[measure]"
    config = MeasureConfig(
        enabled=_optional_bool(raw, "enabled", True, where),
        max_commits=_optional_int(raw, "max_commits", MeasureConfig.max_commits, where),
    )
    if config.max_commits < 1:
        raise ConfigError(f"{where}: 'max_commits' must be at least 1")
    raw_dir = raw.get("dir")
    if raw_dir is None:
        return config
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        raise ConfigError(f"{where}: 'dir' must be a non-empty string")
    return replace(config, dir=Path(raw_dir.strip()).expanduser())


def _parse_lithos(raw: Any) -> LithosConfig:
    """Absent table = disabled; a present table enables task creation by default."""
    if raw is None:
        return LithosConfig()
    if not isinstance(raw, dict):
        raise ConfigError("[lithos] must be a table")
    where = "[lithos]"
    url = _optional_str(raw, "url", DEFAULT_LITHOS_URL, where)
    if not url.startswith(("http://", "https://")):
        raise ConfigError(f"{where}: 'url' must be an http(s) URL")
    config = LithosConfig(
        enabled=_optional_bool(raw, "enabled", True, where),
        url=url,
        agent=_optional_str(raw, "agent", DEFAULT_LITHOS_AGENT, where),
        timeout_s=_optional_int(raw, "timeout_s", LithosConfig.timeout_s, where),
        refactor_grace_days=_optional_int(
            raw, "refactor_grace_days", LithosConfig.refactor_grace_days, where
        ),
    )
    if config.timeout_s < 1:
        raise ConfigError(f"{where}: 'timeout_s' must be at least 1")
    if not 1 <= config.refactor_grace_days <= MAX_REFACTOR_GRACE_DAYS:
        raise ConfigError(
            f"{where}: 'refactor_grace_days' must be from 1 to {MAX_REFACTOR_GRACE_DAYS}"
        )
    if len(config.agent) > _AGENT_ID_MAX or not _AGENT_ID.fullmatch(config.agent):
        raise ConfigError(
            f"{where}: 'agent' must be a Lithos agent id: lowercase letters, digits and "
            + f"hyphens, starting and ending with a letter or digit, at most {_AGENT_ID_MAX} "
            + f"characters (got {config.agent!r})"
        )
    return config


def _parse_bool_env(name: str, value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be a boolean (1/0/true/false), got {value!r}")


def _apply_env_overrides(config: HubConfig) -> HubConfig:
    host = os.environ.get("GUARDRAIL_HUB_HOST")
    port = os.environ.get("GUARDRAIL_HUB_PORT")
    log_level = os.environ.get("GUARDRAIL_HUB_LOG_LEVEL")
    checkouts_enabled = os.environ.get("GUARDRAIL_HUB_CHECKOUTS")
    checkouts_dir = os.environ.get("GUARDRAIL_HUB_CHECKOUTS_DIR")
    server = config.server
    if host:
        server = replace(server, host=host)
    if port:
        try:
            server = replace(server, port=int(port))
        except ValueError as exc:
            raise ConfigError(f"GUARDRAIL_HUB_PORT must be an integer, got {port!r}") from exc
    result = replace(config, server=server)
    if log_level:
        result = replace(result, log_level=log_level)
    checkouts = result.checkouts
    if checkouts_enabled:
        checkouts = replace(
            checkouts, enabled=_parse_bool_env("GUARDRAIL_HUB_CHECKOUTS", checkouts_enabled)
        )
    if checkouts_dir:
        checkouts = replace(checkouts, dir=Path(checkouts_dir).expanduser())
    if checkouts is not result.checkouts:
        result = replace(result, checkouts=checkouts)
    return _apply_measure_env(result)


def _apply_measure_env(config: HubConfig) -> HubConfig:
    enabled = os.environ.get("GUARDRAIL_HUB_MEASURE")
    directory = os.environ.get("GUARDRAIL_HUB_MEASURE_DIR")
    measure = config.measure
    if enabled:
        measure = replace(measure, enabled=_parse_bool_env("GUARDRAIL_HUB_MEASURE", enabled))
    if directory:
        measure = replace(measure, dir=Path(directory).expanduser())
    return config if measure is config.measure else replace(config, measure=measure)


def load_config(path: Path | None = None) -> HubConfig:
    """Load, validate, and env-override the hub config."""
    config_path = path if path is not None else find_config_path()
    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"Cannot read config {config_path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {config_path}: {exc}") from exc
    config = HubConfig(
        repos=_parse_repos(raw.get("repos")),
        server=_parse_server(raw.get("server")),
        log_level=_optional_str(raw, "log_level", DEFAULT_LOG_LEVEL, "config"),
        checkouts=_parse_checkouts(raw.get("checkouts")),
        measure=_parse_measure(raw.get("measure")),
        lithos=_parse_lithos(raw.get("lithos")),
    )
    return _apply_env_overrides(config)
