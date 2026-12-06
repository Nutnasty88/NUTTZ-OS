import sqlite3

from services.executor import (
    _complete_http_service_execution_task,
    _execute_structured_http_service_task,
    _is_http_service_execution_task,
    _structured_http_service_checks,
    _controlled_workspace_arguments,
    _controlled_workspace_command_sequence,
    _execute_controlled_workspace_artifact,
    _controlled_workspace_stdin,
    _evaluate_execution_acceptance,
    _evidence_requirement,
    _safe_tool_evidence_verified,
    _safe_tool_verification_only,
    _task_safe_tool_names,
    _exact_stdout_requirement,
    _is_workspace_execution_task,
    _is_builder_task,
    _future_project_task_state,
    CONDITIONAL_INSTALL_PATTERN,
)


def test_environment_directory_setup_is_not_builder_task():
    task = {
        "title": "Set Up Environment",
        "instructions": (
            "Install Python 3.x if not already installed. "
            "Create a new directory for the project and "
            "navigate into it."
        ),
    }

    assert _is_builder_task(task) is False


def test_extracts_exact_stdout_and_controlled_stdin():
    task = {
        "title": "Test Script Execution",
        "instructions": (
            'Input a name and verify output matches '
            '"Hello, NAME!".'
        ),
    }

    assert _exact_stdout_requirement(task) == "Hello, NAME!"
    assert _controlled_workspace_stdin(task) == "NAME\n"


def test_extracts_arguments_from_sample_command():
    task = {
        "title": "Test Execution",
        "instructions": (
            "Run the script with a sample name, e.g., "
            "`python hello.py Alice`."
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "hello.py",
    ) == ["Alice"]


def test_extracts_flagged_name_from_sample_command():
    task = {
        "title": "Test Script Functionality",
        "instructions": (
            "Run the script with a sample name "
            "(e.g., `python hello.py --name Alice`) "
            'to ensure it prints "Hello, Alice!".'
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "hello.py",
    ) == ["--name", "Alice"]


def test_derives_argument_from_exact_greeting():
    task = {
        "title": "Verify Output",
        "instructions": (
            "Confirm the output is exactly "
            "`Hello, Alice!` with no extra text when "
            "provided with a name."
        ),
    }

    assert _exact_stdout_requirement(task) == "Hello, Alice!"
    assert _controlled_workspace_arguments(
        task,
        "hello.py",
    ) == ["Alice"]


def test_exact_stdout_acceptance_matches_execution():
    task = {
        "title": "Verify Output",
        "instructions": (
            "Confirm the output is exactly "
            "`Hello, Alice!` with no extra text."
        ),
    }

    acceptance = _evaluate_execution_acceptance(
        task,
        {
            "stdout": "Hello, Alice!\n",
        },
    )

    assert acceptance == {
        "applicable": True,
        "verified": True,
        "type": "exact_stdout",
        "expected": "Hello, Alice!",
        "actual": "Hello, Alice!",
        "reason": "Exact stdout matched the task requirement.",
    }


def test_sqlite_row_allows_safe_installation_verification():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row

    try:
        task = connection.execute(
            """
            SELECT
                'Install Python' AS title,
                ': Ensure Python is installed on the system.'
                    AS instructions
            """
        ).fetchone()
    finally:
        connection.close()

    requirement, allowed = _evidence_requirement(task)

    assert allowed is True
    assert "allowlisted local diagnostic" in requirement


def test_conditional_install_pattern_handles_version_period():
    instructions = (
        "Install Python 3.x if not already installed. "
        "Create a new directory for the project."
    )

    match = CONDITIONAL_INSTALL_PATTERN.search(
        instructions
    )

    assert match is not None
    assert match.group(0) == (
        "Install Python 3.x if not already installed"
    )


def test_conditional_install_allows_existing_python_verification():
    task = {
        "title": "Set Up Environment",
        "instructions": (
            "Install Python 3.x if not already installed. "
            "Create a new directory for the project and "
            "navigate into it."
        ),
    }

    requirement, allowed = _evidence_requirement(task)

    assert allowed is True
    assert "allowlisted local diagnostic" in requirement


def test_explicit_installation_remains_blocked():
    task = {
        "title": "Install Python",
        "instructions": (
            "Install Python using the system package manager."
        ),
    }

    requirement, allowed = _evidence_requirement(task)

    assert allowed is False
    assert requirement == (
        "System-changing work requires an approved "
        "execution tool result."
    )

def test_python_installation_check_is_not_workspace_execution():
    task = {
        "title": "Check Python Installation",
        "instructions": (
            "Verify Python is installed and accessible via command line."
        ),
    }

    assert _is_workspace_execution_task(task) is False


def test_explicit_python_artifact_run_is_workspace_execution():
    task = {
        "title": "Run the Program",
        "instructions": (
            "Execute `python hello.py` in the terminal, "
            'then input a name (e.g., "Alice").'
        ),
    }

    assert _is_workspace_execution_task(task) is True


def test_exact_stdout_verification_is_workspace_execution():
    task = {
        "title": "Verify Output",
        "instructions": (
            "Confirm the terminal displays "
            "`Hello, Alice!` exactly."
        ),
    }

    assert _is_workspace_execution_task(task) is True


def test_extracts_exact_stdout_when_exactly_follows_output_value():
    task = {
        "title": "Verify Execution Success",
        "instructions": (
            "Confirm the script runs without errors and "
            "produces the exact output. Check for correct "
            "argument parsing and formatting.\n\n"
            "Success-check: The script must output "
            '`"Hello, NAME!"` exactly when provided with '
            "a valid name argument."
        ),
    }

    assert _exact_stdout_requirement(task) == "Hello, NAME!"


def test_derives_flagged_name_from_symbolic_success_check():
    task = {
        "title": "Verify Execution Success",
        "instructions": (
            "Confirm the script runs without errors and "
            "produces the exact output. Check for correct "
            "argument parsing and formatting.\n\n"
            "Success-check: The script must output "
            '`"Hello, NAME!"` exactly when provided with '
            "a valid name argument."
        ),
    }

    assert _exact_stdout_requirement(task) == "Hello, NAME!"
    assert _controlled_workspace_arguments(
        task,
        "hello.py",
    ) == ["--name", "NAME"]


def test_explicit_python_program_execution_is_workspace_execution():
    task = {
        "title": "Execute Python Program",
        "instructions": "Run the Python program and verify its output.",
    }

    assert _is_workspace_execution_task(task) is True


def test_derives_stdin_from_explicit_example_name():
    task = {
        "title": "Run the Program",
        "instructions": (
            "Execute `python hello.py` in the terminal, "
            'then input a name (e.g., "Alice").'
        ),
    }

    assert _controlled_workspace_stdin(task) == "Alice\n"


def test_explicit_python_filename_creation_is_builder_task():
    task = {
        "title": "Create calculator.py with add(a, b) function",
        "instructions": (
            "Write a function `add(a, b)` that returns "
            "the sum of two numbers."
        ),
    }

    assert _is_builder_task(task) is True


def test_explicit_python_entrypoint_creation_is_builder_task():
    task = {
        "title": "Create main.py to import and use add",
        "instructions": (
            "Import `add` from `calculator`, read two "
            "command-line arguments, convert them to "
            "integers, and print \"Result: 5\" when "
            "called with 2 and 3."
        ),
    }

    assert _is_builder_task(task) is True


def test_implementation_of_command_line_parsing_is_builder_task():
    task = {
        "title": "Implement command-line argument parsing",
        "instructions": (
            "Use `sys.argv` to retrieve arguments, validate numeric "
            "input, and compute the result."
        ),
    }

    assert _is_builder_task(task) is True


def test_implementation_of_add_command_logic_is_builder_task():
    task = {
        "title": "Implement 'add' command logic to insert a task",
        "instructions": (
            "Implement 'add' command logic to insert a task into "
            "the 'tasks' table."
        ),
    }

    assert _is_builder_task(task) is True


def test_implementation_of_list_command_logic_is_builder_task():
    task = {
        "title": "Implement 'list' command logic to select tasks",
        "instructions": (
            "Implement 'list' command logic to select and print "
            "all tasks from the 'tasks' table."
        ),
    }

    assert _is_builder_task(task) is True


def test_generic_implementation_without_code_context_is_not_builder_task():
    task = {
        "title": "Implement the process",
        "instructions": (
            "Implement the requested operational process and document "
            "the outcome."
        ),
    }

    assert _is_builder_task(task) is False


def test_controlled_arguments_accept_bare_python_artifact_command():
    task = {
        "title": "Test the application",
        "instructions": (
            'Run `main.py 2 3` and confirm the output matches '
            '"Result: 5".'
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "main.py",
    ) == ["2", "3"]


def test_controlled_arguments_reject_bare_non_python_artifact():
    task = {
        "title": "Test the application",
        "instructions": (
            'Run `script.sh 2 3` and confirm the output.'
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "main.py",
    ) is None


def test_controlled_arguments_reject_bare_python_artifact_shell_syntax():
    task = {
        "title": "Test the application",
        "instructions": (
            'Run `main.py 2 3 && rm file` and confirm the output.'
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "main.py",
    ) is None


def test_persistence_verification_is_not_builder_task():
    task = {
        "title": "Verify Persistence",
        "instructions": (
            '- Run `main.py add "Buy milk"` to save the task.\n'
            '- Run `main.py list` to ensure "Buy milk" is printed.\n'
            '- Restart the program and re-run `list` to confirm '
            'the task persists across executions.\n\n'
            'Success-check: The task "Buy milk" must be stored '
            'in the SQLite database and remain visible after '
            'closing and reopening the program.'
        ),
    }

    assert _is_builder_task(task) is False


def test_explicit_source_creation_remains_builder_task():
    task = {
        "title": "Create main.py",
        "instructions": (
            "Create main.py that imports database and implements "
            "the add and list command-line operations."
        ),
    }

    assert _is_builder_task(task) is True


def test_extracts_bounded_python_command_sequence():
    from services import executor

    task = {
        "title": "Verify Persistence",
        "instructions": (
            '- Run `main.py add "Buy milk"` to save the task.\n'
            '- Run `main.py list` to ensure "Buy milk" is printed.\n'
            '- Restart the program and re-run `main.py list` to '
            'confirm persistence.'
        ),
    }

    parser = getattr(
        executor,
        "_controlled_workspace_command_sequence",
        None,
    )

    assert parser is not None
    assert parser(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
        ["list"],
        ["list"],
    ]


def test_command_sequence_accepts_python_prefixes():
    from services import executor

    task = {
        "title": "Verify CLI",
        "instructions": (
            '- Run `python main.py add "Buy milk"`.\n'
            '- Run `python3 main.py list`.'
        ),
    }

    parser = getattr(
        executor,
        "_controlled_workspace_command_sequence",
        None,
    )

    assert parser is not None
    assert parser(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
        ["list"],
    ]


def test_command_sequence_rejects_shell_syntax():
    from services import executor

    task = {
        "title": "Verify CLI",
        "instructions": (
            '- Run `main.py add "Buy milk" && rm data.db`.\n'
            '- Run `main.py list`.'
        ),
    }

    parser = getattr(
        executor,
        "_controlled_workspace_command_sequence",
        None,
    )

    assert parser is not None
    assert parser(
        task,
        "main.py",
    ) == [
        ["list"],
    ]


def test_command_sequence_rejects_other_artifacts():
    from services import executor

    task = {
        "title": "Verify CLI",
        "instructions": (
            '- Run `other.py add "Buy milk"`.\n'
            '- Run `main.py list`.'
        ),
    }

    parser = getattr(
        executor,
        "_controlled_workspace_command_sequence",
        None,
    )

    assert parser is not None
    assert parser(
        task,
        "main.py",
    ) == [
        ["list"],
    ]


def test_workspace_execution_selector_uses_sequence_for_multiple_commands(
    monkeypatch,
):
    from services import executor

    calls = []

    def fake_single(
        mission_id,
        artifact_path,
        *,
        stdin_text=None,
        arguments=None,
    ):
        calls.append(
            (
                "single",
                mission_id,
                artifact_path,
                stdin_text,
                arguments,
            )
        )
        return {"verified": True, "exit_code": 0}

    def fake_sequence(
        mission_id,
        artifact_path,
        argument_steps,
    ):
        calls.append(
            (
                "sequence",
                mission_id,
                artifact_path,
                argument_steps,
            )
        )
        return {
            "verified": True,
            "exit_code": 0,
            "stdout": "Buy milk\n",
        }

    monkeypatch.setattr(
        executor,
        "execute_python_artifact",
        fake_single,
    )

    monkeypatch.setattr(
        executor,
        "execute_python_artifact_sequence",
        fake_sequence,
        raising=False,
    )

    selector = getattr(
        executor,
        "_execute_controlled_workspace_artifact",
        None,
    )

    assert selector is not None

    evidence = selector(
        9186,
        "main.py",
        controlled_stdin=None,
        controlled_arguments=[
            "add",
            "Buy milk",
        ],
        command_sequence=[
            ["add", "Buy milk"],
            ["list"],
        ],
    )

    assert evidence["stdout"] == "Buy milk\n"

    assert calls == [
        (
            "sequence",
            9186,
            "main.py",
            [
                ["add", "Buy milk"],
                ["list"],
            ],
        )
    ]


def test_workspace_execution_selector_preserves_single_command_path(
    monkeypatch,
):
    from services import executor

    calls = []

    def fake_single(
        mission_id,
        artifact_path,
        *,
        stdin_text=None,
        arguments=None,
    ):
        calls.append(
            (
                "single",
                mission_id,
                artifact_path,
                stdin_text,
                arguments,
            )
        )
        return {
            "verified": True,
            "exit_code": 0,
            "stdout": "Result: 5\n",
        }

    def fake_sequence(
        mission_id,
        artifact_path,
        argument_steps,
    ):
        calls.append(
            (
                "sequence",
                mission_id,
                artifact_path,
                argument_steps,
            )
        )
        return {"verified": True, "exit_code": 0}

    monkeypatch.setattr(
        executor,
        "execute_python_artifact",
        fake_single,
    )

    monkeypatch.setattr(
        executor,
        "execute_python_artifact_sequence",
        fake_sequence,
        raising=False,
    )

    selector = getattr(
        executor,
        "_execute_controlled_workspace_artifact",
        None,
    )

    assert selector is not None

    evidence = selector(
        9185,
        "main.py",
        controlled_stdin=None,
        controlled_arguments=["2", "3"],
        command_sequence=[
            ["2", "3"],
        ],
    )

    assert evidence["stdout"] == "Result: 5\n"

    assert calls == [
        (
            "single",
            9185,
            "main.py",
            None,
            ["2", "3"],
        )
    ]


def test_workspace_execution_selector_preserves_stdin_path(
    monkeypatch,
):
    from services import executor

    calls = []

    def fake_single(
        mission_id,
        artifact_path,
        *,
        stdin_text=None,
        arguments=None,
    ):
        calls.append(
            (
                mission_id,
                artifact_path,
                stdin_text,
                arguments,
            )
        )
        return {
            "verified": True,
            "exit_code": 0,
            "stdout": "Hello, Alice!\n",
        }

    monkeypatch.setattr(
        executor,
        "execute_python_artifact",
        fake_single,
    )

    selector = getattr(
        executor,
        "_execute_controlled_workspace_artifact",
        None,
    )

    assert selector is not None

    selector(
        9184,
        "hello.py",
        controlled_stdin="Alice\n",
        controlled_arguments=[],
        command_sequence=[],
    )

    assert calls == [
        (
            9184,
            "hello.py",
            "Alice\n",
            [],
        )
    ]


def test_extracts_stdout_requirement_from_ensure_printed_wording():
    task = {
        "title": "Verify Persistence",
        "instructions": (
            '- Run `main.py add "Buy milk"` to save the task.\n'
            '- Run `main.py list` to ensure "Buy milk" is printed.\n'
            "- Restart the program and re-run `list` to confirm "
            "the task persists across executions.\n\n"
            'Success-check: The task "Buy milk" must be stored '
            "in the SQLite database and remain visible after "
            "closing and reopening the program."
        ),
    }

    assert _exact_stdout_requirement(task) == "Buy milk"


def test_persistence_acceptance_rejects_wrong_stdout():
    task = {
        "title": "Verify Persistence",
        "instructions": (
            '- Run `main.py add "Buy milk"` to save the task.\n'
            '- Run `main.py list` to ensure "Buy milk" is printed.\n'
            "- Restart the program and re-run `list` to confirm "
            "the task persists across executions."
        ),
    }

    acceptance = _evaluate_execution_acceptance(
        task,
        {
            "stdout": "no such table: tasks\nNo tasks found.\n",
        },
    )

    assert acceptance["applicable"] is True
    assert acceptance["verified"] is False
    assert acceptance["expected"] == "Buy milk"
    assert acceptance["actual"] == (
        "no such table: tasks\nNo tasks found."
    )


def test_ensure_printed_rule_requires_quoted_expected_value():
    task = {
        "title": "Verify Output",
        "instructions": (
            "Run the program and ensure the task is printed."
        ),
    }

    assert _exact_stdout_requirement(task) is None


def test_ensure_printed_rule_does_not_match_other_verbs():
    task = {
        "title": "Verify Output",
        "instructions": (
            'Run the program and ensure "Buy milk" is logged.'
        ),
    }

    assert _exact_stdout_requirement(task) is None


def test_extracts_stdout_requirement_from_displayed_exactly_as_wording():
    task = {
        "title": (
            "Test 'main.py list' to confirm task is displayed "
            'exactly as "Buy milk"'
        ),
        "instructions": (
            "Test 'main.py list' to confirm task is displayed "
            'exactly as "Buy milk"'
        ),
    }

    assert _exact_stdout_requirement(task) == "Buy milk"


def test_displayed_exactly_as_acceptance_rejects_wrong_stdout():
    task = {
        "title": (
            "Test 'main.py list' to confirm task is displayed "
            'exactly as "Buy milk"'
        ),
        "instructions": (
            "Test 'main.py list' to confirm task is displayed "
            'exactly as "Buy milk"'
        ),
    }

    acceptance = _evaluate_execution_acceptance(
        task,
        {
            "stdout": "No tasks found.\n",
        },
    )

    assert acceptance["applicable"] is True
    assert acceptance["verified"] is False
    assert acceptance["expected"] == "Buy milk"
    assert acceptance["actual"] == "No tasks found."


def test_extracts_arguments_from_single_quoted_python_command():
    task = {
        "title": (
            'Test \'main.py add "Buy milk"\' '
            "to verify task is saved to database"
        ),
        "instructions": (
            'Test \'main.py add "Buy milk"\' '
            "to verify task is saved to database"
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "main.py",
    ) == ["add", "Buy milk"]


def test_extracts_sequence_from_single_quoted_python_commands():
    task = {
        "title": "Verify persistence",
        "instructions": (
            'Run \'main.py add "Buy milk"\', then '
            "run 'main.py list'."
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
        ["list"],
    ]


def test_single_quoted_command_rejects_shell_control_syntax():
    task = {
        "title": "Test application",
        "instructions": (
            "Run 'main.py list; whoami' and verify it works."
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "main.py",
    ) == []

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == []


def test_command_sequence_deduplicates_identical_title_and_instructions():
    task = {
        "title": (
            'Test \'main.py add "Buy milk"\' '
            "to verify task is saved to database"
        ),
        "instructions": (
            'Test \'main.py add "Buy milk"\' '
            "to verify task is saved to database"
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
    ]


def test_workspace_execution_selector_uses_single_sequence_arguments(
    monkeypatch,
):
    calls = []

    def fake_execute(
        mission_id,
        artifact_path,
        *,
        stdin_text=None,
        arguments=None,
    ):
        calls.append(
            (
                mission_id,
                artifact_path,
                stdin_text,
                arguments,
            )
        )
        return {"verified": True, "exit_code": 0}

    monkeypatch.setattr(
        "services.executor.execute_python_artifact",
        fake_execute,
    )

    result = _execute_controlled_workspace_artifact(
        9188,
        "main.py",
        controlled_stdin=None,
        controlled_arguments=[],
        command_sequence=[["add", "Buy milk"]],
    )

    assert result["verified"] is True
    assert calls == [
        (
            9188,
            "main.py",
            None,
            ["add", "Buy milk"],
        )
    ]


def test_workspace_execution_selector_single_sequence_overrides_empty_legacy_arguments(
    monkeypatch,
):
    calls = []

    def fake_execute(
        mission_id,
        artifact_path,
        *,
        stdin_text=None,
        arguments=None,
    ):
        calls.append(arguments)
        return {"verified": True, "exit_code": 0}

    monkeypatch.setattr(
        "services.executor.execute_python_artifact",
        fake_execute,
    )

    _execute_controlled_workspace_artifact(
        9188,
        "main.py",
        controlled_stdin=None,
        controlled_arguments=[],
        command_sequence=[["list"]],
    )

    assert calls == [["list"]]


def test_real_task_app_success_check_routes_to_workspace_executor():
    task = {
        "title": "Success-Check",
        "instructions": (
            "Confirm that:  \n"
            '   - `main.py add "Buy milk"` stores the task exactly.  \n'
            "   - `main.py list` outputs `Buy milk` immediately after adding.  \n"
            "   - The task is still visible after restarting the program."
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
        ["list"],
    ]

    assert _is_workspace_execution_task(task) is True
    assert _is_builder_task(task) is False


def test_real_task_app_persistence_check_routes_to_workspace_executor():
    task = {
        "title": "Verify Persistence Across Restarts",
        "instructions": (
            "Restart the program after adding a task and re-run "
            "`main.py list` to confirm the task remains in the database."
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [["list"]]

    assert _is_workspace_execution_task(task) is True
    assert _is_builder_task(task) is False


def test_bare_entrypoint_reference_does_not_force_workspace_execution():
    task = {
        "title": "Implement Command-Line Parsing",
        "instructions": (
            "Use argparse in `main.py` to support the add and list "
            "commands."
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [[]]

    assert _is_builder_task(task) is True
    assert _is_workspace_execution_task(task) is False


def test_command_sequence_extracts_plain_commands_from_success_check():
    task = {
        "title": (
            'Verify task persistence by restarting the application '
            'and confirming "Buy milk" remains in list'
        ),
        "instructions": (
            'Success-check: After executing main.py add "Buy milk" '
            'and restarting the application, main.py list should '
            'display exactly "Buy milk" in the task list.'
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
        ["list"],
    ]


def test_plain_command_sequence_accepts_python_prefix():
    task = {
        "title": "Verify persistence",
        "instructions": (
            'Execute python3 main.py add "Buy milk" and then '
            'python3 main.py list should display the task.'
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
        ["list"],
    ]


def test_plain_command_sequence_rejects_shell_control_syntax():
    task = {
        "title": "Verify application",
        "instructions": (
            "Execute main.py list; whoami and verify the output."
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == []


def test_plain_command_sequence_is_line_bounded_and_ignores_shell_restart():
    task = {
        "title": (
            "Verify persistence by restarting the application "
            "and rechecking task list"
        ),
        "instructions": (
            'Success-check:\n'
            'main.py add "Buy milk"\n'
            'main.py list\n'
            'killall python && sleep 2\n'
            'main.py list'
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
        ["list"],
        ["list"],
    ]


def test_plain_sequence_splits_commands_separated_by_followed_by():
    task = {
        "title": "Verify task addition and listing",
        "instructions": (
            'Action: Execute main.py add "Buy milk" followed by '
            'main.py list to confirm task is displayed'
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == [
        ["add", "Buy milk"],
        ["list"],
    ]


def test_plain_command_sequence_ignores_using_prose_after_artifact():
    task = {
        "title": "Implement SQLite database setup",
        "instructions": (
            "Create database connection in main.py using SQLAlchemy "
            "with file-backed SQLite"
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == []


def test_structured_http_service_checks_parse_post_get_and_restart():
    task = {
        "title": "Verify FastAPI task service",
        "instructions": (
            "Success-check:\n"
            "HTTP POST /tasks\n"
            'JSON body must equal {"title":"Buy milk"}\n'
            "HTTP status must equal 200\n"
            'JSON response must equal {"title":"Buy milk"}\n'
            "Restart service\n"
            "HTTP GET /tasks\n"
            "HTTP status must equal 200\n"
            'JSON response must equal [{"title":"Buy milk"}]'
        ),
    }

    assert _structured_http_service_checks(task) == [
        {
            "method": "POST",
            "path": "/tasks",
            "restart_before": False,
            "json": {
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
            "restart_before": True,
            "expected_status": 200,
            "expected_json": [
                {
                    "title": "Buy milk",
                }
            ],
        },
    ]



def test_structured_http_parser_falls_back_to_task_instructions():
    task = {
        "title": "Restart service",
        "instructions": (
            "Restart service\n"
            "HTTP GET /tasks\n"
            "HTTP status must equal 200\n"
            'JSON response must equal [{"title":"Buy milk"}]\n'
            "\n"
            "Success-check:\n"
            "1. HTTP POST /tasks\n"
            'JSON body must equal {"title":"Buy milk"}\n'
            "HTTP status must equal 200\n"
            'JSON response must equal {"title":"Buy milk"}\n'
            "2. HTTP GET /tasks\n"
            "HTTP status must equal 200\n"
            'JSON response must equal [{"title":"Buy milk"}]\n'
            "3. Restart service\n"
            "4. HTTP GET /tasks\n"
            "HTTP status must equal 200\n"
            'JSON response must equal [{"title":"Buy milk"}]'
        ),
    }

    assert _structured_http_service_checks(task) == [
        {
            "method": "GET",
            "path": "/tasks",
            "restart_before": True,
            "expected_status": 200,
            "expected_json": [
                {
                    "title": "Buy milk",
                }
            ],
        }
    ]

    assert _is_http_service_execution_task(task) is True

def test_structured_http_service_task_has_distinct_detector():
    task = {
        "title": "Verify HTTP API",
        "instructions": (
            "Success-check:\n"
            "HTTP GET /tasks\n"
            "HTTP status must equal 200\n"
            "JSON response must equal []"
        ),
    }

    assert _is_http_service_execution_task(task) is True


def test_structured_http_service_checks_reject_invalid_json():
    task = {
        "title": "Verify HTTP API",
        "instructions": (
            "Success-check:\n"
            "HTTP POST /tasks\n"
            "JSON body must equal {not-json}\n"
            "HTTP status must equal 200"
        ),
    }

    assert _structured_http_service_checks(task) == []
    assert _is_http_service_execution_task(task) is False


def test_structured_http_service_checks_require_status():
    task = {
        "title": "Verify HTTP API",
        "instructions": (
            "Success-check:\n"
            "HTTP GET /tasks\n"
            "JSON response must equal []"
        ),
    }

    assert _structured_http_service_checks(task) == []


def test_structured_http_service_checks_reject_get_body():
    task = {
        "title": "Verify HTTP API",
        "instructions": (
            "Success-check:\n"
            "HTTP GET /tasks\n"
            'JSON body must equal {"bad":true}\n'
            "HTTP status must equal 200"
        ),
    }

    assert _structured_http_service_checks(task) == []


def test_structured_http_parser_ignores_shell_commands():
    task = {
        "title": "Verify HTTP API",
        "instructions": (
            "Success-check:\n"
            "curl http://127.0.0.1:8000/tasks | grep milk\n"
            "killall python\n"
            "HTTP GET /tasks\n"
            "HTTP status must equal 200\n"
            "JSON response must equal []"
        ),
    }

    assert _structured_http_service_checks(task) == [
        {
            "method": "GET",
            "path": "/tasks",
            "restart_before": False,
            "expected_status": 200,
            "expected_json": [],
        }
    ]


def test_http_executor_adapter_passes_verified_builder_identity(
    monkeypatch,
):
    task = {
        "title": "Verify HTTP API",
        "instructions": (
            "Success-check:\n"
            "HTTP POST /tasks\n"
            'JSON body must equal {"title":"Buy milk"}\n'
            "HTTP status must equal 200\n"
            'JSON response must equal {"title":"Buy milk"}\n'
            "Restart service\n"
            "HTTP GET /tasks\n"
            "HTTP status must equal 200\n"
            'JSON response must equal [{"title":"Buy milk"}]'
        ),
    }

    monkeypatch.setattr(
        "services.executor."
        "_latest_verified_builder_entrypoint_evidence",
        lambda mission_id: {
            "entrypoint": "main.py",
            "entrypoint_sha256": "a" * 64,
            "entrypoint_size_bytes": 321,
        },
    )

    calls = []

    def fake_http_executor(
        mission_id,
        relative_path,
        checks,
        *,
        expected_sha256=None,
        expected_size_bytes=None,
    ):
        calls.append(
            {
                "mission_id": mission_id,
                "relative_path": relative_path,
                "checks": checks,
                "expected_sha256": expected_sha256,
                "expected_size_bytes": expected_size_bytes,
            }
        )

        return {
            "verified": True,
            "workspace": f"mission-{mission_id}",
            "artifact": relative_path,
            "artifact_sha256": expected_sha256,
            "artifact_size_bytes": expected_size_bytes,
        }

    monkeypatch.setattr(
        "services.executor."
        "execute_loopback_http_service_checks",
        fake_http_executor,
    )

    evidence = _execute_structured_http_service_task(
        1234,
        task,
        "main.py",
    )

    assert evidence["verified"] is True

    assert calls == [
        {
            "mission_id": 1234,
            "relative_path": "main.py",
            "checks": [
                {
                    "method": "POST",
                    "path": "/tasks",
                    "expected_status": 200,
                    "restart_before": False,
                    "json_body": {
                        "title": "Buy milk",
                    },
                    "expected_json": {
                        "title": "Buy milk",
                    },
                },
                {
                    "method": "GET",
                    "path": "/tasks",
                    "expected_status": 200,
                    "restart_before": True,
                    "expected_json": [
                        {
                            "title": "Buy milk",
                        }
                    ],
                },
            ],
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 321,
        }
    ]


def test_http_executor_adapter_rejects_entrypoint_mismatch(
    monkeypatch,
):
    task = {
        "title": "Verify HTTP API",
        "instructions": (
            "Success-check:\n"
            "HTTP GET /tasks\n"
            "HTTP status must equal 200"
        ),
    }

    monkeypatch.setattr(
        "services.executor."
        "_latest_verified_builder_entrypoint_evidence",
        lambda mission_id: {
            "entrypoint": "app.py",
            "entrypoint_sha256": "b" * 64,
            "entrypoint_size_bytes": 100,
        },
    )

    called = False

    def fake_http_executor(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError(
            "HTTP executor must not launch on identity mismatch"
        )

    monkeypatch.setattr(
        "services.executor."
        "execute_loopback_http_service_checks",
        fake_http_executor,
    )

    try:
        _execute_structured_http_service_task(
            1234,
            task,
            "main.py",
        )
    except RuntimeError as error:
        assert "does not match verified Builder evidence" in str(
            error
        )
    else:
        raise AssertionError(
            "Expected Builder entrypoint mismatch rejection"
        )

    assert called is False



def test_http_routing_precedes_generic_workspace_routing():
    import inspect
    import services.executor as executor_service

    source = inspect.getsource(
        executor_service.execute_next_task
    )

    http_index = source.index(
        "if _is_http_service_execution_task(task):"
    )
    workspace_index = source.index(
        "if _is_workspace_execution_task(task):"
    )

    assert http_index < workspace_index


def test_complete_http_service_task_writes_asgi_manifest(
    monkeypatch,
):
    manifest_calls = []
    events = []

    evidence = {
        "verified": True,
        "workspace": "mission-1234",
        "artifact": "main.py",
        "artifact_sha256": "a" * 64,
        "artifact_size_bytes": 321,
        "requested_check_count": 2,
        "check_count": 2,
        "restart_count": 1,
        "service_stopped": True,
        "steps": [],
    }

    monkeypatch.setattr(
        "services.executor._select_python_artifact",
        lambda mission_id, task: "main.py",
    )

    monkeypatch.setattr(
        "services.executor._execute_structured_http_service_task",
        lambda mission_id, task, artifact_path: evidence,
    )

    def fake_write_project_manifest(**kwargs):
        manifest_calls.append(kwargs)
        return {
            "manifest": {
                "schema_version": 3,
                "launch_type": "python-asgi",
            }
        }

    monkeypatch.setattr(
        "services.executor.write_project_manifest",
        fake_write_project_manifest,
    )

    monkeypatch.setattr(
        "services.executor._assert_terminal_worker_ownership",
        lambda *args, **kwargs: None,
    )

    monkeypatch.setattr(
        "services.executor.log_event",
        lambda *args: events.append(args),
    )

    class FakeCursor:
        def __init__(
            self,
            *,
            rowcount=1,
            row=None,
        ):
            self.rowcount = rowcount
            self._row = row

        def fetchone(self):
            return self._row

    class FakeConnection:
        def execute(self, sql, params=None):
            normalized = " ".join(sql.split())

            if normalized.startswith(
                "SELECT COUNT(*) AS total"
            ):
                return FakeCursor(
                    row={
                        "total": 1,
                        "completed": 1,
                    }
                )

            return FakeCursor(rowcount=1)

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(
        "services.executor.get_connection",
        lambda: FakeConnection(),
    )

    result = _complete_http_service_execution_task(
        mission={
            "id": 1234,
            "title": "Build HTTP service",
        },
        task={
            "id": 55,
            "position": 3,
            "title": "Verify HTTP service",
            "instructions": (
                "Success-check:\n"
                "HTTP GET /tasks\n"
                "HTTP status must equal 200"
            ),
        },
        execution_token="execution-token",
        worker_owner_token=None,
    )

    assert result["status"] == "Completed"
    assert result["agent"] == "Workspace Executor"
    assert result["progress"] == 99
    assert result["evidence"] == evidence

    assert manifest_calls == [
        {
            "workspace_name": "mission-1234",
            "mission_id": 1234,
            "entrypoint": "main.py",
            "runtime": "python",
            "run_command": [
                "python-asgi",
                "main.py",
            ],
            "artifact_sha256": "a" * 64,
            "artifact_size_bytes": 321,
            "verified": True,
            "launch_type": "python-asgi",
        }
    ]


def test_complete_http_service_task_requires_service_stopped(
    monkeypatch,
):
    manifest_calls = []

    evidence = {
        "verified": True,
        "workspace": "mission-1235",
        "artifact": "main.py",
        "artifact_sha256": "b" * 64,
        "artifact_size_bytes": 456,
        "requested_check_count": 1,
        "check_count": 1,
        "restart_count": 0,
        "service_stopped": False,
        "steps": [],
    }

    monkeypatch.setattr(
        "services.executor._select_python_artifact",
        lambda mission_id, task: "main.py",
    )

    monkeypatch.setattr(
        "services.executor._execute_structured_http_service_task",
        lambda mission_id, task, artifact_path: evidence,
    )

    def fake_write_project_manifest(**kwargs):
        manifest_calls.append(kwargs)
        raise AssertionError(
            "Manifest must not be written before service shutdown."
        )

    monkeypatch.setattr(
        "services.executor.write_project_manifest",
        fake_write_project_manifest,
    )

    monkeypatch.setattr(
        "services.executor._assert_terminal_worker_ownership",
        lambda *args, **kwargs: None,
    )

    monkeypatch.setattr(
        "services.executor.log_event",
        lambda *args: None,
    )

    class FakeCursor:
        rowcount = 1

        def fetchone(self):
            return None

    class FakeConnection:
        def execute(self, sql, params=None):
            return FakeCursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(
        "services.executor.get_connection",
        lambda: FakeConnection(),
    )

    try:
        _complete_http_service_execution_task(
            mission={
                "id": 1235,
                "title": "Build HTTP service",
            },
            task={
                "id": 56,
                "position": 3,
                "title": "Verify HTTP service",
                "instructions": (
                    "Success-check:\n"
                    "HTTP GET /tasks\n"
                    "HTTP status must equal 200"
                ),
            },
            execution_token="execution-token",
            worker_owner_token=None,
        )
    except RuntimeError as error:
        assert (
            "did not stop cleanly"
            in str(error)
        )
    else:
        raise AssertionError(
            "Expected stopped-service requirement to fail."
        )

    assert manifest_calls == []




def test_future_http_execution_defers_builder_auto_run(
    monkeypatch,
    tmp_path,
):
    database_path = tmp_path / "future-http-execution.db"

    connection = sqlite3.connect(database_path)

    try:
        connection.execute(
            """
            CREATE TABLE mission_tasks (
                id INTEGER PRIMARY KEY,
                mission_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                title TEXT NOT NULL,
                instructions TEXT NOT NULL,
                status TEXT NOT NULL
            )
            """
        )

        connection.execute(
            """
            INSERT INTO mission_tasks (
                id,
                mission_id,
                position,
                title,
                instructions,
                status
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                2,
                9916,
                2,
                "Verify HTTP service",
                (
                    "HTTP POST /tasks\n"
                    'JSON body must equal {"title":"Buy milk"}\n'
                    "HTTP status must equal 200\n"
                    'JSON response must equal {"title":"Buy milk"}'
                ),
                "Pending",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    def fake_get_connection():
        connection = sqlite3.connect(database_path)
        connection.row_factory = sqlite3.Row
        return connection

    monkeypatch.setattr(
        "services.executor.get_connection",
        fake_get_connection,
    )

    state = _future_project_task_state(
        mission_id=9916,
        current_position=1,
    )

    assert state == {
        "later_builder": False,
        "later_execution": True,
    }


def test_extracts_arguments_from_single_quoted_python_command():
    task = {
        "title": (
            'Test \'main.py add "Buy milk"\' '
            "to verify task is saved to database"
        ),
        "instructions": (
            'Test \'main.py add "Buy milk"\' '
            "to verify task is saved to database"
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "main.py",
    ) == ["add", "Buy milk"]


def test_extracts_list_argument_from_single_quoted_python_command():
    task = {
        "title": (
            "Test 'main.py list' to confirm task is displayed "
            'exactly as "Buy milk"'
        ),
        "instructions": (
            "Test 'main.py list' to confirm task is displayed "
            'exactly as "Buy milk"'
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "main.py",
    ) == ["list"]


def test_single_quoted_command_rejects_shell_control_syntax():
    task = {
        "title": (
            "Test 'main.py list; id' to verify execution"
        ),
        "instructions": (
            "Test 'main.py list; id' to verify execution"
        ),
    }

    assert _controlled_workspace_arguments(
        task,
        "main.py",
    ) == []


def test_bare_persistence_verification_without_command_is_not_workspace_execution():
    task = {
        "title": (
            "Verify database file persists task data across "
            "multiple program executions"
        ),
        "instructions": (
            "Verify database file persists task data across "
            "multiple program executions"
        ),
    }

    assert _controlled_workspace_command_sequence(
        task,
        "main.py",
    ) == []

    assert _exact_stdout_requirement(task) is None
    assert _is_builder_task(task) is False
    assert _is_workspace_execution_task(task) is False


def test_persistence_verification_requires_external_evidence():
    task = {
        "title": (
            "Verify database file persists task data across "
            "multiple program executions"
        ),
        "instructions": (
            "Verify database file persists task data across "
            "multiple program executions"
        ),
    }

    reason, safe_tools_can_satisfy = _evidence_requirement(task)

    assert reason == (
        "External validation requires evidence from an approved tool."
    )
    assert safe_tools_can_satisfy is False

    assert _is_builder_task(task) is False
    assert _is_workspace_execution_task(task) is False


def test_python_script_task_does_not_qualify_as_safe_tool_evidence():
    task = {
        "title": "Write a Python script",
        "instructions": "Create a Python script that prints Hello.",
    }

    reason, safe_tools_can_satisfy = _evidence_requirement(task)

    assert "python.version" in _task_safe_tool_names(task)
    assert _safe_tool_verification_only(task) is False
    assert reason == ""
    assert safe_tools_can_satisfy is False


def test_python_installation_verification_qualifies_as_safe_tool_evidence():
    task = {
        "title": "Verify Python installation",
        "instructions": "Check that Python is installed.",
    }

    reason, safe_tools_can_satisfy = _evidence_requirement(task)

    assert _safe_tool_verification_only(task) is True
    assert safe_tools_can_satisfy is True
    assert "diagnostic" in reason.lower()


def test_safe_tool_evidence_requires_successful_zero_exit_results():
    successful = {
        "status": "success",
        "exit_code": 0,
    }

    assert _safe_tool_evidence_verified([successful]) is True
    assert _safe_tool_evidence_verified([]) is False

    assert _safe_tool_evidence_verified([
        successful,
        {"status": "error", "exit_code": 1},
    ]) is False

    assert _safe_tool_evidence_verified([
        {"status": "unavailable", "exit_code": None},
    ]) is False

    assert _safe_tool_evidence_verified([
        {"status": "timeout", "exit_code": None},
    ]) is False

    assert _safe_tool_evidence_verified([
        {"status": "success", "exit_code": 1},
    ]) is False


def test_safe_tool_evidence_rejects_boolean_and_float_exit_codes():
    assert _safe_tool_evidence_verified([
        {"status": "success", "exit_code": False},
    ]) is False

    assert _safe_tool_evidence_verified([
        {"status": "success", "exit_code": 0.0},
    ]) is False


def test_safe_tool_evidence_rejects_missing_exit_code():
    assert _safe_tool_evidence_verified([
        {"status": "success"},
    ]) is False
