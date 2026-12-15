from collections.abc import Mapping
from dataclasses import dataclass, fields
import json
import math
import os
from time import monotonic

from app.rag.providers import ProviderError, supported_options


@dataclass(frozen=True)
class AgentLimits:
    chat_calls: int = 6
    tool_calls: int = 12
    timeout_seconds: float = 45
    context_bytes: int = 65_536
    tool_records: int = 50
    rag_bytes: int = 6_000
    message_chars: int = 8_000
    retries: int = 1
    context_messages: int = 16
    context_ttl_seconds: float = 1_800
    context_sessions: int = 64

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            minimum = 0 if field.name == "retries" else 1
            if field.type is float:
                valid = type(value) in (float, int) and 0 < value <= 86_400 and math.isfinite(value)
            else:
                maximum = {"tool_records": 50, "context_bytes": 1_048_576, "rag_bytes": 1_048_576,
                           "message_chars": 1_048_576}.get(field.name, 1_024)
                valid = type(value) is int and minimum <= value <= maximum
            if not valid:
                raise ValueError(f"Invalid LIFEOS_AGENT_{field.name.upper()}")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None):
        source = os.environ if env is None else env
        values = {}
        for field in fields(cls):
            key = "LIFEOS_AGENT_" + field.name.upper()
            if key in source:
                try:
                    values[field.name] = field.type(source[key])
                except ValueError:
                    raise ValueError(f"Invalid {key}") from None
        return cls(**values)


class TurnBudget:
    """A per-turn deadline and payload allowance shared by the runtime and tools."""

    def __init__(self, limits: AgentLimits, clock=monotonic):
        self._limits = limits
        self._clock = clock
        self.started = clock()
        self.chat_calls = 0
        self.tool_calls = 0
        self.embedding_calls = 0
        self._context_used = 0
        self._rag_used = 0

    @property
    def elapsed_seconds(self):
        return self._clock() - self.started

    def remaining_timeout(self):
        remaining = self._limits.timeout_seconds - self.elapsed_seconds
        if remaining <= 0:
            raise ProviderError("Agent deadline exceeded", code="timeout")
        return remaining

    @property
    def remaining_context_bytes(self):
        return self._limits.context_bytes - self._context_used

    @property
    def remaining_rag_bytes(self):
        return self._limits.rag_bytes - self._rag_used

    @property
    def max_tool_records(self):
        return self._limits.tool_records

    def start_chat_call(self):
        self.remaining_timeout()
        if self.chat_calls >= self._limits.chat_calls:
            raise ProviderError("Agent did not finish within the tool round limit", code="call_limit")
        self.chat_calls += 1

    def check_tool_batch(self, size):
        if self.tool_calls + size > self._limits.tool_calls:
            raise ProviderError("Tool call limit reached", code="tool_limit")

    def add_context(self, size):
        if size > self.remaining_context_bytes:
            raise context_limit()
        self._context_used += size

    def add_rag(self, size):
        self._rag_used += size

    def embed(self, embeddings, inputs, *, input_type):
        callback = embeddings.embed
        options = supported_options(callback, timeout=self.remaining_timeout())
        self.embedding_calls += 1
        result = callback(inputs, input_type=input_type, **options)
        self.remaining_timeout()
        return result


def context_limit():
    return ProviderError("Agent context limit reached", code="context_limit")


def truncate_utf8(value: str, max_bytes: int) -> str:
    # A character always occupies at least one UTF-8 byte.
    return value[:max_bytes].encode()[:max_bytes].decode(errors="ignore")


def bounded_json(value, allowance, budget, *, invalid_code="context_limit"):
    """Limit structural work before encoding and count the exact compact UTF-8 size."""
    remaining = allowance

    def check(item, depth=0):
        nonlocal remaining
        budget.remaining_timeout()
        if depth > 64:
            raise ProviderError("JSON value is too deeply nested", code=invalid_code)
        remaining -= 1
        if remaining < 0:
            raise context_limit()
        if type(item) is str:
            remaining -= len(item)
        elif type(item) in (dict, list, tuple):
            if len(item) > remaining:
                raise context_limit()
            if type(item) is dict:
                for key, nested in item.items():
                    if type(key) is not str:
                        raise ProviderError("Invalid JSON object key", code=invalid_code)
                    check(key, depth + 1)
                    check(nested, depth + 1)
            else:
                for nested in item:
                    check(nested, depth + 1)
        elif type(item) is int and item.bit_length() > 4096:
            raise context_limit()
        if remaining < 0:
            raise context_limit()

    check(value)
    try:
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        size = len(serialized.encode())
    except (TypeError, ValueError):
        raise ProviderError("Invalid JSON value", code=invalid_code) from None
    budget.remaining_timeout()
    if size > allowance:
        raise context_limit()
    return serialized, size
