from dataclasses import dataclass
from collections.abc import Generator as EventGenerator
from inspect import Parameter, signature
from typing import Literal, Protocol

InputType = Literal["query", "document"]


class ProviderError(Exception):
    def __init__(self, message: str, *, code: str = "provider_error", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def supported_options(callback, **options):
    """Pass optional runtime controls to adapters that can receive them."""
    try:
        params = signature(callback).parameters
    except (TypeError, ValueError):
        return {}
    if any(param.kind == Parameter.VAR_KEYWORD for param in params.values()):
        return options
    return {key: value for key, value in options.items() if key in params and
            params[key].kind in {Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY}}


class Embeddings(Protocol):
    provider_name: str
    model: str
    configured: bool

    def embed(self, inputs: list[str], *, input_type: InputType) -> list[list[float]]: ...


class Generator(Protocol):
    def answer(self, question: str, passages: list[str]) -> str: ...


class ToolCaller(Protocol):
    def tool_turn(self, messages: list[dict], tools: list[dict]) -> dict: ...
    def stream_tool_turn(self, messages: list[dict], tools: list[dict]) -> EventGenerator[tuple[str, str], None, dict]: ...


@dataclass(frozen=True)
class Providers:
    embeddings: Embeddings
    generator: Generator
    tool_caller: ToolCaller
