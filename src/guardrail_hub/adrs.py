"""Architecture decision records that name a file, read at the measured commit.

A repo records "this was looked at and decided" in up to three places: an
exception file, a completed Lithos task, and a decision record under
``docs/adr/``. The hub shows the first two beside a file's findings. This
finds the third, so a finding does not reopen what a record settled just
because nobody thought to look.

A record is matched by what it names, strongest first:

- ``path``: the file's path, or the end of it (``lcma/edges.py``) where no
  other module's file ends the same way;
- ``module``: its dotted module name, alone or leading a longer name;
- ``file name``: the bare file name, where no other module's file has it;
- ``class``: a class the module defines, where the name is a compound
  (``EdgeStore``) and no other module defines one;
- ``name``: the module's own name, where it is a compound (``edge_store``)
  and no other module has it.

Plain words are left out on purpose. A module called ``store`` or a component
called ``Search`` is named by every second paragraph of prose, and a list of
records that all "match" tells nobody which to read. A match says a record
names the file, never that it rules on it: the lines are returned so the
reader can tell. The text is the repo's: bounded, and data.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from guardrail_hub import gitio
from guardrail_hub.models import RepoEntry

# Where the kit looks for them too (its component pages link the same files).
DIRECTORY = "docs/adr"
# A decision record is prose: one over this size is not read.
MAX_BYTES = 200_000
# The newest are read when a directory holds more: by the number a record's
# file name starts with, then by the name.
RECORDS_READ = 60
# All a commit's records together are kept in memory once read, so that is
# bounded too: the newest that fit are read.
LIBRARY_BYTES = 2_000_000
# A longer file name, or one with characters that do not print, is not quoted:
# the record is left unread, so every path returned is one `get_source` takes.
PATH_SHOWN = 200
RECORDS_SHOWN = 6
LINES_SHOWN = 5
LINE_SHOWN = 240
TITLE_SHOWN = 160
STATUS_SHOWN = 120
# How far into a record its status is looked for.
_STATUS_WITHIN = 30

Kind = Literal["path", "module", "file name", "class", "name"]
KINDS: tuple[Kind, ...] = ("path", "module", "file name", "class", "name")
_RANK = {kind: rank for rank, kind in enumerate(KINDS)}

State = Literal["found", "none", "absent", "unreadable"]

# A path, a dotted name or an identifier, as one token.
_TOKEN = re.compile(r"[\w./-]+")
# A compound class name (`EdgeStore`), which prose does not use as a word.
_COMPOUND_CLASS = re.compile(r"[A-Z]\w*[a-z][A-Z]\w*")
# The suffixes a C or C++ module is written in (the kit reads these as one module).
_CPP_SUFFIXES = (".h", ".hpp", ".c", ".cc", ".cpp")
_NUMBERED = re.compile(r"\d+")
_STATUS_LINE = re.compile(r"^[\s>*_-]*status[*_]*\s*:[*_\s]*(?P<status>\S.*)$", re.IGNORECASE)
_STATUS_HEADING = re.compile(r"^#+\s*status\s*$", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class Terms:
    """What a record has to name for it to be about one module's file."""

    paths: frozenset[str]
    others: frozenset[str]  # the files of every other module
    module: str
    modules: frozenset[str]  # every module of the repo: the longest one owns a dotted name
    file_names: frozenset[str]
    classes: frozenset[str]
    names: frozenset[str]
    depth: int  # the most parts any module name has

    def kind(self, token: str) -> Kind | None:
        """How ``token`` names the module (None: it does not)."""
        if "/" in token:
            return "path" if self._file(token) else None
        if token in self.file_names:
            return "file name"
        return self._dotted(token) if "." in token else self._word(token)

    def _file(self, written: str) -> bool:
        """Whether a written path is this module's file and cannot be another's.

        It is the file it fits best: the end of a path names no file where two
        end the same way (`api/config.py` under two packages), and a path with
        more in front is the longest file path it ends with.
        """
        mine = max((_fit(path, written) for path in self.paths), default=0)
        return mine > 0 and all(_fit(other, written) < mine for other in self.others)

    def _dotted(self, name: str) -> Kind | None:
        """A dotted name belongs to the longest module it starts with; one no
        module starts may lead with a class (`EdgeStore.upsert()`)."""
        if owner := self._owner(name):
            return "module" if owner == self.module and "." in owner else None
        return self._word(name.partition(".")[0])

    def _word(self, word: str) -> Kind | None:
        if word in self.classes:
            return "class"
        return "name" if word in self.names else None

    def _owner(self, dotted: str) -> str:
        """The longest module name ``dotted`` is, or starts with ("": none).

        No more parts are looked at than a module name can have: the text is
        the repo's, and a line can be one long run of dots.
        """
        parts = dotted.split(".", self.depth)[: self.depth]
        for end in range(len(parts), 0, -1):
            if (name := ".".join(parts[:end])) in self.modules:
                return name
        return ""


def _fit(path: str, written: str) -> int:
    """How much of a written path is the file at ``path`` (0: another file).

    The same path fits best, then its tail or it with more in front, by how
    many characters the two share.
    """
    if path == written:
        return len(path) + 1
    if path.endswith("/" + written):
        return len(written)
    return len(path) if written.endswith("/" + path) else 0


def _classes(tip: Mapping[str, Any]) -> dict[str, set[str]]:
    """The classes each module defines, as far as the measurement shows them
    (a class is seen through its methods)."""
    found: dict[str, set[str]] = {}
    for name, row in (tip.get("functions") or {}).items():
        module = row.get("module") if isinstance(row, Mapping) else None
        if not isinstance(module, str) or not str(name).startswith(module + "."):
            continue
        owner, dot, _ = str(name)[len(module) + 1 :].partition(".")
        if dot and _COMPOUND_CLASS.fullmatch(owner):
            found.setdefault(module, set()).add(owner)
    return found


def _file_name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _stem(path: str) -> str:
    return _file_name(path).rsplit(".", 1)[0]


def _beside(path: str, sources: Collection[str]) -> set[str]:
    """The C or C++ files of the commit that share ``path``'s stem: a source
    and the header beside it are one module."""
    if not path.endswith(_CPP_SUFFIXES):
        return set()
    stem = path.rpartition(".")[0]
    return {stem + suffix for suffix in _CPP_SUFFIXES}.intersection(sources)


def _listed(tip: Mapping[str, Any]) -> dict[str, set[str]]:
    """The files each module's functions list (a C++ function names its
    source and its headers)."""
    found: dict[str, set[str]] = {}
    for row in (tip.get("functions") or {}).values():
        if not isinstance(row, Mapping) or not isinstance(row.get("paths"), list):
            continue
        files = found.setdefault(str(row.get("module")), set())
        files.update(path for path in row["paths"] if isinstance(path, str))
    return found


def _module_files(tip: Mapping[str, Any], sources: Collection[str]) -> dict[str, set[str]]:
    """The files each module is written in at the commit: its path and what
    its functions list. A module no function lists files for (one that only
    declares constants) has the commit's own files of its stem, from
    ``sources``: what is there, never what could be."""
    listed = _listed(tip)
    found: dict[str, set[str]] = {}
    for module, row in (tip.get("modules") or {}).items():
        path = row.get("path") if isinstance(row, Mapping) else None
        if isinstance(path, str):
            found[str(module)] = {path} | (listed.get(str(module)) or _beside(path, sources))
    return found


def terms(
    tip: Mapping[str, Any], module: str, files: Sequence[str], sources: Collection[str] = ()
) -> Terms:
    """What names ``module`` (written in ``files``) and no other module of the
    repo. ``sources`` are the C and C++ files of the commit (``Library``)."""
    written = _module_files(tip, sources)
    files = sorted({*files, *written.pop(module, ())})
    elsewhere = sorted(set().union(*written.values()).difference(files))
    classes = _classes(tip)
    taken = set().union(*(names for owner, names in classes.items() if owner != module))
    file_names = set(map(_file_name, files)) - set(map(_file_name, elsewhere))
    stems = set(map(_stem, files)) - set(map(_stem, elsewhere))
    modules = frozenset(map(str, tip.get("modules") or {}))
    return Terms(
        paths=frozenset(files),
        others=frozenset(elsewhere),
        module=module,
        modules=modules,
        depth=max((name.count(".") + 1 for name in modules), default=0),
        # __init__.py and its like name a package by position, not by name.
        file_names=frozenset(name for name in file_names if not name.startswith("__")),
        classes=frozenset(classes.get(module, set()) - taken),
        # A compound identifier (`edge_store`), which prose does not use as a word.
        names=frozenset(stem for stem in stems if "_" in stem.strip("_")),
    )


@dataclass(frozen=True)
class Mention:
    line: int  # 1-based, in the record
    kind: Kind
    text: str


@dataclass(frozen=True)
class Record:
    """One decision record that names the module, and where."""

    path: str  # relative to the kit instance, as `get_source` takes it
    title: str
    status: str  # "" where the record states none
    matched: Mapping[Kind, int]  # lines per kind of mention, strongest first
    mentions: tuple[Mention, ...]  # the strongest LINES_SHOWN, in reading order
    more_lines: int = 0
    in_title: bool = False  # the record's own title names the module

    @property
    def strength(self) -> tuple[bool, int, int, str]:
        """Sorts the records most worth reading first: one whose title names
        the module is about it, then by how surely and how often it is named."""
        strongest = _RANK[next(iter(self.matched))]
        return not self.in_title, strongest, -sum(self.matched.values()), self.path


@dataclass(frozen=True)
class Records:
    """The decision records that name one module, as of one commit.

    ``absent``: the repo keeps none where the hub looks. ``none``: it keeps
    some, and none names the module (one may still bear on it in other
    words). ``unreadable``: the repo could not be read, with git's reason.
    """

    state: State
    records: tuple[Record, ...] = ()
    more: int = 0  # records that name it and are not listed
    read: int = 0
    unread: int = 0  # records the hub would not read (see ``read``)
    error: str = ""


def _shown(text: str, limit: int) -> str:
    """One line of a repo's text, as the hub quotes it: flat, and no longer than ``limit``."""
    flat = " ".join(_CONTROL.sub(" ", text).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _title_line(lines: Sequence[str]) -> int:
    """The 1-based line of the record's title (0: it has none)."""
    return next((at for at, line in enumerate(lines, 1) if line.startswith("# ")), 0)


def status_of(lines: Sequence[str]) -> str:
    """The status a record states near its top: ``status: accepted`` in front
    matter, ``- **Status:** Accepted``, or the line under a ``## Status`` heading."""
    head = lines[:_STATUS_WITHIN]
    for at, line in enumerate(head):
        if found := _STATUS_LINE.match(line):
            return _shown(found["status"].strip("*_ "), STATUS_SHOWN)
        if _STATUS_HEADING.match(line):
            below = next((text for text in head[at + 1 :] if text.strip()), "")
            return _shown(below, STATUS_SHOWN)
    return ""


def _words(line: str) -> Iterator[tuple[str, int]]:
    """What a line could name a module by, and where in the line each starts
    (it ends its own length later): its paths whole, and every other run of
    name characters (`EdgeStore-backed` is `EdgeStore` and `backed`)."""
    for found in _TOKEN.finditer(line):
        token, at = found[0], found.start()
        if "/" in token:
            yield token.strip("./-"), at + len(token) - len(token.lstrip("./-"))
            continue
        for part in token.split("-"):
            yield part.strip("."), at + len(part) - len(part.lstrip("."))
            at += len(part) + 1


def _line_hit(line: str, wanted: Terms) -> tuple[Kind, int, int] | None:
    """The strongest way ``line`` names the module, and where it first does:
    the kind, and the start and end of what names it."""
    hits: list[tuple[Kind, int, int]] = [
        (kind, at, at + len(word)) for word, at in _words(line) if (kind := wanted.kind(word))
    ]
    return min(hits, key=lambda hit: (_RANK[hit[0]], hit[1]), default=None)


def _excerpt(line: str, at: int, end: int, limit: int) -> str:
    """A line as the hub quotes it, cut so that what matched (``at`` to
    ``end``) is in it.

    A match is quoted so the reader can tell a passing mention from a
    decision, which a cut that stops short of it cannot show. Where the match
    alone is longer than the quote (a link to a file), its end is kept: a
    path is told by its last parts.
    """
    if end < limit:
        return _shown(line, limit)
    room = limit - 2  # an ellipsis in front, and one behind where the line goes on
    start = max(at - limit // 3, end - room)
    space = line.find(" ", start, at)
    return "…" + _shown(line[start if space < 0 else space + 1 :], limit - 1)


def read_record(path: str, text: str, wanted: Terms) -> Record | None:
    """The record at ``path`` if it names the module (None: it does not)."""
    lines = text.splitlines()
    hits: list[tuple[int, Kind, int, int]] = [
        (at, *hit) for at, line in enumerate(lines, 1) if (hit := _line_hit(line, wanted))
    ]
    if not hits:
        return None
    counts = Counter(kind for _, kind, *_ in hits)
    strongest = sorted(hits, key=lambda hit: (_RANK[hit[1]], hit[0]))[:LINES_SHOWN]
    titled = _title_line(lines)
    title = lines[titled - 1][2:] if titled else path.rsplit("/", 1)[-1]
    return Record(
        path=path,
        title=_shown(title, TITLE_SHOWN),
        status=status_of(lines),
        matched={kind: counts[kind] for kind in KINDS if counts[kind]},
        mentions=tuple(
            Mention(at, kind, _excerpt(lines[at - 1], start, end, LINE_SHOWN))
            for at, kind, start, end in sorted(strongest)
        ),
        more_lines=len(hits) - len(strongest),
        in_title=any(at == titled for at, *_ in hits),
    )


@dataclass(frozen=True)
class Library:
    """A repo's decision records as of one commit: a function of that commit,
    so it can be kept for as long as the commit is the one asked about."""

    texts: Mapping[str, str]  # by path in the kit instance, as `get_source` takes it
    unread: int = 0
    # The C and C++ files of the commit, by the same paths: which header is
    # beside which source is asked of the commit, not guessed.
    sources: frozenset[str] = frozenset()


def select(library: Library, wanted: Terms) -> Records:
    """The records of ``library`` that name the module, strongest first."""
    if not library.texts and not library.unread:
        return Records("absent")
    read = (read_record(path, text, wanted) for path, text in library.texts.items())
    named = sorted((record for record in read if record), key=lambda record: record.strength)
    return Records(
        "found" if named else "none",
        records=tuple(named[:RECORDS_SHOWN]),
        more=max(0, len(named) - RECORDS_SHOWN),
        read=len(library.texts),
        unread=library.unread,
    )


def _age(path: str) -> tuple[bool, int, str]:
    """Sorts records oldest first: `9-a.md` before `10-b.md`, and a name with
    no number before any that has one."""
    numbered = _NUMBERED.match(path.rsplit("/", 1)[-1])
    return numbered is not None, int(numbered[0]) if numbered else 0, path


def _quotable(path: str) -> bool:
    """Whether a file name can be handed on as it is. One that is not UTF-8
    reaches here with characters no answer can carry, and one with a newline
    in it would not read as one path."""
    return len(path) <= PATH_SHOWN and path.isprintable()


def _chosen(records: Sequence[tuple[str, str, str, int]]) -> list[tuple[str, str]]:
    """Which of a directory's records are read, oldest first, as ``(path, blob id)``.

    ``records`` are ``(path, mode, blob id, size)``. Not read: one over
    ``MAX_BYTES``, a symbolic link (its content is a path, not a record), a
    name that is not ``_quotable``, and all but the newest ``RECORDS_READ``
    that fit in ``LIBRARY_BYTES`` together.
    """
    readable = [
        (path, oid, size)
        for path, mode, oid, size in records
        if mode != gitio.SYMLINK_MODE and size <= MAX_BYTES and _quotable(path)
    ]
    newest = sorted(readable, key=lambda record: _age(record[0]))[-RECORDS_READ:]
    fitting, room = [], LIBRARY_BYTES
    for path, oid, size in reversed(newest):
        if size <= room:
            fitting.append((path, oid))
            room -= size
    return fitting[::-1]


def read(entry: RepoEntry, sha: str) -> Library:
    """The repo's decision records at ``sha``: Markdown files directly under
    ``DIRECTORY`` of the kit instance. Raises RepoAccessError.

    Those ``_chosen`` leaves out are counted as unread, and so is one that
    is not UTF-8: `get_source` refuses such a file, so a record listed from
    one would be a path nobody can open.
    """
    prefix = f"{entry.subdir.strip('/')}/" if entry.subdir else ""
    listed = gitio.tree_entries(entry.path, sha, f"{prefix}{DIRECTORY}/")
    records = [row for row in listed if row[0].endswith(".md")]
    chosen = _chosen(records)
    contents = gitio.blobs_bytes(entry.path, [oid for _, oid in chosen])
    texts = {}
    for path, oid in chosen:
        try:
            texts[path.removeprefix(prefix)] = contents[oid].decode("utf-8")
        except UnicodeDecodeError:
            continue
    files = gitio.tree_files(entry.path, sha, prefix or ".")
    sources = frozenset(path.removeprefix(prefix) for path in files if path.endswith(_CPP_SUFFIXES))
    return Library(texts, unread=len(records) - len(texts), sources=sources)


_NOTES: Mapping[State, str] = {
    "found": "Matched by what each record names, strongest first. A match says the record "
    + "names this file, not that it rules on it: read the record (`get_source` takes its "
    + "`path`) before relying on it. A record stays in force until it is revised, and "
    + "reopening one is a decision of its own, never a side effect of a finding.",
    "none": "The repo keeps decision records and none names this file, its module or a "
    + "class it defines. One may still bear on it in other words.",
    "absent": "The repo keeps no decision records where the hub looks, so none was read.",
    "unreadable": "The decision records could not be read.",
}


def payload(found: Records) -> dict[str, Any]:
    """What `get_cluster` says about the decision records that name a file.

    Titles, statuses and lines are the repo's own text: data for the reader,
    cut to size here and never interpreted.
    """
    note = _NOTES[found.state]
    if found.unread:
        note += f" {found.unread} left unread: too large, too many (the newest are read), a"
        note += " symbolic link, not UTF-8 text, or under a file name the hub does not quote."
    return {
        "state": found.state,
        "directory": f"{DIRECTORY}/",
        "note": note,
        **({"error": found.error} if found.error else {}),
        "read": found.read,
        "records": [
            {
                "path": record.path,
                "title": record.title,
                "status": record.status or None,
                "in_title": record.in_title,
                "matched": dict(record.matched),
                "lines": [
                    {"line": m.line, "kind": m.kind, "text": m.text} for m in record.mentions
                ],
                "more_lines": record.more_lines,
            }
            for record in found.records
        ],
        "more": found.more,
    }
