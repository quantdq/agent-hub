"""SQLite WAL state machine store, transactional derivation, effects ledger, and state exporters."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid
from typing import Any

STATES = (
    "pending",
    "running",
    "awaiting_approval",
    "review",
    "done",
    "failed",
    "dead_letter",
)
MAX_DEPTH = 5


class StoreError(RuntimeError):
    """Base error for state machine violations."""


class StateConflictError(StoreError):
    """Raised when optimistic/conditional state transition fails."""


class IdempotencyConflictError(StoreError):
    """Raised when the same idempotency_key is reused with a different action_hash."""


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_after(seconds: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def action_digest(action: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(action).encode("utf-8")).hexdigest()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','running','awaiting_approval','review','done','failed','dead_letter')),
    owner TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count >= 0),
    attempt_id TEXT UNIQUE,
    lease_until TEXT,
    parent_task_id TEXT,
    depth INTEGER NOT NULL DEFAULT 0 CHECK(depth >= 0),
    asset_rev TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    has_uncertain_effect INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_state_wf ON tasks(state, workflow_id);
CREATE INDEX IF NOT EXISTS idx_tasks_lease ON tasks(state, lease_until);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    reason TEXT NOT NULL,
    action_json TEXT NOT NULL,
    action_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','approved','denied','expired','executed')),
    expires_at TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_approvals_task ON approvals(task_id, status);
CREATE INDEX IF NOT EXISTS idx_approvals_exp ON approvals(status, expires_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    prev_state TEXT NOT NULL DEFAULT '',
    next_state TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    ts TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_task ON audit_logs(task_id, id);

CREATE TABLE IF NOT EXISTS effects (
    idempotency_key TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    action_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','succeeded','failed','uncertain')),
    result_ref TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


class HubStore:
    """Transactional SQLite store for Agent-Hub v2.1 kernel."""

    def __init__(self, db_path: Path):
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
        finally:
            conn.close()

    @contextmanager
    def _immediate_tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _audit(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        actor: str,
        action: str,
        prev_state: str = "",
        next_state: str = "",
        attempt_id: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO audit_logs (task_id, attempt_id, actor, action, prev_state, next_state, detail_json, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                attempt_id or "",
                actor,
                action,
                prev_state,
                next_state,
                canonical_json(detail or {}),
                utc_now(),
            ),
        )

    def create_task(
        self,
        *,
        workflow_id: str,
        payload: dict[str, Any],
        asset_rev: str,
        idempotency_key: str,
        owner: str = "",
        actor: str = "kernel",
        parent_task_id: str | None = None,
        depth: int = 0,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently enqueue a task. Returns (task_row_dict, created_bool)."""
        now = utc_now()
        tid = f"TSK-{uuid.uuid4().hex[:12]}"
        payload_json = canonical_json(payload)
        with self._immediate_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing:
                return dict(existing), False
            conn.execute(
                """
                INSERT INTO tasks (
                    id, workflow_id, state, owner, payload_json, result_json,
                    retry_count, attempt_id, lease_until, parent_task_id, depth,
                    asset_rev, idempotency_key, has_uncertain_effect, last_error,
                    created_at, updated_at
                ) VALUES (?, ?, 'pending', ?, ?, NULL, 0, NULL, NULL, ?, ?, ?, ?, 0, '', ?, ?)
                """,
                (tid, workflow_id, owner, payload_json, parent_task_id, depth, asset_rev, idempotency_key, now, now),
            )
            self._audit(
                conn,
                task_id=tid,
                actor=actor,
                action="task_created",
                prev_state="",
                next_state="pending",
                detail={"workflow_id": workflow_id, "asset_rev": asset_rev, "idempotency_key": idempotency_key},
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            return dict(row), True

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_tasks(self, state: str | None = None, workflow_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            clauses = []
            params: list[Any] = []
            if state:
                clauses.append("state = ?")
                params.append(state)
            if workflow_id:
                clauses.append("workflow_id = ?")
                params.append(workflow_id)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = conn.execute(f"SELECT * FROM tasks {where} ORDER BY created_at ASC, id ASC", params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_audit_logs(self, task_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM audit_logs WHERE task_id = ? ORDER BY id ASC", (task_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM audit_logs ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def claim_task(
        self,
        *,
        task_id: str,
        actor: str,
        concurrency_limit: int,
        lease_sec: int,
    ) -> dict[str, Any] | None:
        """Atomically claim a pending task while enforcing per-workflow concurrency limit."""
        now = utc_now()
        lease_until = utc_after(lease_sec)
        attempt_id = f"ATT-{uuid.uuid4().hex[:16]}"
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row or row["state"] != "pending":
                return None
            wf_id = row["workflow_id"]
            running_cnt = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE workflow_id = ? AND state = 'running'", (wf_id,)
            ).fetchone()[0]
            if running_cnt >= concurrency_limit:
                return None
            cur = conn.execute(
                """
                UPDATE tasks
                SET state = 'running', owner = ?, attempt_id = ?, lease_until = ?, updated_at = ?
                WHERE id = ? AND state = 'pending'
                """,
                (actor, attempt_id, lease_until, now, task_id),
            )
            if cur.rowcount != 1:
                return None
            self._audit(
                conn,
                task_id=task_id,
                attempt_id=attempt_id,
                actor=actor,
                action="task_claimed",
                prev_state="pending",
                next_state="running",
                detail={"lease_until": lease_until},
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(updated)

    def renew_lease(self, *, task_id: str, attempt_id: str, actor: str, lease_sec: int) -> bool:
        now = utc_now()
        new_lease = utc_after(lease_sec)
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET lease_until = ?, updated_at = ?
                WHERE id = ? AND attempt_id = ? AND state = 'running' AND lease_until > ?
                """,
                (new_lease, now, task_id, attempt_id, now),
            )
            if cur.rowcount != 1:
                self._audit(
                    conn,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    actor=actor,
                    action="lease_renew_rejected",
                    detail={"now": now},
                )
                return False
            self._audit(
                conn,
                task_id=task_id,
                attempt_id=attempt_id,
                actor=actor,
                action="lease_renewed",
                prev_state="running",
                next_state="running",
                detail={"lease_until": new_lease},
            )
            return True

    def complete_and_derive(
        self,
        *,
        task_id: str,
        attempt_id: str,
        actor: str,
        result: dict[str, Any],
        next_workflow_id: str,
        next_payload: dict[str, Any] | None = None,
        inject_crash_after_parent_update: bool = False,
    ) -> dict[str, Any]:
        """Atomically persist result, transition parent to done, and derive child task (or dead_letter if depth>5)."""
        now = utc_now()
        result_json = canonical_json(result)
        rejected_reason: str | None = None
        done_res: dict[str, Any] | None = None
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise StateConflictError(f"task not found: {task_id}")
            if row["state"] != "running" or row["attempt_id"] != attempt_id or (row["lease_until"] or "") <= now:
                self._audit(
                    conn,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    actor=actor,
                    action="stale_result_rejected",
                    prev_state=row["state"],
                    next_state=row["state"],
                    detail={"expected_attempt": row["attempt_id"], "lease_until": row["lease_until"]},
                )
                rejected_reason = "stale or expired attempt cannot commit result"
            else:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET state = 'done', result_json = ?, lease_until = NULL, updated_at = ?
                    WHERE id = ? AND attempt_id = ? AND state = 'running' AND lease_until > ?
                    """,
                    (result_json, now, task_id, attempt_id, now),
                )
                if cur.rowcount != 1:
                    raise StateConflictError("concurrent state update detected")

                self._audit(
                    conn,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    actor=actor,
                    action="task_completed",
                    prev_state="running",
                    next_state="done",
                    detail={"next": next_workflow_id},
                )

                if inject_crash_after_parent_update:
                    raise RuntimeError("injected_crash_mid_transaction")

                child_id = None
                if next_workflow_id != "done":
                    child_depth = int(row["depth"]) + 1
                    child_idem = f"derive:{task_id}:{next_workflow_id}"
                    existing_child = conn.execute(
                        "SELECT id FROM tasks WHERE idempotency_key = ?", (child_idem,)
                    ).fetchone()
                    if existing_child:
                        child_id = existing_child["id"]
                    else:
                        child_id = f"TSK-{uuid.uuid4().hex[:12]}"
                        child_state = "dead_letter" if child_depth > MAX_DEPTH else "pending"
                        child_err = f"max_depth_exceeded:{child_depth}>{MAX_DEPTH}" if child_depth > MAX_DEPTH else ""
                        child_payload = canonical_json(next_payload if next_payload is not None else result)
                        conn.execute(
                            """
                            INSERT INTO tasks (
                                id, workflow_id, state, owner, payload_json, result_json,
                                retry_count, attempt_id, lease_until, parent_task_id, depth,
                                asset_rev, idempotency_key, has_uncertain_effect, last_error,
                                created_at, updated_at
                            ) VALUES (?, ?, ?, '', ?, NULL, 0, NULL, NULL, ?, ?, ?, ?, 0, ?, ?, ?)
                            """,
                            (
                                child_id,
                                next_workflow_id,
                                child_state,
                                child_payload,
                                task_id,
                                child_depth,
                                row["asset_rev"],
                                child_idem,
                                child_err,
                                now,
                                now,
                            ),
                        )
                        self._audit(
                            conn,
                            task_id=child_id,
                            actor=actor,
                            action="depth_limit_dead_letter" if child_state == "dead_letter" else "task_derived",
                            prev_state="",
                            next_state=child_state,
                            detail={"parent_task_id": task_id, "depth": child_depth, "asset_rev": row["asset_rev"]},
                        )
                done_res = {"task_id": task_id, "state": "done", "child_task_id": child_id}
        if rejected_reason is not None:
            raise StateConflictError(rejected_reason)
        assert done_res is not None
        return done_res

    def transition_to_review(
        self,
        *,
        task_id: str,
        attempt_id: str,
        actor: str,
        result: dict[str, Any],
        reason: str,
        uncertain_effect: bool = False,
    ) -> None:
        now = utc_now()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET state = 'review', result_json = ?, lease_until = NULL,
                    has_uncertain_effect = CASE WHEN ? THEN 1 ELSE has_uncertain_effect END,
                    last_error = ?, updated_at = ?
                WHERE id = ? AND attempt_id = ? AND state = 'running' AND lease_until > ?
                """,
                (canonical_json(result), 1 if uncertain_effect else 0, reason, now, task_id, attempt_id, now),
            )
            if cur.rowcount != 1:
                raise StateConflictError("cannot transition to review: stale attempt or state")
            self._audit(
                conn,
                task_id=task_id,
                attempt_id=attempt_id,
                actor=actor,
                action="task_to_review",
                prev_state="running",
                next_state="review",
                detail={"reason": reason, "uncertain_effect": uncertain_effect},
            )

    def transition_on_failure(
        self,
        *,
        task_id: str,
        attempt_id: str,
        actor: str,
        error: str,
        max_retries: int,
        safe_to_retry: bool = True,
    ) -> str:
        """Transition running task to pending (retry), dead_letter, or review (if uncertain side-effect)."""
        now = utc_now()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row or row["state"] != "running" or row["attempt_id"] != attempt_id:
                raise StateConflictError("cannot record failure: stale attempt or state")
            if not safe_to_retry or row["has_uncertain_effect"]:
                next_state = "review"
                new_retry = int(row["retry_count"])
            elif int(row["retry_count"]) < max_retries:
                next_state = "pending"
                new_retry = int(row["retry_count"]) + 1
            else:
                next_state = "dead_letter"
                new_retry = int(row["retry_count"])

            cur = conn.execute(
                """
                UPDATE tasks
                SET state = ?, retry_count = ?, lease_until = NULL, last_error = ?, updated_at = ?
                WHERE id = ? AND attempt_id = ? AND state = 'running'
                """,
                (next_state, new_retry, error[:1000], now, task_id, attempt_id),
            )
            if cur.rowcount != 1:
                raise StateConflictError("concurrent update on failure")
            self._audit(
                conn,
                task_id=task_id,
                attempt_id=attempt_id,
                actor=actor,
                action="task_failed_transition",
                prev_state="running",
                next_state=next_state,
                detail={"error": error[:500], "retry_count": new_retry, "safe_to_retry": safe_to_retry},
            )
            return next_state

    def freeze_for_approval(
        self,
        *,
        task_id: str,
        attempt_id: str,
        actor: str,
        reason: str,
        action: dict[str, Any],
        expires_sec: int = 86400,
    ) -> dict[str, Any]:
        now = utc_now()
        exp = utc_after(expires_sec)
        aid = f"APR-{uuid.uuid4().hex[:12]}"
        act_json = canonical_json(action)
        act_hash = action_digest(action)
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET state = 'awaiting_approval', lease_until = NULL, updated_at = ?
                WHERE id = ? AND attempt_id = ? AND state = 'running' AND lease_until > ?
                """,
                (now, task_id, attempt_id, now),
            )
            if cur.rowcount != 1:
                raise StateConflictError("cannot freeze for approval: stale attempt or expired lease")
            conn.execute(
                """
                INSERT INTO approvals (id, task_id, reason, action_json, action_hash, status, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (aid, task_id, reason, act_json, act_hash, exp, now),
            )
            self._audit(
                conn,
                task_id=task_id,
                attempt_id=attempt_id,
                actor=actor,
                action="approval_requested",
                prev_state="running",
                next_state="awaiting_approval",
                detail={"approval_id": aid, "action_hash": act_hash, "expires_at": exp},
            )
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
            return dict(row)

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def decide_approval(
        self,
        *,
        approval_id: str,
        actor: str,
        approve: bool,
        expected_action_hash: str | None = None,
        lease_sec: int = 120,
    ) -> dict[str, Any]:
        """Atomically approve (and claim frozen action as running) or deny an approval."""
        now = utc_now()
        err_to_raise: Exception | None = None
        result_out: dict[str, Any] | None = None
        with self._immediate_tx() as conn:
            apr = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            if not apr:
                raise StateConflictError(f"approval not found: {approval_id}")
            if apr["status"] != "pending":
                raise StateConflictError(f"approval already finalized: {apr['status']}")
            if apr["expires_at"] <= now:
                conn.execute("UPDATE approvals SET status = 'expired' WHERE id = ? AND status = 'pending'", (approval_id,))
                conn.execute(
                    "UPDATE tasks SET state = 'failed', last_error = 'approval_expired', updated_at = ? WHERE id = ? AND state = 'awaiting_approval'",
                    (now, apr["task_id"]),
                )
                self._audit(
                    conn,
                    task_id=apr["task_id"],
                    actor=actor,
                    action="approval_expired_on_decide",
                    prev_state="awaiting_approval",
                    next_state="failed",
                    detail={"approval_id": approval_id},
                )
                err_to_raise = StateConflictError("approval expired")
            elif expected_action_hash and apr["action_hash"] != expected_action_hash:
                self._audit(
                    conn,
                    task_id=apr["task_id"],
                    actor=actor,
                    action="approval_hash_mismatch",
                    prev_state="awaiting_approval",
                    next_state="awaiting_approval",
                    detail={"approval_id": approval_id, "expected": expected_action_hash, "actual": apr["action_hash"]},
                )
                err_to_raise = StateConflictError("approval action_hash mismatch (tampered action)")
            elif action_digest(json.loads(apr["action_json"])) != apr["action_hash"]:
                err_to_raise = StateConflictError("stored action_json integrity check failed")
            elif approve:
                attempt_id = f"ATT-{uuid.uuid4().hex[:16]}"
                lease_until = utc_after(lease_sec)
                c1 = conn.execute(
                    "UPDATE approvals SET status = 'approved', decided_by = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
                    (actor, now, approval_id),
                )
                c2 = conn.execute(
                    """
                    UPDATE tasks
                    SET state = 'running', owner = ?, attempt_id = ?, lease_until = ?, updated_at = ?
                    WHERE id = ? AND state = 'awaiting_approval'
                    """,
                    (actor, attempt_id, lease_until, now, apr["task_id"]),
                )
                if c1.rowcount != 1 or c2.rowcount != 1:
                    raise StateConflictError("concurrent approval claim detected")
                self._audit(
                    conn,
                    task_id=apr["task_id"],
                    attempt_id=attempt_id,
                    actor=actor,
                    action="approval_approved",
                    prev_state="awaiting_approval",
                    next_state="running",
                    detail={"approval_id": approval_id, "action_hash": apr["action_hash"]},
                )
                result_out = {
                    "approval_id": approval_id,
                    "task_id": apr["task_id"],
                    "status": "approved",
                    "attempt_id": attempt_id,
                    "action": json.loads(apr["action_json"]),
                    "action_hash": apr["action_hash"],
                }
            else:
                conn.execute(
                    "UPDATE approvals SET status = 'denied', decided_by = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
                    (actor, now, approval_id),
                )
                conn.execute(
                    "UPDATE tasks SET state = 'failed', last_error = 'approval_denied', updated_at = ? WHERE id = ? AND state = 'awaiting_approval'",
                    (now, apr["task_id"]),
                )
                self._audit(
                    conn,
                    task_id=apr["task_id"],
                    actor=actor,
                    action="approval_denied",
                    prev_state="awaiting_approval",
                    next_state="failed",
                    detail={"approval_id": approval_id},
                )
                result_out = {"approval_id": approval_id, "task_id": apr["task_id"], "status": "denied"}

        if err_to_raise is not None:
            raise err_to_raise
        assert result_out is not None
        return result_out

    def mark_approval_executed(self, approval_id: str) -> None:
        with self._immediate_tx() as conn:
            conn.execute("UPDATE approvals SET status = 'executed' WHERE id = ? AND status = 'approved'", (approval_id,))

    def resolve_review(
        self,
        *,
        task_id: str,
        actor: str,
        decision: str,  # "done" | "pending" | "failed"
        note: str = "",
        confirmed_no_side_effect: bool = False,
        next_workflow_id: str = "done",
        next_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if decision not in ("done", "pending", "failed"):
            raise ValueError(f"invalid review decision: {decision}")
        now = utc_now()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row or row["state"] != "review":
                raise StateConflictError(f"task {task_id} is not in review state")
            if decision == "pending" and row["has_uncertain_effect"] and not confirmed_no_side_effect:
                raise StateConflictError("cannot retry task with uncertain external effect without explicit confirmation")

            cur = conn.execute(
                """
                UPDATE tasks
                SET state = ?, has_uncertain_effect = CASE WHEN ? THEN 0 ELSE has_uncertain_effect END,
                    last_error = CASE WHEN ? != '' THEN ? ELSE last_error END, updated_at = ?
                WHERE id = ? AND state = 'review'
                """,
                (decision, 1 if confirmed_no_side_effect else 0, note, note, now, task_id),
            )
            if cur.rowcount != 1:
                raise StateConflictError("concurrent review resolution")
            self._audit(
                conn,
                task_id=task_id,
                actor=actor,
                action=f"review_{decision}",
                prev_state="review",
                next_state=decision,
                detail={"note": note, "confirmed_no_side_effect": confirmed_no_side_effect, "next": next_workflow_id},
            )
            child_id = None
            if decision == "done" and next_workflow_id != "done":
                child_depth = int(row["depth"]) + 1
                child_idem = f"derive:{task_id}:{next_workflow_id}"
                existing = conn.execute("SELECT id FROM tasks WHERE idempotency_key = ?", (child_idem,)).fetchone()
                if existing:
                    child_id = existing["id"]
                else:
                    child_id = f"TSK-{uuid.uuid4().hex[:12]}"
                    child_state = "dead_letter" if child_depth > MAX_DEPTH else "pending"
                    child_payload = canonical_json(
                        next_payload if next_payload is not None else json.loads(row["result_json"] or "{}")
                    )
                    conn.execute(
                        """
                        INSERT INTO tasks (
                            id, workflow_id, state, owner, payload_json, result_json,
                            retry_count, attempt_id, lease_until, parent_task_id, depth,
                            asset_rev, idempotency_key, has_uncertain_effect, last_error,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, '', ?, NULL, 0, NULL, NULL, ?, ?, ?, ?, 0, ?, ?, ?)
                        """,
                        (
                            child_id,
                            next_workflow_id,
                            child_state,
                            child_payload,
                            task_id,
                            child_depth,
                            row["asset_rev"],
                            child_idem,
                            f"max_depth_exceeded:{child_depth}>{MAX_DEPTH}" if child_state == "dead_letter" else "",
                            now,
                            now,
                        ),
                    )
            return {"task_id": task_id, "state": decision, "child_task_id": child_id}

    def begin_effect(self, *, idempotency_key: str, task_id: str, action: dict[str, Any]) -> dict[str, Any]:
        """Register an external side-effect before execution. Rejects mismatched action_hash for same key."""
        now = utc_now()
        act_hash = action_digest(action)
        conflict_err: IdempotencyConflictError | None = None
        out_row: dict[str, Any] | None = None
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM effects WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if row:
                if row["action_hash"] != act_hash:
                    self._audit(
                        conn,
                        task_id=task_id,
                        actor="kernel",
                        action="idempotency_conflict",
                        detail={"idempotency_key": idempotency_key, "existing_hash": row["action_hash"], "new_hash": act_hash},
                    )
                    conflict_err = IdempotencyConflictError(
                        f"idempotency_key {idempotency_key!r} already bound to different action_hash"
                    )
                else:
                    out_row = dict(row)
            else:
                conn.execute(
                    """
                    INSERT INTO effects (idempotency_key, task_id, action_hash, status, result_ref, updated_at)
                    VALUES (?, ?, ?, 'pending', '', ?)
                    """,
                    (idempotency_key, task_id, act_hash, now),
                )
                conn.execute("UPDATE tasks SET has_uncertain_effect = 1, updated_at = ? WHERE id = ?", (now, task_id))
                out_row = {
                    "idempotency_key": idempotency_key,
                    "task_id": task_id,
                    "action_hash": act_hash,
                    "status": "pending",
                    "result_ref": "",
                    "updated_at": now,
                }
        if conflict_err is not None:
            raise conflict_err
        assert out_row is not None
        return out_row

    def finish_effect(self, *, idempotency_key: str, status: str, result_ref: str = "") -> None:
        if status not in ("succeeded", "failed", "uncertain"):
            raise ValueError(f"invalid effect status: {status}")
        now = utc_now()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT task_id FROM effects WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            conn.execute(
                "UPDATE effects SET status = ?, result_ref = ?, updated_at = ? WHERE idempotency_key = ?",
                (status, result_ref, now, idempotency_key),
            )
            if row and status in ("succeeded", "failed"):
                # Clear uncertain flag only if no other pending/uncertain effects remain for this task
                rem = conn.execute(
                    "SELECT COUNT(*) FROM effects WHERE task_id = ? AND status IN ('pending','uncertain')",
                    (row["task_id"],),
                ).fetchone()[0]
                if rem == 0:
                    conn.execute("UPDATE tasks SET has_uncertain_effect = 0, updated_at = ? WHERE id = ?", (now, row["task_id"]))

    def reap_expired(self, *, default_max_retries: int = 2) -> dict[str, list[str]]:
        """Reclaim expired running leases and expired approvals using conditional updates."""
        now = utc_now()
        reaped_tasks: list[str] = []
        review_tasks: list[str] = []
        expired_approvals: list[str] = []

        with self._immediate_tx() as conn:
            expired_rows = conn.execute(
                "SELECT * FROM tasks WHERE state = 'running' AND lease_until IS NOT NULL AND lease_until <= ?",
                (now,),
            ).fetchall()
            for r in expired_rows:
                tid = r["id"]
                att = r["attempt_id"]
                if r["has_uncertain_effect"]:
                    next_state = "review"
                    new_retry = int(r["retry_count"])
                    review_tasks.append(tid)
                elif int(r["retry_count"]) < default_max_retries:
                    next_state = "pending"
                    new_retry = int(r["retry_count"]) + 1
                    reaped_tasks.append(tid)
                else:
                    next_state = "dead_letter"
                    new_retry = int(r["retry_count"])
                    reaped_tasks.append(tid)
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET state = ?, retry_count = ?, lease_until = NULL, last_error = 'lease_expired', updated_at = ?
                    WHERE id = ? AND attempt_id = ? AND state = 'running' AND lease_until <= ?
                    """,
                    (next_state, new_retry, now, tid, att, now),
                )
                if cur.rowcount == 1:
                    self._audit(
                        conn,
                        task_id=tid,
                        attempt_id=att or "",
                        actor="reaper",
                        action="lease_reaped",
                        prev_state="running",
                        next_state=next_state,
                        detail={"has_uncertain_effect": bool(r["has_uncertain_effect"])},
                    )

            exp_aprs = conn.execute(
                "SELECT * FROM approvals WHERE status = 'pending' AND expires_at <= ?", (now,)
            ).fetchall()
            for a in exp_aprs:
                c = conn.execute(
                    "UPDATE approvals SET status = 'expired' WHERE id = ? AND status = 'pending' AND expires_at <= ?",
                    (a["id"], now),
                )
                if c.rowcount == 1:
                    expired_approvals.append(a["id"])
                    conn.execute(
                        "UPDATE tasks SET state = 'failed', last_error = 'approval_expired', updated_at = ? WHERE id = ? AND state = 'awaiting_approval'",
                        (now, a["task_id"]),
                    )
                    self._audit(
                        conn,
                        task_id=a["task_id"],
                        actor="reaper",
                        action="approval_expired",
                        prev_state="awaiting_approval",
                        next_state="failed",
                        detail={"approval_id": a["id"]},
                    )

        return {
            "reaped_tasks": reaped_tasks,
            "review_tasks": review_tasks,
            "expired_approvals": expired_approvals,
        }

    def export_handoff_md(self, handoff_path: Path) -> None:
        """Atomically replace STATE/handoff.md with current in-flight summary."""
        conn = self._connect()
        try:
            inflight = conn.execute(
                "SELECT id, workflow_id, state, owner, asset_rev, updated_at FROM tasks WHERE state IN ('pending','running','awaiting_approval','review') ORDER BY updated_at DESC LIMIT 50"
            ).fetchall()
            pending_aprs = conn.execute(
                "SELECT id, task_id, reason, expires_at FROM approvals WHERE status = 'pending' ORDER BY expires_at ASC LIMIT 20"
            ).fetchall()
        finally:
            conn.close()

        lines = [
            "# 组织在途事项与交接摘要（STATE/handoff.md）",
            "",
            "> 本文件由内核原子替换维护。仅迁移 `org-pack/` 时，本摘要用于人工理解在途上下文，**不得自动重放为可执行任务**。",
            "",
            f"- 最后更新：{utc_now()}",
            f"- 在途任务数：{len(inflight)}",
            f"- 待审批动作数：{len(pending_aprs)}",
            "",
            "## 在途任务",
        ]
        if not inflight:
            lines.append("- 无")
        else:
            for r in inflight:
                lines.append(
                    f"- `{r['id']}` | `{r['workflow_id']}` | 状态 `{r['state']}` | 负责人 `{r['owner'] or '-'}` | 版本 `{r['asset_rev'][:10]}` | 更新 `{r['updated_at']}`"
                )
        lines.extend(["", "## 待审批红线动作"])
        if not pending_aprs:
            lines.append("- 无")
        else:
            for a in pending_aprs:
                lines.append(f"- `{a['id']}` (任务 `{a['task_id']}`)：{a['reason']}（截止 `{a['expires_at']}`）")

        handoff_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".handoff-", dir=str(handoff_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, handoff_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def sync_decisions_jsonl(self, decisions_path: Path) -> int:
        """Idempotently append new persisted decision/approval facts as a SHA256 hash chain."""
        decisions_path.parent.mkdir(parents=True, exist_ok=True)
        existing_ids: set[int] = set()
        prev_hash = "0" * 64
        if decisions_path.is_file():
            for line in decisions_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                existing_ids.add(int(rec["audit_id"]))
                prev_hash = str(rec["entry_hash"])

        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM audit_logs
                WHERE action IN ('approval_approved','approval_denied','approval_expired','review_done','review_pending','review_failed')
                ORDER BY id ASC
                """
            ).fetchall()
        finally:
            conn.close()

        appended = 0
        with decisions_path.open("a", encoding="utf-8") as f:
            for r in rows:
                aid = int(r["id"])
                if aid in existing_ids:
                    continue
                body = {
                    "audit_id": aid,
                    "task_id": r["task_id"],
                    "actor": r["actor"],
                    "action": r["action"],
                    "prev_state": r["prev_state"],
                    "next_state": r["next_state"],
                    "detail": json.loads(r["detail_json"] or "{}"),
                    "ts": r["ts"],
                    "prev_hash": prev_hash,
                }
                entry_hash = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
                body["entry_hash"] = entry_hash
                f.write(canonical_json(body) + "\n")
                prev_hash = entry_hash
                appended += 1
        return appended

    @staticmethod
    def verify_decisions_chain(decisions_path: Path) -> tuple[bool, int]:
        if not decisions_path.is_file():
            return True, 0
        prev_hash = "0" * 64
        count = 0
        for line in decisions_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            claimed_hash = rec.pop("entry_hash", "")
            if rec.get("prev_hash") != prev_hash:
                return False, count
            expected = hashlib.sha256(canonical_json(rec).encode("utf-8")).hexdigest()
            if claimed_hash != expected:
                return False, count
            prev_hash = claimed_hash
            count += 1
        return True, count

    @staticmethod
    def append_lesson_inbox(inbox_path: Path, *, task_id: str, asset_rev: str, source: str, lesson: str) -> bool:
        """Append lesson to KNOWLEDGE/_inbox.md deduplicated by task_id."""
        clean = " ".join(lesson.strip().splitlines())[:400]
        if not clean:
            return False
        marker = f"[task:{task_id}]"
        inbox_path.parent.mkdir(parents=True, exist_ok=True)
        existing = inbox_path.read_text(encoding="utf-8") if inbox_path.is_file() else ""
        if marker in existing:
            return False
        line = f"- {utc_now()} {marker} [rev:{asset_rev[:10]}] ({source}) {clean}\n"
        with inbox_path.open("a", encoding="utf-8") as f:
            f.write(line)
        return True

    def backup_to(self, dest_path: Path) -> None:
        """Create a consistent SQLite backup using the official backup API (safe with WAL)."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        src = self._connect()
        dst = sqlite3.connect(str(dest_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
