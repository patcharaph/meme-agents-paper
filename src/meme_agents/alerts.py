"""Alerts the bot sends by itself: stop, crash-loop, kill switch, and every live fill/exit.

Channels come from env (.env on the VPS). If none is configured the app keeps running and logs that the
alert could not be delivered. LINE Notify may be discontinued, so LINE uses the Messaging API push endpoint.
"""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from typing import Protocol

import httpx

from .config import Settings
from .http import redact

log = logging.getLogger(__name__)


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

    def deliver(self, kind: str, text: str) -> None:
        httpx.post(
            "https://api.line.me/v2/bot/message/push",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"to": self.to, "messages": [{"type": "text", "text": text[:4900]}]},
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
    def __init__(self, channels: list, mode: str = "paper"):
        self.channels = channels
        self.mode = mode

    def send(self, kind: str, message: str) -> bool:
        text = redact(f"[meme-agents/{self.mode}] {kind}: {message}")
        log.warning("ALERT %s", text)
        if not self.channels:
            log.error("alert not delivered: no alert channel configured (%s)", kind)
            return False
        delivered = False
        for ch in self.channels:
            try:
                ch.deliver(kind, text)
                delivered = True
            except Exception as e:  # noqa: BLE001 - a broken channel must not stop trading logic
                log.error("alert channel %s failed: %s", ch.name, e)
        return delivered


def build_notifier(settings: Settings, enabled: list[str], mode: str) -> MultiNotifier:
    chans: list = []
    if "webhook" in enabled and settings.alert_webhook_url:
        chans.append(WebhookChannel(settings.alert_webhook_url.get_secret_value()))
    if "line" in enabled and settings.line_channel_token and settings.line_to:
        chans.append(LineChannel(settings.line_channel_token.get_secret_value(), settings.line_to))
    if "email" in enabled and settings.smtp_host and settings.alert_email_to and settings.alert_email_from:
        chans.append(EmailChannel(
            settings.smtp_host, settings.smtp_port, settings.smtp_user,
            settings.smtp_password.get_secret_value() if settings.smtp_password else None,
            settings.alert_email_from, settings.alert_email_to,
        ))
    return MultiNotifier(chans, mode)
