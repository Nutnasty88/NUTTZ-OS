import os
import sys
import time

from services import tool_runner


def _install_tool(monkeypatch, executable, arguments, timeout=5):
    tool = tool_runner.ToolDefinition(
        name="test.tool",
        description="Test-only diagnostic command.",
        executable=executable,
        arguments=tuple(arguments),
        timeout_seconds=timeout,
    )
    monkeypatch.setattr(
        tool_runner,
        "TOOLS",
        {"test.tool": tool},
    )
    monkeypatch.setattr(
        tool_runner,
        "_resolve_executable",
        lambda _: sys.executable,
    )


def test_unknown_tool_is_denied():
    result = tool_runner.run_tool("not.allowlisted")

    assert result["status"] == "denied"
    assert result["exit_code"] if "exit_code" in result else None is None


def test_safe_tool_returns_success(monkeypatch):
    _install_tool(
        monkeypatch,
        "python",
        ("-c", "print('SAFE TOOL OK')"),
    )

    result = tool_runner.run_tool("test.tool")

    assert result["status"] == "success"
    assert result["exit_code"] == 0
    assert result["stdout"].strip() == "SAFE TOOL OK"


def test_safe_tool_bounds_stdout_and_stderr(monkeypatch):
    monkeypatch.setattr(tool_runner, "OUTPUT_LIMIT", 128)

    _install_tool(
        monkeypatch,
        "python",
        (
            "-c",
            "import sys; print('X' * 10000); "
            "print('Y' * 10000, file=sys.stderr)",
        ),
    )

    result = tool_runner.run_tool("test.tool")

    assert result["status"] == "success"
    assert result["truncated"] is True
    assert len(result["stdout"]) == 128
    assert len(result["stderr"]) == 128
    assert result["stdout"].endswith(
        "...[output truncated by NUTTZ-OS]"
    )


def test_safe_tool_timeout_kills_stubborn_descendant(
    monkeypatch,
    tmp_path,
):
    pid_file = tmp_path / "child.pid"
    ticks_file = tmp_path / "child_ticks.txt"

    child_code = (
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(pid_file)!r}, 'w').write(str(__import__('os').getpid()))\n"
        f"with open({str(ticks_file)!r}, 'a', buffering=1) as stream:\n"
        "    while True:\n"
        "        stream.write('tick\\n')\n"
        "        time.sleep(0.05)\n"
    )

    parent_code = (
        "import subprocess, sys, time\n"
        f"child = {child_code!r}\n"
        "subprocess.Popen([sys.executable, '-c', child])\n"
        f"deadline = time.monotonic() + 3\n"
        f"while not __import__('os').path.exists({str(pid_file)!r}):\n"
        "    if time.monotonic() > deadline:\n"
        "        raise RuntimeError('child did not start')\n"
        "    time.sleep(0.01)\n"
        "time.sleep(30)\n"
    )

    _install_tool(
        monkeypatch,
        "python",
        ("-c", parent_code),
        timeout=1,
    )

    result = tool_runner.run_tool("test.tool")

    assert result["status"] == "timeout"
    assert result["exit_code"] is None
    assert pid_file.is_file()
    assert ticks_file.is_file()

    first_size = ticks_file.stat().st_size
    time.sleep(0.4)
    second_size = ticks_file.stat().st_size

    assert second_size == first_size, (
        "A descendant continued running after Safe Tools timeout."
    )


def test_safe_tool_missing_executable_is_unavailable(monkeypatch):
    tool = tool_runner.ToolDefinition(
        name="test.tool",
        description="Missing executable test.",
        executable="missing-test-executable",
        arguments=(),
    )

    monkeypatch.setattr(
        tool_runner,
        "TOOLS",
        {"test.tool": tool},
    )
    monkeypatch.setattr(
        tool_runner,
        "_resolve_executable",
        lambda _: None,
    )

    result = tool_runner.run_tool("test.tool")

    assert result["status"] == "unavailable"
    assert result["exit_code"] is None
def test_safe_tool_normal_exit_kills_descendant(
    monkeypatch,
    tmp_path,
):
    pid_file = tmp_path / "normal_child.pid"
    ticks_file = tmp_path / "normal_child_ticks.txt"

    child_code = (
        "import time\n"
        f"open({str(pid_file)!r}, 'w').write(str(__import__('os').getpid()))\n"
        f"with open({str(ticks_file)!r}, 'a', buffering=1) as stream:\n"
        "    while True:\n"
        "        stream.write('tick\\n')\n"
        "        time.sleep(0.05)\n"
    )

    parent_code = (
        "import subprocess, sys, time\n"
        f"child = {child_code!r}\n"
        "subprocess.Popen([sys.executable, '-c', child])\n"
        f"deadline = time.monotonic() + 3\n"
        f"while not __import__('os').path.exists({str(pid_file)!r}):\n"
        "    if time.monotonic() > deadline:\n"
        "        raise RuntimeError('child did not start')\n"
        "    time.sleep(0.01)\n"
        "print('PARENT EXITING')\n"
    )

    _install_tool(
        monkeypatch,
        "python",
        ("-c", parent_code),
    )

    result = tool_runner.run_tool("test.tool")

    assert result["status"] == "success"
    assert result["exit_code"] == 0
    assert pid_file.is_file()
    assert ticks_file.is_file()

    first_size = ticks_file.stat().st_size
    time.sleep(0.4)
    second_size = ticks_file.stat().st_size

    assert second_size == first_size, (
        "A descendant continued running after its parent exited."
    )


def test_safe_tool_kills_child_that_creates_own_session(
    monkeypatch,
    tmp_path,
):
    pid_file = tmp_path / "escaped_child.pid"
    ticks_file = tmp_path / "escaped_child_ticks.txt"

    child_code = (
        "import os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        f"with open({str(ticks_file)!r}, 'a', buffering=1) as stream:\n"
        "    while True:\n"
        "        stream.write('tick\\n')\n"
        "        time.sleep(0.05)\n"
    )

    parent_code = (
        "import subprocess, sys, time, os\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "start_new_session=True)\n"
        f"deadline = time.monotonic() + 3\n"
        f"while not os.path.exists({str(pid_file)!r}):\n"
        "    if time.monotonic() > deadline:\n"
        "        raise RuntimeError('child did not start')\n"
        "    time.sleep(0.01)\n"
        "print('PARENT EXITING')\n"
    )

    _install_tool(monkeypatch, "python", ("-c", parent_code))

    child_pid = None

    try:
        result = tool_runner.run_tool("test.tool")
        assert result["status"] == "success"
        child_pid = int(pid_file.read_text())

        first_size = ticks_file.stat().st_size
        time.sleep(0.3)
        second_size = ticks_file.stat().st_size

        assert second_size == first_size, (
            "A child in its own session survived tool cleanup."
        )
    finally:
        if child_pid is not None:
            try:
                os.kill(child_pid, 9)
            except ProcessLookupError:
                pass
