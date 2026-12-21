# Hub changed-code enforcement pilot

This repository enables `enforce_new`, `enforce_worsened`, and (from kit 1.7)
`enforce_new_edges`. The canonical kit ships all three off. Since 2026-12-20
every fleet repository enables `enforce_new`; `enforce_worsened` and
`enforce_new_edges` remain hub-only (see [Evaluation](#evaluation-2026-12-20)).

There is no committed baseline. The pilot began against the kit 1.6.0 snapshot
committed at `876fe38827964b4da4df98466cbcd4abd9f3725c`; since kit 1.7 the
snapshot is not committed at all, and CI measures the pull request's base and
head in the same job with the same analyzer.

The purpose is to prompt useful design decisions while preventing unnoticed
growth in existing problems. Passing the gate is not proof of code quality.
Existing findings need not all disappear before a useful change can merge.

## What blocks a PR

The existing **Diagram drift** CI job checks the committed diagrams, then
measures the immutable PR base SHA and the head with `scripts/measure.py` and
compares them with `scripts/metrics_diff.py --markdown --check`. With these
flags enabled:

- A newly identified function/module above its review threshold blocks.
- An existing over-threshold entity whose measured value increases blocks,
  even if a different function improves or the repository maximum stays flat.
- An exact, bounded exception accepts only its named metric and entity up to
  its limit. Growth within that bound is still reported as worsening.
- A cross-component dependency the base did not have blocks until it is
  removed or accepted by an exception naming it (`component_edge`,
  `"Source -> Target"`). The total number of dependencies is not a budget.
- Existing unchanged findings and improvements do not block.
- A base that cannot be compared (a language or measurement-scope change in the
  same PR) blocks with a comparability message. Do not weaken the flags to
  disguise a scope change. Editing only the `[domain]` include/exclude lists is
  not such a change (kit 1.7.3): findings stay comparable and the report warns
  that the scope changed, marking a boundary for domain counts only.

Aggregate counts are reported in the delta table, not budgeted: `[budgets]`
keeps only the invariants (the 800-line module ceiling went with kit 1.7.5:
`[review] module_lines` judges each module). Dependency contracts,
zero-cycle budgets, and zero private-access budgets remain invariants. Renames
appear as removal/addition: inspect those pairs rather than claiming an automatic
improvement. Policy edits require a design rationale in the PR because the
comparison applies the proposed policy to both snapshots.

Accepted findings are one file each under `docs/architecture-exceptions/`, so
two pull requests accepting different things never edit the same lines.

For a local comparison against the intended PR base:

```bash
make metrics-diff CHECK=1                 # base = origin/main
make metrics-diff CHECK=1 BASE=<commit>   # any other base
```

`make check` validates the current tree but does not itself compare revisions;
`make metrics-diff` without `CHECK=1` displays the delta without enforcing it.
See the [quality guide](quality-guide.md) for measurement and exception
semantics.

## Reviewed baseline

These decisions accept the current design for the pilot; they are not measured
improvements. No production source was moved or rewritten to hit a threshold.
The aggregates below were pinned in `[budgets]` when the pilot began. They are
no longer budgets (a pinned count had to be edited by every PR that moved it);
the table stays as the record of why the starting point was accepted.

| Aggregate | Previous reference | Pilot reference | Rationale |
|---|---:|---:|---|
| Cross-component edges | 42 | 46 | Revision review adds History → Budgets to evaluate accepted policy, History → Kit to load the trusted comparison engine, Store → DocsRender for containment checks, and Web → Errors to translate repository failures into HTTP responses. These dependencies keep the existing responsibilities and dependency direction. |
| Functions over complexity 10 | 6 | 8 | `history.series` now preserves provenance/status boundaries; `repo_scan.measurement_status` validates freshness. Keep these responsibilities intact and gate future individual worsening. The eight functions below remain visible review findings. |
| Tier-skipping edges | 5 | 6 | The additional Web → Errors dependency uses the shared error type directly. Open layering permits downward imports across tiers; a forwarding module would not improve the design. This count is contextual, not a goal of zero. |

Keep the 800-line module threshold instead of ratcheting it down to the current
maximum. That headroom avoids forcing premature separation. The individual
regression gate, not a repository-wide maximum, is what stops `cli._cmd_drift`
(complexity 19) or any other listed function from growing.

| Existing function | Complexity | Disposition |
|---|---:|---|
| `archmap.load_archmap` | 11 | Keep configuration validation and mapping assembly together; revisit if additional formats introduce distinct behavior. |
| `cli._cmd_drift` | 19 | Reporting branches cover text/JSON and multiple repositories; defer extraction until a reusable rendering responsibility is needed. |
| `coupling.mine_coupling` | 15 | One co-change calculation with filtering and aggregation; preserve its algorithm and review new branches. |
| `drift._FoldStringConcat.visit_BinOp` | 12 | Keep the AST normalization cases together so their equivalence is reviewable. |
| `history.series` | 16 | A cohesive chart-data projection; comprehensions contribute to complexity. Preserve unavailable values and measurement boundaries. |
| `installer._tiers_from_importlinter` | 14 | A single inference algorithm with validation; more contract conventions would warrant a new design review. |
| `installer.apply_kit` | 16 | Keep language validation, conflict detection, and installation ordering explicit. |
| `repo_scan.measurement_status` | 11 | Keep freshness decisions centralized; avoid scattering missing/invalid/stale handling. |

These are baseline dispositions, not complexity exceptions. Increasing any of
these scores is subject to the same review gate as other existing findings.

### App factory length

`guardrail_hub.web.create_app` has complexity 2 and a physical span of about
316 lines. The length measure includes nested route definitions; those
handlers are also measured individually. They are thin, share the
`RepoStore`, the templates and the entry lookup, and branch little, so the
factory reads as one flat list of routes. Moving a group of them out would add
a router, a dependency object and per-request lookups without separating
anything they do not already share.

Accept only this function's **length**, up to **360 lines**. The margin allows
route wiring without redesigning the app factory. It does not exempt handler
complexity, module size, containment checks, or the rule that repository
access goes through `RepoStore`. A route group that brings its own
dependencies gets its own module instead, as the Attention page did
(`web_attention`: the Lithos client, per-finding locks and the same-origin
check). Revisit the decision if handlers gain substantive orchestration, a
route group acquires its own dependencies, or the factory exceeds 360 lines.
Do not add business logic simply because there is remaining length headroom.

## Evaluate before extending the pilot

This was the plan; its outcome is under [Evaluation](#evaluation-2026-12-20).

Review the first ten merged hub PRs that touch measured source after this policy
lands. If fewer have landed after four weeks, review the available cases and
report the limited sample rather than claiming success. For each applicable PR,
record in its description or follow-up review:

- Which findings triggered, and whether the decision was a design improvement,
  a justified exception, or an unhelpful alert.
- The behavioral evidence supporting any claimed improvement; existing tests
  passing alone do not prove improved quality.
- Time spent regenerating artifacts and resolving generated-file conflicts,
  when actually observed; otherwise record it as unknown.
- Any later regression/revert linked to the changed behavior.

Expand to another repository only after reviewing those cases and finding useful
design decisions without repeated pressure for artificial splits. Do not require
zero findings or zero exceptions. Do not fabricate coverage, mutation, or outcome
data to fill the dashboard.

If the gate causes repeated unhelpful churn, make a reviewed policy PR to refine
the relevant exception/threshold or set the flags back to false. Preserve
invariant enforcement and record why the pilot changed. An analyzer upgrade no
longer breaks comparability inside a pull request (both sides are measured by
the head's analyzer), and the hub re-measures the mainline history with the new
analyzer, so trends stay on one set of rules.

## Evaluation (2026-12-20)

No hub pull request merged in the four-week window after the pilot landed
(2026-11-03 to 2026-12-01), so the review covers the eight that merged after
it: #6 to #13 (2026-12-19 and 2026-12-20). Six touch measured source. All
eight had one author, an agent that ran the gate locally before pushing, and
each was reviewed by a person. This sample is small and one-sided: it shows the gate
can prompt good decisions, and it says nothing yet about other contributors.

Findings come from each merge commit compared with its first parent by the
hub, the CI runs on every pull-request commit, and the gate's own output from
the local runs.

- **CI never blocked a pushed commit.** All 21 runs passed; the gate's
  pressure was applied before pushing (`make metrics-diff CHECK=1`).
- **Eight local blocks.** Five led to design improvements whose seams later
  changes reused:
  - `_Scan.limits_at` (complexity 18) split into reading, parsing and limits;
  - `lithos_tasks._payload` (12) split into decoding and the error envelope, where #13
    later added refusal handling;
  - `web_attention._title` (13) split by subject, which #12 followed for task questions;
  - `findings.attention_board` (11) gained `_gather`;
  - `cli._cmd_findings` (15, with a new `Cli -> History` dependency) moved its collection
    into `RepoStore.fleet_findings`, keeping entrypoints on the store.

  One is unclear: `measure.backfill` stops at exactly the threshold. The other is
  `measure._run_analyzer`, which shares that split. One further block, a gate
  comparability failure after classifying modules in `[domain]`, was a kit bug,
  fixed in kit 1.7.3 (#9).
- **Exceptions.**
  - `Cli -> Store` and `Web -> Lithos` record real decisions.
  - `Lithos -> Config` and `Lithos -> Errors` are Core-to-Foundation imports the tiers
    already permit, so their files were ceremony.
  - `create_app` grew from 292 to 316 lines within its 320-line exception; the Attention
    routes went to `web_attention` instead of the factory.
- **Regeneration and conflicts:** time not measured. No generated-file conflict
  was observed after kit 1.7 stopped committing the snapshot, including three
  stacked pull requests.
- **Regressions:** none linked to a gate-driven change. Review found defects of
  other kinds (logic and presentation) that the gate does not measure.
- **Artificial splits:** no repeated pressure observed; `measure.backfill` is
  the one borderline case.

Decisions:

1. The hub keeps `enforce_new`, `enforce_worsened` and `enforce_new_edges` on.
   The pilot is closed.
2. `enforce_worsened` and `enforce_new_edges` are not extended to the fleet
   until a multi-author sample (the next ten fleet pull requests, agent-written
   ones included) has been reviewed the same way.

3. `create_app` keeps its routes together: its exception is raised to 360
   lines (#15), and a route group that brings its own dependencies gets its
   own module, as the Attention routes did.

Still open: whether a new dependency into a Foundation-tier component should
need an exception file. This would be a kit change.
