import asyncio
import json
import logging
import os
import time
from uuid import uuid4
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from . import auth, limits, service
from .errors import DomainError
from .reliability import retryable, transact
from .database import connect
from .demo import DemoGateway
from .migration import require_current_schema
from .maintenance import maintenance_loop, maintenance_pass
from .http_limits import RequestLimits
from .schemas import Credentials, MovementView, MultiOrderCreate, OrderCreate, OrderView, ProductCreate, ProductView, Restock, TokenView, UserView


def create_app(database_url: str | URL | None = None, *, registration_enabled: bool | None = None,
               demo_maintenance: bool | None = None, demo_enabled: bool | None = None) -> FastAPI:
    engine, sessions = connect(database_url or os.environ.get("DATABASE_URL") or "sqlite:///stockroom.db")
    bearer = HTTPBearer(auto_error=False)
    if registration_enabled is None:
        registration_enabled = os.getenv("STOCKROOM_OPEN_REGISTRATION") == "1"

    if demo_maintenance is None:
        demo_maintenance = os.getenv("STOCKROOM_DEMO_MAINTENANCE") == "1"

    if demo_enabled is None:
        demo_enabled = os.getenv("STOCKROOM_REVIEW_DEMO") == "1"
    demo_gateway = DemoGateway() if demo_enabled else None

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        stop = asyncio.Event()
        task = None
        try:
            require_current_schema(engine)
            if demo_maintenance:
                await asyncio.to_thread(maintenance_pass, sessions, True)
                task = asyncio.create_task(maintenance_loop(sessions, stop))
            yield
        finally:
            stop.set()
            if task is not None:
                await task
            if demo_gateway is not None:
                demo_gateway.close()
            engine.dispose()

    app = FastAPI(title="Stockroom API", version="0.7.0", lifespan=lifespan)

    app.state.dispose_database = engine.dispose
    logger = logging.getLogger('stockroom.requests')

    @app.middleware('http')
    async def request_log(request: Request, call_next):
        started = time.monotonic()
        request_id = str(uuid4())
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers['X-Request-ID'] = request_id
            return response
        finally:
            route = request.scope.get('route')
            logger.info(json.dumps({'event': 'http_request', 'request_id': request_id,
                'method': request.method, 'route': getattr(route, 'path', 'unmatched'),
                'status': status, 'duration_ms': round((time.monotonic() - started) * 1000, 2)}))

    def session():
        with sessions() as db:
            yield db

    def access_token(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
        if credentials is None:
            raise DomainError(401, "authentication_required")
        return credentials.credentials

    def principal(token: str = Depends(access_token)) -> auth.Principal:
        # Authentication is read-only and uses a separate session, leaving the
        # business transaction boundary entirely under service control.
        with sessions() as db:
            return auth.authenticate(db, token)

    def admin(user: auth.Principal = Depends(principal)) -> auth.Principal:
        if user.role != "admin":
            raise DomainError(403, "forbidden")
        return user

    def owner_scope(user: auth.Principal) -> str | None:
        return None if user.role == "admin" else user.id

    @app.exception_handler(DomainError)
    async def domain_error(_: Request, exc: DomainError):
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(status_code=exc.status, content={"error": exc.code}, headers=headers)

    @app.exception_handler(DBAPIError)
    async def database_error(_: Request, exc: DBAPIError):
        # Do not expose SQL, parameters or driver diagnostics.
        if retryable(exc) or exc.connection_invalidated:
            logger.warning('database_temporarily_unavailable')
            return JSONResponse(status_code=503, content={'error': 'database_unavailable'}, headers={'Retry-After': '1'})
        logger.error('database_operation_failed type=%s', type(exc).__name__)
        return JSONResponse(status_code=500, content={'error': 'internal_error'})

    @app.exception_handler(PoolTimeout)
    async def pool_timeout(_: Request, exc: PoolTimeout):
        logger.warning('database_pool_exhausted')
        return JSONResponse(status_code=503, content={'error': 'database_unavailable'}, headers={'Retry-After': '1'})

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        # Never echo submitted credentials (or other raw inputs) in errors.
        detail = [{"loc": error["loc"], "type": error["type"], "msg": error["msg"]}
                  for error in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": detail})

    web = Path(__file__).with_name("web")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def workspace():
        return FileResponse(web / "index.html", headers={
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer",
        })

    if demo_gateway is not None:
        app.add_api_route("/demo", workspace, methods=["GET", "HEAD"], include_in_schema=False)
        app.mount("/demo/api", demo_gateway)

    @app.get("/assets/{name}", include_in_schema=False)
    def asset(name: str):
        if name not in {"style.css", "app.js", "requests.js"}:
            raise DomainError(404, "asset_not_found")
        return FileResponse(web / name)

    @app.get('/health/live')
    def live():
        return {'status': 'ok'}

    @app.get('/health/ready')
    def ready(db: Session = Depends(session)):
        try:
            db.execute(text('SELECT 1'))
        except DBAPIError:
            logger.warning('readiness_database_unavailable')
            return JSONResponse(status_code=503, content={'status': 'unavailable'})
        return {'status': 'ok'}

    @app.post("/auth/register", status_code=202)
    def register(data: Credentials, request: Request, db: Session = Depends(session)):
        if not registration_enabled:
            raise DomainError(403, "registration_disabled")
        email = auth.normalize_email(data.email)
        limits.check(db, 'register', request.client.host if request.client else 'unknown', email)
        try:
            auth.create_user(db, email, data.password)
        except DomainError as exc:
            if exc.code != 'email_exists':
                raise
        return {'message': 'registration_processed'}

    @app.post("/auth/login", response_model=TokenView)
    def login(data: Credentials, request: Request, response: Response, db: Session = Depends(session)):
        try:
            identifier = auth.normalize_email(data.email)
        except DomainError:
            identifier = data.email
        limits.check(db, 'login', request.client.host if request.client else 'unknown', identifier)
        token = auth.login(db, data.email, data.password)
        response.headers["Cache-Control"] = "no-store"
        return TokenView(access_token=token, expires_in=auth.SESSION_SECONDS)

    @app.get("/auth/me", response_model=UserView)
    def me(user: auth.Principal = Depends(principal)):
        return user

    @app.post("/auth/logout", status_code=204)
    def logout(token: str = Depends(access_token), _: auth.Principal = Depends(principal), db: Session = Depends(session)):
        auth.logout(db, token)
        return Response(status_code=204)

    @app.post("/products", response_model=ProductView, status_code=201)
    def create_product(data: ProductCreate, _: auth.Principal = Depends(admin), db: Session = Depends(session)):
        return transact(db, lambda: service.create_product(db, data))

    @app.get("/products", response_model=list[ProductView])
    def products(after: Annotated[str, Query(max_length=64)] = "",
                 limit: Annotated[int, Query(ge=1, le=50)] = 20,
                 _: auth.Principal = Depends(principal), db: Session = Depends(session)):
        return service.products(db, after, limit)

    @app.get("/products/{sku}", response_model=ProductView)
    def get_product(sku: str, _: auth.Principal = Depends(principal), db: Session = Depends(session)):
        return service.get_product(db, sku)

    @app.post("/products/{sku}/restock", response_model=MovementView, status_code=201,
              responses={200: {"model": MovementView, "description": "Existing replenishment"}})
    def restock(sku: str, data: Restock, response: Response,
                key: Annotated[str, Header(alias="Idempotency-Key", min_length=1,
                                          max_length=128, pattern=r"^[!-~]+$")],
                _: auth.Principal = Depends(admin), db: Session = Depends(session)):
        movement, created = transact(db, lambda: service.restock(db, sku, data.quantity, key))
        if not created:
            response.status_code = 200
        return movement

    @app.get("/products/{sku}/movements", response_model=list[MovementView])
    def movements(sku: str, after: Annotated[int, Query(ge=0, le=2147483647)] = 0,
                  limit: Annotated[int, Query(ge=1, le=100)] = 50,
                  _: auth.Principal = Depends(admin), db: Session = Depends(session)):
        return service.movements(db, sku, after, limit)

    @app.post("/orders", response_model=OrderView, response_model_exclude_none=True, status_code=201,
              responses={200: {"model": OrderView, "description": "Existing reservation"}})
    def reserve(data: OrderCreate | MultiOrderCreate, response: Response,
                key: Annotated[str, Header(alias="Idempotency-Key", min_length=1,
                                          max_length=128, pattern=r"^[!-~]+$")],
                user: auth.Principal = Depends(principal), db: Session = Depends(session)):
        if user.role == "customer":
            limits.check_customer_reservation(db, user.id)
        order, created = transact(db, lambda: service.reserve(db, data, key, user.id))
        if not created:
            response.status_code = 200
        return order

    @app.get("/orders", response_model=list[OrderView], response_model_exclude_none=True)
    def orders(after: Annotated[str, Query(max_length=36)] = "",
               limit: Annotated[int, Query(ge=1, le=20)] = 10,
               user: auth.Principal = Depends(principal), db: Session = Depends(session)):
        return service.orders(db, user.id, after, limit)

    @app.get("/orders/{order_id}", response_model=OrderView, response_model_exclude_none=True)
    def get_order(order_id: str, user: auth.Principal = Depends(principal), db: Session = Depends(session)):
        return service.get_order(db, order_id, owner_scope(user))

    @app.post("/orders/{order_id}/cancel", response_model=OrderView, response_model_exclude_none=True)
    def cancel(order_id: str, user: auth.Principal = Depends(principal), db: Session = Depends(session)):
        return transact(db, lambda: service.cancel(db, order_id, owner_scope(user)))

    app.add_middleware(RequestLimits)
    return app
