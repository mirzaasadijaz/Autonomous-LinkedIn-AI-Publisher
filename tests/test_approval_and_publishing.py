"""The publishing boundary: approval binding, expiry, duplicates, API failures."""
from dataclasses import replace

import pytest
import requests

from agent import run_generation
from nodes import DemoBackend
from publisher.approval import (ApprovalError, ApprovalService, StaleDraft,
                                UnacknowledgedIssues, UnauthorizedReviewer)
from publisher.config import ConfigError, load_settings
from publisher.linkedin import DryRunClient, LinkedInClient, UGC_POSTS_URL
from publisher.models import Status
from publisher.publishing import (PublishBlocked, publish_run, reconcile,
                                  return_failed_to_review)
from tests.helpers import FakeResponse, FakeSession, live_mode_allowed, live_settings


@pytest.fixture
def pending(store, settings):
    return run_generation(DemoBackend(checker_verdicts=[True]), store, settings)


def approve(store, settings, run_id, reviewer="alice", ack=False):
    run = store.get_run(run_id)
    return ApprovalService(store, settings).approve(run_id, reviewer, run.draft_hash[:12], ack)


def live_client(session):
    return LinkedInClient("test-token-abcdef123456", "urn:li:person:abc123",
                          session=session, sleep=lambda s: None)


# ------------------------------------------------------------------ approval
def test_missing_approval_blocks_publication(store, settings, pending):
    with pytest.raises(PublishBlocked, match="only approved runs"):
        publish_run(pending, store=store, settings=settings, actor="alice")
    # Forcing the status without an approval record is still blocked.
    with store.tx() as c:
        c.execute("UPDATE runs SET status='approved' WHERE id=?", (pending,))
    with pytest.raises(PublishBlocked, match="no human approval"):
        publish_run(pending, store=store, settings=settings, actor="alice")


def test_rejected_run_cannot_be_published(store, settings, pending):
    approve(store, settings, pending)
    ApprovalService(store, settings).reject(pending, "alice", "off-brand")
    assert store.get_run(pending).status == Status.REJECTED
    with pytest.raises(PublishBlocked):
        publish_run(pending, store=store, settings=settings, actor="alice")


def test_expired_approval_blocks_publication(store, settings, pending, clock):
    approve(store, settings, pending)
    clock.advance(settings.approval_ttl_seconds + 1)
    with pytest.raises(PublishBlocked, match="expired"):
        publish_run(pending, store=store, settings=settings, actor="alice")


def test_draft_change_after_approval_invalidates_it(store, settings, pending):
    approve(store, settings, pending)
    svc = ApprovalService(store, settings)
    svc.edit_draft(pending, "alice", "A different post. #AI #ML #Data")
    run = store.get_run(pending)
    assert run.status == Status.PENDING_APPROVAL
    assert all(a.revoked_at for a in store.approvals_for(pending))
    with pytest.raises(PublishBlocked):
        publish_run(pending, store=store, settings=settings, actor="alice")
    # Re-approval requires acknowledging the edit was not re-fact-checked.
    with pytest.raises(UnacknowledgedIssues):
        approve(store, settings, pending)
    approve(store, settings, pending, ack=True)
    res = publish_run(pending, store=store, settings=settings, actor="alice")
    assert res.mode == "dry_run"


def test_direct_db_tampering_after_approval_is_blocked(store, settings, pending):
    approve(store, settings, pending)
    with store.tx() as c:
        c.execute("UPDATE runs SET draft='tampered' WHERE id=?", (pending,))
    with pytest.raises(PublishBlocked, match="hash"):
        publish_run(pending, store=store, settings=settings, actor="alice")


def test_approval_must_confirm_the_reviewed_version(store, settings, pending):
    with pytest.raises(StaleDraft):
        ApprovalService(store, settings).approve(pending, "alice", "deadbeef00")
    with pytest.raises(StaleDraft):
        ApprovalService(store, settings).approve(pending, "alice", "abc")  # too short


@pytest.mark.parametrize("who", ["mallory", "", "agent", "checker", "system"])
def test_unauthorized_approval_attempts(store, settings, pending, who):
    s = replace(settings, approver_ids=frozenset({"alice", "agent"}))  # 'agent' still refused
    with pytest.raises(UnauthorizedReviewer):
        approve(store, s, pending, reviewer=who)
    assert store.get_run(pending).status == Status.PENDING_APPROVAL


def test_reviewer_removed_from_allowlist_voids_approval(store, settings, pending):
    approve(store, settings, pending)
    s = replace(settings, approver_ids=frozenset({"bob"}))
    with pytest.raises(PublishBlocked, match="no longer authorized"):
        publish_run(pending, store=store, settings=s, actor="bob")


def test_config_refuses_non_human_approvers():
    with pytest.raises(ConfigError):
        load_settings({"APPROVER_IDS": "alice,llm"})


def test_unresolved_issues_need_acknowledgement(store, settings):
    run_id = run_generation(DemoBackend(checker_verdicts=[False]), store, settings)
    with pytest.raises(UnacknowledgedIssues):
        approve(store, settings, run_id)
    approve(store, settings, run_id, ack=True)
    assert store.approvals_for(run_id)[0].acknowledged_issues


def test_request_revision_loop_is_bounded_and_returns_to_human(store, settings, pending):
    ApprovalService(store, settings).request_revision(pending, "alice", "shorter please")
    assert store.get_run(pending).status == Status.REVISION_REQUIRED
    backend = DemoBackend(checker_verdicts=[True])
    run_generation(backend, store, settings, run_id=pending)
    run = store.get_run(pending)
    assert run.status == Status.PENDING_APPROVAL
    assert backend.calls["find_topic"] == 0  # revision reuses topic and sources
    with pytest.raises(ApprovalError):
        ApprovalService(store, settings).request_revision(pending, "alice", "  ")


# ------------------------------------------------------------------ dry run
def test_dry_run_never_publishes(store, settings, pending):
    approve(store, settings, pending)
    client = DryRunClient()
    res = publish_run(pending, store=store, settings=settings, actor="alice", client=client)
    assert res.mode == "dry_run" and res.outcome == "dry_run"
    assert res.payload["specificContent"]["com.linkedin.ugc.ShareContent"]["shareCommentary"]["text"] \
        == store.get_run(pending).draft
    run = store.get_run(pending)
    assert run.status == Status.APPROVED  # unchanged; approval not consumed
    assert store.approvals_for(pending)[0].consumed_at is None
    assert store.attempts_for(pending)[0]["mode"] == "dry_run"


def test_live_flag_is_refused_under_tests_even_in_live_mode(store, settings, pending):
    approve(store, settings, pending)
    s = live_settings(settings)
    assert not s.live_publishing_enabled  # pytest guard
    session = FakeSession()
    with pytest.raises(PublishBlocked, match="not enabled"):
        publish_run(pending, store=store, settings=s, actor="alice", live=True,
                    client=live_client(session))
    assert session.posts == []


def test_live_mode_without_live_flag_is_a_dry_run(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession()
    with live_mode_allowed():
        res = publish_run(pending, store=store, settings=live_settings(settings),
                          actor="alice", client=live_client(session))
    assert res.mode == "dry_run" and session.posts == []


# ------------------------------------------------------------------ mocked live
def test_explicitly_approved_publish_with_mocked_api(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession()
    with live_mode_allowed():
        res = publish_run(pending, store=store, settings=live_settings(settings),
                          actor="alice", live=True, client=live_client(session))
    assert res.outcome == "success" and res.post_id == "urn:li:share:1"
    assert len(session.posts) == 1
    url, kw = session.posts[0]
    assert url == UGC_POSTS_URL and kw["timeout"] == 15.0
    assert kw["json"]["specificContent"]["com.linkedin.ugc.ShareContent"]["shareCommentary"]["text"] \
        == store.get_run(pending).draft
    run = store.get_run(pending)
    assert run.status == Status.PUBLISHED and run.linkedin_post_id == "urn:li:share:1"
    assert store.approvals_for(pending)[0].consumed_at is not None
    assert [a["outcome"] for a in store.attempts_for(pending)] == ["success"]


def test_duplicate_publishing_attempts_are_blocked(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession()
    with live_mode_allowed():
        s = live_settings(settings)
        publish_run(pending, store=store, settings=s, actor="alice", live=True,
                    client=live_client(session))
        with pytest.raises(PublishBlocked):
            publish_run(pending, store=store, settings=s, actor="alice", live=True,
                        client=live_client(session))
        # Same text in a second run is also blocked as a duplicate.
        other = run_generation(DemoBackend(checker_verdicts=[True]), store, settings)
        ApprovalService(store, settings).edit_draft(other, "alice", store.get_run(pending).draft)
        approve(store, settings, other, ack=True)
        with pytest.raises(PublishBlocked, match="already published"):
            publish_run(other, store=store, settings=s, actor="alice", live=True,
                        client=live_client(session))
    assert len(session.posts) == 1


def test_api_rejection_marks_failed_and_needs_fresh_approval(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession(post=[FakeResponse(422, text="bad request")])
    with live_mode_allowed():
        res = publish_run(pending, store=store, settings=live_settings(settings),
                          actor="alice", live=True, client=live_client(session))
    assert res.outcome == "rejected"
    run = store.get_run(pending)
    assert run.status == Status.FAILED and not run.reconciliation_required
    with pytest.raises(PublishBlocked):
        publish_run(pending, store=store, settings=settings, actor="alice")
    return_failed_to_review(pending, store=store, settings=settings, reviewer="alice")
    assert store.get_run(pending).status == Status.PENDING_APPROVAL
    with pytest.raises(PublishBlocked, match="no human approval|only approved"):
        publish_run(pending, store=store, settings=settings, actor="alice")


def test_rate_limit_is_not_retried_automatically(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession(post=[FakeResponse(429, headers={"Retry-After": "60"})])
    with live_mode_allowed():
        res = publish_run(pending, store=store, settings=live_settings(settings),
                          actor="alice", live=True, client=live_client(session))
    assert res.outcome == "rejected" and len(session.posts) == 1


@pytest.mark.parametrize("failure", [
    FakeResponse(500, text="server error"),
    FakeResponse(502),
    requests.ReadTimeout("read timed out"),
    requests.ConnectionError("connection reset"),
])
def test_ambiguous_api_failure_requires_manual_reconciliation(store, settings, pending, failure):
    approve(store, settings, pending)
    session = FakeSession(post=[failure])
    with live_mode_allowed():
        s = live_settings(settings)
        res = publish_run(pending, store=store, settings=s, actor="alice", live=True,
                          client=live_client(session))
        assert res.outcome == "ambiguous"
        run = store.get_run(pending)
        assert run.status == Status.FAILED and run.reconciliation_required
        # No blind retry, not even through the retry command.
        with pytest.raises(PublishBlocked):
            return_failed_to_review(pending, store=store, settings=settings, reviewer="alice")
        with pytest.raises(PublishBlocked, match="ambiguous"):
            publish_run(pending, store=store, settings=s, actor="alice", live=True,
                        client=live_client(session))
    assert len(session.posts) == 1
    # Human checked LinkedIn: post does not exist -> back to review, fresh approval needed.
    with pytest.raises(PublishBlocked):
        reconcile(pending, store=store, settings=settings, reviewer="mallory", published=False)
    reconcile(pending, store=store, settings=settings, reviewer="alice", published=False)
    run = store.get_run(pending)
    assert run.status == Status.PENDING_APPROVAL and not run.reconciliation_required


def test_reconcile_as_published_records_duplicate_guard(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession(post=[requests.ReadTimeout()])
    with live_mode_allowed():
        publish_run(pending, store=store, settings=live_settings(settings), actor="alice",
                    live=True, client=live_client(session))
    reconcile(pending, store=store, settings=settings, reviewer="alice", published=True,
              post_id="urn:li:share:9")
    run = store.get_run(pending)
    assert run.status == Status.PUBLISHED
    assert store.is_content_published(run.draft_hash) == pending


def test_connect_timeout_is_a_definite_failure(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession(post=[requests.ConnectTimeout()])
    with live_mode_allowed():
        res = publish_run(pending, store=store, settings=live_settings(settings),
                          actor="alice", live=True, client=live_client(session))
    assert res.outcome == "rejected"
    assert not store.get_run(pending).reconciliation_required


def test_invalid_credentials_block_before_any_post(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession(get=[FakeResponse(401)])
    with live_mode_allowed():
        with pytest.raises(PublishBlocked, match="credential"):
            publish_run(pending, store=store, settings=live_settings(settings), actor="alice",
                        live=True, client=live_client(session))
    assert session.posts == []
    run = store.get_run(pending)
    assert run.status == Status.APPROVED  # nothing consumed; can retry after fixing token


def test_token_for_wrong_member_is_refused(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession(get=[FakeResponse(200, {"sub": "someone-else"})])
    with live_mode_allowed():
        with pytest.raises(PublishBlocked, match="different member"):
            publish_run(pending, store=store, settings=live_settings(settings), actor="alice",
                        live=True, client=live_client(session))
    assert session.posts == []


def test_token_never_appears_in_errors_or_repr(store, settings, pending):
    approve(store, settings, pending)
    session = FakeSession(post=[FakeResponse(400, text="bad token test-token-abcdef123456")])
    client = live_client(session)
    assert "test-token" not in repr(client)
    with live_mode_allowed():
        res = publish_run(pending, store=store, settings=live_settings(settings),
                          actor="alice", live=True, client=client)
    assert "test-token" not in res.detail
    assert "test-token" not in store.get_run(pending).failure_reason
    assert "test-token" not in repr(settings)


def test_live_config_requires_credentials():
    with pytest.raises(ConfigError):
        load_settings({"PUBLISH_MODE": "live"})
    with pytest.raises(ConfigError):
        load_settings({"LINKEDIN_AUTHOR_URN": "not-a-urn"})
    assert load_settings({}).publish_mode == "dry_run"
