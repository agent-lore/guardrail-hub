# Decision rubric

The question for every cluster: **would a person who has to change this code next year be better off?** Not: can the number be made smaller.

## Signals for a refactor

A seam is real when you can point at it in the code. Look for:

- **A piece with its own name.** You can say what it does in a few words without "helper", "part 2", "inner" or "utils": `parse_retry_after`, `render_task_row`.
- **A different reason to change.** `git log -p` shows one part changing with the wire format and another with the business rule. `co_changes` in `get_cluster` showing the module changing together with modules of another component points the same way.
- **It passes the deletion test.** Imagine the extracted piece deleted again. If its code would simply move back into its one caller, nothing was separated. If the complexity would reappear in several callers, the piece is earning its keep.
- **The interface gets smaller.** Callers and tests need to know less to use the code afterwards, not more. A piece is not worth extracting just because it could then be unit-tested: tests belong at the interface callers use, and the bugs are usually in how the pieces are called.
- **Duplication.** The same block, or the same validation loop, appears in a sibling function. Extracting it once removes code instead of moving it.
- **A hotspot.** High `hotspot.churn` with high complexity: the code is hard *and* changed often, so the cost is paid repeatedly. Cold code that is merely long costs nobody. A high `hotspot.fixes.share` is stronger still: the changes were repairs, so the complexity has already cost something. A low one proves little where `hotspot.fixes.convention.partial` is true.
- **Tests are hard to write through the interface.** If covering a branch needs ten lines of setup unrelated to that branch, the function is doing several jobs, or the interface is in the wrong place.
- **A module with two audiences.** Some importers use one half, others use the other half (`module.imported_by_other_components`).

## Signals to merge instead of split

A finding sometimes sits in code that is already too scattered. The refactor is then the opposite of what the number suggests:

- **Understanding one thing means reading several small modules**, each of which only makes sense next to the others.
- **A module's interface is nearly as complicated as what is inside it**: it forwards, renames or reorders, and callers must still know everything.
- **Small modules always change together** (`co_changes` at high strength, or the same files in every commit of `git log`).
- **A seam with one thing on each side.** An interface with a single implementation and no second one in sight, tests included, is indirection.

Merging these gives one deeper module, and may put it over a threshold. Accept that with an exception whose reason is the merge (`exceptions.md`). Count it as a refactor: it changes no behavior and the same safety steps apply.

## After you split: read what the change added

Run `make metrics-diff` and read **What this change adds** (`kit-commands.md`). If it pairs the finding you resolved with helpers only that function calls, apply the deletion test to each one before you push:

- **It has a name a reader would search for, and a reason to change that its caller does not share:** keep it. One caller is fine.
- **It exists to hold lines:** `_part_two`, `_handle_rest`, a helper that takes most of its caller's local variables as parameters. Put it back, and accept the finding instead (`exceptions.md`).
- **It only passes its arguments on:** the same deletion test applies; a forwarding body alone decides nothing. A delegate is often what keeps a dependency private: `store.entry(name)` forwards to a dictionary, and deleting it would make every caller know there is one. Remove a delegate only when its callers would need to know nothing more without it, and the seam that tests and other adapters use stays where it is.

Quote the section in the pull request (`pull-requests.md`), so the reviewer sees what you saw.

## A module in several files

A deep module can be more than one file: the interface callers import, and private files behind it. The kit counts a private name imported from another file as a reach across a seam unless the files are declared as one module:

```toml
[seams.modules]
retrieval = ["pkg.retrieval", "pkg._retrieval_index"]
```

Declare one when the files are read together, change together, and callers import only one of them. The report then lists the shared names as internal and stops counting them; anything outside reaching in still counts. Do not declare one to hide a reach between two things that have separate callers, and never reach for it to quiet a test: `tests_private_imports` has no exemption, because a test on a private name breaks when nothing a caller sees has changed.

A declaration is a policy change a reviewer must see. Put it in the pull request description with the reason.

## Signals to accept

Keep the code together, and record why, when:

- **It is flat.** Complexity near 1 and long: a list of registrations, routes, `add_argument` calls, table rows, schema fields. Splitting a list gives two lists.
- **A closure factory, on a kit older than 1.9.11.** A `register()` or `create_app()` that defines handlers inside it was measured as one long function, and each handler again on its own. From 1.9.11 a function's length is its own lines, so the factory is as long as its wiring. On an older kit, upgrade the kit instead of writing the exception; after the upgrade an exception written for the span reads `retired`: remove it.
- **One cohesive algorithm.** A grammar, a state machine, a dispatch over one closed set of cases. The alternatives are read together; extraction hides the set.
- **Extraction would need a wide interface.** The piece would take five or more parameters, or need shared mutable state passed in and out. The coupling is real, and a function signature would only restate it.
- **The reader would have to jump.** Three small functions called once each, in order, from one place, are harder to follow than the sequence they came from.
- **It is cold and correct.** No churn, no bug history, no planned work in it.

## Signals for a policy issue, not a code change

If the same kind of finding shows up across files or repos and the answer is always "this is fine", the metric is measuring the wrong thing for that kind of code. Do not write the same exception ten times. Report it once:

- fixture or sample data written as code (one long function that only builds records),
- declarative builders (argparse, schema or route tables),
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

## Cycles and private reaches

These are what the `[budgets]` ratchets count, one finding per thing to decide. They have no threshold, are never below the triage floor, and take no exception file. A repo usually declares the cycle budgets and the reach budgets `invariant`: its own checks fail a pull request that adds one, and the hub lists the ones the budget still holds.

**A cycle** (`cycle:components:` or `cycle:modules:` cluster). `get_cluster` returns `cycle`: the members and the imports among them. The members all reach each other through those imports, so the group can hold several loops (`a ↔ b` and `b ↔ c` are one group of three). Each import is a candidate, not a guarantee: removing one may leave a smaller cycle among the rest. Ask which dependency should not exist:

- One side uses a small piece of the other: move that piece below both, or pass it in.
- The import points up the tiers: invert it (the lower side declares what it needs, the upper side supplies it).
- The modules only make sense read together and have the same callers: merge them. A cycle between two files that are one thing is a module in two files.
- An import moved inside a function hides a cycle from the import graph without breaking it. Do not do it to move the count, and treat one you find as the cycle it is.

A component cycle often contains a module cycle. Decide the module cycle first: the component cycle usually goes with it, unless other imports between the same components hold it up.

After the change, measure again (`make metrics-diff`) before you claim anything. The budget counts groups, so it falls only when a whole group is gone. A group that only got smaller is still one cycle: the budget stays, and the hub lists it as a new finding under its remaining members.

**A private reach** (`private_reach`, in the cluster of the file reached into). `module.private_reaches.from_source` lists who uses which private name. The question is the module's interface, not the underscore:

- The name is used on purpose by other modules: it is part of the interface. Make it public deliberately, with a name and a docstring fit to be one.
- The caller is doing the module's work: move that code in, behind a function the module offers.
- The files are one module (same callers, change together): declare them in `[seams.modules]`, see above.
- Never rename a name public only so the count drops. The count moved and the interface got wider by accident.

**A private import from tests** (`tests_private_import`). `from_tests` lists the test files and names. Many tests on one module's private names say its interface cannot reach the behaviour worth testing:

- The behaviour is reachable through a public function: test through it, and the private import goes.
- The private piece has its own contract worth pinning (a parser, a scoring rule): that is a small module with an interface. Make it one deliberately.
- A test pinned to a private helper only because it was easier to call: delete or rewrite it, since it breaks on a refactor that changes no behaviour.

**Leaving one** is a legitimate outcome when the fix costs more than the reach does. Record why in the task, with the condition that would reopen it. The budget keeps holding the count.

When the measured count is lower after your change, lower the budget in `docs/architecture.toml` to it in the same pull request (the report says `slack` and names it). Only then: removing one import or one reach does not always move the count. Never raise a budget to make room. A repo that declares no budget for the count has nothing to lower, and the task draft says so.

**These are separate questions from the file's size findings.** An exception file can accept a long function and never a reach, so one outcome cannot hold for both. A task draft for a size finding does not cover the reaches into the same file, and the reverse: its description says how many it leaves. File a second task for them (`get_finding` on one drafts it). The file stays in the queue until both are decided, and a task filed for one kind never settles the other (`decision_state: inapplicable`).

## Checks against gaming the number

After a refactor, before you call it an improvement, look for these. Each one is a reason to look again, not a verdict: it is what a change made for the number usually looks like, and a good change can show one or two of them.

| Sign | What it means |
|---|---|
| An extracted function takes five or more parameters | You cut across the data flow, not along a seam |
| An extracted function is called from exactly one place, and deleting it would just move its code back | The code moved; nothing was separated |
| A function was extracted so a test could reach it, and the test calls it directly | The test now tests past the interface; the caller is still untested |
| A new module is imported by exactly one other module | Possibly a forwarding layer. Ask what would move back into that caller if the module were deleted: a module that hides real detail earns its place with one caller |
| The new names say where the code came from (`_process_part_two`, `_handle_rest`) | There was no concept to name |
| Total lines grew noticeably | Possibly signatures and plumbing that replaced nothing. An interface with a production adapter and a test adapter also adds lines, and hides the transport from every caller |
| Function count rose but the maximum complexity only moved to a neighbour | The complexity was renamed |
| New cross-component edges appeared | Possibly coupling the split created. A dependency on a new seam that several callers now share is the point of it |
| Tests changed in the same commit as the code they cover | The behavior was not pinned first |

`make metrics-diff` lists added functions, added modules and added edges, so most of these can be read from its report. When any apply, do not count them: answer three questions about the code as it now is.

1. **What must a caller know now?** Less than before (fewer names, fewer ordering rules, fewer error cases), or the same things under more names?
2. **Where will the next change be made?** In one place, or in the old place and the new one?
3. **What can be tested through the interface?** Behavior that could only be reached before by calling internals, or nothing new?

If the answers are "the same", "both" and "nothing", the number moved and the design did not: revert and choose **accept**. If callers know less and the change has one home, keep it, and say so in the pull request.

The reverse check, for a merge: the merged module's callers and tests should need to know *less* than before. If they still reach for the same pieces under longer names, it was a concatenation, not a deepening.

## Worked examples

**Refactor.** `lithos_tasks._payload`, complexity 12: it decoded a tool result *and* interpreted Lithos's error envelope. Two jobs with different reasons to change. Split into decoding and the envelope; a later change added refusal handling to the envelope half alone. The seam was reused, which is the evidence it was real.

**Refactor by removing duplication.** A new `finding_decisions()` came out at complexity 12 because it repeated the validation loop of its sibling `finding_tasks()`. Extracting the shared loop (`_finding_tasks`, "each listed task that names a finding") made both shorter and gave the untrusted-data check one home.

**Accept.** `HubTools.get_cluster`, 81 lines: about half is its docstring, which is the tool description an agent reads before deciding anything, so it has to sit on the method the endpoint registers. The body is one lookup and one flat dict. Exception with a limit, and a review trigger: "when the body starts shaping a value itself instead of calling a helper".

**Accept, then tighten.** `build_arg_parser`, 368 lines, complexity 1: 74 `add_argument` calls. It outgrew its limit of 360, so the exception lapsed. The decision is the same one again (raise the limit with the reason restated), unless the growth was something other than flags.

**Borderline, and said so.** A function that stops at exactly the threshold after a split is a warning sign, not a success. If you would not have made the split with no threshold in sight, do not make it.
