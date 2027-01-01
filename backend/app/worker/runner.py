"""Sequential PostgreSQL-backed background worker for MeetMind Phase 2.

Usage:
    uv run python -m app.worker.runner --once
    uv run python -m app.worker.runner --poll-interval 2.0
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import time

from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import dispose_engine, get_engine
from app.services.jobs import recover_stale_leases
from app.services.pipeline import run_next_job

logger = logging.getLogger(__name__)
_stop_requested = False


def _handle_stop(signum: int, _frame: object) -> None:
    global _stop_requested
    logger.info("Received signal %s; stopping worker after current job.", signum)
    _stop_requested = True


def main() -> int:
    parser = argparse.ArgumentParser(description="MeetMind sequential audio & TinyASR worker.")
    parser.add_argument("--once", action="store_true", help="Process at most one job and exit.")
    parser.add_argument(
        "--recover-stale",
        action="store_true",
        help="Only recover expired worker leases and exit.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="Seconds to sleep between queue polls when idle.",
    )
    parser.add_argument(
        "--worker-id",
        type=str,
        default=f"{socket.gethostname()}-{os.getpid()}",
        help="Identifier stored in processing_jobs.lease_owner.",
    )
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(settings.log_level)
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    engine = get_engine()
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    try:
        if args.recover_stale:
            with session_factory() as db:
                recovered = recover_stale_leases(db)
                db.commit()
            logger.info("Recovered %d stale job(s).", len(recovered))
            return 0

        if args.once:
            result = run_next_job(session_factory, worker_id=args.worker_id, settings=settings)
            if result is None:
                logger.info("No queued jobs available.")
            else:
                logger.info(
                    "Processed job %s (stage=%s, status=%s).",
                    result.job_id,
                    result.stage,
                    result.status,
                )
            return 0

        logger.info("Worker '%s' started (sequential mode).", args.worker_id)
        while not _stop_requested:
            result = run_next_job(session_factory, worker_id=args.worker_id, settings=settings)
            if result is None:
                time.sleep(max(0.25, args.poll_interval))
            else:
                logger.info(
                    "Processed job %s (stage=%s, status=%s).",
                    result.job_id,
                    result.stage,
                    result.status,
                )
    finally:
        dispose_engine()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
