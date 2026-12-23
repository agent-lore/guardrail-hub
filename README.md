# guardrail-hub

Canonical home of the "diagrams as tests" architecture guardrail kit, plus a
local web dashboard that traces architecture metrics, budgets, and diagrams
across every repo the kit is installed in.

Two jobs:

1. **Canonical kit + installer** — `kit/` holds the one true copy of the
   guardrail toolkit (`tests/guardrail/`, `scripts/metrics_*.py`).
   `guardrail-hub apply <repo>` ports it to a new project, prefilling
   `docs/architecture.toml` from the target's import-linter contracts.
   `--language cpp` ports it to a C++ project instead: the same generators run
   over the quoted-`#include` graph (no compiler needed), with Python-only
   views (domain model, complexity) omitted or zeroed.
2. **Dashboard** — `guardrail-hub serve` reads your locally checked-out repos
   (registered in an XDG config), measures every mainline commit of each with
   the canonical analyzer (cached locally, so repos never commit a metrics
   snapshot), and serves metric trends, cross-repo
   comparisons, budget traffic-lights, rendered diagrams, a kit-drift panel,
   per-repo hotspots (mainline churn x complexity, and how much of the churn
   was fixes), and a fleet-wide budget
   ledger (every ratchet raise/lower, mined from architecture.toml history).
   With Lithos configured, a Decisions page counts what the completed finding
   tasks decided (refactor, accept, policy, leave) per metric and repo, and
   whether each decision held.
   Monorepos register one entry per kit instance via `subdir` (see
   `config.example.toml`).

## Installation

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

## Configuration

The repo registry lives outside this repo. Copy `config.example.toml` to
`~/.config/guardrail-hub/config.toml` (or `$XDG_CONFIG_HOME/guardrail-hub/`)
and adjust the paths. A `./config.toml` in the CWD overrides it for
development; `GUARDRAIL_HUB_CONFIG=<path>` overrides everything.

## Quick start

```bash
make run                      # serve the dashboard on http://127.0.0.1:8600
uv run guardrail-hub drift    # kit drift report in the terminal
uv run guardrail-hub measure  # measure new mainline commits now (serve does it in the background)
uv run guardrail-hub apply ~/src/new-project   # port the kit to a new repo
uv run guardrail-hub upgrade --all --dry-run   # what a kit upgrade would change in each registered repo
uv run guardrail-hub upgrade --repo lithos     # do it, in that working copy only (no commit, no push)
uv run guardrail-hub apply ~/src/robot/client --language cpp --root-package agent
```

For startup at boot and operation after logout, see
[Run as a systemd user service](docs/user-service.md). The guide includes example
units, a dedicated installation, optional GitHub authentication, and explicit
upgrade and rollback steps.

## Agent access (MCP)

The running dashboard also serves a read-only MCP endpoint at `/mcp`
(streamable HTTP), so a coding agent can ask the hub what needs a decision
instead of reading its pages:

```bash
claude mcp add --transport http guardrail-hub http://127.0.0.1:8600/mcp
```

| Tool | Answers |
|---|---|
| `fleet_status` | each repo's coverage, open findings, clusters and gates |
| `work_queue` | the ranked decisions to make, one cluster per file |
| `get_cluster` | the evidence for one decision: findings, trends, exceptions, churn, co-changes, policy |
| `list_findings` / `get_finding` | individual findings; one finding with a Lithos task draft |
| `list_exceptions` | accepted exceptions and which need a decision |
| `repo_policy` | a repo's thresholds, gates and kit drift |
| `decision_outcomes` | what was decided so far per metric and repo, and whether it held |
| `get_source` | a file at the commit the findings describe |

Findings are grouped into clusters because a decision is about a file, not a
number, and standing findings within 25% of their threshold stay below the
queue: they need neither a refactor nor an exception file. Every answer says
which commit it describes, and task fields are `null` (with `lithos.state`
saying why) when Lithos cannot be asked.

Add `--scope user` to register it for every project, not only the current one.

The endpoint has no authentication, like the dashboard. To reach it from other
machines, serve on `0.0.0.0` (or one interface's address) and use the machine's
name in the URL: `serve --host 0.0.0.0`, or `[server] host` in the registry.
Under the systemd unit, change `--host` in its `ExecStart`, which overrides the
registry; [Serve the local network](docs/user-service.md#serve-the-local-network)
has the steps and what they expose. Do it only on a network you trust, since
the hub serves the registered repos' source. Bound to loopback, the endpoint
refuses requests addressed to any other host name.

The `guardrails` agent skill (`agent-skills/`) teaches an agent to use these
tools together with the kit vendored in each repo.

## Development

```bash
make install     # uv sync
make fmt         # auto-format with ruff
make lint        # ruff check + format check
make typecheck   # pyright (standard mode)
make test        # unit tests
make check       # lint + typecheck + test — the definition of done
make diagrams    # regenerate docs/generated/ (the hub dogfoods its own kit)
```

See `AGENTS.md` for the full development guide.

## Quality review

Kit 1.6 records measurement provenance and all function identities. The dashboard
preserves individual commits, distinguishes missing/unsupported/stale data, labels
hotspot calculation methods, and compares two revisions with dependency, domain,
function, policy, and budget changes. Historical source links open the selected
revision.

Policies distinguish invariants from review thresholds. Bounded exceptions record
why cohesive code should remain together; optional changed-code gates require a
comparable baseline. Coverage, mutation results, and intervention outcomes can be
recorded with explicit scope and evidence. Test/source ratio is only a volume
statistic. See [the quality guide](docs/quality-guide.md) for the configuration,
evidence format, and upgrade sequence.

From kit 1.7 only the diagrams and component pages stay in Git. The metrics
snapshot changed in nearly every commit, so a committed copy made parallel pull
requests conflict; it is now measured on demand. CI measures a pull request's
base and head in the same job, and the hub measures each mainline commit and
caches the result under `~/.local/share/guardrail-hub/metrics/`. Because every
point comes from the same analyzer, a kit upgrade re-measures the history
instead of leaving a break in the trend. Accepted findings are recorded one per
file under `docs/architecture-exceptions/` for the same reason: two pull
requests never edit the same lines.

The hub runs a [changed-code enforcement pilot](docs/enforcement-pilot.md): new
and worsened entity findings block PRs unless a bounded exception accepts them.
Existing findings remain visible. The pilot documents the baseline decisions,
local check command, and criteria for evaluating usefulness before fleet rollout.

Development checks require Python 3.12 and Node.js 22 (chart regression tests).
