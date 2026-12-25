"""The hub's measuring pass: requests that arrive while one is running."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import commit_files, git, make_measurable_repo

from guardrail_hub import measure
from guardrail_hub.config import HubConfig, MeasureConfig, ServerConfig
from guardrail_hub.models import RepoEntry
from guardrail_hub.store import RepoStore


class LetsGoLate:
    """The lock a pass holds, with something done just before it lets go of
    it, and something just after."""

    def __init__(
        self, before_release: Callable[[], None], after_release: Callable[[], None] = lambda: None
    ) -> None:
        self._lock = threading.Lock()
        self._before_release = before_release
        self._after_release = after_release

    def acquire(self, blocking: bool = True) -> bool:
        return self._lock.acquire(blocking)

    def release(self) -> None:
        self._before_release()
        self._lock.release()
        self._after_release()


def test_a_request_that_arrives_as_a_pass_ends_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    entry = RepoEntry(name="mini", path=repo, family="test")
    cache = MeasureConfig(enabled=True, dir=tmp_path / "cache")
    store = RepoStore(HubConfig(repos=(entry,), server=ServerConfig(), measure=cache))
    late: list[tuple[str, int]] = []

    def a_refresh_fetched_one_more_commit() -> None:
        # The pass has done its work and still holds the lock: the request
        # finds it held, leaves its flag and goes.
        if not late:
            commit_files(repo, {"src/mini/core.py": "LATE = 1\n"}, "one more")
            late.append((git(repo, "rev-parse", "HEAD").strip(), store.measuring.backfill()))

    monkeypatch.setattr(store.measuring, "_pass", LetsGoLate(a_refresh_fetched_one_more_commit))

    store.measuring.backfill()

    ((new, measured_by_the_request),) = late
    assert measured_by_the_request == 0
    found = measure.load(cache.dir, entry, new)
    assert found is not None and found.status == "measured"
    assert store.findings_coverage(entry).current


def test_a_pass_over_one_repo_does_not_take_away_a_request_for_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours, _ = make_measurable_repo(tmp_path / "ours")
    theirs, _ = make_measurable_repo(tmp_path / "theirs")
    entries = (
        RepoEntry(name="ours", path=ours, family="test"),
        RepoEntry(name="theirs", path=theirs, family="test"),
    )
    cache = MeasureConfig(enabled=True, dir=tmp_path / "cache")
    store = RepoStore(HubConfig(repos=entries, server=ServerConfig(), measure=cache))
    late: list[str] = []
    asked: list[int] = []
    got_in: list[bool] = []

    def a_refresh_of_ours_fetched_one_more_commit() -> None:
        if not late:  # the pass still holds the lock: word is left, nothing more
            commit_files(ours, {"src/mini/core.py": "LATE = 1\n"}, "one more")
            late.append(git(ours, "rev-parse", "HEAD").strip())
            asked.append(store.measuring.backfill("ours"))

    def then_a_refresh_of_theirs_gets_in_first() -> None:
        # The lock is free, and the first pass has not looked for word yet.
        if len(asked) == 1 and not got_in:
            got_in.append(True)
            asked.append(store.measuring.backfill("theirs"))

    gap = LetsGoLate(
        a_refresh_of_ours_fetched_one_more_commit, then_a_refresh_of_theirs_gets_in_first
    )
    monkeypatch.setattr(store.measuring, "_pass", gap)

    store.measuring.backfill()

    assert asked[0] == 0
    found = measure.load(cache.dir, entries[0], late[0])
    assert found is not None and found.status == "measured"


class SlowToTakeIt:
    """The lock a pass holds, where the thread called ``late`` asks for a
    round while the first pass still holds it, and is then slow to take it."""

    def __init__(self, ask: Callable[[], object]) -> None:
        self._lock = threading.Lock()
        self._late = threading.Thread(target=ask, name="late")
        self._late_tries = 0
        self.late_is_waiting = threading.Event()
        self.first_is_done = threading.Event()

    def acquire(self, blocking: bool = True) -> bool:
        if threading.current_thread() is self._late:
            self._late_tries += 1
            if self._late_tries == 2:  # it left word, saw it was still there, and now stalls
                self.late_is_waiting.set()
                self.first_is_done.wait(timeout=10)
        return self._lock.acquire(blocking)

    def release(self) -> None:
        if not self._late.is_alive() and not self.late_is_waiting.is_set():
            self._late.start()
            self.late_is_waiting.wait(timeout=10)
        self._lock.release()

    def finish(self) -> None:
        self.first_is_done.set()
        self._late.join(timeout=10)


def test_a_caller_slow_to_take_the_lock_does_not_repeat_a_round_already_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_measurable_repo(tmp_path)
    entry = RepoEntry(name="mini", path=repo, family="test")
    cache = MeasureConfig(enabled=True, dir=tmp_path / "cache")
    store = RepoStore(HubConfig(repos=(entry,), server=ServerConfig(), measure=cache))
    walks: list[object] = []
    walk = measure.backfill

    def counted(*args: Any, **options: Any) -> int:
        walks.append(args)
        return walk(*args, **options)

    handoff = SlowToTakeIt(store.measuring.backfill)
    monkeypatch.setattr(measure, "backfill", counted)
    monkeypatch.setattr(store.measuring, "_pass", handoff)

    store.measuring.backfill()  # its own round, then the one the late caller asked for
    handoff.finish()

    # Two rounds, each walking the one repo's history to three depths. The late
    # caller found its round done and walked nothing more.
    assert handoff.late_is_waiting.is_set()
    assert len(walks) == 6
