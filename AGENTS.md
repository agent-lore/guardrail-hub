# guardrail-hub — Agent Guide

guardrail-hub is the canonical home of the "diagrams as tests" architecture
guardrail kit, plus a local FastAPI dashboard that traces metrics, budgets, and
diagrams across every repo the kit is installed in (lithos, lithos-lens,
lithos-loom, influx, kc-agent, kc-sim, the two robot-companion monorepo
instances — and this repo itself).

Two jobs, two surfaces:

1. **Canonical kit + installer** — `kit/` is the one true copy of the toolkit.
   `guardrail-hub apply <repo>` ports it (prefilling `docs/architecture.toml`
   from the target's import-linter contracts); `--language cpp` ports to a C++
   project instead (quoted-`#include` graph, no compiler needed; Python-only
   views omitted/zeroed). `guardrail-hub drift` reports every registered
   repo's divergence from the canon (AST-normalized, so formatting/docstring
   differences don't count; it says how many files match in logic and are
   worded differently). `guardrail-hub upgrade --repo R` (or `--all`,
   with `--dry-run` to only say what would change) brings an installed kit up
   to the canon in the working copy: it replaces a kit file only when its
   logic is a state the canonical kit has had (`kit_history.json`), refuses
   one edited in the repo, deletes config keys the kit removed, and never
   commits, pushes or runs anything there. A file whose logic is already
   current is compared again by how it is written (comments, docstrings and
   where a literal is split, never the layout): worded as an earlier kit
   version worded it, it is replaced, so a kit change to a comment alone
   arrives; rewrapped by the repo's formatter, it is left alone; worded as no
   kit version worded it, it is kept and named, and `--refresh-text` replaces
   it. The repo's own import-order settings must leave the
   kit's imports where they are, or the next upgrade refuses the files they
   move as edited: a ruff target older than Python 3.11 moves `tomllib`, and
   so does an isort setting that reorders within a section. It also refuses a path with an
   uncommitted change (a deletion, an untracked or an ignored file included),
   one reached through a symbolic link, a config its text migration cannot
   edit exactly, a kit newer than its own, and a version marker that does
   not hold a kit version. Monorepos register one entry per
   kit instance via the config's `subdir` field.
2. **Dashboard** — `guardrail-hub serve` renders repo cards, budget
   traffic-lights, metric trends (the hub measures every mainline commit of
   each repo itself — see "Hub measurement" below), Mermaid diagrams, the
   drift panel, per-repo hotspots (mainline churn x current complexity, with
   the part of that churn that came from `fix` commits beside it), and
   the fleet-wide budget ledger (`/ledger` — every ratchet raise/lower mined
   from `architecture.toml` history; frequent raises mark weak ratchets), and
   the Attention page (`/attention`): findings new or worse in a 7/30/90/180-day
   window, exceptions needing a decision, fleet hotspots and long-standing
   offenders, ranked, each with a "Create task" action that files a Lithos
   task (see "Lithos tasks" below). The Decisions page (`/decisions`) looks
   back: what the completed finding tasks decided, per metric and per repo,
   and what became of each finding since (see "Decision outcomes" below).
   `guardrail-hub findings [--repo R]
   [--new] [--since 30d] [--json]` lists the same ranked findings in a
   terminal; it exits 3, naming each repo on stderr, when a repo is
   unmeasured, behind its newest commit, has a policy that cannot be
   applied, or has a history the hub is still measuring, so an incomplete
   answer never reads as a clean one. The same
   process serves a read-only MCP endpoint at `/mcp` for agents (see "MCP
   endpoint" below); the `guardrails` skill in `agent-skills/` is its guide.

## Done Criteria (all must be green)

```bash
make lint        # ruff check + format check (src/, tests/, scripts/)
make typecheck   # pyright standard mode (src/ + tests/)
make test        # unit tests (fixture git repos, never the real checkouts)
make check       # lint + typecheck + test — the definition of done
```

## Tooling

Identical to the sibling repos: uv (PEP 735 dev group, committed `uv.lock`),
hatchling, ruff (line 100, E/F/I/UP/B/SIM/RUF, E501 off, double quotes),
pyright standard, pytest (`pythonpath = ["."]`, strict config/markers),
import-linter (Foundation → Core → Entrypoints), Makefile targets
`install/fmt/lint/typecheck/test/coverage/check/run/diagrams/metrics-history/metrics-diff`.
The chart data tests use Node.js 22 (`make test`).
Python 3.12 only (pinned `<3.13` — the drift engine compares `ast.dump` output,
which must come from one interpreter generation).

## Configuration

The registry of monitored checkouts lives OUTSIDE this repo:
`$XDG_CONFIG_HOME/guardrail-hub/config.toml` (usually
`~/.config/guardrail-hub/`), overridable by `./config.toml` in the CWD
(gitignored) or `GUARDRAIL_HUB_CONFIG`. `config.example.toml` is the template.

**Managed checkouts**: with `[checkouts]` enabled the hub keeps its own
default-branch clones under `$XDG_DATA_HOME/guardrail-hub/checkouts/`
(cloned/fetched from each working copy's `origin`; one clone per checkout
path, shared by monorepo subdir entries) and the dashboard reads those — so
working copies parked on feature branches never distort the views. The
`checkouts` module resolves entry paths inside `RepoStore`; fetches happen on
serve startup (background) and the refresh routes, and fetch failures render
as badges (`fetch failed` / `fetched <ts>`), never 500s. CLI `drift` and
`apply` always target the working copies (the "have I finished porting?"
question). Absent `[checkouts]`, behaviour is unchanged: worktrees are read
directly.

**Hub measurement**: a metrics snapshot is a pure function of a commit's tree
and the analyzer version, so repos do not commit one (kit >= 1.7). With
`[measure]` enabled (the default for a config file) the hub exports each
mainline commit with `git archive`, runs the canonical kit's
`scripts/measure.py` over the export in a child process, and caches the
outcome under `$XDG_DATA_HOME/guardrail-hub/metrics/<repo>/<kit version>/` —
so every commit is a point, the whole history is measured by one analyzer, and
a kit upgrade re-measures it. The pass runs in the background on serve startup
and after each refresh: every repo's newest commit first, then each repo's
recent commits, then the rest of each history, newest first, so a kit release
leaves the fleet `current` within minutes. Until a repo's history is measured
its answer is not complete: a finding older than the oldest commit measured so
far reads as standing, and a dependency that reads as standing is not listed
at all. Every answer names such repos as `provisional` with the count still to
measure (`coverage.history_pending`), and `complete` is false while it names
one. A working copy parked off its default branch has its HEAD measured after
that repo's whole mainline, so its card waits for the last round. A commit the hub cannot measure for a reason
outside the commit (the analyzer times out on it) is tried again by every
pass and is not counted there: the count is what no pass has reached.
`guardrail-hub measure` runs the pass
in the foreground (`--pre-adoption` also measures commits from before the kit,
using today's `architecture.toml` for the component split only — its policy
and recorded outcomes are never attributed to the older commit, and views name
the commit the config came from). A commit the hub has not measured falls
back to the snapshot a kit < 1.7 repo committed there. `[measure] enabled =
false` restores the old behaviour: only committed snapshots are read.

**Lithos tasks**: with a `[lithos]` table (and a repo's `lithos_project`
slug) the Attention page can create a Lithos task for a finding, over the
Lithos MCP endpoint. It is the hub's only write to an outside service: a
confirm form, a same-origin POST, one open task per finding (recognised by
`metadata.guardrail_finding`), and a badge, never a 500, when Lithos is down.
Lithos refuses writes by unregistered agent ids, so the hub registers its
`[lithos] agent` id (name "Guardrail Hub", type `guardrail-hub`) in the
session of its first write, and again if Lithos reports it unknown; the id is
validated against Lithos's rule when the config loads. Give the hub an id of
its own: registering sets that id's name and type (and unarchives it), so a
reused agent's profile would be overwritten after each restart.

**MCP endpoint**: `guardrail-hub serve` also answers MCP at `/mcp`
(streamable HTTP, stateless, no authentication, same bind address as the
dashboard). It keeps no stream open: a client's `subscriptions/listen` is
refused, because the hub never notifies and the web server will not stop
while a request is open. Its tools only read: they group findings into clusters (one file,
one decision), keep standing findings within 25% of their threshold out of the
work queue, and return bounded pages. What the cycle and private-reach
ratchets in `[budgets]` count is in
the queue too, one finding per thing to decide: each import cycle (a cluster
of its own, with the imports that tie it) and each module whose private names
other modules or tests use (in that module's file cluster). Those have no
threshold and take no exception file, so they are a separate question from the
same file's size findings: a task draft covers only findings that take the
same kind of answer, and a task filed for one kind never settles the other.
A cycle is a group whose members all reach each other, which can hold several
loops: the imports listed are candidates, and removing one may leave a smaller
cycle. Every answer names the commit it
describes; when Lithos cannot be asked, task and decision fields are `null`
with `lithos.state` saying why, never empty. An agent files a task itself from
the draft `get_finding` returns, which covers every such finding in the file
still to decide (`metadata.guardrail_covers`), and records a decision by completing
that task: the hub reads the newest completed task per finding back as
`prior_decision`, and a cluster whose open findings are all decided leaves the
work queue until one of them grows again. A decision to refactor (the
outcome's first line, `decision: refactor`) must also show: if nothing its
task decided has got smaller or gone 14 days after the task was completed
(`[lithos] refactor_grace_days` changes the 14),
the decision is `not_landed` and the cluster returns to the queue. While the hub's history reaches back
to a decision, the measurements alone say whether the finding grew since.
Beyond it the hub has only the value the task recorded
(`metadata.guardrail_values`, written with the draft): a finding that still
measures exactly that stands, and any other is `unverified` and stays in the
queue. The queue pages by a cursor into the ranking, never by offset, so a
decision recorded between pages skips nothing. A tool refuses with `ToolError`,
whose message reaches the agent; any other exception reaches it as a bare
"Error executing tool".

**Decision outcomes**: the Decisions page and the `decision_outcomes` tool
count every finding a completed Lithos task decided: refactor, accept, policy
or leave by metric and by repo, with `unreadable` for an outcome whose first
line names no decision (counted, never dropped). Each is compared with what
the hub measures now (resolved, smaller, stands, grew, lapsed, not landed,
unverified, superseded by a later task, or unknown where the repo is not
measured), and placed by how far over its threshold it was when the task was filed: by the
hub's history, else by what the task records, which for a refactor is what the
change left and so is not used.
The comparison is with the whole of the history the hub keeps, never a
window's findings, and "smaller" is the value now against the last one
measured before the task was filed, not a dip on the way. An
outcome line `alert: useful | justified | unhelpful` is counted too. The view
is evidence for a person's policy decision: a metric whose findings mostly end
in accept or leave has a threshold worth a look. Nothing reads these counts
to change a threshold, a gate or a budget, and nothing may.

**Test coverage**: the hub never runs a repo's tests, so it knows what they
cover only where the repo's CI says so. A repo that opts in attaches
per-function counts to each mainline commit as a git note under
`refs/notes/guardrail/` (the kit's `scripts/coverage_evidence.py publish`;
this repo's CI does it from `make coverage`). Nothing is committed to the
tree. A C++ project publishes the same evidence from an lcov tracefile of a
coverage build: the kit cuts its lines into functions by the spans its own
analyzer gives, so the names and first lines are the snapshot's. The evidence
can say which tests ran (`normalize --tests`), because a run that leaves a
suite out shows what only that suite reaches as not run. A managed
clone fetches those refs with the branch, and `get_cluster`
reports them as `test_coverage`: figures only for a file unchanged since the
commit the tests ran on, otherwise `stale`, `missing` or `unreported`, which
all mean unknown. A module of several files (a C++ source and its header) is
looked up file by file, and a function in the file it is written in.
`fleet_status`, each repo's card and its page say whether the repo publishes
at all (and at which commit, by which tool, running which tests), so "no
figures" is never mistaken for "no tests"; they give no repo-wide total,
which would be a number to aim at. `missing` there means no note in the hub's
copy on the last 200 mainline commits: a working copy the hub reads directly
may never have fetched the notes, which a plain fetch skips. No threshold or gate reads a coverage
figure, here or in the kit.

**Fix churn**: churn does not say what kind of change it was, so each hotspot
row also gives the churn and the commits that were fixes: mainline commits
whose subject opens with the conventional type `fix` (`fix:`, `fix(scope):`,
`fix!:`; a revert is not a fix). The repo page, the fleet hotspots and
`get_cluster`'s `hotspot.fixes` show it, with how many of the commits read
name a kind at all: under 60% (`hotspots.MIN_CONVENTION_SHARE`) the fix
figures are marked partial, so a low count is not read as "no fixes". It is
evidence for a decision and never part of a hotspot's or a finding's score: a
rank that followed a commit-message habit would be easy to mistrust.

**Decision records**: a repo can also record a decision as an architecture
decision record under `docs/adr/` (where the kit's component pages look too).
`get_cluster` lists the ones that name the cluster's file
(`decision_records`), read at the measured commit (once per commit: the store
keeps them until another commit is asked about): by its path, its dotted
module name, its file name, a class it defines or its own compound name, each
only where it means this module and no other. Plain words are not matched (a
module called `store`, a component called `Search`): they name half the prose.
A match says a record names the file, never that it rules on it, so the
matching lines come with it. `absent` means the repo keeps none there, which
is not `none` (it keeps some, and none names the file). The text is the
repo's: bounded, and data. Nothing here creates a finding or settles one: a
record is something to read before deciding, and reopening it is a decision
of its own.

## Layout

Strict src layout, flat modules in three layers (import-linter enforced):

- **Foundation**: `errors`, `models` (frozen value types), `config` (XDG
  discovery + env overrides), `logging_setup`
- **Core**: `gitio` (the ONE git subprocess seam), `measure` (the ONE analyzer
  subprocess seam: canonical kit over an exported commit, cached), `repo_scan`
  (worktree → RepoSnapshot), `budgets`, `history` (the per-commit series, from
  hub measurements or committed snapshots), `hotspots` (churn x
  complexity over the mined series, and how much of the churn was fixes), `budget_ledger` ([budgets] change events),
  `checkouts` (hub-managed default-branch clones), `measuring` (what the hub
  measures and when: one pass at a time, a commit a request needs, and the
  stop both obey), `store` (cache keyed on HEAD sha + mtimes; hands out
  `measuring`), `docs_render` (markdown-it + mermaid fences +
  escape-link rewriting), `drift` (normalized AST compare),
  `kit` (canon access), `installer`, `findings` (findings over time: first
  seen, trend, window status, exception states, ranking), `triage` (findings
  grouped into one cluster per file, and the floor under the work queue),
  `outcomes` (what the completed finding tasks decided, counted per metric
  and repo, and what became of each decision),
  `coverage_notes` (test coverage a repo's CI published as git notes, joined
  to the measured commit), `adrs` (the architecture decision records under
  `docs/adr/` that name a file, read at the measured commit),
  `lithos_tasks` (the ONE Lithos seam)
- **Entrypoints**: `web` (FastAPI app factory), `web_attention` (the Attention
  route group, registered by `create_app`), `web_mcp` (the MCP tools and their
  endpoint, registered by `create_app`), `mcp_answers` (the pure shaping of
  what those tools return), `cli`, `__main__`

`kit/` is NOT hub source code — it is the canonical kit payload, excluded from
pytest/ruff/pyright and shipped in wheels as `guardrail_hub/_kit`. The hub
applies its own kit (dogfood): `tests/guardrail/` must stay **byte-identical**
to `kit/` (`tests/test_kit_dogfood.py`) — edit the canon in `kit/`, re-copy,
never patch the applied files.

## Rules for changes

1. **Kit changes happen in `kit/`**, get a `kit/VERSION` bump, must keep
   `kit/manifest.toml` in closure (`tests/test_kit_manifest.py`), and are
   re-applied to `tests/guardrail/` so the dogfood byte-identity test passes.
   Then `make kit-history` records the new state, so `upgrade` recognises a
   repo on this kit version later (`tests/test_upgrade.py` fails until it is
   run and committed, and also checks every kit state the mainline released).
   A change to a comment or a docstring alone is a state to record as well:
   the history keeps each file's logic and its wording. A kit version that changes what `architecture.toml`
   may contain adds a step to `upgrade.MIGRATIONS`.
2. **All git access goes through `gitio`, the analyzer child process
   through `measure`, and Lithos through `lithos_tasks`** — no `subprocess`
   or outside-service client elsewhere. The analyzer is always the
   hub's own canonical kit and never imports a monitored repo's code.
3. **The web layer never reads repos directly** — everything via `RepoStore`.
4. **Repo-side problems are badges, not exceptions**: a missing/dirty/broken
   checkout must render, never 500. `RepoStatus.error` carries the story.
5. **Every file-serving route is containment-checked**
   (`docs_render.contained`) — links inside repo markdown are data, not trust.
6. **Tests never touch the real registered repos**; fixtures build tiny git
   repos in tmp dirs (`tests/conftest.py::make_repo`).
7. Timestamps/randomness stay out of generated artifacts (the kit's
   determinism contract applies to the hub's own docs/generated/ too).
8. **Kit code fits an 88-column repo, and NEVER uses implicit string
   concatenation.** Three repos lint at 88 columns and an upgrade replaces
   kit files whole, so nothing in `kit/` may need a hand edit there: after
   an 88-column `ruff format`, no comment, docstring or string literal is
   over 88 columns (`tests/test_kit_portable.py`). The canon itself stays
   formatted at the hub's 100, which is why a split literal can sit on one
   line as `"a " + "b"`. Split a long string with explicit `+` between the
   pieces, never by juxtaposition: GitHub code quality flags that
   (especially inside lists, where it looks like a missing comma). A
   placeholder-less piece must be a plain string, not an `f`-string (ruff
   F541). The drift engine's `_FoldStringConcat` normalizes `+`-joined plain
   AND f-string pieces back to the canonical literal, so explicit `+` never
   shows as drift.
9. **A change under `agent-skills/plugins/<name>/` bumps that plugin's
   version** in its `.tessl-plugin/plugin.json`, in the same PR. The merge
   publishes the plugin at that version and the registry refuses one it
   already has; the `Review Agent Skills` job asks it on the pull request.

## Guardrail policy

Guardrails support maintainability and architectural quality. Passing the
metrics alone is not evidence of a good change.

- **Architectural invariants:** dependency restrictions and prohibited cycles
  express design decisions. Preserve them unless the PR explicitly revises the
  architecture and explains why.
- **Review thresholds:** file/function length, complexity, and dependency counts
  prompt design review. Do not split files, extract helpers, or add forwarding
  layers solely to satisfy a number. Refactor when the result is a deeper
  module: more behaviour behind a smaller interface, which callers and tests use without knowing what
  is inside. That can mean extracting a piece with its own name and its own
  reason to change. It can equally mean merging small modules that only make
  sense read together. A layer that only forwards, a function pulled out just to
  be tested, and a helper extracted for one caller are suspect. Imagine
  deleting the new piece: if its code would simply move back into its one
  caller, nothing was separated; if the complexity would reappear in several
  callers, it is earning its keep.

If there is no clean seam and separation would scatter related logic, increase
coupling, or reduce comprehensibility, keep the code together and accept the
finding: add **one file** under `docs/architecture-exceptions/` (metric,
target, reason, review, and a limit for numeric metrics) in the same PR,
explaining the affected code and why the design is clearer. One file per
exception means parallel PRs never edit the same lines. A module that passed a
threshold because shallow ones were merged into it is accepted the same way,
and the merge is the reason. Keep the acceptance proportionate; remove or
tighten exceptions after improvements. The thresholds only say "too big": no
threshold says "too scattered", so a change that adds modules, functions and
dependencies while moving no number is not an improvement. The PR comparison
shows it as context under "What this change adds" (new functions with one
caller, functions that only forward, modules with one importer, and the
helpers added for a function whose finding got smaller); that section never
blocks and none of its counts can be a budget.
`[policies]` makes this distinction executable: only invariants block generation.
The PR comparison measures the base and the head in the same job and enforces
what `[review]` enables: new or worsened over-threshold functions/modules, and
new cross-component dependencies (`enforce_new_edges`).
`[budgets]` holds ratchets: repository-wide counts that no per-entity check
covers (cycles, private reaches across seams), set to today's count and
lowered as it falls. Since kit 1.9.9 a repo can also ratchet the checks it
switches off in place: `type_ignores`, `lint_suppressions`, `no_cover_pragmas`
and `skipped_tests`, counted from comments and decorators (no tool is run).
They are opt-in, `review` by default, and never a finding: one suppression is
often right, and only the total says whether they are piling up. A module that spans several files is declared in
`[seams.modules]`, so the private names its files share are not counted as
reaches; never make an internal name public to move that count. **What `[review]` judges per function, module or dependency is not a
budget** (a count of those ignores the exception files, and every PR that
moved it would edit the same line): the kit removed those keys in 1.9.1, as it
removed the ceilings in 1.7.5, and says what to delete where one is declared.
Never silently bypass checks or automatically raise budgets. See
`docs/quality-guide.md` for configuration, comparison, and evidence contracts.

## Architecture guardrails & generated docs

`docs/generated/` holds generated views of this repo's code — produced by
`tests/guardrail/` (the dogfooded kit) and drift-checked in CI. Only views that
change when the architecture changes are committed (diagrams, component pages,
the index). The metrics snapshot is **not**: it is measured on demand
(`scripts/measure.py`), written locally to the self-ignoring `.guardrail/`, and
never added to `docs/generated/`.

- `make diagrams` regenerates everything; `make test` runs the same tests, so a
  test run rewrites `docs/generated/` as a side effect — commit if changed.
- The CI job `Diagram drift` fails when the committed files disagree with the
  code. Fix: `make diagrams`, commit. The same job measures the PR's base and
  head and runs the quality review; `make metrics-diff CHECK=1` is the local
  equivalent.
- `docs/architecture.toml` is the source of truth for components, tiers,
  domain scanning, and the accepted metric budgets; accepted findings live one
  per file in `docs/architecture-exceptions/`.
- `tests/guardrail/AGENTS.md` has the generator contracts.
- Since kit 1.9.10 the kit also holds one convention that is not about the
  code: at the repository root `AGENTS.md` holds the agent instructions and
  `CLAUDE.md` is the one line `@AGENTS.md`
  (`tests/guardrail/test_agent_instructions.py`). A repo that organises its
  instructions another way sets `[conventions] agent_instructions = false`.
