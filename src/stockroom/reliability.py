"""Retry only database transactions whose failure is known to be retryable."""
import logging
import time
from collections.abc import Callable
from typing import TypeVar

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

T = TypeVar('T')
logger = logging.getLogger(__name__)


def retryable(exc: DBAPIError) -> bool:
    if exc.connection_invalidated:
        return False
    original = exc.orig
    if getattr(original, 'sqlstate', None) in {'40001', '40P01'}:
        return True
    code = getattr(original, 'sqlite_errorcode', None)
    return isinstance(code, int) and code & 0xFF in {5, 6}


def transact(db: Session, operation: Callable[[], T], attempts: int = 3) -> T:
    for attempt in range(attempts):
        try:
            return operation()
        except DBAPIError as exc:
            db.rollback()
            if not retryable(exc) or attempt + 1 == attempts:
                raise
            logger.warning('transaction_retry attempt=%s', attempt + 1)
            time.sleep(0.02 * 2**attempt)
    raise AssertionError('unreachable')
