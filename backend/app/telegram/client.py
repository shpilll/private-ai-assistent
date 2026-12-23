"""Bounded HTTP transport for the bot's owner API requests."""

import asyncio
import re
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from app import latency
from app.automation.schemas import AutomationConfig, SettingsView


_API_PATH = re.compile(r"/api(?:/[a-zA-Z0-9_~-][a-zA-Z0-9._~-]*)+")
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_REQUEST_BYTES = 64 * 1024


class BackendUnavailable(Exception):
    def __init__(self):
        super().__init__("LifeOS is unavailable")


class BackendClient:
    def __init__(self, base_url: str, owner_token: str, *, transport: httpx.AsyncBaseTransport | None = None):
        try:
            parts = urlsplit(base_url)
            valid = (parts.scheme in {"http", "https"} and parts.hostname and parts.port != 0
                     and parts.username is None and parts.path in ("", "/")
                     and not parts.query and not parts.fragment and parts.netloc.isascii()
                     and not re.search(r"[\\\s%]", base_url))
        except ValueError:
            valid = False
        if not valid or not re.fullmatch(r"[!-~]{1,4096}", owner_token):
            raise ValueError("Invalid LifeOS API configuration")
        self._client = httpx.AsyncClient(
            base_url=base_url, transport=transport, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(10, connect=3), limits=httpx.Limits(max_connections=4),
            headers={"Authorization": f"Bearer {owner_token}", "Accept-Encoding": "identity"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def read(self, path: str, *, params=None) -> httpx.Response:
        return await self._request("GET", path, params=params)

    async def assistant(self, message: str, *, mode: str, continuation: dict[str, str] | None = None) -> httpx.Response:
        if type(message) is not str or len(message) > 8000 or mode not in {"auto", "conversation", "query", "command"}:
            raise ValueError("Invalid assistant request")
        body = {"mode": mode, "message": message}
        if continuation is not None:
            body["continuation"] = continuation
        return await self._request(
            "POST", "/api/agent/run", json=body,
            deadline=55, timeout=httpx.Timeout(50, connect=3),
        )

    async def apply(self, *, method: str, path: str, body: dict, if_match: str | None) -> httpx.Response:
        headers = {} if if_match is None else {"If-Match": if_match}
        response = await self._request(method, path, headers=headers, json=body)
        if response.status_code == 412 and method == "PUT" and path == "/api/automation/settings":
            # A transmitted PUT can consume its own precondition even if its response was lost.
            current = await self.read(path)
            if current.status_code == 200 and self._settings_match(current, body):
                return current
        return response

    @staticmethod
    def _settings_match(response: httpx.Response, body: dict) -> bool:
        try:
            current = SettingsView.model_validate_json(response.content)
            desired = AutomationConfig.model_validate(body)
        except ValidationError:
            return False
        return (SettingsView.model_fields.keys() <= current.model_fields_set
                and current.model_dump(exclude={"version"}) == desired.model_dump())

    async def _request(self, method: str, path: str, *, deadline: float = 15, **kwargs) -> httpx.Response:
        if not _API_PATH.fullmatch(path):
            raise ValueError("Expected a relative LifeOS API path")
        header = None
        try:
            request = self._client.build_request(method, path, **kwargs)
            if len(request.content) > _MAX_REQUEST_BYTES or len(str(request.url)) > 4096:
                raise ValueError("LifeOS request exceeds size limit")
            # Bound the total transfer independently of each socket operation.
            with latency.span('api'):
                async with asyncio.timeout(deadline):
                    response = await self._client.send(request, stream=True)
                    try:
                        result = await self._read_response(response)
                        if path == "/api/agent/run":
                            header = response.headers.get("X-LifeOS-Timing")
                        return result
                    finally:
                        await response.aclose()
        except (httpx.HTTPError, TimeoutError) as error:
            if isinstance(error, (httpx.TimeoutException, TimeoutError)):
                latency.mark("timeout")
            raise BackendUnavailable() from None
        finally:
            if path == "/api/agent/run":
                latency.read_agent_header(header)

    @staticmethod
    async def _read_response(response: httpx.Response) -> httpx.Response:
        status = response.status_code
        if status < 200 or 300 <= status < 400 or status in {408, 425, 429} or status >= 500:
            raise BackendUnavailable()
        # Error details can contain submitted input. Callers need only the outcome.
        if status >= 400 and status != 409:
            return httpx.Response(status)
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise BackendUnavailable()
        content = bytearray()
        async for part in response.aiter_bytes(chunk_size=65536):
            if len(content) + len(part) > _MAX_RESPONSE_BYTES:
                raise BackendUnavailable()
            content.extend(part)
        headers = {name: response.headers[name] for name in ("ETag", "Content-Type", "Content-Disposition", "X-Next-Offset")
                   if name in response.headers}
        return httpx.Response(status, content=bytes(content), headers=headers)
