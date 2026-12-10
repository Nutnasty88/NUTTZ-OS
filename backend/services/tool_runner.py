from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Final

from services.workspace_executor import (
    WorkspaceExecutionError,
    _run_systemd_service,
)


SAFE_PATH: Final = (
    "/usr/local/sbin:/usr/local/bin:"
    "/usr/sbin:/usr/bin:/sbin:/bin"
)

DEFAULT_TIMEOUT_SECONDS: Final = 15
OUTPUT_LIMIT: Final = 6000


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

    service_command = [
        "/usr/bin/env",
        "-i",
        *(f"{key}={value}" for key, value in environment.items()),
        *command,
    ]

    started = time.monotonic()
    timed_out = False
    execution_error = None
    completed = None
    stdout_text = ""
    stderr_text = ""

    try:
        with tempfile.TemporaryFile(mode="w+b") as stdout_file:
            with tempfile.TemporaryFile(mode="w+b") as stderr_file:
                try:
                    completed = _run_systemd_service(
                        service_command,
                        timeout=tool.timeout_seconds,
                        stdin=subprocess.DEVNULL,
                        stdout=stdout_file,
                        stderr=stderr_file,
                        working_directory="/tmp",
                    )
                except subprocess.TimeoutExpired:
                    timed_out = True
                except (OSError, WorkspaceExecutionError) as error:
                    execution_error = str(error)

                stdout_file.seek(0)
                stderr_file.seek(0)
                stdout_text = stdout_file.read(OUTPUT_LIMIT + 1).decode(
                    "utf-8", errors="replace"
                )
                stderr_text = stderr_file.read(OUTPUT_LIMIT + 1).decode(
                    "utf-8", errors="replace"
                )
    except OSError as error:
        execution_error = str(error)

    stdout, stdout_truncated = _limit_output(stdout_text)
    stderr, stderr_truncated = _limit_output(stderr_text)
    duration_ms = int((time.monotonic() - started) * 1000)
    truncated = stdout_truncated or stderr_truncated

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
            "truncated": truncated,
            "error": "Tool execution exceeded its timeout.",
        }

    if execution_error is not None:
        return {
            "tool": tool.name,
            "description": tool.description,
            "status": "error",
            "command": command,
            "exit_code": None,
            "duration_ms": duration_ms,
            "timeout_seconds": tool.timeout_seconds,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": truncated,
            "error": execution_error,
        }

    return {
        "tool": tool.name,
        "description": tool.description,
        "status": "success" if completed.returncode == 0 else "error",
        "command": command,
        "exit_code": completed.returncode,
        "duration_ms": duration_ms,
        "timeout_seconds": tool.timeout_seconds,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": truncated,
    }
