"""The ``guardrail-hub`` console script: serve, apply, drift, measure, findings, version."""

from __future__ import annotations

import argparse
import dataclasses
import json
import shlex
import sys
from pathlib import Path
from typing import Any

from guardrail_hub.errors import GuardrailHubError

# `findings` answered, but not for every repo's newest commit (2 is argparse's usage error).
_INCOMPLETE = 3


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="guardrail-hub", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="serve the dashboard over the registered repos")
    serve.add_argument("--config", type=Path, default=None, help="explicit config path")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)

    apply_ = sub.add_parser("apply", help="port the canonical kit into a target repo")
    apply_.add_argument("target", type=Path, help="path to the target project root")
    apply_.add_argument("--root-package", default=None, help="override root package detection")
    apply_.add_argument(
        "--language",
        choices=("python", "cpp"),
        default="python",
        help="dependency-graph frontend for the target (default: python)",
    )
    apply_.add_argument("--with-tool-catalog", action="store_true")
    apply_.add_argument("--with-containers", action="store_true")

    upgrade = sub.add_parser(
        "upgrade",
        help="bring a registered repo's installed kit up to the canonical one (working copy only)",
        epilog="Replaces kit files that are on an earlier kit version, in logic or only in "
        + "their comments and docstrings, adds new ones and deletes config keys the kit "
        + "removed. Refuses a kit file whose logic was edited in the repo and a working copy "
        + "with uncommitted changes in the files it writes. Never commits, pushes or runs "
        + "anything. Exit status 1 when any repo was refused.",
    )
    upgrade.add_argument("--config", type=Path, default=None, help="explicit config path")
    which = upgrade.add_mutually_exclusive_group(required=True)
    which.add_argument("--repo", default=None, help="one registered repo")
    which.add_argument("--all", action="store_true", help="every registered repo")
    upgrade.add_argument(
        "--dry-run", action="store_true", help="say what would change and write nothing"
    )
    upgrade.add_argument(
        "--refresh-text",
        action="store_true",
        help="also replace a kit file whose logic is current but whose comments, docstrings "
        + "or literal splits were changed in the repo (kept and named without this)",
    )

    drift = sub.add_parser("drift", help="kit drift report across the registered repos")
    drift.add_argument("--config", type=Path, default=None, help="explicit config path")
    drift.add_argument("--repo", default=None, help="limit to one registered repo")
    drift.add_argument("--format", choices=("text", "json"), default="text")

    measure = sub.add_parser(
        "measure", help="measure mainline commits the hub has not measured yet"
    )
    measure.add_argument("--config", type=Path, default=None, help="explicit config path")
    measure.add_argument("--repo", default=None, help="limit to one registered repo")
    measure.add_argument("--no-fetch", action="store_true", help="do not fetch managed clones")
    measure.add_argument(
        "--pre-adoption",
        action="store_true",
        help="also measure commits from before the kit, using today's architecture.toml",
    )
    measure.add_argument("--force", action="store_true", help="re-measure cached commits too")

    found = sub.add_parser(
        "findings",
        help="findings at each tip, ranked, from hub measurements",
        epilog=f"Exit status {_INCOMPLETE} when any repo's findings are incomplete: not measured, "
        + "behind its newest commit, its policy cannot be applied, or its history still being "
        + "measured (each is named on stderr). Until the history is measured a new finding can "
        + "read as standing, and a dependency added in the window is not listed.",
    )
    found.add_argument("--config", type=Path, default=None, help="explicit config path")
    found.add_argument("--repo", default=None, help="limit to one registered repo")
    found.add_argument(
        "--since",
        type=_days,
        default=30,
        metavar="DAYS",
        help="window, e.g. 30 or 30d (default 30)",
    )
    found.add_argument(
        "--new", action="store_true", help="only findings new or worse in the window"
    )
    found.add_argument("--json", action="store_true", help="print JSON instead of text")

    sub.add_parser("version", help="print hub and kit versions")
    return parser


def _days(value: str) -> int:
    """A window length: ``30`` or ``30d``."""
    digits = value.removesuffix("d")
    if not digits.isdigit() or int(digits) < 1:
        raise argparse.ArgumentTypeError(f"expected a number of days like 30 or 30d, got {value!r}")
    return int(digits)


def _cmd_drift(args: argparse.Namespace) -> int:
    from guardrail_hub.config import load_config
    from guardrail_hub.drift import compare_repo

    config = load_config(args.config)
    entries = [e for e in config.repos if args.repo is None or e.name == args.repo]
    if args.repo is not None and not entries:
        raise GuardrailHubError(f"repo {args.repo!r} is not in the registry")

    reports = [compare_repo(entry) for entry in entries]
    text = _drift_json(reports) if args.format == "json" else _drift_text(reports, args.config)
    sys.stdout.write(text)
    return 0 if all(report.clean for report in reports) else 1


def _drift_json(reports: list[Any]) -> str:
    """Every file of every report, whatever its status."""
    payload = [
        {
            "repo": r.repo,
            "kit_version": r.kit_version,
            "installed_version": None if r.unread else r.installed_version,
            "unread": r.unread,
            "files": [
                {
                    "path": f.path,
                    "role": f.role,
                    "status": f.status,
                    "detail": f.detail,
                    "text_differs": f.text_differs,
                }
                for f in r.files
            ],
        }
        for r in reports
    ]
    return json.dumps(payload, indent=2) + "\n"


def _drift_text(reports: list[Any], config: Path | None) -> str:
    """One line per repo, then one per file that is not the same as the canon.

    The command it suggests names ``config`` where one was given, so it reads
    the registry this report was made from.
    """
    registry = f"--config {shlex.quote(str(config))} " if config else ""
    lines = []
    for report in reports:
        if report.unread:
            lines.append(f"{report.repo}: not compared — {report.unread}\n")
            continue
        noteworthy = [f for f in report.files if f.status != "same"]
        summary = "clean" if not noteworthy else f"{len(noteworthy)} finding(s)"
        lines.append(
            f"{report.repo}: kit {report.installed_version} "
            + f"(canonical {report.kit_version}) — {summary}\n"
        )
        for f in noteworthy:
            detail = f" — {f.detail}" if f.detail else ""
            lines.append(f"  {f.status:<8} {f.path} [{f.role}]{detail}\n")
        if report.written_differently:
            lines.append(
                f"  {len(report.written_differently)} file(s) the same in logic are written "
                + "differently (comments, docstrings or literal splits). Not drift: "
                + f"`guardrail-hub upgrade {registry}--repo {report.repo} --dry-run` says "
                + "which it would replace\n"
            )
    return "".join(lines)


def _upgrade_one(name: str, root: Path, dry_run: bool, refresh_text: bool) -> bool:
    """Plan one repo's upgrade, write it unless refused or a dry run; whether it was refused."""
    from guardrail_hub import upgrade

    try:
        planned = upgrade.plan(root, refresh_text=refresh_text)
        write = not dry_run and not planned.blocked
        if write:
            upgrade.apply(planned)
    except (GuardrailHubError, OSError) as exc:  # one repo's failure must not stop the fleet
        sys.stdout.write(f"{name}: {exc}\n")
        return True
    sys.stdout.write(upgrade.describe(name, planned, applied=write))
    return planned.blocked


def _cmd_upgrade(args: argparse.Namespace) -> int:
    from guardrail_hub.config import load_config

    config = load_config(args.config)
    entries = [e for e in config.repos if args.all or e.name == args.repo]
    if not entries:
        raise GuardrailHubError(f"repo {args.repo!r} is not in the registry")
    refused = [
        _upgrade_one(entry.name, entry.root, args.dry_run, args.refresh_text) for entry in entries
    ]
    return 1 if any(refused) else 0


def _cmd_measure(args: argparse.Namespace) -> int:
    from dataclasses import replace

    from guardrail_hub.config import load_config
    from guardrail_hub.store import RepoStore

    config = load_config(args.config)
    if args.repo is not None and config.repo(args.repo) is None:
        raise GuardrailHubError(f"repo {args.repo!r} is not in the registry")
    # Asking for a measurement is the opt-in, whatever the config file says.
    store = RepoStore(replace(config, measure=replace(config.measure, enabled=True)))
    if not args.no_fetch:
        store.refresh(args.repo)

    def report(repo: str, sha: str, outcome: str) -> None:
        sys.stdout.write(f"{repo} {sha[:12]} {outcome}\n")
        sys.stdout.flush()

    count = store.measuring.backfill(
        args.repo, pre_adoption=args.pre_adoption, force=args.force, on_result=report
    )
    sys.stdout.write(f"{count} commit(s) measured into {config.measure.dir}\n")
    return 0


def _cmd_findings(args: argparse.Namespace) -> int:
    from guardrail_hub.config import load_config
    from guardrail_hub.store import RepoStore

    config = load_config(args.config)
    if args.repo is not None and config.repo(args.repo) is None:
        raise GuardrailHubError(f"repo {args.repo!r} is not in the registry")
    if not config.measure.enabled:
        raise GuardrailHubError("findings need hub measurement ([measure] is disabled)")
    rows, covered = RepoStore(config).fleet_findings(args.repo, args.since, new_only=args.new)
    if args.json:
        sys.stdout.write(_findings_json(rows, covered))
    else:
        sys.stdout.write(_findings_text(rows))
    return _INCOMPLETE if _left_open(covered) else 0


def _left_open(covered: list[Any]) -> bool:
    """Say on stderr what each repo's answer leaves open; whether any does.

    A repo that is not current, and one whose history is still being
    measured: there a dependency added in the window is missing from the
    list, so even the plain list must not read as clean.
    """
    notes = [(c.repo, c.describe() or c.provisional()) for c in covered]
    for repo, note in notes:
        if note:
            sys.stderr.write(f"guardrail-hub: {repo}: {note}\n")
    return any(note for _, note in notes)


# What the JSON says of each repo. The fields are named, so one the hub adds
# for its own use does not reach whoever archives this output.
_REPO_FIELDS = ("repo", "state", "measured", "measured_date", "head", "error")


def _findings_json(rows: list[Any], covered: list[Any]) -> str:
    document = {
        "complete": all(c.complete for c in covered),
        "repos": [
            {
                **{name: getattr(c, name) for name in _REPO_FIELDS},
                "note": c.describe() or c.provisional(),
            }
            for c in covered
        ],
        "findings": [dataclasses.asdict(f) for f in rows],
    }
    return json.dumps(document, default=str, indent=2) + "\n"


def _findings_text(rows: list[Any]) -> str:
    """One ranked line per finding: score, status, repo, metric, value, since, target."""
    lines = []
    for f in rows:
        limit = "" if f.threshold is None else f"/{f.threshold}"
        value = "edge" if f.value is None else f"{f.value}{limit}"
        lines.append(
            f"{f.score:7.2f}  {f.status:<9} {f.repo:<24} {f.metric:<20} {value:>9}  "
            + f"{f.since_date} {f.since_sha[:7]}  {f.target}\n"
        )
    return "".join(lines)


def _cmd_version() -> int:
    from guardrail_hub import __version__
    from guardrail_hub.kit import kit_version

    sys.stdout.write(f"guardrail-hub {__version__} (kit {kit_version()})\n")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from guardrail_hub.web import serve

    return serve(config_path=args.config, host=args.host, port=args.port)


def _cmd_apply(args: argparse.Namespace) -> int:
    from guardrail_hub.installer import apply_kit

    report = apply_kit(
        args.target.expanduser().resolve(),
        root_package=args.root_package,
        language=args.language,
        with_tool_catalog=args.with_tool_catalog,
        with_containers=args.with_containers,
    )
    sys.stdout.write(report)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "drift":
            return _cmd_drift(args)
        if args.command == "version":
            return _cmd_version()
        if args.command == "serve":
            return _cmd_serve(args)
        if args.command == "apply":
            return _cmd_apply(args)
        if args.command == "upgrade":
            return _cmd_upgrade(args)
        if args.command == "measure":
            return _cmd_measure(args)
        if args.command == "findings":
            return _cmd_findings(args)
    except (GuardrailHubError, OSError) as exc:
        # A path the filesystem refuses is the user's to put right, as a repo
        # git refuses is: one line that names it, not a traceback.
        sys.stderr.write(f"guardrail-hub: {exc}\n")
        return 1
    raise AssertionError(f"unhandled command {args.command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
