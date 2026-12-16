"""FastAPI app: /health for the healthcheck, /api/state for the dashboard, / for the dashboard page."""

from __future__ import annotations

import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from . import dashboard as dash
from .runtime import Runtime, build_runtime, on_process_start, on_process_stop

log = logging.getLogger(__name__)
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "web" / "templates"))


def _jsonish(row: dict, key: str) -> dict:
    v = row.get(key)
    if isinstance(v, str):
        try:
            row[key] = json.loads(v)
        except ValueError:
            pass
    return row


def state(rt: Runtime) -> dict:
    db, mode = rt.db, rt.mode
    eq = rt.executor.get_equity()
    summary = rt.summary()
    closed = db.closed_positions(mode)
    return {
        "summary": summary,
        "equity": eq.__dict__,
        "overview": dash.overview(rt, summary, eq),
        "stats": dash.trade_stats(closed),
        "daily_pnl": dash.daily_pnl(closed, db.daily_last_equity(mode), summary["starting_equity"]),
        "system": dash.system_view(rt),
        "positions": dash.positions_view(rt),
        "closed": dash.closed_view(rt, closed[:500]),
        "orders": db.recent_orders(200),
        "trades": [_jsonish(t, "rug_json") for t in db.recent_trades(100, mode=mode)],
        "shadows": [b.summary() for b in rt.orchestrator.shadows],
        "books": [b.summary() for b in rt.orchestrator.books],
        "windows": dash.recent_windows([("main (" + mode + ")", mode)]
                                       + [(b.name, b.mode) for b in rt.orchestrator.shadows], db),
        "rules": dash.rules_view(rt.cfg, [(b.name, b.cfg) for b in rt.orchestrator.shadows]),
        "events": [_jsonish(e, "data_json") for e in db.recent_events(150)],
        "equity_series": db.equity_series_sampled(mode),
        "config": {
            "max_position_pct": rt.orchestrator.sizer.max_position_pct,
            "max_open_positions": rt.cfg.max_open_positions,
            "stop_loss_pct": rt.cfg.stop_loss_pct,
            "take_profit_pct": rt.cfg.take_profit_pct,
            "trailing_stop_pct": rt.cfg.trailing_stop_pct,
            "trailing_activate_pct": rt.cfg.trailing_activate_pct,
            "trailing_floor_pct": rt.cfg.trailing_floor_pct,
            "max_hold_minutes": rt.cfg.max_hold_minutes,
            "max_slippage_pct": rt.cfg.max_slippage_pct,
            "daily_loss_kill_switch_pct": rt.cfg.daily_loss_kill_switch_pct,
        },
    }


def create_app(runtime: Runtime | None = None, run_worker: bool | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        rt = runtime or build_runtime()
        app.state.rt = rt
        on_process_start(rt)
        worker = rt.settings.run_worker if run_worker is None else run_worker
        if worker:
            rt.start_worker()
        try:
            yield
        finally:
            rt.stop()
            on_process_stop(rt)

    app = FastAPI(title="meme-agents", lifespan=lifespan)

    @app.get("/health")
    def health(request: Request):
        rt: Runtime = request.app.state.rt
        status = "ok"
        age = None
        if rt.thread is not None:
            if not rt.thread.is_alive():
                status = "worker_dead"
            elif rt.heartbeat is not None:
                age = round(time.monotonic() - rt.heartbeat, 1)
                # a round can legitimately wait on rate limits / confirmations; beyond this the loop is stuck
                if age > max(300.0, 3 * rt.cfg.scan_interval_s):
                    status = "worker_stalled"
        body = {"status": status, "mode": rt.mode, "kill_switch": rt.kill_switch.active,
                "exit_only": rt.orchestrator.exit_only, "heartbeat_age_s": age}
        return JSONResponse(body, status_code=200 if status == "ok" else 503)

    @app.get("/api/state")
    def api_state(request: Request):
        return JSONResponse(json.loads(json.dumps(state(request.app.state.rt), default=str)))

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        rt: Runtime = request.app.state.rt
        return TEMPLATES.TemplateResponse(request, "dashboard.html", {"mode": rt.mode})

    return app
