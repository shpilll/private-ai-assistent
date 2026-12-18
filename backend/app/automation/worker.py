"""Run optional PostgreSQL-backed LifeOS automation."""

import argparse
from datetime import UTC, datetime
from functools import partial
import logging
import time

from sqlalchemy.engine import Engine

from app.automation.models import JOB_KINDS
from app.automation.queue import run_one, utc_instant
from app.automation.scenarios import run_scenario
from app.automation.scheduler import schedule_jobs
from app.db.database import make_engine


_LOG = logging.getLogger(__name__)
_POLL_SECONDS = 15
_BATCH_SIZE = 50


def tick(engine: Engine, *, now: datetime | None = None) -> None:
    def clock():
        return datetime.now(UTC) if now is None else utc_instant(now)

    schedule_jobs(engine, now=clock())
    handler = partial(run_scenario, clock=clock)
    handlers = dict.fromkeys(JOB_KINDS, handler)
    for _ in range(_BATCH_SIZE):
        if not run_one(engine, handlers, now=clock()):
            break


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true', help='Process a single bounded poll and exit')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    engine = make_engine()
    try:
        while True:
            try:
                tick(engine)
            except Exception:
                _LOG.error('Automation poll failed')
                if args.once:
                    return 1
            else:
                if args.once:
                    return 0
            time.sleep(_POLL_SECONDS)
    finally:
        engine.dispose()


if __name__ == '__main__':
    raise SystemExit(main())
