import json
import re
from typing import Any

import requests

from app.database.database import get_connection
from app.services.events import log_event


OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
MODEL = "qwen3:8b"


def _validate_mission_id(mission_id: int) -> None:
    if (
        isinstance(mission_id, bool)
        or not isinstance(mission_id, int)
        or mission_id <= 0
    ):
        raise ValueError(
            "Researcher mission ID must be a positive integer."
        )


def _normalize_research_report(
    report: Any,
    *,
    allow_legacy: bool = False,
) -> dict[str, Any]:
    if not isinstance(report, dict):
        raise ValueError("Researcher response must be a JSON object.")

    summary = report.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("Researcher report requires a non-empty summary.")

    normalized = {"summary": summary.strip()}

    for field in ("technologies", "steps", "risks"):
        if field not in report and allow_legacy:
            value = []
        else:
            value = report.get(field)

        if not isinstance(value, list):
            raise ValueError(
                f"Researcher report field '{field}' must be a list."
            )

        if any(not isinstance(item, str) for item in value):
            raise ValueError(
                f"Every item in Researcher field '{field}' must be a string."
            )

        normalized[field] = [
            item.strip() for item in value if item.strip()
        ]

    return normalized


def _parse_research_response(raw: str) -> dict[str, Any]:
    """Parse and validate the Researcher JSON contract."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Researcher returned an empty response.")

    content = raw.strip()
    content = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        content,
        flags=re.IGNORECASE,
    ).strip()

    try:
        report = json.loads(content)
    except json.JSONDecodeError as error:
        raise ValueError(
            f"Researcher returned invalid JSON: {error}"
        ) from error

    return _normalize_research_report(report)

def ensure_research_table() -> None:
    conn = get_connection()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mission_research (
                mission_id INTEGER PRIMARY KEY,
                model TEXT NOT NULL,
                report_json TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (mission_id) REFERENCES missions(id)
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def save_research_report(
    mission_id: int,
    report: dict[str, Any],
    preparation_owner_token: str | None = None,
) -> None:
    _validate_mission_id(mission_id)
    report = _normalize_research_report(report)

    ensure_research_table()
    conn = get_connection()
    try:
        if preparation_owner_token is not None:
            from services.preparation_lease import assert_preparation_lease

            conn.execute("BEGIN IMMEDIATE")
            assert_preparation_lease(
                conn,
                mission_id,
                preparation_owner_token,
            )

        conn.execute(
            """
            INSERT INTO mission_research
                (
                    mission_id,
                    model,
                    report_json,
                    created_at,
                    updated_at
                )
            VALUES
                (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(mission_id) DO UPDATE SET
                model=excluded.model,
                report_json=excluded.report_json,
                updated_at=CURRENT_TIMESTAMP
            """,
            (mission_id, MODEL, json.dumps(report)),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def get_research_report(
    mission_id: int,
) -> dict[str, Any] | None:
    ensure_research_table()
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT
                mission_id,
                model,
                report_json,
                created_at,
                updated_at
            FROM mission_research
            WHERE mission_id=?
            """,
            (mission_id,),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        return None

    try:
        report = json.loads(row["report_json"])
    except json.JSONDecodeError:
        report = {"summary": row["report_json"]}

    report = _normalize_research_report(
        report,
        allow_legacy=True,
    )

    return {
        "mission_id": row["mission_id"],
        "model": row["model"],
        "report": report,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def research(
    mission_id: int,
    mission_title: str,
    mission_plan: str | None = None,
    preparation_owner_token: str | None = None,
) -> dict[str, Any]:
    _validate_mission_id(mission_id)

    if not isinstance(mission_title, str) or not mission_title.strip():
        raise ValueError(
            "Researcher mission title must be a non-empty string."
        )

    if mission_plan is not None and not isinstance(mission_plan, str):
        raise ValueError(
            "Researcher mission plan must be a string or None."
        )

    mission_title = mission_title.strip()

    log_event(
        mission_id,
        "Researcher",
        "started",
        "Research started",
    )

    prompt = f"""
You are the Research Agent inside NUTTZ OS.

Mission:
{mission_title}

Planner task plan:
{mission_plan or "No detailed plan was provided."}

Research the mission in the context of the supplied plan.
Identify useful technologies, practical implementation steps,
and meaningful risks.

Return JSON only, using this exact structure:

{{
  "summary": "A concise technical research summary",
  "technologies": ["technology or tool"],
  "steps": ["practical implementation step"],
  "risks": ["risk and mitigation"]
}}
"""

    try:
        response = requests.post(
            OLLAMA_URL,
            json={
                "model": MODEL,
                "prompt": prompt,
                "stream": False,
            },
            timeout=180,
        )
        response.raise_for_status()

        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(
            payload.get("response"), str
        ):
            raise ValueError(
                "Ollama response did not contain a text response."
            )

        report = _parse_research_response(payload["response"])
        save_research_report(
            mission_id,
            report,
            preparation_owner_token=preparation_owner_token,
        )

    except Exception as error:
        log_event(
            mission_id,
            "Researcher",
            "failed",
            f"Research failed: {error}",
        )
        raise

    log_event(
        mission_id,
        "Researcher",
        "completed",
        "Research completed",
    )
    return report
