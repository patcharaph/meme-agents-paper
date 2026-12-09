"""Alerts the bot sends by itself: stop, crash-loop, kill switch, and every live fill/exit.

Channels come from env (.env on the VPS). If none is configured the app keeps running and logs that the
alert could not be delivered. LINE Notify may be discontinued, so LINE uses the Messaging API push endpoint.

LINE (and a webhook, if set) are the primary channels. Email is a fallback: it is used only when no primary
channel delivered (or when it is the only channel configured), because SMTP on the VPS may be blocked.
"""

from __future__ import annotations

import logging
import re
import smtplib
from email.message import EmailMessage
from typing import Protocol

import httpx

from .config import Settings
from .http import redact

log = logging.getLogger(__name__)

LINE_TEXT_LIMIT = 5000      # Messaging API max characters per text message
LINE_MESSAGES_PER_PUSH = 5  # Messaging API max messages per push request
LINE_MAX_PUSHES = 2         # cap: a runaway message never floods the chat (10 messages max)
_LINE_ID_RX = re.compile(r"\b[UCR][0-9a-f]{32}\b")  # LINE user/group/room IDs


def mask_ids(text: object) -> str:
    """redact() plus LINE recipient IDs, for anything that may reach a log."""
    return _LINE_ID_RX.sub("<line-id>", redact(text))


def split_text(text: str, limit: int = LINE_TEXT_LIMIT) -> list[str]:
    """Split on line breaks where possible; hard-cut a single line that is longer than the limit."""
    chunks: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + len(line) > limit:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur or not chunks:
        chunks.append(cur)
    return chunks


class Notifier(Protocol):
    def send(self, kind: str, message: str) -> bool:
        """Return True if delivered on at least one real channel."""
        ...


class WebhookChannel:
    name = "webhook"

    def __init__(self, url: str):
        self.url = url

    def deliver(self, kind: str, text: str) -> None:
        # works for Slack/Discord-style JSON webhooks; payload carries both common keys
        httpx.post(self.url, json={"text": text, "content": text, "kind": kind}, timeout=10).raise_for_status()


class LineChannel:
    name = "line"

    def __init__(self, token: str, to: str):
        self.token = token
        self.to = to

    def messages(self, text: str) -> list[list[dict]]:
        """Text split into <=5000-char messages, grouped <=5 per push, capped at LINE_MAX_PUSHES pushes."""
        cap = LINE_MESSAGES_PER_PUSH * LINE_MAX_PUSHES
        parts = split_text(text, LINE_TEXT_LIMIT)
        if len(parts) > cap:
            note = "\n…(ข้อความยาวเกิน ตัดส่วนที่เหลือ ดูฉบับเต็มใน reports)"
            parts = parts[:cap]
            parts[-1] = parts[-1][: LINE_TEXT_LIMIT - len(note)] + note
        msgs = [{"type": "text", "text": p} for p in parts]
        return [msgs[i:i + LINE_MESSAGES_PER_PUSH] for i in range(0, len(msgs), LINE_MESSAGES_PER_PUSH)]

    def deliver(self, kind: str, text: str) -> None:
        for batch in self.messages(text):
            httpx.post(
                "https://api.line.me/v2/bot/message/push",
                headers={"Authorization": f"Bearer {self.token}"},
                json={"to": self.to, "messages": batch},
                timeout=10,
            ).raise_for_status()


class EmailChannel:
    name = "email"

    def __init__(self, host: str, port: int, user: str | None, password: str | None, sender: str, to: str):
        self.host, self.port, self.user, self.password, self.sender, self.to = host, port, user, password, sender, to

    def deliver(self, kind: str, text: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = f"[meme-agents] {kind}"
        msg["From"] = self.sender
        msg["To"] = self.to
        msg.set_content(text)
        with smtplib.SMTP(self.host, self.port, timeout=15) as s:
            s.starttls()
            if self.user and self.password:
                s.login(self.user, self.password)
            s.send_message(msg)


class MultiNotifier:
    """Deliver to every primary channel; fall back to the fallback channels only if none of them delivered."""

    def __init__(self, channels: list, mode: str = "paper", fallback: list | None = None):
        self.primary = list(channels)
        self.fallback = list(fallback or [])
        if not self.primary:  # e.g. only email configured: it is the main channel then
            self.primary, self.fallback = self.fallback, []
        self.mode = mode

    @property
    def channels(self) -> list:
        return self.primary + self.fallback

    def _deliver_all(self, chans: list, kind: str, text: str) -> bool:
        delivered = False
        for ch in chans:
            try:
                ch.deliver(kind, text)
                delivered = True
            except Exception as e:  # noqa: BLE001 - a broken channel must not stop trading logic
                log.error("alert channel %s failed: %s", ch.name, mask_ids(e))
        return delivered

    def send(self, kind: str, message: str) -> bool:
        text = redact(f"[meme-agents/{self.mode}] {kind}: {message}")
        log.warning("ALERT %s", mask_ids(text))
        if not self.channels:
            log.error("alert not delivered: no alert channel configured (%s)", kind)
            return False
        if self._deliver_all(self.primary, kind, text):
            return True
        if self.fallback:
            log.error("alert %s: primary channels failed, falling back to %s", kind,
                      ", ".join(ch.name for ch in self.fallback))
            return self._deliver_all(self.fallback, kind, text)
        return False


def build_notifier(settings: Settings, enabled: list[str], mode: str) -> MultiNotifier:
    chans: list = []
    fallback: list = []
    if "webhook" in enabled and settings.alert_webhook_url:
        chans.append(WebhookChannel(settings.alert_webhook_url.get_secret_value()))
    if "line" in enabled and settings.line_channel_token and settings.line_to:
        chans.append(LineChannel(settings.line_channel_token.get_secret_value(), settings.line_to))
    if "email" in enabled and settings.smtp_host and settings.alert_email_to and settings.alert_email_from:
        fallback.append(EmailChannel(
            settings.smtp_host, settings.smtp_port, settings.smtp_user,
            settings.smtp_password.get_secret_value() if settings.smtp_password else None,
            settings.alert_email_from, settings.alert_email_to,
        ))
    return MultiNotifier(chans, mode, fallback)
