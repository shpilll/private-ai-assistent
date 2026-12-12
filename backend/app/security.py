import base64
from binascii import Error
from hmac import compare_digest
import os
from urllib.parse import urlsplit

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.policy import ExecutionContext, Origin, _issue_owner_context

OWNER_TOKEN_ENV = "LIFEOS_OWNER_TOKEN"
PUBLIC_HEALTH_PATHS = {"/health/live", "/health/ready"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def authenticated_scheme(request: Request, token: bytes) -> str | None:
    credentials = request.headers.getlist("authorization")
    if len(credentials) != 1:
        return None

    scheme, _, value = credentials[0].partition(" ")
    scheme = scheme.lower()
    if scheme == "bearer" and compare_digest(value.encode("latin-1"), token):
        return scheme
    if scheme == "basic":
        try:
            decoded = base64.b64decode(value, validate=True)
        except (Error, ValueError):
            return None
        if compare_digest(decoded, b"owner:" + token):
            return scheme
    return None


def origin_tuple(url: str) -> tuple[str, str | None, int | None] | None:
    try:
        parts = urlsplit(url)
        default_port = {"http": 80, "https": 443}.get(parts.scheme)
        if default_port is not None and parts.hostname is not None and parts.username is None:
            port = parts.port if parts.port is not None else default_port
            return parts.scheme, parts.hostname, port
    except ValueError:
        pass
    return None


def same_origin(request: Request) -> bool:
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site != "same-origin":
        return False

    origin = request.headers.get("origin", request.headers.get("referer"))
    if origin is None:
        return fetch_site == "same-origin"

    expected = origin_tuple(str(request.url))
    return expected is not None and origin_tuple(origin) == expected


def owner_execution(request: Request) -> ExecutionContext:
    context = getattr(request.state, "execution_context", None)
    if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
        raise HTTPException(401, "Owner authentication required")
    return context


class OwnerAuthMiddleware:
    """Authenticate HTTP requests before routing without buffering request or response bodies."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if request.method == "GET" and scope["path"] in PUBLIC_HEALTH_PATHS:
            await self.app(scope, receive, send)
            return

        token = os.environ.get(OWNER_TOKEN_ENV, "").encode("utf-8")
        scheme = authenticated_scheme(request, token) if token.strip() else None
        if scheme is None:
            response = JSONResponse(
                {"detail": "Owner authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="LifeOS"'},
            )
        elif scheme == "basic" and request.method not in SAFE_METHODS and not same_origin(request):
            response = JSONResponse({"detail": "Same-origin request required"}, status_code=403)
        else:
            request.state.execution_context = _issue_owner_context()
            await self.app(scope, receive, send)
            return

        await response(scope, receive, send)
