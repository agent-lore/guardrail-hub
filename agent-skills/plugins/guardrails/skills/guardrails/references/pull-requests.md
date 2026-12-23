# Pull requests for guardrail decisions

## Before a refactor: pin the behavior

Restructuring a long function you did not write, with tests that may not reach its branches, is the riskiest thing this skill asks of you. The guardrails measure structure; they cannot tell you the behavior held.

1. **Find what exercises the code.** Read the tests that call the function, directly or through its callers. The hub may already know how much they run: `get_cluster` → `test_coverage`, and `test_coverage` on each function target, give covered and total lines and branches while `state` is `measured`. Any other state means unknown, not untested. `tests` says which tests that run held: if it left a suite out (integration tests, say), read what that suite covers before calling a function untested.
2. **Measure coverage of the lines you will move**, in your checkout, if the hub gave no figures or you want them for the working tree. Only if the repo already has a coverage tool configured (look for `coverage` or `pytest-cov` in its dev dependencies): do not add one without asking. With kit 1.9.6 or newer, and coverage.py 7.6 or newer, the kit keeps the counts per function:
   ```bash
   uv run coverage run --branch -m pytest tests/<relevant tests>
   uv run coverage json -o .guardrail/coverage-report.json
   python scripts/coverage_evidence.py normalize .guardrail/coverage-report.json --out before.json
   python scripts/coverage_evidence.py show --file before.json src/<package>/<file>.py
   ```
   In a C++ repo on kit 1.9.8 or newer, `normalize` takes the lcov tracefile of a coverage build of its tests (`docs/quality-guide.md` has the commands, and what a figure from a compiled build does not say); use the repo's own target for it where there is one. A repo may wrap the first three in a target of its own (`make coverage`). Running only the relevant tests understates what the whole suite covers, so say which tests you ran (on kit 1.9.8 or newer `normalize --tests "<what you ran>"` keeps that with the counts). On an older kit, `uv run pytest --cov=<package> --cov-branch --cov-report=term-missing` gives the uncovered lines of the file.
3. **If branches you will move are not covered, write characterization tests first**: tests that record what the code does today, including behavior that looks odd. Write them through the interface callers use, not against the lines you are about to move, so they survive the move. Commit them alone and see them pass *before* the refactor.
4. **Then refactor**, and do not touch those tests in the same commit. A test that had to change is telling you the behavior changed.
5. **After a merge of shallow modules**, tests that called the merged-away pieces directly no longer have a subject. Replace them with tests at the new interface, see those pass, and only then delete the old ones, in a commit of its own. Do not keep both layers.

If the behavior cannot be pinned (it depends on a live service, hardware or timing you cannot fake), say so and choose **accept** or **leave**. An untested rewrite is worse than a long function.

Quote the figure from before your first commit in the pull request, and the one after the characterization tests: `python scripts/coverage_evidence.py compare --base before.json` lists the functions whose counts moved, and marks as `not reported` any that the tests no longer load at all: look at those first. A coverage figure says a line ran, not that any test would notice it breaking, so it tells you where tests are missing and never that they are enough.

## Scope

- **One decision per pull request.** Usually that is one cluster. When the decision is about several files at once (two modules that should be one, a piece that moves between them), it is still one decision: make it in one pull request, and list every cluster it touches. Splitting it per file would leave the code half-changed between merges. A reviewer should be able to hold the whole decision in their head.
- **The exceptions a change needs go with it.** A merge that puts a module over its threshold, or a new dependency on a seam you introduced, is accepted in the same pull request as the change, with the reason.
- **No behavior changes.** A bug found on the way gets its own pull request, first if the refactor depends on it.
- **No drive-by cleanup** of neighbouring code, formatting or naming outside the decision.
- **An accept that changes no code is its own pull request**: the exception file, nothing else. Several exceptions for one repo can share a pull request when the reason is the same kind (say, three flat registration functions).

Branch `guardrail/<short-name>`; commit and pull request titles follow the repo's convention (`refactor: ...` for a refactor, `chore: ...` for an exception).

## Checks before pushing

```bash
make check                  # lint, types, tests
make diagrams               # then: git status docs/generated/ ; commit any change
make metrics-diff CHECK=1   # what CI will say
```

Read the comparison, not just its exit status.

- **After a split**, the finding you set out to address should show as `resolved` or `improved`, and nothing should show as `new` that you did not intend.
- **After a merge**, a `new` or `worsened` review finding is expected: the merged module is bigger than either part was. The comparison keeps calling it `new` even once an exception accepts it; what matters is that the run is not blocked and that the exception file in the same pull request says why. What you owe instead of a smaller number is evidence: callers and tests need to know less than before, and the behavior held.
- **Either way**, an invariant (a cycle, a layering contract) is never accepted, and go through the checks in `decision-rubric.md` (added functions, added modules and added dependencies are all in the report).

## The pull request description

State the decision so a reviewer can disagree with it:

```markdown
## Guardrail decision

- **Clusters:** `src/pkg/retrieve.py` (3 findings)
- **Decision:** refactor
- **Why:** `_run_retrieve` mixed query planning with result ranking; they change
  for different reasons (planner changes: #410, #433; ranking: #421).
- **Seam:** `plan_query()` and `rank_results()`, each with its own tests.

## Evidence

| Finding | Before | After |
|---|---|---|
| `function_length` `pkg.retrieve._run_retrieve` | 371 | 64 |
| `function_complexity` `pkg.retrieve._run_retrieve` | 31 | 7 |

- Behavior: characterization tests added in the first commit pass unchanged
  after the refactor (`tests/test_retrieve_characterization.py`).
- New functions: 2, both under threshold; no new modules or dependencies.
- What this change adds (from the report): `plan_query` and `rank_results` each
  have one caller, `_run_retrieve`. Kept because each has its own tests and its
  own reason to change (see Why).

## Review notes

- Triggered by: hub work queue (standing finding) | blocked Quality review
- Alert was: useful (found a real seam) | justified exception | unhelpful
- Not shown by this change: that the new structure is easier to work in.
  That is a judgment; the numbers only show it is smaller.
```

Take the numbers from the `make metrics-diff` report. If the report has a **What this change adds** section, quote what it says about your new functions and say, for each helper with one caller, why it stays: that is the question a reviewer will ask. A repo on a kit older than 1.8.0 prints no such section; list the new functions and their callers yourself. For an **accept**, replace the evidence table with the exception's reason and its revisit condition, and say what you considered and rejected.

The "Alert was" line matters: it is how the people running the guardrails learn whether a gate is prompting good decisions or producing noise. Answer it honestly, including "unhelpful". Give the same answer on the `alert:` line when you complete the finding's task: the hub cannot read pull requests, and counts what the task outcomes say.

## Pace

Review is the bottleneck, not writing. Before opening a pull request:

```bash
gh pr list --search "head:guardrail/" --state open
```

If three guardrail pull requests are already open in the repo, stop and report instead of adding a fourth. Within a repo, take clusters whose `status` is `new` or `worsened` before `standing` ones: growing problems first, old ones after.

## After the merge

The hub measures the default branch, and fetches it when it starts or when someone refreshes it from the dashboard. Until then its answers describe the commit before your merge (`fleet_status` → `checkout.fetched_at`). Your own `make metrics-diff CHECK=1` run is the evidence the change did what you said; do not wait on the hub to close out.

Then complete the Lithos task with the decision record (SKILL.md step 7), and link the pull request as `evidence`. Complete a `refactor` task only now, after the merge: the hub expects at least one of the task's findings to get smaller or go within 14 days of the task being completed (the hub's own setting, 14 by default), and reports the decision as `not_landed` otherwise. A refactor changed what the task's findings measure, so correct `metadata.guardrail_values` to the numbers after your change before completing it: step 7 shows how.

If a refactor is later reverted, or the finding comes back, record that on the task as well. A decision that did not hold is the most useful thing the next reader can learn.
