"""LangGraph workflow: research -> draft -> verify -> (bounded revise) -> human review.

The graph ends at PENDING_HUMAN_APPROVAL. It has NO publisher node: publishing
is a separate, explicit step (``publisher.publishing.publish_run``) that a
human triggers after approving the exact draft.

Routing after verification:

* fact-check passed               -> pending human approval
* failed, revisions remaining     -> redraft with checker feedback
* failed, revision limit reached  -> pending human approval, flagged with the
                                     unresolved issues (never auto-approved)
"""
from __future__ import annotations

import logging
from typing import Optional

from langgraph.graph import END, StateGraph

from nodes import Backend, normalize_post
from publisher.config import Settings
from publisher.factcheck import build_report
from publisher.models import Status
from publisher.store import Store
from state import LinkedInPostState

log = logging.getLogger(__name__)
ACTOR = "agent"


def build_graph(backend: Backend, store: Store, settings: Settings):
    def research(state: LinkedInPostState) -> LinkedInPostState:
        run_id = state["run_id"]
        topic = ""
        for _ in range(2):  # one bounded retry if the agent repeats a used topic
            topic = (backend.find_topic(store.used_topics()) or "").strip()[:200]
            if topic and not store.is_topic_used(topic):
                break
        else:
            raise RuntimeError(f"topic agent returned an empty or already-used topic: {topic!r}")
        sources = backend.research(topic)
        store.set_sources(run_id, topic, sources)
        store.mark_topic_used(topic)
        log.info("run %s: topic %r with %d sources", run_id, topic, len(sources))
        return {"topic": topic}

    def draft(state: LinkedInPostState) -> LinkedInPostState:
        run_id = state["run_id"]
        run = store.get_run(run_id)
        is_revision = run.status == Status.REVISION_REQUIRED
        text = normalize_post(backend.draft(run.topic, run.sources, run.feedback if is_revision else "",
                                            run.draft))
        if not text:
            raise RuntimeError("creator returned an empty draft")
        with store.tx() as c:
            store.set_draft(run_id, text, ACTOR, conn=c)
            store.transition(
                run_id, [Status.RESEARCHING, Status.REVISION_REQUIRED], Status.DRAFT_GENERATED,
                ACTOR, conn=c,
                revision_count=run.revision_count + (1 if is_revision else 0),
            )
        return {"current_draft": text, "status": Status.DRAFT_GENERATED.value}

    def verify(state: LinkedInPostState) -> LinkedInPostState:
        run_id = state["run_id"]
        store.transition(run_id, [Status.DRAFT_GENERATED], Status.VERIFYING, ACTOR)
        run = store.get_run(run_id)
        raw = backend.fact_check(run.draft, run.sources)
        report = build_report(raw, run.draft, run.sources)
        store.set_fact_check(run_id, report)
        if report.passed:
            store.transition(run_id, [Status.VERIFYING], Status.PENDING_APPROVAL, ACTOR,
                             note="fact-check passed; awaiting human approval", feedback="")
            return {"status": Status.PENDING_APPROVAL.value, "feedback": ""}
        feedback = "\n".join(report.issues)[:2000]
        store.transition(run_id, [Status.VERIFYING], Status.REVISION_REQUIRED, ACTOR,
                         note="fact-check failed", feedback=feedback)
        return {"status": Status.REVISION_REQUIRED.value, "feedback": feedback,
                "iteration_count": run.revision_count}

    def escalate(state: LinkedInPostState) -> LinkedInPostState:
        run_id = state["run_id"]
        store.transition(
            run_id, [Status.REVISION_REQUIRED], Status.PENDING_APPROVAL, ACTOR,
            note="revision limit reached; human review required",
            needs_attention=(f"Automated verification still failing after "
                             f"{settings.max_revisions} revision(s). Not auto-approved."),
        )
        return {"status": Status.PENDING_APPROVAL.value}

    def route_entry(state: LinkedInPostState) -> str:
        run = store.get_run(state["run_id"])
        if run.status == Status.RESEARCHING:
            return "research"
        if run.status == Status.REVISION_REQUIRED:
            return "draft"
        raise RuntimeError(f"cannot start graph for a run that is {run.status.value}")

    def route_after_verify(state: LinkedInPostState) -> str:
        run = store.get_run(state["run_id"])
        if run.status == Status.PENDING_APPROVAL:
            return "done"
        if run.revision_count < settings.max_revisions:
            return "revise"
        return "escalate"

    g = StateGraph(LinkedInPostState)
    g.add_node("research", research)
    g.add_node("draft", draft)
    g.add_node("verify", verify)
    g.add_node("escalate", escalate)
    g.set_conditional_entry_point(route_entry, {"research": "research", "draft": "draft"})
    g.add_edge("research", "draft")
    g.add_edge("draft", "verify")
    g.add_conditional_edges("verify", route_after_verify,
                            {"done": END, "revise": "draft", "escalate": "escalate"})
    g.add_edge("escalate", END)
    return g.compile()


def recursion_limit(settings: Settings) -> int:
    # research + (draft + verify) * (revisions + 1) + escalate, plus headroom.
    return 2 * (settings.max_revisions + 1) + 6


def run_generation(backend: Backend, store: Store, settings: Settings,
                   run_id: Optional[str] = None, on_step=None) -> str:
    """Generate (or revise) a draft and stop at human review. Returns run id.

    Any exception marks the run FAILED; it never leaves a run approvable.
    """
    run_id = run_id or store.create_run(actor=ACTOR)
    graph = build_graph(backend, store, settings)
    try:
        for step in graph.stream({"run_id": run_id},
                                 config={"recursion_limit": recursion_limit(settings)}):
            if on_step:
                on_step(step)
    except Exception as exc:
        log.exception("run %s failed during generation", run_id)
        run = store.get_run(run_id)
        if run.status in (Status.RESEARCHING, Status.DRAFT_GENERATED, Status.VERIFYING,
                          Status.REVISION_REQUIRED):
            store.transition(run_id, [run.status], Status.FAILED, ACTOR,
                             note=f"generation error: {type(exc).__name__}",
                             failure_stage="generation",
                             failure_reason=f"{type(exc).__name__}: {str(exc)[:300]}")
        raise
    return run_id


def get_linkedin_agent(backend: Backend, store: Store, settings: Settings):
    """Backward-compatible name for the compiled graph."""
    return build_graph(backend, store, settings)
