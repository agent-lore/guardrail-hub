"""The Attention page: what across the fleet needs a decision, ranked.

Its own route group (registered onto the app by ``create_app``): the board
for a window of 7, 30, 90 or 180 days, its JSON, and the Lithos task action,
a confirm form that creates one task per finding. The task action is the
hub's one write to an outside service, so its POST is same-origin only,
re-checks for an existing task, and answers with post/redirect/get.

The Decisions page is the same group looking back: what the completed tasks
decided, per metric and repo, and what the hub measures for that code now.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from guardrail_hub import findings, outcomes, triage
from guardrail_hub.errors import LithosError, LithosRefusal
from guardrail_hub.findings import AttentionBoard, ExceptionReview, Finding, FindingHistory
from guardrail_hub.lithos_tasks import Decision, LithosTasks, TaskDraft, TaskRef, baselines
from guardrail_hub.mcp_answers import NOT_HELD_SHOWN, as_recorded, recorded
from guardrail_hub.models import RepoEntry
from guardrail_hub.store import RepoStore

MAX_FORM_BYTES = 64_000
MAX_TITLE = 200
MAX_DESCRIPTION = 20_000

LABELS = {
    "function_complexity": "function complexity",
    "function_length": "function length",
    "module_lines": "module size",
    "component_edge": "dependency",
    findings.COMPONENT_CYCLE: "component cycle",
    findings.MODULE_CYCLE: "module cycle",
    findings.PRIVATE_REACH: "private reaches from other modules",
    findings.TESTS_PRIVATE_IMPORT: "private imports from tests",
}
# What a ratchet finding asks. None takes an exception file: the outcome is a
# change, or a recorded decision to leave it, and the budget follows the count.
_RATCHET_TITLES = {
    findings.COMPONENT_CYCLE: "Break the component cycle {target}",
    findings.MODULE_CYCLE: "Break the module cycle {target}",
    findings.PRIVATE_REACH: "Decide the interface of {target}: other modules use its private names",
    findings.TESTS_PRIVATE_IMPORT: "Test {target} through its interface: tests import its private names",
}
_NO_EXCEPTION = " No exception file accepts this."
_BUDGET_HOLDS = (
    " `[budgets] {key} = {limit}` holds the repo-wide count. When a change removes one, "
    + "measure again: if the count is lower, lower the budget to it in the same pull request. "
    + "Never raise it to make room."
)
_NO_BUDGET = (
    " This repo declares no `[budgets] {key}`, so nothing holds the count: a pull request "
    + "can add another without a check failing."
)
# The members of a cycle all reach each other, so one group can hold several loops.
_MAY_OVERLAP = (
    " Each import among the members is a candidate, not a guarantee: the group can hold "
    + "more than one loop, and removing one import may leave a smaller cycle among the rest."
)
_RATCHET_QUESTIONS = {
    findings.COMPONENT_CYCLE: (
        "**Question:** which dependency in this cycle should not exist? Break it there: invert "
        + "the import, move what both sides need below them, or merge components that are one "
        + "thing. If the cycle is to stay for now, record why."
        + _MAY_OVERLAP
    ),
    findings.MODULE_CYCLE: (
        "**Question:** which import in this cycle should not exist? Break it there: invert it, "
        + "move what both modules need into a third, or merge modules that only make sense "
        + "together. An import inside a function hides a cycle without breaking it."
        + _MAY_OVERLAP
    ),
    findings.PRIVATE_REACH: (
        "**Question:** what is this module's interface? Other modules already use the private "
        + "names listed. Either a name is part of the interface (make it public on purpose, "
        + "with a name fit to be one), or the caller belongs with it (move the code, or declare "
        + "the files one module in `[seams.modules]` if they are). Never rename a name public "
        + "only to move the count."
    ),
    findings.TESTS_PRIVATE_IMPORT: (
        "**Question:** can these tests reach the same behaviour through the module's interface? "
        + "A test that imports a private name breaks on a refactor that changes no behaviour. "
        + "Test through the public surface, or, where the private piece is the thing worth "
        + "testing on its own, make it public on purpose."
    ),
}


def window(days: int) -> int:
    """A supported window; anything else falls back to the default."""
    return days if days in findings.WINDOWS else findings.DEFAULT_WINDOW


def sparkline(trend: tuple[int | None, ...], width: int = 96, height: int = 20) -> str:
    """SVG polyline points for a trend, scaled between its own lowest and highest
    value so a small change shows; a gap (not a finding then) sits at the bottom."""
    present = [v for v in trend if v is not None]
    low, high = (min(present), max(present)) if present else (0, 0)
    points = list(trend) if len(trend) > 1 else [*trend, *trend] or [None, None]
    step = width / (len(points) - 1)

    def y(value: int | None) -> float:
        if value is None:
            return height - 1
        if high == low:
            return height / 2
        return height - 1 - (value - low) / (high - low) * (height - 2)

    return " ".join(f"{i * step:.1f},{y(v):.1f}" for i, v in enumerate(points))


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def same_origin(request: Request, allowed_hosts: frozenset[str]) -> bool:
    """A state-changing request must come from a page this hub served.

    The Origin (or Referer) must match the request's own host, and that host
    must be one the hub answers as: its bind address or loopback. Checking the
    Host header too closes DNS rebinding, where a hostile page renamed to the
    hub's address would otherwise send a matching Host and Origin of its own.
    """
    source = request.headers.get("origin") or request.headers.get("referer") or ""
    host = request.url.hostname or ""
    return bool(source) and host in allowed_hosts and urlsplit(source).netloc == request.url.netloc


async def read_form(request: Request) -> dict[str, str]:
    """A urlencoded form body, bounded while it is read; the last value wins."""
    if not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        raise HTTPException(status_code=415, detail="expected a urlencoded form")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_FORM_BYTES:
        raise HTTPException(status_code=413, detail="form too large")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            raise HTTPException(status_code=413, detail="form too large")
    fields = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
    return {name: values[-1] for name, values in fields.items()}


# ── Task drafts ────────────────────────────────────────────────────────


def _review_title(review: ExceptionReview) -> str | None:
    """A title for an exception that needs a decision (None: the finding decides)."""
    label = LABELS.get(review.metric, review.metric)
    if review.state == "retired":
        return f"Remove the {label} exception for {review.target}: it is no longer needed"
    if review.state in ("lapsed", "near_limit"):
        return f"Decide whether to refactor {review.target} or change its {label} limit"
    return None


def _finding_title(finding: Finding) -> str:
    if finding.metric in _RATCHET_TITLES:
        return _RATCHET_TITLES[finding.metric].format(target=finding.target)
    if finding.metric == "component_edge":
        return f"Review the new dependency {finding.target}"
    verb = "Review the new" if finding.status == "new" else "Reduce the"
    return f"{verb} {LABELS.get(finding.metric, finding.metric)} of {finding.target}"


def _title(finding: Finding | None, review: ExceptionReview | None) -> str:
    """An exception's decision first; otherwise what the finding asks for."""
    titled = _review_title(review) if review is not None else None
    if titled is not None or finding is None:
        return titled or f"Review the exception for {review.target if review else ''}"
    return _finding_title(finding)


def _facts(finding: Finding | None, review: ExceptionReview | None) -> list[str]:
    lines = []
    if finding is not None:
        value = "present" if finding.value is None else f"{finding.value}"
        limit = f" against a threshold of {finding.threshold}" if finding.threshold else ""
        lines += [
            f"- **{LABELS.get(finding.metric, finding.metric)}:** {value}{limit} ({finding.policy} policy)",
            f"- **Status:** {finding.status}, since {finding.since_date.isoformat()} "
            + f"(commit `{finding.since_sha[:12]}`)",
        ]
        if finding.path:
            lines.append(f"- **File:** `{finding.path}`")
    if review is not None:
        limit = "no limit" if review.limit is None else f"limit {review.limit}"
        lines.append(
            f"- **Exception:** {review.state.replace('_', ' ')} ({limit}, now {review.value}); "
            + f"file `{review.file}`"
        )
    return lines


_FULL_EXCEPTION = (
    "**Question:** is it cleaner to refactor along a real seam, or to accept the finding "
    + "with one file in `docs/architecture-exceptions/` (metric, target, reason, review, "
    + "limit)? Do not split code only to meet a number; record the decision and its reasoning."
)


def _review_question(review: ExceptionReview) -> str:
    """What to decide about an existing exception, by its state."""
    where = f"`{review.file or 'the inline exception'}`"
    if review.state == "retired":
        return (
            f"**Question:** remove {where}? Its target no longer needs it (the code is gone "
            + "or back under its threshold)."
        )
    if review.state == "unused_headroom" and review.value is not None:
        return (
            f"**Question:** lower the limit in {where} to {findings.suggested_limit(review.value)} "
            + f"(today's value of {review.value} plus {findings.limit_margin()}%), to lock in "
            + "the gain? Keep more "
            + "headroom only where the code is expected to grow for a reason."
        )
    return (
        "**Question:** is it cleaner to refactor along a real seam, or to change the limit "
        + f"in {where} with its reasoning? Do not split code only to meet a number."
    )


def _finding_question(finding: Finding) -> str:
    """What to decide about a finding with no exception decision pending."""
    if finding.metric in _RATCHET_QUESTIONS:
        key = findings.RATCHETS[finding.metric]
        held = _NO_BUDGET if finding.budget is None else _BUDGET_HOLDS
        return (
            _RATCHET_QUESTIONS[finding.metric]
            + _NO_EXCEPTION
            + held.format(key=key, limit=finding.budget)
        )
    if finding.policy == "invariant":
        return (
            f"**Question:** this is an invariant ({finding.metric}), which no exception can "
            + "accept. Change the code to keep the rule, or revise the architecture explicitly "
            + "in `docs/architecture.toml` and record why."
        )
    if finding.policy == "context":
        return (
            f"**Question:** this is a context finding ({finding.metric}): it is reported for "
            + "awareness and blocks nothing, and needs no exception. Is it worth acting on? "
            + "Record the decision either way."
        )
    if finding.accepted:
        return (
            "**Question:** an exception already accepts this finding. Does that decision still "
            + "hold? If not, change the code and remove the exception file. The kit allows one "
            + "exception per metric and target, so never add a second for this metric; another "
            + "metric on the same target is a finding of its own, with a file of its own."
        )
    if finding.metric == "component_edge":
        return (
            "**Question:** is this dependency right? Remove it, or accept it with one file in "
            + "`docs/architecture-exceptions/` (metric `component_edge`, target, reason, review; "
            + "a dependency exception has no limit)."
        )
    return _FULL_EXCEPTION


def _question(finding: Finding | None, review: ExceptionReview | None) -> str:
    """What the task asks, in terms the kit's exception rules accept: an exception
    that needs a decision first, otherwise the finding by its policy."""
    if review is not None:
        return _review_question(review)
    return _finding_question(finding) if finding is not None else _FULL_EXCEPTION


def draft(
    entry: RepoEntry,
    finding: Finding | None,
    review: ExceptionReview | None,
    hub_url: str,
    days: int = findings.DEFAULT_WINDOW,
) -> TaskDraft:
    """A task for one finding, as the confirm form pre-fills it; its links keep ``days``."""
    subject = finding or review
    if subject is None:
        raise ValueError("a task needs a finding or an exception to be about")
    repo_page = f"{hub_url}repos/{quote(entry.name)}"
    key = f"{entry.name}|{subject.metric}|{subject.target}"
    description = "\n".join(
        [
            f"Raised from the guardrail hub for **{entry.name}**: `{subject.target}`.",
            "",
            *_facts(finding, review),
            "",
            _question(finding, review),
            "",
            f"- Repo page: {repo_page}",
            f"- Attention page: {hub_url}attention?{urlencode({'repo': entry.name, 'days': days})}",
        ]
    )
    return TaskDraft(
        title=f"{entry.name}: {_title(finding, review)}"[:MAX_TITLE],
        description=description,
        project=entry.lithos_project,
        finding_key=key,
        metadata={
            "repo": entry.name,
            "metric": subject.metric,
            "target": subject.target,
            "filed_from": "guardrail-hub",
            "priority": "low",
            **baselines({key: subject.value}),
        },
    )


# ── Routes ─────────────────────────────────────────────────────────────

router = APIRouter()


@dataclass(frozen=True)
class _Deps:
    store: RepoStore
    templates: Jinja2Templates
    lithos: LithosTasks | None
    allowed_hosts: frozenset[str]
    # How long a decision to refactor has to show in the measurements.
    grace: datetime.timedelta
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)


def register(
    app: FastAPI,
    store: RepoStore,
    templates: Jinja2Templates,
    lithos: LithosTasks | None,
    bind_host: str,
    grace: datetime.timedelta,
) -> None:
    """Add the Attention routes to ``app``; ``bind_host`` is the hub's own address.

    ``grace`` is how long a decision to refactor has to show in the measurements.
    """
    templates.env.globals["sparkline"] = sparkline
    templates.env.globals["finding_labels"] = LABELS
    app.state.attention = _Deps(store, templates, lithos, LOOPBACK_HOSTS | {bind_host}, grace)
    app.include_router(router)


def _deps(request: Request) -> _Deps:
    return request.app.state.attention


def _entries(store: RepoStore, repo: str) -> list[RepoEntry]:
    if not repo:
        return list(store.entries)
    entry = store.entry(repo)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"unknown repo {repo!r}")
    return [entry]


async def _board(store: RepoStore, days: int, repo: str) -> AttentionBoard:
    entries = _entries(store, repo)
    histories = await asyncio.gather(
        *(asyncio.to_thread(store.findings_history, e) for e in entries)
    )
    hotspots = await asyncio.gather(*(asyncio.to_thread(store.hotspots, e) for e in entries))
    rows = [(e.name, h, s) for e, h, s in zip(entries, histories, hotspots, strict=True)]
    return findings.attention_board(rows, days, datetime.date.today())


def _provisional(store: RepoStore, repo: str) -> list[findings.Coverage]:
    """The repos whose history is still being measured: what is new or worse
    in them is not settled until it is (``Coverage.provisional``)."""
    covered = (store.findings_coverage(entry) for entry in _entries(store, repo))
    return [cover for cover in covered if cover.provisional()]


def measured_fleet(store: RepoStore, decided: Iterable[str]) -> dict[str, outcomes.Measured]:
    """Every repo as judging the decisions about ``decided`` (finding keys)
    needs it (``outcomes.tally``).

    From each repo's whole history, not a window's findings: a decision is
    about its finding however old either is.
    """
    today = datetime.date.today()
    wanted = outcomes.decided_in(decided)
    fleet = {}
    for entry in store.entries:
        history = store.findings_history(entry)
        cover = findings.coverage(entry.name, history)
        fleet[entry.name] = outcomes.measured(history, cover, today, wanted.get(entry.name, ()))
    return fleet


async def _open_tasks(lithos: LithosTasks | None) -> tuple[dict[str, TaskRef], str]:
    if lithos is None:
        return {}, ""
    try:
        return await lithos.open_tasks(), ""
    except LithosError as exc:
        return {}, str(exc)


async def _decisions(deps: _Deps, repo: str, days: int) -> tuple[dict[str, Decision], str]:
    """The recorded decisions that still stand, by finding, and why they are unknown.

    The same rule as the agents' work queue (``triage.settled``): a decision
    stops counting once its finding grows again. Every finding at the tip is
    checked, accepted ones included, so a row reads the same in every window
    and whichever list it appears in.
    """
    if deps.lithos is None:
        return {}, ""
    try:
        recorded = await deps.lithos.decisions()
    except LithosError as exc:
        return {}, str(exc)
    decided_on = as_recorded(recorded)
    name = repo if deps.store.entry(repo) is not None else None
    rows, covered = await asyncio.to_thread(deps.store.fleet_findings, name, days)
    at_tip = frozenset[str]().union(*(c.at_tip for c in covered))
    shown = triage.landed(rows, decided_on, at_tip)
    standing = (f for f in rows if triage.settled(f, decided_on, shown=shown, grace=deps.grace))
    return {f.key: recorded[f.key] for f in standing}, ""


def _usable(history: FindingHistory | None) -> FindingHistory:
    """A history a task may be raised from: measured, current, and policy-valid (else 409)."""
    if history is None:
        raise HTTPException(status_code=409, detail="this repo is not measured yet")
    if history.error:
        raise HTTPException(
            status_code=409, detail=f"this repo's policy is invalid: {history.error}"
        )
    if not history.current:
        raise HTTPException(
            status_code=409,
            detail=f"the newest commit {history.head[:12]} is not measured yet; try again shortly",
        )
    return history


async def _subject(
    store: RepoStore, entry: RepoEntry, metric: str, target: str, days: int
) -> tuple[Finding | None, ExceptionReview | None]:
    """The finding and/or the exception a task would be about, at the newest commit."""
    history = _usable(await asyncio.to_thread(store.findings_history, entry))
    churn = {h.module: h.churn for h in await asyncio.to_thread(store.hotspots, entry)}
    rows = findings.repo_findings(history, days, datetime.date.today(), churn)
    finding = findings.find(rows, f"{entry.name}|{metric}|{target}")
    review = next(
        (
            r
            for r in findings.exception_reviews(history)
            if (r.metric, r.target) == (metric, target)
        ),
        None,
    )
    if finding is None and review is None:
        raise HTTPException(status_code=404, detail="no such finding at the tip")
    return finding, review


def _task_target(deps: _Deps, repo: str) -> tuple[RepoEntry, LithosTasks]:
    """The repo a task is for, refused unless Lithos and its project are configured."""
    entry = deps.store.entry(repo)
    if deps.lithos is None or entry is None or not entry.lithos_project:
        raise HTTPException(status_code=404, detail="no Lithos project for this repo")
    return entry, deps.lithos


@router.get("/attention", response_class=HTMLResponse)
async def attention_page(
    request: Request, days: int = findings.DEFAULT_WINDOW, repo: str = "", created: str = ""
) -> HTMLResponse:
    deps = _deps(request)
    board = await _board(deps.store, window(days), repo)
    tasks, lithos_error = await _open_tasks(deps.lithos)
    decisions, decisions_error = (
        ({}, "") if lithos_error else await _decisions(deps, repo, window(days))
    )
    return deps.templates.TemplateResponse(
        request,
        "attention.html",
        {
            "active_view": "attention",
            "board": board,
            "provisional": await asyncio.to_thread(_provisional, deps.store, repo),
            "decisions": decisions,
            "decisions_error": decisions_error,
            "windows": findings.WINDOWS,
            "repo": repo,
            "repos": [e.name for e in deps.store.entries],
            "tasks": tasks,
            "lithos_enabled": deps.lithos is not None,
            "lithos_error": lithos_error,
            "projects": {e.name: e.lithos_project for e in deps.store.entries},
            "created": created,
            "labels": LABELS,
        },
    )


async def _tally(deps: _Deps) -> tuple[outcomes.Tally | None, str]:
    """Every decided finding and what became of it; None and why when Lithos cannot say."""
    if deps.lithos is None:
        return None, ""
    try:
        log = await deps.lithos.decision_log()
    except LithosError as exc:
        return None, str(exc)
    fleet = await asyncio.to_thread(measured_fleet, deps.store, [key for key, _ in log])
    said = [(key, recorded(decision)) for key, decision in log]
    return outcomes.tally(said, fleet, grace=deps.grace), ""


@router.get("/decisions", response_class=HTMLResponse)
async def decisions_page(request: Request, repo: str = "") -> HTMLResponse:
    """What was decided about findings, per metric and repo, and whether it held."""
    deps = _deps(request)
    entries = _entries(deps.store, repo)
    tally, lithos_error = await _tally(deps)
    kept = [o for o in (tally.outcomes if tally else ()) if not repo or o.repo == repo]
    shown = outcomes.Tally(tuple(kept))
    covered = [
        findings.coverage(e.name, await asyncio.to_thread(deps.store.findings_history, e))
        for e in entries
    ]
    return deps.templates.TemplateResponse(
        request,
        "decisions.html",
        {
            "active_view": "decisions",
            "repo": repo,
            "repos": [e.name for e in deps.store.entries],
            "lithos_enabled": deps.lithos is not None,
            "lithos_error": lithos_error,
            "not_current": [c for c in covered if not c.complete],
            "left_out": tally.left_out if tally else 0,
            "tasks": shown.tasks,
            "total": outcomes.count("all", kept),
            "by_metric": outcomes.split(kept, "metric"),
            "by_repo": outcomes.split(kept, "repo"),
            "not_held": shown.not_held[:NOT_HELD_SHOWN],
            "not_held_total": len(shown.not_held),
            "verdicts": outcomes.VERDICT_ORDER,
            "held_order": outcomes.HELD_ORDER,
            "alert_order": outcomes.ALERT_ORDER,
            "held_titles": outcomes.HELD_MEANS,
            "not_held_states": outcomes.NOT_HELD,
            "band_order": outcomes.BAND_ORDER,
            "band_titles": outcomes.BAND_MEANS,
            "min_sample": outcomes.MIN_SAMPLE,
        },
    )


@router.get("/attention.json")
async def attention_json(
    request: Request, days: int = findings.DEFAULT_WINDOW, repo: str = ""
) -> JSONResponse:
    board = await _board(_deps(request).store, window(days), repo)
    return JSONResponse(_jsonable(dataclasses.asdict(board)))


@router.get("/attention/task", response_class=HTMLResponse)
async def task_form(
    request: Request, repo: str, metric: str, target: str, days: int = findings.DEFAULT_WINDOW
) -> HTMLResponse:
    deps = _deps(request)
    entry, lithos = _task_target(deps, repo)
    finding, review = await _subject(deps.store, entry, metric, target, window(days))
    tasks, lithos_error = await _open_tasks(lithos)
    proposal = draft(entry, finding, review, str(request.base_url), window(days))
    form = {"repo": repo, "metric": metric, "target": target, "days": str(window(days))}
    return _task_page(request, proposal, tasks.get(proposal.finding_key), lithos_error, form)


def _task_page(
    request: Request,
    proposal: TaskDraft,
    existing: TaskRef | None,
    lithos_error: str,
    form: dict[str, str],
    status_code: int = 200,
    refused: bool = False,
) -> HTMLResponse:
    """The confirm form; after a failed create it keeps the operator's edits.

    ``refused``: Lithos answered and said no (its message says why), as
    opposed to being unreachable."""
    return _deps(request).templates.TemplateResponse(
        request,
        "attention_task.html",
        {
            "active_view": "attention",
            "draft": proposal,
            "existing": existing,
            "lithos_error": lithos_error,
            "lithos_refused": refused,
            "repo": form.get("repo", ""),
            "metric": form.get("metric", ""),
            "target": form.get("target", ""),
            "days": form.get("days", str(findings.DEFAULT_WINDOW)),
        },
        status_code=status_code,
    )


@router.post("/attention/task")
async def task_create(request: Request) -> Response:
    deps = _deps(request)
    if not same_origin(request, deps.allowed_hosts):
        raise HTTPException(status_code=403, detail="cross-origin request refused")
    form = await read_form(request)
    days = window(int(form["days"]) if form.get("days", "").isdigit() else 0)
    entry, lithos = _task_target(deps, form.get("repo", ""))
    finding, review = await _subject(
        deps.store, entry, form.get("metric", ""), form.get("target", ""), days
    )
    proposal = _confirmed(draft(entry, finding, review, str(request.base_url), days), form)
    try:
        made = await _create_once(deps, lithos, proposal)
    except LithosError as exc:
        refused = isinstance(exc, LithosRefusal)
        return _task_page(request, proposal, None, str(exc), form, 502, refused)
    query = urlencode({"repo": entry.name, "days": days, "created": made.id})
    return RedirectResponse(f"/attention?{query}", status_code=303)


async def _create_once(deps: _Deps, lithos: LithosTasks, proposal: TaskDraft) -> TaskRef:
    """One task per finding: overlapping submits (a double click during a slow
    call) wait on one lock per finding and recheck before creating."""
    async with deps.locks.setdefault(proposal.finding_key, asyncio.Lock()):
        existing = (await lithos.open_tasks()).get(proposal.finding_key)
        return existing or await lithos.create(proposal)


def _confirmed(proposal: TaskDraft, form: dict[str, str]) -> TaskDraft:
    """The draft with the operator's edits to its title and description."""
    title = form.get("title", "").strip()[:MAX_TITLE] or proposal.title
    description = form.get("description", "").strip()[:MAX_DESCRIPTION] or proposal.description
    return dataclasses.replace(proposal, title=title, description=description)


def _jsonable(value: Any) -> Any:
    """Dataclass dicts with dates as ISO strings, for the JSON endpoint."""
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime.date):
        return value.isoformat()
    return value
