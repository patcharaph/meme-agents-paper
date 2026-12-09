"""#24: LINE is the primary alert channel, email is the fallback, long text is split, nothing secret leaks."""

import httpx

from meme_agents import alerts
from meme_agents.alerts import (LINE_MAX_PUSHES, LINE_MESSAGES_PER_PUSH, LINE_TEXT_LIMIT, EmailChannel, LineChannel,
                                MultiNotifier, build_notifier, split_text)
from meme_agents.config import Settings

TOKEN = "LINETOKENSECRET123"
USER_ID = "U" + "0123456789abcdef" * 2


class Rec:
    def __init__(self, name, fail=False):
        self.name, self.fail, self.sent = name, fail, []

    def deliver(self, kind, text):
        if self.fail:
            raise RuntimeError(f"{self.name} down")
        self.sent.append((kind, text))


def _settings(**kw):
    base = dict(LINE_CHANNEL_TOKEN=TOKEN, LINE_TO=USER_ID, SMTP_HOST="smtp.example", ALERT_EMAIL_FROM="a@x",
                ALERT_EMAIL_TO="b@x")
    base.update(kw)
    return Settings(_env_file=None, **base)


def test_build_notifier_line_primary_email_fallback():
    n = build_notifier(_settings(), ["log", "webhook", "line", "email"], "paper")
    assert [c.name for c in n.primary] == ["line"]
    assert [c.name for c in n.fallback] == ["email"]


def test_email_only_is_primary():
    n = build_notifier(_settings(LINE_CHANNEL_TOKEN=None, LINE_TO=None), ["line", "email"], "paper")
    assert [c.name for c in n.primary] == ["email"] and n.fallback == []


def test_line_ok_email_not_used():
    line, email = Rec("line"), Rec("email")
    assert MultiNotifier([line], fallback=[email]).send("stopped", "x") is True
    assert line.sent and not email.sent


def test_line_fails_falls_back_to_email_and_logs(caplog):
    line, email = Rec("line", fail=True), Rec("email")
    assert MultiNotifier([line], fallback=[email]).send("kill_switch", "x") is True
    assert email.sent and email.sent[0][0] == "kill_switch"
    assert "falling back to email" in caplog.text


def test_everything_fails_returns_false():
    assert MultiNotifier([Rec("line", True)], fallback=[Rec("email", True)]).send("k", "x") is False


def test_split_text_respects_limit_and_keeps_content():
    text = "\n".join(f"บรรทัด {i} " + "ก" * 90 for i in range(200))
    parts = split_text(text, 1000)
    assert all(len(p) <= 1000 for p in parts) and "".join(parts) == text
    one_long_line = "x" * 2500
    assert split_text(one_long_line, 1000) == ["x" * 1000, "x" * 1000, "x" * 500]
    assert split_text("") == [""]


def test_line_channel_batches_and_caps(monkeypatch):
    calls = []

    class Resp:
        def raise_for_status(self):
            pass

    def fake_post(url, headers, json, timeout):
        calls.append((url, headers, json))
        return Resp()

    monkeypatch.setattr(alerts.httpx, "post", fake_post)
    ch = LineChannel(TOKEN, USER_ID)
    ch.deliver("daily_review", "สั้นๆ")
    assert len(calls) == 1 and calls[0][2]["messages"] == [{"type": "text", "text": "สั้นๆ"}]
    assert calls[0][2]["to"] == USER_ID and calls[0][1]["Authorization"] == f"Bearer {TOKEN}"

    calls.clear()
    ch.deliver("daily_review", "y" * (LINE_TEXT_LIMIT * 7))  # 7 messages -> 2 pushes (5 + 2)
    assert [len(c[2]["messages"]) for c in calls] == [5, 2]
    assert all(len(m["text"]) <= LINE_TEXT_LIMIT for c in calls for m in c[2]["messages"])

    calls.clear()
    ch.deliver("daily_review", "z" * (LINE_TEXT_LIMIT * 30))  # far too long -> capped, with a note
    msgs = [m for c in calls for m in c[2]["messages"]]
    assert len(calls) == LINE_MAX_PUSHES and len(msgs) == LINE_MESSAGES_PER_PUSH * LINE_MAX_PUSHES
    assert "reports" in msgs[-1]["text"] and len(msgs[-1]["text"]) <= LINE_TEXT_LIMIT


def test_line_message_is_redacted(monkeypatch):
    seen = []
    monkeypatch.setattr(alerts.httpx, "post",
                        lambda url, headers, json, timeout: seen.append(json) or type("R", (), {
                            "raise_for_status": lambda self: None})())
    n = MultiNotifier([LineChannel(TOKEN, USER_ID)])
    n.send("crash", "rpc https://rpc.example.com/v1?api-key=SECRETKEY99 failed")
    text = seen[0]["messages"][0]["text"]
    assert "SECRETKEY99" not in text and "rpc.example.com" in text


def test_no_token_or_user_id_in_logs(monkeypatch, caplog):
    def boom(url, headers, json, timeout):
        raise httpx.HTTPError(f"push to {json['to']} failed")
    monkeypatch.setattr(alerts.httpx, "post", boom)
    email = Rec("email")
    n = MultiNotifier([LineChannel(TOKEN, USER_ID)], fallback=[email])
    assert n.send("stopped", f"note {USER_ID}") is True
    assert TOKEN not in caplog.text and USER_ID not in caplog.text
    assert email.sent


def test_email_channel_still_builds():
    n = build_notifier(_settings(), ["email"], "paper")
    assert isinstance(n.primary[0], EmailChannel)
