"""Bounded, durable reservation expiry; safe to rerun or run concurrently."""
import logging
from time import time

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .models import Order
from .reliability import transact
from .service import expire

MAX_BATCH = 100
logger = logging.getLogger(__name__)


class ExpiryBatchError(RuntimeError):
    """Some orders failed; successful transactions remain committed."""

    def __init__(self, completed: int, failed: int):
        self.completed = completed
        self.failed = failed
        super().__init__(f'Expiry batch: {completed} completed, {failed} failed')


def expire_due(sessions: sessionmaker[Session], limit: int = MAX_BATCH, now: int | None = None) -> int:
    if not 1 <= limit <= MAX_BATCH:
        raise ValueError('limit must be between 1 and 100')
    cutoff = int(time()) if now is None else now
    # Release the read transaction before claiming any work. The conditional
    # update in expire() is the claim and completion in a single transaction.
    with sessions() as db:
        query = select(Order.id).where(Order.status == 'reserved',
            Order.expires_at <= cutoff).order_by(Order.expires_at, Order.id).limit(limit)
        ids = transact(db, lambda: list(db.scalars(query)))
    completed = failed = 0
    for order_id in ids:
        try:
            with sessions() as db:
                completed += int(transact(db, lambda: expire(db, order_id, cutoff)))
        except Exception as exc:
            # Do not log SQL parameters or arbitrary exception messages.
            failed += 1
            logger.error('reservation_expiry_failed order_id=%s error_type=%s', order_id, type(exc).__name__)
    if failed:
        raise ExpiryBatchError(completed, failed)
    return completed
