import pytest
from fastapi import HTTPException

from app.routers import missions
from services.workspace_executor import WorkspaceExecutionError


def configure_route(
    monkeypatch,
    acquire=None,
    launch=None,
    release=None,
):
    calls = []

    monkeypatch.setattr(
        missions,
        "_require_mission",
        lambda mission_id: None,
    )

    def fake_acquire(mission_id):
        calls.append(("acquire", mission_id))

        if acquire:
            return acquire(mission_id)

        return {
            "mission_id": mission_id,
            "owner_token": "manual-launch-token",
        }

    def fake_launch(mission_id):
        calls.append(("launch", mission_id))

        if launch:
            return launch(mission_id)

        return {
            "mission_id": mission_id,
            "success": True,
        }

    def fake_release(mission_id, owner_token):
        calls.append(("release", mission_id, owner_token))
        return True

    monkeypatch.setattr(
        missions,
        "acquire_worker_lease",
        fake_acquire,
    )
    monkeypatch.setattr(
        missions,
        "launch_verified_project",
        fake_launch,
    )
    monkeypatch.setattr(
        missions,
        "release_worker_lease",
        release or fake_release,
    )

    return calls


def test_workspace_launch_acquires_and_releases_lease(
    monkeypatch,
):
    calls = configure_route(monkeypatch)

    result = missions.launch_mission_workspace_project(81001)

    assert result["success"] is True
    assert calls == [
        ("acquire", 81001),
        ("launch", 81001),
        ("release", 81001, "manual-launch-token"),
    ]


def test_workspace_launch_rejects_existing_worker_lease(
    monkeypatch,
):
    def active_lease(mission_id):
        raise RuntimeError(
            f"Mission {mission_id} already has an active worker lease."
        )

    calls = configure_route(
        monkeypatch,
        acquire=active_lease,
    )

    with pytest.raises(HTTPException) as caught:
        missions.launch_mission_workspace_project(81002)

    assert caught.value.status_code == 409
    assert "active worker lease" in caught.value.detail
    assert calls == [("acquire", 81002)]


def test_workspace_launch_rejects_running_task(
    monkeypatch,
):
    def running_task(mission_id):
        raise RuntimeError(
            f"Mission {mission_id} already has Running task 1."
        )

    calls = configure_route(
        monkeypatch,
        acquire=running_task,
    )

    with pytest.raises(HTTPException) as caught:
        missions.launch_mission_workspace_project(81003)

    assert caught.value.status_code == 409
    assert "Running task" in caught.value.detail
    assert calls == [("acquire", 81003)]


def test_workspace_launch_releases_lease_after_execution_failure(
    monkeypatch,
):
    def failed_launch(mission_id):
        raise WorkspaceExecutionError(
            "Project verification failed."
        )

    calls = configure_route(
        monkeypatch,
        launch=failed_launch,
    )

    with pytest.raises(HTTPException) as caught:
        missions.launch_mission_workspace_project(81004)

    assert caught.value.status_code == 409
    assert "Project verification failed" in caught.value.detail
    assert calls == [
        ("acquire", 81004),
        ("launch", 81004),
        ("release", 81004, "manual-launch-token"),
    ]
