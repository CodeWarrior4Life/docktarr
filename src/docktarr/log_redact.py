"""Keep secrets out of docktarr's logs.

httpx logs every request URL at INFO. A Telegram sendMessage URL carries the
bot token in its path (/bot<token>/sendMessage), so at the default log level
the token was printed on every alert. This module quiets the HTTP client
loggers and masks token-shaped strings in any record that still gets through.
"""

from __future__ import annotations

import logging
import re

# /bot123456:ABC-def_.../  ->  /bot<redacted>/
_BOT_TOKEN = re.compile(r"(/bot)\d{5,}:[A-Za-z0-9_-]{20,}")
# api_key=..., apikey=..., token=..., X-Api-Key: ...
_KV_SECRET = re.compile(
    r"(?i)\b(api[_-]?key|apikey|token|x-api-key)(\s*[=:]\s*)[A-Za-z0-9._-]{12,}"
)

_NOISY_HTTP_LOGGERS = ("httpx", "httpcore")


def redact(text: str) -> str:
    text = _BOT_TOKEN.sub(r"\1<redacted>", text)
    return _KV_SECRET.sub(r"\1\2<redacted>", text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = redact(msg)
        if clean != msg:
            record.msg = clean
            record.args = None
        return True


def install(root: logging.Logger | None = None) -> None:
    """Quiet HTTP client loggers and attach the redacting filter to every root handler."""
    for name in _NOISY_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    root = root or logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
