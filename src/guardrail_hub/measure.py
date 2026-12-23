"""Hub-side measurement: the canonical analyzer over a commit's exported tree.

A metrics snapshot is a pure function of a commit's tree and the analyzer
version, so the hub does not need repos to commit one. It exports the commit
with ``git archive`` (never touching a worktree), runs the kit's
``scripts/measure.py`` over the export in a child process, and caches the
outcome — success or failure — as
``<cache>/<repo>/<kit version>/<sha>.json.gz``. Keying on the kit version means
an analyzer upgrade re-measures the whole history with one set of rules.

Only outcomes that are facts about the commit are cached: a measurement, or a
reason the commit cannot be measured (no kit yet, source the analyzer rejects).
A failure of the environment — git unavailable, the analyzer killed or timed
out, the disk full — is returned but not cached, so the next pass tries again.

A commit from before the kit can be measured with a later commit's
architecture.toml (``config_from``). What that file says about the *code* —
component boundaries, scan lists — is then laid over the older source, but
what it says about *policy* (budgets, thresholds, exceptions, recorded
outcomes) was decided later and is dropped: the cached snapshot never claims
the older commit had it.

This module is the one analyzer-subprocess seam, as ``gitio`` is for git. The
analyzer is always the hub's own canonical kit, and its analysis is static:
the measured package is located, never imported.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import zlib
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from guardrail_hub import gitio
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.kit import kit_root, kit_version
from guardrail_hub.models import Measurement, RepoEntry

logger = logging.getLogger(__name__)

ARCHITECTURE_TOML = "docs/architecture.toml"
NOT_ADOPTED = "the kit was not adopted at this commit (no [project] in docs/architecture.toml)"
ANALYZER_TIMEOUT_S = 600
_POLL_S = 0.5
# scripts/measure.py exits 2 for a tree it cannot measure — a fact about the
# commit. Any other non-zero exit (a signal, a crash) is about the environment.
_UNMEASURABLE_EXIT = 2

Stop = Callable[[], bool]


class _TryAgain(Exception):
    """A failure that says nothing about the commit, so it must not be cached."""


def cache_file(cache_dir: Path, entry: RepoEntry, sha: str) -> Path:
    """Where one commit's outcome is cached for the current kit version."""
    slug = re.sub(r"[^A-Za-z0-9_.-]", "_", entry.name)
    digest = hashlib.sha256(entry.name.encode()).hexdigest()[:8]
    return cache_dir / f"{slug}-{digest}" / kit_version() / f"{sha}.json.gz"


def load(cache_dir: Path, entry: RepoEntry, sha: str) -> Measurement | None:
    """The cached outcome for ``sha``, or None when it has not been measured.

    An unreadable cache entry counts as not measured, so it is measured again.
    """
    try:
        with gzip.open(cache_file(cache_dir, entry, sha), "rt", encoding="utf-8") as handle:
            record = json.load(handle)
    except (OSError, EOFError, ValueError, zlib.error):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("metrics", {}), dict):
        return None
    return Measurement(
        sha=sha,
        status="measured" if record.get("status") == "measured" else "failed",
        metrics=record.get("metrics", {}),
        error=str(record.get("error", "")),
        borrowed_config=str(record.get("borrowed_config", "")),
    )


def _save(cache_dir: Path, entry: RepoEntry, result: Measurement) -> None:
    path = cache_file(cache_dir, entry, result.sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "status": result.status,
        "metrics": result.metrics,
        "error": result.error,
        "borrowed_config": result.borrowed_config,
    }
    # A private temp file per writer: two threads measuring the same commit
    # must each publish a whole file, never interleave into one.
    handle, partial = tempfile.mkstemp(dir=path.parent, prefix=f"{result.sha}.", suffix=".partial")
    try:
        with os.fdopen(handle, "wb") as raw, gzip.open(raw, "wt", encoding="utf-8") as text:
            json.dump(record, text, sort_keys=True)
        os.replace(partial, path)
    finally:
        Path(partial).unlink(missing_ok=True)


def _in_checkout(entry: RepoEntry, rel: str) -> str:
    return f"{entry.subdir}/{rel}" if entry.subdir else rel


def _config_problem(entry: RepoEntry, sha: str) -> str:
    """Why ``sha``'s architecture.toml cannot drive a measurement ("" = it can).

    Raises RepoAccessError when git itself fails — that is not a verdict on
    the commit.
    """
    path = _in_checkout(entry, ARCHITECTURE_TOML)
    if not gitio.tree_files(entry.path, sha, path):
        return NOT_ADOPTED
    try:
        project = tomllib.loads(gitio.show_file(entry.path, sha, path)).get("project")
    except tomllib.TOMLDecodeError as exc:
        return f"invalid {ARCHITECTURE_TOML}: {exc}"
    if not isinstance(project, dict) or not isinstance(project.get("root_package"), str):
        return NOT_ADOPTED
    # The analyzer locates the package without importing it — but locating a
    # dotted name imports its parent, which would run the monitored repo's code.
    if project.get("language", "python") == "python" and "." in project["root_package"]:
        return "a dotted root_package cannot be measured without importing the project"
    layout = PurePosixPath(str(project.get("src_layout", "src")))
    if layout.is_absolute() or ".." in layout.parts:
        return "src_layout must stay inside the project"
    return ""


_STOPPED = "stopped before the analyzer finished"
_TIMED_OUT = "analyzer timed out"


def _supervise(child: subprocess.Popen[bytes], should_stop: Stop) -> str:
    """Wait for the analyzer child; "" when it exits by itself, else why it was killed.

    Polls, so a stopping hub ends the child instead of waiting it out.
    """
    deadline = time.monotonic() + ANALYZER_TIMEOUT_S
    while True:
        try:
            child.wait(timeout=_POLL_S)
            return ""
        except subprocess.TimeoutExpired:
            stopping = should_stop()
            if stopping or time.monotonic() > deadline:
                child.kill()
                child.wait()
                return _STOPPED if stopping else _TIMED_OUT


def _run_analyzer(command: list[str], work: Path, should_stop: Stop) -> str:
    """Run the analyzer child; "" on success, else why the commit is unmeasurable.

    Raises ``_TryAgain`` when the run failed for a reason outside the commit.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GUARDRAIL_")}
    with (
        (work / "analyzer.err").open("w+b") as errors,
        subprocess.Popen(
            command, cwd=work, env=env, stdout=subprocess.DEVNULL, stderr=errors
        ) as child,
    ):
        killed = _supervise(child, should_stop)
        errors.seek(0)
        lines = errors.read().decode(errors="replace").strip().splitlines()
    if killed:
        # Stopped, or too slow: the analysis is deterministic and normally
        # takes seconds, so a timeout is about this machine, not the commit.
        raise _TryAgain(killed)
    if child.returncode == 0:
        return ""
    reason = lines[-1] if lines else f"analyzer exited {child.returncode}"
    if child.returncode != _UNMEASURABLE_EXIT:
        raise _TryAgain(reason)
    return reason


def _own_facts(metrics: dict) -> dict:
    """A snapshot measured with a borrowed config, minus what only that config claims."""
    kept = {key: value for key, value in metrics.items() if key != "review"}
    quality = kept.get("quality")
    if isinstance(quality, dict):
        kept["quality"] = {k: v for k, v in quality.items() if k != "error"} | {"outcomes": []}
    return kept


def _analyze(entry: RepoEntry, sha: str, config_from: str, should_stop: Stop) -> Measurement:
    with tempfile.TemporaryDirectory(prefix="guardrail-hub-") as tmp:
        work = Path(tmp)
        tree = work / "tree"
        tree.mkdir()
        gitio.export_tree(entry.path, sha, tree, entry.subdir)
        out = work / "snapshot.json"
        command = [
            sys.executable,
            "-I",  # isolated: no PYTHONPATH, no user site, no cwd on sys.path
            str(kit_root() / "scripts" / "measure.py"),
            "--root",
            str(tree / entry.subdir if entry.subdir else tree),
            "--out",
            str(out),
        ]
        if config_from:
            config = work / "architecture.toml"
            config.write_text(
                gitio.show_file(entry.path, config_from, _in_checkout(entry, ARCHITECTURE_TOML)),
                encoding="utf-8",
            )
            command += ["--config", str(config)]
        reason = _run_analyzer(command, work, should_stop)
        if reason:
            return Measurement(sha=sha, status="failed", error=reason)
        metrics = json.loads(out.read_text(encoding="utf-8"))
    if not isinstance(metrics, dict):
        return Measurement(sha=sha, status="failed", error="analyzer output is not an object")
    if config_from:
        metrics = _own_facts(metrics)
    return Measurement(sha=sha, status="measured", metrics=metrics, borrowed_config=config_from)


def _outcome(entry: RepoEntry, sha: str, config_from: str, should_stop: Stop) -> Measurement:
    """The fact about ``sha``: its measurement, or why it cannot be measured."""
    problem = _config_problem(entry, sha)
    borrowed = ""
    if problem == NOT_ADOPTED and config_from:
        borrowed, problem = config_from, _config_problem(entry, config_from)
    if problem:
        return Measurement(sha=sha, status="failed", error=problem)
    try:
        return _analyze(entry, sha, borrowed, should_stop)
    except ValueError as exc:  # the analyzer succeeded but wrote no usable snapshot
        return Measurement(sha=sha, status="failed", error=f"unreadable analyzer output: {exc}")


def measure(
    cache_dir: Path,
    entry: RepoEntry,
    sha: str,
    *,
    config_from: str = "",
    should_stop: Stop = lambda: False,
) -> Measurement:
    """Measure one commit and cache the outcome. Never raises for repo-side problems.

    ``config_from`` names a commit whose architecture.toml is applied when
    ``sha`` predates the kit — the only way to chart history from before
    adoption. Sizes and complexity are then exact; component boundaries are
    today's, laid over yesterday's code; the borrowed policy and outcomes are
    left out. ``should_stop`` abandons a running analysis. A failure of the
    environment is returned uncached.
    """
    try:
        result = _outcome(entry, sha, config_from, should_stop)
    except (_TryAgain, RepoAccessError, OSError) as exc:
        return Measurement(sha=sha, status="failed", error=str(exc))
    try:
        _save(cache_dir, entry, result)
    except OSError as exc:
        logger.warning("cannot cache the measurement of %s %s: %s", entry.name, sha[:12], exc)
    return result


def pending(cache_dir: Path, entry: RepoEntry, ref: str, limit: int) -> int:
    """How many of the newest ``limit`` mainline commits of ``ref`` have no
    cached outcome yet: the ones ``backfill`` would measure.

    Counted by whether a cache entry is there, without reading it: reading
    every one costs more than a question asked on each answer should.
    """
    commits = gitio.first_parent_commits(entry.path, ref, entry.subdir or ".", limit)
    return sum(not cache_file(cache_dir, entry, sha).exists() for sha, _ in commits)


def backfill(
    cache_dir: Path,
    entry: RepoEntry,
    ref: str,
    *,
    limit: int,
    pre_adoption: bool = False,
    force: bool = False,
    on_result: Callable[[Measurement], None] = lambda _: None,
    should_stop: Stop = lambda: False,
) -> int:
    """Measure the newest ``limit`` mainline commits of ``ref`` not yet cached.

    Newest first, so the current state appears before the deep history.
    ``pre_adoption`` retries commits that predate the kit, borrowing ``ref``'s
    architecture.toml; ``force`` re-measures everything. Returns how many
    commits were measured in this pass.
    """
    commits = gitio.first_parent_commits(entry.path, ref, entry.subdir or ".", limit)
    done = 0
    for sha, _ in reversed(commits):
        if should_stop():
            break
        cached = load(cache_dir, entry, sha)
        retry = pre_adoption and cached is not None and cached.error == NOT_ADOPTED
        if cached is not None and not force and not retry:
            continue
        result = measure(
            cache_dir,
            entry,
            sha,
            config_from=ref if pre_adoption else "",
            should_stop=should_stop,
        )
        done += 1
        on_result(result)
    return done
