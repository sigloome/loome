"""Local SQLite run store for channel-driven workflows (standard library only)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 3

# v2 (autopilot design, section 5): chat columns nullable for scheduled runs; kind, work item
# link, worktree, process identity, wait and resume fields, plus host, pool and task type.
RUNS_COLUMNS = """
    run_id TEXT PRIMARY KEY,
    channel TEXT,
    conversation_id TEXT,
    actor_id TEXT,
    mode TEXT,
    projects_json TEXT NOT NULL DEFAULT '[]',
    model TEXT,
    status TEXT NOT NULL,
    current_step TEXT,
    session_id TEXT,
    transcript_path TEXT,
    cost_usd REAL,
    retryable INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_detail TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'chat',
    work_item_ref TEXT,
    worktree TEXT,
    branch TEXT,
    pid INTEGER,
    pid_started_at TEXT,
    boot_time TEXT,
    wait_reason TEXT,
    resume_after TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    start_args TEXT,
    host TEXT,
    pool TEXT,
    task_type TEXT
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS runs ({RUNS_COLUMNS});

CREATE TABLE IF NOT EXISTS run_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    step TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_run_steps_run_id ON run_steps(run_id);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, updated_at);

CREATE TABLE IF NOT EXISTS mutation_requests (
    request_id TEXT PRIMARY KEY,
    op TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS external_waits (
    wait_id TEXT PRIMARY KEY,
    owner_kind TEXT NOT NULL CHECK(owner_kind IN ('run', 'work_item', 'session')),
    owner_id TEXT NOT NULL,
    run_id TEXT,
    work_item_ref TEXT,
    group_id TEXT,
    fan_in_mode TEXT NOT NULL DEFAULT 'all' CHECK(fan_in_mode IN ('any', 'all')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'resolved', 'expired', 'cancelled', 'escalated')),
    channel TEXT NOT NULL,
    target_ref TEXT NOT NULL DEFAULT '',
    correlation_token TEXT,
    match_spec_json TEXT NOT NULL DEFAULT '{{}}',
    trust_zone TEXT NOT NULL DEFAULT 'internal',
    cursor TEXT,
    nudge_at TEXT,
    nudge_sent_at TEXT,
    deadline_at TEXT,
    deadline_action TEXT NOT NULL DEFAULT 'hitl' CHECK(deadline_action IN ('hitl', 'cancel', 'expire')),
    escalated_hitl_id TEXT,
    resolved_event_id TEXT,
    resolved_summary TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT NOT NULL DEFAULT '{{}}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS external_events (
    event_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    channel TEXT NOT NULL,
    source_ref TEXT NOT NULL DEFAULT '',
    actor TEXT,
    trust TEXT NOT NULL DEFAULT 'external',
    event_type TEXT NOT NULL DEFAULT 'message',
    correlation_token TEXT,
    payload_sanitized TEXT NOT NULL DEFAULT '',
    payload_sha256 TEXT NOT NULL DEFAULT '',
    match_stage TEXT,
    match_verdict TEXT,
    match_reason TEXT,
    matched_wait_id TEXT,
    received_at TEXT NOT NULL,
    processed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_external_waits_status_channel ON external_waits(status, channel);
CREATE INDEX IF NOT EXISTS idx_external_waits_owner ON external_waits(owner_kind, owner_id, status);
CREATE INDEX IF NOT EXISTS idx_external_waits_group ON external_waits(group_id, status);
CREATE INDEX IF NOT EXISTS idx_external_waits_token ON external_waits(correlation_token);
CREATE INDEX IF NOT EXISTS idx_external_events_matched_wait ON external_events(matched_wait_id);
CREATE INDEX IF NOT EXISTS idx_external_events_channel_received ON external_events(channel, received_at);
"""

# Waits that end by the clock: only `claim_resume` takes them (a person's answer ends the other kind).
TIMED_WAITS = ("quota", "environment")
EXTERNAL_WAIT_REASON = "external"
EXTERNAL_WAIT_STATUSES = ("pending", "resolved", "expired", "cancelled", "escalated")
EXTERNAL_WAIT_OWNER_KINDS = ("run", "work_item", "session")
EXTERNAL_WAIT_FAN_IN_MODES = ("any", "all")
EXTERNAL_WAIT_DEADLINE_ACTIONS = ("hitl", "cancel", "expire")
_EXTERNAL_WAIT_MUTABLE = frozenset({
    "cursor", "nudge_at", "nudge_sent_at", "deadline_at", "deadline_action",
    "escalated_hitl_id", "resolved_event_id", "resolved_summary", "metadata_json", "resolved_at",
})
_TIMED_SQL = "(" + ", ".join(f"'{w}'" for w in TIMED_WAITS) + ")"
SETTLED_CLEAN_STATUSES = frozenset({"ready", "done"})
BLOCKED_DEP_STATUSES = frozenset({"failed", "manual"})

# Columns a scheduler may change through `set_fields`.
MUTABLE_FIELDS = frozenset({
    "status", "wait_reason", "resume_after", "attempts", "start_args", "worktree", "branch", "pid",
    "pid_started_at", "boot_time", "host", "pool", "task_type", "model", "session_id",
    "error_code", "error_detail", "retryable", "cost_usd", "current_step",
})


_NONCE_SQL = "json_extract(start_args, '$.autopilot.nonce')"


def migrate(conn: sqlite3.Connection) -> None:
    """Bring the database to SCHEMA_VERSION (v1 -> v2 rebuilds `runs`, v2 -> v3 adds external wait tables).

    Runs in one immediate transaction, so concurrent openers serialize and the second one
    finds the version already current (idempotent). Foreign keys stay off during the rebuild.
    """
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            old = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
            if old:
                conn.execute(f"CREATE TABLE runs_v2 ({RUNS_COLUMNS})")
                # Existing v2 DBs using `intake_ref` are migrated in Track 5 (`migrate_work_items.py`).
                keep = ", ".join(c for c in old if c not in ("kind", "intake_ref"))
                conn.execute(f"INSERT INTO runs_v2 ({keep}) SELECT {keep} FROM runs")
                conn.execute("DROP TABLE runs")
                conn.execute("ALTER TABLE runs_v2 RENAME TO runs")
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        if version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def default_db_path(state_root: Path | str) -> Path:
    """Shared run database: <state-root>/workflow/runs.db."""
    return Path(state_root) / "workflow" / "runs.db"


# Columns create_run may set at insert time (status and kind are explicit arguments).
CREATE_FIELDS = (MUTABLE_FIELDS - {"status"}) | {
    "channel", "conversation_id", "actor_id", "mode", "work_item_ref",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


MAX_REQUEST_ID_LEN = 200


def validate_request_id(request_id: str) -> str:
    """Validate an explicit idempotency key (`--retry-request <id>`)."""
    if not isinstance(request_id, str):
        raise ValueError("request_id must be a string")
    req = request_id.strip()
    if not req:
        raise ValueError("request_id must be non-empty")
    if len(req) > MAX_REQUEST_ID_LEN:
        raise ValueError(f"request_id must be at most {MAX_REQUEST_ID_LEN} characters")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in req):
        raise ValueError("request_id must not contain whitespace or control characters")
    return req


def request_digest(op: str, payload: Any) -> str:
    """Compute a stable SHA-256 hex digest for an idempotent mutation operation and payload."""
    canonical = json.dumps(
        {"op": op, "payload": payload},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _decode_request(row: sqlite3.Row) -> dict[str, Any]:
    raw_res = row["result_json"]
    result = None
    if isinstance(raw_res, str) and raw_res:
        try:
            result = json.loads(raw_res)
        except ValueError:
            result = None
    error = None
    if row["error_code"] or row["error_message"]:
        error = {
            "code": row["error_code"] or "request_failed",
            "message": row["error_message"] or "",
        }
    return {
        "request_id": row["request_id"],
        "op": row["op"],
        "digest": row["digest"],
        "state": row["state"],
        "result": result,
        "error": error,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["projects"] = json.loads(data.pop("projects_json") or "[]")
    data["retryable"] = bool(data["retryable"])
    raw = data.get("start_args")
    if isinstance(raw, str):
        try:
            data["start_args"] = json.loads(raw)
        except ValueError:
            data["start_args"] = None
    return data


class RunStore:
    """SQLite store for workflow run state and local session records.

    Lives in the active install's state root (machine-local, 0600).
    """

    def __init__(self, db_path: Path | str, read_only: bool = False) -> None:
        """`read_only` opens an existing database without creating, migrating or chmod-ing it
        (and without creating WAL side files), for report commands that must write nothing."""
        self.db_path = Path(db_path)
        self.read_only = read_only
        if self.db_path.is_symlink():
            raise ValueError(f"run store path must not be a symlink: {self.db_path}")
        if read_only:
            if not self.db_path.is_file():
                raise FileNotFoundError(str(self.db_path))
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            migrate(conn)
        finally:
            conn.close()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @contextmanager
    def _connect(self):
        if self.read_only:
            # With no WAL file there is no writer to miss; `immutable` then creates nothing.
            wal = self.db_path.with_name(self.db_path.name + "-wal")
            mode = "mode=ro" if wal.exists() else "immutable=1"
            conn = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?{mode}", uri=True, timeout=15)
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=15)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def open_run(
        self,
        run_id: str,
        channel: str,
        conversation_id: str,
        actor_id: str,
        mode: str | None = None,
        projects: list[str] | tuple[str, ...] = (),
        model: str | None = None,
    ) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, channel, conversation_id, actor_id, mode, projects_json,
                    model, status, current_step, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', 'receive', ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    mode = COALESCE(excluded.mode, runs.mode),
                    projects_json = CASE WHEN excluded.projects_json != '[]'
                                         THEN excluded.projects_json ELSE runs.projects_json END,
                    model = COALESCE(excluded.model, runs.model),
                    status = 'running',
                    retryable = 0,
                    error_code = NULL,
                    error_detail = NULL,
                    updated_at = excluded.updated_at
                """,
                (run_id, channel, conversation_id, actor_id, mode,
                 json.dumps(list(projects)), model, now, now),
            )

    def start_step(self, run_id: str, step: str, detail: str = "") -> int:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET current_step = ?, updated_at = ? WHERE run_id = ?",
                (step, now, run_id),
            )
            cur = conn.execute(
                "INSERT INTO run_steps (run_id, step, status, detail, started_at) VALUES (?, ?, 'running', ?, ?)",
                (run_id, step, detail or None, now),
            )
            return int(cur.lastrowid)

    def finish_step(self, step_row_id: int, detail: str = "") -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE run_steps SET status = 'done', detail = COALESCE(?, detail), finished_at = ? WHERE id = ?",
                (detail or None, now, step_row_id),
            )

    def fail_step(
        self,
        run_id: str,
        step_row_id: int,
        error_code: str,
        detail: str = "",
        retryable: bool = False,
        *, fail_run: bool = True,
    ) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE run_steps SET status = 'failed', detail = ?, finished_at = ? WHERE id = ?",
                (detail or error_code, now, step_row_id),
            )
            if not fail_run:
                return
            conn.execute(
                """
                UPDATE runs
                   SET status = 'failed', retryable = ?, error_code = ?,
                       error_detail = ?, updated_at = ?
                 WHERE run_id = ?
                """,
                (1 if retryable else 0, error_code, detail or None, now, run_id),
            )

    def record_session(
        self,
        run_id: str,
        session_id: str | None = None,
        transcript_path: str | Path | None = None,
        cost_usd: float | None = None,
        nonce: str | None = None,
    ) -> None:
        """`nonce` limits the write to a `running` row (or an externally-waiting row suspended while
        the same launch was exiting) still carrying that launch nonce."""
        now = _now()
        tpath = str(transcript_path) if transcript_path is not None else None
        guard = (
            f" AND (status = 'running' OR (status = 'waiting' AND wait_reason = '{EXTERNAL_WAIT_REASON}'))"
            f" AND {_NONCE_SQL} = ?"
            if nonce is not None
            else ""
        )
        with self._connect() as conn:
            conn.execute(
                f"""
                UPDATE runs
                   SET session_id = COALESCE(?, session_id),
                       transcript_path = COALESCE(?, transcript_path),
                       cost_usd = COALESCE(?, cost_usd),
                       updated_at = ?
                 WHERE run_id = ?{guard}
                """,
                (session_id, tpath, cost_usd, now, run_id, *([nonce] if nonce is not None else [])),
            )

    def update_metadata(
        self,
        run_id: str,
        mode: str | None = None,
        projects: list[str] | tuple[str, ...] | None = None,
        model: str | None = None,
    ) -> None:
        now = _now()
        pjson = json.dumps(list(projects)) if projects else None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                   SET mode = COALESCE(?, mode),
                       projects_json = COALESCE(?, projects_json),
                       model = COALESCE(?, model),
                       updated_at = ?
                 WHERE run_id = ?
                """,
                (mode, pjson, model, now, run_id),
            )

    def finish_run(self, run_id: str, status: str = "done") -> None:
        now = _now()
        with self._connect() as conn:
            if status == "done":
                conn.execute(
                    "UPDATE runs SET status = ?, retryable = 0, error_code = NULL, error_detail = NULL, "
                    "updated_at = ? WHERE run_id = ?",
                    (status, now, run_id),
                )
            else:
                conn.execute(
                    "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (status, now, run_id),
                )

    def session_run(self, session_id: str) -> dict[str, Any] | None:
        """Look up scheduler ownership, including runs without a work item. Hooks must not wait on writers."""
        with self._connect() as conn:
            conn.execute("PRAGMA busy_timeout=200")
            row = conn.execute(
                "SELECT work_item_ref FROM runs WHERE session_id = ? "
                "ORDER BY work_item_ref IS NULL, created_at DESC LIMIT 1", (session_id,)).fetchone()
            return dict(row) if row else None

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            steps = conn.execute(
                "SELECT step, status, detail, started_at, finished_at FROM run_steps WHERE run_id = ? ORDER BY id",
                (run_id,),
            ).fetchall()
            data = _decode(row)
            data["steps"] = [dict(s) for s in steps]
            return data

    def list_runs(
        self, status: str | None = None, limit: int = 50, *, kind: str | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM runs"
        params: list[Any] = []
        where: list[str] = []
        if status is not None:
            where.append("status = ?")
            params.append(status)
        if kind is not None:
            where.append("kind = ?")
            params.append(kind)
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_decode(row) for row in rows]

    def retryable_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE status = 'failed' AND retryable = 1 ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_decode(row) for row in rows]

    # -- scheduled (background) runs: quota waits and auto-continue ---------------------

    def open_background(
        self,
        run_id: str,
        task_type: str,
        status: str = "running",
        host: str | None = None,
        pool: str | None = None,
        model: str | None = None,
        work_item_ref: str | None = None,
        worktree: str | None = None,
        start_args: dict[str, Any] | None = None,
        wait_reason: str | None = None,
        resume_after: str | None = None,
        *, scheduled: bool = False, branch: str | None = None,
        error_code: str | None = None, error_detail: str | None = None,
    ) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, channel, mode, model, status, current_step, created_at,
                                  updated_at, kind, work_item_ref, worktree, wait_reason, resume_after,
                                  start_args, host, pool, task_type, branch, error_code, error_detail)
                VALUES (?, 'scheduler', 'background', ?, ?, 'start', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, model, status, now, now, "scheduled" if scheduled else "background",
                 work_item_ref, worktree, wait_reason, resume_after,
                 json.dumps(start_args) if start_args is not None else None, host, pool, task_type, branch,
                 error_code, error_detail),
            )

    def set_fields(self, run_id: str, **fields: Any) -> None:
        unknown = set(fields) - MUTABLE_FIELDS
        if unknown:
            raise ValueError(f"cannot set run fields: {sorted(unknown)}")
        if isinstance(fields.get("start_args"), dict):
            fields["start_args"] = json.dumps(fields["start_args"])
        if not fields:
            return
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE runs SET {assignments}, updated_at = ? WHERE run_id = ?",
                (*fields.values(), _now(), run_id),
            )

    def waiting_quota_runs(self) -> list[dict[str, Any]]:
        """Background runs waiting for a quota reset, earliest `resume_after` first."""
        with self._connect() as conn:
            try:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE kind IN ('background', 'scheduled') AND status = 'waiting' "
                    f"AND wait_reason IN {_TIMED_SQL} ORDER BY resume_after, created_at"
                ).fetchall()
            except sqlite3.OperationalError:
                if self.read_only:  # an unmigrated v1 database has no background runs
                    return []
                raise
        return [_decode(row) for row in rows]

    def claim_resume(self, run_id: str) -> bool:
        """Take a quota wait. A run still waiting for its first host has no attempt to charge."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE runs SET status = 'running', wait_reason = NULL, resume_after = NULL, "
                "attempts = attempts + CASE WHEN host IS NULL THEN 0 ELSE 1 END, updated_at = ? "
                f"WHERE run_id = ? AND status = 'waiting' AND wait_reason IN {_TIMED_SQL}",
                (_now(), run_id),
            )
            return cur.rowcount == 1

    # -- thin helpers for the autopilot tick and slots ----------------------------------

    @staticmethod
    def _plain(fields: dict[str, Any], allowed: Any) -> tuple[list[str], list[Any]]:
        unknown = set(fields) - set(allowed)
        if unknown:
            raise ValueError(f"cannot set run fields: {sorted(unknown)}")
        values = [json.dumps(v) if k == "start_args" and v is not None and not isinstance(v, str) else v
                  for k, v in fields.items()]
        return list(fields), values

    def create_run(self, run_id: str, *, kind: str, status: str = "queued", **fields: Any) -> None:
        """Insert a run row (default status `queued`); raises if run_id exists."""
        if kind not in ("chat", "background", "scheduled"):
            raise ValueError(f"run kind must be 'chat', 'background' or 'scheduled', got {kind!r}")
        cols, vals = self._plain(fields, CREATE_FIELDS)
        now = _now()
        names = ["run_id", "kind", "status", "created_at", "updated_at", *cols]
        marks = ", ".join("?" for _ in names)
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO runs ({', '.join(names)}) VALUES ({marks})",
                [run_id, kind, status, now, now, *vals],
            )

    def transition(
        self,
        run_id: str,
        from_statuses: list[str] | tuple[str, ...] | str,
        to_status: str,
        *,
        kind: str | None = None,
        nonce: str | None = None,
        exclude_custody: tuple[str, ...] | list[str] = (),
        **fields: Any,
    ) -> bool:
        """Move a run to `to_status` if its status is in `from_statuses` (and its kind is `kind`).

        `nonce` also requires the launch nonce in `start_args.autopilot.nonce` to match, so a
        process that was superseded by a newer launch cannot write the row any more.
        `exclude_custody` guards against racing with custody transitions such as `'releasing'`.

        One conditional UPDATE, so of several concurrent claimers exactly one gets True.
        Also bumps updated_at. When `waiting` is a source status, quota-waiting rows
        (`TIMED_WAITS`) are excluded: only `claim_resume` takes those.
        """
        if isinstance(from_statuses, str):
            from_statuses = [from_statuses]
        if not from_statuses:
            return False
        cols, vals = self._plain(fields, MUTABLE_FIELDS - {"status"})
        sets = ["status = ?", "updated_at = ?", *(f"{c} = ?" for c in cols)]
        marks = ", ".join("?" for _ in from_statuses)
        where = f"run_id = ? AND status IN ({marks})"
        params: list[Any] = [to_status, _now(), *vals, run_id, *from_statuses]
        if kind is not None:
            where += " AND kind = ?"
            params.append(kind)
        if nonce is not None:
            where += f" AND {_NONCE_SQL} = ?"
            params.append(nonce)
        if exclude_custody:
            cmarks = ", ".join("?" for _ in exclude_custody)
            where += f" AND COALESCE(json_extract(start_args, '$.autopilot.custody'), '') NOT IN ({cmarks})"
            params.extend(exclude_custody)
        if "waiting" in from_statuses:
            where += f" AND (wait_reason IS NULL OR wait_reason NOT IN {_TIMED_SQL})"
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE {where}", params)
            return cur.rowcount > 0

    def set_guarded(self, run_id: str, nonce: str | None, **fields: Any) -> bool:
        """Write fields only while the row is `running` and still carries the launch `nonce`
        (None: only while `running`), so a superseded process cannot touch a newer launch."""
        cols, vals = self._plain(fields, MUTABLE_FIELDS - {"status"})
        sets = ", ".join(["updated_at = ?", *(f"{c} = ?" for c in cols)])
        where, params = "run_id = ? AND status = 'running'", [run_id]
        if nonce is not None:
            where += f" AND {_NONCE_SQL} = ?"
            params.append(nonce)
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE runs SET {sets} WHERE {where}", [_now(), *vals, *params])
            return cur.rowcount > 0

    def merge_autopilot(self, run_id: str, nonce: str | None, **kv: Any) -> bool:
        """Set keys under `start_args.autopilot` without rewriting the rest of `start_args`, only
        while the row is `running` (and carrying `nonce` when provided)."""
        if not kv:
            return False
        expr = "COALESCE(start_args, '{}')"
        params: list[Any] = []
        for key, value in kv.items():
            expr = f"json_set({expr}, '$.autopilot.{key}', json(?))"
            params.append(json.dumps(value))
        where = "run_id = ? AND status = 'running'"
        where_params: list[Any] = [_now(), run_id]
        if nonce is not None:
            where += f" AND {_NONCE_SQL} = ?"
            where_params.append(nonce)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE runs SET start_args = {expr}, updated_at = ? WHERE {where}",
                [*params, *where_params],
            )
            return cur.rowcount > 0

    def claim_release(self, run_id: str, expected_status: str) -> bool:
        """Atomically fence `$.autopilot.custody` as `'releasing'` if not already releasing/released."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE runs SET start_args = json_set(COALESCE(start_args, '{}'), '$.autopilot.custody', 'releasing'), "
                "updated_at = ? WHERE run_id = ? AND status = ? "
                "AND COALESCE(json_extract(start_args, '$.autopilot.custody'), '') NOT IN ('releasing', 'released')",
                (_now(), run_id, expected_status),
            )
            return cur.rowcount == 1

    def revert_release(self, run_id: str, expected_status: str, previous_custody: str | None) -> bool:
        """Restore `$.autopilot.custody` if release failed while fenced as `'releasing'`."""
        if previous_custody is None:
            expr = "json_remove(COALESCE(start_args, '{}'), '$.autopilot.custody')"
            params: list[Any] = [_now(), run_id, expected_status]
        else:
            expr = "json_set(COALESCE(start_args, '{}'), '$.autopilot.custody', ?)"
            params = [previous_custody, _now(), run_id, expected_status]
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE runs SET start_args = {expr}, updated_at = ? "
                "WHERE run_id = ? AND status = ? AND json_extract(start_args, '$.autopilot.custody') = 'releasing'",
                params,
            )
            return cur.rowcount == 1

    def finish_release(self, run_id: str, expected_status: str, start_args: dict[str, Any]) -> bool:
        """Commit final released state only while still fenced as `'releasing'` in `expected_status`."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE runs SET start_args = ?, updated_at = ? "
                "WHERE run_id = ? AND status = ? AND json_extract(start_args, '$.autopilot.custody') = 'releasing'",
                (json.dumps(start_args), _now(), run_id, expected_status),
            )
            return cur.rowcount == 1

    def finish_cleanup(self, run_id: str, start_args: dict[str, Any], previous_custody: str | None) -> bool:
        """Commit `_cleanup` result while fenced as `'releasing'` and restore `previous_custody`."""
        sa = json.loads(json.dumps(start_args))
        ap = sa.setdefault("autopilot", {})
        if previous_custody is None:
            ap.pop("custody", None)
        else:
            ap["custody"] = previous_custody
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE runs SET start_args = ?, updated_at = ? "
                "WHERE run_id = ? AND status = 'manual' AND json_extract(start_args, '$.autopilot.custody') = 'releasing'",
                (json.dumps(sa), _now(), run_id),
            )
            return cur.rowcount == 1

    def set_fields_if_custody_not(
        self,
        run_id: str,
        expected_status: str,
        excluded_custody: tuple[str, ...] | list[str],
        **fields: Any,
    ) -> bool:
        """Update fields only when row is still in `expected_status` and custody is not excluded."""
        cols, vals = self._plain(fields, MUTABLE_FIELDS - {"status"})
        if not cols:
            return False
        sets = ", ".join(["updated_at = ?", *(f"{c} = ?" for c in cols)])
        where = "run_id = ? AND status = ?"
        params: list[Any] = [_now(), *vals, run_id, expected_status]
        if excluded_custody:
            cmarks = ", ".join("?" for _ in excluded_custody)
            where += f" AND COALESCE(json_extract(start_args, '$.autopilot.custody'), '') NOT IN ({cmarks})"
            params.extend(excluded_custody)
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE runs SET {sets} WHERE {where}", params)
            return cur.rowcount > 0

    def mark_ready_follow_up(self, run_id: str) -> bool:
        """Atomically mark follow-up fields on a `ready` run if custody allows continuation."""
        expr = (
            "json_set("
            "json_set(COALESCE(start_args, '{}'), '$.autopilot.follow_up', json('true')), "
            "'$.autopilot.follow_up_count', "
            "COALESCE(CAST(json_extract(start_args, '$.autopilot.follow_up_count') AS INTEGER), 0) + 1"
            ")"
        )
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE runs SET start_args = {expr}, updated_at = ? "
                "WHERE run_id = ? AND status = 'ready' "
                "AND COALESCE(json_extract(start_args, '$.autopilot.custody'), '') "
                "NOT IN ('abandoned', 'releasing', 'released')",
                (_now(), run_id),
            )
            return cur.rowcount == 1

    def mark_manual(
        self,
        run_id: str,
        from_status: str,
        *,
        exclude_custody: tuple[str, ...] | list[str] = (),
        **fields: Any,
    ) -> bool:
        """`from_status` -> `manual` only while the row still has that status. Unlike `transition`
        it also takes quota-waiting rows (the quota owner's attempt cap)."""
        cols, vals = self._plain(fields, MUTABLE_FIELDS - {"status"})
        sets = ["status = 'manual'", "updated_at = ?", *(f"{c} = ?" for c in cols)]
        where = "run_id = ? AND status = ?"
        params: list[Any] = [_now(), *vals, run_id, from_status]
        if exclude_custody:
            cmarks = ", ".join("?" for _ in exclude_custody)
            where += f" AND COALESCE(json_extract(start_args, '$.autopilot.custody'), '') NOT IN ({cmarks})"
            params.extend(exclude_custody)
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE {where}", params)
            return cur.rowcount > 0

    def adopt(self, run_id: str, nonce: str, **fields: Any) -> bool:
        """A launched process takes over a row the tick claimed: one conditional UPDATE, only
        while the row is `running`, nobody adopted it yet (`pid IS NULL`) and the launch nonce
        matches. Exactly one launcher can win."""
        cols, vals = self._plain(fields, MUTABLE_FIELDS - {"status"})
        sets = ", ".join(["updated_at = ?", *(f"{c} = ?" for c in cols)])
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE runs SET {sets} WHERE run_id = ? AND status = 'running' AND pid IS NULL "
                f"AND {_NONCE_SQL} = ?", [_now(), *vals, run_id, nonce])
            return cur.rowcount > 0

    def delete_run(self, run_id: str, statuses: tuple[str, ...] = ("queued",)) -> bool:
        """Remove a row that never did anything (default: only while `queued`)."""
        marks = ", ".join("?" for _ in statuses)
        with self._connect() as conn:
            row = conn.execute(f"SELECT 1 FROM runs WHERE run_id = ? AND status IN ({marks})",
                               [run_id, *statuses]).fetchone()
            if row is None:
                return False
            conn.execute("DELETE FROM run_steps WHERE run_id = ?", (run_id,))
            conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
            return True

    def count(self, kind: str, status: str = "running") -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE kind = ? AND status = ?", (kind, status)
            ).fetchone()
        return int(row[0])

    # -- lightweight intra-run Task DAG helpers (stored in start_args) ----------------

    @staticmethod
    def deps_of(row: dict[str, Any] | None) -> list[str]:
        """Extract deduplicated dependency run_ids from `start_args.deps`."""
        if not isinstance(row, dict):
            return []
        sa = row.get("start_args")
        if not isinstance(sa, dict):
            return []
        raw = sa.get("deps")
        if not isinstance(raw, list):
            return []
        out: list[str] = []
        for item in raw:
            if isinstance(item, str) and item.strip() and item.strip() not in out:
                out.append(item.strip())
        return out

    def validate_deps(self, run_id: str | None, deps: list[str] | tuple[str, ...] | None) -> list[str]:
        """Normalize and validate dependency run_ids (existing rows, no self-dep, no cycles)."""
        if not deps:
            return []
        cleaned: list[str] = []
        for item in deps:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("dependency run_id must be a non-empty string")
            dep_id = item.strip()
            if dep_id == run_id:
                raise ValueError(f"run {run_id!r} cannot depend on itself")
            if dep_id not in cleaned:
                cleaned.append(dep_id)
        for dep_id in cleaned:
            if self.get_run(dep_id) is None:
                raise ValueError(f"unknown dependency run_id {dep_id!r}")
        if run_id:
            visited: set[str] = set()
            stack = list(cleaned)
            while stack:
                cur = stack.pop()
                if cur == run_id:
                    raise ValueError(f"dependency cycle involving {run_id!r}")
                if cur in visited:
                    continue
                visited.add(cur)
                stack.extend(self.deps_of(self.get_run(cur)))
        return cleaned

    def dep_status_for(self, deps: list[str] | tuple[str, ...]) -> dict[str, Any]:
        """Evaluate upstream dependencies from an explicit list of dependency `run_id`s."""
        cleaned = [d for d in deps if isinstance(d, str) and d.strip()]
        if not cleaned:
            return {
                "satisfied": True,
                "blocked": False,
                "reason": None,
                "deps": [],
                "pending": [],
                "failed": [],
            }
        pending: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for dep_id in cleaned:
            dep = self.get_run(dep_id)
            if dep is None:
                failed.append({"run_id": dep_id, "status": "missing", "error_code": "missing"})
                continue
            sa = dep.get("start_args") or {}
            ap = (sa.get("autopilot") or {}) if isinstance(sa, dict) else {}
            custody = ap.get("custody")
            if dep["status"] in BLOCKED_DEP_STATUSES or custody == "abandoned":
                failed.append({
                    "run_id": dep_id,
                    "status": dep["status"],
                    "error_code": dep.get("error_code"),
                })
            elif dep["status"] in SETTLED_CLEAN_STATUSES:
                if dep["status"] == "ready" and ap.get("item") and ap.get("processed") != "ready":
                    pending.append({"run_id": dep_id, "status": "ready_unprocessed"})
                else:
                    continue
            else:
                pending.append({"run_id": dep_id, "status": dep["status"]})
        satisfied = not failed and not pending
        blocked = bool(failed)
        reason = "dep_blocked" if blocked else ("deps_pending" if pending else None)
        return {
            "satisfied": satisfied,
            "blocked": blocked,
            "reason": reason,
            "deps": list(cleaned),
            "pending": pending,
            "failed": failed,
        }

    def dep_status(self, run_id: str) -> dict[str, Any]:
        """Evaluate upstream dependencies of `run_id`."""
        return self.dep_status_for(self.deps_of(self.get_run(run_id)))

    def deps_satisfied(self, run_id: str) -> bool:
        """True when all upstream `deps` of `run_id` have settled cleanly (`ready` or `done`)."""
        return bool(self.dep_status(run_id)["satisfied"])

    def ready_runs(self, kind: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """Queued runs whose upstream dependencies are all satisfied, oldest created_at first."""
        query = "SELECT * FROM runs WHERE status = 'queued'"
        params: list[Any] = []
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY created_at ASC, run_id ASC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = [_decode(r) for r in conn.execute(query, params).fetchall()]
        return [r for r in rows if self.deps_satisfied(r["run_id"])]

    def blocked_dep_runs(self, kind: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """Queued runs currently blocked because at least one upstream dependency failed or went manual."""
        query = "SELECT * FROM runs WHERE status = 'queued'"
        params: list[Any] = []
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY created_at ASC, run_id ASC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = [_decode(r) for r in conn.execute(query, params).fetchall()]
        out: list[dict[str, Any]] = []
        for r in rows:
            st = self.dep_status(r["run_id"])
            if st["blocked"]:
                out.append({**r, "dep_status": st})
        return out

    def dag_children(self, parent_run_id: str, limit: int = 500) -> list[dict[str, Any]]:
        """Return runs referencing `parent_run_id` via `start_args.parent_run_id`."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE json_extract(start_args, '$.parent_run_id') = ? "
                "ORDER BY created_at ASC, run_id ASC LIMIT ?",
                (parent_run_id, limit),
            ).fetchall()
        return [_decode(r) for r in rows]

    # -- idempotent mutation requests ----------------------------------------

    def claim_mutation_request(
        self, request_id: str, op: str, digest: str
    ) -> tuple[str, dict[str, Any]]:
        """Atomically claim `request_id` for `(op, digest)`.

        Returns `(status, record)` where `status` is one of:
        - `"claimed"`: inserted as `pending`; caller owns execution.
        - `"pending"`: already claimed and still in progress.
        - `"completed"`: previously succeeded with matching `(op, digest)`.
        - `"failed"`: previously failed with matching `(op, digest)`.
        - `"conflict"`: already used with a different `op` or `digest`.
        """
        if self.read_only:
            raise ValueError("cannot claim mutation request on read-only RunStore")
        req_id = validate_request_id(request_id)
        now = _now()
        conn = sqlite3.connect(str(self.db_path), timeout=15, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM mutation_requests WHERE request_id = ?",
                (req_id,),
            ).fetchone()
            if row is not None:
                rec = _decode_request(row)
                conn.execute("COMMIT")
                if rec["op"] != op or rec["digest"] != digest:
                    return "conflict", rec
                return str(rec["state"]), rec
            conn.execute(
                "INSERT INTO mutation_requests "
                "(request_id, op, digest, state, result_json, error_code, error_message, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', NULL, NULL, NULL, ?, ?)",
                (req_id, op, digest, now, now),
            )
            inserted = conn.execute(
                "SELECT * FROM mutation_requests WHERE request_id = ?",
                (req_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return "claimed", _decode_request(inserted)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def complete_mutation_request(self, request_id: str, result: dict[str, Any]) -> None:
        """Record a completed result for a previously claimed `request_id`."""
        req_id = validate_request_id(request_id)
        encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, default=str)
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE mutation_requests "
                "SET state = 'completed', result_json = ?, error_code = NULL, error_message = NULL, updated_at = ? "
                "WHERE request_id = ?",
                (encoded, now, req_id),
            )

    def fail_mutation_request(self, request_id: str, error_code: str, error_message: str) -> None:
        """Record a terminal failure for a previously claimed `request_id`."""
        req_id = validate_request_id(request_id)
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE mutation_requests "
                "SET state = 'failed', error_code = ?, error_message = ?, updated_at = ? "
                "WHERE request_id = ?",
                (str(error_code or "request_failed"), str(error_message or ""), now, req_id),
            )

    def release_mutation_request(self, request_id: str) -> None:
        """Delete a pending claim that failed pre-mutation validation (never mutated state)."""
        req_id = validate_request_id(request_id)
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM mutation_requests WHERE request_id = ? AND state = 'pending'",
                (req_id,),
            )

    def get_mutation_request(self, request_id: str) -> dict[str, Any] | None:
        """Read-only lookup of an idempotent mutation request by id."""
        req_id = validate_request_id(request_id)
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM mutation_requests WHERE request_id = ?",
                    (req_id,),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        return _decode_request(row) if row is not None else None

    # -- external waits and inbound events (v3 schema, atomic CAS) ----------------------

    @staticmethod
    def _decode_external_wait(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for key, target in (("match_spec_json", "match_spec"), ("metadata_json", "metadata")):
            raw = data.pop(key, None)
            if isinstance(raw, str) and raw.strip():
                try:
                    parsed = json.loads(raw)
                    data[target] = parsed if isinstance(parsed, dict) else {}
                except ValueError:
                    data[target] = {}
            else:
                data[target] = {}
        return data

    def create_external_wait(
        self,
        wait_id: str,
        *,
        owner_kind: str,
        owner_id: str,
        channel: str,
        target_ref: str = "",
        run_id: str | None = None,
        work_item_ref: str | None = None,
        group_id: str | None = None,
        fan_in_mode: str = "all",
        correlation_token: str | None = None,
        match_spec: dict[str, Any] | None = None,
        trust_zone: str = "internal",
        cursor: str | None = None,
        nudge_at: str | None = None,
        deadline_at: str | None = None,
        deadline_action: str = "hitl",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert a new pending external wait row."""
        if owner_kind not in EXTERNAL_WAIT_OWNER_KINDS:
            raise ValueError(f"owner_kind must be one of {EXTERNAL_WAIT_OWNER_KINDS}, got {owner_kind!r}")
        if fan_in_mode not in EXTERNAL_WAIT_FAN_IN_MODES:
            raise ValueError(f"fan_in_mode must be one of {EXTERNAL_WAIT_FAN_IN_MODES}, got {fan_in_mode!r}")
        if deadline_action not in EXTERNAL_WAIT_DEADLINE_ACTIONS:
            raise ValueError(f"deadline_action must be one of {EXTERNAL_WAIT_DEADLINE_ACTIONS}, got {deadline_action!r}")
        if not owner_id or not str(owner_id).strip():
            raise ValueError("owner_id must be a non-empty string")
        if not channel or not str(channel).strip():
            raise ValueError("channel must be a non-empty string")
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO external_waits (
                    wait_id, owner_kind, owner_id, run_id, work_item_ref, group_id, fan_in_mode,
                    status, channel, target_ref, correlation_token, match_spec_json, trust_zone,
                    cursor, nudge_at, deadline_at, deadline_action, metadata_json,
                    version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    wait_id,
                    owner_kind,
                    str(owner_id).strip(),
                    run_id,
                    work_item_ref,
                    group_id,
                    fan_in_mode,
                    str(channel).strip().lower(),
                    str(target_ref or "").strip(),
                    correlation_token,
                    json.dumps(match_spec or {}, ensure_ascii=False),
                    str(trust_zone or "internal").strip(),
                    cursor,
                    nudge_at,
                    deadline_at,
                    deadline_action,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM external_waits WHERE wait_id = ?", (wait_id,)).fetchone()
        return self._decode_external_wait(row)

    def get_external_wait(self, wait_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            try:
                row = conn.execute("SELECT * FROM external_waits WHERE wait_id = ?", (wait_id,)).fetchone()
            except sqlite3.OperationalError:
                if self.read_only:
                    return None
                raise
        return self._decode_external_wait(row) if row is not None else None

    def list_external_waits(
        self,
        *,
        status: str | None = None,
        channel: str | None = None,
        owner_kind: str | None = None,
        owner_id: str | None = None,
        run_id: str | None = None,
        group_id: str | None = None,
        correlation_token: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM external_waits"
        where: list[str] = []
        params: list[Any] = []
        if status is not None:
            where.append("status = ?")
            params.append(status)
        if channel is not None:
            where.append("channel = ?")
            params.append(str(channel).strip().lower())
        if owner_kind is not None:
            where.append("owner_kind = ?")
            params.append(owner_kind)
        if owner_id is not None:
            where.append("owner_id = ?")
            params.append(owner_id)
        if run_id is not None:
            where.append("run_id = ?")
            params.append(run_id)
        if group_id is not None:
            where.append("group_id = ?")
            params.append(group_id)
        if correlation_token is not None:
            where.append("correlation_token = ?")
            params.append(correlation_token)
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY created_at ASC, wait_id ASC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            try:
                rows = conn.execute(query, params).fetchall()
            except sqlite3.OperationalError:
                if self.read_only:
                    return []
                raise
        return [self._decode_external_wait(r) for r in rows]

    def transition_external_wait(
        self,
        wait_id: str,
        expected_statuses: list[str] | tuple[str, ...] | str,
        to_status: str,
        *,
        expected_version: int | None = None,
        **fields: Any,
    ) -> bool:
        """Atomic CAS transition on `external_waits`, bumping `version` and `updated_at`."""
        if to_status not in EXTERNAL_WAIT_STATUSES:
            raise ValueError(f"invalid external wait status: {to_status!r}")
        if isinstance(expected_statuses, str):
            expected_statuses = [expected_statuses]
        if not expected_statuses:
            return False
        if "metadata" in fields:
            fields["metadata_json"] = json.dumps(fields.pop("metadata") or {}, ensure_ascii=False)
        unknown = set(fields) - _EXTERNAL_WAIT_MUTABLE
        if unknown:
            raise ValueError(f"cannot set external wait fields: {sorted(unknown)}")
        now = _now()
        if to_status in ("resolved", "expired", "cancelled", "escalated") and "resolved_at" not in fields:
            fields["resolved_at"] = now
        cols = list(fields)
        vals = [fields[c] for c in cols]
        sets = ["status = ?", "version = version + 1", "updated_at = ?", *(f"{c} = ?" for c in cols)]
        marks = ", ".join("?" for _ in expected_statuses)
        where = f"wait_id = ? AND status IN ({marks})"
        params: list[Any] = [to_status, now, *vals, wait_id, *expected_statuses]
        if expected_version is not None:
            where += " AND version = ?"
            params.append(int(expected_version))
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE external_waits SET {', '.join(sets)} WHERE {where}", params)
            return cur.rowcount == 1

    def update_external_wait_cursor(self, wait_id: str, cursor: str | None) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE external_waits SET cursor = ?, updated_at = ? WHERE wait_id = ?",
                (cursor, _now(), wait_id),
            )
            return cur.rowcount == 1

    def mark_external_wait_nudged(self, wait_id: str, nudge_sent_at: str | None = None) -> bool:
        """Atomically mark `nudge_sent_at` once while still `pending`."""
        ts = nudge_sent_at or _now()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE external_waits SET nudge_sent_at = ?, updated_at = ? "
                "WHERE wait_id = ? AND status = 'pending' AND nudge_sent_at IS NULL",
                (ts, ts, wait_id),
            )
            return cur.rowcount == 1

    def count_external_waits(self, status: str | None = "pending") -> int:
        with self._connect() as conn:
            try:
                if status is None:
                    row = conn.execute("SELECT COUNT(*) FROM external_waits").fetchone()
                else:
                    row = conn.execute("SELECT COUNT(*) FROM external_waits WHERE status = ?", (status,)).fetchone()
            except sqlite3.OperationalError:
                if self.read_only:
                    return 0
                raise
        return int(row[0])

    def group_fan_in_state(self, group_id: str) -> dict[str, Any]:
        """Evaluate fan-in completion state for a `group_id`."""
        waits = self.list_external_waits(group_id=group_id, limit=500)
        if not waits:
            return {
                "group_id": group_id,
                "mode": "all",
                "total": 0,
                "pending": 0,
                "resolved": 0,
                "expired": 0,
                "cancelled": 0,
                "escalated": 0,
                "satisfied": False,
                "waits": [],
            }
        mode = "any" if any(w.get("fan_in_mode") == "any" for w in waits) else "all"
        counts = {st: 0 for st in EXTERNAL_WAIT_STATUSES}
        for w in waits:
            st = w.get("status")
            if st in counts:
                counts[st] += 1
        satisfied = (counts["resolved"] >= 1) if mode == "any" else (counts["resolved"] == len(waits))
        return {
            "group_id": group_id,
            "mode": mode,
            "total": len(waits),
            **counts,
            "satisfied": satisfied,
            "waits": waits,
        }

    def record_external_event(
        self,
        event_id: str,
        *,
        channel: str,
        source_ref: str = "",
        actor: str | None = None,
        event_type: str = "message",
        correlation_token: str | None = None,
        payload_sanitized: str = "",
        payload_sha256: str = "",
        idempotency_key: str | None = None,
        match_stage: str | None = None,
        match_verdict: str | None = None,
        match_reason: str | None = None,
        matched_wait_id: str | None = None,
        received_at: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert an inbound external event idempotently. Always enforces `trust='external'`."""
        ts = received_at or _now()
        with self._connect() as conn:
            params = (
                event_id,
                idempotency_key,
                str(channel).strip().lower(),
                str(source_ref or "").strip(),
                actor,
                str(event_type or "message").strip().lower(),
                correlation_token,
                payload_sanitized,
                payload_sha256,
                match_stage,
                match_verdict,
                match_reason,
                matched_wait_id,
                ts,
                ts if match_verdict is not None else None,
            )
            if idempotency_key:
                try:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO external_events (
                            event_id, idempotency_key, channel, source_ref, actor, trust, event_type,
                            correlation_token, payload_sanitized, payload_sha256,
                            match_stage, match_verdict, match_reason, matched_wait_id,
                            received_at, processed_at
                        ) VALUES (?, ?, ?, ?, ?, 'external', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        params,
                    )
                except sqlite3.IntegrityError:
                    existing = conn.execute(
                        "SELECT * FROM external_events WHERE idempotency_key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    if existing is not None:
                        return dict(existing), False
                    raise
                if cur.rowcount == 0:
                    existing = conn.execute(
                        "SELECT * FROM external_events WHERE idempotency_key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    if existing is not None:
                        return dict(existing), False
            else:
                conn.execute(
                    """
                    INSERT INTO external_events (
                        event_id, idempotency_key, channel, source_ref, actor, trust, event_type,
                        correlation_token, payload_sanitized, payload_sha256,
                        match_stage, match_verdict, match_reason, matched_wait_id,
                        received_at, processed_at
                    ) VALUES (?, ?, ?, ?, ?, 'external', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    params,
                )
            row = conn.execute("SELECT * FROM external_events WHERE event_id = ?", (event_id,)).fetchone()
        return dict(row), True

    def update_external_event_match(
        self,
        event_id: str,
        *,
        match_stage: str | None,
        match_verdict: str | None,
        match_reason: str | None = None,
        matched_wait_id: str | None = None,
    ) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE external_events
                   SET match_stage = ?, match_verdict = ?, match_reason = ?,
                       matched_wait_id = ?, processed_at = ?
                 WHERE event_id = ?
                """,
                (match_stage, match_verdict, match_reason, matched_wait_id, _now(), event_id),
            )
            return cur.rowcount == 1

    def get_external_event(self, event_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            try:
                row = conn.execute("SELECT * FROM external_events WHERE event_id = ?", (event_id,)).fetchone()
            except sqlite3.OperationalError:
                if self.read_only:
                    return None
                raise
        return dict(row) if row is not None else None

    def list_external_events(
        self,
        *,
        matched_wait_id: str | None = None,
        channel: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM external_events"
        where: list[str] = []
        params: list[Any] = []
        if matched_wait_id is not None:
            where.append("matched_wait_id = ?")
            params.append(matched_wait_id)
        if channel is not None:
            where.append("channel = ?")
            params.append(str(channel).strip().lower())
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY received_at DESC, event_id DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            try:
                rows = conn.execute(query, params).fetchall()
            except sqlite3.OperationalError:
                if self.read_only:
                    return []
                raise
        return [dict(r) for r in rows]
