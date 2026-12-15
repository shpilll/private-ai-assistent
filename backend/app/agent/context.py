from collections import OrderedDict
from collections.abc import Hashable
from dataclasses import dataclass
from threading import Lock
from time import monotonic

from app.agent.limits import AgentLimits, truncate_utf8


@dataclass(frozen=True)
class ContextSnapshot:
    key: Hashable
    generation: object
    _turns: tuple[tuple[str, str], ...]

    @property
    def messages(self) -> list[dict[str, str]]:
        return [{"role": role, "content": text} for turn in self._turns
                for role, text in zip(("user", "assistant"), turn)]


@dataclass
class _Chat:
    generation: object
    touched: float
    turns: tuple[tuple[str, str], ...] = ()


class ContextStore:
    """Process-local, inactive chats expire and least recently used chats are evicted."""

    def __init__(self, *, limits: AgentLimits | None = None, clock=monotonic):
        self._limits = limits if limits is not None else AgentLimits.from_env()
        self._clock = clock
        self._chats: OrderedDict[Hashable, _Chat] = OrderedDict()
        self._lock = Lock()

    def _purge(self, now):
        while self._chats:
            oldest = next(iter(self._chats.values()))
            if now - oldest.touched < self._limits.context_ttl_seconds:
                return
            self._chats.popitem(last=False)

    def _touch(self, key, chat, now):
        chat.touched = now
        self._chats.move_to_end(key)

    def begin(self, key: Hashable) -> ContextSnapshot:
        with self._lock:
            now = self._clock()
            self._purge(now)
            chat = self._chats.get(key)
            if chat is None:
                if len(self._chats) >= self._limits.context_sessions:
                    self._chats.popitem(last=False)
                chat = self._chats[key] = _Chat(object(), now)
            self._touch(key, chat, now)
            return ContextSnapshot(key, chat.generation, chat.turns)

    def clear(self, key: Hashable) -> bool:
        with self._lock:
            self._purge(self._clock())
            return self._chats.pop(key, None) is not None

    def append(self, snapshot: ContextSnapshot, prompt: str, answer: str) -> bool:
        """Append final text after a successful turn if its snapshot is still live."""
        if not isinstance(prompt, str) or not isinstance(answer, str):
            return False
        cap = self._limits.context_bytes
        try:
            prompt = truncate_utf8(prompt, cap)
            answer = truncate_utf8(answer, cap)
            if len(prompt.encode()) + len(answer.encode()) > cap:
                # Preserve both halves of a turn and give unused space to the longer half.
                prompt = truncate_utf8(prompt, max(cap // 2, cap - len(answer.encode())))
                answer = truncate_utf8(answer, cap - len(prompt.encode()))
        except UnicodeError:
            return False
        max_pairs = self._limits.context_messages // 2
        if max_pairs == 0 or not prompt.strip() or not answer.strip():
            return False

        with self._lock:
            now = self._clock()
            self._purge(now)
            chat = self._chats.get(snapshot.key)
            if chat is None or chat.generation is not snapshot.generation:
                return False
            turns = (*chat.turns, (prompt, answer))[-max_pairs:]
            size = sum(len(message.encode()) for turn in turns for message in turn)
            first = 0
            while size > cap:
                size -= sum(len(message.encode()) for message in turns[first])
                first += 1
            chat.turns = turns[first:]
            self._touch(snapshot.key, chat, now)
            return True
