# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""SQLite-backed store for a Task Scheduler schedule's last-run outcome.

This is deliberately the only custom persistence the Task Scheduler feature
owns. A schedule's trigger definition (cron expression / run-at time, next
run time, paused state) lives entirely inside APScheduler's own
`apscheduler_jobs` table -- see `task_scheduler_service.py`.
"""

import sqlite3
from typing import Any

try:
    from admin_console.database.connection import db_session
except ImportError:
    from apps.admin_console.database.connection import db_session


_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schedule_run_status (
    job_id TEXT PRIMARY KEY,
    last_run_at TEXT NOT NULL,
    last_status TEXT NOT NULL
)
"""


_CREATE_HISTORY_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schedule_run_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    run_at TEXT NOT NULL,
    session_id TEXT,
    status TEXT NOT NULL
)
"""

_CREATE_HISTORY_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_schedule_run_history_job ON schedule_run_history (job_id)"
)


class ScheduleStatusRepository:
    """Repository for the last-run outcome of a Task Scheduler job."""

    def __init__(self, db_path=None):
        self.db_path = db_path

    def _ensure_table(self, conn: sqlite3.Connection) -> None:
        conn.execute(_CREATE_TABLE_SQL)
        conn.execute(_CREATE_HISTORY_TABLE_SQL)
        conn.execute(_CREATE_HISTORY_INDEX_SQL)

    def get(self, job_id: str) -> dict[str, Any] | None:
        with db_session(self.db_path) as conn:
            self._ensure_table(conn)
            row = conn.execute(
                "SELECT * FROM schedule_run_status WHERE job_id = ?", (job_id,)
            ).fetchone()
        return dict(row) if row else None

    def set(self, job_id: str, last_run_at: str, last_status: str) -> None:
        with db_session(self.db_path) as conn:
            self._ensure_table(conn)
            conn.execute(
                """
                INSERT INTO schedule_run_status (job_id, last_run_at, last_status)
                VALUES (?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    last_run_at = excluded.last_run_at,
                    last_status = excluded.last_status
                """,
                (job_id, last_run_at, last_status),
            )
            conn.commit()

    def delete(self, job_id: str) -> None:
        with db_session(self.db_path) as conn:
            self._ensure_table(conn)
            conn.execute("DELETE FROM schedule_run_status WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM schedule_run_history WHERE job_id = ?", (job_id,))
            conn.commit()

    def add_run(self, job_id: str, run_at: str, session_id: str | None, status: str) -> None:
        """Append one fired run to the schedule's history.

        A non-null session identifies the actual task run. Treat it as
        idempotent so a debounced schedule fire or a terminal-status race
        cannot create two history rows for the same run.
        """
        with db_session(self.db_path) as conn:
            self._ensure_table(conn)
            if session_id is not None:
                existing = conn.execute(
                    "SELECT 1 FROM schedule_run_history "
                    "WHERE job_id = ? AND session_id = ? LIMIT 1",
                    (job_id, session_id),
                ).fetchone()
                if existing:
                    return
            conn.execute(
                "INSERT INTO schedule_run_history (job_id, run_at, session_id, status) "
                "VALUES (?, ?, ?, ?)",
                (job_id, run_at, session_id, status),
            )
            conn.commit()

    def update_run_status(
        self,
        job_id: str,
        session_id: str,
        status: str,
        run_at: str,
    ) -> None:
        """Persist a task run's terminal status in schedule history.

        Normally the queued history row already exists. If a very fast
        worker finishes before the scheduler callback records that row,
        insert the terminal row here; the idempotent ``add_run`` call will
        then leave this authoritative status untouched.
        """
        with db_session(self.db_path) as conn:
            self._ensure_table(conn)
            result = conn.execute(
                """
                UPDATE schedule_run_history
                SET status = ?
                WHERE id = (
                    SELECT id FROM schedule_run_history
                    WHERE job_id = ? AND session_id = ?
                    ORDER BY id DESC
                    LIMIT 1
                )
                """,
                (status, job_id, session_id),
            )
            if result.rowcount == 0:
                conn.execute(
                    "INSERT INTO schedule_run_history (job_id, run_at, session_id, status) "
                    "VALUES (?, ?, ?, ?)",
                    (job_id, run_at, session_id, status),
                )
            conn.commit()

    def list_runs(self, job_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """Return the schedule's runs, newest first."""
        with db_session(self.db_path) as conn:
            self._ensure_table(conn)
            rows = conn.execute(
                "SELECT run_at, session_id, status FROM schedule_run_history "
                "WHERE job_id = ? ORDER BY id DESC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]


schedule_status_repository = ScheduleStatusRepository()
