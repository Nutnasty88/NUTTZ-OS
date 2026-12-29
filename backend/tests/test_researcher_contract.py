import pytest

from app.services import researcher


VALID_REPORT = {
    "summary": "A useful technical summary.",
    "technologies": ["Python", "FastAPI"],
    "steps": ["Build the API", "Test the API"],
    "risks": ["Database failure"],
}


class FakeResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None

    def json(self):
        return {"response": self.text}


def setup_researcher(monkeypatch, response_text):
    events = []
    saved = []

    monkeypatch.setattr(
        researcher,
        "log_event",
        lambda *args: events.append(args),
    )
    monkeypatch.setattr(
        researcher,
        "save_research_report",
        lambda mission_id, report, preparation_owner_token=None:
            saved.append((mission_id, report)),
    )
    monkeypatch.setattr(
        researcher.requests,
        "post",
        lambda *args, **kwargs: FakeResponse(response_text),
    )
    return events, saved


def test_research_uses_plan_and_saves_valid_report(monkeypatch):
    import json

    events, saved = setup_researcher(
        monkeypatch,
        json.dumps(VALID_REPORT),
    )
    captured = {}

    def fake_post(url, json, timeout):
        captured.update(json)
        return FakeResponse(__import__("json").dumps(VALID_REPORT))

    monkeypatch.setattr(researcher.requests, "post", fake_post)

    result = researcher.research(
        42,
        "Build a task API",
        mission_plan="1. Design API\n2. Implement endpoints",
    )

    assert result == VALID_REPORT
    assert saved == [(42, VALID_REPORT)]
    assert "Design API" in captured["prompt"]
    assert captured["model"] == "qwen3:8b"
    assert events[0][2] == "started"
    assert events[-1][2] == "completed"


def test_parser_accepts_markdown_json_fence():
    raw = """```json
{
  "summary": "Fenced report",
  "technologies": ["Python"],
  "steps": ["Implement"],
  "risks": ["Failure"]
}
```"""
    report = researcher._parse_research_response(raw)
    assert report["summary"] == "Fenced report"
    assert report["technologies"] == ["Python"]


@pytest.mark.parametrize(
    "raw",
    [
        "not JSON",
        "[]",
        '{"summary": "", "technologies": [], "steps": [], "risks": []}',
        '{"summary": "ok", "technologies": [], "steps": []}',
        '{"summary": "ok", "technologies": [1], "steps": [], "risks": []}',
    ],
)
def test_parser_rejects_invalid_contract(raw):
    with pytest.raises(ValueError):
        researcher._parse_research_response(raw)


def test_research_does_not_save_invalid_report(monkeypatch):
    events, saved = setup_researcher(monkeypatch, "not JSON")

    with pytest.raises(ValueError):
        researcher.research(43, "Bad response")

    assert saved == []
    assert events[0][2] == "started"
    assert events[-1][2] == "failed"


def test_research_logs_ollama_failure(monkeypatch):
    events = []

    monkeypatch.setattr(
        researcher,
        "log_event",
        lambda *args: events.append(args),
    )

    def fail_post(*args, **kwargs):
        raise researcher.requests.ConnectionError("Ollama unavailable")

    monkeypatch.setattr(researcher.requests, "post", fail_post)

    with pytest.raises(researcher.requests.ConnectionError):
        researcher.research(44, "Connection test")

    assert events[0][2] == "started"
    assert events[-1][2] == "failed"


@pytest.mark.parametrize("mission_id", [0, -1, True, "42", None])
def test_research_rejects_invalid_mission_id(monkeypatch, mission_id):
    def unexpected_post(*args, **kwargs):
        pytest.fail("Ollama must not be called for an invalid mission ID.")

    monkeypatch.setattr(researcher.requests, "post", unexpected_post)

    with pytest.raises(ValueError, match="mission ID"):
        researcher.research(mission_id, "Test mission")


@pytest.mark.parametrize("title", ["", "   ", None, 42])
def test_research_rejects_invalid_title(monkeypatch, title):
    def unexpected_post(*args, **kwargs):
        pytest.fail("Ollama must not be called for an invalid title.")

    monkeypatch.setattr(researcher.requests, "post", unexpected_post)

    with pytest.raises(ValueError, match="mission title"):
        researcher.research(45, title)


def test_research_rejects_non_string_plan(monkeypatch):
    def unexpected_post(*args, **kwargs):
        pytest.fail("Ollama must not be called for an invalid plan.")

    monkeypatch.setattr(researcher.requests, "post", unexpected_post)

    with pytest.raises(ValueError, match="mission plan"):
        researcher.research(46, "Test mission", mission_plan=[])


def test_save_rejects_invalid_report_before_database_access(monkeypatch):
    def unexpected_database_access():
        pytest.fail("Invalid report must not access the database.")

    monkeypatch.setattr(
        researcher,
        "ensure_research_table",
        unexpected_database_access,
    )

    with pytest.raises(ValueError, match="non-empty summary"):
        researcher.save_research_report(
            47,
            {"summary": "   "},
        )


def test_get_research_report_rejects_invalid_json_structure(monkeypatch):
    class FakeConnection:
        def execute(self, *args):
            return self

        def fetchone(self):
            return {
                "mission_id": 48,
                "model": "qwen3:8b",
                "report_json": '["not", "a", "report"]',
                "created_at": "2026-11-28",
                "updated_at": "2026-11-28",
            }

        def close(self):
            pass

    monkeypatch.setattr(
        researcher,
        "ensure_research_table",
        lambda: None,
    )
    monkeypatch.setattr(
        researcher,
        "get_connection",
        FakeConnection,
    )

    with pytest.raises(ValueError, match="JSON object"):
        researcher.get_research_report(48)


def test_get_research_report_preserves_legacy_plain_text(monkeypatch):
    class FakeConnection:
        def execute(self, *args):
            return self

        def fetchone(self):
            return {
                "mission_id": 49,
                "model": "legacy",
                "report_json": "Historical research summary",
                "created_at": "2026-11-28",
                "updated_at": "2026-11-28",
            }

        def close(self):
            pass

    monkeypatch.setattr(
        researcher,
        "ensure_research_table",
        lambda: None,
    )
    monkeypatch.setattr(
        researcher,
        "get_connection",
        FakeConnection,
    )

    result = researcher.get_research_report(49)

    assert result["report"]["summary"] == "Historical research summary"
    assert result["report"]["technologies"] == []
    assert result["report"]["steps"] == []
    assert result["report"]["risks"] == []


def test_get_research_report_normalizes_legacy_summary_only(monkeypatch):
    import json

    class FakeConnection:
        def execute(self, *args):
            return self

        def fetchone(self):
            return {
                "mission_id": 50,
                "model": "legacy",
                "report_json": json.dumps({
                    "summary": "Older structured summary",
                }),
                "created_at": "2026-11-28",
                "updated_at": "2026-11-28",
            }

        def close(self):
            pass

    monkeypatch.setattr(
        researcher,
        "ensure_research_table",
        lambda: None,
    )
    monkeypatch.setattr(
        researcher,
        "get_connection",
        FakeConnection,
    )

    result = researcher.get_research_report(50)

    assert result["report"]["summary"] == "Older structured summary"
    assert result["report"]["technologies"] == []
    assert result["report"]["steps"] == []
    assert result["report"]["risks"] == []
