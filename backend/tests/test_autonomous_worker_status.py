import sqlite3

from services import autonomous_worker


def setup_status_db(tmp_path, monkeypatch):
    db_path = tmp_path / "worker_status_test.db"

    def get_connection():
        return sqlite3.connect(str(db_path))

    monkeypatch.setattr(
        autonomous_worker,
        "get_connection",
        get_connection,
    )

    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE missions (
            id INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            progress INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT
        );

        CREATE TABLE mission_tasks (
            id INTEGER PRIMARY KEY,
            mission_id INTEGER NOT NULL,
            status TEXT NOT NULL
        );

        CREATE TABLE mission_worker_leases (
            mission_id INTEGER PRIMARY KEY,
            owner_token TEXT NOT NULL
        );

        INSERT INTO missions (id, status, progress)
        VALUES (17601, 'Running', 65);

        INSERT INTO mission_worker_leases (mission_id, owner_token)
        VALUES (17601, 'worker-status-test-owner');
    """)
    conn.commit()
    conn.close()
    return db_path


def read_mission(db_path):
    conn = sqlite3.connect(str(db_path))
    result = conn.execute(
        "SELECT status, progress FROM missions WHERE id=17601"
    ).fetchone()
    conn.close()
    return result


def test_owned_safe_mission_returns_to_pending(tmp_path, monkeypatch):
    db_path = setup_status_db(tmp_path, monkeypatch)

    result = autonomous_worker._return_mission_to_pending_if_owned(
        17601,
        "worker-status-test-owner",
    )

    assert result is True
    assert read_mission(db_path) == ("Pending", 65)


def test_running_task_blocks_pending_transition(tmp_path, monkeypatch):
    db_path = setup_status_db(tmp_path, monkeypatch)

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO mission_tasks (mission_id, status) VALUES (17601, 'Running')"
    )
    conn.commit()
    conn.close()

    result = autonomous_worker._return_mission_to_pending_if_owned(
        17601,
        "worker-status-test-owner",
    )

    assert result is False
    assert read_mission(db_path) == ("Running", 65)


def test_wrong_lease_owner_blocks_pending_transition(tmp_path, monkeypatch):
    db_path = setup_status_db(tmp_path, monkeypatch)

    result = autonomous_worker._return_mission_to_pending_if_owned(
        17601,
        "wrong-owner",
    )

    assert result is False
    assert read_mission(db_path) == ("Running", 65)


def test_non_running_mission_status_is_preserved(tmp_path, monkeypatch):
    db_path = setup_status_db(tmp_path, monkeypatch)

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE missions SET status='Blocked' WHERE id=17601"
    )
    conn.commit()
    conn.close()

    result = autonomous_worker._return_mission_to_pending_if_owned(
        17601,
        "worker-status-test-owner",
    )

    assert result is False
    assert read_mission(db_path) == ("Blocked", 65)
