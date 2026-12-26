"""The FastAPI dashboard: overview, per-repo detail, docs, compare, drift.

Server-rendered Jinja2 pages in the lithos-lens house style; charts hydrate
client-side from the ``history.json`` endpoints (uPlot) and Mermaid renders
diagram fences in the browser. All repo access goes through the ``RepoStore``
cache and runs in worker threads so one slow ``git`` never blocks the loop.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from guardrail_hub import docs_render, web_attention, web_mcp
from guardrail_hub.budget_ledger import raise_counts
from guardrail_hub.config import HubConfig, LithosConfig, load_config
from guardrail_hub.coverage_notes import LOOKBACK, Published
from guardrail_hub.drift import compare_repo
from guardrail_hub.errors import RepoAccessError
from guardrail_hub.findings import RepoSummary
from guardrail_hub.history import extract, series
from guardrail_hub.kit import kit_version
from guardrail_hub.lithos_tasks import LithosTasks, McpLithosTasks
from guardrail_hub.logging_setup import configure_logging
from guardrail_hub.models import BudgetEvent, DriftReport, RepoEntry, RepoSnapshot
from guardrail_hub.store import RepoStore, StoreFactory

logger = logging.getLogger(__name__)

PACKAGE_ROOT = Path(__file__).resolve().parent
TEMPLATE_DIR = PACKAGE_ROOT / "templates"
STATIC_DIR = PACKAGE_ROOT / "static"

MAX_FILE_BYTES = 2_000_000


def _served_text(
    target: Path | None, limit: int | None = None, errors: str = "strict"
) -> str | None:
    """The text of a repo file a route may show, None where there is none to
    show: no such file (``target`` is None for a path outside the repo), one
    over ``limit`` bytes, one that is not text, or a checkout that cannot be
    read. A route answers that with 404, never 500."""
    try:
        if target is None or not target.is_file():
            return None
        if limit is not None and target.stat().st_size > limit:
            return None
        return target.read_text(encoding="utf-8", errors=errors)
    except (OSError, UnicodeDecodeError):
        return None


# Default trend keys — identical to the kit's metrics_history DEFAULT_KEYS
# (test_web asserts equality, so edit both together).
TREND_KEYS = [
    "graph.cross_component_edges",
    "graph.cross_component_module_edges",
    "graph.component_cycles.count",
    "graph.module_cycle_count",
    "graph.tier_skipping_edges",
    "size.modules_over_800.count",
    "size.max_module_lines",
    "size.total_sloc",
    "complexity.functions_over_10",
    "complexity.p90",
    "complexity.max",
    "seams.cross_module_private_refs",
    "seams.tests_private_imports",
    "suppressions.type_ignores",
    "suppressions.lint_suppressions",
    "suppressions.no_cover_pragmas",
    "suppressions.skipped_tests",
    "quality.branch_coverage.value",
    "quality.mutation.value",
]

# Headline metrics for the overview cards and the compare table — a curated
# subset of TREND_KEYS plus the non-trend surface counts (domain/mcp).
COMPARE_ROWS = [
    ("graph.cross_component_edges", "Cross-component edges"),
    ("graph.cross_component_module_edges", "Module-level cross edges"),
    ("graph.component_cycles.count", "Component cycles"),
    ("graph.module_cycle_count", "Module cycles"),
    ("graph.tier_skipping_edges", "Tier-skipping edges"),
    ("size.total_sloc", "Total SLOC"),
    ("size.max_module_lines", "Largest module (lines)"),
    ("size.modules_over_800.count", "Modules > 800 lines"),
    ("complexity.functions_over_10", "Functions cx > 10"),
    ("complexity.p90", "Complexity p90"),
    ("seams.cross_module_private_refs", "Private-access refs"),
    ("domain.models", "Domain models"),
    ("quality.branch_coverage.value", "Branch coverage (%; check scope)"),
    ("quality.mutation.value", "Mutation score (%; check scope)"),
    ("mcp.tools", "MCP tools"),
]


def _worst_level(snapshot: RepoSnapshot) -> str:
    order = ("breach", "unknown", "slack", "held", "ok")
    levels = {b.level for b in snapshot.budgets if b.policy == "invariant"}
    if "breach" not in levels and any(
        b.level == "breach" and b.policy == "review" for b in snapshot.budgets
    ):
        return "review"
    return next((level for level in order if level in levels), "unknown")


_GATES = (("enforce_new", "new"), ("enforce_worsened", "worse"), ("enforce_new_edges", "edges"))


def _gates(snapshot: RepoSnapshot) -> list[tuple[str, bool]]:
    """Each changed-code gate and whether it blocks. A hub measurement carries the
    policy read at its commit; a committed snapshot may predate today's toml,
    so that is read instead (as ``RepoStore.quality`` does)."""
    if snapshot.source == "hub":
        review = (snapshot.metrics or {}).get("review", {})
    else:
        review = snapshot.architecture.get("review", {})
    if not isinstance(review, Mapping):
        review = {}
    return [(label, bool(review.get(key))) for key, label in _GATES]


def _measure_and_warm(store: RepoStore, name: str | None = None) -> None:
    """Measure what is new, then build the findings the pages read, off the request path."""
    store.measuring.backfill(name)
    store.warm_findings()


async def _measure_after(fetches: list[asyncio.Task[None]], store: RepoStore) -> None:
    """The startup measuring pass: wait for the clones, then measure what is new."""
    await asyncio.gather(*fetches, return_exceptions=True)
    await asyncio.to_thread(_measure_and_warm, store)


async def _summaries(store: RepoStore) -> dict[str, RepoSummary | None]:
    """Each repo's findings summary for its overview card (cached in the store)."""
    found = await asyncio.gather(
        *(asyncio.to_thread(store.attention_summary, e) for e in store.entries)
    )
    return {entry.name: summary for entry, summary in zip(store.entries, found, strict=True)}


async def _published(store: RepoStore) -> dict[str, Published]:
    """Whether each repo publishes test coverage, for its overview card."""

    def at_measured(entry: RepoEntry) -> Published:
        return store.tests_published(entry, store.findings_coverage(entry).measured)

    found = await asyncio.gather(*(asyncio.to_thread(at_measured, e) for e in store.entries))
    return {entry.name: tests for entry, tests in zip(store.entries, found, strict=True)}


def _measure_in_background(app: FastAPI, store: RepoStore, name: str | None = None) -> None:
    """Measure newly fetched commits off the request path (a no-op when disabled)."""
    if store.measuring.enabled:
        task = asyncio.create_task(asyncio.to_thread(_measure_and_warm, store, name))
        app.state.measure_tasks.add(task)  # the set keeps the task alive
        task.add_done_callback(app.state.measure_tasks.discard)


LithosFactory = Callable[[LithosConfig], LithosTasks]

# How long a stop waits for requests still being answered, and then as long
# again for the measuring pass. The web server runs the app's own shutdown
# (which ends the pass) only after the requests, and with no limit one request
# that never ends holds the process until it is killed.
STOP_GRACE_S = 5
_STOP_POLL_S = 0.05


async def _stop_measuring(store: RepoStore) -> None:
    """Tell every running measurement to stop (the pass, and one a request
    asked for), and wait (so long, no longer) until they have.

    The process ends as soon as the app's shutdown returns, and a measurement it
    cuts off leaves its analyzer running and the tree it exported on disk. The stop
    is asked for here, on the event loop, and not on a worker thread: the
    thread pool may be full of the very work that is being stopped.
    """
    deadline = time.monotonic() + STOP_GRACE_S
    while not store.measuring.stop():
        if time.monotonic() > deadline:
            logger.warning("measuring had not stopped after %s s", STOP_GRACE_S)
            return
        await asyncio.sleep(_STOP_POLL_S)


def create_app(
    config: HubConfig,
    store_factory: StoreFactory | None = None,
    lithos_factory: LithosFactory | None = None,
) -> FastAPI:
    store = (store_factory or RepoStore)(config)
    lithos = (lithos_factory or McpLithosTasks)(config.lithos) if config.lithos.enabled else None

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Kick off the initial clone/fetch of every managed checkout without
        # blocking startup; until a clone lands its card shows an error badge.
        fetches: list[asyncio.Task[None]] = []
        if config.checkouts.enabled:
            fetches = app.state.fetch_tasks = [
                asyncio.create_task(asyncio.to_thread(store.refresh, entry.name))
                for entry in config.repos
            ]
        if store.measuring.enabled:
            app.state.measure_tasks.add(asyncio.create_task(_measure_after(fetches, store)))
        async with web_mcp.running(app):
            yield
        await _stop_measuring(store)

    app = FastAPI(title="Guardrail Hub", lifespan=_lifespan)
    app.state.measure_tasks = set()  # background measuring passes, kept alive here
    templates = Jinja2Templates(directory=TEMPLATE_DIR)
    templates.env.filters["short"] = lambda sha: sha[:7]
    templates.env.globals["kit_version"] = kit_version()

    def _entry_or_404(name: str) -> RepoEntry:
        entry = store.entry(name)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"unknown repo {name!r}")
        return entry

    async def _snapshots() -> list[RepoSnapshot]:
        return list(
            await asyncio.gather(*(asyncio.to_thread(store.snapshot, e) for e in store.entries))
        )

    @app.get("/health")
    async def health() -> JSONResponse:
        snapshots = await _snapshots()
        return JSONResponse(
            {
                "ok": True,
                "repos": {
                    s.entry.name: {
                        "present": s.status.present,
                        "branch": s.status.branch,
                        "dirty": s.status.dirty,
                        "error": s.status.error,
                        "managed": s.status.managed,
                        "fetched_at": s.status.fetched_at,
                        "fetch_error": s.status.fetch_error,
                    }
                    for s in snapshots
                },
            }
        )

    @app.get("/", response_class=HTMLResponse)
    async def overview(request: Request) -> HTMLResponse:
        snapshots = await _snapshots()
        families: dict[str, list[RepoSnapshot]] = {}
        for snapshot in snapshots:
            families.setdefault(snapshot.entry.family, []).append(snapshot)
        return templates.TemplateResponse(
            request,
            "overview.html",
            {
                "active_view": "overview",
                "families": families,
                "extract": extract,
                "worst_level": _worst_level,
                "gates": _gates,
                "summaries": await _summaries(store),
                "published": await _published(store),
                "notes_searched": LOOKBACK,
            },
        )

    @app.get("/repos/{name}", response_class=HTMLResponse)
    async def repo_detail(request: Request, name: str) -> HTMLResponse:
        entry = _entry_or_404(name)
        snapshot = await asyncio.to_thread(store.snapshot, entry)
        points = await asyncio.to_thread(store.history, entry)
        drift = await asyncio.to_thread(compare_repo, entry)
        ledger = await asyncio.to_thread(store.ledger, entry) or ()
        coupling = await asyncio.to_thread(store.coupling, entry)
        hotspots = await asyncio.to_thread(store.hotspots, entry)
        quality = await asyncio.to_thread(store.quality, entry)
        coverage = await asyncio.to_thread(store.findings_coverage, entry)
        return templates.TemplateResponse(
            request,
            "repo.html",
            {
                "active_view": "overview",
                "snapshot": snapshot,
                "measuring": store.measuring.enabled,
                # Older commits a running pass has not reached are no points yet.
                "pending_count": max(
                    coverage.pending, sum(1 for p in points if p.status == "pending")
                ),
                "measured_count": sum(1 for p in points if p.status == "measured"),
                "failed_count": sum(1 for p in points if p.status == "invalid"),
                "history_count": len(points),
                "drift": drift,
                "trend_keys": TREND_KEYS,
                "extract": extract,
                "hotspots": hotspots[:10],
                "quality": quality,
                "findings": await asyncio.to_thread(store.repo_findings, entry),
                "coverage": coverage,
                "tests": await asyncio.to_thread(store.tests_published, entry, coverage.measured),
                "notes_searched": LOOKBACK,
                "history_points": points,
                "coupling": coupling,
                "ledger": list(reversed(ledger))[:10],
            },
        )

    @app.get("/repos/{name}/history.json")
    async def api_history(name: str, keys: str = "") -> JSONResponse:
        entry = _entry_or_404(name)
        points = await asyncio.to_thread(store.history, entry)
        wanted = [k.strip() for k in keys.split(",") if k.strip()] or TREND_KEYS
        return JSONResponse(series(points, wanted))

    @app.get("/repos/{name}/docs/{doc_path:path}", response_class=HTMLResponse)
    async def doc_view(request: Request, name: str, doc_path: str) -> HTMLResponse:
        entry = _entry_or_404(name)
        generated = entry.root / "docs" / "generated"
        target = docs_render.contained(generated, generated / doc_path)
        text = _served_text(target) if target is not None and target.suffix == ".md" else None
        if text is None:
            raise HTTPException(status_code=404, detail="no such generated doc")
        body = docs_render.render_markdown(text, name, doc_path)
        return templates.TemplateResponse(
            request,
            "doc.html",
            {
                "active_view": "overview",
                "repo_name": name,
                "doc_path": doc_path,
                "body": body,
                "needs_mermaid": 'class="mermaid"' in body,
            },
        )

    @app.get("/repos/{name}/file/{file_path:path}", response_class=HTMLResponse)
    async def repo_file(request: Request, name: str, file_path: str) -> HTMLResponse:
        entry = _entry_or_404(name)
        target = docs_render.contained(entry.root, entry.root / file_path)
        inside_git = ".git" in Path(file_path).parts
        text = None if inside_git else _served_text(target, MAX_FILE_BYTES, "replace")
        if target is None or text is None:
            raise HTTPException(status_code=404, detail="no such file")
        if target.suffix == ".md":
            body = docs_render.render_markdown(text, name, f"../../{file_path}")
        else:
            body = docs_render.render_plain(text)
        return templates.TemplateResponse(
            request,
            "doc.html",
            {
                "active_view": "overview",
                "repo_name": name,
                "doc_path": file_path,
                "body": body,
                "needs_mermaid": 'class="mermaid"' in body,
            },
        )

    @app.get("/compare", response_class=HTMLResponse)
    async def compare(request: Request, key: str = "graph.cross_component_edges") -> HTMLResponse:
        snapshots = await _snapshots()
        rows = [
            (dotted, label, [extract(s.metrics, dotted) if s.metrics else None for s in snapshots])
            for dotted, label in COMPARE_ROWS
        ]
        return templates.TemplateResponse(
            request,
            "compare.html",
            {
                "active_view": "compare",
                "snapshots": snapshots,
                "rows": rows,
                "selected_key": key,
                "trend_keys": TREND_KEYS,
            },
        )

    @app.get("/compare/history.json")
    async def api_compare_history(key: str = "graph.cross_component_edges") -> JSONResponse:
        payload = {}
        for entry in store.entries:
            points = await asyncio.to_thread(store.history, entry)
            data = series(points, [key])
            payload[entry.name] = {
                "dates": data["dates"],
                "timestamps": data["timestamps"],
                "shas": data["shas"],
                "statuses": data["value_statuses"][key],
                "values": data["series"][key],
                "config_from": data["config_from"],
            }
        return JSONResponse({"key": key, "repos": payload})

    @app.get("/repos/{name}/revision/{revision}/file/{file_path:path}", response_class=HTMLResponse)
    async def revision_file(
        request: Request, name: str, revision: str, file_path: str
    ) -> HTMLResponse:
        entry = _entry_or_404(name)
        try:
            text = await asyncio.to_thread(store.revision_file, entry, revision, file_path)
        except RepoAccessError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return templates.TemplateResponse(
            request,
            "doc.html",
            {
                "active_view": "overview",
                "repo_name": name,
                "doc_path": f"{revision[:12]}:{file_path}",
                "body": docs_render.render_plain(text),
                "needs_mermaid": False,
            },
        )

    async def _comparison(name: str, base: str, head: str) -> tuple[dict, tuple]:
        entry = _entry_or_404(name)
        points = await asyncio.to_thread(store.history, entry)
        # No head named: the default branch. No base named: the store picks
        # the revision before head, never head itself.
        result = await asyncio.to_thread(store.comparison, entry, base, head)
        return result, points

    @app.get("/repos/{name}/changes", response_class=HTMLResponse)
    async def revision_changes(
        request: Request, name: str, base: str = "", head: str = ""
    ) -> HTMLResponse:
        result, points = await _comparison(name, base, head)
        return templates.TemplateResponse(
            request,
            "changes.html",
            {
                "active_view": "overview",
                "repo_name": name,
                "comparison": result,
                "chosen": {"base": base, "head": head},
                "points": points,
                "commits": await asyncio.to_thread(store.mainline_commits, _entry_or_404(name)),
            },
        )

    @app.get("/repos/{name}/changes.json")
    async def api_revision_changes(name: str, base: str = "", head: str = "") -> JSONResponse:
        result, _ = await _comparison(name, base, head)
        return JSONResponse(result)

    @app.get("/ledger", response_class=HTMLResponse)
    async def ledger_panel(request: Request) -> HTMLResponse:
        read = await asyncio.gather(*(asyncio.to_thread(store.ledger, e) for e in store.entries))
        found = list(zip(store.entries, read, strict=True))
        # A ledger that could not be read is named, never shown as no changes.
        unread = [entry.name for entry, entry_events in found if entry_events is None]
        ledgers: list[tuple[RepoEntry, tuple[BudgetEvent, ...]]] = [
            (entry, entry_events) for entry, entry_events in found if entry_events is not None
        ]
        events = sorted(
            ((entry, event) for entry, entry_events in ledgers for event in entry_events),
            key=lambda pair: (pair[1].date, pair[1].sha),
            reverse=True,
        )
        raises = sorted(
            (
                (entry.name, key, count)
                for entry, entry_events in ledgers
                for key, count in raise_counts(entry_events).items()
            ),
            key=lambda row: (-row[2], row[0], row[1]),
        )
        return templates.TemplateResponse(
            request,
            "ledger.html",
            {"active_view": "ledger", "events": events, "raises": raises, "unread": unread},
        )

    @app.get("/drift", response_class=HTMLResponse)
    async def drift_panel(request: Request) -> HTMLResponse:
        reports: list[DriftReport] = list(
            await asyncio.gather(*(asyncio.to_thread(compare_repo, e) for e in store.entries))
        )
        return templates.TemplateResponse(
            request,
            "drift.html",
            {"active_view": "drift", "reports": reports},
        )

    @app.post("/refresh")
    async def refresh_all(request: Request) -> RedirectResponse:
        # Fetch-then-forget per repo, fanned out; waits so the redirect lands
        # on fresh state (the manual button means "show me now").
        await asyncio.gather(
            *(asyncio.to_thread(store.refresh, entry.name) for entry in store.entries)
        )
        _measure_in_background(request.app, store)
        return RedirectResponse(request.headers.get("referer", "/"), status_code=303)

    @app.post("/repos/{name}/refresh")
    async def refresh_repo(request: Request, name: str) -> RedirectResponse:
        _entry_or_404(name)
        await asyncio.to_thread(store.refresh, name)
        _measure_in_background(request.app, store, name)
        return RedirectResponse(request.headers.get("referer", f"/repos/{name}"), status_code=303)

    grace = datetime.timedelta(days=config.lithos.refactor_grace_days)
    web_attention.register(app, store, templates, lithos, config.server.host, grace)
    web_mcp.register(app, store, lithos, config.server, grace)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def serve(config_path: Path | None = None, host: str | None = None, port: int | None = None) -> int:
    """Load config and run the dashboard under uvicorn (blocking)."""
    import uvicorn

    config = bound(load_config(config_path), host, port)
    configure_logging(config.log_level)
    uvicorn.run(
        create_app(config),
        host=config.server.host,
        port=config.server.port,
        log_config=None,
        timeout_graceful_shutdown=STOP_GRACE_S,
    )
    return 0


def bound(config: HubConfig, host: str | None, port: int | None) -> HubConfig:
    """``config`` with the command line's address in place of its own.

    The app must be built from the address it is served at: its same-origin
    check, the MCP endpoint's host check and the links in its answers all
    come from ``config.server``.
    """
    server = replace(
        config.server, host=host or config.server.host, port=port or config.server.port
    )
    return replace(config, server=server)
