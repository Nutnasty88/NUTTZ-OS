import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from services import autonomous_worker, executor


MISSION_ID = 29001
WORKER_TOKEN = "sync-ownership-test-worker"


@pytest.fixture
def ownership_db(tmp_path, monkeypatch):
    db_path = tmp_path / "sync-ownership.db"

    def get_connection():
        conn = sqlite3.connect(db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    conn = get_connection()

    try:
        conn.executescript(
            """
            CREATE TABLE missions (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                progress INTEGER NOT NULL DEFAULT 0,
                assigned_agent TEXT DEFAULT '',
                priority TEXT DEFAULT 'Normal',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE mission_repair_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mission_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                task_position INTEGER NOT NULL
            );

            INSERT INTO missions (
                id, title, status, progress, assigned_agent, priority
            )
            VALUES (
                29001, 'Sync ownership regression',
                'Pending', 0, 'Executor', 'Normal'
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(executor, "get_connection", get_connection)
    monkeypatch.setattr(
        autonomous_worker,
        "get_connection",
        get_connection,
    )

    executor.ensure_task_table()
    autonomous_worker.ensure_worker_lease_table()

    return get_connection


def _insert_existing_task(get_connection):
    conn = get_connection()

    try:
        conn.execute(
            """
            INSERT INTO mission_tasks (
                mission_id, position, title, instructions, status, result
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                MISSION_ID,
                1,
                "Original task",
                "Preserve this task if synchronization is rejected.",
                "Pending",
                "",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_lease(get_connection, expires_at):
    now = datetime.now(timezone.utc).isoformat()

    conn = get_connection()

    try:
        conn.execute(
            """
            INSERT INTO mission_worker_leases (
                mission_id,
                owner_token,
                acquired_at,
                heartbeat_at,
                expires_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                MISSION_ID,
                WORKER_TOKEN,
                now,
                now,
                expires_at.isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _task_titles(get_connection):
    conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT title
            FROM mission_tasks
            WHERE mission_id=?
            ORDER BY position
            """,
            (MISSION_ID,),
        ).fetchall()

        return [row["title"] for row in rows]
    finally:
        conn.close()


NEW_PLAN = (
    "1. **First replacement task**\n"
    "Create the first replacement.\n\n"
    "2. **Second replacement task**\n"
    "Create the second replacement."
)


def test_sync_tasks_succeeds_without_worker_lease(ownership_db):
    tasks = executor.sync_tasks(MISSION_ID, NEW_PLAN)

    assert [task["title"] for task in tasks] == [
        "First replacement task",
        "Second replacement task",
    ]


def test_sync_tasks_rejects_active_worker_lease_and_preserves_tasks(
    ownership_db,
):
    _insert_existing_task(ownership_db)

    _insert_lease(
        ownership_db,
        datetime.now(timezone.utc) + timedelta(minutes=5),
    )

    with pytest.raises(RuntimeError):
        executor.sync_tasks(MISSION_ID, NEW_PLAN)

    assert _task_titles(ownership_db) == ["Original task"]


def test_sync_tasks_allows_expired_worker_lease(ownership_db):
    _insert_existing_task(ownership_db)

    _insert_lease(
        ownership_db,
        datetime.now(timezone.utc) - timedelta(minutes=5),
    )

    tasks = executor.sync_tasks(MISSION_ID, NEW_PLAN)

    assert [task["title"] for task in tasks] == [
        "First replacement task",
        "Second replacement task",
    ]
