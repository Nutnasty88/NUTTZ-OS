import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.services import reporter
from services import executor


MISSION_ID = 19001
WORKER_TOKEN = "original-worker-token"


def _setup_database(tmp_path, monkeypatch):
    db_path = tmp_path / "reporter-worker-ownership.db"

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
                progress INTEGER NOT NULL,
                assigned_agent TEXT NOT NULL,
                priority TEXT NOT NULL
            );

            CREATE TABLE mission_worker_leases (
                mission_id INTEGER PRIMARY KEY,
                owner_token TEXT NOT NULL,
                acquired_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY (mission_id)
                    REFERENCES missions(id)
                    ON DELETE CASCADE
            );

            CREATE TABLE mission_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mission_id INTEGER NOT NULL,
                agent TEXT NOT NULL,
                event_type TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (mission_id)
                    REFERENCES missions(id)
                    ON DELETE CASCADE
            );
            INSERT INTO missions (
                id, title, status, progress, assigned_agent, priority
            )
            VALUES (
                19001, 'Reporter ownership test',
                'Running', 100, 'Executor', 'Normal'
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(reporter, "get_connection", get_connection)
    monkeypatch.setattr(executor, "get_connection", get_connection)
    monkeypatch.setattr(
        reporter,
        "log_event",
        lambda *args, **kwargs: None,
    )

    task_result = (
        "WORKSPACE EXECUTION: VERIFIED\n"
        "VERIFIED EXECUTION EVIDENCE:\n"
        + json.dumps(
            {
                "type": "builder_workspace_execution",
                "verified": True,
                "artifact": "main.py",
                "artifact_sha256": "b" * 64,
                "artifact_size_bytes": 456,
                "status": "success",
                "exit_code": 0,
                "stdout": "Verified output",
                "stderr": "",
            }
        )
    )

    monkeypatch.setattr(
        reporter,
        "_get_mission",
        lambda mission_id: {
            "id": mission_id,
            "title": "Reporter ownership test",
            "status": "Running",
            "progress": 100,
            "assigned_agent": "Executor",
            "priority": "Normal",
        },
    )
    monkeypatch.setattr(
        reporter,
        "_get_plan",
        lambda mission_id: "Build and verify the application.",
    )
    monkeypatch.setattr(
        reporter,
        "_get_research",
        lambda mission_id: "",
    )
    monkeypatch.setattr(
        reporter,
        "_get_tasks",
        lambda mission_id: [
            {
                "position": 1,
                "title": "Verify application",
                "status": "Completed",
                "instructions": "Run the application.",
                "result": task_result,
            }
        ],
    )
    monkeypatch.setattr(
        reporter,
        "chat_with_ollama",
        lambda **kwargs: {
            "message": {
                "content": json.dumps(
                    {
                        "claims": [
                            {
                                "kind": "execution_verified",
                                "supported_by": [
                                    {"fact_id": "task-1:execution"}
                                ],
                            }
                        ]
                    }
                )
            }
        },
    )

    return get_connection


@pytest.mark.parametrize(
    ("stored_owner", "expiry_delta", "existing_deliverable"),
    [
        (WORKER_TOKEN, timedelta(minutes=-1), False),
        ("replacement-worker-token", timedelta(minutes=5), True),
    ],
    ids=["expired-lease", "replaced-owner"],
)
def test_reporter_rejects_stale_worker_before_deliverable_write(
    tmp_path,
    monkeypatch,
    stored_owner,
    expiry_delta,
    existing_deliverable,
):
    get_connection = _setup_database(tmp_path, monkeypatch)

    now = datetime.now(timezone.utc)
    expires_at = (now + expiry_delta).isoformat(timespec="microseconds")
    timestamp = now.isoformat(timespec="microseconds")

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
                stored_owner,
                timestamp,
                timestamp,
                expires_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    reporter.ensure_deliverable_table()

    if existing_deliverable:
        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO mission_deliverables (
                    mission_id, model, status, content, claims_json
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    MISSION_ID,
                    "existing-model",
                    "Ready",
                    "Preserve this existing deliverable.",
                    '[{"existing":true}]',
                ),
            )
            conn.commit()
        finally:
            conn.close()

    with pytest.raises(
        RuntimeError,
        match="worker ownership was lost",
    ):
        reporter.create_deliverable(
            MISSION_ID,
            worker_owner_token=WORKER_TOKEN,
        )

    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT model, status, content, claims_json
            FROM mission_deliverables
            WHERE mission_id=?
            """,
            (MISSION_ID,),
        ).fetchone()

        events = conn.execute(
            """
            SELECT agent, event_type, message
            FROM mission_events
            WHERE mission_id=?
            ORDER BY id
            """,
            (MISSION_ID,),
        ).fetchall()
    finally:
        conn.close()

    if existing_deliverable:
        assert row is not None
        assert row["model"] == "existing-model"
        assert row["status"] == "Ready"
        assert row["content"] == "Preserve this existing deliverable."
        assert row["claims_json"] == '[{"existing":true}]'
    else:
        assert row is None

    assert events == []


def test_reporter_event_is_written_for_current_worker(
    tmp_path,
    monkeypatch,
):
    get_connection = _setup_database(tmp_path, monkeypatch)

    now = datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec="microseconds")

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
                timestamp,
                timestamp,
                (now + timedelta(minutes=5)).isoformat(
                    timespec="microseconds"
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    reporter._log_reporter_event(
        MISSION_ID,
        "started",
        "Reporter started final deliverable",
        WORKER_TOKEN,
    )

    conn = get_connection()
    try:
        events = conn.execute(
            """
            SELECT agent, event_type, message
            FROM mission_events
            WHERE mission_id=?
            """,
            (MISSION_ID,),
        ).fetchall()
    finally:
        conn.close()

    assert len(events) == 1
    assert events[0]["agent"] == "Reporter"
    assert events[0]["event_type"] == "started"
    assert events[0]["message"] == (
        "Reporter started final deliverable"
    )


def _insert_replacement_worker_lease(get_connection):
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec="microseconds")

    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO mission_worker_leases (
                mission_id, owner_token, acquired_at,
                heartbeat_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                MISSION_ID,
                "replacement-worker-token",
                timestamp,
                timestamp,
                (now + timedelta(minutes=5)).isoformat(
                    timespec="microseconds"
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_report_error_transition_rejects_replaced_worker(
    tmp_path,
    monkeypatch,
):
    get_connection = _setup_database(tmp_path, monkeypatch)
    _insert_replacement_worker_lease(get_connection)

    with pytest.raises(
        RuntimeError,
        match="worker ownership was lost",
    ):
        executor.mark_mission_report_error(
            MISSION_ID,
            worker_owner_token=WORKER_TOKEN,
        )

    conn = get_connection()
    try:
        mission = conn.execute(
            "SELECT status, progress FROM missions WHERE id=?",
            (MISSION_ID,),
        ).fetchone()
    finally:
        conn.close()

    assert mission["status"] == "Running"
    assert mission["progress"] == 100


def test_completion_rejects_replaced_worker(
    tmp_path,
    monkeypatch,
):
    get_connection = _setup_database(tmp_path, monkeypatch)

    executor.ensure_task_table()
    reporter.ensure_deliverable_table()

    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO mission_tasks (
                mission_id, position, title, instructions,
                status, result
            )
            VALUES (?, 1, 'Completed task', 'Verify output',
                    'Completed', 'Task verified.')
            """,
            (MISSION_ID,),
        )
        conn.execute(
            """
            INSERT INTO mission_deliverables (
                mission_id, model, status, content, claims_json
            )
            VALUES (?, 'test-model', 'Ready',
                    'Verified final deliverable.', '[]')
            """,
            (MISSION_ID,),
        )
        conn.commit()
    finally:
        conn.close()

    _insert_replacement_worker_lease(get_connection)

    with pytest.raises(
        RuntimeError,
        match="worker ownership was lost",
    ):
        executor.finalize_mission_completion(
            MISSION_ID,
            worker_owner_token=WORKER_TOKEN,
        )

    conn = get_connection()
    try:
        mission = conn.execute(
            "SELECT status, progress FROM missions WHERE id=?",
            (MISSION_ID,),
        ).fetchone()
    finally:
        conn.close()

    assert mission["status"] == "Running"
    assert mission["progress"] == 100


def test_report_error_transition_rolls_back_unexpected_exception(
    tmp_path,
    monkeypatch,
):
    get_connection = _setup_database(tmp_path, monkeypatch)

    def fail_after_write(conn, mission_id, worker_owner_token):
        conn.execute(
            "UPDATE missions SET status='Transient' WHERE id=?",
            (mission_id,),
        )
        raise RuntimeError("simulated ownership-check failure")

    monkeypatch.setattr(
        executor,
        "_assert_terminal_worker_ownership",
        fail_after_write,
    )

    with pytest.raises(
        RuntimeError,
        match="simulated ownership-check failure",
    ):
        executor.mark_mission_report_error(
            MISSION_ID,
            worker_owner_token=WORKER_TOKEN,
        )

    conn = get_connection()
    try:
        mission = conn.execute(
            "SELECT status, progress FROM missions WHERE id=?",
            (MISSION_ID,),
        ).fetchone()
    finally:
        conn.close()

    assert mission["status"] == "Running"
    assert mission["progress"] == 100


def test_completion_transition_rolls_back_unexpected_exception(
    tmp_path,
    monkeypatch,
):
    get_connection = _setup_database(tmp_path, monkeypatch)

    def fail_after_write(conn, mission_id, worker_owner_token):
        conn.execute(
            """
            UPDATE missions
            SET status='Transient', progress=1
            WHERE id=?
            """,
            (mission_id,),
        )
        raise RuntimeError("simulated ownership-check failure")

    monkeypatch.setattr(
        executor,
        "_assert_terminal_worker_ownership",
        fail_after_write,
    )

    with pytest.raises(
        RuntimeError,
        match="simulated ownership-check failure",
    ):
        executor.finalize_mission_completion(
            MISSION_ID,
            worker_owner_token=WORKER_TOKEN,
        )

    conn = get_connection()
    try:
        mission = conn.execute(
            "SELECT status, progress FROM missions WHERE id=?",
            (MISSION_ID,),
        ).fetchone()
    finally:
        conn.close()

    assert mission["status"] == "Running"
    assert mission["progress"] == 100
