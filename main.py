"""FastAPI dashboard: generate drafts and preview them. It cannot publish.

There is deliberately no approve or publish endpoint. Approval and publishing
happen through the reviewer CLI (``cli.py``), which checks the reviewer's
identity against ``APPROVER_IDS``.

Access control: if ``API_TOKEN`` is set, every /api request must send it in
the ``X-API-Token`` header. If it is not set, /api only answers loopback
clients (127.0.0.1 / ::1).
"""
from __future__ import annotations

import hmac
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from publisher.config import load_settings
from publisher.redact import configure_logging
from publisher.store import RunNotFound, Store

load_dotenv()
settings = load_settings()
configure_logging(settings.secrets())
store = Store(settings.db_path)
app = FastAPI(title="AI Content Publisher (human-in-the-loop)")
_RUN_ID_RE = re.compile(r"^[a-f0-9]{12}$")
_INDEX = Path(__file__).with_name("index.html")


def require_access(request: Request) -> None:
    if settings.api_token:
        given = request.headers.get("x-api-token", "")
        if not hmac.compare_digest(given.encode(), settings.api_token.encode()):
            raise HTTPException(status_code=401, detail="invalid or missing API token")
        return
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise HTTPException(status_code=403, detail="set API_TOKEN to allow non-local access")


def _summary(run) -> dict:
    return {
        "run_id": run.id,
        "status": run.status.value,
        "topic": run.topic,
        "draft": run.draft,
        "draft_sha256": run.draft_hash,
        "sources": [{"url": s.url, "title": s.title} for s in run.sources],
        "fact_check": run.fact_check.to_dict() if run.fact_check else None,
        "unresolved_issues": run.unresolved_issues(),
        "revision_count": run.revision_count,
        "live_publishing_enabled": settings.live_publishing_enabled,
        "next_step": f"python cli.py show {run.id}",
    }


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    return _INDEX.read_text(encoding="utf-8")


@app.get("/api/status", dependencies=[Depends(require_access)])
async def status():
    return {"live_publishing_enabled": settings.live_publishing_enabled,
            "mode": settings.mode_banner()}


@app.post("/api/generate", dependencies=[Depends(require_access)])
def generate():
    """Research, draft and verify. Stops at pending human approval."""
    from agent import run_generation
    from nodes import DemoBackend, GeminiTavilyBackend

    backend = (DemoBackend() if os.getenv("DEMO_BACKEND") == "1"
               else GeminiTavilyBackend(model=settings.gemini_model))
    try:
        run_id = run_generation(backend, store, settings)
    except Exception:
        raise HTTPException(status_code=500, detail="generation failed; see server logs")
    return _summary(store.get_run(run_id))


@app.get("/api/runs/{run_id}", dependencies=[Depends(require_access)])
def get_run(run_id: str):
    if not _RUN_ID_RE.match(run_id):
        raise HTTPException(status_code=400, detail="invalid run id")
    try:
        return _summary(store.get_run(run_id))
    except RunNotFound:
        raise HTTPException(status_code=404, detail="run not found")


@app.post("/api/generate-and-post")
def removed_endpoint():
    raise HTTPException(
        status_code=410,
        detail="Removed: publishing now requires human approval via cli.py",
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8080)
