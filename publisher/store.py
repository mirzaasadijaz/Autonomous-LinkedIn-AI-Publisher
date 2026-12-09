"""SQLite persistence for runs, approvals, publication attempts and audit events.

Every status change goes through :meth:`Store.transition`, which is a
compare-and-swap ``UPDATE ... WHERE status = ?``. Two processes can therefore
never both move the same run from APPROVED to PUBLISHING.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterable, List, Optional

from .models import FactCheckReport, Source, Status, content_hash, is_allowed

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT '',
    draft TEXT NOT NULL DEFAULT '',
    draft_hash TEXT NOT NULL DEFAULT '',
    sources_json TEXT NOT NULL DEFAULT '[]',
    fact_check_json TEXT,
    feedback TEXT NOT NULL DEFAULT '',
    revision_count INTEGER NOT NULL DEFAULT 0,
    needs_attention TEXT NOT NULL DEFAULT '',
    reconciliation_required INTEGER NOT NULL DEFAULT 0,
    failure_stage TEXT NOT NULL DEFAULT '',
    failure_reason TEXT NOT NULL DEFAULT '',
    linkedin_post_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    draft_hash TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    acknowledged_issues INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at REAL,
    revoked_at REAL,
    revoked_reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS publication_attempts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    draft_hash TEXT NOT NULL,
    mode TEXT NOT NULL,
    actor TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    outcome TEXT NOT NULL DEFAULT 'started',
    http_status INTEGER,
    post_id TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS published_content (
    content_hash TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    post_id TEXT NOT NULL DEFAULT '',
    published_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    actor TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS topics (topic_name TEXT PRIMARY KEY, used_at REAL NOT NULL);
"""

RUN_FIELDS = {
    "topic", "draft", "draft_hash", "sources_json", "fact_check_json", "feedback",
    "revision_count", "needs_attention", "reconciliation_required", "failure_stage",
    "failure_reason", "linkedin_post_id",
}


class InvalidTransition(RuntimeError):
    pass


class RunNotFound(KeyError):
    pass


@dataclass
class Run:
    id: str
    status: Status
    topic: str
    draft: str
    draft_hash: str
    sources: List[Source]
    fact_check: Optional[FactCheckReport]
    feedback: str
    revision_count: int
    needs_attention: str
    reconciliation_required: bool
    failure_stage: str
    failure_reason: str
    linkedin_post_id: str
    created_at: float
    updated_at: float

    @property
    def fact_check_is_current(self) -> bool:
        return bool(self.fact_check) and self.fact_check.checked_hash == self.draft_hash

    def unresolved_issues(self) -> List[str]:
        """Issues a human must explicitly acknowledge before approving."""
        issues: List[str] = []
        if not self.fact_check:
            issues.append("No fact-check report exists for this draft.")
        elif not self.fact_check_is_current:
            issues.append("Draft changed after the last fact-check; it has not been re-verified.")
        elif not self.fact_check.passed:
            issues.extend(self.fact_check.issues or ["Automated fact-check did not pass."])
        if self.needs_attention:
            issues.append(self.needs_attention)
        # De-duplicate while preserving order.
        return list(dict.fromkeys(issues))


@dataclass
class Approval:
    id: str
    run_id: str
    draft_hash: str
    reviewer: str
    acknowledged_issues: bool
    created_at: float
    expires_at: float
    consumed_at: Optional[float]
    revoked_at: Optional[float]
    revoked_reason: str


class Store:
    def __init__(self, path: str = "publisher.db", clock=time.time):
        self.path = path
        self.clock = clock
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ tx
    @contextmanager
    def tx(self):
        """Serialised write transaction (BEGIN IMMEDIATE takes the write lock)."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    # ---------------------------------------------------------------- runs
    def create_run(self, actor: str = "system") -> str:
        run_id = uuid.uuid4().hex[:12]
        now = self.clock()
        with self.tx() as c:
            c.execute(
                "INSERT INTO runs (id, status, created_at, updated_at) VALUES (?,?,?,?)",
                (run_id, Status.RESEARCHING.value, now, now),
            )
            self._event(c, run_id, None, Status.RESEARCHING, actor, "run created")
        return run_id

    def get_run(self, run_id: str) -> Run:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise RunNotFound(run_id)
        return self._to_run(row)

    def list_runs(self, limit: int = 50) -> List[Run]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._to_run(r) for r in rows]

    def update_fields(self, run_id: str, conn=None, **fields) -> None:
        unknown = set(fields) - RUN_FIELDS
        if unknown:
            raise ValueError(f"unknown run fields: {unknown}")
        if "draft" in fields or "draft_hash" in fields:
            raise ValueError("use set_draft() to change draft content")
        self._update(conn, run_id, fields)

    def _update(self, conn, run_id: str, fields: dict) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        args = list(fields.values()) + [self.clock(), run_id]
        sql = f"UPDATE runs SET {cols}, updated_at = ? WHERE id = ?"
        if conn is not None:
            conn.execute(sql, args)
        else:
            with self.tx() as c:
                c.execute(sql, args)

    def set_sources(self, run_id: str, topic: str, sources: Iterable[Source]) -> None:
        self.update_fields(
            run_id, topic=topic, sources_json=json.dumps([s.to_dict() for s in sources])
        )

    def set_fact_check(self, run_id: str, report: FactCheckReport) -> None:
        self.update_fields(run_id, fact_check_json=json.dumps(report.to_dict()))

    def set_draft(self, run_id: str, text: str, actor: str, conn=None) -> str:
        """Store new draft content and revoke every outstanding approval.

        This is the only way to change draft text, so an edit can never keep
        an approval that was given to different content.
        """
        h = content_hash(text)

        def _do(c):
            c.execute(
                "UPDATE runs SET draft = ?, draft_hash = ?, updated_at = ? WHERE id = ?",
                (text, h, self.clock(), run_id),
            )
            c.execute(
                "UPDATE approvals SET revoked_at = ?, revoked_reason = 'draft modified' "
                "WHERE run_id = ? AND revoked_at IS NULL AND consumed_at IS NULL",
                (self.clock(), run_id),
            )
            self._event(c, run_id, None, None, actor, f"draft set (sha256 {h[:12]})")

        if conn is not None:
            _do(conn)
        else:
            with self.tx() as c:
                _do(c)
        return h

    def transition(
        self, run_id: str, expected: Iterable[Status], to: Status, actor: str,
        note: str = "", conn=None, **fields,
    ) -> None:
        """Atomically move ``run_id`` from one of ``expected`` to ``to``."""
        expected = [Status(e) for e in expected]
        for e in expected:
            if not is_allowed(e, to):
                raise InvalidTransition(f"{e.value} -> {to.value} is not an allowed transition")
        unknown = set(fields) - RUN_FIELDS
        if unknown or "draft" in fields or "draft_hash" in fields:
            raise ValueError(f"invalid fields for transition: {set(fields)}")

        def _do(c):
            row = c.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise RunNotFound(run_id)
            current = Status(row["status"])
            sets = ["status = ?", "updated_at = ?"] + [f"{k} = ?" for k in fields]
            args = [to.value, self.clock()] + list(fields.values())
            placeholders = ",".join("?" for _ in expected)
            cur = c.execute(
                f"UPDATE runs SET {', '.join(sets)} WHERE id = ? AND status IN ({placeholders})",
                args + [run_id] + [e.value for e in expected],
            )
            if cur.rowcount != 1:
                raise InvalidTransition(
                    f"run {run_id} is {current.value}; expected one of "
                    f"{[e.value for e in expected]} to move to {to.value}"
                )
            self._event(c, run_id, current, to, actor, note)

        if conn is not None:
            _do(conn)
        else:
            with self.tx() as c:
                _do(c)

    # ----------------------------------------------------------- approvals
    def add_approval(self, conn, run_id: str, draft_hash: str, reviewer: str,
                     ttl: int, acknowledged: bool) -> str:
        aid = uuid.uuid4().hex
        now = self.clock()
        conn.execute(
            "INSERT INTO approvals (id, run_id, draft_hash, reviewer, acknowledged_issues, "
            "created_at, expires_at) VALUES (?,?,?,?,?,?,?)",
            (aid, run_id, draft_hash, reviewer, int(acknowledged), now, now + ttl),
        )
        return aid

    def approvals_for(self, run_id: str) -> List[Approval]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM approvals WHERE run_id = ? ORDER BY created_at DESC", (run_id,)
            ).fetchall()
        return [
            Approval(
                id=r["id"], run_id=r["run_id"], draft_hash=r["draft_hash"],
                reviewer=r["reviewer"], acknowledged_issues=bool(r["acknowledged_issues"]),
                created_at=r["created_at"], expires_at=r["expires_at"],
                consumed_at=r["consumed_at"], revoked_at=r["revoked_at"],
                revoked_reason=r["revoked_reason"],
            )
            for r in rows
        ]

    def consume_approval(self, conn, approval_id: str) -> None:
        cur = conn.execute(
            "UPDATE approvals SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL "
            "AND revoked_at IS NULL",
            (self.clock(), approval_id),
        )
        if cur.rowcount != 1:
            raise InvalidTransition("approval already consumed or revoked")

    def revoke_approvals(self, conn, run_id: str, reason: str) -> None:
        conn.execute(
            "UPDATE approvals SET revoked_at = ?, revoked_reason = ? "
            "WHERE run_id = ? AND revoked_at IS NULL AND consumed_at IS NULL",
            (self.clock(), reason, run_id),
        )

    # ------------------------------------------------------------ attempts
    def start_attempt(self, conn, run_id: str, draft_hash: str, mode: str, actor: str) -> str:
        aid = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO publication_attempts (id, run_id, draft_hash, mode, actor, started_at) "
            "VALUES (?,?,?,?,?,?)",
            (aid, run_id, draft_hash, mode, actor, self.clock()),
        )
        return aid

    def finish_attempt(self, conn, attempt_id: str, outcome: str,
                       http_status: Optional[int] = None, post_id: str = "",
                       detail: str = "") -> None:
        conn.execute(
            "UPDATE publication_attempts SET finished_at = ?, outcome = ?, http_status = ?, "
            "post_id = ?, detail = ? WHERE id = ?",
            (self.clock(), outcome, http_status, post_id, detail[:500], attempt_id),
        )

    def attempts_for(self, run_id: str) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM publication_attempts WHERE run_id = ? ORDER BY started_at",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def is_content_published(self, h: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id FROM published_content WHERE content_hash = ?", (h,)
            ).fetchone()
        return row["run_id"] if row else None

    def mark_content_published(self, conn, h: str, run_id: str, post_id: str) -> None:
        conn.execute(
            "INSERT INTO published_content (content_hash, run_id, post_id, published_at) "
            "VALUES (?,?,?,?)",
            (h, run_id, post_id, self.clock()),
        )

    # -------------------------------------------------------------- events
    def _event(self, conn, run_id, frm, to, actor, note) -> None:
        conn.execute(
            "INSERT INTO events (run_id, from_status, to_status, actor, note, at) "
            "VALUES (?,?,?,?,?,?)",
            (run_id, frm.value if frm else None, to.value if to else None, actor,
             note[:500], self.clock()),
        )

    def log_event(self, run_id: str, actor: str, note: str) -> None:
        with self.tx() as c:
            self._event(c, run_id, None, None, actor, note)

    def events_for(self, run_id: str) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- topics
    def used_topics(self, limit: int = 20) -> List[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT topic_name FROM topics ORDER BY used_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [r[0] for r in rows]

    def is_topic_used(self, topic: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM topics WHERE lower(topic_name) = lower(?)", (topic,)
            ).fetchone() is not None

    def mark_topic_used(self, topic: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO topics (topic_name, used_at) VALUES (?, ?)",
                (topic, self.clock()),
            )

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _to_run(row) -> Run:
        return Run(
            id=row["id"],
            status=Status(row["status"]),
            topic=row["topic"],
            draft=row["draft"],
            draft_hash=row["draft_hash"],
            sources=[Source.from_dict(d) for d in json.loads(row["sources_json"] or "[]")],
            fact_check=FactCheckReport.from_dict(
                json.loads(row["fact_check_json"]) if row["fact_check_json"] else None
            ),
            feedback=row["feedback"],
            revision_count=row["revision_count"],
            needs_attention=row["needs_attention"],
            reconciliation_required=bool(row["reconciliation_required"]),
            failure_stage=row["failure_stage"],
            failure_reason=row["failure_reason"],
            linkedin_post_id=row["linkedin_post_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
