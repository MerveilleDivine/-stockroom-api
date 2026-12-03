"""Opt-in maintenance for a single, sleep-capable demonstration server."""
import asyncio
import logging

from sqlalchemy.orm import Session, sessionmaker

from . import auth
from .reliability import transact
from .worker import expire_due

logger = logging.getLogger(__name__)


def maintenance_pass(sessions: sessionmaker[Session], cleanup: bool = False) -> None:
    try:
        completed = expire_due(sessions)
        logger.info("demo_expiry completed=%s", completed)
    except Exception as exc:
        logger.error("demo_expiry_failed error_type=%s", type(exc).__name__)
    if cleanup:
        try:
            with sessions() as db:
                removed = transact(db, lambda: auth.cleanup(db))
            logger.info("demo_cleanup sessions=%s counters=%s", *removed)
        except Exception as exc:
            logger.error("demo_cleanup_failed error_type=%s", type(exc).__name__)


async def maintenance_loop(sessions: sessionmaker[Session], stop: asyncio.Event) -> None:
    ticks = 0
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
            break
        except TimeoutError:
            ticks += 1
            await asyncio.to_thread(maintenance_pass, sessions, ticks % 15 == 0)
