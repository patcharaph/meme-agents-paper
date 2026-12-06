"""Logging setup. Docker keeps stdout logs on disk, so nothing secret may reach them.

- httpx/httpcore log every request URL at INFO; RPC providers put API keys in that URL -> raise them to WARNING.
- Every record passing the root handlers is redacted (URL paths/queries, key=value secrets) as a second layer.
"""

from __future__ import annotations

import logging
import os

from .http import redact

NOISY_URL_LOGGERS = ("httpx", "httpcore")


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        clean = redact(msg)
        if clean != msg:
            record.msg, record.args = clean, None
        return True


def configure_logging(level: str | None = None) -> None:
    logging.basicConfig(level=level or os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in NOISY_URL_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, RedactFilter) for f in handler.filters):
            handler.addFilter(RedactFilter())
    # uvicorn installs its own handlers; filter them too
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            if not any(isinstance(f, RedactFilter) for f in handler.filters):
                handler.addFilter(RedactFilter())
