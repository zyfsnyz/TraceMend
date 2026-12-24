import pytest
from fastapi import Request
from pydantic import ValidationError

from app.config import Settings

pytest_plugins = ["upstream_fixtures", "mcp_upstream_fixture"]


@pytest.fixture(autouse=True)
def clear_security_env(monkeypatch):
    for name in ("PROXY_API_KEY", "UPSTREAM_ALLOWLIST", "TRUSTED_HOSTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEFAULT_UPSTREAM_BASE", "http://127.0.0.1:1/v1")


def update_settings(application, **overrides):
    application.state.settings = application.state.settings.model_copy(update=overrides)
    return application.state.settings


def test_settings_security_defaults_and_env_mapping(monkeypatch):
    settings = Settings(_env_file=None)
    assert settings.proxy_api_key is None
    assert settings.upstream_allowlist == ""
    assert settings.trusted_hosts == "localhost,127.0.0.1,testserver"

    monkeypatch.setenv("PROXY_API_KEY", "proxy-secret")
    monkeypatch.setenv("UPSTREAM_ALLOWLIST", "api.example.com, mcp.example.com")
    monkeypatch.setenv("TRUSTED_HOSTS", "localhost,*.example.com")
    configured = Settings(_env_file=None)
    assert configured.proxy_api_key == "proxy-secret"
    assert configured.upstream_allowlist == "api.example.com, mcp.example.com"
    assert configured.trusted_hosts == "localhost,*.example.com"


def test_settings_reject_non_ascii_proxy_api_key():
    with pytest.raises(ValidationError, match="PROXY_API_KEY 只能使用 ASCII"):
        Settings(_env_file=None, proxy_api_key="密钥")
    assert Settings(_env_file=None, proxy_api_key="").proxy_api_key == ""


@pytest.mark.asyncio
async def test_host_header_rebinding_rejected_but_testserver_allowed(client):
    rebinding = await client.get("/api/health", headers={"Host": "evil.example"})
    assert rebinding.status_code == 400
    assert "detail" in rebinding.json()

    ok = await client.get("/api/health", headers={"Host": "testserver:80"})
    assert ok.status_code == 200
    upper_case = await client.get("/api/health", headers={"Host": "LOCALHOST:9000"})
    assert upper_case.status_code == 200


@pytest.mark.asyncio
async def test_host_header_ipv6_and_trusted_wildcard(application, client):
    update_settings(application, trusted_hosts="localhost,127.0.0.1,[::1],.example.com")
    assert (await client.get("/api/health", headers={"Host": "[::1]:8080"})).status_code == 200
    assert (await client.get("/api/health", headers={"Host": "sub.example.com"})).status_code == 200
    assert (await client.get("/api/health", headers={"Host": "other.org"})).status_code == 400

    update_settings(application, trusted_hosts="*")
    assert (await client.get("/api/health", headers={"Host": "evil.example"})).status_code == 200


@pytest.mark.asyncio
async def test_host_header_trailing_fqdn_dot_normalized(application, client):
    update_settings(application, trusted_hosts="*.example.com,localhost")
    for host in ("example.com.", "sub.example.com.:8443", "SUB.EXAMPLE.COM.", "localhost."):
        response = await client.get("/api/health", headers={"Host": host})
        assert response.status_code == 200, host
    for host in ("badexample.com.", "example.com.evil."):
        assert (await client.get("/api/health", headers={"Host": host})).status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/completions", "/mcp", "/mcp/sub"])
@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", ""])
async def test_post_non_json_content_type_returns_415(client, path, content_type):
    headers = {"Content-Type": content_type} if content_type else {}
    response = await client.post(path, content=b'{"a": 1}', headers=headers)
    assert response.status_code == 415
    assert isinstance(response.json().get("detail"), str)


@pytest.mark.asyncio
async def test_post_missing_content_type_returns_415(client):
    response = await client.post("/v1/chat/completions", content=b'{"model": "x"}')
    assert "content-type" not in response.request.headers
    assert response.status_code == 415


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type", ["application/json", "application/json; charset=utf-8", "Application/JSON"]
)
async def test_post_json_content_type_passes_to_route(client, content_type):
    response = await client.post(
        "/mcp",
        content=b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}',
        headers={"Content-Type": content_type},
    )
    # Reaches the MCP handler, which reports missing upstream config (400), not 415.
    assert response.status_code == 400
    assert "X-MCP-Upstream" in response.json()["detail"]


@pytest.mark.asyncio
async def test_get_options_and_non_proxy_paths_do_not_require_json_content_type(client):
    get_response = await client.get("/v1/chat/completions", headers={"Content-Type": "text/plain"})
    assert get_response.status_code != 415
    options = await client.options(
        "/v1/chat/completions",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"},
    )
    assert options.status_code == 200
    api_post = await client.post(
        "/api/traces/ingest", content=b"x", headers={"Content-Type": "text/plain"}
    )
    assert api_post.status_code != 415


@pytest.mark.asyncio
async def test_cross_origin_plain_post_rejected_without_calling_upstream(client, openai_upstream):
    response = await client.post(
        "/v1/chat/completions",
        content=b'{"model": "demo"}',
        headers={
            "Origin": "https://evil.example",
            "Content-Type": "text/plain",
            "X-Upstream-Base": openai_upstream.base_url,
            "Authorization": "Bearer server-side-key",
        },
    )
    assert response.status_code == 403
    assert openai_upstream.requests == []

    # Even an allowed Origin cannot smuggle a text/plain simple request past 415.
    allowed_but_plain = await client.post(
        "/v1/chat/completions",
        content=b'{"model": "demo"}',
        headers={
            "Origin": "http://localhost:3000",
            "Content-Type": "text/plain",
            "X-Upstream-Base": openai_upstream.base_url,
        },
    )
    assert allowed_but_plain.status_code == 415
    assert openai_upstream.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin", ["null", "https://evil.example", "http://evil.example:3000", "http://[::1"]
)
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/mcp", "/mcp/sub"])
async def test_disallowed_origin_rejected_403(client, origin, path):
    response = await client.post(
        path, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Origin": origin}
    )
    assert response.status_code == 403
    get_response = await client.get(path, headers={"Origin": origin})
    assert get_response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://testserver",
        "HTTP://LOCALHOST:3000",
    ],
)
async def test_allowed_and_same_origin_pass_origin_guard(client, origin):
    response = await client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Origin": origin}
    )
    assert response.status_code == 400  # passes guard; MCP handler asks for upstream config


@pytest.mark.asyncio
async def test_same_origin_with_port_and_forwarded_proto_not_x_forwarded_host(client):
    same_port = await client.get(
        "/v1/chat/completions",
        headers={"Host": "localhost:8000", "Origin": "http://localhost:8000"},
    )
    assert same_port.status_code != 403
    forwarded = await client.get(
        "/v1/chat/completions",
        headers={
            "Host": "localhost",
            "X-Forwarded-Proto": "https",
            "Origin": "https://localhost",
        },
    )
    assert forwarded.status_code != 403

    # X-Forwarded-Host must not make an attacker's Origin look same-origin.
    spoofed = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1},
        headers={
            "Host": "testserver",
            "X-Forwarded-Host": "evil.example",
            "Origin": "http://evil.example",
        },
    )
    assert spoofed.status_code == 403


@pytest.mark.asyncio
async def test_origin_guard_scoped_to_proxy_paths_and_cors_preflight_works(client):
    assert (
        await client.get("/api/health", headers={"Origin": "https://evil.example"})
    ).status_code == 200
    preflight = await client.options(
        "/v1/chat/completions",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,authorization",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://localhost:3000"


@pytest.mark.asyncio
async def test_upstream_allowlist_allows_and_denies_upstream_header_host(
    application, client, openai_upstream
):
    update_settings(application, upstream_allowlist="api.allowed.example, 127.0.0.1")
    allowed = await client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": []},
        headers={"X-Upstream-Base": openai_upstream.base_url},
    )
    assert allowed.status_code == 200
    assert len(openai_upstream.requests) == 1

    update_settings(application, upstream_allowlist="api.allowed.example")
    denied = await client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": []},
        headers={"X-Upstream-Base": openai_upstream.base_url},
    )
    assert denied.status_code == 403
    assert len(openai_upstream.requests) == 1

    # Case-insensitive hostname match, ports stripped.
    update_settings(application, upstream_allowlist="LOCALHOST")
    upper_host = await client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": []},
        headers={"X-Upstream-Base": openai_upstream.base_url.replace("127.0.0.1", "localhost")},
    )
    assert upper_host.status_code != 403


@pytest.mark.asyncio
async def test_upstream_allowlist_applies_to_mcp_upstream_and_empty_means_unrestricted(
    application, client, mcp_upstream
):
    update_settings(application, upstream_allowlist="allowed-mcp.example")
    denied = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"X-MCP-Upstream": mcp_upstream.url},
    )
    assert denied.status_code == 403
    assert mcp_upstream.requests == []

    update_settings(application, upstream_allowlist="127.0.0.1")
    allowed = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"X-MCP-Upstream": mcp_upstream.url},
    )
    assert allowed.status_code == 200

    update_settings(application, upstream_allowlist="")
    unrestricted = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        headers={"X-MCP-Upstream": mcp_upstream.url},
    )
    assert unrestricted.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header_name", "bad_url"),
    [
        ("X-Upstream-Base", "http://[::1"),
        ("X-Upstream-Base", "not-a-url"),
        ("X-MCP-Upstream", "http://[::1"),
    ],
)
async def test_upstream_allowlist_malformed_url_rejected_without_500(
    application, client, header_name, bad_url
):
    update_settings(application, upstream_allowlist="api.allowed.example")
    path = "/mcp" if header_name == "X-MCP-Upstream" else "/v1/chat/completions"
    body = {"jsonrpc": "2.0", "id": 1} if path == "/mcp" else {"model": "m", "messages": []}
    response = await client.post(path, json=body, headers={header_name: bad_url})
    assert response.status_code in (400, 403)


@pytest.mark.asyncio
async def test_upstream_allowlist_does_not_block_default_or_db_routes(
    application, client, openai_upstream
):
    update_settings(
        application,
        upstream_allowlist="api.allowed.example",
        default_upstream_base=openai_upstream.base_url,
    )
    # No X-Upstream-Base header: gateway/default routing must not be filtered by allowlist.
    response = await client.post("/v1/chat/completions", json={"model": "demo", "messages": []})
    assert response.status_code == 200
    assert len(openai_upstream.requests) == 1


def install_scope_echo_route(application, path="/v1/_test_scope_headers"):
    async def echo_headers(request: Request):
        from fastapi.responses import JSONResponse

        return JSONResponse(dict(request.headers))

    application.post(path)(echo_headers)


@pytest.mark.asyncio
async def test_proxy_api_key_required_on_v1_and_mcp(application, client):
    update_settings(application, proxy_api_key="proxy-top-secret")
    assert (await client.post("/v1/chat/completions", json={"model": "m"})).status_code == 401
    missing_mcp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1})
    assert missing_mcp.status_code == 401
    assert "proxy-top-secret" not in missing_mcp.text
    assert (await client.get("/mcp")).status_code == 401

    wrong = await client.post(
        "/v1/chat/completions", json={"model": "m"}, headers={"X-Proxy-Key": "wrong"}
    )
    assert wrong.status_code == 401
    wrong_bearer = await client.post(
        "/v1/chat/completions", json={"model": "m"}, headers={"Authorization": "Bearer wrong"}
    )
    assert wrong_bearer.status_code == 401

    non_ascii = await client.post(
        "/v1/chat/completions",
        json={"model": "m"},
        headers=[(b"x-proxy-key", b"\xe9")],
    )
    assert non_ascii.status_code == 401

    # Non-proxy API and CORS preflight are unaffected.
    assert (await client.get("/api/health")).status_code == 200
    preflight = await client.options(
        "/v1/chat/completions",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"},
    )
    assert preflight.status_code == 200

    # Disabled token means no auth requirement.
    update_settings(application, proxy_api_key="")
    assert (await client.get("/api/health")).status_code == 200


@pytest.mark.asyncio
async def test_proxy_key_stripped_and_real_upstream_bearer_kept_in_scope(
    application, client, openai_upstream
):
    update_settings(application, proxy_api_key="proxy-top-secret")
    install_scope_echo_route(application)

    # Scope-level inspection: downstream never sees x-proxy-key, and keeps upstream Bearer.
    response = await client.post(
        "/v1/_test_scope_headers",
        json={},
        headers={
            "X-Proxy-Key": "proxy-top-secret",
            "Authorization": "Bearer real-upstream-secret",
        },
    )
    assert response.status_code == 200
    downstream_headers = response.json()
    assert "x-proxy-key" not in downstream_headers
    assert downstream_headers.get("authorization") == "Bearer real-upstream-secret"
    assert "proxy-top-secret" not in response.text

    # Bearer proxy token is consumed by proxy and removed before forwarding upstream.
    bearer_response = await client.post(
        "/v1/_test_scope_headers",
        json={},
        headers={"Authorization": "Bearer proxy-top-secret"},
    )
    assert bearer_response.status_code == 200
    assert "proxy-top-secret" not in bearer_response.text

    # Real end-to-end forwarding to local upstream.
    upstream_response = await client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": []},
        headers={
            "X-Upstream-Base": openai_upstream.base_url,
            "X-Proxy-Key": "proxy-top-secret",
            "Authorization": "Bearer real-upstream-secret",
        },
    )
    assert upstream_response.status_code == 200
    upstream_headers = openai_upstream.requests[-1]["headers"]
    assert "x-proxy-key" not in upstream_headers
    assert upstream_headers["authorization"] == "Bearer real-upstream-secret"
    assert "proxy-top-secret" not in str(upstream_headers)

    bearer_upstream_response = await client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": []},
        headers={
            "X-Upstream-Base": openai_upstream.base_url,
            "Authorization": "Bearer proxy-top-secret",
        },
    )
    assert bearer_upstream_response.status_code == 200
    bearer_upstream_headers = openai_upstream.requests[-1]["headers"]
    assert "x-proxy-key" not in bearer_upstream_headers
    assert "proxy-top-secret" not in str(bearer_upstream_headers)


@pytest.mark.asyncio
async def test_proxy_key_also_stripped_when_no_proxy_key_configured(client, openai_upstream):
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": []},
        headers={
            "X-Upstream-Base": openai_upstream.base_url,
            "X-Proxy-Key": "some-random-header",
        },
    )
    assert response.status_code == 200
    assert "x-proxy-key" not in openai_upstream.requests[-1]["headers"]
