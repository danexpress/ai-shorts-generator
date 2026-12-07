"""Scheduled retention: delete expired sources, renders and analyses without traffic.

Requests also run the same cleanup (Store.tick); this loop makes deletion happen on time
even when nobody uses the API.
"""

import asyncio
import logging

from fastapi.concurrency import run_in_threadpool

from .store import Store

logger = logging.getLogger(__name__)


def run_retention(database, settings, clock) -> None:
    with database.transaction() as session:
        Store(session, settings, clock).expire()


async def retention_loop(database, settings, clock) -> None:
    interval = settings.retention_interval_seconds
    while True:
        await asyncio.sleep(interval)
        try:
            await run_in_threadpool(run_retention, database, settings, clock)
        except Exception:  # keep the schedule running; the next pass retries
            logger.exception("Scheduled retention cleanup failed")


def start_retention(database, settings, clock) -> asyncio.Task | None:
    if settings.retention_interval_seconds <= 0:
        return None
    return asyncio.create_task(retention_loop(database, settings, clock), name="retention")
