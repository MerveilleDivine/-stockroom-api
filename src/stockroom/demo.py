"""Bounded, process-local review sandboxes. Never use the production database."""
import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable
from uuid import uuid4

from sqlalchemy.engine import URL
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import auth, service
from .database import connect
from .migration import upgrade
from .models import AccessSession, User
from .schemas import ProductCreate

SESSION_TTL = 15 * 60
MAX_SANDBOXES = 8
MAX_REQUESTS = 120
MIN_START_INTERVAL = 2.0
SEED = (
    ("CBL-001", "USB-C cable", 48),
    ("HUB-002", "USB-C hub", 16),
    ("MON-003", "27-inch monitor", 8),
    ("KEY-004", "Mechanical keyboard", 24),
    ("ADP-005", "Power adapter", 32),
    ("STK-006", "Laptop stand", 12),
)


@dataclass
class Sandbox:
    app: ASGIApp
    dispose: Callable[[], None]
    expires: float
    requests: int = 0
    busy: bool = False


def create_sandbox(token: str) -> Sandbox:
    from .api import create_app

    directory = TemporaryDirectory(prefix="stockroom-review-")
    try:
        url = URL.create("sqlite", database=str(Path(directory.name) / "inventory.db"))
        engine, sessions = connect(url)
        try:
            upgrade(engine)
            with sessions() as db:
                with db.begin():
                    # No password can authenticate this synthetic user.
                    user_id = str(uuid4())
                    db.add(User(id=user_id, email="review@example.com",
                                password_hash="!", role="admin", active=True))
                    db.flush()
                    db.add(AccessSession(token_hash=auth.token_hash(token),
                                         user_id=user_id,
                                         expires_at=int(time.time()) + SESSION_TTL))
                for sku, name, stock in SEED:
                    service.create_product(db, ProductCreate(sku=sku, name=name, stock=stock))
        finally:
            engine.dispose()
        app = create_app(url, registration_enabled=False, demo_maintenance=False,
                         demo_enabled=False)

        def dispose() -> None:
            app.state.dispose_database()
            directory.cleanup()

        return Sandbox(app, dispose, time.monotonic() + SESSION_TTL)
    except BaseException:
        directory.cleanup()
        raise


class DemoGateway:
    """Route a bearer token exclusively to its isolated SQLite application."""

    def __init__(self) -> None:
        self.sessions: dict[str, Sandbox] = {}
        self.creating = False
        self.last_start: float | None = None

    def close(self) -> None:
        for sandbox in self.sessions.values():
            sandbox.dispose()
        self.sessions.clear()

    def prune(self) -> None:
        now = time.monotonic()
        for key, sandbox in list(self.sessions.items()):
            if not sandbox.busy and (sandbox.expires <= now or sandbox.requests >= MAX_REQUESTS):
                self.sessions.pop(key).dispose()

    @staticmethod
    def allowed(method: str, path: str) -> bool:
        if method == "GET":
            return path in {"/auth/me", "/products", "/orders"} or bool(
                re.fullmatch(r"/(?:products/[^/]+(?:/movements)?|orders/[^/]+)", path))
        if method == "POST":
            return path in {"/auth/logout", "/products", "/orders"} or bool(
                re.fullmatch(r"/(?:products/[^/]+/restock|orders/[^/]+/cancel)", path))
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        path = scope["path"]
        root = scope.get("root_path", "")
        if root and path.startswith(root + "/"):
            path = path[len(root):]
        method = scope["method"]

        async def reject(status: int, code: str) -> None:
            await JSONResponse({"error": code}, status_code=status)(scope, receive, send)

        self.prune()
        if path == "/session" and method == "POST":
            # Single initialization at a time; no unbounded task queue or storage.
            now = time.monotonic()
            if (self.creating or len(self.sessions) >= MAX_SANDBOXES or
                    (self.last_start is not None and now - self.last_start < MIN_START_INTERVAL)):
                await reject(429, "demo_capacity")
                return
            self.creating = True
            self.last_start = now
            try:
                token = secrets.token_urlsafe(32)
                task = asyncio.create_task(asyncio.to_thread(create_sandbox, token))
                try:
                    sandbox = await asyncio.shield(task)
                except asyncio.CancelledError:
                    sandbox = await task
                    sandbox.dispose()
                    raise
                self.sessions[auth.token_hash(token)] = sandbox
            finally:
                self.creating = False
            await JSONResponse({"access_token": token, "expires_in": SESSION_TTL},
                               status_code=201)(scope, receive, send)
            return
        if not self.allowed(method, path):
            await reject(404, "demo_route_not_found")
            return
        headers = [value for name, value in scope["headers"] if name.lower() == b"authorization"]
        if len(headers) != 1 or not headers[0].startswith(b"Bearer "):
            await reject(401, "invalid_session")
            return
        try:
            token = headers[0][7:].decode("ascii")
        except UnicodeDecodeError:
            await reject(401, "invalid_session")
            return
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            await reject(401, "invalid_session")
            return
        key = auth.token_hash(token)
        current = self.sessions.get(key)
        if current is None or current.expires <= time.monotonic() or current.requests >= MAX_REQUESTS:
            await reject(401, "demo_expired")
            return
        if current.busy:
            await reject(429, "demo_busy")
            return
        current.busy = True
        current.requests += 1
        try:
            await current.app(scope, receive, send)
        finally:
            current.busy = False
            if path == "/auth/logout" and method == "POST":
                self.sessions.pop(key).dispose()
            else:
                self.prune()
