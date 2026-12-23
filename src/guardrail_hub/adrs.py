"""Architecture decision records that name a file, read at the measured commit.

A repo records "this was looked at and decided" in up to three places: an
exception file, a completed Lithos task, and a decision record under
``docs/adr/``. The hub shows the first two beside a file's findings. This
finds the third, so a finding does not reopen what a record settled just
because nobody thought to look.

A record is matched by what it names, strongest first:

- ``path``: the file's path, or the end of it (``lcma/edges.py``);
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
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from guardrail_hub import gitio
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.models import RepoEntry

# Where the kit looks for them too (its component pages link the same files).
DIRECTORY = "docs/adr"
# A decision record is prose: one over this size is not read.
MAX_BYTES = 200_000
# The newest (by file name) are read when a directory holds more.
RECORDS_READ = 60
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
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
# A compound class name (`EdgeStore`), which prose does not use as a word.
_COMPOUND_CLASS = re.compile(r"[a-z][A-Z]")
_STATUS_LINE = re.compile(r"^[\s>*_-]*status[*_]*\s*:[*_\s]*(?P<status>\S.*)$", re.IGNORECASE)
_STATUS_HEADING = re.compile(r"^#+\s*status\s*$", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class Terms:
    """What a record has to name for it to be about one module's file."""

    paths: frozenset[str]
    module: str
    modules: frozenset[str]  # every module of the repo: the longest one owns a dotted name
    file_names: frozenset[str]
    classes: frozenset[str]
    names: frozenset[str]

    def kind(self, token: str) -> Kind | None:
        """How ``token`` names the module (None: it does not)."""
        if "/" in token:
            return "path" if any(_same_file(path, token) for path in self.paths) else None
        if token in self.file_names:
            return "file name"
        return self._dotted(token) if "." in token else self._word(token)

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
        """The longest module name ``dotted`` is, or starts with ("": none)."""
        parts = dotted.split(".")
        for end in range(len(parts), 0, -1):
            if (name := ".".join(parts[:end])) in self.modules:
                return name
        return ""


def _same_file(path: str, token: str) -> bool:
    """Whether a written path is this file: the same, its tail, or it with more in front."""
    return path == token or path.endswith("/" + token) or token.endswith("/" + path)


def _classes(tip: Mapping[str, Any]) -> dict[str, set[str]]:
    """The classes each module defines, as far as the measurement shows them
    (a class is seen through its methods)."""
    found: dict[str, set[str]] = {}
    for name, row in (tip.get("functions") or {}).items():
        module = row.get("module") if isinstance(row, Mapping) else None
        if not isinstance(module, str) or not str(name).startswith(module + "."):
            continue
        owner, dot, _ = str(name)[len(module) + 1 :].partition(".")
        if dot and _IDENTIFIER.fullmatch(owner) and _COMPOUND_CLASS.search(owner):
            found.setdefault(module, set()).add(owner)
    return found


def _file_name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _stem(path: str) -> str:
    return _file_name(path).rsplit(".", 1)[0]


def _other_files(tip: Mapping[str, Any], module: str) -> list[str]:
    """The file of every other module in the repo."""
    rows = (tip.get("modules") or {}).items()
    paths = (row.get("path") for name, row in rows if name != module and isinstance(row, Mapping))
    return [path for path in paths if isinstance(path, str)]


def terms(tip: Mapping[str, Any], module: str, files: Sequence[str]) -> Terms:
    """What names ``module`` (written in ``files``) and no other module of the repo."""
    elsewhere = _other_files(tip, module)
    classes = _classes(tip)
    taken = set().union(*(names for owner, names in classes.items() if owner != module))
    file_names = set(map(_file_name, files)) - set(map(_file_name, elsewhere))
    stems = set(map(_stem, files)) - set(map(_stem, elsewhere))
    return Terms(
        paths=frozenset(files),
        module=module,
        modules=frozenset(map(str, tip.get("modules") or {})),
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
    unread: int = 0  # records over MAX_BYTES, or beyond RECORDS_READ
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


def _words(line: str) -> Iterator[str]:
    """What a line could name a module by: its paths whole, and every other
    run of name characters (`EdgeStore-backed` is `EdgeStore` and `backed`)."""
    for token in _TOKEN.findall(line):
        if "/" in token:
            yield token.strip("./-")
        else:
            yield from (part.strip(".") for part in token.split("-"))


def _line_kind(line: str, wanted: Terms) -> Kind | None:
    """The strongest way ``line`` names the module."""
    kinds: list[Kind] = [kind for word in _words(line) if (kind := wanted.kind(word))]
    return min(kinds, key=_RANK.__getitem__, default=None)


def read_record(path: str, text: str, wanted: Terms) -> Record | None:
    """The record at ``path`` if it names the module (None: it does not)."""
    lines = text.splitlines()
    hits: list[tuple[int, Kind]] = [
        (at, kind) for at, line in enumerate(lines, 1) if (kind := _line_kind(line, wanted))
    ]
    if not hits:
        return None
    counts = Counter(kind for _, kind in hits)
    strongest = sorted(hits, key=lambda hit: (_RANK[hit[1]], hit[0]))[:LINES_SHOWN]
    titled = _title_line(lines)
    title = lines[titled - 1][2:] if titled else path.rsplit("/", 1)[-1]
    return Record(
        path=path,
        title=_shown(title, TITLE_SHOWN),
        status=status_of(lines),
        matched={kind: counts[kind] for kind in KINDS if counts[kind]},
        mentions=tuple(
            Mention(at, kind, _shown(lines[at - 1], LINE_SHOWN)) for at, kind in sorted(strongest)
        ),
        more_lines=len(hits) - len(strongest),
        in_title=any(at == titled for at, _ in hits),
    )


def select(texts: Mapping[str, str], wanted: Terms, unread: int = 0) -> Records:
    """The records among ``texts`` (by path) that name the module, strongest first."""
    if not texts and not unread:
        return Records("absent")
    named = sorted(
        (record for path, text in texts.items() if (record := read_record(path, text, wanted))),
        key=lambda record: record.strength,
    )
    return Records(
        "found" if named else "none",
        records=tuple(named[:RECORDS_SHOWN]),
        more=max(0, len(named) - RECORDS_SHOWN),
        read=len(texts),
        unread=unread,
    )


def _texts(entry: RepoEntry, sha: str) -> tuple[dict[str, str], int]:
    """Each record's text at ``sha`` by its path in the kit instance, and how
    many were left unread."""
    prefix = f"{entry.subdir.strip('/')}/" if entry.subdir else ""
    listed = gitio.tree_blobs(entry.path, sha, f"{prefix}{DIRECTORY}/")
    records = sorted((path, oid) for path, oid in listed if path.endswith(".md"))
    texts: dict[str, str] = {}
    for path, oid in records[-RECORDS_READ:]:
        if gitio.blob_size(entry.path, oid) <= MAX_BYTES:
            content = gitio.blob_bytes(entry.path, oid)
            texts[path.removeprefix(prefix)] = content.decode("utf-8", "replace")
    return texts, len(records) - len(texts)


def mentioning(
    entry: RepoEntry, sha: str, tip: Mapping[str, Any], module: str, files: Sequence[str]
) -> Records:
    """The decision records at ``sha`` that name ``module``, written in ``files``.

    A repo that cannot be read gives ``unreadable`` with git's reason, never
    an exception: what the hub knows about the code does not depend on this.
    """
    try:
        texts, unread = _texts(entry, sha)
    except RepoAccessError as exc:
        return Records("unreadable", error=str(exc))
    return select(texts, terms(tip, module, files), unread)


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
        note += f" {found.unread} left unread (over {MAX_BYTES} bytes each, or"
        note += f" beyond the newest {RECORDS_READ})."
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
