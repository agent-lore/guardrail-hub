#!/usr/bin/env python3
"""Per-function test coverage as evidence: what the tests run, never a gate.

Before a function is refactored, someone has to know whether the tests execute
it. coverage.py already counts that per function; this script keeps those
counts and nothing else:

- ``normalize`` cuts a ``coverage json`` report down to covered and total
  lines and branches, per file and per function of the measured source.
- ``publish`` attaches that to a commit as a git note and pushes the notes ref.
  Nothing is committed to the tree, so no pull request edits a shared file. The
  guardrail hub reads the note when it fetches the repo.
- ``show`` prints the counts, from a local file or from a commit's note.
- ``compare`` lists the functions whose counts a change moved.

No threshold reads these numbers and nothing here fails a build over them.

Usage:
    python scripts/coverage_evidence.py normalize REPORT [--out FILE]
    python scripts/coverage_evidence.py publish [--file FILE] [--commit REV]
    python scripts/coverage_evidence.py show [--file FILE | --rev REV] [PATH ...]
    python scripts/coverage_evidence.py compare (--base FILE | --base-rev REV)
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

KIT_HOME = pathlib.Path(__file__).resolve().parents[1]
FORMAT = 1
# Every instance's notes live under this prefix, so one refspec fetches them.
NOTES = "refs/notes/guardrail/"
LOCAL_FILE = "coverage.json"
PUSH_ATTEMPTS = 5
# What `git ls-remote --exit-code` returns when the remote has no ref by that name.
NO_SUCH_REF = 2
ROWS_SHOWN = 40
# A note is made by the job that ran the tests, not by a person.
_IDENTITY = ("-c", "user.name=guardrail-kit", "-c", "user.email=guardrail-kit@localhost")

Counts = Mapping[str, Any]


class EvidenceError(Exception):
    """The report, the note or git cannot give what was asked for."""


def _project() -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """The measured project's root, its source root and its local output dir."""
    sys.path.insert(0, str(KIT_HOME))
    from tests.guardrail import _common

    return _common.REPO_ROOT, _common.SRC_ROOT, _common.LOCAL_DIR


def _call(*args: str, cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise EvidenceError("git executable not found") from exc


def _failure(args: Sequence[str], done: subprocess.CompletedProcess[str]) -> EvidenceError:
    command = next((a for a in args if not a.startswith("-") and "=" not in a), args[0])
    detail = done.stderr.strip() or done.stdout.strip()
    return EvidenceError(f"git {command} failed: {detail}")


def _git(*args: str, cwd: pathlib.Path, check: bool = True) -> str | None:
    """A git command's output, or None where it failed and ``check`` is off."""
    done = _call(*args, cwd=cwd)
    if done.returncode == 0:
        return done.stdout
    if check:
        raise _failure(args, done)
    return None


def _fetch_notes(root: pathlib.Path, remote: str, ref: str) -> None:
    """Replace the local notes ref with the remote's, where the remote has one."""
    if not remote or remote.startswith("-"):
        raise EvidenceError(f"invalid remote {remote!r}")
    listed = _call("ls-remote", "--exit-code", remote, ref, cwd=root)
    if listed.returncode == NO_SUCH_REF:
        return
    if listed.returncode:
        raise _failure(["ls-remote"], listed)
    _git("fetch", "--quiet", "--no-tags", remote, f"+{ref}:{ref}", cwd=root)


def notes_ref(root: pathlib.Path) -> str:
    """The notes ref of the kit instance at ``root``.

    A repository with several instances (a monorepo) gets one ref per
    instance, named by where the instance sits in it.
    """
    prefix = (_git("rev-parse", "--show-prefix", cwd=root) or "").strip().strip("/")
    return NOTES + (f"in/{prefix}/coverage" if prefix else "coverage")


def _pair(summary: Mapping[str, Any], covered: str, total: str) -> list[int]:
    pair = [summary.get(covered), summary.get(total)]
    if any(type(n) is not int for n in pair):
        raise EvidenceError(f"the report has no {covered}/{total} counts")
    return [int(n or 0) for n in pair]


def _counts(summary: Mapping[str, Any], branches: bool) -> dict[str, Any]:
    counts: dict[str, Any] = {"lines": _pair(summary, "covered_lines", "num_statements")}
    if branches:
        counts["branches"] = _pair(summary, "covered_branches", "num_branches")
    return counts


def normalize(
    report: Mapping[str, Any], root: pathlib.Path, source: pathlib.Path, cwd: pathlib.Path
) -> dict[str, Any]:
    """The evidence in a coverage.py JSON report: counts, no line numbers run.

    Only files under ``source`` are kept, named relative to ``root`` as the
    metrics snapshot names them. ``cwd`` is where the report's relative file
    names start: the directory the tests ran in.
    """
    meta = report.get("meta") or {}
    branches = bool(meta.get("branch_coverage"))
    files: dict[str, Any] = {}
    regions = False
    for name, entry in sorted((report.get("files") or {}).items()):
        path = (cwd / name).resolve()
        if not path.is_relative_to(source.resolve()):
            continue
        regions = regions or "functions" in entry
        functions = {
            function: {"line": row.get("start_line"), **_counts(row["summary"], branches)}
            for function, row in sorted((entry.get("functions") or {}).items())
            # coverage.py files a module's top-level code under the empty name.
            if function
        }
        counts = _counts(entry["summary"], branches)
        files[path.relative_to(root.resolve()).as_posix()] = {**counts, "functions": functions}
    if files and not regions:
        raise EvidenceError("no per-function data in the report: coverage.py 7.5 or newer")
    tool = f"coverage.py {meta.get('version', 'unknown')}"
    return {"format": FORMAT, "tool": tool, "files": files}


def parse(text: str) -> dict[str, Any]:
    """Evidence read back from a file or a note, refused when it is not that."""
    try:
        evidence = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise EvidenceError(f"not JSON: {exc}") from exc
    if not isinstance(evidence, dict) or evidence.get("format") != FORMAT:
        raise EvidenceError(f"not coverage evidence in format {FORMAT}")
    if not isinstance(evidence.get("files"), dict):
        raise EvidenceError("coverage evidence without files")
    return evidence


def read_note(root: pathlib.Path, rev: str, remote: str = "") -> dict[str, Any] | None:
    """The evidence attached to ``rev`` (None: that commit has none).

    With ``remote`` the notes ref is fetched from it first, where it exists.
    """
    ref = notes_ref(root)
    if remote:
        _fetch_notes(root, remote, ref)
    commit = _commit(root, rev)
    text = _git("notes", "--ref", ref, "show", commit, cwd=root, check=False)
    return None if text is None else parse(text)


def _commit(root: pathlib.Path, rev: str) -> str:
    """``rev`` as a commit id, without letting it become a git option."""
    if not rev or rev.startswith("-") or any(c.isspace() for c in rev):
        raise EvidenceError(f"invalid revision {rev!r}")
    wanted = f"{rev}^{{commit}}"
    resolved = _git("rev-parse", "--verify", "--quiet", wanted, cwd=root, check=False)
    # A full id names a commit this clone may not hold; its note is still readable.
    return resolved.strip() if resolved else rev


def publish(root: pathlib.Path, file: pathlib.Path, rev: str, remote: str) -> str:
    """Attach ``file`` to ``rev`` as its note and push the notes ref.

    Another push to the same ref can land in between (two merges, two jobs),
    so each attempt starts again from the remote's notes. A push refused for
    any other reason fails every attempt, and git's own words are reported.
    """
    file = file.resolve()
    parse(file.read_text(encoding="utf-8"))
    ref = notes_ref(root)
    commit = _commit(root, rev)
    refused = ""
    for _ in range(PUSH_ATTEMPTS):
        _fetch_notes(root, remote, ref)
        note = ("notes", "--ref", ref, "add", "--force", "--file", str(file), commit)
        _git(*_IDENTITY, *note, cwd=root)
        pushed = _call("push", "--quiet", remote, ref, cwd=root)
        if pushed.returncode == 0:
            return ref
        refused = pushed.stderr.strip()
    tried = f"cannot push {ref} to {remote} after {PUSH_ATTEMPTS} attempts"
    raise EvidenceError(f"{tried}: {refused}")


def _functions(evidence: Mapping[str, Any]) -> Iterator[tuple[str, str, Counts]]:
    """``(path, function, counts)`` for every function, in file and line order."""
    for path, entry in sorted(evidence["files"].items()):
        rows = entry.get("functions") or {}
        for function, counts in sorted(rows.items(), key=lambda r: (r[1].get("line") or 0, r[0])):
            yield path, function, counts


def _cell(counts: Counts | None, key: str) -> str:
    pair = None if counts is None else counts.get(key)
    return "-" if not pair else f"{pair[0]}/{pair[1]}"


def _run_of(counts: Counts) -> str:
    return f"lines {_cell(counts, 'lines')}  branches {_cell(counts, 'branches')}"


def _under(path: str, wanted: Sequence[str]) -> bool:
    return any(path == w or path.startswith(w + "/") for w in wanted)


def show(evidence: Mapping[str, Any], paths: Sequence[str]) -> list[str]:
    """Covered/total lines and branches: per file, or per function of ``paths``."""
    lines = [f"measured by {evidence.get('tool', 'an unnamed tool')}"]
    files = evidence["files"]
    if not paths:
        return lines + [f"{path}  {_run_of(files[path])}" for path in sorted(files)]
    wanted = [p.rstrip("/") for p in paths]
    for path, function, counts in _functions(evidence):
        if _under(path, wanted):
            lines.append(f"{path}:{counts.get('line')} {function}  {_run_of(counts)}")
    absent = [w for w in wanted if not any(_under(path, [w]) for path in files)]
    lines += [f"{w}: not in the report (the test run never loaded it)" for w in absent]
    return lines


def changed(
    base: Mapping[str, Any], head: Mapping[str, Any]
) -> list[tuple[str, str, Counts | None, Counts]]:
    """Functions of ``head`` whose counts differ from ``base``'s, or are new."""

    def measured(counts: Counts) -> tuple[Any, Any]:
        return counts.get("lines"), counts.get("branches")

    before = {(path, function): counts for path, function, counts in _functions(base)}
    rows = []
    for path, function, counts in _functions(head):
        old = before.get((path, function))
        if old is None or measured(old) != measured(counts):
            rows.append((path, function, old, counts))
    return rows


def render_changes(rows: Sequence[tuple[str, str, Counts | None, Counts]]) -> list[str]:
    """A Markdown table of what ``changed`` found. Context for a reviewer only."""
    if not rows:
        return ["No function's test coverage changed."]
    lines = [
        "| Function | Lines run, before | after | Branches run, before | after |",
        "| --- | --- | --- | --- | --- |",
    ]
    for path, function, old, new in rows[:ROWS_SHOWN]:
        cells = [
            f"`{path}` `{function}`",
            "new" if old is None else _cell(old, "lines"),
            _cell(new, "lines"),
            "new" if old is None else _cell(old, "branches"),
            _cell(new, "branches"),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    if len(rows) > ROWS_SHOWN:
        lines.append(f"\n{len(rows) - ROWS_SHOWN} more functions are not shown.")
    return lines


def _load(root: pathlib.Path, file: pathlib.Path | None, rev: str, remote: str) -> dict[str, Any]:
    if rev:
        evidence = read_note(root, rev, remote)
        if evidence is None:
            raise EvidenceError(f"no coverage is recorded for {rev}")
        return evidence
    path = file or _project()[2] / LOCAL_FILE
    try:
        return parse(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EvidenceError(f"cannot read {path}: {exc.strerror}") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    local = "the evidence file (default: .guardrail/" + LOCAL_FILE + ")"
    fetch = "fetch the notes from this remote first"

    one = commands.add_parser("normalize", help="cut a coverage.py JSON report down")
    one.add_argument("report", type=pathlib.Path, help="output of `coverage json`")
    one.add_argument("--out", type=pathlib.Path, help=local)

    two = commands.add_parser("publish", help="attach the evidence to a commit and push")
    two.add_argument("--file", type=pathlib.Path, help=local)
    two.add_argument("--commit", default="HEAD", help="the commit the tests ran on")
    two.add_argument("--remote", default="origin")

    three = commands.add_parser("show", help="print covered/total lines and branches")
    three.add_argument("--file", type=pathlib.Path, help=local)
    three.add_argument("--rev", default="", help="read this commit's note instead")
    three.add_argument("--fetch", default="", metavar="REMOTE", help=fetch)
    three.add_argument("paths", nargs="*", help="files or directories to list by function")

    four = commands.add_parser("compare", help="what a change did to coverage")
    base = four.add_mutually_exclusive_group(required=True)
    base.add_argument("--base", type=pathlib.Path, help="evidence file from before")
    base.add_argument("--base-rev", default="", help="the commit whose note is the base")
    four.add_argument("--file", type=pathlib.Path, help=local)
    four.add_argument("--fetch", default="", metavar="REMOTE", help=fetch)
    return parser


def _run(args: argparse.Namespace) -> list[str]:
    root, source, local_dir = _project()
    if args.command == "normalize":
        report = json.loads(args.report.read_text(encoding="utf-8"))
        evidence = normalize(report, root, source, pathlib.Path.cwd())
        out = args.out or local_dir / LOCAL_FILE
        if args.out is None:
            from scripts.measure import self_ignoring

            self_ignoring(local_dir)
        text = json.dumps(evidence, indent=1, sort_keys=True) + "\n"
        out.write_text(text, encoding="utf-8", newline="\n")
        return [f"{len(evidence['files'])} files -> {out}"]
    if args.command == "publish":
        ref = publish(root, args.file or local_dir / LOCAL_FILE, args.commit, args.remote)
        return [f"attached to {args.commit} on {ref}"]
    if args.command == "show":
        return show(_load(root, args.file, args.rev, args.fetch), args.paths)
    head = _load(root, args.file, "", "")
    if args.base_rev:
        base = read_note(root, args.base_rev, args.fetch)
        if base is None:
            return [f"No coverage is recorded for the base ({args.base_rev})."]
    else:
        base = _load(root, args.base, "", "")
    title = "### Test coverage of the functions this change touched"
    return [title, "", *render_changes(changed(base, head))]


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        lines = _run(args)
    except (EvidenceError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"coverage_evidence: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
