"""The publishing boundary.

:func:`publish_run` is the ONLY code path that can call
``LinkedInClient.create_post``. It re-reads the run from the database (it never
trusts in-memory agent state) and refuses to publish unless every check below
passes:

1. the run exists and is in the APPROVED state (failed, rejected, pending,
   incomplete or already-published runs are refused);
2. no manual reconciliation is outstanding for the run;
3. the stored draft still matches its stored hash;
4. a human approval exists that is unrevoked, unused, unexpired, bound to the
   exact current draft hash, and given by a currently authorised reviewer;
5. the same content has not already been published;
6. live mode is enabled in config AND requested on this call AND the client is
   a real client. Otherwise it is a dry run.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from .approval import ApprovalService, is_authorized_reviewer
from .config import Settings
from .linkedin import CredentialError, DryRunClient, LinkedInClient, build_payload
from .models import Status, content_hash
from .store import InvalidTransition, Store

log = logging.getLogger(__name__)


class PublishBlocked(RuntimeError):
    pass


@dataclass
class PublishResult:
    run_id: str
    mode: str  # dry_run | live
    outcome: str  # dry_run | success | rejected | ambiguous
    payload: dict = field(default_factory=dict)
    post_id: str = ""
    detail: str = ""


def _block(store: Store, run_id: str, actor: str, reason: str):
    try:
        store.log_event(run_id, actor, f"publish blocked: {reason}")
    except Exception:  # pragma: no cover - audit must not mask the block
        pass
    raise PublishBlocked(reason)


def publish_run(run_id: str, *, store: Store, settings: Settings, actor: str,
                client=None, live: bool = False) -> PublishResult:
    run = store.get_run(run_id)  # raises RunNotFound

    if run.reconciliation_required:
        _block(store, run_id, actor, "a previous attempt had an ambiguous result; "
               "reconcile it manually before publishing again")
    if run.status != Status.APPROVED:
        _block(store, run_id, actor, f"run is {run.status.value}; only approved runs can be published")
    if not run.draft.strip() or content_hash(run.draft) != run.draft_hash:
        _block(store, run_id, actor, "stored draft does not match its recorded hash")

    approvals = ApprovalService(store, settings)
    check = approvals.current_approval(run, store.clock())
    if check.approval is None:
        _block(store, run_id, actor, check.reason)
    approval = check.approval

    prior = store.is_content_published(run.draft_hash)
    if prior:
        _block(store, run_id, actor, f"identical content was already published (run {prior})")

    go_live = bool(live and settings.live_publishing_enabled)
    if live and not go_live:
        _block(store, run_id, actor, "live publishing requested but not enabled "
               "(set PUBLISH_MODE=live with token and author URN; never under tests)")

    if not go_live:
        dry = client if isinstance(client, DryRunClient) else DryRunClient(
            author_urn=settings.linkedin_author_urn or "urn:li:person:DRY_RUN")
        outcome = dry.create_post(run.draft)
        with store.tx() as c:
            aid = store.start_attempt(c, run_id, run.draft_hash, "dry_run", actor)
            store.finish_attempt(c, aid, "dry_run", detail=outcome.detail)
        # Approval is NOT consumed and status is unchanged: a dry run is a preview.
        return PublishResult(run_id, "dry_run", "dry_run",
                             payload=build_payload(dry.author_urn, run.draft),
                             detail="dry run: nothing was sent to LinkedIn")

    if client is None:
        client = LinkedInClient(settings.linkedin_access_token, settings.linkedin_author_urn,
                                timeout=settings.request_timeout_seconds)
    if not getattr(client, "is_live", False):
        _block(store, run_id, actor, "live publish requires a real LinkedIn client")

    try:
        client.validate_credentials()
    except CredentialError as exc:
        _block(store, run_id, actor, f"credential validation failed: {exc}")

    # Claim the run atomically. reconciliation_required is set *before* the
    # request so a crash mid-request leaves the run blocked, not retryable.
    try:
        with store.tx() as c:
            row = c.execute("SELECT draft_hash FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row["draft_hash"] != approval.draft_hash:
                raise PublishBlocked("draft changed after approval")
            store.consume_approval(c, approval.id)
            store.transition(run_id, [Status.APPROVED], Status.PUBLISHING, actor,
                             note=f"publishing approval {approval.id[:8]} by {approval.reviewer}",
                             conn=c, reconciliation_required=1)
            attempt_id = store.start_attempt(c, run_id, run.draft_hash, "live", actor)
    except InvalidTransition as exc:
        _block(store, run_id, actor, f"could not claim run for publishing: {exc}")

    outcome = client.create_post(run.draft)
    payload = build_payload(client.author_urn, run.draft)

    with store.tx() as c:
        store.finish_attempt(c, attempt_id, outcome.kind, outcome.http_status,
                             outcome.post_id, outcome.detail)
        if outcome.kind == "success":
            store.mark_content_published(c, run.draft_hash, run_id, outcome.post_id)
            store.transition(run_id, [Status.PUBLISHING], Status.PUBLISHED, actor,
                             note=f"published {outcome.post_id}", conn=c,
                             reconciliation_required=0, linkedin_post_id=outcome.post_id)
        elif outcome.kind == "rejected":
            store.transition(run_id, [Status.PUBLISHING], Status.FAILED, actor,
                             note=f"LinkedIn rejected the request ({outcome.http_status})",
                             conn=c, reconciliation_required=0, failure_stage="publishing",
                             failure_reason=outcome.detail or f"HTTP {outcome.http_status}")
        else:
            store.transition(run_id, [Status.PUBLISHING], Status.FAILED, actor,
                             note="ambiguous LinkedIn response; manual reconciliation required",
                             conn=c, reconciliation_required=1, failure_stage="publishing",
                             failure_reason=outcome.detail or "ambiguous response")
    return PublishResult(run_id, "live", outcome.kind, payload=payload,
                         post_id=outcome.post_id, detail=outcome.detail)


# ---------------------------------------------------------------- recovery
def reconcile(run_id: str, *, store: Store, settings: Settings, reviewer: str,
              published: bool, post_id: str = "") -> None:
    """Human resolution of an ambiguous attempt after checking LinkedIn manually."""
    if not is_authorized_reviewer(reviewer, settings):
        raise PublishBlocked(f"'{reviewer}' is not an authorized reviewer")
    run = store.get_run(run_id)
    if not run.reconciliation_required:
        raise PublishBlocked("run does not need reconciliation")
    with store.tx() as c:
        if published:
            if not store.is_content_published(run.draft_hash):
                store.mark_content_published(c, run.draft_hash, run_id, post_id)
            store.transition(run_id, [Status.FAILED, Status.PUBLISHING], Status.PUBLISHED,
                             reviewer, note="reconciled: post exists on LinkedIn", conn=c,
                             reconciliation_required=0, linkedin_post_id=post_id)
        else:
            if run.status == Status.PUBLISHING:
                store.transition(run_id, [Status.PUBLISHING], Status.FAILED, reviewer,
                                 note="reconciled: interrupted attempt", conn=c)
            store.transition(run_id, [Status.FAILED], Status.PENDING_APPROVAL, reviewer,
                             note="reconciled: post not found; fresh approval required",
                             conn=c, reconciliation_required=0, failure_stage="",
                             failure_reason="")


def return_failed_to_review(run_id: str, *, store: Store, settings: Settings,
                            reviewer: str) -> None:
    """After a definite publishing failure, send the run back for a NEW approval."""
    if not is_authorized_reviewer(reviewer, settings):
        raise PublishBlocked(f"'{reviewer}' is not an authorized reviewer")
    run = store.get_run(run_id)
    if run.status != Status.FAILED or run.failure_stage != "publishing":
        raise PublishBlocked("only runs whose publishing failed can be retried")
    if run.reconciliation_required:
        raise PublishBlocked("reconcile the ambiguous attempt first")
    store.transition(run_id, [Status.FAILED], Status.PENDING_APPROVAL, reviewer,
                     note="returned to review after failed publish", failure_stage="",
                     failure_reason="")
