import asyncio
import gzip
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import uvicorn
from factories import trace_payload
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

pytest_plugins = ["upstream_fixtures"]


def test_replay_tool_comparison_ignores_volatile_call_ids():
    """Same function and parsed arguments match even when the model emits new call IDs."""
    from app import replay as replay_module

    original = {
        "role": "assistant",
        "content": "查询天气",
        "tool_calls": [
            {
                "id": "call-original-1",
                "type": "function",
                "function": {"name": "weather", "arguments": '{"city": "北京"}'},
            }
        ],
    }
    replayed = {
        "role": "assistant",
        "content": "查询天气",
        "tool_calls": [
            {
                "id": "call-brand-new-99",
                "type": "function",
                "function": {"name": "weather", "arguments": '{"city": "北京"}'},
            }
        ],
    }

    def fake_output(source):
        return {"choices": [{"message": source}]}

    source = replay_module.comparison_source(
        {"content": "查询天气", "reasoning": "", "output": fake_output(original)}
    )
    result = replay_module.build_comparison(source, fake_output(replayed), "completed")
    assert result["tool_calls_equal"] is True
    assert result["status"] == "same"

    changed = {
        **replayed,
        "tool_calls": [{"function": {"name": "weather", "arguments": '{"city":"上海"}'}}],
    }
    different = replay_module.build_comparison(source, fake_output(changed), "completed")
    assert different["tool_calls_equal"] is False
    assert different["status"] == "different"


@pytest.fixture
def weird_upstream():
    application = FastAPI()

    @application.post("/v1/chat/completions")
    async def completions():
        return {
            "id": "weird",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "分段一"},
                            {"type": "text", "text": "分段二"},
                        ],
                        "reasoning_content": {"summary": "结构化推理"},
                        "tool_calls": None,
                    },
                }
            ],
            "usage": {"prompt_tokens": None, "completion_tokens": "7", "total_tokens": None},
        }

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(application, log_level="error", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.01)
    try:
        yield SimpleNamespace(base_url=f"http://127.0.0.1:{port}/v1")
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.asyncio
async def test_weird_upstream_types_still_persist_and_return_response(client, weird_upstream):
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "weird-model", "messages": [{"role": "user", "content": "分段内容呢"}]},
        headers={"X-Upstream-Base": weird_upstream.base_url, "X-AgentTrace-Id": "weird-nonstream"},
    )
    assert response.status_code == 200
    detail = await client.get("/api/traces/weird-nonstream")
    assert detail.status_code == 200
    body = detail.json()
    assert body["trace"]["status"] == "completed"
    llm = next(span for span in body["spans"] if span["kind"] == "llm")
    assert "分段一" in llm["content"] and "分段二" in llm["content"]
    assert isinstance(llm["reasoning"], str) and "结构化推理" in llm["reasoning"]
    for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
        assert isinstance(llm[field], int) and llm[field] >= 0
        assert isinstance(body["trace"][field], int) and body["trace"][field] >= 0


@pytest.mark.asyncio
async def test_audit_persistence_failure_never_breaks_proxy_response(
    client, openai_upstream, monkeypatch
):
    from app import proxy

    def broken_persist(*args, **kwargs):
        raise RuntimeError("simulated audit storage failure")

    monkeypatch.setattr(proxy, "persist_openai_trace", broken_persist)
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "demo-model", "messages": [{"role": "user", "content": "你好"}]},
        headers={"X-Upstream-Base": openai_upstream.base_url, "X-AgentTrace-Id": "persist-broken"},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"]


@pytest.mark.asyncio
async def test_compressed_sse_is_audited_decoded_and_delivered_cleanly(client):

    app = FastAPI()
    sse = (
        'data: {"choices":[{"index":0,"delta":{"content":"压缩流片段"}}]}\n\ndata: [DONE]\n\n'
    ).encode()

    @app.post("/v1/chat/completions")
    async def stream():
        return StreamingResponse(
            iter([gzip.compress(sse)]),
            media_type="text/event-stream",
            headers={"Content-Encoding": "gzip"},
        )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.time() + 10
    for _ in range(1000):
        if server.started or time.time() >= deadline:
            break
        await asyncio.sleep(0.01)
    try:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "gzip-sse",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={
                "X-Upstream-Base": f"http://127.0.0.1:{port}/v1",
                "X-AgentTrace-Id": "gzip-sse-trace",
            },
        )
        assert response.status_code == 200
        assert "压缩流片段" in response.text
        detail = (await client.get("/api/traces/gzip-sse-trace")).json()
        assert detail["trace"]["status"] == "completed"
        llm = next(span for span in detail["spans"] if span["kind"] == "llm")
        assert "压缩流片段" in llm["content"]
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.asyncio
async def test_stale_running_replay_recovers_and_same_key_can_retry(
    client, application, openai_upstream
):
    from app.models import ReplayReservation, Trace
    from app.replay import recover_replay_reservations

    payload = trace_payload("source-zombie")
    for index, span in enumerate(payload["spans"]):
        span["id"] = f"source-zombie-span-{index}"
    payload["spans"][1]["parent_span_id"] = payload["spans"][0]["id"]
    payload["spans"][1]["output"] = {
        "choices": [{"message": {"role": "assistant", "content": "原始"}}]
    }
    assert (await client.post("/api/traces/ingest", json=payload)).status_code == 200

    key = str(uuid4())
    old = datetime.now(UTC) - timedelta(hours=2)
    sf = application.state.session_factory
    from app.replay import request_fingerprint
    from app.schemas import ReplayRequest

    expected_fp = request_fingerprint(
        "source-zombie",
        payload["spans"][1]["id"],
        ReplayRequest(confirm=True),
    )
    with sf() as session:
        session.add_all(
            [
                ReplayReservation(
                    idempotency_key=key,
                    request_fingerprint=expected_fp,
                    source_trace_id="source-zombie",
                    source_span_id=payload["spans"][1]["id"],
                    status="running",
                    created_at=old,
                    updated_at=old,
                ),
                Trace(
                    id=key,
                    parent_id="source-zombie",
                    name="LLM 单 Span 重放",
                    source="replay",
                    status="running",
                    started_at=old,
                ),
            ]
        )
        session.commit()

    recovered = recover_replay_reservations(sf, lease_seconds=1800)
    assert recovered == 1
    with sf() as session:
        reservation = session.get(ReplayReservation, key)
        trace = session.get(Trace, key)
        assert reservation.status == "failed"
        assert trace.status == "failed"

    # The interrupted reservation has no committed snapshot: the same key + same
    # request can execute once more instead of returning 409 forever.
    response = await client.post(
        f"/api/traces/source-zombie/spans/{payload['spans'][1]['id']}/replay",
        json={"confirm": True},
        headers={"Idempotency-Key": key},
    )
    assert response.status_code == 201, response.text
    assert response.json()["replay_trace"]["status"] in {"completed", "failed"}

    # A fresh running reservation within its lease is not recovered prematurely.
    key2 = str(uuid4())
    with sf() as session:
        session.add(
            ReplayReservation(
                idempotency_key=key2,
                request_fingerprint="fresh",
                source_trace_id="source-zombie",
                source_span_id=payload["spans"][1]["id"],
                status="running",
            )
        )
        session.commit()
    assert recover_replay_reservations(sf, lease_seconds=1800) == 0

    # Startup recovery expires all running reservations left by the dead process.
    assert recover_replay_reservations(sf, lease_seconds=0) >= 1
    with sf() as session:
        assert session.get(ReplayReservation, key2).status == "failed"
