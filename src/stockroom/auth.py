import hashlib
import secrets
import time
from dataclasses import dataclass
from contextlib import contextmanager
from threading import BoundedSemaphore
from uuid import uuid4
from typing import cast

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from email_validator import EmailNotValidError, validate_email
from sqlalchemy import delete, select, tuple_, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import AccessSession, AuthAttempt, User
from .service import DomainError

SESSION_SECONDS = 3600
MAX_ACTIVE_SESSIONS = 5
CLEANUP_LIMIT = 1000
HASH_CONCURRENCY = 2
HASH_WAIT_SECONDS = 2
_hash_slots = BoundedSemaphore(HASH_CONCURRENCY)
_hasher = PasswordHasher()
# Equalize password-verification work for unknown accounts.
_dummy_hash = _hasher.hash(secrets.token_urlsafe(32))


@contextmanager
def password_slot():
    # Argon2 is deliberately memory-hard; bound simultaneous work per process.
    if not _hash_slots.acquire(timeout=HASH_WAIT_SECONDS):
        raise DomainError(503, "authentication_busy", retry_after=1)
    try:
        yield
    finally:
        _hash_slots.release()


@dataclass(frozen=True)
class Principal:
    id: str
    email: str
    role: str


def normalize_email(email: str) -> str:
    try:
        # ASCII local parts are required; IDN domains are converted to ASCII.
        normalized = validate_email(email.strip(), check_deliverability=False, allow_smtputf8=False)
        result = normalized.ascii_email
        if result is None or len(result) > 254:
            raise ValueError('invalid email')
        return result.lower()
    except (EmailNotValidError, ValueError):
        raise DomainError(422, 'invalid_email') from None


def create_user(db: Session, email: str, password: str, role: str = "customer") -> User:
    email = normalize_email(email)
    if not 12 <= len(password) <= 128:
        raise DomainError(422, "invalid_password")
    if role not in {"admin", "customer"}:
        raise ValueError("Invalid role")
    with password_slot():
        password_hash = _hasher.hash(password)
    user = User(id=str(uuid4()), email=email, password_hash=password_hash, role=role, active=True)
    try:
        with db.begin():
            db.add(user)
    except IntegrityError:
        if db.scalar(select(User.id).where(User.email == email)) is not None:
            raise DomainError(409, "email_exists") from None
        raise
    return user


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def login(db: Session, email: str, password: str) -> str:
    try:
        email = normalize_email(email)
    except DomainError:
        email = ""
    # Read a snapshot, release the connection, then perform expensive Argon2 work.
    with db.begin():
        row = db.execute(select(User.id, User.password_hash, User.active).where(User.email == email)).one_or_none()
    password_hash = row.password_hash if row is not None and row.active else _dummy_hash
    with password_slot():
        valid: bool
        try:
            valid = _hasher.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            valid = False
        if not valid or row is None or not row.active:
            raise DomainError(401, 'invalid_credentials')
        replacement = _hasher.hash(password) if _hasher.check_needs_rehash(password_hash) else password_hash
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with db.begin():
        # Recheck credentials atomically; concurrent password/active changes win.
        verified = db.scalar(update(User).where(User.id == row.id, User.active.is_(True),
            User.password_hash == password_hash).values(password_hash=replacement).returning(User.id))
        if verified is None:
            raise DomainError(401, 'invalid_credentials')
        # Keep login work bounded even if scheduled cleanup has fallen behind.
        expired = select(AccessSession.token_hash).where(
            AccessSession.user_id == row.id, AccessSession.expires_at <= now
        ).order_by(AccessSession.expires_at, AccessSession.token_hash).limit(CLEANUP_LIMIT)
        db.execute(delete(AccessSession).where(AccessSession.token_hash.in_(expired)))
        # The credential-state UPDATE above locks this user until commit.
        # Keep the newest sessions; remove excess tokens before adding another.
        excess = select(AccessSession.token_hash).where(
            AccessSession.user_id == row.id
        ).order_by(AccessSession.expires_at.desc(), AccessSession.token_hash).offset(MAX_ACTIVE_SESSIONS - 1)
        db.execute(delete(AccessSession).where(AccessSession.token_hash.in_(excess)))
        db.add(AccessSession(token_hash=token_hash(token), user_id=row.id, expires_at=now + SESSION_SECONDS))
    return token


def authenticate(db: Session, token: str) -> Principal:
    if not token.isascii() or not 1 <= len(token) <= 128:
        raise DomainError(401, "invalid_session")
    user = db.scalar(select(User).join(AccessSession, AccessSession.user_id == User.id).where(
        AccessSession.token_hash == token_hash(token), AccessSession.expires_at > int(time.time()), User.active.is_(True)
    ))
    if user is None:
        raise DomainError(401, "invalid_session")
    return Principal(user.id, user.email, user.role)


def logout(db: Session, token: str) -> None:
    with db.begin():
        db.execute(delete(AccessSession).where(AccessSession.token_hash == token_hash(token)))


def cleanup(db: Session, now: int | None = None, limit: int = CLEANUP_LIMIT) -> tuple[int, int]:
    from .limits import WINDOW_SECONDS

    if not 1 <= limit <= CLEANUP_LIMIT:
        raise ValueError(f"limit must be between 1 and {CLEANUP_LIMIT}")
    cutoff = int(time.time()) if now is None else now
    with db.begin():
        expired = select(AccessSession.token_hash).where(AccessSession.expires_at <= cutoff).order_by(
            AccessSession.expires_at, AccessSession.token_hash).limit(limit)
        old = select(AuthAttempt.scope, AuthAttempt.window_start).where(
            AuthAttempt.window_start <= cutoff - WINDOW_SECONDS).order_by(
                AuthAttempt.window_start, AuthAttempt.scope).limit(limit)
        sessions = db.execute(delete(AccessSession).where(AccessSession.token_hash.in_(expired)))
        counters = db.execute(delete(AuthAttempt).where(tuple_(AuthAttempt.scope, AuthAttempt.window_start).in_(old)))
        return cast(CursorResult, sessions).rowcount, cast(CursorResult, counters).rowcount
