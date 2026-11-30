"""Local SQLite run store for channel-driven workflows (standard library only)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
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
    updated_at TEXT NOT NULL
);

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
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RunStore:
    """SQLite store for workflow run state and local session records.

    Lives in the active install's state root (machine-local, 0600).
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if self.db_path.is_symlink():
            raise ValueError(f"run store path must not be a symlink: {self.db_path}")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @contextmanager
    def _connect(self):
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
    ) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE run_steps SET status = 'failed', detail = ?, finished_at = ? WHERE id = ?",
                (detail or error_code, now, step_row_id),
            )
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
    ) -> None:
        now = _now()
        tpath = str(transcript_path) if transcript_path is not None else None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                   SET session_id = COALESCE(?, session_id),
                       transcript_path = COALESCE(?, transcript_path),
                       cost_usd = COALESCE(?, cost_usd),
                       updated_at = ?
                 WHERE run_id = ?
                """,
                (session_id, tpath, cost_usd, now, run_id),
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

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            steps = conn.execute(
                "SELECT step, status, detail, started_at, finished_at FROM run_steps WHERE run_id = ? ORDER BY id",
                (run_id,),
            ).fetchall()
            data = dict(row)
            data["projects"] = json.loads(data.pop("projects_json") or "[]")
            data["retryable"] = bool(data["retryable"])
            data["steps"] = [dict(s) for s in steps]
            return data

    def list_runs(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = "SELECT * FROM runs"
        params: list[Any] = []
        if status is not None:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            data["projects"] = json.loads(data.pop("projects_json") or "[]")
            data["retryable"] = bool(data["retryable"])
            out.append(data)
        return out

    def retryable_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE status = 'failed' AND retryable = 1 ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            data["projects"] = json.loads(data.pop("projects_json") or "[]")
            data["retryable"] = True
            out.append(data)
        return out
