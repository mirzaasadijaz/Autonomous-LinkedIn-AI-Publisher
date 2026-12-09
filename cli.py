"""Reviewer command line: generate, review, approve and publish posts.

The reviewer's identity is the operating-system login of the person running
the command (``getpass.getuser()``), checked against ``APPROVER_IDS``. There is
no flag to claim another identity.

Typical flow::

    python cli.py generate --demo        # or without --demo for Gemini + Tavily
    python cli.py show <run_id>          # preview, sources, fact-check, hash
    python cli.py approve <run_id> --confirm <hash prefix shown by `show`>
    python cli.py publish <run_id>       # dry run (default)
    python cli.py publish <run_id> --live   # only if PUBLISH_MODE=live
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time

from dotenv import load_dotenv

from publisher.approval import ApprovalError, ApprovalService
from publisher.config import ConfigError, Settings, load_settings
from publisher.linkedin import build_payload
from publisher.publishing import (PublishBlocked, publish_run, reconcile,
                                  return_failed_to_review)
from publisher.redact import configure_logging
from publisher.store import InvalidTransition, RunNotFound, Store


def _fmt_time(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def _backend(args, settings: Settings):
    from nodes import DemoBackend, GeminiTavilyBackend

    if getattr(args, "demo", False):
        return DemoBackend()
    return GeminiTavilyBackend(model=settings.gemini_model)


def cmd_generate(args, settings, store, reviewer, out):
    from agent import run_generation

    def on_step(step):
        for node in step:
            out(f"  - {node} done")

    out("Running research -> draft -> verify (bounded revisions)...")
    run_id = run_generation(_backend(args, settings), store, settings, on_step=on_step)
    run = store.get_run(run_id)
    out(f"\nRun {run_id}: {run.status.value}")
    out(f"Next: python cli.py show {run_id}")
    return 0


def cmd_list(args, settings, store, reviewer, out):
    runs = store.list_runs()
    if not runs:
        out("No runs yet.")
    for r in runs:
        flag = " [RECONCILE]" if r.reconciliation_required else ""
        flag += " [NEEDS ATTENTION]" if r.unresolved_issues() and r.draft else ""
        out(f"{r.id}  {r.status.value:<26} {_fmt_time(r.created_at)}  {r.topic[:50]}{flag}")
    return 0


def cmd_show(args, settings, store, reviewer, out):
    r = store.get_run(args.run_id)
    out(f"== {settings.mode_banner()} ==\n")
    out(f"Run:      {r.id}")
    out(f"Status:   {r.status.value}")
    out(f"Topic:    {r.topic}")
    out(f"Revisions by agents: {r.revision_count} (limit {settings.max_revisions})")
    out(f"Draft sha256: {r.draft_hash}")
    out(f"  -> to approve this exact text: python cli.py approve {r.id} --confirm {r.draft_hash[:12]}")
    out("\n---- POST PREVIEW (exact text that would be posted) ----")
    out(r.draft or "(no draft)")
    out(f"---- {len(r.draft)} characters ----\n")

    out("Sources (untrusted web content, recorded at research time):")
    for i, s in enumerate(r.sources, 1):
        out(f"  [{i}] {s.title}\n      {s.url}")
        if args.verbose:
            out(textwrap.indent(textwrap.fill(s.content, 96), "      | "))
    if not r.sources:
        out("  (none)")

    out("\nFact-check report (automated; LLM checks can be wrong):")
    if r.fact_check:
        out(f"  passed: {r.fact_check.passed}   current for this draft: {r.fact_check_is_current}")
        for c in r.fact_check.claims:
            out(f"  - [{c.status}] {c.text}" + (f"  <{c.source_url}>" if c.source_url else ""))
    else:
        out("  (none)")
    issues = r.unresolved_issues()
    if issues:
        out("\nUNRESOLVED ISSUES (approval requires --acknowledge-issues):")
        for i in issues:
            out(f"  ! {i}")

    approvals = store.approvals_for(r.id)
    if approvals:
        out("\nApprovals:")
        for a in approvals:
            state = ("revoked: " + a.revoked_reason if a.revoked_at else
                     "used" if a.consumed_at else
                     "expired" if a.expires_at <= time.time() else "active")
            out(f"  {a.reviewer} at {_fmt_time(a.created_at)} for sha256 {a.draft_hash[:12]} "
                f"expires {_fmt_time(a.expires_at)} [{state}]")
    if r.reconciliation_required:
        out("\n!! A publish attempt had an ambiguous result. Check your LinkedIn profile, then run"
            f"\n   python cli.py reconcile {r.id} --published <post-urn>   or   --not-published")
    if args.payload:
        out("\nPayload preview:")
        out(json.dumps(build_payload(settings.linkedin_author_urn or "urn:li:person:<YOUR_ID>",
                                     r.draft), indent=2))
    return 0


def cmd_approve(args, settings, store, reviewer, out):
    ApprovalService(store, settings).approve(
        args.run_id, reviewer, args.confirm, acknowledge_issues=args.acknowledge_issues)
    out(f"Approved by {reviewer}. Valid for {settings.approval_ttl_seconds // 3600}h, "
        "for this exact draft only; any edit invalidates it.")
    return 0


def cmd_reject(args, settings, store, reviewer, out):
    ApprovalService(store, settings).reject(args.run_id, reviewer, args.reason or "")
    out("Rejected.")
    return 0


def cmd_request_revision(args, settings, store, reviewer, out):
    ApprovalService(store, settings).request_revision(args.run_id, reviewer, args.notes)
    out(f"Revision requested. Run `python cli.py revise {args.run_id}` to redraft.")
    return 0


def cmd_revise(args, settings, store, reviewer, out):
    from agent import run_generation

    run_generation(_backend(args, settings), store, settings, run_id=args.run_id)
    out(f"Run {args.run_id}: {store.get_run(args.run_id).status.value}")
    return 0


def cmd_edit(args, settings, store, reviewer, out):
    run = store.get_run(args.run_id)
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            text = f.read()
    else:
        editor = os.environ.get("EDITOR", "nano")
        with tempfile.NamedTemporaryFile("w+", suffix=".txt", delete=False, encoding="utf-8") as tf:
            tf.write(run.draft)
            path = tf.name
        try:
            subprocess.run([editor, path], check=True)
            with open(path, encoding="utf-8") as f:
                text = f.read()
        finally:
            os.unlink(path)
    h = ApprovalService(store, settings).edit_draft(args.run_id, reviewer, text)
    out(f"Draft updated (sha256 {h[:12]}). Any earlier approval is void; "
        "the edited text has not been re-fact-checked.")
    return 0


def cmd_publish(args, settings, store, reviewer, out):
    out(f"== {settings.mode_banner()} ==")
    res = publish_run(args.run_id, store=store, settings=settings, actor=reviewer, live=args.live)
    if res.mode == "dry_run":
        out("DRY RUN: nothing was sent. Payload that would be sent:")
        out(json.dumps(res.payload, indent=2))
    elif res.outcome == "success":
        out(f"Published. LinkedIn post id: {res.post_id or '(not returned)'}")
    elif res.outcome == "rejected":
        out(f"LinkedIn rejected the post: {res.detail}. "
            f"Fix the issue, then `python cli.py retry {args.run_id}` (needs a new approval).")
        return 1
    else:
        out("Result is AMBIGUOUS: the post may or may not exist. Do not retry. "
            f"Check LinkedIn, then run `python cli.py reconcile {args.run_id} ...`.")
        return 2
    return 0


def cmd_reconcile(args, settings, store, reviewer, out):
    reconcile(args.run_id, store=store, settings=settings, reviewer=reviewer,
              published=bool(args.published), post_id=args.published or "")
    out("Reconciled.")
    return 0


def cmd_retry(args, settings, store, reviewer, out):
    return_failed_to_review(args.run_id, store=store, settings=settings, reviewer=reviewer)
    out("Returned to pending human approval. A fresh approval is required.")
    return 0


def cmd_audit(args, settings, store, reviewer, out):
    for e in store.events_for(args.run_id):
        out(f"{_fmt_time(e['at'])}  {e['actor']:<12} {e['from_status'] or '':<26} -> "
            f"{e['to_status'] or '':<26} {e['note']}")
    for a in store.attempts_for(args.run_id):
        out(f"attempt {a['id'][:8]} mode={a['mode']} outcome={a['outcome']} "
            f"http={a['http_status']} post={a['post_id']} by={a['actor']} {a['detail']}")
    return 0


def cmd_validate(args, settings, store, reviewer, out):
    from publisher.linkedin import LinkedInClient

    client = LinkedInClient(settings.linkedin_access_token or "", settings.linkedin_author_urn or "",
                            timeout=settings.request_timeout_seconds)
    client.validate_credentials()
    out("LinkedIn token is valid and matches LINKEDIN_AUTHOR_URN.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="AI Content Publisher reviewer CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="research, draft and verify a new post")
    g.add_argument("--demo", action="store_true", help="offline demo backend (no API keys)")
    g.set_defaults(fn=cmd_generate)

    sub.add_parser("list", help="list runs").set_defaults(fn=cmd_list)

    s = sub.add_parser("show", help="preview a draft with sources and fact-check")
    s.add_argument("run_id")
    s.add_argument("--verbose", "-v", action="store_true", help="show source excerpts")
    s.add_argument("--payload", action="store_true", help="show the API payload preview")
    s.set_defaults(fn=cmd_show)

    a = sub.add_parser("approve", help="approve the exact current draft")
    a.add_argument("run_id")
    a.add_argument("--confirm", required=True, help="sha256 prefix (>= 8 chars) shown by `show`")
    a.add_argument("--acknowledge-issues", action="store_true")
    a.set_defaults(fn=cmd_approve)

    r = sub.add_parser("reject")
    r.add_argument("run_id")
    r.add_argument("--reason", default="")
    r.set_defaults(fn=cmd_reject)

    rr = sub.add_parser("request-revision")
    rr.add_argument("run_id")
    rr.add_argument("--notes", required=True)
    rr.set_defaults(fn=cmd_request_revision)

    rv = sub.add_parser("revise", help="redraft a run after request-revision")
    rv.add_argument("run_id")
    rv.add_argument("--demo", action="store_true")
    rv.set_defaults(fn=cmd_revise)

    e = sub.add_parser("edit", help="edit the draft (invalidates approval)")
    e.add_argument("run_id")
    e.add_argument("--file", help="read new draft text from this file instead of $EDITOR")
    e.set_defaults(fn=cmd_edit)

    pb = sub.add_parser("publish", help="publish an approved run (dry run unless --live)")
    pb.add_argument("run_id")
    pb.add_argument("--live", action="store_true", help="send to LinkedIn (requires PUBLISH_MODE=live)")
    pb.set_defaults(fn=cmd_publish)

    rc = sub.add_parser("reconcile", help="resolve an ambiguous publish attempt")
    rc.add_argument("run_id")
    grp = rc.add_mutually_exclusive_group(required=True)
    grp.add_argument("--published", metavar="POST_URN")
    grp.add_argument("--not-published", action="store_true")
    rc.set_defaults(fn=cmd_reconcile)

    rt = sub.add_parser("retry", help="return a failed publish to review")
    rt.add_argument("run_id")
    rt.set_defaults(fn=cmd_retry)

    au = sub.add_parser("audit", help="show the audit trail for a run")
    au.add_argument("run_id")
    au.set_defaults(fn=cmd_audit)

    sub.add_parser("validate-credentials").set_defaults(fn=cmd_validate)
    return p


def main(argv=None, *, settings: Settings = None, store: Store = None,
         reviewer: str = None, out=print) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    try:
        settings = settings or load_settings()
    except ConfigError as exc:
        out(f"Configuration error: {exc}")
        return 3
    configure_logging(settings.secrets())
    store = store or Store(settings.db_path)
    reviewer = reviewer or getpass.getuser()
    try:
        return args.fn(args, settings, store, reviewer, out)
    except (ApprovalError, PublishBlocked, InvalidTransition, RunNotFound) as exc:
        out(f"Refused: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
