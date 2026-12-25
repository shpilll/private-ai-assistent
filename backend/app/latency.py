"""Content-free timings scoped to one Telegram attempt or one assistant call."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
from time import monotonic_ns

_LOG = logging.getLogger(__name__)
_LOG.setLevel(logging.INFO)
_LOCAL = ('queue', 'download', 'stt', 'api', 'render', 'send')
_NESTED = ('decode', 'load', 'infer', 'llm', 'tool')
_OUTCOMES = ('ok', 'preview', 'clarification', 'error', 'timeout', 'uncertain', 'cancelled')
_current = ContextVar('timing', default=None)


@dataclass
class Timing:
    start: int
    outcome: str = 'ok'
    totals: dict[str, int] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    intervals: list[tuple[int, int]] = field(default_factory=list)
    missing: set[str] = field(default_factory=set)
    pre_poll_age_ms: float | None = None

    def summary(self, end_ns: int) -> dict:
        covered = 0
        cursor = self.start
        for start, end in sorted(self.intervals):
            covered += max(0, end - max(start, cursor))
            cursor = max(cursor, end)
        total = end_ns - self.start
        row = dict(schema=1, outcome=self.outcome, total_ms=total / 1e6, other_ms=(total - covered) / 1e6,
                   pre_poll_age_ms=self.pre_poll_age_ms)
        for stage in _LOCAL + _NESTED:
            unavailable = stage in ('decode', 'load', 'infer') and 'stt' in self.counts and stage not in self.counts
            known = stage not in self.missing and not unavailable
            row[stage + '_count'] = self.counts.get(stage, 0) if known else None
            row[stage + '_ms'] = self.totals[stage] / 1e6 if known and stage in self.totals else None
        return row

    def emit(self, kind: str) -> None:
        if 'queue' in self.counts and kind in ('voice', 'text', 'other', 'callback'):
            _LOG.info('LIFEOS_LATENCY %s', json.dumps(dict(self.summary(monotonic_ns()), kind=kind)))


@contextmanager
def capture(start_ns: int):
    timing = Timing(start_ns)
    token = _current.set(timing)
    try:
        yield timing
    finally:
        _current.reset(token)


def mark(outcome: str) -> None:
    timing = _current.get()
    if timing and outcome in _OUTCOMES and _OUTCOMES.index(outcome) >= _OUTCOMES.index(timing.outcome):
        timing.outcome = outcome


def record(stage: str, ns: int, count: int = 1) -> None:
    timing = _current.get()
    if timing and stage in _LOCAL + _NESTED:
        timing.totals[stage] = timing.totals.get(stage, 0) + ns
        timing.counts[stage] = timing.counts.get(stage, 0) + count


def admit(end: int) -> None:
    timing = _current.get()
    if timing:
        timing.intervals.append((timing.start, end))
        record('queue', end - timing.start)


@contextmanager
def span(stage: str):
    timing = _current.get()
    if timing is None:
        yield
        return
    start = monotonic_ns()
    try:
        yield
    finally:
        end = monotonic_ns()
        record(stage, end - start)
        if stage in _LOCAL:
            timing.intervals.append((start, end))


def agent_header(timing: Timing) -> str:
    fields = ['1']
    for stage in ('llm', 'tool'):
        fields.extend((str(timing.totals.get(stage, 0)), str(timing.counts.get(stage, 0))))
    return ','.join(fields)


def read_agent_header(value: str | None) -> None:
    timing = _current.get()
    if timing is None:
        return
    parts = value.split(',') if value and len(value) <= 96 and value.isascii() else []
    if len(parts) != 5 or parts[0] != '1' or any(not p.isdigit() or len(p) > 18 for p in parts):
        timing.missing.update(('llm', 'tool'))
        return
    record('llm', int(parts[1]), int(parts[2]))
    record('tool', int(parts[3]), int(parts[4]))
