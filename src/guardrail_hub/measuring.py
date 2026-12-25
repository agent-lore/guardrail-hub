"""The hub's measuring: which commits are measured, in what order, and stopping.

``measure`` measures one commit and walks one repo's history. This module
decides what the whole hub measures and when: one pass at a time over every
registered repo, newest commits of each first; a commit a request needs now,
measured outside any pass; and a stop that both obey, so the process can end
without leaving an analyzer or an exported tree behind.

It knows nothing of what is kept from a measurement. Whoever builds it is
told, through ``landed``, each time one lands.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping

from guardrail_hub import gitio, measure
from guardrail_hub.config import MeasureConfig
from guardrail_hub.models import Measurement, RepoEntry

logger = logging.getLogger(__name__)

# How deep the measuring pass goes in every repo before it takes any one
# repo's whole history. A new kit version empties the cache, and the fleet has
# some 1,500 commits to measure at about 20 a minute: taken a repo at a time,
# the last repo stays unmeasured for an hour. So first each repo's newest
# commit, which is all "current" needs, then about as many commits as the
# busiest repo makes in the default findings window, so that what is new or
# worse there is settled everywhere before the deep history starts. The whole
# of each history follows as the last round.
_SOONEST = (1, 60)

# What a pass or a caller hears per commit: the repo, the sha, and "measured"
# or the reason it could not be.
Heard = Callable[[str, str, str], None]


class Measuring:
    """Every measurement the hub makes, one pass at a time, and their stop."""

    def __init__(
        self,
        config: MeasureConfig,
        entries: Mapping[str, RepoEntry],
        landed: Callable[[str, Measurement], None],
    ) -> None:
        self._config = config
        self._entries = entries
        self._landed = landed
        # One pass runs at a time: it is CPU-bound analysis.
        self._pass = threading.Lock()
        self._wanted = threading.Event()
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._asked_for = 0  # measurements a request is waiting on, outside any pass

    @property
    def enabled(self) -> bool:
        """Whether the hub measures at all. Where it does not, a pass measures
        nothing and views read only the snapshots repos committed."""
        return self._config.enabled

    def measurement(self, entry: RepoEntry, sha: str) -> Measurement | None:
        """The hub's full measurement of ``sha``, measuring it now if need be.

        A failed measurement is returned as such (it carries the reason);
        None means the hub does not measure at all, so callers fall back to
        the snapshot the repo committed.
        """
        if not self.enabled:
            return None
        found = measure.load(self._config.dir, entry, sha)
        if found is None:
            # Under the lock ``stop`` reads the count with: a measurement is
            # either counted before a stop is answered or refused after it.
            with self._lock:
                if self._stopping.is_set():
                    return Measurement(sha=sha, status="failed", error="the hub is stopping")
                self._asked_for += 1
            try:
                found = measure.measure(
                    self._config.dir, entry, sha, should_stop=self._stopping.is_set
                )
            finally:
                with self._lock:
                    self._asked_for -= 1
            self._landed(entry.name, found)
        return found

    def backfill(
        self,
        name: str | None = None,
        *,
        pre_adoption: bool = False,
        force: bool = False,
        on_result: Heard | None = None,
    ) -> int:
        """Measure every mainline commit not yet measured — one repo, or all.

        Returns how many commits this call measured. One pass runs at a time:
        a call that finds a pass already running does not wait for it. It
        leaves word, and that pass goes round again (all repos, plain options)
        before it ends — so any number of refresh clicks costs one waiting
        thread, not one each. A call that left word and then finds the pass
        gone takes that round itself: nobody else would.
        A plain pass goes round as soon as the repo it is in is done, so newly
        fetched commits do not wait behind the rest of the fleet's history.
        Stops early after ``stop()``. Nothing a repo does can raise out of
        here: an unmeasurable commit is a cached failure the views render as a
        gap. ``on_result`` hears ``(repo, sha, outcome)`` per commit, where
        outcome is ``"measured"`` or the failure reason.
        """
        if not self.enabled or self._stopping.is_set():
            return 0
        done = 0
        # This call's own round, if no pass is running. If one is, the call
        # cannot wait: it leaves word, and whoever has the lock goes round.
        if self._pass.acquire(blocking=False):
            try:
                names = list(self._entries) if name is None else [name]
                done += self._one_pass(names, pre_adoption, force, on_result)
            finally:
                self._pass.release()
        else:
            self._wanted.set()
        # Then every round asked for meanwhile, by anyone. Word is left before
        # the lock is tried again, and looked for only once the lock is let go
        # of: a request that finds the lock held has left word before that
        # look, and one that comes after it finds the lock free. Neither is
        # lost, and only a round over every repo takes the word away.
        while self._wanted.is_set() and not self._stopping.is_set():
            if not self._pass.acquire(blocking=False):
                break
            try:
                # Looked for again now the lock is held: a caller that was
                # slow to take it may find another has done the round since.
                if self._wanted.is_set():
                    self._wanted.clear()
                    done += self._one_pass(list(self._entries), False, False, on_result)
            finally:
                self._pass.release()
        return done

    def _one_pass(
        self, names: list[str], pre_adoption: bool, force: bool, on_result: Heard | None
    ) -> int:
        """Measure what ``names`` lack: across the repos first, to the depths
        of ``_SOONEST``, and only then down each history.

        Each round goes over the commits of the one before, so the pass keeps
        what it has tried per repo and tries nothing twice: a forced pass
        measures each commit once, and so does one that meets a commit it
        cannot measure. A plain pass gives way, between repos, to a request
        that arrived meanwhile (a refresh that fetched new commits): the
        caller starts again from the newest commits, which costs only
        re-reading what is cached. A pass with options runs to its end,
        since starting it again would repeat its work.
        """
        plain = not (pre_adoption or force)
        tried: dict[str, set[str]] = {name: set() for name in names}
        done = 0
        for depth in (*_SOONEST, None):
            for name in names:
                if plain and self._wanted.is_set():
                    return done
                done += self._backfill_repo(
                    name, pre_adoption, force, on_result, depth, tried[name]
                )
        return done

    def _backfill_repo(
        self,
        name: str,
        pre_adoption: bool,
        force: bool,
        on_result: Heard | None,
        depth: int | None,
        tried: set[str],
    ) -> int:
        """Measure what is missing among one repo's newest ``depth`` mainline
        commits (None: as far back as the hub measures), leaving out the
        commits in ``tried`` and adding to it each one this call tries."""
        entry = self._entries.get(name)
        if entry is None or self._stopping.is_set():
            return 0

        def landed(result: Measurement) -> None:
            tried.add(result.sha)
            self._landed(name, result)
            if on_result is not None:
                on_result(name, result.sha, result.error or result.status)

        try:
            done = measure.backfill(
                self._config.dir,
                entry,
                gitio.mainline_tip(entry.path, entry.default_branch),
                limit=min(depth or self._config.max_commits, self._config.max_commits),
                pre_adoption=pre_adoption,
                force=force,
                skip=tried,
                on_result=landed,
                should_stop=self._stopping.is_set,
            )
            if depth is None:
                done += self._measure_parked_head(entry, tried, landed)
            return done
        except Exception:  # a background pass must outlive any one repo's surprise
            logger.exception("measuring %s failed", name)
            return 0

    def _measure_parked_head(
        self, entry: RepoEntry, tried: set[str], landed: Callable[[Measurement], None]
    ) -> int:
        """Measure the checkout's HEAD where the mainline walk did not (1 if so).

        A worktree parked off the default branch: its HEAD is what the repo
        card shows, and the walk never reaches it. Only once the whole
        mainline has been walked: a HEAD that is on it is the walk's to
        measure (with the options of the pass, which this does not apply),
        and no repo's parked HEAD is worth another repo's newest commit.
        """
        cache = self._config.dir
        head = gitio.head_sha(entry.path)
        if head in tried or measure.load(cache, entry, head) is not None:
            return 0
        if self._stopping.is_set():
            return 0
        landed(measure.measure(cache, entry, head, should_stop=self._stopping.is_set))
        return 1

    def stop(self) -> bool:
        """Ask every running measurement (a pass, or one a request asked for)
        to abandon its commit and return; says whether none is running now.

        Each ends its analyzer and removes the tree it exported on the way
        out, which a process that exits before it leaves behind: ask again
        until this is true. Never waits, so it is safe on an event loop.
        """
        self._stopping.set()
        with self._lock:
            if self._asked_for:
                return False
        if not self._pass.acquire(blocking=False):
            return False
        self._pass.release()
        return True
