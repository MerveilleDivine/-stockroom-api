"""Bounded, durable reservation expiry; safe to rerun or run concurrently."""
from time import time

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .models import Order
from .reliability import transact
from .service import expire

MAX_BATCH = 100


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
    completed = 0
    for order_id in ids:
        with sessions() as db:
            completed += int(transact(db, lambda: expire(db, order_id, cutoff)))
    return completed
