from typing import TypedDict


class LinkedInPostState(TypedDict, total=False):
    """In-memory graph state. The database (publisher.store) is the source of
    truth for status, drafts and approvals; this only carries the run id and a
    few values for streaming progress to the UI."""

    run_id: str
    status: str
    topic: str
    current_draft: str
    feedback: str
    iteration_count: int
