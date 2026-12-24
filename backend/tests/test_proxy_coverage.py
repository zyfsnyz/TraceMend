import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import Response

pytest_plugins = ["upstream_fixtures"]


@pytest.fixture
def extended_upstream():
    app = FastAPI()
    seen = []

    @app.post("/v1/responses")
    async def responses(body: dict):
        seen.append(("responses", body))
        return {
            "id": "resp-1",
            "object": "response",
            "model": body.get("model", "resp-model"),
            "output_text": "Responses 回答",
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "Responses 回答"}]}
            ],
            "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
        }

    @app.post("/v1/embeddings")
    async def embeddings(body: dict):
        seen.append(("embeddings", body))
        return {
            "object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
            "model": body.get("model"),
            "usage": {"prompt_tokens": 4, "total_tokens": 4},
        }

    @app.get("/v1/models")
    async def models():
        seen.append(("models", {}))
        return {"object": "list", "data": [{"id": "demo-model", "object": "model"}]}

    @app.post("/mcp")
    async def mcp(body: dict):
        event = json.dumps(
            {"jsonrpc": "2.0", "id": body.get("id"), "result": {"tools": [{"name": "天气"}]}},
            ensure_ascii=False,
        )
        return Response(
            content=f"event: message\ndata: {event}\n\n".encode(),
            media_type="text/event-stream",
        )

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
        yield SimpleNamespace(
            base=f"http://127.0.0.1:{port}/v1", mcp=f"http://127.0.0.1:{port}/mcp", seen=seen
        )
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.asyncio
async def test_proxy_supports_responses_embeddings_and_models(client, extended_upstream):
    headers = {"X-Upstream-Base": extended_upstream.base}
    response = await client.post(
        "/v1/responses",
        json={"model": "resp-model", "input": "你好"},
        headers={**headers, "X-AgentTrace-Id": "responses-trace"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["output_text"] == "Responses 回答"
    detail = (await client.get("/api/traces/responses-trace")).json()
    assert detail["trace"]["status"] == "completed"
    assert detail["trace"]["total_tokens"] == 18
    llm = next(s for s in detail["spans"] if s["kind"] == "llm")
    assert "Responses 回答" in llm["content"]

    emb = await client.post(
        "/v1/embeddings",
        json={"model": "embed-model", "input": "文本向量"},
        headers={**headers, "X-AgentTrace-Id": "embeddings-trace"},
    )
    assert emb.status_code == 200
    assert emb.json()["data"][0]["embedding"] == [0.1, 0.2]
    emb_detail = (await client.get("/api/traces/embeddings-trace")).json()
    assert emb_detail["trace"]["total_tokens"] == 4

    models = await client.get("/v1/models", headers={**headers, "X-AgentTrace-Id": "models-trace"})
    assert models.status_code == 200
    assert models.json()["data"][0]["id"] == "demo-model"
    model_trace = (await client.get("/api/traces/models-trace")).json()
    assert model_trace["trace"]["status"] == "completed"


@pytest.mark.asyncio
async def test_mcp_streamable_http_sse_response_is_forwarded_and_audited(client, extended_upstream):
    response = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 9, "method": "tools/list"},
        headers={"X-MCP-Upstream": extended_upstream.mcp, "X-AgentTrace-Id": "mcp-sse-audit"},
    )
    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    assert "天气" in response.text
    detail = (await client.get("/api/traces/mcp-sse-audit")).json()
    assert detail["trace"]["status"] == "completed"
    assert any(
        isinstance(s["output"], dict)
        and "天气" in json.dumps(s["output"].get("result"), ensure_ascii=False)
        for s in detail["spans"]
    )


@pytest.fixture
def bare_sse_upstream():
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def stream():
        lines = [
            'data: {"choices":[{"index":0,"delta":{"content":"没有 usage 的流式回答，'
            '需要估算 token"}}]}\n\n',
            "data: [DONE]\n\n",
        ]
        return Response(content="".join(lines).encode(), media_type="text/event-stream")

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
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.asyncio
async def test_stream_without_include_usage_estimates_tokens_for_budget(client, bare_sse_upstream):
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "demo-model",
            "stream": True,
            "messages": [
                {"role": "user", "content": "请用较长的一段中文回答关于天气与行程规划的问题"}
            ],
        },
        headers={"X-Upstream-Base": bare_sse_upstream, "X-AgentTrace-Id": "stream-no-usage-tokens"},
    )
    assert response.status_code == 200
    detail = (await client.get("/api/traces/stream-no-usage-tokens")).json()
    llm = next(s for s in detail["spans"] if s["kind"] == "llm")
    assert llm["total_tokens"] > 0
    assert llm["prompt_tokens"] > 0
    assert llm["completion_tokens"] > 0
    assert llm["metadata"].get("usage_estimated") is True
