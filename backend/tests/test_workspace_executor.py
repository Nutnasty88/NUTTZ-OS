import pytest

from services import workspace_executor
from services import workspace_manager
from services.workspace_executor import (
    WorkspaceExecutionError,
    _validate_controlled_arguments,
    execute_python_artifact,
    launch_verified_project,
)


@pytest.fixture
def isolated_builder_root(tmp_path, monkeypatch):
    workspace_root = tmp_path / "builder-workspaces"
    workspace_root.mkdir()

    monkeypatch.setattr(
        workspace_manager,
        "PROJECT_ROOT",
        tmp_path,
    )
    monkeypatch.setattr(
        workspace_manager,
        "WORKSPACE_ROOT",
        workspace_root,
    )
    monkeypatch.setattr(
        workspace_executor,
        "WORKSPACE_ROOT",
        workspace_root,
    )

    return workspace_root


def create_project(
    mission_id,
    source,
    arguments,
):
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    artifact = workspace_manager.write_workspace_file(
        workspace_name,
        "hello.py",
        source,
    )

    workspace_manager.write_project_manifest(
        workspace_name=workspace_name,
        mission_id=mission_id,
        entrypoint="hello.py",
        runtime="python",
        run_command=[
            "python3",
            "-I",
            "-B",
            "hello.py",
            *arguments,
        ],
        artifact_sha256=artifact["sha256"],
        artifact_size_bytes=artifact["size_bytes"],
        verified=True,
    )

    return workspace_name


def test_controlled_argument_validation():
    assert _validate_controlled_arguments(
        ["Alice", "sample-2"]
    ) == ["Alice", "sample-2"]

    with pytest.raises(
        WorkspaceExecutionError,
        match="only bounded",
    ):
        _validate_controlled_arguments(
            ["../../unsafe"]
        )

    with pytest.raises(
        WorkspaceExecutionError,
        match="count exceeds",
    ):
        _validate_controlled_arguments(
            ["A"] * 9
        )

    with pytest.raises(
        WorkspaceExecutionError,
        match="byte limit",
    ):
        _validate_controlled_arguments(
            ["A" * 64] * 8
        )


def test_controlled_name_flag_validation():
    assert _validate_controlled_arguments(
        ["--name", "Alice"]
    ) == ["--name", "Alice"]

    with pytest.raises(
        WorkspaceExecutionError,
        match="only bounded",
    ):
        _validate_controlled_arguments(
            ["--other", "Alice"]
        )

    with pytest.raises(
        WorkspaceExecutionError,
        match="only bounded",
    ):
        _validate_controlled_arguments(
            ["--name"]
        )

    with pytest.raises(
        WorkspaceExecutionError,
        match="only bounded",
    ):
        _validate_controlled_arguments(
            ["--name", "../../unsafe"]
        )


def test_executes_with_controlled_name_flag(
    isolated_builder_root,
):
    workspace_manager.create_workspace(
        "mission-12005"
    )

    workspace_manager.write_workspace_file(
        "mission-12005",
        "hello.py",
        (
            "import argparse\n"
            "parser = argparse.ArgumentParser()\n"
            'parser.add_argument("--name", required=True)\n'
            "args = parser.parse_args()\n"
            'print(f"Hello, {args.name}!")\n'
        ),
    )

    execution = execute_python_artifact(
        12005,
        "hello.py",
        arguments=["--name", "Alice"],
    )

    assert execution["verified"] is True
    assert execution["exit_code"] == 0
    assert execution["stdout"] == "Hello, Alice!\n"
    assert execution["arguments_supplied"] is True
    assert execution["argument_count"] == 2


def test_executes_with_controlled_stdin(
    isolated_builder_root,
):
    workspace_manager.create_workspace(
        "mission-12001"
    )

    workspace_manager.write_workspace_file(
        "mission-12001",
        "hello.py",
        (
            "name = input()\n"
            'print(f"Hello, {name}!")\n'
        ),
    )

    execution = execute_python_artifact(
        12001,
        "hello.py",
        stdin_text="NAME\n",
    )

    assert execution["verified"] is True
    assert execution["exit_code"] == 0
    assert execution["stdout"] == "Hello, NAME!\n"
    assert execution["stdin_supplied"] is True
    assert execution["stdin_size_bytes"] == 5
    assert len(execution["stdin_sha256"]) == 64


def test_manifest_launches_with_controlled_argument(
    isolated_builder_root,
):
    create_project(
        12002,
        (
            "import sys\n"
            "name = sys.argv[1]\n"
            'print(f"Hello, {name}!")\n'
        ),
        ["Alice"],
    )

    launch = launch_verified_project(12002)
    execution = launch["execution"]

    assert launch["success"] is True
    assert execution["verified"] is True
    assert execution["exit_code"] == 0
    assert execution["stdout"] == "Hello, Alice!\n"
    assert execution["arguments_supplied"] is True
    assert execution["argument_count"] == 1
    assert len(execution["arguments_sha256"]) == 64
    assert (
        execution["command"][-1]
        == "<controlled-argument>"
    )


def test_argument_free_manifest_remains_supported(
    isolated_builder_root,
):
    create_project(
        12003,
        'print("READY")\n',
        [],
    )

    launch = launch_verified_project(12003)
    execution = launch["execution"]

    assert launch["success"] is True
    assert execution["stdout"] == "READY\n"
    assert execution["arguments_supplied"] is False
    assert execution["argument_count"] == 0


def test_manifest_denies_unsafe_argument(
    isolated_builder_root,
):
    create_project(
        12004,
        'print("SHOULD NOT RUN")\n',
        ["../../unsafe"],
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="controlled arguments are invalid",
    ):
        launch_verified_project(12004)


def test_manifest_allows_sqlite_runtime_state_created_after_verification(
    isolated_builder_root,
):
    import sqlite3

    mission_id = 12008
    workspace_name = create_project(
        mission_id,
        'print("READY")\n',
        [],
    )

    database_path = (
        isolated_builder_root
        / workspace_name
        / "tasks.db"
    )

    connection = sqlite3.connect(database_path)

    try:
        connection.execute(
            """
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY,
                task TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO tasks (task) VALUES (?)",
            ("Buy milk",),
        )
        connection.commit()
    finally:
        connection.close()

    launch = launch_verified_project(mission_id)

    assert launch["success"] is True
    assert launch["execution"]["verified"] is True
    assert launch["execution"]["stdout"] == "READY\n"

    manifest = workspace_manager.read_workspace_file(
        workspace_name,
        workspace_manager.PROJECT_MANIFEST_PATH,
    )

    assert '"tasks.db"' not in manifest["content"]

    connection = sqlite3.connect(
        f"file:{database_path}?mode=ro",
        uri=True,
    )

    try:
        rows = connection.execute(
            "SELECT id, task FROM tasks ORDER BY id"
        ).fetchall()
    finally:
        connection.close()

    assert rows == [(1, "Buy milk")]


def test_manifest_still_denies_unexpected_source_file(
    isolated_builder_root,
):
    mission_id = 12009
    workspace_name = create_project(
        mission_id,
        'print("READY")\n',
        [],
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "unexpected.py",
        'print("UNVERIFIED")\n',
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="unexpected files: unexpected.py",
    ):
        launch_verified_project(mission_id)


def test_controlled_argument_validation_accepts_bounded_spaces():
    assert _validate_controlled_arguments(
        ["add", "Buy milk"]
    ) == ["add", "Buy milk"]


def test_controlled_argument_validation_rejects_shell_metacharacters():
    unsafe_values = [
        "Buy;rm",
        "Buy|cat",
        "Buy&rm",
        "Buy>file",
        "Buy<file",
        "$(whoami)",
        "`whoami`",
    ]

    for value in unsafe_values:
        with pytest.raises(
            WorkspaceExecutionError,
            match="only bounded",
        ):
            _validate_controlled_arguments(
                ["add", value]
            )


def test_controlled_argument_validation_rejects_control_characters():
    unsafe_values = [
        "Buy\nmilk",
        "Buy\rmilk",
        "Buy\x00milk",
    ]

    for value in unsafe_values:
        with pytest.raises(
            WorkspaceExecutionError,
            match="only bounded",
        ):
            _validate_controlled_arguments(
                ["add", value]
            )


def test_python_artifact_sequence_persists_state_between_processes(
    isolated_builder_root,
):
    workspace_name = "mission-12005"

    workspace_manager.create_workspace(
        workspace_name
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "import sys\n"
            "from pathlib import Path\n"
            "\n"
            'state = Path("state.txt")\n'
            "\n"
            'if sys.argv[1] == "add":\n'
            "    state.write_text(sys.argv[2])\n"
            'elif sys.argv[1] == "list":\n'
            "    print(state.read_text())\n"
        ),
    )

    runner = getattr(
        workspace_executor,
        "execute_python_artifact_sequence",
        None,
    )

    assert runner is not None

    evidence = runner(
        12005,
        "main.py",
        [
            ["add", "Buy milk"],
            ["list"],
        ],
    )

    assert evidence["verified"] is True
    assert evidence["step_count"] == 2
    assert len(evidence["steps"]) == 2

    first = evidence["steps"][0]
    second = evidence["steps"][1]

    assert first["verified"] is True
    assert first["exit_code"] == 0
    assert first["stdout"] == ""

    assert second["verified"] is True
    assert second["exit_code"] == 0
    assert second["stdout"] == "Buy milk\n"

    assert (
        second["command"][-1]
        == "<controlled-argument>"
    )


def test_python_artifact_sequence_stops_after_failed_step(
    isolated_builder_root,
):
    workspace_name = "mission-12006"

    workspace_manager.create_workspace(
        workspace_name
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "import sys\n"
            "\n"
            'if sys.argv[1] == "fail":\n'
            "    raise SystemExit(7)\n"
            "\n"
            'print("SHOULD NOT RUN")\n'
        ),
    )

    runner = getattr(
        workspace_executor,
        "execute_python_artifact_sequence",
        None,
    )

    assert runner is not None

    evidence = runner(
        12006,
        "main.py",
        [
            ["fail"],
            ["list"],
        ],
    )

    assert evidence["verified"] is False
    assert evidence["step_count"] == 1
    assert len(evidence["steps"]) == 1
    assert evidence["steps"][0]["exit_code"] == 7


def test_python_artifact_sequence_rejects_too_many_steps(
    isolated_builder_root,
):
    workspace_name = "mission-12007"

    workspace_manager.create_workspace(
        workspace_name
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        'print("OK")\n',
    )

    runner = getattr(
        workspace_executor,
        "execute_python_artifact_sequence",
        None,
    )

    assert runner is not None

    with pytest.raises(
        WorkspaceExecutionError,
        match="sequence",
    ):
        runner(
            12007,
            "main.py",
            [
                ["one"],
                ["two"],
                ["three"],
                ["four"],
                ["five"],
            ],
        )


def test_python_artifact_sequence_rejects_empty_sequence(
    isolated_builder_root,
):
    workspace_name = "mission-12008"

    workspace_manager.create_workspace(
        workspace_name
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        'print("OK")\n',
    )

    runner = getattr(
        workspace_executor,
        "execute_python_artifact_sequence",
        None,
    )

    assert runner is not None

    with pytest.raises(
        WorkspaceExecutionError,
        match="sequence",
    ):
        runner(
            12008,
            "main.py",
            [],
        )


def test_python_artifact_sequence_promotes_artifact_metadata(
    isolated_builder_root,
):
    workspace_name = "mission-12009"

    workspace_manager.create_workspace(
        workspace_name
    )

    artifact = workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "import sys\n"
            "\n"
            'if sys.argv[1] == "write":\n'
            '    open("state.txt", "w").write("READY")\n'
            'elif sys.argv[1] == "read":\n'
            '    print(open("state.txt").read())\n'
        ),
    )

    evidence = workspace_executor.execute_python_artifact_sequence(
        12009,
        "main.py",
        [
            ["write"],
            ["read"],
        ],
    )

    assert evidence["verified"] is True
    assert evidence["workspace"] == workspace_name
    assert evidence["artifact"] == "main.py"
    assert evidence["artifact_sha256"] == artifact["sha256"]
    assert (
        evidence["artifact_size_bytes"]
        == artifact["size_bytes"]
    )
    assert evidence["stdout"] == "READY\n"


def test_loopback_http_service_checks_persist_sqlite_across_restart(
    isolated_builder_root,
):
    import sqlite3

    mission_id = 12010
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    source = """
from pathlib import Path
import sqlite3

from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI()
database_path = Path(__file__).with_name("tasks.db")


def initialize_database():
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS tasks "
            "(id INTEGER PRIMARY KEY, title TEXT NOT NULL)"
        )
        connection.commit()
    finally:
        connection.close()


initialize_database()


class TaskInput(BaseModel):
    title: str


@app.post("/tasks")
def create_task(task: TaskInput):
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO tasks (title) VALUES (?)",
            (task.title,),
        )
        connection.commit()
    finally:
        connection.close()

    return {"title": task.title}


@app.get("/tasks")
def list_tasks():
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute(
            "SELECT title FROM tasks ORDER BY id"
        ).fetchall()
    finally:
        connection.close()

    return [
        {"title": row[0]}
        for row in rows
    ]
""".lstrip()

    artifact = workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        source,
    )

    evidence = (
        workspace_executor.execute_loopback_http_service_checks(
            mission_id,
            "main.py",
            [
                {
                    "method": "POST",
                    "path": "/tasks",
                    "json_body": {
                        "title": "Buy milk",
                    },
                    "expected_status": 200,
                    "expected_json": {
                        "title": "Buy milk",
                    },
                },
                {
                    "method": "GET",
                    "path": "/tasks",
                    "expected_status": 200,
                    "expected_json": [
                        {
                            "title": "Buy milk",
                        }
                    ],
                },
                {
                    "method": "GET",
                    "path": "/tasks",
                    "expected_status": 200,
                    "expected_json": [
                        {
                            "title": "Buy milk",
                        }
                    ],
                    "restart_before": True,
                },
            ],
        )
    )

    assert evidence["verified"] is True
    assert evidence["artifact"] == artifact["path"]
    assert evidence["requested_check_count"] == 3
    assert evidence["check_count"] == 3
    assert evidence["restart_count"] == 1
    assert evidence["host"] == "127.0.0.1"
    assert evidence["ephemeral_port"] is True
    assert evidence["service_stopped"] is True

    assert all(
        step["verified"] is True
        for step in evidence["steps"]
    )

    database_path = (
        isolated_builder_root
        / workspace_name
        / "tasks.db"
    )

    connection = sqlite3.connect(
        f"file:{database_path}?mode=ro",
        uri=True,
    )

    try:
        rows = connection.execute(
            "SELECT id, title FROM tasks ORDER BY id"
        ).fetchall()
    finally:
        connection.close()

    assert rows == [(1, "Buy milk")]



def test_http_runner_cleans_up_child_when_service_startup_fails(
    isolated_builder_root,
):
    import os
    import time

    mission_id = 12015
    workspace_name = f"mission-{mission_id}"
    workspace_manager.create_workspace(workspace_name)

    child_code = (
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "with open('child.pid', 'w') as stream:\n"
        "    stream.write(str(os.getpid()))\n"
        "with open('child_ticks.txt', 'a', buffering=1) as stream:\n"
        "    while True:\n"
        "        stream.write('tick\\n')\n"
        "        time.sleep(0.05)\n"
    )

    source = (
        "import asyncio\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n"
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        f"child_code = {child_code!r}\n"
        "@app.on_event('startup')\n"
        "async def fail_startup():\n"
        "    subprocess.Popen([sys.executable, '-c', child_code])\n"
        "    for _ in range(100):\n"
        "        if Path('child.pid').exists():\n"
        "            break\n"
        "        await asyncio.sleep(0.01)\n"
        "    raise RuntimeError('intentional startup failure')\n"
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        source,
    )

    with pytest.raises(WorkspaceExecutionError):
        workspace_executor.execute_loopback_http_service_checks(
            mission_id,
            "main.py",
            [{
                "method": "GET",
                "path": "/health",
                "expected_status": 200,
            }],
        )

    workspace = isolated_builder_root / workspace_name
    pid_file = workspace / "child.pid"
    ticks_file = workspace / "child_ticks.txt"

    assert pid_file.is_file()
    assert ticks_file.is_file()

    child_pid = int(pid_file.read_text())
    first_size = ticks_file.stat().st_size
    time.sleep(0.25)

    assert ticks_file.stat().st_size == first_size, (
        f"Child process {child_pid} continued running after cleanup."
    )



def test_http_runner_timeout_kills_child_process_group(
    isolated_builder_root,
    monkeypatch,
):
    import time

    mission_id = 12016
    workspace_name = f"mission-{mission_id}"
    workspace_manager.create_workspace(workspace_name)

    monkeypatch.setattr(
        workspace_executor,
        "HTTP_RUNNER_TIMEOUT_SECONDS",
        3,
    )

    child_code = (
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "with open('child.pid', 'w') as stream:\n"
        "    stream.write(str(os.getpid()))\n"
        "with open('child_ticks.txt', 'a', buffering=1) as stream:\n"
        "    while True:\n"
        "        stream.write('tick\\n')\n"
        "        time.sleep(0.05)\n"
    )

    service_source = (
        "import asyncio\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n"
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        f"child_code = {child_code!r}\n"
        "@app.on_event('startup')\n"
        "async def hang_startup():\n"
        "    subprocess.Popen([sys.executable, '-c', child_code])\n"
        "    for _ in range(200):\n"
        "        if Path('child.pid').exists():\n"
        "            break\n"
        "        await asyncio.sleep(0.01)\n"
        "    await asyncio.sleep(60)\n"
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        service_source,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="wall timeout",
    ):
        workspace_executor.execute_loopback_http_service_checks(
            mission_id,
            "main.py",
            [{
                "method": "GET",
                "path": "/health",
                "expected_status": 200,
            }],
        )

    workspace = isolated_builder_root / workspace_name
    pid_file = workspace / "child.pid"
    ticks_file = workspace / "child_ticks.txt"

    assert pid_file.is_file(), "Child process did not start."
    assert ticks_file.is_file(), "Child process did not write its marker."

    child_pid = int(pid_file.read_text())
    first_size = ticks_file.stat().st_size
    time.sleep(0.25)

    assert ticks_file.stat().st_size == first_size, (
        f"HTTP runner child process {child_pid} continued running "
        "after the wall timeout."
    )


def test_http_runner_rejects_process_group_remaining_after_sigkill(
    monkeypatch,
):
    import tempfile

    import backend.services.http_sandbox_runner as runner

    class FakeProcess:
        pid = 24680

        def wait(self, timeout=None):
            return 0

    signals = []

    monkeypatch.setattr(runner, "STOP_TIMEOUT", 0)
    monkeypatch.setattr(
        runner.os,
        "killpg",
        lambda pgid, sig: signals.append((pgid, sig)),
    )
    monkeypatch.setattr(
        runner,
        "_process_group_exists",
        lambda pgid: True,
    )

    stdout_file = tempfile.TemporaryFile()
    stderr_file = tempfile.TemporaryFile()
    state = {
        "process": FakeProcess(),
        "stdout": stdout_file,
        "stderr": stderr_file,
    }

    with pytest.raises(
        RuntimeError,
        match="process group remains after SIGKILL",
    ):
        runner.stop_service(state)

    assert signals == [
        (24680, runner.signal.SIGTERM),
        (24680, runner.signal.SIGKILL),
    ]
    assert stdout_file.closed
    assert stderr_file.closed


def test_http_service_checks_reject_boolean_expected_status():
    with pytest.raises(
        WorkspaceExecutionError,
        match="expected status is invalid",
    ):
        workspace_executor._validate_http_service_checks([
            {
                "method": "GET",
                "path": "/health",
                "expected_status": True,
            }
        ])


def test_loopback_http_service_checks_reject_external_url_path(
    isolated_builder_root,
):
    mission_id = 12011
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        "app = None\n",
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="path is not allowed",
    ):
        workspace_executor.execute_loopback_http_service_checks(
            mission_id,
            "main.py",
            [
                {
                    "method": "GET",
                    "path": "http://example.com/",
                    "expected_status": 200,
                }
            ],
        )


def test_verify_project_manifest_does_not_execute_entrypoint(
    isolated_builder_root,
):
    mission_id = 12012
    workspace_name = create_project(
        mission_id,
        (
            "from pathlib import Path\n"
            'Path("executed.txt").write_text("RUN")\n'
            'print("READY")\n'
        ),
        [],
    )

    verification = (
        workspace_executor.verify_project_manifest(
            mission_id
        )
    )

    assert verification["verified_manifest"] is True
    assert verification["entrypoint"] == "hello.py"
    assert verification["arguments"] == []
    assert verification["verified_file_count"] == 1

    executed_path = (
        isolated_builder_root
        / workspace_name
        / "executed.txt"
    )

    assert executed_path.exists() is False


def test_verify_project_manifest_denies_tampered_entrypoint(
    isolated_builder_root,
):
    mission_id = 12013
    workspace_name = create_project(
        mission_id,
        'print("ORIGINAL")\n',
        [],
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "hello.py",
        'print("TAMPERED")\n',
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="SHA256",
    ):
        workspace_executor.verify_project_manifest(
            mission_id
        )


def test_launch_verified_project_still_executes_after_refactor(
    isolated_builder_root,
):
    mission_id = 12014

    create_project(
        mission_id,
        (
            "import sys\n"
            'print(f"VALUE={sys.argv[1]}")\n'
        ),
        ["preserved"],
    )

    launch = launch_verified_project(
        mission_id
    )

    assert launch["verified_manifest"] is True
    assert launch["success"] is True
    assert launch["entrypoint"] == "hello.py"
    assert launch["execution"]["verified"] is True
    assert (
        launch["execution"]["stdout"]
        == "VALUE=preserved\n"
    )
    assert (
        launch["execution"]["argument_count"]
        == 1
    )


def test_loopback_http_service_checks_accept_verified_builder_artifact(
    isolated_builder_root,
):
    mission_id = 12015
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    artifact = workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "from fastapi import FastAPI\n"
            "\n"
            "app = FastAPI()\n"
            "\n"
            '@app.get("/health")\n'
            "def health():\n"
            '    return {"status": "ok"}\n'
        ),
    )

    evidence = (
        workspace_executor.execute_loopback_http_service_checks(
            mission_id,
            "main.py",
            [
                {
                    "method": "GET",
                    "path": "/health",
                    "expected_status": 200,
                    "expected_json": {
                        "status": "ok"
                    },
                }
            ],
            expected_sha256=artifact["sha256"],
            expected_size_bytes=artifact["size_bytes"],
        )
    )

    assert evidence["verified"] is True
    assert evidence["check_count"] == 1
    assert evidence["service_stopped"] is True


def test_loopback_http_service_checks_reject_tampered_builder_artifact(
    isolated_builder_root,
):
    mission_id = 12016
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    original = workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "from fastapi import FastAPI\n"
            "\n"
            "app = FastAPI()\n"
        ),
    )

    workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "from fastapi import FastAPI\n"
            "\n"
            "app = FastAPI()\n"
            "\n"
            'TAMPERED = True\n'
        ),
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="SHA256",
    ):
        (
            workspace_executor
            .execute_loopback_http_service_checks(
                mission_id,
                "main.py",
                [
                    {
                        "method": "GET",
                        "path": "/",
                        "expected_status": 200,
                    }
                ],
                expected_sha256=original["sha256"],
                expected_size_bytes=original["size_bytes"],
            )
        )


def test_manifest_v3_defaults_existing_projects_to_python_cli(
    isolated_builder_root,
):
    mission_id = 12017

    create_project(
        mission_id,
        'print("READY")\n',
        [],
    )

    workspace_name = f"mission-{mission_id}"

    manifest_file = workspace_manager.read_workspace_file(
        workspace_name,
        workspace_manager.PROJECT_MANIFEST_PATH,
    )

    import json

    manifest = json.loads(
        manifest_file["content"]
    )

    assert manifest["schema_version"] == 3
    assert manifest["runtime"] == "python"
    assert manifest["launch_type"] == "python-cli"
    assert manifest["entrypoint"] == "hello.py"


def test_manifest_v3_records_python_asgi_launch_type(
    isolated_builder_root,
):
    mission_id = 12018
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    artifact = workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
        ),
    )

    result = workspace_manager.write_project_manifest(
        workspace_name=workspace_name,
        mission_id=mission_id,
        entrypoint="main.py",
        runtime="python",
        run_command=[
            "python-asgi",
            "main.py",
        ],
        artifact_sha256=artifact["sha256"],
        artifact_size_bytes=artifact["size_bytes"],
        verified=True,
        launch_type="python-asgi",
    )

    manifest = result["manifest"]

    assert manifest["schema_version"] == 3
    assert manifest["runtime"] == "python"
    assert manifest["launch_type"] == "python-asgi"
    assert manifest["entrypoint"] == "main.py"


def test_manifest_writer_rejects_unknown_launch_type(
    isolated_builder_root,
):
    mission_id = 12019
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    artifact = workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        'print("READY")\n',
    )

    with pytest.raises(
        workspace_manager.WorkspaceConflictError,
        match="approved launch type",
    ):
        workspace_manager.write_project_manifest(
            workspace_name=workspace_name,
            mission_id=mission_id,
            entrypoint="main.py",
            runtime="python",
            run_command=[
                "python3",
                "-I",
                "-B",
                "main.py",
            ],
            artifact_sha256=artifact["sha256"],
            artifact_size_bytes=artifact["size_bytes"],
            verified=True,
            launch_type="shell",
        )


def test_verify_python_asgi_manifest_without_launching_service(
    isolated_builder_root,
):
    mission_id = 12020
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    artifact = workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
        ),
    )

    workspace_manager.write_project_manifest(
        workspace_name=workspace_name,
        mission_id=mission_id,
        entrypoint="main.py",
        runtime="python",
        run_command=[
            "python-asgi",
            "main.py",
        ],
        artifact_sha256=artifact["sha256"],
        artifact_size_bytes=artifact["size_bytes"],
        verified=True,
        launch_type="python-asgi",
    )

    verification = (
        workspace_executor.verify_project_manifest(
            mission_id
        )
    )

    assert verification["verified_manifest"] is True
    assert verification["launch_type"] == "python-asgi"
    assert verification["entrypoint"] == "main.py"
    assert verification["arguments"] == []


def test_launch_verified_project_refuses_asgi_manifest(
    isolated_builder_root,
):
    mission_id = 12021
    workspace_name = f"mission-{mission_id}"

    workspace_manager.create_workspace(
        workspace_name
    )

    artifact = workspace_manager.write_workspace_file(
        workspace_name,
        "main.py",
        (
            "from fastapi import FastAPI\n"
            "app = FastAPI()\n"
        ),
    )

    workspace_manager.write_project_manifest(
        workspace_name=workspace_name,
        mission_id=mission_id,
        entrypoint="main.py",
        runtime="python",
        run_command=[
            "python-asgi",
            "main.py",
        ],
        artifact_sha256=artifact["sha256"],
        artifact_size_bytes=artifact["size_bytes"],
        verified=True,
        launch_type="python-asgi",
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="ASGI",
    ):
        launch_verified_project(mission_id)


def test_legacy_schema_v2_cli_manifest_remains_launchable(
    isolated_builder_root,
):
    import json

    mission_id = 12022

    create_project(
        mission_id,
        'print("LEGACY READY")\n',
        [],
    )

    workspace_name = f"mission-{mission_id}"
    manifest_path = (
        isolated_builder_root
        / workspace_name
        / workspace_manager.PROJECT_MANIFEST_PATH
    )

    manifest = json.loads(
        manifest_path.read_text()
    )

    # Simulate a manifest written by the previous schema-v2
    # implementation.
    manifest["schema_version"] = 2
    manifest.pop("launch_type", None)

    manifest_path.write_text(
        json.dumps(
            manifest,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )

    verification = (
        workspace_executor.verify_project_manifest(
            mission_id
        )
    )

    assert verification["verified_manifest"] is True
    assert verification["launch_type"] == "python-cli"

    launch = launch_verified_project(
        mission_id
    )

    assert launch["success"] is True
    assert (
        launch["execution"]["stdout"]
        == "LEGACY READY\n"
    )


def test_schema_v3_manifest_requires_launch_type(
    isolated_builder_root,
):
    import json

    mission_id = 12023

    create_project(
        mission_id,
        'print("READY")\n',
        [],
    )

    workspace_name = f"mission-{mission_id}"
    manifest_path = (
        isolated_builder_root
        / workspace_name
        / workspace_manager.PROJECT_MANIFEST_PATH
    )

    manifest = json.loads(
        manifest_path.read_text()
    )

    manifest.pop("launch_type")

    manifest_path.write_text(
        json.dumps(
            manifest,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="launch type is invalid",
    ):
        workspace_executor.verify_project_manifest(
            mission_id
        )


def test_python_sandbox_limits_filesystem_access(
    isolated_builder_root,
):
    create_project(
        12006,
        (
            "from pathlib import Path\n"
            "Path('inside.txt').write_text('workspace only')\n"
            "print(Path('/etc/passwd').exists())\n"
            "print(Path('/home').exists())\n"
        ),
        [],
    )

    execution = execute_python_artifact(
        12006,
        "hello.py",
    )

    assert execution["exit_code"] == 0
    assert execution["stdout"].splitlines() == [
        "False",
        "False",
    ]

    workspace_file = (
        isolated_builder_root
        / "mission-12006"
        / "inside.txt"
    )
    assert workspace_file.read_text() == "workspace only"


def test_python_sandbox_blocks_outbound_network(
    isolated_builder_root,
):
    create_project(
        12007,
        (
            "import socket\n"
            "try:\n"
            "    socket.create_connection(('1.1.1.1', 443), timeout=0.5)\n"
            "except OSError:\n"
            "    print('BLOCKED')\n"
            "else:\n"
            "    print('CONNECTED')\n"
        ),
        [],
    )

    execution = execute_python_artifact(
        12007,
        "hello.py",
    )

    assert execution["exit_code"] == 0
    assert execution["stdout"].strip() == "BLOCKED"


def test_python_sandbox_truncates_large_output(
    isolated_builder_root,
):
    create_project(
        12008,
        (
            "print('X' * 12000)\n"
        ),
        [],
    )

    execution = execute_python_artifact(
        12008,
        "hello.py",
    )

    assert execution["exit_code"] == 0
    assert execution["truncated"] is True
    assert len(execution["stdout"]) == (
        workspace_executor.OUTPUT_LIMIT
    )
    assert execution["stdout"].endswith(
        "...[output truncated by NUTTZ-OS]"
    )


def test_python_sandbox_stops_child_after_timeout(
    isolated_builder_root,
    monkeypatch,
):
    monkeypatch.setattr(
        workspace_executor,
        "EXECUTION_TIMEOUT_SECONDS",
        1,
    )

    child_code = (
        "import os, signal, time\n"
        "os.setsid()\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "with open('child_ready.txt', 'w') as ready:\n"
        "    ready.write(str(os.getpid()))\n"
        "with open('child_ticks.txt', 'a', buffering=1) as stream:\n"
        "    while True:\n"
        "        stream.write('tick\\n')\n"
        "        time.sleep(0.05)\n"
    )

    source_code = (
        "import os, subprocess, sys, time\n"
        f"child = {child_code!r}\n"
        "subprocess.Popen([sys.executable, '-c', child])\n"
        "deadline = time.monotonic() + 5\n"
        "while not os.path.exists('child_ready.txt'):\n"
        "    if time.monotonic() >= deadline:\n"
        "        raise RuntimeError('Child did not become ready')\n"
        "    time.sleep(0.02)\n"
        "time.sleep(30)\n"
    )

    create_project(
        12009,
        source_code,
        [],
    )

    execution = execute_python_artifact(
        12009,
        "hello.py",
    )

    assert execution["status"] == "timeout", execution
    assert execution["verified"] is False

    workspace = (
        isolated_builder_root
        / "mission-12009"
    )

    ready_file = workspace / "child_ready.txt"
    child_output = workspace / "child_ticks.txt"

    assert ready_file.exists(), (
        "Child did not confirm that it entered its own session."
    )
    assert child_output.exists()

    first_size = child_output.stat().st_size
    assert first_size > 0

    __import__("time").sleep(0.5)

    second_size = child_output.stat().st_size
    assert second_size == first_size, (
        "Sandbox child continued writing after the parent timed out "
        "despite creating a new session."
    )


class FakeSystemdLauncher:
    def __init__(self, *, unreapable=False):
        self.returncode = 0
        self.unreapable = unreapable
        self.kill_called = False
        self.communicate_calls = 0

    def communicate(self, *args, **kwargs):
        self.communicate_calls += 1

        if self.unreapable:
            raise workspace_executor.subprocess.TimeoutExpired(
                cmd="systemd-run",
                timeout=kwargs.get("timeout", 1),
            )

        return b"", b""

    def kill(self):
        self.kill_called = True


@pytest.mark.parametrize("active_state", ["inactive", "failed"])
def test_systemd_cleanup_accepts_stopped_service_states(
    tmp_path,
    monkeypatch,
    active_state,
):
    cgroup_root = tmp_path / "cgroup"
    cgroup = cgroup_root / "nuttz-test"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.procs").write_text("", encoding="ascii")

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    launcher = FakeSystemdLauncher()
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)

        if "stop" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        if command[-1] == "ControlGroup":
            output = "ControlGroup=/nuttz-test\n"
        else:
            output = f"ActiveState={active_state}\n"

        return workspace_executor.subprocess.CompletedProcess(
            command, 0, stdout=output, stderr=""
        )
    monkeypatch.setattr(
        workspace_executor.subprocess,
        "run",
        fake_run,
    )

    workspace_executor._stop_and_verify_systemd_unit(
        "nuttz-workspace-test.service",
        launcher,
    )

    assert len(calls) == 4
    assert launcher.communicate_calls == 1


def test_systemd_cleanup_accepts_empty_control_group_for_stopped_service(
    monkeypatch,
):
    launcher = FakeSystemdLauncher()
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)

        if "stop" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        output = (
            "ControlGroup=\n"
            if command[-1] == "ControlGroup"
            else "ActiveState=inactive\n"
        )

        return workspace_executor.subprocess.CompletedProcess(
            command, 0, stdout=output, stderr=""
        )

    monkeypatch.setattr(
        workspace_executor.subprocess,
        "run",
        fake_run,
    )

    workspace_executor._stop_and_verify_systemd_unit(
        "nuttz-workspace-test.service",
        launcher,
    )

    assert len(calls) == 4
    assert launcher.communicate_calls == 1


def test_systemd_cleanup_rejects_active_service(monkeypatch):
    launcher = FakeSystemdLauncher()

    def fake_run(command, **kwargs):
        if "stop" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        output = (
            "ControlGroup=\n"
            if command[-1] == "ControlGroup"
            else "ActiveState=active\n"
        )

        return workspace_executor.subprocess.CompletedProcess(
            command, 0, stdout=output, stderr=""
        )
    monkeypatch.setattr(
        workspace_executor.subprocess,
        "run",
        fake_run,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="remains active",
    ):
        workspace_executor._stop_and_verify_systemd_unit(
            "nuttz-workspace-test.service",
            launcher,
        )


@pytest.mark.parametrize(
    "failure",
    ["nonzero", "timeout"],
)
def test_systemd_cleanup_rejects_unverifiable_service(
    monkeypatch,
    failure,
):
    launcher = FakeSystemdLauncher()

    def fake_run(command, **kwargs):
        if "stop" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        if command[-1] == "ControlGroup":
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="ControlGroup=\n", stderr=""
            )

        if failure == "timeout":
            raise workspace_executor.subprocess.TimeoutExpired(
                cmd=command,
                timeout=kwargs["timeout"],
            )

        return workspace_executor.subprocess.CompletedProcess(
            command, 1, stdout="", stderr="systemctl show failed"
        )
    monkeypatch.setattr(
        workspace_executor.subprocess,
        "run",
        fake_run,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="Could not verify systemd service cleanup",
    ):
        workspace_executor._stop_and_verify_systemd_unit(
            "nuttz-workspace-test.service",
            launcher,
        )


def test_systemd_cleanup_fails_if_launcher_cannot_be_reaped(
    monkeypatch,
):
    launcher = FakeSystemdLauncher(unreapable=True)
    launcher_errors = []

    def fake_run(command, **kwargs):
        return workspace_executor.subprocess.CompletedProcess(
            command, 0, stdout="", stderr=""
        )

    monkeypatch.setattr(
        workspace_executor.subprocess,
        "run",
        fake_run,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="launcher could not be reaped",
    ):
        workspace_executor._stop_and_verify_systemd_unit(
            "nuttz-workspace-test.service",
            launcher,
        )

    assert launcher.kill_called is True
    assert launcher.communicate_calls == 2


def test_systemd_cgroup_verification_accepts_empty_cgroup(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    cgroup = cgroup_root / "nuttz-test"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.procs").write_text("", encoding="ascii")

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    workspace_executor._verify_systemd_cgroup_empty(
        "/nuttz-test"
    )


def test_systemd_cgroup_verification_rejects_remaining_processes(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    cgroup = cgroup_root / "nuttz-test"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.procs").write_text(
        "12345\n67890\n",
        encoding="ascii",
    )

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="still contains processes",
    ):
        workspace_executor._verify_systemd_cgroup_empty(
            "/nuttz-test"
        )


def test_systemd_cgroup_verification_accepts_removed_cgroup(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    workspace_executor._verify_systemd_cgroup_empty(
        "/already-removed"
    )


def test_systemd_cgroup_verification_rejects_missing_procs_file(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    (cgroup_root / "nuttz-test").mkdir(parents=True)

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="Could not verify systemd cgroup process membership",
    ):
        workspace_executor._verify_systemd_cgroup_empty(
            "/nuttz-test"
        )


@pytest.mark.parametrize(
    "control_group",
    [
        "relative/path",
        "/../outside",
        "/nuttz-test/../outside",
        "/nuttz-test//child",
        "/nuttz-test/./child",
    ],
)
def test_systemd_cgroup_verification_rejects_unsafe_paths(
    tmp_path,
    monkeypatch,
    control_group,
):
    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        tmp_path,
    )

    with pytest.raises(WorkspaceExecutionError):
        workspace_executor._verify_systemd_cgroup_empty(
            control_group
        )



def test_systemd_cgroup_verification_checks_nested_cgroups(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    root = cgroup_root / "nuttz-test"
    nested = root / "nested"
    nested.mkdir(parents=True)

    (root / "cgroup.procs").write_text("", encoding="ascii")
    (nested / "cgroup.procs").write_text("", encoding="ascii")

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    # An empty nested cgroup hierarchy is accepted.
    workspace_executor._verify_systemd_cgroup_empty(
        "/nuttz-test"
    )

    # A process in a nested cgroup must be detected.
    (nested / "cgroup.procs").write_text(
        "24680\n",
        encoding="ascii",
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="hierarchy still contains processes",
    ):
        workspace_executor._verify_systemd_cgroup_empty(
            "/nuttz-test"
        )


def test_systemd_service_disables_cgroup_delegation(monkeypatch):
    captured = {}

    class FakeLauncher:
        returncode = 0

        def communicate(self, input=None, timeout=None):
            return b"", b""

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return FakeLauncher()

    monkeypatch.setattr(
        workspace_executor,
        "SYSTEMD_RUN",
        "/bin/true",
    )
    monkeypatch.setattr(
        workspace_executor,
        "SYSTEMD_CTL",
        "/bin/true",
    )
    monkeypatch.setattr(
        workspace_executor.subprocess,
        "Popen",
        fake_popen,
    )
    monkeypatch.setattr(
        workspace_executor,
        "_stop_and_verify_systemd_unit",
        lambda unit, launcher: None,
    )

    workspace_executor._run_systemd_service(
        ["/usr/bin/true"],
        timeout=1,
        stdin=workspace_executor.subprocess.DEVNULL,
        stdout=workspace_executor.subprocess.PIPE,
        stderr=workspace_executor.subprocess.PIPE,
        working_directory="/tmp",
    )

    assert "--property=WorkingDirectory=/tmp" in captured["command"]
    assert "--property=Delegate=no" in captured["command"]
    assert "--property=KillMode=control-group" in captured["command"]
    assert f"--property=TasksMax={workspace_executor.SYSTEMD_TASKS_MAX}" in (
        captured["command"]
    )


def test_systemd_nonzero_launch_preserves_cleanup_failure(monkeypatch):
    launcher = FakeSystemdLauncher()
    launcher.returncode = 1

    monkeypatch.setattr(workspace_executor, "SYSTEMD_RUN", "/bin/true")
    monkeypatch.setattr(workspace_executor, "SYSTEMD_CTL", "/bin/true")
    monkeypatch.setattr(
        workspace_executor.subprocess,
        "Popen",
        lambda *args, **kwargs: launcher,
    )

    def fail_cleanup(unit, process):
        raise WorkspaceExecutionError("intentional missing unit")

    monkeypatch.setattr(
        workspace_executor,
        "_stop_and_verify_systemd_unit",
        fail_cleanup,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="status 1.*intentional missing unit",
    ):
        workspace_executor._run_systemd_service(
            ["/usr/bin/true"],
            timeout=1,
            stdin=workspace_executor.subprocess.DEVNULL,
            stdout=workspace_executor.subprocess.PIPE,
            stderr=workspace_executor.subprocess.PIPE,
        )


def test_systemd_cgroup_verification_rejects_root_symlink(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "cgroup.procs").write_text("", encoding="ascii")

    cgroup_root.mkdir()
    (cgroup_root / "nuttz-test").symlink_to(
        outside,
        target_is_directory=True,
    )

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="contains a symlink",
    ):
        workspace_executor._verify_systemd_cgroup_empty(
            "/nuttz-test"
        )

def test_systemd_cgroup_verification_rejects_nested_symlink(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    root = cgroup_root / "nuttz-test"
    outside = tmp_path / "outside"

    root.mkdir(parents=True)
    outside.mkdir()

    (root / "cgroup.procs").write_text("", encoding="ascii")
    (outside / "cgroup.procs").write_text("", encoding="ascii")

    (root / "nested").symlink_to(
        outside,
        target_is_directory=True,
    )

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="contains a symlink",
    ):
        workspace_executor._verify_systemd_cgroup_empty(
            "/nuttz-test"
        )


def test_systemd_cgroup_verification_rejects_procs_symlink(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    cgroup = cgroup_root / "nuttz-test"
    outside = tmp_path / "outside.procs"

    cgroup.mkdir(parents=True)
    outside.write_text("", encoding="ascii")

    (cgroup / "cgroup.procs").symlink_to(outside)

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="process file is a symlink",
    ):
        workspace_executor._verify_systemd_cgroup_empty(
            "/nuttz-test"
        )


def test_systemd_cleanup_rejects_populated_inactive_cgroup(
    tmp_path,
    monkeypatch,
):
    cgroup_root = tmp_path / "cgroup"
    cgroup = cgroup_root / "nuttz-test"
    cgroup.mkdir(parents=True)

    (cgroup / "cgroup.procs").write_text(
        "24680\n",
        encoding="ascii",
    )

    monkeypatch.setattr(
        workspace_executor,
        "CGROUP_ROOT",
        cgroup_root,
    )

    launcher = FakeSystemdLauncher()

    def fake_run(command, **kwargs):
        if "stop" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        if command[-1] == "ControlGroup":
            output = "ControlGroup=/nuttz-test\n"
        else:
            output = "ActiveState=inactive\n"

        return workspace_executor.subprocess.CompletedProcess(
            command, 0, stdout=output, stderr=""
        )

    monkeypatch.setattr(
        workspace_executor.subprocess,
        "run",
        fake_run,
    )

    with pytest.raises(
        WorkspaceExecutionError,
        match="hierarchy still contains processes",
    ):
        workspace_executor._stop_and_verify_systemd_unit(
            "nuttz-workspace-test.service",
            launcher,
        )

    assert launcher.communicate_calls == 1


def test_http_runner_closes_session_when_service_cleanup_fails(
    monkeypatch,
):
    import sys
    import types

    session_state = {"closed": False}

    class FakeSession:
        trust_env = True

        def close(self):
            session_state["closed"] = True

    fake_requests = types.ModuleType("requests")
    fake_requests.Session = FakeSession

    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    monkeypatch.setattr(
        sys,
        "argv",
        ["http_sandbox_runner.py", "main"],
    )

    monkeypatch.setattr(
        sys,
        "stdin",
        __import__("io").StringIO(
            '[{"method":"GET","path":"/health",'
            '"expected_status":200,"restart_before":false,'
            '"json_body":null,"has_expected_json":false}]'
        ),
    )

    def fail_start(module_name, holder):
        holder["state"] = {"process": object()}
        raise RuntimeError("intentional application failure")

    def fail_stop(state):
        raise RuntimeError("intentional cleanup failure")

    import backend.services.http_sandbox_runner as runner

    monkeypatch.setattr(runner, "start_service", fail_start)
    monkeypatch.setattr(runner, "stop_service", fail_stop)

    try:
        runner.main()
    except RuntimeError as error:
        assert "intentional application failure" in str(error)
        assert "intentional cleanup failure" in str(error)
    else:
        raise AssertionError("Expected combined application and cleanup failure.")

    assert session_state["closed"] is True


def test_systemd_cleanup_does_not_reset_failed_with_populated_cgroup(
    tmp_path, monkeypatch
):
    root = tmp_path / "cgroup"
    group = root / "nuttz-test"
    group.mkdir(parents=True)
    (group / "cgroup.procs").write_text("24680\n")
    monkeypatch.setattr(workspace_executor, "CGROUP_ROOT", root)

    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if "stop" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )
        output = (
            "ControlGroup=/nuttz-test\n"
            if command[-1] == "ControlGroup"
            else "ActiveState=inactive\n"
        )
        return workspace_executor.subprocess.CompletedProcess(
            command, 0, stdout=output, stderr=""
        )

    monkeypatch.setattr(workspace_executor.subprocess, "run", fake_run)

    with pytest.raises(WorkspaceExecutionError, match="hierarchy still contains processes"):
        workspace_executor._stop_and_verify_systemd_unit(
            "nuttz-workspace-test.service", FakeSystemdLauncher()
        )

    assert not any("reset-failed" in call for call in calls)


def test_systemd_cleanup_reports_reset_failed_error(monkeypatch):
    launcher = FakeSystemdLauncher()
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)

        if "reset-failed" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 1, stdout="", stderr="reset failed"
            )

        if "stop" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        output = (
            "ControlGroup=\n"
            if command[-1] == "ControlGroup"
            else "ActiveState=inactive\n"
        )
        return workspace_executor.subprocess.CompletedProcess(
            command, 0, stdout=output, stderr=""
        )

    monkeypatch.setattr(workspace_executor.subprocess, "run", fake_run)

    with pytest.raises(
        WorkspaceExecutionError,
        match="Could not clear systemd service failure state: reset failed",
    ):
        workspace_executor._stop_and_verify_systemd_unit(
            "nuttz-workspace-test.service", launcher
        )

    assert any("reset-failed" in call for call in calls)


@pytest.mark.parametrize(
    ("active_state", "should_raise"),
    [
        ("inactive", False),
        ("failed", True),
    ],
)
def test_systemd_cleanup_handles_unloaded_unit_only_when_inactive(
    monkeypatch, active_state, should_raise
):
    def fake_run(command, **kwargs):
        if "reset-failed" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command,
                1,
                stdout="",
                stderr="Unit test.service not loaded.",
            )

        if "stop" in command:
            return workspace_executor.subprocess.CompletedProcess(
                command, 0, stdout="", stderr=""
            )

        output = (
            "ControlGroup=\n"
            if command[-1] == "ControlGroup"
            else f"ActiveState={active_state}\n"
        )
        return workspace_executor.subprocess.CompletedProcess(
            command, 0, stdout=output, stderr=""
        )

    monkeypatch.setattr(workspace_executor.subprocess, "run", fake_run)

    if should_raise:
        with pytest.raises(
            WorkspaceExecutionError,
            match="Could not clear systemd service failure state",
        ):
            workspace_executor._stop_and_verify_systemd_unit(
                "test.service", FakeSystemdLauncher()
            )
    else:
        workspace_executor._stop_and_verify_systemd_unit(
            "test.service", FakeSystemdLauncher()
        )
