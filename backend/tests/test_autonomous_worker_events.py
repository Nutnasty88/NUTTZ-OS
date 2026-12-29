import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from services import autonomous_worker


MISSION_ID = 17701
WORKER_TOKEN = "current-worker-token"


def setup_event_db(tmp_path, monkeypatch, lease_token=None, expired=False):
    db_path = tmp_path / "worker_events_test.db"

    def get_connection():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(
        autonomous_worker,
        "get_connection",
        get_connection,
    )

    now = datetime.now(timezone.utc)

    if expired:
        expires_at = now - timedelta(seconds=10)
    else:
        expires_at = now + timedelta(seconds=60)

    conn = get_connection()
    conn.executescript("""
        CREATE TABLE missions (
            id INTEGER PRIMARY KEY,
            status TEXT NOT NULL
        );

        CREATE TABLE mission_worker_leases (
            mission_id INTEGER PRIMARY KEY,
            owner_token TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );

        CREATE TABLE mission_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mission_id INTEGER NOT NULL,
            agent TEXT NOT NULL,
            event_type TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        INSERT INTO missions (id, status)
        VALUES (17701, 'Running');
    """)

    if lease_token is not None:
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
                lease_token,
                now.isoformat(),
                now.isoformat(),
                expires_at.isoformat(),
            ),
        )

    conn.commit()
    conn.close()

    return db_path


def read_events(db_path):
    conn = sqlite3.connect(str(db_path))
    events = conn.execute(
        """
        SELECT agent, event_type, message
        FROM mission_events
        WHERE mission_id=?
        """,
        (MISSION_ID,),
    ).fetchall()
    conn.close()
    return events


@pytest.mark.parametrize(
    ("lease_token", "expired"),
    [
        ("replacement-worker-token", False),
        (WORKER_TOKEN, True),
    ],
)
def test_stale_worker_cannot_write_lifecycle_event(
    tmp_path,
    monkeypatch,
    lease_token,
    expired,
):
    db_path = setup_event_db(
        tmp_path,
        monkeypatch,
        lease_token=lease_token,
        expired=expired,
    )

    with pytest.raises(RuntimeError):
        autonomous_worker._log_worker_event(
            MISSION_ID,
            "reporting",
            "Reporter is generating the final deliverable.",
            WORKER_TOKEN,
        )

    assert read_events(db_path) == []


def test_current_worker_can_write_lifecycle_event(
    tmp_path,
    monkeypatch,
):
    db_path = setup_event_db(
        tmp_path,
        monkeypatch,
        lease_token=WORKER_TOKEN,
    )

    autonomous_worker._log_worker_event(
        MISSION_ID,
        "reporting",
        "Reporter is generating the final deliverable.",
        WORKER_TOKEN,
    )

    assert read_events(db_path) == [
        (
            "Autonomous Worker",
            "reporting",
            "Reporter is generating the final deliverable.",
        )
    ]


def test_tokenless_event_uses_existing_logger(monkeypatch):
    logged = []

    monkeypatch.setattr(
        autonomous_worker,
        "log_event",
        lambda *args: logged.append(args),
    )

    autonomous_worker._log_worker_event(
        MISSION_ID,
        "completed",
        "Manual completion event.",
        None,
    )

    assert logged == [
        (
            MISSION_ID,
            "Autonomous Worker",
            "completed",
            "Manual completion event.",
        )
    ]


def test_complete_mission_rejects_stale_owner_before_reading_deliverable(
    tmp_path,
    monkeypatch,
):
    db_path = setup_event_db(
        tmp_path,
        monkeypatch,
        lease_token="replacement-worker-token",
    )
    deliverable_reads = []

    monkeypatch.setattr(
        autonomous_worker,
        "get_deliverable",
        lambda mission_id: deliverable_reads.append(mission_id),
    )

    with pytest.raises(RuntimeError):
        autonomous_worker._complete_mission(
            MISSION_ID,
            worker_owner_token=WORKER_TOKEN,
        )

    assert deliverable_reads == []
    assert read_events(db_path) == []
