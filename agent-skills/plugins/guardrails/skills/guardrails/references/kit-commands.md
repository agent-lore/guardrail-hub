# The vendored kit

Every participating repo carries the same kit. It needs no hub and no network, and it is exactly what CI runs.

In a monorepo the kit lives in a project subdirectory (the hub lists such a repo once per project, for example `robot-companion-server`): run everything below from that subdirectory, and check the repo's own `AGENTS.md` for its target names.

## Files

| Path | What it is | Edit it? |
|---|---|---|
| `docs/architecture.toml` | components, tiers, domain scan, `[review]` thresholds and gates, `[policies]`, `[budgets]` | Components and domain lists when the structure changes. Thresholds, gates and budgets: never to pass a check |
| `docs/architecture-exceptions/*.toml` | one accepted finding per file | Yes: this is where an "accept" goes (`exceptions.md`) |
| `docs/generated/` | diagrams, component pages, index, generated from the code | Never by hand. Regenerate and commit |
| `.guardrail/` | the local metrics snapshot (`metrics.md`, `metrics.json`) and, where measured, per-function test coverage (`coverage.json`) | Never committed; it ignores itself |
| `tests/guardrail/`, `scripts/measure.py`, `scripts/metrics_diff.py`, `scripts/metrics_history.py`, `scripts/quality.py`, `scripts/coverage_evidence.py` (kit 1.9.6) | the kit itself | Never. A difference from the canonical kit is drift |
| `docs/quality-guide.md` | the kit's own guide to policies, exceptions and evidence | Read it for detail this file leaves out |

## Commands

```bash
make check                        # the repo's definition of done: lint, types, tests
make diagrams                     # regenerate docs/generated/ and .guardrail/metrics.md
make metrics-diff                 # what this working tree changes against origin/main
make metrics-diff CHECK=1         # the same, enforcing the gates as CI does
make metrics-diff CHECK=1 BASE=<commit>   # against another base
make metrics-history              # the metric trend over recent mainline commits
```

`make test` runs the guardrail tests too, so any test run can rewrite `docs/generated/`. If `git status` shows changes there afterwards, commit them: the **Diagram drift** CI job fails when the committed files disagree with the code.

The scripts behind the targets, for when you need a different comparison:

```bash
python scripts/measure.py --rev <commit> --out base.json   # measure a revision
python scripts/measure.py --out head.json                  # measure the working tree
python scripts/metrics_diff.py base.json head.json --check # compare, enforcing the gates
python scripts/metrics_diff.py base.json head.json --json  # the same review as JSON
```

Test coverage per function, from a coverage.py JSON report (kit 1.9.6) or, in a C++ project, from an lcov tracefile such as `gcovr --lcov` writes (kit 1.9.8). Evidence only, nothing gates on it:

```bash
python scripts/coverage_evidence.py normalize <report>           # keep the counts in .guardrail/coverage.json
python scripts/coverage_evidence.py normalize <report> --tests "<which tests ran>"  # kit 1.9.8: and say which run it was
python scripts/coverage_evidence.py show src/<package>/<file>.py  # covered/total lines and branches per function
python scripts/coverage_evidence.py show --rev origin/main --fetch origin <file>  # what CI published for a commit
python scripts/coverage_evidence.py compare --base before.json   # the functions whose counts a change moved
```

## What blocks, and what only reports

`docs/architecture.toml` decides (the hub shows the same under `repo_policy` → `gates`):

| Setting | Effect on a pull request |
|---|---|
| `[policies] <key> = "invariant"` | Always blocks: cycles, layering, private-access budgets. No exception can accept it |
| `[review] enforce_new = true` | A function or module newly over its threshold blocks |
| `[review] enforce_worsened = true` | A function or module already over that grew blocks, even by one line |
| `[review] enforce_new_edges = true` | A cross-component dependency the base did not have blocks |
| a `review` finding with none of the above | Reported, never blocks |
| `"context"` policy | Reported for awareness; needs no exception |

Findings that were already there and did not grow never block. You are not required to fix what you did not touch.

## Reading the comparison

`make metrics-diff` prints a table of findings with a status each:

| Status | Meaning |
|---|---|
| `new` | over its threshold now, not at the base |
| `worsened` | over at both, larger now |
| `unchanged` | over at both, same value |
| `improved` | over at both, smaller now |
| `resolved` | over at the base, not now |
| `unverified` | the two sides cannot be compared (see below) |

Below it: dependencies added and removed, modules and models added, and suggestions (an exception with unused headroom, a retired exception, a budget whose count fell below it: lower the budget to the count it names).

From kit 1.8.0 the report may end with **What this change adds**. It appears only when the change added a function with exactly one caller in the source tree, a function that only passes its arguments on to another call, a module that one other module imports, or (kit 1.9.11) functions inside one whose finding got smaller:

- A line per finding that got smaller, naming the new helpers only that function calls, and from kit 1.9.11 the new functions defined inside it (or the new modules only that module imports). Read it as a question: would that code simply move back?
- One line for everything else of those kinds, and the longest parameter list among the new functions.

It is context. It has no threshold, it never blocks, and you do not "fix" it by inlining code to make the section go away, any more than you split code to make a finding go away. A function listed as only passing its arguments on may be exactly the interface that hides what is behind it. Callers are counted only where all of them can be seen: public methods, decorated functions and nested functions are not judged, and tests are not callers.

With `CHECK=1`, a blocked run ends with **Why this change is blocked**, naming each finding and the two ways out: refactor along a real seam, or add an exception file with the `metric`, `target` and minimum `limit` it prints.

Things that surprise people:

- **A moved or renamed function counts as new**, and the old name as resolved. If an exception covered the old name, change that file's `target`; do not add a second file.
- **Extracting a function creates a new function.** If the extracted piece is itself over a threshold, it blocks under `enforce_new`.
- **An exception does not hide growth.** Growth inside an exception's limit is still listed as `worsened`; it just does not block.
- **A base that cannot be compared blocks** with a comparability message when the language or measurement scope changed in the same pull request. Do not turn the gates off to get past it; split the scope change into its own pull request.

## When the guardrail tests fail

| Failure | Fix |
|---|---|
| Diagram drift (`docs/generated/` differs) | `make diagrams`, commit the result |
| A public model's module is neither included nor excluded in `[domain]` | Add the module to `include_modules` (it is a domain type) or `exclude_modules` (it is not), with a comment saying which type and why |
| A component has no `[component_docs]` line | Add one line describing the component |
| A layering or cycle contract fails | Fix the import. This is an invariant, not a review finding |
| A budget fails | An invariant count (cycles, private reaches across modules) went up. Fix the code, or stop and ask: raising a budget is a person's decision |
| `Budget <key> was removed in kit 1.7.5` or `1.9.1` (`max_module_lines`, `functions_over_10`, `cross_component_edges` and their like) | For a key under a `review` or `context` policy, delete it from `[budgets]` and `[policies]`: that needs no decision. **For a key declared `invariant`, stop and ask.** It blocked, and its replacement blocks only where the gate the message names is on (`enforce_new`, `enforce_worsened`, `enforce_new_edges`), so deleting it may turn a blocking rule into an advisory one. Where `[policies]` sets the replacement metric itself to `invariant` or `context`, the gates do not apply and the message says so instead. Report what the message says about the replacement and get an explicit decision; never switch a gate or change a policy yourself. Each function, module or dependency is then a finding of its own: decide it like any other, and move a comment that explained why a module stays whole into that module's exception file |

A new module belongs to a component: add it to `[components]` in `docs/architecture.toml`, and to the import-linter lists in `pyproject.toml` if the repo keeps them.

## Kit versions

From kit 1.7 the metrics snapshot is not committed. `repo_policy(repo)` on the hub shows the repo's installed kit version and any `drifted_files`. If the kit itself looks wrong (a comparison that cannot be right, a generator that crashes), report it against the guardrail hub, which holds the canonical copy; a local patch would be overwritten and shows up as drift.
