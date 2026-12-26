"""The one git subprocess seam.

Every git invocation in the hub goes through these helpers so the rest of the
code never touches ``subprocess`` and tests can exercise real git against tiny
fixture repos. All helpers run with ``cwd=repo`` (``clone`` is the one
exception: it runs in the destination's parent) and raise ``RepoAccessError``
on failure.
"""

from __future__ import annotations

import io
import re
import subprocess
import tarfile
from collections.abc import Sequence
from pathlib import Path

from guardrail_hub.errors import GitSignalled, RepoAccessError

_TIMEOUT_S = 30
_FETCH_TIMEOUT_S = 120
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CLONE_TIMEOUT_S = 600
# Where a repo's CI publishes evidence about a commit without committing it:
# git notes, one ref per kind of evidence and kit instance (see ``coverage_notes``).
EVIDENCE_NOTES = "refs/notes/guardrail/"


# How a git call fails: it could not be started (git is missing, or the repo's
# directory is gone, is a file or may not be entered), ran out of time, or
# said no.
_GIT_FAILED = (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError)


def _access_error(repo: Path, args: tuple[str, ...], exc: Exception) -> RepoAccessError:
    if isinstance(exc, OSError):
        return RepoAccessError(f"cannot run git in {repo}: {exc}")
    if isinstance(exc, subprocess.TimeoutExpired):
        return RepoAccessError(f"git {' '.join(args)} timed out in {repo}")
    ended_by = -getattr(exc, "returncode", 0)
    if ended_by > 0:
        told = f"git {' '.join(args)} was ended by signal {ended_by} in {repo}"
        return GitSignalled(told, ended_by)
    stderr, stdout = getattr(exc, "stderr", None), getattr(exc, "stdout", None)
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    # Bytes on stdout are content (a blob, an archive), never what git said.
    detail = stderr or (stdout if isinstance(stdout, str) else "") or ""
    return RepoAccessError(f"git {' '.join(args)} failed in {repo}: {detail.strip()}")


def _git(repo: Path, *args: str, timeout: int = _TIMEOUT_S) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        )
    except _GIT_FAILED as exc:
        raise _access_error(repo, args, exc) from exc
    return result.stdout


def _git_bytes(
    repo: Path, *args: str, timeout: int = _TIMEOUT_S, stdin: bytes | None = None
) -> bytes:
    """Raw stdout, for content whose encoding the caller must judge (repo files)."""
    try:
        result = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, check=True, timeout=timeout, input=stdin
        )
    except _GIT_FAILED as exc:
        raise _access_error(repo, args, exc) from exc
    return result.stdout


def is_git_repo(repo: Path) -> bool:
    """Whether git finds a work tree at ``repo``. False is an answer: there is
    no such directory, or git looked and said no.

    Raises RepoAccessError where git could not say (it did not start, ran out
    of time or was killed). That is not a directory without a repository, and
    whoever discards one must not discard a clone it could not ask about.
    """
    args = ("rev-parse", "--is-inside-work-tree")
    try:
        if not repo.is_dir():
            return False
        found = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True, timeout=_TIMEOUT_S
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode > 0:  # git ran and refused: its own answer
            return False
        raise _access_error(repo, args, exc) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _access_error(repo, args, exc) from exc
    return found.stdout.strip() == "true"


def head_sha(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def current_branch(repo: Path) -> str:
    """Current branch name, or the literal ``HEAD`` when detached."""
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()


def branch_tip(repo: Path, branch: str) -> str | None:
    """Sha of a local branch tip, or None when the branch does not exist.

    Raises RepoAccessError where git cannot say (the repo is away, or is not
    one): that is not a repo without the branch, and whoever falls back to
    HEAD for a missing branch must not do so for a repo it could not ask.
    """
    args = ("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    try:
        found = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True, timeout=_TIMEOUT_S
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:  # how --quiet says there is no such ref
            return None
        raise _access_error(repo, args, exc) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _access_error(repo, args, exc) from exc
    return found.stdout.strip()


def mainline_tip(repo: Path, branch: str) -> str:
    """The tip of the default branch, or HEAD where the branch is not there."""
    return branch_tip(repo, branch) or head_sha(repo)


def is_dirty(repo: Path) -> bool:
    return bool(_git(repo, "status", "--porcelain").strip())


def uncommitted(repo: Path, paths: Sequence[str]) -> list[str]:
    """The entries of ``git status`` under ``paths`` (relative to ``repo``).

    Changed, deleted, untracked and ignored alike: git holds no copy of an
    untracked or ignored file, so both are asked for by name, whatever the
    repo's own ``status.showUntrackedFiles`` says.
    """
    if not paths:
        return []
    shown = ("--untracked-files=all", "--ignored")
    out = _git(repo, "status", "--porcelain", *shown, "--end-of-options", "--", *paths)
    return sorted(line[3:] for line in out.splitlines() if line.strip())


def remote_url(repo: Path, remote: str = "origin") -> str:
    """URL of a remote. Raises RepoAccessError when the remote does not exist."""
    return _git(repo, "remote", "get-url", remote).strip()


def set_remote_url(repo: Path, url: str, remote: str = "origin") -> None:
    _git(repo, "remote", "set-url", remote, url)


def clone(url: str, dest: Path, branch: str) -> None:
    """Full single-branch clone of ``branch`` into ``dest``.

    Full (not shallow) because history mining needs every mainline blob;
    ``--single-branch --no-tags`` bounds disk and network to the one branch
    the hub reads. Runs in ``dest.parent`` — the one deviation from the
    cwd=existing-repo convention.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git(
        dest.parent,
        "clone",
        "--quiet",
        "--no-tags",
        "--single-branch",
        "--branch",
        branch,
        url,
        dest.name,
        timeout=_CLONE_TIMEOUT_S,
    )


def fetch(repo: Path, branch: str, remote: str = "origin") -> None:
    """Fetch one branch with an explicit refspec.

    The explicit refspec (rather than the clone's configured one) means a
    later ``default_branch`` config change still fetches the new branch even
    though ``--single-branch`` narrowed the stored refspec; ``+`` allows
    force-pushed history to update the remote-tracking ref.
    """
    _git(
        repo,
        "fetch",
        "--quiet",
        "--no-tags",
        remote,
        f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
        timeout=_FETCH_TIMEOUT_S,
    )


def fetch_evidence(repo: Path, remote: str = "origin") -> None:
    """Make the local evidence notes refs the remote's: fetched, replaced, pruned.

    A wildcard refspec, so a remote that publishes none is not an error, and
    ``--prune`` so a ref the remote withdrew stops being read here. Only for
    a clone the hub owns: it discards notes that exist only locally.
    """
    refs = f"+{EVIDENCE_NOTES}*:{EVIDENCE_NOTES}*"
    options = ("--quiet", "--no-tags", "--prune")
    _git(repo, "fetch", *options, remote, refs, timeout=_FETCH_TIMEOUT_S)


def note_blobs(repo: Path, ref: str) -> dict[str, str]:
    """``{commit id: note blob id}`` for every commit with a note on ``ref``.

    Empty when the ref does not exist: git lists nothing for it.
    """
    listing = _git(repo, "notes", "--ref", ref, "list")
    pairs = (line.split() for line in listing.splitlines())
    return {pair[1]: pair[0] for pair in pairs if len(pair) == 2}


def checkout_reset(repo: Path, branch: str, remote: str = "origin") -> None:
    """Hard-repoint the local ``branch`` (and worktree) at the remote-tracking tip.

    ``checkout -q -f -B`` in one primitive handles fast-forward, force-pushed
    origins, a diverged/corrupted clone, and a renamed default branch — and it
    updates both ``refs/heads/<branch>`` (read by ``branch_tip``) and the
    worktree (read by the scanners and doc routes).
    """
    _git(repo, "checkout", "-q", "-f", "-B", branch, f"{remote}/{branch}")


def first_parent_log(repo: Path, ref: str, path: str, *more: str) -> list[tuple[str, str]]:
    """``(short sha, YYYY-MM-DD)`` per first-parent commit of ``ref`` touching any path given.

    Oldest first — one point per mainline commit, so merge side-branch churn
    never appears in the series.
    """
    out = _git(
        repo, "log", "--reverse", "--first-parent", "--format=%h %cs", ref, "--", path, *more
    )
    pairs: list[tuple[str, str]] = []
    for line in out.splitlines():
        sha, _, date = line.partition(" ")
        if sha and date:
            pairs.append((sha, date))
    return pairs


def show_file(repo: Path, sha: str, path: str) -> str:
    """File content at a commit. Raises RepoAccessError when absent at that commit."""
    return _git(repo, "show", f"{sha}:{path}")


def _resolve_rename(path: str) -> str:
    """The *new* path from a numstat rename form.

    numstat renders renames as ``old => new`` or ``pre/{old => new}/post``;
    plain paths pass through unchanged.
    """
    if "{" in path and "}" in path and " => " in path:
        before, _, rest = path.partition("{")
        change, _, after = rest.partition("}")
        return before + change.split(" => ", 1)[1] + after
    if " => " in path:
        return path.split(" => ", 1)[1]
    return path


# One first-parent commit: its day (YYYY-MM-DD), its subject line, and
# ``(path, churn_lines)`` per file it changed.
CommitChange = tuple[str, str, list[tuple[str, int]]]


def first_parent_numstat(repo: Path, ref: str, max_commits: int) -> list[CommitChange]:
    """``(date, subject, [(path, churn_lines), ...])`` per first-parent commit.

    Newest first. Churn is ``added + deleted`` from ``--numstat``; binary
    files (``-`` counts) contribute 0 churn but keep their path. Renames
    (``-M``) count as the *new* path. The ``\\x01`` sentinel delimits commits
    so paths containing spaces parse safely; the subject is the rest of the
    sentinel line after the first tab. It is text a repo's author wrote:
    data, never an instruction, in whatever bytes they committed.
    """
    raw = _git_bytes(
        repo,
        "log",
        "--first-parent",
        f"-n{max_commits}",
        "--numstat",
        "-M",
        "--format=%x01%cs%x09%s",
        ref,
    )
    commits: list[CommitChange] = []
    # Decoded here, leniently, and split on newlines only: a subject may hold
    # bytes that are not UTF-8 and any other line separator, and must neither
    # fail the read nor start a line that reads as a file's churn.
    for line in raw.decode("utf-8", errors="replace").split("\n"):
        if line.startswith("\x01"):
            date, _, subject = line[1:].partition("\t")
            commits.append((date.strip(), subject.strip(), []))
            continue
        if not line or not commits:
            continue
        added, _, rest = line.partition("\t")
        deleted, _, path = rest.partition("\t")
        if not path:
            continue
        churn = (int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0)
        commits[-1][2].append((_resolve_rename(path), churn))
    return commits


def first_parent_commits(
    repo: Path, ref: str, path: str, limit: int | None = None
) -> list[tuple[str, str]]:
    """Full commit identity and committer timestamp, in mainline order.

    ``limit`` keeps the newest N commits touching ``path`` (still oldest first).
    """
    count = [f"-n{limit}"] if limit else []
    out = _git(
        repo,
        "log",
        "--first-parent",
        "--format=%H %cI",
        *count,
        "--end-of-options",
        ref,
        "--",
        path,
    )
    lines = reversed(out.splitlines())
    return [(line.split(" ", 1)[0], line.split(" ", 1)[1]) for line in lines]


def mainline_subjects(
    repo: Path, ref: str, limit: int = 0, mentions: str = ""
) -> list[tuple[str, str, str]]:
    """``(sha, YYYY-MM-DD, subject)`` of first-parent commits, newest first.

    ``limit`` keeps the newest N (0: all); ``mentions`` keeps commits whose
    message contains that fixed string.
    """
    options = [f"-n{limit}"] if limit else []
    if mentions:
        options += ["--fixed-strings", f"--grep={mentions}"]
    out = _git(
        repo,
        "log",
        "--first-parent",
        "--format=%H%x1f%cs%x1f%s",
        *options,
        "--end-of-options",
        ref,
    )
    rows = [line.split("\x1f", 2) for line in out.splitlines()]
    return [(row[0], row[1], row[2]) for row in rows if len(row) == 3]


def export_tree(repo: Path, sha: str, dest: Path, subdir: str = "") -> None:
    """Extract a commit's tree (or one subdirectory of it) into ``dest``.

    ``git archive`` reads the object database, so the checkout's worktree and
    index are never touched. With ``subdir`` the extracted paths keep that
    prefix. ``filter="data"`` refuses links and paths that leave ``dest``.
    The archive honours the repo's ``.gitattributes``: a path marked
    ``export-ignore`` is absent from the export.
    """
    command = ["git", "archive", "--format=tar", sha, *([subdir] if subdir else [])]
    try:
        archive = subprocess.run(
            command, cwd=repo, capture_output=True, check=True, timeout=_FETCH_TIMEOUT_S
        ).stdout
    except _GIT_FAILED as exc:
        raise _access_error(repo, ("archive", sha), exc) from exc
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(dest, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise RepoAccessError(f"cannot extract {sha} from {repo}: {exc}") from exc


def resolve_commit(repo: Path, ref: str) -> str:
    """Resolve a revision without allowing it to become a git option."""
    if not ref or len(ref) > 200 or ref.startswith("-") or any(c.isspace() for c in ref):
        raise RepoAccessError("invalid revision")
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip()


def tree_blobs(repo: Path, sha: str, *paths: str) -> list[tuple[str, str]]:
    """``(path, blob id)`` for each file listed at ``sha`` under ``paths``.

    A directory given with a trailing ``/`` lists its direct children only;
    subdirectories are skipped. NUL-delimited, so no file name is quoted.
    """
    listing = _git_bytes(repo, "ls-tree", "-z", sha, "--", *paths)
    blobs: list[tuple[str, str]] = []
    for record in listing.split(b"\0"):
        meta, tab, path = record.partition(b"\t")
        fields = meta.split()
        if tab and len(fields) == 3 and fields[1] == b"blob":
            blobs.append((path.decode("utf-8", "surrogateescape"), fields[2].decode("ascii")))
    return blobs


SYMLINK_MODE = "120000"


def tree_entries(repo: Path, sha: str, path: str) -> list[tuple[str, str, str, int]]:
    """``(path, mode, blob id, size)`` for each file listed at ``sha`` under ``path``.

    As ``tree_blobs`` lists them (a trailing ``/`` gives a directory's direct
    children), with what is known before any content is read: the size, and
    the mode, which tells a symbolic link (``SYMLINK_MODE``) from a file.
    """
    listing = _git_bytes(repo, "ls-tree", "-z", "-l", sha, "--", path)
    entries: list[tuple[str, str, str, int]] = []
    for record in listing.split(b"\0"):
        meta, tab, name = record.partition(b"\t")
        fields = meta.split()
        if tab and len(fields) == 4 and fields[1] == b"blob" and fields[3].isdigit():
            mode, oid = fields[0].decode("ascii"), fields[2].decode("ascii")
            entries.append((name.decode("utf-8", "surrogateescape"), mode, oid, int(fields[3])))
    return entries


def blobs_bytes(repo: Path, oids: Sequence[str]) -> dict[str, bytes]:
    """The raw content of several blobs by object id, read by one git process.

    The caller bounds what it asks for (``tree_entries`` gives each size).
    Raises RepoAccessError when an id is not one, or git does not return a blob for it.
    """
    wanted = list(dict.fromkeys(oids))
    if not all(_OBJECT_ID.fullmatch(oid) for oid in wanted):
        raise RepoAccessError("invalid object id")
    if not wanted:
        return {}
    out = _git_bytes(repo, "cat-file", "--batch", stdin="\n".join(wanted).encode("ascii") + b"\n")
    contents: dict[str, bytes] = {}
    at = 0
    for oid in wanted:
        # "<oid> blob <size>\n<content>\n", or "<oid> missing\n".
        end = out.find(b"\n", at)
        header = out[at:end].split() if end >= 0 else []
        if len(header) != 3 or header[1] != b"blob" or not header[2].isdigit():
            raise RepoAccessError(f"git cat-file returned no blob for {oid} in {repo}")
        size = int(header[2])
        contents[oid] = out[end + 1 : end + 1 + size]
        at = end + 1 + size + 1
    return contents


def blob_bytes(repo: Path, oid: str) -> bytes:
    """A blob's raw content by object id (as ``tree_blobs`` reports it)."""
    if not _OBJECT_ID.fullmatch(oid):
        raise RepoAccessError("invalid object id")
    return _git_bytes(repo, "cat-file", "blob", oid)


def blob_size(repo: Path, oid: str) -> int:
    """A blob's size in bytes, known before any of it is read."""
    if not _OBJECT_ID.fullmatch(oid):
        raise RepoAccessError("invalid object id")
    return int(_git(repo, "cat-file", "-s", oid).strip())


def tree_files(repo: Path, sha: str, prefix: str) -> list[str]:
    """Every file at ``sha`` under ``prefix``, however deep. NUL-delimited, so
    no file name is quoted: one that is not ASCII comes back as it is."""
    listing = _git_bytes(repo, "ls-tree", "-r", "-z", "--name-only", sha, "--", prefix)
    return [name.decode("utf-8", "surrogateescape") for name in listing.split(b"\0") if name]


def file_size(repo: Path, sha: str, path: str) -> int:
    return int(_git(repo, "cat-file", "-s", f"{sha}:{path}").strip())
