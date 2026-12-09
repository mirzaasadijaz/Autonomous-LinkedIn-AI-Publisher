"""Workflow states, allowed transitions and shared data types."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, FrozenSet, List, Optional


class Status(str, Enum):
    RESEARCHING = "researching"
    DRAFT_GENERATED = "draft_generated"
    VERIFYING = "verification_in_progress"
    REVISION_REQUIRED = "revision_required"
    PENDING_APPROVAL = "pending_human_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    FAILED = "failed"


S = Status
TRANSITIONS: Dict[Status, FrozenSet[Status]] = {
    S.RESEARCHING: frozenset({S.DRAFT_GENERATED, S.FAILED}),
    S.DRAFT_GENERATED: frozenset({S.VERIFYING, S.FAILED}),
    S.VERIFYING: frozenset({S.PENDING_APPROVAL, S.REVISION_REQUIRED, S.FAILED}),
    # From REVISION_REQUIRED the agents may redraft, or (revision limit hit)
    # the run is handed to a human. It can never jump to APPROVED.
    S.REVISION_REQUIRED: frozenset({S.DRAFT_GENERATED, S.PENDING_APPROVAL, S.REJECTED, S.FAILED}),
    S.PENDING_APPROVAL: frozenset({S.APPROVED, S.REJECTED, S.REVISION_REQUIRED, S.PENDING_APPROVAL}),
    S.APPROVED: frozenset({S.PUBLISHING, S.PENDING_APPROVAL, S.REJECTED}),
    S.PUBLISHING: frozenset({S.PUBLISHED, S.FAILED}),
    # A failed publication goes back to a human; it needs a *fresh* approval.
    S.FAILED: frozenset({S.PENDING_APPROVAL, S.PUBLISHED}),
    S.REJECTED: frozenset(),
    S.PUBLISHED: frozenset(),
}


def is_allowed(src: Status, dst: Status) -> bool:
    return dst in TRANSITIONS.get(src, frozenset())


def content_hash(text: str) -> str:
    """Hash of the exact text that would be posted. Approval binds to this."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Source:
    url: str
    title: str = ""
    content: str = ""

    def to_dict(self) -> dict:
        return {"url": self.url, "title": self.title, "content": self.content}

    @classmethod
    def from_dict(cls, d: dict) -> "Source":
        return cls(url=d.get("url", ""), title=d.get("title", ""), content=d.get("content", ""))


@dataclass
class Claim:
    text: str
    status: str  # supported | unsupported | unverifiable
    source_url: Optional[str] = None
    evidence: str = ""


@dataclass
class FactCheckReport:
    passed: bool
    claims: List[Claim] = field(default_factory=list)
    issues: List[str] = field(default_factory=list)
    checked_hash: str = ""

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "claims": [c.__dict__ for c in self.claims],
            "issues": list(self.issues),
            "checked_hash": self.checked_hash,
        }

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["FactCheckReport"]:
        if not d:
            return None
        return cls(
            passed=bool(d.get("passed")),
            claims=[Claim(**c) for c in d.get("claims", [])],
            issues=list(d.get("issues", [])),
            checked_hash=d.get("checked_hash", ""),
        )
