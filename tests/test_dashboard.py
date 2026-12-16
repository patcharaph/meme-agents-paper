"""Dashboard view model (/api/state) and page: stats, daily PnL, exit levels, reasons, system status."""

import json

from fastapi.testclient import TestClient

from conftest import make_candidate
from helpers import paper_runtime
from meme_agents.app import create_app
from meme_agents.dashboard import daily_pnl, trade_stats


def _closed(pnl, cost=10.0, opened="2026-12-01T01:00:00+00:00", closed="2026-12-01T03:00:00+00:00", symbol="X"):
    return {"pnl": pnl, "cost": cost, "opened_at": opened, "closed_at": closed, "symbol": symbol}


def test_trade_stats():
    st = trade_stats([_closed(4.0, symbol="W1"), _closed(2.0), _closed(-3.0, symbol="L1"), _closed(-1.0)])
    assert (st["trades"], st["wins"], st["losses"], st["win_rate"]) == (4, 2, 2, 50.0)
    assert st["avg_win"] == 3.0 and st["avg_loss"] == -2.0 and st["avg_pnl"] == 0.5
    assert st["profit_factor"] == 1.5 and st["avg_hold_minutes"] == 120.0
    assert st["best"]["symbol"] == "W1" and st["best"]["pnl_pct"] == 40.0
    assert st["worst"]["symbol"] == "L1"
    empty = trade_stats([])
    assert empty["trades"] == 0 and empty["win_rate"] is None and empty["best"] is None


def test_daily_pnl_uses_bangkok_days_and_equity_change():
    closed = [
        _closed(5.0, closed="2026-12-01T16:59:00+00:00"),  # 23:59 Bangkok -> Dec 1
        _closed(-2.0, closed="2026-12-01T17:01:00+00:00"),  # 00:01 Bangkok -> Dec 2
    ]
    rows = daily_pnl(closed, [{"date": "2026-12-01", "equity": 1010.0}, {"date": "2026-12-02", "equity": 1004.0}],
                     1000.0)
    assert rows == [
        {"date": "2026-12-01", "realized": 5.0, "trades": 1, "equity_change": 10.0},
        {"date": "2026-12-02", "realized": -2.0, "trades": 1, "equity_change": -6.0},
    ]


def test_daily_last_equity_groups_by_bangkok_day(db):
    for ts, eq in [("2026-12-01T10:00:00+00:00", 1.0), ("2026-12-01T16:59:59+00:00", 2.0),
                   ("2026-12-01T17:00:00+00:00", 3.0), ("2026-12-02T05:00:00.123456+00:00", 4.0)]:
        db.execute("INSERT INTO equity_snapshots(ts,mode,equity,cash,positions_value) VALUES(?,?,?,?,?)",
                   (ts, "paper", eq, eq, 0))
    assert db.daily_last_equity("paper") == [{"date": "2026-12-01", "equity": 2.0},
                                             {"date": "2026-12-02", "equity": 4.0}]
    assert [r["equity"] for r in db.equity_series_sampled("paper", max_points=2)] == [1.0, 3.0, 4.0]


def test_api_state_dashboard_blocks(settings, cfg, db, notifier):
    rt, _, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A", symbol="AAA")],
                                prices={"A": 1.0})
    rt.orchestrator.scan_once()
    db.set("last_error", {"agent": "scanner", "code": "other",
                          "message": "GET https://rpc.example.com/v1/SECRETKEY?api-key=abc failed"})
    with TestClient(create_app(rt, run_worker=False)) as client:
        st = client.get("/api/state").json()
        (p,) = st["positions"]
        assert p["sl_price"] < p["entry_price"] < p["tp_price"]
        assert p["held_minutes"] is not None and p["entry_reason"].startswith("Opened AAA")
        assert st["overview"]["cash"] > 0 and st["overview"]["pnl_total_pct"] is not None
        assert st["system"]["worker"] == "not_started"
        assert "SECRETKEY" not in json.dumps(st) and "abc" not in st["system"]["last_error"]["message"]

        feed.prices["A"] = 2.0  # through take-profit
        rt.orchestrator.manage_once()
        st = client.get("/api/state").json()
        (c,) = st["closed"]
        assert c["close_reason"] == "tp" and c["pnl"] > 0 and c["pnl_pct"] > 0
        assert c["entry_reason"].startswith("Opened AAA") and c["exit_reason"].startswith("Closed AAA")
        assert st["stats"]["trades"] == 1 and st["stats"]["win_rate"] == 100.0
        assert st["daily_pnl"] and st["daily_pnl"][-1]["trades"] == 1
        assert st["windows"][0]["h24"]["trades"] == 1 and "stop_loss_pct" in st["rules"]["main"]
        page = client.get("/").text
        assert "PAPER MODE" in page and "prefers-color-scheme" in page and "Cannot reach the dashboard server" in page



def test_recent_windows_rolling_24h_72h_and_excluded(db):
    from datetime import datetime, timezone

    from meme_agents.dashboard import recent_windows

    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    rows = [("2026-12-16T06:00:00+00:00", 3.0), ("2026-12-14T13:00:00+00:00", -1.0),
            ("2026-12-12T00:00:00+00:00", -50.0), ("2026-12-16T07:00:00+00:00", 99.0)]
    for i, (closed, pnl) in enumerate(rows, start=1):
        db.execute("INSERT INTO trades(id,mode,mint,symbol,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                   (i, "paper", f"M{i}", f"S{i}", "closed", closed, closed))
        db.execute("INSERT INTO positions(trade_id,mode,mint,symbol,qty,entry_price,cost,opened_at,high_water,"
                   "last_price,status,closed_at,pnl) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (i, "paper", f"M{i}", f"S{i}", 10.0, 1.0, 10.0, closed, 1.0, 1.0, "closed", closed, pnl))
    db.execute("UPDATE trades SET excluded_reason='bad data' WHERE id=4")
    (w,) = recent_windows([("main", "paper")], db, now=now)
    assert w["h24"]["trades"] == 1 and w["h24"]["realized_pnl"] == 3.0
    assert w["h72"]["trades"] == 2 and w["h72"]["realized_pnl"] == 2.0 and w["h72"]["win_rate"] == 50.0


def test_rules_view_lists_only_shadow_differences(cfg):
    from meme_agents.dashboard import rules_view
    from meme_agents.shadow import shadow_config

    arm = shadow_config(cfg, "arm25", {"trailing_activate_pct": 25})
    delay = shadow_config(cfg, "delay5", {"entry_confirm": {"delay_minutes": 5, "min_change_pct": None}})
    rv = rules_view(cfg, [("arm25", arm), ("delay5", delay)])
    assert rv["main"]["stop_loss_pct"] == cfg.stop_loss_pct
    assert rv["main"]["scanner.min_liquidity_usd"] == cfg.scanner.min_liquidity_usd
    assert rv["main"]["entry_confirm.delay_minutes"] is None
    assert not any(k.startswith(("live.", "alerts.", "rate_limits.")) for k in rv["main"])
    assert rv["shadows"][0]["changes"] == {"trailing_activate_pct": {"main": cfg.trailing_activate_pct, "this": 25}}
    assert rv["shadows"][1]["changes"] == {"entry_confirm.delay_minutes": {"main": None, "this": 5}}
