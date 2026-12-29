import hashlib
import json
import re
import shlex
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from app.database.database import get_connection
from app.services.events import log_event
from services.builder import build_task, repair_artifact
from services.ollama_service import chat_with_ollama
from services.tool_runner import run_tool
from services.workspace_executor import (
    execute_loopback_http_service_checks,
    execute_python_artifact,
    execute_python_artifact_sequence,
)
from services.workspace_manager import (
    list_workspace_files,
    read_workspace_file,
    write_project_manifest,
    write_workspace_file,
)


EXECUTOR_MODEL = "qwen3:8b"


def ensure_task_table() -> None:
    conn = get_connection()

    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mission_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mission_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                title TEXT NOT NULL,
                instructions TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Pending',
                result TEXT DEFAULT '',
                execution_token TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                started_at TIMESTAMP,
                completed_at TIMESTAMP,
                FOREIGN KEY (mission_id) REFERENCES missions(id),
                UNIQUE (mission_id, position)
            )
            """
        )

        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(mission_tasks)"
            ).fetchall()
        }

        if "execution_token" not in columns:
            conn.execute(
                """
                ALTER TABLE mission_tasks
                ADD COLUMN execution_token TEXT
                """
            )

        conn.commit()
    finally:
        conn.close()



def ensure_mission_approval_columns() -> None:
    conn = get_connection()

    try:
        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(missions)"
            ).fetchall()
        }

        if "approved_plan_fingerprint" not in columns:
            conn.execute(
                """
                ALTER TABLE missions
                ADD COLUMN approved_plan_fingerprint TEXT
                """
            )

        if "approved_at" not in columns:
            conn.execute(
                """
                ALTER TABLE missions
                ADD COLUMN approved_at TEXT
                """
            )

        conn.commit()
    finally:
        conn.close()


def _mission_plan_rows(
    mission_id: int,
) -> list[dict[str, Any]]:
    ensure_task_table()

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

        if mission is None:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        rows = conn.execute(
            """
            SELECT
                position,
                title,
                instructions
            FROM mission_tasks
            WHERE mission_id=?
            ORDER BY position ASC
            """,
            (mission_id,),
        ).fetchall()
    finally:
        conn.close()

    return [
        {
            "position": int(row["position"]),
            "title": str(row["title"]),
            "instructions": str(row["instructions"]),
        }
        for row in rows
    ]


def mission_plan_fingerprint(
    mission_id: int,
) -> str | None:
    tasks = _mission_plan_rows(mission_id)

    if not tasks:
        return None

    payload = json.dumps(
        tasks,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()


def get_mission_approval_status(
    mission_id: int,
) -> dict[str, Any]:
    ensure_mission_approval_columns()

    current_fingerprint = mission_plan_fingerprint(
        mission_id
    )

    conn = get_connection()

    try:
        mission = conn.execute(
            """
            SELECT
                id,
                approved_plan_fingerprint,
                approved_at
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()
    finally:
        conn.close()

    if mission is None:
        raise ValueError(
            f"Mission {mission_id} was not found."
        )

    approved_fingerprint = (
        mission["approved_plan_fingerprint"]
    )

    approved = bool(
        current_fingerprint
        and approved_fingerprint
        and current_fingerprint == approved_fingerprint
    )

    tasks = _mission_plan_rows(mission_id)

    return {
        "mission_id": mission_id,
        "approved": approved,
        "approved_at": mission["approved_at"],
        "approved_plan_fingerprint": approved_fingerprint,
        "current_plan_fingerprint": current_fingerprint,
        "task_count": len(tasks),
    }


def invalidate_mission_plan_approval(
    mission_id: int,
) -> dict[str, Any]:
    ensure_mission_approval_columns()

    conn = get_connection()

    try:
        cursor = conn.execute(
            """
            UPDATE missions
            SET
                approved_plan_fingerprint=NULL,
                approved_at=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (mission_id,),
        )

        if cursor.rowcount != 1:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        conn.commit()
    finally:
        conn.close()

    return get_mission_approval_status(
        mission_id
    )


def approve_mission_plan(
    mission_id: int,
) -> dict[str, Any]:
    ensure_mission_approval_columns()

    fingerprint = mission_plan_fingerprint(
        mission_id
    )

    if fingerprint is None:
        raise ValueError(
            "This mission has no tasks to approve. "
            "Run the Planner first."
        )

    conn = get_connection()

    try:
        cursor = conn.execute(
            """
            UPDATE missions
            SET
                approved_plan_fingerprint=?,
                approved_at=CURRENT_TIMESTAMP,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (
                fingerprint,
                mission_id,
            ),
        )

        if cursor.rowcount != 1:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        conn.commit()
    finally:
        conn.close()

    return get_mission_approval_status(
        mission_id
    )


def require_mission_plan_approval(
    mission_id: int,
) -> dict[str, Any]:
    status = get_mission_approval_status(
        mission_id
    )

    if status["approved"]:
        return status

    if status["task_count"] == 0:
        raise RuntimeError(
            "Mission plan approval is required, "
            "but this mission has no tasks."
        )

    if (
        status["approved_plan_fingerprint"]
        and status["current_plan_fingerprint"]
        and status["approved_plan_fingerprint"]
        != status["current_plan_fingerprint"]
    ):
        raise RuntimeError(
            "Mission plan approval is no longer valid because "
            "the task plan changed. Review and approve the "
            "current plan before starting the worker."
        )

    raise RuntimeError(
        "Mission plan review and explicit approval are required "
        "before starting the Autonomous Worker."
    )


def parse_plan_tasks(plan: str) -> list[dict[str, Any]]:
    success_check = ""

    success_match = re.search(
        r"^\s*Success-check:\s*(?:\r?\n|$)",
        plan,
        flags=re.IGNORECASE | re.MULTILINE,
    )

    if success_match is not None:
        success_check = plan[success_match.end():].strip()
        plan = plan[:success_match.start()].rstrip()

    pattern = re.compile(
        r"^\s*(\d+)\.\s*(.+?)(?=^\s*\d+\.\s*|\Z)",
        re.MULTILINE | re.DOTALL,
    )

    tasks = []

    for match in pattern.finditer(plan):
        position = int(match.group(1))
        block = match.group(2).strip()

        bold_title = re.match(
            r"\*\*(.+?)\*\*\s*(.*)",
            block,
            re.DOTALL,
        )

        if bold_title:
            title = bold_title.group(1).strip()
            instructions = bold_title.group(2).strip()
        else:
            lines = block.splitlines()
            title = lines[0].strip()
            instructions = "\n".join(lines[1:]).strip()

        title = re.sub(r"[*_`#]", "", title).strip()

        if not instructions:
            instructions = title

        tasks.append(
            {
                "position": position,
                "title": title,
                "instructions": instructions,
            }
        )

    if not tasks and plan.strip():
        tasks.append(
            {
                "position": 1,
                "title": "Execute mission plan",
                "instructions": plan.strip(),
            }
        )

    if tasks and success_check:
        tasks[-1]["instructions"] = (
            tasks[-1]["instructions"].rstrip()
            + "\n\nSuccess-check:\n"
            + success_check
        )

    return tasks



def validate_plan_tasks(plan: str) -> list[dict[str, Any]]:
    """Validate new Planner output without changing legacy parser behavior."""
    if not isinstance(plan, str) or not plan.strip():
        raise ValueError("Planner returned an empty plan.")

    executable_plan = plan.strip()

    success_match = re.search(
        r"^[ \t]*Success-check:[ \t]*(?:\r?\n|$)",
        executable_plan,
        flags=re.IGNORECASE | re.MULTILINE,
    )

    if success_match is not None:
        executable_plan = executable_plan[:success_match.start()].rstrip()

    headings = list(
        re.finditer(
            r"^[ \t]*(\d+)\.[ \t]*(\S.*)$",
            executable_plan,
            flags=re.MULTILINE,
        )
    )

    if not headings:
        raise ValueError(
            "Planner plan must contain numbered executable tasks."
        )

    positions = [int(match.group(1)) for match in headings]

    if positions != list(range(1, len(positions) + 1)):
        raise ValueError(
            "Planner task numbers must be unique, contiguous, and start at 1."
        )

    tasks = parse_plan_tasks(plan)

    if len(tasks) != len(headings):
        raise ValueError(
            "Planner task structure could not be parsed consistently."
        )

    for index, task in enumerate(tasks, start=1):
        if task["position"] != index or not str(task["title"]).strip():
            raise ValueError(
                f"Planner task {index} has an invalid position or title."
            )

    return tasks


def sync_tasks(
    mission_id: int,
    plan: str,
    preparation_owner_token: str | None = None,
) -> list[dict[str, Any]]:
    ensure_task_table()
    ensure_mission_approval_columns()

    tasks = parse_plan_tasks(plan)

    if not tasks:
        raise ValueError("The mission plan contained no executable tasks.")

    # Local import avoids a circular dependency:
    # autonomous_worker imports services.executor.
    from services.autonomous_worker import ensure_worker_lease_table

    ensure_worker_lease_table()

    if preparation_owner_token is not None:
        from services.preparation_lease import ensure_preparation_lease_table

        ensure_preparation_lease_table()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        if preparation_owner_token is not None:
            from services.preparation_lease import assert_preparation_lease

            assert_preparation_lease(
                conn,
                mission_id,
                preparation_owner_token,
            )

        # Manual synchronization is allowed only when no active worker
        # lease owns this mission.
        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            worker_owner_token=None,
        )

        mission = conn.execute(
            """
            SELECT id, status
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise ValueError(f"Mission {mission_id} was not found.")

        blocked_task = conn.execute(
            """
            SELECT id, position, title
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Blocked'
            ORDER BY position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if mission["status"] == "Blocked" or blocked_task is not None:
            if blocked_task is not None:
                blocked_detail = (
                    f"task {blocked_task['position']} "
                    f"({blocked_task['title']})"
                )
            else:
                blocked_detail = "the mission Evidence Gate"

            raise RuntimeError(
                f"Mission {mission_id} is blocked by {blocked_detail}. "
                "Blocked task evidence must be resolved or explicitly reset "
                "before task synchronization."
            )

        repair_history = conn.execute(
            """
            SELECT id, task_id, task_position
            FROM mission_repair_history
            WHERE mission_id=?
            ORDER BY id ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if repair_history is not None:
            raise RuntimeError(
                f"Mission {mission_id} has durable Builder repair history "
                f"(history {repair_history['id']} for task "
                f"{repair_history['task_position']}). "
                "Task synchronization is blocked to preserve task identity "
                "and verified repair evidence."
            )

        conn.execute(
            """
            DELETE FROM mission_tasks
            WHERE mission_id=?
            """,
            (mission_id,),
        )

        for task in tasks:
            conn.execute(
                """
                INSERT INTO mission_tasks
                    (
                        mission_id,
                        position,
                        title,
                        instructions,
                        status
                    )
                VALUES
                    (?, ?, ?, ?, 'Pending')
                """,
                (
                    mission_id,
                    task["position"],
                    task["title"],
                    task["instructions"],
                ),
            )

        conn.execute(
            """
            UPDATE missions
            SET
                status='Running',
                progress=20,
                approved_plan_fingerprint=NULL,
                approved_at=NULL,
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

    return get_tasks(mission_id)


def get_tasks(mission_id: int) -> list[dict[str, Any]]:
    ensure_task_table()

    conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT
                id,
                mission_id,
                position,
                title,
                instructions,
                status,
                result,
                created_at,
                started_at,
                completed_at
            FROM mission_tasks
            WHERE mission_id=?
            ORDER BY position ASC
            """,
            (mission_id,),
        ).fetchall()
    finally:
        conn.close()

    return [
        {
            "id": row["id"],
            "mission_id": row["mission_id"],
            "position": row["position"],
            "title": row["title"],
            "instructions": row["instructions"],
            "status": row["status"],
            "result": row["result"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
        }
        for row in rows
    ]


def extract_result(response: dict[str, Any]) -> str:
    if response.get("status") == "error":
        error_message = response.get(
            "error",
            "Unknown Ollama error",
        )
        raise RuntimeError(error_message)

    message = response.get("message")

    if not isinstance(message, dict):
        raise RuntimeError("Executor Agent received no Ollama message.")

    result = message.get("content", "").strip()

    if not result:
        raise RuntimeError("Executor Agent returned an empty result.")

    return result



WORKSPACE_EXECUTION_PATTERN = re.compile(
    r"""
    \b(
        run|
        execute|
        test|
        verify
    )\b
    .{0,220}
    \b(
        python|
        \.py|
        script|
        program|
        project|
        application|
        app
    )\b
    """,
    flags=re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


PYTHON_ARTIFACT_PATTERN = re.compile(
    r"""
    (?P<path>
        [A-Za-z0-9_.\-/]+
        \.py
    )
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


EXACT_STDOUT_PATTERNS = (
    re.compile(
        r"""
        \b(?:prints?|outputs?)\s+exactly\s+
        (?P<quote>["']?)
        (?P<expected>[^\r\n"'`]+?)
        (?P=quote)
        (?=\s*(?:[.!?]|$))
        """,
        flags=re.IGNORECASE | re.VERBOSE,
    ),
    re.compile(
        r"""
        \bstdout\s+(?:must\s+)?(?:equal|equals|be)\s+
        (?P<quote>["']?)
        (?P<expected>[^\r\n"'`]+?)
        (?P=quote)
        (?=\s*(?:[.!?]|$))
        """,
        flags=re.IGNORECASE | re.VERBOSE,
    ),
    re.compile(
        r"""
        \bstdout\s+exactly\s*:?\s*
        (?P<quote>["']?)
        (?P<expected>[^\r\n"'`]+?)
        (?P=quote)
        (?=\s*(?:[.!?]|$))
        """,
        flags=re.IGNORECASE | re.VERBOSE,
    ),
    re.compile(
        r"""
        \boutput\s+exactly\s*:?\s*
        (?P<quote>["']?)
        (?P<expected>[^\r\n"'`]+?)
        (?P=quote)
        (?=\s*(?:[.!?]|$))
        """,
        flags=re.IGNORECASE | re.VERBOSE,
    ),
)


OUTPUT_MATCH_STDOUT_PATTERN = re.compile(
    r"""
    \boutput\s+(?:must\s+)?matches?\s+
    (?P<quote>["'])
    (?P<expected>[^\r\n"'`]+)
    (?P=quote)
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)



ENSURE_QUOTED_PRINTED_STDOUT_PATTERN = re.compile(
    r"""
    \bensure\s+
    (?P<quote>["'])
    (?P<expected>[^\r\n"'`]+)
    (?P=quote)
    \s+is\s+printed\b
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)



DISPLAYED_EXACTLY_AS_STDOUT_PATTERN = re.compile(
    r"""
    \bdisplayed\s+exactly\s+as\s+
    (?P<quote>["'])
    (?P<expected>[^\r\n"'`]+)
    (?P=quote)
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


CONTROLLED_NAME_STDIN_PATTERN = re.compile(
    r"""
    \b(?:input|enter|provide|supply)\s+
    (?:(?:a|the)\s+)?
    name\b
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


OUTPUT_IS_EXACTLY_STDOUT_PATTERN = re.compile(
    r"""
    \boutput\s+(?:is\s+)?exactly\s+
    (?P<quote>["'`])
    (?P<expected>[^\r\n"'`]+)
    (?P=quote)
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


DISPLAY_EXACTLY_STDOUT_PATTERN = re.compile(
    r"""
    \b(?:terminal\s+)?displays?\s+
    (?P<quote>["'`])
    (?P<expected>[^\r\n"'`]+)
    (?P=quote)
    \s+exactly\b
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


OUTPUT_VALUE_EXACTLY_STDOUT_PATTERN = re.compile(
    r"""
    \boutputs?\s+
    `?
    (?P<quote>["'])
    (?P<expected>[^\r\n"'`]+)
    (?P=quote)
    `?
    \s+exactly\b
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


CONTROLLED_PYTHON_COMMAND_PATTERN = re.compile(
    r"""
    (?P<delimiter>`|')
    (?P<command>
        (?:(?:python|python3)\s+)?
        [A-Za-z0-9_.\-/]+\.py
        (?:\s+(?:"[^"\r\n`']+"|[A-Za-z0-9_.-]+)){1,8}
    )
    (?P=delimiter)
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


SAFE_TASK_ARGUMENT_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
)


PROVIDED_NAME_PATTERN = re.compile(
    r"\bprovided\s+with\s+(?:a\s+)?(?:valid\s+)?name\b",
    flags=re.IGNORECASE,
)


NAME_ARGUMENT_PATTERN = re.compile(
    r"\bname\s+argument\b",
    flags=re.IGNORECASE,
)


EXACT_GREETING_PATTERN = re.compile(
    r"^Hello,\s+(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]{0,63})!$"
)


def _exact_stdout_requirement(
    task: Any,
) -> str | None:
    """
    Extract one explicit exact-stdout acceptance requirement.

    This intentionally recognizes only narrow, deterministic wording.
    Ambiguous task language is not converted into an acceptance rule.
    """
    task_text = (
        f"{task['title']}\n"
        f"{task['instructions']}"
    )

    for pattern in (
        *EXACT_STDOUT_PATTERNS,
        OUTPUT_MATCH_STDOUT_PATTERN,
        ENSURE_QUOTED_PRINTED_STDOUT_PATTERN,
        DISPLAYED_EXACTLY_AS_STDOUT_PATTERN,
        OUTPUT_IS_EXACTLY_STDOUT_PATTERN,
        DISPLAY_EXACTLY_STDOUT_PATTERN,
        OUTPUT_VALUE_EXACTLY_STDOUT_PATTERN,
    ):
        match = pattern.search(task_text)

        if not match:
            continue

        expected = match.group("expected").strip()

        if expected:
            return expected

    return None


def _controlled_workspace_stdin(
    task: Any,
) -> str | None:
    """
    Return one narrow deterministic stdin fixture when a task explicitly
    requests a name.

    Arbitrary model-generated stdin is never accepted here.
    """
    task_text = (
        f"{task['title']}\n"
        f"{task['instructions']}"
    )

    example_match = re.search(
        r"""
        \b(?:input|enter|provide|supply)\s+
        (?:(?:a|the)\s+)?
        name\b
        .{0,80}?
        \b(?:e\.g\.|example)\s*[,=:]?\s*
        [("']*
        (?P<name>[A-Za-z0-9][A-Za-z0-9_.-]{0,63})
        """,
        task_text,
        flags=re.IGNORECASE | re.DOTALL | re.VERBOSE,
    )

    if example_match is not None:
        return f"{example_match.group('name')}\n"

    expected_stdout = _exact_stdout_requirement(task)

    if expected_stdout is None:
        return None

    if re.search(
        r"\bNAME\b",
        expected_stdout,
    ) is None:
        return None

    if CONTROLLED_NAME_STDIN_PATTERN.search(
        task_text
    ) is None:
        return None

    return "NAME\n"



CONTROLLED_COMMAND_SEQUENCE_LIMIT = 4
CONTROLLED_COMMAND_ARGUMENT_LIMIT = 8
CONTROLLED_COMMAND_ARGUMENT_BYTES_LIMIT = 512

CONTROLLED_QUOTED_COMMAND_PATTERN = re.compile(
    r"""
    (?P<delimiter>`|')
    (?P<command>
        (?:
            "(?:[^"\\\r\n]|\\.)*"|
            [^`'\r\n]
        ){1,512}?
    )
    (?P=delimiter)
    """,
    flags=re.VERBOSE,
)

CONTROLLED_SHELL_TOKEN_PATTERN = re.compile(
    r"(?:&&|\|\||[|;&<>]|\$\(|`)"
)


CONTROLLED_PLAIN_COMMAND_PATTERN = re.compile(
    r"""
    (?<![`'])
    (?P<command>
        (?:(?:python|python3)[ \t]+)?
        [A-Za-z0-9_.\-/]+\.py
        (?:
            [ \t]+
            (?:
                "[^"\\\r\n]+"
                |
                (?!
                    (?:
                        and|then|to|should|must|will|after|before|
                        when|while|so|which|that|with|using|followed
                    )\b
                )
                [A-Za-z0-9_.-]+
            )
        ){1,8}
    )
    (?=
        [ \t]*
        (?:
            [,.:!?)]|
            \r?\n|
            $|
            \b(?:
                and|then|to|should|must|will|after|before|
                when|while|so|which|that|with|using|followed
            )\b
        )
    )
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


def _controlled_workspace_command_sequence(
    task: Any,
    artifact_path: str,
) -> list[list[str]]:
    """
    Extract a bounded sequence of explicit Python artifact invocations.

    Commands are parsed as data only. No shell command is returned or
    executed. Each invocation must target the requested Python artifact,
    contain bounded arguments, and contain no shell control syntax.
    """
    title_text = str(task["title"])
    instructions_text = str(task["instructions"])

    if title_text == instructions_text:
        task_text = title_text
    else:
        task_text = (
            f"{title_text}\n"
            f"{instructions_text}"
        )

    success_match = re.search(
        r"^\s*Success-check:\s*(?:\r?\n|$)",
        task_text,
        flags=re.IGNORECASE | re.MULTILINE,
    )

    if success_match is not None:
        task_text = task_text[success_match.end():]

    artifact_name = artifact_path.rsplit(
        "/",
        maxsplit=1,
    )[-1]

    commands: list[list[str]] = []

    for match in CONTROLLED_QUOTED_COMMAND_PATTERN.finditer(
        task_text
    ):
        raw_command = match.group("command").strip()

        if CONTROLLED_SHELL_TOKEN_PATTERN.search(
            raw_command
        ):
            continue

        try:
            tokens = shlex.split(
                raw_command,
                posix=True,
            )
        except ValueError:
            continue

        if not tokens:
            continue

        executable = tokens[0].lower()

        if executable in {"python", "python3"}:
            if len(tokens) < 2:
                continue

            command_artifact = tokens[1].rsplit(
                "/",
                maxsplit=1,
            )[-1]
            arguments = tokens[2:]
        else:
            command_artifact = tokens[0].rsplit(
                "/",
                maxsplit=1,
            )[-1]
            arguments = tokens[1:]

        if command_artifact != artifact_name:
            continue

        if not command_artifact.lower().endswith(
            ".py"
        ):
            continue

        if len(arguments) > CONTROLLED_COMMAND_ARGUMENT_LIMIT:
            continue

        if any(
            not isinstance(argument, str)
            or "\x00" in argument
            or "\n" in argument
            or "\r" in argument
            for argument in arguments
        ):
            continue

        argument_bytes = b"\x00".join(
            argument.encode("utf-8")
            for argument in arguments
        )

        if (
            len(argument_bytes)
            > CONTROLLED_COMMAND_ARGUMENT_BYTES_LIMIT
        ):
            continue

        commands.append(arguments)

        if len(commands) >= CONTROLLED_COMMAND_SEQUENCE_LIMIT:
            break

    if len(commands) < CONTROLLED_COMMAND_SEQUENCE_LIMIT:
        for match in CONTROLLED_PLAIN_COMMAND_PATTERN.finditer(
            task_text
        ):
            raw_command = match.group("command").strip()

            if CONTROLLED_SHELL_TOKEN_PATTERN.search(
                raw_command
            ):
                continue

            try:
                tokens = shlex.split(
                    raw_command,
                    posix=True,
                )
            except ValueError:
                continue

            if not tokens:
                continue

            executable = tokens[0].lower()

            if executable in {"python", "python3"}:
                if len(tokens) < 3:
                    continue

                target = tokens[1]
                arguments = tokens[2:]
            else:
                if len(tokens) < 2:
                    continue

                target = tokens[0]
                arguments = tokens[1:]

            target_name = target.rsplit("/", maxsplit=1)[-1]

            if target_name != artifact_name:
                continue

            if (
                not arguments
                or len(arguments)
                > CONTROLLED_COMMAND_ARGUMENT_LIMIT
            ):
                continue

            if any(
                "\x00" in argument
                or "\n" in argument
                or "\r" in argument
                or len(argument.encode("utf-8"))
                > CONTROLLED_COMMAND_ARGUMENT_BYTES_LIMIT
                for argument in arguments
            ):
                continue

            commands.append(arguments)

            if len(commands) >= CONTROLLED_COMMAND_SEQUENCE_LIMIT:
                break

    return commands


def _controlled_workspace_arguments(
    task: Any,
    artifact_path: str,
) -> list[str] | None:
    """
    Extract bounded positional arguments from one explicit backticked
    Python sample command.

    This parser never executes or returns shell syntax. The Workspace
    Executor independently validates every returned argument again.
    """
    task_text = (
        f"{task['title']}\n"
        f"{task['instructions']}"
    )

    artifact_name = artifact_path.rsplit(
        "/",
        maxsplit=1,
    )[-1]

    matched_controlled_command = False

    for match in CONTROLLED_QUOTED_COMMAND_PATTERN.finditer(
        task_text
    ):
        raw_command = match.group("command").strip()

        if CONTROLLED_SHELL_TOKEN_PATTERN.search(
            raw_command
        ):
            if match.group("delimiter") == "'":
                matched_controlled_command = True
            continue

        try:
            tokens = shlex.split(
                raw_command,
                posix=True,
            )
        except ValueError:
            continue

        if len(tokens) < 2:
            continue

        executable = tokens[0].lower()

        if executable in {"python", "python3"}:
            if len(tokens) < 3:
                continue

            command_artifact = tokens[1].rsplit(
                "/",
                maxsplit=1,
            )[-1]
            arguments = tokens[2:]
        else:
            command_artifact = tokens[0].rsplit(
                "/",
                maxsplit=1,
            )[-1]
            arguments = tokens[1:]

        if command_artifact != artifact_name:
            continue

        matched_controlled_command = True

        if not 1 <= len(arguments) <= 8:
            continue

        flagged_name_arguments = (
            len(arguments) == 2
            and arguments[0] == "--name"
            and SAFE_TASK_ARGUMENT_PATTERN.fullmatch(
                arguments[1]
            )
            is not None
        )

        positional_arguments = all(
            isinstance(argument, str)
            and "\x00" not in argument
            and "\n" not in argument
            and "\r" not in argument
            and len(argument.encode("utf-8"))
            <= CONTROLLED_COMMAND_ARGUMENT_BYTES_LIMIT
            for argument in arguments
        )

        if not (
            flagged_name_arguments
            or positional_arguments
        ):
            continue

        return arguments

    if matched_controlled_command:
        return []

    expected_stdout = _exact_stdout_requirement(
        task
    )

    if (
        expected_stdout is None
        or PROVIDED_NAME_PATTERN.search(task_text) is None
    ):
        return None

    greeting_match = EXACT_GREETING_PATTERN.fullmatch(
        expected_stdout
    )

    if greeting_match is None:
        return None

    name = greeting_match.group("name")

    if NAME_ARGUMENT_PATTERN.search(task_text) is not None:
        return ["--name", name]

    return [name]



def _execute_controlled_workspace_artifact(
    mission_id: int,
    artifact_path: str,
    *,
    controlled_stdin: str | None,
    controlled_arguments: list[str],
    command_sequence: list[list[str]],
) -> dict[str, Any]:
    """
    Select deterministic single-process or bounded sequence execution.

    Multiple explicit artifact invocations use the sequence runner.
    Zero or one invocation preserves the existing single-process path.
    """
    if len(command_sequence) > 1:
        return execute_python_artifact_sequence(
            mission_id,
            artifact_path,
            command_sequence,
        )

    if len(command_sequence) == 1:
        return execute_python_artifact(
            mission_id,
            artifact_path,
            stdin_text=controlled_stdin,
            arguments=command_sequence[0],
        )

    return execute_python_artifact(
        mission_id,
        artifact_path,
        stdin_text=controlled_stdin,
        arguments=controlled_arguments,
    )

def _evaluate_execution_acceptance(
    task: Any,
    execution_evidence: dict[str, Any],
) -> dict[str, Any]:
    """
    Evaluate deterministic task acceptance criteria against factual
    Workspace Executor evidence.
    """
    expected_stdout = _exact_stdout_requirement(task)

    if expected_stdout is None:
        return {
            "applicable": False,
            "verified": None,
            "type": None,
            "reason": (
                "No deterministic exact-stdout acceptance criterion "
                "was found in the task."
            ),
        }

    actual_stdout = execution_evidence.get("stdout", "")

    if not isinstance(actual_stdout, str):
        actual_stdout = str(actual_stdout)

    actual_stdout = actual_stdout.strip()
    verified = actual_stdout == expected_stdout

    return {
        "applicable": True,
        "verified": verified,
        "type": "exact_stdout",
        "expected": expected_stdout,
        "actual": actual_stdout,
        "reason": (
            "Exact stdout matched the task requirement."
            if verified
            else "Exact stdout did not match the task requirement."
        ),
    }



HTTP_METHOD_LINE_PATTERN = re.compile(
    r"^\s*HTTP\s+(?P<method>GET|POST)\s+"
    r"(?P<path>/[^\s]*)\s*$",
    flags=re.IGNORECASE,
)

HTTP_STATUS_LINE_PATTERN = re.compile(
    r"^\s*HTTP\s+status\s+must\s+equal\s+"
    r"(?P<status>\d{3})\s*$",
    flags=re.IGNORECASE,
)

HTTP_JSON_BODY_LINE_PATTERN = re.compile(
    r"^\s*JSON\s+body\s+must\s+equal\s+"
    r"(?P<json>.+?)\s*$",
    flags=re.IGNORECASE,
)

HTTP_JSON_RESPONSE_LINE_PATTERN = re.compile(
    r"^\s*JSON\s+response\s+must\s+equal\s+"
    r"(?P<json>.+?)\s*$",
    flags=re.IGNORECASE,
)

HTTP_RESTART_LINE_PATTERN = re.compile(
    r"^\s*Restart\s+service\s*$",
    flags=re.IGNORECASE,
)


def _parse_structured_http_check_text(
    task_text: str,
) -> list[dict[str, Any]]:
    """Parse structured HTTP checks from one bounded text section."""
    checks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    restart_pending = False

    for raw_line in task_text.splitlines():
        line = raw_line.strip()

        if not line:
            continue

        if HTTP_RESTART_LINE_PATTERN.fullmatch(line):
            if current is not None:
                checks.append(current)
                current = None

            restart_pending = True
            continue

        method_match = HTTP_METHOD_LINE_PATTERN.fullmatch(line)

        if method_match:
            if current is not None:
                checks.append(current)

            current = {
                "method": method_match.group("method").upper(),
                "path": method_match.group("path"),
                "restart_before": restart_pending,
            }
            restart_pending = False
            continue

        if current is None:
            continue

        status_match = HTTP_STATUS_LINE_PATTERN.fullmatch(line)

        if status_match:
            current["expected_status"] = int(
                status_match.group("status")
            )
            continue

        body_match = HTTP_JSON_BODY_LINE_PATTERN.fullmatch(line)

        if body_match:
            try:
                body = json.loads(body_match.group("json"))
            except json.JSONDecodeError:
                return []

            if not isinstance(body, (dict, list)):
                return []

            current["json"] = body
            continue

        response_match = (
            HTTP_JSON_RESPONSE_LINE_PATTERN.fullmatch(line)
        )

        if response_match:
            try:
                expected_json = json.loads(
                    response_match.group("json")
                )
            except json.JSONDecodeError:
                return []

            if not isinstance(expected_json, (dict, list)):
                return []

            current["expected_json"] = expected_json
            continue

    if current is not None:
        checks.append(current)

    if restart_pending:
        return []

    if not checks:
        return []

    if len(checks) > 8:
        return []

    for check in checks:
        if "expected_status" not in check:
            return []

        if (
            check["method"] == "GET"
            and "json" in check
        ):
            return []

    return checks


def _structured_http_service_checks(
    task: Any,
) -> list[dict[str, Any]]:
    """
    Parse the bounded structured HTTP verification grammar emitted by
    Planner.

    Prefer an explicit Success-check section when it contains valid
    structured HTTP checks. If Planner numbering makes that summary
    non-parseable, fall back to the task's own structured instructions.

    This parser returns request/check data only. It never executes shell
    commands, opens sockets, or starts a service.
    """
    title_text = str(task["title"])
    instructions_text = str(task["instructions"])

    if title_text == instructions_text:
        task_text = title_text
    else:
        task_text = (
            f"{title_text}\n"
            f"{instructions_text}"
        )

    success_match = re.search(
        r"^\s*Success-check:\s*(?:\r?\n|$)",
        task_text,
        flags=re.IGNORECASE | re.MULTILINE,
    )

    if success_match is not None:
        success_text = task_text[success_match.end():]
        success_checks = _parse_structured_http_check_text(
            success_text
        )

        if success_checks:
            return success_checks

        task_text = task_text[:success_match.start()]

    return _parse_structured_http_check_text(task_text)


def _is_http_service_execution_task(task: Any) -> bool:
    """Detect a complete structured HTTP service verification task."""
    return bool(_structured_http_service_checks(task))


def _is_workspace_execution_task(task: Any) -> bool:
    """Detect explicit requests to execute a Python Builder artifact."""
    task_text = (
        f"{task['title']}\n"
        f"{task['instructions']}"
    )

    normalized = task_text.lower()

    python_environment_check = (
        "python" in normalized
        and (
            "installed" in normalized
            or "installation" in normalized
            or "available" in normalized
            or "accessible" in normalized
        )
        and not PYTHON_ARTIFACT_PATTERN.search(task_text)
        and not re.search(
            r"\b(?:run|execute)\b.{0,120}\b"
            r"(?:script|program|application|app|project)\b",
            task_text,
            flags=re.IGNORECASE | re.DOTALL,
        )
    )

    if python_environment_check:
        return False

    if _exact_stdout_requirement(task) is not None:
        return True

    explicit_artifacts = [
        match.group("path")
        for match in PYTHON_ARTIFACT_PATTERN.finditer(task_text)
    ]

    artifact_path = (
        explicit_artifacts[0]
        if explicit_artifacts
        else "main.py"
    )

    command_sequence = _controlled_workspace_command_sequence(
        task,
        artifact_path,
    )

    if any(arguments for arguments in command_sequence):
        return True

    persistence_verification = (
        re.search(
            r"\b(?:persist|persists|persistence|persistent)\b",
            normalized,
        )
        is not None
        and re.search(
            r"\b(?:verify|verification|confirm|check|test)\b",
            normalized,
        )
        is not None
    )

    if persistence_verification:
        return False

    return bool(
        WORKSPACE_EXECUTION_PATTERN.search(task_text)
    )



def _latest_verified_builder_entrypoint_evidence(
    mission_id: int,
) -> dict[str, Any] | None:
    """
    Return the newest persisted verified Builder entrypoint evidence.

    This is source-verification evidence only. It does not imply that
    the project has already passed runtime or HTTP verification.
    """
    conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT result
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Completed'
                AND result LIKE 'BUILDER AGENT: COMPLETED%'
            ORDER BY position DESC, id DESC
            """,
            (mission_id,),
        ).fetchall()
    finally:
        conn.close()

    marker = "VERIFIED BUILDER EVIDENCE:\n"

    for row in rows:
        result = row["result"]

        if (
            not isinstance(result, str)
            or marker not in result
        ):
            continue

        evidence_text = result.split(
            marker,
            1,
        )[1].lstrip()

        try:
            evidence, _ = json.JSONDecoder().raw_decode(
                evidence_text
            )
        except json.JSONDecodeError:
            continue

        if (
            not isinstance(evidence, dict)
            or evidence.get("verified") is not True
        ):
            continue

        entrypoint = evidence.get("entrypoint")
        sha256 = evidence.get("entrypoint_sha256")
        size_bytes = evidence.get("entrypoint_size_bytes")

        if (
            not isinstance(entrypoint, str)
            or not entrypoint.strip()
            or not entrypoint.lower().endswith(".py")
        ):
            continue

        if (
            not isinstance(sha256, str)
            or len(sha256) != 64
            or re.fullmatch(
                r"[0-9a-fA-F]{64}",
                sha256,
            ) is None
        ):
            continue

        if (
            not isinstance(size_bytes, int)
            or isinstance(size_bytes, bool)
            or size_bytes < 0
        ):
            continue

        return {
            "entrypoint": entrypoint.strip(),
            "entrypoint_sha256": sha256.lower(),
            "entrypoint_size_bytes": size_bytes,
        }

    return None


def _execute_structured_http_service_task(
    mission_id: int,
    task: Any,
    artifact_path: str,
) -> dict[str, Any]:
    """
    Execute structured HTTP verification against the exact entrypoint
    attested by persisted verified Builder evidence.
    """
    checks = _structured_http_service_checks(task)

    if not checks:
        raise RuntimeError(
            "HTTP service execution requested without a valid "
            "structured HTTP verification contract."
        )

    builder_evidence = (
        _latest_verified_builder_entrypoint_evidence(
            mission_id
        )
    )

    if builder_evidence is None:
        raise RuntimeError(
            "HTTP service execution requires persisted verified "
            "Builder entrypoint evidence."
        )

    if builder_evidence["entrypoint"] != artifact_path:
        raise RuntimeError(
            "HTTP service execution denied because the selected "
            "entrypoint does not match verified Builder evidence."
        )

    executor_checks = []

    for check in checks:
        executor_check = {
            "method": check["method"],
            "path": check["path"],
            "expected_status": check["expected_status"],
            "restart_before": check["restart_before"],
        }

        if "json" in check:
            executor_check["json_body"] = check["json"]

        if "expected_json" in check:
            executor_check["expected_json"] = (
                check["expected_json"]
            )

        executor_checks.append(executor_check)

    return execute_loopback_http_service_checks(
        mission_id,
        artifact_path,
        executor_checks,
        expected_sha256=builder_evidence[
            "entrypoint_sha256"
        ],
        expected_size_bytes=builder_evidence[
            "entrypoint_size_bytes"
        ],
    )


def _latest_builder_entrypoint(
    mission_id: int,
) -> str | None:
    """
    Return the newest validated Builder entrypoint recorded for
    this mission.

    Builder task results are persisted by NUTTZ-OS after Workspace
    Manager has verified the referenced file exists.
    """
    conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT result
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Completed'
                AND result LIKE 'BUILDER AGENT: COMPLETED%'
            ORDER BY position DESC, id DESC
            """,
            (mission_id,),
        ).fetchall()
    finally:
        conn.close()

    marker = "VERIFIED BUILDER EVIDENCE:\n"

    for row in rows:
        result = row["result"]

        if (
            not isinstance(result, str)
            or marker not in result
        ):
            continue

        evidence_text = result.split(
            marker,
            1,
        )[1].lstrip()

        try:
            evidence, _ = json.JSONDecoder().raw_decode(
                evidence_text
            )
        except json.JSONDecodeError:
            continue

        if (
            not isinstance(evidence, dict)
            or evidence.get("verified") is not True
        ):
            continue

        entrypoint = evidence.get("entrypoint")

        if (
            isinstance(entrypoint, str)
            and entrypoint.strip()
            and entrypoint.lower().endswith(".py")
        ):
            return entrypoint.strip()

    return None


def _select_python_artifact(
    mission_id: int,
    task: Any,
) -> str:
    """
    Resolve the Python artifact deterministically.

    Prefer an explicit .py path in the task. Otherwise v1 requires
    exactly one Python artifact in the mission workspace.
    """
    task_text = (
        f"{task['title']}\n"
        f"{task['instructions']}"
    )

    explicit_matches = [
        match.group("path")
        for match in PYTHON_ARTIFACT_PATTERN.finditer(
            task_text
        )
    ]

    if explicit_matches:
        return explicit_matches[0]

    builder_entrypoint = _latest_builder_entrypoint(
        mission_id
    )

    if builder_entrypoint:
        return builder_entrypoint

    workspace_name = f"mission-{mission_id}"

    listing = list_workspace_files(
        workspace_name
    )

    python_files = [
        item["path"]
        for item in listing.get("files", [])
        if isinstance(item, dict)
        and str(item.get("path", "")).lower().endswith(".py")
    ]

    if not python_files:
        raise RuntimeError(
            "Workspace execution requested, but no Python "
            "artifact exists in the mission workspace."
        )

    if len(python_files) != 1:
        raise RuntimeError(
            "Workspace Executor could not determine the project "
            "entrypoint. The execution task did not name a Python "
            "file, no validated Builder entrypoint was available, "
            "and the workspace contains multiple Python files."
        )

    return python_files[0]


def ensure_repair_history_table() -> None:
    """
    Ensure durable Builder repair history storage exists.

    Repair history is intentionally separate from mission_tasks.result
    and mission_events so verified repair evidence remains structured
    and queryable across the lifetime of a mission.
    """
    conn = get_connection()

    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mission_repair_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mission_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                task_position INTEGER NOT NULL,
                workspace TEXT NOT NULL,
                entrypoint TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                confidence_score INTEGER,
                confidence_level TEXT,
                verified INTEGER NOT NULL DEFAULT 0,
                primary_target TEXT,
                primary_target_repaired INTEGER NOT NULL DEFAULT 0,
                traceback_targets TEXT NOT NULL DEFAULT '[]',
                changed_files TEXT NOT NULL DEFAULT '[]',
                repair_evidence TEXT NOT NULL DEFAULT '{}',
                final_execution TEXT NOT NULL DEFAULT '{}',
                confidence_evidence TEXT NOT NULL DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (mission_id) REFERENCES missions(id),
                FOREIGN KEY (task_id) REFERENCES mission_tasks(id)
            )
            """
        )

        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(mission_repair_history)"
            ).fetchall()
        }

        if "outcome" not in columns:
            conn.execute(
                """
                ALTER TABLE mission_repair_history
                ADD COLUMN outcome TEXT NOT NULL
                DEFAULT 'verified'
                """
            )

        if "rollback_evidence" not in columns:
            conn.execute(
                """
                ALTER TABLE mission_repair_history
                ADD COLUMN rollback_evidence TEXT NOT NULL
                DEFAULT '{}'
                """
            )

        if "fingerprint" not in columns:
            conn.execute(
                """
                ALTER TABLE mission_repair_history
                ADD COLUMN fingerprint TEXT
                """
            )

        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_mission_repair_history_fingerprint
            ON mission_repair_history(fingerprint)
            WHERE fingerprint IS NOT NULL
            """
        )

        conn.commit()

    finally:
        conn.close()


def _repair_history_fingerprint(
    mission_id: int,
    task_id: int,
    task_position: int,
    workspace: str,
    entrypoint: str,
    outcome: str,
    repair_evidence: dict[str, Any],
    final_execution: dict[str, Any],
    acceptance_evidence: dict[str, Any],
    rollback_evidence: dict[str, Any],
) -> str:
    """
    Build a deterministic identity for one Builder repair event.

    Canonical JSON makes logically identical evidence produce the
    same fingerprint regardless of dictionary insertion order.
    """
    payload = {
        "mission_id": mission_id,
        "task_id": task_id,
        "task_position": task_position,
        "workspace": workspace,
        "entrypoint": entrypoint,
        "outcome": outcome,
        "repair_evidence": repair_evidence,
        "final_execution": final_execution,
        "acceptance_evidence": acceptance_evidence,
        "rollback_evidence": rollback_evidence,
    }

    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )

    return hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()


def record_repair_history(
    mission_id: int,
    task_id: int,
    task_position: int,
    repair_result: dict[str, Any],
    final_execution: dict[str, Any],
    confidence: dict[str, Any] | None,
    outcome: str = "verified",
    rollback_evidence: dict[str, Any] | None = None,
    acceptance_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Persist one independently verified Builder repair attempt.

    JSON evidence is stored verbatim so future UI/reporting code can
    inspect the original deterministic evidence without reparsing the
    human-readable mission task result.
    """
    ensure_repair_history_table()

    repair_evidence = repair_result.get("evidence", {})

    if not isinstance(repair_evidence, dict):
        repair_evidence = {}

    if not isinstance(confidence, dict):
        confidence = {}

    if not isinstance(rollback_evidence, dict):
        rollback_evidence = {}

    if not isinstance(acceptance_evidence, dict):
        acceptance_evidence = {}

    allowed_outcomes = {
        "verified",
        "failed_rolled_back",
        "failed_rollback_incomplete",
    }

    if outcome not in allowed_outcomes:
        raise ValueError(
            f"Unsupported Builder repair outcome: {outcome}"
        )

    traceback_targets = confidence.get(
        "traceback_targets",
        repair_evidence.get(
            "traceback_targets",
            [],
        ),
    )

    if not isinstance(traceback_targets, list):
        traceback_targets = []

    changed_files = confidence.get(
        "changed_files",
        [],
    )

    if not isinstance(changed_files, list):
        changed_files = []

    workspace = repair_result.get(
        "workspace",
        repair_evidence.get("workspace", ""),
    )

    entrypoint = repair_result.get(
        "entrypoint",
        repair_evidence.get("entrypoint", ""),
    )

    summary = repair_result.get("summary", "")

    primary_target = confidence.get(
        "primary_target",
        repair_evidence.get(
            "traceback_primary_target"
        ),
    )

    execution_verified = (
        final_execution.get("verified") is True
        and final_execution.get("exit_code") == 0
    )

    acceptance_failed = (
        acceptance_evidence.get("applicable") is True
        and acceptance_evidence.get("verified") is not True
    )

    verified = (
        execution_verified
        and not acceptance_failed
    )

    rollback_restored = (
        rollback_evidence.get("restored") is True
    )

    if outcome == "verified":
        if not verified:
            raise ValueError(
                "Verified Builder repair history requires "
                "successful final execution evidence."
            )

        if rollback_evidence:
            raise ValueError(
                "Verified Builder repair history must not "
                "contain rollback evidence."
            )

    elif outcome == "failed_rolled_back":
        if verified:
            raise ValueError(
                "Failed Builder repair history cannot contain "
                "successful final execution evidence."
            )

        if not rollback_restored:
            raise ValueError(
                "failed_rolled_back requires rollback evidence "
                "with restored=true."
            )

    elif outcome == "failed_rollback_incomplete":
        if verified:
            raise ValueError(
                "Incomplete rollback history cannot contain "
                "successful final execution evidence."
            )

        if rollback_evidence.get("restored") is not False:
            raise ValueError(
                "failed_rollback_incomplete requires rollback "
                "evidence with restored=false."
            )

    fingerprint = _repair_history_fingerprint(
        mission_id=mission_id,
        task_id=task_id,
        task_position=task_position,
        workspace=str(workspace),
        entrypoint=str(entrypoint),
        outcome=outcome,
        repair_evidence=repair_evidence,
        final_execution=final_execution,
        acceptance_evidence=acceptance_evidence,
        rollback_evidence=rollback_evidence,
    )

    conn = get_connection()

    try:
        existing = conn.execute(
            """
            SELECT id
            FROM mission_repair_history
            WHERE fingerprint = ?
            LIMIT 1
            """,
            (fingerprint,),
        ).fetchone()

        if existing is not None:
            history_id = int(existing["id"])

            print(
                "Builder repair history duplicate suppressed:",
                history_id,
            )

            row = conn.execute(
                """
                SELECT *
                FROM mission_repair_history
                WHERE id = ?
                """,
                (history_id,),
            ).fetchone()

            result = dict(row)
            result["created"] = False
            return result

        try:
            cursor = conn.execute(
                """
                INSERT INTO mission_repair_history (
                    mission_id,
                    task_id,
                    task_position,
                    workspace,
                    entrypoint,
                    summary,
                    confidence_score,
                    confidence_level,
                    verified,
                    primary_target,
                    primary_target_repaired,
                    traceback_targets,
                    changed_files,
                    repair_evidence,
                    final_execution,
                    confidence_evidence,
                    outcome,
                    rollback_evidence,
                    fingerprint
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    mission_id,
                    task_id,
                    task_position,
                    str(workspace),
                    str(entrypoint),
                    str(summary),
                    confidence.get("score"),
                    confidence.get("level"),
                    1 if verified else 0,
                    primary_target,
                    (
                        1
                        if confidence.get(
                            "primary_target_repaired"
                        ) is True
                        else 0
                    ),
                    json.dumps(
                        traceback_targets,
                        sort_keys=True,
                    ),
                    json.dumps(
                        changed_files,
                        sort_keys=True,
                    ),
                    json.dumps(
                        repair_evidence,
                        sort_keys=True,
                    ),
                    json.dumps(
                        final_execution,
                        sort_keys=True,
                    ),
                    json.dumps(
                        confidence,
                        sort_keys=True,
                    ),
                    outcome,
                    json.dumps(
                        rollback_evidence,
                        sort_keys=True,
                    ),
                    fingerprint,
                ),
            )

            conn.commit()

            history_id = cursor.lastrowid

        except sqlite3.IntegrityError:
            conn.rollback()

            row = conn.execute(
                """
                SELECT *
                FROM mission_repair_history
                WHERE fingerprint = ?
                LIMIT 1
                """,
                (fingerprint,),
            ).fetchone()

            if row is None:
                raise

            history_id = int(row["id"])

            print(
                "Builder repair history concurrent "
                "duplicate suppressed:",
                history_id,
            )

            result = dict(row)
            result["created"] = False
            return result

    finally:
        conn.close()

    return {
        "id": history_id,
        "created": True,
        "mission_id": mission_id,
        "task_id": task_id,
        "task_position": task_position,
        "workspace": str(workspace),
        "entrypoint": str(entrypoint),
        "summary": str(summary),
        "confidence_score": confidence.get(
            "score"
        ),
        "confidence_level": confidence.get(
            "level"
        ),
        "verified": verified,
        "primary_target": primary_target,
        "primary_target_repaired": (
            confidence.get(
                "primary_target_repaired"
            ) is True
        ),
        "traceback_targets": traceback_targets,
        "changed_files": changed_files,
        "outcome": outcome,
        "rollback_evidence": rollback_evidence,
    }


def get_repair_history(
    mission_id: int,
) -> list[dict[str, Any]]:
    """
    Return structured Builder repair history for one mission.
    """
    ensure_repair_history_table()

    conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT
                id,
                mission_id,
                task_id,
                task_position,
                workspace,
                entrypoint,
                summary,
                confidence_score,
                confidence_level,
                verified,
                primary_target,
                primary_target_repaired,
                traceback_targets,
                changed_files,
                repair_evidence,
                final_execution,
                confidence_evidence,
                outcome,
                rollback_evidence,
                created_at
            FROM mission_repair_history
            WHERE mission_id = ?
            ORDER BY id ASC
            """,
            (mission_id,),
        ).fetchall()

    finally:
        conn.close()

    history = []

    for row in rows:
        history.append(
            {
                "id": row["id"],
                "mission_id": row["mission_id"],
                "task_id": row["task_id"],
                "task_position": row[
                    "task_position"
                ],
                "workspace": row["workspace"],
                "entrypoint": row["entrypoint"],
                "summary": row["summary"],
                "confidence_score": row[
                    "confidence_score"
                ],
                "confidence_level": row[
                    "confidence_level"
                ],
                "verified": bool(row["verified"]),
                "primary_target": row[
                    "primary_target"
                ],
                "primary_target_repaired": bool(
                    row[
                        "primary_target_repaired"
                    ]
                ),
                "traceback_targets": json.loads(
                    row["traceback_targets"]
                    or "[]"
                ),
                "changed_files": json.loads(
                    row["changed_files"]
                    or "[]"
                ),
                "repair_evidence": json.loads(
                    row["repair_evidence"]
                    or "{}"
                ),
                "final_execution": json.loads(
                    row["final_execution"]
                    or "{}"
                ),
                "confidence": json.loads(
                    row["confidence_evidence"]
                    or "{}"
                ),
                "outcome": row["outcome"] or "verified",
                "rollback_evidence": json.loads(
                    row["rollback_evidence"]
                    or "{}"
                ),
                "created_at": row["created_at"],
            }
        )

    return history


def _repair_confidence(
    repair_result: dict[str, Any] | None,
    final_execution: dict[str, Any],
    acceptance_evidence: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Score confidence in a Builder repair using only verified repair and
    execution evidence.

    This score is deterministic. The Builder model does not choose it.
    """
    if not repair_result:
        return None

    if not isinstance(acceptance_evidence, dict):
        acceptance_evidence = {}

    repair_evidence = repair_result.get("evidence", {})

    if not isinstance(repair_evidence, dict):
        repair_evidence = {}

    files = repair_evidence.get("files", [])

    if not isinstance(files, list):
        files = []

    changed_paths = [
        item.get("path")
        for item in files
        if (
            isinstance(item, dict)
            and item.get("changed") is True
            and isinstance(item.get("path"), str)
        )
    ]

    traceback_targets = repair_evidence.get(
        "traceback_targets",
        [],
    )

    if not isinstance(traceback_targets, list):
        traceback_targets = []

    traceback_targets = [
        item
        for item in traceback_targets
        if isinstance(item, str)
    ]

    primary_target = repair_evidence.get(
        "traceback_primary_target"
    )

    execution_verified = (
        final_execution.get("verified") is True
        and final_execution.get("exit_code") == 0
    )

    acceptance_failed = (
        acceptance_evidence.get("applicable") is True
        and acceptance_evidence.get("verified") is not True
    )

    final_verified = (
        execution_verified
        and not acceptance_failed
    )

    score = 60 if final_verified else 0
    reasons = []
    deductions = []

    if final_verified:
        reasons.append(
            "Repaired project passed final execution and acceptance "
            "verification."
        )
    elif acceptance_failed:
        deductions.append(
            "Repaired project passed execution but failed deterministic "
            "task acceptance."
        )
    else:
        deductions.append(
            "Repaired project did not pass final execution verification."
        )

    if (
        isinstance(primary_target, str)
        and primary_target
        and primary_target in changed_paths
    ):
        score += 20
        reasons.append(
            "Primary traceback target was repaired."
        )
    elif primary_target:
        deductions.append(
            "Primary traceback target was not modified."
        )

    if traceback_targets and changed_paths:
        non_traceback_paths = [
            item
            for item in changed_paths
            if item not in traceback_targets
        ]

        if not non_traceback_paths:
            score += 10
            reasons.append(
                "All repaired files were traceback-linked."
            )
        else:
            penalty = min(
                20,
                10 * len(non_traceback_paths),
            )
            score -= penalty
            deductions.append(
                "Repair modified non-traceback file(s): "
                + ", ".join(non_traceback_paths)
            )

    elif not traceback_targets:
        score -= 10
        deductions.append(
            "No workspace-local traceback target was available."
        )

    if len(changed_paths) == 1:
        score += 10
        reasons.append(
            "Repair was limited to one project file."
        )
    elif len(changed_paths) > 1:
        reasons.append(
            f"Repair changed {len(changed_paths)} project files."
        )

    score = max(0, min(100, score))

    if score >= 85:
        level = "High"
    elif score >= 65:
        level = "Medium"
    else:
        level = "Low"

    return {
        "score": score,
        "level": level,
        "verified": final_verified,
        "primary_target": primary_target,
        "primary_target_repaired": (
            isinstance(primary_target, str)
            and primary_target in changed_paths
        ),
        "traceback_targets": traceback_targets,
        "changed_files": changed_paths,
        "reasons": reasons,
        "deductions": deductions,
    }


def _repair_result_for_evidence(
    repair_result: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """
    Return repair data safe for persisted/logged evidence.

    Internal rollback snapshots contain complete pre-repair file
    contents and must never be copied into task result evidence.
    """
    if not repair_result:
        return None

    return {
        key: value
        for key, value in repair_result.items()
        if key != "rollback_snapshot"
    }


def _rollback_failed_builder_repair(
    mission_id: int,
    task_position: int,
    repair_result: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """
    Restore the exact pre-repair files when repaired execution fails.

    Builder repair is only allowed to modify files that already existed,
    so every rollback target must have a verified pre-repair snapshot.
    """
    if not repair_result:
        return None

    workspace_name = repair_result.get("workspace")
    rollback_snapshot = repair_result.get("rollback_snapshot")

    if (
        not isinstance(workspace_name, str)
        or not workspace_name
        or not isinstance(rollback_snapshot, dict)
        or not rollback_snapshot
    ):
        raise RuntimeError(
            "Builder post-repair rollback snapshot is missing or invalid."
        )

    restored_files = []
    rollback_errors = []

    for relative_path, snapshot in reversed(
        list(rollback_snapshot.items())
    ):
        if (
            not isinstance(relative_path, str)
            or not relative_path
            or not isinstance(snapshot, dict)
            or not isinstance(snapshot.get("content"), str)
            or not isinstance(snapshot.get("sha256"), str)
        ):
            rollback_errors.append(
                f"{relative_path}: invalid rollback snapshot"
            )
            continue

        try:
            write_result = write_workspace_file(
                workspace_name,
                relative_path,
                snapshot["content"],
            )

            verification = read_workspace_file(
                workspace_name,
                relative_path,
            )

            if verification["sha256"] != snapshot["sha256"]:
                raise RuntimeError(
                    "restored SHA256 does not match "
                    "pre-repair snapshot"
                )

            if write_result["sha256"] != snapshot["sha256"]:
                raise RuntimeError(
                    "rollback write SHA256 does not match "
                    "pre-repair snapshot"
                )

            restored_files.append(
                {
                    "path": relative_path,
                    "sha256": verification["sha256"],
                    "verified": True,
                }
            )

        except Exception as rollback_error:
            rollback_errors.append(
                f"{relative_path}: {rollback_error}"
            )

    rollback_complete = not rollback_errors

    if rollback_complete:
        log_event(
            mission_id,
            "Workspace Executor",
            "repair_execution_rollback",
            (
                f"Restored {len(restored_files)} pre-repair file(s) "
                f"after repaired execution failed for task "
                f"{task_position}"
            ),
        )
    else:
        log_event(
            mission_id,
            "Workspace Executor",
            "repair_execution_rollback_incomplete",
            (
                f"Builder rollback was incomplete for task "
                f"{task_position}. Restored "
                f"{len(restored_files)} file(s); "
                f"{len(rollback_errors)} rollback error(s)."
            ),
        )

    return {
        "workspace": workspace_name,
        "restored": rollback_complete,
        "file_count": len(restored_files),
        "files": restored_files,
        "errors": rollback_errors,
    }


def _assert_terminal_worker_ownership(
    conn: Any,
    mission_id: int,
    worker_owner_token: str | None,
) -> None:
    """
    Fence terminal transitions against conflicting worker ownership.

    Worker-owned transitions require the exact active lease token.
    Tokenless manual transitions are allowed only when no active
    worker lease owns the mission.
    """
    lease = conn.execute(
        """
        SELECT
            owner_token,
            expires_at
        FROM mission_worker_leases
        WHERE mission_id=?
        """,
        (mission_id,),
    ).fetchone()

    if worker_owner_token is None:
        if lease is None:
            return

        try:
            expires_at = datetime.fromisoformat(
                lease["expires_at"]
            )
        except (TypeError, ValueError) as error:
            raise RuntimeError(
                f"Mission {mission_id} worker lease expiry is invalid."
            ) from error

        if expires_at > datetime.now(timezone.utc):
            raise RuntimeError(
                f"Mission {mission_id} acquired an active worker "
                "lease before the manual terminal transition."
            )

        return

    if lease is None:
        raise RuntimeError(
            f"Mission {mission_id} worker lease was lost before "
            "the task terminal transition."
        )

    try:
        expires_at = datetime.fromisoformat(
            lease["expires_at"]
        )
    except (TypeError, ValueError) as error:
        raise RuntimeError(
            f"Mission {mission_id} worker lease expiry is invalid."
        ) from error

    if (
        lease["owner_token"] != worker_owner_token
        or expires_at <= datetime.now(timezone.utc)
    ):
        raise RuntimeError(
            f"Mission {mission_id} worker ownership was lost before "
            "the task terminal transition."
        )


def _complete_workspace_execution_task(
    mission: Any,
    task: Any,
    execution_token: str,
    worker_owner_token: str | None,
) -> dict[str, Any]:
    """Execute and persist verified Builder workspace evidence."""
    mission_id = int(mission["id"])

    artifact_path = _select_python_artifact(
        mission_id,
        task,
    )

    log_event(
        mission_id,
        "Executor",
        "routing",
        (
            f"Task {task['position']} routed to Workspace Executor "
            f"for verified execution of {artifact_path}"
        ),
    )

    command_sequence = (
        _controlled_workspace_command_sequence(
            task,
            artifact_path,
        )
    )

    controlled_arguments = (
        _controlled_workspace_arguments(
            task,
            artifact_path,
        )
        or []
    )

    if len(command_sequence) > 1:
        log_event(
            mission_id,
            "Workspace Executor",
            "command_sequence_fixture",
            (
                f"Task {task['position']} is using "
                f"{len(command_sequence)} controlled "
                "process invocations for deterministic verification."
            ),
        )
    elif controlled_arguments:
        log_event(
            mission_id,
            "Workspace Executor",
            "argument_fixture",
            (
                f"Task {task['position']} is using "
                f"{len(controlled_arguments)} controlled "
                "argument fixture(s) for deterministic verification."
            ),
        )

    controlled_stdin = _controlled_workspace_stdin(
        task,
    )

    if controlled_stdin is not None:
        log_event(
            mission_id,
            "Workspace Executor",
            "stdin_fixture",
            (
                f"Task {task['position']} is using bounded "
                "controlled stdin for deterministic CLI verification."
            ),
        )

    try:
        evidence = _execute_controlled_workspace_artifact(
            mission_id,
            artifact_path,
            controlled_stdin=controlled_stdin,
            controlled_arguments=controlled_arguments,
            command_sequence=command_sequence,
        )

        repair_result = None
        initial_evidence = None

        acceptance = _evaluate_execution_acceptance(
            task,
            evidence,
        )

        execution_failed = (
            not evidence.get("verified")
            or evidence.get("exit_code") != 0
        )

        acceptance_failed = (
            acceptance.get("applicable") is True
            and acceptance.get("verified") is not True
        )

        if execution_failed or acceptance_failed:
            initial_evidence = dict(evidence)
            initial_evidence["acceptance"] = acceptance

            failure_details = []

            if execution_failed:
                stderr_excerpt = str(
                    evidence.get("stderr", "")
                ).strip()

                if len(stderr_excerpt) > 400:
                    stderr_excerpt = (
                        stderr_excerpt[:400]
                        + "...[truncated]"
                    )

                failure_details.append(
                    "execution failed with exit code "
                    f"{evidence.get('exit_code')}; "
                    f"stderr={stderr_excerpt!r}"
                )

            if acceptance_failed:
                expected_excerpt = str(
                    acceptance.get("expected", "")
                )[:240]

                actual_excerpt = str(
                    acceptance.get("actual", "")
                )[:240]

                failure_details.append(
                    f"exact stdout expected "
                    f"{expected_excerpt!r} but received "
                    f"{actual_excerpt!r}"
                )

            log_event(
                mission_id,
                "Workspace Executor",
                "verification_failed",
                (
                    f"Task {task['position']} verification evidence: "
                    + " | ".join(failure_details)
                ),
            )

            log_event(
                mission_id,
                "Workspace Executor",
                "repairing",
                (
                    f"Task {task['position']} execution or "
                    "exact-output verification failed. Builder is "
                    "attempting one automatic repair."
                ),
            )

            repair_result = repair_artifact(
                mission_id=mission_id,
                mission_title=mission["title"],
                task_id=task["id"],
                task_position=task["position"],
                task_title=task["title"],
                task_instructions=task["instructions"],
                artifact_path=artifact_path,
                execution_evidence=initial_evidence,
            )

            log_event(
                mission_id,
                "Workspace Executor",
                "retesting",
                (
                    f"Task {task['position']} repaired artifact "
                    f"{artifact_path}; executing again"
                ),
            )

            evidence = _execute_controlled_workspace_artifact(
                mission_id,
                artifact_path,
                controlled_stdin=controlled_stdin,
                controlled_arguments=controlled_arguments,
                command_sequence=command_sequence,
            )

        acceptance = _evaluate_execution_acceptance(
            task,
            evidence,
        )

        execution_failed = (
            not evidence.get("verified")
            or evidence.get("exit_code") != 0
        )

        acceptance_failed = (
            acceptance.get("applicable") is True
            and acceptance.get("verified") is not True
        )

        if execution_failed or acceptance_failed:
            rollback_result = None

            if repair_result:
                rollback_result = _rollback_failed_builder_repair(
                    mission_id,
                    int(task["position"]),
                    repair_result,
                )

                failed_confidence = _repair_confidence(
                    repair_result,
                    evidence,
                    acceptance,
                )

                failed_outcome = (
                    "failed_rolled_back"
                    if rollback_result.get("restored") is True
                    else "failed_rollback_incomplete"
                )

                failed_history = record_repair_history(
                    mission_id,
                    int(task["id"]),
                    int(task["position"]),
                    repair_result,
                    evidence,
                    failed_confidence,
                    outcome=failed_outcome,
                    rollback_evidence=rollback_result,
                    acceptance_evidence=acceptance,
                )

                if failed_history.get("created") is True:
                    log_event(
                        mission_id,
                        "Executor",
                        "repair_history",
                        (
                            f"Recorded Builder repair failure history "
                            f"{failed_history['id']} for task "
                            f"{task['position']} with outcome "
                            f"{failed_outcome}"
                        ),
                    )

            failure_message = (
                "Workspace artifact failed deterministic task "
                "acceptance."
                if acceptance_failed
                else (
                    "Workspace artifact failed execution after one "
                    "automatic Builder repair attempt."
                )
            )

            raise RuntimeError(
                failure_message
                + "\n\n"
                + json.dumps(
                    {
                        "initial_execution": initial_evidence,
                        "repair": _repair_result_for_evidence(
                            repair_result
                        ),
                        "final_execution": evidence,
                        "acceptance": acceptance,
                        "rollback": rollback_result,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )

        manifest_result = write_project_manifest(
            workspace_name=evidence["workspace"],
            mission_id=mission_id,
            entrypoint=evidence["artifact"],
            runtime="python",
            run_command=[
                "python3",
                "-I",
                "-B",
                evidence["artifact"],
                *controlled_arguments,
            ],
            artifact_sha256=evidence["artifact_sha256"],
            artifact_size_bytes=evidence[
                "artifact_size_bytes"
            ],
            verified=True,
        )

        log_event(
            mission_id,
            "Workspace Executor",
            "manifest",
            (
                f"Verified project manifest written for "
                f"{evidence['artifact']}"
            ),
        )

        repair_confidence = _repair_confidence(
            repair_result,
            evidence,
            acceptance,
        )

        repair_history = None

        if (
            repair_result
            and repair_confidence
            and evidence.get("verified") is True
            and evidence.get("exit_code") == 0
        ):
            repair_history = record_repair_history(
                mission_id,
                int(task["id"]),
                int(task["position"]),
                repair_result,
                evidence,
                repair_confidence,
                acceptance_evidence=acceptance,
            )

            if repair_history.get("created") is True:
                log_event(
                    mission_id,
                    "Executor",
                    "repair_history",
                    (
                        f"Recorded verified Builder repair history "
                        f"{repair_history['id']} for task "
                        f"{task['position']} with confidence "
                        f"{repair_confidence['level']} "
                        f"{repair_confidence['score']}"
                    ),
                )

        result = (
            "WORKSPACE EXECUTION: VERIFIED\n\n"
            f"Artifact: {artifact_path}\n"
            f"Exit code: {evidence.get('exit_code')}\n"
            f"Stdout: {evidence.get('stdout', '').strip()}\n"
        )

        if repair_result:
            result += (
                "\nAUTO REPAIR: SUCCESS\n"
                f"{repair_result.get('summary', 'Artifact repaired.')}\n"
                "\nINITIAL EXECUTION EVIDENCE:\n"
                + json.dumps(
                    initial_evidence,
                    indent=2,
                    sort_keys=True,
                )
                + "\n\nREPAIR EVIDENCE:\n"
                + json.dumps(
                    repair_result.get("evidence", {}),
                    indent=2,
                    sort_keys=True,
                )
                + "\n\nREPAIR CONFIDENCE:\n"
                + json.dumps(
                    repair_confidence,
                    indent=2,
                    sort_keys=True,
                )
            )

        result += (
            "\n\nVERIFIED EXECUTION EVIDENCE:\n"
            + json.dumps(
                evidence,
                indent=2,
                sort_keys=True,
            )
            + "\n\nDETERMINISTIC ACCEPTANCE EVIDENCE:\n"
            + json.dumps(
                acceptance,
                indent=2,
                sort_keys=True,
            )
        )

    except Exception as error:
        conn = get_connection()

        try:
            conn.execute("BEGIN IMMEDIATE")

            _assert_terminal_worker_ownership(
                conn,
                mission_id,
                worker_owner_token,
            )

            cursor = conn.execute(
                """
                UPDATE mission_tasks
                SET
                    status='Error',
                    result=?,
                    execution_token=NULL
                WHERE id=?
                  AND status='Running'
                  AND execution_token=?
                """,
                (
                    str(error),
                    task["id"],
                    execution_token,
                ),
            )

            if cursor.rowcount != 1:
                conn.rollback()
                raise RuntimeError(
                    f'Task {task["id"]} execution failed after its '
                    "persisted Running state was lost."
                ) from error

            conn.execute(
                """
                UPDATE missions
                SET
                    status='Error',
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (mission_id,),
            )

            conn.commit()
        finally:
            conn.close()

        log_event(
            mission_id,
            "Workspace Executor",
            "error",
            (
                f"Execution verification failed for task "
                f"{task['position']}: {error}"
            ),
        )

        raise

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            worker_owner_token,
        )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Completed',
                result=?,
                completed_at=CURRENT_TIMESTAMP,
                execution_token=NULL
            WHERE id=?
              AND status='Running'
              AND execution_token=?
            """,
            (
                result,
                task["id"],
                execution_token,
            ),
        )

        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                f'Task {task["id"]} completion was rejected because '
                "its persisted Running state was lost."
            )

        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(
                    CASE
                        WHEN status='Completed' THEN 1
                        ELSE 0
                    END
                ) AS completed
            FROM mission_tasks
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        total = counts["total"] or 1
        completed = counts["completed"] or 0

        if completed == total:
            progress = 99
        else:
            progress = 20 + int(
                (completed / total) * 80
            )

        mission_status = "Running"

        conn.execute(
            """
            UPDATE missions
            SET
                status=?,
                progress=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (
                mission_status,
                progress,
                mission_id,
            ),
        )

        conn.commit()
    finally:
        conn.close()

    log_event(
        mission_id,
        "Workspace Executor",
        "completed",
        (
            f"Task {task['position']} verified {artifact_path}: "
            f"exit code {evidence['exit_code']}"
        ),
    )

    return {
        "mission_id": mission_id,
        "task_id": task["id"],
        "position": task["position"],
        "title": task["title"],
        "status": "Completed",
        "result": result,
        "mission_status": mission_status,
        "progress": progress,
        "tool_results": [],
        "evidence": evidence,
        "manifest": manifest_result,
        "repair": repair_result,
        "initial_evidence": initial_evidence,
        "agent": "Workspace Executor",
    }


def _complete_http_service_execution_task(
    mission: Any,
    task: Any,
    execution_token: str,
    worker_owner_token: str | None,
) -> dict[str, Any]:
    """Execute and persist verified HTTP service evidence."""
    mission_id = int(mission["id"])

    artifact_path = _select_python_artifact(
        mission_id,
        task,
    )

    log_event(
        mission_id,
        "Executor",
        "routing",
        (
            f"Task {task['position']} routed to managed HTTP "
            f"service verification for {artifact_path}"
        ),
    )

    try:
        evidence = _execute_structured_http_service_task(
            mission_id,
            task,
            artifact_path,
        )

        if evidence.get("verified") is not True:
            raise RuntimeError(
                "HTTP service failed deterministic verification."
                + "\n\n"
                + json.dumps(
                    evidence,
                    indent=2,
                    sort_keys=True,
                )
            )

        if evidence.get("service_stopped") is not True:
            raise RuntimeError(
                "HTTP service verification completed but the managed "
                "service did not stop cleanly."
            )

        manifest_result = write_project_manifest(
            workspace_name=evidence["workspace"],
            mission_id=mission_id,
            entrypoint=evidence["artifact"],
            runtime="python",
            run_command=[
                "python-asgi",
                evidence["artifact"],
            ],
            artifact_sha256=evidence[
                "artifact_sha256"
            ],
            artifact_size_bytes=evidence[
                "artifact_size_bytes"
            ],
            verified=True,
            launch_type="python-asgi",
        )

        log_event(
            mission_id,
            "Workspace Executor",
            "manifest",
            (
                "Verified ASGI project manifest written for "
                f"{evidence['artifact']}"
            ),
        )

        result = (
            "HTTP SERVICE EXECUTION: VERIFIED\n\n"
            f"Artifact: {artifact_path}\n"
            f"Checks: {evidence.get('check_count', 0)}/"
            f"{evidence.get('requested_check_count', 0)}\n"
            f"Restarts: {evidence.get('restart_count', 0)}\n"
            f"Service stopped: {evidence.get('service_stopped')}\n"
            "\nVERIFIED HTTP SERVICE EVIDENCE:\n"
            + json.dumps(
                evidence,
                indent=2,
                sort_keys=True,
            )
        )

    except Exception as error:
        conn = get_connection()

        try:
            conn.execute("BEGIN IMMEDIATE")

            _assert_terminal_worker_ownership(
                conn,
                mission_id,
                worker_owner_token,
            )

            cursor = conn.execute(
                """
                UPDATE mission_tasks
                SET
                    status='Error',
                    result=?,
                    execution_token=NULL
                WHERE id=?
                  AND status='Running'
                  AND execution_token=?
                """,
                (
                    str(error),
                    task["id"],
                    execution_token,
                ),
            )

            if cursor.rowcount != 1:
                conn.rollback()
                raise RuntimeError(
                    f'Task {task["id"]} HTTP execution failed after '
                    "its persisted Running state was lost."
                ) from error

            conn.execute(
                """
                UPDATE missions
                SET
                    status='Error',
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (mission_id,),
            )

            conn.commit()
        finally:
            conn.close()

        log_event(
            mission_id,
            "Workspace Executor",
            "http_error",
            (
                f"HTTP verification failed for task "
                f"{task['position']}: {error}"
            ),
        )

        raise

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            worker_owner_token,
        )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Completed',
                result=?,
                completed_at=CURRENT_TIMESTAMP,
                execution_token=NULL
            WHERE id=?
              AND status='Running'
              AND execution_token=?
            """,
            (
                result,
                task["id"],
                execution_token,
            ),
        )

        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                f'Task {task["id"]} HTTP completion was rejected '
                "because its persisted Running state was lost."
            )

        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(
                    CASE
                        WHEN status='Completed' THEN 1
                        ELSE 0
                    END
                ) AS completed
            FROM mission_tasks
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        total = counts["total"] or 1
        completed = counts["completed"] or 0

        if completed == total:
            progress = 99
        else:
            progress = 20 + int(
                (completed / total) * 80
            )

        mission_status = "Running"

        conn.execute(
            """
            UPDATE missions
            SET
                status=?,
                progress=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (
                mission_status,
                progress,
                mission_id,
            ),
        )

        conn.commit()
    finally:
        conn.close()

    log_event(
        mission_id,
        "Workspace Executor",
        "http_completed",
        (
            f"Task {task['position']} verified HTTP service "
            f"{artifact_path}"
        ),
    )

    return {
        "mission_id": mission_id,
        "task_id": task["id"],
        "position": task["position"],
        "title": task["title"],
        "status": "Completed",
        "result": result,
        "mission_status": mission_status,
        "progress": progress,
        "tool_results": [],
        "evidence": evidence,
        "manifest": manifest_result,
        "agent": "Workspace Executor",
    }


BUILDER_TASK_PATTERN = re.compile(
    r"""
    \b(
        build|
        implement|
        create|
        generate|
        write|
        scaffold|
        code|
        develop|
        modify|
        update|
        edit|
        append|
        replace|
        rewrite
    )\b
    .{0,180}
    \b(
        file|
        files|
        code|
        script|
        program|
        application|
        app|
        module|
        package|
        component|
        project|
        source|
        artifact
    )\b
    """,
    flags=re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


CODE_IMPLEMENTATION_PATTERN = re.compile(
    r"""
    \b(
        implement|
        modify|
        update|
        edit|
        rewrite|
        refactor
    )\b
    .{0,240}
    (
        \bsys\.argv\b|
        \bcommand[- ]line\s+argument(?:s|\s+parsing)?\b|
        \bargument\s+parsing\b|
        \bcommand\s+logic\b|
        \bfunction\b|
        \bclass\b|
        \bimport\b|
        \bmodule\b
    )
    """,
    flags=re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


EXPLICIT_SOURCE_FILE_PATTERN = re.compile(
    r"""
    \b(
        build|
        implement|
        create|
        generate|
        write|
        scaffold|
        code|
        develop|
        modify|
        update|
        edit|
        append|
        replace|
        rewrite
    )\b
    .{0,180}
    \b[A-Za-z0-9_][A-Za-z0-9_.-]*\.py\b
    """,
    flags=re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


DIRECTORY_SETUP_PATTERN = re.compile(
    r"""
    \bcreate\s+
    (?:a\s+|an\s+)?
    (?:new\s+)?
    (?:project\s+)?
    director(?:y|ies)\b
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


EXPLICIT_BUILD_ARTIFACT_PATTERN = re.compile(
    r"""
    \b(
        build|
        implement|
        create|
        generate|
        write|
        scaffold|
        code|
        develop|
        modify|
        update|
        edit|
        append|
        replace|
        rewrite
    )\b
    .{0,120}
    \b(
        file|
        files|
        code|
        script|
        program|
        application|
        app|
        module|
        package|
        component|
        source|
        artifact
    )\b
    """,
    flags=re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


def _is_builder_task(task: Any) -> bool:
    """Return True only for tasks that explicitly request build artifacts."""
    task_text = (
        f"{task['title']}\n"
        f"{task['instructions']}"
    )

    if (
        DIRECTORY_SETUP_PATTERN.search(task_text)
        and not EXPLICIT_BUILD_ARTIFACT_PATTERN.search(
            task_text
        )
    ):
        return False

    return bool(
        BUILDER_TASK_PATTERN.search(task_text)
        or EXPLICIT_SOURCE_FILE_PATTERN.search(task_text)
        or CODE_IMPLEMENTATION_PATTERN.search(task_text)
    )


def _future_project_task_state(
    mission_id: int,
    current_position: int,
) -> dict[str, bool]:
    """
    Inspect unfinished later tasks before automatically executing a
    Builder project.

    Auto-run is deferred when a later Builder task may still modify the
    project or when Planner already supplied an explicit execution task.
    """
    conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                instructions,
                status
            FROM mission_tasks
            WHERE
                mission_id=?
                AND position>?
                AND status IN (
                    'Pending',
                    'Running',
                    'Blocked'
                )
            ORDER BY position ASC
            """,
            (
                mission_id,
                current_position,
            ),
        ).fetchall()
    finally:
        conn.close()

    later_builder = False
    later_execution = False

    for row in rows:
        if (
            _is_workspace_execution_task(row)
            or _is_http_service_execution_task(row)
        ):
            later_execution = True

        if _is_builder_task(row):
            later_builder = True

    return {
        "later_builder": later_builder,
        "later_execution": later_execution,
    }


def _complete_builder_task(
    mission: Any,
    task: Any,
    execution_token: str,
    worker_owner_token: str | None,
) -> dict[str, Any]:
    """Execute a Builder task and persist its verified artifacts."""
    mission_id = int(mission["id"])

    log_event(
        mission_id,
        "Executor",
        "routing",
        (
            f"Task {task['position']} routed to Builder Agent "
            "for isolated workspace execution"
        ),
    )

    try:
        builder_result = build_task(
            mission_id=mission_id,
            mission_title=mission["title"],
            task_id=task["id"],
            task_position=task["position"],
            task_title=task["title"],
            task_instructions=task["instructions"],
        )

        evidence = builder_result.get("evidence", {})

        if builder_result.get("status") != "Completed":
            raise RuntimeError(
                "Builder Agent did not complete the task."
            )

        if not evidence.get("verified"):
            raise RuntimeError(
                "Builder Agent returned no verified artifact evidence."
            )

        artifacts = builder_result.get("artifacts", [])

        if not artifacts:
            raise RuntimeError(
                "Builder Agent completed without creating artifacts."
            )

        entrypoint = builder_result.get("entrypoint")

        auto_execution = None
        auto_repair = None
        initial_auto_execution = None
        manifest_result = None
        auto_run_skipped_reason = ""

        if entrypoint:
            future_state = _future_project_task_state(
                mission_id,
                int(task["position"]),
            )

            if future_state["later_execution"]:
                auto_run_skipped_reason = (
                    "A later explicit Workspace Executor task "
                    "will verify the project."
                )

                log_event(
                    mission_id,
                    "Builder",
                    "auto_run_deferred",
                    (
                        f"Builder project entrypoint {entrypoint} "
                        "was not auto-run because a later explicit "
                        "execution task exists"
                    ),
                )

            elif future_state["later_builder"]:
                auto_run_skipped_reason = (
                    "A later Builder task may still modify "
                    "the project."
                )

                log_event(
                    mission_id,
                    "Builder",
                    "auto_run_deferred",
                    (
                        f"Builder project entrypoint {entrypoint} "
                        "was not auto-run because later Builder "
                        "work remains"
                    ),
                )

            else:
                log_event(
                    mission_id,
                    "Builder",
                    "auto_verifying",
                    (
                        f"Builder completed the final runnable project "
                        f"stage; automatically verifying {entrypoint}"
                    ),
                )

                auto_execution = execute_python_artifact(
                    mission_id,
                    entrypoint,
                )

                if (
                    not auto_execution.get("verified")
                    or auto_execution.get("exit_code") != 0
                ):
                    initial_auto_execution = auto_execution

                    log_event(
                        mission_id,
                        "Workspace Executor",
                        "auto_repairing",
                        (
                            "Automatic Builder project verification "
                            f"failed for {entrypoint}; Builder is "
                            "attempting one automatic repair"
                        ),
                    )

                    auto_repair = repair_artifact(
                        mission_id=mission_id,
                        mission_title=mission["title"],
                        task_id=task["id"],
                        task_position=task["position"],
                        task_title=task["title"],
                        task_instructions=task["instructions"],
                        artifact_path=entrypoint,
                        execution_evidence=auto_execution,
                    )

                    log_event(
                        mission_id,
                        "Workspace Executor",
                        "auto_retesting",
                        (
                            f"Builder repaired automatic project "
                            f"entrypoint {entrypoint}; executing again"
                        ),
                    )

                    auto_execution = execute_python_artifact(
                        mission_id,
                        entrypoint,
                    )

                auto_acceptance = _evaluate_execution_acceptance(
                    task,
                    auto_execution,
                )

                auto_execution_failed = (
                    not auto_execution.get("verified")
                    or auto_execution.get("exit_code") != 0
                )

                auto_acceptance_failed = (
                    auto_acceptance.get("applicable") is True
                    and auto_acceptance.get("verified") is not True
                )

                if (
                    auto_execution_failed
                    or auto_acceptance_failed
                ):
                    rollback_result = None

                    if auto_repair:
                        rollback_result = (
                            _rollback_failed_builder_repair(
                                mission_id,
                                int(task["position"]),
                                auto_repair,
                            )
                        )

                        failed_confidence = _repair_confidence(
                            auto_repair,
                            auto_execution,
                            auto_acceptance,
                        )

                        failed_outcome = (
                            "failed_rolled_back"
                            if rollback_result.get("restored") is True
                            else "failed_rollback_incomplete"
                        )

                        failed_history = record_repair_history(
                            mission_id,
                            int(task["id"]),
                            int(task["position"]),
                            auto_repair,
                            auto_execution,
                            failed_confidence,
                            outcome=failed_outcome,
                            rollback_evidence=rollback_result,
                            acceptance_evidence=auto_acceptance,
                        )

                        if failed_history.get("created") is True:
                            log_event(
                                mission_id,
                                "Executor",
                                "repair_history",
                                (
                                    "Recorded automatic Builder repair "
                                    f"failure history {failed_history['id']} "
                                    f"for task {task['position']} with "
                                    f"outcome {failed_outcome}"
                                ),
                            )

                    failure_message = (
                        "Automatic Builder project failed "
                        "deterministic task acceptance."
                        if auto_acceptance_failed
                        else (
                            "Automatic Builder project verification "
                            "failed after one automatic repair attempt."
                        )
                    )

                    raise RuntimeError(
                        failure_message
                        + "\n\n"
                        + json.dumps(
                            {
                                "initial_execution":
                                    initial_auto_execution,
                                "repair":
                                    _repair_result_for_evidence(
                                        auto_repair
                                    ),
                                "final_execution": auto_execution,
                                "acceptance": auto_acceptance,
                                "rollback": rollback_result,
                            },
                            indent=2,
                            sort_keys=True,
                        )
                    )

                manifest_result = write_project_manifest(
                    workspace_name=auto_execution["workspace"],
                    mission_id=mission_id,
                    entrypoint=auto_execution["artifact"],
                    runtime="python",
                    run_command=[
                        "python3",
                        "-I",
                        "-B",
                        auto_execution["artifact"],
                    ],
                    artifact_sha256=auto_execution[
                        "artifact_sha256"
                    ],
                    artifact_size_bytes=auto_execution[
                        "artifact_size_bytes"
                    ],
                    verified=True,
                )

                log_event(
                    mission_id,
                    "Workspace Executor",
                    "auto_verified",
                    (
                        f"Automatically verified Builder project "
                        f"{entrypoint}: exit code "
                        f"{auto_execution['exit_code']}"
                    ),
                )

                log_event(
                    mission_id,
                    "Workspace Executor",
                    "manifest",
                    (
                        "Verified project manifest automatically "
                        f"written for {entrypoint}"
                    ),
                )

        auto_repair_confidence = _repair_confidence(
            auto_repair,
            auto_execution or {},
            auto_acceptance if auto_execution else None,
        )

        auto_repair_history = None

        if (
            auto_repair
            and auto_repair_confidence
            and auto_execution
            and auto_execution.get("verified") is True
            and auto_execution.get("exit_code") == 0
        ):
            auto_repair_history = record_repair_history(
                mission_id,
                int(task["id"]),
                int(task["position"]),
                auto_repair,
                auto_execution,
                auto_repair_confidence,
                acceptance_evidence=auto_acceptance,
            )

            if auto_repair_history.get("created") is True:
                log_event(
                    mission_id,
                    "Executor",
                    "repair_history",
                    (
                        f"Recorded verified automatic Builder repair "
                        f"history {auto_repair_history['id']} for task "
                        f"{task['position']} with confidence "
                        f"{auto_repair_confidence['level']} "
                        f"{auto_repair_confidence['score']}"
                    ),
                )

        result = (
            "BUILDER AGENT: COMPLETED\n\n"
            f"{builder_result.get('summary', 'Builder task completed.')}\n\n"
            + (
                f"ENTRYPOINT: {builder_result['entrypoint']}\n\n"
                if builder_result.get("entrypoint")
                else ""
            )
            + "VERIFIED BUILDER EVIDENCE:\n"
            + json.dumps(
                evidence,
                indent=2,
                sort_keys=True,
            )
        )

        if auto_execution:
            result += (
                "\n\nAUTO PROJECT EXECUTION: VERIFIED\n\n"
                f"Entrypoint: {entrypoint}\n"
                f"Exit code: {auto_execution.get('exit_code')}\n"
                f"Stdout: "
                f"{auto_execution.get('stdout', '').strip()}\n"
            )

            if auto_repair:
                result += (
                    "\nAUTO REPAIR: SUCCESS\n"
                    f"{auto_repair.get('summary', 'Artifact repaired.')}\n"
                    "\nINITIAL AUTO EXECUTION EVIDENCE:\n"
                    + json.dumps(
                        initial_auto_execution,
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n\nAUTO REPAIR EVIDENCE:\n"
                    + json.dumps(
                        auto_repair.get("evidence", {}),
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n\nAUTO REPAIR CONFIDENCE:\n"
                    + json.dumps(
                        auto_repair_confidence,
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n"
                )

            result += (
                "\nVERIFIED AUTO EXECUTION EVIDENCE:\n"
                + json.dumps(
                    auto_execution,
                    indent=2,
                    sort_keys=True,
                )
                + "\n\nDETERMINISTIC ACCEPTANCE EVIDENCE:\n"
                + json.dumps(
                    auto_acceptance,
                    indent=2,
                    sort_keys=True,
                )
                + "\n\nVERIFIED PROJECT MANIFEST:\n"
                + json.dumps(
                    manifest_result,
                    indent=2,
                    sort_keys=True,
                )
            )

        elif entrypoint and auto_run_skipped_reason:
            result += (
                "\n\nAUTO PROJECT EXECUTION: DEFERRED\n\n"
                f"Entrypoint: {entrypoint}\n"
                f"Reason: {auto_run_skipped_reason}"
            )

    except Exception as error:
        conn = get_connection()

        try:
            conn.execute("BEGIN IMMEDIATE")

            _assert_terminal_worker_ownership(
                conn,
                mission_id,
                worker_owner_token,
            )

            cursor = conn.execute(
                """
                UPDATE mission_tasks
                SET
                    status='Error',
                    result=?,
                    execution_token=NULL
                WHERE id=?
                  AND status='Running'
                  AND execution_token=?
                """,
                (
                    str(error),
                    task["id"],
                    execution_token,
                ),
            )

            if cursor.rowcount != 1:
                conn.rollback()
                raise RuntimeError(
                    f'Task {task["id"]} execution failed after its '
                    "execution ownership was lost."
                ) from error

            conn.execute(
                """
                UPDATE missions
                SET
                    status='Error',
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (mission_id,),
            )

            conn.commit()
        finally:
            conn.close()

        log_event(
            mission_id,
            "Executor",
            "error",
            (
                f"Builder Agent failed task "
                f"{task['position']}: {error}"
            ),
        )

        raise

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            worker_owner_token,
        )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Completed',
                result=?,
                completed_at=CURRENT_TIMESTAMP,
                execution_token=NULL
            WHERE id=?
              AND status='Running'
              AND execution_token=?
            """,
            (
                result,
                task["id"],
                execution_token,
            ),
        )

        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                f'Task {task["id"]} completion was rejected because '
                "its execution ownership was lost."
            )

        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(
                    CASE
                        WHEN status='Completed' THEN 1
                        ELSE 0
                    END
                ) AS completed
            FROM mission_tasks
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        total = counts["total"] or 1
        completed = counts["completed"] or 0

        if completed == total:
            progress = 99
        else:
            progress = 20 + int(
                (completed / total) * 80
            )

        mission_status = "Running"

        conn.execute(
            """
            UPDATE missions
            SET
                status=?,
                progress=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (
                mission_status,
                progress,
                mission_id,
            ),
        )

        conn.commit()
    finally:
        conn.close()

    log_event(
        mission_id,
        "Executor",
        "completed",
        (
            f"Builder task {task['position']} completed "
            f"with {len(artifacts)} verified artifact(s)"
        ),
    )

    return {
        "mission_id": mission_id,
        "task_id": task["id"],
        "position": task["position"],
        "title": task["title"],
        "status": "Completed",
        "result": result,
        "mission_status": mission_status,
        "progress": progress,
        "tool_results": [],
        "builder": builder_result,
        "evidence": evidence,
        "auto_execution": auto_execution,
        "manifest": manifest_result,
        "auto_run": {
            "entrypoint": entrypoint,
            "attempted": auto_execution is not None,
            "verified": (
                bool(auto_execution)
                and auto_execution.get("verified") is True
            ),
            "skipped_reason": auto_run_skipped_reason,
        },
        "model": builder_result.get("model"),
        "agent": "Builder",
    }


SAFE_TOOL_RULES = (
    (
        "system.kernel",
        ("kernel", "operating system", "os version", "system status", "system health"),
    ),
    (
        "system.uptime",
        ("uptime", "load average", "system status", "system health"),
    ),
    (
        "system.disk",
        ("disk", "storage", "filesystem", "system status", "system health"),
    ),
    (
        "system.memory",
        ("memory", "ram", "system status", "system health"),
    ),
    (
        "python.version",
        ("python",),
    ),
    (
        "docker.version",
        ("docker", "container"),
    ),
    (
        "virtualbox.version",
        ("virtualbox", "vbox", "virtual machine"),
    ),
    (
        "pytest.version",
        ("pytest",),
    ),
)


def _task_safe_tool_names(task: Any) -> list[str]:
    """Select only predefined allowlisted tools using deterministic keywords."""
    task_text = f"{task['title']}\n{task['instructions']}".lower()
    selected = []

    for tool_name, keywords in SAFE_TOOL_RULES:
        if any(keyword in task_text for keyword in keywords):
            selected.append(tool_name)

    return selected


def _collect_safe_tool_results(task: Any) -> list[dict[str, Any]]:
    """Run only tools selected from the fixed Safe Tools registry."""
    return [
        run_tool(tool_name)
        for tool_name in _task_safe_tool_names(task)
    ]


SAFE_TOOL_VERIFICATION_PATTERN = re.compile(
    r"""
    \b(?:ensure|confirm|verify|check)\b
    .{0,160}
    \b(?:installed|available|accessible|version)\b
    """,
    flags=re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


EXPLICIT_MUTATION_PATTERN = re.compile(
    r"""
    \b(
        install|
        uninstall|
        configure|
        modify|
        delete|
        copy|
        move|
        deploy|
        restart|
        start|
        stop|
        execute|
        run|
        build|
        implement
    )\b
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


CONDITIONAL_INSTALL_PATTERN = re.compile(
    r"""
    \binstall\b
    [^\n!?]{0,120}?
    \bif\s+not\s+already\s+installed\b
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


def _safe_tool_verification_only(
    task: Any,
) -> bool:
    """
    Permit an allowlisted diagnostic to verify existing software without
    treating a misleading task title as authorization to modify the host.
    """
    if not _task_safe_tool_names(task):
        return False

    instructions = str(
        task["instructions"]
    )

    verification_match = (
        SAFE_TOOL_VERIFICATION_PATTERN.search(
            instructions
        )
    )
    conditional_install_match = (
        CONDITIONAL_INSTALL_PATTERN.search(
            instructions
        )
    )

    if (
        verification_match is None
        and conditional_install_match is None
    ):
        return False

    mutation_text = CONDITIONAL_INSTALL_PATTERN.sub(
        "",
        instructions,
    )

    if EXPLICIT_MUTATION_PATTERN.search(
        mutation_text
    ) is not None:
        return False

    return True


EVIDENCE_REQUIRED_RULES = (
    (
        "External research or source collection requires an approved "
        "research or network tool.",
        (
            r"\b(gather(?:ed|ing)?|collect(?:ed|ing)?|research(?:ed|ing)?|"
            r"search(?:ed|ing)?|browse(?:d|ing)?|look\s+up|fetch(?:ed|ing)?|"
            r"download(?:ed|ing)?|scrape(?:d|ing)?)\b"
        ),
    ),
    (
        "External delivery requires a submission receipt or approved "
        "delivery-tool result.",
        (
            r"\b(submit(?:ted|ting)?|send(?:ing)?|sent|email(?:ed|ing)?|"
            r"upload(?:ed|ing)?|publish(?:ed|ing)?|deploy(?:ed|ing)?|"
            r"post(?:ed|ing)?|deliver(?:ed|ing)?)\b"
        ),
    ),
    (
        "System-changing work requires an approved execution tool result.",
        (
            r"\b(run|execute|install|uninstall|start|stop|restart|configure|"
            r"modify|delete|copy|move|build|implement)\b"
        ),
    ),
    (
        "File or document production requires a verified artifact.",
        (
            r"\b(save|export|render|convert|format|finalize)\b"
            r".{0,160}\b(file|report|document|pdf|spreadsheet|archive|image)\b"
        ),
    ),
    (
        "External validation requires evidence from an approved tool.",
        (
            r"\b(test|inspect|scan|cross[- ]check|validate|verify|confirm)\b"
            r".{0,180}\b(files?|systems?|services?|servers?|networks?|"
            r"websites?|databases?|installations?|deployments?|submissions?|"
            r"citations?|sources?|facts?|records?)\b"
        ),
    ),
    (
        "Data-dependent analysis requires verified input data.",
        (
            r"\b(analy[sz]e|review|synthesi[sz]e)\b"
            r".{0,140}\b(data|sources?|documents?|evidence|records?|"
            r"findings?|information)\b"
        ),
    ),
)


def _evidence_requirement(task: Any) -> tuple[str, bool]:
    """
    Return the evidence requirement and whether current Safe Tools can
    satisfy it.
    """
    task_text = f"{task['title']}\n{task['instructions']}"
    safe_tool_names = _task_safe_tool_names(task)

    if (
        safe_tool_names
        and _safe_tool_verification_only(task)
    ):
        return (
            "An allowlisted local diagnostic can verify the existing "
            "installation without changing the system.",
            True,
        )

    for reason, pattern in EVIDENCE_REQUIRED_RULES:
        if re.search(
            pattern,
            task_text,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            return reason, False

    return "", False


def _safe_tool_evidence_verified(
    results: list[dict[str, Any]],
) -> bool:
    return bool(results) and all(
        result.get("status") == "success"
        and type(result.get("exit_code")) is int
        and result.get("exit_code") == 0
        for result in results
    )


def _block_task_for_missing_evidence(
    mission_id: int,
    task: Any,
    reason: str,
    tool_results: list[dict[str, Any]],
    safe_tools_can_satisfy: bool,
    execution_token: str,
    worker_owner_token: str | None,
) -> dict[str, Any]:
    evidence_record = {
        "required": True,
        "verified": False,
        "requirement": reason,
        "safe_tools_can_satisfy": safe_tools_can_satisfy,
        "selected_tools": _task_safe_tool_names(task),
        "tool_results": tool_results,
    }

    result = (
        "EVIDENCE GATE: BLOCKED\n\n"
        "This task was not marked Completed because NUTTZ-OS did not "
        "receive verified evidence for the requested real-world action.\n\n"
        f"Requirement: {reason}\n\n"
        "No language-model statement can substitute for executed tool "
        "evidence, a verified artifact, or a delivery receipt.\n\n"
        "EVIDENCE RECORD:\n"
        + json.dumps(evidence_record, indent=2, sort_keys=True)
    )

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            worker_owner_token,
        )

        mission_row = conn.execute(
            """
            SELECT progress
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        progress = (
            int(mission_row["progress"] or 0)
            if mission_row is not None
            else 0
        )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Blocked',
                result=?,
                completed_at=NULL,
                execution_token=NULL
            WHERE id=?
              AND status='Running'
              AND execution_token=?
            """,
            (
                result,
                task["id"],
                execution_token,
            ),
        )

        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                f'Task {task["id"]} could not be blocked because '
                "its execution ownership was lost."
            )

        conn.execute(
            """
            UPDATE missions
            SET
                status='Blocked',
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (mission_id,),
        )

        conn.commit()
    finally:
        conn.close()

    log_event(
        mission_id,
        "Evidence Gate",
        "blocked",
        f'Task {task["position"]} blocked: verified evidence required.',
    )

    return {
        "mission_id": mission_id,
        "task_id": task["id"],
        "position": task["position"],
        "title": task["title"],
        "status": "Blocked",
        "result": result,
        "mission_status": "Blocked",
        "progress": progress,
        "tool_results": tool_results,
        "evidence_required": True,
        "evidence_verified": False,
        "model": EXECUTOR_MODEL,
    }


def reset_blocked_task(
    mission_id: int,
) -> dict[str, Any]:
    """Reset only the first blocked task while preserving completed work."""
    ensure_task_table()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            None,
        )

        mission = conn.execute(
            """
            SELECT id, status, progress
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise ValueError(f"Mission {mission_id} was not found.")

        blocked_task = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                result
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Blocked'
            ORDER BY position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if blocked_task is None:
            raise RuntimeError(
                f"Mission {mission_id} has no blocked task to reset."
            )

        conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Pending',
                started_at=NULL,
                completed_at=NULL,
                execution_token=NULL
            WHERE id=?
              AND status='Blocked'
            """,
            (blocked_task["id"],),
        )

        conn.execute(
            """
            UPDATE missions
            SET
                status='Running',
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (mission_id,),
        )

        conn.commit()
    finally:
        conn.close()

    log_event(
        mission_id,
        "Evidence Gate",
        "reset",
        (
            f'Task {blocked_task["position"]} was explicitly reset '
            "for another verified-evidence attempt."
        ),
    )

    return {
        "mission_id": mission_id,
        "task_id": blocked_task["id"],
        "position": blocked_task["position"],
        "title": blocked_task["title"],
        "status": "Pending",
        "mission_status": "Running",
        "progress": int(mission["progress"] or 0),
        "previous_evidence_preserved": bool(
            blocked_task["result"]
        ),
    }


def reset_error_task(
    mission_id: int,
) -> dict[str, Any]:
    """
    Explicitly reset the first Error task to Pending.

    Error recovery is operator-approved and refuses to modify a
    mission while an active durable worker lease owns it.
    """
    ensure_task_table()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        mission = conn.execute(
            """
            SELECT id, status, progress
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        lease = conn.execute(
            """
            SELECT expires_at
            FROM mission_worker_leases
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        if lease is not None:
            try:
                expires_at = datetime.fromisoformat(
                    lease["expires_at"]
                )
                lease_active = expires_at > datetime.now(
                    timezone.utc
                )
            except (TypeError, ValueError) as error:
                conn.rollback()

                raise RuntimeError(
                    f"Mission {mission_id} worker lease expiry "
                    "is invalid and the Error task cannot "
                    "be safely reset."
                ) from error

            if lease_active:
                raise RuntimeError(
                    f"Mission {mission_id} has an active worker "
                    "lease and cannot reset an Error task."
                )

        error_task = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                result
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Error'
            ORDER BY position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if error_task is None:
            raise RuntimeError(
                f"Mission {mission_id} has no Error task to reset."
            )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Pending',
                started_at=NULL,
                completed_at=NULL,
                execution_token=NULL
            WHERE id=?
              AND status='Error'
            """,
            (error_task["id"],),
        )

        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Error task {error_task['id']} changed "
                "before it could be reset."
            )

        mission_status = mission["status"]

        cursor = conn.execute(
            """
            UPDATE missions
            SET
                status='Running',
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
              AND status=?
            """,
            (
                mission_id,
                mission_status,
            ),
        )

        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Mission {mission_id} changed before its "
                "Error task could be reset."
            )

        conn.commit()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()

    log_event(
        mission_id,
        "Recovery",
        "reset",
        (
            f'Task {error_task["position"]} was explicitly reset '
            "from Error to Pending for operator-approved retry."
        ),
    )

    return {
        "mission_id": mission_id,
        "task_id": error_task["id"],
        "position": error_task["position"],
        "title": error_task["title"],
        "status": "Pending",
        "mission_status": "Running",
        "progress": int(mission["progress"] or 0),
        "previous_result_preserved": bool(
            error_task["result"]
        ),
    }


def reset_interrupted_task(
    mission_id: int,
) -> dict[str, Any]:
    """
    Explicitly reset the first Interrupted task to Pending.

    Interrupted work is never retried automatically. This function
    provides the deliberate recovery transition after an operator has
    chosen to resume the mission.
    """
    ensure_task_table()
    ensure_mission_approval_columns()
    ensure_mission_replan_history_table()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            None,
        )

        mission = conn.execute(
            """
            SELECT id, status, progress
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        plan_rows = conn.execute(
            """
            SELECT position, title, instructions
            FROM mission_tasks
            WHERE mission_id=?
            ORDER BY position ASC
            """,
            (mission_id,),
        ).fetchall()

        plan_tasks = [
            {
                "position": int(row["position"]),
                "title": str(row["title"]),
                "instructions": str(row["instructions"]),
            }
            for row in plan_rows
        ]

        current_fingerprint = None

        if plan_tasks:
            payload = json.dumps(
                plan_tasks,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            current_fingerprint = hashlib.sha256(
                payload.encode("utf-8")
            ).hexdigest()

        approval = conn.execute(
            """
            SELECT approved_plan_fingerprint
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if (
            not current_fingerprint
            or not approval["approved_plan_fingerprint"]
            or current_fingerprint
            != approval["approved_plan_fingerprint"]
        ):
            raise RuntimeError(
                "Mission plan review and explicit approval "
                "are required before interrupted recovery."
            )

        interrupted_task = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                result
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Interrupted'
            ORDER BY position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if interrupted_task is None:
            raise RuntimeError(
                f"Mission {mission_id} has no "
                "interrupted task to reset."
            )

        evidence_rows = conn.execute(
            """
            SELECT id, position, status, result
            FROM mission_tasks
            WHERE mission_id=?
            ORDER BY position ASC
            """,
            (mission_id,),
        ).fetchall()

        recovery_view = [
            {
                **dict(row),
                "status": (
                    "Pending"
                    if row["id"] == interrupted_task["id"]
                    else row["status"]
                ),
            }
            for row in evidence_rows
        ]

        advisory = detect_pending_replan_need(
            recovery_view
        )

        if advisory["recommended"]:
            evidence = str(
                advisory["triggering_evidence"] or ""
            ).strip()

            acknowledged = conn.execute(
                """
                SELECT 1
                FROM mission_replan_history
                WHERE mission_id=?
                  AND TRIM(triggering_evidence)=?
                LIMIT 1
                """,
                (mission_id, evidence),
            ).fetchone()

            if acknowledged is None:
                raise RuntimeError(
                    "Interrupted recovery requires replan "
                    "review before the task can be reset: "
                    + advisory["reason"]
                )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Pending',
                started_at=NULL,
                completed_at=NULL,
                execution_token=NULL
            WHERE id=?
              AND status='Interrupted'
            """,
            (interrupted_task["id"],),
        )

        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Interrupted task "
                f"{interrupted_task['id']} changed "
                "before it could be reset."
            )

        conn.execute(
            """
            UPDATE missions
            SET
                status='Running',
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

    log_event(
        mission_id,
        "Recovery",
        "reset",
        (
            f'Task {interrupted_task["position"]} '
            "was explicitly reset from Interrupted "
            "to Pending for operator-approved recovery."
        ),
    )

    return {
        "mission_id": mission_id,
        "task_id": interrupted_task["id"],
        "position": interrupted_task["position"],
        "title": interrupted_task["title"],
        "status": "Pending",
        "mission_status": "Running",
        "progress": int(mission["progress"] or 0),
        "previous_result_preserved": bool(
            interrupted_task["result"]
        ),
    }


def rollback_interrupted_task_reset(
    mission_id: int,
    task_id: int,
) -> dict[str, Any]:
    """
    Restore a just-reset recovery task from Pending to Interrupted.

    This rollback is intentionally narrow. It only succeeds while the
    exact task is still Pending, preventing recovery cleanup from
    overwriting a task that has already begun execution.
    """
    ensure_task_table()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            None,
        )

        mission = conn.execute(
            """
            SELECT id, progress
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        task = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                status
            FROM mission_tasks
            WHERE
                id=?
                AND mission_id=?
            """,
            (task_id, mission_id),
        ).fetchone()

        if task is None:
            raise ValueError(
                f"Task {task_id} was not found for "
                f"mission {mission_id}."
            )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Interrupted',
                started_at=NULL,
                completed_at=NULL,
                execution_token=NULL
            WHERE
                id=?
                AND mission_id=?
                AND status='Pending'
            """,
            (task_id, mission_id),
        )

        if cursor.rowcount != 1:
            raise RuntimeError(
                f"Recovery rollback refused because task "
                f"{task_id} is no longer Pending."
            )

        conn.execute(
            """
            UPDATE missions
            SET
                status='Interrupted',
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (mission_id,),
        )

        conn.commit()

    finally:
        conn.close()

    log_event(
        mission_id,
        "Recovery",
        "rollback",
        (
            f'Task {task["position"]} recovery reset was rolled '
            "back from Pending to Interrupted because worker "
            "startup did not complete."
        ),
    )

    return {
        "mission_id": mission_id,
        "task_id": task_id,
        "position": task["position"],
        "title": task["title"],
        "status": "Interrupted",
        "mission_status": "Interrupted",
        "progress": int(mission["progress"] or 0),
    }


def interrupt_orphaned_running_task(
    mission_id: int,
) -> dict[str, Any]:
    """
    Convert one orphaned persisted Running task to Interrupted.

    This function does not restart execution. It only performs the
    conservative recovery transition required before operator-approved
    guarded resume can occur.

    A mission with an active worker lease must never be interrupted by
    this recovery path.
    """
    ensure_task_table()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        mission = conn.execute(
            """
            SELECT id, status, progress
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            conn.rollback()

            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        task = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                status,
                started_at
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Running'
            ORDER BY position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if task is None:
            conn.rollback()

            raise RuntimeError(
                f"Mission {mission_id} has no Running task "
                "eligible for orphan recovery."
            )

        lease_table_exists = conn.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE
                type='table'
                AND name='mission_worker_leases'
            """
        ).fetchone() is not None

        if lease_table_exists:
            lease = conn.execute(
                """
                SELECT expires_at
                FROM mission_worker_leases
                WHERE mission_id=?
                """,
                (mission_id,),
            ).fetchone()

            if lease is not None:
                try:
                    expires_at = datetime.fromisoformat(
                        lease["expires_at"]
                    )
                except (TypeError, ValueError) as error:
                    conn.rollback()

                    raise RuntimeError(
                        f"Mission {mission_id} worker lease expiry "
                        "is invalid and orphan recovery cannot "
                        "safely determine ownership."
                    ) from error

                now = datetime.now(timezone.utc)

                if expires_at > now:
                    conn.rollback()

                    raise RuntimeError(
                        f"Mission {mission_id} still has an "
                        "active worker lease and cannot be "
                        "recovered as orphaned."
                    )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Interrupted',
                execution_token=NULL
            WHERE
                id=?
                AND mission_id=?
                AND status='Running'
            """,
            (
                task["id"],
                mission_id,
            ),
        )

        if cursor.rowcount != 1:
            conn.rollback()

            raise RuntimeError(
                f"Task {task['id']} changed before orphan "
                "recovery could complete."
            )

        conn.execute(
            """
            UPDATE missions
            SET
                status='Interrupted',
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (mission_id,),
        )

        conn.commit()

    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

        raise

    finally:
        conn.close()

    log_event(
        mission_id,
        "Recovery",
        "orphaned",
        (
            f'Task {task["position"]} was explicitly changed '
            "from orphaned Running state to Interrupted after "
            "operator-approved recovery."
        ),
    )

    return {
        "mission_id": mission_id,
        "task_id": task["id"],
        "position": task["position"],
        "title": task["title"],
        "status": "Interrupted",
        "mission_status": "Interrupted",
        "progress": int(mission["progress"] or 0),
        "started_at": task["started_at"],
    }


def recover_interrupted_tasks() -> dict[str, Any]:
    """
    Mark orphaned persisted Running tasks as Interrupted.

    A Running task can survive a backend crash because task execution
    state is persisted while the Autonomous Worker thread is not.

    An unexpired mission worker lease proves another worker process may
    still legitimately own the task, so startup recovery must leave that
    task untouched.

    Recovery is deliberately conservative. Interrupted tasks are not
    automatically retried because Builder or execution tasks may have
    produced side effects before the process stopped.
    """
    ensure_task_table()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        lease_table_exists = conn.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE
                type='table'
                AND name='mission_worker_leases'
            """
        ).fetchone() is not None

        running_tasks = conn.execute(
            """
            SELECT
                id,
                mission_id,
                position,
                title,
                started_at
            FROM mission_tasks
            WHERE status='Running'
            ORDER BY mission_id, position
            """
        ).fetchall()

        recovered = []
        protected = []
        now = datetime.now(timezone.utc)

        for task in running_tasks:
            active_lease = None

            if lease_table_exists:
                active_lease = conn.execute(
                    """
                    SELECT
                        owner_token,
                        heartbeat_at,
                        expires_at
                    FROM mission_worker_leases
                    WHERE mission_id=?
                    """,
                    (task["mission_id"],),
                ).fetchone()

            if active_lease is not None:
                try:
                    expires_at = datetime.fromisoformat(
                        active_lease["expires_at"]
                    )
                except (TypeError, ValueError):
                    protected.append(
                        {
                            "task_id": task["id"],
                            "mission_id": task["mission_id"],
                            "position": task["position"],
                            "title": task["title"],
                            "started_at": task["started_at"],
                            "lease_expires_at": (
                                active_lease["expires_at"]
                            ),
                            "protection_reason": (
                                "invalid_worker_lease_expiry"
                            ),
                        }
                    )
                    continue

                if expires_at > now:
                    protected.append(
                        {
                            "task_id": task["id"],
                            "mission_id": task["mission_id"],
                            "position": task["position"],
                            "title": task["title"],
                            "started_at": task["started_at"],
                            "lease_expires_at": (
                                active_lease["expires_at"]
                            ),
                            "protection_reason": (
                                "active_worker_lease"
                            ),
                        }
                    )
                    continue

            cursor = conn.execute(
                """
                UPDATE mission_tasks
                SET
                    status='Interrupted',
                    execution_token=NULL
                WHERE id=?
                  AND status='Running'
                """,
                (task["id"],),
            )

            if cursor.rowcount != 1:
                continue

            conn.execute(
                """
                UPDATE missions
                SET
                    status='Interrupted',
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                  AND status='Running'
                """,
                (task["mission_id"],),
            )

            recovered.append(
                {
                    "task_id": task["id"],
                    "mission_id": task["mission_id"],
                    "position": task["position"],
                    "title": task["title"],
                    "started_at": task["started_at"],
                }
            )

        conn.commit()

    finally:
        conn.close()

    for task in recovered:
        log_event(
            task["mission_id"],
            "Recovery",
            "interrupted",
            (
                f'Task {task["position"]} was marked Interrupted '
                "after persisted Running state was found without "
                "an active worker lease."
            ),
        )

    return {
        "recovered_count": len(recovered),
        "protected_count": len(protected),
        "tasks": recovered,
        "protected_tasks": protected,
    }


def mark_mission_report_error(
    mission_id: int,
    worker_owner_token: str | None = None,
) -> dict[str, Any]:
    """Mark Reporter failure only while current worker ownership holds."""

    ensure_task_table()

    conn = get_connection()

    try:
        try:
            conn.execute("BEGIN IMMEDIATE")

            _assert_terminal_worker_ownership(
                conn,
                mission_id,
                worker_owner_token,
            )

            cursor = conn.execute(
                """
                UPDATE missions
                SET
                    status='Report Error',
                    progress=100,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (mission_id,),
            )

            if cursor.rowcount != 1:
                conn.rollback()
                raise RuntimeError(
                    f"Mission {mission_id} Report Error transition failed."
                )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()

    return {
        "mission_id": mission_id,
        "status": "Report Error",
        "progress": 100,
    }


def finalize_mission_completion(
    mission_id: int,
    required_status: str | None = None,
    worker_owner_token: str | None = None,
) -> dict[str, Any]:
    """
    Atomically complete a mission only if its current persisted task
    set still consists entirely of Completed tasks.

    Reporter generation can take a long time. Task synchronization
    may replace the task set while Reporter is running, so completion
    must revalidate the current task state immediately before the
    mission terminal transition.
    """
    ensure_task_table()

    conn = get_connection()

    try:
        try:
            conn.execute("BEGIN IMMEDIATE")

            _assert_terminal_worker_ownership(
                conn,
                mission_id,
                worker_owner_token,
            )

            mission = conn.execute(
                """
                SELECT
                    id,
                    status,
                    progress
                FROM missions
                WHERE id=?
                """,
                (mission_id,),
            ).fetchone()

            if mission is None:
                conn.rollback()
                raise ValueError(
                    f"Mission {mission_id} was not found."
                )

            if (
                required_status is not None
                and mission["status"] != required_status
            ):
                conn.rollback()
                raise RuntimeError(
                    f"Mission {mission_id} cannot be finalized from "
                    f"status {mission['status']!r}; expected "
                    f"{required_status!r}."
                )

            counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_tasks,
                    SUM(
                        CASE
                            WHEN status='Completed' THEN 1
                            ELSE 0
                        END
                    ) AS completed_tasks
                FROM mission_tasks
                WHERE mission_id=?
                """,
                (mission_id,),
            ).fetchone()

            total_tasks = int(counts["total_tasks"] or 0)
            completed_tasks = int(
                counts["completed_tasks"] or 0
            )

            if total_tasks == 0:
                conn.rollback()
                raise RuntimeError(
                    f"Mission {mission_id} cannot be completed because "
                    "it has no execution tasks."
                )

            if completed_tasks != total_tasks:
                conn.rollback()
                raise RuntimeError(
                    f"Mission {mission_id} completion was rejected "
                    "because its current task set is no longer fully "
                    f"completed ({completed_tasks}/{total_tasks})."
                )

            deliverable = conn.execute(
                """
                SELECT
                    status,
                    content
                FROM mission_deliverables
                WHERE mission_id=?
                """,
                (mission_id,),
            ).fetchone()

            if (
                deliverable is None
                or deliverable["status"] != "Ready"
                or not str(deliverable["content"] or "").strip()
            ):
                conn.rollback()
                raise RuntimeError(
                    f"Mission {mission_id} completion was rejected "
                    "because a Ready, non-empty final deliverable "
                    "is required."
                )

            cursor = conn.execute(
                """
                UPDATE missions
                SET
                    status='Completed',
                    progress=100,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (mission_id,),
            )

            if cursor.rowcount != 1:
                conn.rollback()
                raise RuntimeError(
                    f"Mission {mission_id} completion transition failed."
                )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()

    return {
        "mission_id": mission_id,
        "status": "Completed",
        "progress": 100,
        "total_tasks": total_tasks,
        "completed_tasks": completed_tasks,
    }

def _require_mission_plan_approval_in_transaction(
    conn,
    mission_id: int,
) -> None:
    """
    Verify the exact executable task plan using the caller's active
    transaction. This closes the gap between approval verification
    and task claiming.
    """
    mission = conn.execute(
        """
        SELECT
            approved_plan_fingerprint
        FROM missions
        WHERE id=?
        """,
        (mission_id,),
    ).fetchone()

    if mission is None:
        raise ValueError(
            f"Mission {mission_id} was not found."
        )

    rows = conn.execute(
        """
        SELECT
            position,
            title,
            instructions
        FROM mission_tasks
        WHERE mission_id=?
        ORDER BY position ASC
        """,
        (mission_id,),
    ).fetchall()

    if not rows:
        raise RuntimeError(
            "Mission plan approval is required, "
            "but this mission has no tasks."
        )

    tasks = [
        {
            "position": int(row["position"]),
            "title": str(row["title"]),
            "instructions": str(row["instructions"]),
        }
        for row in rows
    ]

    payload = json.dumps(
        tasks,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    current_fingerprint = hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()

    approved_fingerprint = (
        mission["approved_plan_fingerprint"]
    )

    if (
        approved_fingerprint
        and approved_fingerprint
        != current_fingerprint
    ):
        raise RuntimeError(
            "Mission plan approval is no longer valid because "
            "the task plan changed. Review and approve the "
            "current plan before execution."
        )

    if not approved_fingerprint:
        raise RuntimeError(
            "Mission plan review and explicit approval are "
            "required before execution."
        )


def execute_next_task(
    mission_id: int,
    worker_owner_token: str | None = None,
) -> dict[str, Any]:
    ensure_task_table()
    ensure_mission_approval_columns()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        # Bind approval verification and task claiming to the same
        # SQLite write transaction.
        _require_mission_plan_approval_in_transaction(
            conn,
            mission_id,
        )

        lease = conn.execute(
            """
            SELECT
                owner_token,
                expires_at
            FROM mission_worker_leases
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        now = datetime.now(timezone.utc)
        active_lease = False

        if lease is not None:
            try:
                lease_expires_at = datetime.fromisoformat(
                    lease["expires_at"]
                )
                active_lease = lease_expires_at > now
            except (TypeError, ValueError) as error:
                conn.rollback()

                raise RuntimeError(
                    f"Mission {mission_id} worker lease expiry "
                    "is invalid and task execution cannot "
                    "be safely claimed."
                ) from error

        if worker_owner_token is None:
            if active_lease:
                conn.rollback()
                raise RuntimeError(
                    f"Mission {mission_id} has an active worker "
                    "lease. Manual task execution is not allowed."
                )
        else:
            if (
                not active_lease
                or lease is None
                or lease["owner_token"] != worker_owner_token
            ):
                conn.rollback()
                raise RuntimeError(
                    f"Mission {mission_id} worker ownership was "
                    "lost before task execution could be claimed."
                )

        mission = conn.execute(
            """
            SELECT
                id,
                title,
                priority,
                progress
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise ValueError(f"Mission {mission_id} was not found.")

        blocked_task = conn.execute(
            """
            SELECT
                id,
                position,
                title
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Blocked'
            ORDER BY position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if blocked_task is not None:
            return {
                "mission_id": mission_id,
                "task_id": blocked_task["id"],
                "position": blocked_task["position"],
                "title": blocked_task["title"],
                "status": "Blocked",
                "message": "A task is waiting for verified evidence.",
                "mission_status": "Blocked",
                "progress": int(mission["progress"] or 0),
            }

        task = conn.execute(
            """
            SELECT
                id,
                position,
                title,
                instructions
            FROM mission_tasks
            WHERE
                mission_id=?
                AND status='Pending'
            ORDER BY position ASC
            LIMIT 1
            """,
            (mission_id,),
        ).fetchone()

        if task is None:
            counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(
                        CASE
                            WHEN status='Completed' THEN 1
                            ELSE 0
                        END
                    ) AS completed
                FROM mission_tasks
                WHERE mission_id=?
                """,
                (mission_id,),
            ).fetchone()

            total = counts["total"] or 0
            completed = counts["completed"] or 0

            if total > 0 and completed == total:
                status = "Tasks Completed"
                progress = int(mission["progress"] or 0)
                message = (
                    "All mission tasks are complete. "
                    "Final deliverable is still required."
                )
            else:
                status = "Incomplete"
                progress = int(mission["progress"] or 0)
                message = (
                    "No pending tasks remain, but not all mission "
                    "tasks are completed."
                )

            return {
                "mission_id": mission_id,
                "status": status,
                "message": message,
                "progress": progress,
                "total_tasks": total,
                "completed_tasks": completed,
            }

        execution_token = uuid.uuid4().hex

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Running',
                started_at=CURRENT_TIMESTAMP,
                execution_token=?
            WHERE id=?
              AND status='Pending'
              AND execution_token IS NULL
            """,
            (
                execution_token,
                task["id"],
            ),
        )

        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                f'Task {task["id"]} could not be claimed because '
                "its persisted state changed before execution started."
            )

        conn.commit()
    finally:
        conn.close()

    log_event(
        mission_id,
        "Executor",
        "started",
        "Task execution started",
    )

    if _is_builder_task(task):
        execution = _complete_builder_task(
            mission=mission,
            task=task,
            execution_token=execution_token,
            worker_owner_token=worker_owner_token,
        )
        return _finalize_execution_result(
            mission_id,
            execution,
        )

    if _is_http_service_execution_task(task):
        execution = _complete_http_service_execution_task(
            mission=mission,
            task=task,
            execution_token=execution_token,
            worker_owner_token=worker_owner_token,
        )
        return _finalize_execution_result(
            mission_id,
            execution,
        )

    if _is_workspace_execution_task(task):
        execution = _complete_workspace_execution_task(
            mission=mission,
            task=task,
            execution_token=execution_token,
            worker_owner_token=worker_owner_token,
        )
        return _finalize_execution_result(
            mission_id,
            execution,
        )

    system_prompt = """
You are Executor Agent v2 inside NUTTZ-OS.

Complete the assigned task by producing a concrete execution report.

Rules:
- Return only the finished task result.
- Do not reveal internal reasoning.
- Do not include <think> tags.
- Be practical, specific, and concise.
- State what was completed.
- Include verification steps or success checks.
- Never claim that you accessed files, ran commands, or used the
  network unless that access is explicitly provided in the task.
- When direct system access is required, provide exact proposed
  actions and verification commands.
""".strip()

    user_prompt = f"""
Mission ID: {mission["id"]}
Mission title: {mission["title"]}
Mission priority: {mission["priority"]}

Task number: {task["position"]}
Task title: {task["title"]}

Task instructions:
{task["instructions"]}
""".strip()

    safe_tool_results = _collect_safe_tool_results(task)
    evidence_reason, safe_tools_can_satisfy = (
        _evidence_requirement(task)
    )
    evidence_verified = (
        safe_tools_can_satisfy
        and _safe_tool_evidence_verified(safe_tool_results)
    )

    if evidence_reason and not evidence_verified:
        return _block_task_for_missing_evidence(
            mission_id=mission_id,
            task=task,
            reason=evidence_reason,
            tool_results=safe_tool_results,
            safe_tools_can_satisfy=safe_tools_can_satisfy,
            execution_token=execution_token,
            worker_owner_token=worker_owner_token,
        )

    if safe_tool_results:
        user_prompt += (
            "\n\nVerified Safe Tools evidence (JSON):\n"
            + json.dumps(safe_tool_results, indent=2, sort_keys=True)
            + "\n\nThese diagnostics were executed by NUTTZ-OS, not by "
            "the language model. Report only observations supported by this "
            "evidence. Include failures, unavailable tools, and denied access "
            "exactly as reported."
        )
    else:
        user_prompt += (
            "\n\nNo allowlisted Safe Tools diagnostic matched this task. "
            "Do not claim that any command, file, network, or system check "
            "was executed."
        )

    try:
        response = chat_with_ollama(
            model=EXECUTOR_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": system_prompt,
                },
                {
                    "role": "user",
                    "content": user_prompt,
                },
            ],
            stream=False,
        )

        result = extract_result(response)

        if safe_tool_results:
            result += (
                "\n\nSAFE TOOLS EVIDENCE (verified):\n"
                + json.dumps(safe_tool_results, indent=2, sort_keys=True)
            )
    except Exception as error:
        conn = get_connection()

        try:
            conn.execute("BEGIN IMMEDIATE")

            _assert_terminal_worker_ownership(
                conn,
                mission_id,
                worker_owner_token,
            )

            cursor = conn.execute(
                """
                UPDATE mission_tasks
                SET
                    status='Error',
                    result=?,
                    execution_token=NULL
                WHERE id=?
                  AND status='Running'
                  AND execution_token=?
                """,
                (
                    str(error),
                    task["id"],
                    execution_token,
                ),
            )

            if cursor.rowcount != 1:
                conn.rollback()
                raise RuntimeError(
                    f'Task {task["id"]} execution failed after its '
                    "execution ownership was lost."
                ) from error

            conn.execute(
                """
                UPDATE missions
                SET
                    status='Error',
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (mission_id,),
            )

            conn.commit()
        finally:
            conn.close()

        log_event(
            mission_id,
            "Executor",
            "error",
            "Task execution failed",
        )

        raise

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            worker_owner_token,
        )

        cursor = conn.execute(
            """
            UPDATE mission_tasks
            SET
                status='Completed',
                result=?,
                completed_at=CURRENT_TIMESTAMP,
                execution_token=NULL
            WHERE id=?
              AND status='Running'
              AND execution_token=?
            """,
            (
                result,
                task["id"],
                execution_token,
            ),
        )

        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                f'Task {task["id"]} completion was rejected because '
                "its execution ownership was lost."
            )

        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(
                    CASE
                        WHEN status='Completed' THEN 1
                        ELSE 0
                    END
                ) AS completed
            FROM mission_tasks
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        total = counts["total"] or 1
        completed = counts["completed"] or 0

        if completed == total:
            progress = 99
        else:
            progress = 20 + int((completed / total) * 80)

        mission_status = "Running"

        conn.execute(
            """
            UPDATE missions
            SET
                status=?,
                progress=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (
                mission_status,
                progress,
                mission_id,
            ),
        )

        conn.commit()
    finally:
        conn.close()

    log_event(
        mission_id,
        "Executor",
        "completed",
        "Task execution completed",
    )

    execution = {
        "mission_id": mission_id,
        "task_id": task["id"],
        "position": task["position"],
        "title": task["title"],
        "status": "Completed",
        "result": result,
        "mission_status": mission_status,
        "progress": progress,
        "tool_results": safe_tool_results,
        "model": EXECUTOR_MODEL,
    }

    return _finalize_execution_result(
        mission_id,
        execution,
    )


REPLAN_REQUIRED_PATTERN = re.compile(
    r"""
    \bREPLAN[ \t]+REQUIRED[ \t]*:
    [ \t]*(?P<reason>[^\r\n]*)
    """,
    flags=re.IGNORECASE | re.VERBOSE,
)


REPLAN_VERIFIED_EVIDENCE_BOUNDARIES = (
    "VERIFIED EXECUTION EVIDENCE:",
    "VERIFIED HTTP SERVICE EVIDENCE:",
    "VERIFIED BUILDER EVIDENCE:",
    "VERIFIED AUTO EXECUTION EVIDENCE:",
    "DETERMINISTIC ACCEPTANCE EVIDENCE:",
    "VERIFIED PROJECT MANIFEST:",
    "SAFE TOOLS EVIDENCE (verified):",
)


def _verified_replan_evidence_region(
    result: str,
) -> str:
    """
    Return only the trusted evidence region of a persisted task result.

    A replan marker emitted before a recognized verified-evidence boundary
    is intentionally ignored. This prevents ordinary model prose from
    requesting replanning merely because verified evidence is appended
    elsewhere in the same result.
    """

    boundary_positions = [
        position
        for boundary in REPLAN_VERIFIED_EVIDENCE_BOUNDARIES
        if (position := result.find(boundary)) >= 0
    ]

    if not boundary_positions:
        return ""

    return result[min(boundary_positions):]


def detect_pending_replan_need(
    tasks: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Detect an explicit verified request to reconsider Pending work.

    This detector is deterministic and side-effect free. It does not
    mutate mission state, call Planner, or apply a replan.
    """

    ordered_tasks = sorted(
        tasks,
        key=lambda task: (
            int(task.get("position") or 0),
            int(task.get("id") or 0),
        ),
    )

    pending_tasks = [
        task
        for task in ordered_tasks
        if task.get("status") == "Pending"
    ]

    empty_detection = {
        "recommended": False,
        "reason": "",
        "triggering_evidence": "",
        "triggering_task": None,
        "pending_tasks": pending_tasks,
    }

    if not pending_tasks:
        return empty_detection

    completed_tasks = [
        task
        for task in ordered_tasks
        if task.get("status") == "Completed"
    ]

    if not completed_tasks:
        return empty_detection

    task = completed_tasks[-1]
    result = str(task.get("result") or "").strip()

    if not result:
        return empty_detection

    trusted_evidence = _verified_replan_evidence_region(
        result,
    )

    if not trusted_evidence:
        return empty_detection

    match = REPLAN_REQUIRED_PATTERN.search(
        trusted_evidence,
    )

    if match is None:
        return empty_detection

    reason = match.group("reason").strip()

    if not reason:
        return empty_detection

    return {
        "recommended": True,
        "reason": reason,
        "triggering_evidence": trusted_evidence,
        "triggering_task": task,
        "pending_tasks": pending_tasks,
    }



def acknowledge_applied_replan_evidence(
    mission_id: int,
    advisory: dict[str, Any],
) -> dict[str, Any]:
    """
    Suppress a replan advisory already addressed by an applied replan.

    Completed task evidence and persisted mission state are unchanged.
    """

    if advisory.get("recommended") is not True:
        return advisory

    evidence = str(
        advisory.get("triggering_evidence") or ""
    ).strip()

    if not evidence:
        return advisory

    history = get_mission_replan_history(mission_id)

    acknowledged = any(
        str(entry.get("triggering_evidence") or "").strip()
        == evidence
        for entry in history
    )

    if not acknowledged:
        return advisory

    return {
        **advisory,
        "recommended": False,
        "reason": "",
        "triggering_evidence": "",
        "triggering_task": None,
    }


def _attach_replan_advisory(
    mission_id: int,
    execution: dict[str, Any],
) -> dict[str, Any]:
    """
    Attach a deterministic replan advisory to a completed execution.

    Detection is based on freshly persisted mission task state rather than
    the caller's in-memory execution result. Non-completed execution results
    are returned unchanged.
    """

    if execution.get("status") != "Completed":
        return execution

    tasks = get_tasks(mission_id)

    advisory = detect_pending_replan_need(tasks)

    execution["replan_advisory"] = (
        acknowledge_applied_replan_evidence(
            mission_id,
            advisory,
        )
    )

    return execution


def _finalize_execution_result(
    mission_id: int,
    execution: dict[str, Any],
) -> dict[str, Any]:
    """
    Pass an execution result through common post-execution processing.

    Replan detection remains advisory only. Non-completed execution
    results are preserved unchanged by the advisory wrapper.
    """

    return _attach_replan_advisory(
        mission_id,
        execution,
    )


def revise_pending_task(
    mission_id: int,
    task_id: int,
    *,
    title: str,
    instructions: str,
) -> dict[str, Any]:
    """
    Revise one unstarted Pending task in place.

    Completed or previously started work is never rewritten.

    The matching numbered step in mission_plans.plan is amended in the
    same transaction so the human-readable stored plan remains aligned
    with the executable task rows.

    Because title and instructions are part of the executable-plan
    fingerprint, approval is invalidated atomically with the revision.
    """
    ensure_task_table()
    ensure_mission_approval_columns()

    revised_title = str(title).strip()
    revised_instructions = str(instructions).strip()

    if not revised_title:
        raise ValueError("Task title cannot be empty.")

    if not revised_instructions:
        raise ValueError("Task instructions cannot be empty.")

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        mission = conn.execute(
            """
            SELECT id
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        task = conn.execute(
            """
            SELECT
                id,
                mission_id,
                position,
                title,
                instructions,
                status,
                result,
                created_at,
                started_at,
                completed_at,
                execution_token
            FROM mission_tasks
            WHERE id=? AND mission_id=?
            """,
            (task_id, mission_id),
        ).fetchone()

        if task is None:
            raise ValueError(
                f"Task {task_id} was not found in mission "
                f"{mission_id}."
            )

        if (
            task["status"] != "Pending"
            or task["started_at"] is not None
            or task["completed_at"] is not None
            or task["execution_token"] is not None
        ):
            raise RuntimeError(
                "Only an unstarted Pending task may be revised."
            )

        plan_row = conn.execute(
            """
            SELECT id, plan
            FROM mission_plans
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        if plan_row is None:
            raise RuntimeError(
                f"Mission {mission_id} has no stored mission plan."
            )

        original_plan = str(plan_row["plan"])

        parsed_plan_tasks = parse_plan_tasks(original_plan)

        matching_plan_tasks = [
            item
            for item in parsed_plan_tasks
            if int(item["position"]) == int(task["position"])
        ]

        if len(matching_plan_tasks) != 1:
            raise RuntimeError(
                "Stored mission plan does not contain exactly one "
                f"numbered step for task position {task['position']}."
            )

        numbered_step_pattern = re.compile(
            rf"(?ms)"
            rf"^(?P<prefix>\s*{int(task['position'])}\.\s*)"
            rf"(?P<body>.*?)"
            rf"(?=^\s*\d+\.\s*|\Z)"
        )

        step_matches = list(
            numbered_step_pattern.finditer(original_plan)
        )

        if len(step_matches) != 1:
            raise RuntimeError(
                "Stored mission plan could not be amended safely "
                f"for task position {task['position']}."
            )

        step_match = step_matches[0]

        replacement_body = revised_title

        if revised_instructions != revised_title:
            replacement_body += (
                "\n   "
                + revised_instructions.replace(
                    "\n",
                    "\n   ",
                )
            )

        original_body = step_match.group("body")

        trailing_whitespace_match = re.search(
            r"\s*\Z",
            original_body,
        )

        trailing_whitespace = (
            trailing_whitespace_match.group(0)
            if trailing_whitespace_match is not None
            else ""
        )

        replacement_step = (
            step_match.group("prefix")
            + replacement_body
            + trailing_whitespace
        )

        revised_plan = (
            original_plan[:step_match.start()]
            + replacement_step
            + original_plan[step_match.end():]
        )

        reparsed_tasks = parse_plan_tasks(revised_plan)

        reparsed_by_position = {
            int(item["position"]): item
            for item in reparsed_tasks
        }

        reparsed_task = reparsed_by_position.get(
            int(task["position"])
        )

        if reparsed_task is None:
            raise RuntimeError(
                "Stored mission plan amendment failed validation."
            )

        if (
            reparsed_task["title"] != revised_title
            or reparsed_task["instructions"]
            != revised_instructions
        ):
            raise RuntimeError(
                "Stored mission plan amendment did not round-trip "
                "to the requested task revision."
            )

        update = conn.execute(
            """
            UPDATE mission_tasks
            SET
                title=?,
                instructions=?
            WHERE
                id=?
                AND mission_id=?
                AND status='Pending'
                AND started_at IS NULL
                AND completed_at IS NULL
                AND execution_token IS NULL
            """,
            (
                revised_title,
                revised_instructions,
                task_id,
                mission_id,
            ),
        )

        if update.rowcount != 1:
            raise RuntimeError(
                "Pending task changed while it was being revised."
            )

        plan_update = conn.execute(
            """
            UPDATE mission_plans
            SET
                plan=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE
                id=?
                AND mission_id=?
                AND plan=?
            """,
            (
                revised_plan,
                plan_row["id"],
                mission_id,
                original_plan,
            ),
        )

        if plan_update.rowcount != 1:
            raise RuntimeError(
                "Stored mission plan changed while the pending "
                "task was being revised."
            )

        conn.execute(
            """
            UPDATE missions
            SET
                approved_plan_fingerprint=NULL,
                approved_at=NULL,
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

    revised = next(
        (
            item
            for item in get_tasks(mission_id)
            if int(item["id"]) == int(task_id)
        ),
        None,
    )

    if revised is None:
        raise RuntimeError(
            f"Revised task {task_id} could not be reloaded."
        )

    return revised


def replan_pending_tasks(
    mission_id: int,
    replacement_plan: str,
    *,
    expected_state_fingerprint: str | None = None,
    expected_proposal_fingerprint: str | None = None,
    reason: str = "",
    triggering_evidence: str = "",
) -> list[dict[str, Any]]:
    """
    Replace only the pristine Pending tail of a mission plan.

    Previously started or completed task rows are preserved in place,
    including their IDs, results, timestamps, and execution evidence.

    The replacement plan must preserve the executable prefix exactly.
    The stored mission plan, Pending task tail, and approval
    invalidation are committed atomically.
    """
    ensure_task_table()
    ensure_mission_approval_columns()
    ensure_mission_replan_history_table()

    replacement_plan = str(replacement_plan).strip()
    reason = str(reason).strip()
    triggering_evidence = str(triggering_evidence).strip()

    if not replacement_plan:
        raise ValueError("Replacement mission plan cannot be empty.")

    replacement_tasks = parse_plan_tasks(replacement_plan)

    if not replacement_tasks:
        raise ValueError(
            "Replacement mission plan contained no executable tasks."
        )

    replacement_positions = [
        int(task["position"])
        for task in replacement_tasks
    ]

    expected_positions = list(
        range(1, len(replacement_tasks) + 1)
    )

    if replacement_positions != expected_positions:
        raise ValueError(
            "Replacement mission plan task positions must be "
            "contiguous and start at 1."
        )

    # Ensure the lease table exists before opening the replan transaction.
    from services.autonomous_worker import ensure_worker_lease_table

    ensure_worker_lease_table()

    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        # Serialize this check with worker lease acquisition.
        _assert_terminal_worker_ownership(
            conn,
            mission_id,
            worker_owner_token=None,
        )

        mission = conn.execute(
            """
            SELECT id
            FROM missions
            WHERE id=?
            """,
            (mission_id,),
        ).fetchone()

        if mission is None:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        plan_row = conn.execute(
            """
            SELECT id, plan
            FROM mission_plans
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        if plan_row is None:
            raise RuntimeError(
                f"Mission {mission_id} has no stored mission plan."
            )

        original_plan = str(plan_row["plan"])

        current_tasks = conn.execute(
            """
            SELECT
                id,
                mission_id,
                position,
                title,
                instructions,
                status,
                result,
                execution_token,
                created_at,
                started_at,
                completed_at
            FROM mission_tasks
            WHERE mission_id=?
            ORDER BY position ASC
            """,
            (mission_id,),
        ).fetchall()

        if not current_tasks:
            raise RuntimeError(
                f"Mission {mission_id} has no executable tasks."
            )

        if expected_state_fingerprint is not None:
            current_state_fingerprint = (
                _pending_replan_state_fingerprint(
                    mission_id=mission_id,
                    stored_plan=original_plan,
                    tasks=[
                        dict(task)
                        for task in current_tasks
                    ],
                )
            )

            if (
                current_state_fingerprint
                != str(expected_state_fingerprint)
            ):
                raise RuntimeError(
                    "Replan preview is stale because mission "
                    "state changed after preview."
                )

        if expected_proposal_fingerprint is not None:
            proposal_state_fingerprint = (
                current_state_fingerprint
                if expected_state_fingerprint is not None
                else _pending_replan_state_fingerprint(
                    mission_id=mission_id,
                    stored_plan=original_plan,
                    tasks=[
                        dict(task)
                        for task in current_tasks
                    ],
                )
            )

            current_proposal_fingerprint = (
                _pending_replan_proposal_fingerprint(
                    state_fingerprint=(
                        proposal_state_fingerprint
                    ),
                    replacement_plan=replacement_plan,
                )
            )

            if (
                current_proposal_fingerprint
                != str(expected_proposal_fingerprint)
            ):
                raise RuntimeError(
                    "Replan proposal does not match the "
                    "replacement plan that was previewed."
                )

        first_pending_index = None

        for index, task in enumerate(current_tasks):
            if task["status"] == "Pending":
                first_pending_index = index
                break

        if first_pending_index is None:
            raise RuntimeError(
                "Mission has no Pending task tail to replan."
            )

        preserved_tasks = current_tasks[:first_pending_index]
        pending_tasks = current_tasks[first_pending_index:]

        for task in pending_tasks:
            if (
                task["status"] != "Pending"
                or task["started_at"] is not None
                or task["completed_at"] is not None
                or task["execution_token"] is not None
            ):
                raise RuntimeError(
                    "Replanning requires a contiguous tail of "
                    "unstarted Pending tasks."
                )

        if len(replacement_tasks) <= len(preserved_tasks):
            raise ValueError(
                "Replacement mission plan must contain at least "
                "one task after the preserved executed prefix."
            )

        for index, preserved in enumerate(preserved_tasks):
            replacement = replacement_tasks[index]

            if (
                int(replacement["position"])
                != int(preserved["position"])
                or replacement["title"]
                != str(preserved["title"])
                or replacement["instructions"]
                != str(preserved["instructions"])
            ):
                raise RuntimeError(
                    "Replacement mission plan attempted to change "
                    f"preserved task {preserved['position']}."
                )

        replacement_tail = replacement_tasks[
            len(preserved_tasks):
        ]

        delete_ids = [
            int(task["id"])
            for task in pending_tasks
        ]

        placeholders = ",".join(
            "?"
            for _ in delete_ids
        )

        deleted = conn.execute(
            f"""
            DELETE FROM mission_tasks
            WHERE
                mission_id=?
                AND id IN ({placeholders})
                AND status='Pending'
                AND started_at IS NULL
                AND completed_at IS NULL
                AND execution_token IS NULL
            """,
            (
                mission_id,
                *delete_ids,
            ),
        )

        if deleted.rowcount != len(delete_ids):
            raise RuntimeError(
                "Pending task tail changed while it was being "
                "replanned."
            )

        for task in replacement_tail:
            conn.execute(
                """
                INSERT INTO mission_tasks (
                    mission_id,
                    position,
                    title,
                    instructions,
                    status,
                    result
                )
                VALUES (?, ?, ?, ?, 'Pending', '')
                """,
                (
                    mission_id,
                    int(task["position"]),
                    str(task["title"]),
                    str(task["instructions"]),
                ),
            )

        plan_update = conn.execute(
            """
            UPDATE mission_plans
            SET
                plan=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE
                id=?
                AND mission_id=?
                AND plan=?
            """,
            (
                replacement_plan,
                plan_row["id"],
                mission_id,
                original_plan,
            ),
        )

        if plan_update.rowcount != 1:
            raise RuntimeError(
                "Stored mission plan changed while the Pending "
                "task tail was being replanned."
            )

        approval_update = conn.execute(
            """
            UPDATE missions
            SET
                approved_plan_fingerprint=NULL,
                approved_at=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (mission_id,),
        )

        if approval_update.rowcount != 1:
            raise RuntimeError(
                "Mission approval invalidation failed during "
                "replanning."
            )


        history_fingerprint = (
            current_state_fingerprint
            if expected_state_fingerprint is not None
            else _pending_replan_state_fingerprint(
                mission_id=mission_id,
                stored_plan=original_plan,
                tasks=[
                    dict(task)
                    for task in current_tasks
                ],
            )
        )

        conn.execute(
            """
            INSERT INTO mission_replan_history (
                mission_id,
                original_plan,
                replacement_plan,
                reason,
                triggering_evidence,
                state_fingerprint
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                mission_id,
                original_plan,
                replacement_plan,
                reason,
                triggering_evidence,
                history_fingerprint,
            ),
        )

        conn.commit()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()

    return get_tasks(mission_id)


def _pending_replan_state_fingerprint(
    *,
    mission_id: int,
    stored_plan: str,
    tasks: list[dict[str, Any]],
) -> str:
    """
    Fingerprint the exact mission state reviewed for a Pending-tail replan.

    This intentionally includes task execution state and result evidence,
    not only executable-plan content. A preview therefore becomes stale
    when relevant mission task state changes.
    """
    payload = {
        "mission_id": int(mission_id),
        "stored_plan": str(stored_plan),
        "tasks": [
            {
                "id": int(task["id"]),
                "position": int(task["position"]),
                "title": str(task["title"]),
                "instructions": str(task["instructions"]),
                "status": str(task["status"]),
                "result": str(task["result"] or ""),
                "execution_token": task["execution_token"],
                "created_at": (
                    str(task["created_at"])
                    if task["created_at"] is not None
                    else None
                ),
                "started_at": (
                    str(task["started_at"])
                    if task["started_at"] is not None
                    else None
                ),
                "completed_at": (
                    str(task["completed_at"])
                    if task["completed_at"] is not None
                    else None
                ),
            }
            for task in tasks
        ],
    }

    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")

    return hashlib.sha256(encoded).hexdigest()


def _pending_replan_proposal_fingerprint(
    *,
    state_fingerprint: str,
    replacement_plan: str,
) -> str:
    """
    Bind an exact replacement plan to the mission state reviewed
    during a Replanning v2 preview.
    """
    payload = {
        "state_fingerprint": str(state_fingerprint),
        "replacement_plan": str(replacement_plan),
    }

    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")

    return hashlib.sha256(encoded).hexdigest()


def preview_pending_replan(
    mission_id: int,
    replacement_plan: str,
) -> dict[str, Any]:
    """
    Validate and preview a Pending-tail replan without mutating the DB.

    The returned state_fingerprint identifies the exact stored plan,
    task identities, task state, and task evidence reviewed by the
    operator.
    """
    ensure_task_table()
    ensure_mission_approval_columns()

    replacement_plan = str(replacement_plan).strip()

    if not replacement_plan:
        raise ValueError("Replacement mission plan cannot be empty.")

    replacement_tasks = parse_plan_tasks(replacement_plan)

    if not replacement_tasks:
        raise ValueError(
            "Replacement mission plan contained no executable tasks."
        )

    replacement_positions = [
        int(task["position"])
        for task in replacement_tasks
    ]

    expected_positions = list(
        range(1, len(replacement_tasks) + 1)
    )

    if replacement_positions != expected_positions:
        raise ValueError(
            "Replacement mission plan task positions must be "
            "contiguous and start at 1."
        )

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

        if mission is None:
            raise ValueError(
                f"Mission {mission_id} was not found."
            )

        plan_row = conn.execute(
            """
            SELECT id, plan
            FROM mission_plans
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()

        if plan_row is None:
            raise RuntimeError(
                f"Mission {mission_id} has no stored mission plan."
            )

        stored_plan = str(plan_row["plan"])

        rows = conn.execute(
            """
            SELECT
                id,
                mission_id,
                position,
                title,
                instructions,
                status,
                result,
                execution_token,
                created_at,
                started_at,
                completed_at
            FROM mission_tasks
            WHERE mission_id=?
            ORDER BY position ASC
            """,
            (mission_id,),
        ).fetchall()

        if not rows:
            raise RuntimeError(
                f"Mission {mission_id} has no executable tasks."
            )

        tasks = [
            dict(row)
            for row in rows
        ]

    finally:
        conn.close()

    first_pending_index = None

    for index, task in enumerate(tasks):
        if task["status"] == "Pending":
            first_pending_index = index
            break

    if first_pending_index is None:
        raise RuntimeError(
            "Mission has no Pending task tail to replan."
        )

    preserved_tasks = tasks[:first_pending_index]
    current_pending_tasks = tasks[first_pending_index:]

    for task in current_pending_tasks:
        if (
            task["status"] != "Pending"
            or task["started_at"] is not None
            or task["completed_at"] is not None
            or task["execution_token"] is not None
        ):
            raise RuntimeError(
                "Replanning requires a contiguous tail of "
                "unstarted Pending tasks."
            )

    if len(replacement_tasks) <= len(preserved_tasks):
        raise ValueError(
            "Replacement mission plan must contain at least "
            "one task after the preserved executed prefix."
        )

    for index, preserved in enumerate(preserved_tasks):
        replacement = replacement_tasks[index]

        if (
            int(replacement["position"])
            != int(preserved["position"])
            or replacement["title"]
            != str(preserved["title"])
            or replacement["instructions"]
            != str(preserved["instructions"])
        ):
            raise RuntimeError(
                "Replacement mission plan attempted to change "
                f"preserved task {preserved['position']}."
            )

    replacement_pending_tasks = replacement_tasks[
        len(preserved_tasks):
    ]

    state_fingerprint = _pending_replan_state_fingerprint(
        mission_id=mission_id,
        stored_plan=stored_plan,
        tasks=tasks,
    )

    proposal_fingerprint = (
        _pending_replan_proposal_fingerprint(
            state_fingerprint=state_fingerprint,
            replacement_plan=replacement_plan,
        )
    )

    return {
        "mission_id": mission_id,
        "stored_plan": stored_plan,
        "replacement_plan": replacement_plan,
        "state_fingerprint": state_fingerprint,
        "proposal_fingerprint": proposal_fingerprint,
        "preserved_tasks": preserved_tasks,
        "current_pending_tasks": current_pending_tasks,
        "replacement_pending_tasks": replacement_pending_tasks,
    }


def ensure_mission_replan_history_table() -> None:
    """
    Ensure the durable Mission Replanning v2 audit table exists.
    """
    conn = get_connection()

    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mission_replan_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mission_id INTEGER NOT NULL,
                original_plan TEXT NOT NULL,
                replacement_plan TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                triggering_evidence TEXT NOT NULL DEFAULT '',
                state_fingerprint TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (mission_id)
                    REFERENCES missions(id)
                    ON DELETE CASCADE
            )
            """
        )

        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS
                idx_mission_replan_history_mission_id
            ON mission_replan_history (
                mission_id,
                id
            )
            """
        )

        conn.commit()

    finally:
        conn.close()


def get_mission_replan_history(
    mission_id: int,
) -> list[dict[str, Any]]:
    """
    Return Mission Replanning v2 history in chronological order.
    """
    ensure_mission_replan_history_table()

    conn = get_connection()

    try:
        rows = conn.execute(
            """
            SELECT
                id,
                mission_id,
                original_plan,
                replacement_plan,
                reason,
                triggering_evidence,
                state_fingerprint,
                created_at
            FROM mission_replan_history
            WHERE mission_id=?
            ORDER BY id ASC
            """,
            (mission_id,),
        ).fetchall()

    finally:
        conn.close()

    return [
        dict(row)
        for row in rows
    ]
