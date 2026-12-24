import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from factories import trace_payload
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import inspect, text

from app.config import Settings
from app.models import ReplayReservation, Trace

pytest_plugins = ["upstream_fixtures"]


def seed_llm_source():
    payload = trace_payload(f"src-{uuid4().hex[:8]}")
    for index, span in enumerate(payload["spans"]):
        span["id"] = f"{payload['trace']['id']}-{index}"
    payload["spans"][1]["parent_span_id"] = payload["spans"][0]["id"]
    payload["spans"][1]["output"] = {
        "choices": [{"message": {"role": "assistant", "content": "原始"}}]
    }
    return payload


@pytest.mark.asyncio
async def test_expired_reservation_reclaim_validates_fingerprint_and_owner(
    client, application, openai_upstream, monkeypatch
):
    from app.replay import (
        mark_reservation_failed,
        recover_replay_reservations,
        request_fingerprint,
        store_reservation_snapshot,
    )
    from app.schemas import ReplayRequest

    payload = seed_llm_source()
    assert (await client.post("/api/traces/ingest", json=payload)).status_code == 200
    sf = application.state.session_factory
    key = str(uuid4())
    source_id = payload["trace"]["id"]
    span_id = payload["spans"][1]["id"]
    fingerprint = request_fingerprint(source_id, span_id, ReplayRequest(confirm=True))
    old = datetime.now(UTC) - timedelta(hours=2)
    with sf() as session:
        session.add_all(
            [
                ReplayReservation(
                    idempotency_key=key,
                    request_fingerprint=fingerprint,
                    source_trace_id=source_id,
                    source_span_id=span_id,
                    status="running",
                    created_at=old,
                    updated_at=old,
                ),
                Trace(
                    id=key,
                    parent_id=source_id,
                    name="LLM 单 Span 重放",
                    source="replay",
                    status="running",
                    started_at=old,
                ),
            ]
        )
        session.commit()
    assert recover_replay_reservations(sf, lease_seconds=1800) == 1

    monkeypatch.setattr(
        application.state.settings, "default_upstream_base", openai_upstream.base_url
    )
    calls_before = len(openai_upstream.requests)
    mismatch = await client.post(
        f"/api/traces/{source_id}/spans/{span_id}/replay",
        json={"confirm": True, "overrides": {"temperature": 0.5}},
        headers={"Idempotency-Key": key},
    )
    assert mismatch.status_code == 409
    assert len(openai_upstream.requests) == calls_before

    same = await client.post(
        f"/api/traces/{source_id}/spans/{span_id}/replay",
        json={"confirm": True},
        headers={"Idempotency-Key": key},
    )
    assert same.status_code == 201, same.text
    with sf() as session:
        reservation = session.get(ReplayReservation, key)
        assert reservation.status == "completed"
        assert reservation.owner_token
        original_snapshot = reservation.response_json

    # A superseded or expired task must not overwrite a completed snapshot.
    with pytest.raises(RuntimeError):
        store_reservation_snapshot(
            sf,
            key,
            owner_token="stale-owner",
            status="completed",
            response={"forged": True},
        )
    mark_reservation_failed(sf, key, {"type": "Stale"}, owner_token="stale-owner")
    with sf() as session:
        reservation = session.get(ReplayReservation, key)
        assert reservation.status == "completed"
        assert reservation.response_json == original_snapshot


def test_retention_uses_last_activity_time(tmp_path):
    from app.db import make_engine, make_session_factory
    from app.retention import prune_expired_traces

    engine = make_engine(f"sqlite:///{tmp_path / 'ret.db'}")
    from app.db import Base

    Base.metadata.create_all(engine)
    sf = make_session_factory(engine)
    now = datetime.now(UTC)
    with sf() as session:
        session.add_all(
            [
                Trace(
                    id="recently-active",
                    name="跨天长会话",
                    status="completed",
                    started_at=now - timedelta(days=40),
                    ended_at=now - timedelta(minutes=1),
                ),
                Trace(
                    id="truly-old",
                    name="旧链路",
                    status="completed",
                    started_at=now - timedelta(days=40),
                    ended_at=now - timedelta(days=35),
                ),
            ]
        )
        session.commit()
    removed = prune_expired_traces(sf, 30, now=now)
    with sf() as session:
        assert session.get(Trace, "recently-active") is not None
        assert session.get(Trace, "truly-old") is None
    assert removed == 1
    engine.dispose()


def test_trusted_hosts_supports_star_dot_wildcard():
    from app.proxy_security import host_is_trusted

    settings = Settings(_env_file=None, trusted_hosts="*.example.com")
    assert host_is_trusted("sub.example.com", settings)
    assert host_is_trusted("api.sub.example.com:8443", settings)
    assert not host_is_trusted("other.org", settings)


@pytest.fixture
def responses_upstream():
    upstream_app = FastAPI()

    @upstream_app.post("/v1/responses")
    async def respond():
        return JSONResponse(
            {
                "id": "resp-1",
                "object": "response",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "标准 Responses 回答"}],
                    },
                    {
                        "type": "function_call",
                        "call_id": "call-xyz",
                        "name": "weather",
                        "arguments": '{"city":"昆明"}',
                    },
                ],
                "usage": {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
            }
        )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(upstream_app, host="127.0.0.1", port=port, log_level="error")
    )
    import threading

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    import time

    for _ in range(1000):
        if server.started:
            break
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.asyncio
async def test_responses_standard_output_persisted_content_tools_and_input(
    client, responses_upstream
):
    response = await client.post(
        "/v1/responses",
        json={
            "model": "demo-model",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "查昆明天气"}]}],
        },
        headers={"X-Upstream-Base": responses_upstream},
    )
    assert response.status_code == 200
    trace_id = response.headers["x-agenttrace-id"]
    detail = (await client.get(f"/api/traces/{trace_id}")).json()
    llm_spans = [s for s in detail["spans"] if s["kind"] == "llm"]
    tool_spans = [s for s in detail["spans"] if s["kind"] == "tool"]
    user_spans = [s for s in detail["spans"] if s["name"] == "user 消息"]
    assert llm_spans and llm_spans[0]["content"] == "标准 Responses 回答"
    assert llm_spans[0]["prompt_tokens"] == 12 and llm_spans[0]["completion_tokens"] == 8
    assert any(s["tool_name"] == "weather" for s in tool_spans)
    assert user_spans and "查昆明天气" in (user_spans[0]["content"] or "")


def test_alembic_cli_without_config_url_uses_settings_db_url(tmp_path, monkeypatch):
    from alembic.config import Config

    from alembic import command

    monkeypatch.setenv("DB_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setattr("app.config.PROJECT_ENV", tmp_path / "empty.env")
    monkeypatch.setattr("app.config.BOOTSTRAP_ENV", tmp_path / "empty.env")
    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("prepend_sys_path", str(backend_dir))
    command.upgrade(cfg, "head")
    import sqlite3

    with sqlite3.connect(tmp_path / "cli.db") as conn:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(replay_reservations)")]
        assert "owner_token" in cols
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            == "0003_replay_owner_token"
        )


@pytest.mark.asyncio
async def test_llm_finding_feedback_survives_recheck(client, application):
    from app.api import store_llm_check_results
    from app.models import Finding

    payload = seed_llm_source()
    assert (await client.post("/api/traces/ingest", json=payload)).status_code == 200
    sf = application.state.session_factory
    span_id = payload["spans"][1]["id"]
    item = {
        "rule_code": "llm_fact_conflict",
        "severity": "high",
        "category": "事实冲突",
        "title": "工具与回答不一致",
        "explanation": "待复核",
        "evidence": {},
        "span_id": span_id,
    }
    store_llm_check_results(sf, payload["trace"]["id"], "test-model", [item])
    with sf() as session:
        finding = session.query(Finding).filter_by(source="llm").one()
        finding_id = finding.id
    marked = await client.patch(
        f"/api/findings/{finding_id}/feedback",
        json={"feedback": "false_positive", "note": "业务允许"},
    )
    assert marked.status_code == 200

    store_llm_check_results(sf, payload["trace"]["id"], "test-model", [dict(item)])
    detail = (await client.get(f"/api/traces/{payload['trace']['id']}")).json()
    llm_findings = [f for f in detail["findings"] if f["source"] == "llm"]
    assert len(llm_findings) == 1
    assert llm_findings[0]["feedback"] == "false_positive"
    assert llm_findings[0]["feedback_note"] == "业务允许"
    assert detail["trace"]["risk_count"] == 0


@pytest.mark.asyncio
async def test_internal_prefix_hashes_hidden_and_fresh_db_at_alembic_head(application, client):
    from app.migrations import ALEMBIC_HEAD

    engine = application.state.engine
    with engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        cols = {c["name"] for c in inspect(conn).get_columns("replay_reservations")}
    assert version == ALEMBIC_HEAD
    assert "owner_token" in cols

    sf = application.state.session_factory
    with sf() as session:
        session.add(
            Trace(
                id="internal-meta",
                name="内部字段",
                status="completed",
                metadata_json={"_proxy_message_hashes": ["abc"], "keep": "yes"},
            )
        )
        session.commit()
    summary = next(
        t for t in (await client.get("/api/traces")).json()["items"] if t["id"] == "internal-meta"
    )
    detail = (await client.get("/api/traces/internal-meta")).json()
    assert "_proxy_message_hashes" not in summary["metadata"]
    assert "_proxy_message_hashes" not in detail["trace"]["metadata"]
    assert summary["metadata"]["keep"] == "yes"


def test_stats_cost_aggregated_via_sql(client, application):
    sf = application.state.session_factory
    with sf() as session:
        session.add(
            Trace(
                id="cost-a",
                name="A",
                status="completed",
                metadata_json={"gateway": {"cost_usd": 1.25}},
            )
        )
        session.add(
            Trace(
                id="cost-b",
                name="B",
                status="completed",
                metadata_json={"gateway": {"cost_usd": 0.5}},
            )
        )
        session.commit()

    # Synchronous test uses the app's sync route through a fresh event loop via httpx sync client.
    from fastapi.testclient import TestClient

    with TestClient(application, base_url="http://testserver") as sync_client:
        stats = sync_client.get("/api/stats?days=30").json()
    assert stats["total_cost_usd"] == pytest.approx(1.75)
