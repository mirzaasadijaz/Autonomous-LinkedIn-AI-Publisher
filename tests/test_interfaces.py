"""CLI and web dashboard: end-to-end dry-run demo and endpoint protection."""
import importlib
import sys

import pytest

import cli
from publisher.models import Status
from publisher.redact import redact


def run_cli(argv, settings, store, reviewer="alice"):
    lines = []
    code = cli.main(argv, settings=settings, store=store, reviewer=reviewer, out=lines.append)
    return code, "\n".join(str(l) for l in lines)


def test_cli_end_to_end_dry_run_demo(settings, store):
    code, out = run_cli(["generate", "--demo"], settings, store)
    assert code == 0
    run = store.list_runs()[0]
    assert run.status == Status.PENDING_APPROVAL

    code, out = run_cli(["show", run.id, "--payload"], settings, store)
    assert "DRY-RUN MODE" in out and run.draft in out and run.draft_hash in out

    code, out = run_cli(["publish", run.id], settings, store)
    assert code == 1 and "Refused" in out

    code, out = run_cli(["approve", run.id, "--confirm", run.draft_hash[:12]], settings, store,
                        reviewer="mallory")
    assert code == 1 and "not an authorized reviewer" in out

    code, out = run_cli(["approve", run.id, "--confirm", run.draft_hash[:12]], settings, store)
    assert code == 0

    code, out = run_cli(["publish", run.id], settings, store)
    assert code == 0 and "DRY RUN: nothing was sent" in out

    code, out = run_cli(["publish", run.id, "--live"], settings, store)
    assert code == 1 and "not enabled" in out

    code, out = run_cli(["audit", run.id], settings, store)
    assert "approved" in out and "mode=dry_run" in out


def test_redaction():
    assert "secret123456" not in redact("Authorization: Bearer secret123456")
    assert "abcdef123456" not in redact("token=abcdef123456")
    assert "[REDACTED]" in redact("x mytoken-xyz-1 y", ["mytoken-xyz-1"])


@pytest.fixture
def web(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    monkeypatch.setenv("PUBLISHER_DB_PATH", str(tmp_path / "web.db"))
    monkeypatch.setenv("API_TOKEN", "web-token-123456")
    monkeypatch.setenv("DEMO_BACKEND", "1")
    monkeypatch.delenv("PUBLISH_MODE", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    sys.modules.pop("main", None)
    main = importlib.import_module("main")
    return TestClient(main.app)


def test_web_requires_token_and_cannot_publish(web):
    assert web.post("/api/generate").status_code == 401
    assert web.post("/api/generate", headers={"X-API-Token": "wrong"}).status_code == 401
    r = web.post("/api/generate", headers={"X-API-Token": "web-token-123456"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == Status.PENDING_APPROVAL.value
    assert body["live_publishing_enabled"] is False
    assert web.post("/api/generate-and-post").status_code == 410
    r = web.get(f"/api/runs/{body['run_id']}", headers={"X-API-Token": "web-token-123456"})
    assert r.status_code == 200 and r.json()["draft"] == body["draft"]
    assert web.get("/api/runs/../../etc", headers={"X-API-Token": "web-token-123456"}).status_code in (400, 404)
    paths = {getattr(route, "path", "") for route in web.app.routes}
    assert not any("approve" in p or p == "/api/publish" for p in paths)
