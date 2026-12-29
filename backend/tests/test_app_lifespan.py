import asyncio

import pytest

import app.main as main


def run_lifespan():
    async def execute():
        async with main.app.router.lifespan_context(main.app):
            return "started"

    return asyncio.run(execute())


def test_lifespan_runs_recovery_once(monkeypatch):
    calls = []

    def fake_recovery():
        calls.append(True)
        return {"recovered_count": 0}

    monkeypatch.setattr(main, "recover_interrupted_tasks", fake_recovery)

    run_lifespan()

    assert len(calls) == 1


def test_lifespan_does_not_log_when_nothing_recovered(
    monkeypatch, capsys
):
    monkeypatch.setattr(
        main,
        "recover_interrupted_tasks",
        lambda: {"recovered_count": 0},
    )

    run_lifespan()

    assert "NUTTZ startup recovery:" not in capsys.readouterr().out


def test_lifespan_logs_recovered_task_count(monkeypatch, capsys):
    monkeypatch.setattr(
        main,
        "recover_interrupted_tasks",
        lambda: {"recovered_count": 3},
    )

    run_lifespan()

    output = capsys.readouterr().out

    assert "NUTTZ startup recovery:" in output
    assert "3 interrupted task(s) detected" in output


def test_lifespan_propagates_recovery_failure(monkeypatch):
    def fail_recovery():
        raise RuntimeError("recovery failure")

    monkeypatch.setattr(main, "recover_interrupted_tasks", fail_recovery)

    with pytest.raises(RuntimeError, match="recovery failure"):
        run_lifespan()


def test_lifespan_completes_shutdown(monkeypatch):
    state = {"started": False, "stopped": False}

    monkeypatch.setattr(
        main,
        "recover_interrupted_tasks",
        lambda: {"recovered_count": 0},
    )

    async def execute():
        async with main.app.router.lifespan_context(main.app):
            state["started"] = True

        state["stopped"] = True

    asyncio.run(execute())

    assert state["started"] is True
    assert state["stopped"] is True
