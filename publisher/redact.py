"""Log sanitisation: keep tokens and bearer credentials out of logs."""
from __future__ import annotations

import logging
import re
from typing import Iterable

_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")
_KV_RE = re.compile(r"(?i)((?:access_token|api[_-]?key|token|secret)[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,]+")


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    out = str(text)
    for s in secrets:
        if s and len(s) >= 6:
            out = out.replace(s, "[REDACTED]")
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _KV_RE.sub(r"\1[REDACTED]", out)
    return out


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__()
        self.secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage(), self.secrets)
        record.args = ()
        return True


def configure_logging(secrets: Iterable[str] = (), level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    f = RedactingFilter(secrets)
    for h in root.handlers:
        h.addFilter(f)
