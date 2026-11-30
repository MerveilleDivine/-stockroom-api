"""Database-backed fixed-window limits, shared across processes."""
import hashlib
import time

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .models import AuthAttempt
from .reliability import transact
from .service import DomainError

WINDOW_SECONDS = 60
# Independent per-peer and per-identifier budgets; count all attempts, not only failures.
PEER_LIMIT = 30
IDENTIFIER_LIMIT = 10


def check(db: Session, action: str, peer: str, email: str) -> None:
    now = int(time.time())
    window = now - now % WINDOW_SECONDS
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    scopes = [(f'{action}:peer:{digest(peer)}', PEER_LIMIT),
              (f'{action}:email:{digest(email.strip().lower())}', IDENTIFIER_LIMIT)]
    insert = pg_insert if db.get_bind().dialect.name == 'postgresql' else sqlite_insert

    def consume() -> bool:
        with db.begin():
            for scope, limit in scopes:
                statement = insert(AuthAttempt).values(scope=scope, window_start=window, attempts=1)
                statement = statement.on_conflict_do_update(
                    index_elements=[AuthAttempt.scope, AuthAttempt.window_start],
                    set_={'attempts': AuthAttempt.attempts + 1},
                    where=AuthAttempt.attempts < limit,
                )
                if db.scalar(statement.returning(AuthAttempt.attempts)) is None:
                    return False
        return True

    if not transact(db, consume):
        raise DomainError(429, 'rate_limited', retry_after=window + WINDOW_SECONDS - now)
