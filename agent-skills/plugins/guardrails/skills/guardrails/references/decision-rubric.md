# Decision rubric

The question for every cluster: **would a person who has to change this code next year be better off?** Not: can the number be made smaller.

## Signals for a refactor

A seam is real when you can point at it in the code. Look for:

- **A piece with its own name.** You can say what it does in a few words without "helper", "part 2", "inner" or "utils": `parse_retry_after`, `render_task_row`.
- **A different reason to change.** `git log -p` shows one part changing with the wire format and another with the business rule. `co_changes` in `get_cluster` showing the module changing together with modules of another component points the same way.
- **Behavior testable on its own.** The piece takes inputs and returns a result, and a test for it would be shorter and clearer than the test through the whole function.
- **Duplication.** The same block, or the same validation loop, appears in a sibling function. Extracting it once removes code instead of moving it.
- **A hotspot.** High `hotspot.churn` with high complexity: the code is hard *and* changed often, so the cost is paid repeatedly. Cold code that is merely long costs nobody.
- **Tests are hard to write.** If covering a branch needs ten lines of setup unrelated to that branch, the function is doing several jobs.
- **A module with two audiences.** Some importers use one half, others use the other half (`module.imported_by_other_components`).

## Signals to accept

Keep the code together, and record why, when:

- **It is flat.** Complexity near 1 and long: a list of registrations, routes, `add_argument` calls, table rows, schema fields. Splitting a list gives two lists.
- **A closure factory whose span counts its children.** A `register()` or `create_app()` that defines handlers inside it is measured as one long function, and each handler is measured again on its own. The handlers are the units; the factory is wiring.
- **One cohesive algorithm.** A grammar, a state machine, a dispatch over one closed set of cases. The alternatives are read together; extraction hides the set.
- **Extraction would need a wide interface.** The piece would take five or more parameters, or need shared mutable state passed in and out. The coupling is real, and a function signature would only restate it.
- **The reader would have to jump.** Three small functions called once each, in order, from one place, are harder to follow than the sequence they came from.
- **It is cold and correct.** No churn, no bug history, no planned work in it.

## Signals for a policy issue, not a code change

If the same kind of finding shows up across files or repos and the answer is always "this is fine", the metric is measuring the wrong thing for that kind of code. Do not write the same exception ten times. Report it once:

- fixture or sample data written as code (one long function that only builds records),
- declarative builders (argparse, schema or route tables),
- factory functions whose nested handlers are counted twice,
- a dependency into a foundation-tier component that the tiers already permit.

Describe the kind of code, list the places, and say what the kit should do instead (exclude a path, count a span differently, classify a metric as `context`). A person decides.

## Signals to leave it

- The cluster is below the triage floor (the hub keeps those out of the queue).
- A standing finding moderately over, in code nobody is changing, where a refactor is not clearly better and no gate blocks.
- Planned work will rewrite the area: record that as the `revisit` condition.

A leave on a queued cluster is still a decision: record it (SKILL.md step 7) so it is not re-argued every week.

## New dependencies between components

For a `component_edge` finding (`dependencies` cluster), `get_cluster` lists the imports behind each edge. Ask:

- Does the dependency point the way the tiers intend (entrypoints down to core, core down to foundation)? An upward or sideways import is usually the thing to fix.
- Is the importing module in the right component? Sometimes the module is misplaced, not the import.
- Would the alternative be a forwarding function that exists only to hide the import? Then the dependency is honest: accept it.
- Did a whole new component arrive (many new edges with one name in common)? That is one architecture decision: check it is declared in `docs/architecture.toml` with the tier it belongs to, and accept or fix the edges together.

## Checks against gaming the number

After a refactor, before you call it an improvement, look for these. Each one means the number moved and the design did not.

| Sign | What it means |
|---|---|
| An extracted function takes five or more parameters | You cut across the data flow, not along a seam |
| An extracted function is called from exactly one place and has no test of its own | The code moved; nothing was separated |
| A new module is imported by exactly one other module | A forwarding layer |
| The new names say where the code came from (`_process_part_two`, `_handle_rest`) | There was no concept to name |
| Total lines grew noticeably | Signatures and plumbing replaced nothing |
| Function count rose but the maximum complexity only moved to a neighbour | The complexity was renamed |
| New cross-component edges appeared | The split created coupling |
| Tests changed in the same commit as the code they cover | The behavior was not pinned first |

`make metrics-diff` lists added functions, added modules and added edges, so most of these can be read from its report. If two or more apply, revert and choose **accept** instead.

## Worked examples

**Refactor.** `lithos_tasks._payload`, complexity 12: it decoded a tool result *and* interpreted Lithos's error envelope. Two jobs with different reasons to change. Split into decoding and the envelope; a later change added refusal handling to the envelope half alone. The seam was reused, which is the evidence it was real.

**Refactor by removing duplication.** A new `finding_decisions()` came out at complexity 12 because it repeated the validation loop of its sibling `finding_tasks()`. Extracting the shared loop (`_finding_tasks`, "each listed task that names a finding") made both shorter and gave the untrusted-data check one home.

**Accept.** `create_app`, 318 lines, low branching: a flat list of thin route handlers sharing a store and templates. Each handler is measured on its own. Exception with a limit, and a review trigger: "a route group that brings its own dependencies gets its own module".

**Accept, then tighten.** `build_arg_parser`, 368 lines, complexity 1: 74 `add_argument` calls. It outgrew its limit of 360, so the exception lapsed. The decision is the same one again (raise the limit with the reason restated), unless the growth was something other than flags.

**Borderline, and said so.** A function that stops at exactly the threshold after a split is a warning sign, not a success. If you would not have made the split with no threshold in sight, do not make it.
