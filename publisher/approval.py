"""Human review actions: approve, reject, request revision, edit.

Approvals are written *only* here, and only for a reviewer on the
``APPROVER_IDS`` allowlist. The agents never call this module, and nothing an
LLM outputs is ever read as an approval.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .config import RESERVED_NON_HUMAN_IDS, Settings
from .models import Status
from .store import Approval, InvalidTransition, Run, Store

MIN_CONFIRM_PREFIX = 8
MAX_POST_CHARS = 3000  # LinkedIn's commentary limit


class ApprovalError(RuntimeError):
    pass


class UnauthorizedReviewer(ApprovalError):
    pass


class StaleDraft(ApprovalError):
    """The reviewer confirmed a different version of the draft than is stored."""


class UnacknowledgedIssues(ApprovalError):
    pass


def is_authorized_reviewer(reviewer: str, settings: Settings) -> bool:
    r = (reviewer or "").strip()
    return bool(r) and r not in RESERVED_NON_HUMAN_IDS and r in settings.approver_ids


def _require_reviewer(reviewer: str, settings: Settings) -> str:
    if not is_authorized_reviewer(reviewer, settings):
        raise UnauthorizedReviewer(
            f"'{reviewer}' is not an authorized reviewer (see APPROVER_IDS)"
        )
    return reviewer.strip()


@dataclass
class ApprovalCheck:
    approval: Optional[Approval]
    reason: str  # empty when valid


class ApprovalService:
    def __init__(self, store: Store, settings: Settings):
        self.store = store
        self.settings = settings

    # ------------------------------------------------------------ actions
    def approve(self, run_id: str, reviewer: str, confirm_hash: str,
                acknowledge_issues: bool = False) -> str:
        reviewer = _require_reviewer(reviewer, self.settings)
        run = self.store.get_run(run_id)
        if run.status != Status.PENDING_APPROVAL:
            raise ApprovalError(f"run is {run.status.value}, not pending human approval")
        if not run.draft.strip():
            raise ApprovalError("draft is empty")
        if len(run.draft) > MAX_POST_CHARS:
            raise ApprovalError(f"draft exceeds {MAX_POST_CHARS} characters")
        confirm = (confirm_hash or "").strip().lower()
        if len(confirm) < MIN_CONFIRM_PREFIX or not run.draft_hash.startswith(confirm):
            raise StaleDraft(
                "confirmation hash does not match the current draft; run `show` again "
                "and confirm the hash of the version you reviewed"
            )
        issues = run.unresolved_issues()
        if issues and not acknowledge_issues:
            raise UnacknowledgedIssues(
                "draft has unresolved issues; review them and pass --acknowledge-issues: "
                + "; ".join(issues)
            )
        with self.store.tx() as c:
            # Re-check inside the write lock: the draft may have changed
            # between our read and now.
            row = c.execute("SELECT draft_hash FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row["draft_hash"] != run.draft_hash:
                raise StaleDraft("draft changed while approving")
            self.store.revoke_approvals(c, run_id, "superseded by newer approval")
            aid = self.store.add_approval(
                c, run_id, run.draft_hash, reviewer, self.settings.approval_ttl_seconds,
                acknowledged=bool(issues),
            )
            self.store.transition(
                run_id, [Status.PENDING_APPROVAL], Status.APPROVED, reviewer,
                note=f"approved sha256 {run.draft_hash[:12]}"
                + (" (unresolved issues acknowledged)" if issues else ""),
                conn=c,
            )
        return aid

    def reject(self, run_id: str, reviewer: str, reason: str = "") -> None:
        reviewer = _require_reviewer(reviewer, self.settings)
        with self.store.tx() as c:
            self.store.revoke_approvals(c, run_id, "rejected")
            self.store.transition(
                run_id, [Status.PENDING_APPROVAL, Status.APPROVED, Status.REVISION_REQUIRED],
                Status.REJECTED, reviewer, note=f"rejected: {reason}"[:500], conn=c,
            )

    def request_revision(self, run_id: str, reviewer: str, notes: str) -> None:
        reviewer = _require_reviewer(reviewer, self.settings)
        if not notes.strip():
            raise ApprovalError("revision notes are required")
        with self.store.tx() as c:
            self.store.revoke_approvals(c, run_id, "revision requested")
            # APPROVED -> REVISION_REQUIRED is not a direct transition; go via
            # PENDING_APPROVAL so the state machine stays simple.
            run = self.store.get_run(run_id)
            if run.status == Status.APPROVED:
                self.store.transition(run_id, [Status.APPROVED], Status.PENDING_APPROVAL,
                                      reviewer, note="approval withdrawn", conn=c)
            self.store.transition(
                run_id, [Status.PENDING_APPROVAL], Status.REVISION_REQUIRED, reviewer,
                note="revision requested by reviewer", conn=c,
                feedback=f"Human reviewer notes: {notes.strip()}"[:2000],
                revision_count=0,  # human grants a fresh, still bounded, budget
                needs_attention="",
            )

    def edit_draft(self, run_id: str, reviewer: str, new_text: str) -> str:
        """Human edit. Invalidates any approval and returns to pending approval."""
        reviewer = _require_reviewer(reviewer, self.settings)
        text = new_text.strip()
        if not text:
            raise ApprovalError("draft cannot be empty")
        if len(text) > MAX_POST_CHARS:
            raise ApprovalError(f"draft exceeds {MAX_POST_CHARS} characters")
        with self.store.tx() as c:
            run = self.store.get_run(run_id)
            if run.status not in (Status.PENDING_APPROVAL, Status.APPROVED):
                raise InvalidTransition(f"cannot edit a run that is {run.status.value}")
            h = self.store.set_draft(run_id, text, reviewer, conn=c)
            self.store.transition(
                run_id, [Status.PENDING_APPROVAL, Status.APPROVED], Status.PENDING_APPROVAL,
                reviewer, note="draft edited by reviewer; previous approval invalidated", conn=c,
            )
        return h

    # -------------------------------------------------------------- query
    def current_approval(self, run: Run, now: float) -> ApprovalCheck:
        """Return the approval that authorises publishing ``run`` right now."""
        approvals = self.store.approvals_for(run.id)
        if not approvals:
            return ApprovalCheck(None, "no human approval recorded")
        reasons = []
        for a in approvals:
            if a.revoked_at is not None:
                reasons.append(f"approval revoked ({a.revoked_reason})")
                continue
            if a.consumed_at is not None:
                reasons.append("approval already used")
                continue
            if a.draft_hash != run.draft_hash:
                reasons.append("approval was given to a different version of the draft")
                continue
            if a.expires_at <= now:
                reasons.append("approval expired")
                continue
            if not is_authorized_reviewer(a.reviewer, self.settings):
                reasons.append(f"approver '{a.reviewer}' is no longer authorized")
                continue
            return ApprovalCheck(a, "")
        return ApprovalCheck(None, reasons[0] if reasons else "no valid approval")
