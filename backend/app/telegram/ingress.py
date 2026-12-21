"""Authorize Telegram envelopes before allowing handler or adapter operations."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
import json
import re
from typing import Literal
from uuid import UUID, uuid4

from pydantic import ValidationError

from app.agent.commands import CommandRequest
from app.automation.schemas import AutomationConfig
from app.telegram.client import BackendClient, BackendUnavailable
from app.telegram.state import Store


_MAX_ID = (1 << 52) - 1
_MAX_INTENT_BYTES = 32 * 1024
_STRONG_TAG = re.compile(r'"[0-9a-f]{64}"')
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")


def _integer_id(value, *, minimum: int = 1) -> bool:
    return type(value) is int and minimum <= value <= _MAX_ID


def _configured_id(value: str) -> int:
    if type(value) is not str or not re.fullmatch(r"[1-9][0-9]{0,15}", value) or not _integer_id(int(value)):
        raise ValueError("Telegram IDs must be positive numeric IDs")
    return int(value)


@dataclass(frozen=True)
class OwnerIdentity:
    user_id: int
    chat_id: int

    def __post_init__(self):
        if not (_integer_id(self.user_id) and _integer_id(self.chat_id)):
            raise ValueError("Telegram IDs must be positive numeric IDs")

    @classmethod
    def from_config(cls, owner_id: str, chat_id: str) -> "OwnerIdentity":
        return cls(_configured_id(owner_id), _configured_id(chat_id))

    def accepts(self, update: "Update") -> bool:
        return (
            _integer_id(update.update_id, minimum=0)
            and _integer_id(update.user_id) and update.user_id == self.user_id
            and _integer_id(update.chat_id) and update.chat_id == self.chat_id
            and update.chat_type == "private"
            and (update.message_id is None or _integer_id(update.message_id))
            and (not update.is_callback or (update.callback_bot_message is True and _integer_id(update.message_id)))
        )


@dataclass(frozen=True)
class Update:
    update_id: int
    user_id: int | None
    chat_id: int | None
    chat_type: str | None
    callback_data: str | None = field(default=None, repr=False)
    message_id: int | None = None
    callback_bot_message: bool = False
    callback_query: bool = False

    @property
    def is_callback(self) -> bool:
        return self.callback_query or self.callback_bot_message or self.callback_data is not None


def _encode(data: dict) -> str:
    try:
        encoded = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Invalid Telegram action") from None
    if len(encoded) > _MAX_INTENT_BYTES:
        raise ValueError("Telegram action exceeds size limit")
    return encoded


@dataclass(frozen=True, repr=False, init=False)
class Intent:
    """A closed set of repeat-safe API writes, including their exact payload and preconditions."""

    _encoded: str

    @classmethod
    def command(cls, actions: Sequence[dict]) -> "Intent":
        body = {"request_id": str(uuid4()), "actions": list(actions)}
        validated = _encode(body)
        try:
            CommandRequest.model_validate_json(validated)
        except ValidationError:
            raise ValueError("Invalid LifeOS command action") from None
        return cls._build("POST", "/api/agent/commands", json.loads(validated), None)

    @classmethod
    def proposal(cls, proposal_id: UUID | str, decision: Literal["approve", "reject"], if_match: str) -> "Intent":
        if decision not in ("approve", "reject"):
            raise ValueError("Invalid proposal decision")
        try:
            proposal_id = UUID(str(proposal_id))
        except ValueError:
            raise ValueError("Invalid proposal ID") from None
        return cls._build("POST", f"/api/proposals/{proposal_id}/{decision}", {}, _require_tag(if_match))

    @classmethod
    def settings(cls, config: dict, if_match: str) -> "Intent":
        validated = _encode(config)
        try:
            AutomationConfig.model_validate_json(validated)
        except ValidationError:
            raise ValueError("Invalid LifeOS automation settings") from None
        return cls._build("PUT", "/api/automation/settings", json.loads(validated), _require_tag(if_match))

    @classmethod
    def _build(cls, method: str, path: str, body: dict, if_match: str | None) -> "Intent":
        intent = object.__new__(cls)
        object.__setattr__(intent, "_encoded", _encode({
            "method": method, "path": path, "body": body, "if_match": if_match,
        }))
        return intent


def _require_tag(tag: str) -> str:
    if type(tag) is not str or not _STRONG_TAG.fullmatch(tag):
        raise ValueError("Expected the exact strong ETag")
    return tag


@dataclass(frozen=True)
class Outcome:
    status: Literal["unauthorized", "stale", "duplicate", "handled", "uncertain"]
    value: object = field(default=None, repr=False)


class Session:
    """Expose the owner API during one authorized, serialized handler invocation."""

    def __init__(self, store: Store, backend: BackendClient, key: tuple[int, int, int]):
        self._store = store
        self._backend = backend
        self._key = key
        self._active = True

    def _require_active(self):
        if not self._active:
            raise ValueError("Telegram handler session has ended")

    @property
    def backend(self):
        self._require_active()
        return self

    async def read(self, path: str, *, params=None):
        self._require_active()
        return await self._backend.read(path, params=params)

    async def assistant(self, message: str, *, mode: str):
        self._require_active()
        return await self._backend.assistant(message, mode=mode)

    async def execute(self, intent: Intent):
        self._require_active()
        self._store.record_intent(self._key, intent._encoded)
        return await self._backend.apply(**json.loads(intent._encoded))

    def issue(self, intent: Intent) -> str:
        self._require_active()
        return self._store.issue(self._key, intent._encoded)

    def bind(self, token: str, message_id: int) -> None:
        self._require_active()
        if not _integer_id(message_id):
            raise ValueError("Telegram button needs a valid bot message ID")
        self._store.bind(self._key, token, message_id)


Handler = Callable[[Session], Awaitable[object]]


class Ingress:
    def __init__(self, identity: OwnerIdentity, store: Store, backend: BackendClient):
        self._identity = identity
        self._store = store
        self._backend = backend
        self._lock = asyncio.Lock()

    async def handle(self, update: Update, handler: Handler | None = None) -> Outcome:
        if not self._identity.accepts(update):
            return Outcome("unauthorized")
        callback = update.callback_data
        if update.is_callback and (type(callback) is not str or not _TOKEN.fullmatch(callback)):
            return Outcome("stale")
        key = (self._identity.user_id, self._identity.chat_id, update.update_id)
        async with self._lock:
            status, intent, last_attempt = self._store.begin(key, message_id=update.message_id, callback=callback)
            if status != "pending":
                return Outcome(status)
            try:
                value = await self._dispatch(key, intent, handler)
            except BackendUnavailable:
                if not last_attempt:
                    raise
                self._store.finish(key)
                return Outcome("uncertain")
            self._store.finish(key)
            return Outcome("handled", value)

    async def _dispatch(self, key, intent: str | None, handler: Handler | None):
        if intent is not None:
            return await self._backend.apply(**json.loads(intent))
        if handler is not None:
            session = Session(self._store, self._backend, key)
            try:
                return await handler(session)
            finally:
                session._active = False
        return None
