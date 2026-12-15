"""CLI.  python -m meme_agents [serve|check-live|reset-kill-switch|write-summary|replay|trade-log|exclude-trade|performance|review|alert KIND MESSAGE]"""

from __future__ import annotations

import argparse
import logging
import os
import sys


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("TZ", "Asia/Bangkok")
    from .logs import configure_logging

    configure_logging()
    ap = argparse.ArgumentParser(prog="meme_agents")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("serve", help="run API + dashboard + agent worker (default)")
    s.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    sub.add_parser("check-live", help="run the live start gate and exit (no trading)")
    sub.add_parser("reset-kill-switch", help="owner action on the VPS: re-arm trading after a kill switch")
    sub.add_parser("write-summary", help="write reports/daily-summary.json now")
    r = sub.add_parser("replay", help="replay exit-rule variants over recorded price ticks (read-only)")
    r.add_argument("--variant", "-v", action="append", default=[],
                   help="name:key=value,... e.g. 'wide:trailing_stop_pct=20,trailing_activate_pct=25'")
    r.add_argument("--mode", default=None, help="paper|live (default: the configured mode)")
    tl = sub.add_parser("trade-log", help="full log of closed trades + stop-loss breakdown (read-only)")
    tl.add_argument("--mode", default=None, help="paper|live|shadow:<name>|book:<name> (default: configured mode)")
    tl.add_argument("--csv", default=None, help="also write every row to this CSV file")
    ex = sub.add_parser("exclude-trade", help="leave a trade out of every comparison (bad data); --undo to restore")
    ex.add_argument("trade_id", type=int)
    ex.add_argument("--reason", default=None, help="why (required unless --undo)")
    ex.add_argument("--undo", action="store_true")
    pf = sub.add_parser("performance", help="win rate / expectancy by group and portfolio (read-only)")
    pf.add_argument("--period", default="all_time", choices=["yesterday", "last_7_days", "all_time"])
    rv = sub.add_parser("review", help="daily trade review by Claude (read-only report; never changes trading)")
    rv.add_argument("--date", default=None, help="Bangkok day YYYY-MM-DD (default: yesterday)")
    rv.add_argument("--send", action="store_true", help="also deliver it through the alert channels")
    rv.add_argument("--dry-run", action="store_true", help="print the data that would be sent; no API call")
    a = sub.add_parser("alert", help="send an alert through the configured channels (used by watchdog)")
    a.add_argument("kind")
    a.add_argument("message")
    args = ap.parse_args(argv)
    cmd = args.cmd or "serve"

    from .safety import LiveStartRefused

    if cmd == "alert":
        from .alerts import build_notifier
        from .config import Settings, load_risk_config

        st = Settings()
        cfg = load_risk_config(st.config_path, st)
        ok = build_notifier(st, list(cfg.alerts.channels), cfg.mode).send(args.kind, args.message)
        return 0 if ok else 1

    if cmd == "replay":  # read-only: never builds an executor, never touches the wallet
        from .config import Settings, load_risk_config
        from .db import Database
        from .replay import format_table, parse_variant, run

        st = Settings()
        base = load_risk_config(st.config_path, st)
        variants = {"current": base}
        try:
            variants.update(parse_variant(v, base) for v in args.variant)
        except ValueError as e:
            print(f"bad --variant: {e}", file=sys.stderr)
            return 2
        results, skipped = run(Database(st.db_path), args.mode or base.mode, variants)
        print(format_table(results, skipped))
        return 0

    if cmd == "trade-log":  # read-only: never builds an executor, never touches the wallet
        from pathlib import Path

        from .config import Settings, load_risk_config
        from .db import Database
        from .trade_log import closed_trades, format_report, write_csv

        st = Settings()
        base = load_risk_config(st.config_path, st)
        rows = closed_trades(Database(st.db_path), args.mode or base.mode, base.stop_loss_pct)
        print(format_report(rows))
        if args.csv:
            write_csv(rows, Path(args.csv))
            print(f"wrote {len(rows)} rows to {args.csv}")
        return 0

    if cmd == "exclude-trade":  # touches only the trades.excluded_reason column
        from .config import Settings
        from .db import Database

        if not args.undo and not args.reason:
            print("give --reason (or --undo)", file=sys.stderr)
            return 2
        if not Database(Settings().db_path).set_excluded(args.trade_id, None if args.undo else args.reason):
            print(f"no trade {args.trade_id}", file=sys.stderr)
            return 1
        print(f"trade {args.trade_id} {'included again' if args.undo else 'excluded: ' + args.reason}")
        return 0

    if cmd == "performance":  # read-only
        from .config import Settings, load_risk_config
        from .db import Database
        from .performance import build_performance, format_performance

        st = Settings()
        base = load_risk_config(st.config_path, st)
        print(format_performance(build_performance(Database(st.db_path), base.mode, base.stop_loss_pct), args.period))
        return 0

    if cmd == "review":
        return _review(args)

    from .runtime import build_runtime

    try:
        rt = build_runtime()
    except LiveStartRefused as e:
        print(str(e), file=sys.stderr)
        return 2

    if cmd == "check-live":
        if rt.mode != "live":
            print("MODE is paper; nothing to check. Set MODE=live to run the live gate.")
        else:
            lim = rt.live_limits
            print(f"live gate passed: wallet {lim.wallet_sol:.4f} SOL <= cap {lim.cap_sol:.4f} SOL "
                  f"(SOL ${lim.sol_usd:.2f}, {lim.thb_per_usd} THB/USD)")
        return 0
    if cmd == "reset-kill-switch":
        was = rt.kill_switch.state
        rt.kill_switch.reset(rt.executor.get_equity().equity)
        rt.logger.info("owner", "kill_switch_reset", f"kill switch reset by owner (was {was})")
        print(f"kill switch reset (was: {was})")
        return 0
    if cmd == "write-summary":
        rt.write_summary()
        print(f"wrote {rt.settings.reports_dir / 'daily-summary.json'}")
        return 0

    import uvicorn

    from .app import create_app

    from .logs import RedactFilter

    config = uvicorn.Config(create_app(rt), host=args.host, port=args.port, log_level="info")
    server = uvicorn.Server(config)  # Config() installs uvicorn's handlers; redact them before serving
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            handler.addFilter(RedactFilter())
    server.run()
    return 0



def _review(args, client=None) -> int:
    """Read-only: builds no executor, never runs the live gate, never touches the wallet."""
    import json
    from datetime import date

    from .alerts import build_notifier
    from .config import Settings, load_risk_config
    from .db import Database
    from .review import ask_claude, collect, openrouter_client, write_review, yesterday_bangkok

    st = Settings()
    cfg = load_risk_config(st.config_path, st)
    day = date.fromisoformat(args.date) if args.date else yesterday_bangkok()
    data = collect(Database(st.db_path), cfg, day, cfg.mode)
    if args.dry_run:
        print(json.dumps(data, indent=1, default=str))
        return 0
    if client is None:
        if st.openrouter_api_key is None:
            print("OPENROUTER_API_KEY is not set in .env; nothing sent", file=sys.stderr)
            return 2
        client = openrouter_client(st.openrouter_api_key.get_secret_value())
    try:
        text, usage = ask_claude(client, data, st.review_model or "anthropic/claude-opus-5.5")
    except Exception as e:  # noqa: BLE001 - report the failure; ApiClient already retried once
        from .http import redact

        print(f"review failed: {type(e).__name__}: {redact(e)}", file=sys.stderr)
        return 1
    path = write_review(text, day, st.reports_dir, usage)
    print(text)
    print(f"\n(saved {path}; {usage['input_tokens']} in / {usage['output_tokens']} out tokens, {usage['model']})")
    if args.send:
        build_notifier(st, list(cfg.alerts.channels), cfg.mode).send(f"daily_review {day.isoformat()}", text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
