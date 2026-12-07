"""Daily Claude review: read-only report, no secrets sent, refusal/failure handled. The API is mocked."""

import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from conftest import make_candidate
from helpers import paper_runtime
from meme_agents.__main__ import _review, main
from meme_agents.models import utcnow
from meme_agents.review import ask_claude, bangkok_day_bounds, collect, yesterday_bangkok


class FakeClient:
    def __init__(self, text="## สรุปวันนี้\nok", stop_reason="end_turn", fail=None):
        self.calls = []
        self.text, self.stop_reason, self.fail = text, stop_reason, fail
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise self.fail
        return SimpleNamespace(
            model=kw["model"], stop_reason=self.stop_reason,
            stop_details=SimpleNamespace(category="cyber") if self.stop_reason == "refusal" else None,
            usage=SimpleNamespace(input_tokens=1234, output_tokens=321),
            content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=self.text)])


def _a_closed_trade(settings, cfg, db, notifier):
    cfg.shadows = {"s": {}}
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A", symbol="AAA")],
                                  prices={"A": 1.0})
    rt.orchestrator.scan_once()
    feed.prices["A"] = 2.0
    rt.orchestrator.manage_once()
    return rt


def test_collect_reads_the_bangkok_day_per_book(settings, cfg, db, notifier):
    _a_closed_trade(settings, cfg, db, notifier)
    today = utcnow().astimezone(__import__("meme_agents.config", fromlist=["TZ"]).TZ).date()
    d = collect(db, cfg, today, "paper")
    main_book = d["books"]["paper"]
    assert main_book["closed_trades"] == 1 and main_book["wins"] == 1
    t = main_book["trades"][0]
    assert t["symbol"] == "AAA" and t["exit_reason"] == "tp" and t["pnl"] > 0 and "Opened" in t["entry_reason"]
    assert "shadow:s" in d["books"] and d["rules"]["main"]["stop_loss_pct"] == cfg.stop_loss_pct
    assert collect(db, cfg, today - timedelta(days=1), "paper")["books"]["paper"]["closed_trades"] == 0
    s, e = bangkok_day_bounds(date(2026, 12, 7))
    assert s.startswith("2026-12-07T00:00:00+07:00") and e.startswith("2026-12-08")


def test_payload_never_contains_secrets(settings, cfg, db, notifier, monkeypatch):
    _a_closed_trade(settings, cfg, db, notifier)
    secrets = {"WALLET_PRIVATE_KEY": "5ecretWalletKeyXYZ", "SOLANA_RPC_URL": "https://rpc.example/key-abc123",
               "SMTP_PASSWORD": "smtpPass999", "ANTHROPIC_API_KEY": "sk-ant-secret-777"}
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)
    client = FakeClient()
    data = collect(db, cfg, utcnow().astimezone(__import__("meme_agents.config", fromlist=["TZ"]).TZ).date(), "paper")
    ask_claude(client, data)
    sent = json.dumps(client.calls[0], default=str)
    assert not any(v in sent for v in secrets.values())


def test_request_shape_and_refusal():
    client = FakeClient()
    text, usage = ask_claude(client, {"books": {}})
    kw = client.calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["thinking"] == {"type": "adaptive"}
    assert kw["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in kw["betas"]
    assert text.startswith("## สรุปวันนี้") and usage["input_tokens"] == 1234
    text, _ = ask_claude(FakeClient(stop_reason="refusal"), {})
    assert "declined" in text and "cyber" in text


def test_cli_writes_report_and_sends(settings, cfg, db, notifier, monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.db"))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    monkeypatch.setenv("REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MODE", "live")  # never runs the live gate
    sent = []
    monkeypatch.setattr("meme_agents.alerts.MultiNotifier.send", lambda self, k, m: sent.append((k, m)) or True)
    args = SimpleNamespace(date="2026-12-07", send=True, dry_run=False)
    assert _review(args, client=FakeClient(text="รีวิว")) == 0
    out = (tmp_path / "reports" / "review-2026-12-07.md").read_text(encoding="utf-8")
    assert "รีวิว" in out and "Read-only" in out
    assert sent and sent[0][0] == "daily_review 2026-12-07"
    assert _review(args, client=FakeClient(fail=RuntimeError("boom"))) == 1


def test_cli_without_key_sends_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.db"))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert main(["review", "--date", "2026-12-07"]) == 2
    assert main(["review", "--dry-run"]) == 0
    assert '"books"' in capsys.readouterr().out


def test_yesterday_is_in_bangkok_time():
    from datetime import datetime, timezone

    assert yesterday_bangkok(datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)) == date(2026, 12, 7)  # 01:00 Dec 8 BKK
