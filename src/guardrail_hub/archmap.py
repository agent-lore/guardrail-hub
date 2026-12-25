"""File-path → module → component mapping from a repo's architecture.toml.

Hub-side counterpart of the kit's ``tests/guardrail/_common.py`` mapping —
that code is per-repo test tooling, not an importable library. Paths here are
git paths: relative to the checkout root, POSIX separators, so ``entry.subdir``
is part of the source prefix for monorepo entries.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from typing import Any

from guardrail_hub import gitio
from guardrail_hub.models import RepoEntry

_CPP_SUFFIXES = (".h", ".hpp", ".c", ".cc", ".cpp")
_CONFIG = "docs/architecture.toml"


@dataclass(frozen=True)
class ArchMap:
    """Module naming + component ownership rules of one kit instance."""

    root_package: str
    language: str
    src_prefix: str  # checkout-relative POSIX prefix of the source root
    components: dict[str, tuple[str, ...]]

    def module_of(self, path: str) -> str | None:
        """Dotted module name for a checkout-relative source path, else None.

        Python: one ``.py`` file per module (``__init__`` names the package).
        C++: header/impl pairs merge by stem, mirroring the kit.
        """
        if not path.startswith(self.src_prefix + "/"):
            return None
        rel = path[len(self.src_prefix) + 1 :]
        stem, _, suffix = rel.rpartition(".")
        if self.language == "cpp":
            if "." + suffix not in _CPP_SUFFIXES:
                return None
        elif suffix != "py":
            return None
        parts = [self.root_package, *stem.split("/")]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts)

    def component_of(self, module: str) -> str | None:
        """Owning component by longest matching module-prefix (kit semantics)."""
        best, best_len = None, -1
        for comp, prefixes in self.components.items():
            for pfx in prefixes:
                if (module == pfx or module.startswith(pfx + ".")) and len(pfx) > best_len:
                    best, best_len = comp, len(pfx)
        return best


def _config(entry: RepoEntry, at: str) -> dict[str, Any] | None:
    """What the repo's architecture.toml says at commit ``at`` (None: it has
    none there, or one that is not UTF-8 TOML).

    Raises RepoAccessError where git cannot read the commit: that is not a
    repo without a config.
    """
    path = f"{entry.subdir}/{_CONFIG}" if entry.subdir else _CONFIG
    if not gitio.tree_files(entry.path, at, path):
        return None
    try:
        return tomllib.loads(gitio.show_file(entry.path, at, path))
    except ValueError:  # not TOML, or (raised by the read itself) not UTF-8
        return None


def _project(arch: dict[str, Any]) -> tuple[str, str, str] | None:
    """The root package, language and source layout a config names (None: its
    ``[project]`` is not a table, or says one of them as something else).

    A config that parses and is in another shape is one repo's mistake: it
    has no map, and the rest of the fleet is unaffected.
    """
    project = arch.get("project")
    if not isinstance(project, dict):
        return None
    root_package = project.get("root_package")
    language = project.get("language", "python")
    src_layout = project.get("src_layout", "src")
    if isinstance(root_package, str) and isinstance(language, str) and isinstance(src_layout, str):
        return root_package, language, src_layout
    return None


def load_archmap(entry: RepoEntry, at: str) -> ArchMap | None:
    """ArchMap for a registered repo as of commit ``at``, or None when it has
    no config there or an invalid one. Raises RepoAccessError where the commit
    cannot be read.

    Read from the commit, never the working tree: what maps a commit's files
    to modules and components is that commit's config, whatever is checked
    out or edited since.
    """
    arch = _config(entry, at) or {}
    named, components = _project(arch), arch.get("components")
    if named is None or not isinstance(components, dict):
        return None
    root_package, language, src_layout = named
    parts = [p for p in (entry.subdir, src_layout) if p]
    if language != "cpp":
        parts.append(root_package)
    return ArchMap(
        root_package=root_package,
        language=language,
        src_prefix="/".join(parts),
        components={
            comp: tuple(p for p in prefixes if isinstance(p, str))
            for comp, prefixes in components.items()
            if isinstance(prefixes, list)
        },
    )
