# Guardrail hub tools

The hub serves MCP over streamable HTTP at `http://<host>:8600/mcp`, with no authentication. Every tool only reads.

```bash
claude mcp add --transport http guardrail-hub http://<host>:8600/mcp
```

The hub measures the **default branch** of each registered repo. It never sees your working tree or an open pull request: for those, use the kit in the repo (`kit-commands.md`).

## Read every answer's envelope first

| Field | Meaning |
|---|---|
| `complete` | `false` when any repo in the answer is not `current`, or is `provisional` |
| `not_current` | those repos, each with `state` and a `note` saying why |
| `provisional` | current repos whose history the hub is still measuring (it re-measures everything after a kit release, newest commits first). The findings listed are right, but a dependency added in the window may be missing: an old dependency is not a finding, and with no older commit measured a new one reads as old. Their window statuses are not settled: a finding that appeared before the oldest commit measured so far reads `standing`, with `since_date` and `history_from` at that commit. Do not report "nothing new" for such a repo; `coverage.history_pending` is how many commits are left |
| `measured` | in list answers: the commit each queried repo's rows describe. If it changes between two pages, start the list again |
| `coverage.state` | `current`; `behind` (the newest commit is not measured yet, try again shortly); `unmeasured` (nothing measured); `invalid` (the repo's policy cannot be applied, so nothing is counted) |
| `lithos.state` | `ok`; `unavailable` (Lithos could not be asked); `disabled` (the hub has no Lithos configured) |

When `lithos.state` is not `ok`, every `task`, `prior_decision`, `open_tasks` and `prior_decisions` field is `null`. That means **unknown**, not none. After an outage the hub waits 30 seconds before asking Lithos again.

`current` means current as of the hub's last fetch (`fleet_status` → `checkout.fetched_at`). The hub fetches when it starts and when someone presses refresh on its dashboard.

## Windows

`days` is 7, 30, 90 or 180 (anything else becomes 30). It sets what counts as `new` or `worsened`: a finding that appeared or grew inside the window. Everything else at the tip is `standing`.

## fleet_status(days=30)

One row per repo: `coverage`, `checkout`, `findings` (`open`, `accepted`, `new`, `worsened`, `marginal`), `clusters` (`act`, `watch`, `decided`), `exceptions_needing_decision`, `gates`, `lithos_project`, `test_coverage`. Start here.

`test_coverage` says whether the repo's CI publishes what its tests run, by the newest note at or before the measured commit: `state` is `published` (with the `commit` the tests ran on, `commits_behind`, the `tool`, which `tests` ran where the repo says, and how many `files` the run reported), `missing` (no note in the hub's copy of the repo on the last 200 mainline commits, so every `get_cluster` there answers `missing`: unknown, never untested) or `invalid` (`note` says why). `missing` is what a repo whose CI publishes none looks like, and equally one whose notes were never fetched into that copy: a plain clone or fetch skips them, and the hub fetches them only for a clone it manages (`checkout.managed`). Before telling anyone a repo needs a CI change, check its remote: `git ls-remote origin 'refs/notes/guardrail/*'`. It carries no covered or total: the figures belong to a file or a function, in `get_cluster`.

## work_queue(repo="", days=30, limit=20, after="", include_watch=False, include_decided=False)

Ranked clusters. For the next page pass `next_after` back as `after`, until it is `null`. The cursor is a place in the ranking (`"<repo>|<cluster>"`), not a count: a cluster that leaves the queue between pages, because you or another agent recorded a decision, does not shift the ones below it. If the cursor's cluster is no longer measured, the call is refused and says to start again. `total` is the queue's size now; `remaining` is what is left after this page.

| Field | Meaning |
|---|---|
| `cluster` | the id to pass to `get_cluster`: a file path, `dependencies`, or `cycle:components:` / `cycle:modules:` and the cycle's members |
| `band` | `act` (worth a decision); `watch` (every undecided open finding is marginal; only listed with `include_watch`); `decided` (every open finding has a recorded decision and none has grown since; only listed with `include_decided`) |
| `status` | the most urgent of its open findings: `new`, `worsened`, `standing` |
| `score` | rank: how far over, times how busy the code is, times how recent |
| `worst` | the worst finding still waiting for a decision: where to start |
| `open_findings`, `accepted_findings`, `targets` | size of the cluster |
| `undecided_findings` | open findings with no recorded decision that still stands. Above zero after you completed a task means that task did not cover them |
| `open_tasks`, `prior_decisions` | how many tasks Lithos holds for any finding in the file, accepted ones included: one task covering five findings counts once (`null`: unknown) |

`below_floor` and `decided` count the clusters left out. A decision stops counting when its finding grows after it was recorded, and none count while `lithos.state` is not `ok`: the queue is then longer, never shorter. `fleet_status` counts clusters by the same rule.

## get_cluster(repo, cluster, days=30)

The evidence for one decision.

- `targets[]`: per function, module or dependency, its `findings[]`. Each finding has `value`, `threshold`, `over` (ratio), `status`, `before` (value at the start of the window), `trend`, `since_sha` and `since_date` (the commit it appeared at or first grew at), `grew_at` (when the value last rose or the finding appeared, UTC; `null` when the history the hub keeps shows neither), `history_from` (the oldest commit that history reaches), `accepted`, `exception_limit`, `exception_reason`, `task`, `prior_decision`, `decision_state`.
- `module`: `component`, `tier`, `lines`, `sloc`, `functions`, `max_complexity`, `imported_by_other_components`, `imports_from_other_components`. Imports inside the same component are not listed.
- `targets[].function`: for a function, its `line`, `params`, and `callers` (how many places in the source name it, with `caller` when there is exactly one). `callers` is absent where they cannot all be seen: a public method, a decorated function, a nested one. `forwards: true` marks a function that only passes its arguments on. `line` is a line of `source.path` unless the function has a `file`: a C++ function is written in one file of its module, which may be the header, and `file` is that one. Read it with `get_source(repo, file, source.revision)`; the cluster's id and `source.path` stay the module's first file. `null` for a module, and for a commit measured before kit 1.8.0.
- `module.shape`: how scattered the module already is. `functions_judged` (those whose every caller can be seen), `single_caller_functions`, `forwarding_functions`, `max_parameters`, `imported_by_modules`. Context for a decision to split further, never a finding: most functions in any codebase have one caller. `null` for a commit measured before kit 1.8.0.
- `hotspot`: decay-weighted `churn`, `commits`, and a `score` (churn density times complexity). `null` when the hub has no hotspot row for the module.
- `hotspot.fixes`: the part of that churn that was fixes, counted from mainline commits whose subject opens with `fix`: decay-weighted `churn`, `commits`, and `share` (fix commits over all the module's commits). `convention` says how many of the `commits` the hub read have a `prefixed` subject (`fix:`, `feat:` and the like); where `convention.partial` is true, too few do, and the fix figures are a lower bound: zero there does not mean never fixed. Evidence only, never part of any `score`.
- `co_changes[]`: modules in *other* components that change in the same commits, with `strength` (1.0: always together).
- `exceptions[]`: exceptions on this cluster's targets, with `state`.
- `policy`: `limits`, `gates`, `policies`, `budgets`.
- `test_coverage`: what the repo's own test run says about the file, from the coverage its CI attaches to mainline commits. `state` is `measured` (with `file`: `lines` and `branches`, each `covered` and `total`), `missing` (none found for the repo: see `fleet_status`), `stale` (the file changed since the tests ran at `commit`), `unreported` (that run did not load the file) or `invalid`. `commit` and `tool` say where the figures came from, and `commits_behind` how many mainline commits before the measured one. `tests` is the repo's own word for which tests ran (`null`: it did not say): a run may leave out suites the repo has, so zero covered lines means those tests do not run the code, not that none do. Only `measured` carries figures; every other state means unknown, never untested. `null` for a cluster that is not a file. A module written in several files (a C++ source and its header) lists the others under `other_files`, each with its own `path`, `state`, `file` counts and `note`: a header nothing instantiates in the test build is `unreported`.
- `targets[].test_coverage`: the same counts for one function, from the same `commit` as the file's and counted in the file the function is written in (for C++ that may be the header), or `null`: a module, a function the run did not report, any state but `measured`, or a name defined more than once in the file (overloads, a property and its setter) that the repo's coverage report does not tell apart by line. When `commits_behind` is not 0 the file is unchanged since but the tests may not be: treat the figure as a lead and measure in a checkout before relying on it.
- `test_evidence`: the repo-wide branch-coverage or mutation figure a repo may commit (`missing` is the usual answer).
- `decision_records`: the repo's architecture decision records (`docs/adr/*.md`, read at the measured commit) that name this file. `state` is `found`, `none` (the repo keeps records and none names the file: one may still bear on it in other words), `absent` (the repo keeps none there) or `unreadable` (with `error`). `read` is how many records were looked through. Each of `records[]` has `path` (give it to `get_source`), `title`, `status` as the record states it (`null`: it states none), `in_title` (its title names the file: listed first), `matched` (lines per kind of mention) and `lines[]`: up to 5 lines that name the file, each with `line`, `kind` and `text` (cut at 240 characters), with `more_lines` counting the rest. `kind`, strongest first: `path` (the file's path or the end of it), `module` (its dotted name), `file name`, `class` (a class the module defines, with a compound name) and `name` (the module's own compound name, as in `edge_store`); the last three count only where no other module shares them. Plain words (`store`, a component called `Search`) are never matched, and C++ classes are not. At most 6 records are listed, strongest first, and `more` counts the others. A match says the record names the file, not that it rules on it: read the record. `null` for a cluster that is not a file.
- `source`: the `path` and `revision` to give `get_source`.

For the `dependencies` cluster, `dependencies[]` replaces `module`, `hotspot` and `co_changes`: each new edge with the imports behind it.

- `module.private_reaches`: who uses the module's private names. `from_source[]` and `from_tests[]`, each `from` (the importing module or test file), `name` and `count`. The `private_reach` and `tests_private_import` findings are these, one finding per module reached into. `null` where the language is not measured for it (C++), which is not the same as nobody reaching in.

For a `cycle:` cluster, `cycle` replaces `module`, `hotspot` and `co_changes`: `kind` (`components` or `modules`), `members`, and `dependencies[]` with the `imports` among the members (for modules also `paths`). The members all reach each other, so there may be several loops: each import is a candidate, and removing one may leave a smaller cycle.

## list_findings(repo="", metric="", status="", path_prefix="", include_accepted=False, days=30, limit=20, offset=0)

Compact rows (no trend). `metric` is `function_complexity`, `function_length`, `module_lines`, `component_edge`, `component_cycle`, `module_cycle`, `private_reach` or `tests_private_import`. The last four have no threshold (`threshold` is null, `value` is the cycle's size or the number of reaches). `marginal` marks a standing finding within 25% of its threshold. For deciding what to do, prefer `work_queue`.

## get_finding(repo, metric, target, days=30)

One finding in full, plus `task_draft`: the arguments for `lithos_task_create`, minus `agent`. Its `metadata.guardrail_covers` lists the other findings in the same file that still wait for a decision and take the same kind of answer (at most 50, worst first; the description says how many a larger file leaves). A size finding's draft never covers a private reach into the same file, nor the reverse: the description says how many findings ask the other question, and `get_finding` on one of them drafts their task. `metadata.guardrail_values` records what each of them measures now (correct it before completing a task whose code changed after the draft: SKILL.md step 7). `null` when a task is open, when Lithos is not `ok`, when the repo has no Lithos project, or when the repo is not `current`.

`prior_decision` is the newest completed task about the finding, or covering it: `id`, `title`, `outcome` (up to 1000 characters, as its author wrote it), `resolved_at`, `value` (what the task says the finding measured: the draft's number, unless whoever completed the task corrected it; `null` for a task that did not record it), `about` (the key of the finding the task was filed for, which may be another one in the same file), `verdict` (`refactor`, `accept`, `policy` or `leave`, read from an outcome whose first line is `decision: <word>`; empty where it is not, and then the hub cannot check that a refactor landed) and `created_at` (when the task was filed).

`decision_state` is whether that decision still describes the code. Only `stands` keeps a finding out of the queue.

| `decision_state` | Meaning |
|---|---|
| `none` | no completed task covers the finding |
| `stands` | the history shows no rise since the task was completed. For a task completed before `history_from`: the finding still measures exactly the `value` the task recorded |
| `grew` | the history shows the finding rising, or coming back, after the task was completed: a new question, whatever the task recorded |
| `unverified` | the task was completed before `history_from` and the finding does not measure what the task recorded (or it recorded nothing), so the hub cannot tell whether it changed before the decision or after. Read the code and record the decision again |
| `inapplicable` | the task was filed for a finding that asks a different question (`prior_decision.about`): a task about a size finding cannot settle a cycle or a private reach, nor the reverse, whatever it lists. Decide this finding in a task of its own |
| `not_landed` | the task's outcome opens with `decision: refactor` (`prior_decision.verdict`), it was completed more than 14 days ago (the hub's `[lithos] refactor_grace_days`, 14 by default), and no finding that task decided has got smaller or gone since the task was filed (`prior_decision.created_at`). That is all the hub knows: the measurements show no reduction or removal. The pull request may be closed or still open, or merged without moving the numbers the task tracked, so open the task and its pull request before deciding again. One task is one decision: a refactor that shrank or removed one of its findings has landed for all of them. Not reported where the history does not reach back to the filing, because a refactor before that cannot be seen |
| `null` | Lithos cannot be asked |

## list_exceptions(repo="", needs_decision=False)

Every exception at the tip with `state`: `ok`, `lapsed`, `near_limit`, `retired`, `unused_headroom` (see `exceptions.md`), its `limit`, current `value`, `file`, `reason` and `review`. `blocks_pull_requests` is whether the repo's own checks hold a pull request to the limit: only where it sets `enforce_worsened`. Elsewhere a lapse is reported and nothing stops the code growing further.

## repo_policy(repo)

`limits` (thresholds), `gates` (`enforce_new`, `enforce_worsened`, `enforce_new_edges`: what blocks a pull request there), `policies`, `seam_modules` (the files the repo declares as one module each, whose shared private names are not counted as reaches; empty for most repos), `budgets[]` (each repo-wide count the repo ratchets, with `limit`, measured `actual`, `policy` and `state`: `ok` or `held` at its count, `slack` when the count fell and the budget should follow it down, `breach`, or `unknown` for a key that is not measured or that the kit removed; `note` then says which keys to delete), and `kit`: the canonical and installed kit versions and `drifted_files`. Drifted kit files are fixed by re-applying the kit, never by editing them. The kit is read from the hub's checkout as it stands, not from the measured commit: `kit.read_from` gives its `branch`, `head` and whether it is `dirty`, and when `managed` is false that is someone's working copy, so drift there may be an unmerged branch. Where the hub could not read that checkout, `installed` and `drifted_files` are `null` and `kit.error` says why: nothing was compared, which is not a kit without drift.

## decision_outcomes(repo="")

Not a step of triage: what the decisions made so far say about the guardrails themselves. Read it when someone asks whether a threshold is worth having, and when you write up a triage wave.

It counts every finding a completed Lithos task decided, `by_metric` and `by_repo` (one task that decided five findings counts five times; `tasks` is the number of tasks). Each row has `decided`, `small_sample` (fewer than 10 decided findings: too few to argue from), `alerts` (what the outcomes' `alert:` lines say, and `unrecorded`, over all its verdicts), and under `verdicts` one entry each for `refactor`, `accept`, `policy`, `leave` and `unreadable`:

- `count`. `unreadable` is an outcome whose first line names no decision the hub can read: counted, never dropped.
- `held`: what became of those findings, by what the hub measures now.
- `over`: how far over its threshold the finding was when its task was filed, so a refactor is placed by what it set out to change and not by what it left: `under` (at or below the threshold as it is now), `marginal` (within 25%), `over` (up to double), `far_over`, `unrated` (not known, or a metric with no threshold).
- `alerts`: what the outcomes of that verdict's findings say of the alert. It does not say which of them held: `held` and `alerts` are counted separately.

| `held` | Meaning |
|---|---|
| `resolved` | no longer a finding: under its threshold, or gone |
| `smaller` | still a finding, and smaller now than at the last commit measured before its task was filed. A value that dipped and came back, or rose while the task was open, is not smaller |
| `stands` | still a finding, and it has not grown since the decision |
| `grew` | it rose, or came back, after the decision |
| `lapsed` | accepted, and now over the limit its exception file allows |
| `not_landed` | a decision to refactor that the measurements never showed (see `decision_state`) |
| `unverified` | the hub's history starts after the decision, so it cannot tell |
| `superseded` | a later task decided the same finding again |
| `unknown` | the repo is not measured, or its policy cannot be applied |

`not_held` lists the decisions that are `grew`, `lapsed` or `not_landed`, newest first, each with its `task`: at most 50, and `not_held_total` says how many there are. A decision is judged against the whole of the history the hub keeps, so a dependency older than every window of the work queue is still judged. A finding a task lists and cannot decide (`inapplicable`) is not counted. `left_out` counts the decided findings the hub cannot place: a repo it does not know, or a metric it does not measure. It counts the whole fleet whatever `repo` is, while `complete` and `not_current` are about `repo` alone when one is given. When Lithos cannot be asked every count is `null`.

Reading it:

- Most of a metric's findings end in `accept` or `leave`: the threshold asks a question whose answer is usually "fine as it is". Look at `over` before concluding anything. `marginal` ones are what the triage floor already keeps out of the queue. Many at `over` are a case for a higher threshold in that repo. `far_over` ones are large cohesive code, which is what an exception file is for, and say nothing against the threshold.
- `verdicts.refactor.alerts` mostly `useful`: the threshold is earning its keep. `accept` and `leave` mostly `unhelpful`: it is not. Read `held` beside it, without joining the two: the counts cannot say that the refactors rated useful are the ones that held.
- Many `grew` or `not_landed`: a follow-through problem. Changing the threshold would not fix it.
- Many `unreadable`: the outcomes are not in the form the skill asks for, and the rest of the counts are weaker for it.
- `small_sample`: say so and stop. Ten findings in one file decided by one task are one judgment, not ten.

The counts change nothing by themselves, and you do not act on them: report what they suggest to the person who owns the repo's policy. Never edit a threshold, a gate or a budget because of this view.

## get_source(repo, path, revision="", start=1, limit=400)

Lines of a text file at one commit, at most 1000 a call. Pass `source.path` and `source.revision` from `get_cluster`, on every page, so you read the code its findings describe; for a target whose `function` names a `file`, pass that file with the same revision. `measured` in the answer is the commit the hub describes now: if it differs from `revision`, the hub has moved on, so fetch the cluster again before deciding. With no `revision` you get the measured commit; if `coverage` is `unmeasured`, the default branch. Paths are relative to the project root; anything outside it is refused. Use it to read; make changes in a checkout.

## Errors

A refusal says why: `unknown repo 'x'; the hub knows: ...`, `no cluster ... at the measured commit`, `cannot read ...: file is outside the project`. When the repo is not `current`, a "no cluster" or "no finding" refusal adds the reason (`... that the hub can see: no hub measurement yet`): the thing may exist and simply not be measured, so do not read it as fixed. A bare `Error executing tool <name>` is a hub fault: report it, do not work around it.
