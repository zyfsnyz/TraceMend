import sqlite3

import pytest


@pytest.mark.asyncio
async def test_false_positive_feedback_survives_reanalysis_and_is_excluded_from_risk(client):
    payload = {
        "trace": {"id": "feedback-trace", "name": "误报反馈", "source": "pytest"},
        "spans": [
            {
                "id": "feedback-tool",
                "sequence": 0,
                "kind": "tool",
                "tool_name": "expected-failure",
                "status": "error",
                "error": "预期异常",
            }
        ],
    }
    assert (await client.post("/api/traces/ingest", json=payload)).status_code == 200
    detail = (await client.get("/api/traces/feedback-trace")).json()
    finding = next(f for f in detail["findings"] if f["rule_code"] == "tool_error")

    response = await client.patch(
        f"/api/findings/{finding['id']}/feedback",
        json={"feedback": "false_positive", "note": "预期内重试"},
    )
    assert response.status_code == 200
    assert response.json()["feedback"] == "false_positive"
    assert response.json()["feedback_note"] == "预期内重试"

    detail = (await client.get("/api/traces/feedback-trace")).json()
    marked = next(f for f in detail["findings"] if f["id"] == finding["id"])
    assert marked["feedback"] == "false_positive"
    assert detail["trace"]["risk_count"] == 0
    listed = (await client.get("/api/traces", params={"risk": "any"})).json()
    assert listed["total"] == 0
    listed_item = (await client.get("/api/traces")).json()["items"][0]
    assert listed_item["risk_count"] == 0
    assert listed_item["risk_severities"] == []

    # Re-running rules deletes and recreates rule findings with fresh IDs;
    # the false-positive decision for the same rule/span is inherited.
    reanalyzed = await client.post("/api/traces/feedback-trace/reanalyze")
    assert reanalyzed.status_code == 200
    detail = (await client.get("/api/traces/feedback-trace")).json()
    assert len(detail["findings"]) == 1
    assert detail["findings"][0]["feedback"] == "false_positive"
    assert detail["findings"][0]["feedback_note"] == "预期内重试"
    assert detail["trace"]["risk_count"] == 0

    # Revert restores the active risk.
    restored = await client.patch(
        f"/api/findings/{detail['findings'][0]['id']}/feedback",
        json={"feedback": None, "note": ""},
    )
    assert restored.status_code == 200
    detail = (await client.get("/api/traces/feedback-trace")).json()
    assert detail["trace"]["risk_count"] == 1


@pytest.mark.asyncio
async def test_alembic_upgrades_legacy_database_missing_feedback_columns(tmp_path, monkeypatch):
    from sqlalchemy import inspect


    database = tmp_path / "legacy.db"
    raw = sqlite3.connect(database)
    raw.execute(
        "CREATE TABLE findings (id VARCHAR PRIMARY KEY, trace_id VARCHAR, rule_code VARCHAR)"
    )
    raw.commit()
    raw.close()

    monkeypatch.setenv("DB_URL", f"sqlite:///{database}")
    from app.main import create_app
    from app.migrations import run_migrations

    application = create_app()
    # Re-run explicitly to prove idempotence on an already stamped database.
    run_migrations(application.state.engine)
    inspector = inspect(application.state.engine)
    columns = {column["name"] for column in inspector.get_columns("findings")}
    from app.migrations import ALEMBIC_HEAD

    assert {"feedback", "feedback_note"}.issubset(columns)
    reservation_columns = {
        column["name"] for column in inspector.get_columns("replay_reservations")
    }
    assert "owner_token" in reservation_columns
    assert "alembic_version" in inspector.get_table_names()
    with application.state.engine.connect() as conn:
        version = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
    assert version == ALEMBIC_HEAD
