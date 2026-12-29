import sqlite3

import pytest
from fastapi import HTTPException

from app.routers import missions
from services import autonomous_worker, preparation_lease


def setup_mission_database(tmp_path, monkeypatch, status="Pending"):
    db_path = tmp_path / "mission_intake_test.db"

    def get_test_connection():
        conn = sqlite3.connect(db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    conn = get_test_connection()
    conn.execute(
        """
        CREATE TABLE missions (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            status TEXT NOT NULL,
            progress INTEGER NOT NULL DEFAULT 0,
            assigned_agent TEXT DEFAULT '',
            priority TEXT DEFAULT 'Normal',
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        INSERT INTO missions (id, title, status, progress)
        VALUES (41, ?, ?, 0)
        """,
        ("Build a local task tracker", status),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(missions, "get_connection", get_test_connection)
    monkeypatch.setattr(
        preparation_lease,
        "get_connection",
        get_test_connection,
    )
    monkeypatch.setattr(
        autonomous_worker,
        "get_connection",
        get_test_connection,
    )
    return get_test_connection


def read_mission(get_connection, mission_id=41):
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT status, progress FROM missions WHERE id=?",
            (mission_id,),
        ).fetchone()
    finally:
        conn.close()


def test_run_mission_passes_plan_through_all_stages(tmp_path, monkeypatch):
    get_connection = setup_mission_database(tmp_path, monkeypatch)
    calls = []
    plan = "1. Research requirements\n2. Build the application"

    def fake_create_plan(mission_id, preparation_owner_token=None):
        calls.append(("planner", mission_id))
        return {"plan": plan}

    def fake_research(
        mission_id,
        title,
        *,
        mission_plan,
        preparation_owner_token=None,
    ):
        calls.append(("researcher", mission_id, title, mission_plan))
        return {"summary": "Research complete"}

    def fake_sync_tasks(
        mission_id,
        mission_plan,
        preparation_owner_token=None,
    ):
        calls.append(("executor", mission_id, mission_plan))
        return [{"id": 1, "title": "Build application"}]

    monkeypatch.setattr(missions, "create_plan", fake_create_plan)
    monkeypatch.setattr(missions, "research", fake_research)
    monkeypatch.setattr(missions, "sync_tasks", fake_sync_tasks)

    result = missions.run_mission(41)

    assert result["success"] is True
    assert result["planner"] == {"plan": plan}
    assert result["research"] == {"summary": "Research complete"}
    assert result["tasks"] == [{"id": 1, "title": "Build application"}]

    assert calls == [
        ("planner", 41),
        ("researcher", 41, "Build a local task tracker", plan),
        ("executor", 41, plan),
    ]

    mission = read_mission(get_connection)
    assert mission["status"] == "Pending"
    assert mission["progress"] == 20

    conn = get_connection()
    try:
        remaining_leases = conn.execute(
            """
            SELECT COUNT(*)
            FROM mission_preparation_leases
            WHERE mission_id=?
            """,
            (41,),
        ).fetchone()[0]
    finally:
        conn.close()

    assert remaining_leases == 0


@pytest.mark.parametrize(
    ("failure_stage", "expected_detail"),
    [
        ("planner", "Planner Agent failed: planner unavailable"),
        (
            "planner_invalid",
            "Planner Agent failed: Planner returned an empty or invalid plan.",
        ),
        (
            "planner_unstructured",
            "Planner Agent failed: Planner plan must contain numbered executable tasks.",
        ),
        ("researcher", "Researcher Agent failed: researcher unavailable"),
        (
            "executor",
            "Executor task synchronization failed: executor unavailable",
        ),
    ],
)
def test_run_mission_records_stage_failure(
    tmp_path, monkeypatch, failure_stage, expected_detail
):
    get_connection = setup_mission_database(tmp_path, monkeypatch)

    def fake_create_plan(mission_id, preparation_owner_token=None):
        if failure_stage == "planner":
            raise RuntimeError("planner unavailable")
        if failure_stage == "planner_invalid":
            return {"plan": ""}
        if failure_stage == "planner_unstructured":
            return {"plan": "A valid test plan"}
        return {
            "plan": (
                "1. Implement application in main.py\n"
                "2. Verify application"
            )
        }

    def fake_research(
        mission_id,
        title,
        *,
        mission_plan,
        preparation_owner_token=None,
    ):
        if failure_stage == "planner_unstructured":
            pytest.fail("Researcher must not run for an invalid plan.")
        if failure_stage == "researcher":
            raise RuntimeError("researcher unavailable")
        return {"summary": "Research complete"}

    def fake_sync_tasks(
        mission_id,
        mission_plan,
        preparation_owner_token=None,
    ):
        if failure_stage == "executor":
            raise RuntimeError("executor unavailable")
        return []

    monkeypatch.setattr(missions, "create_plan", fake_create_plan)
    monkeypatch.setattr(missions, "research", fake_research)
    monkeypatch.setattr(missions, "sync_tasks", fake_sync_tasks)

    with pytest.raises(HTTPException) as exc_info:
        missions.run_mission(41)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == expected_detail

    mission = read_mission(get_connection)
    assert mission["status"] == "Error"
    assert mission["progress"] == 0

    conn = get_connection()
    try:
        remaining_leases = conn.execute(
            """
            SELECT COUNT(*)
            FROM mission_preparation_leases
            WHERE mission_id=?
            """,
            (41,),
        ).fetchone()[0]
    finally:
        conn.close()

    assert remaining_leases == 0


def test_run_mission_rejects_blocked_mission(tmp_path, monkeypatch):
    get_connection = setup_mission_database(
        tmp_path, monkeypatch, status="Blocked"
    )

    def unexpected_call(*args, **kwargs):
        pytest.fail("A blocked mission must not start its pipeline")

    monkeypatch.setattr(missions, "create_plan", unexpected_call)
    monkeypatch.setattr(missions, "research", unexpected_call)
    monkeypatch.setattr(missions, "sync_tasks", unexpected_call)

    with pytest.raises(HTTPException) as exc_info:
        missions.run_mission(41)

    assert exc_info.value.status_code == 409
    assert "blocked by the Evidence Gate" in exc_info.value.detail

    mission = read_mission(get_connection)
    assert mission["status"] == "Blocked"
    assert mission["progress"] == 0


def test_run_mission_rejects_active_worker_lease(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    get_connection = setup_mission_database(tmp_path, monkeypatch)
    autonomous_worker.ensure_worker_lease_table()

    now = datetime.now(timezone.utc)
    expiry = (now + timedelta(minutes=1)).isoformat()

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
            (41, "worker-owner", now.isoformat(), now.isoformat(), expiry),
        )
        conn.commit()
    finally:
        conn.close()

    def unexpected_call(*args, **kwargs):
        pytest.fail("Pipeline must not run while a worker owns the mission")

    monkeypatch.setattr(missions, "create_plan", unexpected_call)

    with pytest.raises(HTTPException) as exc_info:
        missions.run_mission(41)

    assert exc_info.value.status_code == 409
    assert "active worker lease" in exc_info.value.detail

    mission = read_mission(get_connection)
    assert mission["status"] == "Pending"
    assert mission["progress"] == 0


def test_run_mission_rejects_existing_preparation_lease(
    tmp_path, monkeypatch
):
    get_connection = setup_mission_database(tmp_path, monkeypatch)
    existing = preparation_lease.acquire_preparation_lease(41)

    def unexpected_call(*args, **kwargs):
        pytest.fail("Pipeline must not run under another preparation lease")

    monkeypatch.setattr(missions, "create_plan", unexpected_call)

    try:
        with pytest.raises(HTTPException) as exc_info:
            missions.run_mission(41)

        assert exc_info.value.status_code == 409
        assert "already has an active preparation lease" in exc_info.value.detail

        mission = read_mission(get_connection)
        assert mission["status"] == "Pending"
        assert mission["progress"] == 0
    finally:
        preparation_lease.release_preparation_lease(
            41,
            existing["owner_token"],
        )
