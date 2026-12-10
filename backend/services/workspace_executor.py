from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Final

from services.workspace_manager import (
    WORKSPACE_ROOT,
    read_workspace_file,
)


SAFE_PATH: Final = (
    "/usr/local/sbin:/usr/local/bin:"
    "/usr/sbin:/usr/bin:/sbin:/bin"
)

PYTHON_EXECUTABLE: Final = "python3"

EXECUTION_TIMEOUT_SECONDS: Final = 15
PROCESS_TERMINATION_GRACE_SECONDS: Final = 1
HTTP_RUNNER_TIMEOUT_SECONDS: Final = 60

SYSTEMD_RUN: Final = "/usr/bin/systemd-run"
SYSTEMD_CTL: Final = "/usr/bin/systemctl"
SYSTEMD_TASKS_MAX: Final = 64
SYSTEMD_RUNTIME_GRACE_SECONDS: Final = 15
SYSTEMD_STOP_TIMEOUT_SECONDS: Final = 5
CGROUP_ROOT: Final = Path("/sys/fs/cgroup")

OUTPUT_LIMIT: Final = 6000

STDIN_LIMIT_BYTES: Final = 4096

ARGUMENT_COUNT_LIMIT: Final = 8
ARGUMENT_BYTES_LIMIT: Final = 512

SAFE_ARGUMENT_PATTERN: Final = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
    r"(?: [A-Za-z0-9][A-Za-z0-9_.-]{0,63})*$"
)

PYTHON_WORKSPACE_BOOTSTRAP: Final = (
    "import runpy, sys; "
    "entrypoint = sys.argv[1]; "
    "import_root = sys.argv[2]; "
    "artifact_arguments = sys.argv[3:]; "
    "sys.path.insert(0, import_root); "
    "sys.argv = [entrypoint, *artifact_arguments]; "
    "runpy.run_path(entrypoint, run_name='__main__')"
)


class WorkspaceExecutionError(RuntimeError):
    """Raised when isolated Builder workspace execution is denied."""


def _workspace_name(mission_id: int) -> str:
    if not isinstance(mission_id, int):
        raise WorkspaceExecutionError(
            "Mission ID must be an integer."
        )

    if mission_id < 1:
        raise WorkspaceExecutionError(
            "Mission ID must be positive."
        )

    return f"mission-{mission_id}"


def _limit_output(
    value: str | bytes | None,
) -> tuple[str, bool]:
    if value is None:
        text = ""
    elif isinstance(value, bytes):
        text = value.decode(
            "utf-8",
            errors="replace",
        )
    else:
        text = value

    if len(text) <= OUTPUT_LIMIT:
        return text, False

    marker = "\n...[output truncated by NUTTZ-OS]"
    available = OUTPUT_LIMIT - len(marker)

    return (
        text[:available] + marker,
        True,
    )


def _terminate_process_group(
    process: subprocess.Popen,
) -> None:
    """
    Terminate the complete isolated process group,
    including stubborn child processes.
    """
    process_group_id = process.pid

    try:
        os.killpg(
            process_group_id,
            signal.SIGTERM,
        )
    except ProcessLookupError:
        pass

    try:
        process.wait(
            timeout=PROCESS_TERMINATION_GRACE_SECONDS,
        )
    except subprocess.TimeoutExpired:
        pass

    # Kill remaining descendants even if the parent has exited.
    try:
        os.killpg(
            process_group_id,
            signal.SIGKILL,
        )
    except ProcessLookupError:
        pass

    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass



def _reap_systemd_launcher(
    process: subprocess.Popen,
) -> None:
    """Reap the local systemd-run client after its unit is stopped."""
    try:
        process.communicate(timeout=SYSTEMD_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.communicate(timeout=2)
        except subprocess.TimeoutExpired as error:
            raise WorkspaceExecutionError(
                "systemd-run launcher could not be reaped."
            ) from error


def _verify_systemd_cgroup_empty(
    control_group: str,
) -> None:
    """
    Verify that a stopped systemd service has no remaining
    processes in its cgroup or any nested cgroup.

    A removed cgroup is acceptable. An unreadable, malformed,
    or populated cgroup is not.
    """
    if not isinstance(control_group, str):
        raise WorkspaceExecutionError(
            "Systemd returned an invalid cgroup path."
        )

    if not control_group:
        raise WorkspaceExecutionError(
            "Systemd returned an invalid cgroup path."
        )

    if (
        not control_group.startswith("/")
        or "\x00" in control_group
    ):
        raise WorkspaceExecutionError(
            "Systemd returned an invalid cgroup path."
        )

    parts = control_group.strip("/").split("/")

    if (
        not parts
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise WorkspaceExecutionError(
            "Systemd returned an unsafe cgroup path."
        )

    root_path = CGROUP_ROOT.joinpath(*parts)
    pending = [root_path]
    remaining = []

    while pending:
        current = pending.pop()

        try:
            if current.is_symlink():
                raise WorkspaceExecutionError(
                    "Systemd cgroup hierarchy contains a symlink."
                )

            entries = list(current.iterdir())
        except FileNotFoundError:
            if not current.exists():
                continue

            raise WorkspaceExecutionError(
                "Could not inspect systemd cgroup hierarchy."
            )
        except OSError as error:
            raise WorkspaceExecutionError(
                f"Could not inspect systemd cgroup hierarchy: {error}"
            ) from error

        procs_file = current / "cgroup.procs"

        try:
            if procs_file.is_symlink():
                raise WorkspaceExecutionError(
                    "Systemd cgroup process file is a symlink."
                )

            contents = procs_file.read_text(encoding="ascii")
        except FileNotFoundError as error:
            if not current.exists():
                continue

            raise WorkspaceExecutionError(
                "Could not verify systemd cgroup process membership."
            ) from error
        except OSError as error:
            raise WorkspaceExecutionError(
                f"Could not read systemd cgroup processes: {error}"
            ) from error

        for line in contents.splitlines():
            value = line.strip()

            if not value:
                continue

            if not value.isdecimal() or int(value) < 1:
                raise WorkspaceExecutionError(
                    "Systemd cgroup contains invalid process information."
                )

            remaining.append(f"{current}: {value}")

        for entry in entries:
            try:
                if entry.is_symlink():
                    raise WorkspaceExecutionError(
                        "Systemd cgroup hierarchy contains a symlink."
                    )

                if entry.is_dir():
                    pending.append(entry)

            except OSError as error:
                raise WorkspaceExecutionError(
                    f"Could not inspect systemd cgroup hierarchy: {error}"
                ) from error

    if remaining:
        raise WorkspaceExecutionError(
            "Systemd cgroup hierarchy still contains processes: "
            + ", ".join(remaining)
        )

def _stop_and_verify_systemd_unit(
    unit: str,
    launcher: subprocess.Popen,
) -> None:
    """
    Stop the transient service, reap its client, verify its
    inactive state, and verify that its cgroup is empty.
    """
    control_group = ""
    cgroup_query_error = None
    stop_error = None

    # Capture the cgroup BEFORE stopping the unit because systemd
    # may remove the cgroup immediately after successful cleanup.
    try:
        cgroup_status = subprocess.run(
            [
                SYSTEMD_CTL,
                "--user",
                "show",
                unit,
                "-p",
                "ControlGroup",
            ],
            capture_output=True,
            text=True,
            timeout=SYSTEMD_STOP_TIMEOUT_SECONDS,
            check=False,
        )

        if cgroup_status.returncode != 0:
            cgroup_query_error = (
                cgroup_status.stderr.strip()
                or "systemctl could not retrieve ControlGroup."
            )
        else:
            found_control_group = False

            for line in cgroup_status.stdout.splitlines():
                if line.startswith("ControlGroup="):
                    control_group = line.partition("=")[2].strip()
                    found_control_group = True
                    break

            if not found_control_group:
                cgroup_query_error = (
                    "systemctl returned no ControlGroup property."
                )
            # An empty ControlGroup is valid when systemd has already
            # removed the transient service's cgroup. The service state
            # below must still confirm that the unit is stopped.

    except (OSError, subprocess.TimeoutExpired) as error:
        cgroup_query_error = str(error)

    # Always attempt service termination, even if the initial
    # cgroup query failed.
    try:
        stopped = subprocess.run(
            [SYSTEMD_CTL, "--user", "stop", unit],
            capture_output=True,
            text=True,
            timeout=SYSTEMD_STOP_TIMEOUT_SECONDS,
            check=False,
        )

        if stopped.returncode != 0:
            stop_error = (
                stopped.stderr.strip()
                or f"systemctl stop exited {stopped.returncode}"
            )

    except (OSError, subprocess.TimeoutExpired) as error:
        stop_error = str(error)

    _reap_systemd_launcher(launcher)

    try:
        status = subprocess.run(
            [
                SYSTEMD_CTL,
                "--user",
                "show",
                unit,
                "-p",
                "ActiveState",
            ],
            capture_output=True,
            text=True,
            timeout=SYSTEMD_STOP_TIMEOUT_SECONDS,
            check=False,
        )

    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceExecutionError(
            f"Could not verify systemd service cleanup: {error}"
        ) from error

    if status.returncode != 0:
        raise WorkspaceExecutionError(
            "Could not verify systemd service cleanup: "
            + (status.stderr.strip() or "systemctl show failed.")
        )

    state = ""

    for line in status.stdout.splitlines():
        if line.startswith("ActiveState="):
            state = line.partition("=")[2].strip()
            break

    if state not in {"inactive", "failed"}:
        raise WorkspaceExecutionError(
            "Systemd service remains active after cleanup "
            f"(ActiveState={state or 'unknown'})."
        )

    if cgroup_query_error:
        raise WorkspaceExecutionError(
            "Could not verify systemd cgroup cleanup: "
            + cgroup_query_error
        )

    if control_group:
        _verify_systemd_cgroup_empty(control_group)

    if stop_error and not (
        "not loaded" in stop_error.lower()
        and state == "inactive"
    ):
        raise WorkspaceExecutionError(
            "systemd could not confirm service stop: " + stop_error
        )

    try:
        reset = subprocess.run(
            [SYSTEMD_CTL, "--user", "reset-failed", unit],
            capture_output=True,
            text=True,
            timeout=SYSTEMD_STOP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceExecutionError(
            f"Could not clear systemd service failure state: {error}"
        ) from error

    if reset.returncode != 0:
        reset_error = reset.stderr.strip() or "systemctl reset-failed failed."
        if not (
            "not loaded" in reset_error.lower()
            and state == "inactive"
        ):
            raise WorkspaceExecutionError(
                "Could not clear systemd service failure state: "
                + reset_error
            )


def _run_systemd_service(
    command: list[str],
    *,
    timeout: int,
    stdin: int,
    stdout: Any,
    stderr: Any,
    input_data: bytes | None = None,
    working_directory: str | None = None,
) -> subprocess.CompletedProcess:
    """
    Run an existing sandbox command inside a bounded transient
    user service. Bubblewrap remains the inner sandbox.

    The systemd service, not the systemd-run client process group,
    owns the workload's process lifecycle.
    """
    if not Path(SYSTEMD_RUN).is_file() or not Path(SYSTEMD_CTL).is_file():
        raise WorkspaceExecutionError(
            "Workspace execution denied: systemd-run and systemctl "
            "are required for process containment."
        )

    unit = f"nuttz-workspace-{uuid.uuid4().hex}.service"
    runtime_limit = timeout + SYSTEMD_RUNTIME_GRACE_SECONDS

    service_command = [
        SYSTEMD_RUN,
        "--user",
        f"--unit={unit}",
        f"--property=TasksMax={SYSTEMD_TASKS_MAX}",
        "--property=Delegate=no",
        "--property=KillMode=control-group",
        "--property=TimeoutStopSec=2s",
        "--property=SendSIGKILL=yes",
        f"--property=RuntimeMaxSec={runtime_limit}s",
        *(
            [f"--property=WorkingDirectory={working_directory}"]
            if working_directory is not None
            else []
        ),
        "--wait",
        "--pipe",
        "--quiet",
        "--",
        *command,
    ]

    try:
        launcher = subprocess.Popen(
            service_command,
            shell=False,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            close_fds=True,
            start_new_session=True,
        )
    except OSError:
        # No service was launched if Popen itself failed.
        raise

    try:
        launcher.communicate(
            input=input_data,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        try:
            _stop_and_verify_systemd_unit(unit, launcher)
        except BaseException as cleanup_error:
            raise WorkspaceExecutionError(
                "Systemd service timed out and cleanup verification "
                f"also failed: {cleanup_error}"
            ) from error
        raise subprocess.TimeoutExpired(
            service_command,
            timeout,
        ) from error
    except BaseException as error:
        try:
            _stop_and_verify_systemd_unit(unit, launcher)
        except BaseException as cleanup_error:
            raise WorkspaceExecutionError(
                f"Systemd launch failed: {error}. Cleanup verification "
                f"also failed: {cleanup_error}"
            ) from error
        raise

    # --wait should return only after the transient service exits.
    # Explicitly stop and verify anyway, so cleanup is not inferred
    # from the launcher process's exit status.
    try:
        _stop_and_verify_systemd_unit(unit, launcher)
    except BaseException as cleanup_error:
        if launcher.returncode != 0:
            raise WorkspaceExecutionError(
                f"systemd-run exited with status {launcher.returncode}; "
                "cleanup verification also failed: "
                f"{cleanup_error}"
            ) from cleanup_error
        raise

    return subprocess.CompletedProcess(
        args=service_command,
        returncode=launcher.returncode,
    )


def _validate_controlled_arguments(
    arguments: list[str] | None,
) -> list[str]:
    """Validate bounded arguments accepted by Workspace Executor."""
    if arguments is None:
        return []

    if not isinstance(arguments, list):
        raise WorkspaceExecutionError(
            "Controlled arguments must be a list."
        )

    if len(arguments) > ARGUMENT_COUNT_LIMIT:
        raise WorkspaceExecutionError(
            "Controlled argument count exceeds the "
            "Workspace Executor limit."
        )

    controlled_name_pair = (
        len(arguments) == 2
        and arguments[0] == "--name"
        and isinstance(arguments[1], str)
        and SAFE_ARGUMENT_PATTERN.fullmatch(
            arguments[1]
        )
        is not None
    )

    if controlled_name_pair:
        safe_arguments = list(arguments)
    else:
        safe_arguments = []

        for argument in arguments:
            if (
                not isinstance(argument, str)
                or SAFE_ARGUMENT_PATTERN.fullmatch(
                    argument
                )
                is None
            ):
                raise WorkspaceExecutionError(
                    "Controlled arguments may contain only bounded "
                    "letters, numbers, dots, underscores, and hyphens."
                )

            safe_arguments.append(argument)

    argument_bytes = b"\x00".join(
        argument.encode("utf-8")
        for argument in safe_arguments
    )

    if len(argument_bytes) > ARGUMENT_BYTES_LIMIT:
        raise WorkspaceExecutionError(
            "Controlled arguments exceed the Workspace Executor "
            "byte limit."
        )

    return safe_arguments


def _resolve_workspace(
    mission_id: int,
) -> tuple[str, Path]:
    workspace_name = _workspace_name(mission_id)

    root = WORKSPACE_ROOT.resolve()
    workspace = (
        WORKSPACE_ROOT / workspace_name
    ).resolve()

    try:
        workspace.relative_to(root)
    except ValueError as error:
        raise WorkspaceExecutionError(
            "Workspace escaped the Builder workspace root."
        ) from error

    if not workspace.exists():
        raise WorkspaceExecutionError(
            f'Workspace "{workspace_name}" does not exist.'
        )

    if not workspace.is_dir():
        raise WorkspaceExecutionError(
            f'Workspace "{workspace_name}" is not a directory.'
        )

    return workspace_name, workspace


def _resolve_python_artifact(
    mission_id: int,
    relative_path: str,
) -> tuple[str, Path, dict[str, Any]]:
    if not isinstance(relative_path, str):
        raise WorkspaceExecutionError(
            "Artifact path must be text."
        )

    relative_path = relative_path.strip()

    if not relative_path:
        raise WorkspaceExecutionError(
            "Artifact path cannot be empty."
        )

    if not relative_path.lower().endswith(".py"):
        raise WorkspaceExecutionError(
            "Workspace Executor v1 only executes Python .py files."
        )

    workspace_name, workspace = (
        _resolve_workspace(mission_id)
    )

    # Reuse Workspace Manager validation and artifact verification.
    artifact = read_workspace_file(
        workspace_name,
        relative_path,
    )

    target = (
        workspace / artifact["path"]
    ).resolve()

    try:
        target.relative_to(workspace)
    except ValueError as error:
        raise WorkspaceExecutionError(
            "Artifact escaped its Builder workspace."
        ) from error

    if not target.exists() or not target.is_file():
        raise WorkspaceExecutionError(
            f'Artifact "{relative_path}" does not exist.'
        )

    if target.is_symlink():
        raise WorkspaceExecutionError(
            "Symlink execution is not allowed."
        )

    return workspace_name, target, artifact


def execute_python_artifact(
    mission_id: int,
    relative_path: str,
    *,
    stdin_text: str | None = None,
    arguments: list[str] | None = None,
) -> dict[str, Any]:
    """
    Execute one verified Python artifact inside its Builder workspace.

    This executor deliberately does not accept arbitrary command strings,
    shell syntax, arguments, absolute paths, or non-Python executables.

    Optional stdin and positional arguments are bounded values supplied
    by trusted NUTTZ-OS execution policy. Their contents are not included
    directly in execution evidence.
    """
    workspace_name, target, artifact = (
        _resolve_python_artifact(
            mission_id,
            relative_path,
        )
    )

    python_executable = shutil.which(
        PYTHON_EXECUTABLE,
        path=SAFE_PATH,
    )

    if python_executable is None:
        raise WorkspaceExecutionError(
            "python3 was not found in the safe PATH."
        )

    workspace = target.parent

    # Execute from the artifact directory so simple relative imports/files
    # behave predictably without granting access through a shell.
    environment = {
        "PATH": SAFE_PATH,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUNBUFFERED": "1",
    }

    safe_arguments = _validate_controlled_arguments(
        arguments
    )

    argument_bytes = b"\x00".join(
        argument.encode("utf-8")
        for argument in safe_arguments
    )

    argument_evidence = {
        "arguments_supplied": bool(safe_arguments),
        "argument_count": len(safe_arguments),
        "arguments_sha256": (
            hashlib.sha256(argument_bytes).hexdigest()
            if safe_arguments
            else None
        ),
    }

    sandbox_root = (
        WORKSPACE_ROOT / workspace_name
    ).resolve()

    try:
        sandbox_target_relative = target.relative_to(
            sandbox_root
        )
    except ValueError as error:
        raise WorkspaceExecutionError(
            "Artifact path is outside its Builder workspace."
        ) from error

    sandbox_target = (
        Path("/workspace") / sandbox_target_relative
    )
    sandbox_import_root = sandbox_target.parent

    bwrap = shutil.which("bwrap", path=SAFE_PATH)
    prlimit = shutil.which("prlimit", path=SAFE_PATH)

    if bwrap is None or prlimit is None:
        raise WorkspaceExecutionError(
            "Sandbox execution denied: Bubblewrap and prlimit "
            "are both required."
        )

    resolved_python = Path(python_executable).resolve()

    if not resolved_python.is_relative_to(Path("/usr")):
        raise WorkspaceExecutionError(
            "Sandbox execution denied: Python interpreter "
            "must be located under /usr."
        )

    python_executable = str(resolved_python)

    command = [
        bwrap,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/lib64", "/lib64",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--dir", "/workspace",
        "--bind", str(sandbox_root), "/workspace",
        "--chdir", str(sandbox_import_root),
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "LC_ALL", "C.UTF-8",
        "--setenv", "PYTHONIOENCODING", "utf-8",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--setenv", "PYTHONNOUSERSITE", "1",
        "--setenv", "PYTHONUNBUFFERED", "1",
        "--",
        "/usr/bin/prlimit",
        "--cpu=15:16",
        "--as=1073741824",
        "--fsize=10485760",
        "--nofile=64",
        "--core=0",
        "--",
        python_executable,
        "-I",
        "-B",
        "-c",
        PYTHON_WORKSPACE_BOOTSTRAP,
        str(sandbox_target),
        str(sandbox_import_root),
        *safe_arguments,
    ]

    evidence_command = list(command)

    if safe_arguments:
        evidence_command[-len(safe_arguments):] = [
            "<controlled-argument>"
            for _ in safe_arguments
        ]

    if stdin_text is not None:
        if not isinstance(stdin_text, str):
            raise WorkspaceExecutionError(
                "Controlled stdin must be text."
            )

        if "\x00" in stdin_text:
            raise WorkspaceExecutionError(
                "Controlled stdin contains an invalid character."
            )

        stdin_bytes = stdin_text.encode("utf-8")

        if len(stdin_bytes) > STDIN_LIMIT_BYTES:
            raise WorkspaceExecutionError(
                "Controlled stdin exceeds the Workspace Executor limit."
            )
    else:
        stdin_bytes = b""

    stdin_evidence = {
        "stdin_supplied": stdin_text is not None,
        "stdin_size_bytes": len(stdin_bytes),
        "stdin_sha256": (
            hashlib.sha256(stdin_bytes).hexdigest()
            if stdin_text is not None
            else None
        ),
    }

    started = time.monotonic()

    stdout_file = tempfile.TemporaryFile()
    stderr_file = tempfile.TemporaryFile()

    try:
        completed = _run_systemd_service(
            command,
            timeout=EXECUTION_TIMEOUT_SECONDS,
            stdin=(
                subprocess.DEVNULL
                if stdin_text is None
                else subprocess.PIPE
            ),
            stdout=stdout_file,
            stderr=stderr_file,
            input_data=(
                stdin_bytes
                if stdin_text is not None
                else None
            ),
        )

        duration_ms = int(
            (time.monotonic() - started) * 1000
        )

        stdout_file.seek(0)
        stderr_file.seek(0)

        stdout, stdout_truncated = _limit_output(
            stdout_file.read(OUTPUT_LIMIT + 1),
        )

        stderr, stderr_truncated = _limit_output(
            stderr_file.read(OUTPUT_LIMIT + 1),
        )

        verified = (
            completed.returncode == 0
        )

        return {
            "type": "builder_workspace_execution",
            "verified": verified,
            "mission_id": mission_id,
            "workspace": workspace_name,
            "artifact": artifact["path"],
            "artifact_sha256": artifact["sha256"],
            "artifact_size_bytes": artifact["size_bytes"],
            **stdin_evidence,
            **argument_evidence,
            "interpreter": python_executable,
            "command": evidence_command,
            "status": (
                "success"
                if verified
                else "error"
            ),
            "exit_code": completed.returncode,
            "duration_ms": duration_ms,
            "timeout_seconds": EXECUTION_TIMEOUT_SECONDS,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": (
                stdout_truncated
                or stderr_truncated
            ),
        }

    except subprocess.TimeoutExpired as error:
        duration_ms = int(
            (time.monotonic() - started) * 1000
        )

        stdout_file.seek(0)
        stderr_file.seek(0)

        stdout, stdout_truncated = _limit_output(
            stdout_file.read(OUTPUT_LIMIT + 1),
        )

        stderr, stderr_truncated = _limit_output(
            stderr_file.read(OUTPUT_LIMIT + 1),
        )

        return {
            "type": "builder_workspace_execution",
            "verified": False,
            "mission_id": mission_id,
            "workspace": workspace_name,
            "artifact": artifact["path"],
            "artifact_sha256": artifact["sha256"],
            "artifact_size_bytes": artifact["size_bytes"],
            **stdin_evidence,
            **argument_evidence,
            "interpreter": python_executable,
            "command": evidence_command,
            "status": "timeout",
            "exit_code": None,
            "duration_ms": duration_ms,
            "timeout_seconds": EXECUTION_TIMEOUT_SECONDS,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": (
                stdout_truncated
                or stderr_truncated
            ),
            "error": "Artifact execution exceeded its timeout.",
        }

    except OSError as error:
        duration_ms = int(
            (time.monotonic() - started) * 1000
        )

        return {
            "type": "builder_workspace_execution",
            "verified": False,
            "mission_id": mission_id,
            "workspace": workspace_name,
            "artifact": artifact["path"],
            "artifact_sha256": artifact["sha256"],
            "artifact_size_bytes": artifact["size_bytes"],
            **stdin_evidence,
            **argument_evidence,
            "interpreter": python_executable,
            "command": evidence_command,
            "status": "error",
            "exit_code": None,
            "duration_ms": duration_ms,
            "timeout_seconds": EXECUTION_TIMEOUT_SECONDS,
            "stdout": "",
            "stderr": "",
            "truncated": False,
            "error": str(error),
        }

    finally:
        stdout_file.close()
        stderr_file.close()



def execute_python_artifact_sequence(
    mission_id: int,
    relative_path: str,
    argument_steps: list[list[str]],
) -> dict[str, Any]:
    """
    Execute a bounded sequence of verified Python artifact invocations.

    Each step is a separate process executed through the existing
    Workspace Executor. Steps share the same Builder workspace so
    filesystem-backed state can persist between invocations.
    """
    if not isinstance(argument_steps, list):
        raise WorkspaceExecutionError(
            "Controlled execution sequence must be a list."
        )

    if not 1 <= len(argument_steps) <= 4:
        raise WorkspaceExecutionError(
            "Controlled execution sequence must contain "
            "between 1 and 4 steps."
        )

    steps: list[dict[str, Any]] = []

    for arguments in argument_steps:
        if not isinstance(arguments, list):
            raise WorkspaceExecutionError(
                "Each controlled execution sequence step "
                "must contain an argument list."
            )

        evidence = execute_python_artifact(
            mission_id,
            relative_path,
            arguments=arguments,
        )

        steps.append(evidence)

        if (
            evidence.get("verified") is not True
            or evidence.get("exit_code") != 0
        ):
            break

    verified = (
        len(steps) == len(argument_steps)
        and all(
            step.get("verified") is True
            and step.get("exit_code") == 0
            for step in steps
        )
    )

    final_step = steps[-1] if steps else {}

    return {
        "verified": verified,
        "step_count": len(steps),
        "requested_step_count": len(argument_steps),
        "steps": steps,
        "exit_code": final_step.get("exit_code"),
        "stdout": final_step.get("stdout", ""),
        "stderr": final_step.get("stderr", ""),
        "workspace": final_step.get("workspace"),
        "artifact": final_step.get(
            "artifact",
            relative_path,
        ),
        "artifact_sha256": final_step.get(
            "artifact_sha256"
        ),
        "artifact_size_bytes": final_step.get(
            "artifact_size_bytes"
        ),
    }


SERVICE_READY_TIMEOUT_SECONDS: Final = 5
SERVICE_REQUEST_TIMEOUT_SECONDS: Final = 3
SERVICE_STOP_TIMEOUT_SECONDS: Final = 3
SERVICE_CHECK_LIMIT: Final = 8

SAFE_HTTP_PATH_PATTERN: Final = re.compile(
    r"^/[A-Za-z0-9_./-]{0,255}$"
)

HTTP_SERVICE_BOOTSTRAP: Final = (
    "import sys, uvicorn; "
    "workspace = sys.argv[1]; "
    "module = sys.argv[2]; "
    "port = int(sys.argv[3]); "
    "sys.path.insert(0, workspace); "
    "uvicorn.run("
    "f'{module}:app', "
    "host='127.0.0.1', "
    "port=port, "
    "log_level='warning', "
    "access_log=False"
    ")"
)


def _allocate_loopback_port() -> int:
    import socket

    with socket.socket(
        socket.AF_INET,
        socket.SOCK_STREAM,
    ) as listener:
        listener.bind(("127.0.0.1", 0))
        port = int(listener.getsockname()[1])

    if port == 8000:
        return _allocate_loopback_port()

    return port


def _wait_for_loopback_service(
    process: subprocess.Popen,
    port: int,
) -> None:
    import socket

    deadline = (
        time.monotonic()
        + SERVICE_READY_TIMEOUT_SECONDS
    )

    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise WorkspaceExecutionError(
                "HTTP service exited before becoming ready."
            )

        try:
            with socket.create_connection(
                ("127.0.0.1", port),
                timeout=0.2,
            ):
                return
        except OSError:
            time.sleep(0.05)

    raise WorkspaceExecutionError(
        "HTTP service did not become ready before timeout."
    )


def _stop_http_service(
    process: subprocess.Popen,
) -> tuple[str, str]:
    import signal

    if process.poll() is None:
        try:
            os.killpg(
                process.pid,
                signal.SIGTERM,
            )
        except ProcessLookupError:
            pass

    try:
        stdout, stderr = process.communicate(
            timeout=SERVICE_STOP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        try:
            os.killpg(
                process.pid,
                signal.SIGKILL,
            )
        except ProcessLookupError:
            pass

        stdout, stderr = process.communicate()

    limited_stdout, _ = _limit_output(stdout)
    limited_stderr, _ = _limit_output(stderr)

    return limited_stdout, limited_stderr


def _validate_http_service_checks(
    checks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(checks, list):
        raise WorkspaceExecutionError(
            "HTTP service checks must be a list."
        )

    if not 1 <= len(checks) <= SERVICE_CHECK_LIMIT:
        raise WorkspaceExecutionError(
            "HTTP service checks must contain between "
            "1 and 8 checks."
        )

    validated = []

    for check in checks:
        if not isinstance(check, dict):
            raise WorkspaceExecutionError(
                "Each HTTP service check must be an object."
            )

        method = str(
            check.get("method", "")
        ).upper()

        if method not in {"GET", "POST"}:
            raise WorkspaceExecutionError(
                "HTTP service checks support only GET and POST."
            )

        path = check.get("path")

        if (
            not isinstance(path, str)
            or SAFE_HTTP_PATH_PATTERN.fullmatch(path) is None
            or ".." in path
        ):
            raise WorkspaceExecutionError(
                "HTTP service check path is not allowed."
            )

        expected_status = check.get(
            "expected_status",
            200,
        )

        if (
            isinstance(expected_status, bool)
            or not isinstance(expected_status, int)
            or not 100 <= expected_status <= 599
        ):
            raise WorkspaceExecutionError(
                "HTTP service expected status is invalid."
            )

        restart_before = check.get(
            "restart_before",
            False,
        )

        if not isinstance(restart_before, bool):
            raise WorkspaceExecutionError(
                "HTTP service restart flag must be boolean."
            )

        json_body = check.get("json_body")

        if (
            json_body is not None
            and not isinstance(
                json_body,
                (dict, list),
            )
        ):
            raise WorkspaceExecutionError(
                "HTTP service JSON body must be an object or list."
            )

        validated.append(
            {
                "method": method,
                "path": path,
                "json_body": json_body,
                "expected_status": expected_status,
                "has_expected_json": (
                    "expected_json" in check
                ),
                "expected_json": check.get(
                    "expected_json"
                ),
                "restart_before": restart_before,
            }
        )

    return validated



def execute_loopback_http_service_checks(
    mission_id: int,
    relative_path: str,
    checks: list[dict[str, Any]],
    *,
    expected_sha256: str | None = None,
    expected_size_bytes: int | None = None,
) -> dict[str, Any]:
    """Verify a Python ASGI service inside a private Bubblewrap sandbox."""
    import json
    import sys

    workspace_name, target, artifact = (
        _resolve_python_artifact(mission_id, relative_path)
    )

    validated_checks = _validate_http_service_checks(checks)

    if expected_sha256 is not None:
        if (
            not isinstance(expected_sha256, str)
            or len(expected_sha256) != 64
        ):
            raise WorkspaceExecutionError(
                "HTTP service expected SHA256 is invalid."
            )
        if artifact["sha256"] != expected_sha256:
            raise WorkspaceExecutionError(
                "HTTP service launch denied: entrypoint SHA256 "
                "does not match verified Builder evidence."
            )

    if expected_size_bytes is not None:
        if (
            not isinstance(expected_size_bytes, int)
            or expected_size_bytes < 0
        ):
            raise WorkspaceExecutionError(
                "HTTP service expected size is invalid."
            )
        if artifact["size_bytes"] != expected_size_bytes:
            raise WorkspaceExecutionError(
                "HTTP service launch denied: entrypoint size "
                "does not match verified Builder evidence."
            )

    sandbox_root = (
        WORKSPACE_ROOT / workspace_name
    ).resolve()

    if (
        not target.stem.isidentifier()
        or target.parent != sandbox_root
    ):
        raise WorkspaceExecutionError(
            "HTTP service entrypoint must be a top-level "
            "Python module."
        )

    python_executable = shutil.which(
        PYTHON_EXECUTABLE,
        path=SAFE_PATH,
    )
    bwrap = shutil.which("bwrap", path=SAFE_PATH)
    prlimit = shutil.which("prlimit", path=SAFE_PATH)

    if python_executable is None or bwrap is None or prlimit is None:
        raise WorkspaceExecutionError(
            "HTTP sandbox execution denied: Python, Bubblewrap, "
            "and prlimit are required."
        )

    resolved_python = Path(python_executable).resolve()
    if not resolved_python.is_relative_to(Path("/usr")):
        raise WorkspaceExecutionError(
            "HTTP sandbox execution denied: Python must be located under /usr."
        )

    site_packages = (
        Path(sys.prefix).resolve()
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    runner_path = Path(__file__).with_name(
        "http_sandbox_runner.py"
    ).resolve()

    if not site_packages.is_dir():
        raise WorkspaceExecutionError(
            "HTTP sandbox execution denied: backend site-packages "
            "directory is unavailable."
        )
    if not runner_path.is_file():
        raise WorkspaceExecutionError(
            "HTTP sandbox execution denied: trusted HTTP runner "
            "is unavailable."
        )

    payload = json.dumps(
        validated_checks,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    if len(payload) > 65536:
        raise WorkspaceExecutionError(
            "HTTP service checks exceed the 64 KB input limit."
        )

    command = [
        bwrap,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/lib64", "/lib64",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--dir", "/opt",
        "--dir", "/opt/nuttz",
        "--ro-bind", str(site_packages), "/opt/nuttz/site-packages",
        "--ro-bind", str(runner_path), "/opt/nuttz/http_sandbox_runner.py",
        "--dir", "/workspace",
        "--bind", str(sandbox_root), "/workspace",
        "--chdir", "/workspace",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "LC_ALL", "C.UTF-8",
        "--setenv", "PYTHONIOENCODING", "utf-8",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--",
        prlimit,
        "--cpu=15:16",
        "--as=1073741824",
        "--fsize=10485760",
        "--nofile=64",
        "--core=0",
        "--",
        str(resolved_python),
        "-I",
        "-B",
        "/opt/nuttz/http_sandbox_runner.py",
        target.stem,
    ]

    started = time.monotonic()

    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        try:
            completed = _run_systemd_service(
                command,
                timeout=HTTP_RUNNER_TIMEOUT_SECONDS,
                stdin=subprocess.PIPE,
                stdout=stdout_file,
                stderr=stderr_file,
                input_data=payload,
            )
        except subprocess.TimeoutExpired as error:
            raise WorkspaceExecutionError(
                "HTTP sandbox runner exceeded its "
                f"{HTTP_RUNNER_TIMEOUT_SECONDS}-second "
                "wall timeout. Systemd service stopped."
            ) from error
        except (OSError, WorkspaceExecutionError) as error:
            raise WorkspaceExecutionError(
                f"HTTP sandbox could not start or be contained: {error}"
            ) from error

        stdout_file.seek(0)
        stderr_file.seek(0)
        raw_output = stdout_file.read(262144)
        runner_stderr, _ = _limit_output(
            stderr_file.read(OUTPUT_LIMIT + 1)
        )

    try:
        result = json.loads(
            raw_output.decode("utf-8", errors="replace")
        )
    except (ValueError, UnicodeError) as error:
        raise WorkspaceExecutionError(
            "HTTP sandbox runner returned invalid evidence. "
            + runner_stderr
        ) from error

    if not isinstance(result, dict):
        raise WorkspaceExecutionError(
            "HTTP sandbox runner returned an invalid evidence object."
        )

    if result.get("runner_error"):
        raise WorkspaceExecutionError(
            "HTTP sandbox runner failed: "
            + str(result["runner_error"])
        )

    if completed.returncode != 0:
        raise WorkspaceExecutionError(
            "HTTP sandbox runner exited unexpectedly. "
            + runner_stderr
        )

    result.update({
        "type": "builder_workspace_http_service",
        "mission_id": mission_id,
        "workspace": workspace_name,
        "artifact": artifact["path"],
        "artifact_sha256": artifact["sha256"],
        "artifact_size_bytes": artifact["size_bytes"],
        "interpreter": str(resolved_python),
        "host": "127.0.0.1",
        "ephemeral_port": True,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "timeout_seconds": 60,
    })

    return result

def verify_project_manifest(
    mission_id: int,
) -> dict[str, Any]:
    """
    Launch a project strictly from its NUTTZ-generated manifest.

    The caller supplies only a mission ID. No command, executable,
    arguments, or artifact path can be supplied through the API.
    """
    import json

    from services.workspace_manager import (
        PROJECT_MANIFEST_PATH,
        _is_runtime_state_path,
    )

    workspace_name = _workspace_name(mission_id)

    try:
        manifest_file = read_workspace_file(
            workspace_name,
            PROJECT_MANIFEST_PATH,
        )
    except Exception as error:
        raise WorkspaceExecutionError(
            "Verified project manifest could not be read."
        ) from error

    try:
        manifest = json.loads(
            manifest_file["content"]
        )
    except (
        json.JSONDecodeError,
        TypeError,
    ) as error:
        raise WorkspaceExecutionError(
            "Project manifest is not valid JSON."
        ) from error

    if not isinstance(manifest, dict):
        raise WorkspaceExecutionError(
            "Project manifest must contain an object."
        )

    schema_version = manifest.get("schema_version")

    if schema_version == 2:
        # Legacy verified manifests were CLI-only and did not
        # carry an explicit launch_type field.
        launch_type = "python-cli"

    elif schema_version == 3:
        launch_type = manifest.get("launch_type")

        if launch_type not in {
            "python-cli",
            "python-asgi",
        }:
            raise WorkspaceExecutionError(
                "Project manifest launch type is invalid."
            )

    else:
        raise WorkspaceExecutionError(
            "Unsupported project manifest schema."
        )

    if manifest.get("mission_id") != mission_id:
        raise WorkspaceExecutionError(
            "Project manifest mission ID does not match."
        )

    if manifest.get("name") != workspace_name:
        raise WorkspaceExecutionError(
            "Project manifest workspace does not match."
        )

    if manifest.get("runtime") != "python":
        raise WorkspaceExecutionError(
            "Workspace Executor v1 only launches Python projects."
        )

    verification = manifest.get("verification")

    if (
        not isinstance(verification, dict)
        or verification.get("verified") is not True
        or verification.get("source")
        != "Workspace Executor"
    ):
        raise WorkspaceExecutionError(
            "Project manifest is not verified."
        )

    entrypoint = manifest.get("entrypoint")

    if not isinstance(entrypoint, str):
        raise WorkspaceExecutionError(
            "Project manifest entrypoint is invalid."
        )

    project_files = manifest.get("files")

    if (
        not isinstance(project_files, list)
        or not project_files
    ):
        raise WorkspaceExecutionError(
            "Project manifest file set is invalid."
        )

    expected_files = {}

    for file_record in project_files:
        if not isinstance(file_record, dict):
            raise WorkspaceExecutionError(
                "Project manifest contains an invalid "
                "file record."
            )

        file_path = file_record.get("path")
        file_sha256 = file_record.get("sha256")
        file_size = file_record.get("size_bytes")

        if (
            not isinstance(file_path, str)
            or not file_path
            or file_path == PROJECT_MANIFEST_PATH
        ):
            raise WorkspaceExecutionError(
                "Project manifest contains an invalid "
                "file path."
            )

        if file_path in expected_files:
            raise WorkspaceExecutionError(
                "Project manifest contains duplicate "
                "file paths."
            )

        if (
            not isinstance(file_sha256, str)
            or len(file_sha256) != 64
        ):
            raise WorkspaceExecutionError(
                "Project manifest contains an invalid "
                "file SHA256."
            )

        if (
            not isinstance(file_size, int)
            or file_size < 0
        ):
            raise WorkspaceExecutionError(
                "Project manifest contains an invalid "
                "file size."
            )

        expected_files[file_path] = {
            "sha256": file_sha256,
            "size_bytes": file_size,
        }

    from services.workspace_manager import (
        list_workspace_files,
    )

    current_listing = list_workspace_files(
        workspace_name,
    )

    if current_listing["truncated"]:
        raise WorkspaceExecutionError(
            "Project launch denied: workspace file listing "
            "is truncated."
        )

    current_paths = {
        item["path"]
        for item in current_listing["files"]
        if (
            item["path"] != PROJECT_MANIFEST_PATH
            and not _is_runtime_state_path(item["path"])
        )
    }

    expected_paths = set(expected_files)

    if current_paths != expected_paths:
        added = sorted(
            current_paths - expected_paths
        )
        missing = sorted(
            expected_paths - current_paths
        )

        details = []

        if added:
            details.append(
                "unexpected files: " + ", ".join(added)
            )

        if missing:
            details.append(
                "missing files: " + ", ".join(missing)
            )

        raise WorkspaceExecutionError(
            "Project launch denied: workspace file set "
            "no longer matches the verified manifest"
            + (
                " (" + "; ".join(details) + ")"
                if details
                else ""
            )
            + "."
        )

    verified_files = []

    for file_path in sorted(expected_files):
        expected = expected_files[file_path]

        current_file = read_workspace_file(
            workspace_name,
            file_path,
        )

        if (
            current_file["sha256"]
            != expected["sha256"]
        ):
            raise WorkspaceExecutionError(
                "Project launch denied: file SHA256 "
                f"changed for {file_path}."
            )

        if (
            current_file["size_bytes"]
            != expected["size_bytes"]
        ):
            raise WorkspaceExecutionError(
                "Project launch denied: file size "
                f"changed for {file_path}."
            )

        verified_files.append(
            {
                "path": file_path,
                "sha256": current_file["sha256"],
                "size_bytes": current_file["size_bytes"],
            }
        )

    artifact_record = manifest.get("artifact")

    if not isinstance(artifact_record, dict):
        raise WorkspaceExecutionError(
            "Project manifest artifact record is invalid."
        )

    if artifact_record.get("path") != entrypoint:
        raise WorkspaceExecutionError(
            "Project manifest artifact path does not match "
            "the entrypoint."
        )

    expected_sha256 = artifact_record.get(
        "sha256"
    )

    expected_size = artifact_record.get(
        "size_bytes"
    )

    if (
        not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
    ):
        raise WorkspaceExecutionError(
            "Project manifest artifact SHA256 is invalid."
        )

    if (
        not isinstance(expected_size, int)
        or expected_size < 0
    ):
        raise WorkspaceExecutionError(
            "Project manifest artifact size is invalid."
        )

    artifact = read_workspace_file(
        workspace_name,
        entrypoint,
    )

    if artifact["sha256"] != expected_sha256:
        raise WorkspaceExecutionError(
            "Project launch denied: entrypoint SHA256 "
            "no longer matches the verified manifest."
        )

    if artifact["size_bytes"] != expected_size:
        raise WorkspaceExecutionError(
            "Project launch denied: entrypoint size "
            "no longer matches the verified manifest."
        )

    run_command = manifest.get("run_command")

    if launch_type == "python-cli":
        approved_run_prefix = [
            "python3",
            "-I",
            "-B",
            entrypoint,
        ]

        if (
            not isinstance(run_command, list)
            or run_command[:4] != approved_run_prefix
        ):
            raise WorkspaceExecutionError(
                "Project manifest run command is not an approved "
                "Workspace Executor command."
            )

        try:
            manifest_arguments = _validate_controlled_arguments(
                run_command[4:]
            )
        except WorkspaceExecutionError as error:
            raise WorkspaceExecutionError(
                "Project manifest controlled arguments are invalid."
            ) from error

    else:
        if run_command != [
            "python-asgi",
            entrypoint,
        ]:
            raise WorkspaceExecutionError(
                "Project manifest ASGI launch command is invalid."
            )

        manifest_arguments = []

    return {
        "type": "builder_project_manifest_verification",
        "verified_manifest": True,
        "mission_id": mission_id,
        "workspace": workspace_name,
        "manifest": {
            "path": PROJECT_MANIFEST_PATH,
            "sha256": manifest_file["sha256"],
        },
        "entrypoint": entrypoint,
        "launch_type": launch_type,
        "artifact_sha256": artifact["sha256"],
        "artifact_size_bytes": artifact["size_bytes"],
        "verified_files": verified_files,
        "verified_file_count": len(verified_files),
        "arguments": manifest_arguments,
    }


def launch_verified_project(
    mission_id: int,
) -> dict[str, Any]:
    """
    Launch a project only after its NUTTZ-generated manifest passes
    the reusable Workspace Executor verification gate.
    """
    verification = verify_project_manifest(
        mission_id
    )

    if verification["launch_type"] != "python-cli":
        raise WorkspaceExecutionError(
            "Verified ASGI projects require the managed "
            "HTTP service launcher."
        )

    execution = execute_python_artifact(
        mission_id,
        verification["entrypoint"],
        arguments=verification["arguments"],
    )

    return {
        "type": "builder_project_launch",
        "verified_manifest": True,
        "mission_id": mission_id,
        "workspace": verification["workspace"],
        "manifest": verification["manifest"],
        "entrypoint": verification["entrypoint"],
        "artifact_sha256": verification[
            "artifact_sha256"
        ],
        "verified_files": verification[
            "verified_files"
        ],
        "verified_file_count": verification[
            "verified_file_count"
        ],
        "execution": execution,
        "success": execution.get("verified") is True,
    }
