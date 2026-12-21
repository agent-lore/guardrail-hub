# Pull requests for guardrail decisions

## Before a refactor: pin the behavior

Restructuring a long function you did not write, with tests that may not reach its branches, is the riskiest thing this skill asks of you. The guardrails measure structure; they cannot tell you the behavior held.

1. **Find what exercises the code.** Read the tests that call the function, directly or through its callers.
2. **Measure coverage of the lines you will move**, if the repo already has a coverage tool configured (look for `pytest-cov` or `coverage` in its dev dependencies). Do not add one without asking.
   ```bash
   uv run pytest --cov=<package> --cov-report=term-missing tests/<relevant tests>
   ```
3. **If branches you will move are not covered, write characterization tests first**: tests that record what the code does today, including behavior that looks odd. Write them through the interface callers use, not against the lines you are about to move, so they survive the move. Commit them alone and see them pass *before* the refactor.
4. **Then refactor**, and do not touch those tests in the same commit. A test that had to change is telling you the behavior changed.
5. **After a merge of shallow modules**, tests that called the merged-away pieces directly no longer have a subject. Replace them with tests at the new interface, see those pass, and only then delete the old ones, in a commit of its own. Do not keep both layers.

If the behavior cannot be pinned (it depends on a live service, hardware or timing you cannot fake), say so and choose **accept** or **leave**. An untested rewrite is worse than a long function.

`test_evidence` in the hub's `get_cluster` says whether coverage or mutation evidence was recorded for the measured commit. `missing` is common and means nobody recorded it, not that the tests are absent.

## Scope

- **One cluster per pull request.** A reviewer should be able to hold the whole change in their head.
- **No behavior changes.** A bug found on the way gets its own pull request, first if the refactor depends on it.
- **No drive-by cleanup** of neighbouring code, formatting or naming outside the seam.
- **An accept is its own pull request**: the exception file, nothing else. Several exceptions for one repo can share a pull request when the reason is the same kind (say, three flat registration functions).

Branch `guardrail/<short-name>`; commit and pull request titles follow the repo's convention (`refactor: ...` for a refactor, `chore: ...` for an exception).

## Checks before pushing

```bash
make check                  # lint, types, tests
make diagrams               # then: git status docs/generated/ ; commit any change
make metrics-diff CHECK=1   # what CI will say
```

Read the comparison, not just its exit status. Confirm the finding you set out to address shows as `resolved` or `improved`, that nothing shows as `new`, and go through the checks against gaming the number in `decision-rubric.md` (added functions, added modules, added dependencies are all in the report).

## The pull request description

State the decision so a reviewer can disagree with it:

```markdown
## Guardrail decision

- **Cluster:** `src/pkg/retrieve.py` (3 findings)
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

## Review notes

- Triggered by: hub work queue (standing finding) | blocked Quality review
- Alert was: useful (found a real seam) | justified exception | unhelpful
- Not shown by this change: that the new structure is easier to work in.
  That is a judgment; the numbers only show it is smaller.
```

Take the numbers from the `make metrics-diff` report. For an **accept**, replace the evidence table with the exception's reason and its revisit condition, and say what you considered and rejected.

The "Alert was" line matters: it is how the people running the guardrails learn whether a gate is prompting good decisions or producing noise. Answer it honestly, including "unhelpful".

## Pace

Review is the bottleneck, not writing. Before opening a pull request:

```bash
gh pr list --search "head:guardrail/" --state open
```

If three guardrail pull requests are already open in the repo, stop and report instead of adding a fourth. Within a repo, take clusters whose `status` is `new` or `worsened` before `standing` ones: growing problems first, old ones after.

## After the merge

The hub measures the default branch, and fetches it when it starts or when someone refreshes it from the dashboard. Until then its answers describe the commit before your merge (`fleet_status` → `checkout.fetched_at`). Your own `make metrics-diff CHECK=1` run is the evidence the change did what you said; do not wait on the hub to close out.

Then complete the Lithos task with the decision record (SKILL.md step 7), and link the pull request as `evidence`.

If a refactor is later reverted, or the finding comes back, record that on the task as well. A decision that did not hold is the most useful thing the next reader can learn.
