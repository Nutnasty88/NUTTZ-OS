from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.database.database import get_connection


PREPARATION_LEASE_SECONDS = 60


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


def ensure_preparation_lease_table() -> None:
    conn = get_connection()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mission_preparation_leases (
                mission_id INTEGER PRIMARY KEY,
                owner_token TEXT NOT NULL,
                acquired_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY (mission_id)
                    REFERENCES missions(id)
                    ON DELETE CASCADE
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def acquire_preparation_lease(
    mission_id: int,
    lease_seconds: int = PREPARATION_LEASE_SECONDS,
) -> dict[str, Any]:
    ensure_preparation_lease_table()

    from services.autonomous_worker import ensure_worker_lease_table

    ensure_worker_lease_table()

    owner_token = uuid.uuid4().hex
    now = _utc_now()
    expires_at = now + timedelta(seconds=lease_seconds)

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")

        worker = conn.execute(
            """
            SELECT expires_at
            FROM mission_worker_leases
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        if worker is not None:
            try:
                worker_expiry = datetime.fromisoformat(
                    worker["expires_at"]
                )
            except (TypeError, ValueError) as error:
                raise RuntimeError(
                    f"Mission {mission_id} worker lease expiry is invalid."
                ) from error

            if worker_expiry > now:
                raise RuntimeError(
                    f"Mission {mission_id} has an active worker lease."
                )

        existing = conn.execute(
            """
            SELECT owner_token, expires_at
            FROM mission_preparation_leases
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        if existing is not None:
            try:
                existing_expiry = datetime.fromisoformat(
                    existing["expires_at"]
                )
            except (TypeError, ValueError) as error:
                raise RuntimeError(
                    f"Mission {mission_id} preparation lease expiry "
                    "is invalid."
                ) from error

            if existing_expiry > now:
                raise RuntimeError(
                    f"Mission {mission_id} already has an active "
                    "preparation lease."
                )

            conn.execute(
                """
                DELETE FROM mission_preparation_leases
                WHERE mission_id=?
                """,
                (mission_id,),
            )

        conn.execute(
            """
            INSERT INTO mission_preparation_leases (
                mission_id,
                owner_token,
                acquired_at,
                heartbeat_at,
                expires_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                mission_id,
                owner_token,
                _timestamp(now),
                _timestamp(now),
                _timestamp(expires_at),
            ),
        )
        conn.commit()

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "mission_id": mission_id,
        "owner_token": owner_token,
        "acquired_at": _timestamp(now),
        "heartbeat_at": _timestamp(now),
        "expires_at": _timestamp(expires_at),
    }


def assert_preparation_lease(
    conn: Any,
    mission_id: int,
    owner_token: str,
) -> None:
    lease = conn.execute(
        """
        SELECT owner_token, expires_at
        FROM mission_preparation_leases
        WHERE mission_id=?
        """,
        (mission_id,),
    ).fetchone()

    if lease is None:
        raise RuntimeError(
            f"Mission {mission_id} preparation ownership was lost."
        )

    try:
        expires_at = datetime.fromisoformat(lease["expires_at"])
    except (TypeError, ValueError) as error:
        raise RuntimeError(
            f"Mission {mission_id} preparation lease expiry is invalid."
        ) from error

    if (
        lease["owner_token"] != owner_token
        or expires_at <= _utc_now()
    ):
        raise RuntimeError(
            f"Mission {mission_id} preparation ownership was lost."
        )


def assert_no_active_preparation_lease(
    conn: Any,
    mission_id: int,
) -> None:
    lease = conn.execute(
        """
        SELECT expires_at
        FROM mission_preparation_leases
        WHERE mission_id=?
        """,
        (mission_id,),
    ).fetchone()

    if lease is None:
        return

    try:
        expires_at = datetime.fromisoformat(lease["expires_at"])
    except (TypeError, ValueError) as error:
        raise RuntimeError(
            f"Mission {mission_id} preparation lease expiry is invalid."
        ) from error

    if expires_at > _utc_now():
        raise RuntimeError(
            f"Mission {mission_id} is currently being prepared."
        )

    conn.execute(
        """
        DELETE FROM mission_preparation_leases
        WHERE mission_id=?
        """,
        (mission_id,),
    )


def renew_preparation_lease(
    mission_id: int,
    owner_token: str,
    lease_seconds: int = PREPARATION_LEASE_SECONDS,
) -> dict[str, Any]:
    ensure_preparation_lease_table()

    now = _utc_now()
    expires_at = now + timedelta(seconds=lease_seconds)

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        assert_preparation_lease(conn, mission_id, owner_token)

        conn.execute(
            """
            UPDATE mission_preparation_leases
            SET heartbeat_at=?, expires_at=?
            WHERE mission_id=? AND owner_token=?
            """,
            (
                _timestamp(now),
                _timestamp(expires_at),
                mission_id,
                owner_token,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "mission_id": mission_id,
        "owner_token": owner_token,
        "heartbeat_at": _timestamp(now),
        "expires_at": _timestamp(expires_at),
    }


def release_preparation_lease(
    mission_id: int,
    owner_token: str,
) -> bool:
    ensure_preparation_lease_table()

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            DELETE FROM mission_preparation_leases
            WHERE mission_id=? AND owner_token=?
            """,
            (mission_id, owner_token),
        )
        conn.commit()
        return cursor.rowcount == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()



class PreparationLeaseHeartbeat:
    """Keep a preparation lease alive during long-running pipeline stages."""

    def __init__(
        self,
        mission_id: int,
        owner_token: str,
        interval_seconds: float = 10.0,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("Heartbeat interval must be positive.")

        self.mission_id = mission_id
        self.owner_token = owner_token
        self.interval_seconds = interval_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: Exception | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("Preparation heartbeat already started.")

        thread = threading.Thread(
            target=self._run,
            name=f"preparation-heartbeat-{self.mission_id}",
            daemon=True,
        )
        thread.start()
        self._thread = thread

    def _run(self) -> None:
        while not self._stop_event.wait(self.interval_seconds):
            try:
                renew_preparation_lease(
                    self.mission_id,
                    self.owner_token,
                )
            except Exception as error:
                with self._lock:
                    self._error = error
                self._stop_event.set()
                return

    def raise_if_lost(self) -> None:
        with self._lock:
            error = self._error

        if error is not None:
            raise RuntimeError(
                f"Mission {self.mission_id} preparation heartbeat failed: "
                f"{error}"
            ) from error

        if self._stop_event.is_set() and self._thread is not None:
            if not self._thread.is_alive():
                with self._lock:
                    error = self._error
                if error is not None:
                    raise RuntimeError(
                        f"Mission {self.mission_id} preparation ownership "
                        f"was lost: {error}"
                    ) from error

    def stop(self) -> None:
        self._stop_event.set()

        if self._thread is not None:
            self._thread.join(
                timeout=max(1.0, self.interval_seconds + 1.0)
            )
