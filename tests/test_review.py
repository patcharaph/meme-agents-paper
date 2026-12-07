"""Daily Claude review: read-only report, no secrets sent, refusal/failure handled. The API is mocked."""

import json
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest

from conftest import make_candidate
from helpers import paper_runtime
from meme_agents.__main__ import _review, main
from meme_agents.models import utcnow
from meme_agents.review import ask_claude, bangkok_day_bounds, collect, openrouter_client, yesterday_bangkok


class FakeRouter:
    """OpenRouter /chat/completions over an httpx MockTransport: records requests, returns a canned answer."""

    def __init__(self, text="## สรุปวันนี้\nok", finish="stop", status=200):
        self.requests = []
        self.text, self.finish, self.status = text, finish, status

    def handler(self, req):
        self.requests.append({"url": str(req.url), "headers": dict(req.headers), "body": json.loads(req.content)})
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "nope"}})
        return httpx.Response(200, json={
            "model": "anthropic/claude-opus-5.5",
            "choices": [{"message": {"role": "assistant", "content": self.text}, "finish_reason": self.finish}],
            "usage": {"prompt_tokens": 1234, "completion_tokens": 321},
        })

    def client(self, key="or-test-key"):
        return openrouter_client(key, transport=httpx.MockTransport(self.handler))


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
               "SMTP_PASSWORD": "smtpPass999", "OPENROUTER_API_KEY": "or-secret-777"}
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)
    router = FakeRouter()
    data = collect(db, cfg, utcnow().astimezone(__import__("meme_agents.config", fromlist=["TZ"]).TZ).date(), "paper")
    ask_claude(router.client(), data)
    sent = json.dumps(router.requests[0]["body"], default=str)
    assert not any(v in sent for v in secrets.values())


def test_request_shape_and_refusal():
    router = FakeRouter()
    text, usage = ask_claude(router.client("or-key-1"), {"books": {}})
    req = router.requests[0]
    assert req["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert req["headers"]["authorization"] == "Bearer or-key-1"
    body = req["body"]
    assert body["model"] == "anthropic/claude-opus-5.5" and body["reasoning"] == {"effort": "high"}
    assert body["messages"][0]["role"] == "system" and "Thai" in body["messages"][0]["content"]
    assert text.startswith("## สรุปวันนี้") and usage["input_tokens"] == 1234
    text, _ = ask_claude(FakeRouter(finish="content_filter").client(), {})
    assert "declined" in text
    text, _ = ask_claude(FakeRouter(finish="length").client(), {})
    assert "cut off" in text


def test_cli_writes_report_and_sends(settings, cfg, db, notifier, monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.db"))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    monkeypatch.setenv("REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("MODE", "live")  # never runs the live gate
    sent = []
    monkeypatch.setattr("meme_agents.alerts.MultiNotifier.send", lambda self, k, m: sent.append((k, m)) or True)
    args = SimpleNamespace(date="2026-12-07", send=True, dry_run=False)
    assert _review(args, client=FakeRouter(text="รีวิว").client()) == 0
    out = (tmp_path / "reports" / "review-2026-12-07.md").read_text(encoding="utf-8")
    assert "รีวิว" in out and "Read-only" in out
    assert sent and sent[0][0] == "daily_review 2026-12-07"
    assert _review(args, client=FakeRouter(status=401).client()) == 1  # bad key: reported, nothing saved twice


def test_cli_without_key_sends_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.db"))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert main(["review", "--date", "2026-12-07"]) == 2
    assert main(["review", "--dry-run"]) == 0
    assert '"books"' in capsys.readouterr().out


def test_yesterday_is_in_bangkok_time():
    from datetime import datetime, timezone

    assert yesterday_bangkok(datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)) == date(2026, 12, 7)  # 01:00 Dec 8 BKK


def test_rules_history_records_changes_and_review_sees_tools(settings, cfg, db, notifier):
    from datetime import datetime, timezone

    from meme_agents.review import record_rules, rules_history

    t0 = datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc)
    assert record_rules(db, cfg, now=t0)
    assert not record_rules(db, cfg, now=t0 + timedelta(hours=1))  # unchanged: nothing appended
    cfg.scanner.old_pool_min_spike_ratio = 2.5
    cfg.trailing_floor_pct = 1
    assert record_rules(db, cfg, now=t0 + timedelta(hours=2))
    h = rules_history(db, until=t0 + timedelta(days=1))
    assert h[0]["note"].startswith("first recorded")
    assert h[1]["changed"]["main.trailing_floor_pct"][1] == 1
    assert h[1]["changed"]["scanner.old_pool_min_spike_ratio"] == [3.0, 2.5]
    assert rules_history(db, until=t0 + timedelta(minutes=30))[0]["since"] == t0.isoformat()
    d = collect(db, cfg, date(2026, 12, 7), "paper")
    assert "trailing_floor_pct" in d["tools"]["replay_keys"] and "scanner" not in str(d["tools"]["replay_keys"])
    assert d["rules_history"]


def test_prompt_explains_replay_limits_and_rule_timeline():
    from meme_agents.review import SYSTEM_PROMPT

    assert "ONLY vary exit rules" in SYSTEM_PROMPT and "shadow book" in SYSTEM_PROMPT
    assert "rules_history" in SYSTEM_PROMPT and "never call it a bug" in SYSTEM_PROMPT


def test_process_start_records_rules(settings, cfg, db, notifier):
    from meme_agents.runtime import on_process_start

    rt = _a_closed_trade(settings, cfg, db, notifier)
    on_process_start(rt)
    assert len(db.get("rules_history")) == 1
