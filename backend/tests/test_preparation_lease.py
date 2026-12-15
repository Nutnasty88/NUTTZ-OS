import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from services import autonomous_worker, preparation_lease


MISSION_ID = 39001


@pytest.fixture
def lease_db(tmp_path, monkeypatch):
    db_path = tmp_path / "preparation-lease.db"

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
                progress INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE mission_tasks (
                id INTEGER PRIMARY KEY,
                mission_id INTEGER NOT NULL,
                position INTEGER NOT NULL DEFAULT 1,
                title TEXT NOT NULL DEFAULT '',
                execution_token TEXT,
                status TEXT NOT NULL DEFAULT 'Pending'
            );

            INSERT INTO missions (id, title, status)
            VALUES (39001, 'Preparation lease test', 'Pending');
            """
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(preparation_lease, "get_connection", get_connection)
    monkeypatch.setattr(autonomous_worker, "get_connection", get_connection)

    preparation_lease.ensure_preparation_lease_table()
    autonomous_worker.ensure_worker_lease_table()

    return get_connection


def insert_worker_lease(get_connection, expires_at):
    now = datetime.now(timezone.utc).isoformat()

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
                "active-worker-owner",
                now,
                now,
                expires_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_acquire_and_release_preparation_lease(lease_db):
    lease = preparation_lease.acquire_preparation_lease(MISSION_ID)

    assert lease["mission_id"] == MISSION_ID
    assert lease["owner_token"]

    assert preparation_lease.release_preparation_lease(
        MISSION_ID,
        lease["owner_token"],
    ) is True

    assert preparation_lease.release_preparation_lease(
        MISSION_ID,
        lease["owner_token"],
    ) is False


def test_second_active_preparation_lease_is_rejected(lease_db):
    first = preparation_lease.acquire_preparation_lease(MISSION_ID)

    with pytest.raises(RuntimeError, match="already has an active"):
        preparation_lease.acquire_preparation_lease(MISSION_ID)

    assert preparation_lease.release_preparation_lease(
        MISSION_ID,
        first["owner_token"],
    )


def test_active_worker_lease_blocks_preparation(lease_db):
    future = (
        datetime.now(timezone.utc) + timedelta(minutes=1)
    ).isoformat()
    insert_worker_lease(lease_db, future)

    with pytest.raises(RuntimeError, match="active worker lease"):
        preparation_lease.acquire_preparation_lease(MISSION_ID)


def test_expired_preparation_lease_can_be_reclaimed(lease_db):
    first = preparation_lease.acquire_preparation_lease(MISSION_ID)

    conn = lease_db()
    try:
        expired = (
            datetime.now(timezone.utc) - timedelta(seconds=5)
        ).isoformat()
        conn.execute(
            """
            UPDATE mission_preparation_leases
            SET expires_at=?
            WHERE mission_id=?
            """,
            (expired, MISSION_ID),
        )
        conn.commit()
    finally:
        conn.close()

    second = preparation_lease.acquire_preparation_lease(MISSION_ID)

    assert second["owner_token"] != first["owner_token"]


def test_assert_preparation_lease_rejects_wrong_owner(lease_db):
    preparation_lease.acquire_preparation_lease(MISSION_ID)

    conn = lease_db()
    try:
        with pytest.raises(RuntimeError, match="ownership was lost"):
            preparation_lease.assert_preparation_lease(
                conn,
                MISSION_ID,
                "wrong-owner",
            )
    finally:
        conn.close()


def test_renew_preparation_lease_extends_expiry(lease_db):
    lease = preparation_lease.acquire_preparation_lease(MISSION_ID)
    original_expiry = datetime.fromisoformat(lease["expires_at"])

    renewed = preparation_lease.renew_preparation_lease(
        MISSION_ID,
        lease["owner_token"],
        lease_seconds=120,
    )

    renewed_expiry = datetime.fromisoformat(renewed["expires_at"])
    assert renewed_expiry > original_expiry

    assert preparation_lease.release_preparation_lease(
        MISSION_ID,
        lease["owner_token"],
    )


def test_assert_no_active_preparation_lease_rejects_owner(lease_db):
    preparation_lease.acquire_preparation_lease(MISSION_ID)

    conn = lease_db()
    try:
        with pytest.raises(RuntimeError, match="currently being prepared"):
            preparation_lease.assert_no_active_preparation_lease(
                conn,
                MISSION_ID,
            )
    finally:
        conn.close()


def test_active_preparation_lease_blocks_worker_acquisition(lease_db):
    preparation = preparation_lease.acquire_preparation_lease(MISSION_ID)

    with pytest.raises(RuntimeError, match="currently being prepared"):
        autonomous_worker.acquire_worker_lease(MISSION_ID)

    assert preparation_lease.release_preparation_lease(
        MISSION_ID,
        preparation["owner_token"],
    )


def test_expired_owner_cannot_release_reclaimed_preparation_lease(
    lease_db,
):
    first = preparation_lease.acquire_preparation_lease(MISSION_ID)

    conn = lease_db()
    try:
        expired = (
            datetime.now(timezone.utc) - timedelta(seconds=5)
        ).isoformat()

        conn.execute(
            """
            UPDATE mission_preparation_leases
            SET expires_at=?
            WHERE mission_id=?
            """,
            (expired, MISSION_ID),
        )
        conn.commit()
    finally:
        conn.close()

    second = preparation_lease.acquire_preparation_lease(MISSION_ID)

    assert second["owner_token"] != first["owner_token"]

    # The previous owner must not release the replacement owner's lease.
    assert preparation_lease.release_preparation_lease(
        MISSION_ID,
        first["owner_token"],
    ) is False

    # Confirm the replacement owner's lease still exists.
    conn = lease_db()
    try:
        current = conn.execute(
            """
            SELECT owner_token
            FROM mission_preparation_leases
            WHERE mission_id=?
            """,
            (MISSION_ID,),
        ).fetchone()
    finally:
        conn.close()

    assert current["owner_token"] == second["owner_token"]

    # The current owner can release its own lease.
    assert preparation_lease.release_preparation_lease(
        MISSION_ID,
        second["owner_token"],
    ) is True



def test_heartbeat_start_failure_leaves_no_thread_to_join(monkeypatch):
    class FailedThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError("thread startup failed")

        def join(self, timeout=None):
            raise AssertionError("An unstarted thread must not be joined.")

    monkeypatch.setattr(preparation_lease.threading, "Thread", FailedThread)

    heartbeat = preparation_lease.PreparationLeaseHeartbeat(
        MISSION_ID,
        "owner-token",
    )

    with pytest.raises(RuntimeError, match="thread startup failed"):
        heartbeat.start()

    assert heartbeat._thread is None
    heartbeat.stop()


def test_heartbeat_reports_renewal_failure(lease_db, monkeypatch):
    attempted = threading.Event()

    def fail_renewal(mission_id, owner_token):
        attempted.set()
        raise RuntimeError("lease expired")

    monkeypatch.setattr(
        preparation_lease,
        "renew_preparation_lease",
        fail_renewal,
    )

    heartbeat = preparation_lease.PreparationLeaseHeartbeat(
        MISSION_ID,
        "owner-token",
        interval_seconds=0.01,
    )

    heartbeat.start()

    try:
        assert attempted.wait(timeout=1.0), "Heartbeat did not attempt renewal."

        heartbeat._thread.join(timeout=1.0)

        with pytest.raises(RuntimeError, match="heartbeat failed"):
            heartbeat.raise_if_lost()
    finally:
        heartbeat.stop()
