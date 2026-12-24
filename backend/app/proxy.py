import hashlib
import json
import logging
import math
from contextlib import suppress
from copy import deepcopy
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .async_db import run_db
from .audit import (
    begin_write_transaction,
    ensure_trace_id_not_running_replay,
    ensure_trace_not_running_replay,
    make_span,
)
from .gateway import gateway_metadata, load_candidates
from .models import ReplayReservation, Trace
from .rules import run_rules
from .schemas import SpanIn
from .usage import daily_token_usage

logger = logging.getLogger(__name__)
MAX_TRACE_SPANS = 5000


class ReplayOwnershipLostError(RuntimeError):
    """Raised when a replay reservation was reclaimed by another execution."""


router = APIRouter()
HOP_BY_HOP = {
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def forward_request_headers(request: Request) -> dict[str, str]:
    excluded = HOP_BY_HOP | {"x-upstream-base", "x-agenttrace-id", "x-admin-key"}
    return {key: value for key, value in request.headers.items() if key.lower() not in excluded}


async def request_json_object(request: Request) -> dict:
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail="请求体不是有效的 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")
    return payload


def forward_response_headers(
    headers: httpx.Headers, trace_id: str, *, decoded: bool = False
) -> dict[str, str]:
    excluded = HOP_BY_HOP | ({"content-encoding"} if decoded else set())
    result = {key: value for key, value in headers.items() if key.lower() not in excluded}
    result["X-AgentTrace-Id"] = trace_id
    return result


def safe_text(value: object) -> str:
    """Normalize provider text/multimodal/reasoning payloads for Text columns."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [
            segment["text"]
            for segment in value
            if isinstance(segment, dict) and isinstance(segment.get("text"), str)
        ]
        if parts:
            return "".join(parts)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def safe_token(value: object) -> int:
    """Return a finite, non-negative integer token count for provider usage."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value)) if math.isfinite(value) else 0
    if isinstance(value, str):
        try:
            return max(0, int(value.strip()))
        except ValueError:
            return 0
    return 0


def safe_label(value: object, default: str) -> str:
    return value if isinstance(value, str) and value else default


def parse_arguments(arguments) -> tuple[object, bool]:
    if not isinstance(arguments, str):
        return arguments, True
    try:
        return json.loads(arguments), True
    except json.JSONDecodeError:
        return arguments, False


def estimated_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 3) // 4 if text else 0


def persist_openai_trace(
    session_factory,
    trace_id: str,
    payload: dict,
    output: object,
    status: str,
    started_at: datetime,
    ended_at: datetime,
    error=None,
    gateway: dict | None = None,
    replay: dict | None = None,
    upstream_status: int | None = None,
    estimate_usage: bool = False,
    replay_owner_token: str | None = None,
) -> None:
    invocation_id = uuid4().hex
    span_prefix = f"{trace_id}-{invocation_id}"
    usage = output.get("usage", {}) if isinstance(output, dict) else {}
    if not isinstance(usage, dict):
        usage = {}
    message = {}
    if isinstance(output, dict):
        try:
            candidate = output["choices"][0]["message"]
            message = candidate if isinstance(candidate, dict) else {}
        except (KeyError, IndexError, TypeError):
            message = {}
        if not message and isinstance(output.get("output"), list):
            text_parts: list[str] = []
            response_tool_calls: list[dict] = []
            for entry in output["output"]:
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") == "message" and isinstance(entry.get("content"), list):
                    text_parts.extend(
                        part["text"]
                        for part in entry["content"]
                        if isinstance(part, dict) and isinstance(part.get("text"), str)
                    )
                elif entry.get("type") == "function_call" and isinstance(entry.get("name"), str):
                    raw_args = entry.get("arguments")
                    response_tool_calls.append(
                        {
                            "id": entry.get("call_id") or entry.get("id"),
                            "type": "function",
                            "function": {
                                "name": entry["name"],
                                "arguments": raw_args
                                if isinstance(raw_args, str)
                                else json.dumps(raw_args or {}, ensure_ascii=False),
                            },
                        }
                    )
            message = {
                "role": "assistant",
                "content": "".join(text_parts),
                "tool_calls": response_tool_calls,
            }
    spans = []
    messages: list = []
    raw_messages = payload.get("messages", [])
    if replay is None and isinstance(raw_messages, list):
        messages = list(raw_messages)
    if not messages and replay is None and isinstance(payload.get("input"), (str, list)):
        if isinstance(payload["input"], str):
            messages = [{"role": "user", "content": payload["input"]}]
        else:
            messages = [
                item
                for item in payload["input"]
                if isinstance(item, dict) and isinstance(item.get("role"), str)
            ]
    message_spans = []
    for message_index, item in enumerate(messages):
        if not isinstance(item, dict):
            continue
        role = item.get("role", "user")
        if not isinstance(role, str):
            role = "user"
        kind = {"user": "user", "system": "system", "tool": "tool_result"}.get(role, "user")
        message_spans.append(
            SpanIn(
                id=f"{span_prefix}-message-{message_index}",
                sequence=message_index,
                kind=kind,
                name=f"{role} 消息",
                content=safe_text(item.get("content")),
                input=item,
                tool_name=item.get("name"),
                tool_result=item.get("content") if role == "tool" else None,
            )
        )
    spans.extend(message_spans)
    prompt_tokens = safe_token(
        usage.get("prompt_tokens")
        if usage.get("prompt_tokens") is not None
        else usage.get("input_tokens")
    )
    sequence = len(messages)
    completion_tokens = safe_token(
        usage.get("completion_tokens")
        if usage.get("completion_tokens") is not None
        else usage.get("output_tokens")
    )
    total_tokens = safe_token(usage.get("total_tokens")) or (prompt_tokens + completion_tokens)
    usage_estimated = False
    if estimate_usage and not usage and status == "completed":
        prompt_tokens = estimated_tokens(json.dumps(messages, ensure_ascii=False, default=str))
        completion_tokens = estimated_tokens(
            safe_text(message.get("content"))
            + safe_text(message.get("reasoning_content") or message.get("reasoning"))
        )
        total_tokens = prompt_tokens + completion_tokens
        usage_estimated = True
    is_new_trace = False
    llm_id = f"{span_prefix}-llm"
    spans.append(
        SpanIn(
            id=llm_id,
            sequence=sequence,
            kind="llm",
            name="重放模型响应" if replay is not None else "模型响应",
            status=status,
            started_at=started_at,
            ended_at=ended_at,
            input=payload,
            output=output,
            content=safe_text(message.get("content"))
            or safe_text(message.get("output_text"))
            or safe_text(output.get("output_text") if isinstance(output, dict) else None),
            reasoning=safe_text(message.get("reasoning_content") or message.get("reasoning")),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            error=error,
            metadata={
                "invocation_id": invocation_id,
                **({"usage_estimated": True} if usage_estimated else {}),
                "upstream_status": (
                    upstream_status
                    if upstream_status is not None
                    else 200
                    if status == "completed"
                    else (error or {}).get("status_code")
                    if isinstance(error, dict)
                    else None
                ),
                **(
                    {"requested_model": gateway.get("requested_model")}
                    if gateway is not None
                    else {}
                ),
            },
        )
    )
    sequence += 1
    schemas = {}
    tools = payload.get("tools", [])
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(tool.get("function"), dict):
                continue
            function = tool["function"]
            schemas[function.get("name")] = function.get("parameters", {})
    tool_calls = message.get("tool_calls", [])
    if not isinstance(tool_calls, list) or replay is not None:
        tool_calls = []
    for call in tool_calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            continue
        function = call["function"]
        arguments, _ = parse_arguments(function.get("arguments"))
        spans.append(
            SpanIn(
                id=f"{span_prefix}-tool-{sequence}",
                parent_span_id=llm_id,
                sequence=sequence,
                kind="tool",
                name=safe_label(function.get("name"), "工具调用"),
                tool_name=safe_label(function.get("name"), "工具调用"),
                tool_arguments=arguments,
                metadata={"tool_schema": schemas.get(function.get("name"), {})},
            )
        )
        sequence += 1
    prefix_hashes: list[str] = []
    digest = hashlib.sha256(b"tracemend-prefix-v1").digest()
    for item in messages:
        digest = hashlib.sha256(
            digest
            + json.dumps(item, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).digest()
        prefix_hashes.append(digest.hex())
    message_ids = {span.id for span in message_spans}
    with session_factory() as session:
        if replay is None:
            ensure_trace_not_running_replay(session, trace_id)
        else:
            begin_write_transaction(session)
            if replay_owner_token is not None:
                reservation = session.get(ReplayReservation, trace_id)
                if (
                    reservation is None
                    or reservation.status != "running"
                    or reservation.owner_token != replay_owner_token
                ):
                    raise ReplayOwnershipLostError("重放预留已被其他执行接管")
        trace = session.get(Trace, trace_id)
        if trace is None:
            trace = Trace(
                id=trace_id,
                parent_id=(replay or {}).get("parent_id"),
                name=(replay or {}).get("name", "OpenAI 对话代理"),
                source=(replay or {}).get("source", "openai-proxy"),
                status="completed",
                started_at=started_at,
                tags=deepcopy((replay or {}).get("tags", [])),
                metadata_json=deepcopy((replay or {}).get("metadata", {})),
            )
            is_new_trace = True
            session.add(trace)
            session.flush()

        checkpoint = prefix_hashes
        if message_spans:
            stored = (trace.metadata_json or {}).get("_proxy_message_hashes") or []
            prior_hashes = (
                [value for value in stored if isinstance(value, str)]
                if isinstance(stored, list)
                else []
            )
            prefix_len = 0
            while (
                prefix_len < len(prior_hashes)
                and prefix_len < len(prefix_hashes)
                and prior_hashes[prefix_len] == prefix_hashes[prefix_len]
            ):
                prefix_len += 1
            keep_ids = {span.id for span in message_spans[prefix_len:]}
            spans = [span for span in spans if span.id not in message_ids or span.id in keep_ids]
            if len(prefix_hashes) < len(prior_hashes) and prefix_len == len(prefix_hashes):
                checkpoint = prior_hashes

        previous_failed = replay is None and (
            trace.status in {"failed", "error"}
            or any(
                span.status in {"failed", "error"} or span.error is not None for span in trace.spans
            )
        )
        next_sequence = max((span.sequence for span in trace.spans), default=-1) + 1
        max_new_spans = max(0, MAX_TRACE_SPANS - len(trace.spans))
        if max_new_spans and len(spans) > max_new_spans:
            non_llm = [span for span in spans if span.kind != "llm"]
            llm_items = [span for span in spans if span.kind == "llm"]
            keep_messages = max(0, max_new_spans - len(llm_items))
            spans = non_llm[-keep_messages:] if keep_messages else []
            spans.extend(llm_items)
            spans = spans[:max_new_spans]
        elif max_new_spans == 0:
            spans = []
        for data in sorted(spans, key=lambda item: item.sequence):
            span = make_span(data, trace.id)
            span.sequence += next_sequence
            trace.spans.append(span)

        if replay is None and (is_new_trace or trace.source == "openai-proxy"):
            trace.name = "OpenAI 对话代理"
            trace.source = "openai-proxy"
        trace.status = "failed" if previous_failed or status == "failed" else status
        trace.model = payload.get("model") if isinstance(payload.get("model"), str) else None
        trace.input = payload
        trace.output = output
        trace.prompt_tokens = (trace.prompt_tokens or 0) + prompt_tokens
        trace.completion_tokens = (trace.completion_tokens or 0) + completion_tokens
        trace.total_tokens = (trace.total_tokens or 0) + total_tokens
        trace.error = error if error is not None else trace.error
        if replay is None and messages:
            trace.metadata_json = {
                **(trace.metadata_json or {}),
                "_proxy_message_hashes": checkpoint,
            }
        if replay is not None and replay.get("metadata"):
            metadata_updates = deepcopy(replay["metadata"])
            existing_replay = (trace.metadata_json or {}).get("replay", {})
            if isinstance(existing_replay, dict) and isinstance(
                metadata_updates.get("replay"), dict
            ):
                metadata_updates["replay"] = {
                    **existing_replay,
                    **metadata_updates["replay"],
                }
            trace.metadata_json = {**(trace.metadata_json or {}), **metadata_updates}
        if gateway is not None:
            previous_gateway = (trace.metadata_json or {}).get("gateway", {})
            previous_cost = (
                previous_gateway.get("cost_usd", 0) if isinstance(previous_gateway, dict) else 0
            )
            if not isinstance(previous_cost, (int, float)) or isinstance(previous_cost, bool):
                previous_cost = 0
            current_cost = gateway.get("cost_usd", 0)
            gateway = {
                **gateway,
                "last_cost_usd": current_cost,
                "cost_usd": round(previous_cost + current_cost, 10),
            }
            trace.metadata_json = {**(trace.metadata_json or {}), "gateway": gateway}

        trace_started = trace.started_at or started_at
        if trace_started.tzinfo is None:
            trace_started = trace_started.replace(tzinfo=UTC)
        trace.started_at = min(trace_started, started_at)
        previous_ended = trace.ended_at
        if previous_ended is not None and previous_ended.tzinfo is None:
            previous_ended = previous_ended.replace(tzinfo=UTC)
        trace.ended_at = max(previous_ended, ended_at) if previous_ended else ended_at
        trace.duration_ms = (trace.ended_at - trace.started_at).total_seconds() * 1000
        session.flush()
        run_rules(session, trace)
        session.commit()


def persist_proxy_safely(*args, **kwargs) -> None:
    """Audit persistence is best-effort and must never replace a model response."""
    try:
        persist_openai_trace(*args, **kwargs)
    except Exception:
        logger.exception("TraceMend audit persistence failed; preserving proxy response")


class SSEAccumulator:
    def __init__(self):
        self.buffer = b""
        self.data_lines: list[bytes] = []
        self.content = ""
        self.reasoning = ""
        self.tool_calls: dict[int, dict] = {}
        self.usage = {}
        self.done = False
        self.error = None

    def feed(self, chunk: bytes) -> None:
        self.buffer += chunk
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            line = line.rstrip(b"\r")
            if not line:
                self._event()
            elif line.startswith(b"data:"):
                self.data_lines.append(line[5:].lstrip())

    def finish(self) -> None:
        if self.buffer:
            line, self.buffer = self.buffer, b""
            if line.startswith(b"data:"):
                self.data_lines.append(line[5:].lstrip())
        if self.data_lines:
            self._event()

    def _event(self) -> None:
        if not self.data_lines:
            return
        raw = b"\n".join(self.data_lines)
        self.data_lines = []
        if raw.strip() == b"[DONE]":
            self.done = True
            return
        try:
            event = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(event, dict):
            return
        if event.get("error") is not None and self.error is None:
            # HTTP 200 can still carry an in-band failure event; it is audit
            # evidence, never a successful completion.
            self.error = event["error"]
        if isinstance(event.get("usage"), dict):
            self.usage = event["usage"]
        choices = event.get("choices", [])
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            content = delta.get("content")
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(content, str):
                self.content += content
            if isinstance(reasoning, str):
                self.reasoning += reasoning
            calls = delta.get("tool_calls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if not isinstance(call, dict):
                    continue
                index = call.get("index", 0)
                if not isinstance(index, int) or isinstance(index, bool):
                    continue
                current = self.tool_calls.setdefault(
                    index,
                    {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if isinstance(call.get("id"), str):
                    current["id"] = call["id"] or current["id"]
                if isinstance(call.get("type"), str):
                    current["type"] = call["type"] or current["type"]
                function = call.get("function")
                if not isinstance(function, dict):
                    continue
                if isinstance(function.get("name"), str):
                    current["function"]["name"] += function["name"]
                if isinstance(function.get("arguments"), str):
                    current["function"]["arguments"] += function["arguments"]

    def output(self, payload: dict) -> dict:
        return {
            "object": "chat.completion",
            "model": payload.get("model"),
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": self.content,
                        "reasoning_content": self.reasoning,
                        "tool_calls": [self.tool_calls[index] for index in sorted(self.tool_calls)],
                    },
                }
            ],
            "usage": self.usage,
            "stream": True,
        }


def sse_error_evidence(payload: object) -> dict:
    """Normalize an in-band SSE ``error`` event into audit error evidence."""
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, str) or not message:
        try:
            message = json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError):
            message = str(payload)
    return {"type": "UpstreamSSEError", "message": message, "body": {"error": payload}}


async def relay_sse(
    upstream: httpx.Response,
    client: httpx.AsyncClient,
    session_factory,
    trace_id: str,
    payload: dict,
    started_at: datetime,
    candidate=None,
    settings=None,
    requested_model=None,
    attempts=None,
    circuits=None,
    persist=None,
):
    accumulator = SSEAccumulator()
    error = None
    cancelled = False
    try:
        chunks = (
            upstream.aiter_bytes() if hasattr(upstream, "aiter_bytes") else upstream.aiter_raw()
        )
        async for chunk in chunks:
            accumulator.feed(chunk)
            yield chunk
        accumulator.finish()
    except Exception as exc:
        error = {"type": type(exc).__name__, "message": str(exc)}
    except BaseException as exc:
        cancelled = isinstance(exc, (GeneratorExit, anyio.get_cancelled_exc_class()))
        error = {"type": type(exc).__name__, "message": str(exc)}
        raise
    finally:
        with anyio.CancelScope(shield=True):
            try:
                try:
                    ended_at = datetime.now(UTC)
                    output = accumulator.output(payload)
                    if error is None and accumulator.error is not None:
                        error = sse_error_evidence(accumulator.error)
                    if (
                        candidate is not None
                        and not candidate.explicit
                        and settings is not None
                        and circuits is not None
                    ):
                        completed = error is None and accumulator.done
                        if completed:
                            circuits.record_success(candidate.circuit_key)
                        elif not cancelled:
                            circuits.record_failure(
                                candidate.circuit_key,
                                settings.gateway_failure_threshold,
                                settings.gateway_cooldown_seconds,
                            )
                        if attempts is not None:
                            if completed:
                                outcome = "success"
                            elif cancelled:
                                outcome = "cancelled"
                            else:
                                outcome = "error"
                            attempt = {
                                **attempt_info(candidate),
                                "outcome": outcome,
                                "status_code": upstream.status_code,
                            }
                            if error is not None:
                                attempt["error_type"] = error["type"]
                            attempts.append(attempt)
                    gateway = (
                        gateway_metadata(
                            candidate, settings, requested_model, attempts or [], output
                        )
                        if candidate is not None and not candidate.explicit and settings is not None
                        else None
                    )
                    persist_fn = persist or persist_openai_trace
                    await run_db(
                        persist_fn,
                        session_factory,
                        trace_id,
                        payload,
                        output,
                        "completed" if error is None and accumulator.done else "failed",
                        started_at,
                        ended_at,
                        error,
                        gateway,
                        estimate_usage=not bool(accumulator.usage),
                    )
                finally:
                    await upstream.aclose()
            finally:
                await client.aclose()


async def network_failure_response(
    session_factory,
    trace_id: str,
    payload: dict,
    started_at: datetime,
    exc: httpx.HTTPError,
    gateway: dict | None = None,
) -> JSONResponse:
    error = {"type": type(exc).__name__, "message": str(exc)}
    await run_db(
        persist_proxy_safely,
        session_factory,
        trace_id,
        payload,
        None,
        "failed",
        started_at,
        datetime.now(UTC),
        error,
        gateway,
    )
    return JSONResponse(
        status_code=502,
        content={"detail": "上游网络错误"},
        headers={"X-AgentTrace-Id": trace_id},
    )


def retryable_upstream(status_code: int) -> bool:
    return status_code in {408, 425, 429} or status_code >= 500


async def close_attempt_resources(upstream, client, *, suppress_errors: bool = False):
    """Close an attempt even during cancellation; optionally preserve the original error."""
    with anyio.CancelScope(shield=True):
        try:
            if upstream is not None:
                if suppress_errors:
                    with suppress(Exception):
                        await upstream.aclose()
                else:
                    await upstream.aclose()
        finally:
            if suppress_errors:
                with suppress(Exception):
                    await client.aclose()
            else:
                await client.aclose()


def is_client_credential_header(name: str) -> bool:
    normalized = name.lower().replace("_", "-")
    markers = (
        "authorization",
        "api-key",
        "apikey",
        "token",
        "secret",
        "credential",
        "signature",
        "cookie",
    )
    return any(marker in normalized for marker in markers)


def strip_client_credentials(headers: dict[str, str]) -> None:
    for key in list(headers):
        if is_client_credential_header(key):
            headers.pop(key)


def candidate_headers(
    request: Request, candidate, settings, *, forward_client_authorization: bool = True
) -> dict[str, str]:
    headers = forward_request_headers(request)
    if not forward_client_authorization:
        strip_client_credentials(headers)
    authorization = next(
        (value for key, value in headers.items() if key.lower() == "authorization"),
        None,
    )
    use_default_key = not getattr(candidate, "explicit", False) and (
        authorization is None or authorization == "Bearer agenttrace"
    )
    if candidate.api_key and (candidate.route is not None or use_default_key):
        strip_client_credentials(headers)
        headers["Authorization"] = f"Bearer {candidate.api_key}"
    headers.setdefault("Content-Type", "application/json")
    return headers


def attempt_info(candidate) -> dict:
    return {
        "route_id": candidate.route.id if candidate.route else None,
        "route_name": candidate.route.name if candidate.route else "默认上游",
        "target_model": candidate.target_model,
    }


def response_json(content: bytes) -> object:
    try:
        return json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"content": content.decode(errors="replace")}


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    payload = await request_json_object(request)
    trace_id = request.headers.get("X-AgentTrace-Id", str(uuid4()))
    started_at = datetime.now(UTC)
    settings = request.app.state.settings
    session_factory = request.app.state.session_factory
    await run_db(ensure_trace_id_not_running_replay, session_factory, trace_id)
    budget = settings.gateway_daily_token_budget
    explicit_upstream = request.headers.get("X-Upstream-Base")
    if explicit_upstream:
        try:
            parsed_explicit = urlsplit(explicit_upstream)
            _ = parsed_explicit.port
        except ValueError:
            raise HTTPException(status_code=502, detail="显式上游地址无效") from None
        if (
            parsed_explicit.scheme not in {"http", "https"}
            or not parsed_explicit.hostname
            or parsed_explicit.username
            or parsed_explicit.password
        ):
            raise HTTPException(status_code=502, detail="显式上游地址无效")
    if (
        not explicit_upstream
        and budget
        and await run_db(daily_token_usage, session_factory) >= budget
    ):
        error = {"type": "DailyTokenBudgetExceeded", "message": "每日 Token 预算已用尽"}
        await run_db(
            persist_proxy_safely,
            session_factory,
            trace_id,
            payload,
            None,
            "failed",
            started_at,
            datetime.now(UTC),
            error,
        )
        return JSONResponse(
            status_code=429,
            content={"detail": "每日 Token 预算已用尽，请调整预算或明日再试"},
            headers={"X-AgentTrace-Id": trace_id},
        )

    requested_model = payload.get("model")
    with session_factory() as session:
        candidates = load_candidates(
            session,
            settings,
            request.app.state.env_path,
            requested_model,
            request.headers.get("X-Upstream-Base"),
        )
    attempts = []
    stream = bool(payload.get("stream"))
    for index, candidate in enumerate(candidates):
        info = attempt_info(candidate)
        if not candidate.explicit and request.app.state.circuits.is_open(candidate.circuit_key):
            attempts.append({**info, "outcome": "circuit_open"})
            continue
        attempt_payload = dict(payload)
        if candidate.target_model:
            attempt_payload["model"] = candidate.target_model
        body = json.dumps(attempt_payload, ensure_ascii=False).encode("utf-8")
        headers = candidate_headers(
            request,
            candidate,
            settings,
            forward_client_authorization=candidate.explicit or index == 0,
        )
        url = f"{candidate.upstream_base.rstrip('/')}/chat/completions"
        client = httpx.AsyncClient(timeout=60)
        upstream = None
        content = b""
        try:
            if stream:
                upstream_request = client.build_request("POST", url, content=body, headers=headers)
                upstream = await client.send(upstream_request, stream=True)
            else:
                upstream = await client.post(url, content=body, headers=headers)
            if not upstream.is_success:
                content = await upstream.aread()
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            await close_attempt_resources(upstream, client, suppress_errors=True)
            if not candidate.explicit:
                request.app.state.circuits.record_failure(
                    candidate.circuit_key,
                    settings.gateway_failure_threshold,
                    settings.gateway_cooldown_seconds,
                )
            has_next = index + 1 < len(candidates)
            attempts.append(
                {
                    **info,
                    "outcome": "retry" if has_next else "error",
                    "error_type": type(exc).__name__,
                }
            )
            if has_next:
                continue
            gateway = (
                None
                if candidate.explicit
                else gateway_metadata(candidate, settings, requested_model, attempts, None)
            )
            return await network_failure_response(
                session_factory,
                trace_id,
                attempt_payload,
                started_at,
                exc,
                gateway,
            )
        except BaseException:
            # Cancellation is not an httpx.HTTPError; never leak the attempt resources.
            await close_attempt_resources(upstream, client, suppress_errors=True)
            raise

        if upstream.is_success:
            if not stream:
                if not candidate.explicit:
                    request.app.state.circuits.record_success(candidate.circuit_key)
                attempts.append({**info, "outcome": "success", "status_code": upstream.status_code})
            if stream:
                response_headers = forward_response_headers(
                    upstream.headers, trace_id, decoded=True
                )
                if candidate.route:
                    response_headers["X-AgentTrace-Route-Id"] = candidate.route.id
                return StreamingResponse(
                    relay_sse(
                        upstream,
                        client,
                        session_factory,
                        trace_id,
                        attempt_payload,
                        started_at,
                        candidate,
                        settings,
                        requested_model,
                        attempts,
                        request.app.state.circuits,
                        persist=persist_proxy_safely,
                    ),
                    status_code=upstream.status_code,
                    headers=response_headers,
                    media_type=upstream.headers.get("content-type"),
                )
            content = upstream.content
            output = response_json(content)
            response_headers = forward_response_headers(upstream.headers, trace_id, decoded=True)
            media_type = upstream.headers.get("content-type")
            status_code = upstream.status_code
            await close_attempt_resources(upstream, client)
            gateway = (
                None
                if candidate.explicit
                else gateway_metadata(candidate, settings, requested_model, attempts, output)
            )
            await run_db(
                persist_proxy_safely,
                session_factory,
                trace_id,
                attempt_payload,
                output,
                "completed",
                started_at,
                datetime.now(UTC),
                gateway=gateway,
            )
            if candidate.route:
                response_headers["X-AgentTrace-Route-Id"] = candidate.route.id
            return Response(
                content=content,
                status_code=status_code,
                headers=response_headers,
                media_type=media_type,
            )

        output = response_json(content)
        status_code = upstream.status_code
        response_headers = forward_response_headers(upstream.headers, trace_id, decoded=True)
        media_type = upstream.headers.get("content-type")
        await close_attempt_resources(upstream, client)
        retryable = retryable_upstream(status_code)
        if retryable and not candidate.explicit:
            request.app.state.circuits.record_failure(
                candidate.circuit_key,
                settings.gateway_failure_threshold,
                settings.gateway_cooldown_seconds,
            )
        has_next = retryable and index + 1 < len(candidates)
        attempts.append(
            {
                **info,
                "outcome": "retry" if has_next else "error",
                "status_code": status_code,
            }
        )
        if has_next:
            continue
        if candidate.route:
            response_headers["X-AgentTrace-Route-Id"] = candidate.route.id
        gateway = (
            None
            if candidate.explicit
            else gateway_metadata(candidate, settings, requested_model, attempts, output)
        )
        await run_db(
            persist_proxy_safely,
            session_factory,
            trace_id,
            attempt_payload,
            output,
            "failed",
            started_at,
            datetime.now(UTC),
            {"status_code": status_code, "body": output},
            gateway,
        )
        return Response(
            content=content,
            status_code=status_code,
            headers=response_headers,
            media_type=media_type,
        )

    candidate = candidates[0]
    error = {"type": "CircuitOpen", "message": "所有匹配路由均处于熔断冷却期"}
    gateway = gateway_metadata(candidate, settings, requested_model, attempts, None)
    await run_db(
        persist_proxy_safely,
        session_factory,
        trace_id,
        payload,
        None,
        "failed",
        started_at,
        datetime.now(UTC),
        error,
        gateway,
    )
    return JSONResponse(
        status_code=503,
        content={"detail": "所有匹配路由均处于熔断冷却期，请稍后重试或手动复位"},
        headers={"X-AgentTrace-Id": trace_id},
    )


def _load_aux_candidates(session_factory, settings, env_path, model, explicit):
    with session_factory() as session:
        return load_candidates(session, settings, env_path, model, explicit)


async def proxy_auxiliary(request: Request, suffix: str, method: str = "POST") -> Response:
    payload = await request_json_object(request) if method == "POST" else {}
    trace_id = request.headers.get("X-AgentTrace-Id", str(uuid4()))
    started_at = datetime.now(UTC)
    settings = request.app.state.settings
    session_factory = request.app.state.session_factory
    await run_db(ensure_trace_id_not_running_replay, session_factory, trace_id)
    explicit = request.headers.get("X-Upstream-Base")
    if explicit:
        try:
            parsed = urlsplit(explicit)
            _ = parsed.port
        except ValueError:
            raise HTTPException(status_code=502, detail="显式上游地址无效") from None
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise HTTPException(status_code=502, detail="显式上游地址无效")
    budget = settings.gateway_daily_token_budget
    if method == "POST" and not explicit and budget:
        if await run_db(daily_token_usage, session_factory) >= budget:
            return JSONResponse(status_code=429, content={"detail": "每日 Token 预算已用尽"})
    candidates = await run_db(
        _load_aux_candidates,
        session_factory,
        settings,
        request.app.state.env_path,
        payload.get("model") if isinstance(payload.get("model"), str) else None,
        explicit,
    )
    last_response: Response | None = None
    for index, candidate in enumerate(candidates):
        attempt_payload = dict(payload)
        if candidate.target_model:
            attempt_payload["model"] = candidate.target_model
        body = (
            json.dumps(attempt_payload, ensure_ascii=False).encode("utf-8")
            if method == "POST"
            else None
        )
        headers = candidate_headers(
            request,
            candidate,
            settings,
            forward_client_authorization=candidate.explicit or index == 0,
        )
        url = f"{candidate.upstream_base.rstrip('/')}{suffix}"
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                upstream = await client.request(method, url, content=body, headers=headers)
            raw = upstream.content
            status_code = upstream.status_code
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            last_response = JSONResponse(
                status_code=502, content={"detail": f"上游错误：{type(exc).__name__}"}
            )
            if candidate.explicit or index + 1 == len(candidates):
                audit_error = {"type": type(exc).__name__, "message": str(exc)}
                await run_db(
                    persist_proxy_safely,
                    session_factory,
                    trace_id,
                    payload,
                    None,
                    "failed",
                    started_at,
                    datetime.now(UTC),
                    audit_error,
                )
                last_response.headers["X-AgentTrace-Id"] = trace_id
                return last_response
            continue
        status = "completed" if upstream.is_success else "failed"
        error = None if upstream.is_success else {"status_code": status_code}
        await run_db(
            persist_proxy_safely,
            session_factory,
            trace_id,
            payload,
            response_json(raw),
            status,
            started_at,
            datetime.now(UTC),
            error,
            None,
            None,
            status_code,
        )
        response_headers = forward_response_headers(upstream.headers, trace_id, decoded=True)
        last_response = Response(
            content=raw,
            status_code=status_code,
            headers=response_headers,
            media_type=upstream.headers.get("content-type"),
        )
        if upstream.is_success or candidate.explicit or not retryable_upstream(status_code):
            return last_response
    return last_response or JSONResponse(status_code=503, content={"detail": "没有可用上游"})


@router.post("/v1/responses")
async def responses_api(request: Request):
    return await proxy_auxiliary(request, "/responses")


@router.post("/v1/embeddings")
async def embeddings_api(request: Request):
    return await proxy_auxiliary(request, "/embeddings")


@router.get("/v1/models")
async def models_api(request: Request):
    return await proxy_auxiliary(request, "/models", method="GET")
