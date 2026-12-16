from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.database.database import get_connection
from app.services.events import log_event
from app.services.reporter import (
    create_deliverable,
    get_deliverable,
)
from services.executor import (
    _assert_terminal_worker_ownership,
    mark_mission_report_error,
    execute_next_task,
    finalize_mission_completion,
    get_tasks,
    require_mission_plan_approval,
)


def _log_worker_event(
    mission_id: int,
    event_type: str,
    message: str,
    worker_owner_token: str | None,
) -> None:
    """Write a worker event only while the supplied worker owns the mission."""
    if worker_owner_token is None:
        log_event(
            mission_id,
            "Autonomous Worker",
            event_type,
            message,
        )
        return

    conn = get_connection()

    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            _assert_terminal_worker_ownership(
                conn,
                mission_id,
                worker_owner_token,
            )

            conn.execute(
                """
                INSERT INTO mission_events (
                    mission_id,
                    agent,
                    event_type,
                    message
                )
                VALUES (?, 'Autonomous Worker', ?, ?)
                """,
                (mission_id, event_type, message),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


WORKER_LEASE_SECONDS = 30


def ensure_worker_lease_table() -> None:
    conn = get_connection()

    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mission_worker_leases (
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


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _lease_timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


def _return_mission_to_pending_if_owned(
    mission_id: int,
    owner_token: str,
) -> bool:
    """Return a safely stopped mission to Pending while its lease is owned."""
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            UPDATE missions
            SET status='Pending', updated_at=?
            WHERE id=?
              AND status='Running'
              AND EXISTS (
                  SELECT 1 FROM mission_worker_leases
                  WHERE mission_id=? AND owner_token=?
              )
              AND NOT EXISTS (
                  SELECT 1 FROM mission_tasks
                  WHERE mission_id=? AND status='Running'
              )
            """,
            (_timestamp(), mission_id, mission_id, owner_token, mission_id),
        )
        conn.commit()
        return cursor.rowcount == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def acquire_worker_lease(
    mission_id: int,
    lease_seconds: int = WORKER_LEASE_SECONDS,
) -> dict[str, Any]:
    from services.preparation_lease import (
        assert_no_active_preparation_lease,
        ensure_preparation_lease_table,
    )

    ensure_preparation_lease_table()
    ensure_worker_lease_table()

    owner_token = uuid.uuid4().hex
    now = _utc_now()
    expires_at = now + timedelta(seconds=lease_seconds)

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        assert_no_active_preparation_lease(conn, mission_id)

        existing = conn.execute(
            """
            SELECT
                mission_id,
                owner_token,
                acquired_at,
                heartbeat_at,
                expires_at
            FROM mission_worker_leases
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
                conn.rollback()

                raise RuntimeError(
                    f"Mission {mission_id} worker lease expiry "
                    "is invalid and worker ownership cannot "
                    "be safely acquired."
                ) from error

            if existing_expiry > now:
                conn.rollback()

                raise RuntimeError(
                    f"Mission {mission_id} already has an "
                    "active worker lease."
                )

            conn.execute(
                """
                DELETE FROM mission_worker_leases
                WHERE mission_id=?
                """,
                (mission_id,),
            )

        running_task = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                execution_token
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Running'
            ORDER BY position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if running_task is not None:
            conn.rollback()

            raise RuntimeError(
                f"Mission {mission_id} already has Running task "
                f"{running_task['position']} and cannot acquire "
                "Autonomous Worker ownership."
            )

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
                mission_id,
                owner_token,
                _lease_timestamp(now),
                _lease_timestamp(now),
                _lease_timestamp(expires_at),
            ),
        )

        conn.commit()

    finally:
        conn.close()

    return {
        "mission_id": mission_id,
        "owner_token": owner_token,
        "acquired_at": _lease_timestamp(now),
        "heartbeat_at": _lease_timestamp(now),
        "expires_at": _lease_timestamp(expires_at),
    }


def renew_worker_lease(
    mission_id: int,
    owner_token: str,
    lease_seconds: int = WORKER_LEASE_SECONDS,
) -> dict[str, Any]:
    """
    Renew an active worker lease owned by owner_token.

    Renewal fails if the lease is missing, expired, or belongs to
    another worker. This prevents a stale worker from resurrecting
    ownership after another process has taken over the mission.
    """
    ensure_worker_lease_table()

    now = _utc_now()
    expires_at = now + timedelta(seconds=lease_seconds)

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        lease = conn.execute(
            """
            SELECT
                mission_id,
                owner_token,
                acquired_at,
                heartbeat_at,
                expires_at
            FROM mission_worker_leases
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        if lease is None:
            conn.rollback()

            raise RuntimeError(
                f"Mission {mission_id} has no worker lease to renew."
            )

        if lease["owner_token"] != owner_token:
            conn.rollback()

            raise RuntimeError(
                f"Mission {mission_id} worker lease is owned "
                "by another worker."
            )

        try:
            current_expiry = datetime.fromisoformat(
                lease["expires_at"]
            )
        except (TypeError, ValueError) as error:
            conn.rollback()

            raise RuntimeError(
                f"Mission {mission_id} worker lease expiry "
                "is invalid and worker ownership cannot "
                "be safely renewed."
            ) from error

        if current_expiry <= now:
            conn.rollback()

            raise RuntimeError(
                f"Mission {mission_id} worker lease has expired."
            )

        cursor = conn.execute(
            """
            UPDATE mission_worker_leases
            SET
                heartbeat_at=?,
                expires_at=?
            WHERE mission_id=?
              AND owner_token=?
            """,
            (
                _lease_timestamp(now),
                _lease_timestamp(expires_at),
                mission_id,
                owner_token,
            ),
        )

        if cursor.rowcount != 1:
            conn.rollback()

            raise RuntimeError(
                f"Mission {mission_id} worker lease changed "
                "before heartbeat renewal completed."
            )

        conn.commit()

    finally:
        conn.close()

    return {
        "mission_id": mission_id,
        "owner_token": owner_token,
        "acquired_at": lease["acquired_at"],
        "heartbeat_at": _lease_timestamp(now),
        "expires_at": _lease_timestamp(expires_at),
    }


def release_worker_lease(
    mission_id: int,
    owner_token: str,
) -> bool:
    ensure_worker_lease_table()

    conn = get_connection()

    try:
        cursor = conn.execute(
            """
            DELETE FROM mission_worker_leases
            WHERE mission_id=?
              AND owner_token=?
            """,
            (
                mission_id,
                owner_token,
            ),
        )

        conn.commit()

        return cursor.rowcount == 1

    finally:
        conn.close()


def get_worker_lease(
    mission_id: int,
) -> dict[str, Any] | None:
    """
    Return the persisted worker lease for a mission.

    This is read-only observability state. The owner token is not
    exposed because callers only need ownership/liveness metadata.
    """
    ensure_worker_lease_table()

    conn = get_connection()

    try:
        lease = conn.execute(
            """
            SELECT
                mission_id,
                acquired_at,
                heartbeat_at,
                expires_at
            FROM mission_worker_leases
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

    finally:
        conn.close()

    if lease is None:
        return None

    now = _utc_now()

    try:
        expires_at = datetime.fromisoformat(
            lease["expires_at"]
        )
        active = expires_at > now
        valid = True
        error = ""
    except (TypeError, ValueError):
        active = False
        valid = False
        error = "invalid_worker_lease_expiry"

    return {
        "mission_id": lease["mission_id"],
        "active": active,
        "valid": valid,
        "error": error,
        "acquired_at": lease["acquired_at"],
        "heartbeat_at": lease["heartbeat_at"],
        "expires_at": lease["expires_at"],
    }


_state_lock = threading.RLock()
_stop_event = threading.Event()
_worker_thread: threading.Thread | None = None

_worker_state: dict[str, Any] = {
    "status": "Idle",
    "mission_id": None,
    "current_task_id": None,
    "total_tasks": 0,
    "completed_tasks": 0,
    "last_message": "Autonomous Worker is idle.",
    "last_error": "",
    "started_at": None,
    "updated_at": None,
}


def _timestamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _update_state(**changes: Any) -> None:
    with _state_lock:
        _worker_state.update(changes)
        _worker_state["updated_at"] = _timestamp()


def _snapshot() -> dict[str, Any]:
    with _state_lock:
        result = dict(_worker_state)
        result["thread_alive"] = bool(
            _worker_thread and _worker_thread.is_alive()
        )
        result["stop_requested"] = _stop_event.is_set()
        return result


def _stop_for_replan_advisory(
    execution: dict[str, Any],
    *,
    total_tasks: int,
    completed_tasks: int,
) -> bool:
    """
    Stop autonomous execution when verified evidence recommends replanning.

    This is advisory only. The worker does not call Planner, mutate the
    mission plan, invalidate approval, or apply a replacement plan.
    """

    advisory = execution.get("replan_advisory")

    if not isinstance(advisory, dict):
        return False

    if advisory.get("recommended") is not True:
        return False

    reason = str(advisory.get("reason") or "").strip()

    if reason:
        message = (
            "Autonomous Worker stopped because verified evidence "
            f"requires plan review: {reason}"
        )
    else:
        message = (
            "Autonomous Worker stopped because verified evidence "
            "requires plan review."
        )

    _update_state(
        status="Replan Required",
        current_task_id=None,
        total_tasks=total_tasks,
        completed_tasks=completed_tasks,
        last_error="",
        last_message=message,
    )

    return True


def _count_tasks(tasks: list[dict[str, Any]]) -> tuple[int, int]:
    total = len(tasks)
    completed = sum(
        1 for task in tasks if task.get("status") == "Completed"
    )
    return total, completed


def _complete_mission(
    mission_id: int,
    worker_owner_token: str | None = None,
) -> None:
    """Finalize a verified mission and generate its deliverable."""

    _log_worker_event(
        mission_id,
        "reporting",
        "All verified tasks completed. Reporter is generating the final deliverable.",
        worker_owner_token,
    )

    deliverable = get_deliverable(mission_id)

    if not (
        deliverable
        and deliverable.get("status") == "Ready"
        and deliverable.get("content", "").strip()
    ):
        try:
            deliverable = create_deliverable(
                mission_id,
                worker_owner_token=worker_owner_token,
            )
        except Exception as error:
            mark_mission_report_error(
                mission_id,
                worker_owner_token=worker_owner_token,
            )

            try:
                _log_worker_event(
                    mission_id,
                    "error",
                    (
                        "All mission tasks completed, but final deliverable "
                        f"generation failed: {error}"
                    ),
                    worker_owner_token,
                )
            except Exception:
                pass

            raise RuntimeError(
                "Mission tasks completed successfully, but Reporter "
                f"failed to create the final deliverable: {error}"
            ) from error

    if not deliverable:
        raise RuntimeError(
            "Reporter returned no final deliverable."
        )

    finalize_mission_completion(
        mission_id,
        worker_owner_token=worker_owner_token,
    )

    try:
        _log_worker_event(
            mission_id,
            "completed",
            (
                "All verified mission tasks completed and the final "
                "Reporter deliverable was created."
            ),
            worker_owner_token,
        )
    except Exception:
        pass


def _run_worker(
    mission_id: int,
    delay_seconds: float,
    owner_token: str,
) -> None:
    global _worker_thread

    heartbeat_stop = threading.Event()
    lease_lost = threading.Event()

    def heartbeat_worker_lease() -> None:
        interval = max(
            1.0,
            WORKER_LEASE_SECONDS / 3,
        )

        while not heartbeat_stop.wait(interval):
            try:
                renewed = renew_worker_lease(
                    mission_id,
                    owner_token,
                )
            except Exception:
                renewed = False

            if not renewed:
                lease_lost.set()
                return

    heartbeat_thread = None
    return_to_pending = False

    try:
        # Enforce approval at the internal execution boundary.
        require_mission_plan_approval(mission_id)

        heartbeat_thread = threading.Thread(
            target=heartbeat_worker_lease,
            name=f"nuttz-worker-lease-{mission_id}",
            daemon=True,
        )
        heartbeat_thread.start()

        while not _stop_event.is_set():
            if lease_lost.is_set():
                raise RuntimeError(
                    "Autonomous Worker lost its mission lease."
                )
            tasks = get_tasks(mission_id)
            total, completed = _count_tasks(tasks)

            from services.executor import (
                detect_pending_replan_need,
                acknowledge_applied_replan_evidence,
            )

            advisory = acknowledge_applied_replan_evidence(
                mission_id,
                detect_pending_replan_need(tasks),
            )

            if _stop_for_replan_advisory(
                {"replan_advisory": advisory},
                total_tasks=total,
                completed_tasks=completed,
            ):
                return

            pending_tasks = [
                task
                for task in tasks
                if task.get("status") == "Pending"
            ]
            blocked_tasks = [
                task
                for task in tasks
                if task.get("status") == "Blocked"
            ]

            _update_state(
                total_tasks=total,
                completed_tasks=completed,
            )

            if not tasks:
                _update_state(
                    status="Error",
                    last_error="No tasks exist for this mission.",
                    last_message="The worker stopped because no tasks exist.",
                )
                return

            if blocked_tasks:
                blocked_task = blocked_tasks[0]

                _update_state(
                    status="Blocked",
                    current_task_id=blocked_task["id"],
                    last_error="",
                    last_message=(
                        f'Task {blocked_task["position"]} requires '
                        "verified evidence before the mission can continue."
                    ),
                )
                return

            if not pending_tasks:
                if completed == total:
                    _complete_mission(
                        mission_id,
                        worker_owner_token=owner_token,
                    )

                    _update_state(
                        status="Completed",
                        current_task_id=None,
                        completed_tasks=completed,
                        last_message="All mission tasks are complete.",
                    )
                else:
                    _update_state(
                        status="Error",
                        current_task_id=None,
                        last_error=(
                            "No pending tasks remain, but some tasks "
                            "are not completed."
                        ),
                        last_message="The worker could not continue.",
                    )
                return

            next_task = pending_tasks[0]

            _update_state(
                status="Running",
                current_task_id=next_task["id"],
                last_message=(
                    f'Executing task {next_task["position"]}: '
                    f'{next_task["title"]}'
                ),
                last_error="",
            )

            execution = execute_next_task(
                mission_id,
                worker_owner_token=owner_token,
            )

            if lease_lost.is_set():
                raise RuntimeError(
                    "Autonomous Worker lost its mission lease "
                    "while executing the current task."
                )

            if execution.get("status") == "Blocked":
                refreshed_tasks = get_tasks(mission_id)
                refreshed_total, refreshed_completed = _count_tasks(
                    refreshed_tasks
                )

                _update_state(
                    status="Blocked",
                    total_tasks=refreshed_total,
                    completed_tasks=refreshed_completed,
                    current_task_id=execution.get("task_id"),
                    last_error="",
                    last_message=(
                        f'Task {execution.get("position")} requires '
                        "verified evidence before the mission can continue."
                    ),
                )
                return

            refreshed_tasks = get_tasks(mission_id)
            refreshed_total, refreshed_completed = _count_tasks(
                refreshed_tasks
            )

            if _stop_for_replan_advisory(
                execution,
                total_tasks=refreshed_total,
                completed_tasks=refreshed_completed,
            ):
                return

            _update_state(
                total_tasks=refreshed_total,
                completed_tasks=refreshed_completed,
                current_task_id=None,
                last_message=(
                    f'Task {next_task["position"]} completed: '
                    f'{next_task["title"]}'
                ),
            )

            if _stop_event.wait(delay_seconds):
                _update_state(
                    status="Paused",
                    current_task_id=None,
                    last_message=(
                        "Autonomous Worker paused after the current task."
                    ),
                )
                return_to_pending = True
                return

    except Exception as error:
        _update_state(
            status="Error",
            current_task_id=None,
            last_error=str(error),
            last_message="Autonomous Worker encountered an error.",
        )

    finally:
        heartbeat_stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=2.0)

        with _state_lock:
            if _worker_state["status"] == "Stopping":
                _worker_state["status"] = "Paused"
                _worker_state["last_message"] = (
                    "Autonomous Worker is paused."
                )
                _worker_state["updated_at"] = _timestamp()
                return_to_pending = True

        cleanup_errors = []

        if return_to_pending:
            try:
                returned_to_pending = _return_mission_to_pending_if_owned(
                    mission_id,
                    owner_token,
                )
                if not returned_to_pending:
                    cleanup_errors.append(
                        "Mission could not be returned to Pending; "
                        "ownership or task-state checks failed."
                    )
            except Exception as error:
                cleanup_errors.append(
                    "Returning mission to Pending failed: "
                    f"{type(error).__name__}: {error}"
                )

        try:
            released = release_worker_lease(
                mission_id,
                owner_token,
            )
            if not released:
                cleanup_errors.append(
                    "Worker lease could not be released; "
                    "lease ownership may have changed."
                )
        except Exception as error:
            cleanup_errors.append(
                "Releasing worker lease failed: "
                f"{type(error).__name__}: {error}"
            )

        if cleanup_errors:
            cleanup_detail = "Worker cleanup failed: " + "; ".join(
                cleanup_errors
            )

            with _state_lock:
                original_error = str(
                    _worker_state.get("last_error") or ""
                ).strip()

                _worker_state["status"] = "Error"
                _worker_state["current_task_id"] = None
                _worker_state["last_error"] = (
                    f"{original_error}; {cleanup_detail}"
                    if original_error
                    else cleanup_detail
                )
                _worker_state["last_message"] = (
                    "Autonomous Worker encountered a cleanup failure."
                )
                _worker_state["updated_at"] = _timestamp()

        with _state_lock:
            if _worker_state["status"] == "Stopping":
                _worker_state["status"] = "Paused"
                _worker_state["last_message"] = (
                    "Autonomous Worker is paused."
                )
                _worker_state["updated_at"] = _timestamp()

            _worker_thread = None


def start_worker(
    mission_id: int,
    delay_seconds: float = 2.0,
) -> dict[str, Any]:
    global _worker_thread

    delay_seconds = max(float(delay_seconds), 0.5)

    with _state_lock:
        if _worker_thread and _worker_thread.is_alive():
            raise RuntimeError(
                "An Autonomous Worker is already running."
            )

    tasks = get_tasks(mission_id)

    if not tasks:
        raise ValueError(
            "This mission has no tasks. Run or synchronize it first."
        )

    require_mission_plan_approval(mission_id)

    from services.executor import (
        detect_pending_replan_need,
        acknowledge_applied_replan_evidence,
    )

    advisory = acknowledge_applied_replan_evidence(
        mission_id,
        detect_pending_replan_need(tasks),
    )

    if advisory.get("recommended") is True:
        raise RuntimeError(
            "Mission requires replan review before worker startup: "
            + str(advisory.get("reason") or "verified evidence")
        )

    total, completed = _count_tasks(tasks)
    pending = [
        task for task in tasks if task.get("status") == "Pending"
    ]
    blocked = [
        task for task in tasks if task.get("status") == "Blocked"
    ]

    if blocked:
        blocked_task = blocked[0]

        _update_state(
            status="Blocked",
            mission_id=mission_id,
            current_task_id=blocked_task["id"],
            total_tasks=total,
            completed_tasks=completed,
            last_message=(
                f'Task {blocked_task["position"]} requires verified '
                "evidence before the mission can continue."
            ),
            last_error="",
        )
        return _snapshot()

    if not pending:
        if completed == total:
            try:
                _complete_mission(mission_id)
            except Exception as error:
                _update_state(
                    status="Report Error",
                    mission_id=mission_id,
                    current_task_id=None,
                    total_tasks=total,
                    completed_tasks=completed,
                    last_message=(
                        "All mission tasks are complete, but final "
                        "deliverable generation failed."
                    ),
                    last_error=str(error),
                )
                return _snapshot()

            _update_state(
                status="Completed",
                mission_id=mission_id,
                current_task_id=None,
                total_tasks=total,
                completed_tasks=completed,
                last_message=(
                    "All mission tasks and the final deliverable "
                    "are complete."
                ),
                last_error="",
            )
        else:
            _update_state(
                status="Idle",
                mission_id=mission_id,
                current_task_id=None,
                total_tasks=total,
                completed_tasks=completed,
                last_message="No pending tasks remain.",
                last_error="",
            )

        return _snapshot()

    lease = acquire_worker_lease(mission_id)
    owner_token = lease["owner_token"]

    _stop_event.clear()

    _update_state(
        status="Running",
        mission_id=mission_id,
        current_task_id=None,
        total_tasks=total,
        completed_tasks=completed,
        last_message="Autonomous Worker is starting.",
        last_error="",
        started_at=_timestamp(),
    )

    try:
        _worker_thread = threading.Thread(
            target=_run_worker,
            args=(
                mission_id,
                delay_seconds,
                owner_token,
            ),
            name=f"nuttz-worker-mission-{mission_id}",
            daemon=True,
        )
        _worker_thread.start()

    except Exception:
        release_worker_lease(
            mission_id,
            owner_token,
        )
        raise

    return _snapshot()


def pause_worker() -> dict[str, Any]:
    with _state_lock:
        if not (_worker_thread and _worker_thread.is_alive()):
            return _snapshot()

        _stop_event.set()
        _worker_state["status"] = "Stopping"
        _worker_state["last_message"] = (
            "Pause requested. The current task will finish first."
        )
        _worker_state["updated_at"] = _timestamp()

    return _snapshot()


def get_worker_status() -> dict[str, Any]:
    return _snapshot()
