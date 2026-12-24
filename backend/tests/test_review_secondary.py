import json
import socket
import threading
import time
from copy import deepcopy

import pytest
import uvicorn
from factories import trace_payload
from fastapi import FastAPI, Request

pytest_plugins = ["upstream_fixtures"]


def unique_payload(trace_id: str):
    payload = deepcopy(trace_payload(trace_id))
    for span in payload["spans"]:
        span["id"] = f"{trace_id}-{span['id']}"
        if span.get("parent_span_id"):
            span["parent_span_id"] = f"{trace_id}-{span['parent_span_id']}"
    return payload


@pytest.fixture
def mcp_http_upstream():
    app = FastAPI()
    received = []

    @app.post("/mcp")
    async def mcp(request: Request):
        body = await request.json()
        received.append(body)
        return {
            "jsonrpc": "2.0",
            "id": body.get("id", 1),
            "result": {"content": [{"type": "text", "text": "ok"}]},
        }

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.01)
    try:
        yield SimpleNamespaceMCP(f"http://127.0.0.1:{port}/mcp", received)
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class SimpleNamespaceMCP:
    def __init__(self, url, received):
        self.url = url
        self.received = received


@pytest.mark.asyncio
async def test_ingest_normalizes_timezone_offsets_to_utc(client):
    payload = unique_payload("tz-offset")
    payload["trace"]["started_at"] = "2026-12-24T10:00:00+08:00"
    payload["trace"]["ended_at"] = "2026-12-24T10:00:02+08:00"
    response = await client.post("/api/traces/ingest", json=payload)
    assert response.status_code == 200
    trace = (await client.get("/api/traces/tz-offset")).json()["trace"]
    assert trace["started_at"] == "2026-12-24T02:00:00Z"
    assert trace["ended_at"] == "2026-12-24T02:00:02Z"
    assert trace["duration_ms"] == 2000


@pytest.mark.asyncio
async def test_error_filter_covers_error_and_failed_and_search_matches_trace_id(client):
    failed = unique_payload("failed-only")
    failed["trace"]["status"] = "failed"
    errored = unique_payload("explicit-error")
    errored["trace"]["status"] = "error"
    done = unique_payload("done-only")
    for item in (failed, errored, done):
        assert (await client.post("/api/traces/ingest", json=item)).status_code == 200

    filtered = (await client.get("/api/traces", params={"status": "error"})).json()
    assert {item["id"] for item in filtered["items"]} == {"failed-only", "explicit-error"}

    by_id = (await client.get("/api/traces", params={"q": "failed-only"})).json()
    assert [item["id"] for item in by_id["items"]] == ["failed-only"]


@pytest.mark.asyncio
async def test_cross_trace_span_id_collision_is_namespaced_and_stable(client):
    first = unique_payload("owner-a")
    first["spans"] = [
        {"id": "shared-span", "sequence": 0, "kind": "user", "name": "A 的用户", "content": "A"}
    ]
    assert (await client.post("/api/traces/ingest", json=first)).status_code == 200

    second = {
        "trace": {"id": "owner-b", "name": "B", "source": "pytest"},
        "spans": [
            {
                "id": "shared-span",
                "sequence": 0,
                "kind": "user",
                "name": "B 的用户",
                "content": "B",
            },
            {
                "id": "child-b",
                "parent_span_id": "shared-span",
                "sequence": 1,
                "kind": "llm",
                "name": "B 的回答",
            },
        ],
    }
    response = await client.post("/api/traces/ingest", json=second)
    assert response.status_code == 200, response.text
    detail_b = (await client.get("/api/traces/owner-b")).json()
    assert len(detail_b["spans"]) == 2
    ids_b = {span["id"] for span in detail_b["spans"]}
    assert "shared-span" not in ids_b
    assert detail_b["spans"][1]["parent_span_id"] == detail_b["spans"][0]["id"]

    # Re-ingesting owner-b updates its aliased spans rather than duplicating them.
    second["spans"][0]["content"] = "B 更新"
    assert (await client.post("/api/traces/ingest", json=second)).status_code == 200
    again_b = (await client.get("/api/traces/owner-b")).json()
    assert len(again_b["spans"]) == 2
    assert again_b["spans"][0]["content"] == "B 更新"
    detail_a = (await client.get("/api/traces/owner-a")).json()
    assert detail_a["spans"][0]["content"] == "A"
    assert detail_a["spans"][0]["name"] == "A 的用户"


@pytest.mark.asyncio
async def test_trace_id_containing_slash_can_be_read_and_deleted(client):
    payload = unique_payload("team/run-42")
    assert (await client.post("/api/traces/ingest", json=payload)).status_code == 200
    response = await client.get("/api/traces/team%2Frun-42")
    assert response.status_code == 200
    assert response.json()["trace"]["id"] == "team/run-42"
    deleted = await client.request("DELETE", "/api/traces/team%2Frun-42")
    assert deleted.status_code == 204


@pytest.mark.asyncio
async def test_mcp_proxy_reuses_trace_with_null_started_at(client, mcp_http_upstream):
    assert (
        await client.post(
            "/api/traces/ingest",
            json={"trace": {"id": "mcp-null-start", "name": "空时间"}, "spans": []},
        )
    ).status_code == 200
    response = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
        headers={"X-MCP-Upstream": mcp_http_upstream.url, "X-AgentTrace-Id": "mcp-null-start"},
    )
    assert response.status_code == 200, response.text
    detail = await client.get("/api/traces/mcp-null-start")
    assert detail.status_code == 200
    assert detail.json()["trace"]["started_at"] is not None


@pytest.mark.asyncio
async def test_malformed_explicit_upstream_base_returns_gateway_error_not_500(client):
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": []},
        headers={"X-Upstream-Base": "http://[::1"},
    )
    assert 400 <= response.status_code < 500 or response.status_code == 502
    assert response.status_code != 500


@pytest.mark.asyncio
async def test_proxy_on_existing_ingest_trace_preserves_name_and_source(client, openai_upstream):
    payload = unique_payload("existing-custom-trace")
    payload["trace"]["name"] = "用户自定义名称"
    payload["trace"]["source"] = "custom-agent"
    assert (await client.post("/api/traces/ingest", json=payload)).status_code == 200

    response = await client.post(
        "/v1/chat/completions",
        json={"model": "demo-model", "messages": [{"role": "user", "content": "追加"}]},
        headers={
            "X-Upstream-Base": openai_upstream.base_url,
            "X-AgentTrace-Id": "existing-custom-trace",
        },
    )
    assert response.status_code == 200
    trace = (await client.get("/api/traces/existing-custom-trace")).json()["trace"]
    assert trace["name"] == "用户自定义名称"
    assert trace["source"] == "custom-agent"


@pytest.mark.asyncio
async def test_llm_check_writeback_drops_missing_span_ids(client, application):
    from app.api import store_llm_check_results

    payload = unique_payload("llm-rewrite")
    assert (await client.post("/api/traces/ingest", json=payload)).status_code == 200
    result = store_llm_check_results(
        application.state.session_factory,
        "llm-rewrite",
        "check-model",
        [
            {
                "span_id": "span-that-was-deleted-during-check",
                "rule_code": "llm_review",
                "severity": "medium",
                "category": "复核",
                "title": "需复核",
                "explanation": "原 Span 已被新一次写入替换",
                "evidence": {},
            }
        ],
    )
    assert result["llm_finding_count"] == 1
    detail = (await client.get("/api/traces/llm-rewrite")).json()
    assert detail["findings"][-1]["span_id"] is None or any(
        finding["span_id"] is None for finding in detail["findings"]
    )


@pytest.mark.asyncio
async def test_list_returns_summary_and_risk_severities_without_payloads(client):
    payload = unique_payload("summary-trace")
    payload["trace"]["input"] = {"huge": "x" * 50_000}
    payload["spans"].append(
        {
            "id": "summary-risk-span",
            "sequence": 9,
            "kind": "tool",
            "status": "error",
            "tool_name": "broken",
            "error": "boom",
        }
    )
    assert (await client.post("/api/traces/ingest", json=payload)).status_code == 200
    item = (await client.get("/api/traces")).json()["items"][0]
    assert item["span_count"] == 3
    assert item["risk_count"] >= 1
    assert "high" in item["risk_severities"] or "critical" in item["risk_severities"]
    assert len(json.dumps(item)) < 10_000


@pytest.mark.asyncio
async def test_budget_check_runs_via_run_db(client, application, monkeypatch):
    from app import proxy

    application.state.settings.gateway_daily_token_budget = 10**9
    seen = []
    original_run_db = proxy.run_db

    async def tracking_run_db(func, *args, **kwargs):
        seen.append(func)
        return await original_run_db(func, *args, **kwargs)

    monkeypatch.setattr(proxy, "run_db", tracking_run_db)
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": []},
        headers={"X-Upstream-Base": "http://127.0.0.1:1/v1"},
    )
    # Explicit X-Upstream-Base skips budget; issue a default-route request too.
    assert response.status_code >= 400
    seen.clear()
    await client.post("/v1/chat/completions", json={"model": "demo", "messages": []})
    assert proxy.daily_token_usage in seen


@pytest.mark.asyncio
async def test_health_version_matches_app_version(client, application):
    body = (await client.get("/api/health")).json()
    assert body["version"] == application.version == "0.2.0"
