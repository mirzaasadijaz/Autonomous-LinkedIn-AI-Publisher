"""Environment-driven configuration.

Live publishing is OFF unless *all* of the following hold:

* ``PUBLISH_MODE=live`` is set explicitly (the default is ``dry_run``),
* a LinkedIn access token and a valid author URN are configured,
* the process is not running under pytest,
* and the operator passes ``--live`` on the specific ``publish`` command.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from typing import FrozenSet, Mapping, Optional

AUTHOR_URN_RE = re.compile(r"^urn:li:person:[A-Za-z0-9_-]{1,64}$")

# Identities that can never act as a human reviewer, even if someone lists
# them in APPROVER_IDS by mistake.
RESERVED_NON_HUMAN_IDS = frozenset(
    {"agent", "checker", "creator", "system", "auto", "llm", "bot", "ai"}
)


class ConfigError(ValueError):
    pass


def running_under_tests() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules


def _int(env: Mapping[str, str], key: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer") from exc
    if not lo <= value <= hi:
        raise ConfigError(f"{key} must be between {lo} and {hi}")
    return value


@dataclass(frozen=True)
class Settings:
    publish_mode: str = "dry_run"
    linkedin_access_token: Optional[str] = field(default=None, repr=False)
    linkedin_author_urn: Optional[str] = None
    approver_ids: FrozenSet[str] = frozenset()
    approval_ttl_seconds: int = 24 * 3600
    max_revisions: int = 2
    db_path: str = "publisher.db"
    request_timeout_seconds: float = 15.0
    api_token: Optional[str] = field(default=None, repr=False)
    gemini_model: str = "gemini-3.1-flash-lite"

    @property
    def live_publishing_enabled(self) -> bool:
        """True only when live mode is fully configured and not under test."""
        return (
            self.publish_mode == "live"
            and bool(self.linkedin_access_token)
            and bool(self.linkedin_author_urn)
            and not running_under_tests()
        )

    def mode_banner(self) -> str:
        if self.live_publishing_enabled:
            return "LIVE PUBLISHING ENABLED: approved posts can be sent to LinkedIn with --live"
        return "DRY-RUN MODE: nothing will be sent to LinkedIn"

    def secrets(self) -> list:
        return [s for s in (self.linkedin_access_token, self.api_token) if s]


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    env = os.environ if env is None else env

    mode = (env.get("PUBLISH_MODE") or "dry_run").strip().lower()
    if mode not in {"dry_run", "live"}:
        raise ConfigError("PUBLISH_MODE must be 'dry_run' or 'live'")

    urn = (env.get("LINKEDIN_AUTHOR_URN") or "").strip() or None
    if urn is not None and not AUTHOR_URN_RE.match(urn):
        raise ConfigError("LINKEDIN_AUTHOR_URN must look like urn:li:person:<id>")

    token = (env.get("LINKEDIN_ACCESS_TOKEN") or "").strip() or None
    if token in {"your_linkedin_access_token"}:
        token = None

    approvers = frozenset(
        a.strip() for a in (env.get("APPROVER_IDS") or "").split(",") if a.strip()
    )
    bad = approvers & RESERVED_NON_HUMAN_IDS
    if bad:
        raise ConfigError(f"APPROVER_IDS may not contain non-human ids: {sorted(bad)}")

    if mode == "live" and (not token or not urn):
        raise ConfigError(
            "PUBLISH_MODE=live requires LINKEDIN_ACCESS_TOKEN and LINKEDIN_AUTHOR_URN"
        )

    return Settings(
        publish_mode=mode,
        linkedin_access_token=token,
        linkedin_author_urn=urn,
        approver_ids=approvers,
        approval_ttl_seconds=_int(env, "APPROVAL_TTL_SECONDS", 24 * 3600, 60, 7 * 24 * 3600),
        max_revisions=_int(env, "MAX_REVISIONS", 2, 0, 5),
        db_path=env.get("PUBLISHER_DB_PATH") or "publisher.db",
        request_timeout_seconds=float(_int(env, "LINKEDIN_TIMEOUT_SECONDS", 15, 1, 60)),
        api_token=(env.get("API_TOKEN") or "").strip() or None,
        gemini_model=env.get("GEMINI_MODEL") or "gemini-3.1-flash-lite",
    )
