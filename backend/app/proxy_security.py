import secrets
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from .config import Settings

_ALLOWED_ORIGINS = frozenset(
    {
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    }
)


def _split_csv(value: str) -> list[str]:
    return [item.strip().lower() for item in value.split(",") if item.strip()]


def _extract_hostname(host_header: str) -> str | None:
    if not host_header or "/" in host_header or "\\" in host_header:
        return None
    try:
        return urlsplit(f"//{host_header}").hostname
    except ValueError:
        return None


def host_is_trusted(host_header: str, settings: Settings) -> bool:
    entries = _split_csv(settings.trusted_hosts)
    if "*" in entries:
        return True
    hostname = _extract_hostname(host_header)
    if not hostname:
        return False
    hostname = hostname.rstrip(".")
    for entry in entries:
        normalized = entry.strip().lower().rstrip(".")
        if normalized.startswith("*."):
            normalized = normalized[1:]
        if normalized.startswith("[") and normalized.endswith("]"):
            normalized = normalized[1:-1]
        if normalized.startswith("."):
            if hostname == normalized[1:] or hostname.endswith(normalized):
                return True
        elif hostname == normalized:
            return True
    return False


def _is_proxy_path(path: str) -> bool:
    return path.startswith(("/v1", "/mcp"))


def _default_port(scheme: str) -> int | None:
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return None


def origin_is_allowed(origin: str, headers: Headers, scheme: str) -> bool:
    if origin.lower().rstrip("/") in _ALLOWED_ORIGINS:
        return True
    try:
        parsed = urlsplit(origin)
        origin_scheme = parsed.scheme.lower()
        origin_host = parsed.hostname
        origin_port = parsed.port if parsed.port is not None else _default_port(origin_scheme)
    except ValueError:
        return False
    if not origin_scheme or not origin_host:
        return False

    forwarded_proto = headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    request_scheme = forwarded_proto or scheme.lower()
    host_header = headers.get("host", "")
    request_host = _extract_hostname(host_header)
    if not request_host:
        return False
    try:
        host_port = urlsplit(f"//{host_header}").port
    except ValueError:
        return False
    request_port = host_port if host_port is not None else _default_port(request_scheme)
    return (origin_scheme, origin_host, origin_port) == (request_scheme, request_host, request_port)


def _secret_matches(candidate: str, expected: str) -> bool:
    return secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _bearer_token(authorization: str) -> str | None:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip()


def _upstream_check(upstream_url: str, allowlist: list[str]) -> tuple[bool, bool]:
    """Return (allowed, malformed) for an upstream override URL against an allowlist."""
    try:
        parsed = urlsplit(upstream_url)
        hostname = parsed.hostname
    except ValueError:
        return False, True
    if not hostname:
        return False, True
    normalized = [
        entry[1:-1] if entry.startswith("[") and entry.endswith("]") else entry
        for entry in allowlist
    ]
    return hostname in normalized, False


def _sanitized_scope(scope: dict, proxy_key: str | None) -> dict:
    new_headers = []
    for name, value in scope["headers"]:
        lowered = name.lower()
        if lowered == b"x-proxy-key":
            continue
        if lowered == b"authorization" and proxy_key:
            token = _bearer_token(value.decode("latin-1"))
            if token is not None and _secret_matches(token, proxy_key):
                continue
        new_headers.append((name, value))
    return {**scope, "headers": new_headers}


class ProxySecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        settings = scope["app"].state.settings
        headers = Headers(scope=scope)
        path = scope.get("path", "")
        method = scope.get("method", "GET").upper()
        if not host_is_trusted(headers.get("host", ""), settings):
            await JSONResponse(status_code=400, content={"detail": "Host 不受信任"})(
                scope, receive, send
            )
            return
        proxy_key = settings.proxy_api_key or None
        if _is_proxy_path(path):
            origin = headers.get("origin")
            if origin is not None and not origin_is_allowed(
                origin, headers, scope.get("scheme", "http")
            ):
                await JSONResponse(status_code=403, content={"detail": "Origin 不被允许"})(
                    scope, receive, send
                )
                return
            if method == "POST":
                media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media_type != "application/json":
                    await JSONResponse(
                        status_code=415,
                        content={"detail": "Content-Type 必须是 application/json"},
                    )(scope, receive, send)
                    return
            if proxy_key and method != "OPTIONS":
                proxy_header = headers.get("x-proxy-key", "")
                bearer = _bearer_token(headers.get("authorization", ""))
                header_ok = bool(proxy_header) and _secret_matches(proxy_header, proxy_key)
                bearer_ok = bearer is not None and _secret_matches(bearer, proxy_key)
                if not (header_ok or bearer_ok):
                    await JSONResponse(status_code=401, content={"detail": "代理访问令牌无效"})(
                        scope, receive, send
                    )
                    return
            allowlist = _split_csv(settings.upstream_allowlist)
            if allowlist:
                for header_name in ("x-upstream-base", "x-mcp-upstream"):
                    upstream_value = headers.get(header_name)
                    if not upstream_value:
                        continue
                    allowed, malformed = _upstream_check(upstream_value, allowlist)
                    if malformed:
                        await JSONResponse(status_code=400, content={"detail": "上游地址格式无效"})(
                            scope, receive, send
                        )
                        return
                    if not allowed:
                        await JSONResponse(
                            status_code=403, content={"detail": "上游地址不在白名单内"}
                        )(scope, receive, send)
                        return
            scope = _sanitized_scope(scope, proxy_key)
        await self.app(scope, receive, send)
