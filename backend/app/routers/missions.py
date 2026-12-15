from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.database.database import get_connection
from app.services.events import log_event
from services.executor import (
    approve_mission_plan,
    acknowledge_applied_replan_evidence,
    detect_pending_replan_need,
    execute_next_task,
    finalize_mission_completion,
    get_mission_approval_status,
    get_mission_replan_history,
    get_repair_history,
    invalidate_mission_plan_approval,
    get_tasks,
    interrupt_orphaned_running_task,
    preview_pending_replan,
    replan_pending_tasks,
    reset_blocked_task,
    reset_error_task,
    reset_interrupted_task,
    revise_pending_task,
    rollback_interrupted_task_reset,
    sync_tasks,
    validate_plan_tasks,
)
from services.planner import (
    create_plan,
    get_plan,
    propose_replan,
)
from app.services.researcher import get_research_report, research
from app.services.reporter import create_deliverable, get_deliverable
from services.autonomous_worker import (
    acquire_worker_lease,
    get_worker_lease,
    get_worker_status,
    pause_worker,
    release_worker_lease,
    start_worker,
)
from services.preparation_lease import (
    PreparationLeaseHeartbeat,
    acquire_preparation_lease,
    assert_preparation_lease,
    release_preparation_lease,
)
from services.workspace_executor import (
    WorkspaceExecutionError,
    launch_verified_project,
)

from services.workspace_manager import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspacePathError,
    get_workspace,
    list_workspace_files,
    read_workspace_file,
)


router = APIRouter(
    prefix="/api/missions",
    tags=["missions"],
)


class MissionCreate(BaseModel):
    title: str
    assigned_agent: str
    priority: str


class MissionPlanRevision(BaseModel):
    feedback: str


class MissionReplanProposal(BaseModel):
    completed_work: str = ""
    triggering_evidence: str = ""
    reason: str = ""


class MissionReplanPreview(BaseModel):
    replacement_plan: str


class MissionReplanApply(BaseModel):
    replacement_plan: str
    state_fingerprint: str
    proposal_fingerprint: str
    reason: str = ""
    triggering_evidence: str = ""


class PendingTaskRevision(BaseModel):
    title: str
    instructions: str


@router.get("/")
def get_missions():
    conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT
                id,
                title,
                status,
                progress,
                assigned_agent,
                priority
            FROM missions
            ORDER BY id DESC
            """
        ).fetchall()
    finally:
        conn.close()

    return [
        {
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "progress": row["progress"],
            "agent": row["assigned_agent"],
            "priority": row["priority"],
        }
        for row in rows
    ]


@router.get("/{mission_id}")
def get_mission(mission_id: int):
    conn = get_connection()

    try:
        row = conn.execute(
            """
            SELECT
                id,
                title,
                status,
                progress,
                assigned_agent,
                priority
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"Mission {mission_id} was not found.",
        )

    return {
        "id": row["id"],
        "title": row["title"],
        "status": row["status"],
        "progress": row["progress"],
        "agent": row["assigned_agent"],
        "priority": row["priority"],
    }


@router.post("/")
def create_mission(mission: MissionCreate):
    conn = get_connection()

    try:
        cursor = conn.execute(
            """
            INSERT INTO missions
                (title, status, assigned_agent, priority)
            VALUES
                (?, ?, ?, ?)
            """,
            (
                mission.title,
                "Pending",
                mission.assigned_agent,
                mission.priority,
            ),
        )

        mission_id = cursor.lastrowid
        conn.commit()
    finally:
        conn.close()

    return {
        "success": True,
        "mission_id": mission_id,
        "message": "Mission created",
    }


@router.post("/{mission_id}/run")
def run_mission(mission_id: int):
    # Initial read preserves the existing 404 and Evidence Gate responses.
    conn = get_connection()
    try:
        mission = conn.execute(
            """
            SELECT id, title, status
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise HTTPException(
                status_code=404,
                detail=f"Mission {mission_id} was not found.",
            )

        if mission["status"] == "Blocked":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Mission {mission_id} is blocked by the Evidence Gate. "
                    "Resolve or explicitly reset the blocked task before "
                    "running the mission again."
                ),
            )

        mission_title = mission["title"]
    finally:
        conn.close()

    # Acquire ownership before changing mission state or starting agents.
    try:
        lease = acquire_preparation_lease(mission_id)
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    owner_token = lease["owner_token"]
    heartbeat = PreparationLeaseHeartbeat(
        mission_id,
        owner_token,
    )
    def set_owned_status(status: str, progress: int) -> None:
        heartbeat.raise_if_lost()

        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            assert_preparation_lease(
                conn,
                mission_id,
                owner_token,
            )
            conn.execute(
                """
                UPDATE missions
                SET
                    status=?,
                    progress=?,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (status, progress, mission_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def fail_mission_stage(stage: str, error: Exception) -> None:
        try:
            set_owned_status("Error", 0)
        except Exception as ownership_error:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Mission {mission_id} preparation ownership was lost. "
                    "The mission status was not overwritten."
                ),
            ) from ownership_error

        raise HTTPException(
            status_code=500,
            detail=f"{stage} failed: {error}",
        ) from error

    try:
        heartbeat.start()

        # Recheck status after acquiring the lease. A concurrent request
        # may have changed it between the initial read and acquisition.
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            assert_preparation_lease(
                conn,
                mission_id,
                owner_token,
            )

            current = conn.execute(
                "SELECT status FROM missions WHERE id=?",
                (mission_id,),
            ).fetchone()

            if current is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Mission {mission_id} was not found.",
                )

            if current["status"] == "Blocked":
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Mission {mission_id} is blocked by the Evidence "
                        "Gate. Resolve or explicitly reset the blocked "
                        "task before running the mission again."
                    ),
                )

            conn.execute(
                """
                UPDATE missions
                SET
                    status='Running',
                    progress=10,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (mission_id,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        heartbeat.raise_if_lost()

        try:
            planner_result = create_plan(
                mission_id,
                preparation_owner_token=owner_token,
            )
        except Exception as error:
            fail_mission_stage("Planner Agent", error)

        heartbeat.raise_if_lost()

        mission_plan = (
            planner_result.get("plan")
            if isinstance(planner_result, dict)
            else None
        )
        if not isinstance(mission_plan, str) or not mission_plan.strip():
            fail_mission_stage(
                "Planner Agent",
                ValueError("Planner returned an empty or invalid plan."),
            )

        try:
            validate_plan_tasks(mission_plan)
        except Exception as error:
            fail_mission_stage("Planner Agent", error)

        heartbeat.raise_if_lost()

        try:
            research_result = research(
                mission_id,
                mission_title,
                mission_plan=mission_plan,
                preparation_owner_token=owner_token,
            )
        except Exception as error:
            fail_mission_stage("Researcher Agent", error)

        heartbeat.raise_if_lost()

        try:
            tasks = sync_tasks(
                mission_id,
                mission_plan,
                preparation_owner_token=owner_token,
            )
        except Exception as error:
            fail_mission_stage(
                "Executor task synchronization",
                error,
            )

        heartbeat.raise_if_lost()
        set_owned_status("Pending", 20)

        return {
            "success": True,
            "message": (
                f"Mission {mission_id} is ready for review and approval."
            ),
            "planner": planner_result,
            "research": research_result,
            "tasks": tasks,
        }

    finally:
        try:
            heartbeat.stop()
        finally:
            release_preparation_lease(mission_id, owner_token)


@router.get("/{mission_id}/replan/advisory")
def mission_replan_advisory(mission_id: int):
    """
    Return a deterministic replan advisory from persisted task evidence.

    This endpoint does not call Planner or modify mission state.
    """
    conn = get_connection()

    try:
        mission = conn.execute(
            "SELECT id FROM missions WHERE id=?",
            (mission_id,),
        ).fetchone()
    finally:
        conn.close()

    if mission is None:
        raise HTTPException(
            status_code=404,
            detail=f"Mission {mission_id} was not found.",
        )

    try:
        advisory = detect_pending_replan_need(
            get_tasks(mission_id)
        )

        advisory = acknowledge_applied_replan_evidence(
            mission_id,
            advisory,
        )

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Mission replan advisory failed: {error}",
        ) from error

    return {
        "success": True,
        "mission_id": mission_id,
        "advisory": advisory,
    }


@router.get("/{mission_id}/replan/history")
def mission_replan_history(
    mission_id: int,
):
    try:
        history = get_mission_replan_history(
            mission_id
        )

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=(
                "Mission replan history retrieval failed: "
                f"{error}"
            ),
        ) from error

    return {
        "success": True,
        "mission_id": mission_id,
        "history": history,
    }


@router.post("/{mission_id}/replan/propose")
def propose_mission_replan(
    mission_id: int,
    request: MissionReplanProposal,
):
    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot propose mission replanning while an "
                "Autonomous Worker is active."
            ),
        )

    lease = get_worker_lease(mission_id)

    if lease and lease.get("valid") is False:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot propose mission replanning with invalid "
                "worker lease metadata."
            ),
        )

    if lease and lease.get("active"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has an active worker lease."
            ),
        )

    completed_work = request.completed_work.strip()
    triggering_evidence = request.triggering_evidence.strip()
    reason = request.reason.strip()

    try:
        proposal = propose_replan(
            mission_id,
            completed_work=completed_work,
            triggering_evidence=triggering_evidence,
            reason=reason,
        )

        replacement_plan = str(
            proposal.get("replacement_plan", "")
        ).strip()

        if not replacement_plan:
            raise RuntimeError(
                "Planner returned an empty replacement plan."
            )

        preview = preview_pending_replan(
            mission_id,
            replacement_plan,
        )

    except ValueError as error:
        message = str(error)

        raise HTTPException(
            status_code=(
                404
                if "was not found" in message
                else 400
            ),
            detail=message,
        ) from error

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Mission replan proposal failed: {error}",
        ) from error

    return {
        "success": True,
        "message": (
            "Mission replan proposal generated and validated. "
            "No mission state was changed."
        ),
        "proposal": proposal,
        "preview": preview,
    }


@router.post("/{mission_id}/replan/preview")
def preview_mission_replan(
    mission_id: int,
    request: MissionReplanPreview,
):
    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot preview mission replanning while an "
                "Autonomous Worker is active."
            ),
        )

    lease = get_worker_lease(mission_id)

    if lease and lease.get("valid") is False:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot preview mission replanning with invalid "
                "worker lease metadata."
            ),
        )

    if lease and lease.get("active"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has an active worker lease."
            ),
        )

    replacement_plan = request.replacement_plan.strip()

    if not replacement_plan:
        raise HTTPException(
            status_code=400,
            detail="Replacement mission plan cannot be empty.",
        )

    try:
        preview = preview_pending_replan(
            mission_id,
            replacement_plan,
        )
    except ValueError as error:
        message = str(error)

        raise HTTPException(
            status_code=(
                404
                if "was not found" in message
                else 400
            ),
            detail=message,
        ) from error
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Mission replan preview failed: {error}",
        ) from error

    return {
        "success": True,
        "message": (
            "Mission replan preview generated. "
            "No mission state was changed."
        ),
        "preview": preview,
    }


@router.post("/{mission_id}/replan/apply")
def apply_mission_replan(
    mission_id: int,
    request: MissionReplanApply,
):
    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot apply mission replanning while an "
                "Autonomous Worker is active."
            ),
        )

    lease = get_worker_lease(mission_id)

    if lease and lease.get("valid") is False:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot apply mission replanning with invalid "
                "worker lease metadata."
            ),
        )

    if lease and lease.get("active"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has an active worker lease."
            ),
        )

    replacement_plan = request.replacement_plan.strip()
    state_fingerprint = request.state_fingerprint.strip()
    proposal_fingerprint = request.proposal_fingerprint.strip()
    reason = request.reason.strip()
    triggering_evidence = request.triggering_evidence.strip()

    if not replacement_plan:
        raise HTTPException(
            status_code=400,
            detail="Replacement mission plan cannot be empty.",
        )

    if not state_fingerprint:
        raise HTTPException(
            status_code=400,
            detail=(
                "Replan state fingerprint is required. "
                "Preview the replacement plan first."
            ),
        )

    if not proposal_fingerprint:
        raise HTTPException(
            status_code=400,
            detail=(
                "Replan proposal fingerprint is required. "
                "Preview the replacement plan first."
            ),
        )

    try:
        tasks = replan_pending_tasks(
            mission_id,
            replacement_plan,
            expected_state_fingerprint=state_fingerprint,
            expected_proposal_fingerprint=proposal_fingerprint,
            reason=reason,
            triggering_evidence=triggering_evidence,
        )

        approval = get_mission_approval_status(
            mission_id
        )

    except ValueError as error:
        message = str(error)

        raise HTTPException(
            status_code=(
                404
                if "was not found" in message
                else 400
            ),
            detail=message,
        ) from error

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Mission replan apply failed: {error}",
        ) from error

    return {
        "success": True,
        "message": (
            "Mission replan applied. "
            "Fresh mission-plan approval is required "
            "before execution can continue."
        ),
        "tasks": tasks,
        "approval": approval,
    }


@router.post("/{mission_id}/revise-plan")
def revise_mission_plan(
    mission_id: int,
    revision: MissionPlanRevision,
):
    feedback = revision.feedback.strip()

    if not feedback:
        raise HTTPException(
            status_code=400,
            detail="Plan revision feedback cannot be empty.",
        )

    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot revise a plan while an Autonomous "
                "Worker is active."
            ),
        )

    lease = get_worker_lease(mission_id)

    if lease and lease.get("valid") is False:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot revise a plan with invalid worker "
                "lease metadata."
            ),
        )

    if lease and lease.get("active"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has an active worker lease."
            ),
        )

    tasks = get_tasks(mission_id)

    if not tasks:
        raise HTTPException(
            status_code=400,
            detail=(
                "This mission has no task plan to revise. "
                "Run the Planner first."
            ),
        )

    started_tasks = [
        task
        for task in tasks
        if task.get("status") != "Pending"
    ]

    if started_tasks:
        first = started_tasks[0]

        raise HTTPException(
            status_code=409,
            detail=(
                "Plan revision is allowed only before execution. "
                f"Task {first['position']} is "
                f"{first['status']}."
            ),
        )

    repair_history = get_repair_history(mission_id)

    if repair_history:
        raise HTTPException(
            status_code=409,
            detail=(
                "Plan revision is blocked because this mission "
                "has durable Builder repair history."
            ),
        )

    try:
        preparation_lease = acquire_preparation_lease(
            mission_id
        )
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    owner_token = preparation_lease["owner_token"]
    heartbeat = PreparationLeaseHeartbeat(
        mission_id,
        owner_token,
    )

    try:
        heartbeat.start()
        heartbeat.raise_if_lost()

        planner_result = create_plan(
            mission_id,
            revision_feedback=feedback,
            preparation_owner_token=owner_token,
        )

        heartbeat.raise_if_lost()

        invalidate_mission_plan_approval(mission_id)

        revised_tasks = sync_tasks(
            mission_id,
            planner_result["plan"],
            preparation_owner_token=owner_token,
        )

        heartbeat.raise_if_lost()

        approval = get_mission_approval_status(
            mission_id
        )
    except ValueError as error:
        message = str(error)

        raise HTTPException(
            status_code=(
                404
                if "was not found" in message
                else 400
            ),
            detail=message,
        ) from error
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Plan revision failed: {error}",
        ) from error
    finally:
        try:
            heartbeat.stop()
        finally:
            release_preparation_lease(
                mission_id,
                owner_token,
            )

    return {
        "success": True,
        "message": (
            f"Mission {mission_id} plan revised. "
            "Fresh approval is required."
        ),
        "planner": planner_result,
        "tasks": revised_tasks,
        "approval": approval,
    }


@router.get("/{mission_id}/research")
def get_mission_research(mission_id: int):
    research_report = get_research_report(mission_id)

    if research_report is None:
        raise HTTPException(
            status_code=404,
            detail=f"No research exists for mission {mission_id}.",
        )

    return research_report


@router.get("/{mission_id}/plan")
def get_mission_plan(mission_id: int):
    plan = get_plan(mission_id)

    if plan is None:
        raise HTTPException(
            status_code=404,
            detail=f"No plan exists for mission {mission_id}.",
        )

    return plan


@router.get("/{mission_id}/tasks")
def get_mission_tasks(mission_id: int):
    return {
        "mission_id": mission_id,
        "tasks": get_tasks(mission_id),
    }


@router.get("/{mission_id}/repair-history")
def get_mission_repair_history(mission_id: int):
    conn = get_connection()

    try:
        mission = conn.execute(
            """
            SELECT id
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()
    finally:
        conn.close()

    if mission is None:
        raise HTTPException(
            status_code=404,
            detail=f"Mission {mission_id} was not found.",
        )

    history = get_repair_history(mission_id)

    return {
        "mission_id": mission_id,
        "count": len(history),
        "repair_history": history,
    }


@router.post("/{mission_id}/tasks/sync")
def sync_mission_tasks(mission_id: int):
    plan = get_plan(mission_id)

    if plan is None:
        raise HTTPException(
            status_code=404,
            detail=f"No plan exists for mission {mission_id}.",
        )

    try:
        tasks = sync_tasks(
            mission_id,
            plan["plan"],
        )
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Task synchronization failed: {error}",
        ) from error

    return {
        "success": True,
        "mission_id": mission_id,
        "tasks": tasks,
    }


@router.post("/{mission_id}/tasks/reset-blocked")
def reset_mission_blocked_task(mission_id: int):
    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Pause the active Autonomous Worker before resetting "
                "a blocked task."
            ),
        )

    try:
        reset = reset_blocked_task(mission_id)
    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Blocked-task reset failed: {error}",
        ) from error

    return {
        "success": True,
        "message": (
            f'Task {reset["position"]} was reset to Pending.'
        ),
        "reset": reset,
        "tasks": get_tasks(mission_id),
    }


@router.post("/{mission_id}/tasks/reset-error")
def reset_mission_error_task(mission_id: int):
    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Pause the active Autonomous Worker before resetting "
                "an Error task."
            ),
        )

    try:
        reset = reset_error_task(mission_id)

    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Error-task reset failed: {error}",
        ) from error

    return {
        "success": True,
        "message": (
            f'Task {reset["position"]} was reset to Pending.'
        ),
        "reset": reset,
        "tasks": get_tasks(mission_id),
    }


@router.post("/{mission_id}/tasks/reset-interrupted")
def reset_mission_interrupted_task(mission_id: int):
    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Pause the active Autonomous Worker before resetting "
                "an interrupted task."
            ),
        )

    try:
        reset = reset_interrupted_task(mission_id)

    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Interrupted-task reset failed: {error}",
        ) from error

    return {
        "success": True,
        "message": (
            f'Task {reset["position"]} was reset to Pending.'
        ),
        "reset": reset,
        "tasks": get_tasks(mission_id),
    }


@router.post("/{mission_id}/recovery/reclaim-orphan")
def reclaim_orphaned_mission(
    mission_id: int,
    delay_seconds: float = 2.0,
):
    """
    Reclaim an orphaned Running task and continue through guarded
    interrupted-mission recovery.

    The orphan transition is deliberately conservative:
    Running -> Interrupted -> guarded resume.
    """
    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        active_mission_id = current_worker.get("mission_id")

        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot reclaim an orphaned mission while an "
                "Autonomous Worker is active"
                + (
                    f" for mission {active_mission_id}."
                    if active_mission_id is not None
                    else "."
                )
            ),
        )

    try:
        interrupted = interrupt_orphaned_running_task(
            mission_id,
        )

    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=(
                f"Orphaned mission recovery failed: {error}"
            ),
        ) from error

    resumed = resume_mission_recovery(
        mission_id=mission_id,
        delay_seconds=delay_seconds,
    )

    return {
        **resumed,
        "message": (
            f"Orphaned mission {mission_id} was reclaimed from "
            "Running to Interrupted and guarded recovery started."
        ),
        "orphan_recovery": interrupted,
    }


def _audit_recovery(
    mission_id: int,
    event_type: str,
    message: str,
) -> None:
    """Record a recovery decision in the mission event journal."""
    log_event(
        mission_id,
        "Recovery",
        event_type,
        message,
    )


@router.post("/{mission_id}/recovery/resume")
def resume_mission_recovery(
    mission_id: int,
    delay_seconds: float = 2.0,
):
    """
    Perform operator-approved recovery of an interrupted mission.

    Recovery is deliberately guarded before the interrupted task is
    reset. A live local worker or active durable lease means another
    worker may still own execution and recovery must not mutate the
    mission.
    """
    conn = get_connection()

    try:
        mission_exists = conn.execute(
            "SELECT 1 FROM missions WHERE id = ?",
            (mission_id,),
        ).fetchone()
    finally:
        conn.close()

    if mission_exists is None:
        raise HTTPException(
            status_code=404,
            detail=f"Mission {mission_id} was not found.",
        )

    _audit_recovery(
        mission_id,
        "recovery_requested",
        "Operator requested interrupted mission recovery.",
    )

    current_worker = get_worker_status()

    if current_worker.get("thread_alive"):
        active_mission_id = current_worker.get("mission_id")

        _audit_recovery(
            mission_id,
            "recovery_denied",
            "Recovery denied: a local Autonomous Worker is active.",
        )

        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot resume interrupted recovery while an "
                "Autonomous Worker is active"
                + (
                    f" for mission {active_mission_id}."
                    if active_mission_id is not None
                    else "."
                )
            ),
        )

    lease = get_worker_lease(mission_id)

    if lease and lease.get("valid") is False:
        _audit_recovery(
            mission_id,
            "recovery_denied",
            "Recovery denied: invalid worker lease metadata.",
        )

        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has invalid worker lease "
                "metadata and recovery cannot proceed safely."
            ),
        )

    if lease and lease.get("active"):
        _audit_recovery(
            mission_id,
            "recovery_denied",
            "Recovery denied: an active worker lease exists.",
        )

        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} already has an active "
                "worker lease."
            ),
        )

    try:
        reset = reset_interrupted_task(mission_id)

    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error

    except RuntimeError as error:
        _audit_recovery(
            mission_id,
            "recovery_denied",
            f"Recovery denied by task-reset guard: {error}",
        )

        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=(
                f"Interrupted recovery reset failed: {error}"
            ),
        ) from error

    try:
        _audit_recovery(
            mission_id,
            "recovery_authorized",
            "Recovery guards passed and interrupted task was reset.",
        )

    except Exception as audit_error:
        try:
            rollback = rollback_interrupted_task_reset(
                mission_id=mission_id,
                task_id=reset["task_id"],
            )
        except Exception as rollback_error:
            raise HTTPException(
                status_code=500,
                detail=(
                    "Recovery authorization audit failed, "
                    "and task rollback also failed. "
                    f"Audit error: {audit_error}. "
                    f"Rollback error: {rollback_error}"
                ),
            ) from audit_error

        raise HTTPException(
            status_code=500,
            detail=(
                "Recovery authorization audit failed. "
                f"Task reset rolled back to {rollback['status']}. "
                f"Audit error: {audit_error}"
            ),
        ) from audit_error

    try:
        worker = start_worker(
            mission_id=mission_id,
            delay_seconds=delay_seconds,
        )

    except Exception as error:
        try:
            rollback = rollback_interrupted_task_reset(
                mission_id=mission_id,
                task_id=reset["task_id"],
            )

        except Exception as rollback_error:
            raise HTTPException(
                status_code=500,
                detail=(
                    "Autonomous Worker startup failed after the "
                    "interrupted task was reset, and recovery "
                    "rollback also failed. "
                    f"Startup error: {error}. "
                    f"Rollback error: {rollback_error}"
                ),
            ) from error

        try:
            _audit_recovery(
                mission_id,
                "recovery_failed",
                (
                    "Autonomous Worker startup failed; "
                    f"task reset rolled back to {rollback['status']}. "
                    f"Reason: {error}"
                ),
            )
        except Exception:
            import logging

            logging.getLogger(__name__).exception(
                "Recovery rollback completed for mission %s, "
                "but the recovery_failed audit event "
                "could not be saved.",
                mission_id,
            )

        if isinstance(error, ValueError):
            status_code = 400
            failure = "the worker could not start"

        elif isinstance(error, RuntimeError):
            status_code = 409
            failure = "worker ownership could not be acquired"

        else:
            status_code = 500
            failure = "the Autonomous Worker failed to start"

        raise HTTPException(
            status_code=status_code,
            detail=(
                "Interrupted recovery was safely rolled back "
                f"to {rollback['status']} because {failure}: "
                f"{error}"
            ),
        ) from error

    audit_warning = None

    try:
        _audit_recovery(
            mission_id,
            "recovery_started",
            "Autonomous Worker recovery started successfully.",
        )
    except Exception:
        import logging

        logging.getLogger(__name__).exception(
            "Recovery started for mission %s, but the "
            "recovery_started audit event could not be saved.",
            mission_id,
        )
        audit_warning = (
            "Recovery worker started, but its final "
            "audit event could not be saved."
        )

    return {
        "success": True,
        "audit_warning": audit_warning,
        "message": (
            f"Interrupted mission {mission_id} was reset and "
            "Autonomous Worker recovery started."
        ),
        "reset": reset,
        "worker": worker,
        "tasks": get_tasks(mission_id),
        "lease": get_worker_lease(mission_id),
    }


@router.post("/{mission_id}/execute-next")
def execute_mission_task(mission_id: int):
    lease = get_worker_lease(mission_id)

    if lease and lease.get("valid") is False:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has invalid worker lease "
                "metadata. Manual task execution is not allowed."
            ),
        )

    if lease and lease.get("active"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} currently has an active "
                "Autonomous Worker lease. Manual task execution "
                "is not allowed while the worker owns the mission."
            ),
        )

    try:
        executor_result = execute_next_task(mission_id)
    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Executor Agent failed: {error}",
        ) from error

    return {
        "success": True,
        "executor": executor_result,
        "tasks": get_tasks(mission_id),
    }


@router.post("/{mission_id}/deliverable")
def generate_mission_deliverable(mission_id: int):
    lease = get_worker_lease(mission_id)

    if lease and lease.get("valid") is False:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has invalid worker lease "
                "metadata. Final deliverable generation cannot "
                "proceed safely."
            ),
        )

    if lease and lease.get("active"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has an active Autonomous Worker "
                "lease. Wait for or stop the active worker before "
                "generating the final deliverable manually."
            ),
        )

    deliverable = get_deliverable(mission_id)

    if not (
        deliverable
        and deliverable.get("status") == "Ready"
        and deliverable.get("content", "").strip()
    ):
        try:
            deliverable = create_deliverable(mission_id)
        except ValueError as error:
            raise HTTPException(
                status_code=400,
                detail=str(error),
            ) from error
        except Exception as error:
            raise HTTPException(
                status_code=500,
                detail=f"Reporter Agent failed: {error}",
            ) from error

    try:
        finalize_mission_completion(
            mission_id,
            required_status="Report Error",
        )
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error),
        ) from error
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    return {
        "success": True,
        "message": "Final deliverable created.",
        "deliverable": deliverable,
    }


@router.post("/{mission_id}/deliverable/regenerate")
def regenerate_mission_deliverable(mission_id: int):
    lease = get_worker_lease(mission_id)

    if lease and lease.get("valid") is False:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has invalid worker lease "
                "metadata. Report regeneration cannot proceed safely."
            ),
        )

    if lease and lease.get("active"):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} has an active Autonomous "
                "Worker lease. Wait for the worker to finish before "
                "regenerating its report."
            ),
        )

    existing = get_deliverable(mission_id)

    if not (
        existing
        and existing.get("status") == "Ready"
        and existing.get("content", "").strip()
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Mission {mission_id} does not have an existing "
                "Ready final deliverable to regenerate."
            ),
        )

    try:
        deliverable = create_deliverable(mission_id)
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error),
        ) from error
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Reporter Agent failed: {error}",
        ) from error

    return {
        "success": True,
        "message": (
            f"Mission {mission_id} final report regenerated."
        ),
        "deliverable": deliverable,
    }


@router.get("/{mission_id}/deliverable")
def get_mission_deliverable(mission_id: int):
    deliverable = get_deliverable(mission_id)

    if deliverable is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No final deliverable exists for mission "
                f"{mission_id}."
            ),
        )

    return deliverable


@router.get("/{mission_id}/recovery-status")
def get_mission_recovery_status(mission_id: int):
    """
    Return a read-only recovery/observability summary for a mission.

    This endpoint does not mutate mission, task, evidence, worker,
    or lease state.
    """
    conn = get_connection()

    try:
        mission = conn.execute(
            """
            SELECT
                id,
                title,
                status,
                progress
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise HTTPException(
                status_code=404,
                detail=f"Mission {mission_id} was not found.",
            )

        task = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                status,
                result,
                started_at,
                completed_at
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status IN (
                    'Blocked',
                    'Interrupted',
                    'Running',
                    'Error',
                    'Pending'
                )
            ORDER BY
                CASE status
                    WHEN 'Blocked' THEN 1
                    WHEN 'Interrupted' THEN 2
                    WHEN 'Running' THEN 3
                    WHEN 'Error' THEN 4
                    WHEN 'Pending' THEN 5
                    ELSE 6
                END,
                position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

    finally:
        conn.close()

    worker = get_worker_status()
    lease = get_worker_lease(mission_id)

    task_data = dict(task) if task is not None else None

    evidence = {
        "required": False,
        "verified": False,
        "requirement": "",
        "safe_tools_can_satisfy": False,
    }

    if task_data is not None:
        result = task_data.pop("result", "") or ""
        marker = "EVIDENCE RECORD:"

        if marker in result:
            raw = result.split(marker, 1)[1].strip()

            try:
                import json

                record = json.loads(raw)

                if isinstance(record, dict):
                    evidence = {
                        "required": bool(
                            record.get("required", False)
                        ),
                        "verified": bool(
                            record.get("verified", False)
                        ),
                        "requirement": str(
                            record.get("requirement", "")
                        ),
                        "safe_tools_can_satisfy": bool(
                            record.get(
                                "safe_tools_can_satisfy",
                                False,
                            )
                        ),
                    }
            except (TypeError, ValueError):
                pass

    mission_status = mission["status"]
    task_status = (
        task_data["status"]
        if task_data is not None
        else None
    )

    lease_active = bool(
        lease and lease.get("active")
    )

    if lease_active:
        recovery_state = "worker_owned"
        operator_action_required = False
        can_resume = False
        message = (
            "An active worker lease currently owns this mission."
        )

    elif task_status == "Blocked":
        recovery_state = "evidence_blocked"
        operator_action_required = True
        can_resume = False
        message = (
            "The mission is blocked waiting for verified evidence."
        )

    elif task_status == "Interrupted":
        approval = get_mission_approval_status(mission_id)

        if not approval["approved"]:
            recovery_state = "approval_required"
            operator_action_required = True
            can_resume = False
            message = (
                "Mission plan review and explicit approval "
                "are required before interrupted recovery."
            )
        else:
            recovery_tasks = [
                dict(item)
                for item in get_tasks(mission_id)
            ]

            for item in recovery_tasks:
                if item["id"] == task_data["id"]:
                    item["status"] = "Pending"
                    break

            advisory = detect_pending_replan_need(
                recovery_tasks
            )
            advisory = acknowledge_applied_replan_evidence(
                mission_id,
                advisory,
            )

            if advisory["recommended"]:
                recovery_state = "replan_required"
                operator_action_required = True
                can_resume = False
                message = (
                    "Interrupted recovery requires replan review "
                    "before the task can be reset."
                )
            else:
                recovery_state = "interrupted"
                operator_action_required = True
                can_resume = True
                message = (
                    "Execution was interrupted and requires "
                    "operator-approved recovery."
                )

    elif task_status == "Error":
        recovery_state = "error"
        operator_action_required = True
        can_resume = True
        message = (
            "Task execution failed and requires "
            "operator-approved retry."
        )

    elif task_status == "Running":
        recovery_state = "orphaned_running"
        operator_action_required = True
        can_resume = False
        message = (
            "A task is persisted as Running without an active lease."
        )

    elif mission_status == "Completed":
        recovery_state = "completed"
        operator_action_required = False
        can_resume = False
        message = "The mission is complete."

    elif task_status == "Pending":
        recovery_state = "ready"
        operator_action_required = False
        can_resume = True
        message = "The mission has pending work ready to execute."

    else:
        recovery_state = "idle"
        operator_action_required = False
        can_resume = False
        message = "No recovery action is currently required."

    return {
        "success": True,
        "mission_id": mission_id,
        "mission_status": mission_status,
        "progress": int(mission["progress"] or 0),
        "recovery": {
            "state": recovery_state,
            "operator_action_required": operator_action_required,
            "can_resume": can_resume,
            "message": message,
        },
        "task": task_data,
        "evidence": evidence,
        "lease": lease,
        "worker": worker,
    }


@router.patch("/{mission_id}/tasks/{task_id}")
def revise_mission_pending_task(
    mission_id: int,
    task_id: int,
    revision: PendingTaskRevision,
):
    worker = get_worker_status()

    if worker.get("thread_alive"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot revise a pending task while an "
                "Autonomous Worker is active."
            ),
        )

    lease = get_worker_lease(mission_id)

    if lease and lease.get("active"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot revise a pending task while the mission "
                "has an active worker lease."
            ),
        )

    try:
        task = revise_pending_task(
            mission_id,
            task_id,
            title=revision.title,
            instructions=revision.instructions,
        )
        approval = get_mission_approval_status(mission_id)

    except ValueError as error:
        message = str(error)

        status_code = (
            404
            if "was not found" in message
            else 400
        )

        raise HTTPException(
            status_code=status_code,
            detail=message,
        ) from error

    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    return {
        "success": True,
        "message": (
            f"Task {task_id} was revised. "
            "Fresh mission-plan approval is required."
        ),
        "task": task,
        "approval": approval,
    }


@router.get("/{mission_id}/approval-status")
def mission_approval_status(mission_id: int):
    try:
        approval = get_mission_approval_status(
            mission_id
        )
    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail=str(error),
        ) from error

    return {
        "success": True,
        "approval": approval,
    }


@router.post("/{mission_id}/approve")
def approve_mission(mission_id: int):
    try:
        approval = approve_mission_plan(
            mission_id
        )
    except ValueError as error:
        message = str(error)

        status_code = (
            404
            if "was not found" in message
            else 400
        )

        raise HTTPException(
            status_code=status_code,
            detail=message,
        ) from error

    return {
        "success": True,
        "message": (
            f"Mission {mission_id} plan approved."
        ),
        "approval": approval,
    }


@router.get("/{mission_id}/worker/status")
def get_mission_worker_status(mission_id: int):
    worker = get_worker_status()
    lease = get_worker_lease(mission_id)

    return {
        "success": True,
        "requested_mission_id": mission_id,
        "worker": worker,
        "lease": lease,
    }


@router.post("/{mission_id}/worker/start")
def start_mission_worker(
    mission_id: int,
    delay_seconds: float = 2.0,
):
    try:
        worker = start_worker(
            mission_id=mission_id,
            delay_seconds=delay_seconds,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error),
        ) from error
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=f"Autonomous Worker failed to start: {error}",
        ) from error

    return {
        "success": True,
        "message": f"Autonomous Worker started for mission {mission_id}.",
        "worker": worker,
    }


@router.post("/{mission_id}/worker/pause")
def pause_mission_worker(mission_id: int):
    current = get_worker_status()

    if (
        current["thread_alive"]
        and current["mission_id"] != mission_id
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "The active worker belongs to mission "
                f'{current["mission_id"]}.'
            ),
        )

    worker = pause_worker()

    return {
        "success": True,
        "message": (
            "Pause requested. The active task will finish before stopping."
        ),
        "worker": worker,
    }


def _mission_workspace_name(mission_id: int) -> str:
    if mission_id < 1:
        raise HTTPException(
            status_code=400,
            detail="Mission ID must be positive.",
        )

    return f"mission-{mission_id}"


def _require_mission(mission_id: int) -> None:
    conn = get_connection()

    try:
        row = conn.execute(
            """
            SELECT id
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"Mission {mission_id} was not found.",
        )


def _workspace_http_error(error: Exception) -> HTTPException:
    if isinstance(error, WorkspaceNotFoundError):
        return HTTPException(
            status_code=404,
            detail=str(error),
        )

    if isinstance(error, WorkspacePathError):
        return HTTPException(
            status_code=400,
            detail=str(error),
        )

    if isinstance(error, WorkspaceConflictError):
        return HTTPException(
            status_code=409,
            detail=str(error),
        )

    return HTTPException(
        status_code=500,
        detail="Builder workspace operation failed.",
    )


@router.get("/{mission_id}/workspace")
def get_mission_workspace(mission_id: int):
    _require_mission(mission_id)

    workspace_name = _mission_workspace_name(
        mission_id
    )

    try:
        workspace = get_workspace(
            workspace_name
        )
    except (
        WorkspaceNotFoundError,
        WorkspacePathError,
        WorkspaceConflictError,
    ) as error:
        raise _workspace_http_error(error) from error

    return {
        "mission_id": mission_id,
        "workspace": workspace,
    }


@router.get("/{mission_id}/workspace/files")
def get_mission_workspace_files(mission_id: int):
    _require_mission(mission_id)

    workspace_name = _mission_workspace_name(
        mission_id
    )

    try:
        listing = list_workspace_files(
            workspace_name
        )
    except (
        WorkspaceNotFoundError,
        WorkspacePathError,
        WorkspaceConflictError,
    ) as error:
        raise _workspace_http_error(error) from error

    return {
        "mission_id": mission_id,
        **listing,
    }


@router.get("/{mission_id}/workspace/file")
def get_mission_workspace_file(
    mission_id: int,
    path: str,
):
    _require_mission(mission_id)

    workspace_name = _mission_workspace_name(
        mission_id
    )

    try:
        artifact = read_workspace_file(
            workspace_name,
            path,
        )
    except (
        WorkspaceNotFoundError,
        WorkspacePathError,
        WorkspaceConflictError,
    ) as error:
        raise _workspace_http_error(error) from error

    return {
        "mission_id": mission_id,
        "file": artifact,
    }


@router.post("/{mission_id}/workspace/launch")
def launch_mission_workspace_project(
    mission_id: int,
):
    """
    Launch only the entrypoint recorded in the verified
    NUTTZ project manifest.

    The launch acquires an exclusive mission lease so it
    cannot overlap with Autonomous Worker execution.
    """
    _require_mission(mission_id)

    try:
        lease = acquire_worker_lease(mission_id)
    except RuntimeError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error

    try:
        try:
            result = launch_verified_project(
                mission_id
            )
        except WorkspaceExecutionError as error:
            raise HTTPException(
                status_code=409,
                detail=str(error),
            ) from error
        except (
            WorkspaceNotFoundError,
            WorkspacePathError,
            WorkspaceConflictError,
        ) as error:
            raise _workspace_http_error(error) from error

        return result

    finally:
        release_worker_lease(
            mission_id,
            lease["owner_token"],
        )
