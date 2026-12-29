import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time

SITE_PACKAGES = "/opt/nuttz/site-packages"
WORKSPACE = "/workspace"

OUTPUT_LIMIT = 6000
READY_TIMEOUT = 5
REQUEST_TIMEOUT = 3
STOP_TIMEOUT = 3


def limit_text(value):
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if len(value) <= OUTPUT_LIMIT:
        return value, False
    marker = "\n...[output truncated by NUTTZ-OS]"
    return value[:OUTPUT_LIMIT - len(marker)] + marker, True


def read_log(file_handle):
    file_handle.seek(0)
    return limit_text(file_handle.read(OUTPUT_LIMIT + 1))


def start_service(module_name, holder):
    port_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        port_socket.bind(("127.0.0.1", 0))
        port = int(port_socket.getsockname()[1])
    finally:
        port_socket.close()

    stdout_file = tempfile.TemporaryFile()
    stderr_file = tempfile.TemporaryFile()

    service_code = (
        "import sys; "
        f"sys.path.insert(0, {SITE_PACKAGES!r}); "
        "import uvicorn; "
        "workspace=sys.argv[1]; "
        "module=sys.argv[2]; "
        "port=int(sys.argv[3]); "
        "sys.path.insert(0, workspace); "
        "uvicorn.run("
        "f'{module}:app', "
        "host='127.0.0.1', "
        "port=port, "
        "log_level='warning', "
        "access_log=False"
        ")"
    )

    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                service_code,
                WORKSPACE,
                module_name,
                str(port),
            ],
            cwd=WORKSPACE,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=stdout_file,
            stderr=stderr_file,
            close_fds=True,
            start_new_session=True,
        )
    except Exception:
        stdout_file.close()
        stderr_file.close()
        raise

    state = {
        "process": process,
        "stdout": stdout_file,
        "stderr": stderr_file,
        "port": port,
    }

    # Register before readiness checks so failed startup is cleanable.
    holder["state"] = state

    deadline = time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                "HTTP service exited before becoming ready."
            )
        try:
            with socket.create_connection(
                ("127.0.0.1", port),
                timeout=0.2,
            ):
                return state
        except OSError:
            time.sleep(0.05)

    raise RuntimeError(
        "HTTP service did not become ready before timeout."
    )


def _process_group_exists(process_group_id):
    try:
        os.killpg(process_group_id, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_service(state):
    if state is None:
        return "", ""

    process = state["process"]
    process_group_id = process.pid

    try:
        # Signal the whole group, then reap the main process first.
        try:
            os.killpg(process_group_id, signal.SIGTERM)
        except ProcessLookupError:
            pass

        try:
            process.wait(timeout=STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            # The service itself ignored SIGTERM. Kill its group.
            try:
                os.killpg(process_group_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=STOP_TIMEOUT)
            except subprocess.TimeoutExpired as error:
                raise RuntimeError(
                    "HTTP service process could not be reaped after SIGKILL."
                ) from error

        # The main process is now reaped. Give remaining descendants
        # a bounded grace period, then force-stop any survivors.
        deadline = time.monotonic() + STOP_TIMEOUT
        while _process_group_exists(process_group_id):
            if time.monotonic() >= deadline:
                try:
                    os.killpg(process_group_id, signal.SIGKILL)
                except ProcessLookupError:
                    pass

                # Confirm the process group actually disappears.
                kill_deadline = time.monotonic() + STOP_TIMEOUT
                while _process_group_exists(process_group_id):
                    if time.monotonic() >= kill_deadline:
                        raise RuntimeError(
                            "HTTP service process group remains after SIGKILL."
                        )
                    time.sleep(0.05)
                break
            time.sleep(0.05)

        stdout, _ = read_log(state["stdout"])
        stderr, _ = read_log(state["stderr"])
        return stdout, stderr
    finally:
        state["stdout"].close()
        state["stderr"].close()


def main():
    sys.path.insert(0, SITE_PACKAGES)

    import requests

    module_name = sys.argv[1]
    checks = json.load(sys.stdin)

    if not isinstance(checks, list) or not 1 <= len(checks) <= 8:
        raise RuntimeError("Sandbox received an invalid HTTP check list.")

    holder = {"state": None}
    stdout_parts = []
    stderr_parts = []
    steps = []
    restart_count = 0
    session = requests.Session()
    session.trust_env = False

    def stop_current():
        state = holder["state"]
        if state is not None:
            stdout, stderr = stop_service(state)
            stdout_parts.append(stdout)
            stderr_parts.append(stderr)
            holder["state"] = None

    primary_error = None
    try:
        start_service(module_name, holder)

        for index, check in enumerate(checks, start=1):
            if check["restart_before"]:
                stop_current()
                restart_count += 1
                start_service(module_name, holder)

            port = holder["state"]["port"]
            url = f"http://127.0.0.1:{port}{check['path']}"

            try:
                response = session.request(
                    method=check["method"],
                    url=url,
                    json=check["json_body"],
                    timeout=REQUEST_TIMEOUT,
                    stream=True,
                    allow_redirects=False,
                )
            except requests.RequestException as error:
                steps.append({
                    "index": index,
                    "method": check["method"],
                    "path": check["path"],
                    "verified": False,
                    "error": str(error)[:OUTPUT_LIMIT],
                })
                break

            try:
                response_bytes = response.raw.read(
                    OUTPUT_LIMIT + 1,
                    decode_content=True,
                )
                response_text, truncated = limit_text(response_bytes)
                encoding = response.encoding or "utf-8"

                if truncated:
                    response_json = None
                    json_error = "Response body exceeded the output limit."
                else:
                    try:
                        response_json = json.loads(
                            response_bytes.decode(
                                encoding,
                                errors="replace",
                            )
                        )
                        json_error = None
                    except (ValueError, UnicodeError) as error:
                        response_json = None
                        json_error = str(error)[:OUTPUT_LIMIT]

                status_verified = (
                    response.status_code == check["expected_status"]
                )
                json_verified = (
                    response_json == check["expected_json"]
                    if check["has_expected_json"]
                    else True
                )
                verified = status_verified and json_verified

                steps.append({
                    "index": index,
                    "method": check["method"],
                    "path": check["path"],
                    "status_code": response.status_code,
                    "expected_status": check["expected_status"],
                    "response_text": response_text,
                    "response_json": response_json,
                    "json_error": json_error,
                    "expected_json": (
                        check["expected_json"]
                        if check["has_expected_json"]
                        else None
                    ),
                    "restart_before": check["restart_before"],
                    "truncated": truncated,
                    "verified": verified,
                })
            finally:
                response.close()

            if not steps[-1]["verified"]:
                break

    except BaseException as error:
        primary_error = error
        raise
    finally:
        try:
            stop_current()
        except BaseException as cleanup_error:
            if primary_error is None:
                raise
            raise RuntimeError(
                f"{primary_error}; HTTP service cleanup also failed: "
                f"{cleanup_error}"
            ) from primary_error
        finally:
            session.close()

    verified = (
        len(steps) == len(checks)
        and all(step.get("verified") is True for step in steps)
    )

    stdout_text, _ = limit_text("".join(stdout_parts))
    stderr_text, _ = limit_text("".join(stderr_parts))

    return {
        "verified": verified,
        "requested_check_count": len(checks),
        "check_count": len(steps),
        "restart_count": restart_count,
        "steps": steps,
        "service_stdout": stdout_text,
        "service_stderr": stderr_text,
        "service_stopped": holder["state"] is None,
    }


if __name__ == "__main__":
    try:
        result = main()
        print(json.dumps(result, ensure_ascii=False))
    except Exception as error:
        print(json.dumps({
            "runner_error": str(error)[:OUTPUT_LIMIT],
        }))
        sys.exit(2)
