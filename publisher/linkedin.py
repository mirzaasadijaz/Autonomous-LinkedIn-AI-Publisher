"""LinkedIn API client (official endpoints only) and a dry-run stand-in.

Uses the endpoints documented for the "Share on LinkedIn" and "Sign In with
LinkedIn using OpenID Connect" products:

* ``GET  https://api.linkedin.com/v2/userinfo``  (scope ``openid profile``)
* ``POST https://api.linkedin.com/v2/ugcPosts``  (scope ``w_member_social``)

Post creation is never retried automatically. A response that does not prove
the post was or was not created is reported as ``ambiguous`` and the caller
must require manual reconciliation.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

import requests

from .redact import redact

log = logging.getLogger(__name__)

USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
UGC_POSTS_URL = "https://api.linkedin.com/v2/ugcPosts"
USER_AGENT = "ai-content-publisher/2.0 (+human-in-the-loop)"


class CredentialError(RuntimeError):
    pass


@dataclass
class PublishOutcome:
    kind: str  # success | rejected | ambiguous | dry_run
    http_status: Optional[int] = None
    post_id: str = ""
    detail: str = ""
    retry_after: Optional[int] = None


def build_payload(author_urn: str, text: str) -> dict:
    return {
        "author": author_urn,
        "lifecycleState": "PUBLISHED",
        "specificContent": {
            "com.linkedin.ugc.ShareContent": {
                "shareCommentary": {"text": text},
                "shareMediaCategory": "NONE",
            }
        },
        "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
    }


class LinkedInClient:
    is_live = True

    def __init__(self, access_token: str, author_urn: str, *, timeout: float = 15.0,
                 session: Optional[requests.Session] = None, sleep=time.sleep):
        if not access_token:
            raise CredentialError("LINKEDIN_ACCESS_TOKEN is not set")
        if not author_urn:
            raise CredentialError("LINKEDIN_AUTHOR_URN is not set")
        self._token = access_token
        self.author_urn = author_urn
        self.timeout = timeout
        self.session = session or requests.Session()
        self._sleep = sleep

    def __repr__(self) -> str:  # never show the token
        return f"LinkedInClient(author_urn={self.author_urn!r})"

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._token}",
            "X-Restli-Protocol-Version": "2.0.0",
            "User-Agent": USER_AGENT,
        }

    def _safe(self, text: str) -> str:
        return redact(text or "", [self._token])[:300]

    def validate_credentials(self, max_attempts: int = 3) -> str:
        """Check the token works and belongs to the configured author.

        GET is idempotent, so transient failures are retried with backoff.
        """
        last = ""
        for attempt in range(1, max_attempts + 1):
            try:
                r = self.session.get(USERINFO_URL, headers=self._headers(), timeout=self.timeout)
            except requests.RequestException as exc:
                last = f"network error: {type(exc).__name__}"
            else:
                if r.status_code == 200:
                    sub = (r.json() or {}).get("sub", "")
                    expected = self.author_urn.rsplit(":", 1)[-1]
                    if sub != expected:
                        raise CredentialError(
                            "access token belongs to a different member than LINKEDIN_AUTHOR_URN"
                        )
                    return sub
                if r.status_code in (401, 403):
                    raise CredentialError(
                        f"LinkedIn rejected the token ({r.status_code}); it may be expired "
                        "or missing the openid/profile scopes"
                    )
                last = f"HTTP {r.status_code}: {self._safe(r.text)}"
                if r.status_code != 429 and r.status_code < 500:
                    break
            if attempt < max_attempts:
                self._sleep(min(2 ** attempt, 10))
        raise CredentialError(f"could not validate LinkedIn credentials: {last}")

    def create_post(self, text: str) -> PublishOutcome:
        payload = build_payload(self.author_urn, text)
        headers = dict(self._headers(), **{"Content-Type": "application/json"})
        try:
            r = self.session.post(UGC_POSTS_URL, headers=headers, json=payload,
                                  timeout=self.timeout)
        except requests.ConnectTimeout:
            # The TCP connection was never established, so nothing was sent.
            return PublishOutcome("rejected", detail="connect timeout; request not sent")
        except requests.RequestException as exc:
            # Read timeouts / dropped connections: LinkedIn may have created it.
            return PublishOutcome("ambiguous", detail=f"{type(exc).__name__}: response not received")

        status = r.status_code
        if status == 201:
            post_id = r.headers.get("x-restli-id") or r.headers.get("X-RestLi-Id") or ""
            if not post_id:
                try:
                    post_id = (r.json() or {}).get("id", "")
                except ValueError:
                    post_id = ""
            return PublishOutcome("success", status, post_id=post_id)
        if status == 429:
            ra = r.headers.get("Retry-After")
            return PublishOutcome(
                "rejected", status, detail="rate limited by LinkedIn",
                retry_after=int(ra) if ra and ra.isdigit() else None,
            )
        if 400 <= status < 500:
            return PublishOutcome("rejected", status, detail=self._safe(r.text))
        # 5xx and unexpected 2xx/3xx: we cannot tell whether the post exists.
        return PublishOutcome("ambiguous", status, detail=self._safe(r.text))


@dataclass
class DryRunClient:
    """Records what would have been sent. Never touches the network."""

    author_urn: str = "urn:li:person:DRY_RUN"
    sent_payloads: list = field(default_factory=list)
    is_live = False

    def validate_credentials(self) -> str:
        return "dry-run"

    def create_post(self, text: str) -> PublishOutcome:
        self.sent_payloads.append(build_payload(self.author_urn, text))
        return PublishOutcome("dry_run", detail="dry run: no request sent")
