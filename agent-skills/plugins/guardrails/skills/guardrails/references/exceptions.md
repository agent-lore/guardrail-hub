# Exception files

An exception records a decision: this finding was looked at, the code is clearer as it is, and here is why. It is not a way to silence a check.

## Format

One file per exception under `docs/architecture-exceptions/`, any name ending in `.toml`. One file each means two pull requests accepting different things never edit the same lines.

An exception is for one `(metric, target)` pair. A function accepted as both too long and too complex gets two files, `function_length` and `function_complexity`, each with its own limit; one decision, and one task, can be the reason for both.

```toml
# docs/architecture-exceptions/parser-parse-complexity.toml
metric = "function_complexity"
target = "my_package.parser.parse"
limit = 21
reason = "The alternatives belong to one cohesive grammar: eighteen token kinds dispatched in one match. Extracting groups of cases would hide which kinds exist."
review = "PR #123. Revisit when a token kind needs more than a line of handling, or the count passes 21."
```

| Key | Rule |
|---|---|
| `metric` | `function_complexity`, `function_length`, `module_lines` or `component_edge` |
| `target` | the exact dotted name the finding reports (`pkg.module.function`, `pkg.module`), or `"Source -> Target"` for a dependency |
| `limit` | required for the three numeric metrics; **not allowed** for `component_edge` |
| `reason` | why the code is clearer as it is, in terms of the code |
| `review` | where the decision was made (pull request, task) **and** what would reopen it |

A dependency exception:

```toml
metric = "component_edge"
target = "Web -> Telemetry"
reason = "Provider setup is process lifecycle, so the entrypoint owns it."
review = "PR #212. Revisit if a second entrypoint needs the same setup."
```

Rules the kit enforces:

- The same `(metric, target)` twice, inline or in two files, is an error. To change a decision, change its file.
- A file that does not parse fails the build, and so does a `limit` below the metric's threshold.
- Exceptions apply to `review` policies only. An `invariant` cannot be accepted; a `context` finding needs no acceptance.
- The target is an exact name. Rename the function and the exception no longer applies (the finding shows as new): update `target` in the same pull request.

## Writing the reason

The reason has to survive a reader who disagrees. State what the code *is* and what splitting would cost:

- Good: "A flat list of 74 `add_argument` calls, complexity 1. Each flag mirrors one config field; grouping them would split one list into several with no rule for which flag goes where."
- Bad: "Function is long but fine." "Refactoring is risky." "Will fix later."

If you cannot write a reason of the first kind, the outcome is probably **refactor** or **leave**, not accept.

A module that passed its threshold because shallow modules were merged into it is accepted the same way, and the merge is the reason: "The task filter, its parser and its two normalizers, merged: each was only ever called by the next, and callers now use one `parse_filters`." Say what the interface is now, so a later reader does not split it back along the old lines.

## Choosing the limit

The kit's comparison and the hub apply one rule (`exception_state` in `scripts/quality.py`): an exception whose value is at 90% of its limit or more is `near_limit`, and one whose value is at 75% or less has `unused_headroom`. So a new limit should put today's value between the two:

**limit = today's value × 1.15, rounded up.**

| Value | Limit |
|---|---|
| 12 | 14 |
| 19 | 22 |
| 88 | 102 |
| 368 | 424 |

Give more headroom only when the reason says why the code will grow ("one line per new flag"), and say so. Give none when the code should not grow at all: the exception will show as `near_limit`, which is then accurate.

Growth inside the limit is still reported as worsening in the pull request that causes it. It just does not block.

From kit 1.7.4, `make metrics-diff` suggests lowering a limit only when the value is at 75% of it or less, and names the limit to use (the same value × 1.15). A repo still on an older kit (`repo_policy` → `kit.installed`) makes that suggestion for any headroom at all: ignore it while the value is inside the band.

## States

`list_exceptions` on the hub, and the suggestions at the end of `make metrics-diff`, report these:

| State | Meaning | What to do |
|---|---|---|
| `ok` | value between 75% and 90% of the limit | Nothing |
| `near_limit` | value at 90% of the limit or more | Nothing yet: an early warning. The value stays accepted up to and including the limit; only growth past it reopens the decision |
| `lapsed` | value above the limit | The finding is unaccepted again. It blocks the pull request that causes it only where the repo sets `enforce_worsened` (`blocks_pull_requests` in `list_exceptions`); elsewhere it is only reported, so nothing else will catch it. Decide again from the start: has the code changed character, or only grown the way the reason expected? Refactor, or raise the limit and restate the reason |
| `unused_headroom` | value at 75% of the limit or less | Lower the limit towards today's value × 1.15, to keep the gain |
| `retired` | the target is gone, or back under its threshold | Delete the file |

Raising a lapsed limit is a decision, not housekeeping. If the reason still describes the code, say so in the pull request and update `review`. If it does not, the exception has done its job by lapsing.

## After a refactor

If the refactor brought a target under its threshold, delete its exception file in the same pull request. If it reduced the value but not below the threshold, lower the limit. Leaving a loose exception behind gives the gain away.
