from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Final


SAFE_PATH: Final = (
    "/usr/local/sbin:/usr/local/bin:"
    "/usr/sbin:/usr/bin:/sbin:/bin"
)

DEFAULT_TIMEOUT_SECONDS: Final = 15
OUTPUT_LIMIT: Final = 6000
PROCESS_TERMINATION_GRACE_SECONDS: Final = 1


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    executable: str
    arguments: tuple[str, ...]
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS


TOOLS: Final[dict[str, ToolDefinition]] = {
    "system.kernel": ToolDefinition(
        "system.kernel",
        "Display the operating-system kernel information.",
        "uname",
        ("-a",),
    ),
    "system.uptime": ToolDefinition(
        "system.uptime",
        "Display system uptime and load averages.",
        "uptime",
        (),
    ),
    "system.disk": ToolDefinition(
        "system.disk",
        "Display mounted filesystem usage.",
        "df",
        ("-h", "--output=source,fstype,size,used,avail,pcent,target"),
    ),
    "system.memory": ToolDefinition(
        "system.memory",
        "Display system memory usage.",
        "free",
        ("-h",),
    ),
    "python.version": ToolDefinition(
        "python.version",
        "Display the installed Python version.",
        "python3",
        ("--version",),
    ),
    "docker.version": ToolDefinition(
        "docker.version",
        "Display the installed Docker client version.",
        "docker",
        ("--version",),
    ),
    "virtualbox.version": ToolDefinition(
        "virtualbox.version",
        "Display the installed VirtualBox version.",
        "VBoxManage",
        ("--version",),
    ),
    "pytest.version": ToolDefinition(
        "pytest.version",
        "Display the installed pytest version.",
        "pytest",
        ("--version",),
    ),
}


def _resolve_executable(executable: str) -> str | None:
    return shutil.which(executable, path=SAFE_PATH)


def _limit_output(value: str) -> tuple[str, bool]:
    if len(value) <= OUTPUT_LIMIT:
        return value, False

    marker = "\n...[output truncated by NUTTZ-OS]"
    available = OUTPUT_LIMIT - len(marker)
    return value[:available] + marker, True


def _read_bounded(stream, result: bytearray) -> None:
    """Drain a pipe completely while retaining at most OUTPUT_LIMIT + 1."""
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break

            remaining = OUTPUT_LIMIT + 1 - len(result)
            if remaining > 0:
                result.extend(chunk[:remaining])
    except (OSError, ValueError):
        pass


def _terminate_process_group(process: subprocess.Popen) -> None:
    """Terminate the isolated process group, including stubborn descendants."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass

    try:
        process.wait(timeout=PROCESS_TERMINATION_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass

    # Send SIGKILL even if the group leader exited: descendants may remain.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass

    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def list_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "available": _resolve_executable(tool.executable) is not None,
        }
        for tool in TOOLS.values()
    ]


def run_tool(tool_name: str) -> dict[str, Any]:
    tool = TOOLS.get(tool_name)

    if tool is None:
        return {
            "tool": tool_name,
            "status": "denied",
            "error": "Tool is not in the NUTTZ-OS allowlist.",
        }

    executable = _resolve_executable(tool.executable)
    command = [executable or tool.executable, *tool.arguments]

    if executable is None:
        return {
            "tool": tool.name,
            "description": tool.description,
            "status": "unavailable",
            "command": command,
            "exit_code": None,
            "duration_ms": 0,
            "timeout_seconds": tool.timeout_seconds,
            "stdout": "",
            "stderr": "",
            "truncated": False,
            "error": f"{tool.executable} was not found in the safe PATH.",
        }

    environment = {
        "PATH": SAFE_PATH,
        "LANG": "C",
        "LC_ALL": "C",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }

    started = time.monotonic()
    stdout_bytes = bytearray()
    stderr_bytes = bytearray()
    process = None
    timed_out = False

    try:
        process = subprocess.Popen(
            [executable, *tool.arguments],
            shell=False,
            cwd="/tmp",
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
        )

        stdout_thread = threading.Thread(
            target=_read_bounded,
            args=(process.stdout, stdout_bytes),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_read_bounded,
            args=(process.stderr, stderr_bytes),
            daemon=True,
        )

        stdout_thread.start()
        stderr_thread.start()

        try:
            process.wait(timeout=tool.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True

        # Also clean up descendants when the main tool exits normally.
        # A child may have inherited stdout/stderr and outlived its parent.
        _terminate_process_group(process)

        stdout_thread.join(timeout=2)
        stderr_thread.join(timeout=2)

        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()

        stdout_text = bytes(stdout_bytes).decode(
            "utf-8", errors="replace"
        )
        stderr_text = bytes(stderr_bytes).decode(
            "utf-8", errors="replace"
        )

        stdout, stdout_truncated = _limit_output(stdout_text)
        stderr, stderr_truncated = _limit_output(stderr_text)

        duration_ms = int((time.monotonic() - started) * 1000)

        if timed_out:
            return {
                "tool": tool.name,
                "description": tool.description,
                "status": "timeout",
                "command": command,
                "exit_code": None,
                "duration_ms": duration_ms,
                "timeout_seconds": tool.timeout_seconds,
                "stdout": stdout,
                "stderr": stderr,
                "truncated": stdout_truncated or stderr_truncated,
                "error": "Tool execution exceeded its timeout.",
            }

        return {
            "tool": tool.name,
            "description": tool.description,
            "status": "success" if process.returncode == 0 else "error",
            "command": command,
            "exit_code": process.returncode,
            "duration_ms": duration_ms,
            "timeout_seconds": tool.timeout_seconds,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": stdout_truncated or stderr_truncated,
        }

    except OSError as error:
        if process is not None:
            _terminate_process_group(process)

        return {
            "tool": tool.name,
            "description": tool.description,
            "status": "error",
            "command": command,
            "exit_code": None,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "timeout_seconds": tool.timeout_seconds,
            "stdout": "",
            "stderr": "",
            "truncated": False,
            "error": str(error),
        }
